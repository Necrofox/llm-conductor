"""Progress database: migration, replace, cadence, integrity, and write cost."""
import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest

from llm_conductor.constants import (
    PROGRESS_CORRUPT_KEEP,
    PROGRESS_DB_FILENAME,
    PROGRESS_ORIGIN_LEGACY,
    PROGRESS_ORIGIN_MODEL,
    PROGRESS_SCHEMA_VERSION,
    RESUME_RETIRED_KEEP,
    RESUME_SCHEMA_VERSION,
)
from llm_conductor.core import progress as progress_module
from llm_conductor.core.io import FileOperations
from llm_conductor.core.legacy_resume import (
    ResumeIndex,
    ResumeLeafEntry,
    resume_index_to_dict,
)
from llm_conductor.core.progress import (
    LegacyIndexFile,
    ProgressStore,
    open_resume_audit_source,
    probe_progress,
    progress_exists_message,
)
from llm_conductor.core.resume import StageResumeSession
from llm_conductor.exceptions import FileOperationError, ProgressError, RunInterrupted
from tests.support import RecordingLogger


def _open(root: Path, continue_mode: bool, logger=None):
    logger = logger or RecordingLogger()
    store = ProgressStore.open(str(root), FileOperations(), logger, continue_mode=continue_mode)
    return store, logger


def _session(store, root: Path, logger, **kwargs) -> StageResumeSession:
    values = {
        'source': {'a': 'one'}, 'stage': 'translated', 'operation': 'translation',
        'relative_path': 'sample.json', 'run_fingerprint': 'fp', 'source_digest': 'digest',
        'components_json': '{"model": "abc"}', 'stage_path': str(root / 'stage.json'),
        'file_ops': FileOperations(), 'logger': logger, 'continue_mode': False, 'save_interval': 0,
    }
    values.update(kwargs)
    return StageResumeSession(store=store, **values)


def _write_legacy(root: Path, relative: str, stage: str, leaves: dict, **overrides) -> Path:
    path = root / 'resume' / stage / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    index = ResumeIndex(
        schema_version=overrides.get('schema_version', RESUME_SCHEMA_VERSION),
        stage=overrides.get('stage', stage),
        operation=overrides.get('operation', 'translation'),
        run_fingerprint=overrides.get('run_fingerprint', 'fp'),
        relative_path=overrides.get('relative_path', relative.replace('\\', '/')),
        leaves=leaves,
    )
    FileOperations().write_json_atomic(str(path), resume_index_to_dict(index))
    return path


