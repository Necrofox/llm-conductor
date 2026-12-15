# -*- coding: utf-8 -*-
"""
System tests through a real process: python llm-conductor.py ...

Only paths without network. They check what the in-process run replaces:
real interpreter exit codes, stdout/stderr, and an entry point started from
a foreign working directory. LLMC_CONFIG always points into the temporary
directory, so no test reads or writes configuration next to the repository's
entry point.
"""
import os
import subprocess
import sys
import tomllib

from llm_conductor.constants import (
    CONFIG_PATH_ENV_VAR,
    EXIT_CONFIG_ERROR,
    EXIT_TARGET_LOCKED,
    EXIT_USAGE_ERROR,
)
from llm_conductor.core.locking import FileLock
from tests.system.harness import ENTRY_POINT


def _run(tmp_path, *args, io_encoding='utf-8'):
    env = {**os.environ, "PYTHONIOENCODING": io_encoding,
           CONFIG_PATH_ENV_VAR: str(tmp_path / "conductor.toml")}
    return subprocess.run(
        [sys.executable, str(ENTRY_POINT), *args],
        cwd=tmp_path, capture_output=True, text=True, encoding=io_encoding, env=env, timeout=60,
        check=False,      # the exit code is what is being checked
    )


def test_init_writes_both_templates(tmp_path):
    result = _run(tmp_path, "init")

    assert result.returncode == 0, result.stderr
    assert f"Created {tmp_path / 'conductor.toml'}" in result.stdout
    llm = tomllib.loads((tmp_path / "llm.toml").read_text(encoding="utf-8"))
    assert llm["translation"]["api"]["type"] == "ollama"
    assert "# " in (tmp_path / "conductor.toml").read_text(encoding="utf-8")


def test_init_skips_files_that_already_exist(tmp_path):
    first = _run(tmp_path, "init")
    assert first.returncode == 0, first.stderr
    names = ("conductor.toml", "llm.toml", "context.toml")
    before = {name: (tmp_path / name).read_bytes() for name in names}

    result = _run(tmp_path, "init")

    assert result.returncode == 0, result.stderr
    assert "Refusing to overwrite" not in result.stderr
    for name, payload in before.items():
        assert (tmp_path / name).read_bytes() == payload
        assert f"Skipped {tmp_path / name} (already exists)" in result.stdout


def test_init_creates_a_missing_context_file_only(tmp_path):
    assert _run(tmp_path, "init").returncode == 0
    context = tmp_path / "context.toml"
    context.unlink()
    conductor = (tmp_path / "conductor.toml").read_bytes()
    llm = (tmp_path / "llm.toml").read_bytes()

    result = _run(tmp_path, "init")

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "conductor.toml").read_bytes() == conductor
    assert (tmp_path / "llm.toml").read_bytes() == llm
    assert context.is_file()
    assert f"Created {context}" in result.stdout
    assert f"Skipped {tmp_path / 'conductor.toml'}" in result.stdout


def test_check_rejects_an_unknown_context_key(tmp_path):
    _run(tmp_path, "init")
    profile = tmp_path / "llm.toml"
    profile.write_text(profile.read_text(encoding="utf-8").replace("<SOURCE_LANGUAGE>", "English").replace("<TARGET_LANGUAGE>", "Russian"), encoding="utf-8")
    catalog = tmp_path / "context.toml"
    catalog.write_text(catalog.read_text(encoding="utf-8") + "\nnope = true\n", encoding="utf-8")

    result = _run(tmp_path, "check")

    assert result.returncode == EXIT_CONFIG_ERROR
    assert "unknown key 'nope'" in result.stderr
    assert "Traceback" not in result.stderr


def test_check_accepts_configured_templates(tmp_path):
    _run(tmp_path, "init")
    profile = tmp_path / "llm.toml"
    profile.write_text(profile.read_text(encoding="utf-8").replace("<SOURCE_LANGUAGE>", "English").replace("<TARGET_LANGUAGE>", "Russian"), encoding="utf-8")

    result = _run(tmp_path, "check")

    assert result.returncode == 0, result.stderr
    assert "OK:" in result.stdout
    assert "SQLite" in result.stdout
    assert "--strict" not in _run(tmp_path, "run", "--help").stdout


