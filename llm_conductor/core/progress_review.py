"""SQLite v2 migration and durable review bookkeeping.

Callers own the work lock and transaction. This module never opens files or
commits transactions independently of its owning progress store.
"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Sequence

from llm_conductor.constants import INPUT_UNKNOWN
from llm_conductor.core.progress_types import (
    ApplyPlan,
    ImportJournal,
    ReviewSnapshot,
    UndoPlan,
)
from llm_conductor.core.review import build_import_journal, build_undo_plan
from llm_conductor.core.review_journal import (
    parse_import_journal,
    serialize_import_journal,
)
from llm_conductor.exceptions import ProgressError

_DDL = (
    f"ALTER TABLE leaf ADD COLUMN input_kind TEXT NOT NULL DEFAULT '{INPUT_UNKNOWN}'",
    ('CREATE TABLE leaf_revision (relative_path TEXT, stage TEXT, leaf_path TEXT, '
     'revision INTEGER NOT NULL, PRIMARY KEY(relative_path, stage, leaf_path))'),
    'INSERT INTO leaf_revision SELECT relative_path, stage, leaf_path, revision FROM leaf',
    ('CREATE TABLE stage_generation (relative_path TEXT, stage TEXT, generation INTEGER NOT NULL, '
     'PRIMARY KEY(relative_path, stage))'),
    'INSERT INTO stage_generation SELECT relative_path, stage, 1 FROM file_stage',
    ('CREATE TABLE review_journal (singleton INTEGER PRIMARY KEY CHECK(singleton = 1), '
     'document TEXT NOT NULL)'),
    'CREATE TABLE stale_view (relative_path TEXT, stage TEXT, PRIMARY KEY(relative_path, stage))',
    ('CREATE TABLE cache_write (operation_id TEXT, directory TEXT, operation TEXT, cache_key TEXT, '
     'confirmed INTEGER NOT NULL DEFAULT 0, revoked INTEGER NOT NULL DEFAULT 0, '
     'PRIMARY KEY(operation_id, directory, operation, cache_key))'),
    """CREATE TRIGGER leaf_insert_revision AFTER INSERT ON leaf BEGIN
        UPDATE leaf SET revision = MAX(NEW.revision, COALESCE((SELECT revision + 1
          FROM leaf_revision WHERE relative_path = NEW.relative_path AND stage = NEW.stage
          AND leaf_path = NEW.leaf_path), 1))
          WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND leaf_path = NEW.leaf_path;
        INSERT INTO leaf_revision SELECT relative_path, stage, leaf_path, revision FROM leaf
          WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND leaf_path = NEW.leaf_path
          ON CONFLICT(relative_path, stage, leaf_path) DO UPDATE SET revision = excluded.revision;
    END""",
    """CREATE TRIGGER leaf_update_revision AFTER UPDATE ON leaf
      WHEN NEW.value != OLD.value OR NEW.cache_key != OLD.cache_key OR NEW.origin != OLD.origin
      BEGIN
        UPDATE leaf SET revision = MAX(NEW.revision, OLD.revision + 1)
          WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND leaf_path = NEW.leaf_path;
        INSERT INTO leaf_revision SELECT relative_path, stage, leaf_path, revision FROM leaf
          WHERE relative_path = NEW.relative_path AND stage = NEW.stage AND leaf_path = NEW.leaf_path
          ON CONFLICT(relative_path, stage, leaf_path) DO UPDATE SET revision = excluded.revision;
      END""",
    """CREATE TRIGGER leaf_keep_revision AFTER UPDATE ON leaf
      WHEN NEW.value = OLD.value AND NEW.cache_key = OLD.cache_key AND NEW.origin = OLD.origin
        AND NEW.revision < OLD.revision BEGIN
        UPDATE leaf SET revision = OLD.revision WHERE relative_path = NEW.relative_path
          AND stage = NEW.stage AND leaf_path = NEW.leaf_path;
      END""",
    """CREATE TRIGGER leaf_revision_raised AFTER UPDATE OF revision ON leaf
      WHEN NEW.revision > OLD.revision BEGIN
        INSERT INTO leaf_revision VALUES(NEW.relative_path, NEW.stage, NEW.leaf_path, NEW.revision)
          ON CONFLICT(relative_path, stage, leaf_path) DO UPDATE SET revision = MAX(revision, excluded.revision);
      END""",
    """CREATE TRIGGER stage_new_generation AFTER INSERT ON file_stage BEGIN
        INSERT INTO stage_generation VALUES(NEW.relative_path, NEW.stage, 1)
          ON CONFLICT(relative_path, stage) DO UPDATE SET generation = generation + 1;
      END""",
)


def create_v2(connection: sqlite3.Connection) -> None:
    """Add v2 objects inside the caller's migration transaction."""
    for statement in _DDL:
        connection.execute(statement)


