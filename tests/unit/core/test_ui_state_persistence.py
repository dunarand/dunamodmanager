"""Unit tests verifying UI state persistence to state.json."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import AppConfig, config
from dunamodmanager.core.state import StateManager


def test_app_config_ui_state_delegation(tmp_path: Path) -> None:
    """Verify AppConfig delegation methods for ui_state properly write to state.json."""
    state_dir = tmp_path / "state"
    config_dir = tmp_path / "config"
    state_mgr = StateManager(state_dir=state_dir)
    app_cfg = AppConfig(config_dir=config_dir, state_manager=state_mgr)

    # set_ui_state
    app_cfg.set_ui_state("details_pane_width", 420)
    assert app_cfg.get_ui_state("details_pane_width") == 420

    # Verify state.json was written on disk
    state_file = state_dir / "state.json"
    assert state_file.is_file()

    # Re-instantiate state manager to ensure persistence across restart
    reloaded_state = StateManager(state_dir=state_dir)
    assert reloaded_state.get_ui_state("details_pane_width") == 420

    # update_ui_state
    app_cfg.update_ui_state(
        {
            "sidebar_width": 280,
            "columns_order": ["Status", "Title", "Version"],
            "visible_columns": {"categories": False, "author": True},
        }
    )
    reloaded_state2 = StateManager(state_dir=state_dir)
    assert reloaded_state2.get_ui_state("sidebar_width") == 280
    assert reloaded_state2.get_ui_state("columns_order") == ["Status", "Title", "Version"]
    assert reloaded_state2.get_ui_state("visible_columns") == {"categories": False, "author": True}

    # save_ui_state
    app_cfg.ui_state["column_widths_v5"] = {"Title": 350, "Version": 90}
    app_cfg.save_ui_state()
    reloaded_state3 = StateManager(state_dir=state_dir)
    assert reloaded_state3.get_ui_state("column_widths_v5") == {"Title": 350, "Version": 90}


def test_save_settings_flushes_state(tmp_path: Path) -> None:
    """Verify config.save_settings() flushes ui_state to state.json as a safeguard."""
    state_dir = tmp_path / "state"
    config_dir = tmp_path / "config"
    state_mgr = StateManager(state_dir=state_dir)
    app_cfg = AppConfig(config_dir=config_dir, state_manager=state_mgr)

    app_cfg.ui_state["custom_selection"] = "active"
    app_cfg.save_settings()

    reloaded = StateManager(state_dir=state_dir)
    assert reloaded.get_ui_state("custom_selection") == "active"


@pytest.mark.gui
def test_preferences_column_persistence_to_state() -> None:
    """Verify toggling visibility and reordering in PreferencesWindow saves to state.json."""
    from dunamodmanager.gui.preferences.window import PreferencesWindow
    from tests.preferences_helpers import select_preferences_tab

    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"
    mock_manager.get_known_games.return_value = ["Test Game"]

    win = PreferencesWindow(manager=mock_manager)
    select_preferences_tab(win, "appearance")

    # Toggle column visibility
    win.col_switches["author"].set_active(False)
    # Reload from config's state manager file
    reloaded = StateManager(state_dir=config.state.state_dir)
    assert reloaded.get_ui_state("visible_columns", {}).get("author") is False

    win.col_switches["author"].set_active(True)
    reloaded = StateManager(state_dir=config.state.state_dir)
    assert reloaded.get_ui_state("visible_columns", {}).get("author") is True

    # Reorder columns
    initial_order = list(config.ui_state.get("columns_order", win._default_col_order))
    win._move_column(0, 1)
    reloaded = StateManager(state_dir=config.state.state_dir)
    reloaded_order = reloaded.get_ui_state("columns_order")
    assert isinstance(reloaded_order, list)
    assert reloaded_order[0] == initial_order[1]
    assert reloaded_order[1] == initial_order[0]


@pytest.mark.gui
def test_mod_column_view_persistence_to_state() -> None:
    """Verify column view reordering, visibility, and width updates save to state.json."""
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

    col_view = ModColumnView()

    # Reorder columns
    new_order = [
        "Title",
        "Status",
        "Author",
        "Version",
        "Categories",
        "Updated",
        "Downloaded",
    ]
    col_view.reorder_columns(new_order)
    reloaded = StateManager(state_dir=config.state.state_dir)
    assert reloaded.get_ui_state("columns_order") == new_order

    # Set column visibility
    col_view.set_column_visibility("author", False)
    reloaded = StateManager(state_dir=config.state.state_dir)
    assert reloaded.get_ui_state("visible_columns", {}).get("author") is False

    col_view.set_column_visibility("author", True)
    reloaded = StateManager(state_dir=config.state.state_dir)
    assert reloaded.get_ui_state("visible_columns", {}).get("author") is True


@pytest.mark.gui
def test_main_window_close_persists_geometry_and_panes() -> None:
    """Verify MainWindow._on_close_request flushes details pane width, sidebar, and visibility."""
    from dunamodmanager.gui.main_window import MainWindow

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win._saved_preview_width = 450
        win.main_paned.set_position(290)

        # Trigger close request
        win._on_close_request(win)

        reloaded = StateManager(state_dir=config.state.state_dir)
        assert reloaded.get_ui_state("details_pane_width") == 450
        assert reloaded.get_ui_state("sidebar_width") == 290
        assert "preview_pane_visible" in reloaded.ui_state
        assert reloaded.get_ui_state("window_width") > 0
        assert reloaded.get_ui_state("window_height") > 0
