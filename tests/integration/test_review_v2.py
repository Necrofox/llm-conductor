"""Migration, restoration rollback, and cache crash boundaries."""
import json
import sqlite3
from contextlib import closing

import pytest

from llm_conductor.cli.cache_reconcile import reconcile_caches
from llm_conductor.constants import (
    CACHE_REVIEW_OPERATION,
    PROGRESS_MIGRATION_SNAPSHOT_FILENAME,
)
from llm_conductor.core import progress
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import ProgressStore, load_review_snapshot
from llm_conductor.exceptions import (
    FileOperationError,
    ProgressError,
    ReviewError,
    RunInterrupted,
)
from tests.integration.test_review_store import _edit_plan, _seed, _session
from tests.support import RecordingLogger


def open_store(root, ops=None):
    return ProgressStore.open_existing(str(root), ops or FileOperations(), RecordingLogger())


def legacy(root, version):
    root.mkdir()
    with closing(sqlite3.connect(root / 'progress.sqlite')) as connection, connection:
        connection.executescript(progress._CREATE_SCHEMA)
        connection.execute('INSERT INTO meta VALUES (?,?)', ('schema', '1'))
        connection.execute("INSERT INTO file_stage VALUES ('a.json','translated','translation','fp',NULL,NULL)")
        connection.execute("INSERT INTO leaf VALUES ('a.json','translated','[\"a\"]','key','OLD',4,'model',NULL,NULL)")
        connection.execute(f'PRAGMA user_version={version}')


@pytest.mark.parametrize('version', [0, 1])
def test_legacy_preview_and_transactional_migration(tmp_path, version):
    root = tmp_path / 'work'
    legacy(root, version)
    old = (root / 'progress.sqlite').read_bytes()
    snapshot = load_review_snapshot(str(root), FileOperations())
    assert snapshot.journal is None and snapshot.leaves[0].revision == 4
    assert (root / 'progress.sqlite').read_bytes() == old
    assert not (root / PROGRESS_MIGRATION_SNAPSHOT_FILENAME).exists()
    with_old_previous = root / 'progress.sqlite.previous'
    with_old_previous.write_bytes(b'independent fresh-run backup')
    store = open_store(root)
    try:
        assert store._conn.execute('PRAGMA user_version').fetchone()[0] == 2
        assert store.review_snapshot().leaves == snapshot.leaves
        assert store.review_snapshot().journal is None
    finally:
        store.close()
    with closing(sqlite3.connect(root / PROGRESS_MIGRATION_SNAPSHOT_FILENAME)) as connection, connection:
        assert connection.execute('PRAGMA user_version').fetchone()[0] == version
        assert connection.execute('SELECT value,revision FROM leaf').fetchone() == ('OLD', 4)
    assert with_old_previous.read_bytes() == b'independent fresh-run backup'


@pytest.mark.parametrize('point', ['backup', 'ddl'])
def test_migration_failure_leaves_old_database_working(tmp_path, monkeypatch, point):
    root = tmp_path / 'work'
    legacy(root, 1)
    before = (root / 'progress.sqlite').read_bytes()
    ops = FileOperations()
    if point == 'backup':
        def fail(*args, **kwargs):
            raise FileOperationError('backup failed')
        monkeypatch.setattr(ops, 'write_binary_atomic', fail)
    else:
        original = progress.create_v2

        def fail(connection):
            original(connection)
            raise sqlite3.OperationalError('migration failed after DDL')
        monkeypatch.setattr(progress, 'create_v2', fail)
    with pytest.raises(ProgressError):
        open_store(root, ops)
    assert (root / 'progress.sqlite').read_bytes() == before
    assert load_review_snapshot(str(root), FileOperations()).leaves[0].value == 'OLD'


@pytest.mark.parametrize('point', ['import', 'undo'])
def test_interrupt_rolls_back_rows_and_journal_together(tmp_path, monkeypatch, point):
    _seed(tmp_path)
    _, plan = _edit_plan(tmp_path)
    store = open_store(tmp_path)
    try:
        if point == 'undo':
            store.apply_review(plan)
        before = store.review_snapshot()
        name = 'record_import' if point == 'import' else 'restore_import'
        original = getattr(progress, name)

        def fail(*args):
            original(*args)
            raise RunInterrupted('SIGINT')
        monkeypatch.setattr(progress, name, fail)
        with pytest.raises(RunInterrupted):
            store.apply_review(plan) if point == 'import' else store.undo_import()
        assert store.review_snapshot() == before
    finally:
        store.close()


