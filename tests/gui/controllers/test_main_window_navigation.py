import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.events import GamePluginsChanged  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.core.models.profile_draft import ProfileDraftSession  # noqa: E402
from dunamodmanager.core.plugins.models import DeploymentRule  # noqa: E402
from dunamodmanager.core.plugins.registry import plugin_registry  # noqa: E402
from dunamodmanager.core.utils import fs  # noqa: E402
from dunamodmanager.gui import main_window  # noqa: E402
from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from dunamodmanager.gui.utils import secondary_staging  # noqa: E402
from tests.async_helpers import BackgroundTaskQueue, run_in_background_sync, wait_until  # noqa: E402


@pytest.mark.parametrize("has_mods", [True, False])
def test_return_to_active_game_library(test_plugin, monkeypatch, has_mods) -> None:
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.game_id]
    manager.get_local_mods.return_value = (
        [{"mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11", "title": "Test Mod"}]
        if has_mods
        else []
    )
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background",
        lambda task, on_success, _on_error: on_success(task()),
    )
    win = MainWindow()
    try:
        library_page = "list" if has_mods else "empty"
        assert win.stack.get_visible_child_name() == library_page
        sidebar = win.library_pane
        game_row = win.nav_list.get_selected_row()
        assert game_row.game_id == test_plugin.game_id

        assert sidebar.management_section.downloads_row.activate()
        assert win.stack.get_visible_child_name() == "downloads"
        assert game_row.activate()
        assert win.stack.get_visible_child_name() == library_page

        assert sidebar.management_section.logs_row.activate()
        assert win.stack.get_visible_child_name() == "logs"
        sidebar.games_section.refresh_game_list(known_games=[test_plugin.game_id])
        assert win.stack.get_visible_child_name() == "logs"
        assert win.nav_list.get_selected_row() == sidebar.management_section.logs_row
        game_row = win.nav_list.get_row_at_index(1)
        assert game_row.game_id == test_plugin.game_id
        assert game_row.activate()
        assert win.stack.get_visible_child_name() == library_page

        assert sidebar.management_section.downloads_row.activate()
        assert win.stack.get_visible_child_name() == "downloads"
        win.switch_to_mods()
        assert win.stack.get_visible_child_name() == library_page
        assert win.nav_list.get_selected_row() == game_row

        win.stack.set_visible_child_name("game_switcher")
        games_pane = win.game_switcher_pane
        games_pane.open_game_config(test_plugin.game_id)
        assert games_pane.main_stack.get_visible_child_name() == "config"

        sidebar.games_section.refresh_game_list(known_games=[test_plugin.game_id])
        assert games_pane.main_stack.get_visible_child_name() == "config"

        assert win.nav_list.get_selected_row().activate()
        assert games_pane.main_stack.get_visible_child_name() == "grid"
    finally:
        win.destroy()


def test_redirects_follow_visible_view_and_allow_single_activation_return(
    test_plugin, monkeypatch
) -> None:
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.game_id]
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    win = MainWindow()
    try:
        sidebar = win.library_pane
        health_row = sidebar.tools_section.conflict_row
        assert health_row.activate()
        assert win.stack.get_visible_child_name() == "deployment_health"

        # Exercise the original redirect through the actual button signal.
        win.deployment_health_pane._tools_btn.emit("clicked")
        assert win.stack.get_visible_child_name() == "modding_tools"
        assert win.nav_list.get_selected_row() == sidebar.tools_section.modding_tools_row
        assert health_row.activate()
        assert win.stack.get_visible_child_name() == "deployment_health"

        targets = {}
        index = 0
        while (row := win.nav_list.get_row_at_index(index)) is not None:
            target = getattr(row, "target_id", None)
            if target:
                targets[target] = row
            index += 1
        game_row = win.nav_list.get_row_at_index(1)
        targets.update(list=game_row, empty=game_row)

        # Every main-page redirect uses the same synchronization, including lazy panes.
        for target, row in targets.items():
            if target in ("list", "empty"):
                row = win.nav_list.get_row_at_index(1)
            elif target == "game_switcher":
                row = win.nav_list.get_row_at_index(0)
            callback = getattr(row, "_action_cb", None)
            navigation_action = MagicMock(wraps=callback)
            with monkeypatch.context() as redirect_patch:
                redirect_patch.setattr(row, "_action_cb", navigation_action, raising=False)
                win.stack.set_visible_child_name(target)
                assert win.stack.get_visible_child_name() == target
                assert win.nav_list.get_selected_row() == row
                navigation_action.assert_not_called()

            sidebar.games_section.refresh_game_list(known_games=[test_plugin.game_id])
            assert win.stack.get_visible_child_name() == target
            selected = win.nav_list.get_selected_row()
            if target in ("list", "empty"):
                assert selected.game_id == test_plugin.game_id
            else:
                assert selected.target_id == target

            # One activation must navigate back after each redirect.
            return_row = sidebar.management_section.downloads_row
            if target == "downloads":
                return_row = health_row
            assert return_row.activate()
            assert win.stack.get_visible_child_name() == (
                "deployment_health" if target == "downloads" else "downloads"
            )

        # Pages without a sidebar destination must release the old highlight.
        win.stack.set_visible_child_name("onboarding")
        assert win.nav_list.get_selected_row() is None
        assert health_row.activate()
        assert win.stack.get_visible_child_name() == "deployment_health"
    finally:
        win.destroy()


