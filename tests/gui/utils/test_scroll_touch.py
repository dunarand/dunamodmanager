"""Behavioral tests for touch-friendly nested Gtk.ScrolledWindow configuration."""

from __future__ import annotations

from gi.repository import Gtk

from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller


def test_configure_touch_friendly_nested_scroller_disables_overlay_with_default_style() -> None:
    inner = Gtk.ScrolledWindow()
    configure_touch_friendly_nested_scroller(inner)
    assert inner.get_overlay_scrolling() is False
    assert not inner.has_css_class("nested-touch-scroll")
