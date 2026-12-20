"""Exercise mutation classification with real, isolated pytest subprocesses."""
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def runner():
    # Mutation copies deliberately omit tools; meta tests are deselected there.
    path = Path(__file__).resolve().parents[2] / "tools" / "mutation_check.py"
    spec = importlib.util.spec_from_file_location("mutation_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_mutation_anchors_match_exactly_once(runner):
    invalid = [
        (name, relative, (runner.REPO / relative).read_text(encoding='utf-8').count(old))
        for name, relative, old, *_ in runner.MUTANTS
        if (runner.REPO / relative).read_text(encoding='utf-8').count(old) != 1
    ]
    assert invalid == []


@pytest.mark.parametrize('priority, related_paths', [
    ('api_client', ['tests/integration/test_http_wait.py', 'tests/integration/test_api_call.py',
                    'tests/system/test_api_clients.py']),
    ('request_identity', ['tests/integration/test_cache_manager.py', 'tests/unit/test_cache_memory.py',
                          'tests/system/test_resume.py', 'tests/system/test_publication.py']),
    ('io', ['tests/unit/test_io_sync.py', 'tests/integration/test_io.py', 'tests/unit/test_native_input_snapshot.py',
            'tests/integration/test_native_configuration_cli.py', 'tests/integration/test_native_prompt_cli.py']),
    ('native_request', ['tests/unit/test_native_request.py', 'tests/integration/test_native_request_replay.py',
                        'tests/integration/test_native_prompt_cli.py']),
])
def test_priority_aliases_reorder_but_do_not_drop_or_duplicate_tests(
        runner, tmp_path, monkeypatch, priority, related_paths):
    paths = ['tests/unit/test_other.py', 'tests/system/test_api_clients.py',
             'tests/integration/test_api_call.py', 'tests/integration/test_http_wait.py']
    paths = list(dict.fromkeys([*paths, *related_paths]))
    for relative in paths:
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('def test_example(): pass\n', encoding='utf-8')
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, '', '')

    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner._run_pytest(tmp_path, priority=priority)[0] == 'SURVIVED'
    selected = [item for item in commands[0] if item.endswith('.py')]
    assert sorted(selected) == sorted(paths)
    assert selected[:len(related_paths)] == related_paths


def test_contract_mutations_select_independent_meta_suite(runner, tmp_path, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, '', '')

    monkeypatch.setattr(runner.subprocess, 'run', run)
    assert runner._run_pytest(tmp_path, priority='v10_contracts')[0] == 'SURVIVED'
    command, = commands
    assert [item for item in command if item.endswith('.py')] == ['tests/meta/test_v10_contracts.py']
    assert command[command.index('-m', 3) + 1] == 'not live'


def test_restored_same_size_source_does_not_reuse_mutated_bytecode(runner, tmp_path, monkeypatch):
    source = tmp_path / 'subject.py'
    fixed_timestamp = 1_700_000_000
    original_write = Path.write_text

    def write(path, *args, **kwargs):
        result = original_write(path, *args, **kwargs)
        if path == source:
            os.utime(path, (fixed_timestamp, fixed_timestamp))
        return result

    monkeypatch.setattr(Path, 'write_text', write)
    source.write_text('VALUE = 1\n', encoding='utf-8')
    (tmp_path / 'pytest.ini').write_text('[pytest]\npythonpath = .\n', encoding='utf-8')
    (tmp_path / 'test_probe.py').write_text(
        'import subject\ndef test_value():\n    assert subject.VALUE == 1\n', encoding='utf-8')
    assert runner._run_mutant(tmp_path, 'subject.py', 'VALUE = 1', 'VALUE = 2')[0] == 'KILLED'
    assert runner._run_pytest(tmp_path)[0] == 'SURVIVED'


@pytest.mark.parametrize(("test_source", "expected"), [
    ("import subject\ndef test_value():\n    assert subject.VALUE == 1\n", "KILLED"),
    ("import subject\ndef test_value():\n    assert subject.VALUE > 0\n", "SURVIVED"),
    ("import missing_synthetic_dependency\n", "HARNESS_ERROR"),
    ("def test_import():\n    import missing_synthetic_dependency\n", "HARNESS_ERROR"),
    (("import pytest\n@pytest.fixture\ndef broken():\n    raise RuntimeError('broken setup')\n"
     "def test_setup(broken):\n    assert False\n"), "HARNESS_ERROR"),
    ("", "HARNESS_ERROR"),
])
def test_real_pytest_outcome(runner, tmp_path, test_source, expected):
    source = tmp_path / "subject.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = .\n", encoding="utf-8")
    (tmp_path / "test_probe.py").write_text(test_source, encoding="utf-8")
    status, detail = runner._run_mutant(tmp_path, "subject.py", "VALUE = 1", "VALUE = 2")
    assert status == expected
    if expected != "SURVIVED":
        assert detail
    assert source.read_text(encoding="utf-8") == "VALUE = 1\n"


@pytest.mark.parametrize("failure", [subprocess.TimeoutExpired("pytest", 300), OSError("cannot launch pytest")])
def test_runner_failure_restores_source(runner, tmp_path, monkeypatch, failure):
    source = tmp_path / "subject.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")

    def fail(*args, **kwargs):
        raise failure

    monkeypatch.setattr(runner.subprocess, "run", fail)
    status, detail = runner._run_mutant(tmp_path, "subject.py", "VALUE = 1", "VALUE = 2")
    assert status == "HARNESS_ERROR"
    assert detail
    assert source.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_harness_failure_fails_summary_even_for_equivalent_mutant(runner, monkeypatch, capsys):
    monkeypatch.setattr(runner, "MUTANTS", [("example", "subject.py", "old", "new", "synthetic", True)])
    monkeypatch.setattr(runner, "_prepare_copy", lambda work: None)
    monkeypatch.setattr(runner, "_run_pytest", lambda work: ("SURVIVED", ""))
    monkeypatch.setattr(runner, "_run_mutant", lambda *args: ("HARNESS_ERROR", "collection failed"))
    assert runner.main(set()) == 1
    output = capsys.readouterr().out
    assert "HARNESS_ERROR" in output
    assert "0/1" in output


@pytest.mark.parametrize("report_text", [None, "not XML", "<testsuites><testsuite/></testsuites>"])
def test_missing_or_invalid_verdict_is_not_a_kill(runner, tmp_path, monkeypatch, report_text):
    source = tmp_path / "subject.py"
    source.write_text("VALUE = 1\n", encoding="utf-8")

    def run(command, **kwargs):
        if report_text is not None:
            Path(command[-1]).write_text(report_text, encoding="utf-8")
        return subprocess.CompletedProcess(command, 1, "synthetic runner error", "diagnostic")

    monkeypatch.setattr(runner.subprocess, "run", run)
    status, detail = runner._run_mutant(tmp_path, "subject.py", "VALUE = 1", "VALUE = 2")
    assert status == "HARNESS_ERROR"
    assert "diagnostic" in detail
    assert source.read_text(encoding="utf-8") == "VALUE = 1\n"


def test_failing_baseline_prevents_false_kills(runner, monkeypatch, capsys):
    monkeypatch.setattr(runner, "_prepare_copy", lambda work: None)
    monkeypatch.setattr(runner, "_run_pytest", lambda work: ("KILLED", "unrelated assertion"))

    def must_not_run(*args):
        raise AssertionError("Mutations must not run after a baseline failure")

    monkeypatch.setattr(runner, "_run_mutant", must_not_run)
    assert runner.main(set()) == 1
    assert "HARNESS_ERROR baseline" in capsys.readouterr().out
