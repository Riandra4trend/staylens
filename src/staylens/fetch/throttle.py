"""Politeness and failure isolation per host.

``HostThrottle`` spaces requests to one host (minimum gap plus random jitter), whichever
fetcher makes them. ``CircuitBreaker`` stops calling a host that keeps failing or blocking, so a
bot wall is met with a pause instead of a retry storm.
"""

from __future__ import annotations

import random
import threading
import time
from collections.abc import Callable
from urllib.parse import urlsplit

from staylens.errors import CircuitOpenError


def host_of(url: str) -> str:
    """Lower-case host of ``url`` without a leading ``www.``; '' when it has none."""
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


class HostThrottle:
    def __init__(
        self,
        min_interval_s: float,
        jitter_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.min_interval_s = max(0.0, min_interval_s)
        self.jitter_s = max(0.0, jitter_s)
        self._clock = clock
        self._sleep = sleep
        self._rng = rng
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def wait(self, url: str) -> float:
        """Block until a request to the URL's host is allowed. Returns the seconds waited."""
        host = host_of(url)
        if not host:
            return 0.0
        with self._lock:
            now = self._clock()
            start = max(now, self._next_allowed.get(host, now))
            self._next_allowed[host] = start + self.min_interval_s + self._rng() * self.jitter_s
        delay = start - now
        if delay > 0:
            self._sleep(delay)
        return max(0.0, delay)


class CircuitBreaker:
    """Closed -> open after ``failure_threshold`` consecutive failures -> half-open after
    ``cooldown_s`` (one trial call) -> closed again on success, open again on failure."""

    def __init__(
        self,
        failure_threshold: int,
        cooldown_s: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._opened_at: dict[str, float] = {}

    def check(self, url: str) -> None:
        """Raise CircuitOpenError while the host of ``url`` is paused."""
        host = host_of(url)
        with self._lock:
            opened = self._opened_at.get(host)
            if opened is None:
                return
            remaining = self.cooldown_s - (self._clock() - opened)
        if remaining > 0:
            raise CircuitOpenError(
                f"{host} is paused for another {remaining:.0f}s after repeated failures", url=url
            )

    def record_success(self, url: str) -> None:
        host = host_of(url)
        with self._lock:
            self._failures.pop(host, None)
            self._opened_at.pop(host, None)

    def record_failure(self, url: str) -> None:
        host = host_of(url)
        with self._lock:
            count = self._failures.get(host, 0) + 1
            self._failures[host] = count
            if count >= self.failure_threshold:
                self._opened_at[host] = self._clock()
