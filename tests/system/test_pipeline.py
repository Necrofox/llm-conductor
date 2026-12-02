# -*- coding: utf-8 -*-
"""
System tests: main() of llm-conductor.py end to end, in-process, with the
fake model (EchoModel) behind responses. They cover the run command
contract and exit codes (doc/cli.md) without real inference.
"""
import json
import os
import signal
import threading
import time
from pathlib import Path

import pytest
import responses

from llm_conductor.cli.runner import FilePipeline, TargetRunner
from llm_conductor.constants import (
    CACHE_LOCK_FILENAME,
    EXIT_API_UNAVAILABLE,
    EXIT_CONFIG_ERROR,
    EXIT_CONSECUTIVE_FAILURES,
    EXIT_FAILURE_RATIO_EXCEEDED,
    EXIT_INTERNAL_ERROR,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
    LEAF_REPORT_SCHEMA_VERSION,
    PROGRESS_STATE_FILENAME,
    RESULT_OWNER_FILENAME,
)
from llm_conductor.core import shutdown
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from tests.support import read_heartbeat_text, write_configs
from tests.system.harness import (
    SAMPLE,
    STRICT_PROMPT,
    TRANSLATE_PROMPT,
    VERIFY_PROMPT,
    base_docs,
    transform_strings,
)

TRANSLATED = transform_strings(SAMPLE, lambda s: f"RU({s})")
FINAL = transform_strings(SAMPLE, lambda s: f"OK(RU({s}))")
RUN = ("run", "--target", "sample.json")


def test_pipeline_keeps_results_and_cache_synced_except_heartbeat(workspace, model, run_main, monkeypatch):
    writes = []
    original = FileOperations._write_atomic

    def record_write(self, path, encoding, writer, *, sync=True, on_written=None):
        writes.append((Path(path), sync))
        return original(self, path, encoding, writer, sync=sync, on_written=on_written)

    monkeypatch.setattr(FileOperations, "_write_atomic", record_write)
    assert run_main(*RUN) == EXIT_SUCCESS
    assert any(path.name == PROGRESS_STATE_FILENAME and not sync for path, sync in writes)
    assert all(sync for path, sync in writes if path.name != PROGRESS_STATE_FILENAME)
    assert any(path.name == "translation_cache.json" for path, sync in writes)
    for directory in ("translated", "redacted", "final", "leaves"):
        assert any(directory in path.parts for path, sync in writes)


# ============================================================================
# Stages and modes
# ============================================================================

def test_full_pipeline_writes_every_stage_under_result(workspace, model, run_main):
    assert run_main(*RUN) == EXIT_SUCCESS

    assert workspace.read_json(workspace.result("translated")) == TRANSLATED
    assert workspace.read_json(workspace.result("redacted")) == FINAL
    assert workspace.read_json(workspace.result("final")) == FINAL
    assert workspace.exists("cache/translation_cache.json")
    assert workspace.exists("cache/verification_cache.json")
    assert not workspace.exists("sample_final.json")


def test_final_output_preserves_key_order_and_tags(workspace, model, run_main):
    run_main(*RUN)

    final = workspace.read_json(workspace.result("final"))
    assert list(final) == list(SAMPLE)
    assert list(final["ui"]) == list(SAMPLE["ui"])
    assert final["ui"]["warning"] == "OK(RU(<b>Warning:</b> this action cannot be undone.))"
    assert final["ui"]["multiline"] == "OK(RU(First line.\nSecond line.))"


def test_model_never_sees_raw_tags(workspace, model, run_main):
    run_main(*RUN)

    for payload in model.model_calls:
        content = payload["messages"][-1]["content"]
        assert "<b>" not in content and "{0}" not in content and "\n" not in content.split("the text: ")[-1]


def test_preview_with_dry_run_prints_prompts_and_skips_the_model(workspace, model, run_main, capsys):
    assert run_main(*RUN, "--dry-run", "--preview-prompts") == EXIT_SUCCESS

    printed = capsys.readouterr().out
    assert "greeting_male" in printed
    assert "MASCULINE" in printed
    assert model.model_calls == []
    assert not workspace.exists(workspace.result("translated"))
    assert not workspace.exists(workspace.result("final"))


def test_preview_filters_do_not_limit_a_real_run(workspace, model, run_main, capsys):
    assert run_main(
        *RUN, "--stage", "translate", "--preview-prompts", "--preview-limit", "1",
        "--preview-path", '["ui","title"]',
    ) == EXIT_SUCCESS

    assert len(model.model_calls) == 7
    printed = capsys.readouterr().out
    assert printed.count("--- translation:") == 1
    assert '["ui","title"]' in printed
    final = workspace.read_json(workspace.result("final"))
    assert final["ui"]["title"].startswith("RU(")
    assert final["ui"]["warning"].startswith("RU(")
    assert final["options"][0].startswith("RU(")


