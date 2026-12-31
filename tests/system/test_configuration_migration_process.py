"""Terminate the native migrator at real publication boundaries and reopen it."""
import os
import signal
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.cli.migration_work import WorkEffects
from llm_conductor.core.access import platform, require_private
from llm_conductor.core.io import FileOperations

ROOT = Path(__file__).resolve().parents[2]
IO = FileOperations()
SECRET = 'private-process-marker'
MODEL = f"""[translation.api]
key = "{SECRET}-fallback"
key_env = "LLMC_PROCESS_TEST"
[translation.prompts]
style = "Style {SECRET} {{GLOSSARY}}"
strict = "Strict {SECRET} {{GLOSSARY}}"
[verification.prompts]
edit = "Compare {{ORIGINAL_TEXT}}{{GLOSSARY}}"
"""
MANIFEST = """strict = true
[[targets]]
original = "input.json"
strict = false
[[targets]]
original = "second.json"
"""
CRASH = 91


class _EmptyWork:
    """Only configuration effects are needed in the disposable, empty work root."""

    def plan(self, jobs):
        request, = jobs
        assert [entry.branch for entry in request.entries] == ['style', 'strict']
        return (WorkEffects(request, ()),)


def _child(folder, step):
    config = folder / 'conductor.toml'
    manifest = folder / 'jobs/batch.toml'
    args = ['--config', str(config), 'migrate']
    if step in ('preview', 'recover', 'repeat'):
        return _dispatch_native([*args, '--dry-run'] if step == 'preview' else args)
    if step == 'late':
        return _dispatch_native([*args, '--job', str(manifest)], work_migration=_EmptyWork())
    save = FileOperations.write_json_atomic
    publish = FileOperations.protected_copy
    signalled = False

    def record(self, path, doc, **kwargs):
        if step == 'before_commit' and doc['state'] == 'COMMITTED':
            os._exit(CRASH)
        save(self, path, doc, **kwargs)
        if (step, doc['state']) in (('before_first', 'APPLYING'), ('after_commit', 'COMMITTED')):
            os._exit(CRASH)

    def copy(self, source, path, *args, **kwargs):
        nonlocal signalled
        if step == 'before_manifest' and Path(path) == manifest:
            os._exit(CRASH)
        publish(self, source, path, *args, **kwargs)
        if Path(path) == config:
            if step == 'after_conductor':
                os._exit(CRASH)
            if step in ('soft', 'forced') and not signalled:
                signalled = True
                signal.raise_signal(signal.SIGINT)
                if step == 'forced':
                    signal.raise_signal(signal.SIGINT)

    with patch.object(FileOperations, 'write_json_atomic', record), patch.object(FileOperations, 'protected_copy', copy):
        return _dispatch_native([*args, '--job', str(manifest)], work_migration=_EmptyWork())


def _invoke(root, step, expected):
    process = subprocess.run(
        [sys.executable, '-m', 'tests.system.test_configuration_migration_process', str(root), step],
        cwd=ROOT, timeout=60, check=False, capture_output=True,
        env={**os.environ, 'LLMC_PROCESS_TEST': SECRET + '-environment'},
    )
    output = process.stdout + process.stderr
    assert SECRET.encode() not in output
    assert process.returncode == expected, (step, output)
    return output


def _snapshot(paths):
    return {path: (IO.read_regular_bytes(str(path))[0], platform.capture(str(path))) for path in paths}


def test_late_strict_copy_reopens_in_independent_processes(tmp_path):
    jobs = tmp_path / 'jobs'
    jobs.mkdir()
    for path, data in ((tmp_path / 'conductor.toml', ''), (tmp_path / 'llm.toml', MODEL),
                       (jobs / 'batch.toml', MANIFEST), (jobs / 'input.json', '"One"'),
                       (jobs / 'second.json', '"Two"')):
        IO.write_text_atomic(str(path), data)
    _invoke(tmp_path, 'repeat', 0)
    _invoke(tmp_path, 'late', 0)
    require_private(str(jobs / 'profile.strict.toml'))
    installed = _snapshot(path for path in tmp_path.rglob('*') if path.is_file())
    assert b'no changes required' in _invoke(tmp_path, 'late', 0)
    assert _snapshot(path for path in tmp_path.rglob('*') if path.is_file()) == installed
    assert len(list((tmp_path / '.conductor-migrations').glob('*/journal.json'))) == 2


@pytest.mark.parametrize('step', [
    'before_first', 'after_conductor', 'before_manifest', 'before_commit', 'after_commit', 'soft', 'forced',
])
def test_configuration_restart_at_publication_boundary(tmp_path, step):
    jobs = tmp_path / 'jobs'
    jobs.mkdir()
    config = tmp_path / 'conductor.toml'
    manifest = jobs / 'batch.toml'
    originals = {config: '[validation]\nmax_length_slack=37\n', tmp_path / 'llm.toml': MODEL,
                 manifest: MANIFEST, jobs / 'input.json': f'"{SECRET}"', jobs / 'second.json': '{"b":"Two"}'}
    for path, data in originals.items():
        IO.write_text_atomic(str(path), data)
    initial = _snapshot(originals)
    profiles = (tmp_path / 'profile.toml', tmp_path / 'profile.strict.toml', jobs / 'profile.strict.toml')
    _invoke(tmp_path, step, 130 if step in ('soft', 'forced') else CRASH)
    journal, = (tmp_path / '.conductor-migrations').glob('*/journal.json')
    require_private(str(journal))
    document = IO.read_json(str(journal))
    assert document['state'] == {'soft': 'RESTORED', 'after_commit': 'COMMITTED'}.get(step, 'APPLYING')
    assert sum('source' in item['roles'] for item in document['archives']) == 3
    assert sum('recovery' in item['roles'] and 'source' in item['roles'] for item in document['archives']) == 2
    guards = list(tmp_path.rglob('*.migration.json'))
    if step != 'soft':
        assert len(guards) == len(document['guards']) > 0
        for guard in guards:
            require_private(str(guard))
        assert (config.read_bytes() != initial[config][0]) == (step != 'before_first')
        assert (manifest.read_bytes() != initial[manifest][0]) == (step in ('before_commit', 'after_commit'))
        for profile in profiles:
            assert profile.exists() == (step in ('before_manifest', 'before_commit', 'after_commit'))
            if profile.exists():
                require_private(str(profile))
        paths = [p for p in tmp_path.rglob('*') if p.is_file()]
        pending = _snapshot(paths)
        if step == 'after_commit':
            assert b'no changes required' in _invoke(tmp_path, 'repeat', 0)
            assert _snapshot((*originals, *profiles)) == {p: pending[p] for p in (*originals, *profiles)}
            assert tomllib.loads(manifest.read_text(encoding='utf-8'))['schema_version'] == 10
        else:
            assert b'Recovery required' in _invoke(tmp_path, 'preview', 2)
            assert _snapshot(p for p in tmp_path.rglob('*') if p.is_file()) == pending
            assert b'Run migrate again' in _invoke(tmp_path, 'recover', 2)
    if step != 'after_commit':
        assert _snapshot(originals) == initial
        assert not any(profile.exists() for profile in profiles)
    assert IO.read_json(str(journal))['state'] == ('COMMITTED' if step == 'after_commit' else 'RESTORED')
    assert not list(tmp_path.rglob('*.migration.json'))
    assert len(list(journal.parent.parent.glob('*/journal.json'))) == 1


if __name__ == '__main__':
    raise SystemExit(_child(Path(sys.argv[1]), sys.argv[2]))
