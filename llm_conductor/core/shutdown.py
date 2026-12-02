# -*- coding: utf-8 -*-
"""
Stop requests from SIGINT and SIGTERM.

Both signals share one ladder. The first marks a soft stop: the current HTTP
attempt may finish or hit its configured timeout, and nothing new starts.
A repeated signal abandons that wait. During finalization the first signal
lets writes finish; a repeated signal skips remaining saves.

The handler only changes this state and writes stdout. Cache files, the
progress database, heartbeat and usage reports are written later, after the
stack has released their locks.
"""
import signal
import sys
import threading
from contextlib import suppress
from typing import Callable, List, NamedTuple, Optional

from llm_conductor.constants import (
    STOP_PHASE_ABANDON,
    STOP_PHASE_FINISH,
    STOP_PHASE_FORCED,
    STOP_PHASE_RUNNING,
    STOP_WAIT_CHECKPOINT,
    STOP_WAIT_REPEATED,
)
from llm_conductor.exceptions import RunInterrupted
from llm_conductor.interfaces import (
    HttpAttemptControlProtocol,
    HttpAttemptSnapshot,
    Logger,
)

StopObserver = Callable[[str, str], None]


class _SignalAction(NamedTuple):
    """What the handler should do after recording one signal."""

    message: str
    forced: Optional[bool]


class _Checkpoint(NamedTuple):
    """A cooperative stop raised from ordinary pipeline code."""

    signal_name: str
    forced: bool
    wait: str


def _again_phrase(signal_name: str) -> str:
    """How to tell the operator to send the signal once more."""
    if signal_name == 'SIGINT':
        return 'Ctrl+C again'
    return 'a signal again'


def soft_stop_message(signal_name: str, *, in_flight: bool) -> str:
    """Stdout/log text for the first SIGINT or SIGTERM.

    Args:
        signal_name: ``SIGINT`` or ``SIGTERM``.
        in_flight: True when an HTTP attempt is already being waited on.
    """
    if in_flight:
        return (
            f"{signal_name} received: stop accepted. Waiting for the current response. "
            f"No new requests will start. {_again_phrase(signal_name)} interrupts this wait."
        )
    return (
        f"{signal_name} received: stop accepted. No request is in flight; "
        f"stopping before the next leaf, stage, or file."
    )


def repeated_stop_message(signal_name: str) -> str:
    """Stdout/log text for a repeated signal that abandons the current wait."""
    return (
        f"{signal_name} received again: repeated stop accepted. "
        f"Interrupting the wait. Accepted results will be saved."
    )


def forced_stop_message(signal_name: str) -> str:
    """Stdout text for a signal that arrives while finalization is in progress."""
    return f"{signal_name} received again: forcing exit without another save."


class _HttpAttempt:
    """One attempt receipt, guarded by its owner's state lock."""

    def __init__(self, owner: 'ShutdownManager') -> None:
        self._owner = owner
        self._generation = owner._generation
        self._started = False

    def try_start(self) -> bool:
        """Admit an attempt on the worker, serialized with signal handling."""
        owner = self._owner
        with owner._lock:
            if self._generation is not owner._generation or owner._shutdown_requested:
                return False
            self._started = True
            owner._active_attempt = self
            return True

    def snapshot(self) -> HttpAttemptSnapshot:
        """Read admission and stop state together without performing IO."""
        owner = self._owner
        with owner._lock:
            stale = self._generation is not owner._generation
            return HttpAttemptSnapshot(
                self._started, stale or owner._shutdown_requested,
                stale or owner._phase in (STOP_PHASE_ABANDON, STOP_PHASE_FORCED),
                stale or owner._phase == STOP_PHASE_FORCED,
                owner._signal_name or 'SIGINT',
            )

    def finish_wait(self) -> None:
        """Detach only this receipt; a stale worker cannot clear a later wait."""
        owner = self._owner
        with owner._lock:
            if owner._active_attempt is self:
                owner._active_attempt = None

    def publish_stop(self, wait: str) -> None:
        """Publish a notice from the main thread while this run is current.

        Args:
            wait: The heartbeat stop-wait value.
        """
        with self._owner._lock:
            current = self._generation is self._owner._generation
        if current:
            self._owner.publish_stop(wait)


