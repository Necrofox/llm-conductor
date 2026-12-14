"""Offline contract of the supported XML-like tag syntax."""

import pytest

from llm_conductor.config import ConfigData
from llm_conductor.constants import DEFAULT_VALIDATION_VOID_TAGS
from llm_conductor.exceptions import ConfigValidationError
from llm_conductor.l10n.tag_nesting import TagNestingRules


@pytest.mark.parametrize("text", [
    '<i><i>Open {0}</i></i>',
    """<ui:Метка title = 'x > <lit>' key="<>"><piece-id.2/></ui:Метка >""",
    '<color="#f0c">rare</color> <link = "reference">details</link>',
    '<BR><Hr /><img src="a>b"><link rel="icon">',
    '<link="id"/> <пользователь />',
    '<b>text<!-- </b><orphan> --><![CDATA[</b>]]><?app <orphan>?></b>',
    '2 < 3 and 4 > 2 &lt;b&gt; <custom flag> <another x=hello> <unfinished',
    '<tag\nname = "\tvalue"\t/>',
])
def test_supported_balanced_markup_and_opaque_text(text):
    rules = TagNestingRules(frozenset(DEFAULT_VALIDATION_VOID_TAGS))
    assert rules.problem(text) is None


@pytest.mark.parametrize("text,detail", [
    ('<i><b>Открой {0}</i></b>', 'found </i> at character 17, expected </b>'),
    ('  <Tag>x</tag>  ', 'found </tag> at character 7, expected </Tag>'),
    ('</x>', 'unexpected </x> at character 1'),
    ('<a>x<b>', 'missing </b> for <b> opened at character 5'),
    ('<br></br>', 'unexpected </br>'),
    ('<link="id">text', 'missing </link>'),
    ('<ns:br>text', 'missing </ns:br>'),
    ('<!-- no terminator <i>', 'missing </i>'),
])
def test_unbalanced_markup_reports_the_first_fix(text, detail):
    rules = TagNestingRules(frozenset(DEFAULT_VALIDATION_VOID_TAGS))
    assert detail in (rules.problem(text) or '')


def test_void_names_replace_defaults_and_fold_only_ascii():
    settings = {'check_tag_nesting': True, 'void_tags': ['UI:Sep', 'ui:sep', 'Пауза']}
    rules = TagNestingRules.from_config(ConfigData.from_toml({}, {'validation': settings}).validation)
    assert rules is not None
    assert rules.void_tags == {'ui:sep', 'Пауза'}
    assert rules.problem('<ui:SEP><Пауза>') is None
    assert '</пауза>' in (rules.problem('<пауза>') or '')
    assert '</br>' in (rules.problem('<br>') or '')
    assert '</ui:Sep>' in (rules.problem('<ui:Sep="arg">') or '')


@pytest.mark.parametrize("value", ['br', [42], ['<br>'], [''], ['tag name'], ['2item']])
def test_invalid_void_names_fail_during_config_load(value):
    with pytest.raises(ConfigValidationError, match='void_tags'):
        ConfigData.from_toml({}, {'validation': {'void_tags': value}})
