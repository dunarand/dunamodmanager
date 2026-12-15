"""Scheduling observation and explicit completion for UI benchmark operations."""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from gi.repository import GLib

from docker.scenarios.scenario_lib.benchmark_phases import phase, record_interval
from docker.scenarios.scenario_lib.benchmark_process import is_owned_process, operation_deadline

_active_watchdogs: list[HeartbeatWatchdog] = []


class HeartbeatWatchdog:
    """GLib timeout monitor recording main-loop scheduling jitter, latency, and dispatch delays."""

    def __init__(self, fps: int = 60) -> None:
        self.fps = max(1, fps)
        self.target_interval_ms = 1000.0 / self.fps
        self.interval_timeout_ms = max(1, math.ceil(self.target_interval_ms))
        self.delayed_threshold_ms = 2.0 * self.interval_timeout_ms
        self._source_id: int = 0
        self._last_tick_ns: int = 0
        self._latencies_ms: list[float] = []
        self._hitches_ms: list[float] = []
        self._timestamps_ns: list[int] = []
        self._measured_slices: list[tuple[int, int]] = []
        self._running: bool = False

    def start(self) -> None:
        """Start recurring GLib heartbeat monitor."""
        self.stop()
        self._running = True
        self._latencies_ms.clear()
        self._hitches_ms.clear()
        self._timestamps_ns.clear()
        self._measured_slices.clear()
        self._last_tick_ns = time.perf_counter_ns()
        self._source_id = GLib.timeout_add(self.interval_timeout_ms, self._on_tick)
        _active_watchdogs.append(self)

    def _on_tick(self) -> bool:
        if not self._running:
            return False
        now_ns = time.perf_counter_ns()
        delta_ms = (now_ns - self._last_tick_ns) / 1_000_000.0
        self._last_tick_ns = now_ns

        self._timestamps_ns.append(now_ns)
        self._latencies_ms.append(delta_ms)
        hitch_ms = max(0.0, delta_ms - self.interval_timeout_ms)
        self._hitches_ms.append(hitch_ms)
        return True

    def mark_point(self) -> int:
        """Return the current tick index to define the boundary of a measured phase."""
        return len(self._latencies_ms)

    def get_stats_slice(self, start_idx: int, end_idx: int) -> dict[str, Any]:
        """Compute latency, hitch, and frame drop statistics for a tick slice."""
        self._measured_slices.append((start_idx, end_idx))
        slice_latencies = self._latencies_ms[start_idx:end_idx]
        slice_hitches = self._hitches_ms[start_idx:end_idx]
        return self._compute_metrics(slice_latencies, slice_hitches)

    def get_measured_stats(self) -> dict[str, Any]:
        """Compute latency, hitch, and frame drop statistics across measured slices."""
        if not self._measured_slices:
            return self.get_stats()
        slice_latencies: list[float] = []
        slice_hitches: list[float] = []
        indices = sorted({i for start, end in self._measured_slices for i in range(start, end)})
        for i in indices:
            slice_latencies.append(self._latencies_ms[i])
            slice_hitches.append(self._hitches_ms[i])
        return self._compute_metrics(slice_latencies, slice_hitches)

    def get_stats(self) -> dict[str, Any]:
        """Compute latency, hitch, and frame drop statistics for the entire session."""
        return self._compute_metrics(self._latencies_ms, self._hitches_ms)

    def _compute_metrics(self, latencies: list[float], hitches: list[float]) -> dict[str, Any]:
        total_ticks = len(latencies)
        metadata = {
            "observation_status": "observed" if total_ticks else "insufficient",
            "target_interval_ms": self.target_interval_ms,
            "scheduled_interval_ms": self.interval_timeout_ms,
            "scheduled_hz": 1000.0 / self.interval_timeout_ms,
            "observed_hz": 1000.0 * total_ticks / sum(latencies) if total_ticks else None,
            "delayed_threshold_ms": self.delayed_threshold_ms,
            "rendered_frames": None,
        }
        if total_ticks == 0:
            empty = {
                "total_ticks": 0,
                "sample_count": 0,
                "min_latency_ms": 0.0,
                "avg_latency_ms": 0.0,
                "p50_latency_ms": 0.0,
                "p90_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "p99_latency_ms": 0.0,
                "max_latency_ms": 0.0,
                "max_hitch_ms": 0.0,
                "delayed_ticks": 0,
                "delayed_pct": 0.0,
                "scheduling_delays_33ms": 0,
                "dropped_frames": 0,
                "dropped_pct": 0.0,
                "hitches_50ms": 0,
                "freezes_100ms": 0,
                "rendered_frames": None,
            }
            return {**dict.fromkeys(empty), "total_ticks": 0, "sample_count": 0, **metadata}

        sorted_lat = sorted(latencies)
        min_lat = sorted_lat[0]
        max_lat = sorted_lat[-1]
        p50 = sorted_lat[int(0.50 * total_ticks)]
        p90 = sorted_lat[min(int(0.90 * total_ticks), total_ticks - 1)]
        p95 = sorted_lat[min(int(0.95 * total_ticks), total_ticks - 1)]
        p99 = sorted_lat[min(int(0.99 * total_ticks), total_ticks - 1)]
        avg_lat = sum(latencies) / total_ticks
        max_hitch = max(hitches) if hitches else 0.0

        # Scheduling delays scale with the actual integer-millisecond cadence.
        drop_threshold = self.delayed_threshold_ms
        delayed_count = sum(1 for lat in latencies if lat > drop_threshold)
        delayed_pct = (delayed_count / total_ticks * 100.0) if total_ticks else 0.0

        hitches_50ms = sum(1 for lat in latencies if lat > 50.0)
        freezes_100ms = sum(1 for lat in latencies if lat > 100.0)

        return {
            "total_ticks": total_ticks,
            "sample_count": total_ticks,
            "min_latency_ms": min_lat,
            "avg_latency_ms": avg_lat,
            "p50_latency_ms": p50,
            "p90_latency_ms": p90,
            "p95_latency_ms": p95,
            "p99_latency_ms": p99,
            "max_latency_ms": max_lat,
            "max_hitch_ms": max_hitch,
            "delayed_ticks": delayed_count,
            "delayed_pct": round(delayed_pct, 1),
            "scheduling_delays_33ms": sum(1 for lat in latencies if lat > 33.3),
            # Backward compatibility aliases for delayed scheduling ticks
            "dropped_frames": delayed_count,
            "dropped_pct": round(delayed_pct, 1),
            "hitches_50ms": hitches_50ms,
            "freezes_100ms": freezes_100ms,
            "rendered_frames": None,
            **metadata,
        }

    def stop(self) -> None:
        """Stop recurring GLib heartbeat monitor."""
        self._running = False
        if self in _active_watchdogs:
            _active_watchdogs.remove(self)
        if self._source_id:
            GLib.source_remove(self._source_id)
            self._source_id = 0


