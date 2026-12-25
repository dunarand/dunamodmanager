"""Monitor-aware default window and dialog sizing helpers."""

from __future__ import annotations

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk


def _resolve_monitor(parent: Gtk.Window | None = None) -> Gdk.Monitor | None:
    """Return the monitor hosting parent, or the primary default display monitor."""
    display = parent.get_display() if parent is not None else Gdk.Display.get_default()
    if display is None:
        return None
    if parent is not None:
        surface = parent.get_surface()
        if surface is not None:
            monitor = display.get_monitor_at_surface(surface)
            if monitor is not None:
                return monitor
    monitors = display.get_monitors()
    if monitors.get_n_items() > 0:
        item = monitors.get_item(0)
        if isinstance(item, Gdk.Monitor):
            return item
    return None


def clamp_size_to_monitor(
    width: int,
    height: int,
    *,
    parent: Gtk.Window | None = None,
    min_width: int = 360,
    min_height: int = 320,
    max_fraction: float = 0.9,
) -> tuple[int, int]:
    """Clamp requested (width, height) so dialogs do not overflow constrained displays."""
    monitor = _resolve_monitor(parent)
    if monitor is None:
        return width, height
    geometry = monitor.get_geometry()
    if geometry.width <= 0 or geometry.height <= 0:
        return width, height
    max_w = max(min_width, int(geometry.width * max_fraction))
    max_h = max(min_height, int(geometry.height * max_fraction))
    return min(width, max_w), min(height, max_h)


def set_clamped_default_size(
    window: Gtk.Window,
    width: int,
    height: int,
    *,
    parent: Gtk.Window | None = None,
    min_width: int = 360,
    min_height: int = 320,
    max_fraction: float = 0.9,
) -> tuple[int, int]:
    """Set a window's default size clamped to the active monitor's usable dimensions."""
    clamped_w, clamped_h = clamp_size_to_monitor(
        width,
        height,
        parent=parent,
        min_width=min_width,
        min_height=min_height,
        max_fraction=max_fraction,
    )
    window.set_default_size(clamped_w, clamped_h)
    return clamped_w, clamped_h
