"""Verify the migration projection against the frozen 1.1.5 settings and request builders."""
import os
import tomllib
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from llm_conductor import toml_render
from llm_conductor.core.api_client import create_api_client
from llm_conductor.core.io import FileOperations
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.l10n.native_validation import LeafValidator, ResponsePolicy
from llm_conductor.migration_config import (
    convert_profile_release,
    project_configuration,
)
from llm_conductor.native_config import NativeConductor, NativeProfile
from llm_conductor.schema import NATIVE_CONDUCTOR_SCHEMA, PROFILE_SCHEMA
from llm_conductor.source_contracts import schema_115
from llm_conductor.source_contracts.masking import mask_tags as released_mask
from llm_conductor.source_contracts.provider import build_model_payload
from llm_conductor.source_contracts.tag_nesting import TagNestingRules
from llm_conductor.source_contracts.validation import validate_model_reply
from llm_conductor.toml_render import serialize_document
from llm_conductor.utils import mask_tags

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / 'tests/fixtures/migration/v1_1_5'
IO = FileOperations()
FIELD_MAP = IO.read_json(str(ROOT / 'doc/contracts/configuration-field-map.json'))
INPUTS = IO.read_json(str(RELEASE / 'configuration-inputs.json'))
EXPECTED = IO.read_json(str(RELEASE / 'configuration-expected.json'))
STAGES = [('translation', 'transform'), ('verification', 'refine')]
RENAMED = {'num_predict': 'max_output_tokens', 'num_ctx': 'context_window_tokens', 'stop': 'stop_sequences'}


def _flatten(table, prefix=''):
    for key, value in table.items():
        if isinstance(value, dict):
            yield from _flatten(value, prefix + key + '.')
        else:
            yield prefix + key, value


def _inputs(case):
    if case.get('use_init_templates'):
        return {name: tomllib.loads(EXPECTED['schemas'][name]['template']) for name in ('conductor.toml', 'llm.toml')}
    return {'conductor.toml': case.get('conductor', {}), 'llm.toml': case.get('llm', {})}


def _from_frozen_schema(documents):
    for name, document in documents.items():
        values = dict(_flatten(document))
        for section in EXPECTED['schemas'][name]['sections']:
            for item in section['settings']:
                path = '.'.join([*section['path'], item['key']])
                value = values.get(path, item['default'])
                if path.endswith('.api.type'):
                    value = value.lower()
                elif path == 'logging.level':
                    value = value.upper()
                elif path.endswith('.api.max_retries'):
                    value = max(1, value)
                elif path.endswith('.omit_parameters'):
                    value = [RENAMED.get(key, key) for key in value]
                elif item['kind'] == 'number':
                    value = float(value)
                yield (name, path), value


def test_projection_accounts_for_each_declared_field():
    def fields(*schemas):
        return {(schema.file_name, '.'.join((*section.path, setting.key)))
                for schema in schemas for section in schema.sections for setting in section.settings}

    rows = FIELD_MAP['mappings']
    assert fields(schema_115.CONDUCTOR_SCHEMA, schema_115.LLM_SCHEMA) == {
        (row['source_file'], row['source_field']) for row in rows}
    derived = {('profile.toml', field) for field in FIELD_MAP['derived_source_policy']}
    versions = {('profile.toml', 'schema_version'), ('conductor.toml', 'schema_version')}
    assert fields(NATIVE_CONDUCTOR_SCHEMA, PROFILE_SCHEMA) == {
        (row['target_file'], row['target_field']) for row in rows} | derived | versions


