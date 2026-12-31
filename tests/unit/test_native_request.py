"""Native context, prepared string values and exact provider requests."""
import json
from pathlib import Path

import pytest

from llm_conductor.core.native_identity import domain_digest
from llm_conductor.exceptions import ConfigValidationError, TargetError
from llm_conductor.l10n.content import ContentRules
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import (
    NativeGlossary,
    content_digest,
    prepare_native_request,
)
from llm_conductor.native_config import NativeProfile, resolve_context


def make_context(*, rules=(), overrides=(), inherited_prefix='', templates=None):
    return NativeContext.compile(resolve_context({'schema_version': 10, 'rules': list(rules),
                                                 'overrides': list(overrides), 'inherited_prefix': inherited_prefix,
                                                 'templates': templates or {}}, 'synthetic context'))


def rule(name, pattern, slot, text, priority=10, match_on='key'):
    return {'name': name, 'pattern': pattern, 'slot': slot, 'text': text, 'priority': priority, 'match_on': match_on}


def test_native_context_priorities_inherited_prefix_and_typed_paths():
    context = make_context(
        rules=[rule('parent', '^items$', 'parent', ' Prefix: parent\r\n'),
               rule('first', r'items\[0\]', 'local', 'first', 5, 'path'),
               rule('later', r'items\[0\]', 'local', 'later', 100, 'path'),
               rule('last', '^items$', 'same', 'same', 10)],
        overrides=[{'key_path': ['items', 0], 'slot': 'exact', 'text': ' exact ', 'priority': 5},
                   {'key_path': ['items', '0'], 'slot': 'exact', 'text': 'wrong index', 'priority': 50},
                   {'key_path': ['items'], 'slot': 'parent', 'text': 'ancestor override', 'priority': 100}],
        inherited_prefix='Prefix: ',
    )
    selected = context.select(KeyPath(('items', 0)))
    assert [(hint.slot, hint.instruction, hint.origin, hint.priority) for hint in selected] == [
        ('exact', ' exact ', 'exact', 5), ('local', 'first', 'rule', 5),
        ('parent', 'Prefix:  Prefix: parent\r\n', 'inherited', 5),
        ('same', 'Prefix: same', 'inherited', 5),
    ]
    assert selected[2].parent_path == '["items"]'
    assert selected[2].confidence == pytest.approx(0.8)


def test_context_template_value_is_single_pass_and_raw():
    catalog = {'schema_version': 10, 'templates': {'note': {'text': ' {value}\n{value} '}},
               'rules': [{'name': 'r', 'slot': 's', 'match_on': 'key', 'template': 'note',
                          'value': '{value}{TEXT}'}]}
    selection = NativeContext.compile(resolve_context(catalog, 'test')).select(KeyPath(('a',)))
    assert selection[0].instruction == ' {value}{TEXT}\n{value}{TEXT} '
    catalog['templates']['note']['text'] = '{value}'
    catalog['rules'][0]['value'] = ' '
    with pytest.raises(ConfigValidationError, match='blank effective text'):
        resolve_context(catalog, 'test')


def test_context_digest_preserves_absence_and_raw_material():
    context = make_context(rules=[rule('r', 'x', 'slot', ' text ', 0)], inherited_prefix='\n')
    assert context.digest == domain_digest('context', {'inherited_prefix': '\n', 'overrides': [], 'templates': {},
                                                        'rules': [{'name': 'r', 'match_on': 'key', 'pattern': 'x',
                                                                   'slot': 'slot', 'priority': 0, 'text': ' text '}]})
    assert NativeContext.compile(None).digest != make_context().digest
    assert NativeContext.compile(None).digest != context.digest


