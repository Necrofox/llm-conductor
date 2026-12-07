# -*- coding: utf-8 -*-
"""
Heartbeat JSON snapshot of a run ({cache_dir}/progress_state.json).

External monitors read this file; it is a status report, not a lock and not
the source of truth for the process exit code (that remains sys.exit in main).
Write failures degrade to a WARNING so the pipeline keeps going.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from typing import Any, Callable, Dict, List, Optional, Sequence

from llm_conductor.cli.exit_status import ExitRecord
from llm_conductor.cli.glossary import GlossarySource
from llm_conductor.cli.targets import RunTarget, TargetEntry
from llm_conductor.constants import (
    EXIT_INTERRUPTED,
    HEARTBEAT_ACTIVITY_PROCESSING,
    HEARTBEAT_ACTIVITY_WAITING_API,
    HEARTBEAT_SCHEMA_VERSION,
    HEARTBEAT_STATUS_COMPLETED,
    HEARTBEAT_STATUS_INTERRUPTED,
    HEARTBEAT_STATUS_RUNNING,
    HEARTBEAT_WAIT_POLL_SEC,
    PROGRESS_STATE_FILENAME,
    STOP_WAIT_CHECKPOINT,
    STOP_WAIT_CURRENT_RESPONSE,
    STOP_WAIT_REPEATED,
)
from llm_conductor.core.io import safe_write_file
from llm_conductor.core.shutdown import is_forced_stop
from llm_conductor.exceptions import FileOperationError
from llm_conductor.interfaces import FileOperationsProtocol, FileStopProgress, Logger


def _timestamp() -> str:
    """UTC timestamp of a snapshot, second resolution, ``Z`` suffix."""
    return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')


class HeartbeatWriter:
    """
    Builds and rewrites the compact progress_state.json of one run.

    Implements HeartbeatProgressProtocol (begin_stage / note_leaf /
    set_activity, and the stop-line progress) for the processor; file and
    final boundaries are driven by TargetRunner. One daemon thread publishes
    coalesced snapshots on a timer or an urgent event. The timer refreshes
    the clock only. Leaf counters and ``last_progress_at`` move when a
    leaf actually finishes.
    """

    def __init__(
        self,
        cache_dir: str,
        file_ops: FileOperationsProtocol,
        logger: Logger,
        target: RunTarget,
        profile_name: str,
        stages: Sequence[str],
        glossary: GlossarySource,
        interval_sec: float = 0,
    ):
        """
        Args:
            cache_dir: Resolved [cache].dir (created on first write if needed).
            file_ops: Atomic text writer.
            logger: Run logger (WARNING on a failed rewrite).
            target: Resolved run target.
            profile_name: ``[meta].name`` of the active llm.toml.
            stages: Operation types that will run, in pipeline order.
            glossary: Glossary source of the run (same facts as the INFO log).
            interval_sec: Minimum delay after a publication attempt before
                the next timer publication; zero keeps urgent events only.
        """
        self._path = os.path.join(cache_dir, PROGRESS_STATE_FILENAME)
        self._cache_dir = cache_dir
        self._interval_sec = interval_sec
        self._file_ops = file_ops
        self._logger = logger
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._aborted = threading.Event()
        self._worker_done = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._requested = 0
        self._attempted = 0
        self._terminal = False
        self._clock = time.monotonic

        self._started = False
        self._final = False
        self._started_at = 0.0
        self._stage_started_at = 0.0

        self._status = HEARTBEAT_STATUS_RUNNING
        self._exit_code: Optional[int] = None
        self._activity = HEARTBEAT_ACTIVITY_PROCESSING
        self._last_progress_at: Optional[str] = None
        self._problems: List[Dict[str, Any]] = []

        self._target = {
            'path': target.path,
            'name': target.name,
            'kind': 'manifest' if target.is_manifest else 'file',
        }
        self._profile = {'name': profile_name}
        self._stages = list(stages)
        self._glossary = {
            'origin': glossary.origin,
            'path': glossary.path,
            'term_count': len(glossary.terms),
        }

        self._files_total = len(target.entries)
        self._all_relative = [entry.relative_path for entry in target.entries]
        self._done: List[str] = []
        self._failed: List[Dict[str, str]] = []
        self._pending: List[str] = list(self._all_relative)

        self._file_index = 0
        self._current_file: Optional[str] = None
        self._stage: Optional[str] = None
        self._leaves_done = 0
        self._leaves_total = 0
        self._stop_signal: Optional[str] = None
        self._stop_wait: Optional[str] = None
        self._file_stop_logged = False

    @property
    def path(self) -> str:
        """Absolute or relative path of progress_state.json."""
        return self._path

    @property
    def started(self) -> bool:
        """True after the run is marked started, even if its writer cannot start."""
        with self._lock:
            return self._started

    @property
    def finalized(self) -> bool:
        """True after terminal handling or abort, including diagnosed IO failure."""
        if self._aborted.is_set():
            return True
        with self._lock:
            return self._final

    def abort(self) -> None:
        """Stop future saves without IO, acquiring the writer lock, or joining it."""
        self._aborted.set()
        self._stop.set()
        self._wake.set()

    def set_activity(self, activity: str) -> None:
        """
        Record whether the run is working or blocked on an API call.

        The next snapshot, periodic or event-driven, carries the value.
        This method does not write by itself.

        Args:
            activity: ``processing`` or ``waiting_api``.
        """
        if activity not in (HEARTBEAT_ACTIVITY_PROCESSING, HEARTBEAT_ACTIVITY_WAITING_API):
            return
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            self._activity = activity

    def leaf_progress(self) -> Optional[FileStopProgress]:
        """
        File, stage and finished-leaf count for a stop line, or None.

        Returns None once the line has been logged, or when no file walk
        is current. The count matches ``progress.leaves_done``.
        """
        with self._lock:
            if self._file_stop_logged or self._current_file is None:
                return None
            stage = self._stage or 'startup'
            return FileStopProgress(self._current_file, stage, self._leaves_done)

    def mark_file_stop_logged(self) -> None:
        """Remember that the stopped-file line was already written."""
        with self._lock:
            self._file_stop_logged = True

    def _request_unlocked(self) -> int:
        """Coalesce an urgent request while holding the state lock."""
        self._requested += 1
        self._wake.set()
        return self._requested

    def set_problems(self, records: Sequence[ExitRecord]) -> None:
        """Mirror changed run problems and request an urgent publication."""
        with self._lock:
            if self._terminal or self._aborted.is_set():
                return
            problems = [{'code': record.code, 'reason': record.reason} for record in records]
            if problems != self._problems:
                self._problems = problems
                if self._started:
                    self._request_unlocked()

    def _files_done_count(self) -> int:
        """Number of files that already have an outcome."""
        return len(self._done) + len(self._failed)

    def _leaf_frac(self) -> float:
        if self._leaves_total <= 0:
            return 0.0
        return min(self._leaves_done / self._leaves_total, 1.0)

    def _percent(self) -> float:
        total = self._files_total
        if total <= 0:
            return 0.0
        return 100.0 * (self._files_done_count() + self._leaf_frac()) / total

    def _speed_leaves_per_min(self) -> float:
        if self._leaves_done <= 0 or self._stage_started_at <= 0:
            return 0.0
        elapsed = self._clock() - self._stage_started_at
        if elapsed <= 0:
            return 0.0
        return self._leaves_done / (elapsed / 60.0)

    def _elapsed_sec(self) -> float:
        if self._started_at <= 0:
            return 0.0
        return max(0.0, self._clock() - self._started_at)

    def _snapshot(self) -> Dict[str, Any]:
        return {
            'schema_version': HEARTBEAT_SCHEMA_VERSION,
            'status': self._status,
            'exit_code': self._exit_code,
            'updated_at': _timestamp(),
            'elapsed_sec': round(self._elapsed_sec(), 3),
            'last_progress_at': self._last_progress_at,
            'activity': self._activity,
            'stop': (
                None if self._stop_wait is None else {
                    'accepted': True,
                    'signal': self._stop_signal,
                    'wait': self._stop_wait,
                }
            ),
            'target': dict(self._target),
            'profile': dict(self._profile),
            'stages': list(self._stages),
            'glossary': dict(self._glossary),
            'progress': {
                'percent': round(self._percent(), 2),
                'files_done': self._files_done_count(),
                'files_total': self._files_total,
                'file_index': self._file_index,
                'current_file': self._current_file,
                'stage': self._stage,
                'leaves_done': self._leaves_done,
                'leaves_total': self._leaves_total,
                'speed_leaves_per_min': round(self._speed_leaves_per_min(), 2),
            },
            'files': {
                'done': list(self._done),
                'failed': [dict(item) for item in self._failed],
                'pending': list(self._pending),
            },
            'problems': [dict(item) for item in self._problems],
        }

    def _publish(self, snapshot: Dict[str, Any]) -> None:
        """Publish a detached snapshot outside the state lock, on the writer only.

        FileOperations cancels timed-out preparation before replacement, or
        waits for a replacement already in progress. Sequential calls cannot
        leave an abandoned IO worker publishing an older snapshot later.
        """
        if self._aborted.is_set() or is_forced_stop():
            return
        try:
            self._file_ops.create_directory(self._cache_dir)
            payload = json.dumps(snapshot, ensure_ascii=False, separators=(',', ':'))
            if self._aborted.is_set() or is_forced_stop():
                return
            wrote = safe_write_file(
                self._path, payload, 'heartbeat progress state',
                self._file_ops, self._logger,
                sync=False,
            )
            if not wrote:
                self._logger.warning(
                    f"Heartbeat write to {self._path} failed; continuing the run"
                )
        except FileOperationError as e:
            self._logger.warning(
                f"Heartbeat write to {self._path} failed ({e}); continuing the run"
            )
        except OSError as e:
            self._logger.warning(
                f"Heartbeat write to {self._path} failed ({e}); continuing the run"
            )

    def on_file_start(self, entry: TargetEntry, file_index: int) -> None:
        """
        Record that a file is about to be processed.

        Args:
            entry: The file being started.
            file_index: 1-based index among target entries.
        """
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            self._file_index = file_index
            self._current_file = entry.relative_path
            if entry.relative_path in self._pending:
                self._pending = [path for path in self._pending if path != entry.relative_path]
            self._stage = None
            self._leaves_done = 0
            self._leaves_total = 0

    def on_file_done(self, relative_path: str, status_name: str) -> None:
        """
        Record a file outcome; failures request an urgent publication.

        Args:
            relative_path: Path under the result stages.
            status_name: FileStatus value (done / failed / crashed / aborted).
        """
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            if status_name == 'done':
                if relative_path not in self._done:
                    self._done.append(relative_path)
            else:
                self._failed.append({'path': relative_path, 'status': status_name})
            self._current_file = None
            self._stage = None
            self._leaves_done = 0
            self._leaves_total = 0
            if status_name != 'done':
                self._request_unlocked()

    def begin_stage(self, stage: str, leaves_total: int) -> None:
        """
        Start a translation or verification stage for the current file.

        Args:
            stage: OPERATION_TRANSLATION or OPERATION_VERIFICATION.
            leaves_total: Pre-scanned string-leaf count for this stage.
        """
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            self._stage = stage
            self._leaves_total = max(0, leaves_total)
            self._leaves_done = 0
            self._stage_started_at = self._clock()

    def note_leaf(self) -> None:
        """Count one finished string leaf without publishing or waiting on IO."""
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            self._leaves_done += 1
            self._last_progress_at = _timestamp()

    def note_stop(self, signal_name: str, wait: str) -> None:
        """
        Record an accepted soft stop and wake the writer without waiting.

        ``activity`` stays whatever the pipeline last set. ``stop`` is the
        explicit stop channel. The signal handler must not call this.

        Args:
            signal_name: ``SIGINT`` or ``SIGTERM``.
            wait: ``current_response``, ``repeated_stop``, or ``checkpoint``.
        """
        if wait not in (
            STOP_WAIT_CURRENT_RESPONSE, STOP_WAIT_REPEATED, STOP_WAIT_CHECKPOINT,
        ):
            return
        with self._lock:
            if not self._started or self._terminal or self._aborted.is_set():
                return
            if self._stop_signal == signal_name and self._stop_wait == wait:
                return
            self._stop_signal = signal_name
            self._stop_wait = wait
            self._request_unlocked()

    def _wait_for_attempt(self, generation: int) -> None:
        """Wait outside IO, remaining responsive to forced finalization."""
        while not self._aborted.is_set():
            if is_forced_stop():
                self.abort()
                return
            with self._changed:
                if self._attempted >= generation or self._worker_done.is_set():
                    return
                self._changed.wait(HEARTBEAT_WAIT_POLL_SEC)

    def _join_writer(self) -> None:
        """Join after normal finalization; forced abort never waits here."""
        thread = self._thread
        if thread is None or thread is threading.current_thread() or thread.ident is None:
            return
        while thread.is_alive():
            if self._aborted.is_set() or is_forced_stop():
                self.abort()
                return
            thread.join(HEARTBEAT_WAIT_POLL_SEC)

    def finalize(
        self, status: str, exit_code: int, *,
        stop_signal: Optional[Callable[[], Optional[str]]] = None,
    ) -> None:
        """
        Wait for a terminal publication attempt and stop the writer.

        Failed IO is diagnosed and counts as a completed attempt. No timer
        or ordinary update can supersede the requested terminal state.

        Args:
            status: HEARTBEAT_STATUS_COMPLETED or HEARTBEAT_STATUS_INTERRUPTED.
            exit_code: Same code the process will exit with.
            stop_signal: Optional signal resolver, rechecked after terminal IO.
        """
        if self._aborted.is_set() or is_forced_stop():
            self.abort()
            return
        try:
            with self._lock:
                if not self._started or self._final:
                    return
                if not self._terminal:
                    self._terminal = True
                    if status not in (HEARTBEAT_STATUS_COMPLETED, HEARTBEAT_STATUS_INTERRUPTED):
                        status = HEARTBEAT_STATUS_COMPLETED
                    self._status = status
                    self._exit_code = exit_code
                    self._current_file = None
                    self._stage = None
                    self._request_unlocked()
                generation = self._requested
            self._wait_for_attempt(generation)
            if self._aborted.is_set() or is_forced_stop():
                self.abort()
                return
            signal_name = stop_signal() if stop_signal is not None else None
            if signal_name is not None:
                with self._lock:
                    changed = (
                        self._status != HEARTBEAT_STATUS_INTERRUPTED
                        or self._stop_signal is None
                    )
                    self._status = HEARTBEAT_STATUS_INTERRUPTED
                    self._exit_code = EXIT_INTERRUPTED
                    if not any(item['code'] == EXIT_INTERRUPTED for item in self._problems):
                        self._problems.append({'code': EXIT_INTERRUPTED, 'reason': 'run interrupted'})
                    self._stop_signal = signal_name
                    self._stop_wait = self._stop_wait or STOP_WAIT_CHECKPOINT
                    if changed:
                        generation = self._request_unlocked()
                self._wait_for_attempt(generation)
            if not self._aborted.is_set() and not is_forced_stop():
                with self._lock:
                    self._final = True
        finally:
            self._stop.set()
            self._wake.set()
            if self._aborted.is_set() or is_forced_stop():
                self.abort()
            else:
                self._join_writer()

    def _run_writer(self) -> None:
        """Serialize publication attempts; retain only the latest pending state."""
        deadline: Optional[float] = None
        try:
            while not self._stop.is_set() and not is_forced_stop():
                with self._lock:
                    # Clear before inspecting requests so a wake during IO is retained.
                    self._wake.clear()
                    due = (not self._terminal and deadline is not None
                           and self._clock() >= deadline)
                    generation = self._requested
                    pending = generation > self._attempted
                    snapshot = self._snapshot() if pending or due else None
                    delay = (max(0.0, deadline - self._clock())
                             if deadline is not None and not self._terminal else None)
                if snapshot is None:
                    self._wake.wait(delay)
                    continue
                self._publish(snapshot)
                with self._changed:
                    deadline = self._clock() + self._interval_sec if self._interval_sec > 0 else None
                    self._attempted = generation
                    self._changed.notify_all()
        except Exception as exc:  # noqa: BLE001 - a diagnostic worker must release finalization
            self._logger.warning(f"Heartbeat writer stopped ({exc}); continuing the run")
        finally:
            self._worker_done.set()
            with self._changed:
                self._changed.notify_all()

    def start(self) -> None:
        """Mark the run as running and request the initial publication once."""
        with self._lock:
            if self._started or self._final or self._aborted.is_set():
                return
            self._started = True
            self._started_at = self._clock()
            self._status = HEARTBEAT_STATUS_RUNNING
            self._exit_code = None
            self._request_unlocked()
        try:
            self._thread = threading.Thread(
                target=self._run_writer, name="llmc-heartbeat", daemon=True,
            )
            self._thread.start()
        except Exception as exc:  # noqa: BLE001 - heartbeat failure must not stop translation
            self._worker_done.set()
            self._logger.warning(f"Heartbeat writer could not start ({exc}); continuing the run")
