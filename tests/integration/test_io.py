# -*- coding: utf-8 -*-
"""
Integration tests for the file layer (llm_conductor/core/io.py) on tmp_path:
atomic write, retry, fallback save, safe_read_file/safe_write_file.
"""
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from llm_conductor.constants import BYTES_PER_MIB
from llm_conductor.core import io as io_module
from llm_conductor.core.io import FileOperations, safe_read_file, safe_write_file
from llm_conductor.exceptions import (
    FileDurabilityError,
    FileOperationError,
    RunInterrupted,
)
from llm_conductor.exceptions import TimeoutError as ConductorTimeoutError
from llm_conductor.utils import ThreadPoolTimeoutStrategy
from tests.support import RecordingLogger


@pytest.fixture
def file_ops():
    return FileOperations(logger=RecordingLogger())


def _temp_leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.endswith('.tmp')]


@pytest.mark.parametrize('failure', [OSError('disk full'), RunInterrupted('SIGINT')])
def test_binary_preparation_failure_preserves_destination_and_cleans_temp(tmp_path, file_ops, failure):
    destination = tmp_path / 'snapshot'
    destination.write_bytes(b'previous snapshot')

    def interrupted(temporary):
        with open(temporary, 'wb') as stream:
            stream.write(b'incomplete snapshot')
        raise failure

    with pytest.raises(type(failure)):
        file_ops.write_binary_atomic(str(destination), interrupted)
    assert destination.read_bytes() == b'previous snapshot'
    assert not _temp_leftovers(tmp_path)


def test_binary_sync_failure_does_not_publish_the_snapshot(tmp_path, file_ops, monkeypatch):
    destination = tmp_path / 'snapshot'
    destination.write_bytes(b'previous snapshot')

    def prepared(temporary):
        with open(temporary, 'wb') as stream:
            stream.write(b'complete but unsynced')

    def fail_sync(descriptor):
        raise OSError('fsync failed')

    monkeypatch.setattr(io_module.os, 'fsync', fail_sync)
    with pytest.raises(OSError, match='fsync failed'):
        file_ops.write_binary_atomic(str(destination), prepared)
    assert destination.read_bytes() == b'previous snapshot'
    assert not _temp_leftovers(tmp_path)


def test_binary_cleanup_failure_does_not_mask_interruption(tmp_path, file_ops, monkeypatch):
    destination = tmp_path / 'snapshot'
    destination.write_bytes(b'previous snapshot')

    def interrupt(temporary):
        raise RunInterrupted('SIGINT')

    def cannot_remove(path):
        raise PermissionError('temporary file is locked')

    with monkeypatch.context() as patch:
        patch.setattr(io_module.os, 'remove', cannot_remove)
        with pytest.raises(RunInterrupted):
            file_ops.write_binary_atomic(str(destination), interrupt)
    assert destination.read_bytes() == b'previous snapshot'
    assert file_ops.logger.contains('Could not remove temporary binary file', 'WARNING')


# ============================================================================
# FileOperations — atomic write
# ============================================================================

def test_json_roundtrip_keeps_cyrillic_unescaped(tmp_path, file_ops):
    target = tmp_path / "out.json"

    file_ops.write_json_atomic(str(target), {"greeting": "Привет", "n": [1, None]})

    assert file_ops.read_json(str(target)) == {"greeting": "Привет", "n": [1, None]}
    assert "Привет" in target.read_text(encoding="utf-8")     # ensure_ascii=False
    assert _temp_leftovers(tmp_path) == []


def test_atomic_write_replaces_existing_file(tmp_path, file_ops):
    target = tmp_path / "out.json"
    target.write_text('{"old": true}', encoding="utf-8")

    file_ops.write_json_atomic(str(target), {"new": True})

    assert json.loads(target.read_text(encoding="utf-8")) == {"new": True}


def test_failed_serialization_keeps_original_and_removes_temp_file(tmp_path, file_ops):
    target = tmp_path / "out.json"
    target.write_text('{"old": true}', encoding="utf-8")

    with pytest.raises(TypeError):
        file_ops.write_json_atomic(str(target), {"bad": object()})

    assert json.loads(target.read_text(encoding="utf-8")) == {"old": True}
    assert _temp_leftovers(tmp_path) == []


def test_text_roundtrip_is_byte_exact(tmp_path, file_ops):
    target = tmp_path / "llm.toml"
    content = "system = '''\nYou are a translator {0} <b>\n'''\n"

    file_ops.write_text_atomic(str(target), content)

    assert file_ops.read_text_with_retry(str(target)) == content


