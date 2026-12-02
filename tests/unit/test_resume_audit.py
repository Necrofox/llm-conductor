# -*- coding: utf-8 -*-
"""Unit tests for the read-only resume audit helpers."""
import sqlite3
import threading
from pathlib import Path

import pytest

from llm_conductor.cli.resume_audit import project_known_values
from llm_conductor.constants import (
    PROGRESS_DB_FILENAME,
    PROGRESS_ORIGIN_MODEL,
    STAGE_TRANSLATED,
)
from llm_conductor.core.io import FileOperations
from llm_conductor.core.progress import ProgressStore, open_resume_audit_source
from llm_conductor.exceptions import ProgressError
from tests.support import RecordingLogger


def test_unknown_translation_is_not_replaced_with_the_original():
    projected = project_known_values({"word": "Hello", "code": "123"}, {'["code"]': "123"}, 8)
    assert projected["code"] == "123"
    assert not isinstance(projected["word"], str)


def test_open_audit_keeps_one_snapshot_until_close(tmp_path: Path):
    root = tmp_path / "result"
    logger = RecordingLogger()
    ops = FileOperations()
    store = ProgressStore.open(str(root), ops, logger, continue_mode=False)
    store.close()
    database = root / PROGRESS_DB_FILENAME
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "INSERT INTO file_stage ("
            "relative_path, stage, operation, run_fingerprint"
            ") VALUES (?, ?, ?, ?)",
            ("a.json", STAGE_TRANSLATED, "translation", "fp"),
        )
        connection.execute(
            "INSERT INTO leaf ("
            "relative_path, stage, leaf_path, cache_key, value, revision, origin"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("a.json", STAGE_TRANSLATED, '["a"]', "key", "OLD", 1, PROGRESS_ORIGIN_MODEL),
        )
        connection.commit()
    finally:
        connection.close()

    errors: list = []
    done = threading.Event()

    def write_new_value() -> None:
        writer = None
        try:
            writer = sqlite3.connect(database)
            writer.execute("PRAGMA busy_timeout = 5000")
            writer.execute(
                "UPDATE leaf SET value = ? WHERE leaf_path = ?",
                ("NEW", '["a"]'),
            )
            writer.commit()
        except Exception as exc:  # noqa: BLE001 - the assertion reports the writer failure
            errors.append(exc)
        finally:
            if writer is not None:
                writer.close()
            done.set()

    with open_resume_audit_source(str(root), ops, logger) as opened:
        assert opened._connection is not None
        assert opened._connection.in_transaction
        assert opened.fetch("a.json", STAGE_TRANSLATED).leaves['["a"]'].value == "OLD"
        assert opened.read_work()[0].value == "OLD"
        thread = threading.Thread(target=write_new_value)
        thread.start()
        done.wait(0.3)
        assert opened.fetch("a.json", STAGE_TRANSLATED).leaves['["a"]'].value == "OLD"
        assert opened.read_work()[0].value == "OLD"
    thread.join(5)
    assert not errors
    assert done.is_set()

    with open_resume_audit_source(str(root), ops, logger) as reopened:
        assert reopened.fetch("a.json", STAGE_TRANSLATED).leaves['["a"]'].value == "NEW"
        assert reopened.read_work()[0].value == "NEW"


@pytest.mark.parametrize("operation", ["fetch", "read_work"])
def test_snapshot_translates_sqlite_read_failures(tmp_path, operation):
    ops = FileOperations()
    logger = RecordingLogger()
    root = tmp_path / "result"
    ProgressStore.open(str(root), ops, logger, continue_mode=False).close()
    database = root / PROGRESS_DB_FILENAME
    before = database.read_bytes()
    with open_resume_audit_source(str(root), ops, logger) as source:
        connection = source._connection
        assert connection is not None
        connection.set_authorizer(lambda *_args: sqlite3.SQLITE_DENY)
        try:
            with pytest.raises(ProgressError, match=str(database).replace("\\", "\\\\")):
                if operation == "fetch":
                    source.fetch("a.json", STAGE_TRANSLATED)
                else:
                    source.read_work()
        finally:
            connection.set_authorizer(None)
    assert source._connection is None
    assert database.read_bytes() == before
