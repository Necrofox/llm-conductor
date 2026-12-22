"""Differential checks against the independently captured released packages."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import tomllib
from collections import Counter
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import Path
from types import SimpleNamespace

import pytest

from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import migration_snapshot
from llm_conductor.exceptions import ConfigValidationError, ProgressError, TargetError
from llm_conductor.source_contracts import (
    configuration_114,
    configuration_115,
    manifest_114,
    manifest_115,
    schema_114,
    schema_115,
)
from llm_conductor.source_contracts.cache import (
    cache_filename,
    decode_released_value,
    owns_review_cache_entry,
    provable_cache_text,
    released_cache_entry,
)
from llm_conductor.source_contracts.content import ContentRules
from llm_conductor.source_contracts.context import (
    HintType,
    KeyPath,
    LinguisticContext,
    LinguisticHint,
    compile_context_rules,
    compile_leaf_context,
)
from llm_conductor.source_contracts.glossary_cache import GlossaryPatternCache
from llm_conductor.source_contracts.identity import (
    SourceRequestIdentity,
    leaf_input_digest,
)
from llm_conductor.source_contracts.masking import mask_tags, unmask_tags
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.source_contracts.recovery import (
    pending_migration,
    recover_migrations,
)
from llm_conductor.source_contracts.request import assemble_leaf_request
from llm_conductor.source_contracts.state import read_progress
from llm_conductor.source_contracts.tag_nesting import TagNestingRules
from llm_conductor.source_contracts.validation import validate_model_reply

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'migration'
LOGGER = logging.getLogger('source-contracts')
LOGGER.disabled = True
IO = FileOperations()


def read_json(path):
    return IO.read_json(str(path))


def read_jsonl(path):
    return [json.loads(line) for line in IO.read_text_with_retry(str(path)).splitlines()]


def plain(value):
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {f.name: plain(getattr(value, f.name)) for f in fields(value) if f.init}
    if isinstance(value, Mapping):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(item) for item in value]
    return value


def tree_for(path, value):
    for part in reversed(path):
        value = [None] * part + [value] if type(part) is int else {part: value}
    return value


@pytest.fixture(scope='module')
def prompt_matrix():
    path = FIXTURES / 'v1_1_5'
    inputs = read_jsonl(path / 'prompt-inputs.jsonl')
    expected = read_jsonl(path / 'prompt-expected.jsonl')
    provenance = read_json(path / 'provenance.json')
    assert provenance['source_commit'] == '25fee4473427086391c1b3ac7545373d00e80d9a'
    for filename, key in (('prompt-inputs.jsonl', 'prompt_inputs_sha256'),
                          ('configuration-inputs.json', 'configuration_inputs_sha256')):
        normalized = IO.read_text_with_retry(str(path / filename))
        assert hashlib.sha256(normalized.encode('utf-8')).hexdigest() == provenance[key]
    assert len(inputs) == len(expected) == 2960
    assert len({case['id'] for case in inputs}) == len(inputs)
    assert [case['id'] for case in inputs] == [case['id'] for case in expected]
    assert Counter(case['suite'] for case in inputs) == {
        'baseline': 92, 'conditional': 108, 'original_note': 168,
        'data_markers': 544, 'inheritance': 128, 'keyword_anchors': 1920}
    assert sum(case['stage_identity'] is None for case in expected) == 140
    return tuple(zip(inputs, expected))


def request_config(cached=False):
    return SimpleNamespace(glossary_patterns_cache=GlossaryPatternCache() if cached else None, logger=LOGGER,
                           validation=SimpleNamespace(allowed_scripts=()), is_debug_mode=False)


@pytest.mark.parametrize('suite', [
    'baseline', 'conditional', 'original_note', 'data_markers', 'inheritance', 'keyword_anchors'])
def test_frozen_v115_prompt_matrix(prompt_matrix, suite):
    config = request_config()
    identity = SourceRequestIdentity()
    for case, expected in prompt_matrix:
        if case['suite'] != suite:
            continue
        runtime = case['runtime']
        path = KeyPath(tuple(case['key_path']))
        refine = case['stage'] == 'refine'
        if case['source_hints'] is not None:
            hints = tuple(LinguisticHint(**dict(h, hint_type=HintType(h['hint_type'])))
                          for h in case['source_hints'])
            analyzer = SimpleNamespace(analyze=lambda *_, hints=hints: hints)
        else:
            catalog = case['context_catalog']
            rules = (compile_leaf_context(tuple(catalog['exact']), catalog['templates'])
                     + compile_context_rules(tuple(catalog['rows']), catalog['templates']))
            analyzer = LinguisticContext(config, rules)
        content = ContentRules(**case['content'])
        request = assemble_leaf_request(
            value=case['input_text'], path=path, is_verification=refine,
            original_data=case['original_text'], glossary=dict(case['glossary']),
            runtime_config=runtime, rules=content, context_analyzer=analyzer,
            cache_manager=identity, config=config)
        assert plain(request) == expected['request'], case['id']
        assert build_model_payload(request.masked_text, dict(runtime, prompt=request.request_prompt)) == expected['payload'], case['id']
        assert leaf_input_digest(case['input_text']) == expected['leaf_input_digest']
        original = case['original_text'] if refine else case['input_text']
        if not isinstance(original, str):
            assert expected['stage_identity'] is None
            continue
        digest, stage, components = identity.stage(
            dict(runtime, processing=content), tree_for(case['key_path'], original),
            'verification' if refine else 'translation')
        assert {'source_digest': digest, 'run_fingerprint': stage, 'components': components} == expected['stage_identity'], case['id']


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai', 'normalized_api'])
def test_frozen_v115_effective_configuration(name):
    root = FIXTURES / 'v1_1_5'
    inputs = read_json(root / 'configuration-inputs.json')['configs'][name]
    evidence = read_json(root / 'configuration-expected.json')
    llm, conductor = inputs.get('llm', {}), inputs.get('conductor', {})
    if inputs.get('use_init_templates'):
        llm = tomllib.loads(evidence['schemas']['llm.toml']['template'])
        conductor = tomllib.loads(evidence['schemas']['conductor.toml']['template'])
    data = configuration_115.ConfigData.from_toml(llm, conductor, environ=inputs['environ'])
    reference = evidence['configs'][name]
    assert plain(data) == reference['effective']
    factory = configuration_115.RuntimeConfigFactory(data)
    for stage in ('translation', 'verification'):
        assert plain(factory._build(getattr(data, stage))) == reference['runtime'][stage]
        message = reference['readiness'][stage]
        if message is None:
            assert plain(factory.get_stage_config(stage)) == reference['runtime'][stage]
        else:
            with pytest.raises(ConfigValidationError) as caught:
                factory.get_stage_config(stage)
            assert str(caught.value) == message


@pytest.mark.parametrize('release, schemas, configuration, manifest', [
    ('v1_1_4', schema_114, configuration_114, manifest_114),
    ('v1_1_5', schema_115, configuration_115, manifest_115),
])
def test_frozen_declarations_and_rejections(release, schemas, configuration, manifest, tmp_path):
    path = FIXTURES / release
    old = release == 'v1_1_4'
    inputs = read_json(path / ('inputs.json' if old else 'configuration-inputs.json'))
    evidence = read_json(path / ('expected.json' if old else 'configuration-expected.json'))
    for schema in (schemas.LLM_SCHEMA, schemas.CONDUCTOR_SCHEMA, schemas.CONTEXT_SCHEMA):
        captured = evidence['schemas'][schema.file_name]
        for field in ('sections', 'arrays', 'maps'):
            assert plain(getattr(schema, field)) == captured[field], (release, schema.file_name, field)
    for name, case in inputs['invalid_configs'].items():
        with pytest.raises(ConfigValidationError) as caught:
            configuration.ConfigData.from_toml(case.get('llm', {}), case.get('conductor', {}), environ={})
        assert str(caught.value) == evidence['invalid_configs'][name]
    app, work = tmp_path / 'app', tmp_path / 'work'
    parser = manifest.RunManifestParser(str(work / 'run.toml'), str(app), IO, LOGGER)

    def normalize(value):
        if isinstance(value, str):
            return value.replace(str(app), '$APP').replace(str(work), '$WORK').replace('\\', '/')
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        return value

    for name, text in inputs['manifests'].items():
        assert normalize(plain(parser.parse_text(text))) == evidence['manifests'][name]
    for name, text in inputs['invalid_manifests'].items():
        with pytest.raises(TargetError) as caught:
            parser.parse_text(text)
        assert normalize(str(caught.value)) == evidence['invalid_manifests'][name]


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
def test_frozen_v114_effective_configuration_and_keys(name):
    root = FIXTURES / 'v1_1_4'
    inputs = read_json(root / 'inputs.json')
    evidence = read_json(root / 'expected.json')
    config_input = inputs['configs'][name]
    llm, conductor = config_input.get('llm', {}), config_input.get('conductor', {})
    if config_input.get('use_init_templates'):
        llm = tomllib.loads(evidence['schemas']['llm.toml']['template'])
        conductor = tomllib.loads(evidence['schemas']['conductor.toml']['template'])
    data = configuration_114.ConfigData.from_toml(llm, conductor, environ=config_input['environ'])
    reference = evidence['configs'][name]
    assert plain(data) == reference['effective']
    factory = configuration_114.RuntimeConfigFactory(data)
    leaf = inputs['leaf']
    config = request_config()
    rows, templates = schema_114.CONTEXT_SCHEMA.resolve_catalog(leaf['context'])
    analyzer = LinguisticContext(config, compile_context_rules(rows, templates))
    for mode in ('style', 'strict', 'verification'):
        refine = mode == 'verification'
        runtime = (factory.get_verification_config() if refine
                   else factory.get_translation_config_for_mode(mode))
        captured = reference['requests'][mode]
        assert plain(runtime) == captured['runtime']
        request = assemble_leaf_request(
            value=leaf['draft'] if refine else leaf['original'], path=KeyPath(tuple(leaf['path'])),
            is_verification=refine, original_data=leaf['original'] if refine else None,
            glossary=leaf['glossary'], runtime_config=runtime, rules=data.processing,
            context_analyzer=analyzer, cache_manager=SourceRequestIdentity(mode), config=config)
        assert plain(request) == captured['request']
        assert build_model_payload(request.masked_text, dict(runtime, prompt=request.request_prompt)) == captured['payload']


@pytest.mark.parametrize('release', ['v1_1_4', 'v1_1_5'])
def test_frozen_accepted_state_reader(release, tmp_path):
    evidence = read_json(FIXTURES / release / 'accepted' / 'state.json')
    for name, scenario in evidence['scenarios'].items():
        work = tmp_path / name
        IO.create_directory(str(work))
        path = work / 'progress.sqlite'
        db = IO.open_sqlite(str(path))
        try:
            db.executescript(scenario['sql'])
            expected_revisions = {(row[0], row[1], row[2]): row[3] for row in db.execute(
                'SELECT relative_path, stage, leaf_path, revision FROM leaf_revision')}
            expected_metadata = dict(db.execute('SELECT key, value FROM meta'))
        finally:
            db.close()
        before = IO.file_digest(str(path))
        frozen = read_progress(str(work), IO)
        assert len(frozen.leaves) == scenario['accepted_count']
        old_fields = plain(frozen)
        assert old_fields.pop('revisions') == expected_revisions, name
        assert old_fields.pop('metadata') == expected_metadata, name
        assert old_fields == plain(migration_snapshot(str(work), IO)), name
        if name == 'empty':
            accepted = {(row.relative_path, row.stage, row.leaf_path) for row in frozen.leaves}
            assert set(frozen.revisions) - accepted == {
                ('one.json', 'redacted', '["a"]'), ('one.json', 'redacted', '["b"]')}
        assert_accepted_source_identities(release, work, scenario, frozen)
        assert IO.file_digest(str(path)) == before
        if name == 'deferred_undo':
            assert frozen.journal is None
            assert len(frozen.cache_writes) == 1
            assert frozen.cache_writes[0].revoked and frozen.cache_writes[0].confirmed


def assert_accepted_source_identities(release, work, scenario, snapshot):
    """Reconstruct every stored request from actual released CLI work inputs."""
    legacy = release == 'v1_1_4'
    config_module = configuration_114 if legacy else configuration_115
    manifest_module = manifest_114 if legacy else manifest_115
    schema_module = schema_114 if legacy else schema_115
    files = scenario['files']
    conductor = tomllib.loads(files['conductor.toml'])
    settings = manifest_module.RunManifestParser(
        str(work / 'job.toml'), str(work), IO, LOGGER).parse_text(files['job.toml'])
    entries = {entry.relative_path: entry for entry in settings.targets}
    accepted = {(row.relative_path, row.stage, row.leaf_path): row for row in snapshot.leaves}
    context = ()
    if 'context.toml' in files:
        catalog = tomllib.loads(files['context.toml'])
        rows, templates = schema_module.CONTEXT_SCHEMA.resolve_catalog(catalog)
        context = (compile_leaf_context(schema_module.CONTEXT_SCHEMA.resolve_leaves(catalog), templates)
                   + compile_context_rules(rows, templates))
    glossary = json.loads(files.get('glossary.json', '{}'))

    def at_path(tree, segments):
        for segment in segments:
            tree = tree[segment]
        return tree

    for header in snapshot.headers.values():
        entry = entries[header.relative_path]
        profile = tomllib.loads(files[Path(entry.llm_config).name])
        config = config_module.ConfigData.from_toml(profile, conductor, environ={})
        factory = config_module.RuntimeConfigFactory(config)
        refine = header.operation == 'verification'
        if legacy:
            mode = 'verification' if refine else ('strict' if entry.strict else 'style')
            runtime = factory.get_verification_config() if refine else factory.get_translation_config_for_mode(mode)
        else:
            mode = None
            runtime = factory.get_stage_config(header.operation)
        identity = SourceRequestIdentity(mode)
        tree = json.loads(files[header.relative_path])
        digest, stage, components = identity.stage(runtime, tree, header.operation)
        assert (digest, stage) == (header.source_digest, header.run_fingerprint)
        assert components == json.loads(header.components_json)
        services = SimpleNamespace(glossary_patterns_cache=None, logger=LOGGER,
                                   validation=config.validation, is_debug_mode=False)
        for row in snapshot.leaves:
            if (row.relative_path, row.stage) != (header.relative_path, header.stage):
                continue
            segments = json.loads(row.leaf_path)
            original = at_path(tree, segments)
            if not refine:
                value = original
            elif row.input_kind == 'frozen_draft':
                value = at_path(json.loads(files[Path(entry.draft).name]), segments)
            else:
                value = accepted[row.relative_path, 'translated', row.leaf_path].value
            request = assemble_leaf_request(
                value=value, path=KeyPath(tuple(segments)), is_verification=refine,
                original_data=original if refine else None, glossary=glossary, runtime_config=runtime,
                rules=config.processing, context_analyzer=LinguisticContext(services, context),
                cache_manager=identity, config=services)
            assert request.cache_key == row.cache_key
            assert leaf_input_digest(value) == row.input_digest
            if row.fingerprints_json:
                assert request.fingerprints == json.loads(row.fingerprints_json)


def test_frozen_progress_reader_rejects_unsupported_version(tmp_path):
    path = tmp_path / 'progress.sqlite'
    db = IO.open_sqlite(str(path))
    try:
        db.execute('PRAGMA user_version=10')
    finally:
        db.close()
    before = IO.file_digest(str(path))
    with pytest.raises(ProgressError, match='old database schema'):
        read_progress(str(tmp_path), IO)
    assert IO.file_digest(str(path)) == before


@pytest.mark.parametrize('release', ['v1_1_4', 'v1_1_5'])
@pytest.mark.parametrize('damage', ['meta_view', 'missing_allocator', 'low_revision', 'high_revision', 'missing_generation'])
def test_frozen_progress_reader_rejects_damaged_released_schema(tmp_path, release, damage):
    scenario = read_json(FIXTURES / release / 'accepted' / 'state.json')['scenarios']['style']
    path = tmp_path / 'progress.sqlite'
    db = IO.open_sqlite(str(path))
    try:
        db.executescript(scenario['sql'])
        if damage == 'meta_view':
            db.executescript('ALTER TABLE meta RENAME TO meta_saved; '
                             'CREATE VIEW meta AS SELECT key,value FROM meta_saved;')
        elif damage == 'missing_allocator':
            db.execute('DELETE FROM leaf_revision')
        elif damage == 'low_revision':
            db.execute('UPDATE leaf_revision SET revision=0')
        elif damage == 'high_revision':
            db.execute('UPDATE leaf_revision SET revision=revision+1')
        else:
            db.execute('DELETE FROM stage_generation')
        db.commit()
    finally:
        db.close()
    before = IO.file_digest(str(path))
    with pytest.raises(ProgressError, match='missing its tables|invalid revision or generation allocator'):
        read_progress(str(tmp_path), IO)
    assert IO.file_digest(str(path)) == before


def test_frozen_cache_decode_and_ownership():
    fixtures = read_json(FIXTURES / 'cache-inputs.json')
    for row in fixtures['cases']:
        entry = row['entry']
        before = plain(entry)
        loaded = released_cache_entry(entry, row['version'], row['now'], row['expiry_days'])
        assert (loaded is not None) == row['loaded'], row['id']
        if loaded is not None:
            assert decode_released_value(loaded['value'], row['input_text']) == row['decoded'], row['id']
        assert provable_cache_text(entry, row['version'], row['now'], row['expiry_days']) == row['proof_text'], row['id']
        assert entry == before, row['id']
    for row in fixtures['ownership']:
        assert owns_review_cache_entry(row['entry'], row['operation_id'], confirmed=row['confirmed']) == row['owned']
    with pytest.raises(ProgressError, match='unsupported source cache operation'):
        cache_filename('../outside')


@pytest.mark.parametrize('release,version', [('v1_1_4', 5), ('v1_1_5', 6)])
def test_frozen_cache_reads_actual_released_entries(release, version):
    evidence = read_json(FIXTURES / release / 'accepted' / 'state.json')
    count = 0
    for scenario in evidence['scenarios'].values():
        for operation in ('translation', 'verification'):
            filename = 'cache/' + cache_filename(operation)
            if filename not in scenario['files']:
                continue
            entries = json.loads(scenario['files'][filename])
            for entry in entries.values():
                if entry['cache_key_version'] != version:
                    continue
                assert released_cache_entry(entry, version, evidence['timestamp'], 30) == entry
                assert provable_cache_text(entry, version, evidence['timestamp'], 30) == entry['value']
                count += 1
    assert count > 0


def test_frozen_cache_late_source_revocation_evidence():
    native = read_json(FIXTURES.parent / 'contracts' / 'v10' / 'cache-obligations.json')['late_source']
    scenario = read_json(FIXTURES / 'v1_1_5' / 'accepted' / 'state.json')['scenarios'][native['released_scenario']]
    entry = json.loads(scenario['files'][native['source_cache_file']])[native['registration']['address']['request_key']]
    assert entry == native['archived_entry']
    assert native['undo_reset'] and not native['selected_cache']
    for obligation in (native['registration'], native['after_cleanup']):
        owned = owns_review_cache_entry(entry, obligation['operation_id'], confirmed=obligation['confirmed'])
        assert (not (obligation['revoked'] and owned)) == native['late_seed_allowed']


@pytest.mark.parametrize('schema', [schema_114, schema_115])
def test_source_context_migration_examples(schema):
    cases = read_json(FIXTURES.parent / 'contracts' / 'v10' / 'context-cases.json')['cases']
    for case in cases:
        rows, templates = schema.CONTEXT_SCHEMA.resolve_catalog(case['source'])
        rule, = compile_context_rules(rows, templates)
        assert rule.pattern.pattern == case['effective_pattern'], case['id']
        assert rule.text == case['effective_text'], case['id']
        assert rule.matches(KeyPath((case['match_subject'],))), case['id']


@pytest.mark.parametrize('cached', [False, True])
def test_frozen_prefix_base_changed_text_and_order_cases(cached):
    root = FIXTURES / 'v1_1_5'
    inputs = read_jsonl(root / 'prefix-inputs.jsonl')
    expected = read_jsonl(root / 'prefix-expected.jsonl')
    provenance = read_json(root / 'prefix-provenance.json')
    assert provenance['case_counts'] == {'prefix_base': 32, 'prefix_changed_draft': 48, 'glossary_order': 4}
    encoded = IO.read_text_with_retry(str(root / 'prefix-inputs.jsonl')).encode('utf-8')
    assert hashlib.sha256(encoded).hexdigest() == provenance['prompt_inputs_sha256']
    assert len(inputs) == len(expected) == 84
    bases = {case['id']: row for case, row in zip(inputs, expected) if case['variant'] == 'base'}
    reordered = {}
    services = request_config(cached)
    for case, row in zip(inputs, expected):
        assert case['id'] == row['id']
        hints = tuple(LinguisticHint(**dict(h, hint_type=HintType(h['hint_type'])))
                      for h in case['source_hints'])
        request = assemble_leaf_request(
            value=case['input_text'], path=KeyPath(tuple(case['key_path'])),
            is_verification=case['stage'] == 'refine', original_data=case['original_text'],
            glossary=dict(case['glossary']), runtime_config=case['runtime'],
            rules=ContentRules(**case['content']),
            context_analyzer=SimpleNamespace(analyze=lambda *_, hints=hints: hints),
            cache_manager=SourceRequestIdentity(), config=services)
        assert plain(request) == row['request'], case['id']
        payload = build_model_payload(request.masked_text, dict(case['runtime'], prompt=request.request_prompt))
        assert payload == row['payload'], case['id']
        if case['variant'] == 'changed':
            base = bases[case['id'].rsplit('-changed-', 1)[0]]
            assert request.request_prompt == base['request']['request_prompt']
            assert payload['messages'][-1]['content'] == base['request']['request_prompt'] + request.masked_text
            assert row['request']['cache_key'] != base['request']['cache_key']
        elif case['variant'] == 'order':
            reordered[case['id']] = request
    for protocol in ('ollama', 'openai'):
        left, right = reordered[f'order-0-{protocol}'], reordered[f'order-1-{protocol}']
        assert left.request_prompt != right.request_prompt
        assert left.cache_key != right.cache_key


@pytest.mark.parametrize('release', ['v1_1_4', 'v1_1_5'])
def test_source_validation_matches_released_oracle(release):
    path = FIXTURES / 'validation-inputs.json'
    inputs = read_json(path)
    evidence = read_json(FIXTURES / release / 'validation-expected.json')
    normalized = IO.read_text_with_retry(str(path))
    assert hashlib.sha256(normalized.encode('utf-8')).hexdigest() == evidence['inputs_sha256']
    for case in inputs:
        content = ContentRules(mask_pattern=case['protect_pattern'])
        policy = SimpleNamespace(**case['validation'])
        config = SimpleNamespace(processing=content, validation=policy, logger=LOGGER,
                                 is_debug_mode=False, max_error_display=10)
        masked, marker_map = mask_tags(case['input_text'], content)
        restored = unmask_tags(case['masked_reply'], marker_map, config, rules=content)
        problem = None
        nesting = TagNestingRules.from_config(policy) if release == 'v1_1_5' else None
        if nesting is not None:
            problem = nesting.problem(case['input_text'])
            nesting = nesting.for_input(case['input_text'], LOGGER, 'fixture')
        outcome = None
        if policy.enabled:
            outcome = validate_model_reply(case['input_text'], case['masked_reply'], restored.text,
                                           marker_map, restored.missing_markers, restored.orphaned_markers,
                                           case['glossary'], config, tag_nesting=nesting)
        assert {
            'eligible': content.accepts(case['input_text']), 'masked_text': masked, 'marker_map': marker_map,
            'restored': plain(restored._asdict()), 'nesting_problem': problem,
            'validation': plain(outcome._asdict()) if outcome is not None else None,
        } == evidence['validation'][case['id']], case['id']


@pytest.mark.parametrize('name', ['committed', 'pending'])
def test_frozen_released_recovery_journal(name, tmp_path):
    evidence = read_json(FIXTURES / 'v1_1_5' / 'accepted' / 'recovery.json')
    scenario = evidence['recovery'][name]
    journal_path = tmp_path / scenario['journal_path']

    def expand(value):
        if isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, str) and value.startswith('$WORK/'):
            return str(tmp_path / value.removeprefix('$WORK/'))
        return value

    for relative, encoded in scenario['bytes'].items():
        path = tmp_path / relative
        IO.create_directory(str(path.parent))
        data = bytes.fromhex(encoded)
        IO.write_binary_atomic(str(path), lambda name, data=data: Path(name).write_bytes(data))
    for relative, value in scenario['guards'].items():
        IO.write_json_atomic(str(tmp_path / relative), expand(value))
    journal = expand(scenario['journal'])
    IO.write_json_atomic(str(journal_path), journal)
    if name == 'pending':
        assert pending_migration(str(tmp_path), IO, LOGGER) == str(journal_path)
        assert recover_migrations(str(tmp_path), IO, LOGGER)
        assert IO.read_json(str(journal_path))['state'] == 'RESTORED'
        for item in journal['artifacts']:
            if item['before'] is None:
                assert not os.path.exists(item['path'])
            else:
                assert IO.file_digest(item['path']) == item['backup_digest']
    else:
        assert pending_migration(str(tmp_path), IO, LOGGER) is None
        assert not recover_migrations(str(tmp_path), IO, LOGGER)
        assert IO.read_json(str(journal_path))['state'] == 'COMMITTED'
        for item in journal['artifacts']:
            assert IO.file_digest(item['path']) == item['after']
    assert not pending_migration(str(tmp_path), IO, LOGGER)
    assert not any((tmp_path / relative).exists() for relative in scenario['guards'])
    assert not recover_migrations(str(tmp_path), IO, LOGGER)


def test_old_report_and_owner_evidence():
    for release, name in (('v1_1_4', 'extended-state.json'), ('v1_1_5', 'state.json')):
        scenarios = read_json(FIXTURES / release / 'accepted' / name)['scenarios']
        local = scenarios['style']['files']
        assert not any(path.endswith('.llmc.target') for path in local)
        assert scenarios['shared_owner']['files']['result/job.toml/.llmc.target'] == '$WORK/job.toml\n'
        assert json.loads(local['result/run_report.json'])['schema_version'] == 2
        assert json.loads(local['result/usage.json'])['schema_version'] == 1
        assert json.loads(local['cache/progress_state.json'])['schema_version'] == 1
        assert json.loads(local['result/leaves/one.json'])['schema_version'] == 2
