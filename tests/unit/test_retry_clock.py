"""Retry-test time advances accurately regardless of the host's uptime."""
import math
import time

import pytest

from llm_conductor.constants import HTTP_WAIT_POLL_SEC
from llm_conductor.core.api_client import _wait_backoff


@pytest.fixture(autouse=True)
def host_uptime(request, monkeypatch):
    monkeypatch.setattr(time, 'monotonic', lambda: request.param)


@pytest.mark.parametrize('host_uptime', [0.0, 1_000.0, 1_000_000.0, 1_000_000_000.0], indirect=True)
def test_fake_clock_preserves_requested_retry_delays(host_uptime, no_sleep):
    for seconds in (1.0, 2.0, 60.0):
        first = len(no_sleep)
        started = time.monotonic()
        _wait_backoff(seconds)
        steps = no_sleep[first:]
        assert all(0 < step <= HTTP_WAIT_POLL_SEC for step in steps)
        assert math.fsum(steps) == pytest.approx(seconds, rel=0, abs=1e-9)
        assert time.monotonic() - started == pytest.approx(seconds, rel=0, abs=1e-9)