def test_check_reports_a_misspelled_key(tmp_path):
    _run(tmp_path, "init")
    conductor = tmp_path / "conductor.toml"
    # Target [dedup]'s own "enabled" specifically, rather than the last
    # occurrence in the file - other sections ([validation]) have a setting
    # of the same name, and their relative order is not part of the contract.
    before_dedup, dedup_and_after = conductor.read_text(encoding="utf-8").split("[dedup]", 1)
    dedup_and_after = dedup_and_after.replace("enabled = true", "enabeld = true", 1)
    conductor.write_text(before_dedup + "[dedup]" + dedup_and_after, encoding="utf-8")

    result = _run(tmp_path, "check")

    assert result.returncode == EXIT_CONFIG_ERROR
    assert "unknown key 'enabeld' in [dedup] (did you mean 'enabled'?)" in result.stderr
    assert "conductor.toml" in result.stderr and "Traceback" not in result.stderr


def test_no_arguments_prints_help_and_fails(tmp_path):
    result = _run(tmp_path)

    assert result.returncode == EXIT_USAGE_ERROR
    assert "usage:" in result.stdout


def test_missing_config_fails_without_traceback(tmp_path):
    # Target must exist so resolution reaches conductor.toml (exit 3), not exit 2.
    (tmp_path / "input.json").write_text('{"a": "b"}', encoding="utf-8")
    result = _run(tmp_path, "run", "--target", "input.json")

    assert result.returncode == EXIT_CONFIG_ERROR
    assert "Error:" in result.stderr
    assert "Traceback" not in result.stderr


def test_help_lists_subcommands_and_run_flags(tmp_path):
    top = _run(tmp_path, "--help")
    run = _run(tmp_path, "run", "--help")

    assert top.returncode == run.returncode == 0
    for command in ("run", "init", "check", "export", "import"):
        assert command in top.stdout
    for flag in ("--target", "--stage", "--no-cache", "--dry-run", "--preview-prompts",
                 "--preview-path", "--preview-limit", "--preview-output",
                 "--llm-config", "--context", "--glossary", "--verb", "--result2target",
                 "--cache2target"):
        assert flag in run.stdout


def test_run_and_export_together_are_a_usage_error(tmp_path):
    combined = (
        ("run", "--target", "strings.json", "export", "--package", "review.json"),
        ("export", "--target", "strings.json", "--package", "review.json", "run"),
        ("run", "--target", "strings.json", "--package", "review.json"),
    )
    for args in combined:
        result = _run(tmp_path, *args)
        assert result.returncode == EXIT_USAGE_ERROR, result.stderr
        assert "usage" in result.stderr.lower() or "unrecognized" in result.stderr.lower()
        assert not (tmp_path / "review.json").exists()
        assert not (tmp_path / "strings.json").exists()


def test_version_flag_prints_package_version(tmp_path):
    from llm_conductor import __version__

    result = _run(tmp_path, "--version")

    assert result.returncode == 0
    # prog is fixed to "llm-conductor" (not argv0 basename / __main__.py).
    assert result.stdout.strip() == f"llm-conductor {__version__}"


def test_target_locked_by_another_process_exits_with_the_locked_code(tmp_path):
    """The lock is held by the pytest process; the run is a separate process."""
    _run(tmp_path, "init")
    profile = tmp_path / "llm.toml"
    profile.write_text(profile.read_text(encoding="utf-8").replace("<SOURCE_LANGUAGE>", "English").replace("<TARGET_LANGUAGE>", "Russian"), encoding="utf-8")
    target = tmp_path / "strings.json"
    target.write_text('{"a": "Hello"}', encoding="utf-8")

    with FileLock(str(target)):
        result = _run(tmp_path, "run", "--target", "strings.json")

    assert result.returncode == EXIT_TARGET_LOCKED, result.stdout + result.stderr
    assert f"{target} is locked by another command" in result.stdout
    (log,) = (tmp_path / "logs").glob("conductor_strings.json_*.log")
    assert "is locked by another command" in log.read_text(encoding="utf-8")