def require_v2(connection: sqlite3.Connection) -> None:
    """Validate required columns and triggers without changing the database."""
    for query in (
        'SELECT input_kind FROM leaf LIMIT 0',
        'SELECT relative_path, stage, leaf_path, revision FROM leaf_revision LIMIT 0',
        'SELECT relative_path, stage, generation FROM stage_generation LIMIT 0',
        'SELECT singleton, document FROM review_journal LIMIT 0',
        'SELECT relative_path, stage FROM stale_view LIMIT 0',
        'SELECT operation_id, directory, operation, cache_key, confirmed, revoked FROM cache_write LIMIT 0',
    ):
        connection.execute(query)
    triggers = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    if not {'leaf_insert_revision', 'leaf_update_revision', 'leaf_keep_revision',
            'leaf_revision_raised', 'stage_new_generation'} <= triggers:
        raise ProgressError('progress database is missing revision protection triggers')


def journal_document(connection: sqlite3.Connection) -> ImportJournal | None:
    """Read and validate the singleton undo record."""
    row = connection.execute('SELECT document FROM review_journal WHERE singleton = 1').fetchone()
    return parse_import_journal(row[0]) if row is not None else None


def mark_stale(connection: sqlite3.Connection, views: Sequence[tuple[str, str]]) -> None:
    """Mark individual output views stale in the accepted-state transaction."""
    connection.executemany('INSERT OR IGNORE INTO stale_view VALUES (?, ?)', views)


def record_import(connection: sqlite3.Connection, plan: ApplyPlan,
                  before: ReviewSnapshot, after: ReviewSnapshot) -> None:
    """Replace undo history in the same transaction as the import."""
    previous = journal_document(connection)
    if previous is not None:
        connection.execute('DELETE FROM cache_write WHERE operation_id=? AND confirmed=1 AND revoked=0',
                           (previous.operation_id,))
    journal = build_import_journal(plan, before, after, uuid.uuid4().hex)
    connection.execute('INSERT OR REPLACE INTO review_journal VALUES (1, ?)',
                       (serialize_import_journal(journal),))
    mark_stale(connection, journal.stale)


def restore_import(connection: sqlite3.Connection, snapshot: ReviewSnapshot) -> UndoPlan:
    """Check and restore the last import inside the caller's transaction."""
    plan = build_undo_plan(snapshot)
    for row in plan.restores:
        # Delete/reinsert retains every old field; the permanent allocator prevents ABA.
        connection.execute('DELETE FROM leaf WHERE relative_path=? AND stage=? AND leaf_path=?',
                           (row.relative_path, row.stage, row.leaf_path))
        connection.execute(
            'INSERT INTO leaf (relative_path,stage,leaf_path,cache_key,value,revision,origin,'
            'input_digest,fingerprints_json,input_kind) VALUES (?,?,?,?,?,?,?,?,?,?)',
            (row.relative_path, row.stage, row.leaf_path, row.cache_key, row.value,
             row.revision + 1, row.origin, row.input_digest, row.fingerprints_json, row.input_kind),
        )
    connection.execute('UPDATE cache_write SET revoked=1 WHERE operation_id=?', (plan.operation_id,))
    connection.execute('DELETE FROM review_journal')
    mark_stale(connection, plan.stale)
    return plan
