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
_cover_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="DMM-Cover")
_task_lock = threading.RLock()
_pending_tasks: set[Future[None]] = set()
_pending_callbacks: dict[
    int, tuple[Callable[[Any], None] | None, Callable[[Exception], None] | None]
] = {}
_callback_seq = 0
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
    _cover_executor.shutdown(wait=False, cancel_futures=True)
    # An executor may cancel queued futures without notifying wait() directly.
    _, unfinished = wait([future for future in pending if not future.done()], timeout=timeout)
    with _task_lock:
        _pending_callbacks.clear()
    return not unfinished


def _forget_task(future: Future[None]) -> None:
    with _task_lock:
        _pending_tasks.discard(future)


def _deliver_callback(callback_id: int, succeeded: bool, payload: Any) -> bool:
    """Invoke and drop UI callbacks strictly on the GTK main thread."""
    with _task_lock:
        callbacks = _pending_callbacks.pop(callback_id, None)
        accepting = _accepting_tasks
    if callbacks is None or not accepting:
        return False
    on_success, on_error = callbacks
    if succeeded:
        if on_success is not None:
            on_success(payload)
    elif on_error is not None:
        on_error(payload)
    return False


class BackgroundTaskHandle:
    """Cancellable handle for a task scheduled via ``run_in_background``."""

    __slots__ = ("_future", "_callback_id", "_cancelled")

    def __init__(
        self,
        future: Future[None] | None = None,
        callback_id: int | None = None,
        *,
        cancelled: bool = False,
    ) -> None:
        self._future = future
        self._callback_id = callback_id
        self._cancelled = threading.Event()
        if cancelled:
            self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel(self) -> bool:
        """Cancel a queued task and drop any pending UI callback immediately."""
        already_cancelled = self._cancelled.is_set()
        self._cancelled.set()
        if self._callback_id is not None:
            with _task_lock:
                _pending_callbacks.pop(self._callback_id, None)
        future_cancelled = False
        if self._future is not None:
            future_cancelled = self._future.cancel()
        return (not already_cancelled) or future_cancelled


def run_in_background(
    task: Callable[..., Any],
    on_success: Callable[[Any], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
    *args: Any,
    heavy: bool = False,
    cover: bool = False,
    **kwargs: Any,
) -> BackgroundTaskHandle:
    """
    Run a blocking task in a background thread.
    Callbacks `on_success` and `on_error` are retained off the worker closure
    and executed/released safely on the main GTK UI thread via GLib.idle_add.
    Returns a cancellable handle that can abort queued work and suppress delivery.
    """
    global _callback_seq

    if cover:
        executor = _cover_executor
    elif heavy:
        executor = _heavy_executor
    else:
        executor = _executor
    with _task_lock:
        if not _accepting_tasks:
            return BackgroundTaskHandle(cancelled=True)
        callback_id: int | None = None
        if on_success is not None or on_error is not None:
            _callback_seq += 1
            callback_id = _callback_seq
            _pending_callbacks[callback_id] = (on_success, on_error)

        handle = BackgroundTaskHandle(callback_id=callback_id)

        def _worker(
            _task: Callable[..., Any] = task,
            _args: tuple[Any, ...] = args,
            _kwargs: dict[str, Any] = kwargs,
            _callback_id: int | None = callback_id,
            _handle: BackgroundTaskHandle = handle,
        ) -> None:
            if _handle.cancelled:
                return
            try:
                result = _task(*_args, **_kwargs)
            except Exception as e:
                if _handle.cancelled:
                    return
                logger.exception("Background task failed: %s", e)
                if _callback_id is not None:

                    def _dispatch_error(cid: int = _callback_id, err: Exception = e) -> bool:
                        return _deliver_callback(cid, False, err)

                    GLib.idle_add(_dispatch_error)
            else:
                if _handle.cancelled:
                    return
                if _callback_id is not None:

                    def _dispatch_success(cid: int = _callback_id, res: Any = result) -> bool:
                        return _deliver_callback(cid, True, res)

                    GLib.idle_add(_dispatch_success)

        try:
            future = executor.submit(_worker)
        except Exception:
            if callback_id is not None:
                _pending_callbacks.pop(callback_id, None)
            raise
        handle._future = future
        _pending_tasks.add(future)
        future.add_done_callback(_forget_task)
        return handle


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
