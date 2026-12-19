"""Reproduce the v1.1.5 source request oracle in an isolated released package.

The worker receives synthetic fixture inputs, performs no HTTP requests and
uses the source release's own request, payload and identity functions. The
normal test suite reads the resulting golden records without Git.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import io
import json
import logging
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

SOURCE_COMMIT = '25fee4473427086391c1b3ac7545373d00e80d9a'
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / 'tests' / 'fixtures' / 'migration' / 'v1_1_5'


def plain(value):
    """Detach immutable records and enums to fixture JSON."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {field.name: plain(getattr(value, field.name)) for field in fields(value) if field.init}
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    return value


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def source_tree(path, value):
    """Construct the explicitly supplied synthetic tree at its typed address."""
    for part in reversed(path):
        if type(part) is int:
            value = [None] * part + [value]
        else:
            value = {part: value}
    return value


def capture_request(case):
    """Capture a synthetic request from the released functions on the worker path."""
    from llm_conductor.core.api_client import build_model_payload
    from llm_conductor.core.cache import build_sampling_identity
    from llm_conductor.core.request_identity import RequestIdentity
    from llm_conductor.core.resume import (
        leaf_input_digest,
        source_fingerprint,
        stage_resume_identity,
    )
    from llm_conductor.l10n.content import ContentRules
    from llm_conductor.l10n.context import (
        HintType,
        KeyPath,
        LinguisticContext,
        LinguisticHint,
        compile_context_rules,
        compile_leaf_context,
    )
    from llm_conductor.l10n.request import assemble_leaf_request

    logger = logging.getLogger('released-oracle')
    logger.disabled = True
    config = SimpleNamespace(glossary_patterns_cache=None, logger=logger,
                             validation=SimpleNamespace(allowed_scripts=()), is_debug_mode=False)
    if case['source_hints'] is not None:
        hints = tuple(LinguisticHint(**dict(row, hint_type=HintType(row['hint_type'])))
                      for row in case['source_hints'])
        analyzer = SimpleNamespace(analyze=lambda *_: hints)
    else:
        catalog = case['context_catalog']
        rules = (compile_leaf_context(tuple(catalog['exact']), catalog['templates'])
                 + compile_context_rules(tuple(catalog['rows']), catalog['templates']))
        analyzer = LinguisticContext(config, rules)
    path = KeyPath(tuple(case['key_path']))
    refine = case['stage'] == 'refine'
    operation = 'verification' if refine else 'translation'
    runtime = case['runtime']
    content = ContentRules(**case['content'])
    request = assemble_leaf_request(
        value=case['input_text'], path=path, is_verification=refine,
        original_data=case['original_text'], glossary=dict(case['glossary']),
        runtime_config=runtime, rules=content, context_analyzer=analyzer,
        cache_manager=RequestIdentity(), config=config)
    payload = build_model_payload(request.masked_text, dict(runtime, prompt=request.request_prompt))
    prior = case.get('prior_payload_sha256')
    if prior and _sha(_compact(payload).encode('utf-8')) != prior:
        raise AssertionError(f'Prior payload differs: {case["id"]}')
    original = case['original_text'] if refine else case['input_text']
    stage_identity = None
    if isinstance(original, str):
        tree = source_tree(case['key_path'], original)
        stage_identity = plain(stage_resume_identity(
            operation_type=operation, model=runtime['model'], system_prompt=runtime['system_prompt'],
            prompt_template=runtime['prompt'], sampling_identity=build_sampling_identity(runtime),
            api_url=runtime['api_url'], allowed_scripts=tuple(runtime['allowed_scripts']),
            content_identity=content.identity, source_digest=source_fingerprint(tree)))
    return {'id': case['id'], 'request': plain(request), 'payload': payload,
                'leaf_input_digest': leaf_input_digest(case['input_text']), 'stage_identity': stage_identity}


def capture_configurations(inputs):
    """Capture full released declarations, effective configurations and manifests."""
    import tomllib

    from llm_conductor.cli.init import TomlTemplateRenderer
    from llm_conductor.cli.run_manifest import RunManifestParser
    from llm_conductor.config import ConfigData, RuntimeConfigFactory
    from llm_conductor.core.io import FileOperations
    from llm_conductor.exceptions import ConfigValidationError, TargetError
    from llm_conductor.schema import CONDUCTOR_SCHEMA, CONTEXT_SCHEMA, LLM_SCHEMA

    result = {'schemas': {}, 'configs': {}, 'invalid_configs': {}, 'manifests': {}, 'invalid_manifests': {}}
    for schema in (CONDUCTOR_SCHEMA, LLM_SCHEMA, CONTEXT_SCHEMA):
        result['schemas'][schema.file_name] = {
            'sections': plain(schema.sections), 'arrays': plain(schema.arrays),
            'maps': plain(schema.maps), 'template': TomlTemplateRenderer(schema).render()}
    for name, case in inputs['configs'].items():
        llm, conductor = case.get('llm', {}), case.get('conductor', {})
        if case.get('use_init_templates'):
            llm = tomllib.loads(result['schemas']['llm.toml']['template'])
            conductor = tomllib.loads(result['schemas']['conductor.toml']['template'])
        data = ConfigData.from_toml(llm, conductor, environ=case['environ'])
        factory = RuntimeConfigFactory(data)
        readiness = {}
        for op in ('translation', 'verification'):
            try:
                factory.get_stage_config(op)
            except ConfigValidationError as exc:
                readiness[op] = str(exc)
            else:
                readiness[op] = None
        result['configs'][name] = {'effective': plain(data), 'runtime': {
            op: plain(factory._build(getattr(data, op))) for op in ('translation', 'verification')},
            'readiness': readiness}
    for name, case in inputs['invalid_configs'].items():
        try:
            ConfigData.from_toml(case.get('llm', {}), case.get('conductor', {}), environ={})
        except ConfigValidationError as exc:
            result['invalid_configs'][name] = str(exc)
        else:
            raise AssertionError(f'Invalid config accepted: {name}')
    # Resolve at stable placeholders on the worker's platform, then normalize paths.
    root = Path.cwd()
    app, work = root / 'app', root / 'work'
    parser = RunManifestParser(str(work / 'run.toml'), str(app), FileOperations(),
                               logging.getLogger('released-oracle'))

    def normalize(value):
        if isinstance(value, str):
            return value.replace(str(app), '$APP').replace(str(work), '$WORK').replace('\\', '/')
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        return value

    for name, text in inputs['manifests'].items():
        result['manifests'][name] = normalize(plain(parser.parse_text(text)))
    for name, text in inputs['invalid_manifests'].items():
        try:
            parser.parse_text(text)
        except TargetError as exc:
            result['invalid_manifests'][name] = normalize(str(exc))
        else:
            raise AssertionError(f'Invalid manifest accepted: {name}')
    return result


