"""Touch-friendly configuration for nested Gtk.ScrolledWindow containers."""

from __future__ import annotations

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk


def configure_touch_friendly_nested_scroller(scroller: Gtk.ScrolledWindow) -> None:
    """Keep a nested Gtk.ScrolledWindow's scrollbars permanently visible with default styling."""
    scroller.set_overlay_scrolling(False)


__all__ = [
    "configure_touch_friendly_nested_scroller",
]
