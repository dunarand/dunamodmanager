"""Tests for monitor-clamped default window/dialog sizing."""

from __future__ import annotations

from types import SimpleNamespace

from gi.repository import Gtk

from dunamodmanager.gui.utils import window_sizing


def test_clamp_size_to_monitor_caps_tall_dialogs_on_handheld_displays(monkeypatch) -> None:
    fake_monitor = SimpleNamespace(get_geometry=lambda: SimpleNamespace(width=1024, height=640))
    monkeypatch.setattr(window_sizing, "_resolve_monitor", lambda _parent=None: fake_monitor)

    w, h = window_sizing.clamp_size_to_monitor(980, 740)
    assert w == int(1024 * 0.9)
    assert h == int(640 * 0.9)


def test_clamp_size_to_monitor_preserves_size_on_large_display(monkeypatch) -> None:
    fake_monitor = SimpleNamespace(get_geometry=lambda: SimpleNamespace(width=1920, height=1080))
    monkeypatch.setattr(window_sizing, "_resolve_monitor", lambda _parent=None: fake_monitor)

    assert window_sizing.clamp_size_to_monitor(760, 740) == (760, 740)


def test_clamp_size_to_monitor_respects_minimums_and_missing_monitor(monkeypatch) -> None:
    monkeypatch.setattr(window_sizing, "_resolve_monitor", lambda _parent=None: None)
    assert window_sizing.clamp_size_to_monitor(760, 740) == (760, 740)

    tiny_monitor = SimpleNamespace(get_geometry=lambda: SimpleNamespace(width=300, height=200))
    monkeypatch.setattr(window_sizing, "_resolve_monitor", lambda _parent=None: tiny_monitor)
    assert window_sizing.clamp_size_to_monitor(760, 740, min_width=400, min_height=340) == (
        400,
        340,
    )


def test_set_clamped_default_size_applies_to_window(monkeypatch) -> None:
    fake_monitor = SimpleNamespace(get_geometry=lambda: SimpleNamespace(width=1280, height=720))
    monkeypatch.setattr(window_sizing, "_resolve_monitor", lambda _parent=None: fake_monitor)

    win = Gtk.Window()
    try:
        w, h = window_sizing.set_clamped_default_size(win, 1000, 700)
        assert (w, h) == (1000, int(720 * 0.9))
        assert win.get_default_size() == (w, h)
    finally:
        win.destroy()
