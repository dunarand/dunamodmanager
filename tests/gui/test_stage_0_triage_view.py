# pyright: reportAttributeAccessIssue=false
"""Tests for Stage0TriageView rendering and action callbacks."""

from collections.abc import Callable
from unittest.mock import MagicMock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.troubleshooting.bisector import BisectorStepInfo  # noqa: E402
from dunamodmanager.core.troubleshooting.state import BisectorStage  # noqa: E402
from dunamodmanager.gui.components.troubleshooting.stage_0_triage_view import (  # noqa: E402
    Stage0TriageView,
)


def _find_widgets(root: Gtk.Widget, predicate: Callable[[Gtk.Widget], bool]) -> list[Gtk.Widget]:
    """Recursively search widget tree for nodes satisfying the predicate."""
    found: list[Gtk.Widget] = []

    def _walk(w: Gtk.Widget) -> None:
        if predicate(w):
            found.append(w)
        child = w.get_first_child()
        while child:
            _walk(child)
            child = child.get_next_sibling()

    _walk(root)
    return found


def _find_button_by_label(root: Gtk.Widget, label: str) -> Gtk.Button | None:
    """Find the first button in widget tree matching the given label."""

    def matches(widget: Gtk.Widget) -> bool:
        if not isinstance(widget, Gtk.Button):
            return False
        child = widget.get_child()
        visible_label = (
            child.get_label() if isinstance(child, Adw.ButtonContent) else widget.get_label()
        )
        return visible_label == label

    buttons = _find_widgets(root, matches)
    return buttons[0] if buttons and isinstance(buttons[0], Gtk.Button) else None


def test_stage_0_triage_view_structure_and_rendering() -> None:
    """Verify widget hierarchy, groups, rows, and buttons in unconfirmed default state."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_TRIAGE,
        step_number=1,
        total_steps=5,
    )

    view = Stage0TriageView(step_info=step_info)
    assert isinstance(view, Gtk.Box)
    assert view.get_orientation() == Gtk.Orientation.VERTICAL

    # Verify group titles for options (a), (b), and (c)
    groups = _find_widgets(view, lambda w: isinstance(w, Adw.PreferencesGroup))
    group_titles = [g.get_title() for g in groups if isinstance(g, Adw.PreferencesGroup)]
    assert translate("ui.troubleshooting.stage_0.option_a_title") in group_titles
    assert translate("ui.troubleshooting.stage_0.option_b_title") in group_titles
    assert translate("ui.troubleshooting.stage_0.option_c_title") in group_titles

    # Verify action rows
    rows = _find_widgets(view, lambda w: isinstance(w, Adw.ActionRow))
    row_titles = [r.get_title() for r in rows if isinstance(r, Adw.ActionRow)]
    assert translate("ui.troubleshooting.stage_0.option_a_row") in row_titles
    assert translate("ui.troubleshooting.stage_0.new_game_result") in row_titles
    assert translate("ui.troubleshooting.stage_0.option_c_row") in row_titles

    # Option B launch row should not be present when on_launch_game is None
    assert translate("ui.troubleshooting.stage_0.option_b_launch") not in row_titles

    # Verify unconfirmed subtitle for option (c)
    row_c = next(
        r
        for r in rows
        if isinstance(r, Adw.ActionRow)
        and r.get_title() == translate("ui.troubleshooting.stage_0.option_c_row")
    )
    assert row_c.get_subtitle() == translate("ui.troubleshooting.stage_0.option_c_sub_unconfirmed")

    # Verify buttons exist and clicking with None callbacks is safe
    btn_verify = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.verify_files_steam")
    )
    assert btn_verify is not None
    btn_verify.emit("clicked")

    btn_retest = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.retest_vanilla"))
    assert btn_retest is not None
    btn_retest.emit("clicked")

    btn_crashed = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.new_game_crashed")
    )
    assert btn_crashed is not None
    btn_crashed.emit("clicked")

    btn_worked = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.new_game_works"))
    assert btn_worked is not None
    btn_worked.emit("clicked")

    btn_prereq = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.start_prereq_discovery")
    )
    assert btn_prereq is not None
    assert btn_prereq.has_css_class("flat")
    assert not btn_prereq.has_css_class("suggested-action")
    btn_prereq.emit("clicked")


def test_stage_0_triage_view_with_launch_and_confirmed_save() -> None:
    """Verify launch row inclusion and confirmed save styling."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_TRIAGE,
        step_number=1,
        total_steps=5,
        triage_data={"save_dependent_confirmed": True},
    )
    mock_launch = MagicMock()

    view = Stage0TriageView(step_info=step_info, on_launch_game=mock_launch)

    # Option B launch row should be present
    rows = _find_widgets(view, lambda w: isinstance(w, Adw.ActionRow))
    row_titles = [r.get_title() for r in rows if isinstance(r, Adw.ActionRow)]
    assert translate("ui.troubleshooting.stage_0.option_b_launch") in row_titles
    assert translate("ui.troubleshooting.stage_0.new_game_result_step") in row_titles

    btn_launch = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.launch_vanilla"))
    assert btn_launch is not None

    # Option C subtitle should indicate confirmed save dependency
    row_c = next(
        r
        for r in rows
        if isinstance(r, Adw.ActionRow)
        and r.get_title() == translate("ui.troubleshooting.stage_0.option_c_row")
    )
    assert row_c.get_subtitle() == translate("ui.troubleshooting.stage_0.option_c_sub_confirmed")

    # Prerequisite button should have suggested-action styling
    btn_prereq = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.start_prereq_discovery")
    )
    assert btn_prereq is not None
    assert btn_prereq.has_css_class("suggested-action")


def test_stage_0_triage_view_callback_invocations() -> None:
    """Verify each button dispatches to its respective callback handler."""
    step_info = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_TRIAGE,
        step_number=1,
        total_steps=5,
    )

    on_verify_steam = MagicMock()
    on_retest_vanilla = MagicMock()
    on_launch_game = MagicMock()
    on_new_game_outcome = MagicMock()
    on_start_prereq_bisection = MagicMock()

    view = Stage0TriageView(
        step_info=step_info,
        on_verify_steam=on_verify_steam,
        on_retest_vanilla=on_retest_vanilla,
        on_launch_game=on_launch_game,
        on_new_game_outcome=on_new_game_outcome,
        on_start_prereq_bisection=on_start_prereq_bisection,
    )

    btn_verify = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.verify_files_steam")
    )
    assert btn_verify is not None
    btn_verify.emit("clicked")
    on_verify_steam.assert_called_once()

    btn_retest = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.retest_vanilla"))
    assert btn_retest is not None
    btn_retest.emit("clicked")
    on_retest_vanilla.assert_called_once()

    btn_launch = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.launch_vanilla"))
    assert btn_launch is not None
    btn_launch.emit("clicked")
    on_launch_game.assert_called_once()

    btn_crashed = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.new_game_crashed")
    )
    assert btn_crashed is not None
    btn_crashed.emit("clicked")
    on_new_game_outcome.assert_called_once_with(True)

    btn_worked = _find_button_by_label(view, translate("ui.troubleshooting.stage_0.new_game_works"))
    assert btn_worked is not None
    btn_worked.emit("clicked")
    assert on_new_game_outcome.call_count == 2
    on_new_game_outcome.assert_called_with(False)

    btn_prereq = _find_button_by_label(
        view, translate("ui.troubleshooting.stage_0.start_prereq_discovery")
    )
    assert btn_prereq is not None
    btn_prereq.emit("clicked")
    on_start_prereq_bisection.assert_called_once()