@pytest.mark.parametrize('name', INPUTS['configs'])
def test_all_frozen_fields_and_derived_settings(tmp_path, name):
    case = INPUTS['configs'][name]
    documents = _inputs(case)
    path = str(tmp_path / 'conductor.toml')
    projection = project_configuration(documents['conductor.toml'], documents['llm.toml'], path, case['environ'])
    config_bytes, config = serialize_document(projection.conductor)
    model_bytes, model = serialize_document(projection.profile)
    for secret in case['environ'].values():
        if secret.strip():
            assert secret.encode() not in config_bytes + model_bytes
    rows = FIELD_MAP['mappings']
    assert len(rows) == 99
    assert Counter((r['source_file'], r['target_file']) for r in rows) == {
        ('conductor.toml', 'conductor.toml'): 22, ('conductor.toml', 'profile.toml'): 6,
        ('llm.toml', 'profile.toml'): 71,
    }
    original = dict(_from_frozen_schema(documents))
    assert {(r['source_file'], r['source_field']) for r in rows} == original.keys()
    assert len({(r['target_file'], r['target_field']) for r in rows}) == 99
    actual = {'conductor.toml': dict(_flatten(config)), 'profile.toml': dict(_flatten(model))}
    for row in rows:
        source = row['source_file'], row['source_field']
        value = actual[row['target_file']].pop(row['target_field'])
        assert type(value) is type(original[source]) and value == original[source], source
    assert actual == {'conductor.toml': {'schema_version': 10},
                      'profile.toml': {'schema_version': 10, **FIELD_MAP['derived_source_policy']}}
    expected = EXPECTED['configs'][name]
    settings = NativeConductor.from_toml(config, path)
    for key in ('log_dir', 'cache_dir'):
        assert getattr(settings, key) == os.path.abspath(tmp_path / expected['effective'][key])
    assert settings.large_file_threshold_mib == expected['effective']['limits']['large_file_threshold_mb']
    active = NativeProfile.from_toml(model, environ=case['environ'])
    for operation, stage_name in STAGES:
        stage = active.stages[stage_name]
        released = expected['effective'][operation]
        assert (stage.api.protocol, stage.api.api_key) == (released['api']['api_type'], released['api']['api_key'])
        assert (stage.system, stage.user) == (released['api']['system_prompt'], released['user_prompt'])
        for protocol in ('ollama', 'openai'):
            # Select each table in turn, including the one inactive in this fixture.
            selected = replace(stage, api=replace(stage.api, protocol=protocol))
            runtime = {**expected['runtime'][operation], **released[protocol], 'api_type': protocol}
            payload = create_api_client(protocol).build_request_payload(
                selected.api.model, selected.user + 'sample', selected.system, selected.transport_sampling())
            assert payload == build_model_payload('sample', runtime), (operation, protocol)


@pytest.mark.parametrize('case', INPUTS['invalid_configs'].values(), ids=INPUTS['invalid_configs'].keys())
def test_reject_invalid_released_settings(tmp_path, case):
    with pytest.raises(ConfigValidationError):
        project_configuration(case.get('conductor', {}), case.get('llm', {}), str(tmp_path / 'conductor.toml'), {})


def _ready(llm=None):
    return {**(llm or {}), **{operation: {'prompts': {'system': 'A complete task.'}} for operation, _ in STAGES}}


@pytest.mark.parametrize('attempts,seconds', [(-3, 0), (0, 7), (4, None)])
def test_api_overrides_and_heartbeat(tmp_path, attempts, seconds):
    llm = _ready()
    config = {} if seconds is None else {'heartbeat': {'interval_sec': seconds}}
    for operation, _ in STAGES:
        llm[operation]['api'] = {'type': 'OPENAI', 'key_env': 'EMPTY', 'max_retries': attempts}
        llm[operation]['sampling'] = {'openai': {'omit_parameters': ['num_ctx', 'stop', 'num_predict']}}
    path = str(tmp_path / 'conductor.toml')
    converted = convert_profile_release(config, llm, path, {'EMPTY': ''})
    conductor, profile = converted.conductor, converted.profile
    assert tomllib.loads(conductor.decode())['heartbeat']['interval_seconds'] == (5 if seconds is None else seconds)
    active = NativeProfile.from_toml(tomllib.loads(profile.decode()), environ={})
    for stage in active.stages.values():
        assert stage.api.api_key is None and stage.api.api_key_env == 'EMPTY'
        assert stage.api.max_attempts == max(1, attempts)
        assert tuple(stage.sampling['omit_parameters']) == ('context_window_tokens', 'stop_sequences', 'max_output_tokens')
        assert {'num_ctx', 'num_predict', 'stop'}.isdisjoint(stage.transport_sampling())