def test_preview_output_distinguishes_paths_and_names_the_manifest_file(
        workspace, model, run_main, capsys):
    workspace.write_json("dialogs/ui.json", {
        "flat.key": "Literal.",
        "flat": {"key": "Nested."},
        "items": ["Indexed."],
    })
    workspace.write_text(
        "job.toml",
        'stage = "translate"\n[[targets]]\noriginal = "dialogs/ui.json"\n',
    )

    assert run_main(
        "run", "--target", "job.toml", "--dry-run",
        "--preview-prompts", "--preview-output", "preview.jsonl",
    ) == EXIT_SUCCESS

    assert model.model_calls == []
    printed = capsys.readouterr().out
    assert '["flat.key"]' in printed
    assert '["flat","key"]' in printed
    assert '["items",0]' in printed
    rows = [
        json.loads(line)
        for line in (workspace.root / "preview.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [row["path"] for row in rows] == [["flat.key"], ["flat", "key"], ["items", 0]]
    assert {row["source"] for row in rows} == {"dialogs/ui.json"}


def test_offline_all_verification_preview_is_marked_preliminary(workspace, model, run_main):
    assert run_main(*RUN, "--dry-run", "--preview-output", "preview.jsonl") == EXIT_SUCCESS

    assert model.model_calls == []
    rows = [
        json.loads(line)
        for line in (workspace.root / "preview.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    verification = [row for row in rows if row["operation"] == "verification"]
    translation = [row for row in rows if row["operation"] == "translation"]
    assert translation and verification
    assert all(not row["preliminary"] and row["note"] == "" for row in translation)
    assert all(row["preliminary"] for row in verification)
    assert "not yet known" in verification[0]["note"]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("destination", ["sample.json", "unused/../sample.json"])
def test_preview_output_cannot_overwrite_original(workspace, model, run_main, destination, dry_run):
    original = (workspace.root / "sample.json").read_bytes()
    flags = ["--dry-run"] if dry_run else []
    assert run_main(*RUN, *flags, "--preview-output", destination) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert (workspace.root / "sample.json").read_bytes() == original
    assert not workspace.exists(workspace.result("final"))


@pytest.mark.parametrize("destination", [
    "job.toml", "draft.json", "conductor.toml", "llm.toml", "alternate.toml",
    "context.toml", "glossary.json", "sample.json",
])
def test_manifest_preview_preserves_inputs_and_loaded_configs(workspace, model, run_main, destination):
    workspace.write_json("draft.json", SAMPLE)
    workspace.write_json("glossary.json", {"Guild": "Гильдия"})
    profile = 'llm_config = "alternate.toml"\n' if destination == "alternate.toml" else ""
    if profile:
        workspace.write_text("alternate.toml", (workspace.root / "llm.toml").read_text(encoding="utf-8"))
    workspace.write_text("job.toml", profile + '[[targets]]\noriginal = "sample.json"\ndraft = "draft.json"\n')
    original = (workspace.root / destination).read_bytes()
    assert run_main(
        "run", "--target", "job.toml", "--dry-run", "--preview-output", destination,
    ) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert (workspace.root / destination).read_bytes() == original


@pytest.mark.parametrize("destination", [
    "result/sample.json/translated/sample.json", "result/sample.json/leaves/sample.json",
    "cache/translation_cache.json", "cache/progress_state.json", "logs/preview.jsonl",
])
def test_preview_output_cannot_enter_reserved_directories(workspace, model, run_main, destination):
    workspace.write_text(destination, "Keep this file.")
    assert run_main(*RUN, "--preview-output", destination) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert (workspace.root / destination).read_text(encoding="utf-8") == "Keep this file."


def test_preview_output_rejects_a_hard_link_to_an_input(workspace, model, run_main):
    alias = workspace.root / "preview.jsonl"
    os.link(workspace.root / "sample.json", alias)
    original = alias.read_bytes()
    assert run_main(*RUN, "--dry-run", "--preview-output", str(alias)) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert alias.read_bytes() == original


def test_preview_output_parent_error_finalizes_heartbeat(workspace, model, run_main):
    workspace.write_text("blocked", "Existing file.")
    assert run_main(
        *RUN, "--stage", "translate", "--preview-output", "blocked/preview.jsonl",
    ) == EXIT_INTERNAL_ERROR
    assert len(model.model_calls) == 7
    heartbeat = workspace.read_json("cache/progress_state.json")
    assert heartbeat["status"] == "completed"
    assert heartbeat["exit_code"] == EXIT_INTERNAL_ERROR
    assert workspace.read_json(workspace.result("final")) == TRANSLATED


def test_preview_output_failure_does_not_hide_interruption(workspace, model, run_main):
    workspace.write_text("blocked", "Existing file.")

    def interrupt(call_number):
        if call_number == 2:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt
    assert run_main(
        *RUN, "--stage", "translate", "--preview-output", "blocked/preview.jsonl",
    ) == EXIT_INTERRUPTED
    heartbeat = workspace.read_json("cache/progress_state.json")
    assert heartbeat["status"] == "interrupted"
    assert heartbeat["exit_code"] == EXIT_INTERRUPTED


def test_preview_limit_is_shared_across_files_and_stages(workspace, model, run_main):
    workspace.write_json("a.json", {"title": "Hello"})
    workspace.write_json("b.json", {"title": "World"})
    workspace.write_text("job.toml", '[[targets]]\noriginal="a.json"\n[[targets]]\noriginal="b.json"\n')
    assert run_main(
        "run", "--target", "job.toml", "--preview-limit", "3", "--preview-output", "preview.jsonl",
    ) == EXIT_SUCCESS
    rows = [json.loads(line) for line in (workspace.root / "preview.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 3
    assert [row["source"] for row in rows] == ["a.json", "a.json", "b.json"]
    assert len(model.model_calls) == 4
    assert all(not row["preliminary"] for row in rows)


def test_zero_preview_limit_replaces_export_without_limiting_processing(workspace, model, run_main):
    workspace.write_text("preview.jsonl", "Previous export.\n")
    assert run_main(
        *RUN, "--stage", "translate", "--preview-limit", "0", "--preview-output", "preview.jsonl",
    ) == EXIT_SUCCESS
    assert len(model.model_calls) == 7
    assert (workspace.root / "preview.jsonl").read_bytes() == b""


@pytest.mark.parametrize("selection", [("--preview-path", '["title"]'), ("--preview-limit", "0")])
def test_preview_selection_does_not_skip_preflight_of_other_files(workspace, model, run_main, capsys, selection):
    workspace.write_json("good.json", {"title": "Hello"})
    workspace.write_text("bad.json", "{")
    workspace.write_text(
        "job.toml",
        '[[targets]]\noriginal = "good.json"\n\n[[targets]]\noriginal = "bad.json"\n',
    )

    assert run_main(
        "run", "--target", "job.toml", "--dry-run", "--preview-prompts",
        *selection,
    ) == EXIT_USAGE_ERROR
    assert model.model_calls == []
    captured = capsys.readouterr()
    assert "bad.json" in captured.err + captured.out


def test_preview_filter_without_a_sink_is_a_usage_error(workspace, run_main, capsys):
    assert run_main(*RUN, "--preview-limit", "1") == EXIT_USAGE_ERROR
    assert "--preview-prompts or --preview-output" in capsys.readouterr().err


def test_preview_path_must_be_a_structural_json_array(workspace, run_main, capsys):
    assert run_main(
        *RUN, "--dry-run", "--preview-prompts", "--preview-path", "ui.title",
    ) == EXIT_USAGE_ERROR
    assert "JSON array" in capsys.readouterr().err


def test_preview_explains_where_each_hint_came_from(workspace, model, run_main):
    workspace.write_json("sample.json", {
        "flat.key": "A",
        "title": "B",
        "npc_female": {"line": "C"},
    })
    workspace.write_text("context.toml", """
[[leaves]]
path = '["flat.key"]'
slot = "role"
text = "Point record."
[[rules]]
name = "title-rule"
match = "last"
pattern = '^title$'
slot = "role"
text = "Local title."
[[rules]]
name = "npc-female"
match = "last"
pattern = '^npc_female$'
slot = "gender"
text = "Feminine speaker."
""")

    assert run_main(
        *RUN, "--stage", "translate", "--dry-run", "--preview-output", "preview.jsonl",
    ) == EXIT_SUCCESS
    assert model.model_calls == []
    rows = [
        json.loads(line)
        for line in (workspace.root / "preview.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    by_path = {tuple(row["path"]): row["hints"] for row in rows}
    exact = by_path[("flat.key",)][0]
    assert (exact["origin"], exact["rule"], exact["text"]) == ("exact", "leaf-0", "Point record.")
    local = by_path[("title",)][0]
    assert (local["origin"], local["rule"]) == ("rule", "title-rule")
    inherited = by_path[("npc_female", "line")][0]
    assert (inherited["origin"], inherited["rule"], inherited["parent"]) == (
        "inherited", "npc-female", ["npc_female"],
    )


def test_preview_prompts_on_a_real_run_still_calls_the_model(workspace, model, run_main, capsys):
    assert run_main(*RUN, "--stage", "translate", "--preview-prompts") == EXIT_SUCCESS

    assert "greeting_female" in capsys.readouterr().out
    assert model.calls_with("FEMININE")


def test_gender_hints_reach_the_model(workspace, model, run_main):
    run_main(*RUN, "--stage", "translate")

    assert len(model.calls_with("MASCULINE")) == 1
    assert len(model.calls_with("FEMININE")) == 1


def test_stage_translate_writes_final_from_translation(workspace, model, run_main):
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    assert workspace.read_json(workspace.result("final")) == TRANSLATED
    assert not workspace.exists(workspace.result("redacted"))
    assert model.calls_with(VERIFY_PROMPT) == []
    assert workspace.exists("cache/translation_cache.json")
    assert not workspace.exists("cache/verification_cache.json")


def test_stage_verify_reads_the_translated_result_of_an_earlier_run(workspace, model, run_main):
    workspace.write_json(workspace.result("translated"), TRANSLATED)

    assert run_main(*RUN, "--stage", "verify") == EXIT_SUCCESS

    assert workspace.read_json(workspace.result("final")) == FINAL
    assert model.calls_with(TRANSLATE_PROMPT) == []


@pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["real", "dry-run"])
@pytest.mark.parametrize(
    "translated, diagnostic",
    [(None, "not found"), ("null", "contains null data"), ("{broken", "contains invalid JSON")],
    ids=["missing", "null", "invalid-json"],
)
def test_verify_rejects_unusable_translated_result(
        workspace, model, run_main, capsys, mode, translated, diagnostic):
    if translated is not None:
        workspace.write_text(workspace.result("translated"), translated)

    assert run_main(*RUN, "--stage", "verify", *mode) == EXIT_USAGE_ERROR
    combined = "".join(capsys.readouterr())
    assert "target 1:" in combined and diagnostic in combined
    assert "translated" in combined
    assert not workspace.exists(workspace.result("final"))
    assert not workspace.exists(f"result/sample.json/{RESULT_OWNER_FILENAME}")
    assert model.requests == []


@pytest.mark.parametrize("flag, prompt", [("--strict", STRICT_PROMPT), (None, TRANSLATE_PROMPT)])
def test_translation_mode_selects_prompt(workspace, model, run_main, flag, prompt):
    run_main(*[a for a in (*RUN, "--stage", "translate", flag) if a])

    translation_calls = [p for p in model.model_calls if VERIFY_PROMPT not in p["messages"][-1]["content"]]
    assert translation_calls
    assert all(prompt in p["messages"][-1]["content"] for p in translation_calls)


def test_stage_translate_reports_tokens(workspace, model, run_main, capsys):
    run_main(*RUN, "--stage", "translate")

    assert "TOKEN CONSUMPTION SUMMARY" in capsys.readouterr().out


# ============================================================================
# Command line
# ============================================================================

@pytest.mark.parametrize("argv", [
    ("run",),                                             # --target is required
    ("run", "sample.json"),                               # positional input file removed
    (*RUN, "--translate-only"),                           # replaced by --stage
    (*RUN, "--verify-only"),
    (*RUN, "--stage", "both"),
    (*RUN, "--translation-model", "x"),                   # model overrides live in profiles
    (*RUN, "--verb", "LOUD"),
], ids=lambda argv: " ".join(argv[1:]) or "no-target")
def test_invalid_command_lines_are_usage_errors(workspace, model, run_main, argv):
    assert run_main(*argv) == EXIT_USAGE_ERROR
    assert model.requests == []


def test_no_subcommand_prints_help(workspace, model, run_main, capsys):
    assert run_main() == EXIT_USAGE_ERROR
    assert "usage:" in capsys.readouterr().out


@pytest.mark.parametrize("verb, level_line_logged", [("debug", True), ("warning", False)])
def test_verb_overrides_the_configured_log_level(workspace, model, run_main, preserve_logs, verb, level_line_logged):
    """conductor.toml says INFO; --verb wins in both directions."""
    run_main(*RUN, "--stage", "translate", "--verb", verb)

    log = workspace.log_text()
    assert (" - DEBUG - " in log) is (verb == "debug")
    assert (f"Log level: {verb.upper()}" in log) is level_line_logged   # an INFO line


def test_log_file_is_named_after_the_target(workspace, model, run_main, preserve_logs):
    run_main(*RUN, "--stage", "translate")

    (log,) = workspace.logs()
    assert log.name.startswith("conductor_sample.json_")


def test_llm_config_flag_switches_the_whole_profile(workspace, model, run_main):
    llm_doc, _ = base_docs(translation__api__model="t-profile", verification__api__model="v-profile",
                           meta__name="Other profile")
    write_configs(workspace.root / "profiles", llm_doc, {})
    (workspace.root / "profiles" / "llm.toml").rename(workspace.root / "profiles" / "other.toml")

    assert run_main(*RUN, "--llm-config", "profiles/other.toml") == EXIT_SUCCESS

    assert {p["model"] for p in model.calls_with(TRANSLATE_PROMPT)} == {"t-profile"}
    assert {p["model"] for p in model.calls_with(VERIFY_PROMPT)} == {"v-profile"}


def test_banner_names_the_profile(workspace, model, run_main, capsys):
    workspace.write_configs(meta__name="Nightly qwen")

    run_main(*RUN, "--stage", "translate")

    assert "Nightly qwen" in capsys.readouterr().out


# ============================================================================
# Cache
# ============================================================================

def test_second_run_is_served_entirely_from_cache(workspace, model, run_main):
    run_main(*RUN)
    first_calls = len(model.model_calls)

    assert run_main(*RUN) == EXIT_SUCCESS

    assert len(model.model_calls) == first_calls
    assert workspace.read_json(workspace.result("final")) == FINAL


def test_cached_rerun_of_rejected_leaves_explains_failure_ratio(workspace, model, run_main):
    """
    Rejected replies are never cached. A first run with one reject among many
    leaves stays under max_failure_ratio (exit 0); the cache rerun re-queries
    only that residual miss, exceeds the ratio (exit 5), and warns that the
    denominator is this run's requests only.
    """
    model.reject_leaf_substrings = ("Welcome to the Guild",)

    assert run_main(*RUN) == EXIT_SUCCESS
    first_calls = len(model.model_calls)

    assert run_main(*RUN) == EXIT_FAILURE_RATIO_EXCEEDED
    assert len(model.model_calls) > first_calls

    log = workspace.log_text()
    assert "exceeds the [resilience].max_failure_ratio" in log
    assert "cache misses" in log
    assert "prior validation rejects" in log
    assert "--no-cache" in log


def test_model_change_invalidates_cache(workspace, model, run_main):
    run_main(*RUN, "--stage", "translate")
    first_calls = len(model.model_calls)

    workspace.write_configs(translation__api__model="another-model")
    run_main(*RUN, "--stage", "translate")

    new_calls = model.model_calls[first_calls:]
    assert new_calls and all(p["model"] == "another-model" for p in new_calls)


def test_no_cache_neither_reads_nor_writes_the_disk_cache(workspace, model, run_main):
    run_main(*RUN, "--stage", "translate")                 # a warm cache on disk
    cached_calls = len(model.model_calls)

    assert run_main(*RUN, "--stage", "translate", "--no-cache") == EXIT_SUCCESS

    assert len(model.model_calls) == 2 * cached_calls      # the warm cache was not read
    assert workspace.read_json(workspace.result("final")) == TRANSLATED


def test_no_cache_still_writes_heartbeat_without_cache_files(workspace, model, run_main):
    """Heartbeat uses cache_dir even when the disk cache is off; the lock is not taken."""
    assert run_main(*RUN, "--no-cache") == EXIT_SUCCESS

    assert workspace.exists("cache/progress_state.json")
    assert not workspace.exists("cache/translation_cache.json")
    assert not workspace.exists("cache/verification_cache.json")
    assert not workspace.exists(f"cache/{CACHE_LOCK_FILENAME}")
    snap = workspace.read_json("cache/progress_state.json")
    assert snap["status"] == "completed"
    assert snap["exit_code"] == EXIT_SUCCESS


def test_cache2target_keeps_the_cache_next_to_the_target(workspace, model, run_main):
    workspace.write_json("project/sample.json", SAMPLE)

    assert run_main("run", "--target", "project/sample.json", "--stage", "translate", "--cache2target") == 0

    assert workspace.exists("project/cache/translation_cache.json")
    assert not workspace.exists("cache")


# ============================================================================
# Result layout and locations
# ============================================================================

def test_result2target_writes_result_next_to_the_target(workspace, model, run_main):
    workspace.write_json("project/sample.json", SAMPLE)

    assert run_main("run", "--target", "project/sample.json", "--result2target") == EXIT_SUCCESS

    assert workspace.read_json("project/result/final/sample.json") == FINAL
    assert workspace.exists("project/result/translated/sample.json")
    assert not workspace.exists("result")


def test_cache_logs_and_results_live_next_to_the_config_not_the_cwd(workspace, model, run_main, preserve_logs,
                                                                     tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "sample.json").rename(work / "sample.json")
    monkeypatch.chdir(work)

    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    assert (tmp_path / "cache" / "translation_cache.json").exists()
    assert len(workspace.logs()) == 1
    assert workspace.read_json(workspace.result("final")) == TRANSLATED
    assert sorted(p.name for p in work.iterdir()) == ["sample.json"]


# ============================================================================
# Run manifests (TOML [[targets]])
# ============================================================================

MENU = {"title": "Main menu"}
GUARD = {"line": "Halt!"}

UI_MANIFEST = """\
result2target = false

[[targets]]
original = "menu/main.json"

[[targets]]
original = "dialogs/npc/guard.json"
"""


@pytest.fixture
def project(workspace):
    """project/ with two inputs in nested directories and a manifest naming both."""
    workspace.write_json("project/menu/main.json", MENU)
    workspace.write_json("project/dialogs/npc/guard.json", GUARD)
    workspace.write_text("project/ui.toml", UI_MANIFEST)
    return workspace


def test_manifest_results_mirror_the_nested_directories(project, model, run_main, preserve_logs):
    assert run_main("run", "--target", "project/ui.toml") == EXIT_SUCCESS

    def final(relative):
        return project.read_json(project.result("final", relative, target="ui.toml"))

    assert final("menu/main.json") == {"title": "OK(RU(Main menu))"}
    assert final("dialogs/npc/guard.json") == {"line": "OK(RU(Halt!))"}
    assert "File 2/2" in project.log_text()

    # Portable file identities in machine reports (#33).
    report = project.read_json("result/ui.toml/run_report.json")
    assert set(report["files"]) == {"menu/main.json", "dialogs/npc/guard.json"}
    assert all("\\" not in key for key in report["files"])
    for relative in ("menu/main.json", "dialogs/npc/guard.json"):
        sidecar = project.read_json(
            project.result("leaves", relative, target="ui.toml"))
        assert sidecar["relative_path"] == relative
        assert report["files"][relative] == sidecar["leaves"]


def test_manifest_with_result2target_in_toml_mirrors_next_to_the_manifest(project, model, run_main):
    project.write_text("project/ui.toml", """
result2target = true

[[targets]]
original = "menu/main.json"

[[targets]]
original = "dialogs/npc/guard.json"
""")
    assert run_main("run", "--target", "project/ui.toml") == EXIT_SUCCESS

    assert project.read_json("project/result/final/menu/main.json") == {"title": "OK(RU(Main menu))"}


@pytest.mark.parametrize("bad_original", [
    "../outside.json",
    "menu/../../outside.json",
    "ABSOLUTE",
], ids=["parent", "parent-after-normalization", "absolute"])
def test_manifest_path_outside_its_directory_fails_before_anything_is_written(project, model, run_main,
                                                                               bad_original, capsys):
    outside = project.write_json("outside.json", {"secret": "Keep me"})
    original = str(outside).replace("\\", "/") if bad_original == "ABSOLUTE" else bad_original
    project.write_text("project/ui.toml", f"""
result2target = true

[[targets]]
original = "menu/main.json"

[[targets]]
original = "{original}"
""")

    assert run_main("run", "--target", "project/ui.toml") == EXIT_USAGE_ERROR

    err = capsys.readouterr()
    combined = err.out + err.err
    assert "target 2:" in combined
    assert model.requests == []
    assert not project.exists("result") and not project.exists("project/result")
    assert project.read_json("outside.json") == {"secret": "Keep me"}


def test_manifest_duplicate_after_normalization_is_an_error(project, model, run_main, capsys):
    project.write_text("project/ui.toml", """
[[targets]]
original = "menu/main.json"

[[targets]]
original = "dialogs/../menu/main.json"
""")

    assert run_main("run", "--target", "project/ui.toml") == EXIT_USAGE_ERROR

    captured = capsys.readouterr()
    assert "duplicate original of target 1" in (captured.out + captured.err)
    assert model.requests == []


def test_empty_manifest_is_an_error(project, model, run_main):
    project.write_text("project/ui.toml", 'verb = "INFO"\n')

    assert run_main("run", "--target", "project/ui.toml") == EXIT_USAGE_ERROR


def test_input_inside_the_result_directory_is_rejected(project, model, run_main):
    project.write_json("project/result/final/menu/main.json", MENU)
    project.write_text("project/ui.toml", """
result2target = true

[[targets]]
original = "result/final/menu/main.json"
""")

    assert run_main("run", "--target", "project/ui.toml") == EXIT_USAGE_ERROR
    assert model.requests == []


def test_json_target_under_shared_result_root_is_rejected(
        workspace, model, run_main, preserve_logs):
    """
    Direct JSON under result/<name>/ must hit ResultLayout.check_disjoint in main.

    Manifest parsing already rejects result/ originals (covered above); this
    path is the call site that mutation result_overlap_unchecked removes.
    """
    workspace.write_json("result/sample.json/sample.json", SAMPLE)

    assert run_main(
        "run", "--target", "result/sample.json/sample.json",
    ) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert "would be overwritten" in workspace.log_text()


@pytest.mark.skipif(os.name == "nt", reason="Backslashes cannot be literal filename characters on Windows")
@pytest.mark.parametrize("name", ["\\\\", r"menu\..\outside.json"])
@pytest.mark.parametrize("dry_run", [False, True])
def test_unsafe_single_posix_filename_exits_before_processing(
        workspace, model, run_main, capsys, name, dry_run):
    source = workspace.root / name
    source.write_text('{"text": "Keep me"}', encoding="utf-8")
    args = ["run", "--target", str(source)]
    if dry_run:
        args.append("--dry-run")

    assert run_main(*args) == EXIT_USAGE_ERROR
    captured = capsys.readouterr()
    assert "Invalid result-relative path" in captured.out + captured.err
    assert model.requests == []
    assert not workspace.exists("result")
    assert not workspace.exists("cache")
    assert not workspace.exists("logs")
    assert source.read_text(encoding="utf-8") == '{"text": "Keep me"}'


@pytest.mark.parametrize("max_failure_ratio, expected", [(0.5, EXIT_SUCCESS), (0.0, EXIT_FAILURE_RATIO_EXCEEDED)])
def test_failed_file_does_not_stop_the_others(project, model, run_main, max_failure_ratio, expected):
    """One of two files fails mid-run (blocked stage dir); the other still finishes."""
    project.write_configs(resilience__max_failure_ratio=max_failure_ratio)
    # Relative path menu/main.json needs result/.../translated/menu/ as a directory.
    # A plain file at that path makes prepare() raise OSError → FileStatus.FAILED.
    blocker = project.root / "result" / "ui.toml" / "translated" / "menu"
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not-a-directory", encoding="utf-8")

    assert run_main("run", "--target", "project/ui.toml") == expected

    assert project.read_json(project.result("final", "dialogs/npc/guard.json", target="ui.toml"))
    assert not project.exists(project.result("final", "menu/main.json", target="ui.toml"))
    assert "1 of 2 file(s) failed: " in project.log_text()


def test_missing_manifest_entry_exits_2_before_any_file(project, model, run_main, capsys):
    """Shared input preflight rejects missing originals before inference (GH-9)."""
    project.write_text("project/ui.toml", """
[[targets]]
original = "menu/main.json"

[[targets]]
original = "menu/missing.json"
""")

    assert run_main("run", "--target", "project/ui.toml") == EXIT_USAGE_ERROR
    combined = "".join(capsys.readouterr())
    assert "target 2:" in combined
    assert "missing.json" in combined.replace("\\", "/")
    assert model.requests == []
    assert not project.exists(project.result("final", "menu/main.json", target="ui.toml"))


def test_circuit_breaker_stops_the_remaining_files(project, model, run_main, no_sleep):
    project.write_configs(resilience__max_consecutive_failures=1)
    model.fail_model_calls = True

    assert run_main("run", "--target", "project/ui.toml") == EXIT_CONSECUTIVE_FAILURES

    assert project.exists(project.result("final", "menu/main.json", target="ui.toml"))
    assert not project.exists(project.result("final", "dialogs/npc/guard.json", target="ui.toml"))
    assert "1 remaining file(s) not processed" in project.log_text()

    snap = project.read_json("cache/progress_state.json")
    failed = {(item["path"].replace("\\", "/"), item["status"]) for item in snap["files"]["failed"]}
    pending = {path.replace("\\", "/") for path in snap["files"]["pending"]}
    assert ("menu/main.json", "aborted") in failed
    assert snap["files"]["done"] == []
    assert "dialogs/npc/guard.json" in pending
    assert snap["exit_code"] == EXIT_CONSECUTIVE_FAILURES
    assert any(item["code"] == EXIT_CONSECUTIVE_FAILURES for item in snap["problems"])


def test_crashed_file_is_recorded_in_heartbeat_and_does_not_stop_others(
        project, model, run_main, monkeypatch):
    """Unexpected error in one file → status crashed, exit 1; the rest still run."""
    real_process = FilePipeline._process

    def boom(self, entry, *args, **kwargs):
        if entry.relative_path.replace("\\", "/") == "menu/main.json":
            raise RuntimeError("injected crash")
        return real_process(self, entry, *args, **kwargs)

    monkeypatch.setattr(FilePipeline, "_process", boom)

    assert run_main("run", "--target", "project/ui.toml") == EXIT_INTERNAL_ERROR

    assert not project.exists(project.result("final", "menu/main.json", target="ui.toml"))
    assert project.exists(project.result("final", "dialogs/npc/guard.json", target="ui.toml"))

    snap = project.read_json("cache/progress_state.json")
    failed = {(item["path"].replace("\\", "/"), item["status"]) for item in snap["files"]["failed"]}
    done = {path.replace("\\", "/") for path in snap["files"]["done"]}
    assert ("menu/main.json", "crashed") in failed
    assert "dialogs/npc/guard.json" in done
    assert snap["exit_code"] == EXIT_INTERNAL_ERROR
    assert any(item["code"] == EXIT_INTERNAL_ERROR for item in snap["problems"])


# ============================================================================
# Glossary
# ============================================================================

def test_glossary_next_to_the_target_reaches_the_prompt(workspace, model, run_main, preserve_logs):
    workspace.write_json("glossary.json", {"Guild": "Гильдия"})

    run_main(*RUN, "--stage", "translate")

    (call,) = model.calls_with("Guild = Гильдия")
    assert call["messages"][-1]["content"].endswith("Welcome to the Guild")
    assert "glossary.json (next to the target), 1 term(s)" in workspace.log_text()


def test_glossary_in_the_working_directory_is_not_used(workspace, model, run_main, preserve_logs):
    workspace.write_json("project/sample.json", SAMPLE)
    workspace.write_json("glossary.json", {"Guild": "Гильдия"})

    run_main("run", "--target", "project/sample.json", "--stage", "translate")

    assert model.calls_with("Guild = Гильдия") == []
    assert "working without terms" in workspace.log_text()


def test_glossary_option_replaces_the_implicit_glossary(workspace, model, run_main):
    workspace.write_json("glossary.json", {"Guild": "Гильдия"})
    workspace.write_json("terms/other.json", {"Guild": "Орден"})

    run_main(*RUN, "--stage", "translate", "--glossary", "terms/other.json")

    assert model.calls_with("Guild = Орден")
    assert model.calls_with("Guild = Гильдия") == []


@pytest.mark.parametrize("glossary", [None, "{broken", '["not", "an object"]'])
def test_unusable_explicit_glossary_is_a_usage_error(workspace, model, run_main, glossary):
    if glossary is not None:
        workspace.write_text("terms.json", glossary)

    assert run_main(*RUN, "--glossary", "terms.json") == EXIT_USAGE_ERROR
    assert model.requests == []


# ============================================================================
# Locks
# ============================================================================

@pytest.mark.parametrize("stage", ["all", "verify"])
def test_locked_target_exits_with_the_locked_code(workspace, model, run_main, capsys, stage):
    with FileLock(str(workspace.root / "sample.json")):
        assert run_main(*RUN, "--stage", stage) == EXIT_TARGET_LOCKED

    assert "sample.json is locked by another command" in capsys.readouterr().out
    assert model.requests == []
    assert not workspace.exists("result")


def test_locked_cache_exits_with_the_locked_code(workspace, model, run_main, capsys):
    with FileLock(str(workspace.root / "cache" / CACHE_LOCK_FILENAME), create=True):
        assert run_main(*RUN) == EXIT_TARGET_LOCKED

    assert f"{CACHE_LOCK_FILENAME} is locked by another command" in capsys.readouterr().out
    assert model.requests == []


@pytest.mark.parametrize("stage", ["all", "verify"])
def test_locked_result_root_exits_with_the_locked_code(workspace, model, run_main, capsys, stage):
    with FileLock(str(workspace.root / "result" / "sample.json" / CACHE_LOCK_FILENAME), create=True):
        assert run_main(*RUN, "--stage", stage) == EXIT_TARGET_LOCKED

    assert f"{CACHE_LOCK_FILENAME} is locked by another command" in capsys.readouterr().out
    assert model.requests == []


def test_no_cache_run_does_not_lock_the_cache(workspace, model, run_main):
    with FileLock(str(workspace.root / "cache" / CACHE_LOCK_FILENAME), create=True):
        assert run_main(*RUN, "--no-cache") == EXIT_SUCCESS


@pytest.mark.parametrize('manifest', [False, True])
def test_result2target_is_locked_before_api_or_progress_changes(workspace, model, run_main, manifest):
    """A different target sharing this result root cannot enter an active work."""
    if manifest:
        workspace.write_text('second.toml', 'result2target = true\n[[targets]]\noriginal = "sample.json"\n')
        arguments = ('run', '--target', 'second.toml')
    else:
        arguments = (*RUN, '--result2target')
    database = workspace.root / 'result' / 'progress.sqlite'
    with FileLock(str(workspace.root / 'result' / CACHE_LOCK_FILENAME), create=True):
        assert run_main(*arguments, '--no-cache') == EXIT_TARGET_LOCKED
    assert not model.requests
    assert not database.exists()


def test_locks_are_released_after_the_run(workspace, model, run_main):
    run_main(*RUN)

    with FileLock(str(workspace.root / "sample.json")), \
            FileLock(str(workspace.root / "cache" / CACHE_LOCK_FILENAME)), \
            FileLock(str(workspace.root / "result" / "sample.json" / CACHE_LOCK_FILENAME)):
        pass


def test_same_basename_targets_cannot_share_a_result_directory(workspace, model, run_main, capsys):
    workspace.write_json("a/strings.json", SAMPLE)
    workspace.write_json("b/strings.json", SAMPLE)

    assert run_main("run", "--target", "a/strings.json", "--stage", "translate") == EXIT_SUCCESS
    assert run_main("run", "--target", "b/strings.json", "--stage", "translate") == EXIT_USAGE_ERROR

    out = capsys.readouterr().out
    assert "belongs to" in out
    assert workspace.exists("result/strings.json/.llmc.target")


def test_result2target_same_basename_targets_do_not_collide(workspace, model, run_main):
    workspace.write_json("a/sample.json", SAMPLE)
    workspace.write_json("b/sample.json", SAMPLE)

    assert run_main("run", "--target", "a/sample.json", "--result2target",
                    "--stage", "translate") == EXIT_SUCCESS
    assert run_main("run", "--target", "b/sample.json", "--result2target",
                    "--stage", "translate") == EXIT_SUCCESS

    assert workspace.exists("a/result/final/sample.json")
    assert workspace.exists("b/result/final/sample.json")
    assert not workspace.exists("a/result/.llmc.target")
    assert not workspace.exists("b/result/.llmc.target")


# ============================================================================
# Startup failures
# ============================================================================

@pytest.mark.parametrize("missing", ["conductor.toml", "llm.toml"])
def test_missing_config_exits_with_readable_error(workspace, model, run_main, capsys, missing):
    (workspace.root / missing).unlink()

    assert run_main(*RUN) == EXIT_CONFIG_ERROR

    err = capsys.readouterr().err
    assert "Error:" in err and "not found" in err
    assert "Traceback" not in err


def test_invalid_config_exits_with_validation_message(workspace, model, run_main, capsys):
    workspace.write_configs(translation__api__type="openai")

    assert run_main(*RUN) == EXIT_CONFIG_ERROR
    assert "api_key is required" in capsys.readouterr().err


def test_unknown_config_key_exits_with_a_suggestion(workspace, model, run_main, capsys):
    workspace.write_configs(cache__max_sise=5)

    assert run_main(*RUN) == EXIT_CONFIG_ERROR
    err = capsys.readouterr().err
    assert "did you mean 'max_size'" in err and "Traceback" not in err
    assert model.requests == []


def test_unavailable_api_stops_before_processing(workspace, run_main):
    """responses without registered URLs: ConnectionError on preflight, no real network."""
    with responses.RequestsMock():
        assert run_main(*RUN) == EXIT_API_UNAVAILABLE

    # The shared result root is claimed under its lock before preflight, so
    # the owner marker may exist; no stage outputs must have been written.
    assert not workspace.exists(workspace.result("translated"))
    assert not workspace.exists(workspace.result("final"))


def test_preflight_can_be_switched_off(workspace, model, run_main):
    workspace.write_configs(preflight__check_availability=False)

    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    assert len(model.requests) == len(model.model_calls)        # no "test" probe was sent


def test_missing_target_is_a_usage_error(workspace, model, run_main, capsys):
    assert run_main("run", "--target", "absent.json") == EXIT_USAGE_ERROR

    captured = capsys.readouterr()
    assert "absent.json not found" in (captured.out + captured.err)
    assert model.requests == []


def test_broken_input_file_is_a_usage_error(workspace, model, run_main, capsys):
    """Invalid JSON fails shared preflight with exit 2 (GH-9); not a per-file ratio exit."""
    (workspace.root / "sample.json").write_text("{broken", encoding="utf-8")

    assert run_main(*RUN) == EXIT_USAGE_ERROR
    combined = "".join(capsys.readouterr())
    assert "invalid JSON" in combined or "Input validation failed" in combined
    assert model.requests == []


def test_root_null_input_is_a_usage_error(workspace, model, run_main, capsys):
    """Root JSON null fails shared preflight with exit 2 (GH-19 / GH-21)."""
    (workspace.root / "sample.json").write_text("null", encoding="utf-8")

    assert run_main(*RUN) == EXIT_USAGE_ERROR
    combined = "".join(capsys.readouterr())
    assert "null data" in combined
    assert model.requests == []
    assert not workspace.exists(workspace.result("final"))


def test_check_validates_both_files_without_side_effects(workspace, model, run_main, capsys):
    assert run_main("check") == EXIT_SUCCESS

    out = capsys.readouterr().out
    assert "conductor.toml" in out and "llm.toml" in out
    assert not workspace.exists("cache") and not workspace.exists("logs")
    assert model.requests == []


# ============================================================================
# Model failures
# ============================================================================

@pytest.mark.characterization(reason="policy §4.3: a failed leaf degrades to its source text")
def test_total_model_failure_keeps_original_text_and_exits_with_failure_ratio_code(
    workspace, model, run_main, no_sleep
):
    """
    Degradation to the original (§4.3) and the failure ratio threshold
    together: the pipeline does not crash, the final result holds the
    source text, and 100% of failures above [resilience].max_failure_ratio
    (default 0.5) is not reported as success.
    """
    model.fail_model_calls = True

    assert run_main(*RUN) == EXIT_FAILURE_RATIO_EXCEEDED
    assert workspace.read_json(workspace.result("final")) == SAMPLE


def test_circuit_breaker_trips_and_exits_with_consecutive_failures_code(workspace, model, run_main, no_sleep):
    """
    A short streak of consecutive failures aborts the stage instead of
    grinding through every remaining leaf against a dead model. With the
    threshold lowered to 2, only the first 2 leaves are attempted (each
    retried up to max_retries=2 times per base_docs()) before the breaker
    trips and the rest of the tree is left untouched. The breaker code wins
    over the failure ratio code that the same run also earns.
    """
    workspace.write_configs(resilience__max_consecutive_failures=2)
    model.fail_model_calls = True

    assert run_main(*RUN) == EXIT_CONSECUTIVE_FAILURES
    assert len(model.model_calls) == 4
    assert workspace.read_json(workspace.result("final")) == SAMPLE
    assert "exceeds the [resilience].max_failure_ratio" in workspace.log_text()


def test_task34_failures_are_reported_in_api_metrics(workspace, model, run_main, no_sleep, capsys):
    model.fail_model_calls = True

    run_main(*RUN)

    out = capsys.readouterr().out
    assert "Translation API:" in out
    assert "failed" in out.lower()


# ============================================================================
# Signals and ShutdownManager registration
# ============================================================================

def test_signal_handlers_and_atexit_are_registered(workspace, model, run_main):
    run_main(*RUN)

    registered = set(run_main.signals)
    assert {signal.SIGINT, signal.SIGTERM}.issubset(registered)
    # POSIX file timeouts install SIGALRM (SignalTimeoutStrategy); Windows has
    # no SIGALRM, so CI Ubuntu saw an extra signal that Windows never did.
    extra = registered - {signal.SIGINT, signal.SIGTERM}
    if hasattr(signal, "SIGALRM"):
        extra.discard(signal.SIGALRM)
    assert extra == set()
    assert len(run_main.atexit_handlers) == 1


@pytest.mark.parametrize("stage", ["all", "translate"])
def test_run_unregisters_config_from_shutdown_manager(workspace, model, run_main, stage):
    run_main(*RUN, "--stage", stage)

    assert shutdown._shutdown_manager._logger is None
    assert shutdown._shutdown_manager._save_caches is None


def test_sigint_mid_run_exits_130_after_saving_caches(workspace, model, run_main):
    """
    The signal arrives inside a model call, i.e. inside the `except Exception`
    of the degradation policy - RunInterrupted must pass through it.
    """
    def interrupt(call_number):
        if call_number == 3:
            shutdown.signal_handler(signal.SIGINT, None)

    model.on_model_call = interrupt

    assert run_main(*RUN) == EXIT_INTERRUPTED

    assert len(model.model_calls) == 3
    assert workspace.exists("cache/translation_cache.json")
    assert workspace.exists("cache/verification_cache.json")
    assert not workspace.exists(workspace.result("final"))
    snap = workspace.read_json("cache/progress_state.json")
    assert snap["status"] == "interrupted"
    assert snap["exit_code"] == EXIT_INTERRUPTED
    assert snap["stop"]["accepted"] is True
    assert snap["stop"]["signal"] == "SIGINT"
    assert snap["progress"]["leaves_done"] == 4
    log = workspace.log_text()
    assert "stop accepted" in log
    assert "Waiting for the current response" in log
    assert "file processing was ended by the stop request" in log
    assert f"exiting with code {EXIT_INTERRUPTED}" in log
    with FileLock(str(workspace.root / "sample.json")):     # the lock was released on the way out
        pass


def test_heartbeat_progress_state_written_on_success(workspace, model, run_main):
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    snap = workspace.read_json("cache/progress_state.json")
    assert snap["schema_version"] == 1
    assert snap["status"] == "completed"
    assert snap["exit_code"] == EXIT_SUCCESS
    assert snap["target"]["kind"] == "file"
    assert snap["stages"] == ["translation"]
    assert snap["files"]["done"] == ["sample.json"]
    assert snap["files"]["failed"] == []
    assert snap["files"]["pending"] == []
    assert snap["progress"]["percent"] == 100.0
    # Compact (no pretty indent) on disk
    raw = (workspace.root / "cache" / "progress_state.json").read_text(encoding="utf-8")
    assert "\n" not in raw


def test_task46_token_report_printed_once(workspace, model, run_main, capsys):
    run_main(*RUN)

    assert capsys.readouterr().out.count("TOKEN CONSUMPTION SUMMARY") == 1


def test_run_writes_leaf_status_usage_reports_and_banner(workspace, model, run_main, capsys):
    assert run_main(*RUN) == EXIT_SUCCESS

    report = workspace.read_json("result/sample.json/run_report.json")
    usage = workspace.read_json("result/sample.json/usage.json")
    leaves = workspace.read_json("result/sample.json/leaves/sample.json")

    assert report["aggregates"]["leaves"] > 0
    assert "by_provider_model_stage" in usage
    assert "preflight" in usage
    assert "leaves" in leaves
    out = capsys.readouterr().out
    assert "LEAF OUTCOME SUMMARY" in out
    assert "Untranslated:" in out
    assert "Degraded:" in out


def test_fail_on_any_error_exits_when_ratio_still_allows(workspace, model, run_main, no_sleep):
    """
    With max_failure_ratio=1.0 the ratio check never fires, but
    fail_on_any_error still forces exit 5 when leaves degrade.
    """
    workspace.write_configs(
        resilience__max_failure_ratio=1.0,
        resilience__fail_on_any_error=True,
        resilience__max_consecutive_failures=0,
    )
    model.fail_model_calls = True

    assert run_main(*RUN) == EXIT_FAILURE_RATIO_EXCEEDED
    assert "fail_on_any_error" in workspace.log_text()
    assert "LEAF OUTCOME SUMMARY" in workspace.log_text()


@pytest.mark.parametrize("old_sidecar", [False, True], ids=["absent", "verify-only"])
def test_repeated_verify_without_translation_history(workspace, model, run_main, old_sidecar):
    workspace.write_json("sample.json", {"line": "Original"})
    workspace.write_json(workspace.result("translated"), {"line": "Draft"})
    sidecar_path = workspace.result("leaves")
    if old_sidecar:
        workspace.write_json(sidecar_path, {
            "schema_version": LEAF_REPORT_SCHEMA_VERSION,
            "relative_path": "sample.json",
            "leaves": {'["line"]': {"verification": {"status": "ok"}}},
        })

    for call_count in (1, 2):
        assert run_main(*RUN, "--stage", "verify", "--no-cache") == EXIT_SUCCESS
        assert len(model.model_calls) == call_count
        assert workspace.read_json(workspace.result("final")) == {"line": "OK(Draft)"}
    assert workspace.exists(sidecar_path) is old_sidecar


def test_verify_only_skips_translation_degraded_from_sidecar(workspace, model, run_main):
    """Standalone verify loads leaves sidecar and does not call the editor for degraded leaves."""
    from llm_conductor.core.leaf_report import hash_text
    from llm_conductor.l10n.context import KeyPath

    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    leaves_path = "result/sample.json/leaves/sample.json"
    sidecar = workspace.read_json(leaves_path)
    leaf_path = KeyPath(("ui", "title")).report_key()
    assert leaf_path in sidecar["leaves"]
    original_digest = hash_text(SAMPLE["ui"]["title"])
    sidecar["leaves"][leaf_path]["translation"] = {
        "status": "degraded",
        "cache_hit": False,
        "degraded": True,
        "error_kind": "rejected",
        "source_hash": original_digest,
        "output_hash": original_digest,
    }
    workspace.write_json(leaves_path, sidecar)

    translated = workspace.read_json(workspace.result("translated"))
    translated["ui"]["title"] = SAMPLE["ui"]["title"]
    workspace.write_json(workspace.result("translated"), translated)

    before = len(model.model_calls)
    assert run_main(*RUN, "--stage", "verify") == EXIT_SUCCESS
    verify_calls = model.model_calls[before:]
    for payload in verify_calls:
        assert SAMPLE["ui"]["title"] not in payload["messages"][-1]["content"]

    updated = workspace.read_json(leaves_path)
    assert updated["leaves"][leaf_path]["verification"]["status"] == "verify_skipped"
    final = workspace.read_json(workspace.result("final"))
    assert final["ui"]["title"] == SAMPLE["ui"]["title"]


def test_verify_restores_original_when_source_hash_is_stale(workspace, model, run_main):
    """D1: changed original must not keep the old translation through verify."""
    from llm_conductor.constants import LEAF_ERROR_KIND_SOURCE_STALE
    from llm_conductor.l10n.context import KeyPath

    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    mutated = dict(SAMPLE)
    mutated["ui"] = dict(SAMPLE["ui"])
    mutated["ui"]["title"] = "Close {1}."
    workspace.write_json("sample.json", mutated)

    before = len(model.model_calls)
    assert run_main(*RUN, "--stage", "verify", "--no-cache") == EXIT_SUCCESS
    # Stale leaf must not be sent to the editor as draft text.
    for payload in model.model_calls[before:]:
        content = payload["messages"][-1]["content"]
        if VERIFY_PROMPT not in content:
            continue
        after_prompt = content.split(VERIFY_PROMPT, 1)[-1]
        draft_body = after_prompt.split("[ORIGINAL]:", 1)[0]
        assert "Close {1}." not in draft_body

    leaf_path = KeyPath(("ui", "title")).report_key()
    report = workspace.read_json("result/sample.json/run_report.json")
    verification = report["files"]["sample.json"][leaf_path]["verification"]
    assert verification["status"] == "degraded"
    assert verification["error_kind"] == LEAF_ERROR_KIND_SOURCE_STALE
    final = workspace.read_json(workspace.result("final"))
    assert final["ui"]["title"] == "Close {1}."


@pytest.mark.parametrize(
    "fail_on_any_error, expected",
    [(True, EXIT_FAILURE_RATIO_EXCEEDED), (False, EXIT_SUCCESS)],
    ids=["fail-on-any-error", "request-and-file-ratios-only"],
)
@pytest.mark.parametrize(
    "translated_value, mutated_original",
    [
        ("", "New text"),
        (" \t", "New text"),
        ("{0}", "New text {0}"),
    ],
    ids=["blank", "whitespace", "format-only"],
)
def test_verify_detects_stale_source_for_blank_or_format_only_leaf(
        workspace, model, run_main, translated_value, mutated_original,
        fail_on_any_error, expected):
    """#28: blank/format-only draft must not skip the source_hash check."""
    from llm_conductor.constants import LEAF_ERROR_KIND_SOURCE_STALE
    from llm_conductor.l10n.context import KeyPath

    workspace.write_configs(
        resilience__max_failure_ratio=0.0,
        resilience__fail_on_any_error=fail_on_any_error,
        preflight__check_availability=False,
    )
    workspace.write_json("sample.json", {"line": translated_value})
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS
    assert model.requests == []

    workspace.write_json("sample.json", {"line": mutated_original})
    assert run_main(*RUN, "--stage", "verify") == expected
    assert model.requests == []
    if fail_on_any_error:
        assert "fail_on_any_error" in workspace.log_text()

    leaf_path = KeyPath(("line",)).report_key()
    report = workspace.read_json("result/sample.json/run_report.json")
    verification = report["files"]["sample.json"][leaf_path]["verification"]
    assert verification["status"] == "degraded"
    assert verification["error_kind"] == LEAF_ERROR_KIND_SOURCE_STALE
    assert workspace.read_json(workspace.result("final")) == {"line": mutated_original}


@pytest.mark.parametrize(
    "leaf_value",
    ["", "{0}"],
    ids=["blank", "format-only"],
)
def test_verify_still_skips_unchanged_blank_or_format_only_leaf(
        workspace, model, run_main, leaf_value):
    """#28: unchanged blank/format-only leaves keep skipping the editor."""
    from llm_conductor.l10n.context import KeyPath

    workspace.write_configs(preflight__check_availability=False)
    workspace.write_json("sample.json", {"line": leaf_value})
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS
    assert model.model_calls == []

    before = len(model.model_calls)
    assert run_main(*RUN, "--stage", "verify") == EXIT_SUCCESS
    assert model.model_calls[before:] == []

    leaf_path = KeyPath(("line",)).report_key()
    report = workspace.read_json("result/sample.json/run_report.json")
    verification = report["files"]["sample.json"][leaf_path]["verification"]
    assert verification["status"] == "skipped"
    assert workspace.read_json(workspace.result("final")) == {"line": leaf_value}


def test_report_distinguishes_literal_dotted_key_from_nested_path(workspace, model, run_main):
    """D3: literal 'a.b' and nested a→b must not share one report key."""
    from llm_conductor.l10n.context import KeyPath

    payload = {"a.b": "Literal.", "a": {"b": "Nested."}}
    workspace.write_json("sample.json", payload)
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    report = workspace.read_json("result/sample.json/run_report.json")
    leaves = report["files"]["sample.json"]
    literal = KeyPath(("a.b",)).report_key()
    nested = KeyPath(("a", "b")).report_key()
    assert literal != nested
    assert literal in leaves
    assert nested in leaves
    assert report["schema_version"] == 2


def test_verify_after_breaker_skips_untouched_leaves(workspace, model, run_main, no_sleep):
    """D4: verify must not send circuit-breaker-untouched English to the editor."""
    from llm_conductor.constants import LEAF_SKIP_REASON_TRANSLATION_MISSING
    from llm_conductor.l10n.context import KeyPath

    workspace.write_json("sample.json", {
        "first": "Open {0}.",
        "second": "Close {0}.",
        "after": "Another leaf.",
    })
    workspace.write_configs(
        resilience__max_consecutive_failures=1,
        resilience__max_failure_ratio=1.0,
    )
    model.fail_model_calls = True
    assert run_main(*RUN, "--stage", "translate") == EXIT_CONSECUTIVE_FAILURES

    model.fail_model_calls = False
    before = len(model.model_calls)
    assert run_main(*RUN, "--stage", "verify") == EXIT_SUCCESS
    assert model.model_calls[before:] == []

    after_key = KeyPath(("after",)).report_key()
    report = workspace.read_json("result/sample.json/run_report.json")
    verification = report["files"]["sample.json"][after_key]["verification"]
    assert verification["status"] == "verify_skipped"
    assert verification["reason"] == LEAF_SKIP_REASON_TRANSLATION_MISSING
    final = workspace.read_json(workspace.result("final"))
    assert final["after"] == "Another leaf."


def test_mixed_manifest_sidecar_does_not_poison_draft_verify(project, model, run_main):
    """
    Sidecar merge for file A must not mark draft-file B leaves translation_missing.

    Mixed manifest: first entry verify-from-translated (loads sidecar), second
    entry verify-from-draft (no sidecar). Draft text must reach the editor.
    """
    project.write_json("project/menu/main.json", {"title": "Main menu"})
    project.write_json("project/dialogs/npc/guard.json", {"line": "Halt!"})
    project.write_json("project/drafts/guard.ru.json", {"line": "Стой!"})

    project.write_text("project/ui.toml", """
[[targets]]
original = "menu/main.json"
stage = "translate"
""")
    assert run_main("run", "--target", "project/ui.toml") == EXIT_SUCCESS

    project.write_text("project/ui.toml", """
[[targets]]
original = "menu/main.json"
stage = "verify"

[[targets]]
original = "dialogs/npc/guard.json"
draft = "drafts/guard.ru.json"
""")
    before = len(model.model_calls)
    assert run_main("run", "--target", "project/ui.toml", "--no-cache") == EXIT_SUCCESS

    verify_bodies = [
        payload["messages"][-1]["content"]
        for payload in model.model_calls[before:]
        if VERIFY_PROMPT in payload["messages"][-1]["content"]
    ]
    assert any("Стой!" in body for body in verify_bodies), (
        "draft leaf must be sent to the editor after a prior sidecar merge"
    )
    final_guard = project.read_json(
        project.result("final", "dialogs/npc/guard.json", target="ui.toml")
    )
    assert final_guard["line"] == "OK(Стой!)"


def test_verify_rejects_sidecar_v1_before_editor_and_final(workspace, model, run_main):
    """Schema v1 sidecars must fail verify before any editor call or final write."""
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    sentinel = {"ui": {"title": "DO-NOT-OVERWRITE"}}
    workspace.write_json(workspace.result("final"), sentinel)

    leaves_path = "result/sample.json/leaves/sample.json"
    workspace.write_json(leaves_path, {
        "schema_version": 1,
        "relative_path": "sample.json",
        "leaves": {
            "ui.title": {
                "translation": {
                    "status": "ok",
                    "cache_hit": False,
                    "degraded": False,
                    "source_hash": "abc",
                    "output_hash": "def",
                }
            }
        },
    })

    before = len(model.model_calls)
    assert run_main(*RUN, "--stage", "verify") != EXIT_SUCCESS
    assert model.model_calls[before:] == []
    assert workspace.read_json(workspace.result("final")) == sentinel
    log = workspace.log_text()
    assert "schema v1" in log
    assert "re-run translate" in log


def _drop_meta(data):
    return {key: value for key, value in data.items() if key != "meta"}


@pytest.mark.parametrize("mode", [(), ("--dry-run",)], ids=["real", "dry-run"])
@pytest.mark.parametrize(
    "mutate,fragment",
    [
        (lambda data: {**data, "extra": "new"}, "extra"),
        (_drop_meta, "meta"),
        (lambda data: {**data, "ui": {**data["ui"], "title": 7}}, "type mismatch"),
        (lambda data: {**data, "dialogues": []}, "array length"),
    ],
    ids=["added_key", "removed_key", "type_change", "array_length"],
)
def test_verify_rejects_stale_translated_structure(
        workspace, model, run_main, capsys, mode, mutate, fragment,
):
    """Structural drift between original and translated/ stops verify before final."""
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS

    sentinel = {"keep": "prior-final"}
    workspace.write_json(workspace.result("final"), sentinel)

    original = workspace.read_json("sample.json")
    workspace.write_json("sample.json", mutate(original))

    model.requests.clear()
    assert run_main(*RUN, "--stage", "verify", *mode) == EXIT_USAGE_ERROR
    assert model.requests == []
    assert workspace.read_json(workspace.result("final")) == sentinel
    combined = "".join(capsys.readouterr())
    assert "translated structure does not match original" in combined
    assert fragment in combined


def test_preview_reports_sidecar_failure(workspace, run_main):
    workspace.write_json(workspace.result("translated"), SAMPLE)
    workspace.write_json("result/sample.json/leaves/sample.json", {"schema_version": 1})
    assert run_main(*RUN, "--stage", "verify", "--dry-run", "--preview-prompts") != EXIT_SUCCESS


def test_manifest_ignores_unselected_program_context(workspace, run_main):
    workspace.write_text("context.toml", "invalid = true")
    workspace.write_text("selected.toml", "")
    workspace.write_text("job.toml", 'context = "selected.toml"\nstage = "translate"\n'
                         '[[targets]]\noriginal = "sample.json"\n')
    assert run_main("run", "--target", "job.toml", "--dry-run") == EXIT_SUCCESS


def test_exact_sidecar_map_reaches_preview_and_model(workspace, model, run_main, capsys):
    workspace.write_json("sample.json", {"a.b": "Hello", "a": {"b": "Hello"}})
    workspace.write_text("context.toml", """
[templates.role]
text = "Referent: {value}"
[[leaves]]
path = '["a.b"]'
slot = "gender"
template = "role"
value = "third-person feminine"
[[leaves]]
path = '["a","b"]'
slot = "gender"
text = "Speaker: masculine"
""")
    assert run_main(*RUN, "--stage", "translate", "--dry-run", "--preview-prompts") == EXIT_SUCCESS
    preview = capsys.readouterr().out
    assert "third-person feminine" in preview and "Speaker: masculine" in preview
    assert model.model_calls == []
    assert run_main(*RUN, "--stage", "translate") == EXIT_SUCCESS
    assert len(model.calls_with("Referent: third-person feminine")) == 1
    assert len(model.calls_with("Speaker: masculine")) == 1


def _progress(workspace) -> Path:
    return workspace.root / "cache" / PROGRESS_STATE_FILENAME


def test_heartbeat_updates_while_the_api_call_is_outstanding(workspace, model, run_main):
    workspace.write_configs(
        preflight__check_availability=False,
        heartbeat__interval_sec=1,
        heartbeat__interval=0,
    )
    workspace.write_json("one.json", {"title": "Hello"})
    path = _progress(workspace)
    observed = []

    def during(_count):
        first = json.loads(read_heartbeat_text(path))
        time.sleep(2.4)
        second = json.loads(read_heartbeat_text(path))
        observed.append((first, second))

    model.on_model_call = during
    assert run_main("run", "--target", "one.json", "--stage", "translate") == EXIT_SUCCESS

    first, second = observed[0]
    assert second["activity"] == "waiting_api"
    assert second["status"] == "running"
    assert first["progress"]["leaves_done"] == second["progress"]["leaves_done"]
    assert first["last_progress_at"] == second["last_progress_at"]
    assert first["updated_at"] != second["updated_at"]
    assert second["elapsed_sec"] >= first["elapsed_sec"]
    final_text = path.read_text(encoding="utf-8")
    final = json.loads(final_text)
    assert final["status"] == "completed"
    assert final["exit_code"] == EXIT_SUCCESS
    time.sleep(1.5)
    assert path.read_text(encoding="utf-8") == final_text


def test_heartbeat_updates_during_retry_backoff(workspace, model, run_main):
    workspace.write_configs(
        preflight__check_availability=False,
        heartbeat__interval_sec=1,
        heartbeat__interval=0,
        translation__api__max_retries=3,
        translation__api__retry_backoff_factor=3,
    )
    workspace.write_json("one.json", {"title": "Hello"})
    path = _progress(workspace)

    def release(count):
        # The current call is already counted. Two 500s, then a normal reply.
        if count >= 3:
            model.fail_model_calls = False

    model.fail_model_calls = True
    model.on_model_call = release
    samples = []
    stop = threading.Event()

    def poll():
        while not stop.wait(0.25):
            if path.exists():
                samples.append(json.loads(read_heartbeat_text(path)))

    watcher = threading.Thread(target=poll, daemon=True)
    watcher.start()
    try:
        assert run_main("run", "--target", "one.json", "--stage", "translate") == EXIT_SUCCESS
    finally:
        stop.set()
        watcher.join(timeout=5)
        assert not watcher.is_alive()

    waiting = [
        snap for snap in samples
        if snap["status"] == "running" and snap["activity"] == "waiting_api"
    ]
    assert len({snap["updated_at"] for snap in waiting}) >= 2
    assert {snap["progress"]["leaves_done"] for snap in waiting} == {0}
    assert {snap["last_progress_at"] for snap in waiting} == {None}
    final_text = path.read_text(encoding="utf-8")
    assert json.loads(final_text)["status"] == "completed"
    time.sleep(1.5)
    assert path.read_text(encoding="utf-8") == final_text


@pytest.mark.parametrize('failure_point', ['_report', '_write_preview'])
def test_unexpected_failure_finalizes_and_stops_heartbeat(
        workspace, model, run_main, monkeypatch, failure_point):
    workspace.write_configs(heartbeat__interval_sec=1, preflight__check_availability=False)

    def fail(*args):
        time.sleep(1.2)
        raise RuntimeError('controlled unexpected failure')

    monkeypatch.setattr(TargetRunner, failure_point, fail)
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERNAL_ERROR
    path = _progress(workspace)
    final = path.read_bytes()
    snapshot = json.loads(final)
    assert snapshot['status'] == 'completed'
    assert snapshot['exit_code'] == EXIT_INTERNAL_ERROR
    assert {'code': EXIT_INTERNAL_ERROR, 'reason': 'unexpected run failure'} in snapshot['problems']
    time.sleep(1.2)
    assert path.read_bytes() == final


def test_interruption_with_preview_exception_stops_heartbeat(workspace, model, run_main, monkeypatch):
    workspace.write_configs(heartbeat__interval_sec=1, preflight__check_availability=False)

    def interrupt(count):
        time.sleep(1.2)
        shutdown.signal_handler(signal.SIGINT, None)

    def fail_preview(*args):
        raise RuntimeError('controlled preview failure')

    model.on_model_call = interrupt
    monkeypatch.setattr(TargetRunner, '_write_preview', fail_preview)
    assert run_main(*RUN, '--stage', 'translate') == EXIT_INTERRUPTED
    path = _progress(workspace)
    final = path.read_bytes()
    snapshot = json.loads(final)
    assert snapshot['status'] == 'interrupted'
    assert snapshot['exit_code'] == EXIT_INTERRUPTED
    time.sleep(1.2)
    assert path.read_bytes() == final


@pytest.mark.parametrize('omitted_stage', ['translation', 'verification'])
def test_preflight_preserves_independent_omissions_for_the_same_endpoint(
        workspace, model, run_main, omitted_stage):
    workspace.write_configs(**{f'{omitted_stage}__sampling__omit_parameters': ['num_predict']})
    assert run_main(*RUN) == EXIT_SUCCESS
    probes = [body for body in model.requests if body['messages'][-1]['content'] == 'test']
    assert len(probes) == 2
    for body, stage in zip(probes, ('translation', 'verification')):
        assert ('num_predict' not in body['options']) == (stage == omitted_stage)


def test_heartbeat_keeps_the_terminal_snapshot_after_a_failed_run(workspace, model, run_main):
    workspace.write_configs(
        preflight__check_availability=False,
        heartbeat__interval_sec=1,
    )
    workspace.write_json("one.json", {"title": "Hello"})
    model.fail_model_calls = True

    code = run_main("run", "--target", "one.json", "--stage", "translate")

    assert code == EXIT_FAILURE_RATIO_EXCEEDED
    path = _progress(workspace)
    text = path.read_text(encoding="utf-8")
    snap = json.loads(text)
    assert snap["status"] == "completed"
    assert snap["exit_code"] == code
    time.sleep(1.5)
    assert path.read_text(encoding="utf-8") == text
