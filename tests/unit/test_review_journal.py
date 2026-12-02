"""Compatibility and validation of persisted v2 import journals."""
import json
from dataclasses import asdict, replace

import pytest

from llm_conductor.core.progress_types import FileStageHeader, ImportJournal, LeafUpdate
from llm_conductor.core.review_journal import (
    parse_import_journal,
    serialize_import_journal,
)
from llm_conductor.exceptions import ProgressError
from tests.unit.test_review import _leaf


def old_document():
    leaf = _leaf(input_digest=None, fingerprints_json=None)
    return {
        'operation_id': 'old-operation', 'keys': ['key-1'],
        'points': [['a.json', 'translated', '["text"]']],
        'before': [asdict(leaf)], 'expected': [asdict(replace(leaf, value='NEW', revision=2))],
        'generations': [['a.json', 'translated', 1], ['a.json', 'redacted', 0]],
        'stale': [['a.json', 'final'], ['a.json', 'translated']],
        'cache_answers': [asdict(LeafUpdate('a.json', 'translated', '["text"]', 'key-1', 'NEW', 2, 'import', 1))],
        'headers': [['a.json', 'translated', asdict(FileStageHeader(
            'a.json', 'translated', 'translation', 'fp', None, None))], ['a.json', 'redacted', None]],
    }


def test_existing_v2_document_roundtrips_with_nullable_fields():
    document = old_document()
    journal = parse_import_journal(json.dumps(document))
    assert isinstance(journal, ImportJournal)
    assert journal.before[0].input_digest is None
    assert journal.headers['a.json', 'redacted'] is None
    encoded = json.loads(serialize_import_journal(journal))
    # Mapping rows are deliberately sorted; the old document's meaning is retained.
    assert encoded == {**document, 'headers': sorted(document['headers']),
                       'generations': sorted(document['generations'])}
    assert parse_import_journal(serialize_import_journal(journal)) == journal


def test_journal_mappings_are_immutable_copies():
    journal = parse_import_journal(json.dumps(old_document()))
    values = dict(journal.generations)
    copied = replace(journal, generations=values)
    values.clear()
    assert copied.generations == journal.generations
    with pytest.raises(TypeError):
        copied.generations['a.json', 'translated'] = 99


def test_missing_default_input_kind_remains_supported():
    document = old_document()
    document['before'][0].pop('input_kind')
    assert parse_import_journal(json.dumps(document)).before[0].input_kind == 'unknown'


@pytest.mark.parametrize('field,value', [
    ('operation_id', ''), ('operation_id', None), ('keys', 'not-an-array'), ('keys', [None]),
    ('points', [['a.json']]), ('points', [[True, 'translated', '[]']]),
    ('stale', None), ('stale', [['a.json', None]]),
    ('before', [None]), ('expected', [{}]), ('cache_answers', [{}]),
    ('generations', [['a.json', 'translated', True]]),
    ('generations', [['a.json', 'translated', -1]]),
    ('generations', [['a.json', 'translated']]),
    ('headers', [['a.json']]), ('headers', [['a.json', 'translated', {}]]),
])
def test_invalid_nested_documents_are_rejected(field, value):
    document = {**old_document(), field: value}
    with pytest.raises(ProgressError, match='Invalid import journal'):
        parse_import_journal(json.dumps(document))


@pytest.mark.parametrize('field,value', [('revision', True), ('revision', 1.5), ('revision', 0),
                                        ('value', None), ('origin', []), ('input_digest', 12)])
def test_invalid_leaf_fields_are_rejected(field, value):
    document = old_document()
    document['before'][0][field] = value
    with pytest.raises(ProgressError, match='Invalid import journal'):
        parse_import_journal(json.dumps(document))


@pytest.mark.parametrize('document', ['{', 'null', '[]', '{}'])
def test_invalid_json_or_top_level_is_rejected(document):
    with pytest.raises(ProgressError, match='Invalid import journal'):
        parse_import_journal(document)


@pytest.mark.parametrize('field', ['generations', 'headers'])
def test_duplicate_stage_identities_are_rejected(field):
    document = old_document()
    document[field].append(document[field][0])
    with pytest.raises(ProgressError, match='Invalid import journal'):
        parse_import_journal(json.dumps(document))


def test_mismatched_header_identity_is_rejected():
    document = old_document()
    document['headers'][0][2]['relative_path'] = 'foreign.json'
    with pytest.raises(ProgressError, match='header identity'):
        parse_import_journal(json.dumps(document))
