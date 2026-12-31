"""Read a consistent v2 accepted-state snapshot of either released source."""
from __future__ import annotations

import os
import sqlite3
import sys

from llm_conductor.exceptions import FileOperationError, ProgressError
from llm_conductor.interfaces import FileOperationsProtocol
from llm_conductor.source_contracts.constants_115 import (
    PROGRESS_DB_FILENAME,
    PROGRESS_SCHEMA_VERSION,
    RESUME_DIR_NAME,
)
from llm_conductor.source_contracts.progress_types import (
    CacheWriteObligation,
    FileStageHeader,
    ReviewSnapshot,
    WorkLeaf,
)
from llm_conductor.source_contracts.review_journal import parse_import_journal

# These are the required v2 fields and revision triggers in both releases.
_LEAVES = """SELECT leaf.relative_path, leaf.stage, leaf.leaf_path, leaf.cache_key, leaf.value,
       leaf.revision, leaf.origin, leaf.input_digest, leaf.fingerprints_json,
       file_stage.run_fingerprint, file_stage.operation, leaf.input_kind
FROM leaf
JOIN file_stage
  ON leaf.relative_path = file_stage.relative_path AND leaf.stage = file_stage.stage
ORDER BY leaf.relative_path, leaf.stage, leaf.leaf_path"""
_HEADERS = """SELECT relative_path, stage, operation, run_fingerprint, source_digest, components_json
FROM file_stage"""
_TRIGGERS = frozenset({
    'leaf_insert_revision', 'leaf_update_revision', 'leaf_keep_revision',
    'leaf_revision_raised', 'stage_new_generation',
})
_TABLES = frozenset({
    'meta', 'file_stage', 'leaf', 'leaf_revision', 'stage_generation',
    'review_journal', 'stale_view', 'cache_write',
})
_DRIVE_REMOTE = 4


def _require_local(root: str) -> None:
    normalized = os.path.abspath(root)
    if normalized.startswith(('\\\\', '//')):
        raise ProgressError('unavailable: source progress must stay on a local disk')
    if sys.platform == 'win32':
        import ctypes

        drive = os.path.splitdrive(normalized)[0]
        if drive and int(ctypes.windll.kernel32.GetDriveTypeW(drive + '\\')) == _DRIVE_REMOTE:
            raise ProgressError('unavailable: source progress must stay on a local disk')


def read_progress(root: str, file_ops: FileOperationsProtocol) -> ReviewSnapshot:
    """Read the frozen v2 accepted snapshot without mutating files or state.

    The identical database schema in v1.1.4 and v1.1.5 does not identify the
    release. Callers must establish which release produced the accepted keys
    using source configuration and request evidence.
    """
    _require_local(root)
    path = os.path.join(root, PROGRESS_DB_FILENAME)
    if not os.path.exists(path):
        if os.path.isdir(os.path.join(root, RESUME_DIR_NAME)):
            raise ProgressError('unavailable: prepare pilot progress using the old release first')
        return ReviewSnapshot((), {}, {})
    try:
        connection = file_ops.open_sqlite(path, readonly=True)
    except (sqlite3.Error, OSError, FileOperationError) as exc:
        raise ProgressError('unavailable: unreadable source progress') from exc
    try:
        connection.execute('PRAGMA query_only = ON')
        connection.execute('BEGIN')
        if connection.execute('PRAGMA user_version').fetchone()[0] != PROGRESS_SCHEMA_VERSION:
            raise ProgressError('unavailable: prepare the old database schema using the old release first')
        if connection.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ProgressError('unavailable: corrupt source progress')
        if connection.execute('PRAGMA foreign_key_check').fetchall():
            raise ProgressError('unavailable: accepted progress has invalid dependencies')
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _TABLES <= tables:
            raise ProgressError('progress database is missing its tables')
        triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        if not _TRIGGERS <= triggers:
            raise ProgressError('progress database is missing revision protection triggers')
        metadata = dict(connection.execute('SELECT key, value FROM meta'))
        revisions = {(row[0], row[1], row[2]): row[3] for row in connection.execute(
            'SELECT relative_path, stage, leaf_path, revision FROM leaf_revision')}
        leaves = tuple(WorkLeaf(*row) for row in connection.execute(_LEAVES))
        if connection.execute('SELECT COUNT(*) FROM leaf').fetchone()[0] != len(leaves):
            raise ProgressError('unavailable: accepted rows have no stage headers')
        headers = {(row[0], row[1]): FileStageHeader(*row) for row in connection.execute(_HEADERS)}
        generations = {(row[0], row[1]): row[2] for row in connection.execute(
            'SELECT relative_path, stage, generation FROM stage_generation')}
        if (any(type(revision) is not int or revision < 1 for revision in revisions.values())
                or any(type(row.revision) is not int or row.revision < 1
                       or revisions.get((row.relative_path, row.stage, row.leaf_path)) != row.revision
                       for row in leaves)
                or any(type(generation) is not int or generation < 1 for generation in generations.values())
                or not headers.keys() <= generations.keys()):
            raise ProgressError('unavailable: invalid revision or generation allocator')
        stale = tuple(connection.execute('SELECT relative_path, stage FROM stale_view ORDER BY 1, 2'))
        writes = tuple(CacheWriteObligation(row[0], row[1], row[2], row[3], bool(row[4]), bool(row[5]))
                       for row in connection.execute(
                           'SELECT operation_id,directory,operation,cache_key,confirmed,revoked '
                           'FROM cache_write ORDER BY directory,operation,cache_key'))
        journal_row = connection.execute('SELECT document FROM review_journal WHERE singleton = 1').fetchone()
        journal = parse_import_journal(journal_row[0]) if journal_row is not None else None
        return ReviewSnapshot(leaves, headers, generations, journal, stale, writes, revisions, metadata)
    except sqlite3.Error as exc:
        raise ProgressError('unavailable: unreadable progress snapshot') from exc
    finally:
        connection.close()
