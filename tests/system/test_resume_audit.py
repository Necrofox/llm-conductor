# -*- coding: utf-8 -*-
"""Read-only resume audit and ledger stage summaries. No live inference."""
import logging
import sqlite3
from pathlib import Path

import pytest

from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    OPERATION_TRANSLATION,
    PROGRESS_DB_FILENAME,
    RESUME_SCHEMA_VERSION,
    STAGE_TRANSLATED,
)
from llm_conductor.core.cache import CacheManager
from llm_conductor.core.io import FileOperations
from llm_conductor.core.leaf_report import hash_text
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import ResumeAuditSource
from llm_conductor.exceptions import ProgressError
from tests.system.harness import TRANSLATE_PROMPT

FOUR = {"a": "One", "b": "Two", "c": "Three", "d": "Four"}
PAIR = {"a": "Hello", "b": "Hello"}


class _FirstHttpFailure:
    """True only for the first boolean check, so one HTTP try fails and the retry succeeds."""

    def __init__(self) -> None:
        self._used = False

    def __bool__(self) -> bool:
        if self._used:
            return False
        self._used = True
        return True


def _watch(caplog) -> None:
    caplog.set_level(logging.INFO, logger="conductor")


def _files(root: Path) -> dict:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _database(workspace, target: str) -> Path:
    return workspace.root / "result" / target / PROGRESS_DB_FILENAME


def _prepare_four(workspace, run_main) -> None:
    workspace.write_configs(dedup__enabled=False)
    workspace.write_json("four.json", FOUR)
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate", "--no-cache",
    ) == EXIT_SUCCESS


def _append_d_context(workspace) -> None:
    with (workspace.root / "context.toml").open("a", encoding="utf-8") as stream:
        stream.write(
            '\n[[leaves]]\npath = \'["d"]\'\nslot = "role"\n'
            'text = "Use a short label."\n'
        )


def _forbid_cache_io(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("resume audit must not touch the cache")

    monkeypatch.setattr(CacheManager, "load", forbidden)
    monkeypatch.setattr(CacheManager, "get", forbidden)
    monkeypatch.setattr(CacheManager, "set", forbidden)
    monkeypatch.setattr(CacheManager, "save", forbidden)


def test_missing_progress_is_a_fresh_stage(workspace, model, run_main, caplog):
    _watch(caplog)
    assert run_main(
        "run", "--target", "sample.json", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert "this stage would start fresh" in caplog.text
    assert "resume miss" not in caplog.text
    assert not _database(workspace, "sample.json").exists()
    assert not model.requests


def test_dry_run_without_continue_does_not_count_matches(workspace, model, run_main, caplog):
    _prepare_four(workspace, run_main)
    _watch(caplog)
    caplog.clear()
    model.requests.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate", "--dry-run", "--no-cache",
    ) == EXIT_SUCCESS
    assert "Accepted progress exists" in caplog.text
    assert "--continue audit:" not in caplog.text
    assert not model.requests


def test_changed_leaf_context_plans_three_matches_then_resumes_them(
        workspace, model, run_main, caplog, monkeypatch):
    _prepare_four(workspace, run_main)
    _append_d_context(workspace)
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert (
        "four.json translated: loaded 4 candidate(s), confirmed 3, "
        "resume miss 1, undetermined 0, skipped 0"
    ) in caplog.text
    assert "a resume miss means further processing" in caplog.text
    assert not model.requests

    monkeypatch.setattr("llm_conductor.core.api_client.time.sleep", lambda _seconds: None)
    model.fail_model_calls = _FirstHttpFailure()
    model.requests.clear()
    caplog.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert "candidate leaf" in caplog.text
    assert "reusing" not in caplog.text
    assert "STAGE USAGE SUMMARY" in caplog.text
    assert "Translation: resume 3, cache hits 0, dedup 0, API attempts 2" in caplog.text
    assert "Translation API: 1 requests" in caplog.text
    assert len(model.model_calls) == 2

    usage = workspace.read_json("result/four.json/usage.json")
    attempts = [row for row in usage["attempts"] if row["stage"] == OPERATION_TRANSLATION]
    assert len(attempts) == 2
    assert sum(row.get("prompt_tokens") or 0 for row in attempts) == 7
    assert sum(row.get("completion_tokens") or 0 for row in attempts) == 3
    assert usage["non_api"][OPERATION_TRANSLATION]["resume"] == 3
    assert usage["non_api"][OPERATION_TRANSLATION]["cache_hit"] == 0
    published = workspace.read_json(workspace.result("translated", "four.json", "four.json"))
    assert published == {
        "a": "RU(One)", "b": "RU(Two)", "c": "RU(Three)", "d": "RU(Four)",
    }


def test_preview_filters_do_not_narrow_the_audit_or_rewrite_progress(
        workspace, model, run_main, caplog, capsys, monkeypatch):
    _prepare_four(workspace, run_main)
    _append_d_context(workspace)
    _forbid_cache_io(monkeypatch)
    before = _files(workspace.root)
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
        "--preview-prompts", "--preview-limit", "1", "--preview-path", '["a"]',
        "--preview-output", "preview.jsonl",
    ) == EXIT_SUCCESS

    assert (
        "four.json translated: loaded 4 candidate(s), confirmed 3, "
        "resume miss 1, undetermined 0, skipped 0"
    ) in caplog.text
    printed = capsys.readouterr().out
    assert printed.count("--- translation:") == 1
    assert '["a"]' in printed
    after = _files(workspace.root)
    assert set(after) - set(before) == {"preview.jsonl"}
    assert all(after[path] == payload for path, payload in before.items())
    assert not (workspace.root / "result" / "four.json" / "resume.retired").exists()
    assert list((workspace.root / "result" / "four.json").glob("progress.sqlite.corrupt-*")) == []
    assert not model.requests


