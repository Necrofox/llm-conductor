"""HTTP admission and abandoning a blocked transport without live inference."""
import signal
import threading

import pytest
import requests

from llm_conductor.core import shutdown
from llm_conductor.core.api_client import post_json
from llm_conductor.exceptions import HttpWaitInterrupted, RunInterrupted


def test_real_sigint_before_worker_admission_submits_no_http(monkeypatch):
    calls = []
    original = threading.Thread.start

    def start(worker):
        signal.raise_signal(signal.SIGINT)
        original(worker)

    monkeypatch.setattr(threading.Thread, 'start', start)
    monkeypatch.setattr(requests, 'post', lambda *args, **kwargs: calls.append(True))
    previous = signal.signal(signal.SIGINT, shutdown.signal_handler)
    try:
        with pytest.raises(HttpWaitInterrupted) as interruption:
            post_json('http://fixture.invalid', {})
    finally:
        signal.signal(signal.SIGINT, previous)
    assert calls == []
    assert interruption.value.attempt_started is False


def test_repeated_stop_returns_before_blocked_worker_finishes(monkeypatch):
    release = threading.Event()
    finished = threading.Event()

    def post(*args, **kwargs):
        try:
            shutdown.signal_handler(signal.SIGINT, None)
            shutdown.signal_handler(signal.SIGINT, None)
            assert release.wait(5)
            return requests.Response()
        finally:
            finished.set()

    monkeypatch.setattr(requests, 'post', post)
    try:
        with pytest.raises(RunInterrupted):
            post_json('http://fixture.invalid', {})
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(2)


def test_response_after_admission_is_kept_with_the_configured_timeout(monkeypatch):
    response = requests.Response()

    def post(*args, **kwargs):
        assert kwargs['timeout'] == 17
        shutdown.signal_handler(signal.SIGINT, None)
        return response

    monkeypatch.setattr(requests, 'post', post)
    assert post_json('http://fixture.invalid', {}, timeout=17) is response


def test_unexpected_worker_error_reaches_the_waiter(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError('controlled worker failure')

    monkeypatch.setattr(requests, 'post', fail)
    with pytest.raises(RuntimeError, match='controlled worker failure'):
        post_json('http://fixture.invalid', {})