def test_game_list_refresh_loads_replacement_after_active_game_removal(
    test_plugin, monkeypatch
) -> None:
    replacement = replace(
        test_plugin,
        game_id="replacement_game",
        domain_name="replacement_game",
        display_name="Replacement Game",
    )
    plugin_registry.register(replacement)
    monkeypatch.setattr(config, "active_game_id", test_plugin.display_name)
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.display_name, replacement.display_name]
    manager.get_local_mods.return_value = []
    manager.db.get_installed_mod_summaries.return_value = []
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )

    win = MainWindow()
    try:
        assert win.current_game == test_plugin.display_name
        manager.get_local_mods.reset_mock()
        # Removing the active plugin selects a fallback before notifying the window.
        config.active_game_id = replacement.display_name
        manager.get_known_games.return_value = [replacement.display_name]

        win._on_game_plugins_changed(GamePluginsChanged(test_plugin.domain_name, removed=True))

        assert win.current_game == replacement.display_name
        manager.get_local_mods.assert_called_once_with(
            replacement.display_name, profile_id=None, draft_states=None
        )
    finally:
        win.destroy()


def test_main_window_debounce_coalesces_multiple_reloads() -> None:
    """Multiple rapid calls to load_mods_from_db collapse into one debounce."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            assert win.mod_sync._load_debounce_source_id == 0

            # Call load_mods_from_db multiple times without immediate=True
            win.load_mods_from_db()
            first_id = win.mod_sync._load_debounce_source_id
            assert first_id != 0

            win.load_mods_from_db()
            second_id = win.mod_sync._load_debounce_source_id
            assert second_id != 0
            assert second_id != first_id

            win.load_mods_from_db()
            third_id = win.mod_sync._load_debounce_source_id
            assert third_id != 0
            assert third_id != second_id
        finally:
            win.close()


def test_main_window_selection_preservation() -> None:
    """Selection is preserved across list reload."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = [
        {"mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11", "title": "Mod A", "author": "Author A"},
        {"mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4", "title": "Mod B", "author": "Author B"},
    ]

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        # Directly populate items
        item_a = ModItem(
            mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
            source="nexus",
            provider_mod_id="100",
            title="Mod A",
            author="Author A",
        )
        item_b = ModItem(
            mod_uid="69ef0155-d7ae-5917-91a6-5575e802eac4",
            source="nexus",
            provider_mod_id="200",
            title="Mod B",
            author="Author B",
        )
        win.list_store.append(item_a)
        win.list_store.append(item_b)

        # Select item B
        win.selection_model.select_item(1, unselect_rest=True)
        selected = win._get_selected_mods()
        assert len(selected) == 1
        assert selected[0].mod_uid == "69ef0155-d7ae-5917-91a6-5575e802eac4"

        # Run reload logic
        win._do_load_mods_from_db()

        # Selection should still be preserved
        re_selected = win._get_selected_mods()
        assert len(re_selected) == 1
        assert re_selected[0].mod_uid == "69ef0155-d7ae-5917-91a6-5575e802eac4"


