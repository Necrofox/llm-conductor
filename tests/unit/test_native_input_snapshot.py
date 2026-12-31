"""Bounded exact file observations and guarded publication primitives."""
import os
import subprocess
import sys
from hashlib import sha256

import pytest

from llm_conductor.core.input_snapshot import read_input_snapshot
from llm_conductor.core.io import FileOperations
from llm_conductor.core.native_identity import domain_digest, freeze_json, thaw_json
from llm_conductor.exceptions import TargetError
from llm_conductor.l10n.native_request import string_leaves


def test_regular_read_observes_exact_bytes_and_identity(tmp_path):
    path = tmp_path / 'input.json'
    data = b'{"x":"Text"}\r\n'
    path.write_bytes(data)
    snapshot = read_input_snapshot(str(path), FileOperations())
    assert snapshot.data == data and snapshot.stamp.digest == sha256(data).hexdigest()
    assert snapshot.stamp.identity == (path.stat().st_dev, path.stat().st_ino)


def test_native_read_retries_under_configured_deadline(tmp_path, monkeypatch):
    path = tmp_path / 'input.json'
    path.write_bytes(b'{}')
    calls = []

    def timed_read(read, timeout, name):
        calls.append((timeout, name))
        if len(calls) < 3:
            raise TimeoutError('synthetic IO deadline')
        return read()

    monkeypatch.setattr('llm_conductor.core.io.run_with_timeout', timed_read)
    data, _ = FileOperations(timeout=7).read_regular_bytes(str(path), retry_delay=0)
    assert data == b'{}'
    assert [timeout for timeout, _ in calls] == [7, 7, 7]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX FIFO')
def test_fifo_input_cannot_block_native_read(tmp_path):
    path = tmp_path / 'input.fifo'
    os.mkfifo(path)
    result = subprocess.run([sys.executable, '-c',
                             ('import sys; from llm_conductor.core.io import FileOperations; '
                              'FileOperations(timeout=1).read_regular_bytes(sys.argv[1])'), str(path)],
                            capture_output=True, timeout=5, check=False)
    assert result.returncode != 0 and b'Expected a regular file' in result.stderr
    with pytest.raises(TargetError, match='regular file'):
        read_input_snapshot(str(path), FileOperations(timeout=1))


def test_guarded_write_handles_parent_rename_after_temporary_file_is_staged(tmp_path):
    parent = tmp_path / 'output'
    target = parent / 'preview.jsonl'
    moved = tmp_path / 'moved'
    parent.mkdir()

    def rename_parent():
        parent.rename(moved)

    if os.name == 'nt':
        # The verified directory handle denies deletion/rename while pinned.
        def check_rename():
            with pytest.raises(OSError):
                rename_parent()

        FileOperations().write_guarded_text_atomic(str(target), 'new', lambda path: None, before_commit=check_rename)
        assert target.read_text(encoding='utf-8') == 'new' and not moved.exists()
    else:
        # POSIX permits renaming an open directory. The descriptor keeps
        # temporary-file cleanup inside it and verification refuses commit.
        with pytest.raises(OSError, match='Output directory changed'):
            FileOperations().write_guarded_text_atomic(str(target), 'new', lambda path: None, before_commit=rename_parent)
        assert moved.is_dir() and not list(moved.iterdir()) and not target.exists()


def test_deep_native_snapshot_preserves_string_leaf_and_digest():
    source = 'Leaf'
    for _ in range(600):
        source = [source]
    frozen = freeze_json(source)
    detached = thaw_json(frozen)
    assert domain_digest('source', detached) == domain_digest('source', source)
    (path, text), = string_leaves(detached)
    assert path.segments == (0,) * 600 and text == 'Leaf'