@dataclass(frozen=True)
class OperationObservation:
    status: str
    action_s: float | None
    settle_s: float
    sampling_s: float
    wall_s: float
    stats: dict[str, Any]
    value: Any = None
    reason: str | None = None
    priming_s: float = 0.0
    post_action_heartbeat_s: float | None = None

    @classmethod
    def inapplicable(cls, reason: str, watchdog: HeartbeatWatchdog | None = None):
        watchdog = watchdog or (_active_watchdogs[-1] if _active_watchdogs else HeartbeatWatchdog())
        return cls("inapplicable", None, 0, 0, 0, watchdog.get_stats_slice(0, 0), reason=reason)

    def as_metrics(self) -> dict[str, Any]:
        return {
            **self.stats,
            "status": self.status,
            "reason": self.reason,
            "elapsed_s": self.action_s,
            "action_s": self.action_s,
            "settle_s": self.settle_s,
            "sampling_s": self.sampling_s,
            "priming_s": self.priming_s,
            "post_action_heartbeat_s": self.post_action_heartbeat_s,
            "observation_wall_s": self.wall_s,
        }

    # Existing pane callers round elapsed values and check applicability with >0.
    # Keep those reads nullable until they consume the explicit operation status.
    def __round__(self, ndigits=None):
        return round(self.action_s, ndigits) if self.action_s is not None else None

    def __gt__(self, other: float) -> bool:
        return self.action_s is not None and self.action_s > other


class MeasuredDuration(float):
    """Legacy numeric adapter; new consumers must use observation.as_metrics()."""

    observation: OperationObservation

    def __new__(cls, observation: OperationObservation):
        instance = super().__new__(cls, observation.action_s or 0.0)
        instance.observation = observation
        return instance