def test_main_window_applies_update_snapshot_in_place() -> None:
    """The update snapshot updates the target item without clearing the list store."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mod_uid = "c1eadddb-e1c2-5adf-9f58-198d45560e11"
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "source": "nexus",
            "provider_mod_id": "100",
            "title": "Mod 100 Old",
            "author": "Author A",
            "active_file_name": "mod_100.zip",
            "files": [
                {
                    "file_name": "mod_100.zip",
                    "local_version": "1.0",
                    "version": "1.0",
                    "status": "Downloaded",
                    "is_outdated": False,
                }
            ],
        }
    ]
    updated_mods = [
        {
            "mod_uid": mod_uid,
            "title": "Mod 100 Updated",
            "author": "Author A",
            "is_outdated": True,
            "files": [
                {
                    "file_name": "mod_100.zip",
                    "local_version": "1.0",
                    "version": "2.0",
                    "status": "Downloaded",
                    "is_outdated": True,
                }
            ],
            "active_file_name": "mod_100.zip",
        }
    ]

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.mod_sync.run_in_background",
            side_effect=lambda task, on_success, on_error: on_success(task()),
        ),
    ):
        win = MainWindow()
        win.refresh_mods()
        item = win.get_mod_item_by_id(mod_uid)
        assert item is not None
        win.selection_model.select_item(0, unselect_rest=True)

        # Initial checks
        assert item.title == "Mod 100 Old"
        assert item.is_outdated is False
        previous_group_id = item.group_id

        # Run in-place update
        win.update_checker._apply_mods_snapshot("Test Game", [mod_uid], updated_mods)

        # Check in-place mutation
        assert item.title == "Mod 100 Updated"
        assert item.is_outdated is True
        assert item.active_upstream_version == "2.0"
        assert win.get_mod_item_by_id(item.group_id) is item
        assert win.get_mod_item_by_id(previous_group_id) is None
        # Selection should still be retained
        selected = win._get_selected_mods()
        assert len(selected) == 1
        assert selected[0] == item


@pytest.mark.parametrize("close_main_first", [True, False])
def test_preferences_close_reschedules_only_while_main_window_is_open(
    monkeypatch, close_main_first
) -> None:
    monkeypatch.setattr(main_window, "ModManager", MagicMock())
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    monkeypatch.setattr(config, "smart_update_scheduled_enabled", True)
    monkeypatch.setattr(config, "save_ui_state", MagicMock())
    monkeypatch.setattr(config, "save_settings", MagicMock())
    win = MainWindow()
    prefs = Gtk.Window(transient_for=win)
    context = GLib.MainContext.default()
    initial_timer = win.update_checker._scheduled_update_source_id
    assert initial_timer is not None and context.find_source_by_id(initial_timer)
    from dunamodmanager.gui.preferences import PreferencesWindow

    monkeypatch.setattr(PreferencesWindow, "_instance", prefs)
    mock_open = MagicMock(return_value=prefs)
    monkeypatch.setattr(PreferencesWindow, "open", mock_open)
    # Drive the real close-request signal even when Broadway has not mapped the window.
    monkeypatch.setattr(prefs, "close", lambda: prefs.emit("close-request"))
    schedule = MagicMock(wraps=win._setup_scheduled_updates)
    monkeypatch.setattr(win, "_setup_scheduled_updates", schedule)
    timers_at_preferences_close = []

    def close_preferences(_window):
        timers_at_preferences_close.append(context.find_source_by_id(initial_timer))
        PreferencesWindow._instance = None
        return False

    prefs.connect("close-request", close_preferences)
    try:
        prefs.present()
        win.on_preferences_action(None, None)
        win.on_preferences_action(None, None)
        assert mock_open.call_count == 2
        assert all(call.kwargs["manager"] is win.manager for call in mock_open.call_args_list)

        if close_main_first:
            win._on_close_request(win)
            assert win.update_checker._scheduled_update_source_id is None
        else:
            prefs.close()
            replacement_timer = win.update_checker._scheduled_update_source_id
            assert replacement_timer not in (None, initial_timer)
            assert context.find_source_by_id(replacement_timer)

        schedule.assert_called_once_with()
        assert len(timers_at_preferences_close) == 1 and timers_at_preferences_close[0]
        assert context.find_source_by_id(initial_timer) is None
    finally:
        prefs.destroy()
        win.destroy()


def test_game_switch_discards_draft_and_exits_bisection_scoping(monkeypatch) -> None:
    monkeypatch.setattr(main_window, "ModManager", MagicMock())
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    monkeypatch.setattr(config, "active_game_id", "test_game_a")
    win = MainWindow()
    try:
        win.viewed_profile_id = "test_draft"
        win.profile_draft_session = ProfileDraftSession("test_game_a", "test_draft", "Draft")
        win.filter_panel.active_status_filters = {ModStatus.DISABLED}
        win.enter_bisection_scoping_mode("test_game_a")
        assert win.bisection_scoping_banner.get_visible()
        assert win.filter_panel.active_status_filters == {ModStatus.ENABLED}

        win.on_game_selected("test_game_b")

        assert win.current_game == config.active_game_id == "test_game_b"
        assert win.viewed_profile_id is None
        assert win.profile_draft_session is None
        assert not win.bisection_scoping_banner.get_visible()
        assert win.filter_panel.active_status_filters == {ModStatus.DISABLED}
    finally:
        win.destroy()


def test_overlapping_busy_operations_keep_sidebar_progress_visible(monkeypatch) -> None:
    monkeypatch.setattr(main_window, "ModManager", MagicMock())
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    win = MainWindow()
    try:
        win.mod_sync.invalidate_pending_loads()
        win.begin_busy()
        win.begin_busy()
        wait_until(win.batch_progress.get_reveal_child)
        win.end_busy()
        assert win.batch_progress.get_reveal_child()
        win.end_busy()
        assert not win.batch_progress.get_reveal_child()
    finally:
        win.destroy()


def test_main_window_switch_to_mods_list() -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.conn.cursor.return_value.fetchone.return_value = (1,)

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        # Add mock game row
        row = Gtk.ListBoxRow()
        row._is_game_row = True
        row.game_id = "Test Game"
        win.nav_list.append(row)
        win.list_store.append(
            ModItem(
                mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
                source="nexus",
                provider_mod_id="12345",
                title="Mod 12345",
                author="Author",
            )
        )

        win.switch_to_mods_list("test_game", "0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1")
        assert win.stack.get_visible_child_name() == "list"


def test_main_window_switch_to_mods_list_unavailable_shows_toast() -> None:
    """
    Unavailable mod in switch_to_mods_list shows a toast and does not
    change selection.
    """
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.conn.cursor.return_value.fetchone.return_value = None

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.mod_sync.invalidate_pending_loads()
        win.show_toast = MagicMock()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod 1",
            author="Author",
        )
        win.list_store.append(item1)
        win.selection_model.select_item(0, unselect_rest=True)

        # Try to switch to non-existent mod 999
        win.switch_to_mods_list("test_game", "cddfa1ac-cf32-5074-8fa4-04579ec96f31")

        # Toast shown
        win.show_toast.assert_called_once_with("Mod is not available")


def test_main_window_switch_to_mods_list_available_focuses_mod() -> None:
    """Available mod in switch_to_mods_list selects and binds the item."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.conn.cursor.return_value.fetchone.return_value = (1,)

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod 1",
            author="Author",
        )
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod 2",
            author="Author",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)

        win.switch_to_mods_list("test_game", "7c38d926-28b5-5369-941e-1ccb751943be")

        selected = win._get_selected_mods()
        assert len(selected) == 1
        assert selected[0].mod_uid == "7c38d926-28b5-5369-941e-1ccb751943be"
        assert win.stack.get_visible_child_name() == "list"