def _count(root: Path, table: str) -> int:
    connection = sqlite3.connect(root / PROGRESS_DB_FILENAME)
    try:
        return int(connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
    finally:
        connection.close()


def test_busy_commit_rolls_back_and_retries_the_buffer(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    reader = sqlite3.connect(root / PROGRESS_DB_FILENAME, isolation_level=None)
    try:
        session = _session(store, root, logger)
        session.note_accepted('["a"]', 'key-a', 'first')
        session.commit()
        reader.execute('BEGIN')
        reader.execute('SELECT * FROM leaf').fetchall()
        store._conn.execute('PRAGMA busy_timeout = 1')
        session.note_accepted('["b"]', 'key-b', 'second')
        with pytest.raises(FileOperationError, match='locked'):
            session.commit()
        reader.rollback()
        assert not store._conn.in_transaction
        assert set(store.fetch_leaves('sample.json', 'translated')) == {'["a"]'}
        session.commit()
    finally:
        reader.close()
        store.close()
    store, logger = _open(root, True)
    try:
        assert set(store.fetch_leaves('sample.json', 'translated')) == {'["a"]', '["b"]'}
    finally:
        store.close()


def test_conflicting_writer_cannot_attach_leaves_to_another_profile(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        first = _session(store, root, logger, run_fingerprint='profile-a')
        second = _session(store, root, logger, run_fingerprint='profile-b')
        first.note_accepted('["a"]', 'key-a', 'first')
        first.commit()
        second.note_accepted('["b"]', 'key-b', 'second')
        with pytest.raises(FileOperationError, match='identity'):
            second.commit()
        assert not store._conn.in_transaction
        assert set(store.fetch_leaves('sample.json', 'translated')) == {'["a"]'}
    finally:
        store.close()


def test_failed_replacement_keeps_rows_and_allows_retry(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        session = _session(store, root, logger)
        session.note_accepted('["a"]', 'key-a', 'first')
        session.commit()
        store._conn.execute('PRAGMA query_only = ON')
        with pytest.raises(FileOperationError, match='Failed to replace'):
            store.replace_file_stage('sample.json', 'translated')
        assert not store._conn.in_transaction
        assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
        store._conn.execute('PRAGMA query_only = OFF')
        store.replace_file_stage('sample.json', 'translated')
        assert store.fetch_leaves('sample.json', 'translated') == {}
    finally:
        store.close()


def test_interrupted_transaction_rolls_back_without_clearing_pending_answers(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        session = _session(store, root, logger)
        session.note_accepted('["a"]', 'key-a', 'first')
        original = store._ensure_header

        def interrupt(header):
            original(header)
            raise RunInterrupted('SIGINT')

        with monkeypatch.context() as patch:
            patch.setattr(store, '_ensure_header', interrupt)
            with pytest.raises(RunInterrupted):
                session.commit()
        assert not store._conn.in_transaction
        assert store.fetch_file_stage('sample.json', 'translated') is None
        session.commit()
        assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
    finally:
        store.close()


def test_continue_imports_pilot_indexes_then_retries_only_retirement(tmp_path):
    root = tmp_path / 'result'
    _write_legacy(root, 'nested/sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })
    _write_legacy(root, 'sample.json', 'redacted', {
        '["b"]': ResumeLeafEntry('key-b', 'second'),
    }, operation='verification', run_fingerprint='verify-fp')

    store, logger = _open(root, True)
    try:
        translated = store.fetch_leaves('nested/sample.json', 'translated')
        redacted = store.fetch_leaves('sample.json', 'redacted')
        assert translated['["a"]'].value == 'first'
        assert translated['["a"]'].origin == PROGRESS_ORIGIN_LEGACY
        assert translated['["a"]'].revision == 1
        assert translated['["a"]'].input_digest is None
        assert redacted['["b"]'].value == 'second'
        header = store.fetch_file_stage('nested/sample.json', 'translated')
        assert header is not None and header.components_json is None
        assert header.run_fingerprint == 'fp'
        assert not (root / 'resume').exists()
        assert any((root / 'resume.retired').iterdir())
        assert logger.contains('Retired pilot resume indexes', 'INFO')
    finally:
        store.close()

    retired = next((root / 'resume.retired').iterdir())
    os.rename(retired, root / 'resume')
    store, _logger = _open(root, True)
    try:
        assert _count(root, 'leaf') == 2
        assert not (root / 'resume').exists()
    finally:
        store.close()


def test_corrupt_pilot_index_is_not_imported(tmp_path):
    root = tmp_path / 'result'
    good = _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })
    bad = root / 'resume' / 'translated' / 'other.json'
    document = resume_index_to_dict(ResumeIndex(
        RESUME_SCHEMA_VERSION, 'translated', 'translation', 'fp', 'other.json', {},
    ))
    document['leaves'] = {'["b"]': None}
    bad.write_text(json.dumps(document), encoding='utf-8')

    with pytest.raises(ProgressError, match='corrupt leaf'):
        _open(root, True)
    assert good.is_file() and bad.is_file()
    assert not (root / 'resume.retired').exists()
    assert _count(root, 'leaf') == 0
    assert _count(root, 'file_stage') == 0


def test_failed_import_keeps_the_json_directory(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    index = _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })

    def boom(self, documents):
        raise ProgressError('injected')

    monkeypatch.setattr(ProgressStore, '_import_legacy_documents', boom)
    with pytest.raises(ProgressError, match='injected'):
        _open(root, True)
    assert index.is_file()
    assert not (root / 'resume.retired').exists()


def test_leaf_insert_failure_rolls_the_migration_back(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    index = _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
        '["b"]': ResumeLeafEntry('key-b', 'second'),
    })
    real_prepare = ProgressStore._prepare_connection

    def prepare(self):
        real_prepare(self)
        self._conn.execute(
            'CREATE TRIGGER leaf_fail BEFORE INSERT ON leaf '
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )

    monkeypatch.setattr(ProgressStore, '_prepare_connection', prepare)
    with pytest.raises(ProgressError, match='Failed to migrate'):
        _open(root, True)
    assert index.is_file()
    assert _count(root, 'leaf') == 0
    assert _count(root, 'file_stage') == 0


def test_index_path_must_match_its_file_location(tmp_path):
    root = tmp_path / 'result'
    index = _write_legacy(
        root, 'sample.json', 'translated',
        {'["a"]': ResumeLeafEntry('key-a', 'first')},
        relative_path='other.json',
    )
    with pytest.raises(ProgressError, match='file location'):
        _open(root, True)
    assert index.is_file()
    assert not (root / PROGRESS_DB_FILENAME).exists() or _count(root, 'leaf') == 0


@pytest.mark.parametrize("audit", [False, True])
def test_disappeared_pilot_index_is_not_silently_treated_as_fresh(tmp_path, monkeypatch, audit):
    root = tmp_path / "result"
    index = _write_legacy(root, "one.json", "translated", {})
    monkeypatch.setattr(progress_module, "load_resume_index", lambda *_args: None)
    with pytest.raises(ProgressError, match="disappeared"):
        if audit:
            open_resume_audit_source(str(root), FileOperations(), RecordingLogger())
        else:
            _open(root, True)
    assert index.exists()
    assert not (root / "resume.retired").exists()


def test_valid_pilot_audit_and_migration_read_the_same_work(tmp_path):
    root = tmp_path / "result"
    index = _write_legacy(root, "one.json", "translated", {
        '["a"]': ResumeLeafEntry("key", "accepted"),
    })
    with open_resume_audit_source(str(root), FileOperations(), RecordingLogger()) as source:
        audited = source.read_work()
        assert source.fetch("one.json", "translated").leaves['["a"]'].value == "accepted"
    assert index.exists()
    assert not (root / PROGRESS_DB_FILENAME).exists()
    store, _ = _open(root, True)
    try:
        assert store.read_work() == audited
    finally:
        store.close()


def test_duplicate_index_claims_abort_the_import(tmp_path):
    root = tmp_path / 'result'
    outside = tmp_path / 'indexes'
    first = _write_legacy(outside, 'one.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    }, relative_path='sample.json')
    second = _write_legacy(outside, 'two.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'second'),
    }, relative_path='sample.json')
    store, _logger = _open(root, False)
    try:
        items = [
            LegacyIndexFile(str(first), 'translated', 'sample.json'),
            LegacyIndexFile(str(second), 'translated', 'sample.json'),
        ]
        with pytest.raises(ProgressError, match='both claim'):
            store._import_legacy(items)
        assert first.is_file() and second.is_file()
        assert store.fetch_leaves('sample.json', 'translated') == {}
    finally:
        store.close()


def test_fresh_run_retires_pilot_indexes_without_importing(tmp_path):
    root = tmp_path / 'result'
    _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'kept-only-in-json'),
    })
    store, _logger = _open(root, False)
    try:
        assert store.fetch_leaves('sample.json', 'translated') == {}
        assert not (root / 'resume').exists()
        assert any((root / 'resume.retired').iterdir())
    finally:
        store.close()


