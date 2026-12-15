"""Progress and a disjoint ledger of explicitly observed benchmark intervals."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import contextmanager

_recorder = None


def progress(event: str, **fields) -> None:
    message = {"event": event, **fields}
    print("[benchmark] " + json.dumps(message), file=sys.stderr, flush=True)
    descriptor = os.environ.get("DMM_BENCHMARK_CONTROL_FD")
    if descriptor is not None:
        os.write(int(descriptor), (json.dumps({"progress": message}) + "\n").encode())


class PhaseRecorder:
    def __init__(self):
        self.started = time.perf_counter()
        self.intervals = []
        self.lock = threading.Lock()

    def record(self, name, start, end):
        with self.lock:
            self.intervals.append((name, start, end))

    def summary(self):
        finished = time.perf_counter()
        with self.lock:
            intervals = list(self.intervals)
        boundaries = sorted({self.started, finished, *(p for _, a, b in intervals for p in (a, b))})
        buckets = {}
        # Nested spans are assigned to the innermost (most recently begun)
        # explicit observation. Every time segment is counted exactly once.
        for start, end in zip(boundaries, boundaries[1:]):
            active = [(a, name) for name, a, b in intervals if a <= start and b >= end]
            name = max(active)[1] if active else "unclassified"
            buckets[name] = buckets.get(name, 0.0) + end - start
        return {
            "scope": "worker import through workload return; excludes serialization and supervisor",
            "wall_s": finished - self.started,
            "exclusive_s": buckets,
        }


@contextmanager
def capture_phases():
    global _recorder
    previous = _recorder
    recorder = PhaseRecorder()
    _recorder = recorder
    try:
        yield recorder
    finally:
        _recorder = previous


def record_interval(name, start, end):
    if _recorder is not None:
        _recorder.record(name, start, end)


@contextmanager
def phase(name: str):
    started = time.perf_counter()
    progress("phase_start", phase=name)
    status = "failed"
    try:
        yield
        status = "completed"
    finally:
        finished = time.perf_counter()
        record_interval(name, started, finished)
        progress("phase_end", phase=name, elapsed_s=finished - started, status=status)