def test_audit_does_not_open_progress_for_writing(workspace, model, run_main, monkeypatch):
    _prepare_four(workspace, run_main)
    opened = []
    real = FileOperations.open_sqlite

    def spy(path, *, readonly=False):
        if str(path).endswith(PROGRESS_DB_FILENAME):
            opened.append(readonly)
            if not readonly:
                raise AssertionError("progress database opened for writing")
        return real(path, readonly=readonly)

    monkeypatch.setattr(FileOperations, "open_sqlite", staticmethod(spy))
    model.requests.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert opened
    assert all(opened)


def test_audit_does_not_take_the_result_lock(workspace, model, run_main):
    _prepare_four(workspace, run_main)
    model.requests.clear()
    lock = workspace.root / "result" / "four.json" / CACHE_LOCK_FILENAME
    with FileLock(str(lock), create=True):
        assert run_main(
            "run", "--target", "four.json", "--stage", "translate",
            "--dry-run", "--continue", "--no-cache",
        ) == EXIT_SUCCESS
    assert not model.requests


@pytest.mark.parametrize("ruin", ["corrupt", "unsupported"])
def test_unreadable_progress_exits_without_a_corrupt_copy(
        workspace, model, run_main, ruin):
    _prepare_four(workspace, run_main)
    database = _database(workspace, "four.json")
    if ruin == "corrupt":
        database.write_bytes(b"not a database")
    else:
        connection = sqlite3.connect(database)
        try:
            connection.execute("PRAGMA user_version = 99")
            connection.commit()
        finally:
            connection.close()
    ruined = database.read_bytes()
    model.requests.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    assert database.read_bytes() == ruined
    assert list(database.parent.glob("progress.sqlite.corrupt-*")) == []
    assert not model.requests