def test_undo_restores_distinct_model_answers(tmp_path):
    _seed(tmp_path)
    store = open_store(tmp_path)
    try:
        store._conn.execute("UPDATE leaf SET value='DIFFERENT' WHERE relative_path='b.json'")
        before = store.review_snapshot()
        _, plan = _edit_plan(tmp_path)
        store.apply_review(plan)
        store.undo_import()
        restored = store.review_snapshot()
        assert [(r.relative_path, r.stage, r.value, r.origin) for r in restored.leaves] == [
            (r.relative_path, r.stage, r.value, r.origin) for r in before.leaves]
    finally:
        store.close()


def test_apply_rechecks_entire_key_group(tmp_path):
    _seed(tmp_path)
    _, plan = _edit_plan(tmp_path)
    store = open_store(tmp_path)
    try:
        store._conn.execute("UPDATE leaf SET value='NEW' WHERE relative_path='c.json'")
        before = store.review_snapshot()
        with pytest.raises(ProgressError, match='key group changed'):
            store.apply_review(plan)
        assert store.review_snapshot() == before
    finally:
        store.close()


def test_unknown_verification_is_journaled_and_frozen_verification_is_preserved(tmp_path):
    _seed(tmp_path)
    store = open_store(tmp_path)
    try:
        store._conn.execute("UPDATE leaf SET input_kind='frozen_draft' WHERE stage='redacted'")
        _, plan = _edit_plan(tmp_path)
        assert not plan.deletes
        store._conn.execute("UPDATE leaf SET input_kind='unknown' WHERE stage='redacted'")
        _, plan = _edit_plan(tmp_path)
        assert len(plan.deletes) == 1
        store.apply_review(plan)
        assert any(row.input_kind == 'unknown' and row.stage == 'redacted'
                   for row in store.review_snapshot().journal.before)
        store.undo_import()
        assert any(r.stage == 'redacted' and r.input_kind == 'unknown'
                   for r in store.review_snapshot().leaves)
    finally:
        store.close()


def test_frozen_input_becoming_managed_blocks_undo(tmp_path):
    _seed(tmp_path)
    store = open_store(tmp_path)
    try:
        store._conn.execute("UPDATE leaf SET input_kind='frozen_draft' WHERE stage='redacted'")
        _, plan = _edit_plan(tmp_path)
        store.apply_review(plan)
        store._conn.execute("UPDATE leaf SET input_kind='accepted_translation' "
                            "WHERE relative_path='a.json' AND stage='redacted'")
        with pytest.raises(ReviewError, match='progress changed'):
            store.undo_import()
        assert store.review_snapshot().journal is not None
    finally:
        store.close()


def test_changed_request_metadata_blocks_undo(tmp_path):
    _seed(tmp_path)
    _, plan = _edit_plan(tmp_path)
    store = open_store(tmp_path)
    try:
        store.apply_review(plan)
        store._conn.execute("UPDATE leaf SET input_digest='changed' WHERE relative_path='a.json'")
        with pytest.raises(ReviewError, match='progress changed'):
            store.undo_import()
    finally:
        store.close()


def test_fresh_recreation_keeps_permanent_revision_high_water(tmp_path):
    _seed(tmp_path)
    store = open_store(tmp_path)
    try:
        old = store.fetch_leaves('a.json', 'translated')['["t"]']
        session = _session(store, tmp_path, RecordingLogger())
        session.note_accepted('["t"]', old.cache_key, old.value, input_text='Hello')
        session.commit()
        assert store.fetch_leaves('a.json', 'translated')['["t"]'].revision > old.revision
    finally:
        store.close()


def test_new_verification_of_unchanged_key_group_member_conflicts(tmp_path):
    _seed(tmp_path)
    _, plan = _edit_plan(tmp_path)
    store = open_store(tmp_path)
    try:
        store.apply_review(plan)
        session = _session(store, tmp_path, RecordingLogger(), relative_path='c.json',
                           stage='redacted', operation='verification')
        session.note_accepted('["t"]', 'new-verification', 'NEW', input_text='FIXED')
        session.commit()
        with pytest.raises(ReviewError, match='progress changed'):
            store.undo_import()
    finally:
        store.close()


