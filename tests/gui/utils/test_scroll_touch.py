"""Behavioral tests for nested Gtk.ScrolledWindow touch scroll coordination."""

from __future__ import annotations

import gc
import weakref

from gi.repository import Adw, GLib, Gtk

from dunamodmanager.gui.utils.scroll_touch import (
    _has_scrollable_descendant_at,
    _is_scrolled_window_scrollable,
    configure_nested_touch_scroll,
)


def _flush_main_context(iterations: int = 20) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        ctx.iteration(False)


def test_configure_nested_touch_scroll_resolves_preferences_page_and_is_idempotent() -> None:
    page = Adw.PreferencesPage()
    scroller = configure_nested_touch_scroll(page)
    assert isinstance(scroller, Gtk.ScrolledWindow)
    assert configure_nested_touch_scroll(page) is scroller
    assert configure_nested_touch_scroll(scroller) is scroller


def test_scrollable_inner_scroller_is_detected_and_non_scrollable_is_ignored() -> None:
    win = Adw.ApplicationWindow(default_width=500, default_height=500)
    outer = Gtk.ScrolledWindow()
    outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    configure_nested_touch_scroll(outer)

    body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)

    # Tall inner scroller with overflowing content (should be detected as scrollable).
    inner_scrollable = Gtk.ScrolledWindow()
    inner_scrollable.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
    inner_scrollable.set_min_content_height(100)
    inner_scrollable.set_max_content_height(100)
    tall_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    for idx in range(25):
        tall_box.append(Gtk.Label(label=f"Line {idx}"))
    inner_scrollable.set_child(tall_box)
    body.append(inner_scrollable)

    # Short inner scroller whose content fits without scrolling.
    inner_static = Gtk.ScrolledWindow()
    inner_static.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.NEVER)
    inner_static.set_min_content_height(40)
    inner_static.set_child(Gtk.Label(label="Short"))
    body.append(inner_static)

    plain_label = Gtk.Label(label="Outer page text")
    body.append(plain_label)

    outer.set_child(body)
    win.set_content(outer)
    Gtk.Widget.set_visible(win, True)
    _flush_main_context()

    try:
        assert _is_scrolled_window_scrollable(inner_scrollable) is True
        assert _is_scrolled_window_scrollable(inner_static) is False

        ok, s_bounds = inner_scrollable.compute_bounds(outer)
        assert ok
        assert (
            _has_scrollable_descendant_at(
                outer,
                s_bounds.origin.x + s_bounds.size.width / 2,
                s_bounds.origin.y + s_bounds.size.height / 2,
            )
            is True
        )

        ok, ns_bounds = inner_static.compute_bounds(outer)
        assert ok
        assert (
            _has_scrollable_descendant_at(
                outer,
                ns_bounds.origin.x + ns_bounds.size.width / 2,
                ns_bounds.origin.y + ns_bounds.size.height / 2,
            )
            is False
        )

        ok, lbl_bounds = plain_label.compute_bounds(outer)
        assert ok
        assert (
            _has_scrollable_descendant_at(
                outer,
                lbl_bounds.origin.x + lbl_bounds.size.width / 2,
                lbl_bounds.origin.y + lbl_bounds.size.height / 2,
            )
            is False
        )
    finally:
        win.destroy()


def test_configure_nested_touch_scroll_does_not_leak_scroller() -> None:
    scroller = Gtk.ScrolledWindow()
    configure_nested_touch_scroll(scroller)
    ref = weakref.ref(scroller)
    del scroller
    gc.collect()
    assert ref() is None


def test_resizable_box_handle_yields_outer_touch_scroll() -> None:
    from dunamodmanager.gui.components.resizable_box import ResizableBox

    win = Adw.ApplicationWindow(default_width=500, default_height=500)
    outer = Gtk.ScrolledWindow()
    outer.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
    configure_nested_touch_scroll(outer)

    resizable = ResizableBox(Gtk.Label(label="content"), initial_height=160)
    outer.set_child(resizable)
    win.set_content(outer)
    Gtk.Widget.set_visible(win, True)
    _flush_main_context()

    try:
        ok, handle_bounds = resizable._handle.compute_bounds(outer)
        assert ok
        assert (
            _has_scrollable_descendant_at(
                outer,
                handle_bounds.origin.x + handle_bounds.size.width / 2,
                handle_bounds.origin.y + handle_bounds.size.height / 2,
            )
            is True
        )
    finally:
        win.destroy()
