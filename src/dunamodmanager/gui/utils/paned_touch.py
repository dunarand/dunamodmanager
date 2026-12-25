"""Touch-safe Gtk.Paned configuration that preserves divider panning without stealing taps."""

from __future__ import annotations

import weakref
from typing import cast

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

# Matches GTK's internal TOUCH_EXTRA_AREA_WIDTH in gtkpaned.c so touch-dragging
# feels identical while interactive controls near the divider stay clickable.
PANED_TOUCH_EXTRA_AREA_WIDTH = 50

_INTERACTIVE_WIDGET_TYPES: tuple[type, ...] = (
    Gtk.Button,
    Gtk.MenuButton,
    Adw.SplitButton,
    Gtk.CheckButton,
    Gtk.Switch,
    Gtk.Editable,
    Gtk.TextView,
    Gtk.Scale,
    Gtk.Scrollbar,
    Gtk.DropDown,
    Gtk.Expander,
)

_TOUCH_SAFE_GESTURE_ATTR = "_dmm_touch_safe_pan_gesture"


def _find_handle_widget(paned: Gtk.Paned) -> Gtk.Widget | None:
    """Return the internal separator handle widget of a Gtk.Paned, if present."""
    child = paned.get_first_child()
    while child is not None:
        if child.get_css_name() == "separator":
            return child
        child = child.get_next_sibling()
    return None


def _is_handle_active(paned: Gtk.Paned) -> bool:
    """Return True when both paned children are visible and the divider can move."""
    start_child = paned.get_start_child()
    end_child = paned.get_end_child()
    if start_child is None or end_child is None:
        return False
    if not (start_child.get_visible() and end_child.get_visible()):
        return False
    handle = _find_handle_widget(paned)
    if handle is not None and not handle.get_visible():
        return False
    return True


def _is_within_touch_zone(
    paned: Gtk.Paned,
    x: float,
    y: float,
    *,
    extra_width: int = PANED_TOUCH_EXTRA_AREA_WIDTH,
) -> bool:
    """Return True if (x, y) in paned coordinates lies within the divider's touch grab zone."""
    orientation = paned.get_orientation()
    handle = _find_handle_widget(paned)
    if handle is not None:
        ok, bounds = handle.compute_bounds(paned)
        if ok:
            if orientation == Gtk.Orientation.HORIZONTAL:
                return (
                    (bounds.origin.x - extra_width)
                    <= x
                    <= (bounds.origin.x + bounds.size.width + extra_width)
                )
            return (
                (bounds.origin.y - extra_width)
                <= y
                <= (bounds.origin.y + bounds.size.height + extra_width)
            )

    pos = paned.get_position()
    if orientation == Gtk.Orientation.HORIZONTAL:
        if paned.get_direction() == Gtk.TextDirection.RTL:
            width = paned.get_width()
            if width > 0:
                pos = width - pos
        return abs(x - pos) <= extra_width
    return abs(y - pos) <= extra_width


def is_interactive_target(container: Gtk.Widget, x: float, y: float) -> bool:
    """Return True when the widget picked at (x, y) is an interactive child control."""
    target = container.pick(x, y, Gtk.PickFlags.DEFAULT)
    widget: Gtk.Widget | None = target
    while widget is not None and widget is not container:
        if isinstance(widget, _INTERACTIVE_WIDGET_TYPES):
            return True
        widget = widget.get_parent()
    return False


def has_active_modal_dialog(widget: Gtk.Widget) -> bool:
    """Return True if the widget's hosting window currently presents a modal dialog."""
    root = widget.get_root()
    if root is None:
        return False
    get_visible_dialog = getattr(root, "get_visible_dialog", None)
    if callable(get_visible_dialog) and get_visible_dialog() is not None:
        return True
    if isinstance(root, Gtk.Window):
        toplevels = Gtk.Window.get_toplevels()
        for idx in range(toplevels.get_n_items()):
            win = toplevels.get_item(idx)
            if (
                isinstance(win, Gtk.Window)
                and win is not root
                and win.get_visible()
                and win.get_modal()
                and win.get_transient_for() is root
            ):
                return True
    return False


