"""Opt-in elapsed time in service scopes, exclusive within each worker thread.

These are accumulated scope durations, not device utilization or a wall-time split.
Only explicitly bound workers participate; unrelated background jobs are excluded.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from functools import wraps
from time import perf_counter_ns
from typing import Any, Literal, ParamSpec, TypeVar

Subsystem = Literal["fs", "db"]
P = ParamSpec("P")
R = TypeVar("R")
TIMING_CONTRACT = "exclusive-per-thread-service-spans-v1"
_active: ContextVar[SubsystemMeasurement | None] = ContextVar("subsystem_measurement", default=None)


@dataclass
class _Span:
    subsystem: Subsystem
    started: int
    children_ns: int = 0


class SubsystemMeasurement:
    """Accumulate completed spans; callers must join owned workers before exit.

    Sequential entries accumulate (for loop-based workloads). Overlapping entries
    and nested measurements are rejected to avoid silently stealing attribution.
    A closed measurement ignores late worker spans rather than charging later work.
    """

    def __init__(self) -> None:
        self._local = threading.local()
        self._lock = threading.Lock()
        self._totals = {"fs": 0, "db": 0}
        self._counts = {"fs": 0, "db": 0}
        self._token: Token[SubsystemMeasurement | None] | None = None
        self._open = False

    def __enter__(self) -> SubsystemMeasurement:
        if _active.get() is not None or self._token is not None:
            raise RuntimeError("Subsystem measurements cannot overlap on the same context")
        self._open = True
        self._token = _active.set(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        self._open = False
        assert self._token is not None
        _active.reset(self._token)
        self._token = None

    @contextmanager
    def span(self, subsystem: Subsystem) -> Iterator[None]:
        if not self._open:
            yield
            return
        stack: list[_Span] | None = getattr(self._local, "stack", None)
        if stack is None:
            stack = []
            self._local.stack = stack
        frame = _Span(subsystem, perf_counter_ns())
        stack.append(frame)
        try:
            yield
        finally:
            elapsed = perf_counter_ns() - frame.started
            stack.pop()
            if stack:
                stack[-1].children_ns += elapsed
            with self._lock:
                if self._open:
                    self._totals[subsystem] += max(0, elapsed - frame.children_ns)
                    self._counts[subsystem] += 1

    def as_metrics(self) -> dict[str, Any]:
        """Unknown/unobserved scopes stay null; zero is a measured duration only."""
        with self._lock:
            values = {
                name: self._totals[name] / 1_000_000_000 if self._counts[name] else None
                for name in ("fs", "db")
            }
            return {
                "fs_s": values["fs"],
                "db_s": values["db"],
                "fs_accumulated_s": values["fs"],
                "db_accumulated_s": values["db"],
                "subsystem_timing": TIMING_CONTRACT,
                "subsystem_spans": dict(self._counts),
            }


def timed(subsystem: Subsystem) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Instrument a real service boundary, preserving returns and exceptions."""

    def decorate(function: Callable[P, R]) -> Callable[P, R]:
        @wraps(function)
        def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
            measurement = _active.get()
            if measurement is None:
                return function(*args, **kwargs)
            with measurement.span(subsystem):
                return function(*args, **kwargs)

        return wrapped

    return decorate


def timing_enabled() -> bool:
    """Allow hot-path adapters to retain the native implementation when disabled."""
    measurement = _active.get()
    return measurement is not None and measurement._open


def bind_timing_context(function: Callable[P, R]) -> Callable[P, R]:
    """Capture a separate context per submission to an owned worker pool."""
    measurement = _active.get()
    if measurement is None:
        return function

    @wraps(function)
    def bound(*args: P.args, **kwargs: P.kwargs) -> R:
        # Do not propagate unrelated transaction/deployment-lock context variables.
        token = _active.set(measurement)
        try:
            return function(*args, **kwargs)
        finally:
            _active.reset(token)

    return bound