def test_main_window_switch_to_mods_list_group_id_and_file_name() -> None:
    """Test switch_to_mods_list with group_id and file_name."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.conn.cursor.return_value.fetchone.return_value = None

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.show_toast = MagicMock()
        item1 = ModItem(
            mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
            source="nexus",
            provider_mod_id="100",
            title="Custom Mod",
            author="Author",
            active_file_name="custom_mod_v1.zip",
        )
        win.list_store.append(item1)

        # Switch by group_id
        win.switch_to_mods_list("test_game", "c1eadddb-e1c2-5adf-9f58-198d45560e11_Custom Mod")
        win.show_toast.assert_not_called()
        selected = win._get_selected_mods()
        assert len(selected) == 1
        assert selected[0].mod_uid == "c1eadddb-e1c2-5adf-9f58-198d45560e11"

        # Switch by file_name
        win.switch_to_mods_list("test_game", "custom_mod_v1.zip")
        win.show_toast.assert_not_called()


def test_main_window_selection_debounce() -> None:
    """Rapid selection changes debounce and replace timer."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod 1",
            author="Author",
        )
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod 2",
            author="Author",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)

        win.selection_model.select_item(0, unselect_rest=True)
        id1 = win._selection_idle_id
        assert id1 != 0

        # Rapidly change selection to item 1
        win.selection_model.select_item(1, unselect_rest=True)
        id2 = win._selection_idle_id
        assert id2 != 0
        assert id2 != id1


def test_main_window_scroll_to_mod_timer_cancelled_on_close() -> None:
    """Verify that _scroll_to_mod_source_id is cleaned up on close."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win._scroll_to_mod_source_id = 9999
        with patch("dunamodmanager.gui.main_window.GLib.source_remove") as rm:
            win._on_close_request(win)
            rm.assert_any_call(9999)
            assert win._scroll_to_mod_source_id == 0


def test_main_window_scroll_position_preserved_on_delete() -> None:
    """Scroll position in col_scroll is preserved when an item is deleted."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with (
        patch(
            "dunamodmanager.gui.main_window.ModManager",
            return_value=mock_manager,
        ),
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        win = MainWindow()
        mock_manager.get_local_mods.return_value = [
            {"mod_uid": "27f9c579-86a8-52e2-a419-b6a1dde2e6f8", "title": "Mod 1", "author": "A"},
        ]
        item1 = ModItem(
            mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
            source="nexus",
            provider_mod_id="1",
            title="Mod 1",
            author="A",
        )
        item2 = ModItem(
            mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
            source="nexus",
            provider_mod_id="2",
            title="Mod 2",
            author="A",
        )
        win.list_store.append(item1)
        win.list_store.append(item2)

        # Set scroll position on col_scroll adjustment
        v_adj = win.col_scroll.get_vadjustment()
        assert v_adj is not None
        v_adj.set_upper(1000.0)
        v_adj.set_page_size(200.0)
        v_adj.set_value(350.0)

        # Select item 2
        win.selection_model.select_item(1, unselect_rest=True)

        # Trigger reload where item 2 is deleted
        win._do_load_mods_from_db()

        # Selection is empty and scroll position restored
        assert len(win._get_selected_mods()) == 0
        assert v_adj.get_value() == 350.0


