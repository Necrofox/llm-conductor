"""Crash at durable boundaries and reopen the selection in fresh processes."""
import os
import signal
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from llm_conductor.cli.main import _dispatch_native
from llm_conductor.core.io import FileOperations
from llm_conductor.core.locking import FileLock
from llm_conductor.core.migration_recovery import recover
from llm_conductor.core.native_migration import apply
from llm_conductor.core.native_migration_types import (
    FileProof,
    PlannedFile,
    VerifiedMigrationPlan,
)

ROOT = Path(__file__).resolve().parents[2]


def _child(root, step):
    io = FileOperations()
    paths = [root / 'profile', root / 'cache' / 'file.json']
    args = ['--config', str(root / 'conductor.toml'), 'migrate']
    if step in ('preview', 'recover'):
        assert _dispatch_native(args + (['--dry-run'] if step == 'preview' else [])) == 2
        return
    if step == 'cleanup':
        assert recover(str(root), io).code == 0
        return
    if step == 'restoring':
        def stop():
            if paths[1].read_bytes() == b'original':
                os._exit(92)

        recover(str(root), io, checkpoint=stop)
        raise AssertionError(step)

    write = FileOperations.write_json_atomic

    def save(instance, path, doc, **kwargs):
        write(instance, path, doc, **kwargs)
        if step == 'committed' and doc['state'] == 'COMMITTED':
            os._exit(93)
        if step == 'interrupt' and doc['state'] == 'RESTORING':
            signal.raise_signal(signal.SIGINT)

    def checkpoint():
        if step == 'applying' and paths[1].read_bytes() == b'new':
            os._exit(91)

    with patch.object(FileOperations, 'write_json_atomic', save):
        if step == 'interrupt':
            previous = signal.getsignal(signal.SIGINT)
            assert _dispatch_native(args) == 130
            assert signal.getsignal(signal.SIGINT) == previous
            return
        files = tuple(PlannedFile(FileProof.read(str(p), io), kind, 'replace', b'new')
                      for p, kind in zip(paths, ('profile', 'cache')))
        if step == 'locked':
            files = tuple(reversed(files))
        result = apply(VerifiedMigrationPlan(str(root), files), io, checkpoint=checkpoint)
        assert step == 'locked' and result.code == 7, result


def test_restart_between_physical_effects_and_after_commit(tmp_path):
    io = FileOperations()
    io.closed_directory(str(tmp_path / 'cache'))
    paths = [tmp_path / 'profile', tmp_path / 'cache' / 'file.json']
    for path in paths:
        io.write_text_atomic(str(path), 'original')

    def invoke(step, expected=0):
        process = subprocess.run(
            [sys.executable, '-m', 'tests.system.test_native_recovery_process', str(tmp_path), step],
            cwd=ROOT, timeout=60, check=False, capture_output=True,
        )
        assert process.returncode == expected, (step, process.stdout, process.stderr)

    with FileLock(str(tmp_path / 'cache' / '.llmc.lock'), create=True):
        invoke('locked')
    assert all(p.read_bytes() == b'original' for p in paths)
    invoke('applying', 91)
    assert all(p.read_bytes() == b'new' for p in paths)
    invoke('preview')
    invoke('interrupt')
    assert all(p.read_bytes() == b'new' for p in paths)
    invoke('restoring', 92)
    assert [p.read_bytes() for p in paths] == [b'new', b'original']
    invoke('recover')
    assert all(p.read_bytes() == b'original' for p in paths)
    assert not list(tmp_path.rglob('*.migration.json'))
    invoke('committed', 93)
    assert len(list(tmp_path.rglob('*.migration.json'))) == 2
    invoke('cleanup')
    assert all(p.read_bytes() == b'new' for p in paths)
    assert not list(tmp_path.rglob('*.migration.json'))


if __name__ == '__main__':
    _child(Path(sys.argv[1]), sys.argv[2])
