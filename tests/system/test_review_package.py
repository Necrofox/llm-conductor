# -*- coding: utf-8 -*-
"""Export, import, and continue of a review package. No live inference."""
import json
import sqlite3

import pytest

from llm_conductor.cli.runner import TargetRunner
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    OPERATION_TRANSLATION,
    OPERATION_VERIFICATION,
    PROGRESS_DB_FILENAME,
    PROGRESS_ORIGIN_IMPORT,
    PROGRESS_ORIGIN_LEGACY,
    RESUME_SCHEMA_VERSION,
    REVIEW_KIND,
    STAGE_REDACTED,
    STAGE_TRANSLATED,
)
from llm_conductor.core.locking import FileLock
from llm_conductor.core.progress import ProgressStore

PAIR = {"a": "Hello", "b": "Hello"}


def _db(workspace, target="pair.json"):
    return workspace.root / "result" / target / PROGRESS_DB_FILENAME


def _rows(workspace, target="pair.json"):
    connection = sqlite3.connect(_db(workspace, target))
    try:
        return connection.execute(
            "SELECT relative_path, stage, leaf_path, cache_key, value, revision, origin "
            "FROM leaf ORDER BY relative_path, stage, leaf_path"
        ).fetchall()
    finally:
        connection.close()


def _prepare_pair(workspace, model, run_main):
    workspace.write_json("pair.json", PAIR)
    assert run_main("run", "--target", "pair.json", "--no-cache") == EXIT_SUCCESS
    model.requests.clear()


def test_help_lists_export_and_import(run_main, capsys):
    assert run_main("--help") == EXIT_SUCCESS
    help_text = capsys.readouterr().out
    assert "export" in help_text
    assert "import" in help_text


def test_editing_a_stage_view_does_not_change_accepted_progress(workspace, model, run_main):
    _prepare_pair(workspace, model, run_main)
    before = _rows(workspace)
    translated = workspace.read_json(workspace.result("translated", "pair.json", "pair.json"))
    translated["a"] = "hand edited"
    workspace.write_json(workspace.result("translated", "pair.json", "pair.json"), translated)

    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    assert package["kind"] == REVIEW_KIND
    assert isinstance(package["records"], list)
    assert _rows(workspace) == before

    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED and record["leaf_path"] == ["a"]:
            record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    values = {
        (row[0], row[2]): row[4]
        for row in _rows(workspace)
        if row[1] == STAGE_TRANSLATED
    }
    assert values[("pair.json", '["a"]')] == "FIXED"
    assert values[("pair.json", '["b"]')] == "FIXED"