@phase("ui.observation")
def observe_operation(
    start: Callable[[Callable[[Any], None], Callable[[Exception], None]], None],
    *,
    is_complete: Callable[[], bool] | None = None,
    get_error: Callable[[], Exception | None] | None = None,
    on_ui_success: Callable[[Any], None] | None = None,
    watchdog: HeartbeatWatchdog | None = None,
    settle_ms: int = 50,
    timeout_s: float = 30.0,
) -> OperationObservation:
    """Observe explicit main-loop completion, never merely dispatch or old rows.

    start receives single-use success(value) and error(exception) callbacks.
    Alternatively supply predicates tied to this operation's changed state.
    All callbacks/predicates execute on GTK's thread. Blocking work must use
    run_loop_background_task in an owned process. Local use has a soft deadline;
    an owned process supplies the hard deadline even if GTK stops dispatching.
    """
    if timeout_s <= 0 or settle_ms < 0:
        raise ValueError("Positive timeout and nonnegative settle time required")
    owned_watchdog = watchdog is None and not _active_watchdogs
    watchdog = watchdog or (_active_watchdogs[-1] if _active_watchdogs else HeartbeatWatchdog())
    if owned_watchdog:
        watchdog.start()
    if not watchdog._running:
        raise RuntimeError("Operation observation requires a running watchdog")
    loop = GLib.MainLoop()
    sources: set[int] = set()
    active = True
    completed = False
    launched = False
    error: Exception | None = None
    result: Any = None
    t0 = time.perf_counter()
    action_start = t0
    action_end: float | None = None
    start_tick = watchdog.mark_point()
    completion_tick = start_tick
    priming_tick = start_tick
    sampled_at: float | None = None

    def expired() -> bool:
        nonlocal active, error
        if time.perf_counter() - t0 < timeout_s:
            return False
        active = False
        error = TimeoutError("Operation exceeded its bounded deadline")
        loop.quit()
        return True

    def schedule(delay_ms: int, callback: Callable[[], bool]) -> None:
        source = 0

        def dispatch() -> bool:
            keep = callback()
            if not keep:
                sources.discard(source)
            return keep

        source = GLib.timeout_add(delay_ms, dispatch)
        sources.add(source)

    def fail(exc: Exception) -> None:
        nonlocal error, completed
        if active and not completed and not expired():
            completed = True
            error = exc
            loop.quit()

    def succeed(value: Any = None) -> None:
        nonlocal result, completed, action_end, completion_tick, error
        if not active or completed or expired():
            return
        completed = True
        try:
            if on_ui_success:
                on_ui_success(value)
            result = value
            action_end = time.perf_counter()
            completion_tick = watchdog.mark_point()
        except Exception as exc:
            error = exc
            loop.quit()

    def advance() -> bool:
        nonlocal launched, action_start, start_tick, sampled_at, error
        now = time.perf_counter()
        if expired():
            # A worker may still own paths/DBs. The parent kills the entire child
            # before removing scratch; do not unwind the environment underneath it.
            return False
        try:
            if not launched:
                if watchdog.mark_point() <= priming_tick:
                    return True
                launched = True
                start_tick = watchdog.mark_point()
                action_start = time.perf_counter()
                start(succeed, fail)
            if not completed:
                exc = get_error() if get_error else None
                if exc is not None:
                    fail(exc)
                elif is_complete is not None and is_complete():
                    succeed()
            if action_end is not None:
                if watchdog.mark_point() > completion_tick and sampled_at is None:
                    sampled_at = time.perf_counter()
                if sampled_at is not None and now >= action_end + settle_ms / 1000:
                    loop.quit()
                    return False
        except Exception as exc:
            error = exc
            loop.quit()
        return error is None

    try:
        with operation_deadline(timeout_s):
            schedule(1, advance)
            loop.run()
    finally:
        active = False
        for source in sources:
            GLib.source_remove(source)
        if owned_watchdog:
            watchdog.stop()
    if error is not None:
        raise error
    if action_end is None or sampled_at is None:
        raise RuntimeError("Operation exited without completion and a post-action heartbeat")
    finished_at = time.perf_counter()
    record_interval("observer.priming", t0, action_start)
    record_interval("ui.action", action_start, action_end)
    record_interval("observer.settle_and_sampling", action_end, finished_at)
    after_action_s = finished_at - action_end
    settling_s = min(after_action_s, settle_ms / 1000)
    return OperationObservation(
        status="completed",
        action_s=action_end - action_start,
        settle_s=settling_s,
        sampling_s=max(0.0, after_action_s - settling_s),
        wall_s=finished_at - t0,
        stats=watchdog.get_stats_slice(start_tick, watchdog.mark_point()),
        value=result,
        priming_s=action_start - t0,
        post_action_heartbeat_s=sampled_at - action_end,
    )