@pytest.mark.parametrize('processing', [
    {}, {'required_content_pattern': '', 'mask_pattern': ''},
    {'required_content_pattern': ' ', 'mask_pattern': '  '},
    {'required_content_pattern': r'\p{Cyrillic}', 'mask_pattern': r'\[\d+\]|<[^>]+>'},
])
def test_content_selection_and_masks(tmp_path, processing):
    projected = project_configuration({}, _ready({'processing': processing}), str(tmp_path / 'conductor.toml'), {})
    old = projected.source.processing
    new = NativeProfile.from_toml(projected.profile, environ={}).content
    assert new.identity == old.identity
    for text in ('', '   ', '42', 'x  y', 'a b', '<b>', 'x{0}\ny', '[42] кириллица', '🪶'):
        assert new.accepts(text) == old.accepts(text)
        assert mask_tags(text, new) == released_mask(text, old)


@pytest.mark.parametrize('enabled,scripts,latin', [(True, [], 'warn'), (True, ['cyrillic'], 'reject'),
                                                  (False, [], 'reject')])
def test_validation_policy_on_control_answers(tmp_path, enabled, scripts, latin):
    config = {'validation': {'enabled': enabled, 'latin_text_policy': latin, 'max_length_ratio': 2.0,
                             'max_length_slack': 1, 'check_tag_nesting': True, 'void_tags': ['br']}}
    llm = _ready({'validation': {'allowed_scripts': scripts}, 'processing': {'mask_pattern': ''}})
    path = str(tmp_path / 'conductor.toml')
    source = project_configuration(config, llm, path, {}).source
    data = convert_profile_release(config, llm, path, {}).profile
    active = NativeProfile.from_toml(tomllib.loads(data.decode()), environ={})
    glossary = NativeGlossary.compile(None)
    policy = ResponsePolicy.resolve(active.validation, active.content, glossary)
    assert policy.scripts == tuple(scripts) and policy.length == (2.0, 1)
    for stage in active.stages.values():
        request = prepare_native_request(
            stage=stage, template=compile_prompt(stage.name, stage.system, stage.user), relative_path='file.json',
            path=KeyPath(('k',)), value='Hello', original=None, context=NativeContext.compile(None),
            glossary=glossary, rules=active.content)
        validator = LeafValidator(request, policy)
        for answer in ('Hello', 'World', 'Привет', '你好', 'H' * 11, 'H' * 12, '<br>Hello', '<b>Hello'):
            result = validator.raw(answer).result
            if enabled:
                previous = validate_model_reply('Hello', answer, answer, {}, [], [], {}, source,
                                                tag_nesting=TagNestingRules(frozenset({'br'})))
                assert (result.accepted, result.reason, bool(result.warning)) == (
                    previous.accepted, previous.reason, bool(previous.warning)), answer
            else:
                assert result.accepted and not result.warning


@pytest.mark.parametrize('value', [float('nan'), float('inf'), -float('inf'), None, object(), '\ud800'])
def test_unserializable_settings_are_rejected(value):
    with pytest.raises(ConfigValidationError):
        serialize_document({'value': value})


@pytest.mark.parametrize('change', ['true', '1.0'])
def test_round_trip_checks_nested_toml_types(monkeypatch, change):
    monkeypatch.setattr(toml_render, 'render_document', lambda _: f'[[rows]]\nitems = [{change}]')
    with pytest.raises(ConfigValidationError, match='changed'):
        serialize_document({'rows': [{'items': [1]}]})