def test_import_then_continue_reuses_the_correction_and_warms_the_cache(
        workspace, model, run_main):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    translated = [record for record in package["records"] if record["stage"] == STAGE_TRANSLATED]
    assert len({record["cache_key"] for record in translated}) == 1
    translated[0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    cache_before = sorted(path.name for path in (workspace.root / "cache").glob("*"))
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    assert sorted(path.name for path in (workspace.root / "cache").glob("*")) == cache_before
    assert not workspace.exists("cache/translation_cache.json")
    assert all(
        row[4] == "FIXED" and row[6] == PROGRESS_ORIGIN_IMPORT
        for row in _rows(workspace)
        if row[1] == STAGE_TRANSLATED
    )
    assert all(row[1] != "redacted" for row in _rows(workspace))

    model.requests.clear()
    assert run_main("run", "--target", "pair.json", "--continue") == EXIT_SUCCESS
    cache = workspace.read_json("cache/translation_cache.json")
    assert cache
    assert all(entry.get("value_hash") for entry in cache.values())
    usage = workspace.read_json("result/pair.json/usage.json")
    translation = [
        bucket for bucket in usage["by_provider_model_stage"]
        if bucket["stage"] == OPERATION_TRANSLATION
    ]
    assert translation == []
    assert usage["non_api"][OPERATION_TRANSLATION]["resume"] == 2
    published = workspace.read_json(workspace.result("final", "pair.json", "pair.json"))
    assert published == {"a": "OK(FIXED)", "b": "OK(FIXED)"}
    assert "RU(Hello)" not in json.dumps(published)

    model.requests.clear()
    assert run_main("run", "--target", "pair.json") == EXIT_SUCCESS
    assert model.model_calls == []
    usage = workspace.read_json("result/pair.json/usage.json")
    leaf_attempts = [
        attempt for attempt in usage["attempts"]
        if attempt["stage"] in (OPERATION_TRANSLATION, OPERATION_VERIFICATION)
    ]
    assert leaf_attempts == []


@pytest.mark.parametrize("disabled_by", ["cli", "config"])
def test_continue_without_a_cache_does_not_write_one(workspace, model, run_main, disabled_by):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED and record["leaf_path"] == ["a"]:
            record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    if disabled_by == "config":
        workspace.write_configs(cache__enabled=False)
        flags = ()
    else:
        flags = ("--no-cache",)
    assert run_main("run", "--target", "pair.json", "--continue", *flags) == EXIT_SUCCESS
    assert not workspace.exists("cache/translation_cache.json")
    assert not workspace.exists("cache/verification_cache.json")


def test_conflicting_package_leaves_the_database_unchanged(workspace, model, run_main):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    changed = 0
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED:
            changed += 1
            record["answer"] = f"ANSWER-{changed}"
    workspace.write_json("review.json", package)
    before = _db(workspace).read_bytes()
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _db(workspace).read_bytes() == before


def test_protected_fragment_edit_is_rejected_without_writing(workspace, model, run_main):
    assert run_main("run", "--target", "sample.json", "--stage", "translate", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "sample.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["leaf_path"] == ["ui", "gold_counter"] and record["stage"] == STAGE_TRANSLATED:
            record["answer"] = "RU(You have gold coins.)"
    workspace.write_json("review.json", package)
    before = _db(workspace, "sample.json").read_bytes()
    assert run_main("import", "--target", "sample.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _db(workspace, "sample.json").read_bytes() == before


def test_import_rejects_a_cache_key_that_is_not_the_request_key(workspace, model, run_main):
    workspace.write_json("pair.json", {"a": "Hello"})
    assert run_main(
        "run", "--target", "pair.json", "--stage", "translate", "--no-cache",
    ) == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    package["records"][0]["cache_key"] = "tampered"
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    connection = sqlite3.connect(_db(workspace))
    connection.execute("UPDATE leaf SET cache_key = 'tampered'")
    connection.commit()
    connection.close()
    before = _rows(workspace)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _rows(workspace) == before


def test_repeat_import_of_an_applied_package_does_not_rewrite_rows(workspace, model, run_main):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED and record["leaf_path"] == ["a"]:
            record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    applied = _rows(workspace)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _rows(workspace) == applied


def test_review_and_run_exclude_one_manifest_work(workspace, model, run_main):
    workspace.write_json("a.json", {"t": "Hello"})
    workspace.write_text("job.toml", '[[targets]]\noriginal = "a.json"\n')
    lock_path = workspace.root / "result" / "job.toml" / CACHE_LOCK_FILENAME
    with FileLock(str(lock_path), create=True):
        exported = run_main("export", "--target", "job.toml", "--package", "review.json")
        imported = run_main("import", "--target", "job.toml", "--package", "review.json")
        ran = run_main("run", "--target", "job.toml")
    assert exported == imported == ran == EXIT_TARGET_LOCKED
    assert model.requests == []
    assert not workspace.exists("review.json")


def test_another_result_root_runs_while_a_work_lock_is_held(workspace, model, run_main):
    lock_path = workspace.root / "result" / "held.json" / CACHE_LOCK_FILENAME
    with FileLock(str(lock_path), create=True):
        assert run_main("run", "--target", "sample.json", "--stage", "translate") == EXIT_SUCCESS


def test_export_without_progress_does_not_create_result_root(workspace, run_main):
    assert run_main(
        "export", "--target", "sample.json", "--package", "review.json",
    ) == EXIT_USAGE_ERROR
    assert not workspace.exists("result/sample.json")


def test_import_redacted_answer_then_continue(workspace, model, run_main):
    workspace.write_json("pair.json", {"a": "Hello"})
    assert run_main("run", "--target", "pair.json", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    redacted = [record for record in package["records"] if record["stage"] == STAGE_REDACTED]
    assert len(redacted) == 1
    redacted[0]["answer"] = "PROOFREAD"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    imported = [
        row for row in _rows(workspace)
        if row[1] == STAGE_REDACTED
    ]
    assert imported[0][4] == "PROOFREAD"
    assert imported[0][6] == PROGRESS_ORIGIN_IMPORT
    model.requests.clear()
    assert run_main("run", "--target", "pair.json", "--continue") == EXIT_SUCCESS
    published = workspace.read_json(workspace.result("final", "pair.json", "pair.json"))
    assert published == {"a": "PROOFREAD"}
    assert model.model_calls == []


def test_verify_continue_overlays_imported_translations(workspace, model, run_main):
    workspace.write_json("pair.json", {"a": "Hello"})
    assert run_main(
        "run", "--target", "pair.json", "--stage", "translate", "--no-cache",
    ) == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    translated = workspace.read_json(workspace.result("translated", "pair.json", "pair.json"))
    assert translated == {"a": "RU(Hello)"}
    model.requests.clear()
    assert run_main(
        "run", "--target", "pair.json", "--stage", "verify", "--continue",
    ) == EXIT_SUCCESS
    published = workspace.read_json(workspace.result("final", "pair.json", "pair.json"))
    assert published == {"a": "OK(FIXED)"}


def test_interrupted_import_exits_130_and_leaves_sqlite(
        workspace, model, run_main, monkeypatch):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED:
            record["answer"] = "FIXED"
            break
    workspace.write_json("review.json", package)
    before = _db(workspace).read_bytes()

    def boom(self, plan):
        raise KeyboardInterrupt

    monkeypatch.setattr(ProgressStore, "apply_review", boom)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_INTERRUPTED
    assert _db(workspace).read_bytes() == before


@pytest.mark.parametrize("failure", ["exception", "false"])
def test_continue_cache_write_failure_keeps_imported_progress(
        workspace, model, run_main, monkeypatch, caplog, failure):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    for record in package["records"]:
        if record["stage"] == STAGE_TRANSLATED and record["leaf_path"] == ["a"]:
            record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    original = TargetRunner._warm_accepted_cache

    def wrap(self, population, leaves):
        real_save = self._config.cache_manager.save

        def boom(_cache_type):
            if failure == "exception":
                raise OSError("disk full")
            return False

        self._config.cache_manager.save = boom
        try:
            original(self, population, leaves)
        finally:
            self._config.cache_manager.save = real_save

    monkeypatch.setattr(TargetRunner, "_warm_accepted_cache", wrap)
    assert run_main("run", "--target", "pair.json", "--continue") == EXIT_SUCCESS
    assert all(
        row[4] == "FIXED"
        for row in _rows(workspace)
        if row[1] == STAGE_TRANSLATED
    )
    assert "Failed to populate the cache from accepted progress" in caplog.text


def test_import_rejects_changed_draft_without_writes(workspace, run_main, model):
    workspace.write_json("source.json", {"a": "Hello"})
    workspace.write_json("draft.json", {"a": "Translation"})
    workspace.write_text("job.toml", '[[targets]]\noriginal = "source.json"\ndraft = "draft.json"\n')
    assert run_main("run", "--target", "job.toml", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    before = _rows(workspace, "job.toml")
    workspace.write_json("draft.json", {"a": "Changed"})
    assert run_main("import", "--target", "job.toml", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _rows(workspace, "job.toml") == before
    assert not workspace.exists("cache/verification_cache.json")


def test_review_protects_the_manifest_cache2target_directory(workspace, run_main, model):
    workspace.write_configs(cache__dir="./global-cache")
    workspace.write_json("project/strings.json", {"t": "Hello"})
    workspace.write_text("project/job.toml", 'cache2target = true\nstage = "translate"\n'
                         '[[targets]]\noriginal = "strings.json"\n')
    assert run_main("run", "--target", "project/job.toml", "--no-cache") == EXIT_SUCCESS
    workspace.write_json("project/cache/review.json", {"keep": True})
    assert run_main("export", "--target", "project/job.toml", "--package",
                    "project/cache/review.json") == EXIT_USAGE_ERROR
    assert workspace.read_json("project/cache/review.json") == {"keep": True}


@pytest.mark.parametrize("external", ["draft", "translated"])
def test_verify_only_review_roundtrip(workspace, run_main, model, external):
    workspace.write_json("source.json", {"a": "Hello"})
    if external == "draft":
        workspace.write_json("draft.json", {"a": "Translation"})
        workspace.write_text("job.toml", '[[targets]]\noriginal = "source.json"\ndraft = "draft.json"\n')
        target, stage_flags = "job.toml", ()
    else:
        workspace.write_json("result/source.json/translated/source.json", {"a": "Translation"})
        target, stage_flags = "source.json", ("--stage", "verify")
    assert run_main("run", "--target", target, *stage_flags, "--no-cache") == EXIT_SUCCESS
    model.requests.clear()
    assert run_main("export", "--target", target, "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    assert package["records"][0]["source"] == "Translation"
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", target, "--package", "review.json") == EXIT_SUCCESS
    assert model.requests == []
    assert run_main("run", "--target", target, *stage_flags, "--continue") == EXIT_SUCCESS
    assert model.model_calls == []
    assert workspace.read_json(f"result/{target}/final/source.json") == {"a": "FIXED"}
    cache = workspace.read_json("cache/verification_cache.json")
    assert all(entry.get("value_hash") and entry.get("fingerprints") for entry in cache.values())


@pytest.mark.parametrize("field", ["source", "reference"])
def test_import_rejects_changed_immutable_text(workspace, run_main, model, field):
    _prepare_pair(workspace, model, run_main)
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    record = next(r for r in package["records"] if r["stage"] == STAGE_REDACTED)
    record[field] = "Unrelated text"
    record["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    before = _rows(workspace)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _rows(workspace) == before


def test_import_accepts_reordered_placeholders(workspace, run_main, model):
    workspace.write_json("pair.json", {"a": "First {0} then {1}"})
    assert run_main("run", "--target", "pair.json", "--stage", "translate", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    package["records"][0]["answer"] = "First {1} then {0}"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    assert run_main("run", "--target", "pair.json", "--stage", "translate", "--continue") == EXIT_SUCCESS
    assert workspace.read_json("result/pair.json/final/pair.json") == {"a": "First {1} then {0}"}


def test_continue_backfills_migrated_leaf_metadata_for_review(workspace, run_main, model):
    workspace.write_json("pair.json", {"a": "Hello"})
    flags = ("run", "--target", "pair.json", "--stage", "translate", "--no-cache")
    assert run_main(*flags) == EXIT_SUCCESS
    connection = sqlite3.connect(_db(workspace))
    try:
        fingerprint = connection.execute("SELECT run_fingerprint FROM file_stage").fetchone()[0]
        key, value = connection.execute("SELECT cache_key, value FROM leaf").fetchone()
    finally:
        connection.close()
    _db(workspace).unlink()
    workspace.write_json("result/pair.json/resume/translated/pair.json", {
        "schema_version": RESUME_SCHEMA_VERSION, "stage": STAGE_TRANSLATED,
        "operation": OPERATION_TRANSLATION, "run_fingerprint": fingerprint,
        "relative_path": "pair.json", "leaves": {'["a"]': {"cache_key": key, "value": value}},
    })
    model.requests.clear()
    assert run_main(*flags, "--continue") == EXIT_SUCCESS
    assert model.model_calls == []
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    assert package["records"][0]["input_digest"]
    assert _rows(workspace)[0][5:] == (1, PROGRESS_ORIGIN_LEGACY)
    before = _db(workspace).read_bytes()
    assert run_main(*flags, "--continue") == EXIT_SUCCESS
    assert _db(workspace).read_bytes() == before
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS


def test_unchanged_record_after_fresh_replacement_is_ignored(workspace, run_main, model):
    workspace.write_json("a.json", {"a": "Hello"})
    workspace.write_json("b.json", {"a": "Bye"})
    workspace.write_text("job.toml", 'stage = "translate"\n[[targets]]\noriginal = "a.json"\n'
                         '[[targets]]\noriginal = "b.json"\n')
    flags = ("run", "--target", "job.toml", "--no-cache")
    assert run_main(*flags) == EXIT_SUCCESS
    assert run_main("export", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    next(r for r in package["records"] if r["relative_path"] == "a.json")["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    workspace.write_json("b.json", {"a": "New value"})
    assert run_main(*flags) == EXIT_SUCCESS
    # A recreated edited row needs a current export; unchanged old records
    # remain skippable even though their revisions and input have moved on.
    assert run_main("export", "--target", "job.toml", "--package", "current.json") == EXIT_SUCCESS
    current = workspace.read_json("current.json")
    edited = next(r for r in current["records"] if r["relative_path"] == "a.json")
    edited["answer"] = "FIXED"
    package["records"] = [edited, *[r for r in package["records"] if r["relative_path"] != "a.json"]]
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS


@pytest.mark.parametrize("target", [".strings.json", ".hidden/strings.json"])
def test_hidden_target_review_roundtrip(workspace, run_main, model, target):
    workspace.write_json(target, {"a": "Hello"})
    assert run_main("run", "--target", target, "--stage", "translate", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", target, "--package", "review.json") == EXIT_SUCCESS
    assert run_main("import", "--target", target, "--package", "review.json") == EXIT_SUCCESS


def test_canonical_import_survives_file_order_and_new_leaves(workspace, run_main, model):
    for name in ("a", "b", "c", "d"):
        workspace.write_json(f"{name}.json", {"t": "Hello"})
    header = 'stage = "translate"\n'
    entries = {name: f'[[targets]]\noriginal = "{name}.json"\n' for name in ("a", "b", "c", "d")}
    profile = (workspace.root / "llm.toml").read_text(encoding="utf-8")
    workspace.write_text("alternate.toml", profile.replace("Translate the text: ", "Alternate translation of the text: "))
    entries["c"] += 'llm_config = "alternate.toml"\n'
    workspace.write_text("job.toml", header + entries["a"] + entries["b"] + entries["c"])
    assert run_main("run", "--target", "job.toml", "--no-cache") == EXIT_SUCCESS
    connection = sqlite3.connect(_db(workspace, "job.toml"))
    try:
        connection.execute("UPDATE leaf SET value = 'OLDER' WHERE relative_path = 'b.json'")
        connection.commit()
    finally:
        connection.close()
    assert run_main("export", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    next(r for r in package["records"] if r["relative_path"] == "a.json")["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    assert run_main("import", "--target", "job.toml", "--package", "review.json") == EXIT_SUCCESS
    workspace.write_text("job.toml", header + entries["d"] + entries["c"] + entries["b"] + entries["a"])
    model.requests.clear()
    assert run_main("run", "--target", "job.toml", "--continue", "--no-cache") == EXIT_SUCCESS
    assert model.model_calls == []
    for name in ("a", "b", "d"):
        assert workspace.read_json(f"result/job.toml/final/{name}.json") == {"t": "FIXED"}
    assert workspace.read_json("result/job.toml/final/c.json") == {"t": "RU(Hello)"}
    imported = [row for row in _rows(workspace, "job.toml") if row[0] != "c.json"]
    assert all(row[6] == PROGRESS_ORIGIN_IMPORT for row in imported)


@pytest.mark.parametrize("drift", ["source", "profile", "glossary", "context"])
def test_import_rejects_current_request_drift(workspace, run_main, model, drift):
    workspace.write_json("pair.json", {"t": "Hello"})
    assert run_main("run", "--target", "pair.json", "--stage", "translate", "--no-cache") == EXIT_SUCCESS
    assert run_main("export", "--target", "pair.json", "--package", "review.json") == EXIT_SUCCESS
    package = workspace.read_json("review.json")
    package["records"][0]["answer"] = "FIXED"
    workspace.write_json("review.json", package)
    if drift == "source":
        workspace.write_json("pair.json", {"t": "Changed"})
    elif drift == "profile":
        workspace.write_configs(translation__api__model="other-model")
    elif drift == "glossary":
        workspace.write_json("glossary.json", {"Hello": "Greeting"})
    else:
        workspace.write_text("context.toml", '[[leaves]]\npath = \'["t"]\'\nslot = "role"\ntext = "Use a short label."\n')
    before = _rows(workspace)
    model.requests.clear()
    assert run_main("import", "--target", "pair.json", "--package", "review.json") == EXIT_USAGE_ERROR
    assert _rows(workspace) == before
    assert model.requests == []


def test_import_validation_preparation_is_reused_and_isolated(workspace, run_main, model, mocker):
    from llm_conductor.cli import review

    workspace.write_json('a.json', {f't{i}': f'Hello{i}' for i in range(4)})
    workspace.write_json('b.json', {f't{i}': f'Other{i}' for i in range(4)})
    workspace.write_text('llm-other.toml', (workspace.root / 'llm.toml').read_text(encoding='utf-8')
                         .replace('test-model', 'other-model'))
    workspace.write_text('context-a.toml', '')
    workspace.write_text('context-b.toml', '')
    workspace.write_text('job.toml',
                         '[[targets]]\noriginal="a.json"\ncontext="context-a.toml"\n'
                         '[[targets]]\noriginal="b.json"\nllm_config="llm-other.toml"\ncontext="context-b.toml"\n')
    assert run_main('run', '--target', 'job.toml', '--no-cache') == EXIT_SUCCESS
    digest = mocker.spy(review, 'source_fingerprint')
    fingerprint = mocker.spy(review, 'build_run_fingerprint')
    runtime = mocker.spy(review, '_runtime_for_edit')
    analyzer = mocker.spy(review, 'LinguisticContext')
    answer = mocker.spy(review, '_validate_answer')
    request = mocker.spy(review, 'assemble_leaf_request')
    for iteration in range(2):
        assert run_main('export', '--target', 'job.toml', '--package', 'review.json') == EXIT_SUCCESS
        package = workspace.read_json('review.json')
        for record in package['records']:
            path = record['leaf_path'][0]
            if (record['stage'] == STAGE_TRANSLATED) == (path in ('t0', 't1')):
                record['answer'] = f'FIXED{iteration}'
        workspace.write_json('review.json', package)
        assert run_main('import', '--target', 'job.toml', '--package', 'review.json') == EXIT_SUCCESS
        assert digest.call_count == (iteration + 1) * 2
        assert fingerprint.call_count == (iteration + 1) * 4
        assert runtime.call_count == (iteration + 1) * 4
        assert analyzer.call_count == (iteration + 1) * 2
        assert answer.call_count == (iteration + 1) * 8
        assert request.call_count == (iteration + 1) * 8
    assert len({(call.args[1].relative_path, call.args[2]) for call in runtime.call_args_list}) == 4
