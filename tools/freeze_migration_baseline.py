"""Capture the released configuration contract without importing today's runtime.

Run with the repository's development Python and --output <new directory>.
Only the pinned local Git commit is executed; no network or model calls occur.
The output is evidence for migration tests, never a new source of init defaults.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

BASELINE = '35626c23a7a058ef97c4509a52548cc8960259c9'
RELEASE_115 = '25fee4473427086391c1b3ac7545373d00e80d9a'
REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / 'tests' / 'fixtures' / 'migration' / 'v1_1_4'


def _plain(value):
    """Convert immutable schema/configuration values to JSON data."""
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value) if field.init}
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_plain(item) for item in value]
    return value


def capture(inputs, root):
    """Evaluate fixture inputs using the runtime on the worker's import path.

    Args:
        inputs: Synthetic configurations, manifests and leaf inputs.
        root: Empty directory for deterministic app/work path resolution.

    Returns:
        Source schemas, effective values, assembled requests and payloads.
    """
    import logging
    import tomllib

    from llm_conductor import constants
    from llm_conductor.cli.init import TomlTemplateRenderer
    from llm_conductor.cli.run_manifest import RunManifestParser
    from llm_conductor.config import ConfigData, RuntimeConfigFactory
    from llm_conductor.core.api_client import build_model_payload
    from llm_conductor.core.cache import (
        CacheManager,
        GlossaryPatternCache,
        build_sampling_identity,
    )
    from llm_conductor.core.io import FileOperations
    from llm_conductor.exceptions import ConfigValidationError, TargetError
    from llm_conductor.l10n.context import (
        KeyPath,
        LinguisticContext,
        compile_context_rules,
    )
    from llm_conductor.l10n.request import assemble_leaf_request
    from llm_conductor.schema import CONDUCTOR_SCHEMA, CONTEXT_SCHEMA, LLM_SCHEMA

    schemas = (LLM_SCHEMA, CONDUCTOR_SCHEMA, CONTEXT_SCHEMA)
    result = {'schemas': {}, 'configs': {}, 'manifests': {}, 'invalid_configs': {}, 'invalid_manifests': {}}
    for schema in schemas:
        result['schemas'][schema.file_name] = {
            'sections': _plain(schema.sections), 'arrays': _plain(schema.arrays), 'maps': _plain(schema.maps),
            'template': TomlTemplateRenderer(schema).render(),
        }
    result['manifest_keys'] = {
        'run': sorted(constants.RUN_MANIFEST_RUN_KEYS),
        'target': sorted(constants.RUN_MANIFEST_TARGET_KEYS),
    }
    result['allowed_values'] = {
        name: _plain(getattr(constants, name)) for name in (
            'VALID_API_TYPES', 'VALID_MAX_TOKENS_PARAMS', 'VALID_LOG_LEVELS',
            'VALID_LATIN_POLICIES', 'VALID_ALLOWED_SCRIPTS', 'VALID_RUN_STAGES',
            'SAMPLING_OMITTABLE_PARAMETERS', 'MIN_TEMPERATURE', 'MAX_TEMPERATURE',
            'MIN_TOP_P', 'MAX_TOP_P', 'MAX_OPENAI_STOP_SEQUENCES',
        )
    }
    logger = logging.getLogger('migration-baseline')
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    file_ops = FileOperations()
    leaf = inputs['leaf']
    rows, templates = CONTEXT_SCHEMA.resolve_catalog(leaf['context'])
    rules = compile_context_rules(rows, templates)
    for name, case in inputs['configs'].items():
        llm = case.get('llm', {})
        conductor = case.get('conductor', {})
        if case.get('use_init_templates'):
            llm = tomllib.loads(TomlTemplateRenderer(LLM_SCHEMA).render())
            conductor = tomllib.loads(TomlTemplateRenderer(CONDUCTOR_SCHEMA).render())
        data = ConfigData.from_toml(llm, conductor, environ=case['environ'])
        factory = RuntimeConfigFactory(data)
        service = SimpleNamespace(
            logger=logger, is_debug_mode=False, validation=data.validation,
            glossary_patterns_cache=GlossaryPatternCache(), cache_enabled=False,
            cache_max_size=data.cache_max_size, cache_expiry_days=data.cache_expiry_days,
            cache_dir=str(root / 'unused-cache'), file_ops=file_ops,
        )
        cache = CacheManager(service)
        stages = {
            'style': factory.get_translation_config_for_mode(constants.MODE_STYLE),
            'strict': factory.get_translation_config_for_mode(constants.MODE_STRICT),
            'verification': factory.get_verification_config(),
        }
        requests = {}
        for mode, runtime in stages.items():
            verifying = mode == 'verification'
            request = assemble_leaf_request(
                value=leaf['draft'] if verifying else leaf['original'], path=KeyPath(tuple(leaf['path'])),
                is_verification=verifying, original_data=leaf['original'] if verifying else None,
                glossary=leaf['glossary'], runtime_config=runtime, mode=mode, rules=data.processing,
                context_analyzer=LinguisticContext(service, rules), cache_manager=cache, config=service,
            )
            requests[mode] = {
                'runtime': _plain(runtime), 'request': _plain(request),
                'sampling_identity': build_sampling_identity(runtime),
                'payload': build_model_payload(request.masked_text, {**runtime, 'prompt': request.request_prompt}),
            }
        result['configs'][name] = {'effective': _plain(data), 'requests': requests}

    app, work = root / 'app', root / 'work'

    def normalize_paths(value):
        if isinstance(value, str):
            return value.replace(str(app), '$APP').replace(str(work), '$WORK').replace(os.sep, '/')
        if isinstance(value, dict):
            return {key: normalize_paths(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize_paths(item) for item in value]
        return value

    def parse_manifest(text):
        parser = RunManifestParser(str(work / 'run.toml'), str(app), file_ops, logger)
        return parser.parse_text(text)

    for name, text in inputs['manifests'].items():
        result['manifests'][name] = normalize_paths(_plain(parse_manifest(text)))
    for name, case in inputs['invalid_configs'].items():
        try:
            ConfigData.from_toml(case.get('llm', {}), case.get('conductor', {}), environ={})
        except ConfigValidationError as exc:
            result['invalid_configs'][name] = str(exc)
        else:
            raise AssertionError(f'Invalid config fixture accepted: {name}')
    for name, text in inputs['invalid_manifests'].items():
        try:
            parse_manifest(text)
        except TargetError as exc:
            result['invalid_manifests'][name] = normalize_paths(str(exc))
        else:
            raise AssertionError(f'Invalid manifest fixture accepted: {name}')
    return result


def capture_validation(inputs, release):
    """Capture released protection, unmasking and validation outcomes."""
    import logging

    from llm_conductor.l10n.content import ContentRules
    from llm_conductor.l10n.validation import validate_model_reply
    from llm_conductor.utils import mask_tags, unmask_tags

    logger = logging.getLogger('released-validation')
    logger.disabled = True
    results = {}
    for case in inputs:
        content = ContentRules(mask_pattern=case['protect_pattern'])
        policy = SimpleNamespace(**case['validation'])
        config = SimpleNamespace(processing=content, validation=policy, logger=logger,
                                 is_debug_mode=False, max_error_display=10)
        masked, marker_map = mask_tags(case['input_text'], content)
        restored = unmask_tags(case['masked_reply'], marker_map, config, rules=content)
        args = {}
        nesting_problem = None
        if release == '1.1.5':
            from llm_conductor.l10n.tag_nesting import TagNestingRules
            nesting = TagNestingRules.from_config(policy)
            if nesting is not None:
                nesting_problem = nesting.problem(case['input_text'])
                args['tag_nesting'] = nesting.for_input(case['input_text'], logger, 'fixture')
        outcome = None
        if policy.enabled:
            outcome = validate_model_reply(
                case['input_text'], case['masked_reply'], restored.text, marker_map,
                restored.missing_markers, restored.orphaned_markers, case['glossary'],
                config, **args)
        results[case['id']] = {
            'eligible': content.accepts(case['input_text']), 'masked_text': masked, 'marker_map': marker_map,
            'restored': restored._asdict(), 'nesting_problem': nesting_problem,
            'validation': outcome._asdict() if outcome is not None else None,
        }
    return {'validation': results}


def main():
    """Export evidence from an isolated archive of the pinned release."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--inputs', type=Path, default=FIXTURES / 'inputs.json',
                        help='Synthetic fixture inputs; existing frozen evidence is never overwritten')
    parser.add_argument('--release', choices=('1.1.4', '1.1.5'), default='1.1.4')
    parser.add_argument('--validation', action='store_true',
                        help='Capture validation fixtures using the chosen release')
    args = parser.parse_args()
    if not args.validation and args.release != '1.1.4':
        parser.error('Use freeze_release_contracts.py for 1.1.5 configuration and request fixtures')
    sys.path.insert(0, str(REPO))
    from llm_conductor.core.io import FileOperations, safe_read_file, safe_write_file

    destination = args.output.resolve()
    if destination.exists():
        parser.error('--output must be a new directory; frozen evidence is never overwritten')
    file_ops = FileOperations()
    input_text = safe_read_file(str(args.inputs), 'synthetic baseline inputs', file_ops, as_text=True)
    revision = BASELINE if args.release == '1.1.4' else RELEASE_115
    archive = subprocess.run(
        ['git', 'archive', '--format=zip', revision, 'llm_conductor'],
        cwd=REPO, check=True, capture_output=True, timeout=60,
    ).stdout
    with tempfile.TemporaryDirectory(prefix='llmc-baseline-') as temporary:
        checkout = Path(temporary)
        hashes = {}
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for entry in bundle.infolist():
                if entry.is_dir():
                    continue
                target = checkout / entry.filename
                target.resolve().relative_to(checkout.resolve())
                file_ops.create_directory(str(target.parent))
                content = bundle.read(entry)
                file_ops.write_binary_atomic(str(target), lambda path, data=content: Path(path).write_bytes(data))
                hashes[entry.filename] = hashlib.sha256(content).hexdigest()
        command = [sys.executable, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--worker', temporary]
        if args.validation:
            command.extend(['--validation', args.release])
        worker = subprocess.run(
            command,
            input=input_text, text=True, encoding='utf-8', capture_output=True, check=False,
            cwd=temporary, timeout=60,
        )
        if worker.returncode:
            raise RuntimeError(f'Baseline worker failed:\n{worker.stderr}')
        captured = json.loads(worker.stdout)
    evidence = {
        'baseline_commit': revision,
        'source_sha256': hashes,
        'inputs_sha256': hashlib.sha256(input_text.encode('utf-8')).hexdigest(),
        **captured,
    }
    file_ops.create_directory(str(destination))
    if not safe_write_file(str(destination / 'expected.json'), evidence, 'released migration baseline', file_ops):
        raise RuntimeError('Could not write baseline evidence')
    print(f'Frozen {revision}: {destination / "expected.json"}')


if __name__ == '__main__':
    if len(sys.argv) in (3, 5) and sys.argv[1] == '--worker':
        sys.path.insert(0, sys.argv[2])
        inputs = json.load(sys.stdin)
        result = (capture_validation(inputs, sys.argv[4]) if len(sys.argv) == 5
                  else capture(inputs, Path(sys.argv[2])))
        print(json.dumps(result, ensure_ascii=False))
    else:
        main()
