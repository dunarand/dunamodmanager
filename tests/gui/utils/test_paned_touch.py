"""Behavioral tests for touch-safe Gtk.Paned configuration."""

from __future__ import annotations

import gc
import weakref

from gi.repository import Adw, GLib, Gtk

from dunamodmanager.gui.utils.paned_touch import (
    PANED_TOUCH_EXTRA_AREA_WIDTH,
    _is_handle_active,
    _is_interactive_target,
    _is_within_touch_zone,
    configure_touch_safe_paned,
)


def _flush_main_context(iterations: int = 20) -> None:
    ctx = GLib.MainContext.default()
    for _ in range(iterations):
        ctx.iteration(False)


def _build_window_with_paned(
    orientation: Gtk.Orientation = Gtk.Orientation.HORIZONTAL,
    *,
    initial_position: int | None = None,
) -> tuple[Adw.ApplicationWindow, Gtk.Paned, Gtk.ToggleButton, Gtk.CheckButton, Gtk.Label]:
    win = Adw.ApplicationWindow(default_width=800, default_height=500)
    paned = Gtk.Paned(orientation=orientation)
    configure_touch_safe_paned(paned)
    if initial_position is not None:
        paned.set_position(initial_position)

    start_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    header = Adw.HeaderBar()
    header.set_show_start_title_buttons(False)
    header.set_show_end_title_buttons(False)
    toggle_btn = Gtk.ToggleButton(active=True, label="Toggle")
    header.pack_end(toggle_btn)
    start_box.append(header)
    empty_label = Gtk.Label(label="content", vexpand=True, hexpand=True)
    start_box.append(empty_label)
    paned.set_start_child(start_box)

    end_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
    end_box.set_size_request(250, 200)
    check_btn = Gtk.CheckButton(label="Filter option")
    end_box.append(check_btn)
    paned.set_end_child(end_box)

    win.set_content(paned)
    Gtk.Widget.set_visible(win, True)
    _flush_main_context()
    return win, paned, toggle_btn, check_btn, empty_label


def test_configure_touch_safe_paned_disables_builtin_pan_and_preserves_mouse_drag() -> None:
    paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    custom = configure_touch_safe_paned(paned)

    # Calling twice is idempotent and returns the same custom gesture.
    assert configure_touch_safe_paned(paned) is custom

    controllers = paned.observe_controllers()
    pan_gestures: list[Gtk.GesturePan] = []
    drag_gestures: list[Gtk.GestureDrag] = []
    for i in range(controllers.get_n_items()):
        ctrl = controllers.get_item(i)
        if isinstance(ctrl, Gtk.GesturePan):
            pan_gestures.append(ctrl)
        elif isinstance(ctrl, Gtk.GestureDrag):
            drag_gestures.append(ctrl)

    # Built-in GtkGesturePan must be disabled; custom touch-only gesture is in CAPTURE.
    builtin_pans = [g for g in pan_gestures if g is not custom]
    assert len(builtin_pans) == 1
    assert builtin_pans[0].get_propagation_phase() == Gtk.PropagationPhase.NONE

    assert custom.get_touch_only() is True
    assert custom.get_propagation_phase() == Gtk.PropagationPhase.CAPTURE

    # Built-in mouse GtkGestureDrag remains active in CAPTURE.
    assert len(drag_gestures) == 1
    assert drag_gestures[0].get_propagation_phase() == Gtk.PropagationPhase.CAPTURE


