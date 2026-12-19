# -*- coding: utf-8 -*-
"""
SQLite store of accepted stage progress for one result root.

The database is the resume authority. Stage JSON files are views written by
the session after a commit. SQL, connections and maintenance stay in this
module; leaf processing only sees the session in ``resume.py``.

Journal mode is DELETE and synchronous is FULL. WAL is not used. The file
must not sit on a UNC path or a Windows remote drive. One previous snapshot
(``progress.sqlite.previous``) is written before the first destructive
replace in a process. Corrupt copies and retired pilot directories are
kept up to a fixed count.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Self,
    Sequence,
    Tuple,
)

from llm_conductor.constants import (
    CACHE_REVIEW_OPERATION,
    INPUT_UNKNOWN,
    OPERATION_TRANSLATION,
    PROGRESS_BUSY_TIMEOUT_MS,
    PROGRESS_CORRUPT_KEEP,
    PROGRESS_CORRUPT_PREFIX,
    PROGRESS_DB_FILENAME,
    PROGRESS_META_LEGACY_MIGRATED,
    PROGRESS_MIGRATION_SNAPSHOT_FILENAME,
    PROGRESS_ORIGIN_LEGACY,
    PROGRESS_SCHEMA_VERSION,
    PROGRESS_SNAPSHOT_FILENAME,
    PROGRESS_VACUUM_FREELIST_RATIO,
    PROGRESS_VACUUM_MIN_FREELIST,
    RESUME_DIR_NAME,
    RESUME_RETIRED_DIR_NAME,
    RESUME_RETIRED_KEEP,
    STAGE_FINAL,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.legacy_resume import ResumeIndex, load_resume_index
from llm_conductor.core.migration_guard import require_no_migration
from llm_conductor.core.progress_review import (
    create_v2,
    journal_document,
    mark_stale,
    record_import,
    require_v2,
    restore_import,
)
from llm_conductor.core.progress_types import (
    ApplyPlan,
    CacheWriteObligation,
    FileStageHeader,
    ResumeAuditStage,
    ReviewSnapshot,
    StoredLeaf,
    UndoPlan,
    WorkLeaf,
)
from llm_conductor.exceptions import FileOperationError, ProgressError
from llm_conductor.interfaces import FileOperationsProtocol, Logger

if TYPE_CHECKING:
    from llm_conductor.core.migration_types import DatabaseMigration

_DRIVE_REMOTE = 4
_SCHEMA_TABLES = frozenset({'meta', 'file_stage', 'leaf'})
_CREATE_SCHEMA = """
CREATE TABLE meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE file_stage (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL,
    operation TEXT NOT NULL,
    run_fingerprint TEXT NOT NULL,
    source_digest TEXT,
    components_json TEXT,
    PRIMARY KEY (relative_path, stage)
);
CREATE TABLE leaf (
    relative_path TEXT NOT NULL,
    stage TEXT NOT NULL,
    leaf_path TEXT NOT NULL,
    cache_key TEXT NOT NULL,
    value TEXT NOT NULL,
    revision INTEGER NOT NULL,
    origin TEXT NOT NULL,
    input_digest TEXT,
    fingerprints_json TEXT,
    PRIMARY KEY (relative_path, stage, leaf_path),
    FOREIGN KEY (relative_path, stage)
        REFERENCES file_stage (relative_path, stage)
        ON DELETE CASCADE
);
CREATE INDEX leaf_cache_key ON leaf (cache_key);
"""
_WORK_LEAF_SQL = """
SELECT leaf.relative_path, leaf.stage, leaf.leaf_path, leaf.cache_key, leaf.value,
       leaf.revision, leaf.origin, leaf.input_digest, leaf.fingerprints_json,
       file_stage.run_fingerprint, file_stage.operation
FROM leaf
JOIN file_stage
  ON leaf.relative_path = file_stage.relative_path AND leaf.stage = file_stage.stage
