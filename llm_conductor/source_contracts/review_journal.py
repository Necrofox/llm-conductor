# Frozen from released source; see doc/contracts/source-releases.md.
"""Pure codec for the existing SQLite v2 import-journal document."""
from __future__ import annotations

import json
from dataclasses import MISSING, asdict, fields
from functools import cache
from typing import Any, Optional, TypeVar, get_type_hints

from llm_conductor.exceptions import ProgressError
from llm_conductor.source_contracts.progress_types import (
    FileStageHeader,
    ImportJournal,
    LeafUpdate,
    WorkLeaf,
)

_Record = TypeVar('_Record', WorkLeaf, LeafUpdate, FileStageHeader)
_JOURNAL_FIELDS = frozenset({
    'operation_id', 'keys', 'points', 'before', 'expected', 'generations',
    'stale', 'cache_answers', 'headers',
})
_RECORD_TYPES = {record.__name__: record for record in (WorkLeaf, LeafUpdate, FileStageHeader)}


def _array(raw: object, label: str) -> list[Any]:
    if not isinstance(raw, list):
        raise TypeError(f'{label} must be an array')
    return raw


def _text(raw: object, label: str) -> str:
    if not isinstance(raw, str):
        raise TypeError(f'{label} must be a string')
    return raw


def _identity(raw: object, size: int, label: str) -> tuple[str, ...]:
    parts = _array(raw, label)
    if len(parts) != size:
        raise ValueError(f'{label} must have {size} components')
    return tuple(_text(part, label) for part in parts)


@cache
def _record_schema(name: str) -> tuple[
    frozenset[str], frozenset[str], dict[str, Any],
]:
    cls = _RECORD_TYPES[name]
    definitions = fields(cls)
    return (frozenset(field.name for field in definitions if field.default is MISSING),
            frozenset(field.name for field in definitions), get_type_hints(cls))


def _record(raw: object, cls: type[_Record]) -> _Record:
    if not isinstance(raw, dict):
        raise TypeError(f'{cls.__name__} must be an object')
    required, allowed, hints = _record_schema(cls.__name__)
    if required - raw.keys() or raw.keys() - allowed:
        raise ValueError(f'invalid {cls.__name__} fields')
    for name, hint in hints.items():
        if name not in raw:
            continue
        value = raw[name]
        if hint is int:
            if type(value) is not int or value < 1:
                raise ValueError(f'{name} must be a positive integer')
        elif hint == Optional[str] and value is None:
            continue
        else:
            _text(value, name)
    return cls(**raw)


def _parse_document(raw: object) -> ImportJournal:
    if not isinstance(raw, dict) or raw.keys() != _JOURNAL_FIELDS:
        raise ValueError('invalid journal fields')
    operation_id = _text(raw['operation_id'], 'operation_id')
    if not operation_id:
        raise ValueError('operation_id must not be empty')
    generations = {}
    for row in _array(raw['generations'], 'generations'):
        parts = _array(row, 'generation')
        if len(parts) != 3 or type(parts[2]) is not int or parts[2] < 0:
            raise ValueError('invalid stage generation')
        path, stage = _identity(parts[:2], 2, 'generation identity')
        if (path, stage) in generations:
            raise ValueError('duplicate stage generation')
        generations[path, stage] = parts[2]
    headers = {}
    for row in _array(raw['headers'], 'headers'):
        parts = _array(row, 'header')
        if len(parts) != 3:
            raise ValueError('invalid stage header')
        path, stage = _identity(parts[:2], 2, 'header identity')
        header = _record(parts[2], FileStageHeader) if parts[2] is not None else None
        if (path, stage) in headers or header is not None and (header.relative_path, header.stage) != (path, stage):
            raise ValueError('invalid or duplicate header identity')
        headers[path, stage] = header
    return ImportJournal(
        operation_id=operation_id,
        keys=tuple(_text(key, 'key') for key in _array(raw['keys'], 'keys')),
        points=tuple((path, stage, leaf) for path, stage, leaf in (
            _identity(row, 3, 'point') for row in _array(raw['points'], 'points'))),
        before=tuple(_record(row, WorkLeaf) for row in _array(raw['before'], 'before')),
        expected=tuple(_record(row, WorkLeaf) for row in _array(raw['expected'], 'expected')),
        generations=generations,
        stale=tuple((path, stage) for path, stage in (
            _identity(row, 2, 'stale view') for row in _array(raw['stale'], 'stale'))),
        cache_answers=tuple(_record(row, LeafUpdate) for row in _array(raw['cache_answers'], 'cache_answers')),
        headers=headers,
    )


def parse_import_journal(document: str) -> ImportJournal:
    """Decode a v2 journal, rejecting malformed records before restoration.

    Raises:
        ProgressError: The JSON or a nested record has an invalid structure.
    """
    try:
        return _parse_document(json.loads(document))
    except (ValueError, TypeError, KeyError) as exc:
        raise ProgressError(f'Invalid import journal: {exc}') from exc


def serialize_import_journal(journal: ImportJournal) -> str:
    """Encode typed journal data using the existing v2 field layout."""
    return json.dumps({
        'operation_id': journal.operation_id, 'keys': journal.keys, 'points': journal.points,
        'before': [asdict(row) for row in journal.before],
        'expected': [asdict(row) for row in journal.expected],
        'generations': [[*pair, generation] for pair, generation in sorted(journal.generations.items())],
        'headers': [[*pair, asdict(header) if header is not None else None]
                    for pair, header in sorted(journal.headers.items())],
        'stale': journal.stale,
        'cache_answers': [asdict(row) for row in journal.cache_answers],
    }, ensure_ascii=False)
