"""Pure publication accounting and structural reconstruction."""
import copy
import json

import pytest

from llm_conductor.constants import (
    PUBLICATION_ACCEPTED,
    PUBLICATION_ACCEPTED_MISSING,
    PUBLICATION_BLOCKED,
    PUBLICATION_INPUT_MISSING,
    PUBLICATION_MISSING,
    PUBLICATION_SKIPPED,
)
from llm_conductor.core.publication import PublicationAnswer, build_file_publication
from llm_conductor.l10n.context import KeyPath


def build(source, translations, verifications=None, *, translates=True, verifies=True, max_depth=100):
    return build_file_publication(
        source, relative_path='strings.json', output_path='final/strings.json', stage='all',
        translations=translations, verifications=verifications or {}, translates=translates,
        verifies=verifies, max_depth=max_depth,
    )


@pytest.mark.parametrize('translation,verification,expected,origin,missing', [
    (PublicationAnswer(PUBLICATION_ACCEPTED, 'translated'), PublicationAnswer(PUBLICATION_ACCEPTED, 'verified'), 'verified', 'verification', 0),
    (PublicationAnswer(PUBLICATION_ACCEPTED, 'translated'), PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_ACCEPTED_MISSING), 'translated', 'translation', 1),
    (PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_ACCEPTED_MISSING), PublicationAnswer(PUBLICATION_BLOCKED, reason=PUBLICATION_INPUT_MISSING), 'source', 'original', 2),
    (PublicationAnswer(PUBLICATION_ACCEPTED, ''), PublicationAnswer(PUBLICATION_SKIPPED), '', 'translation', 0),
    (PublicationAnswer(PUBLICATION_SKIPPED), PublicationAnswer(PUBLICATION_SKIPPED), 'source', 'original', 0),
])
def test_priority_and_obligations(translation, verification, expected, origin, missing):
    result = build('source', {'[]': translation}, {'[]': verification})
    assert result.tree == expected
    assert result.report['missing'] == missing
    assert result.report['complete'] is (missing == 0)
    assert result.report['output_origins'][origin] == 1
    assert sum(result.report['output_origins'].values()) == 1
    assert result.report['fallback_original'] + result.report['fallback_translation'] == int(missing > 0)
    assert all(issue['leaf_path'] == [] for issue in result.report['issues'])


def test_translate_excludes_verification_and_preserves_structure():
    source = {'a.b': [{'0': 'one'}, 'two', None, False, 4], 'a': {'b': 'three'}}
    before = copy.deepcopy(source)
    paths = [('a.b', 0, '0'), ('a.b', 1), ('a', 'b')]
    translations = {KeyPath(path).report_key(): PublicationAnswer(PUBLICATION_ACCEPTED, str(index))
                    for index, path in enumerate(paths)}
    verified = {key: PublicationAnswer(PUBLICATION_ACCEPTED, 'ignored') for key in translations}
    result = build(source, translations, verified, verifies=False)
    assert result.tree == {'a.b': [{'0': '0'}, '1', None, False, 4], 'a': {'b': '2'}}
    assert source == before
    assert result.report['complete']
    assert 'redacted' not in result.report['stages']


def test_unselected_translation_fallback_is_not_a_selected_obligation():
    result = build('source', {'[]': PublicationAnswer(PUBLICATION_ACCEPTED, 'translated')},
                   {'[]': PublicationAnswer(PUBLICATION_MISSING, reason=PUBLICATION_ACCEPTED_MISSING)},
                   translates=False)
    assert result.tree == 'translated'
    assert result.report['accepted_translation'] == 0
    assert result.report['fallback_translation'] == 1


def test_depth_limit_preserves_subtree_and_reports_exclusion():
    result = build({'deep': {'leaf': 'source'}}, {}, verifies=False, max_depth=1)
    assert result.tree == {'deep': {'leaf': 'source'}}
    assert result.report['excluded_subtrees'] == [{'leaf_path': ['deep', 'leaf'], 'reason': 'depth_limit'}]
    assert result.report['complete']


@pytest.mark.parametrize('container', [dict, list])
def test_depth_limit_preserves_deep_subtrees_without_recursing_into_them(container):
    source = 'source'
    for _ in range(600):
        source = {'child': source} if container is dict else [source]
    before = json.dumps(source)
    result = build(source, {}, verifies=False, max_depth=30)
    assert json.dumps(result.tree) == before
    assert json.dumps(source) == before
    assert result.report['complete']
    assert result.report['missing'] == 0
    assert result.report['output_origins'] == {'original': 0, 'translation': 0, 'verification': 0}
    assert result.report['excluded_subtrees'] == [{
        'leaf_path': ['child' if container is dict else 0] * 31, 'reason': 'depth_limit',
    }]


def test_missing_planner_decision_is_an_error():
    with pytest.raises(ValueError, match='Missing publication decision'):
        build('source', {}, verifies=False)
