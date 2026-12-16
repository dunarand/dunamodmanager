"""Incremental-layout-safe scroll restoration helper for GTK 4."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from gi.repository import GLib, GObject, Gtk

logger = logging.getLogger(__name__)

# Strictly lower priority than GTK's G_PRIORITY_LOW (300) incremental TextView validation.
_SETTLE_IDLE_PRIORITY = GLib.PRIORITY_LOW + 10
_DEFAULT_QUIESCENCE_MS = 250


def _coerce_float(value: Any, default: float = 0.0) -> float:
    return (
        float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else default
    )


def _resolve_adjustment(target: Any) -> Gtk.Adjustment | None:
    if target is None:
        return None
    if hasattr(target, "get_vadjustment"):
        return target.get_vadjustment()
    if hasattr(target, "get_upper") and hasattr(target, "set_value"):
        return target
    return None


class ScrollRestorer:
    """Tracks Gtk.Adjustment growth across frames to restore scroll without premature clamping.

    GTK 4 widgets such as Gtk.TextView and Gtk.ColumnView validate and allocate
    incrementally across multiple frame-clock ticks under CPU load. A one-shot
    GLib.idle_add() can fire in an inter-frame gap while adjustment.upper is
    still smaller than the target, silently clamping set_value() and losing the
    scroll target. This helper tracks ``adjustment::changed`` until the target
    is reached or layout quiesces, and cleans up all handlers/sources on cancel.
    """

    def __init__(self, *, quiescence_ms: int = _DEFAULT_QUIESCENCE_MS) -> None:
        self._quiescence_ms = max(1, int(quiescence_ms))
        self._adj: Any = None
        self._changed_handler_id: int = 0
        self._idle_source_id: int = 0
        self._timeout_source_id: int = 0

    @property
    def is_active(self) -> bool:
        return bool(self._idle_source_id or self._timeout_source_id or self._changed_handler_id)

    def cancel(self) -> None:
        """Disconnect signal handlers and remove pending GLib sources. Idempotent."""
        if self._idle_source_id:
            sid = self._idle_source_id
            self._idle_source_id = 0
            try:
                GLib.source_remove(sid)
            except Exception as err:
                logger.debug("Failed removing scroll restore idle source: %s", err)
        if self._timeout_source_id:
            sid = self._timeout_source_id
            self._timeout_source_id = 0
            try:
                GLib.source_remove(sid)
            except Exception as err:
                logger.debug("Failed removing scroll restore timeout source: %s", err)
        adj = self._adj
        handler_id = self._changed_handler_id
        self._adj = None
        self._changed_handler_id = 0
        if adj is not None and handler_id:
            try:
                if hasattr(adj, "handler_is_connected") and adj.handler_is_connected(handler_id):
                    adj.disconnect(handler_id)
            except Exception as err:
                logger.debug("Failed disconnecting scroll restore adjustment handler: %s", err)

    def restore(
        self,
        scrolled_or_adj: Any,
        target: float | None = None,
        *,
        mapped: bool = True,
        guard: Callable[[], bool] | None = None,
        target_fn: Callable[[Any], tuple[float, bool] | None] | None = None,
    ) -> None:
        """Restore vertical scroll to ``target`` (or bottom when ``target is None``).

        Args:
            scrolled_or_adj: A Gtk.ScrolledWindow (or widget exposing get_vadjustment)
                or a Gtk.Adjustment directly.
            target: Target scroll value, or ``None`` to track the bottom edge.
            mapped: When False, applies once immediately without arming async tracking.
            guard: Optional callback returning False when the owner is stale/closed.
            target_fn: Optional callback ``(adj) -> (value, reached) | None`` for dynamic
                targets (such as centering a row once ``upper`` and ``page_size`` settle).
        """
        self.cancel()
        adj = _resolve_adjustment(scrolled_or_adj)
        if adj is None:
            return
        if guard is not None and not guard():
            return

        has_applied = False
        last_applied_value = 0.0
        last_upper = _coerce_float(adj.get_upper())

        def _apply() -> bool:
            nonlocal has_applied, last_applied_value, last_upper
            if guard is not None and not guard():
                self.cancel()
                return True

            lower = _coerce_float(adj.get_lower())
            upper = _coerce_float(adj.get_upper())
            page_size = _coerce_float(adj.get_page_size())
            max_value = max(lower, upper - page_size)

            # Respect explicit user/caller scroll away from bottom while tail-tracking,
            # while ignoring GTK clamping when page_size grows (e.g. initial allocation/resize).
            if target is None and target_fn is None and has_applied and upper >= last_upper:
                current = _coerce_float(adj.get_value())
                expected = max(lower, min(last_applied_value, max_value))
                if abs(current - expected) > 1.0 and abs(current - max_value) > 1.0:
                    self.cancel()
                    return True

            if target_fn is not None:
                computed = target_fn(adj)
                if computed is None:
                    last_upper = upper
                    return False
                raw_target, reached = computed
                clamped = max(lower, min(float(raw_target), max_value))
                adj.set_value(clamped)
                has_applied = True
                last_applied_value = _coerce_float(adj.get_value(), clamped)
                last_upper = upper
                return bool(reached)

            if target is None:
                adj.set_value(max_value)
                has_applied = True
                last_applied_value = _coerce_float(adj.get_value(), max_value)
                last_upper = upper
                return False

            clamped = max(lower, min(float(target), max_value))
            adj.set_value(clamped)
            has_applied = True
            last_applied_value = _coerce_float(adj.get_value(), clamped)
            last_upper = upper
            return max_value >= float(target)

        if not mapped:
            _apply()
            return

        def _on_quiescence() -> bool:
            self._timeout_source_id = 0
            if not has_applied and (guard is None or guard()):
                _apply()
            self.cancel()
            return GLib.SOURCE_REMOVE

        def _arm_quiescence() -> None:
            if self._timeout_source_id:
                sid = self._timeout_source_id
                self._timeout_source_id = 0
                try:
                    GLib.source_remove(sid)
                except Exception as err:
                    logger.debug("Failed resetting scroll restore quiescence timer: %s", err)
            sid = GLib.timeout_add(self._quiescence_ms, _on_quiescence)
            if isinstance(sid, int) and sid > 0:
                self._timeout_source_id = sid

        def _on_changed(_adj: Any) -> None:
            if _apply():
                self.cancel()
                return
            _arm_quiescence()

        def _on_idle() -> bool:
            self._idle_source_id = 0
            if _apply():
                self.cancel()
                return GLib.SOURCE_REMOVE
            # Keep listening for incremental adjustment growth until quiescence.
            if self._changed_handler_id and not self._timeout_source_id:
                _arm_quiescence()
            elif not self._changed_handler_id:
                self.cancel()
            return GLib.SOURCE_REMOVE

        self._adj = adj
        if isinstance(adj, GObject.Object):
            self._changed_handler_id = int(adj.connect("changed", _on_changed))
            _arm_quiescence()

        idle_completed = False

        def _run_idle() -> bool:
            nonlocal idle_completed
            idle_completed = True
            return _on_idle()

        sid = GLib.idle_add(_run_idle, priority=_SETTLE_IDLE_PRIORITY)
        if isinstance(sid, int) and sid > 0 and not idle_completed and self._adj is adj:
            self._idle_source_id = sid
