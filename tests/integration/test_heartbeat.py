"""Heartbeat publication, IO isolation and shutdown without inference."""
import builtins
import copy
import io
import json
import threading
from pathlib import Path

import pytest

from llm_conductor.cli import heartbeat as heartbeat_module
from llm_conductor.cli.exit_status import ExitRecord
from llm_conductor.cli.glossary import GlossarySource
from llm_conductor.cli.heartbeat import HeartbeatWriter
from llm_conductor.cli.targets import RunTarget, TargetEntry
from llm_conductor.constants import (
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    HEARTBEAT_ACTIVITY_WAITING_API,
    HEARTBEAT_STATUS_COMPLETED,
    HEARTBEAT_STATUS_INTERRUPTED,
    OPERATION_TRANSLATION,
    STOP_WAIT_CURRENT_RESPONSE,
)
from llm_conductor.core import shutdown
from llm_conductor.core.io import FileOperations
from llm_conductor.exceptions import FileOperationError
from tests.support import RecordingLogger, read_heartbeat_text


class Publications:
    """Observe complete publication attempts with bounded test waits."""

    def __init__(self):
        self.condition = threading.Condition()
        self.items = []
        self.threads = []
        self.before = lambda snapshot: None

    def write(self, path, text, description, file_ops, logger, *, sync):
        assert sync is False
        assert '\n' not in text
        snapshot = json.loads(text)
        self.before(snapshot)
        with self.condition:
            self.items.append(snapshot)
            self.threads.append(threading.current_thread())
            self.condition.notify_all()
        return True

    def wait(self, predicate):
        with self.condition:
            assert self.condition.wait_for(lambda: predicate(self.items), timeout=3)
            return copy.deepcopy(self.items[-1])


class ObservedWake:
    """Expose the worker entering its wait without sleeping in the test."""

    def __init__(self):
        self.event = threading.Event()
        self.condition = threading.Condition()
        self.delays = []

    def set(self):
        self.event.set()

    def clear(self):
        self.event.clear()

    def wait(self, delay):
        with self.condition:
            self.delays.append(delay)
            self.condition.notify_all()
        return self.event.wait(delay)

    def idle(self, count):
        with self.condition:
            assert self.condition.wait_for(lambda: len(self.delays) >= count, timeout=3)
            return self.delays[-1]


@pytest.fixture
def publications(monkeypatch):
    result = Publications()
    monkeypatch.setattr(heartbeat_module, 'safe_write_file', result.write)
    return result


@pytest.fixture
def make_writer(tmp_path):
    writers = []

    def make(*, seconds=0, names=('a.json', 'b.json')):
        entries = tuple(TargetEntry(str(tmp_path / name), name) for name in names)
        writer = HeartbeatWriter(
            cache_dir=str(tmp_path / 'cache'), file_ops=FileOperations(timeout=1),
            logger=RecordingLogger(), target=RunTarget(str(tmp_path / 'job.toml'), entries),
            profile_name='profile', stages=(OPERATION_TRANSLATION,),
            glossary=GlossarySource(terms={'Guild': 'Гильдия'}, path='glossary.json', origin='explicit'),
            interval_sec=seconds,
        )
        writers.append(writer)
        return writer

    yield make
    for writer in writers:
        writer.abort()
        if writer._thread is not None and writer._thread.ident is not None:
            writer._thread.join(timeout=3)
            assert not writer._thread.is_alive(), 'heartbeat thread leaked from test'


def settle(writer):
    with writer._changed:
        assert writer._changed.wait_for(
            lambda: writer._attempted >= writer._requested or writer._worker_done.is_set(), timeout=3,
        )


def finish(writer, **kwargs):
    completed = threading.Event()
    failures = []

    def finalize():
        try:
            writer.finalize(HEARTBEAT_STATUS_COMPLETED, EXIT_SUCCESS, **kwargs)
        except Exception as exc:  # noqa: BLE001 - return worker failures to the test thread
            failures.append(exc)
        finally:
            completed.set()

    thread = threading.Thread(target=finalize, daemon=True)
    thread.start()
    timely = completed.wait(3)
    if not timely:
        writer.abort()
    thread.join(timeout=3)
    assert timely, 'terminal publication did not complete'
    assert not failures
    assert writer.finalized
    assert not writer._thread.is_alive()


