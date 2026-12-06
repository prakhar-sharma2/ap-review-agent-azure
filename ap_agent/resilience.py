"""Request deadlines, bounded retries with backoff, and deterministic fault injection for demos/evals."""
from __future__ import annotations

import logging
import random
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, TypeVar

from .observability import log_event

log = logging.getLogger("ap.resilience")
T = TypeVar("T")


class DeadlineExceeded(Exception):
    """The overall request budget is spent; no further dependency calls are attempted."""


class TransientError(Exception):
    """Retryable dependency failure (HTTP 429/5xx, timeout)."""

    def __init__(self, message: str, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}


class Deadline:
    def __init__(self, budget_s: float):
        self.budget_s = budget_s
        self._start = time.monotonic()

    def elapsed(self) -> float:
        return time.monotonic() - self._start

    def remaining(self) -> float:
        return max(0.0, self.budget_s - self.elapsed())

    def check(self, stage: str) -> None:
        if self.remaining() <= 0:
            raise DeadlineExceeded(f"request deadline of {self.budget_s:.0f}s exceeded before '{stage}'")


def call_with_retry(fn: Callable[[], T], *, name: str, deadline: Deadline, attempts: int = 3,
                    base_delay_s: float = 0.5, max_delay_s: float = 8.0) -> T:
    """Run fn with at most `attempts` tries; never sleeps past the request deadline."""
    for attempt in range(1, attempts + 1):
        deadline.check(name)
        try:
            FAULTS.maybe_fail(name, deadline)
            result = fn()
            if attempt > 1:
                log_event(log, "dependency recovered", dependency=name, attempt=attempt)
            return result
        except TransientError as exc:
            delay = exc.retry_after_s or min(max_delay_s, base_delay_s * 2 ** (attempt - 1)) * (0.8 + 0.4 * random.random())
            log_event(log, "transient dependency failure", dependency=name, attempt=attempt, max_attempts=attempts,
                      error=str(exc), backoff_s=round(delay, 2), deadline_remaining_s=round(deadline.remaining(), 1))
            if attempt == attempts:
                raise
            if delay >= deadline.remaining():
                raise DeadlineExceeded(f"retry of '{name}' would exceed the request deadline") from exc
            time.sleep(delay)
    raise AssertionError("unreachable")


@dataclass
class _Fault:
    dependency: str
    mode: str  # "http_429" | "http_503" | "timeout"
    fail_times: int
    timeout_s: float = 5.0
    seen: int = 0


@dataclass
class FaultInjector:
    """Simulated dependency failures, keyed by dependency name prefix (e.g. 'search', 'llm', 'cu')."""
    _faults: list[_Fault] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def configure(self, specs: list[dict] | None) -> None:
        with self._lock:
            self._faults = [_Fault(s["dependency"], s["mode"], int(s.get("fail_times", 1)), float(s.get("timeout_s", 5.0)))
                            for s in (specs or [])]

    def clear(self) -> None:
        self.configure(None)

    def maybe_fail(self, dependency: str, deadline: Deadline) -> None:
        with self._lock:
            fault = next((f for f in self._faults if dependency.startswith(f.dependency) and f.seen < f.fail_times), None)
            if fault:
                fault.seen += 1
        if not fault:
            return
        if fault.mode == "timeout":
            time.sleep(min(fault.timeout_s, deadline.remaining()))
            raise TransientError(f"simulated timeout calling {dependency}")
        if fault.mode == "http_429":
            raise TransientError(f"simulated HTTP 429 Too Many Requests from {dependency}", retry_after_s=0.5)
        raise TransientError(f"simulated HTTP 503 from {dependency}")


FAULTS = FaultInjector()