ORDER BY leaf.relative_path, leaf.stage, leaf.leaf_path
"""
_FILE_STAGE_SQL = (
    'SELECT relative_path, stage, operation, run_fingerprint, source_digest, components_json '
    'FROM file_stage'
)


@dataclass(frozen=True)
class LegacyIndexFile:
    """One pilot JSON index discovered under ``resume/<stage>/``."""

    path: str
    stage: str
    relative_path: str


def _utc_stamp() -> str:
    """UTC timestamp that sorts in chronological order."""
    return datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')


def _is_remote_path(path: str) -> bool:
    normalized = os.path.abspath(path)
    if normalized.startswith(('\\\\', '//')):
        return True
    if sys.platform != 'win32':
        return False
    drive = os.path.splitdrive(normalized)[0]
    if not drive:
        return False
    import ctypes
    kind = ctypes.windll.kernel32.GetDriveTypeW(drive + '\\')
    return int(kind) == _DRIVE_REMOTE


def _require_local_directory(path: str) -> None:
    if _is_remote_path(path):
        raise ProgressError(
            f"progress database must stay on a local disk; {path} is on a network path"
        )


def _directory_names(directory: str) -> List[str]:
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    return [name for name in names if os.path.isdir(os.path.join(directory, name))]


def _corrupt_copy_names(root: str) -> List[str]:
    try:
        names = os.listdir(root)
    except OSError:
        return []
    return [
        name for name in names
        if name.startswith(PROGRESS_CORRUPT_PREFIX) and os.path.isfile(os.path.join(root, name))
    ]


def _prune_oldest(directory: str, names: Sequence[str], keep: int,
                  file_ops: FileOperationsProtocol) -> None:
    """Remove the oldest names until ``keep`` remain. A delete failure stops the rest."""
    if keep < 1 or len(names) <= keep:
        return
    for name in sorted(names)[:-keep]:
        path = os.path.join(directory, name)
        try:
            file_ops.remove_path(path)
        except OSError:
            return


def _copy_corrupt(db_path: str, root: Optional[str], file_ops: FileOperationsProtocol) -> None:
    """Copy a corrupt database aside. Never delete the original, and skip on read-only probes.

    After a successful copy, only the newest ``PROGRESS_CORRUPT_KEEP`` copies remain.
    """
    if root is None or not os.path.isfile(db_path):
        return
    destination = os.path.join(root, f'{PROGRESS_CORRUPT_PREFIX}{_utc_stamp()}')
    try:
        file_ops.copy_file(db_path, destination)
    except (OSError, FileOperationError):
        return
    _prune_oldest(root, _corrupt_copy_names(root), PROGRESS_CORRUPT_KEEP, file_ops)


def _user_tables(connection: sqlite3.Connection) -> frozenset:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return frozenset(row[0] for row in rows)


def _require_schema_columns(connection: sqlite3.Connection) -> None:
    """Check every required table and column without changing the database."""
    if not _SCHEMA_TABLES.issubset(_user_tables(connection)):
        raise ProgressError('progress database is missing its tables')
    connection.execute(_WORK_LEAF_SQL + ' LIMIT 0')
    connection.execute(_FILE_STAGE_SQL + ' LIMIT 0')
    connection.execute('SELECT key, value FROM meta LIMIT 0')


def _require_readable_schema(connection: sqlite3.Connection) -> None:
    """Reject a database whose version or tables this program cannot read."""
    version = int(connection.execute('PRAGMA user_version').fetchone()[0])
    if version not in (0, 1, PROGRESS_SCHEMA_VERSION):
        raise ProgressError(
            f"progress database has unsupported schema version {version} "
            f"(expected {PROGRESS_SCHEMA_VERSION})"
        )
    _require_schema_columns(connection)
    if version == PROGRESS_SCHEMA_VERSION:
        require_v2(connection)


def _v2(connection: sqlite3.Connection) -> bool:
    return 'input_kind' in {row[1] for row in connection.execute('PRAGMA table_info(leaf)')}


def _work_sql(connection: sqlite3.Connection) -> str:
    if _v2(connection):
        return _WORK_LEAF_SQL.replace('file_stage.operation\n', 'file_stage.operation, leaf.input_kind\n')
    return _WORK_LEAF_SQL


def _has_accepted_rows(connection: sqlite3.Connection) -> bool:
    _require_readable_schema(connection)
    row = connection.execute('SELECT 1 FROM leaf LIMIT 1').fetchone()
    if row is not None:
        return True
    header = connection.execute('SELECT 1 FROM file_stage LIMIT 1').fetchone()
    return header is not None


def _legacy_directory(root: str) -> Optional[str]:
    path = os.path.join(root, RESUME_DIR_NAME)
    if os.path.isdir(path):
        return path
    return None


def _legacy_indexes(root: str) -> List[LegacyIndexFile]:
    base = _legacy_directory(root)
    if base is None:
        return []
    found: List[LegacyIndexFile] = []
    for stage in (STAGE_TRANSLATED, STAGE_REDACTED):
        stage_dir = os.path.join(base, stage)
        if not os.path.isdir(stage_dir):
            continue
        for dirpath, _dirnames, filenames in os.walk(stage_dir):
            for name in filenames:
                full = os.path.join(dirpath, name)
                relative = os.path.relpath(full, stage_dir).replace('\\', '/')
                found.append(LegacyIndexFile(path=full, stage=stage, relative_path=relative))
    return found


def _require_healthy(connection: sqlite3.Connection, db_path: str,
                     file_ops: FileOperationsProtocol,
                     copy_corrupt_to: Optional[str]) -> None:
    try:
        rows = connection.execute('PRAGMA quick_check').fetchall()
    except sqlite3.Error as exc:
        _copy_corrupt(db_path, copy_corrupt_to, file_ops)
        raise ProgressError(f"progress database {db_path} is corrupt: {exc}") from exc
    if len(rows) == 1 and rows[0][0] == 'ok':
        return
    detail = '; '.join(str(row[0]) for row in rows[:5])
    _copy_corrupt(db_path, copy_corrupt_to, file_ops)
    raise ProgressError(f"progress database {db_path} failed integrity check: {detail}")


def _connect_readonly(db_path: str, file_ops: FileOperationsProtocol, *,
                      allow_migration: bool = False) -> sqlite3.Connection:
    if not allow_migration:
        require_no_migration(db_path)
    try:
        connection = file_ops.open_sqlite(db_path, readonly=True)
    except sqlite3.Error as exc:
        raise ProgressError(f"Cannot read progress database {db_path}: {exc}") from exc
    try:
        connection.execute('PRAGMA query_only = ON')
    except sqlite3.Error as exc:
        connection.close()
        raise ProgressError(f"Cannot read progress database {db_path}: {exc}") from exc
    return connection


def sqlite_runtime_version(file_ops: FileOperationsProtocol) -> str:
    """
    Open an in-memory database and return the linked SQLite version.

    Used by ``check`` so a frozen executable fails when ``_sqlite3`` was not
    packaged. No ``sqlite3`` executable is invoked.

    Raises:
        ProgressError: If the runtime cannot open a database or report a version.
    """
    try:
        connection = file_ops.open_sqlite(':memory:')
    except sqlite3.Error as exc:
        raise ProgressError(f"SQLite runtime is not available: {exc}") from exc
    try:
        row = connection.execute('SELECT sqlite_version()').fetchone()
    except sqlite3.Error as exc:
        raise ProgressError(f"SQLite runtime is not available: {exc}") from exc
    finally:
        connection.close()
    if row is None or not row[0]:
        raise ProgressError('SQLite runtime did not report a version')
    return str(row[0])


def _work_leaf(row: Sequence[Any]) -> WorkLeaf:
    return WorkLeaf(
        relative_path=row[0],
        stage=row[1],
        leaf_path=row[2],
        cache_key=row[3],
        value=row[4],
        revision=int(row[5]),
        origin=row[6],
        input_digest=row[7],
        fingerprints_json=row[8],
        run_fingerprint=row[9],
        operation=row[10],
        input_kind=row[11] if len(row) > 11 else INPUT_UNKNOWN,
    )


def load_committed_work(root: str, file_ops: FileOperationsProtocol) -> tuple[List[WorkLeaf], tuple[str, ...]]:
    """
    Read accepted leaves and file identities from the same committed snapshot.

    Includes file headers with no remaining leaves. Does not create, migrate,
    or lock the work.

    Raises:
        ProgressError: The database is missing, remote, corrupt, or unsupported.
    """
    _require_local_directory(root)
    db_path = os.path.join(root, PROGRESS_DB_FILENAME)
    if not os.path.isfile(db_path):
        raise ProgressError(f"no accepted progress at {db_path}")
    connection = _connect_readonly(db_path, file_ops)
    try:
        _require_healthy(connection, db_path, file_ops, copy_corrupt_to=None)
        _require_readable_schema(connection)
        connection.execute('BEGIN')
        try:
            rows = connection.execute(_work_sql(connection)).fetchall()
            files = tuple(row[0] for row in connection.execute(
                'SELECT DISTINCT relative_path FROM file_stage ORDER BY relative_path'))
        finally:
            connection.rollback()
    except sqlite3.Error as exc:
        raise ProgressError(f"Cannot read accepted work from {db_path}: {exc}") from exc
    finally:
        connection.close()
    return [_work_leaf(row) for row in rows], files


def load_committed_leaves(root: str, file_ops: FileOperationsProtocol) -> List[WorkLeaf]:
    """Read the accepted leaves of one committed work."""
    leaves, _ = load_committed_work(root, file_ops)
    return leaves


def _cache_writes(connection: sqlite3.Connection) -> List[CacheWriteObligation]:
    return [CacheWriteObligation(row[0], row[1], row[2], row[3], bool(row[4]), bool(row[5]))
            for row in connection.execute(
        'SELECT operation_id,directory,operation,cache_key,confirmed,revoked '
        'FROM cache_write ORDER BY directory,operation,cache_key')]


def _review_snapshot(connection: sqlite3.Connection) -> ReviewSnapshot:
    leaves = tuple(_work_leaf(row) for row in connection.execute(_work_sql(connection)))
    headers = {
        (row[0], row[1]): FileStageHeader(*row)
        for row in connection.execute(_FILE_STAGE_SQL)
    }
    if not _v2(connection):
        return ReviewSnapshot(leaves, headers, dict.fromkeys(headers, 1))
    generations = {(row[0], row[1]): row[2] for row in connection.execute(
        'SELECT relative_path, stage, generation FROM stage_generation')}
    stale = tuple(connection.execute('SELECT relative_path, stage FROM stale_view ORDER BY 1, 2'))
    writes = tuple(_cache_writes(connection))
    return ReviewSnapshot(leaves, headers, generations, journal_document(connection), stale, writes)


def load_review_snapshot(root: str, file_ops: FileOperationsProtocol) -> ReviewSnapshot:
    """Materialize one read-only snapshot without migration or work locks.

    Raises:
        ProgressError: The database is absent, damaged, or unsupported.
    """
    _require_local_directory(root)
    db_path = os.path.join(root, PROGRESS_DB_FILENAME)
    if not os.path.isfile(db_path):
        raise ProgressError(f'no accepted progress at {db_path}')
    connection = _connect_readonly(db_path, file_ops)
    try:
        connection.execute('BEGIN')
        _require_healthy(connection, db_path, file_ops, copy_corrupt_to=None)
        _require_readable_schema(connection)
        if connection.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ProgressError('accepted progress has invalid dependencies')
        snapshot = _review_snapshot(connection)
        if connection.execute('SELECT COUNT(*) FROM leaf').fetchone()[0] != len(snapshot.leaves):
            raise ProgressError('accepted progress contains rows without stage headers')
        return snapshot
    except sqlite3.Error as exc:
        raise ProgressError(f'Cannot read review snapshot: {exc}') from exc
    finally:
        connection.close()


def migration_snapshot(root: str, file_ops: FileOperationsProtocol) -> ReviewSnapshot:
    """Read only the released v2 format, including an empty cache-only work."""
    _require_local_directory(root)
    path = os.path.join(root, PROGRESS_DB_FILENAME)
    if not os.path.exists(path):
        if os.path.isdir(os.path.join(root, RESUME_DIR_NAME)):
            raise ProgressError('unavailable: prepare pilot progress using the old release first')
        return ReviewSnapshot((), {}, {})
    connection = _connect_readonly(path, file_ops, allow_migration=True)
    try:
        connection.execute('BEGIN')
        if connection.execute('PRAGMA user_version').fetchone()[0] != PROGRESS_SCHEMA_VERSION:
            raise ProgressError('unavailable: prepare the old database schema using the old release first')
        _require_healthy(connection, path, file_ops, copy_corrupt_to=None)
        _require_readable_schema(connection)
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ProgressError('unavailable: accepted progress has invalid dependencies')
        snapshot = _review_snapshot(connection)
        if connection.execute('SELECT COUNT(*) FROM leaf').fetchone()[0] != len(snapshot.leaves):
            raise ProgressError('unavailable: accepted rows have no stage headers')
        return snapshot
    except sqlite3.Error as exc:
        raise ProgressError('unavailable: unreadable progress snapshot') from exc
    finally:
        connection.close()


def prepare_migrated_progress(plan: DatabaseMigration, backup: str, destination: str,
                              file_ops: FileOperationsProtocol) -> None:
    """Snapshot a live work and transform a private copy in one SQL transaction.

    Args:
        plan: Validated database replacements.
        backup: Unique recoverable original snapshot path.
        destination: Private prepared destination database.
        file_ops: Owning IO boundary; caller holds the result lock.
    """
    source = file_ops.open_sqlite(os.path.join(plan.root, PROGRESS_DB_FILENAME), readonly=True)
    try:
        def capture(path: str) -> None:
            target = file_ops.open_sqlite(path)
            try:
                source.backup(target)
            finally:
                target.close()
        file_ops.write_binary_atomic(backup, capture)
    finally:
        source.close()
    file_ops.copy_file(backup, destination)
    connection = file_ops.open_sqlite(destination)
    try:
        _require_readable_schema(connection)
        if connection.execute('PRAGMA user_version').fetchone()[0] != PROGRESS_SCHEMA_VERSION:
            raise ProgressError('Prepared progress has unsupported schema version')
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ProgressError('Original progress snapshot failed integrity validation')
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ProgressError('Original progress snapshot has invalid dependencies')
        connection.execute('PRAGMA foreign_keys=ON')
        connection.execute('BEGIN IMMEDIATE')
        try:
            prior = {(row.relative_path, row.stage, row.leaf_path): StoredLeaf(
                row.cache_key, row.value, row.revision, row.origin, row.input_digest,
                row.fingerprints_json, row.input_kind) for row in _review_snapshot(connection).leaves}
            for row in plan.leaves:
                current = prior.get((row.relative_path, row.stage, row.leaf_path))
                if current != row.before:
                    raise ProgressError('Accepted state changed after planning')
                after = row.after
                connection.execute('UPDATE leaf SET cache_key=?, input_digest=?, fingerprints_json=? '
                                   'WHERE relative_path=? AND stage=? AND leaf_path=?',
                                   (after.cache_key, after.input_digest, after.fingerprints_json,
                                    row.relative_path, row.stage, row.leaf_path))
            for header in plan.headers:
                connection.execute('UPDATE file_stage SET run_fingerprint=?, source_digest=?, components_json=? '
                                   'WHERE relative_path=? AND stage=?',
                                   (header.run_fingerprint, header.source_digest, header.components_json,
                                    header.relative_path, header.stage))
                connection.execute('UPDATE stage_generation SET generation=generation+1 '
                                   'WHERE relative_path=? AND stage=?', (header.relative_path, header.stage))
            if plan.reset_undo:
                connection.execute('DELETE FROM review_journal')
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
        if connection.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ProgressError('Prepared progress failed integrity validation')
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ProgressError('Prepared progress has invalid dependencies')
        _require_readable_schema(connection)
        result = _review_snapshot(connection)
        by_identity = {(row.relative_path, row.stage, row.leaf_path): row for row in result.leaves}
        for row in plan.leaves:
            actual = by_identity[row.relative_path, row.stage, row.leaf_path]
            if (actual.cache_key != row.after.cache_key or actual.value != row.before.value
                    or actual.origin != row.before.origin or actual.revision < row.before.revision):
                raise ProgressError('Prepared accepted state failed verification')
    finally:
        connection.close()


def read_file_stage(
    connection: sqlite3.Connection, relative_path: str, stage: str,
) -> Optional[FileStageHeader]:
    """Return one file/stage header from an open connection, or None.

    Raises:
        ProgressError: The header cannot be read.
    """
    try:
        row = connection.execute(
            _FILE_STAGE_SQL + ' WHERE relative_path = ? AND stage = ?',
            (relative_path, stage),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ProgressError(f"Cannot read progress header for {relative_path} ({stage}): {exc}") from exc
    if row is None:
        return None
    return FileStageHeader(
        relative_path=row[0], stage=row[1], operation=row[2],
        run_fingerprint=row[3], source_digest=row[4], components_json=row[5],
    )


def read_stage_leaves(
    connection: sqlite3.Connection, relative_path: str, stage: str,
) -> Dict[str, StoredLeaf]:
    """Return accepted leaves for one file and stage from an open connection.

    Raises:
        ProgressError: The accepted leaves cannot be read.
    """
    try:
        rows = connection.execute(
            'SELECT leaf_path, cache_key, value, revision, origin, input_digest, fingerprints_json '
            + (', input_kind ' if _v2(connection) else '') +
            'FROM leaf WHERE relative_path = ? AND stage = ?',
            (relative_path, stage),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ProgressError(f"Cannot read accepted leaves for {relative_path} ({stage}): {exc}") from exc
    return {
        row[0]: StoredLeaf(
            cache_key=row[1], value=row[2], revision=row[3], origin=row[4],
            input_digest=row[5], fingerprints_json=row[6],
            input_kind=row[7] if len(row) > 7 else INPUT_UNKNOWN,
        )
        for row in rows
    }


def _load_legacy_documents(
    indexes: Sequence[LegacyIndexFile],
    file_ops: FileOperationsProtocol,
    logger: Logger,
) -> List[Tuple[LegacyIndexFile, ResumeIndex]]:
    """Read and validate pilot identities before audit or migration."""
    documents: List[Tuple[LegacyIndexFile, ResumeIndex]] = []
    seen: Dict[Tuple[str, str], str] = {}
    for item in indexes:
        try:
            loaded = load_resume_index(item.path, file_ops, logger)
        except FileOperationError as exc:
            raise ProgressError(str(exc)) from exc
        if loaded is None:
            raise ProgressError(f"resume index disappeared before reading: {item.path}")
        if loaded.stage != item.stage or loaded.relative_path != item.relative_path:
            raise ProgressError(
                f"resume index {item.path} claims stage {loaded.stage!r} "
                f"path {loaded.relative_path!r}; the file location is "
                f"stage {item.stage!r} path {item.relative_path!r}"
            )
        key = (item.relative_path, item.stage)
        if key in seen:
            raise ProgressError(
                f"resume indexes {seen[key]} and {item.path} both claim "
                f"{item.relative_path} stage {item.stage}"
            )
        seen[key] = item.path
        documents.append((item, loaded))
    return documents


def _load_legacy_audit_stages(
    files: Sequence[LegacyIndexFile],
    file_ops: FileOperationsProtocol,
    logger: Logger,
) -> Dict[Tuple[str, str], ResumeAuditStage]:
    """Parse pilot indexes into memory. Conflicting file/stage pairs fail."""
    stages: Dict[Tuple[str, str], ResumeAuditStage] = {}
    for item, index in _load_legacy_documents(files, file_ops, logger):
        key = (item.relative_path, item.stage)
        header = FileStageHeader(
            relative_path=index.relative_path,
            stage=index.stage,
            operation=index.operation,
            run_fingerprint=index.run_fingerprint,
            source_digest=None,
            components_json=None,
        )
        leaves = {
            path: StoredLeaf(
                cache_key=entry.cache_key,
                value=entry.value,
                revision=1,
                origin=PROGRESS_ORIGIN_LEGACY,
                input_digest=None,
                fingerprints_json=None,
            )
            for path, entry in index.leaves.items()
        }
        stages[key] = ResumeAuditStage(header=header, leaves=leaves)
    return stages


class ResumeAuditSource:
    """
    Read-only view of accepted progress for one result root.

    A database is opened with ``mode=ro`` and ``query_only``, then held in one
    deferred read transaction until ``close``. Pilot JSON is loaded into memory
    only when no database file exists. Nothing is created, migrated, written as
    a maintenance snapshot, compacted, or retired.
    """

    def __init__(
        self,
        connection: Optional[sqlite3.Connection],
        legacy: Optional[Dict[Tuple[str, str], ResumeAuditStage]],
        *,
        unimported_legacy: bool,
        legacy_only: bool,
        db_path: str = "",
    ) -> None:
        self._connection = connection
        self._db_path = db_path
        self._legacy = legacy or {}
        self.unimported_legacy = unimported_legacy
        self.legacy_only = legacy_only

    def __enter__(self) -> Self:
        return self

    def close(self) -> None:
        """Roll back the read transaction and close the connection, if one was opened.

        Raises:
            ProgressError: SQLite cannot close the snapshot cleanly.
        """
        connection = self._connection
        if connection is None:
            return
        self._connection = None
        try:
            try:
                if connection.in_transaction:
                    connection.rollback()
            finally:
                connection.close()
        except sqlite3.Error as exc:
            raise ProgressError(f"Cannot close progress snapshot {self._db_path}: {exc}") from exc

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def fetch(self, relative_path: str, stage: str) -> ResumeAuditStage:
        """Read one stage, translating SQLite failures into progress errors.

        Raises:
            ProgressError: The snapshot cannot supply the requested stage.
        """
        if self._connection is None:
            return self._legacy.get((relative_path, stage), ResumeAuditStage(None, {}))
        try:
            header = read_file_stage(self._connection, relative_path, stage)
            leaves = {} if header is None else read_stage_leaves(
                self._connection, relative_path, stage,
            )
            return ResumeAuditStage(header, leaves)
        except (sqlite3.Error, ProgressError) as exc:
            raise ProgressError(
                f"Cannot read stage {relative_path} ({stage}) from {self._db_path}: {exc}"
            ) from exc

    def read_work(self) -> List[WorkLeaf]:
        """Read all accepted answers from this same snapshot.

        Raises:
            ProgressError: SQLite cannot read the accepted work.
        """
        if self._connection is not None:
            try:
                return [_work_leaf(row) for row in self._connection.execute(_work_sql(self._connection))]
            except sqlite3.Error as exc:
                raise ProgressError(f"Cannot read accepted work from {self._db_path}: {exc}") from exc
        return [
            WorkLeaf(
                relative_path=path, stage=stage, leaf_path=leaf_path,
                cache_key=leaf.cache_key, value=leaf.value, revision=leaf.revision,
                origin=leaf.origin, input_digest=leaf.input_digest,
                fingerprints_json=leaf.fingerprints_json,
                run_fingerprint=snapshot.header.run_fingerprint,
                operation=snapshot.header.operation,
            )
            for (path, stage), snapshot in self._legacy.items()
            if snapshot.header is not None
            for leaf_path, leaf in snapshot.leaves.items()
        ]


def open_resume_audit_source(
    root: str,
    file_ops: FileOperationsProtocol,
    logger: Logger,
) -> ResumeAuditSource:
    """
    Open accepted progress for a read-only resume audit.

    Raises:
        ProgressError: The database cannot be read locally or pilot indexes are invalid.
    """
    _require_local_directory(root)
    legacy_files = _legacy_indexes(root)
    db_path = os.path.join(root, PROGRESS_DB_FILENAME)
    require_no_migration(db_path)
    if os.path.isfile(db_path):
        connection = _connect_readonly(db_path, file_ops)
        ready = False
        try:
            connection.execute('BEGIN')
            _require_healthy(connection, db_path, file_ops, copy_corrupt_to=None)
            _require_readable_schema(connection)
            ready = True
        except sqlite3.Error as exc:
            raise ProgressError(f"Cannot open progress snapshot {db_path}: {exc}") from exc
        finally:
            if not ready:
                connection.close()
        return ResumeAuditSource(
            connection, None,
            unimported_legacy=bool(legacy_files), legacy_only=False, db_path=db_path,
        )
    if not legacy_files:
        return ResumeAuditSource(None, {}, unimported_legacy=False, legacy_only=False)
    return ResumeAuditSource(
        None, _load_legacy_audit_stages(legacy_files, file_ops, logger),
        unimported_legacy=False, legacy_only=True,
    )


def progress_exists_message(root: str) -> str:
    """Warning text for a dry-run that found accepted progress. No leaf counts."""
    return (
        f"Accepted progress exists for this result ({root}). "
        f"A run without --continue replaces it. "
        f"--continue reuses leaves whose full request key still matches."
    )


def probe_progress(root: str, logger: Logger, file_ops: FileOperationsProtocol) -> None:
    """
    Read-only look at progress for ``--dry-run``.

    Does not create, migrate, snapshot, compact or replace anything. A missing
    database is silence. Readable progress or a pilot index that has not been
    retired logs a warning. Corrupt or unsupported state fails.

    Raises:
        ProgressError: Remote path, corrupt database, or unsupported schema.
    """
    _require_local_directory(root)
    has_rows = False
    db_path = os.path.join(root, PROGRESS_DB_FILENAME)
    require_no_migration(db_path)
    if os.path.isfile(db_path):
        connection = _connect_readonly(db_path, file_ops)
        try:
            _require_healthy(connection, db_path, file_ops, copy_corrupt_to=None)
            has_rows = _has_accepted_rows(connection)
        except sqlite3.Error as exc:
            raise ProgressError(f"Cannot inspect progress database {db_path}: {exc}") from exc
        finally:
            connection.close()
    if has_rows or _legacy_indexes(root):
        logger.warning(progress_exists_message(root))


class ProgressStore:
    """
    One SQLite connection for the progress database of a result root.

    Short transactions only. Callers must not hold a transaction across an
    HTTP request, and signal handlers must not call this object.
    """

    def __init__(self, root: str, db_path: str, connection: sqlite3.Connection,
                 file_ops: FileOperationsProtocol, logger: Logger) -> None:
        self.root = root
        self.db_path = db_path
        self.file_ops = file_ops
        self.logger = logger
        self._conn = connection
        self._lock = threading.Lock()
        self._snapshotted = False
        # Successful accepted-leaf batches, excluding lifecycle transactions.
        self.commit_count = 0

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute('BEGIN IMMEDIATE')
        try:
            yield
            self._conn.commit()
        finally:
            if self._conn.in_transaction:
                self._conn.rollback()

    def _pair_has_rows(self, relative_path: str, stage: str) -> bool:
        leaf_row = self._conn.execute(
            'SELECT 1 FROM leaf WHERE relative_path = ? AND stage = ? LIMIT 1',
            (relative_path, stage),
        ).fetchone()
        if leaf_row is not None:
            return True
        header = self._conn.execute(
            'SELECT 1 FROM file_stage WHERE relative_path = ? AND stage = ? LIMIT 1',
            (relative_path, stage),
        ).fetchone()
        return header is not None

    def _ensure_header(self, header: FileStageHeader) -> None:
        self._conn.execute(
            'INSERT INTO file_stage ('
            'relative_path, stage, operation, run_fingerprint, source_digest, components_json'
            ') VALUES (?, ?, ?, ?, ?, ?) '
            'ON CONFLICT(relative_path, stage) DO NOTHING',
            (
                header.relative_path, header.stage, header.operation, header.run_fingerprint,
                header.source_digest, header.components_json,
            ),
        )
        identity = self._conn.execute(
            'SELECT operation, run_fingerprint FROM file_stage '
            'WHERE relative_path = ? AND stage = ?',
            (header.relative_path, header.stage),
        ).fetchone()
        if identity != (header.operation, header.run_fingerprint):
            raise FileOperationError(
                f"Progress identity changed for {header.relative_path} ({header.stage}); "
                "refusing to write answers from another profile"
            )

    def _snapshot_unlocked(self) -> None:
        if self._snapshotted:
            return
        destination = os.path.join(self.root, PROGRESS_SNAPSHOT_FILENAME)

        def backup(temporary: str) -> None:
            snapshot = self.file_ops.open_sqlite(temporary)
            try:
                self._conn.backup(snapshot)
            finally:
                snapshot.close()

        try:
            self.file_ops.write_binary_atomic(destination, backup)
        except (OSError, sqlite3.Error, FileOperationError) as exc:
            raise ProgressError(
                f"Cannot snapshot progress before replacing it ({destination}): {exc}"
            ) from exc
        self._snapshotted = True

    def _legacy_was_migrated(self) -> bool:
        row = self._conn.execute(
            'SELECT value FROM meta WHERE key = ?', (PROGRESS_META_LEGACY_MIGRATED,),
        ).fetchone()
        return row is not None and row[0] == '1'

    def _retire_legacy_directory(self) -> None:
        """
        Move ``resume/`` to ``resume.retired/<utc>/``.

        The moved tree is the recoverable copy. A failure leaves it where it was.
        After a successful move, only the newest ``RESUME_RETIRED_KEEP`` directories remain.

        Raises:
            ProgressError: The directory could not be moved.
        """
        source = _legacy_directory(self.root)
        if source is None:
            return
        stamp = _utc_stamp()
        destination_root = os.path.join(self.root, RESUME_RETIRED_DIR_NAME)
        destination = os.path.join(destination_root, stamp)
        try:
            self.file_ops.move_directory(source, destination)
        except OSError as exc:
            raise ProgressError(
                f"Cannot retire resume indexes at {source} after preserving them: {exc}"
            ) from exc
        self.logger.info(f"Retired pilot resume indexes to {destination}")
        _prune_oldest(destination_root, _directory_names(destination_root), RESUME_RETIRED_KEEP, self.file_ops)

    def _import_legacy_documents(
        self, documents: Sequence[Tuple[LegacyIndexFile, ResumeIndex]],
    ) -> None:
        try:
            with self._lock, self._transaction():
                for item, index in documents:
                    self._conn.execute(
                        'INSERT INTO file_stage ('
                        'relative_path, stage, operation, run_fingerprint, '
                        'source_digest, components_json'
                        ') VALUES (?, ?, ?, ?, NULL, NULL)',
                        (item.relative_path, item.stage, index.operation, index.run_fingerprint),
                    )
                    for leaf_path, entry in index.leaves.items():
                        self._conn.execute(
                            'INSERT INTO leaf ('
                            'relative_path, stage, leaf_path, cache_key, value, revision, origin, '
                            'input_digest, fingerprints_json'
                            ') VALUES (?, ?, ?, ?, ?, 1, ?, NULL, NULL)',
                            (
                                item.relative_path, item.stage, leaf_path, entry.cache_key,
                                entry.value, PROGRESS_ORIGIN_LEGACY,
                            ),
                        )
                self._conn.execute(
                    'INSERT INTO meta (key, value) VALUES (?, ?) '
                    'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
                    (PROGRESS_META_LEGACY_MIGRATED, '1'),
                )
        except sqlite3.Error as exc:
            raise ProgressError(f"Failed to migrate resume indexes into {self.db_path}: {exc}") from exc

    def _import_legacy(self, indexes: Sequence[LegacyIndexFile]) -> None:
        """
        Load every pilot index, then commit them together.

        A bad, conflicting or unreadable index rolls the transaction back and
        leaves the JSON directory in place. Retirement happens only after commit.
        """
        documents = _load_legacy_documents(indexes, self.file_ops, self.logger)
        self._import_legacy_documents(documents)
        self._retire_legacy_directory()

    def _migrate_or_retire(self, continue_mode: bool) -> None:
        indexes = _legacy_indexes(self.root)
        if continue_mode:
            if indexes and not self._legacy_was_migrated():
                self._import_legacy(indexes)
            elif self._legacy_was_migrated() and _legacy_directory(self.root) is not None:
                self._retire_legacy_directory()
            return
        if _legacy_directory(self.root):
            self._retire_legacy_directory()

    def _prepare_connection(self) -> None:
        try:
            _require_healthy(self._conn, self.db_path, self.file_ops, copy_corrupt_to=self.root)
            version = int(self._conn.execute('PRAGMA user_version').fetchone()[0])
            tables = _user_tables(self._conn)
            if version == 0 and not tables:
                with self._transaction():
                    for statement in _CREATE_SCHEMA.split(';'):
                        if statement.strip():
                            self._conn.execute(statement)
                    create_v2(self._conn)
                    self._conn.execute(f'PRAGMA user_version = {PROGRESS_SCHEMA_VERSION}')
                    self._conn.execute('INSERT INTO meta VALUES (?, ?)',
                                       ('schema', str(PROGRESS_SCHEMA_VERSION)))
            elif version in (0, 1):
                _require_schema_columns(self._conn)
                destination = os.path.join(self.root, PROGRESS_MIGRATION_SNAPSHOT_FILENAME)

                def backup(temporary: str) -> None:
                    snapshot = self.file_ops.open_sqlite(temporary)
                    try:
                        self._conn.backup(snapshot)
                    finally:
                        snapshot.close()

                self.file_ops.write_binary_atomic(destination, backup)
                with self._transaction():
                    if not _v2(self._conn):
                        create_v2(self._conn)
                    require_v2(self._conn)
                    self._conn.execute(f'PRAGMA user_version = {PROGRESS_SCHEMA_VERSION}')
                    self._conn.execute('INSERT OR REPLACE INTO meta VALUES (?, ?)',
                                       ('schema', str(PROGRESS_SCHEMA_VERSION)))
            elif version != PROGRESS_SCHEMA_VERSION or not _SCHEMA_TABLES.issubset(tables):
                raise ProgressError(
                    f"progress database {self.db_path} has unsupported schema version {version} "
                    f"(expected {PROGRESS_SCHEMA_VERSION})"
                )
            _require_readable_schema(self._conn)
            self._conn.execute('PRAGMA journal_mode = DELETE')
            self._conn.execute('PRAGMA synchronous = FULL')
            self._conn.execute('PRAGMA foreign_keys = ON')
            self._conn.execute(f'PRAGMA busy_timeout = {PROGRESS_BUSY_TIMEOUT_MS}')
        except (sqlite3.Error, OSError, FileOperationError) as exc:
            raise ProgressError(f"Cannot prepare progress database {self.db_path}: {exc}") from exc

    @classmethod
    def open_existing(cls, root: str, file_ops: FileOperationsProtocol,
                      logger: Logger) -> 'ProgressStore':
        """
        Open a database that already holds accepted progress.

        Does not create a database, migrate pilot indexes, or replace rows.

        Raises:
            ProgressError: The database is missing, remote, corrupt, or unsupported.
        """
        _require_local_directory(root)
        db_path = os.path.join(root, PROGRESS_DB_FILENAME)
        require_no_migration(db_path)
        if not os.path.isfile(db_path):
            raise ProgressError(f"no accepted progress at {db_path}")
        try:
            connection = file_ops.open_sqlite(db_path)
        except sqlite3.Error as exc:
            _copy_corrupt(db_path, root, file_ops)
            raise ProgressError(f"Cannot open progress database {db_path}: {exc}") from exc
        store = cls(root, db_path, connection, file_ops, logger)
        prepared = False
        try:
            store._prepare_connection()
            prepared = True
        finally:
            if not prepared:
                connection.close()
        return store

    @classmethod
    def open(cls, root: str, file_ops: FileOperationsProtocol, logger: Logger, *,
             continue_mode: bool) -> 'ProgressStore':
        """
        Create or open the database and apply continue/fresh preparation.

        A fresh run moves pilot JSON indexes aside without importing them.
        ``--continue`` imports them in one transaction and only then retires
        the JSON directory.

        Raises:
            ProgressError: The database cannot be used or a destructive step
                could not preserve the previous copy.
        """
        _require_local_directory(root)
        file_ops.create_directory(root)
        db_path = os.path.join(root, PROGRESS_DB_FILENAME)
        require_no_migration(db_path)
        if os.path.exists(db_path) and not os.path.isfile(db_path):
            raise ProgressError(f"progress database path is not a file: {db_path}")
        try:
            connection = file_ops.open_sqlite(db_path)
        except sqlite3.Error as exc:
            _copy_corrupt(db_path, root, file_ops)
            raise ProgressError(f"Cannot open progress database {db_path}: {exc}") from exc
        store = cls(root, db_path, connection, file_ops, logger)
        prepared = False
        try:
            store._prepare_connection()
            store._migrate_or_retire(continue_mode)
            prepared = True
        finally:
            if not prepared:
                connection.close()
        return store

    def close(self) -> None:
        """Close the connection. Further calls are errors."""
        self._conn.close()

    def review_snapshot(self) -> ReviewSnapshot:
        """Read review metadata through this store's connection."""
        with self._lock:
            return _review_snapshot(self._conn)

    @contextmanager
    def _review_transaction(self) -> Iterator[None]:
        try:
            with self._lock, self._transaction():
                yield
        except sqlite3.Error as exc:
            raise ProgressError(f'Cannot persist review bookkeeping: {exc}') from exc

    def undo_import(self) -> UndoPlan:
        """Validate and restore the last import in one transaction.

        Raises:
            ReviewError: Subsequent progress conflicts with restoration.
            ProgressError: The restoration could not be committed.
        """
        try:
            with self._lock, self._transaction():
                return restore_import(self._conn, _review_snapshot(self._conn))
        except sqlite3.Error as exc:
            raise ProgressError(f'Failed to undo import: {exc}') from exc

    def mark_published(self, relative_path: str, stage: str) -> None:
        """Clear only the successfully published view's stale marker."""
        with self._review_transaction():
            self._conn.execute('DELETE FROM stale_view WHERE relative_path=? AND stage=?',
                               (relative_path, stage))

    def is_view_stale(self, relative_path: str, stage: str) -> bool:
        """Whether this view has an unpublished accepted-state change."""
        with self._lock:
            return self._conn.execute('SELECT 1 FROM stale_view WHERE relative_path=? AND stage=?',
                                      (relative_path, stage)).fetchone() is not None

    def set_input_kind(self, relative_path: str, stage: str, kinds: Mapping[str, str]) -> None:
        """Persist actual per-leaf input provenance after accepting a stage."""
        with self._review_transaction():
            self._conn.executemany(
                'UPDATE leaf SET input_kind=? WHERE relative_path=? AND stage=? AND leaf_path=?',
                [(kind, relative_path, stage, path) for path, kind in kinds.items()],
            )

    def prepare_cache_write(self, directory: str, operation: str, entries: Mapping[str, Any]) -> None:
        """Register intentions before a snapshot can reach the filesystem."""
        directory = os.path.normcase(os.path.realpath(os.path.abspath(directory)))
        with self._review_transaction():
            journal = journal_document(self._conn)
            if journal is None:
                return
            operation_id = journal.operation_id
            accepted = {row.cache_key: row for row in journal.cache_answers}
            for key, entry in entries.items():
                row = accepted.get(key)
                if row is None or (row.stage == STAGE_TRANSLATED) != (operation == OPERATION_TRANSLATION) or entry.get('value') != row.value:
                    continue
                entry[CACHE_REVIEW_OPERATION] = operation_id
                self._conn.execute(
                    'INSERT OR IGNORE INTO cache_write(operation_id,directory,operation,cache_key) '
                    'VALUES (?,?,?,?)', (operation_id, directory, operation, key),
                )

    def confirm_cache_write(self, directory: str, operation: str, entries: Mapping[str, Any]) -> None:
        """Confirm only entries that were actually saved by this snapshot."""
        directory = os.path.normcase(os.path.realpath(os.path.abspath(directory)))
        with self._review_transaction():
            for key, entry in entries.items():
                operation_id = entry.get(CACHE_REVIEW_OPERATION)
                if operation_id:
                    self._conn.execute('UPDATE cache_write SET confirmed=1 WHERE '
                                       'operation_id=? AND directory=? AND operation=? AND cache_key=?',
                                       (operation_id, directory, operation, key))

    def cache_obligations(self) -> List[CacheWriteObligation]:
        """Read persistent write intentions and outstanding cleanup work."""
        with self._lock:
            return _cache_writes(self._conn)

    def finish_cache_obligation(self, obligation: CacheWriteObligation, *, written: bool = False) -> None:
        """Confirm a recovered write or remove a completed obligation."""
        with self._review_transaction():
            identity = (obligation.operation_id, obligation.directory, obligation.operation, obligation.cache_key)
            journal = journal_document(self._conn)
            if written and (journal is None or journal.operation_id != obligation.operation_id):
                # Superseded imports have no undo, but unresolved intentions
                # must first be reconciled before their registration can retire.
                self._conn.execute('DELETE FROM cache_write WHERE operation_id=? AND directory=? '
                                   'AND operation=? AND cache_key=? AND revoked=0', identity)
            if written:
                self._conn.execute('UPDATE cache_write SET confirmed=1 WHERE operation_id=? AND '
                                   'directory=? AND operation=? AND cache_key=?', identity)
            else:
                self._conn.execute('DELETE FROM cache_write WHERE operation_id=? AND '
                                   'directory=? AND operation=? AND cache_key=?', identity)

    def maybe_vacuum(self) -> None:
        """
        Compact after a finished run when free pages cross both thresholds.

        A failure is logged. Accepted rows are left as they are.
        """
        with self._lock:
            try:
                freelist = int(self._conn.execute('PRAGMA freelist_count').fetchone()[0])
                pages = int(self._conn.execute('PRAGMA page_count').fetchone()[0])
            except sqlite3.Error as exc:
                self.logger.warning(f"Progress compaction check failed: {exc}")
                return
            if freelist < PROGRESS_VACUUM_MIN_FREELIST or freelist * PROGRESS_VACUUM_FREELIST_RATIO < pages:
                return
            try:
                self._conn.execute('VACUUM')
            except sqlite3.Error as exc:
                self.logger.warning(f"Progress compaction failed; accepted rows were kept: {exc}")
                return
        self.logger.info(f"Compacted progress database {self.db_path}")

    def fetch_file_stage(self, relative_path: str, stage: str) -> Optional[FileStageHeader]:
        """Return the header for one file and stage, or None when it was never stored."""
        with self._lock:
            return read_file_stage(self._conn, relative_path, stage)

    def fetch_leaves(self, relative_path: str, stage: str) -> Dict[str, StoredLeaf]:
        """Load accepted leaves for one file and stage."""
        with self._lock:
            return read_stage_leaves(self._conn, relative_path, stage)

    def replace_file_stage(self, relative_path: str, stage: str) -> None:
        """
        Drop accepted rows for one file and stage.

        When the pair has rows, a consistent snapshot of the whole database
        is written first. A snapshot failure leaves the live database unchanged.

        Raises:
            ProgressError: The snapshot could not be written.
            FileOperationError: The replacement transaction failed.
        """
        try:
            with self._lock:
                if self._pair_has_rows(relative_path, stage):
                    self._snapshot_unlocked()
                with self._transaction():
                    self._conn.execute(
                        'INSERT INTO stage_generation VALUES(?,?,1) '
                        'ON CONFLICT(relative_path,stage) DO UPDATE SET generation=generation+1',
                        (relative_path, stage),
                    )
                    self._conn.execute(
                        'DELETE FROM leaf WHERE relative_path = ? AND stage = ?',
                        (relative_path, stage),
                    )
                    self._conn.execute(
                        'DELETE FROM file_stage WHERE relative_path = ? AND stage = ?',
                        (relative_path, stage),
                    )
                    mark_stale(self._conn, ((relative_path, stage), (relative_path, STAGE_FINAL)))
        except sqlite3.Error as exc:
            raise FileOperationError(
                f"Failed to replace accepted progress for {relative_path}: {exc}"
            ) from exc

    def write_stage_changes(
        self,
        header: FileStageHeader,
        upserts: Mapping[str, StoredLeaf],
        deletes: Sequence[str],
    ) -> None:
        """
        Insert or replace dirty leaves and delete discarded ones in one transaction.

        Raises:
            FileOperationError: The transaction could not be committed.
        """
        if not upserts and not deletes:
            return
        try:
            with self._lock:
                with self._transaction():
                    self._ensure_header(header)
                    for leaf_path in deletes:
                        self._conn.execute(
                            'DELETE FROM leaf WHERE relative_path = ? AND stage = ? AND leaf_path = ?',
                            (header.relative_path, header.stage, leaf_path),
                        )
                    for leaf_path, leaf in upserts.items():
                        self._conn.execute(
                            'INSERT INTO leaf ('
                            'relative_path, stage, leaf_path, cache_key, value, revision, origin, '
                            'input_digest, fingerprints_json, input_kind'
                            ') VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) '
                            'ON CONFLICT(relative_path, stage, leaf_path) DO UPDATE SET '
                            'cache_key = excluded.cache_key, value = excluded.value, '
                            'revision = excluded.revision, origin = excluded.origin, '
                            'input_digest = excluded.input_digest, '
                            'fingerprints_json = excluded.fingerprints_json, input_kind = excluded.input_kind',
                            (
                                header.relative_path, header.stage, leaf_path, leaf.cache_key,
                                leaf.value, leaf.revision, leaf.origin, leaf.input_digest,
                                leaf.fingerprints_json, leaf.input_kind,
                            ),
                        )
                    mark_stale(self._conn, ((header.relative_path, header.stage), (header.relative_path, STAGE_FINAL)))
                self.commit_count += 1
        except sqlite3.Error as exc:
            raise FileOperationError(
                f"Failed to commit accepted progress for {header.relative_path}: {exc}"
            ) from exc

    def complete_file_stage(self, header: FileStageHeader) -> None:
        """
        Fill empty audit columns when the stored fingerprint still matches.

        A pilot import leaves ``source_digest`` and ``components_json`` empty.
        A matching ``--continue`` has already computed them. Only those empty
        columns are written. Leaves, revision, origin and the fingerprint stay
        as they are. A header that already has both columns is left untouched,
        so an unchanged continue does not start a write transaction.

        Raises:
            FileOperationError: The update could not be committed.
        """
        if header.source_digest is None and header.components_json is None:
            return
        with self._lock:
            row = self._conn.execute(
                'SELECT source_digest, components_json FROM file_stage '
                'WHERE relative_path = ? AND stage = ? AND operation = ? AND run_fingerprint = ?',
                (header.relative_path, header.stage, header.operation, header.run_fingerprint),
            ).fetchone()
            if row is None:
                return
            need_digest = row[0] is None and header.source_digest is not None
            need_components = row[1] is None and header.components_json is not None
            if not need_digest and not need_components:
                return
            try:
                with self._transaction():
                    self._conn.execute(
                        'UPDATE file_stage SET '
                        'source_digest = COALESCE(source_digest, ?), '
                        'components_json = COALESCE(components_json, ?) '
                        'WHERE relative_path = ? AND stage = ? '
                        'AND operation = ? AND run_fingerprint = ?',
                        (
                            header.source_digest, header.components_json,
                            header.relative_path, header.stage,
                            header.operation, header.run_fingerprint,
                        ),
                    )
            except sqlite3.Error as exc:
                raise FileOperationError(
                    f"Failed to record progress identity for {header.relative_path}: {exc}"
                ) from exc

    def read_work(self) -> List[WorkLeaf]:
        """Return every accepted leaf in this database.

        Raises:
            ProgressError: The accepted work cannot be read.
        """
        try:
            with self._lock:
                rows = self._conn.execute(_work_sql(self._conn)).fetchall()
        except sqlite3.Error as exc:
            raise ProgressError(f"Cannot read accepted work from {self.db_path}: {exc}") from exc
        return [_work_leaf(row) for row in rows]

    def apply_review(self, plan: ApplyPlan) -> None:
        """
        Commit one review plan. A failure rolls the transaction back.

        Raises:
            ProgressError: A row changed since the plan was built, or SQLite failed.
        """
        if not plan.updates and not plan.deletes:
            return
        try:
            with self._lock:
                with self._transaction():
                    before = _review_snapshot(self._conn)
                    if plan.affected_keys:
                        affected_keys = set(plan.affected_keys)
                        current = tuple(r for r in before.leaves if r.cache_key in affected_keys)
                        if current != plan.expected_leaves:
                            raise ProgressError('Accepted key group changed since import planning; nothing was imported')
                    for update in plan.updates:
                        row = self._conn.execute(
                            'SELECT revision, cache_key FROM leaf '
                            'WHERE relative_path = ? AND stage = ? AND leaf_path = ?',
                            (update.relative_path, update.stage, update.leaf_path),
                        ).fetchone()
                        if (
                            row is None
                            or int(row[0]) != update.expected_revision
                            or row[1] != update.cache_key
                        ):
                            raise ProgressError(
                                f"accepted progress changed for {update.relative_path} "
                                f"stage {update.stage} leaf {update.leaf_path}"
                            )
                        self._conn.execute(
                            'UPDATE leaf SET value = ?, revision = ?, origin = ? '
                            'WHERE relative_path = ? AND stage = ? AND leaf_path = ?',
                            (
                                update.value, update.revision, update.origin,
                                update.relative_path, update.stage, update.leaf_path,
                            ),
                        )
                    for delete in plan.deletes:
                        self._conn.execute(
                            'DELETE FROM leaf WHERE relative_path = ? AND stage = ? AND leaf_path = ?',
                            (delete.relative_path, delete.stage, delete.leaf_path),
                        )
                    record_import(self._conn, plan, before, _review_snapshot(self._conn))
                self.commit_count += 1
        except ProgressError:
            raise
        except sqlite3.Error as exc:
            raise ProgressError(f"Failed to import review edits: {exc}") from exc
