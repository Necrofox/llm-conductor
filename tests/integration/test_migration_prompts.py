"""Prompt migration controls independent of the released request captures."""
import tomllib
from dataclasses import replace

import pytest

from llm_conductor import migration_prompt
from llm_conductor.cli.migration_plan import plan_configuration
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_migration import apply
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.context import KeyPath
from llm_conductor.l10n.native_context import NativeContext
from llm_conductor.l10n.native_prompt import compile_prompt
from llm_conductor.l10n.native_request import NativeGlossary, prepare_native_request
from llm_conductor.migration_config import convert_profile_release
from llm_conductor.migration_context import convert_context
from llm_conductor.migration_prompt import PromptStatus, compile_released_prompt
from llm_conductor.native_config import NativeProfile, resolve_context
from llm_conductor.source_contracts.constants_115 import (
    GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE,
)
from llm_conductor.source_contracts.context import HintType, LinguisticHint
from llm_conductor.source_contracts.prompt import build_enhanced_prompt
from llm_conductor.toml_render import render_document

IO = FileOperations()
ANCHORS = 'Intro{LINGUISTIC_CONTEXT}{GLOSSARY}'
SECRET = 'private-prompt-that-must-stay-private'


def _profile(user=ANCHORS, refine=ANCHORS + '{ORIGINAL_TEXT}'):
    return {'translation': {'prompts': {'user': user, 'system': SECRET}},
            'verification': {'prompts': {'user': refine, 'system': 'Review.'}}}


def _write(root, model, context=None):
    IO.write_text_atomic(str(root / 'conductor.toml'), '')
    IO.write_text_atomic(str(root / 'llm.toml'), render_document(model))
    if context is not None:
        IO.write_text_atomic(str(root / 'context.toml'), render_document(context))


def _tree(root):
    return {path.relative_to(root): IO.read_regular_bytes(str(path)) if path.is_file() else None
            for path in root.rglob('*')}


@pytest.mark.parametrize('stage', ['transform', 'refine'])
def test_literal_and_active_tokens_have_separate_origins(stage):
    literal = '  {"note":"{TEXT}"} {CONTEXT} {KEY_PATH} {REQUEST_PREFIX} {{TEXT}} {#CONTEXT}{/CONTEXT}\r\n'
    user = literal + '{RESOURCE_KEY}::{RESOURCE_KEY}{LINGUISTIC_CONTEXT}{GLOSSARY}'
    plan = compile_released_prompt(stage, literal + '{GLOSSARY}', user)
    assert plan.status == PromptStatus.ORDINARY
    template = compile_prompt(stage, plan.system, plan.user)
    assert template.system == literal + '{GLOSSARY}'
    assert template.uses_prefix is False
    assert template.render({'TEXT': '{RESOURCE_KEY}', 'KEY_PATH': 'a{TEXT}'}) == (
        literal + 'a{TEXT}::a{TEXT}{RESOURCE_KEY}')


@pytest.mark.parametrize('user,expected', [
    ('x. Translate first.\n\nNext.\nThen. reTRANSLATE.', 'x. Translate first.\n\n@Next.\nThen. reTRANSLATE.'),
    ('a\nb. translate it', 'a\n@b. translate it'),
    ('a. Translate.', 'a. @Translate.'),
    ('{ORIGINAL_TEXT}a{GLOSSARY}b{GLOSSARY}c', 'ab@c'),
    ('{LINGUISTIC_CONTEXT}a{LINGUISTIC_CONTEXT}b{GLOSSARY}c', 'a@bc'),
    ('No keywords.', 'No keywords.\n\n@Text to translate:\n'),
])
def test_authored_anchors_and_conditional_wrapping(user, expected):
    plan = compile_released_prompt('transform', '', user)
    assert plan.status == PromptStatus.ORDINARY
    template = compile_prompt(plan.stage, plan.system, plan.user)
    block = '\n[LINGUISTIC CONTEXT]: A.\n'
    assert template.render({'CONTEXT': 'A', 'TEXT': ' Translate {TEXT}'}) == (
        expected.replace('@', block) + ' Translate {TEXT}')
    if user == 'No keywords.':
        assert template.render({'TEXT': 'leaf'}) == 'No keywords.leaf'


