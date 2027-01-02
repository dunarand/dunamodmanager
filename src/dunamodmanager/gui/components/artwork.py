"""Display asynchronous artwork without flashing the missing-image icon."""

from __future__ import annotations

import weakref
from collections.abc import Hashable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk

from dunamodmanager.gui.constants import LOADING_INDICATOR_DELAY_MS
from dunamodmanager.gui.utils.async_helpers import DebounceTimer


class Artwork:
    """Keep the artwork slot stable and own the loading indicator for it."""

    def __init__(self, picture: Gtk.Picture, fallback: Gtk.Widget) -> None:
        self.picture = picture
        self.stack = Gtk.Stack()
        self.spinner = Gtk.Spinner(halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.spinner.add_css_class("dim-label")
        self.stack.add_named(fallback, "placeholder")
        self.stack.add_named(picture, "picture")
        self.stack.add_named(self.spinner, "loading")
        self._delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)
        self._key: Hashable | None = None
        self._request = 0
        self._pending = False
        self._has_result = False

        owner_ref = weakref.ref(self)

        def mapped(_stack: Gtk.Stack) -> None:
            if (owner := owner_ref()) is not None:
                owner._schedule_indicator()

        def unmapped(_stack: Gtk.Stack) -> None:
            if (owner := owner_ref()) is not None:
                owner._hide_indicator()

        self.stack.connect("map", mapped)
        self.stack.connect("unmap", unmapped)

    def begin(self, key: Hashable) -> int:
        """Keep a settled result during a refresh of the same item."""
        self._hide_indicator()
        self._request += 1
        self._pending = True
        if key != self._key or not self._has_result:
            self._key = key
            self._has_result = False
            self.picture.set_paintable(None)
            self.stack.set_visible_child_name("picture")
        self._schedule_indicator()
        return self._request

    def complete(self, request: int, paintable: Gdk.Paintable | None) -> bool:
        if request != self._request or not self._pending:
            return False
        self._pending = False
        self._has_result = True
        self._hide_indicator()
        self.picture.set_paintable(paintable)
        self.stack.set_visible_child_name("picture" if paintable is not None else "placeholder")
        return True

    def set_preview(self, request: int, paintable: Gdk.Paintable) -> bool:
        """Display an already-cached lower-resolution cover while an upgrade loads."""
        if request != self._request or not self._pending:
            return False
        self._has_result = True
        self._hide_indicator()
        self.picture.set_paintable(paintable)
        self.stack.set_visible_child_name("picture")
        return True

    def reset(self) -> None:
        """Clear the slot and invalidate callbacks for the previous item."""
        self._key = None
        self._has_result = False
        self.picture.set_paintable(None)
        self.cancel()

    def cancel(self) -> None:
        """Cancel pending work and keep any settled artwork."""
        self._pending = False
        self._request += 1
        self._hide_indicator()
        if not self._has_result:
            self.stack.set_visible_child_name("placeholder")

    def _schedule_indicator(self) -> None:
        if not self._pending or self._has_result or not self.stack.get_mapped():
            return
        owner_ref = weakref.ref(self)

        def show() -> None:
            if (owner := owner_ref()) is not None:
                owner.stack.set_visible_child_name("loading")
                owner.spinner.start()

        self._delay.start(show)

    def _hide_indicator(self) -> None:
        self._delay.cancel()
        self.spinner.stop()
        if self.stack.get_visible_child_name() == "loading":
            self.stack.set_visible_child_name("picture")
