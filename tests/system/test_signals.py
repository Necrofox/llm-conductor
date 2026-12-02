# -*- coding: utf-8 -*-
"""
System tests of graceful shutdown (doc/pipeline.md): signal_handler and
cleanup_on_exit on top of the global _shutdown_manager.

A real Ctrl+C cannot be sent to a child process on Windows:
CTRL_BREAK_EVENT arrives as SIGBREAK, and main() registers only
SIGINT/SIGTERM. The handler is therefore called directly - the logic is the
same; the end-to-end interruption of a run is in test_pipeline.py and
test_resume.py. The physical Ctrl+C on a frozen exe stays a manual check.
"""
import signal
import threading
from types import SimpleNamespace

import pytest

from llm_conductor.constants import OPERATION_TRANSLATION, OPERATION_VERIFICATION
from llm_conductor.core import shutdown
from llm_conductor.exceptions import RunInterrupted
from tests.support import FakeCacheManager, RecordingLogger

BOTH_CACHES = [OPERATION_TRANSLATION, OPERATION_VERIFICATION]


@pytest.fixture
def registered():
    config = SimpleNamespace(cache_manager=FakeCacheManager(), logger=RecordingLogger())
    def save():
        for operation in BOTH_CACHES:
            config.cache_manager.save(operation)

    shutdown._shutdown_manager.register_services(config.logger, save)
    return config


def test_first_sigint_accepts_stop_without_raising_or_saving(registered, capsys):
    shutdown.signal_handler(signal.SIGINT, None)

    assert shutdown.is_shutdown_requested()
    assert registered.cache_manager.saved == []
    out = capsys.readouterr().out
    assert "stop accepted" in out
    assert "No request is in flight" in out


def test_first_sigint_during_http_wait_names_the_current_response(registered, capsys):
    attempt = shutdown.new_http_attempt()
    assert attempt.try_start()
    try:
        shutdown.signal_handler(signal.SIGINT, None)
    finally:
        attempt.finish_wait()

    out = capsys.readouterr().out
    assert "stop accepted" in out
    assert "Waiting for the current response" in out
    assert "Ctrl+C again interrupts this wait" in out
    assert registered.cache_manager.saved == []


def test_first_sigterm_uses_the_same_ladder(registered, capsys):
    attempt = shutdown.new_http_attempt()
    assert attempt.try_start()
    try:
        shutdown.signal_handler(signal.SIGTERM, None)
    finally:
        attempt.finish_wait()

    out = capsys.readouterr().out
    assert "SIGTERM received: stop accepted" in out
    assert "Waiting for the current response" in out
    assert "a signal again interrupts this wait" in out
    assert not shutdown.http_abandon_requested()


def test_run_interrupted_is_not_an_exception():
    """The degradation policy catches Exception around model calls; an interruption must pass through."""
    assert not issubclass(RunInterrupted, Exception)


def test_second_signal_interrupts_the_wait_without_forcing(registered, capsys):
    shutdown.signal_handler(signal.SIGINT, None)

    with pytest.raises(RunInterrupted) as exc:
        shutdown.signal_handler(signal.SIGTERM, None)

    assert exc.value.signal_name == "SIGTERM"
    assert not exc.value.forced
    assert registered.cache_manager.saved == []
    assert "repeated stop accepted" in capsys.readouterr().out


def test_signal_during_finalization_forces_exit_without_another_save(registered, capsys):
    shutdown.signal_handler(signal.SIGINT, None)
    shutdown.begin_finalization()

    with pytest.raises(RunInterrupted) as exc:
        shutdown.signal_handler(signal.SIGINT, None)

    assert exc.value.forced
    assert registered.cache_manager.saved == []
    assert "forcing exit without another save" in capsys.readouterr().out


def test_worker_thread_records_a_repeated_stop_without_raising(registered):
    holder = {}

    def _run():
        try:
            shutdown.signal_handler(signal.SIGINT, None)
            shutdown.signal_handler(signal.SIGINT, None)
        except BaseException as exc:  # noqa: BLE001 - the test asserts the worker stays alive
            holder['error'] = exc

    worker = threading.Thread(target=_run)
    worker.start()
    worker.join()

    assert 'error' not in holder
    assert shutdown.http_abandon_requested()
    assert registered.cache_manager.saved == []


def test_signal_without_registered_config_reports_to_stdout(capsys):
    shutdown.signal_handler(signal.SIGTERM, None)

    assert "SIGTERM received: stop accepted" in capsys.readouterr().out


def test_atexit_cleanup_skipped_after_signal(registered):
    shutdown.signal_handler(signal.SIGINT, None)

    shutdown.cleanup_on_exit()

    assert registered.cache_manager.saved == []


def test_atexit_cleanup_saves_on_normal_exit(registered):
    shutdown.cleanup_on_exit()

    assert registered.cache_manager.saved == BOTH_CACHES


def test_publish_writes_the_notice_to_the_log_once(registered):
    shutdown.signal_handler(signal.SIGINT, None)

    shutdown.publish_stop('checkpoint')
    shutdown.publish_stop('checkpoint')

    warnings = [text for level, text in registered.logger.records if level == 'WARNING']
    assert len(warnings) == 1
    assert "stop accepted" in warnings[0]