def test_incompatible_prompt_names_the_component_for_every_file(
        workspace, model, run_main, caplog):
    workspace.write_json("one.json", {"a": "Hello"})
    workspace.write_json("two.json", {"b": "World"})
    workspace.write_text("batch.toml", (
        '[[targets]]\noriginal = "one.json"\n\n'
        '[[targets]]\noriginal = "two.json"\n'
    ))
    assert run_main("run", "--target", "batch.toml", "--no-cache") == EXIT_SUCCESS
    workspace.write_configs(translation__prompts__style=TRANSLATE_PROMPT + " (revised)")
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "batch.toml", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    text = caplog.text
    assert text.count("none confirmed") == 2
    assert text.count("not audited") == 2
    assert "changed: prompt (prompt_template)" in text
    assert "one.json" in text and "two.json" in text
    assert "confirmed 1" not in text
    assert "precise cause is unavailable" not in text
    assert not model.requests


def test_legacy_index_without_components_does_not_guess_the_cause(
        workspace, model, run_main, caplog):
    workspace.write_json("four.json", {"a": "Hello"})
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate", "--no-cache",
    ) == EXIT_SUCCESS
    database = _database(workspace, "four.json")
    connection = sqlite3.connect(database)
    try:
        fingerprint = connection.execute("SELECT run_fingerprint FROM file_stage").fetchone()[0]
        key, value = connection.execute("SELECT cache_key, value FROM leaf").fetchone()
    finally:
        connection.close()
    index = workspace.root / "result" / "four.json" / "resume" / "translated" / "four.json"
    workspace.write_json("result/four.json/resume/translated/four.json", {
        "schema_version": RESUME_SCHEMA_VERSION,
        "stage": STAGE_TRANSLATED,
        "operation": OPERATION_TRANSLATION,
        "run_fingerprint": fingerprint,
        "relative_path": "four.json",
        "leaves": {'["a"]': {"cache_key": key, "value": value}},
    })
    index_bytes = index.read_bytes()
    database.unlink()
    workspace.write_configs(translation__prompts__style=TRANSLATE_PROMPT + " (revised)")
    _watch(caplog)
    caplog.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    assert "precise cause is unavailable" in caplog.text
    assert "none confirmed" in caplog.text
    assert "changed:" not in caplog.text
    assert index.read_bytes() == index_bytes
    assert not database.exists()
    assert not (database.parent / "resume.retired").exists()


def test_unreadable_pilot_index_is_an_audit_error(workspace, model, run_main, caplog):
    result = workspace.root / "result" / "four.json"
    index = result / "resume" / "translated" / "four.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text("{}", encoding="utf-8")
    workspace.write_json("four.json", {"a": "Hello"})
    _watch(caplog)

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    assert not (result / PROGRESS_DB_FILENAME).exists()
    assert not (result / "resume.retired").exists()
    assert not model.requests


def test_sqlite_audit_does_not_import_a_pilot_index(workspace, model, run_main, caplog):
    _prepare_four(workspace, run_main)
    database = _database(workspace, "four.json")
    before = database.read_bytes()
    index = workspace.root / "result" / "four.json" / "resume" / "translated" / "four.json"
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_text(
        '{"schema_version": 1, "stage": "translated", "operation": "translation", '
        '"run_fingerprint": "nope", "relative_path": "four.json", "leaves": {}}',
        encoding="utf-8",
    )
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert "an unimported pilot index under resume/ is not included" in caplog.text
    assert "confirmed 4" in caplog.text
    assert "none confirmed" not in caplog.text
    assert database.read_bytes() == before
    assert not (database.parent / "resume.retired").exists()
    assert not model.requests


