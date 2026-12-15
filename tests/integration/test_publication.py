"""Read-only snapshot and credential-free configuration boundaries."""
import sqlite3
from contextlib import closing

import pytest

from llm_conductor.config import ConfigData, ConfigFileLoader, RunOverrides
from llm_conductor.constants import MIGRATION_GUARD_SUFFIX
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import ProgressStore, load_review_snapshot
from llm_conductor.core.progress_types import FileStageHeader, StoredLeaf
from llm_conductor.exceptions import (
    ConfigValidationError,
    FileOperationError,
    ProgressError,
)
from tests.support import RecordingLogger, write_configs
from tests.system.harness import base_docs


def test_snapshot_headers_leaves_and_journal_share_one_read_transaction(tmp_path, monkeypatch):
    ops = FileOperations()
    store = ProgressStore.open(str(tmp_path), ops, RecordingLogger(), continue_mode=False)
    store.write_stage_changes(FileStageHeader('a.json', 'translated', 'translation', 'fp', None, None),
                              {'[]': StoredLeaf('key', 'answer', 1, 'model', None, None)}, ())
    store.close()
    statements = []
    original = ops.open_sqlite

    def connect(path, *, readonly=False):
        assert readonly
        connection = original(path, readonly=readonly)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(ops, 'open_sqlite', connect)
    before = (tmp_path / 'progress.sqlite').read_bytes()
    snapshot = load_review_snapshot(str(tmp_path), ops)
    begin = statements.index('BEGIN')
    assert begin < next(index for index, sql in enumerate(statements) if 'FROM leaf ' in sql)
    assert begin < next(index for index, sql in enumerate(statements) if 'FROM file_stage' in sql)
    assert sum(sql == 'BEGIN' for sql in statements) == 1
    assert snapshot.leaves[0].value == 'answer'
    assert snapshot.headers['a.json', 'translated'].run_fingerprint == 'fp'
    assert (tmp_path / 'progress.sqlite').read_bytes() == before
    with closing(sqlite3.connect(tmp_path / 'progress.sqlite')) as db, db:
        db.execute("UPDATE leaf SET value='later'")
    assert snapshot.leaves[0].value == 'answer'


@pytest.mark.parametrize('declared_dependency', [True, False])
def test_snapshot_rejects_orphaned_answers_without_modifying_progress(tmp_path, declared_dependency):
    ops = FileOperations()
    store = ProgressStore.open(str(tmp_path), ops, RecordingLogger(), continue_mode=False)
    store.write_stage_changes(FileStageHeader('a.json', 'translated', 'translation', 'fp', None, None),
                              {'[]': StoredLeaf('key', 'answer', 1, 'model', None, None)}, ())
    store.close()
    database = tmp_path / 'progress.sqlite'
    with closing(sqlite3.connect(database)) as db, db:
        if not declared_dependency:
            # A readable legacy schema need not declare its foreign keys.
            db.execute('CREATE TABLE saved_leaf AS SELECT * FROM leaf')
            db.execute('DROP TABLE leaf')
            db.execute('ALTER TABLE saved_leaf RENAME TO leaf')
            db.execute('PRAGMA user_version=1')
        db.execute('DELETE FROM file_stage')
        assert bool(db.execute('PRAGMA foreign_key_check').fetchall()) is declared_dependency
        assert db.execute('SELECT COUNT(*) FROM leaf').fetchone()[0] == 1
    before = database.read_bytes()
    with pytest.raises(ProgressError, match='invalid dependencies|rows without stage headers'):
        load_review_snapshot(str(tmp_path), ops)
    assert database.read_bytes() == before


@pytest.mark.parametrize('invalid', ['missing_key', 'bad_model', 'bad_sampling', 'unknown_setting'])
def test_credential_free_loader_retains_all_other_validation(tmp_path, invalid):
    llm, conductor = base_docs(translation__api__type='openai', verification__api__type='openai')
    if invalid == 'bad_model':
        llm['translation']['api']['model'] = ''
    elif invalid == 'bad_sampling':
        llm['translation']['sampling']['openai']['top_p'] = 4.0
    elif invalid == 'unknown_setting':
        llm['unknown'] = True
    write_configs(tmp_path, llm, conductor)
    loader = ConfigFileLoader(environ={})
    paths = (str(tmp_path / 'conductor.toml'), str(tmp_path / 'llm.toml'))
    if invalid == 'missing_key':
        loaded = loader.load(*paths, RunOverrides(log_level='DEBUG'), require_api_key=False)
        assert loaded.translation_api.api_key is None
        assert loaded.log_level == 'DEBUG'
    else:
        with pytest.raises(ConfigValidationError):
            loader.load(*paths, require_api_key=False)
    with pytest.raises(ConfigValidationError):
        loader.load(*paths)
    with pytest.raises(ConfigValidationError):
        ConfigData.from_toml(llm, conductor, environ={})


@pytest.mark.parametrize('protection', ['schema', 'migration'])
def test_unsupported_schema_and_migration_guard_are_not_recovered(tmp_path, protection):
    ops = FileOperations()
    store = ProgressStore.open(str(tmp_path), ops, RecordingLogger(), continue_mode=False)
    store.close()
    guard = tmp_path / ('progress.sqlite' + MIGRATION_GUARD_SUFFIX)
    if protection == 'schema':
        with closing(sqlite3.connect(tmp_path / 'progress.sqlite')) as db, db:
            db.execute('PRAGMA user_version=999')
    else:
        ops.write_text_atomic(str(guard), 'pending coordinator')
    before = (tmp_path / 'progress.sqlite').read_bytes()
    with pytest.raises((ProgressError, FileOperationError), match='unsupported schema|Incomplete migration'):
        load_review_snapshot(str(tmp_path), ops)
    assert (tmp_path / 'progress.sqlite').read_bytes() == before
    assert guard.exists() is (protection == 'migration')
