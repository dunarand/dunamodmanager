"""Behavioral and lifecycle tests for ResizableBox."""

from __future__ import annotations

import weakref

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from dunamodmanager.gui.components.resizable_box import ResizableBox  # noqa: E402
from tests.async_helpers import reclaim_weakrefs  # noqa: E402


def test_resizable_box_initial_height_and_clamping() -> None:
    """ResizableBox clamps initial and updated heights within configured bounds."""
    content = Gtk.Box()
    observed: list[int] = []
    box = ResizableBox(
        content,
        initial_height=200,
        min_height=120,
        max_height=400,
        on_height_changed=observed.append,
    )
    try:
        assert box.get_content_height() == 200
        assert observed == []

        assert box.set_content_height(320) == 320
        assert box.get_content_height() == 320
        assert observed == [320]

        # Setting the same height is a no-op
        assert box.set_content_height(320) == 320
        assert observed == [320]

        # Clamp above max and below min
        assert box.set_content_height(999) == 400
        assert box.set_content_height(10) == 120
        assert observed == [320, 400, 120]
    finally:
        box.cleanup()


def test_resizable_box_drag_keyboard_and_double_click_reset() -> None:
    """Dragging, arrow keys, and double-click handle resize and reset cleanly."""
    content = Gtk.Box()
    box = ResizableBox(content, initial_height=220, min_height=140, max_height=500)
    try:
        # Drag down by 80px, then up past min_height
        box._on_drag_begin(None, 10.0, 4.0)  # type: ignore[arg-type]
        assert box._handle.has_css_class("resizing")
        box._on_drag_update(None, 0.0, 80.0)  # type: ignore[arg-type]
        assert box.get_content_height() == 300
        box._on_drag_update(None, 0.0, -250.0)  # type: ignore[arg-type]
        assert box.get_content_height() == 140
        box._on_drag_end(None, 0.0, -250.0)  # type: ignore[arg-type]
        assert not box._handle.has_css_class("resizing")

        # Keyboard arrows adjust height in discrete steps; modified keys are ignored
        no_mods = Gdk.ModifierType(0)
        ctrl_mod = Gdk.ModifierType.CONTROL_MASK
        assert box._on_key_pressed(None, Gdk.KEY_Down, 0, no_mods) is True  # type: ignore[arg-type]
        assert box.get_content_height() == 140 + ResizableBox.KEYBOARD_STEP_PX
        assert box._on_key_pressed(None, Gdk.KEY_Up, 0, no_mods) is True  # type: ignore[arg-type]
        assert box.get_content_height() == 140
        assert box._on_key_pressed(None, Gdk.KEY_Down, 0, ctrl_mod) is False  # type: ignore[arg-type]
        assert box.get_content_height() == 140

        # Home key resets to default height
        assert box._on_key_pressed(None, Gdk.KEY_Home, 0, no_mods) is True  # type: ignore[arg-type]
        assert box.get_content_height() == 220

        # Double-click on the handle also resets to default height
        box.set_content_height(380)
        box._on_click_pressed(None, 1, 5.0, 5.0)  # type: ignore[arg-type]
        assert box.get_content_height() == 380
        box._on_click_pressed(None, 2, 5.0, 5.0)  # type: ignore[arg-type]
        assert box.get_content_height() == 220
    finally:
        box.cleanup()


def test_resizable_box_cleanup_is_idempotent_and_collectible() -> None:
    """Cleanup disconnects controllers, ignores post-teardown input, and breaks reference cycles."""
    callback_hits: list[int] = []

    def _build_and_teardown() -> weakref.ReferenceType[ResizableBox]:
        content = Gtk.Box()
        box = ResizableBox(content, initial_height=200, on_height_changed=callback_hits.append)
        ref = weakref.ref(box)
        box.cleanup()
        box.cleanup()  # idempotent
        box._on_drag_begin(None, 0.0, 0.0)  # type: ignore[arg-type]
        box._on_drag_update(None, 0.0, 50.0)  # type: ignore[arg-type]
        box._on_click_pressed(None, 2, 0.0, 0.0)  # type: ignore[arg-type]
        assert box.get_content_height() == 200
        assert callback_hits == []
        return ref

    ref = _build_and_teardown()
    reclaim_weakrefs(ref)
    assert ref() is None