def test_mixed_manifest_reports_a_fresh_file_beside_a_match(workspace, model, run_main, caplog):
    workspace.write_json("one.json", {"a": "Alpha"})
    workspace.write_json("two.json", {"a": "Beta"})
    workspace.write_text("batch.toml", (
        'stage = "translate"\n\n'
        '[[targets]]\noriginal = "one.json"\n\n'
        '[[targets]]\noriginal = "two.json"\n'
    ))
    assert run_main("run", "--target", "batch.toml", "--no-cache") == EXIT_SUCCESS
    connection = sqlite3.connect(_database(workspace, "batch.toml"))
    try:
        stored = {
            row[0] for row in connection.execute("SELECT DISTINCT relative_path FROM file_stage")
        }
        assert stored == {"one.json", "two.json"}
        connection.execute("DELETE FROM leaf WHERE relative_path = ?", ("two.json",))
        connection.execute("DELETE FROM file_stage WHERE relative_path = ?", ("two.json",))
        connection.commit()
    finally:
        connection.close()
    _watch(caplog)
    caplog.clear()

    assert run_main(
        "run", "--target", "batch.toml", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    text = caplog.text
    assert "one.json translated: loaded 1 candidate(s), confirmed 1, resume miss 0" in text
    assert "two.json translated: no accepted progress; this stage would start fresh" in text


def test_stage_all_leaves_unknown_translation_undetermined(workspace, model, run_main, caplog):
    workspace.write_configs(dedup__enabled=False)
    workspace.write_json("letters.json", FOUR)
    assert run_main("run", "--target", "letters.json", "--no-cache") == EXIT_SUCCESS
    _append_d_context(workspace)
    _watch(caplog)
    caplog.clear()

    assert run_main(
        "run", "--target", "letters.json", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    text = caplog.text
    assert (
        "letters.json translated: loaded 4 candidate(s), confirmed 3, "
        "resume miss 1, undetermined 0, skipped 0"
    ) in text
    assert (
        "letters.json redacted: loaded 4 candidate(s), confirmed 3, "
        "resume miss 0, undetermined 1, skipped 0"
    ) in text


def test_content_skip_keeps_the_original_for_verification(workspace, model, run_main, caplog):
    workspace.write_json("codes.json", {"word": "Hello", "code": "123"})
    assert run_main("run", "--target", "codes.json", "--no-cache") == EXIT_SUCCESS
    _watch(caplog)
    caplog.clear()

    assert run_main(
        "run", "--target", "codes.json", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    text = caplog.text
    assert (
        "codes.json translated: loaded 1 candidate(s), confirmed 1, "
        "resume miss 0, undetermined 0, skipped 1"
    ) in text
    assert (
        "codes.json redacted: loaded 1 candidate(s), confirmed 1, "
        "resume miss 0, undetermined 0, skipped 1"
    ) in text


def test_verify_only_audit_uses_accepted_text_not_the_stage_file(
        workspace, model, run_main, caplog):
    workspace.write_json("one.json", {"a": "Hello"})
    assert run_main("run", "--target", "one.json", "--no-cache") == EXIT_SUCCESS
    translated_path = workspace.result("translated", "one.json", "one.json")
    translated = workspace.read_json(translated_path)
    translated["a"] = "hand edited"
    workspace.write_json(translated_path, translated)
    _watch(caplog)
    caplog.clear()

    assert run_main(
        "run", "--target", "one.json", "--stage", "verify",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert (
        "one.json redacted: loaded 1 candidate(s), confirmed 1, "
        "resume miss 0, undetermined 0, skipped 0"
    ) in caplog.text
    assert workspace.read_json(translated_path)["a"] == "hand edited"


def test_imported_correction_matches_and_invalidated_verification_is_a_miss(
        workspace, model, run_main, caplog):
    workspace.write_json("pair.json", PAIR)
    assert run_main("run", "--target", "pair.json", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    translated = [record for record in package["records"] if record["stage"] == STAGE_TRANSLATED]
    assert translated
    translated[0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "pair.json", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    text = caplog.text
    assert (
        "pair.json translated: loaded 2 candidate(s), confirmed 2, "
        "resume miss 0, undetermined 0, skipped 0"
    ) in text
    assert (
        "pair.json redacted: loaded 0 candidate(s), confirmed 0, "
        "resume miss 2, undetermined 0, skipped 0"
    ) in text
    assert not model.requests

    caplog.clear()
    assert run_main("run", "--target", "pair.json", "--continue") == EXIT_SUCCESS
    assert "candidate leaf" in caplog.text
    assert "reusing" not in caplog.text
    assert "Translation: resume 2, cache hits 0" in caplog.text
    usage = workspace.read_json("result/pair.json/usage.json")
    assert usage["non_api"][OPERATION_TRANSLATION]["resume"] == 2
    assert usage["non_api"][OPERATION_TRANSLATION]["cache_hit"] == 0
    published = workspace.read_json(workspace.result("final", "pair.json", "pair.json"))
    assert published == {"a": "OK(FIXED)", "b": "OK(FIXED)"}


def test_verify_draft_is_not_replaced_by_accepted_translation(
        workspace, model, run_main, caplog):
    workspace.write_json("one.json", {"a": "Hello"})
    workspace.write_text("job.toml", '[[targets]]\noriginal = "one.json"\n')
    assert run_main("run", "--target", "job.toml", "--no-cache") == EXIT_SUCCESS
    draft = workspace.root / "draft.json"
    workspace.write_json("draft.json", {"a": "DIFFERENT"})
    draft_bytes = draft.read_bytes()
    workspace.write_text(
        "job.toml",
        '[[targets]]\noriginal = "one.json"\ndraft = "draft.json"\n',
    )
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "job.toml", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert (
        "one.json redacted: loaded 1 candidate(s), confirmed 0, "
        "resume miss 1, undetermined 0, skipped 0"
    ) in caplog.text
    assert draft.read_bytes() == draft_bytes
    assert not model.requests


def test_stored_path_outside_the_tree_is_not_a_resume_miss(
        workspace, model, run_main, caplog):
    _prepare_four(workspace, run_main)
    connection = sqlite3.connect(_database(workspace, "four.json"))
    try:
        row = connection.execute(
            "SELECT relative_path, stage, cache_key, value, revision, origin FROM leaf LIMIT 1"
        ).fetchone()
        connection.execute(
            "INSERT INTO leaf ("
            "relative_path, stage, leaf_path, cache_key, value, revision, origin"
            ") VALUES (?, ?, ?, ?, ?, ?, ?)",
            (row[0], row[1], '["missing"]', row[2], row[3], row[4], row[5]),
        )
        connection.commit()
    finally:
        connection.close()
    _watch(caplog)
    caplog.clear()
    model.requests.clear()

    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert (
        "four.json translated: loaded 5 candidate(s), confirmed 4, "
        "resume miss 0, undetermined 0, skipped 0"
    ) in caplog.text
    assert not model.requests


def _import_one_then_process_another(workspace, run_main):
    for name in ("one.json", "two.json"):
        workspace.write_json(name, {"a": "Hello"})
    workspace.write_text("job.toml", '[[targets]]\noriginal = "one.json"\n')
    assert run_main("run", "--target", "job.toml", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED:
            record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_SUCCESS
    workspace.write_text("job.toml", '[[targets]]\noriginal = "two.json"\n')
    assert run_main("run", "--target", "job.toml", "--no-cache") == EXIT_SUCCESS


@pytest.mark.parametrize("local_state", ["match", "wrong_key", "missing_leaf", "missing_header"])
def test_audit_resolves_imports_outside_the_manifest(
        workspace, model, run_main, caplog, monkeypatch, local_state):
    _import_one_then_process_another(workspace, run_main)
    database = _database(workspace, "job.toml")
    connection = sqlite3.connect(database)
    try:
        where = "WHERE relative_path = 'two.json' AND stage = 'translated'"
        if local_state == "wrong_key":
            connection.execute("UPDATE leaf SET cache_key = 'different' " + where)
        elif local_state in {"missing_leaf", "missing_header"}:
            connection.execute("DELETE FROM leaf " + where)
            if local_state == "missing_header":
                connection.execute("DELETE FROM file_stage " + where)
        connection.commit()
    finally:
        connection.close()
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    with monkeypatch.context() as guard:
        _forbid_cache_io(guard)
        assert run_main(
            "run", "--target", "job.toml", "--dry-run", "--continue", "--no-cache",
        ) == EXIT_SUCCESS
    loaded = 0 if local_state in {"missing_leaf", "missing_header"} else 1
    assert f"two.json translated: loaded {loaded} candidate(s), confirmed 1, resume miss 0" in caplog.text
    assert "two.json redacted: loaded 1 candidate(s), confirmed 0, resume miss 1" in caplog.text
    assert "one.json translated:" not in caplog.text
    assert _files(workspace.root) == before
    assert not model.requests
    caplog.clear()
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_SUCCESS
    assert "Translation: resume 1, cache hits 0, dedup 0, API attempts 0" in caplog.text
    assert "Verification: resume 0, cache hits 0, dedup 0, API attempts 1" in caplog.text
    assert len(model.model_calls) == 1
    assert workspace.read_json("result/job.toml/final/two.json") == {"a": "OK(FIXED)"}


def test_audit_of_combined_manifest_uses_the_effective_translation(
        workspace, model, run_main, caplog):
    _import_one_then_process_another(workspace, run_main)
    workspace.write_text("job.toml", (
        '[[targets]]\noriginal = "one.json"\n\n[[targets]]\noriginal = "two.json"\n'
    ))
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    assert run_main("run", "--target", "job.toml", "--dry-run", "--continue", "--no-cache") == EXIT_SUCCESS
    assert "one.json redacted: loaded 1 candidate(s), confirmed 1, resume miss 0" in caplog.text
    assert "two.json redacted: loaded 1 candidate(s), confirmed 0, resume miss 1" in caplog.text
    assert not model.requests
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_SUCCESS
    assert len(model.model_calls) == 1


@pytest.mark.parametrize("mismatch", ["path", "stage"])
def test_audit_and_migration_reject_misplaced_pilot_indexes(
        workspace, model, run_main, caplog, monkeypatch, mismatch):
    _prepare_four(workspace, run_main)
    database = _database(workspace, "four.json")
    connection = sqlite3.connect(database)
    try:
        fingerprint = connection.execute("SELECT run_fingerprint FROM file_stage").fetchone()[0]
        key, value = connection.execute("SELECT cache_key, value FROM leaf LIMIT 1").fetchone()
    finally:
        connection.close()
    path = "four.json" if mismatch == "stage" else "wrong.json"
    stage = "redacted" if mismatch == "stage" else STAGE_TRANSLATED
    workspace.write_json(f"result/four.json/resume/translated/{path}", {
        "schema_version": RESUME_SCHEMA_VERSION, "stage": stage,
        "operation": OPERATION_TRANSLATION, "relative_path": "four.json",
        "run_fingerprint": fingerprint,
        "leaves": {'["a"]': {"cache_key": key, "value": value}},
    })
    database.unlink()
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    with monkeypatch.context() as guard:
        _forbid_cache_io(guard)
        assert run_main(
            "run", "--target", "four.json", "--stage", "translate",
            "--dry-run", "--continue", "--no-cache",
        ) == EXIT_USAGE_ERROR
    assert "the file location is" in caplog.text
    assert "confirmed 1" not in caplog.text
    assert _files(workspace.root) == before
    assert not model.requests
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR


@pytest.mark.parametrize("table,column", [("file_stage", "components_json"), ("leaf", "cache_key")])
def test_incomplete_sqlite_schema_is_usage_error_without_writes(
        workspace, model, run_main, caplog, monkeypatch, table, column):
    _prepare_four(workspace, run_main)
    database = _database(workspace, "four.json")
    connection = sqlite3.connect(database)
    try:
        connection.execute(f"ALTER TABLE {table} RENAME COLUMN {column} TO unavailable")
        connection.commit()
    finally:
        connection.close()
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    _forbid_cache_io(monkeypatch)
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    assert str(database) in caplog.text
    assert "Unexpected failure" not in caplog.text
    assert _files(workspace.root) == before
    assert not model.requests


@pytest.mark.parametrize("method", ["read_work", "fetch"])
def test_late_snapshot_failure_is_usage_error_and_closes_the_reader(
        workspace, model, run_main, caplog, monkeypatch, method):
    _prepare_four(workspace, run_main)
    readers = []

    def fail(self, *_args):
        readers.append(self)
        raise ProgressError("Cannot read accepted snapshot: injected read failure")

    monkeypatch.setattr(ResumeAuditSource, method, fail)
    _forbid_cache_io(monkeypatch)
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "translate",
        "--dry-run", "--continue", "--no-cache",
    ) == EXIT_USAGE_ERROR
    assert "injected read failure" in caplog.text
    assert "Unexpected failure" not in caplog.text
    assert readers and all(reader._connection is None for reader in readers)
    assert _files(workspace.root) == before
    assert not model.requests


def test_conflicting_imports_fail_both_audit_and_continue(
        workspace, model, run_main, caplog, monkeypatch):
    _import_one_then_process_another(workspace, run_main)
    connection = sqlite3.connect(_database(workspace, "job.toml"))
    try:
        connection.execute(
            "UPDATE leaf SET origin = 'import', value = 'conflict' "
            "WHERE relative_path = 'two.json' AND stage = 'translated'"
        )
        connection.commit()
    finally:
        connection.close()
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    with monkeypatch.context() as guard:
        _forbid_cache_io(guard)
        assert run_main(
            "run", "--target", "job.toml", "--dry-run", "--continue", "--no-cache",
        ) == EXIT_USAGE_ERROR
    assert "two imported answers" in caplog.text
    assert "confirmed 1" not in caplog.text
    assert _files(workspace.root) == before
    assert not model.requests
    caplog.clear()
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_USAGE_ERROR
    assert "two imported answers" in caplog.text
    assert not model.model_calls


def test_empty_canonical_answer_is_known_and_skips_verification(
        workspace, model, run_main, caplog):
    _import_one_then_process_another(workspace, run_main)
    connection = sqlite3.connect(_database(workspace, "job.toml"))
    try:
        connection.execute("UPDATE leaf SET value = '' WHERE stage = 'translated' AND origin = 'import'")
        connection.commit()
    finally:
        connection.close()
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    assert run_main("run", "--target", "job.toml", "--dry-run", "--continue", "--no-cache") == EXIT_SUCCESS
    assert "two.json translated: loaded 1 candidate(s), confirmed 1, resume miss 0" in caplog.text
    assert "two.json redacted: loaded 1 candidate(s), confirmed 0, resume miss 0, undetermined 0, skipped 1" in caplog.text
    assert not model.requests
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_SUCCESS
    assert not model.model_calls
    assert workspace.read_json("result/job.toml/final/two.json") == {"a": ""}


def test_verify_only_audit_and_run_prefer_committed_progress_over_stale_sidecar(
        workspace, model, run_main, caplog):
    workspace.write_json("four.json", FOUR)
    assert run_main("run", "--target", "four.json", "--no-cache") == EXIT_SUCCESS
    sidecar_path = "result/four.json/leaves/four.json"
    sidecar = workspace.read_json(sidecar_path)
    leaves = sidecar["leaves"]
    leaves['["a"]'][OPERATION_TRANSLATION]["degraded"] = True
    del leaves['["b"]'][OPERATION_TRANSLATION]
    leaves['["c"]'][OPERATION_TRANSLATION]["source_hash"] = hash_text("changed source")
    workspace.write_json(sidecar_path, sidecar)
    before = _files(workspace.root)
    model.requests.clear()
    _watch(caplog)
    caplog.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "verify", "--dry-run", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert "four.json redacted: loaded 4 candidate(s), confirmed 4, resume miss 0, undetermined 0, skipped 0" in caplog.text
    assert _files(workspace.root) == before
    assert not model.requests
    caplog.clear()
    assert run_main(
        "run", "--target", "four.json", "--stage", "verify", "--continue", "--no-cache",
    ) == EXIT_SUCCESS
    assert "Verification: resume 4, cache hits 0, dedup 0, API attempts 0" in caplog.text
    assert not model.model_calls
    assert workspace.read_json("result/four.json/final/four.json")["c"] == "OK(RU(Three))"
