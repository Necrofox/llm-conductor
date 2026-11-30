# -*- coding: utf-8 -*-
"""SQLite apply of a review plan: one transaction, no cache files."""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from llm_conductor.constants import (
    PROGRESS_DB_FILENAME,
    PROGRESS_ORIGIN_IMPORT,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import ProgressStore, load_committed_leaves
from llm_conductor.core.resume import StageResumeSession
from llm_conductor.core.review import (
    ApplyPlan,
    LeafUpdate,
    ReviewEdit,
    ReviewRecord,
    build_apply_plan,
    classify_edits,
    index_leaves,
    package_document,
    parse_review_package,
)
from llm_conductor.exceptions import ProgressError
from tests.support import RecordingLogger


def _session(store, root: Path, logger, **kwargs) -> StageResumeSession:
    values = {
        'source': {'t': 'Hello'}, 'stage': STAGE_TRANSLATED, 'operation': 'translation',
        'relative_path': 'a.json', 'run_fingerprint': 'fp', 'source_digest': 'digest',
        'components_json': None, 'stage_path': str(root / 'stage.json'),
        'file_ops': FileOperations(), 'logger': logger, 'continue_mode': False,
        'save_interval': 0,
    }
    values.update(kwargs)
    return StageResumeSession(store=store, **values)


def _seed(root: Path):
    logger = RecordingLogger()
    store = ProgressStore.open(str(root), FileOperations(), logger, continue_mode=False)
    try:
        first = _session(store, root, logger)
        first.note_accepted('["t"]', 'shared', 'OLD', input_text='Hello')
        first.commit()
        second = _session(store, root, logger, relative_path='b.json')
        second.note_accepted('["t"]', 'shared', 'OLD', input_text='Hello')
        second.commit()
        same = _session(store, root, logger, relative_path='c.json')
        same.note_accepted('["t"]', 'shared', 'FIXED', input_text='Hello')
        same.commit()
        other = _session(store, root, logger, relative_path='d.json')
        other.note_accepted('["other"]', 'other-key', 'KEEP', input_text='Other')
        other.commit()
        redacted = _session(
            store, root, logger, stage=STAGE_REDACTED, operation='verification',
            run_fingerprint='fp-v',
        )
        redacted.note_accepted('["t"]', 'verify', 'OK(OLD)', input_text='OLD')
        redacted.commit()
        kept_redacted = _session(
            store, root, logger, relative_path='d.json', stage=STAGE_REDACTED,
            operation='verification', run_fingerprint='fp-v',
        )
        kept_redacted.note_accepted('["other"]', 'verify-d', 'OK(KEEP)', input_text='KEEP')
        kept_redacted.commit()
    finally:
        store.close()


def _rows(root: Path):
    connection = sqlite3.connect(root / PROGRESS_DB_FILENAME)
    try:
        return connection.execute(
            'SELECT relative_path, stage, leaf_path, value, revision, origin FROM leaf '
            'ORDER BY relative_path, stage, leaf_path'
        ).fetchall()
    finally:
        connection.close()


def _edit_plan(root: Path):
    leaves = load_committed_leaves(str(root), FileOperations())
    translated = next(
        leaf for leaf in leaves
        if leaf.relative_path == 'a.json' and leaf.stage == STAGE_TRANSLATED
    )
    record = ReviewRecord(
        relative_path=translated.relative_path, stage=translated.stage,
        leaf_path=('t',), cache_key=translated.cache_key, revision=translated.revision,
        input_digest=translated.input_digest, run_fingerprint=translated.run_fingerprint,
        source='Hello', reference=None, baseline=translated.value, answer='FIXED',
    )
    edits = classify_edits(
        parse_review_package(package_document([record])), index_leaves(leaves),
    )
    return leaves, build_apply_plan(edits, leaves)


def test_apply_updates_every_changed_sibling_and_drops_dependent_verification(tmp_path):
    root = tmp_path / 'result'
    _seed(root)
    _leaves, plan = _edit_plan(root)
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        store.apply_review(plan)
    finally:
        store.close()

    rows = {row[:3]: row[3:] for row in _rows(root)}
    assert rows[('a.json', STAGE_TRANSLATED, '["t"]')] == ('FIXED', 2, PROGRESS_ORIGIN_IMPORT)
    assert rows[('b.json', STAGE_TRANSLATED, '["t"]')] == ('FIXED', 2, PROGRESS_ORIGIN_IMPORT)
    assert rows[('c.json', STAGE_TRANSLATED, '["t"]')][:2] == ('FIXED', 1)
    assert rows[('c.json', STAGE_TRANSLATED, '["t"]')][2] != PROGRESS_ORIGIN_IMPORT
    assert ('a.json', STAGE_REDACTED, '["t"]') not in rows
    assert rows[('d.json', STAGE_REDACTED, '["other"]')][0] == 'OK(KEEP)'
    assert not list(root.glob('*cache*'))


def test_failed_apply_rolls_back_the_whole_plan(tmp_path):
    root = tmp_path / 'result'
    _seed(root)
    before = _rows(root)
    leaves = load_committed_leaves(str(root), FileOperations())
    first = next(leaf for leaf in leaves if leaf.relative_path == 'a.json' and leaf.stage == STAGE_TRANSLATED)
    second = next(leaf for leaf in leaves if leaf.relative_path == 'b.json')
    plan = ApplyPlan(updates=(
        LeafUpdate(
            first.relative_path, first.stage, first.leaf_path, first.cache_key,
            'FIXED', 2, PROGRESS_ORIGIN_IMPORT, first.revision,
        ),
        LeafUpdate(
            second.relative_path, second.stage, second.leaf_path, second.cache_key,
            'FIXED', 2, PROGRESS_ORIGIN_IMPORT, 99,
        ),
    ))
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        with pytest.raises(ProgressError, match='changed'):
            store.apply_review(plan)
        assert _rows(root) == before
    finally:
        store.close()


def test_redacted_edit_keeps_translations(tmp_path):
    root = tmp_path / 'result'
    _seed(root)
    leaves = load_committed_leaves(str(root), FileOperations())
    redacted = next(leaf for leaf in leaves if leaf.stage == STAGE_REDACTED and leaf.relative_path == 'a.json')
    record = ReviewRecord(
        relative_path=redacted.relative_path, stage=redacted.stage, leaf_path=('t',),
        cache_key=redacted.cache_key, revision=redacted.revision,
        input_digest=redacted.input_digest, run_fingerprint=redacted.run_fingerprint,
        source='OLD', reference='Hello', baseline=redacted.value, answer='BETTER',
    )
    edits = (ReviewEdit(record, redacted),)
    plan = build_apply_plan(edits, leaves)
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        store.apply_review(plan)
    finally:
        store.close()
    rows = {row[:3]: row[3:] for row in _rows(root)}
    assert rows[('a.json', STAGE_TRANSLATED, '["t"]')][0] == 'OLD'
    assert rows[('a.json', STAGE_REDACTED, '["t"]')] == ('BETTER', 2, PROGRESS_ORIGIN_IMPORT)


def test_interrupted_apply_review_rolls_back(tmp_path):
    root = tmp_path / 'result'
    _seed(root)
    before = _rows(root)
    _leaves, plan = _edit_plan(root)
    assert plan.updates
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        @contextmanager
        def interrupt_commit():
            store._conn.execute('BEGIN IMMEDIATE')
            try:
                yield
                raise KeyboardInterrupt
            finally:
                if store._conn.in_transaction:
                    store._conn.rollback()

        store._transaction = interrupt_commit
        with pytest.raises(KeyboardInterrupt):
            store.apply_review(plan)
        assert not store._conn.in_transaction
    finally:
        store.close()
    assert _rows(root) == before


def test_second_apply_of_an_empty_plan_does_not_rewrite_rows(tmp_path):
    root = tmp_path / 'result'
    _seed(root)
    before = _rows(root)
    store = ProgressStore.open_existing(str(root), FileOperations(), RecordingLogger())
    try:
        store.apply_review(ApplyPlan())
        assert store.commit_count == 0
    finally:
        store.close()
    assert _rows(root) == before