def worker(checkout):
    """Evaluate every case using the extracted source, with sockets disabled."""
    import socket
    import sqlite3
    from collections import Counter

    def forbidden(*_args, **_kwargs):
        raise AssertionError('Network access forbidden during source capture')

    socket.socket.connect = forbidden
    socket.create_connection = forbidden
    sys.path.insert(0, checkout)
    import llm_conductor
    assert Path(llm_conductor.__file__).resolve().is_relative_to(Path(checkout).resolve())
    from llm_conductor.core.io import FileOperations
    files = FileOperations()
    bundle = json.load(sys.stdin)
    cases = bundle['requests']
    records = [capture_request(case) for case in cases]
    configs = capture_configurations(bundle['configurations'])
    evidence = {'source_commit': SOURCE_COMMIT, 'python': '.'.join(map(str, sys.version_info[:3])),
                    'sqlite': sqlite3.sqlite_version,
                    'dependencies': {name: importlib.metadata.version(name) for name in ('regex', 'requests', 'responses')},
                    'case_counts': dict(Counter(case['suite'] for case in cases)),
                    'api_only': sum(r['stage_identity'] is None for r in records)}
    files.write_json_atomic(str(Path(checkout) / 'capture.json'), {
        'provenance': evidence, 'configurations': configs, 'requests': records})


def main():
    """Generate evidence in a new directory without replacing frozen fixtures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, default=FIXTURES / 'prompt-inputs.jsonl')
    parser.add_argument('--configurations', type=Path, default=FIXTURES / 'configuration-inputs.json')
    args = parser.parse_args()
    if args.output.exists():
        parser.error('--output must be a new directory')
    sys.path.insert(0, str(ROOT))
    from llm_conductor.core.io import FileOperations
    files = FileOperations()
    requests_text = files.read_text_with_retry(str(args.inputs))
    config_text = files.read_text_with_retry(str(args.configurations))
    inputs = {'requests': [json.loads(line) for line in requests_text.splitlines()],
                  'configurations': json.loads(config_text)}
    archive = subprocess.run(['git', 'archive', '--format=zip', SOURCE_COMMIT, 'llm_conductor'],
                             cwd=ROOT, check=True, capture_output=True, timeout=60).stdout
    with tempfile.TemporaryDirectory(prefix='llmc-released-v115-') as temporary:
        checkout = Path(temporary)
        hashes = {}
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for entry in bundle.infolist():
                if entry.is_dir():
                    continue
                path = checkout / entry.filename
                path.resolve().relative_to(checkout.resolve())
                data = bundle.read(entry)
                files.create_directory(str(path.parent))
                files.write_binary_atomic(str(path), lambda name, data=data: Path(name).write_bytes(data))
                hashes[entry.filename] = _sha(data)
        result = subprocess.run(
            [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--worker', temporary],
            input=json.dumps(inputs, ensure_ascii=False), text=True, encoding='utf-8', cwd=checkout,
            capture_output=True, timeout=180, check=False)
        if result.returncode:
            raise RuntimeError(f'Released worker failed: {result.stderr[-6000:]}')
        capture = files.read_json(str(checkout / 'capture.json'))
    capture['provenance'].update(source_sha256=hashes, prompt_inputs_sha256=_sha(requests_text.encode('utf-8')),
                                 configuration_inputs_sha256=_sha(config_text.encode('utf-8')))
    files.create_directory(str(args.output))
    files.write_json_atomic(str(args.output / 'provenance.json'), capture['provenance'])
    files.write_json_atomic(str(args.output / 'configuration-expected.json'), capture['configurations'])
    files.write_text_atomic(str(args.output / 'prompt-expected.jsonl'), '\n'.join(
        json.dumps(record, ensure_ascii=False, separators=(',', ':')) for record in capture['requests']) + '\n')
    print(f'Frozen {len(capture["requests"])} source requests from {SOURCE_COMMIT}')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        worker(sys.argv[2])
    else:
        main()