# ============================================================================
# FileOperations — retry
# ============================================================================

def _flaky(fail_times, error):
    """Stub for run_with_timeout: the first fail_times calls raise error."""
    state = {'calls': 0}

    def fake_run_with_timeout(func, timeout_seconds, operation_name="operation"):
        state['calls'] += 1
        if state['calls'] <= fail_times:
            raise error
        return func()

    return fake_run_with_timeout, state


def test_read_text_retries_transient_error_with_backoff(tmp_path, file_ops, monkeypatch, no_sleep):
    target = tmp_path / "llm.toml"
    target.write_text("ok", encoding="utf-8")
    fake, state = _flaky(2, PermissionError("locked by another process"))
    monkeypatch.setattr(io_module, 'run_with_timeout', fake)

    assert file_ops.read_text_with_retry(str(target)) == "ok"
    assert state['calls'] == 3
    assert no_sleep == [1.0, 2.0]


def test_write_json_with_retry_recovers_after_transient_error(tmp_path, file_ops, monkeypatch, no_sleep):
    target = tmp_path / "out.json"
    fake, _ = _flaky(1, PermissionError("locked"))
    monkeypatch.setattr(io_module, 'run_with_timeout', fake)

    assert file_ops.write_json_with_retry(str(target), {"a": 1}) is True
    assert json.loads(target.read_text(encoding="utf-8")) == {"a": 1}
    assert no_sleep == [1.0]


def test_write_json_with_retry_falls_back_to_next_encoding(tmp_path, file_ops, monkeypatch, no_sleep):
    used = []
    original = file_ops.write_json_atomic

    def picky_write(path, data, encoding='utf-8', **kwargs):
        used.append(encoding)
        if encoding == 'utf-8':
            raise UnicodeEncodeError('utf-8', 'x', 0, 1, 'test')
        original(path, data, encoding, **kwargs)

    monkeypatch.setattr(file_ops, 'write_json_atomic', picky_write)

    assert file_ops.write_json_with_retry(str(tmp_path / "out.json"), {"a": 1}) is True
    assert used == ['utf-8', 'utf-8-sig']
    assert no_sleep == []                      # encoding switch — no wait


def test_task51_missing_text_file_is_not_retried(tmp_path, file_ops, no_sleep):
    with pytest.raises(FileNotFoundError):
        file_ops.read_text_with_retry(str(tmp_path / "missing.toml"))

    assert no_sleep == []


def test_task51_missing_directory_fails_without_retries_or_encoding_loop(tmp_path, file_ops, no_sleep):
    """Permanent path errors must not burn retries or walk the encoding list."""
    assert file_ops.write_json_with_retry(str(tmp_path / "no_dir" / "out.json"), {"a": 1}) is False

    assert no_sleep == []


# ============================================================================
# safe_read_file
# ============================================================================

def test_safe_read_detects_mode_by_extension(tmp_path, file_ops):
    (tmp_path / "data.json").write_text('{"a": 1}', encoding="utf-8")
    (tmp_path / "llm.toml").write_text('a = 1', encoding="utf-8")

    assert safe_read_file(str(tmp_path / "data.json"), "data", file_ops) == {"a": 1}
    assert safe_read_file(str(tmp_path / "llm.toml"), "profile", file_ops) == "a = 1"


def test_safe_read_as_text_overrides_extension(tmp_path, file_ops):
    (tmp_path / "data.json").write_text('{"a": 1}', encoding="utf-8")

    assert safe_read_file(str(tmp_path / "data.json"), "data", file_ops, as_text=True) == '{"a": 1}'


@pytest.mark.parametrize("content, reason", [
    (None, "not found"),
    ("{broken", "invalid JSON"),
    (b"\xcf\xf0\xe8\xe2\xe5\xf2", "decoding error"),      # Cyrillic greeting bytes in cp1251
])
def test_safe_read_critical_failure_raises(tmp_path, file_ops, content, reason):
    path = tmp_path / "input.json"
    if isinstance(content, bytes):
        path.write_bytes(content)
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    logger = RecordingLogger()

    with pytest.raises(FileOperationError, match=reason):
        safe_read_file(str(path), "input data", file_ops, logger, critical=True)

    assert logger.contains(reason, level='ERROR')


def test_safe_read_non_critical_failure_returns_none_with_warning(tmp_path, file_ops):
    logger = RecordingLogger()

    result = safe_read_file(str(tmp_path / "glossary.json"), "glossary", file_ops, logger, critical=False)

    assert result is None
    assert logger.contains("Proceeding without glossary", level='WARNING')