def run_loop_task(
    task_fn: Callable[[], None], settle_ms: int = 50, timeout_s: float = 30.0
) -> MeasuredDuration:
    def start(done, fail):
        task_fn()
        done(None)

    return MeasuredDuration(observe_operation(start, settle_ms=settle_ms, timeout_s=timeout_s))


def run_loop_background_task(
    bg_task: Callable[[], Any],
    on_ui_success: Callable[[Any], None] | None = None,
    settle_ms: int = 50,
    timeout_s: float = 30.0,
) -> tuple[Any, MeasuredDuration]:
    """Own non-cancellable run_in_background work at the session process boundary."""
    if not is_owned_process():
        raise RuntimeError("Background benchmark work requires run_isolated process ownership")
    from dunamodmanager.gui.utils.async_helpers import run_in_background

    def start(done, fail):
        run_in_background(bg_task, done, fail)

    observation = observe_operation(
        start, on_ui_success=on_ui_success, settle_ms=settle_ms, timeout_s=timeout_s
    )
    return observation.value, MeasuredDuration(observation)


def _scroll(
    scrolled, values: list[float], interval_ms: int, *, controller: bool = False
) -> OperationObservation:
    adjustment = scrolled.get_vadjustment()
    if adjustment is None or adjustment.get_upper() <= adjustment.get_page_size():
        return OperationObservation.inapplicable("unscrollable")
    controllers = []
    if controller:
        from gi.repository import Gtk

        controllers = [
            c for c in scrolled.observe_controllers() if isinstance(c, Gtk.EventControllerScroll)
        ]
    source = 0
    moved = False
    previous = adjustment.get_value()

    def start(done, fail):
        nonlocal source
        iterator = iter(enumerate(values, 1))

        def step() -> bool:
            nonlocal source, moved, previous
            try:
                position, value = next(iterator)
                handled = controller and any(c.emit("scroll", 0.0, value) for c in controllers)
                if not handled:
                    target = (
                        adjustment.get_value() + value * (adjustment.get_step_increment() or 40)
                        if controller
                        else value
                    )
                    adjustment.set_value(target)
                current = adjustment.get_value()
                moved = moved or current != previous
                previous = current
                if position == len(values):
                    source = 0
                    if not moved:
                        fail(RuntimeError("Scrollable adjustment did not move"))
                    else:
                        done(None)
                    return False
                return True
            except Exception as exc:
                source = 0
                fail(exc)
                return False

        source = GLib.timeout_add(interval_ms, step)

    try:
        return observe_operation(start, timeout_s=max(5, len(values) * interval_ms / 1000 + 2))
    finally:
        if source:
            GLib.source_remove(source)


def simulate_smooth_scroll(
    scrolled, duration_s: float = 1.0, fps: int = 60
) -> OperationObservation:
    """Observe adjustment movement; no rendered-frame completion is implied."""
    if fps <= 0 or duration_s <= 0:
        raise ValueError("Positive scroll duration and cadence required")
    adjustment = scrolled.get_vadjustment()
    maximum = max(0.0, adjustment.get_upper() - adjustment.get_page_size()) if adjustment else 0
    steps = max(2, int(duration_s * fps / 2))
    values = [maximum * n / steps for n in range(1, steps + 1)]
    values.extend(maximum * n / steps for n in range(steps - 1, -1, -1))
    return _scroll(scrolled, values, max(1, math.ceil(1000 / fps)))


def simulate_wheel_scroll(
    scrolled, notch_count: int = 30, interval_s: float = 0.025
) -> OperationObservation:
    """Observe scroll-controller dispatch, with direct-adjustment fallback."""
    if notch_count <= 0 or interval_s <= 0:
        raise ValueError("Positive notch count and cadence required")
    return _scroll(
        scrolled,
        [1.0] * notch_count + [-1.0] * notch_count,
        max(1, math.ceil(interval_s * 1000)),
        controller=True,
    )
