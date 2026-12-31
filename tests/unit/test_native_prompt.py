"""Production parser conformance to the independently authored native examples."""
import json
from pathlib import Path

import pytest

from llm_conductor.l10n.native_prompt import PromptSyntaxError, compile_prompt

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'contracts' / 'v10' / 'authored-prompts.json'


@pytest.mark.parametrize('case', json.loads(FIXTURE.read_text(encoding='utf-8'))['cases'], ids=lambda row: row['id'])
def test_authored_prompt_contract(case):
    expected = case['expected']
    if expected['reason_code']:
        with pytest.raises(PromptSyntaxError) as error:
            compile_prompt(case['stage'], case['system'], case['user'])
        assert error.value.code == expected['reason_code']
        return
    prompt = compile_prompt(case['stage'], case['system'], case['user'])
    assert prompt.render(case['blocks'], original_is_masked=bool(case['original_replacements'])) == expected['rendered_user']
    assert list(prompt.warnings(context_selected=bool(case['blocks'].get('CONTEXT')),
                                glossary_selected=bool(case['blocks'].get('GLOSSARY')),
                                prefix_verified=prompt.uses_prefix)) == expected['warnings']


@pytest.mark.parametrize('text,expected', [
    ('Example {{TEXT}}', 'Example {TEXT}'),
    ('{{#CONTEXT}}x{{/CONTEXT}}', '{#CONTEXT}x{/CONTEXT}'),
    ('{{ORIGINAL_TEXT}}', '{ORIGINAL_TEXT}'),
    ('{{ordinary}} {0} {"x": 1}', '{{ordinary}} {0} {"x": 1}'),
    ('{{{TEXT}}}', '{{TEXT}}'),
])
def test_static_system_escape(text, expected):
    assert compile_prompt('transform', text, '{TEXT}').system == expected


@pytest.mark.parametrize('text', ['{#CONTEXT}x{/CONTEXT}', '{ORIGINAL_TEXT}', '{TEXT}'])
def test_system_rejects_active_syntax(text):
    with pytest.raises(PromptSyntaxError, match='invalid_template'):
        compile_prompt('transform', text, '{TEXT}')


@pytest.mark.parametrize('text', [
    '{TEXT}{#CONTEXT}{#UNKNOWN}x{/UNKNOWN}{/CONTEXT}',
    '{TEXT}{#CONTEXT}{ORIGINAL_TEXT}{/CONTEXT}',
    '{TEXT}{#CONTEXT|GLOSSARY}x{/GLOSSARY|CONTEXT}',
    '{TEXT}{#CONTEXT',
])
def test_invalid_construct_in_inactive_section_rejected(text):
    with pytest.raises(PromptSyntaxError, match='invalid_template'):
        compile_prompt('transform', '', text)


def test_literal_values_do_not_become_author_syntax():
    prompt = compile_prompt('refine', '', '{TEXT}|{CONTEXT}|{GLOSSARY}|{ORIGINAL_TEXT}|{KEY_PATH}|{REQUEST_PREFIX}')
    values = {name: f'\r\n {{TEXT}}{{{{TEXT}}}}{{#CONTEXT}}{name}{{/CONTEXT}} ' for name in prompt.markers}
    assert prompt.render(values) == '|'.join(values[name] for name in
                                              ('TEXT', 'CONTEXT', 'GLOSSARY', 'ORIGINAL_TEXT', 'KEY_PATH', 'REQUEST_PREFIX'))


def test_only_verified_prefix_satisfies_selected_resources():
    prompt = compile_prompt('transform', '', '{REQUEST_PREFIX}{TEXT}{TEXT}')
    assert prompt.warnings(context_selected=True, glossary_selected=True) == (
        'repeated_marker', 'unused_context', 'unused_glossary')
    assert prompt.warnings(context_selected=True, glossary_selected=True, prefix_verified=True) == ('repeated_marker',)


def test_selected_empty_resource_warns_even_if_no_leaf_values():
    prompt = compile_prompt('transform', '', '{TEXT}')
    assert prompt.warnings(context_selected=True, glossary_selected=True) == ('unused_context', 'unused_glossary')


def test_unknown_stage_cannot_compile_native_prompt():
    with pytest.raises(PromptSyntaxError, match='unsupported native prompt stage'):
        compile_prompt('unknown', '', '{TEXT}')


def test_escaped_catalog_and_task_examples_do_not_create_live_dependencies():
    prompt = compile_prompt('transform', '{{KEY_PATH}}', '{{REQUEST_PREFIX}}{{TEXT}}{TEXT}')
    assert not prompt.uses_prefix and not prompt.repeated_markers
    assert prompt.system == '{KEY_PATH}'
    assert prompt.render({'TEXT': '<TARGET_LANGUAGE>'}) == '{REQUEST_PREFIX}{TEXT}<TARGET_LANGUAGE>'