class ShutdownManager:
    """
    Thread-safe stop ladder for one process.

    The lock guards the phase flags only. It is reentrant: the signal
    handler runs on the main thread, which may already hold the lock
    between bytecodes. The lock is never held while saving a cache,
    writing the progress database, or flushing the heartbeat.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._phase = STOP_PHASE_RUNNING
        self._shutdown_requested = False
        self._finalizing = False
        self._generation = object()
        self._active_attempt: Optional[_HttpAttempt] = None
        self._signal_name: Optional[str] = None
        self._logger: Optional[Logger] = None
        self._save_caches: Optional[Callable[[], None]] = None
        self._observer: Optional[StopObserver] = None
        self._published_wait: Optional[str] = None
        self._pending_notices: List[str] = []

    def clear(self) -> None:
        """Drop stop state so a later test or run starts clean."""
        with self._lock:
            self._phase = STOP_PHASE_RUNNING
            self._shutdown_requested = False
            self._finalizing = False
            self._generation = object()
            self._active_attempt = None
            self._signal_name = None
            self._logger = None
            self._save_caches = None
            self._observer = None
            self._published_wait = None
            self._pending_notices = []

    def register_services(
        self, logger: Optional[Logger], save_caches: Optional[Callable[[], None]],
    ) -> None:
        """Bind logging and a last-resort cache save without retaining Config.

        Args:
            logger: Stop-notice logger, or None to detach it.
            save_caches: Fallback callback, or None to detach it.
        """
        with self._lock:
            self._logger = logger
            self._save_caches = save_caches

    def set_stop_observer(self, observer: Optional[StopObserver]) -> None:
        """
        Register the heartbeat callback invoked from the main thread.

        The handler never calls it. ``observer`` receives the signal name and
        a ``stop.wait`` value.

        Args:
            observer: Callback, or None to detach it.
        """
        with self._lock:
            self._observer = observer

    def request_shutdown(self, force: bool = False, reason: Optional[str] = None) -> bool:
        """
        Mark a stop without writing caches or progress.

        Tests use this to set the flag directly. ``force`` selects the forced
        phase so a later checkpoint skips the graceful flush.

        Args:
            force: Skip the graceful flush when a checkpoint raises.
            reason: Optional notice queued until :meth:`publish_stop`.

        Returns:
            True if this call marked the stop, False if one was already marked.
        """
        with self._lock:
            if self._shutdown_requested:
                return False
            self._shutdown_requested = True
            self._signal_name = 'SIGTERM' if reason and 'SIGTERM' in reason else 'SIGINT'
            self._phase = STOP_PHASE_FORCED if force else STOP_PHASE_FINISH
            if reason:
                self._pending_notices.append(reason)
            return True

    def note_signal(self, signal_name: str) -> _SignalAction:
        """
        Record one signal and choose the handler's next step.

        Args:
            signal_name: ``SIGINT`` or ``SIGTERM``.

        Returns:
            The message to print and whether the handler should raise.
            ``forced is None`` means do not raise.
        """
        with self._lock:
            self._signal_name = signal_name
            self._shutdown_requested = True
            if self._phase == STOP_PHASE_RUNNING:
                self._phase = STOP_PHASE_FINISH
                message = soft_stop_message(signal_name, in_flight=self._active_attempt is not None)
                self._pending_notices.append(message)
                return _SignalAction(message, None)
            if self._finalizing or self._phase == STOP_PHASE_FORCED:
                self._phase = STOP_PHASE_FORCED
                message = forced_stop_message(signal_name)
                self._pending_notices.append(message)
                return _SignalAction(message, True)
            self._phase = STOP_PHASE_ABANDON
            message = repeated_stop_message(signal_name)
            self._pending_notices.append(message)
            return _SignalAction(message, False)

    def new_http_attempt(self) -> HttpAttemptControlProtocol:
        """Create an unstarted receipt; only the HTTP worker admits it."""
        with self._lock:
            return _HttpAttempt(self)

    def is_shutdown_requested(self) -> bool:
        """Thread-safe read of the stop flag."""
        with self._lock:
            return self._shutdown_requested

    def abandon_requested(self) -> bool:
        """True after a repeated signal, or when the stop is already forced."""
        with self._lock:
            return self._phase in (STOP_PHASE_ABANDON, STOP_PHASE_FORCED)

    def is_forced(self) -> bool:
        """Whether finalization must skip remaining saves."""
        with self._lock:
            return self._phase == STOP_PHASE_FORCED

    def signal_name(self) -> str:
        """Name of the signal that requested the stop, or ``SIGINT`` if unset."""
        with self._lock:
            return self._signal_name or 'SIGINT'

    def checkpoint(self) -> Optional[_Checkpoint]:
        """
        Describe a cooperative raise, or None when the run should continue.

        Finalization does not raise again from a checkpoint: the save path
        already owns the stack.
        """
        with self._lock:
            if not self._shutdown_requested or self._finalizing:
                return None
            name = self._signal_name or 'SIGINT'
            if self._phase in (STOP_PHASE_ABANDON, STOP_PHASE_FORCED):
                return _Checkpoint(name, self._phase == STOP_PHASE_FORCED, STOP_WAIT_REPEATED)
            return _Checkpoint(name, False, STOP_WAIT_CHECKPOINT)

    def begin_finalization(self) -> None:
        """A repeated signal now skips remaining saves; a first one stays soft."""
        with self._lock:
            self._finalizing = True

    def publish_stop(self, wait: str) -> None:
        """
        Tell the heartbeat which wait is active and log queued notices.

        Call only from the main thread, outside cache and progress locks.
        Repeated calls with the same ``wait`` do not rewrite the snapshot.

        Args:
            wait: One of the ``STOP_WAIT_*`` constants.
        """
        with self._lock:
            if not self._shutdown_requested:
                return
            signal_name = self._signal_name or 'SIGINT'
            wait_changed = wait != self._published_wait
            if wait_changed:
                self._published_wait = wait
            notices = list(self._pending_notices)
            self._pending_notices = []
            observer = self._observer if wait_changed else None
            logger = self._logger
        if observer is not None:
            observer(signal_name, wait)
        if logger is not None:
            for notice in notices:
                logger.warning(notice)

    def publish_observed_stop(self) -> None:
        """Publish the wait that matches the phase after an attempt has settled."""
        with self._lock:
            phase = self._phase
        if phase in (STOP_PHASE_ABANDON, STOP_PHASE_FORCED):
            self.publish_stop(STOP_WAIT_REPEATED)
        elif phase == STOP_PHASE_FINISH:
            self.publish_stop(STOP_WAIT_CHECKPOINT)

    def cleanup(self) -> None:
        """Save the caches at interpreter exit, unless a signal stop already owns that."""
        with self._lock:
            if self._shutdown_requested:
                return

            save_caches = self._save_caches
            logger = self._logger
        if save_caches is not None:
            try:
                save_caches()
            except Exception as exc:  # noqa: BLE001 - atexit must not raise
                if logger is not None:
                    logger.warning(f"Failed to save caches during cleanup: {exc}")


_shutdown_manager = ShutdownManager()


def _signal_name(signum: int) -> str:
    """Name of a signal number, e.g. 'SIGINT'; the number itself for an unknown one."""
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


def _write_stdout(message: str) -> None:
    """Print a stop notice immediately. A broken stdout must not block the handler."""
    with suppress(OSError, ValueError):
        sys.stdout.write(f"\n{message}\n")
        sys.stdout.flush()


def signal_handler(signum, frame):
    """
    SIGINT/SIGTERM handler for the run command.

    The first signal does not raise. A repeated signal raises
    ``RunInterrupted`` on the main thread. A call from any other thread only
    records the signal, so an HTTP worker cannot turn the stop into a retry.

    Raises:
        RunInterrupted: On a repeated signal, or during finalization, and
            only when the caller is the main thread.
    """
    action = _shutdown_manager.note_signal(_signal_name(signum))
    _write_stdout(action.message)
    if threading.current_thread() is not threading.main_thread():
        return
    if action.forced is None:
        return
    raise RunInterrupted(_shutdown_manager.signal_name(), forced=action.forced)


def raise_if_stop_requested() -> None:
    """Raise ``RunInterrupted`` when a stop is already requested.

    No-op while the run is still going, and during finalization. Call from
    ordinary pipeline code, not from the signal handler.

    Raises:
        RunInterrupted: A soft or forced stop is waiting to unwind the run.
    """
    decision = _shutdown_manager.checkpoint()
    if decision is None:
        return
    _shutdown_manager.publish_stop(decision.wait)
    raise RunInterrupted(decision.signal_name, forced=decision.forced)


def cleanup_on_exit():
    """atexit handler: see ShutdownManager.cleanup()."""
    _shutdown_manager.cleanup()


def is_shutdown_requested() -> bool:
    """Whether a stop was requested; polled by traversal and retries."""
    return _shutdown_manager.is_shutdown_requested()


def current_signal_name() -> str:
    """Name of the signal that requested the stop."""
    return _shutdown_manager.signal_name()


def http_abandon_requested() -> bool:
    """Whether the in-flight HTTP wait should be abandoned."""
    return _shutdown_manager.abandon_requested()


def new_http_attempt() -> HttpAttemptControlProtocol:
    """Create an isolated admission receipt for one HTTP wait."""
    return _shutdown_manager.new_http_attempt()


def is_forced_stop() -> bool:
    """Whether remaining finalization writes must be skipped."""
    return _shutdown_manager.is_forced()


def publish_stop(wait: str) -> None:
    """See :meth:`ShutdownManager.publish_stop`."""
    _shutdown_manager.publish_stop(wait)


def publish_observed_stop() -> None:
    """See :meth:`ShutdownManager.publish_observed_stop`."""
    _shutdown_manager.publish_observed_stop()


def begin_finalization() -> None:
    """See :meth:`ShutdownManager.begin_finalization`."""
    _shutdown_manager.begin_finalization()


def set_stop_observer(observer: Optional[StopObserver]) -> None:
    """See :meth:`ShutdownManager.set_stop_observer`."""
    _shutdown_manager.set_stop_observer(observer)
