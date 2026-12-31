from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gdk, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from tests.async_helpers import find_widgets  # noqa: E402


def _send_key(
    widget: Gtk.Widget,
    keyval: int,
    state: Gdk.ModifierType = Gdk.ModifierType(0),
    *,
    phase: Gtk.PropagationPhase | None = None,
) -> bool:
    """Emit key-pressed on the widget's real registered Gtk.EventControllerKey."""
    controllers = widget.observe_controllers()
    matches = [
        ctrl
        for i in range(controllers.get_n_items())
        if isinstance((ctrl := controllers.get_item(i)), Gtk.EventControllerKey)
        and ctrl.get_name() != "gtk-window-visible-focus"
        and (phase is None or ctrl.get_propagation_phase() == phase)
    ]
    assert len(matches) == 1, f"Expected 1 Gtk.EventControllerKey on {type(widget).__name__}"
    return bool(matches[0].emit("key-pressed", keyval, 0, state))


def _selected_count(win: MainWindow) -> int:
    return win.selection_model.get_selection().get_size()


def test_main_window_keyboard_shortcuts() -> None:
    """Test all top-level keyboard shortcut handlers in MainWindow."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            # Add a dummy mod item with a tracked file so status updates via public API
            item = ModItem(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                source="nexus",
                provider_mod_id="123",
                title="Test Mod",
                author="Author",
                status="Downloaded",
                active_file_name="mod.zip",
                files=[{"file_name": "mod.zip", "status": "Downloaded"}],
                group_id="123_Test Mod",
            )
            win.list_store.append(item)
            win.selection_model.select_item(0, True)

            # 1. Ctrl + F: focuses search bar
            assert _send_key(win, Gdk.KEY_f, Gdk.ModifierType.CONTROL_MASK) is True

            # 2. Escape: clears search, and second Escape unselects all
            win.search_entry.set_text("query")
            assert _send_key(win, Gdk.KEY_Escape) is True
            assert win.search_entry.get_text() == ""
            assert _selected_count(win) == 1

            assert _send_key(win, Gdk.KEY_Escape) is True
            assert _selected_count(win) == 0

            # Re-select for mod actions
            win.selection_model.select_item(0, True)

            # 3. Ctrl + B: browse staging
            with patch.object(win, "on_browse_staged") as mock_browse:
                assert _send_key(win, Gdk.KEY_b, Gdk.ModifierType.CONTROL_MASK) is True
                mock_browse.assert_called_once()

            # 4. Ctrl + X: open mod page on Nexus
            with patch.object(win, "on_open_mod_page") as mock_nexus:
                assert _send_key(win, Gdk.KEY_x, Gdk.ModifierType.CONTROL_MASK) is True
                mock_nexus.assert_called_once()

            # 5. Ctrl + S: stage mod
            with patch.object(win, "on_stage_mod") as mock_stage:
                assert _send_key(win, Gdk.KEY_s, Gdk.ModifierType.CONTROL_MASK) is True
                mock_stage.assert_called_once()

            # 6. Space: toggle enable/disable
            with patch.object(win, "on_enable_mod") as mock_enable:
                assert _send_key(win, Gdk.KEY_space) is True
                mock_enable.assert_called_once()

            item.update_file_status("mod.zip", "Enabled")
            assert item.active_status == "Enabled"
            with patch.object(win, "on_disable_mod") as mock_disable:
                assert _send_key(win, Gdk.KEY_space) is True
                mock_disable.assert_called_once()

            # 7. Delete: delete mod
            with patch.object(win, "on_delete_mod") as mock_del:
                assert _send_key(win, Gdk.KEY_Delete) is True
                mock_del.assert_called_once()

            # 8. Ctrl + R / F5: refresh
            with patch.object(win, "on_refresh_clicked") as mock_refresh:
                assert _send_key(win, Gdk.KEY_r, Gdk.ModifierType.CONTROL_MASK) is True
                assert _send_key(win, Gdk.KEY_F5) is True
                assert mock_refresh.call_count == 2

            # 9. Ctrl + U: check updates
            with patch.object(win, "on_check_updates_clicked") as mock_upd:
                assert _send_key(win, Gdk.KEY_u, Gdk.ModifierType.CONTROL_MASK) is True
                mock_upd.assert_called_once()

            # 10. Ctrl + Shift + V: verify deployment
            with patch.object(win, "on_verify_clicked") as mock_verify:
                assert (
                    _send_key(
                        win,
                        Gdk.KEY_v,
                        Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK,
                    )
                    is True
                )
                mock_verify.assert_called_once()

            # 11. Ctrl + G: launch game
            with patch.object(win, "on_launch_game_clicked") as mock_launch:
                assert _send_key(win, Gdk.KEY_g, Gdk.ModifierType.CONTROL_MASK) is True
                mock_launch.assert_called_once()

            # 12. F9: toggle preview pane
            prev_state = win.preview_toggle_btn.get_active()
            assert _send_key(win, Gdk.KEY_F9) is True
            assert win.preview_toggle_btn.get_active() != prev_state

            # 13. Ctrl + 2: switch to downloads
            with patch.object(win, "switch_to_downloads") as mock_dl:
                assert _send_key(win, Gdk.KEY_2, Gdk.ModifierType.CONTROL_MASK) is True
                mock_dl.assert_called_once()

            # 14. Ctrl + 3: switch to logs
            with patch.object(win, "switch_to_logs") as mock_logs:
                assert _send_key(win, Gdk.KEY_3, Gdk.ModifierType.CONTROL_MASK) is True
                mock_logs.assert_called_once()

            # 15. Ctrl + ,: open preferences
            with patch.object(win, "on_preferences_action") as mock_pref:
                assert _send_key(win, Gdk.KEY_comma, Gdk.ModifierType.CONTROL_MASK) is True
                mock_pref.assert_called_once()

            # 16. F1: open help & shortcuts
            with patch.object(win, "on_help_action") as mock_help:
                assert _send_key(win, Gdk.KEY_F1) is True
                mock_help.assert_called_once()
        finally:
            win.destroy()


def test_help_window_initialization() -> None:
    """Test that HelpWindow initializes with proper title, positive size, and shortcuts."""
    from dunamodmanager.gui.help_window import HelpWindow

    win = HelpWindow()
    try:
        w, h = win.get_default_size()
        assert w > 0
        assert h > 0
        assert win.get_title() == translate("ui.help.title")
        shortcuts = {
            label.get_property("accelerator") for label in find_widgets(win, Gtk.ShortcutLabel)
        }
        assert {"<Control>f", "Escape", "<Control>u", "F1"} <= shortcuts
    finally:
        win.destroy()


def test_main_window_empty_space_click_unselects() -> None:
    """Clicking empty space in the table unselects all selected mods."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            item = ModItem(
                mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
                source="nexus",
                provider_mod_id="1",
                title="Mod 1",
                group_id="1_Mod 1",
            )
            win.list_store.append(item)
            win.selection_model.select_item(0, True)
            assert _selected_count(win) == 1

            mock_gesture = MagicMock()
            mock_gesture.get_current_event_state.return_value = Gdk.ModifierType(0)

            # 1. Click on a cell widget (e.g. Gtk.Label) - should NOT unselect
            cell_lbl = Gtk.Label(label="Mod 1")
            with patch.object(win.col_scroll, "pick", return_value=cell_lbl):
                win._on_col_scroll_clicked(mock_gesture, 1, 10, 20)
                assert _selected_count(win) == 1

            # 2. Click with Ctrl held - should NOT unselect
            ctrl_gesture = MagicMock()
            ctrl_gesture.get_current_event_state.return_value = Gdk.ModifierType.CONTROL_MASK
            with patch.object(win.col_scroll, "pick", return_value=win.col_scroll):
                win._on_col_scroll_clicked(ctrl_gesture, 1, 10, 500)
                assert _selected_count(win) == 1

            # 3. Click on empty space (col_scroll) without modifiers - DOES unselect
            with patch.object(win.col_scroll, "pick", return_value=win.col_scroll):
                win._on_col_scroll_clicked(mock_gesture, 1, 10, 500)
                assert _selected_count(win) == 0
        finally:
            win.destroy()


