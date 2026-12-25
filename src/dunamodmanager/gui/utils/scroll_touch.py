"""Touch-scrolling coordination for nested Gtk.ScrolledWindow containers."""

from __future__ import annotations

import weakref

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk

_NESTED_TOUCH_SCROLL_ATTR = "_dmm_nested_touch_scroll_configured"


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


def _is_scrolled_window_scrollable(scroller: Gtk.ScrolledWindow) -> bool:
    """Return True if the ScrolledWindow can currently scroll along at least one enabled axis."""
    h_policy, v_policy = scroller.get_policy()
    if h_policy != Gtk.PolicyType.NEVER:
        hadj = scroller.get_hadjustment()
        if hadj is not None and hadj.get_upper() > hadj.get_page_size() + 0.5:
            return True
    if v_policy != Gtk.PolicyType.NEVER:
        vadj = scroller.get_vadjustment()
        if vadj is not None and vadj.get_upper() > vadj.get_page_size() + 0.5:
            return True
    return False


def _has_scrollable_descendant_at(outer: Gtk.ScrolledWindow, x: float, y: float) -> bool:
    """Return True when (x, y) in outer coordinates hits a scrollable child or resize handle."""
    target = outer.pick(x, y, Gtk.PickFlags.DEFAULT)
    widget: Gtk.Widget | None = target
    while widget is not None and widget is not outer:
        if isinstance(widget, Gtk.ScrolledWindow) and _is_scrolled_window_scrollable(widget):
            return True
        if widget.has_css_class("resizable-box-handle"):
            return True
        widget = widget.get_parent()
    return False


def configure_nested_touch_scroll(widget: Gtk.Widget) -> Gtk.ScrolledWindow | None:
    """Yield an outer Gtk.ScrolledWindow's CAPTURE touch gestures to scrollable inner scrollers.

    GTK 4's Gtk.ScrolledWindow attaches touch-only GestureDrag/Pan/Swipe/LongPress
    controllers in GTK_PHASE_CAPTURE. When one ScrolledWindow is nested inside another
    (e.g. code blocks inside a RichTextContainer or a list scroller inside an
    Adw.PreferencesPage), the outer scroller captures touch drags first and prevents
    touch scrolling inside the inner widget.

    Denying the outer touch gesture on sequence begin whenever the touch starts inside
    a scrollable descendant ScrolledWindow lets the inner ScrolledWindow handle touch
    scrolling natively while preserving outer scrolling everywhere else.
    """
    outer = _find_scrolled_window(widget)
    if outer is None:
        return None
    if getattr(outer, _NESTED_TOUCH_SCROLL_ATTR, False):
        return outer

    outer_ref = weakref.ref(outer)

    def _on_touch_gesture_begin(
        gesture: Gtk.Gesture,
        sequence: Gdk.EventSequence | None,
    ) -> None:
        owner = outer_ref()
        if owner is None:
            return
        ok, x, y = gesture.get_point(sequence)
        if not ok:
            return
        if _has_scrollable_descendant_at(owner, x, y):
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    controllers = outer.observe_controllers()
    for idx in range(controllers.get_n_items()):
        ctrl = controllers.get_item(idx)
        if isinstance(ctrl, Gtk.GestureSingle) and ctrl.get_touch_only():
            ctrl.connect("begin", _on_touch_gesture_begin)

    setattr(outer, _NESTED_TOUCH_SCROLL_ATTR, True)
    return outer


__all__ = [
    "Adw",
    "configure_nested_touch_scroll",
]