@pytest.mark.parametrize('user,job', [
    ('{ORIGINAL_TEXT}\nVerify it.', False), ('{ORIGINAL_TEXT}a\n\nVerify it.', False),
    ('{ORIGINAL_TEXT}Verify it.', True), ('Verify it.', True),
    ('{ORIGINAL_TEXT}a\nVerify it.', True), ('Verify it.\n{ORIGINAL_TEXT}', True),
    ('Do your best.', True), ('{ORIGINAL_TEXT}{GLOSSARY}', False),
])
def test_only_provable_reference_anchors_are_installable(user, job):
    result = compile_released_prompt('refine', '', user)
    assert result.status == (PromptStatus.NEEDS_JOB if job else PromptStatus.ORDINARY)


def test_profile_refusal_before_writes_and_no_unbound_prefix(tmp_path):
    _write(tmp_path, _profile(refine=SECRET + ' Do your best.'))
    IO.write_text_atomic(str(tmp_path / 'data.json'), '{"item": "Guild A\\n\\nVerify this"}')
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='refine.*keyword.*--job') as error:
        plan_configuration(str(tmp_path), IO, environ={})
    assert SECRET not in str(error.value)
    assert _tree(tmp_path) == before
    assert not list(tmp_path.rglob('request_prefixes.jsonl'))


def test_unresolved_instructions_survive_install_and_repeat(tmp_path):
    _write(tmp_path, _profile(user='Keep <TARGET_LANGUAGE> {TEXT}' + ANCHORS))
    preview = plan_configuration(str(tmp_path), IO, environ={})
    dry = apply(preview, IO, dry_run=True)
    installed = apply(plan_configuration(str(tmp_path), IO, environ={}), IO)
    repeated = apply(plan_configuration(str(tmp_path), IO, environ={}), IO)
    assert installed.code == repeated.code == dry.code == 0
    for result in (dry, installed, repeated):
        assert any('transform.prompts.user' in msg and '<TARGET_LANGUAGE>' in msg for msg in result.notices)
        assert SECRET not in repr(result)
    profile = NativeProfile.from_toml(tomllib.loads(IO.read_text_with_retry(str(tmp_path / 'profile.toml'))), environ={})
    stage = profile.stages['transform']
    assert stage.user.startswith('Keep <TARGET_LANGUAGE> {{TEXT}}') and stage.setup_errors()
    with pytest.raises(ConfigValidationError, match='replace'):
        compile_prompt(stage.name, stage.system, stage.user)


@pytest.mark.parametrize('raw', ['Do this {#invalid}', '{ORIGINAL_IS_MASKED}', '{#broken'])
def test_incompatible_authored_syntax_is_private(raw):
    plan = compile_released_prompt('transform', SECRET, raw)
    assert plan.status == PromptStatus.INCOMPATIBLE and SECRET not in repr(plan)
    with pytest.raises(ConfigValidationError) as error:
        plan.require_configuration()
    assert SECRET not in str(error.value) and raw not in str(error.value)


@pytest.mark.parametrize('fault', ['system', 'prefix'])
def test_native_compiler_drift_blocks_installation(monkeypatch, tmp_path, fault):
    def drift(stage, system, user):
        compiled = compile_prompt(stage, system, user)
        if fault == 'system':
            return replace(compiled, system=compiled.system + ' ')
        return replace(compiled, markers=compiled.markers | {'REQUEST_PREFIX'})

    _write(tmp_path, _profile())
    before = _tree(tmp_path)
    monkeypatch.setattr(migration_prompt, 'compile_prompt', drift)
    with pytest.raises(ConfigValidationError, match='Cannot preserve literal prompt text') as error:
        plan_configuration(str(tmp_path), IO, environ={})
    assert SECRET not in str(error.value)
    assert _tree(tmp_path) == before