def test_interactive_controls_within_50px_of_divider_are_excluded_from_pan() -> None:
    win, paned, toggle_btn, check_btn, empty_label = _build_window_with_paned()
    try:
        assert _is_handle_active(paned) is True

        # Toggle button at right edge of start child sits inside ±50px of divider.
        ok, btn_bounds = toggle_btn.compute_bounds(paned)
        assert ok
        bx = btn_bounds.origin.x + btn_bounds.size.width / 2
        by = btn_bounds.origin.y + btn_bounds.size.height / 2
        assert _is_within_touch_zone(paned, bx, by) is True
        assert _is_interactive_target(paned, bx, by) is True

        # CheckButton at left edge of end child sits inside ±50px of divider.
        ok, chk_bounds = check_btn.compute_bounds(paned)
        assert ok
        cx = chk_bounds.origin.x + 10
        cy = chk_bounds.origin.y + chk_bounds.size.height / 2
        assert _is_within_touch_zone(paned, cx, cy) is True
        assert _is_interactive_target(paned, cx, cy) is True

        # Non-interactive area adjacent to divider is within touch zone and NOT interactive.
        ok, lbl_bounds = empty_label.compute_bounds(paned)
        assert ok
        lx = paned.get_position() - 12
        ly = lbl_bounds.origin.y + lbl_bounds.size.height / 2
        assert _is_within_touch_zone(paned, lx, ly) is True
        assert _is_interactive_target(paned, lx, ly) is False

        # Points well outside ±50px are outside the touch zone.
        assert _is_within_touch_zone(paned, 5.0, ly) is False
    finally:
        win.destroy()


def test_hidden_end_child_deactivates_handle() -> None:
    win, paned, _toggle_btn, _check_btn, _empty_label = _build_window_with_paned()
    try:
        assert _is_handle_active(paned) is True
        end_child = paned.get_end_child()
        assert end_child is not None
        end_child.set_visible(False)
        _flush_main_context()
        assert _is_handle_active(paned) is False
    finally:
        win.destroy()


def test_vertical_paned_touch_zone_uses_y_axis() -> None:
    win, paned, _toggle_btn, _check_btn, _empty_label = _build_window_with_paned(
        orientation=Gtk.Orientation.VERTICAL,
        initial_position=220,
    )
    try:
        pos = paned.get_position()
        assert _is_within_touch_zone(paned, 100.0, float(pos - 20)) is True
        assert _is_within_touch_zone(paned, 100.0, float(pos + 20)) is True
        assert (
            _is_within_touch_zone(paned, 100.0, float(pos + PANED_TOUCH_EXTRA_AREA_WIDTH + 25))
            is False
        )
    finally:
        win.destroy()


def test_pan_gesture_does_not_leak_paned_via_closure_cycle() -> None:
    paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
    configure_touch_safe_paned(paned)
    ref = weakref.ref(paned)
    del paned
    gc.collect()
    assert ref() is None


def test_pan_signal_moves_divider_from_non_interactive_area_and_ignores_buttons(
    monkeypatch,
) -> None:
    win, paned, toggle_btn, _check_btn, empty_label = _build_window_with_paned()
    try:
        gesture = configure_touch_safe_paned(paned)
        initial_pos = paned.get_position()

        # 1. Starting on a button within ±50px must NOT resize on pan.
        ok, btn_bounds = toggle_btn.compute_bounds(paned)
        assert ok
        bx = btn_bounds.origin.x + btn_bounds.size.width / 2
        by = btn_bounds.origin.y + btn_bounds.size.height / 2
        monkeypatch.setattr(gesture, "get_offset", lambda: (True, -40.0, 0.0))
        gesture.emit("drag-begin", bx, by)
        gesture.emit("pan", Gtk.PanDirection.LEFT, 40.0)
        gesture.emit("drag-end", -40.0, 0.0)
        assert paned.get_position() == initial_pos

        # 2. Starting on a non-interactive area within ±50px resizes smoothly on pan.
        ok, lbl_bounds = empty_label.compute_bounds(paned)
        assert ok
        lx = float(initial_pos - 12)
        ly = lbl_bounds.origin.y + lbl_bounds.size.height / 2
        monkeypatch.setattr(gesture, "get_offset", lambda: (True, -40.0, 0.0))
        gesture.emit("drag-begin", lx, ly)
        gesture.emit("pan", Gtk.PanDirection.LEFT, 40.0)
        gesture.emit("drag-end", -40.0, 0.0)
        assert paned.get_position() == initial_pos - 40
    finally:
        win.destroy()