def test_focus_dmm_from_dependency_graph() -> None:
    """DependencyGraphWindow.actions.focus_dmm calls switch_to_mods_list."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_main = MagicMock()

    from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

    graph_win = DependencyGraphWindow(
        "Test Game",
        mock_manager,
        parent_window=mock_main,
    )
    graph_win.actions.focus_dmm("2804", "Manual Reload")
    mock_main.switch_to_mods_list.assert_called_once_with("Test Game", "2804")
    assert mock_main.switch_to_mods_list.called
    mock_main.present.assert_called_once()
    assert mock_main.present.called


def test_main_window_reorder_columns() -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        new_order = [
            "Title",
            "Status",
            "Author",
            "Version",
            "Categories",
            "Updated",
            "Downloaded",
        ]
        win.reorder_columns(new_order)
        assert config.ui_state.get("columns_order") == new_order


def test_main_window_toggle_preview_pane() -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        assert win._pane_collapsed is False
        assert win.right_pane_container.get_visible() is True

        # Verify window decorations are on right_header while right pane is open
        assert win.list_header.get_show_end_title_buttons() is False
        assert win.right_header.get_show_end_title_buttons() is True
        assert win.right_header_title.get_label() == "Details"
        assert win.filter_panel.filter_actions_box.get_visible() is False

        # Collapse preview pane -> window decorations hand off to list_header
        win.sidebar_toggle_btn.emit("clicked")
        assert win._pane_collapsed is True
        assert win.right_pane_container.get_visible() is False
        assert win.list_header.get_show_end_title_buttons() is True

        # Expand preview pane -> window decorations return to right_header
        win.sidebar_toggle_btn.emit("clicked")
        assert win._pane_collapsed is False
        assert win.right_pane_container.get_visible() is True
        assert win.right_stack.get_visible_child_name() == "details"
        assert win.list_header.get_show_end_title_buttons() is False
        assert win.right_header.get_show_end_title_buttons() is True
        assert win.right_header_title.get_label() == "Details"
        assert win.filter_panel.filter_actions_box.get_visible() is False

        # Test alternating to filters and reopening details when right pane is collapsed
        win.filter_toggle_btn.set_active(True)
        assert win.right_stack.get_visible_child_name() == "filters"
        assert win.filter_toggle_btn.get_active() is True
        assert win.preview_toggle_btn.get_active() is False
        assert win.list_header.get_show_end_title_buttons() is False
        assert win.right_header_title.get_label() == "Filters"
        assert win.filter_panel.filter_actions_box.get_visible() is True

        # Collapse right pane -> window decorations hand off to list_header
        win.sidebar_toggle_btn.emit("clicked")
        assert win._pane_collapsed is True
        assert win.right_pane_container.get_visible() is False
        assert win.preview_toggle_btn.get_active() is False
        assert win.filter_toggle_btn.get_active() is False
        assert win.list_header.get_show_end_title_buttons() is True

        # Reopening restores Filters and moves window controls back to the pane.
        win.sidebar_toggle_btn.emit("clicked")
        assert win._pane_collapsed is False
        assert win.right_pane_container.get_visible() is True
        assert win.right_stack.get_visible_child_name() == "filters"
        assert win.preview_toggle_btn.get_active() is False
        assert win.filter_toggle_btn.get_active() is True
        assert win.list_header.get_show_end_title_buttons() is False


def test_details_stay_open_when_the_window_and_splitter_are_narrow(
    monkeypatch, test_plugin
) -> None:
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.game_id]
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(MainWindow, "load_mods_from_db", lambda *_args, **_kwargs: None)
    win = MainWindow()
    try:
        win.stack.set_visible_child_name("list")
        win.set_default_size(880, 600)
        Gtk.Widget.set_visible(win, True)
        paned = win.details_paned
        right_pane = win.right_pane_container
        wait_until(lambda: right_pane.get_mapped() and right_pane.get_width() > 0)
        win._show_details_pane()
        assert win.get_width() < 900
        wait_until(
            lambda: (
                not getattr(win, "_is_programmatic_pane_positioning", False)
                and not win._is_window_resizing
            )
        )

        saved_width = win._saved_preview_width
        assert not paned.get_start_child().get_visible()
        paned.set_position(paned.get_width())
        assert right_pane.get_mapped()
        ok, bounds = right_pane.compute_bounds(win)
        assert ok and bounds.get_x() >= 0
        assert bounds.get_x() + bounds.get_width() <= win.get_width()
        assert config.ui_state["preview_pane_visible"]
        win._collapse_right_pane()
        assert paned.get_start_child().get_visible()
        win._show_details_pane()
        assert not paned.get_start_child().get_visible()
        assert win._saved_preview_width == saved_width
    finally:
        win.close()


def test_select_mod_by_id_switches_stack_to_list() -> None:
    """Test select_mod_by_id switches main stack back to list from other views."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.conn.cursor.return_value.fetchone.return_value = (1,)

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.list_store.append(
            ModItem(
                mod_uid="cddfa1ac-cf32-5074-8fa4-04579ec96f31",
                source="nexus",
                provider_mod_id="999",
                title="Test Mod 999",
                author="Author",
            )
        )
        # Put window on downloads page
        win.stack.set_visible_child_name("downloads")
        assert win.stack.get_visible_child_name() == "downloads"

        # Select mod by ID
        res = win.select_mod_by_id("cddfa1ac-cf32-5074-8fa4-04579ec96f31")
        assert res is True
        assert win.stack.get_visible_child_name() == "list"


@pytest.mark.parametrize("switch_to_list", [False, True], ids=["select-by-id", "switch-to-list"])
def test_navigation_immediately_reveals_mod_excluded_by_search(
    test_plugin, monkeypatch, switch_to_list
) -> None:
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.game_id]
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", MagicMock())
    win = MainWindow()
    context = GLib.MainContext.default()
    search_sources = []
    timeout_add = GLib.timeout_add

    def track_search_timeout(delay, callback, *args, **kwargs):
        source_id = timeout_add(delay, callback, *args, **kwargs)
        if delay == 150:
            search_sources.append(source_id)
        return source_id

    def dispatch_pending_searches():
        for source_id in search_sources:
            source = context.find_source_by_id(source_id)
            if source is not None:
                source.set_ready_time(0)
        while context.pending():
            context.iteration(False)

    monkeypatch.setattr(GLib, "timeout_add", track_search_timeout)
    try:
        win.mod_sync.invalidate_pending_loads()
        alpha = ModItem(mod_uid="first_mod", title="Alpha")
        target = ModItem(mod_uid="target_mod", title="Bravo")
        win.list_store.splice(0, 0, [alpha, target])
        win.search_entry.set_text("alpha")
        dispatch_pending_searches()
        assert win.selection_model.get_n_items() == 1
        assert win.selection_model.get_item(0) is alpha

        win.search_entry.set_text("missing")
        assert context.find_source_by_id(search_sources[-1]) is not None
        assert win.selection_model.get_item(0) is alpha

        if switch_to_list:
            win.switch_to_mods_list(test_plugin.game_id, target.mod_uid)
        else:
            assert win.select_mod_by_id(target.mod_uid)
        assert win._get_selected_mods() == [target]
        assert win.selection_model.get_n_items() == 2
        assert win.search_entry.get_text() == ""
        assert win.filter_panel.mod_count_lbl.get_text() == translate(
            "ui.library.filter.showing_all", total=2
        )

        dispatch_pending_searches()
        assert win._get_selected_mods() == [target]
        assert win.selection_model.get_n_items() == 2
        assert win.search_entry.get_text() == ""
    finally:
        win._on_close_request(win)
        win.destroy()


