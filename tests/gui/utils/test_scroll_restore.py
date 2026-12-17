"""Behavioral tests for incremental-layout-safe GTK 4 scroll restoration."""

from __future__ import annotations

import gi
import pytest

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk  # noqa: E402

from dunamodmanager.gui.utils.scroll_restore import ScrollRestorer  # noqa: E402


def _pump_idle(limit: int = 20) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(limit):
        if not ctx.iteration(False):
            break


def test_scroll_restorer_survives_inter_frame_idle_until_target_reached() -> None:
    """Target restore survives partial-layout idle ticks and disconnects once reached."""
    adj = Gtk.Adjustment(value=0.0, lower=0.0, upper=900.0, page_size=300.0)
    restorer = ScrollRestorer(quiescence_ms=5000)
    try:
        restorer.restore(adj, 250.0, mapped=True)
        adj.set_upper(319.0)
        assert adj.get_value() == pytest.approx(19.0)

        # Inter-frame idle ticks before full validation must not cancel tracking.
        _pump_idle()
        assert restorer.is_active is True
        assert adj.get_value() == pytest.approx(19.0)

        # Reaching full height restores target and cancels tracking immediately.
        adj.set_upper(900.0)
        assert adj.get_value() == pytest.approx(250.0)
        assert restorer.is_active is False

        # Subsequent layout growth must not override manual scrolling.
        adj.set_value(40.0)
        adj.set_upper(1000.0)
        assert adj.get_value() == pytest.approx(40.0)
    finally:
        restorer.cancel()


def test_scroll_restorer_tail_tracking_follows_growth_and_respects_user_scroll() -> None:
    """Tail-tracking follows incremental growth and yields once the user scrolls up."""
    adj = Gtk.Adjustment(value=0.0, lower=0.0, upper=300.0, page_size=300.0)
    restorer = ScrollRestorer(quiescence_ms=5000)
    try:
        restorer.restore(adj, None, mapped=True)
        adj.set_upper(350.0)
        assert adj.get_value() == pytest.approx(50.0)
        _pump_idle()
        assert restorer.is_active is True

        adj.set_upper(900.0)
        assert adj.get_value() == pytest.approx(600.0)

        # Explicit scroll away from the bottom cancels tail tracking on the next layout change.
        adj.set_value(200.0)
        adj.set_upper(950.0)
        assert adj.get_value() == pytest.approx(200.0)
        assert restorer.is_active is False
    finally:
        restorer.cancel()


def test_scroll_restorer_tail_tracking_survives_page_size_growth() -> None:
    """GTK clamping value downward when page_size grows does not cancel tail tracking."""
    adj = Gtk.Adjustment(value=0.0, lower=0.0, upper=550.0, page_size=0.0)
    restorer = ScrollRestorer(quiescence_ms=5000)
    try:
        restorer.restore(adj, None, mapped=True)
        adj.set_upper(550.0)
        _pump_idle()
        assert adj.get_value() == pytest.approx(550.0)

        # Initial viewport allocation grows page_size, clamping value from 550 -> 300.
        adj.configure(adj.get_value(), 0.0, 700.0, 10.0, 100.0, 400.0)
        assert adj.get_value() == pytest.approx(300.0)
        assert restorer.is_active is True

        # Subsequent content growth must still follow the bottom edge.
        adj.set_upper(1500.0)
        assert adj.get_value() == pytest.approx(1100.0)
    finally:
        restorer.cancel()


def test_scroll_restorer_respects_stale_guard_and_idempotent_cancel() -> None:
    """When guard becomes False, pending restore cancels itself without mutating adjustment."""
    adj = Gtk.Adjustment(value=10.0, lower=0.0, upper=500.0, page_size=300.0)
    alive = [True]
    restorer = ScrollRestorer(quiescence_ms=5000)
    try:
        restorer.restore(adj, 250.0, mapped=True, guard=lambda: alive[0])
        alive[0] = False
        adj.set_upper(900.0)
        assert adj.get_value() == pytest.approx(10.0)
        assert restorer.is_active is False
        restorer.cancel()
        restorer.cancel()
    finally:
        restorer.cancel()
