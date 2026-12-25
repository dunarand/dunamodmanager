"""Touch-friendly configuration for nested Gtk.ScrolledWindow containers."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

_NESTED_SCROLL_CLASS = "nested-touch-scroll"


def _find_scrolled_window(widget: Gtk.Widget) -> Gtk.ScrolledWindow | None:
    """Return widget itself if it is a Gtk.ScrolledWindow, or its internal scroller child."""
    if isinstance(widget, Gtk.ScrolledWindow):
        return widget
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.ScrolledWindow):
            return child
        child = child.get_next_sibling()
    return None


def configure_nested_touch_scroll(widget: Gtk.Widget) -> Gtk.ScrolledWindow | None:
    """Resolve and return the underlying Gtk.ScrolledWindow without altering GTK gestures.

    Previously this attached a ``begin -> DENIED`` hook to GTK 4's internal
    ``touch_only`` gesture controllers on outer scrolled windows, which interfered
    with dragging nested scrollbars. Keep GTK's internal gesture state machine
    intact and use :func:`configure_touch_friendly_nested_scroller` on inner
    scrolled windows so their scrollbars stay visible and easy to grab on touch.
    """
    return _find_scrolled_window(widget)


def configure_touch_friendly_nested_scroller(scroller: Gtk.ScrolledWindow) -> None:
    """Keep a nested Gtk.ScrolledWindow's scrollbars permanently visible and touch-sized."""
    scroller.set_overlay_scrolling(False)
    scroller.add_css_class(_NESTED_SCROLL_CLASS)


__all__ = [
    "Adw",
    "configure_nested_touch_scroll",
    "configure_touch_friendly_nested_scroller",
]