def test_main_window_sidebar_controls_select_and_restore_each_view() -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            sidebar = win.sidebar_toggle_btn
            filters = win.filter_toggle_btn
            details = win.preview_toggle_btn
            assert win.right_stack.get_visible_child_name() == "details"
            assert sidebar.is_ancestor(win.list_header)

            for button, other, view, icon in (
                (filters, details, "filters", icons.SHOW_FILTERS),
                (details, filters, "details", icons.TEXT_DOCUMENT),
            ):
                assert button.is_ancestor(win.list_header)
                assert not win.right_header_close_btn.get_visible()
                button.emit("clicked")
                assert win.right_stack.get_visible_child_name() == view
                assert button.get_active() and not other.get_active()

                # Clicking the selected view leaves the sidebar open.
                button.emit("clicked")
                assert win.right_pane_container.get_visible()
                assert win.right_stack.get_visible_child_name() == view
                assert button.get_active()
                assert button.get_child().get_icon_name() == icon
                assert sidebar.get_child().get_icon_name() == icons.CLOSE_PREVIEW

                sidebar.emit("clicked")
                assert not win.right_pane_container.get_visible()
                assert sidebar.get_visible()
                assert sidebar.get_child().get_icon_name() == icons.OPEN_PREVIEW

                # Clicking Details or Filters while collapsed opens that view directly.
                button.emit("clicked")
                assert win.right_pane_container.get_visible()
                assert win.right_stack.get_visible_child_name() == view
                assert button.get_active() and not other.get_active()
                assert sidebar.get_child().get_icon_name() == icons.CLOSE_PREVIEW

                sidebar.emit("clicked")
                assert not win.right_pane_container.get_visible()

                sidebar.emit("clicked")
                assert win.right_pane_container.get_visible()
                assert win.right_stack.get_visible_child_name() == view
                assert button.get_active() and not other.get_active()
                assert sidebar.get_child().get_icon_name() == icons.CLOSE_PREVIEW
        finally:
            win.destroy()


def test_on_game_selected_runs_summary_check_and_settings_save_off_main() -> None:
    """Game switching dispatches summary check and settings persistence off the main loop."""
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    mock_manager.get_known_games.return_value = ["Test Game", "Second Game", "Third Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.db.get_installed_mod_summaries.return_value = []

    pending_jobs: list[tuple] = []

    def _capture_bg(task, on_success=None, on_error=None):
        pending_jobs.append((task, on_success, on_error))

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.main_window.run_in_background",
            side_effect=_capture_bg,
        ),
        patch("dunamodmanager.gui.main_window.config.save_settings") as mock_save_settings,
    ):
        win = MainWindow()
        try:
            win._is_initializing_games = False
            pending_jobs.clear()
            mock_manager.db.get_installed_mod_summaries.reset_mock()
            mock_save_settings.reset_mock()

            # Selecting a new game must not execute DB summary query or settings write on-main
            win.on_game_selected("Second Game")
            assert config.active_game_id == "Second Game"
            mock_manager.db.get_installed_mod_summaries.assert_not_called()
            mock_save_settings.assert_not_called()
            assert win._pending_summary_game == "Second Game"
            seq_second = win._game_selection_seq

            # Re-entrant selection for the same pending game skips redundant scheduling
            jobs_before_reentrant = len(pending_jobs)
            win.on_game_selected("Second Game")
            assert len(pending_jobs) == jobs_before_reentrant

            # Switch again before the first summary worker completes; stale completion must bail out
            win.on_game_selected("Third Game")
            assert config.active_game_id == "Third Game"
            assert win._game_selection_seq > seq_second

            # Run captured background tasks cleanly off-main simulation (FIFO: save, then summary)
            win.stack.set_visible_child_name("list")
            assert len(pending_jobs) >= 4
            save_jobs: list[tuple] = []
            summary_jobs: list[tuple] = []
            for job in pending_jobs:
                saves_before = mock_save_settings.call_count
                summaries_before = mock_manager.db.get_installed_mod_summaries.call_count
                result = job[0]()
                if mock_save_settings.call_count > saves_before:
                    save_jobs.append((job, result))
                elif mock_manager.db.get_installed_mod_summaries.call_count > summaries_before:
                    summary_jobs.append((job, result))
            assert len(save_jobs) >= 2
            assert len(summary_jobs) >= 2
            mock_save_settings.assert_called()

            (first_job, stale_res) = summary_jobs[0]
            for job, result in summary_jobs[1:]:
                if job[1] is not None:
                    job[1](result)

            # Replay stale summary result from "Second Game" after switching to "Third Game"
            assert first_job[1] is not None
            first_job[1](stale_res)
            assert config.active_game_id == "Third Game"

            # Verify summary error clears pending state gracefully
            pending_jobs.clear()
            mock_manager.db.get_installed_mod_summaries.side_effect = RuntimeError("db read failed")
            try:
                win.on_game_selected("Test Game")
                assert len(pending_jobs) >= 2
                err_job = None
                for job in pending_jobs:
                    try:
                        job[0]()
                    except RuntimeError as exc:
                        if "db read failed" in str(exc):
                            err_job = job
                            break
                        raise
                assert err_job is not None
                assert err_job[2] is not None
                err_job[2](RuntimeError("db read failed"))
                assert win._pending_summary_game is None
            finally:
                mock_manager.db.get_installed_mod_summaries.side_effect = None
        finally:
            win.destroy()
            assert win._subscriptions_cleaned is True
            assert getattr(win.mod_column_view, "_is_destroyed", False) is True


