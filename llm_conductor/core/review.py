# -*- coding: utf-8 -*-
"""
Review-package schema, diff, and apply plan.

The package is the explicit interchange for accepted leaves. Parsing and
planning are pure: they do not open SQLite, the cache, or the model. A
caller applies the plan in one progress transaction.
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from llm_conductor.constants import (
    INPUT_FROZEN_DRAFT,
    INPUT_UNKNOWN,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_ORIGIN_IMPORT,
    PROGRESS_ORIGIN_MODEL,
    REVIEW_KIND,
    REVIEW_SCHEMA_VERSION,
    STAGE_FINAL,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.paths import host_relative_path
from llm_conductor.core.progress_types import (
    ApplyPlan,
    ImportJournal,
    LeafDelete,
    LeafIdentity,
    LeafUpdate,
    ReviewSnapshot,
    StageIdentity,
    UndoPlan,
    WorkLeaf,
)
from llm_conductor.exceptions import ProgressError, ReviewError

_PACKAGE_FIELDS = frozenset({'schema_version', 'kind', 'records'})
_RECORD_FIELDS = frozenset({
    'relative_path', 'stage', 'leaf_path', 'cache_key', 'revision',
    'input_digest', 'run_fingerprint', 'source', 'reference', 'baseline', 'answer',
})
_STAGES = frozenset({STAGE_TRANSLATED, STAGE_REDACTED})
_LeafKey = LeafIdentity


def leaf_path_key(segments: Sequence[Any]) -> str:
    """Encode path segments the same way as ``KeyPath.report_key``."""
    return json.dumps(list(segments), separators=(',', ':'), ensure_ascii=False)


@dataclass(frozen=True)
class ReviewRecord:
    """One package record. Only ``answer`` is an edit; the rest is identity."""

    relative_path: str
    stage: str
    leaf_path: Tuple[Any, ...]
    cache_key: str
    revision: int
    input_digest: Optional[str]
    run_fingerprint: str
    source: Optional[str]
    reference: Optional[str]
    baseline: str
    answer: str

    @property
    def leaf_path_key(self) -> str:
        """Compact JSON path stored in the progress database."""
        return leaf_path_key(self.leaf_path)

    def to_json(self) -> Dict[str, Any]:
        """Object field order of the interchange file."""
        return {
            'relative_path': self.relative_path,
            'stage': self.stage,
            'leaf_path': list(self.leaf_path),
            'cache_key': self.cache_key,
            'revision': self.revision,
            'input_digest': self.input_digest,
            'run_fingerprint': self.run_fingerprint,
            'source': self.source,
            'reference': self.reference,
            'baseline': self.baseline,
            'answer': self.answer,
        }


@dataclass(frozen=True)
class ReviewPackage:
    """A parsed review package."""

    records: Tuple[ReviewRecord, ...]


@dataclass(frozen=True)
class ReviewEdit:
    """A record whose answer differs from the exported baseline and the row."""

    record: ReviewRecord
    leaf: WorkLeaf


@dataclass(frozen=True)
class CacheSeed:
    """One accepted answer to place in the enabled LLM cache on continue."""

    stage: str
    cache_key: str
    value: str
    fingerprints_json: Optional[str]


@dataclass(frozen=True)
class CachePopulation:
    """Canonical imported answers, plus cache seeds for continue."""

    imports: Dict[str, str]
    seeds: Tuple[CacheSeed, ...]


def _optional_text(raw: Any, label: str) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ReviewError(f"{label} must be a string or null")
    return raw


def _required_text(raw: Any, label: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise ReviewError(f"{label} must be a non-empty string")
    return raw


def _parse_leaf_path(raw: Any, label: str) -> Tuple[Any, ...]:
    if isinstance(raw, str):
        raise ReviewError(f"{label} leaf_path must be a JSON array of segments")
    if not isinstance(raw, list):
        raise ReviewError(f"{label} leaf_path must be a JSON array of segments")
    segments: List[Any] = []
    for segment in raw:
        if isinstance(segment, bool) or not isinstance(segment, (str, int)):
            raise ReviewError(f"{label} leaf_path segments must be strings or integers")
        segments.append(segment)
    return tuple(segments)


def _parse_record(raw: Any, index: int) -> ReviewRecord:
    label = f"review record {index}"
    if not isinstance(raw, dict):
        raise ReviewError(f"{label} must be a JSON object")
    extra = set(raw) - _RECORD_FIELDS
    missing = _RECORD_FIELDS - set(raw)
    if extra or missing:
        detail = []
        if missing:
            detail.append("missing " + ", ".join(sorted(missing)))
        if extra:
            detail.append("unknown " + ", ".join(sorted(extra)))
        raise ReviewError(f"{label} fields: " + "; ".join(detail))
    relative_path = _required_text(raw['relative_path'], f"{label} relative_path")
    try:
        host_relative_path(relative_path)
    except ValueError as exc:
        raise ReviewError(f"{label} relative_path must be a portable relative path") from exc
    if '\\' in relative_path:
        raise ReviewError(f"{label} relative_path must be a portable relative path")
    stage = raw['stage']
    if not isinstance(stage, str) or stage not in _STAGES:
        raise ReviewError(f"{label} stage must be translated or redacted")
    leaf_path = _parse_leaf_path(raw['leaf_path'], label)
    cache_key = _required_text(raw['cache_key'], f"{label} cache_key")
    revision = raw['revision']
    if type(revision) is not int or revision < 1:
        raise ReviewError(f"{label} revision must be an integer >= 1")
    input_digest = _optional_text(raw['input_digest'], f"{label} input_digest")
    run_fingerprint = _required_text(raw['run_fingerprint'], f"{label} run_fingerprint")
    source = _optional_text(raw['source'], f"{label} source")
    reference = _optional_text(raw['reference'], f"{label} reference")
    baseline = raw['baseline']
    answer = raw['answer']
    if not isinstance(baseline, str) or not isinstance(answer, str):
        raise ReviewError(f"{label} baseline and answer must be strings")
    return ReviewRecord(
        relative_path=relative_path,
        stage=stage,
        leaf_path=leaf_path,
        cache_key=cache_key,
        revision=revision,
        input_digest=input_digest,
        run_fingerprint=run_fingerprint,
        source=source,
        reference=reference,
        baseline=baseline,
        answer=answer,
    )


def _where(record: ReviewRecord) -> str:
    return f"{record.relative_path} stage {record.stage} leaf {record.leaf_path_key}"


def _identity_matches(record: ReviewRecord, row: WorkLeaf) -> bool:
    return (
        row.value == record.baseline
        and row.cache_key == record.cache_key
        and row.input_digest == record.input_digest
        and row.run_fingerprint == record.run_fingerprint
    )


def operation_for_stage(stage: str) -> str:
    """Pipeline operation stored for a progress stage."""
    if stage == STAGE_TRANSLATED:
        return OPERATION_TRANSLATION
    if stage == STAGE_REDACTED:
        return OPERATION_VERIFICATION
    raise ReviewError(f"review stage {stage!r} is not a progress stage")


def string_at(tree: Any, segments: Sequence[Any]) -> Optional[str]:
    """Return the string at a structural path, or None when it is absent."""
    node = tree
    for segment in segments:
        if isinstance(node, dict) and isinstance(segment, str) and segment in node:
            node = node[segment]
            continue
        if isinstance(node, list) and type(segment) is int and 0 <= segment < len(node):
            node = node[segment]
            continue
        return None
    if isinstance(node, str):
        return node
    return None


def package_document(records: Sequence[ReviewRecord]) -> Dict[str, Any]:
    """Build the JSON object written by export."""
    ordered = sorted(records, key=lambda record: (
        record.relative_path, record.stage, record.leaf_path_key,
    ))
    return {
        'schema_version': REVIEW_SCHEMA_VERSION,
        'kind': REVIEW_KIND,
        'records': [record.to_json() for record in ordered],
    }


def parse_review_package(data: Any) -> ReviewPackage:
    """
    Parse a review package.

    Raises:
        ReviewError: The document is not this schema, or a record is malformed.
    """
    if not isinstance(data, dict):
        raise ReviewError("review package must be a JSON object")
    extra = set(data) - _PACKAGE_FIELDS
    if extra:
        raise ReviewError(
            "review package has unknown fields: " + ", ".join(sorted(extra))
        )
    if type(data.get('schema_version')) is not int or data['schema_version'] != REVIEW_SCHEMA_VERSION:
        raise ReviewError(
            f"review package schema_version must be {REVIEW_SCHEMA_VERSION}; old packages cannot be migrated. "
            "Import pending edits with the old release before upgrading, or re-export and transfer edits afterward."
        )
    if data.get('kind') != REVIEW_KIND:
        raise ReviewError(f"review package kind must be {REVIEW_KIND!r}")
    raw_records = data.get('records')
    if not isinstance(raw_records, list):
        raise ReviewError("review package records must be an array")
    seen: Dict[_LeafKey, int] = {}
    records: List[ReviewRecord] = []
    for index, raw in enumerate(raw_records):
        record = _parse_record(raw, index)
        identity = (record.relative_path, record.stage, record.leaf_path_key)
        if identity in seen:
            raise ReviewError(f"duplicate review record {_where(record)}")
        seen[identity] = index
        records.append(record)
    return ReviewPackage(tuple(records))


def classify_edits(
    package: ReviewPackage,
    leaves: Mapping[_LeafKey, WorkLeaf],
) -> Tuple[ReviewEdit, ...]:
    """
    Split a package into real edits.

    An unchanged answer is skipped, including when the stored revision has
    moved on. A changed answer whose identity is no longer current rejects
    the whole package.

    Raises:
        ReviewError: Any record is stale, conflicting, or tampered.
    """
    edits: List[ReviewEdit] = []
    answers: Dict[str, str] = {}
    for record in package.records:
        row = leaves.get((record.relative_path, record.stage, record.leaf_path_key))
        if record.answer == record.baseline:
            continue
        if row is None:
            raise ReviewError(
                f"review edit {_where(record)} does not match an accepted leaf"
            )
        if row.revision != record.revision or not _identity_matches(record, row):
            raise ReviewError(f"stale review edit {_where(record)}")
        if not row.input_digest:
            raise ReviewError(
                f"review edit {_where(record)} has no input digest; "
                "continue the run once before editing it"
            )
        previous = answers.get(record.cache_key)
        if previous is not None and previous != record.answer:
            raise ReviewError(
                "review package has two different answers for one cache key"
            )
        answers[record.cache_key] = record.answer
        edits.append(ReviewEdit(record=record, leaf=row))
    return tuple(edits)


def build_apply_plan(
    edits: Sequence[ReviewEdit],
    leaves: Sequence[WorkLeaf],
) -> ApplyPlan:
    """
    Expand real edits to every matching leaf in the work.

    A leaf that already stores the canonical answer keeps its revision and
    origin. A translation whose value changes drops the verification row at
    the same path. Two distinct answers for one key never reach this function.

    Raises:
        ReviewError: A verification edit targets a leaf this plan invalidates.
    """
    if not edits:
        return ApplyPlan()
    canonical = {edit.record.cache_key: edit.record.answer for edit in edits}
    by_key: Dict[str, List[WorkLeaf]] = defaultdict(list)
    index: Dict[_LeafKey, WorkLeaf] = {}
    for leaf in leaves:
        by_key[leaf.cache_key].append(leaf)
        index[(leaf.relative_path, leaf.stage, leaf.leaf_path)] = leaf

    updates: List[LeafUpdate] = []
    changed_translations: List[_LeafKey] = []
    for cache_key, answer in canonical.items():
        for leaf in by_key.get(cache_key, []):
            if leaf.value == answer:
                continue
            updates.append(LeafUpdate(
                relative_path=leaf.relative_path,
                stage=leaf.stage,
                leaf_path=leaf.leaf_path,
                cache_key=leaf.cache_key,
                value=answer,
                revision=leaf.revision + 1,
                origin=PROGRESS_ORIGIN_IMPORT,
                expected_revision=leaf.revision,
            ))
            if leaf.stage == STAGE_TRANSLATED:
                changed_translations.append((leaf.relative_path, leaf.stage, leaf.leaf_path))

    edited_redacted = {
        (edit.leaf.relative_path, edit.leaf.leaf_path)
        for edit in edits
        if edit.leaf.stage == STAGE_REDACTED
    }
    deletes: List[LeafDelete] = []
    for relative_path, _stage, leaf_path in changed_translations:
        dependent = index.get((relative_path, STAGE_REDACTED, leaf_path))
        if (relative_path, leaf_path) in edited_redacted and (
            dependent is None or dependent.input_kind != INPUT_FROZEN_DRAFT
        ):
            raise ReviewError(
                f"translation edit invalidates verification of {relative_path} "
                f"leaf {leaf_path}; remove that verification edit and import again"
            )
        if dependent is not None and dependent.input_kind != INPUT_FROZEN_DRAFT:
            deletes.append(LeafDelete(relative_path, STAGE_REDACTED, leaf_path))
    affected_keys = set(canonical)
    affected_keys.update(index[(row.relative_path, row.stage, row.leaf_path)].cache_key for row in deletes)
    return ApplyPlan(tuple(updates), tuple(deletes),
                     tuple(row for row in leaves if row.cache_key in affected_keys),
                     tuple(sorted(affected_keys)))


def canonical_imported_answers(leaves: Sequence[WorkLeaf]) -> Dict[str, str]:
    """Resolve imported answers across the entire accepted work.

    Raises:
        ProgressError: A full request key has conflicting imported answers.
    """
    answers: Dict[str, str] = {}
    for leaf in leaves:
        if leaf.origin != PROGRESS_ORIGIN_IMPORT:
            continue
        if leaf.cache_key in answers and answers[leaf.cache_key] != leaf.value:
            raise ProgressError("accepted progress has two imported answers for one cache key")
        answers[leaf.cache_key] = leaf.value
    return answers


def cache_population(leaves: Sequence[WorkLeaf]) -> CachePopulation:
    """
    Resolve continue's cache seeds from committed leaves.

    Imported keys must already share one value. Model keys are seeded only
    when every accepted row of that key stores that same value.

    Raises:
        ProgressError: One imported cache key has two accepted answers.
    """
    grouped: Dict[str, List[WorkLeaf]] = defaultdict(list)
    for leaf in leaves:
        grouped[leaf.cache_key].append(leaf)
    imports = canonical_imported_answers(leaves)
    seeds: List[CacheSeed] = []
    for cache_key, group in grouped.items():
        imported = [leaf for leaf in group if leaf.origin == PROGRESS_ORIGIN_IMPORT]
        if imported:
            value = imports[cache_key]
            seeds.append(CacheSeed(
                stage=imported[0].stage,
                cache_key=cache_key,
                value=value,
                fingerprints_json=imported[0].fingerprints_json,
            ))
            continue
        model = [leaf for leaf in group if leaf.origin == PROGRESS_ORIGIN_MODEL]
        if not model:
            continue
        values = {leaf.value for leaf in group}
        if len(values) != 1:
            continue
        seeds.append(CacheSeed(
            stage=model[0].stage,
            cache_key=cache_key,
            value=model[0].value,
            fingerprints_json=model[0].fingerprints_json,
        ))
    return CachePopulation(imports=imports, seeds=tuple(seeds))


def index_leaves(leaves: Sequence[WorkLeaf]) -> Dict[_LeafKey, WorkLeaf]:
    """Index accepted leaves by file, stage, and compact path."""
    return {
        (leaf.relative_path, leaf.stage, leaf.leaf_path): leaf
        for leaf in leaves
    }


def affected_views(plan: ApplyPlan) -> tuple[StageIdentity, ...]:
    """Return the stage and final views requiring publication after apply."""
    rows: tuple[LeafUpdate | LeafDelete, ...] = (*plan.updates, *plan.deletes)
    views = {(row.relative_path, row.stage) for row in rows}
    views.update((row.relative_path, STAGE_FINAL) for row in rows)
    return tuple(sorted(views))


def build_import_journal(plan: ApplyPlan, before: ReviewSnapshot,
                         after: ReviewSnapshot, operation_id: str) -> ImportJournal:
    """Capture the restoration boundary without IO or transaction effects."""
    rows: tuple[LeafUpdate | LeafDelete, ...] = (*plan.updates, *plan.deletes)
    points = {(row.relative_path, row.stage, row.leaf_path) for row in rows}
    old = tuple(row for row in before.leaves if (row.relative_path, row.stage, row.leaf_path) in points)
    keys = {row.cache_key for row in old}
    independent = {(row.relative_path, row.leaf_path) for row in before.leaves
                   if row.stage == STAGE_REDACTED and row.input_kind == INPUT_FROZEN_DRAFT}
    # Track missing dependent verification as well as existing answers.
    points.update((row.relative_path, STAGE_REDACTED, row.leaf_path)
                  for row in before.leaves if row.stage == STAGE_TRANSLATED and row.cache_key in keys
                  and (row.relative_path, row.leaf_path) not in independent)
    expected = tuple(row for row in after.leaves
                     if row.cache_key in keys or (row.relative_path, row.stage, row.leaf_path) in points)
    pairs = {(row.relative_path, row.stage) for row in expected} | {(point[0], point[1]) for point in points}
    return ImportJournal(
        operation_id=operation_id, keys=tuple(sorted(keys)), points=tuple(sorted(points)),
        before=old, expected=expected,
        generations={pair: after.generations.get(pair, 0) for pair in sorted(pairs)},
        stale=affected_views(plan), cache_answers=plan.updates,
        headers={pair: after.headers.get(pair) for pair in sorted(pairs)},
    )


def _answer_signature(row: WorkLeaf) -> tuple[str, str, int, str, str, str]:
    return (row.cache_key, row.value, row.revision, row.origin,
            row.run_fingerprint, row.operation)


def build_undo_plan(snapshot: ReviewSnapshot) -> UndoPlan:
    """Validate the entire affected region and plan an atomic restoration.

    Raises:
        ReviewError: Undo is unavailable or subsequent progress conflicts.
    """
    journal = snapshot.journal
    if journal is None:
        raise ReviewError('No import is available to undo')
    keys = set(journal.keys)
    points = set(journal.points)
    expected = journal.expected
    translated_paths = {(r.relative_path, r.leaf_path) for r in expected if r.stage == STAGE_TRANSLATED}
    current = [r for r in snapshot.leaves
               if r.cache_key in keys or (r.relative_path, r.stage, r.leaf_path) in points or (
                   r.stage == STAGE_REDACTED and r.input_kind != INPUT_FROZEN_DRAFT
                   and (r.relative_path, r.leaf_path) in translated_paths)]
    # Resume may fill previously missing audit metadata. It does not change an
    # accepted answer's identity or constitute dependent progress.
    old_index, new_index = index_leaves(expected), index_leaves(current)
    errors = []
    for identity in sorted(old_index.keys() | new_index.keys()):
        old, new = old_index.get(identity), new_index.get(identity)
        metadata_changed = old is not None and new is not None and (
            old.input_digest is not None and old.input_digest != new.input_digest
            or old.fingerprints_json is not None and old.fingerprints_json != new.fingerprints_json
            or old.input_kind != INPUT_UNKNOWN and old.input_kind != new.input_kind
        )
        if old is None or new is None or _answer_signature(old) != _answer_signature(new) or metadata_changed:
            errors.append(f'{identity[0]} stage {identity[1]} leaf {identity[2]}: '
                          'accepted progress changed after import')
    for (path, stage), generation in journal.generations.items():
        if snapshot.generations.get((path, stage), 0) != generation:
            errors.append(f'{path} stage {stage}: stage was replaced after import')
    for (path, stage), old_header in journal.headers.items():
        current_header = snapshot.headers.get((path, stage))
        if old_header is None:
            continue
        if current_header is None or any(
            getattr(old_header, field) is not None and getattr(current_header, field) != getattr(old_header, field)
            for field in ('operation', 'run_fingerprint', 'source_digest', 'components_json')
        ):
            errors.append(f'{path} stage {stage}: accepted stage identity changed after import')
    if errors:
        raise ReviewError('Undo is not applicable; nothing was restored:\n' + '\n'.join(errors))
    return UndoPlan(journal.operation_id, journal.before, tuple(sorted(keys)), journal.stale)