# ============================================================================
# safe_write_file
# ============================================================================

def test_safe_write_dict_as_json_and_str_as_text(tmp_path, file_ops):
    assert safe_write_file(str(tmp_path / "a.json"), {"k": "в"}, "a", file_ops) is True
    assert safe_write_file(str(tmp_path / "b.toml"), "k = 'в'\n", "b", file_ops) is True

    assert json.loads((tmp_path / "a.json").read_text(encoding="utf-8")) == {"k": "в"}
    assert (tmp_path / "b.toml").read_text(encoding="utf-8") == "k = 'в'\n"


def _break_primary_write(monkeypatch, file_ops):
    monkeypatch.setattr(file_ops, 'write_json_with_retry', lambda *a, **kw: False)
    monkeypatch.setattr(file_ops, 'write_text_with_retry', lambda *a, **kw: False)


@pytest.mark.parametrize("data, suffix", [({"k": "v"}, "json"), ("raw text", "txt")])
def test_safe_write_failure_saves_fallback_and_raises(tmp_path, file_ops, monkeypatch, data, suffix):
    _break_primary_write(monkeypatch, file_ops)
    logger = RecordingLogger()

    with pytest.raises(FileOperationError):
        safe_write_file(str(tmp_path / "out"), data, "final output", file_ops, logger)

    fallbacks = list(tmp_path.glob(f"out.fallback_*.{suffix}"))
    assert len(fallbacks) == 1
    restored = fallbacks[0].read_text(encoding="utf-8")
    assert (json.loads(restored) if suffix == "json" else restored) == data
    assert logger.contains("Data saved to fallback file", level='WARNING')


def test_task52_successful_fallback_is_not_reported_as_data_loss(tmp_path, file_ops, monkeypatch):
    _break_primary_write(monkeypatch, file_ops)
    logger = RecordingLogger()

    with pytest.raises(FileOperationError, match="saved to"):
        safe_write_file(str(tmp_path / "out"), {"k": "v"}, "final output", file_ops, logger)

    assert not logger.contains("DATA MAY BE LOST")


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("as_text", [True, False])
def test_atomic_write_orders_flush_sync_replace_and_size(
        tmp_path, file_ops, monkeypatch, sync, existing, as_text):
    target = tmp_path / "out"
    if existing:
        target.write_text("old", encoding="utf-8")
    events = []
    sizes = []
    original_replace = os.replace

    def file_sync(fd):
        # Small payloads remain buffered without the explicit flush.
        assert os.fstat(fd).st_size > 0
        events.append("file_sync")

    def replace(source, destination):
        events.append("replace")
        original_replace(source, destination)

    def directory_sync(directory):
        assert target.is_file()
        events.append("directory_sync")

    def size_callback(size):
        assert size == target.stat().st_size
        events.append("size")
        sizes.append(size)

    monkeypatch.setattr(io_module.os, "fsync", file_sync)
    monkeypatch.setattr(io_module.os, "replace", replace)
    monkeypatch.setattr(io_module.os, "rename", Mock(side_effect=AssertionError("Use replace")))
    monkeypatch.setattr(file_ops, "_sync_parent_directory", directory_sync)
    if as_text:
        file_ops.write_text_atomic(str(target), "new\nЁж", sync=sync, on_written=size_callback)
        assert target.read_text(encoding="utf-8") == "new\nЁж"
    else:
        file_ops.write_json_atomic(str(target), {"new": "Ёж"}, sync=sync, on_written=size_callback)
        assert json.loads(target.read_text(encoding="utf-8")) == {"new": "Ёж"}
    assert events == (["file_sync", "replace", "directory_sync", "size"] if sync else ["replace", "size"])
    assert sizes == [target.stat().st_size]
    assert _temp_leftovers(tmp_path) == []


@pytest.mark.parametrize("failure", ["fsync", "replace"])
def test_failure_before_replacement_preserves_original(tmp_path, file_ops, monkeypatch, failure):
    target = tmp_path / "out.json"
    target.write_text('{"old": true}', encoding="utf-8")
    monkeypatch.setattr(io_module.os, failure, Mock(side_effect=OSError("write failed")))

    with pytest.raises(OSError, match="write failed"):
        file_ops.write_json_atomic(str(target), {"new": True})
    assert json.loads(target.read_text(encoding="utf-8")) == {"old": True}
    assert _temp_leftovers(tmp_path) == []


