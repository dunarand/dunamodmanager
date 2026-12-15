"""Keybinding utilities for GTK4 windows, dialogs, and popovers."""

from typing import Any, Callable

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk


def bind_escape_to_close(
    widget: Gtk.Widget,
    on_close: Callable[[], None] | None = None,
) -> Gtk.EventControllerKey:
    """
    Attach an EventControllerKey to a window or dialog that invokes close()
    (or an optional callback) when the Escape key is pressed.
    """
    key_ctrl = Gtk.EventControllerKey()

    def _on_key_pressed(_ctrl: Any, keyval: int, _keycode: int, _state: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            if on_close:
                on_close()
            elif isinstance(widget, Gtk.Window):
                widget.close()
            elif isinstance(widget, Gtk.Popover):
                widget.popdown()
            return True
        return False

    key_ctrl.connect("key-pressed", _on_key_pressed)
    widget.add_controller(key_ctrl)
    return key_ctrl