def test_retirement_failure_does_not_import_again(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    index = _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })
    real_rename = os.rename
    calls = {'n': 0}

    def flaky(src, dst):
        calls['n'] += 1
        if calls['n'] == 1:
            raise OSError('busy')
        return real_rename(src, dst)

    monkeypatch.setattr(os, 'rename', flaky)
    with pytest.raises(ProgressError, match='Cannot retire'):
        _open(root, True)
    assert index.is_file()
    assert _count(root, 'leaf') == 1

    monkeypatch.setattr(os, 'rename', real_rename)
    store, _logger = _open(root, True)
    try:
        assert _count(root, 'leaf') == 1
        assert not (root / 'resume').exists()
    finally:
        store.close()


def test_fresh_run_snapshots_before_replacing_a_stage(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    session = _session(store, root, logger)
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    session.note_accepted('["b"]', 'same', 'other', input_text='two')
    assert session.commit()
    store.close()

    store, logger = _open(root, False)
    try:
        replaced = _session(store, root, logger, continue_mode=False)
        assert replaced.lookup('["a"]', 'key-a') is None
        assert store.fetch_leaves('sample.json', 'translated') == {}
        snapshot = sqlite3.connect(root / 'progress.sqlite.previous')
        try:
            rows = dict(snapshot.execute('SELECT leaf_path, value FROM leaf').fetchall())
        finally:
            snapshot.close()
        assert rows == {'["a"]': 'first', '["b"]': 'other'}
    finally:
        store.close()


def test_snapshot_failure_leaves_the_live_database_unchanged(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    session = _session(store, root, logger)
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    assert session.commit()

    def boom(_path):
        raise OSError('injected')

    monkeypatch.setattr(store.file_ops, 'write_binary_atomic', lambda *args: boom(None))
    with pytest.raises(ProgressError, match='snapshot'):
        _session(store, root, logger, continue_mode=False)
    assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
    assert not (root / 'progress.sqlite.previous').exists()
    store.close()


def test_empty_replace_does_not_write_a_snapshot(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        _session(store, root, logger, continue_mode=False)
        assert not (root / 'progress.sqlite.previous').exists()
    finally:
        store.close()


def test_unsupported_schema_is_not_replaced(tmp_path):
    root = tmp_path / 'result'
    store, _logger = _open(root, False)
    store.close()
    db = root / PROGRESS_DB_FILENAME
    connection = sqlite3.connect(db)
    connection.execute('PRAGMA user_version = 99')
    connection.commit()
    connection.close()
    before = db.read_bytes()
    with pytest.raises(ProgressError, match='unsupported schema'):
        _open(root, False)
    assert db.read_bytes() == before


@pytest.mark.parametrize('operation', ['header', 'leaves', 'work'])
def test_writable_store_translates_late_read_failures(tmp_path, operation):
    store, _logger = _open(tmp_path / 'result', False)
    try:
        store._conn.set_authorizer(lambda *_args: sqlite3.SQLITE_DENY)
        with pytest.raises(ProgressError, match='Cannot read'):
            if operation == 'header':
                store.fetch_file_stage('sample.json', 'translated')
            elif operation == 'leaves':
                store.fetch_leaves('sample.json', 'translated')
            else:
                store.read_work()
    finally:
        store._conn.set_authorizer(None)
        store.close()


def test_corrupt_database_is_copied_and_kept(tmp_path):
    root = tmp_path / 'result'
    root.mkdir()
    db = root / PROGRESS_DB_FILENAME
    db.write_bytes(b'not a database')
    before = db.read_bytes()
    with pytest.raises(ProgressError):
        _open(root, False)
    assert db.read_bytes() == before
    copies = list(root.glob('progress.sqlite.corrupt-*'))
    assert len(copies) == 1
    assert copies[0].read_bytes() == before


def test_dry_run_does_not_change_progress_bytes(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    session = _session(store, root, logger)
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    assert session.commit()
    store.close()
    db = root / PROGRESS_DB_FILENAME
    before = db.read_bytes()
    probe_logger = RecordingLogger()
    probe_progress(str(root), probe_logger, FileOperations())
    assert db.read_bytes() == before
    assert progress_exists_message(str(root)) in probe_logger.messages('WARNING')
    assert not (root / 'progress.sqlite.previous').exists()
    assert list(root.glob('progress.sqlite.corrupt-*')) == []


def test_dry_run_warns_for_an_unimported_index_without_creating_a_database(tmp_path):
    root = tmp_path / 'result'
    index = _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })
    before = index.read_bytes()
    logger = RecordingLogger()
    probe_progress(str(root), logger, FileOperations())
    assert index.read_bytes() == before
    assert not (root / PROGRESS_DB_FILENAME).exists()
    assert progress_exists_message(str(root)) in logger.messages('WARNING')
    assert not (root / 'resume.retired').exists()


def test_dry_run_reports_corruption_without_copying(tmp_path):
    root = tmp_path / 'result'
    root.mkdir()
    db = root / PROGRESS_DB_FILENAME
    db.write_bytes(b'not a database')
    before = db.read_bytes()
    with pytest.raises(ProgressError):
        probe_progress(str(root), RecordingLogger(), FileOperations())
    assert db.read_bytes() == before
    assert list(root.glob('progress.sqlite.corrupt-*')) == []


def test_network_path_is_refused_before_create(tmp_path, monkeypatch):
    monkeypatch.setattr(progress_module, '_is_remote_path', lambda path: True)
    root = tmp_path / 'result'
    with pytest.raises(ProgressError, match='local disk'):
        _open(root, False)
    assert not root.exists()


def test_save_interval_zero_commits_only_when_asked(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        session = _session(store, root, logger, save_interval=0)
        session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
        session.note_accepted('["b"]', 'key-b', 'second', input_text='two')
        assert store.commit_count == 0
        assert session.commit()
        assert store.commit_count == 1
        mode = store._conn.execute('PRAGMA journal_mode').fetchone()[0]
        synchronous = store._conn.execute('PRAGMA synchronous').fetchone()[0]
        version = store._conn.execute('PRAGMA user_version').fetchone()[0]
        assert mode == 'delete'
        assert synchronous == 2
        assert version == PROGRESS_SCHEMA_VERSION
    finally:
        store.close()


def test_discards_share_the_save_interval(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    seeded = _session(store, root, logger, save_interval=0)
    seeded.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    seeded.note_accepted('["b"]', 'key-b', 'second', input_text='two')
    assert seeded.commit()
    store.close()

    store, logger = _open(root, True)
    try:
        session = _session(store, root, logger, continue_mode=True, save_interval=2)
        before = store.commit_count
        session.discard_prior('["a"]')
        session.discard_prior('["b"]')
        assert store.commit_count == before + 1
        assert store.fetch_leaves('sample.json', 'translated') == {}
    finally:
        store.close()


def test_restart_after_a_partial_commit_keeps_committed_rows(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    session = _session(store, root, logger, save_interval=2)
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    session.note_accepted('["b"]', 'key-b', 'second', input_text='two')
    session.note_accepted('["c"]', 'key-c', 'third', input_text='three')
    store.close()

    store, logger = _open(root, True)
    try:
        leaves = store.fetch_leaves('sample.json', 'translated')
        assert set(leaves) == {'["a"]', '["b"]'}
        session = _session(store, root, logger, continue_mode=True, save_interval=2)
        session.note_accepted('["c"]', 'key-c', 'third', input_text='three')
        assert session.commit()
        assert set(store.fetch_leaves('sample.json', 'translated')) == {'["a"]', '["b"]', '["c"]'}
    finally:
        store.close()


def test_changed_value_bumps_revision_and_keeps_distinct_cache_keys(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        session = _session(store, root, logger, save_interval=0)
        session.note_accepted('["a"]', 'same', 'one', input_text='source-a')
        session.note_accepted('["b"]', 'same', 'two', input_text='source-b')
        assert session.commit()
        session.note_accepted('["a"]', 'same', 'one-b', input_text='source-a')
        assert session.commit()
        leaves = store.fetch_leaves('sample.json', 'translated')
        assert leaves['["a"]'].value == 'one-b'
        assert leaves['["b"]'].value == 'two'
        assert leaves['["a"]'].cache_key == leaves['["b"]'].cache_key == 'same'
        assert leaves['["a"]'].revision == 2
        assert leaves['["a"]'].origin == PROGRESS_ORIGIN_MODEL
        assert leaves['["a"]'].input_digest == hashlib.md5(b'source-a').hexdigest()
        header = store.fetch_file_stage('sample.json', 'translated')
        assert header is not None and header.components_json == '{"model": "abc"}'
    finally:
        store.close()


def test_stages_do_not_share_rows(tmp_path):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        translated = _session(store, root, logger)
        translated.note_accepted('["a"]', 'key-a', 'first', input_text='one')
        assert translated.commit()
        redacted = _session(
            store, root, logger, stage='redacted', operation='verification',
            run_fingerprint='other',
        )
        redacted.note_accepted('["a"]', 'key-a', 'checked', input_text='one')
        assert redacted.commit()
        assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
        assert store.fetch_leaves('sample.json', 'redacted')['["a"]'].value == 'checked'
    finally:
        store.close()


def test_vacuum_runs_only_past_both_thresholds(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    session = _session(store, root, logger)
    session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
    session.note_accepted('["big"]', 'big', 'x' * 100_000, input_text='one')
    assert session.commit()
    store.maybe_vacuum()
    assert not logger.contains('Compacted progress database', 'INFO')

    store._conn.execute("DELETE FROM leaf WHERE leaf_path = ?", ('["big"]',))
    freelist = int(store._conn.execute('PRAGMA freelist_count').fetchone()[0])
    pages = int(store._conn.execute('PRAGMA page_count').fetchone()[0])
    assert freelist >= 1
    monkeypatch.setattr(progress_module, 'PROGRESS_VACUUM_MIN_FREELIST', 1)
    monkeypatch.setattr(
        progress_module, 'PROGRESS_VACUUM_FREELIST_RATIO',
        (pages + freelist - 1) // freelist,
    )
    store._conn.execute('PRAGMA query_only = ON')
    try:
        store.maybe_vacuum()
    finally:
        store._conn.execute('PRAGMA query_only = OFF')
    assert logger.contains('accepted rows were kept', 'WARNING')
    assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
    store.close()


def test_many_leaves_commit_once_per_interval_and_resume_writes_nothing(tmp_path):
    root = tmp_path / 'result'
    count = 2000
    interval = 10
    store, logger = _open(root, False)
    try:
        assert store.commit_count == 0
        session = _session(store, root, logger, save_interval=interval, source={})
        for index in range(count):
            leaf_path = json.dumps([str(index)], separators=(',', ':'))
            cache_key = f'k{index:04d}'
            value = f'value-{index:04d}'
            session.note_accepted(leaf_path, cache_key, value, input_text=value)
        assert store.commit_count == count // interval
        assert len(store.fetch_leaves('sample.json', 'translated')) == count
    finally:
        store.close()

    store, _logger = _open(root, True)
    before = (root / PROGRESS_DB_FILENAME).read_bytes()
    statements = []
    store._conn.set_trace_callback(statements.append)
    try:
        session = _session(store, root, _logger, continue_mode=True, save_interval=interval, source={})
        for index in range(count):
            leaf_path = json.dumps([str(index)], separators=(',', ':'))
            session.note_accepted(
                leaf_path, f'k{index:04d}', f'value-{index:04d}', input_text=f'value-{index:04d}',
            )
        assert session.commit()
        assert store.commit_count == 0
        assert (root / PROGRESS_DB_FILENAME).read_bytes() == before
        assert not any(sql.startswith(('BEGIN', 'COMMIT', 'INSERT', 'UPDATE', 'DELETE')) for sql in statements)
        assert len(store.fetch_leaves('bulk.json', 'translated')) == 0
        assert len(store.fetch_leaves('sample.json', 'translated')) == count
    finally:
        store.close()


def test_continue_fills_legacy_header_without_rewriting_leaves(tmp_path):
    root = tmp_path / 'result'
    _write_legacy(root, 'sample.json', 'translated', {
        '["a"]': ResumeLeafEntry('key-a', 'first'),
    })
    store, _logger = _open(root, True)
    store.close()

    store, logger = _open(root, True)
    try:
        _session(
            store, root, logger, continue_mode=True, run_fingerprint='fp',
            source_digest='digest', components_json='{"model": "abc"}',
        )
        header = store.fetch_file_stage('sample.json', 'translated')
        assert header is not None
        assert header.source_digest == 'digest'
        assert header.components_json == '{"model": "abc"}'
        leaf = store.fetch_leaves('sample.json', 'translated')['["a"]']
        assert leaf.origin == PROGRESS_ORIGIN_LEGACY
        assert leaf.revision == 1
        assert leaf.input_digest is None
        assert store.commit_count == 0
    finally:
        store.close()

    store, logger = _open(root, True)
    before = (root / PROGRESS_DB_FILENAME).read_bytes()
    try:
        _session(
            store, root, logger, continue_mode=True, run_fingerprint='fp',
            source_digest='digest', components_json='{"model": "abc"}',
        )
        assert (root / PROGRESS_DB_FILENAME).read_bytes() == before
    finally:
        store.close()


def test_user_version_zero_with_current_tables_is_adopted(tmp_path):
    root = tmp_path / 'result'
    store, _logger = _open(root, False)
    store.close()
    connection = sqlite3.connect(root / PROGRESS_DB_FILENAME)
    connection.execute('PRAGMA user_version = 0')
    connection.commit()
    connection.close()

    store, _logger = _open(root, False)
    try:
        version = int(store._conn.execute('PRAGMA user_version').fetchone()[0])
        assert version == PROGRESS_SCHEMA_VERSION
    finally:
        store.close()


def test_dry_run_refuses_unsupported_schema_without_copying(tmp_path):
    root = tmp_path / 'result'
    store, _logger = _open(root, False)
    store.close()
    db = root / PROGRESS_DB_FILENAME
    connection = sqlite3.connect(db)
    connection.execute('PRAGMA user_version = 99')
    connection.commit()
    connection.close()
    before = db.read_bytes()
    with pytest.raises(ProgressError, match='unsupported schema'):
        probe_progress(str(root), RecordingLogger(), FileOperations())
    assert db.read_bytes() == before
    assert list(root.glob('progress.sqlite.corrupt-*')) == []


def test_database_path_that_is_a_directory_is_refused(tmp_path):
    root = tmp_path / 'result'
    root.mkdir()
    (root / PROGRESS_DB_FILENAME).mkdir()
    with pytest.raises(ProgressError, match='not a file'):
        _open(root, False)


def test_corrupt_copies_stay_bounded(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    root.mkdir()
    db = root / PROGRESS_DB_FILENAME
    db.write_bytes(b'not a database')
    stamps = [f'2020010{index}T000000000000Z' for index in range(1, PROGRESS_CORRUPT_KEEP + 3)]
    monkeypatch.setattr(progress_module, '_utc_stamp', lambda: stamps.pop(0))
    for _ in range(PROGRESS_CORRUPT_KEEP + 2):
        with pytest.raises(ProgressError):
            _open(root, False)
    copies = sorted(path.name for path in root.glob('progress.sqlite.corrupt-*'))
    assert copies == [
        f'progress.sqlite.corrupt-2020010{index}T000000000000Z'
        for index in range(3, PROGRESS_CORRUPT_KEEP + 3)
    ]
    assert db.read_bytes() == b'not a database'


def test_retired_pilot_directories_stay_bounded(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    stamps = [f'2020010{index}T000000000000Z' for index in range(1, RESUME_RETIRED_KEEP + 3)]
    monkeypatch.setattr(progress_module, '_utc_stamp', lambda: stamps.pop(0))
    for _ in range(RESUME_RETIRED_KEEP + 2):
        _write_legacy(root, 'sample.json', 'translated', {
            '["a"]': ResumeLeafEntry('key-a', 'kept-only-in-json'),
        })
        store, _logger = _open(root, False)
        store.close()
    retired = sorted(path.name for path in (root / 'resume.retired').iterdir())
    assert retired == [
        f'2020010{index}T000000000000Z'
        for index in range(3, RESUME_RETIRED_KEEP + 3)
    ]


def test_vacuum_compacts_when_both_thresholds_hold(tmp_path, monkeypatch):
    root = tmp_path / 'result'
    store, logger = _open(root, False)
    try:
        session = _session(store, root, logger)
        session.note_accepted('["a"]', 'key-a', 'first', input_text='one')
        session.note_accepted('["big"]', 'big', 'x' * 100_000, input_text='one')
        assert session.commit()
        store._conn.execute("DELETE FROM leaf WHERE leaf_path = ?", ('["big"]',))
        freelist = int(store._conn.execute('PRAGMA freelist_count').fetchone()[0])
        pages = int(store._conn.execute('PRAGMA page_count').fetchone()[0])
        assert freelist >= 1
        monkeypatch.setattr(progress_module, 'PROGRESS_VACUUM_MIN_FREELIST', 1)
        monkeypatch.setattr(
            progress_module, 'PROGRESS_VACUUM_FREELIST_RATIO',
            max(1, (pages + freelist - 1) // freelist),
        )
        before = os.path.getsize(store.db_path)
        store.maybe_vacuum()
        assert logger.contains('Compacted progress database', 'INFO')
        assert os.path.getsize(store.db_path) < before
        assert store.fetch_leaves('sample.json', 'translated')['["a"]'].value == 'first'
    finally:
        store.close()
