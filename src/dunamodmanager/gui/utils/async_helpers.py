"""Asynchronous helpers and timers for GTK 4 / libadwaita UI."""

import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Any

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib

logger = logging.getLogger(__name__)

# Global thread pool for background tasks
_executor = ThreadPoolExecutor(max_workers=4)
_heavy_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="DMM-Heavy")
_task_lock = threading.RLock()
_pending_tasks: set[Future[None]] = set()
_accepting_tasks = True


def is_window_game_current(window: object, game_id: str, active_game_id: str) -> bool:
    """Check a UI callback's owner and captured game on the GTK thread."""
    if getattr(window, "_subscriptions_cleaned", False) is True:
        return False
    if game_id == active_game_id:
        return True
    if not game_id or not active_game_id:
        return False
    from dunamodmanager.core.parser import get_game_domain

    return get_game_domain(game_id) == get_game_domain(active_game_id)


def shutdown_background_tasks(timeout: float = 5.0) -> bool:
    """Reject submissions, cancel queued tasks, and wait briefly for running tasks."""
    global _accepting_tasks
    with _task_lock:
        _accepting_tasks = False
        pending = tuple(_pending_tasks)
    _executor.shutdown(wait=False, cancel_futures=True)
    _heavy_executor.shutdown(wait=False, cancel_futures=True)
    # An executor may cancel queued futures without notifying wait() directly.
    _, unfinished = wait([future for future in pending if not future.done()], timeout=timeout)
    return not unfinished


def _forget_task(future: Future[None]) -> None:
    with _task_lock:
        _pending_tasks.discard(future)


def run_in_background(
    task: Callable[..., Any],
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
    *args: Any,
    heavy: bool = False,
    **kwargs: Any,
) -> None:
    """
    Run a blocking task in a background thread.
    Callbacks `on_success` and `on_error` are executed safely on the
    main GTK UI thread via GLib.idle_add.
    """

    def _worker() -> None:
        try:
            result = task(*args, **kwargs)
            if on_success:
                cb = on_success

                def _safe_success(res: Any = result) -> bool:
                    if _accepting_tasks:
                        cb(res)
                    return False

                GLib.idle_add(_safe_success)
        except Exception as e:
            logger.exception("Background task failed: %s", e)
            if on_error:
                err_cb = on_error

                def _safe_error(err: Exception = e) -> bool:
                    if _accepting_tasks:
                        err_cb(err)
                    return False

                GLib.idle_add(_safe_error)

    executor = _heavy_executor if heavy else _executor
    with _task_lock:
        if not _accepting_tasks:
            return
        future = executor.submit(_worker)
        _pending_tasks.add(future)
        future.add_done_callback(_forget_task)


class DebounceTimer:
    """
    Debounce timer wrapping GLib.timeout_add and GLib.source_remove.
    Ensures an action is executed only after delay_ms has elapsed without new calls.
    """

    def __init__(self, delay_ms: int = 150) -> None:
        self.delay_ms = delay_ms
        self._source_id: int | None = None

    def debounce(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """Cancel any pending invocation and schedule a new one after delay_ms."""
        self.cancel()

        def _handler() -> bool:
            self._source_id = None
            try:
                callback(*args, **kwargs)
            except Exception as e:
                logger.error("Error in debounced callback: %s", e, exc_info=True)
            return GLib.SOURCE_REMOVE

        self._source_id = GLib.timeout_add(self.delay_ms, _handler)

    def start(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """Alias for debounce()."""
        self.debounce(callback, *args, **kwargs)

    def cancel(self) -> None:
        """Cancel pending timer if active."""
        if self._source_id is not None:
            GLib.source_remove(self._source_id)
            self._source_id = None


class AdaptiveDebounceTimer:
    """
    Adaptive debounce timer that invokes immediately on isolated calls
    via GLib.idle_add (0ms delay) and dynamically falls back to debouncing
    via GLib.timeout_add when calls occur rapidly in bursts (e.g. keyboard navigation).
    """

    def __init__(
        self,
        delay_ms: int = 100,
        burst_threshold_ms: int = 150,
        burst_streak_limit: int = 3,
    ) -> None:
        self.delay_ms = delay_ms
        self.burst_threshold_ms = burst_threshold_ms
        self.burst_streak_limit = burst_streak_limit
        self.source_id: int = 0
        self._last_call_time: float = 0.0
        self._streak_count: int = 0

    @property
    def is_active(self) -> bool:
        return self.source_id != 0

    def debounce(self, callback: Callable[..., Any], *args: Any, **kwargs: Any) -> int:
        """
        Schedule callback execution adaptively.
        Isolated or low-frequency calls run on the next main loop idle cycle (0ms delay).
        Burst calls occurring within burst_threshold_ms throttle via delay_ms.
        """
        self.cancel()
        now = time.monotonic()
        elapsed_ms = (now - self._last_call_time) * 1000.0
        self._last_call_time = now

        if elapsed_ms > self.burst_threshold_ms:
            self._streak_count = 1
        else:
            self._streak_count += 1

        def _handler() -> bool:
            self.source_id = 0
            if self._streak_count >= self.burst_streak_limit:
                self._streak_count = 0
            try:
                callback(*args, **kwargs)
            except Exception as e:
                logger.error("Error in debounced callback: %s", e, exc_info=True)
            return GLib.SOURCE_REMOVE

        if self._streak_count < self.burst_streak_limit:
            self.source_id = GLib.idle_add(_handler)
        else:
            self.source_id = GLib.timeout_add(self.delay_ms, _handler)

        return self.source_id

    def cancel(self) -> None:
        """Cancel pending timer or idle source if active."""
        if self.source_id != 0:
            try:
                GLib.source_remove(self.source_id)
            except Exception as e:
                logger.debug("Failed to remove adaptive debounce source: %s", e)
            self.source_id = 0

    def reset(self) -> None:
        """Cancel pending timer and reset streak count."""
        self.cancel()
        self._streak_count = 0
        self._last_call_time = 0.0
