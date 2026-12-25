"""Behavioral tests for touch-friendly nested Gtk.ScrolledWindow configuration."""

from __future__ import annotations

from gi.repository import Adw, Gtk

from dunamodmanager.gui.utils.scroll_touch import (
    configure_nested_touch_scroll,
    configure_touch_friendly_nested_scroller,
)


def test_configure_nested_touch_scroll_resolves_preferences_page() -> None:
    page = Adw.PreferencesPage()
    scroller = configure_nested_touch_scroll(page)
    assert isinstance(scroller, Gtk.ScrolledWindow)
    assert configure_nested_touch_scroll(scroller) is scroller


def test_configure_nested_touch_scroll_does_not_alter_builtin_gestures() -> None:
    outer = Gtk.ScrolledWindow()
    before = []
    ctrls = outer.observe_controllers()
    for i in range(ctrls.get_n_items()):
        c = ctrls.get_item(i)
        if isinstance(c, Gtk.GestureSingle):
            before.append((c, c.get_propagation_phase()))

    configure_nested_touch_scroll(outer)

    for c, phase in before:
        assert c.get_propagation_phase() == phase


def test_configure_touch_friendly_nested_scroller_disables_overlay_with_default_style() -> None:
    inner = Gtk.ScrolledWindow()
    configure_touch_friendly_nested_scroller(inner)
    assert inner.get_overlay_scrolling() is False
    assert not inner.has_css_class("nested-touch-scroll")