_is_interactive_target = is_interactive_target


def configure_touch_safe_paned(
    paned: Gtk.Paned,
    *,
    extra_width: int = PANED_TOUCH_EXTRA_AREA_WIDTH,
) -> Gtk.GesturePan:
    """Prevent Gtk.Paned's built-in touch pan gesture from swallowing taps on nearby controls.

    GTK's GtkPaned installs a CAPTURE-phase touch-only GtkGesturePan that unconditionally
    claims TOUCH_BEGIN within ±50px of the divider, preventing touch taps on adjacent
    buttons, checkboxes, and header controls. This helper disables GTK's built-in pan
    gesture and attaches a replacement touch-only GtkGesturePan that:
      - denies sequences starting on interactive child controls,
      - defers claiming until actual pan motion occurs (preserving taps on list rows), and
      - preserves the same ±50px touch-drag zone on non-interactive areas.
    """
    existing = getattr(paned, _TOUCH_SAFE_GESTURE_ATTR, None)
    if isinstance(existing, Gtk.GesturePan):
        return existing

    controllers = paned.observe_controllers()
    for idx in range(controllers.get_n_items()):
        ctrl = controllers.get_item(idx)
        if isinstance(ctrl, Gtk.GesturePan):
            ctrl.set_propagation_phase(Gtk.PropagationPhase.NONE)

    pan_gesture = Gtk.GesturePan(orientation=paned.get_orientation())
    pan_gesture.set_touch_only(True)
    pan_gesture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)

    paned_ref = weakref.ref(paned)
    drag_state: dict[str, int | bool] = {"active": False, "start_pos": 0}

    def _on_drag_begin(gesture: Gtk.GestureDrag, start_x: float, start_y: float) -> None:
        owner = paned_ref()
        if owner is None:
            drag_state["active"] = False
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        if (
            not _is_handle_active(owner)
            or not _is_within_touch_zone(owner, start_x, start_y, extra_width=extra_width)
            or _is_interactive_target(owner, start_x, start_y)
        ):
            drag_state["active"] = False
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        drag_state["active"] = True
        drag_state["start_pos"] = owner.get_position()

    def _on_pan(
        gesture: Gtk.GesturePan,
        _direction: Gtk.PanDirection,
        _offset: float,
    ) -> None:
        owner = paned_ref()
        if owner is None or not drag_state["active"]:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        ok, offset_x, offset_y = gesture.get_offset()
        if not ok:
            return
        if owner.get_orientation() == Gtk.Orientation.HORIZONTAL:
            delta = -offset_x if owner.get_direction() == Gtk.TextDirection.RTL else offset_x
        else:
            delta = offset_y
        start_pos = cast(int, drag_state["start_pos"])
        new_pos = round(start_pos + delta)
        min_pos = int(owner.get_property("min-position"))
        max_pos = int(owner.get_property("max-position"))
        if max_pos >= min_pos:
            new_pos = max(min_pos, min(max_pos, new_pos))
        owner.set_position(new_pos)

    def _on_drag_end(_gesture: Gtk.GestureDrag, _offset_x: float, _offset_y: float) -> None:
        drag_state["active"] = False

    def _on_cancel(_gesture: Gtk.Gesture, _sequence: object) -> None:
        drag_state["active"] = False

    pan_gesture.connect("drag-begin", _on_drag_begin)
    pan_gesture.connect("pan", _on_pan)
    pan_gesture.connect("drag-end", _on_drag_end)
    pan_gesture.connect("cancel", _on_cancel)

    paned.add_controller(pan_gesture)
    setattr(paned, _TOUCH_SAFE_GESTURE_ATTR, pan_gesture)
    return pan_gesture