def test_main_window_startup_and_switch_avoid_sync_known_games(test_plugin) -> None:
    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = None
    main_thread_known_game_calls = 0

    def _tracked_known_games() -> list[str]:
        nonlocal main_thread_known_game_calls
        if threading.current_thread() is threading.main_thread():
            main_thread_known_game_calls += 1
        return [test_plugin.display_name]

    mock_manager.get_known_games.side_effect = _tracked_known_games
    mock_manager.get_local_mods.return_value = []

    queue = BackgroundTaskQueue()

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.main_window.run_in_background", side_effect=queue),
    ):
        win = MainWindow()
        try:
            # Cold startup loads mods immediately and never calls get_known_games on main thread
            assert main_thread_known_game_calls == 0
            assert win.mod_sync._load_debounce_source_id == 0

            # Execute captured startup jobs on a worker thread and confirm known_games ran off-main
            assert len(queue) >= 1
            with ThreadPoolExecutor(max_workers=1) as worker:
                while queue.jobs:
                    job = queue.jobs.pop(0)
                    res = worker.submit(job.task).result(timeout=5)
                    if job.on_success is not None:
                        job.on_success(res)
            assert mock_manager.get_known_games.call_count == 1
            assert main_thread_known_game_calls == 0

            win._is_initializing_games = False
            win.on_game_selected("second_game")
            assert main_thread_known_game_calls == 0
        finally:
            win._on_close_request(win)
            win.destroy()