@pytest.mark.parametrize("input_type", [Gtk.Entry, Gtk.SpinButton, Gtk.EditableLabel, Gtk.TextView])
def test_keybinds_do_not_intercept_ctrl_shortcuts_while_typing(input_type) -> None:
    """Modified view/mod/global shortcuts must not fire when focus is inside a text input."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            item = ModItem(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                source="nexus",
                provider_mod_id="123",
                title="Test Mod",
                group_id="123_Test Mod",
            )
            win.list_store.append(item)
            win.selection_model.select_item(0, True)
            win.stack.set_visible_child_name("list")

            entry = input_type()

            with (
                patch.object(win, "get_focus", return_value=entry),
                patch.object(win, "on_open_mod_page") as mock_open_page,
                patch.object(win, "on_browse_staged") as mock_browse,
                patch.object(win, "on_stage_mod") as mock_stage,
                patch.object(win, "on_check_updates_clicked") as mock_updates,
                patch.object(win, "switch_to_downloads") as mock_downloads,
                patch.object(win, "switch_to_logs") as mock_logs,
                patch.object(win, "on_launch_game_clicked") as mock_launch,
                patch.object(win, "on_refresh_clicked") as mock_refresh,
            ):
                for keyval in (
                    Gdk.KEY_x,
                    Gdk.KEY_b,
                    Gdk.KEY_s,
                    Gdk.KEY_i,
                    Gdk.KEY_u,
                    Gdk.KEY_d,
                    Gdk.KEY_l,
                    Gdk.KEY_g,
                    Gdk.KEY_r,
                    Gdk.KEY_f,
                ):
                    assert _send_key(win, keyval, Gdk.ModifierType.CONTROL_MASK) is False

                assert _send_key(win, Gdk.KEY_Escape) is False
                assert _selected_count(win) == 1

                mock_open_page.assert_not_called()
                mock_browse.assert_not_called()
                mock_stage.assert_not_called()
                mock_updates.assert_not_called()
                mock_downloads.assert_not_called()
                mock_logs.assert_not_called()
                mock_launch.assert_not_called()
                mock_refresh.assert_not_called()
        finally:
            win.destroy()


def test_keybinds_route_ctrl_f_and_escape_to_active_stack_view() -> None:
    """Ctrl+F and Escape target the active stack view rather than hidden mod list widgets."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            item = ModItem(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                source="nexus",
                provider_mod_id="123",
                title="Test Mod",
                group_id="123_Test Mod",
            )
            win.list_store.append(item)
            win.selection_model.select_item(0, True)
            win.search_entry.set_text("modlist query")

            # On Logs view (has search_bar.search_entry): routes Ctrl+F and Escape to Logs search
            win.stack.set_visible_child_name("logs")
            win.logs_pane.search_bar.search_entry.set_text("error line")
            with (
                patch.object(win, "get_focus", return_value=win.logs_pane),
                patch.object(win.logs_pane.search_bar.search_entry, "grab_focus") as mock_log_focus,
                patch.object(win.search_entry, "grab_focus") as mock_main_focus,
            ):
                assert _send_key(win, Gdk.KEY_f, Gdk.ModifierType.CONTROL_MASK) is True
                mock_log_focus.assert_called_once()
                mock_main_focus.assert_not_called()

            with patch.object(win, "get_focus", return_value=win.logs_pane.search_bar.search_entry):
                assert _send_key(win, Gdk.KEY_Escape) is True
            assert win.logs_pane.search_bar.search_entry.get_text() == ""
            assert win.search_entry.get_text() == "modlist query"
            assert _selected_count(win) == 1

            # On Downloads view (no search entry): Ctrl+F and Escape do not touch hidden mod list
            win.stack.set_visible_child_name("downloads")
            with (
                patch.object(win, "get_focus", return_value=win.downloads_pane),
                patch.object(win.search_entry, "grab_focus") as mock_main_focus,
            ):
                assert _send_key(win, Gdk.KEY_f, Gdk.ModifierType.CONTROL_MASK) is False
                assert _send_key(win, Gdk.KEY_Escape) is False
                mock_main_focus.assert_not_called()
            assert win.search_entry.get_text() == "modlist query"
            assert _selected_count(win) == 1
        finally:
            win.destroy()


