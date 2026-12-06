"""Single-profile wire contracts and projection of frozen released requests."""
import copy
import hashlib
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from llm_conductor.cli.init import TomlTemplateRenderer
from llm_conductor.config import Config, ConfigData, RuntimeConfigFactory
from llm_conductor.constants import LLM_CONFIG_FILENAME
from llm_conductor.core.api_client import build_model_payload
from llm_conductor.core.cache import build_sampling_identity
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.context import KeyPath, LinguisticContext, compile_context_rules
from llm_conductor.l10n.request import assemble_leaf_request
from llm_conductor.schema import CONTEXT_SCHEMA, LLM_SCHEMA
from tests.support import RecordingLogger, base_llm_doc


@pytest.mark.parametrize('operation', ['translation', 'verification'])
@pytest.mark.parametrize('transport', ['openai', 'ollama'])
def test_new_defaults_produce_the_specified_wire_sampling(operation, transport):
    document = base_llm_doc()
    document[operation]['api'].update(type=transport, key='synthetic-key')
    document[operation].pop('sampling')
    data = ConfigData.from_toml(document, {}, environ={})
    runtime = RuntimeConfigFactory(data).get_stage_config(operation)
    body = build_model_payload('Hello', runtime)
    if transport == 'openai':
        sampling = {key: value for key, value in body.items() if key not in ('model', 'messages', 'stream')}
        assert sampling == {'temperature': 0.1, 'max_tokens': 1024}
    else:
        assert body['options'] == {
            'temperature': 0.1, 'num_predict': 1024, 'top_p': 0.9,
            'top_k': 40, 'repeat_penalty': 1.05, 'num_ctx': 4096, 'stop': [],
        }


@pytest.mark.parametrize('operation', ['translation', 'verification'])
def test_excluded_controls_remain_available_and_can_be_enabled(operation):
    document = base_llm_doc()
    document[operation]['api'].update(type='openai', key='synthetic-key')
    document[operation]['sampling']['openai'].update(
        top_p=0.73, frequency_penalty=0.4, presence_penalty=-0.2, omit_parameters=[],
    )
    runtime = RuntimeConfigFactory(ConfigData.from_toml(document, {}, environ={})).get_stage_config(operation)
    body = build_model_payload('Hello', runtime)
    assert (body['top_p'], body['frequency_penalty'], body['presence_penalty']) == (0.73, 0.4, -0.2)


def test_inactive_sampling_and_profile_label_do_not_change_requests_or_keys():
    document = base_llm_doc()
    before = ConfigData.from_toml(document, {}, environ={})
    document['meta'] = {'name': 'Another label'}
    document['translation']['sampling']['openai'].update(temperature=1.3, num_predict=345)
    after = ConfigData.from_toml(document, {}, environ={})
    factory_before = RuntimeConfigFactory(before)
    factory_after = RuntimeConfigFactory(after)
    one = factory_before.get_stage_config('translation')
    two = factory_after.get_stage_config('translation')
    assert one == two
    assert build_sampling_identity(one) == build_sampling_identity(two)


@pytest.mark.parametrize('stage', ['translation', 'verification'])
@pytest.mark.parametrize('transport', ['openai', 'ollama'])
def test_both_stages_and_transports_offer_the_complete_sampling_surface(stage, transport):
    resolved = LLM_SCHEMA.resolve({})
    assert set(resolved[f'{stage}.sampling.{transport}']) == {
        'temperature', 'num_predict', 'num_ctx', 'top_p', 'top_k', 'repeat_penalty',
        'frequency_penalty', 'presence_penalty', 'stop', 'omit_parameters',
    }


@pytest.mark.parametrize('fragment', [
    {'translation': {'prompts': {'strict': 'secret-value', 'user': 'current'}}},
    {'translation': {'prompts': {'style': 'secret-value'}}},
    {'translation': {'sampling': {'strict': {}}}},
    {'translation': {'sampling': {'style': {}}}},
    {'translation': {'sampling': {'stop': ['secret-value']}}},
    {'verification': {'prompts': {'edit': 'secret-value'}}},
    {'verification': {'sampling': {'temperature': 0.2}}},
])
@pytest.mark.parametrize('source', [None, 'profiles/legacy.toml'])
def test_legacy_fields_are_rejected_without_printing_values(fragment, source):
    with pytest.raises(ConfigValidationError) as caught:
        ConfigData.from_toml(fragment, {}, environ={}, llm_source=source)
    message = str(caught.value)
    assert message.startswith(f'Invalid {source or LLM_CONFIG_FILENAME}: removed legacy settings: ')
    assert 'migration' in message
    assert 'secret-value' not in message


