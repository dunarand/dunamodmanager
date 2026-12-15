"""Tristate checkbox controls and gesture binding helpers for FilterPanel."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from gi.repository import GLib, Gtk  # type: ignore

from dunamodmanager.core.i18n import translate

logger = logging.getLogger(__name__)


def bind_tristate_set_checkbox(
    check: Gtk.CheckButton,
    val: str,
    active_set: set[str],
    excluded_set: set[str],
    base_tooltip: str = "",
    on_changed: Callable[[], Any] | None = None,
) -> None:
    """Bind a Gtk.CheckButton to a set-based inclusion/exclusion filter with tristate cycling.

    States:
        0 (Neutral): Unchecked, not in active_set or excluded_set.
        1 (Include): Checked, in active_set, not in excluded_set.
        2 (Exclude): Inconsistent / crossed, not in active_set, in excluded_set.

    Interactions:
        - Left-click / Activate: Cycles forward Neutral -> Include -> Exclude -> Neutral.
        - Right-click (Secondary): Cycles reverse Neutral -> Exclude -> Include -> Neutral.
        - Middle-click: Resets immediately to Neutral.
    """
    updating = False

    def update_ui_state() -> None:
        nonlocal updating
        updating = True
        try:
            tip_prefix = base_tooltip or val
            if val in active_set:
                check.set_active(True)
                check.set_inconsistent(False)
                check.remove_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.included_tooltip",
                        prefix=tip_prefix,
                    )
                )
            elif val in excluded_set:
                check.set_active(False)
                check.set_inconsistent(True)
                check.add_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.excluded_tooltip",
                        prefix=tip_prefix,
                    )
                )
            else:
                check.set_active(False)
                check.set_inconsistent(False)
                check.remove_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.default_tooltip",
                        prefix=tip_prefix,
                    )
                )
        finally:
            updating = False

    def on_toggled(_btn: Gtk.CheckButton) -> None:
        nonlocal updating
        if updating:
            return

        if val in active_set:
            curr_state = 1
        elif val in excluded_set:
            curr_state = 2
        else:
            curr_state = 0

        next_state = (curr_state + 1) % 3
        if next_state == 1:
            active_set.add(val)
            excluded_set.discard(val)
        elif next_state == 2:
            active_set.discard(val)
            excluded_set.add(val)
        else:
            active_set.discard(val)
            excluded_set.discard(val)

        update_ui_state()
        if on_changed:
            GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])

    def on_gesture_pressed(
        gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
    ) -> None:
        nonlocal updating
        if updating:
            return
        button = gesture.get_current_button()
        if (
            button == 3
        ):  # Right-click: reverse tristate cycle (Neutral -> Exclude -> Include -> Neutral)
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            if val in active_set:
                curr_state = 1
            elif val in excluded_set:
                curr_state = 2
            else:
                curr_state = 0

            prev_state = (curr_state - 1) % 3
            if prev_state == 1:
                active_set.add(val)
                excluded_set.discard(val)
            elif prev_state == 2:
                active_set.discard(val)
                excluded_set.add(val)
            else:
                active_set.discard(val)
                excluded_set.discard(val)

            update_ui_state()
            if on_changed:
                GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])
        elif button == 2:  # Middle-click: clear to neutral
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            active_set.discard(val)
            excluded_set.discard(val)
            update_ui_state()
            if on_changed:
                GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])

    update_ui_state()
    check.connect("toggled", on_toggled)

    click_gesture = Gtk.GestureClick.new()
    click_gesture.set_button(0)  # Listen to all buttons
    click_gesture.connect("pressed", on_gesture_pressed)
    check.add_controller(click_gesture)


def bind_tristate_property_checkbox(
    check: Gtk.CheckButton,
    get_states: Callable[[], tuple[bool, bool]],
    set_states: Callable[[bool, bool], Any],
    base_tooltip: str = "",
    on_changed: Callable[[], Any] | None = None,
    on_change_extra: Callable[[], Any] | None = None,
) -> None:
    """Bind a Gtk.CheckButton to a property getter/setter with tristate cycling.

    States:
        0 (Neutral): Unchecked, (False, False).
        1 (Include): Checked, (True, False).
        2 (Exclude): Inconsistent / crossed, (False, True).

    Interactions:
        - Left-click / Activate: Cycles forward Neutral -> Include -> Exclude -> Neutral.
        - Right-click (Secondary): Cycles reverse Neutral -> Exclude -> Include -> Neutral.
        - Middle-click: Resets immediately to Neutral.
    """
    updating = False

    def update_ui_state() -> None:
        nonlocal updating
        updating = True
        try:
            inc, exc = get_states()
            tip_prefix = base_tooltip
            if inc:
                check.set_active(True)
                check.set_inconsistent(False)
                check.remove_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.included_tooltip",
                        prefix=tip_prefix,
                    )
                )
            elif exc:
                check.set_active(False)
                check.set_inconsistent(True)
                check.add_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.excluded_tooltip",
                        prefix=tip_prefix,
                    )
                )
            else:
                check.set_active(False)
                check.set_inconsistent(False)
                check.remove_css_class("filter-excluded")
                check.set_tooltip_text(
                    translate(
                        "ui.library.filter.controls.default_tooltip",
                        prefix=tip_prefix,
                    )
                )
        finally:
            updating = False

    def on_toggled(_btn: Gtk.CheckButton) -> None:
        nonlocal updating
        if updating:
            return

        inc, exc = get_states()
        if inc:
            curr_state = 1
        elif exc:
            curr_state = 2
        else:
            curr_state = 0

        next_state = (curr_state + 1) % 3
        if next_state == 1:
            set_states(True, False)
        elif next_state == 2:
            set_states(False, True)
        else:
            set_states(False, False)

        update_ui_state()
        if on_change_extra:
            on_change_extra()
        if on_changed:
            GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])

    def on_gesture_pressed(
        gesture: Gtk.GestureClick,
        _n_press: int,
        _x: float,
        _y: float,
    ) -> None:
        nonlocal updating
        if updating:
            return
        button = gesture.get_current_button()
        if (
            button == 3
        ):  # Right-click: reverse tristate cycle (Neutral -> Exclude -> Include -> Neutral)
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            inc, exc = get_states()
            if inc:
                curr_state = 1
            elif exc:
                curr_state = 2
            else:
                curr_state = 0

            prev_state = (curr_state - 1) % 3
            if prev_state == 1:
                set_states(True, False)
            elif prev_state == 2:
                set_states(False, True)
            else:
                set_states(False, False)

            update_ui_state()
            if on_change_extra:
                on_change_extra()
            if on_changed:
                GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])
        elif button == 2:  # Middle-click: clear to neutral
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            set_states(False, False)
            update_ui_state()
            if on_change_extra:
                on_change_extra()
            if on_changed:
                GLib.idle_add(lambda callback=on_changed: (callback(), GLib.SOURCE_REMOVE)[1])

    update_ui_state()
    check.connect("toggled", on_toggled)

    click_gesture = Gtk.GestureClick.new()
    click_gesture.set_button(0)  # Listen to all buttons
    click_gesture.connect("pressed", on_gesture_pressed)
    check.add_controller(click_gesture)