@pytest.mark.parametrize("as_text", [True, False])
def test_directory_sync_failure_reports_committed_file_without_retry_or_fallback(
        tmp_path, file_ops, monkeypatch, no_sleep, as_text):
    target = tmp_path / "out"
    target.write_text("old", encoding="utf-8")
    logger = RecordingLogger(is_debug_mode=True)
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(io_module.os, "replace", replace)
    monkeypatch.setattr(file_ops, "_sync_parent_directory", Mock(side_effect=OSError("directory sync failed")))
    data = "new" if as_text else {"new": True}

    with pytest.raises(FileDurabilityError, match="Replaced .*durability is not confirmed") as caught:
        safe_write_file(str(target), data, "output", file_ops, logger)
    assert isinstance(caught.value.__cause__, OSError)
    restored = target.read_text(encoding="utf-8")
    assert (restored if as_text else json.loads(restored)) == data
    assert replace.call_count == 1
    assert no_sleep == []
    assert list(tmp_path.glob("*.fallback_*")) == []
    assert _temp_leftovers(tmp_path) == []
    assert logger.contains("durability is not confirmed", level="ERROR")
    assert not logger.contains("Successfully wrote")


@pytest.mark.parametrize("sync", [True, False])
@pytest.mark.parametrize("as_text", [True, False])
def test_fallback_preserves_sync_policy_and_uses_atomic_replacement(
        tmp_path, file_ops, monkeypatch, sync, as_text):
    _break_primary_write(monkeypatch, file_ops)
    file_sync = Mock()
    directory_sync = Mock()
    monkeypatch.setattr(io_module.os, "fsync", file_sync)
    monkeypatch.setattr(file_ops, "_sync_parent_directory", directory_sync)
    data = "new" if as_text else {"new": True}

    with pytest.raises(FileOperationError, match="saved to"):
        safe_write_file(str(tmp_path / "out"), data, "output", file_ops, sync=sync)
    fallback, = tmp_path.glob("out.fallback_*")
    restored = fallback.read_text(encoding="utf-8")
    assert (restored if as_text else json.loads(restored)) == data
    assert file_sync.call_count == int(sync)
    assert directory_sync.call_count == int(sync)
    assert _temp_leftovers(tmp_path) == []


def test_fallback_directory_sync_failure_is_not_reported_as_missing_data(tmp_path, file_ops, monkeypatch):
    _break_primary_write(monkeypatch, file_ops)
    logger = RecordingLogger()
    monkeypatch.setattr(file_ops, "_sync_parent_directory", Mock(side_effect=OSError("sync failed")))
    with pytest.raises(FileDurabilityError, match="fallback_.*durability is not confirmed"):
        safe_write_file(str(tmp_path / "out"), {"new": True}, "output", file_ops, logger)
    fallback, = tmp_path.glob("out.fallback_*")
    assert json.loads(fallback.read_text()) == {"new": True}
    assert not logger.contains("DATA MAY BE LOST")


@pytest.mark.parametrize("kind", ["nested", "indentation"])
def test_large_json_warning_uses_serialized_file_size_once(tmp_path, monkeypatch, kind):
    data = {"nested": {"text": "Ж" * BYTES_PER_MIB}} if kind == "nested" else {
        str(i): "" for i in range(70_000)
    }
    if kind == "indentation":
        assert len(json.dumps(data).encode("utf-8")) < BYTES_PER_MIB
    logger = RecordingLogger(is_debug_mode=True)
    file_ops = FileOperations(large_file_threshold_mb=1)
    dump = Mock(wraps=json.dump)
    monkeypatch.setattr(io_module.json, "dump", dump)
    monkeypatch.setattr(io_module.json, "dumps", Mock(side_effect=AssertionError("Do not serialize twice")))
    target = tmp_path / "large.json"

    assert safe_write_file(str(target), data, "nested output", file_ops, logger)
    assert target.stat().st_size > BYTES_PER_MIB
    assert dump.call_count == 1
    expected_size = f"{target.stat().st_size / BYTES_PER_MIB:.2f} MB"
    assert logger.contains(f"nested output is {expected_size}", level="WARNING")
    assert logger.contains(f"Wrote nested output: {expected_size}", level="DEBUG")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1251"])
def test_size_callback_includes_encoding_bom_and_native_newlines(tmp_path, file_ops, encoding):
    target = tmp_path / "text"
    sizes = []
    file_ops.write_text_atomic(str(target), "Ёж\n", encoding, on_written=sizes.append)
    assert sizes == [len(target.read_bytes())]