@pytest.mark.parametrize('written', [False, True])
def test_uncertain_write_is_reconciled_without_deleting_unwritten_values(tmp_path, written):
    root = tmp_path / 'work'
    _seed(root)
    _, plan = _edit_plan(root)
    cache = tmp_path / 'cache'
    cache.mkdir()
    store = open_store(root)
    ops = FileOperations()
    path = cache / 'translation_cache.json'
    try:
        store.apply_review(plan)
        entries = {'shared': {'value': 'FIXED'}}
        store.prepare_cache_write(str(cache), 'translation', entries)
        assert CACHE_REVIEW_OPERATION in entries['shared']
        payload = entries if written else {'shared': {'value': 'FOREIGN'}}
        ops.write_json_atomic(str(path), {**payload, 'unrelated': {'value': 'KEEP'}})
        store.undo_import()
        reconcile_caches(store, ops, RecordingLogger())
        data = json.loads(path.read_text())
        assert data['unrelated']['value'] == 'KEEP'
        assert ('shared' not in data) if written else data['shared']['value'] == 'FOREIGN'
        assert store.cache_obligations() == []
    finally:
        store.close()


@pytest.mark.parametrize('point', ['save', 'acknowledge'])
def test_cleanup_failure_survives_restart_and_retries_idempotently(tmp_path, monkeypatch, point):
    root = tmp_path / 'work'
    _seed(root)
    _, plan = _edit_plan(root)
    cache = tmp_path / 'cache'
    cache.mkdir()
    store = open_store(root)
    ops = FileOperations()
    try:
        store.apply_review(plan)
        entries = {'shared': {'value': 'FIXED'}}
        store.prepare_cache_write(str(cache), 'translation', entries)
        ops.write_json_atomic(str(cache / 'translation_cache.json'), entries)
        store.confirm_cache_write(str(cache), 'translation', entries)
        store.undo_import()
        with monkeypatch.context() as patch:
            def fail(*args, **kwargs):
                raise FileOperationError('injected failure')
            patch.setattr(ops if point == 'save' else store,
                          'write_json_atomic' if point == 'save' else 'finish_cache_obligation', fail)
            assert reconcile_caches(store, ops, RecordingLogger())
        assert store.cache_obligations()
    finally:
        store.close()

    store = open_store(root)
    try:
        assert reconcile_caches(store, FileOperations(), RecordingLogger()) == ()
        assert store.cache_obligations() == []
        assert store.review_snapshot().journal is None
    finally:
        store.close()


def test_corrupt_nested_journal_rejects_preview_and_undo_without_mutation(tmp_path):
    _seed(tmp_path)
    _, plan = _edit_plan(tmp_path)
    store = open_store(tmp_path)
    try:
        store.apply_review(plan)
        document = json.loads(store._conn.execute('SELECT document FROM review_journal').fetchone()[0])
        document['before'][0]['revision'] = True
        store._conn.execute('UPDATE review_journal SET document=?', (json.dumps(document),))
        before = (tmp_path / 'progress.sqlite').read_bytes()
        with pytest.raises(ProgressError, match='Invalid import journal'):
            load_review_snapshot(str(tmp_path), FileOperations())
        with pytest.raises(ProgressError, match='Invalid import journal'):
            store.undo_import()
        assert (tmp_path / 'progress.sqlite').read_bytes() == before
    finally:
        store.close()


@pytest.mark.parametrize('opening', ['fresh', 'continue', 'existing'])
@pytest.mark.parametrize('damage', ['leaf_metadata', 'stage_metadata', 'input_kind', 'revision_trigger'])
def test_writable_v2_open_rejects_incomplete_schema_without_changes(tmp_path, opening, damage):
    _seed(tmp_path)
    statements = {
        'leaf_metadata': 'ALTER TABLE leaf DROP COLUMN fingerprints_json',
        'stage_metadata': 'ALTER TABLE file_stage DROP COLUMN components_json',
        'input_kind': 'ALTER TABLE leaf DROP COLUMN input_kind',
        'revision_trigger': 'DROP TRIGGER leaf_insert_revision',
    }
    db = tmp_path / 'progress.sqlite'
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(statements[damage])
        assert connection.execute('PRAGMA user_version').fetchone()[0] == 2
    before = db.read_bytes()
    with pytest.raises(ProgressError):
        if opening == 'existing':
            store = open_store(tmp_path)
        else:
            store = ProgressStore.open(str(tmp_path), FileOperations(), RecordingLogger(),
                                       continue_mode=opening == 'continue')
        # A faulty open must still release its connection before the test fails.
        store.close()
    assert db.read_bytes() == before
