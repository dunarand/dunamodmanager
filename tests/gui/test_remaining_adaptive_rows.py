"""Map real remaining-view rows and exercise their actions across width changes."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from gi.repository import Gtk

from dunamodmanager.core.models.tool import Tool
from dunamodmanager.gui.game_switcher.add_game_dialog import AddGameDialog
from dunamodmanager.gui.views.deployment_health_view import DeploymentHealthPane
from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane
from dunamodmanager.gui.views.onboarding_view import FirstRunOnboardingView
from tests.async_helpers import find_widgets, wait_until


@pytest.mark.parametrize("dpi", [96 * 1024, 144 * 1024])
@pytest.mark.parametrize("kind", ["add", "onboarding", "tool", "repair"])
def test_remaining_actions_keep_focus_and_behavior(dpi, kind):
    settings = Gtk.Settings.get_default()
    original = settings.get_property("gtk-xft-dpi")
    settings.set_property("gtk-xft-dpi", dpi)
    owner = MagicMock()
    owner._launch_busy = set()
    data = {"name": "Synthetic <Game> With A Readable Title", "path": "/synthetic/game"}
    if kind == "add":
        row = AddGameDialog._create_candidate_row(owner, data)
        callback = owner._on_manage_clicked
    elif kind == "onboarding":
        row = FirstRunOnboardingView._create_game_result_row(owner, data)
        callback = owner._on_manage_game_clicked
    elif kind == "tool":
        row = ModdingToolsPane._create_tool_row(
            owner, Tool("test_tool", "test_game", "Synthetic Tool", "/synthetic/bin/tool")
        )
        callback = owner._launch_tool
    else:
        row = DeploymentHealthPane._create_repair_row(
            owner,
            "test_mod",
            "Synthetic Mod",
            "archive.zip",
            SimpleNamespace(rel_path="synthetic/file.bin", issue_type="missing_staging"),
        )
        callback = owner._on_repair_item

    layout = row.get_child()
    actions = layout.get_last_child()
    # The first primary action is launch/manage; repairs begin with Ignore.
    button = actions.get_first_child()
    if not isinstance(button, Gtk.Button):
        button = button.get_first_child()
    if kind == "repair":
        button = button.get_next_sibling()
    window = Gtk.Window()
    scroll = Gtk.ScrolledWindow()
    rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
    rows.append(row)
    scroll.set_child(rows)
    window.set_child(scroll)
    try:
        window.set_default_size(380, 700)
        Gtk.Widget.set_visible(window, True)
        wait_until(lambda: button.get_mapped() and button.get_width() > 0)

        def stacked():
            text_bounds = layout.text.compute_bounds(layout)[1]
            return (
                button.compute_bounds(layout)[1].get_y()
                >= text_bounds.get_y() + text_bounds.get_height()
            )

        wait_until(stacked)
        assert scroll.get_hadjustment().get_upper() <= scroll.get_hadjustment().get_page_size()
        button.grab_focus()
        window.set_default_size(1200, 700)
        wait_until(lambda: window.get_width() >= 1100)
        wait_until(lambda: not stacked())

        def actions_share_line():
            controls = find_widgets(actions, Gtk.Button)
            assert controls
            bounds = [control.compute_bounds(layout)[1] for control in controls]
            return all(abs(bound.get_y() - bounds[0].get_y()) < 1 for bound in bounds)

        # Every action remains on the same line when the region has room;
        # checking only the primary button missed nested action-group wrapping.
        wait_until(actions_share_line)
        window.set_default_size(600, 700)
        wait_until(lambda: 550 <= window.get_width() <= 650)
        wait_until(actions_share_line)
        window.set_default_size(380, 700)
        wait_until(lambda: window.get_width() < 450 and stacked())
        assert window.get_focus() is button
        button.emit("clicked")
        callback.assert_called_once()
    finally:
        window.destroy()
        settings.set_property("gtk-xft-dpi", original)