@pytest.mark.parametrize(
    "control_type", [Gtk.Button, Gtk.Entry, Gtk.SpinButton, Gtk.EditableLabel, Gtk.TextView]
)
def test_column_view_captures_space_for_mod_toggle(control_type) -> None:
    """ColumnView registers a CAPTURE key controller that intercepts Space to toggle mods."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            item = ModItem(
                mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
                source="nexus",
                provider_mod_id="123",
                title="Test Mod",
                status="Downloaded",
                active_file_name="mod.zip",
                files=[{"file_name": "mod.zip", "status": "Downloaded"}],
                group_id="123_Test Mod",
            )
            win.list_store.append(item)
            win.selection_model.select_item(0, True)
            win.stack.set_visible_child_name("list")

            with patch.object(win, "on_enable_mod") as mock_enable:
                assert (
                    _send_key(win.column_view, Gdk.KEY_space, phase=Gtk.PropagationPhase.CAPTURE)
                    is True
                )
                assert (
                    _send_key(win.column_view, Gdk.KEY_KP_Space, phase=Gtk.PropagationPhase.CAPTURE)
                    is True
                )
                assert mock_enable.call_count == 2

            # Interactive child controls (e.g. column header sort buttons or entries) keep Space
            btn = control_type()
            with (
                patch.object(win, "get_focus", return_value=btn),
                patch.object(win, "on_enable_mod") as mock_enable,
            ):
                assert (
                    _send_key(win.column_view, Gdk.KEY_space, phase=Gtk.PropagationPhase.CAPTURE)
                    is False
                )
                mock_enable.assert_not_called()

            # Modified Space is not intercepted
            with patch.object(win, "on_enable_mod") as mock_enable:
                assert (
                    _send_key(
                        win.column_view,
                        Gdk.KEY_space,
                        Gdk.ModifierType.CONTROL_MASK,
                        phase=Gtk.PropagationPhase.CAPTURE,
                    )
                    is False
                )
                mock_enable.assert_not_called()
        finally:
            win.destroy()


def test_keybinds_support_multi_selection_batch_actions() -> None:
    """Mod list keybinds operate on all selected mods using BATCH or per-mod dispatch."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            item_a = ModItem(
                mod_uid="11111111-1111-5111-8111-111111111111",
                source="nexus",
                provider_mod_id="101",
                title="Test Mod A",
                status="Downloaded",
                active_file_name="mod_a.zip",
                files=[{"file_name": "mod_a.zip", "status": "Downloaded"}],
                group_id="101_Test Mod A",
            )
            item_b = ModItem(
                mod_uid="22222222-2222-5222-8222-222222222222",
                source="nexus",
                provider_mod_id="102",
                title="Test Mod B",
                status="Disabled",
                active_file_name="mod_b.zip",
                files=[{"file_name": "mod_b.zip", "status": "Disabled"}],
                group_id="102_Test Mod B",
            )
            win.list_store.append(item_a)
            win.list_store.append(item_b)
            win.selection_model.select_all()
            win.stack.set_visible_child_name("list")
            assert _selected_count(win) == 2

            # Space when none are enabled -> enable BATCH
            with patch.object(win, "on_enable_mod") as mock_enable:
                assert _send_key(win, Gdk.KEY_space) is True
                mock_enable.assert_called_once()
                assert mock_enable.call_args[0][1].get_string() == "BATCH"

            # Space with mixed state (one enabled, one disabled) -> enable BATCH
            item_a.update_file_status("mod_a.zip", "Enabled")
            assert item_a.active_status == "Enabled"
            with patch.object(win, "on_enable_mod") as mock_enable:
                assert _send_key(win, Gdk.KEY_space) is True
                mock_enable.assert_called_once()
                assert mock_enable.call_args[0][1].get_string() == "BATCH"

            # Space when all selected are enabled -> disable BATCH
            item_b.update_file_status("mod_b.zip", "Enabled")
            assert item_b.active_status == "Enabled"
            with patch.object(win, "on_disable_mod") as mock_disable:
                assert _send_key(win, Gdk.KEY_space) is True
                mock_disable.assert_called_once()
                assert mock_disable.call_args[0][1].get_string() == "BATCH"

            # Delete -> delete BATCH
            with patch.object(win, "on_delete_mod") as mock_del:
                assert _send_key(win, Gdk.KEY_Delete) is True
                mock_del.assert_called_once()
                assert mock_del.call_args[0][1].get_string() == "BATCH"

            # Ctrl + S -> stage BATCH
            with patch.object(win, "on_stage_mod") as mock_stage:
                assert _send_key(win, Gdk.KEY_s, Gdk.ModifierType.CONTROL_MASK) is True
                mock_stage.assert_called_once()
                assert mock_stage.call_args[0][1].get_string() == "BATCH"

            # Ctrl + B -> browse staged for all selected mods
            with patch.object(win, "on_browse_staged") as mock_browse:
                assert _send_key(win, Gdk.KEY_b, Gdk.ModifierType.CONTROL_MASK) is True
                assert mock_browse.call_count == 2
                assert {c.args[1].get_string() for c in mock_browse.call_args_list} == {
                    item_a.group_id,
                    item_b.group_id,
                }

            # Ctrl + X -> open mod page for all selected mods
            with patch.object(win, "on_open_mod_page") as mock_open_page:
                assert _send_key(win, Gdk.KEY_x, Gdk.ModifierType.CONTROL_MASK) is True
                assert mock_open_page.call_count == 2
                assert {c.args[1].get_string() for c in mock_open_page.call_args_list} == {
                    item_a.group_id,
                    item_b.group_id,
                }
        finally:
            win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