def test_size_diagnostic_failure_does_not_retry_committed_file(tmp_path, file_ops, monkeypatch, no_sleep):
    target = tmp_path / "out.json"
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(io_module.os, "replace", replace)
    callback = Mock(side_effect=OSError("diagnostics failed"))

    assert file_ops.write_json_with_retry(str(target), {"new": True}, on_written=callback)
    assert json.loads(target.read_text()) == {"new": True}
    assert replace.call_count == 1
    assert callback.call_count == 1
    assert no_sleep == []
    assert file_ops.logger.contains("Size diagnostics failed", level="WARNING")


def test_timed_out_preparation_cannot_replace_a_newer_file(tmp_path, file_ops, monkeypatch):
    target = tmp_path / 'state'
    target.write_text('initial', encoding='utf-8')
    release = threading.Event()
    finished = threading.Event()

    def timed(func, *args):
        def worker():
            try:
                return func()
            finally:
                finished.set()
        return ThreadPoolTimeoutStrategy().run(worker, 0.05)

    def delayed_write(stream):
        assert release.wait(5)
        stream.write('stale')

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(io_module, 'run_with_timeout', timed)
            with pytest.raises(ConductorTimeoutError):
                file_ops._write_atomic(str(target), 'utf-8', delayed_write, sync=False)
        file_ops.write_text_atomic(str(target), 'terminal', sync=False)
        release.set()
        assert finished.wait(5)
        assert target.read_text(encoding='utf-8') == 'terminal'
        assert _temp_leftovers(tmp_path) == []
    finally:
        release.set()
        assert finished.wait(5)


@pytest.mark.parametrize('exists', [False, True])
def test_timed_out_worker_cannot_publish_without_a_competing_writer(tmp_path, file_ops, monkeypatch, exists):
    target = tmp_path / 'state'
    if exists:
        file_ops.write_text_atomic(str(target), 'original', sync=False)
    prepared = threading.Event()
    release = threading.Event()
    workers = []
    published = Mock()

    def before_commit():
        prepared.set()
        assert release.wait(5)

    def deadline(func, *args):
        workers.append(pool.submit(func))
        assert prepared.wait(5)
        raise ConductorTimeoutError('deadline during preparation')

    # Keep the destination unchanged so the external-change check cannot mask
    # a missing cancellation check at the publication boundary.
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(io_module, 'run_with_timeout', deadline)
        try:
            with pytest.raises(ConductorTimeoutError, match='deadline during preparation'):
                file_ops._write_atomic(str(target), 'utf-8', lambda stream: stream.write('late'), sync=False,
                                       before_commit=before_commit, on_written=published)
        finally:
            release.set()
        worker, = workers
        worker.result(timeout=5)
    if exists:
        assert target.read_bytes() == b'original'
    else:
        assert not target.exists()
    published.assert_not_called()
    assert _temp_leftovers(tmp_path) == []


def test_timeout_waits_for_a_replacement_already_in_progress(tmp_path, file_ops, monkeypatch):
    target = tmp_path / 'state'
    replacing = threading.Event()
    timeout = threading.Event()
    release = threading.Event()
    returned = threading.Event()
    errors = []
    real_replace = io_module.os.replace

    def delayed_replace(src, dst):
        replacing.set()
        assert release.wait(5)
        real_replace(src, dst)

    def timed(func, *args):
        try:
            return ThreadPoolTimeoutStrategy().run(func, 0.05)
        except ConductorTimeoutError:
            timeout.set()
            raise

    def write():
        try:
            file_ops.write_text_atomic(str(target), 'running', sync=False)
        except ConductorTimeoutError as exc:
            errors.append(exc)
        finally:
            returned.set()

    monkeypatch.setattr(io_module.os, 'replace', delayed_replace)
    monkeypatch.setattr(io_module, 'run_with_timeout', timed)
    caller = threading.Thread(target=write)
    caller.start()
    try:
        assert replacing.wait(5)
        assert timeout.wait(5)
        assert not returned.wait(0.05)
        release.set()
        caller.join(timeout=5)
        assert not caller.is_alive()
        assert len(errors) == 1 and isinstance(errors[0], ConductorTimeoutError)
        file_ops.write_text_atomic(str(target), 'completed', sync=False)
        assert target.read_text(encoding='utf-8') == 'completed'
        assert _temp_leftovers(tmp_path) == []
    finally:
        release.set()
        caller.join(timeout=5)
