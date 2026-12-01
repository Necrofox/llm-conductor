# -*- coding: utf-8 -*-
"""Review package parsing and the pure apply plan."""
import json

import pytest

from llm_conductor.constants import (
    PROGRESS_ORIGIN_IMPORT,
    PROGRESS_ORIGIN_MODEL,
    REVIEW_KIND,
    REVIEW_SCHEMA_VERSION,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.review import (
    ReviewEdit,
    ReviewRecord,
    WorkLeaf,
    build_apply_plan,
    cache_population,
    canonical_imported_answers,
    classify_edits,
    index_leaves,
    package_document,
    parse_review_package,
)
from llm_conductor.exceptions import ProgressError, ReviewError


def _leaf(**overrides) -> WorkLeaf:
    values = {
        'relative_path': 'a.json', 'stage': STAGE_TRANSLATED, 'leaf_path': '["text"]',
        'cache_key': 'key-1', 'value': 'Hello', 'revision': 1, 'origin': PROGRESS_ORIGIN_MODEL,
        'input_digest': 'digest', 'fingerprints_json': None, 'run_fingerprint': 'fp',
        'operation': 'translation',
    }
    values.update(overrides)
    return WorkLeaf(**values)


def test_canonical_answers_include_empty_imports_from_other_files():
    leaves = [
        _leaf(value="model answer"),
        _leaf(relative_path="outside.json", value="", origin=PROGRESS_ORIGIN_IMPORT),
    ]
    assert canonical_imported_answers(leaves) == {"key-1": ""}
    assert cache_population(leaves).imports == {"key-1": ""}


def test_conflicting_canonical_imports_are_rejected():
    leaves = [
        _leaf(value="first", origin=PROGRESS_ORIGIN_IMPORT),
        _leaf(relative_path="outside.json", value="second", origin=PROGRESS_ORIGIN_IMPORT),
    ]
    with pytest.raises(ProgressError, match="two imported answers"):
        canonical_imported_answers(leaves)


def _record(leaf: WorkLeaf, **overrides) -> ReviewRecord:
    values = {
        'relative_path': leaf.relative_path, 'stage': leaf.stage,
        'leaf_path': tuple(json.loads(leaf.leaf_path)),
        'cache_key': leaf.cache_key, 'revision': leaf.revision,
        'input_digest': leaf.input_digest, 'run_fingerprint': leaf.run_fingerprint,
        'source': 'Hello', 'reference': None, 'baseline': leaf.value, 'answer': leaf.value,
    }
    values.update(overrides)
    return ReviewRecord(**values)


def _package(*records: ReviewRecord) -> dict:
    return package_document(records)


def test_package_rejects_unknown_version_and_fields():
    leaf = _leaf()
    document = _package(_record(leaf))
    document['schema_version'] = REVIEW_SCHEMA_VERSION + 1
    with pytest.raises(ReviewError, match='schema_version'):
        parse_review_package(document)
    document = _package(_record(leaf))
    document['extra'] = True
    with pytest.raises(ReviewError, match='unknown fields'):
        parse_review_package(document)
    document = _package(_record(leaf))
    document['records'][0]['note'] = 'x'
    with pytest.raises(ReviewError, match='unknown'):
        parse_review_package(document)
    document = _package(_record(leaf))
    document['kind'] = 'other'
    with pytest.raises(ReviewError, match='kind'):
        parse_review_package(document)


@pytest.mark.parametrize("relative", ["../x.json", "a/../x.json", "a/./x.json", "/x.json",
                                      "C:x.json", "a/C:/x.json", "a\\x.json"])
def test_package_rejects_unsafe_file_identities(relative):
    document = _package(_record(_leaf(), relative_path=relative))
    with pytest.raises(ReviewError, match="portable relative path"):
        parse_review_package(document)


@pytest.mark.parametrize("stage", [[], {}, None, 1])
def test_invalid_stage_types_are_package_errors(stage):
    document = _package(_record(_leaf(), stage=stage))
    with pytest.raises(ReviewError, match="stage must be"):
        parse_review_package(document)


@pytest.mark.parametrize("version", [True, 1.0, "1", None])
def test_schema_version_requires_an_integer(version):
    document = _package(_record(_leaf()))
    document["schema_version"] = version
    with pytest.raises(ReviewError, match="schema_version"):
        parse_review_package(document)


def test_dotted_leaf_path_is_rejected_and_a_single_segment_is_kept():
    leaf = _leaf()
    document = _package(_record(leaf))
    document['records'][0]['leaf_path'] = 'a.b'
    with pytest.raises(ReviewError, match='JSON array'):
        parse_review_package(document)
    document = _package(_record(leaf, leaf_path=('a.b',)))
    parsed = parse_review_package(document)
    assert parsed.records[0].leaf_path == ('a.b',)
    assert parsed.records[0].leaf_path_key == '["a.b"]'
    assert document['kind'] == REVIEW_KIND


def test_unchanged_record_is_skipped_when_revision_moved():
    leaf = _leaf(revision=4, value='later')
    record = _record(leaf, revision=1, baseline='Hello', answer='Hello')
    edits = classify_edits(parse_review_package(_package(record)), index_leaves([leaf]))
    assert edits == ()
    assert build_apply_plan(edits, [leaf]).updates == ()


def test_stale_edit_rejects_the_package():
    leaf = _leaf(revision=2, value='later')
    record = _record(leaf, revision=1, baseline='Hello', answer='FIXED')
    with pytest.raises(ReviewError, match='stale'):
        classify_edits(parse_review_package(_package(record)), index_leaves([leaf]))


def test_tampered_baseline_rejects_the_package():
    leaf = _leaf()
    record = _record(leaf, baseline='other', answer='FIXED')
    with pytest.raises(ReviewError, match='stale'):
        classify_edits(parse_review_package(_package(record)), index_leaves([leaf]))


def test_two_answers_for_one_key_conflict():
    first = _leaf()
    second = _leaf(relative_path='b.json')
    records = (
        _record(first, answer='ONE'),
        _record(second, answer='TWO'),
    )
    with pytest.raises(ReviewError, match='two different answers'):
        classify_edits(parse_review_package(_package(*records)), index_leaves([first, second]))


def test_same_new_answer_updates_the_sibling_and_keeps_an_equal_value():
    edited = _leaf(relative_path='a.json')
    sibling = _leaf(relative_path='b.json', value='OLD')
    already = _leaf(relative_path='c.json', value='FIXED', revision=3, origin='cache')
    other = _leaf(relative_path='d.json', cache_key='other', value='OLD', leaf_path='["other"]')
    record = _record(edited, answer='FIXED')
    edits = classify_edits(
        parse_review_package(_package(record, _record(sibling), _record(already), _record(other))),
        index_leaves([edited, sibling, already, other]),
    )
    plan = build_apply_plan(edits, [edited, sibling, already, other])
    by_file = {update.relative_path: update for update in plan.updates}
    assert set(by_file) == {'a.json', 'b.json'}
    assert by_file['b.json'].value == 'FIXED'
    assert by_file['b.json'].revision == 2
    assert by_file['b.json'].origin == PROGRESS_ORIGIN_IMPORT
    assert plan.deletes == ()


def test_translation_edit_plans_redacted_deletion_and_a_redacted_edit_does_not():
    translated = _leaf()
    redacted = _leaf(
        stage=STAGE_REDACTED, cache_key='verify', value='OK', operation='verification',
        run_fingerprint='fp-v',
    )
    kept = _leaf(relative_path='b.json', cache_key='other')
    kept_redacted = _leaf(
        relative_path='b.json', stage=STAGE_REDACTED, cache_key='verify-b', value='OK',
        operation='verification',
    )
    edit = classify_edits(
        parse_review_package(_package(_record(translated, answer='FIXED'))),
        index_leaves([translated, redacted, kept, kept_redacted]),
    )
    plan = build_apply_plan(edit, [translated, redacted, kept, kept_redacted])
    assert [(item.relative_path, item.stage, item.leaf_path) for item in plan.deletes] == [
        ('a.json', STAGE_REDACTED, '["text"]'),
    ]

    redacted_edit = classify_edits(
        parse_review_package(_package(_record(redacted, answer='BETTER', source='Hello'))),
        index_leaves([translated, redacted]),
    )
    redacted_plan = build_apply_plan(redacted_edit, [translated, redacted])
    assert [update.stage for update in redacted_plan.updates] == [STAGE_REDACTED]
    assert redacted_plan.deletes == ()


def test_omitted_records_are_not_deletions():
    present = _leaf()
    missing_from_package = _leaf(relative_path='b.json', cache_key='other', leaf_path='["other"]')
    plan = build_apply_plan((), [present, missing_from_package])
    assert plan.updates == ()
    assert plan.deletes == ()


def test_empty_digest_edit_is_rejected_and_an_unchanged_row_is_not():
    leaf = _leaf(input_digest=None)
    with pytest.raises(ReviewError, match='input digest'):
        classify_edits(
            parse_review_package(_package(_record(leaf, answer='FIXED'))),
            index_leaves([leaf]),
        )
    assert classify_edits(
        parse_review_package(_package(_record(leaf))), index_leaves([leaf]),
    ) == ()


def test_cache_population_keeps_one_import_and_skips_mixed_model_values():
    imported = _leaf(origin=PROGRESS_ORIGIN_IMPORT, value='FIXED')
    sibling = _leaf(relative_path='b.json', origin=PROGRESS_ORIGIN_MODEL, value='OLD')
    population = cache_population([imported, sibling])
    assert population.imports == {'key-1': 'FIXED'}
    assert population.seeds[0].value == 'FIXED'

    mixed = [
        _leaf(origin=PROGRESS_ORIGIN_MODEL, value='A'),
        _leaf(relative_path='b.json', origin=PROGRESS_ORIGIN_MODEL, value='B'),
    ]
    assert cache_population(mixed).seeds == ()

    with pytest.raises(ProgressError, match='two imported answers'):
        cache_population([
            imported,
            _leaf(relative_path='b.json', origin=PROGRESS_ORIGIN_IMPORT, value='OTHER'),
        ])


def test_conflicting_translation_and_verification_edits_are_rejected():
    translated = _leaf()
    redacted = _leaf(stage=STAGE_REDACTED, cache_key='verify', value='OK', operation='verification')
    edits = (
        ReviewEdit(_record(translated, answer='FIXED'), translated),
        ReviewEdit(_record(redacted, answer='BETTER'), redacted),
    )
    with pytest.raises(ReviewError, match='invalidates verification'):
        build_apply_plan(edits, [translated, redacted])