@pytest.mark.parametrize(
    "scenario",
    [
        "cross-device",
        "same-device",
        "existing-staging-device",
        "dismissed",
        "stale-game",
        "superseded-request",
        "destroyed",
        "io-error",
        "save-error",
    ],
)
def test_secondary_staging_handoff(scenario, tmp_path, test_plugin, monkeypatch, caplog) -> None:
    from gi.repository import Adw

    mount = tmp_path / "drive <2> & data"
    mount.mkdir()
    default_staging = mount / "staging"
    plugin = replace(
        test_plugin,
        deployment_root=mount / "game",
        staging_root=tmp_path / "secondary" if scenario == "existing-staging-device" else None,
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
        dismissed_secondary_staging=scenario == "dismissed",
    )
    jobs: list[tuple] = []
    calls: list[tuple[str, bool]] = []
    dialogs: list[tuple] = []
    gui_thread = threading.get_ident()

    def capture(task, on_success=None, on_error=None):
        jobs.append((task, on_success, on_error))

    def record(operation):
        calls.append((operation, threading.get_ident() == gui_thread))

    def compare_device(_game_path, staging_path):
        record("device")
        return scenario == "same-device" or staging_path == plugin.staging_root

    def find_mount(_game_path):
        record("mount")
        return mount

    def suggest_path(_game_path, _game_id):
        record("suggestion")
        return default_staging

    def stat_path(path, *args, **kwargs):
        if path == default_staging:
            record("stat")
            if scenario == "io-error":
                raise PermissionError("staging directory unreadable")
        return original_stat(path, *args, **kwargs)

    def create_directory(path, *args, **kwargs):
        if path == default_staging:
            record("mkdir")
        return original_mkdir(path, *args, **kwargs)

    def save_plugin(updated):
        record("save")
        if scenario == "save-error":
            raise PermissionError("plugin overlay not writable")
        return original_save(updated)

    def choose(dialog, parent, _cancellable, callback):
        assert threading.get_ident() == gui_thread
        dialogs.append((dialog, parent, callback))

    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [plugin.display_name]
    manager.get_local_mods.return_value = []
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", capture)
    monkeypatch.setattr(secondary_staging, "run_in_background", capture)
    win = MainWindow()
    try:
        original_stat, original_mkdir = Path.stat, Path.mkdir
        original_save = secondary_staging.plugin_registry.save_plugin
        monkeypatch.setattr(fs, "is_same_device", compare_device)
        monkeypatch.setattr(fs, "get_mount_point", find_mount)
        monkeypatch.setattr(fs, "get_default_secondary_staging_dir", suggest_path)
        monkeypatch.setattr(Path, "stat", stat_path)
        monkeypatch.setattr(Path, "mkdir", create_directory)
        monkeypatch.setattr(secondary_staging.plugin_registry, "save_plugin", save_plugin)
        monkeypatch.setattr(Adw.AlertDialog, "choose", choose)
        caplog.set_level("DEBUG", logger=main_window.__name__)
        jobs.clear()
        win.current_game = plugin.game_id
        win._schedule_secondary_staging_check(plugin, plugin.game_id)
        assert not calls and not dialogs
        if scenario == "dismissed":
            assert not jobs
            return

        assert len(jobs) == 1
        task, on_success, on_error = jobs.pop()
        with ThreadPoolExecutor(max_workers=1) as worker:
            pending = worker.submit(task)
            if scenario == "io-error":
                with pytest.raises(PermissionError) as failure:
                    pending.result(timeout=5)
                on_error(failure.value)
                assert "staging directory unreadable" in caplog.text
            else:
                suggestion = pending.result(timeout=5)
                if scenario == "stale-game":
                    win.current_game = "another_game"
                elif scenario == "superseded-request":
                    win._schedule_secondary_staging_check(None, plugin.game_id)
                elif scenario == "destroyed":
                    win.destroy()
                on_success(suggestion)

            expected_calls = {
                "same-device": ["device"],
                "existing-staging-device": ["device", "device"],
            }.get(scenario, ["device", "mount", "suggestion", "stat"])
            # The real render path must add zero main-thread filesystem calls.
            assert calls == [(operation, False) for operation in expected_calls]

            if scenario not in ("cross-device", "save-error"):
                assert not dialogs and not jobs
                return

            [(dialog, parent, respond)] = dialogs
            assert parent is win
            assert str(mount) in dialog.get_body()
            assert not dialog.get_body_use_markup()
            assert dialog.get_response_label("default") == translate(
                "ui.preferences.dialogs.secondary_staging.action_create_default",
                path=str(default_staging),
            )
            assert not jobs
            respond(dialog, "default")
            assert calls == [(operation, False) for operation in expected_calls]
            save, on_saved, on_save_error = jobs.pop()
            saved = worker.submit(save)
            if scenario == "save-error":
                with pytest.raises(PermissionError) as failure:
                    saved.result(timeout=5)
                on_save_error(failure.value)
                assert plugin.staging_root is None
                assert not win._internal_plugin_update
            else:
                on_saved(saved.result(timeout=5))
                assert plugin.staging_root == default_staging
            assert calls[-2:] == [("mkdir", False), ("save", False)]
    finally:
        if scenario != "destroyed":
            win.destroy()


def test_removing_last_game_clears_state_and_readding_reloads_fully(
    test_plugin, monkeypatch
) -> None:
    """Removing the last game clears active window state, then re-adding reloads cleanly."""
    monkeypatch.setattr(config, "active_game_id", test_plugin.display_name)
    manager = MagicMock()
    manager.nexus_fetch_queue = None
    manager.get_known_games.return_value = [test_plugin.display_name]
    sample_mod = [
        {
            "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "title": "Test Mod",
            "author": "Author",
        }
    ]
    manager.get_local_mods.return_value = sample_mod
    manager.db.get_installed_mod_summaries.return_value = sample_mod
    monkeypatch.setattr(
        main_window, "ModManager", lambda *, defer_nexus_download_info=False: manager
    )
    monkeypatch.setattr(main_window, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_sync.run_in_background", run_in_background_sync
    )
    monkeypatch.setattr(config, "save_settings", lambda: None)

    win = MainWindow()
    try:
        assert win.current_game == test_plugin.display_name
        assert win.list_store.get_n_items() == 1
        win.details_pane.bind_item(win.list_store.get_item(0), force_rebuild=True)
        assert win.details_pane.current_item is not None

        win.viewed_profile_id = "test_draft"
        win.profile_draft_session = ProfileDraftSession(
            test_plugin.domain_name, "test_draft", "Draft"
        )
        win.enter_bisection_scoping_mode(test_plugin.display_name)
        assert win.bisection_scoping_banner.get_visible()

        # Simulate removing the last configured game
        config.active_game_id = ""
        manager.get_known_games.return_value = []
        win._on_game_plugins_changed(GamePluginsChanged(test_plugin.domain_name, removed=True))

        assert win.current_game == ""
        assert win.viewed_profile_id is None
        assert win.profile_draft_session is None
        assert not win.bisection_scoping_banner.get_visible()
        assert win.list_store.get_n_items() == 0
        assert win.details_pane.current_item is None
        assert win.stack.get_visible_child_name() == "onboarding"

        # Re-adding the same game runs full selection reload
        manager.get_local_mods.reset_mock()
        manager.get_known_games.return_value = [test_plugin.display_name]
        win._on_game_plugins_changed(GamePluginsChanged(test_plugin.domain_name, removed=False))

        assert win.current_game == test_plugin.display_name
        assert config.active_game_id == test_plugin.display_name
        manager.get_local_mods.assert_called_once_with(
            test_plugin.display_name, profile_id=None, draft_states=None
        )
        assert win.list_store.get_n_items() == 1
        assert win.stack.get_visible_child_name() == "list"
    finally:
        win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