BASELINE = Path(__file__).resolve().parents[1] / 'fixtures' / 'migration' / 'v1_1_4'


def test_generated_example_is_neutral_and_explicit_example_is_ready():
    import tomllib

    examples = Path(__file__).resolve().parents[2] / 'examples'
    neutral = (examples / 'llm.example.toml').read_text(encoding='utf-8')
    assert neutral == TomlTemplateRenderer(LLM_SCHEMA).render()
    with pytest.raises(ConfigValidationError, match='SOURCE_LANGUAGE'):
        ConfigData.from_toml(tomllib.loads(neutral), {}, environ={}).require_ready()
    configured = (examples / 'llm.en-ru.example.toml').read_text(encoding='utf-8')
    ConfigData.from_toml(tomllib.loads(configured), {}, environ={}).require_ready()


@pytest.mark.parametrize('name', ['omitted', 'init', 'custom_ollama', 'custom_openai'])
@pytest.mark.parametrize('branch', ['style', 'strict', 'verification'])
def test_frozen_114_effective_requests_can_be_represented_without_payload_changes(name, branch):
    """Project resolved source evidence; this is not a configuration migrator."""
    expected = json.loads((BASELINE / 'expected.json').read_text(encoding='utf-8'))
    inputs_bytes = (BASELINE / 'inputs.json').read_bytes()
    assert hashlib.sha256(inputs_bytes).hexdigest() == expected['inputs_sha256']
    leaf = json.loads(inputs_bytes)['leaf']
    source = expected['configs'][name]
    document = {'processing': source['effective']['processing'],
                'validation': {'allowed_scripts': source['effective']['validation']['allowed_scripts']}}
    for operation in ('translation', 'verification'):
        selected = 'verification' if operation == 'verification' else ('style' if branch == 'verification' else branch)
        old = source['requests'][selected]['runtime']
        endpoint = copy.deepcopy(source['effective'][f'{operation}_api'])
        endpoint['type'] = endpoint.pop('api_type')
        endpoint['key'] = endpoint.pop('api_key') or ''
        endpoint['key_env'] = ''
        endpoint.pop('system_prompt')
        sampling = {key: copy.deepcopy(old[key]) for key in (
            'num_predict', 'num_ctx', 'top_p', 'top_k', 'repeat_penalty',
            'frequency_penalty', 'presence_penalty', 'stop', 'omit_parameters',
        )}
        sampling['temperature'] = old['temp']
        document[operation] = {
            'api': endpoint, 'prompts': {'system': old['system_prompt'], 'user': old['prompt']},
            'sampling': {'openai': copy.deepcopy(sampling), 'ollama': copy.deepcopy(sampling)},
        }
    data = ConfigData.from_toml(document, {}, environ={})
    config = Config(data, RecordingLogger())
    operation = 'verification' if branch == 'verification' else 'translation'
    runtime = config.get_stage_config(operation)
    reference = source['requests'][branch]
    resolved_runtime = dict(
        runtime,
        allowed_scripts=list(runtime['allowed_scripts']),
        processing=dict(zip(('required_content_pattern', 'mask_pattern'), data.processing.identity)),
    )
    assert resolved_runtime == reference['runtime']
    rows, templates = CONTEXT_SCHEMA.resolve_catalog(leaf['context'])
    request = assemble_leaf_request(
        value=leaf['draft'] if operation == 'verification' else leaf['original'],
        path=KeyPath(tuple(leaf['path'])), is_verification=operation == 'verification',
        original_data=leaf['original'] if operation == 'verification' else None,
        glossary=leaf['glossary'], runtime_config=runtime, rules=data.processing,
        context_analyzer=LinguisticContext(config, compile_context_rules(rows, templates)),
        cache_manager=config.cache_manager, config=config,
    )
    payload_config = dict(runtime, prompt=request.request_prompt)
    assert build_model_payload(request.masked_text, payload_config) == reference['payload']
    assert build_sampling_identity(runtime) == reference['sampling_identity']
    actual = asdict(request)
    assert actual.pop('cache_key') != reference['request']['cache_key']
    assert 'mode' not in actual.pop('fingerprints')
    comparable = {key: value for key, value in reference['request'].items() if key not in ('cache_key', 'fingerprints')}
    assert json.loads(json.dumps(actual, default=lambda value: value.value)) == comparable
