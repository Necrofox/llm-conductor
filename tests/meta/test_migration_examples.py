"""Run the documented internal v10 examples on isolated released files."""
import os
import re
import shlex
import tomllib
from pathlib import Path

import pytest

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.cli.migration_work import WorkEffects
from llm_conductor.core.access import platform
from llm_conductor.core.io import FileOperations

ROOT = Path(__file__).resolve().parents[2]
IO = FileOperations()
MODEL = """[translation.prompts]
style = "Style {GLOSSARY}"
strict = "Strict {GLOSSARY}"
[verification.prompts]
edit = "Verify {ORIGINAL_TEXT}{GLOSSARY}"
"""


def _section(name, title):
    text = (ROOT / 'doc' / name).read_text(encoding='utf-8')
    return text.split(title + '\n', 1)[1].split('\n##', 1)[0]


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('LLMC_CONFIG', str(tmp_path / 'conductor.toml'))
    IO.write_text_atomic('conductor.toml', '')
    IO.write_text_atomic('llm.toml', MODEL)
    IO.write_text_atomic('one.json', '{"line":"Hello"}')
    return tmp_path


def test_cli_sequence(project, capsys):
    section = _section('cli.md', '### Migration arguments for the v10 target contract')
    commands = section.split('```text\n', 1)[1].split('```', 1)[0].strip().splitlines()
    expected = [(0, 'Planned create profile'), (0, 'Migration: committed'), (0, 'no changes required'),
                (2, 'Work migration is unavailable')]
    for command, (code, marker) in zip(commands, expected, strict=True):
        assert _dispatch_native(shlex.split(command)) == code
        out, err = capsys.readouterr()
        assert marker in out + err
    assert len(list(project.glob('.conductor-migrations/*/journal.json'))) == 1
    assert not (project / 'result').exists()


def test_released_and_native_manifest_examples(project):
    section = _section('migration.md', '### A mixed manifest in a subdirectory')
    original, target = re.findall(r'```toml\n(.*?)```', section, re.DOTALL)
    (project / 'jobs/drafts').mkdir(parents=True)
    IO.write_text_atomic('jobs/batch.toml', original)
    for name in ('one', 'two', 'three', 'drafts/three'):
        IO.write_text_atomic(f'jobs/{name}.json', '{"line":"Original"}')

    class EmptyWork:
        def plan(self, jobs):
            request, = jobs
            return (WorkEffects(request, ()),)

    assert _dispatch_native(['migrate', '--job', 'jobs/batch.toml'], work_migration=EmptyWork()) == 0
    installed = tomllib.loads(IO.read_text_with_retry('jobs/batch.toml'))
    assert installed == tomllib.loads(target)


def test_documented_literal_prompt_after_conversion(project):
    section = _section('prompts.md', '### How a released prompt carries over')
    old, new = re.findall(r'```toml\n(.*?)```', section, re.DOTALL)
    IO.write_text_atomic('other.toml', old + '\n[verification.prompts]\nuser="Check {ORIGINAL_TEXT}{GLOSSARY}"')
    IO.write_text_atomic('rules.toml', '')
    assert _dispatch_native(['migrate', '--profile', 'other.toml', '--context', 'rules.toml']) == 0
    installed = tomllib.loads(IO.read_text_with_retry('other.toml'))
    assert installed['transform']['prompts']['user'] == tomllib.loads(new)['transform']['prompts']['user']
    assert (project / 'llm.toml').read_text(encoding='utf-8') == MODEL


@pytest.mark.parametrize('policy', ['mixed', 'shared'])
def test_operator_probe_with_real_access_descriptors(tmp_path, policy):
    # Only the operator half runs here. The second account is exercised by the Linux CI job.
    from tools.check_migration_access import _configuration

    _configuration(tmp_path, 'seed', IO)
    paths = ['llm.toml', 'shared.toml']
    if policy == 'shared':
        paths.append('conductor.toml')
    for name in paths:
        path = tmp_path / name
        if os.name == 'nt':
            access = platform.capture(str(path))
            sid = platform.account()
            platform.apply(str(path), dict(access, dacl_sddl=f'D:P(A;;FA;;;{sid})(A;;FR;;;{sid})'))
        else:
            path.chmod(0o640)
    _configuration(tmp_path, f'convert-{policy}', IO)
    assert (tmp_path / 'profile.toml').exists() == (policy == 'mixed')
    assert ('schema_version' in tomllib.loads(IO.read_text_with_retry(str(tmp_path / 'shared.toml')))) == (
        policy == 'shared')