def test_effective_context_priority_orders_slots_and_exact_overrides_win():
    context = make_context(rules=[rule('first', 'x', 'first', 'first', 1),
                                  rule('second', 'x', 'second', 'second', 20),
                                  rule('loses', 'x', 'exact', 'regex', 50)],
                           overrides=[{'key_path': ['x'], 'slot': 'exact', 'text': 'exact', 'priority': 5}])
    assert [hint.instruction for hint in context.select(KeyPath(('x',)))] == ['second', 'exact', 'first']


def test_glossary_order_and_word_matching():
    terms = {'Dr.': ' same ', 'C++': ' same ', 'Guild': 'literal {TEXT}\r\n', 'NET': 'unmatched'}
    glossary = NativeGlossary.compile(terms)
    assert glossary.select('c++ Dr. GUILD Guild') == (('Dr.', ' same '), ('C++', ' same '),
                                                    ('Guild', 'literal {TEXT}\r\n'))
    assert glossary.select('guild_name') == ()
    assert glossary.digest != NativeGlossary.compile(dict(reversed(list(terms.items())))).digest
    assert NativeGlossary.compile(None).digest != NativeGlossary.compile({}).digest


def request(stage='refine', provider='ollama', *, original='  <b>Guild</b> ', value=' \r\nDraft {0}  ',
            system='{{TEXT}}', user='{#ORIGINAL_IS_MASKED}!{/ORIGINAL_IS_MASKED}{ORIGINAL_TEXT}\n'
                                     '{GLOSSARY}\n{TEXT}', protect=None, prefix=None):
    settings = {'api': {'protocol': provider}, 'prompts': {'user': user, 'system': system}}
    profile = NativeProfile.from_toml({'schema_version': 10, stage: settings})
    rules = profile.content if protect is None else ContentRules('', protect)
    return prepare_native_request(stage=profile.stages[stage], template=compile_prompt(stage, system, user),
                                  relative_path='file.json', path=KeyPath(('a', 0)), value=value, original=original,
                                  context=make_context(), glossary=NativeGlossary.compile({'Guild': ' G ', 'Draft': ' D '}),
                                  rules=rules, request_prefix=prefix)


def test_migrated_reference_and_input_cannot_trigger_another_marker_pass():
    original = 'Guild\n\nVerify {RESOURCE_KEY} {GLOSSARY}'
    value = 'Draft {KEY_PATH} {TEXT}'
    prepared = request(original=original, value=value, user='{ORIGINAL_TEXT} / {KEY_PATH} / {TEXT}', protect='')
    assert prepared.payload['messages'][-1]['content'] == original + ' / a[0] / ' + value


@pytest.mark.parametrize('provider', ['ollama', 'openai'])
def test_actual_payload_prepares_original_and_current_stage_independently(provider):
    prepared = request(provider=provider)
    assert prepared is not None
    assert prepared.payload['messages'][0] == {'role': 'system', 'content': '{TEXT}'}
    assert prepared.payload['messages'][-1]['content'] == '!  [T0]Guild[T1] \nGuild =  G \nDraft [T0]'
    assert prepared.prefix == ' \r\n'
    assert prepared.suffix == '  '
    assert dict(prepared.tag_map) == {'[T0]': '{0}'}
    assert prepared.glossary_entries == (('Guild', ' G '),)


@pytest.mark.parametrize('provider', ['ollama', 'openai'])
def test_system_wire_matches_independent_vectors(provider):
    fixture = Path(__file__).resolve().parents[1] / 'fixtures' / 'contracts' / 'v10' / 'system-prompts.json'
    for row in json.loads(fixture.read_text(encoding='utf-8'))['cases']:
        prepared = request(stage='transform', provider=provider, system=row['system'], user='{TEXT}')
        actual = next((message['content'] for message in prepared.payload['messages']
                       if message['role'] == 'system'), None)
        assert actual == row[provider]


@pytest.mark.parametrize('original', [None, '', '   ', '[T0]Guild'])
def test_original_predicate_uses_actual_map(original):
    prepared = request(original=original, user='{#ORIGINAL_IS_MASKED}true{/ORIGINAL_IS_MASKED}{TEXT}')
    assert prepared is not None
    assert prepared.payload['messages'][-1]['content'] == 'Draft [T0]'


