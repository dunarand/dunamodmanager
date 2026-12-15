"""Vertically resizable frame container with a bottom drag handle."""

from __future__ import annotations

import weakref
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Graphene, Gtk

from dunamodmanager.core.i18n import translate


class ResizableBox(Gtk.Frame):
    """A framed container whose content height can be adjusted via a bottom drag handle."""

    DEFAULT_MIN_HEIGHT = 140
    DEFAULT_INITIAL_HEIGHT = 220
    DEFAULT_MAX_HEIGHT = 720
    KEYBOARD_STEP_PX = 24

    def __init__(
        self,
        content: Gtk.Widget,
        *,
        initial_height: int = DEFAULT_INITIAL_HEIGHT,
        min_height: int = DEFAULT_MIN_HEIGHT,
        max_height: int = DEFAULT_MAX_HEIGHT,
        on_height_changed: Callable[[int], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._min_height = max(1, int(min_height))
        self._max_height = max(self._min_height, int(max_height))
        self._default_height = self._clamp_height(int(initial_height))
        self._content_height = self._default_height
        self._content = content
        self._on_height_changed = on_height_changed
        self._cleaned_up = False

        self._drag_start_height = self._content_height
        self._drag_start_x = 0.0
        self._drag_start_y = 0.0
        self._drag_start_frame_y: float | None = None

        self.add_css_class("resizable-box-frame")

        outer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        outer_box.set_hexpand(True)

        content.set_hexpand(True)
        content.set_vexpand(True)
        content.set_size_request(-1, self._content_height)
        outer_box.append(content)

        self._handle = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self._handle.add_css_class("resizable-box-handle")
        self._handle.set_hexpand(True)
        self._handle.set_halign(Gtk.Align.FILL)
        self._handle.set_focusable(True)

        tooltip = translate("ui.common.resize_handle_tooltip")
        self._handle.set_tooltip_text(tooltip)
        self._handle.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])

        self._resize_cursor: Gdk.Cursor | None = Gdk.Cursor.new_from_name("ns-resize")
        self._handle.set_cursor(self._resize_cursor)

        grip = Gtk.Box()
        grip.add_css_class("resizable-box-grip")
        grip.set_halign(Gtk.Align.CENTER)
        grip.set_valign(Gtk.Align.CENTER)
        grip.set_hexpand(True)
        self._handle.append(grip)

        outer_box.append(self._handle)
        self.set_child(outer_box)

        self._controllers: list[tuple[Gtk.EventController, list[int]]] = []
        self._init_controllers()

    def _clamp_height(self, height: int) -> int:
        return max(self._min_height, min(self._max_height, int(height)))

    def _connect_controller(
        self,
        controller: Gtk.EventController,
        signals: list[tuple[str, Callable[..., Any]]],
    ) -> None:
        handler_ids: list[int] = []
        for signal_name, method in signals:
            method_ref = weakref.WeakMethod(method)

            def _dispatch(*args: Any, _ref: Any = method_ref) -> Any:
                cb = _ref()
                return cb(*args) if cb is not None else False

            handler_ids.append(controller.connect(signal_name, _dispatch))
        self._handle.add_controller(controller)
        self._controllers.append((controller, handler_ids))

    def _init_controllers(self) -> None:
        drag_gesture = Gtk.GestureDrag.new()
        drag_gesture.set_button(1)
        self._connect_controller(
            drag_gesture,
            [
                ("drag-begin", self._on_drag_begin),
                ("drag-update", self._on_drag_update),
                ("drag-end", self._on_drag_end),
                ("cancel", self._on_drag_cancel),
            ],
        )

        click_gesture = Gtk.GestureClick.new()
        click_gesture.set_button(1)
        self._connect_controller(click_gesture, [("pressed", self._on_click_pressed)])

        key_controller = Gtk.EventControllerKey.new()
        self._connect_controller(key_controller, [("key-pressed", self._on_key_pressed)])

    def _project_handle_y(self, x: float, y: float) -> float | None:
        """Project a handle-local point into the stationary outer frame's Y coordinate."""
        ok, pt = self._handle.compute_point(self, Graphene.Point().init(float(x), float(y)))
        if ok:
            return float(pt.y)
        return None

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        if self._cleaned_up:
            return
        self._drag_start_height = self._content_height
        self._drag_start_x = float(start_x)
        self._drag_start_y = float(start_y)
        self._drag_start_frame_y = self._project_handle_y(start_x, start_y)
        self._handle.add_css_class("resizing")

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        if self._cleaned_up:
            return
        cur_frame_y = self._project_handle_y(
            self._drag_start_x + float(offset_x),
            self._drag_start_y + float(offset_y),
        )
        if self._drag_start_frame_y is not None and cur_frame_y is not None:
            delta_y = cur_frame_y - self._drag_start_frame_y
        else:
            delta_y = float(offset_y)
        self.set_content_height(int(round(self._drag_start_height + delta_y)))

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, _offset_x: float, _offset_y: float) -> None:
        self._handle.remove_css_class("resizing")
        self._drag_start_frame_y = None

    def _on_drag_cancel(self, _gesture: Gtk.GestureDrag, _sequence: Any) -> None:
        self._handle.remove_css_class("resizing")
        self._drag_start_frame_y = None

    def _on_click_pressed(
        self, _gesture: Gtk.GestureClick, n_press: int, _x: float, _y: float
    ) -> None:
        if self._cleaned_up:
            return
        if n_press == 2:
            self.set_content_height(self._default_height)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if self._cleaned_up:
            return False
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        if keyval == Gdk.KEY_Up:
            self.set_content_height(self._content_height - self.KEYBOARD_STEP_PX)
            return True
        if keyval == Gdk.KEY_Down:
            self.set_content_height(self._content_height + self.KEYBOARD_STEP_PX)
            return True
        if keyval == Gdk.KEY_Home:
            self.set_content_height(self._default_height)
            return True
        return False

    def get_content_height(self) -> int:
        """Return the current clamped height of the hosted content area."""
        return self._content_height

    def set_content_height(self, height: int) -> int:
        """Clamp and apply a new height to the hosted content area."""
        clamped = self._clamp_height(height)
        if clamped == self._content_height:
            return clamped
        self._content_height = clamped
        self._content.set_size_request(-1, clamped)
        self.queue_resize()
        if self._on_height_changed is not None:
            self._on_height_changed(clamped)
        return clamped

    def cleanup(self) -> None:
        """Disconnect event controllers and release callback references."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        for controller, handler_ids in self._controllers:
            for hid in handler_ids:
                if hid and controller.handler_is_connected(hid):
                    controller.disconnect(hid)
            self._handle.remove_controller(controller)
        self._controllers.clear()
        self._on_height_changed = None
        self._resize_cursor = None