def test_initial_contract_and_idempotent_lifecycle(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    initial = publications.items[-1]
    assert initial['schema_version'] == 1
    assert initial['status'] == 'running' and initial['exit_code'] is None
    assert initial['profile'] == {'name': 'profile'}
    assert initial['target']['kind'] == 'manifest'
    assert initial['stages'] == ['translation']
    assert initial['glossary'] == {'origin': 'explicit', 'path': 'glossary.json', 'term_count': 1}
    assert initial['progress']['files_total'] == 2
    assert initial['stop'] is initial['last_progress_at'] is None
    writer.start()
    finish(writer)
    writer.finalize(HEARTBEAT_STATUS_INTERRUPTED, EXIT_INTERRUPTED)
    writer.start()
    assert len(publications.items) == 2
    assert publications.items[-1]['status'] == 'completed'
    assert set(publications.threads) == {writer._thread}


def test_event_only_normal_updates_do_not_publish(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    writer.on_file_start(TargetEntry('a.json', 'a.json'), 1)
    writer.begin_stage(OPERATION_TRANSLATION, 1000)
    for _ in range(1000):
        writer.note_leaf()
    writer.set_activity(HEARTBEAT_ACTIVITY_WAITING_API)
    assert writer._requested == writer._attempted == 1
    assert writer.leaf_progress() == ('a.json', OPERATION_TRANSLATION, 1000)
    writer.on_file_done('a.json', 'done')
    assert writer._requested == 1
    finish(writer)
    assert len(publications.items) == 2
    assert publications.items[-1]['files']['done'] == ['a.json']
    assert publications.items[-1]['last_progress_at'] is not None


def test_stop_publishes_latest_progress_and_survives_finalization(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    writer.on_file_start(TargetEntry('a.json', 'a.json'), 1)
    writer.begin_stage(OPERATION_TRANSLATION, 2)
    writer.note_leaf()
    writer.note_stop('SIGINT', STOP_WAIT_CURRENT_RESPONSE)
    settle(writer)
    snap = publications.items[-1]
    assert snap['progress']['percent'] == 25.0
    assert snap['progress']['leaves_done'] == 1
    assert snap['stop'] == {'accepted': True, 'signal': 'SIGINT', 'wait': 'current_response'}
    writer.note_stop('SIGINT', STOP_WAIT_CURRENT_RESPONSE)
    assert writer._requested == 2
    writer.mark_file_stop_logged()
    assert writer.leaf_progress() is None
    writer.finalize(HEARTBEAT_STATUS_INTERRUPTED, EXIT_INTERRUPTED)
    final = publications.items[-1]
    assert final['status'] == 'interrupted' and final['exit_code'] == EXIT_INTERRUPTED
    assert final['stop'] == snap['stop']
    assert final['progress']['leaves_done'] == 1


@pytest.mark.parametrize('outcome', ['failed', 'crashed', 'aborted'])
def test_failed_file_is_urgent_in_event_only_mode(make_writer, publications, outcome):
    writer = make_writer()
    writer.start()
    settle(writer)
    writer.on_file_start(TargetEntry('a.json', 'a.json'), 1)
    writer.on_file_done('a.json', outcome)
    settle(writer)
    snap = publications.items[-1]
    assert snap['files'] == {'done': [], 'failed': [{'path': 'a.json', 'status': outcome}], 'pending': ['b.json']}
    assert snap['progress']['percent'] == 50.0
    finish(writer)


def test_changed_problems_are_urgent(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    records = [ExitRecord(1, 'failure')]
    writer.set_problems(records)
    settle(writer)
    assert publications.items[-1]['problems'] == [{'code': 1, 'reason': 'failure'}]
    writer.set_problems(records)
    assert writer._requested == 2
    writer.finalize(HEARTBEAT_STATUS_COMPLETED, 1)
    assert publications.items[-1]['exit_code'] == 1


def test_slow_io_does_not_hold_state_lock_and_coalesces_events(make_writer, publications):
    writer = make_writer()
    entered, release, updated = threading.Event(), threading.Event(), threading.Event()

    def block(snapshot):
        if not entered.is_set():
            entered.set()
            assert release.wait(3)

    publications.before = block
    writer.start()
    assert entered.wait(3)

    def update():
        writer.on_file_start(TargetEntry('a.json', 'a.json'), 1)
        writer.begin_stage(OPERATION_TRANSLATION, 1000)
        for index in range(1000):
            writer.note_leaf()
            writer.note_stop('SIGINT', 'checkpoint' if index % 2 else 'current_response')
        updated.set()

    thread = threading.Thread(target=update, daemon=True)
    thread.start()
    try:
        assert updated.wait(1), 'leaf processing waited on heartbeat disk IO'
        assert publications.items == []
    finally:
        release.set()
        thread.join(timeout=3)
    settle(writer)
    assert len(publications.items) == 2
    assert publications.items[0]['progress']['leaves_done'] == 0
    assert publications.items[-1]['progress']['leaves_done'] == 1000
    finish(writer)


def test_timer_liveness_and_no_catchup_after_slow_io(make_writer, publications, monkeypatch):
    writer = make_writer(seconds=5)
    clock = [100.0]
    writer._clock = lambda: clock[0]
    monkeypatch.setattr(heartbeat_module, '_timestamp', lambda: str(clock[0]))
    wake = writer._wake = ObservedWake()
    writer.start()
    assert wake.idle(1) == 5
    writer.on_file_start(TargetEntry('a.json', 'a.json'), 1)
    writer.begin_stage(OPERATION_TRANSLATION, 10)
    writer.note_leaf()
    writer.set_activity(HEARTBEAT_ACTIVITY_WAITING_API)
    # Ordinary updates must not reset the deadline that was established at 100.
    clock[0] = 106
    writer._wake.set()
    snap = publications.wait(lambda items: len(items) >= 2)
    assert wake.idle(2) == 5
    assert snap['activity'] == 'waiting_api'
    assert snap['progress']['leaves_done'] == 1
    assert snap['updated_at'] == '106'
    progress_time = snap['last_progress_at']
    # A slow attempt ends at 200, so the next deadline must be 205, not 111.
    publications.before = lambda snapshot: clock.__setitem__(0, 200)
    clock[0] = 112
    writer._wake.set()
    snap = publications.wait(lambda items: len(items) >= 3)
    assert wake.idle(3) == 5
    count = len(publications.items)
    assert count == 3
    assert snap['progress']['leaves_done'] == 1
    assert snap['last_progress_at'] == progress_time
    assert snap['elapsed_sec'] > publications.items[1]['elapsed_sec']
    finish(writer)
    assert len(publications.items) == count + 1


@pytest.mark.parametrize('status,code', [('completed', 0), ('completed', 1), ('interrupted', 130)])
def test_terminal_waits_for_current_io_and_cannot_be_overwritten(
        make_writer, publications, monkeypatch, status, code):
    writer = make_writer(seconds=5)
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    terminal_requested = threading.Event()
    original_wait = writer._wait_for_attempt

    def wait(generation):
        terminal_requested.set()
        return original_wait(generation)

    monkeypatch.setattr(writer, '_wait_for_attempt', wait)
    clock = [100.0]
    writer._clock = lambda: clock[0]
    writer.start()
    settle(writer)

    def block(snapshot):
        if snapshot['status'] == 'running':
            entered.set()
            assert release.wait(3)

    publications.before = block
    clock[0] = 106
    writer._wake.set()
    assert entered.wait(3)

    def finalize():
        writer.finalize(status, code)
        completed.set()

    thread = threading.Thread(target=finalize, daemon=True)
    thread.start()
    try:
        assert terminal_requested.wait(3), 'finalization did not request terminal publication'
        assert not completed.is_set(), 'finalization acknowledged an unfinished attempt'
        writer.note_leaf()
        writer.set_problems([ExitRecord(1, 'too late')])
        clock[0] = 1000
    finally:
        release.set()
    assert completed.wait(3)
    thread.join(timeout=3)
    assert [item['status'] for item in publications.items] == ['running', 'running', status]
    assert publications.items[-1]['exit_code'] == code
    assert publications.items[-1]['problems'] == []
    assert not writer._thread.is_alive()


def test_terminal_signal_check_happens_after_the_attempt(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    entered, release, checked = threading.Event(), threading.Event(), threading.Event()
    checks = []

    def block(snapshot):
        entered.set()
        assert release.wait(3)

    publications.before = block

    def resolve():
        checks.append(release.is_set())
        checked.set()

    thread = threading.Thread(target=lambda: finish(writer, stop_signal=resolve), daemon=True)
    thread.start()
    try:
        assert entered.wait(3)
        assert not checked.wait(0.05)
    finally:
        release.set()
        thread.join(timeout=3)
    assert checks == [True]
    assert not thread.is_alive()


def test_stop_during_terminal_io_is_corrected_by_same_writer(make_writer, publications):
    writer = make_writer()
    signal_seen = threading.Event()
    publications.before = lambda snapshot: signal_seen.set() if snapshot['status'] == 'completed' else None
    writer.start()
    finish(writer, stop_signal=lambda: 'SIGTERM' if signal_seen.is_set() else None)
    final = publications.items[-1]
    assert final['status'] == 'interrupted' and final['exit_code'] == 130
    assert final['stop'] == {'accepted': True, 'signal': 'SIGTERM', 'wait': 'checkpoint'}
    assert final['problems'] == [{'code': 130, 'reason': 'run interrupted'}]
    assert set(publications.threads) == {writer._thread}


@pytest.mark.parametrize('failure', [False, OSError('disk full'), FileOperationError('timeout')])
def test_failed_terminal_attempt_is_diagnosed_and_does_not_hang(make_writer, monkeypatch, failure):
    writer = make_writer()
    calls = []

    def fail(*args, **kwargs):
        calls.append(True)
        if failure is not False:
            raise failure
        return False

    monkeypatch.setattr(heartbeat_module, 'safe_write_file', fail)
    writer.start()
    settle(writer)
    finish(writer)
    assert len(calls) == 2
    assert writer._logger.contains('Heartbeat write', level='WARNING')


def test_failed_write_can_recover_on_next_event(make_writer, publications):
    writer = make_writer()
    publications.before = lambda snapshot: (_ for _ in ()).throw(OSError('disk full'))
    writer.start()
    settle(writer)
    assert writer._logger.contains('Heartbeat write', level='WARNING')
    publications.before = lambda snapshot: None
    writer.note_stop('SIGINT', STOP_WAIT_CURRENT_RESPONSE)
    settle(writer)
    assert publications.items[-1]['stop']['accepted'] is True
    finish(writer)


@pytest.mark.parametrize('start_failure', [False, True])
def test_unexpected_worker_failure_releases_finalization(make_writer, publications, monkeypatch, start_failure):
    writer = make_writer()

    def fail(*args):
        raise RuntimeError('unavailable worker')

    if start_failure:
        monkeypatch.setattr(threading.Thread, 'start', fail)
    else:
        monkeypatch.setattr(writer, '_snapshot', fail)
    writer.start()
    writer.finalize('completed', 0)
    assert writer.finalized and writer._worker_done.is_set()
    assert writer._logger.contains('Heartbeat writer', level='WARNING')


def test_forced_abort_never_waits_for_busy_io_or_state_lock(make_writer, publications):
    writer = make_writer()
    entered, release, aborted = threading.Event(), threading.Event(), threading.Event()

    def block(snapshot):
        entered.set()
        assert release.wait(3)

    publications.before = block
    writer.start()
    assert entered.wait(3)

    def abort():
        writer.abort()
        writer.finalize('interrupted', 130)
        assert writer.finalized
        aborted.set()

    with writer._lock:
        thread = threading.Thread(target=abort, daemon=True)
        thread.start()
        try:
            assert aborted.wait(1), 'abort acquired the writer lock or joined IO'
        finally:
            release.set()
    thread.join(timeout=3)
    writer._thread.join(timeout=3)
    assert len(publications.items) == 1


def test_forced_stop_releases_terminal_wait(make_writer, publications):
    writer = make_writer()
    writer.start()
    settle(writer)
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def block(snapshot):
        entered.set()
        assert release.wait(3)

    publications.before = block

    def finalize():
        writer.finalize('completed', 0)
        finished.set()

    thread = threading.Thread(target=finalize, daemon=True)
    thread.start()
    assert entered.wait(3)
    try:
        shutdown._shutdown_manager.request_shutdown(force=True)
        assert finished.wait(1), 'forced stop waited for terminal disk IO'
        assert writer.finalized
    finally:
        release.set()
        thread.join(timeout=3)


def test_abort_after_corrected_terminal_attempt_does_not_acquire_state_lock(
        make_writer, publications, monkeypatch):
    writer = make_writer()
    writer.start()
    settle(writer)
    entered, release, completed = threading.Event(), threading.Event(), threading.Event()
    original_wait = writer._wait_for_attempt
    waits = []
    blockers = []

    def hold_state():
        with writer._lock:
            entered.set()
            release.wait(3)

    def wait(generation):
        original_wait(generation)
        waits.append(generation)
        if len(waits) == 2:
            blocker = threading.Thread(target=hold_state, daemon=True)
            blockers.append(blocker)
            blocker.start()
            assert entered.wait(3)
            writer.abort()

    monkeypatch.setattr(writer, '_wait_for_attempt', wait)

    def finalize():
        writer.finalize('completed', 0, stop_signal=lambda: 'SIGINT')
        completed.set()

    thread = threading.Thread(target=finalize, daemon=True)
    thread.start()
    try:
        assert completed.wait(1), 'aborted finalization acquired the state lock after corrected IO'
        assert len(waits) == 2
        assert writer.finalized
    finally:
        release.set()
        thread.join(timeout=3)
        for blocker in blockers:
            blocker.join(timeout=3)


def test_real_atomic_snapshot_is_complete_without_storage_sync(make_writer, monkeypatch):
    writer = make_writer()

    def unexpected_sync(*args):
        raise AssertionError('heartbeat requested durable storage')

    monkeypatch.setattr('llm_conductor.core.io.os.fsync', unexpected_sync)
    monkeypatch.setattr(writer._file_ops, '_sync_parent_directory', unexpected_sync)
    writer.start()
    settle(writer)
    assert json.loads(read_heartbeat_text(Path(writer.path)))['status'] == 'running'
    finish(writer)
    assert json.loads(read_heartbeat_text(Path(writer.path)))['status'] == 'completed'


@pytest.mark.parametrize('permanent', [False, True])
def test_reader_retries_transient_sharing_violations(make_writer, monkeypatch, no_sleep, permanent):
    writer = make_writer()
    writer.start()
    finish(writer)
    real_open = builtins.open
    attempts = []

    def locked_open(path, *args, **kwargs):
        if str(path) == writer.path:
            attempts.append(True)
            if permanent or len(attempts) == 1:
                raise PermissionError('simulated sharing violation')
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, 'open', locked_open)
    monkeypatch.setattr(io, 'open', locked_open)
    if permanent:
        with pytest.raises(FileOperationError, match='permission'):
            read_heartbeat_text(Path(writer.path))
        assert len(attempts) == 3
    else:
        assert json.loads(read_heartbeat_text(Path(writer.path)))['status'] == 'completed'
        assert len(attempts) == 2