def test_symbolic_expansions_do_not_collide_with_literal_or_setup_text():
    literal = 'x\x00CONTEXT\x00' + '\x00' * 64
    plan = compile_released_prompt('transform', '', literal + ANCHORS)
    assert plan.status == PromptStatus.ORDINARY
    assert compile_prompt(plan.stage, plan.system, plan.user).render({'TEXT': 'x'}) == literal + 'Introx'
    assert compile_released_prompt('transform', '', '{{RESOURCE_KEY}}').status == PromptStatus.INCOMPATIBLE
    setup = compile_released_prompt('refine', '<TARGET_LANGUAGE>', 'Verify.')
    assert setup.status == PromptStatus.INCOMPATIBLE and 'setup' in setup.reason


def test_glossary_cleanup_changes_only_affected_instructions(tmp_path):
    catalog = _catalog('Note {GLOSSARY}')
    catalog['rules'].append({'name': 'other', 'slot': 'other', 'match': 'last', 'text': 'Plain'})
    _write(tmp_path, _profile(), catalog)
    plan = plan_configuration(str(tmp_path), IO, environ={})
    assert apply(plan, IO).code == 0
    migrated = tomllib.loads(IO.read_text_with_retry(str(tmp_path / 'context.toml')))
    assert [row['text'] for row in migrated['rules']] == ['Note ', 'Plain']


def _catalog(text):
    return {'rules': [{'name': 'one', 'slot': 'tone', 'match': 'path', 'pattern': '.*', 'text': text}]}


@pytest.mark.parametrize('protocol', ['openai', 'ollama'])
@pytest.mark.parametrize('terms', [{}, {'Guild': 'One'}, {'Guild': 'One', 'Order': 'Two'}])
def test_context_cleanup_keeps_the_last_authored_glossary(protocol, terms, tmp_path):
    _check_lift('Instruction {GLOSSARY}', ['item'], terms, protocol, tmp_path)


@pytest.mark.parametrize('protocol', ['openai', 'ollama'])
@pytest.mark.parametrize('path', [['line'], ['a', 0, 'b'], ['dotted.key'], ['{RESOURCE_KEY}']])
def test_resource_key_lift_is_single_pass(protocol, path, tmp_path):
    _check_lift('Key {RESOURCE_KEY}', path, {}, protocol, tmp_path)


def _check_lift(text, path, terms, protocol, root):
    model = _profile()
    model['translation']['api'] = {'type': protocol}
    catalog = convert_context(_catalog(text), 'context.toml')
    result = convert_profile_release({}, model, str(root / 'conductor.toml'), {}, context=catalog)
    profile = NativeProfile.from_toml(tomllib.loads(result.profile.decode()), environ={})
    active = NativeContext.compile(resolve_context(tomllib.loads(result.context.decode()), 'context.toml'))
    key = KeyPath(tuple(path))
    value = 'Guild Order'
    definitions = GLOSSARY_DEFINITIONS_BLOCK_TEMPLATE.format(
        entries='; '.join(f'{k} = {v}' for k, v in terms.items())) if terms else ''
    for stage in profile.stages.values():
        operation = 'translation' if stage.name == 'transform' else 'verification'
        user = model[operation]['prompts']['user']
        prefix = build_enhanced_prompt(user, (LinguisticHint(HintType.CUSTOM, text),), definitions, operation)
        request = prepare_native_request(
            stage=stage, template=compile_prompt(stage.name, stage.system, stage.user), relative_path='text.json',
            path=key, value=value, original=None, context=active, glossary=NativeGlossary.compile(terms),
            rules=profile.content)
        assert request.payload['messages'][-1]['content'] == prefix.replace('{RESOURCE_KEY}', str(key)) + value


@pytest.mark.parametrize('text,refine', [('Key {RESOURCE_KEY} here', ANCHORS), ('{RESOURCE_KEY}', ANCHORS),
                                        ('Note {GLOSSARY}', '{GLOSSARY}{LINGUISTIC_CONTEXT}')])
def test_catalog_rewrite_refuses_unknown_placement(tmp_path, text, refine):
    _write(tmp_path, _profile(refine=refine), _catalog(text))
    before = _tree(tmp_path)
    with pytest.raises(ConfigValidationError, match='--job'):
        plan_configuration(str(tmp_path), IO, environ={})
    assert _tree(tmp_path) == before