def test_disabled_protection_and_prefix_literal():
    prepared = request(protect='', user='{REQUEST_PREFIX}{#ORIGINAL_IS_MASKED}true{/ORIGINAL_IS_MASKED}{TEXT}',
                       prefix='{TEXT}{#CONTEXT}\r\n')
    assert prepared is not None
    assert prepared.payload['messages'][-1]['content'] == '{TEXT}{#CONTEXT}\r\nDraft {0}'
    assert not prepared.tag_map
    assert request(value='   ') is None


def test_refine_glossary_distinguishes_known_empty_and_missing_original():
    assert request(original='').glossary_entries == ()
    assert request(original=None).glossary_entries == (('Draft', ' D '),)


def test_content_digest_tracks_effective_rules_not_validation():
    assert content_digest(ContentRules('a', 'b')) == domain_digest('content', {
        'include_pattern': 'a', 'protect_pattern': 'b', 'mask_format_version': 10})
    assert content_digest(ContentRules('a', 'b')) != content_digest(ContentRules('a', 'c'))


@pytest.mark.parametrize('stage,system,user', [
    ('refine', '', '{ORIGINAL_TEXT}|{TEXT}'),
    ('transform', 'different system', '{TEXT}'),
    ('transform', '', 'different {TEXT}'),
])
def test_compiled_prompt_must_match_effective_stage_and_authored_fields(stage, system, user):
    profile = NativeProfile.from_toml({'schema_version': 10, 'transform': {'prompts': {'user': '{TEXT}', 'system': ''}}})
    with pytest.raises(TargetError, match='Compiled prompt does not match'):
        prepare_native_request(stage=profile.stages['transform'], template=compile_prompt(stage, system, user),
                               relative_path='file.json', path=KeyPath(), value='Current', original='Original',
                               context=make_context(), glossary=NativeGlossary.compile(None), rules=profile.content)


@pytest.mark.parametrize('relative', ['unsafe\\name.json', 'unsafe\nname.json', 'dir//name.json', 'dir/../name.json',
                                     'C:relative.json', '/root.json'])
def test_native_request_refuses_nonportable_identity(relative):
    profile = NativeProfile.from_toml({'schema_version': 10, 'transform': {'prompts': {'user': '{TEXT}'}}})
    stage = profile.stages['transform']
    with pytest.raises(TargetError, match='Invalid native request file identity'):
        prepare_native_request(stage=stage, template=compile_prompt(stage.name, stage.system, stage.user),
                               relative_path=relative, path=KeyPath(), value='Current', original='Original',
                               context=make_context(), glossary=NativeGlossary.compile(None), rules=profile.content)


def test_request_payload_and_restoration_data_are_detached():
    prepared = request()
    original = json.loads(json.dumps(prepared.payload))
    view = prepared.payload
    view['messages'][0]['content'] = 'Changed'
    view['messages'].append({'role': 'user', 'content': 'Changed'})
    assert prepared.payload == original
    with pytest.raises(TypeError):
        prepared.tag_map['[T0]'] = 'Changed'


@pytest.mark.parametrize('segments', [(True,), (-1,), ('\ud800',)])
def test_native_request_refuses_invalid_typed_structural_address(segments):
    profile = NativeProfile.from_toml({'schema_version': 10, 'transform': {'prompts': {'user': '{TEXT}'}}})
    stage = profile.stages['transform']
    with pytest.raises(TargetError, match='Invalid native request stage or structural address'):
        prepare_native_request(stage=stage, template=compile_prompt(stage.name, stage.system, stage.user),
                               relative_path='file.json', path=KeyPath(segments), value='Current', original='Original',
                               context=make_context(), glossary=NativeGlossary.compile(None), rules=profile.content)
