# -*- coding: utf-8 -*-
"""
Unit tests for ShutdownManager (llm_conductor/core/shutdown.py, doc/pipeline.md).

Each test builds its own manager instance — the global
``_shutdown_manager`` is left alone (the autouse fixture in conftest
resets it). ``signal_handler`` is covered at the system tier.
"""
import threading
from types import SimpleNamespace

from llm_conductor.constants import OPERATION_TRANSLATION, OPERATION_VERIFICATION
from llm_conductor.core.shutdown import ShutdownManager
from tests.support import FakeCacheManager, RecordingLogger


def _manager_with(cache_manager):
    manager = ShutdownManager()
    config = SimpleNamespace(cache_manager=cache_manager, logger=RecordingLogger())
    def save():
        cache_manager.save(OPERATION_TRANSLATION)
        cache_manager.save(OPERATION_VERIFICATION)

    manager.register_services(config.logger, save)
    return manager, config


def test_first_request_marks_stop_without_saving_caches():
    cache = FakeCacheManager()
    manager, _ = _manager_with(cache)

    assert manager.request_shutdown() is True

    assert manager.is_shutdown_requested()
    assert cache.saved == []


def test_repeated_request_is_rejected_without_a_save():
    cache = FakeCacheManager()
    manager, _ = _manager_with(cache)
    manager.request_shutdown()

    assert manager.request_shutdown() is False
    assert cache.saved == []


def test_forced_request_skips_saving():
    cache = FakeCacheManager()
    manager, _ = _manager_with(cache)

    assert manager.request_shutdown(force=True) is True
    assert cache.saved == []
    decision = manager.checkpoint()
    assert decision is not None and decision.forced


def test_cleanup_saves_caches_on_normal_exit():
    cache = FakeCacheManager()
    manager, _ = _manager_with(cache)

    manager.cleanup()

    assert cache.saved == [OPERATION_TRANSLATION, OPERATION_VERIFICATION]


def test_cleanup_is_skipped_after_signal_shutdown():
    """A stop owns the save. atexit must not write the caches again."""
    cache = FakeCacheManager()
    manager, _ = _manager_with(cache)
    manager.request_shutdown()

    manager.cleanup()

    assert cache.saved == []


def test_cleanup_logs_save_errors_without_raising():
    manager, config = _manager_with(FakeCacheManager(fail_on_save=True))

    manager.cleanup()  # must not raise at interpreter exit

    assert config.logger.contains("Failed to save caches during cleanup", level='WARNING')


def test_without_registered_config_nothing_is_saved():
    manager = ShutdownManager()

    assert manager.request_shutdown() is True
    manager.cleanup()


def test_publish_logs_a_queued_reason_once():
    manager, config = _manager_with(FakeCacheManager())
    manager.request_shutdown(reason="SIGTERM received")

    manager.publish_stop('checkpoint')
    manager.publish_stop('checkpoint')

    warnings = [text for level, text in config.logger.records if level == 'WARNING']
    assert warnings == ['SIGTERM received']


def test_note_signal_reenters_the_state_lock():
    """The handler runs on the thread that may already hold the state lock."""
    manager = ShutdownManager()

    def run():
        with manager._lock:
            manager.note_signal('SIGINT')

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(1)

    assert not worker.is_alive()
    assert manager.is_shutdown_requested()


def test_http_admission_marks_only_when_running():
    manager = ShutdownManager()
    attempt = manager.new_http_attempt()
    assert attempt.try_start() is True
    assert attempt.snapshot().started is True
    attempt.finish_wait()

    manager.request_shutdown()
    refused = manager.new_http_attempt()
    assert refused.try_start() is False
    assert refused.snapshot().started is False


def test_stale_attempt_cannot_clear_a_new_wait():
    manager = ShutdownManager()
    old = manager.new_http_attempt()
    assert old.try_start()
    manager.clear()
    current = manager.new_http_attempt()
    assert current.try_start()
    old.finish_wait()
    assert old.snapshot().forced
    assert 'Waiting for the current response' in manager.note_signal('SIGINT').message


def test_cleanup_callback_runs_outside_state_lock():
    manager = ShutdownManager()
    acquired = threading.Event()

    def save():
        def inspect_state():
            manager.is_shutdown_requested()
            acquired.set()

        worker = threading.Thread(target=inspect_state, daemon=True)
        worker.start()
        assert acquired.wait(1), 'cleanup retained the state lock during IO'
        worker.join(1)

    manager.register_services(RecordingLogger(), save)
    manager.cleanup()
    assert acquired.is_set()
