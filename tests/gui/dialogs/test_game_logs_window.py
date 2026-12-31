# pyright: reportAttributeAccessIssue=false
"""Tests for GameLogsWindow covering log discovery, error states, and dismissal."""

from pathlib import Path
from unittest.mock import patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.plugins.base import BaseGamePlugin  # noqa: E402
from dunamodmanager.gui.game_logs_dialog import GameLogsWindow  # noqa: E402
from tests.async_helpers import find_widgets, run_in_background_sync  # noqa: E402
from tests.test_doubles import create_test_plugin  # noqa: E402


def _trigger_escape(window: Gtk.Widget) -> bool:
    """Simulate Escape key press on a widget with EventControllerKey."""
    controllers = window.observe_controllers()
    for i in range(controllers.get_n_items()):
        ctrl = controllers.get_item(i)
        if isinstance(ctrl, Gtk.EventControllerKey):
            if ctrl.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0)):
                return True
    return False


@pytest.fixture
def mock_plugin(tmp_path: Path) -> BaseGamePlugin:
    """Synthetic configured plugin for game log dialog tests."""
    deployment_root = tmp_path / "game_deployment"
    deployment_root.mkdir(parents=True, exist_ok=True)
    return create_test_plugin(deployment_root, display_name="Test Domain Game")


def test_game_logs_window_instantiation_and_discovery_success(
    mock_plugin: BaseGamePlugin, tmp_path: Path
) -> None:
    """Verify window title, populated mod and engine rows, and path action buttons."""
    mod_log_path = tmp_path / "mod_logs"
    mod_log_path.mkdir(parents=True, exist_ok=True)
    missing_mod_path = tmp_path / "missing_logs"
    engine_log_path = tmp_path / "crash_dumps"
    engine_log_path.mkdir(parents=True, exist_ok=True)
    proton_prefix_path = tmp_path / "pfx"
    proton_prefix_path.mkdir(parents=True, exist_ok=True)

    resolved_payload = {
        "mod": [
            {"raw": "mod/debug.log", "path": mod_log_path, "exists": True},
            {"raw": "mod/missing.log", "path": missing_mod_path, "exists": False},
        ],
        "engine": [
            {"raw": "engine/crash.log", "path": engine_log_path, "exists": True},
        ],
    }

    with (
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.get_resolved_game_logs",
            return_value=resolved_payload,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.find_proton_prefix",
            return_value=proton_prefix_path,
        ),
        patch("dunamodmanager.gui.game_logs_dialog.open_path") as mock_open_path,
    ):
        win = GameLogsWindow(mock_plugin)
        try:
            expected_title = (
                f"{translate('ui.game_logs.window_title')} — {mock_plugin.display_name}"
            )
            assert win.get_title() == expected_title

            groups = find_widgets(win, Adw.PreferencesGroup)
            group_titles = [g.get_title() for g in groups]

            assert translate("ui.game_logs.mod_logs_title") in group_titles
            assert translate("ui.game_logs.game_logs_title") in group_titles
            assert translate("ui.game_logs.env_paths_title") in group_titles

            # Verify action rows and buttons
            rows = find_widgets(win, Adw.ActionRow)
            row_titles = [r.get_title() for r in rows]

            assert "mod/debug.log" in row_titles
            assert "mod/missing.log" in row_titles
            assert "engine/crash.log" in row_titles
            assert translate("ui.game_logs.deployment_dir") in row_titles
            assert translate("ui.game_logs.wine_prefix") in row_titles

            buttons = find_widgets(win, Gtk.Button)

            # Test clicking the Open button for existing mod log
            open_buttons = [
                b for b in buttons if b.get_label() == translate("ui.game_logs.open_btn")
            ]
            assert len(open_buttons) >= 3  # mod log, engine log, deployment root, proton prefix

            # Trigger the first open button (for the existing mod log)
            open_buttons[0].emit("clicked")
            mock_open_path.assert_called_with(mod_log_path)

            # Missing log button should be disabled with "Not Found" label
            missing_buttons = [b for b in buttons if b.get_label() == "Not Found"]
            assert len(missing_buttons) == 1
            assert not missing_buttons[0].get_sensitive()
        finally:
            win.destroy()


def test_game_logs_window_empty_logs_display(mock_plugin: BaseGamePlugin) -> None:
    """Verify empty placeholders when no mod or engine logs are discovered."""
    mock_plugin.deployment_root = None
    resolved_empty = {"mod": [], "engine": []}

    with (
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.get_resolved_game_logs",
            return_value=resolved_empty,
        ),
        patch("dunamodmanager.gui.game_logs_dialog.find_proton_prefix", return_value=None),
    ):
        win = GameLogsWindow(mock_plugin)
        try:
            rows = find_widgets(win, Adw.ActionRow)
            row_titles = [r.get_title() for r in rows]

            assert translate("ui.game_logs.mod_logs_empty_title") in row_titles
            assert translate("ui.game_logs.game_logs_empty_title") in row_titles

            # Check that deployment root and proton prefix rows indicate not detected / configured
            subtitles = [r.get_subtitle() for r in rows]
            assert "Not configured" in subtitles
            assert "Not detected or not running Proton" in subtitles
        finally:
            win.destroy()


def test_game_logs_window_discovery_error_boundary(mock_plugin: BaseGamePlugin) -> None:
    """Verify error group display when log resolution encounters an OSError."""
    error_message = "Filesystem traversal failed"

    with (
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.get_resolved_game_logs",
            side_effect=OSError(error_message),
        ),
    ):
        win = GameLogsWindow(mock_plugin)
        try:
            groups = find_widgets(win, Adw.PreferencesGroup)
            group_titles = [g.get_title() for g in groups]
            assert translate("ui.game_logs.error_title") in group_titles

            rows = find_widgets(win, Adw.ActionRow)
            error_row = next(
                (r for r in rows if r.get_title() == translate("ui.game_logs.error_desc")),
                None,
            )
            assert error_row is not None
            assert error_row.get_subtitle() == error_message
        finally:
            win.destroy()


def test_game_logs_window_escape_key_closes(mock_plugin: BaseGamePlugin) -> None:
    """Verify window binds Escape key to dismissal."""
    resolved_empty = {"mod": [], "engine": []}

    with (
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.get_resolved_game_logs",
            return_value=resolved_empty,
        ),
        patch("dunamodmanager.gui.game_logs_dialog.find_proton_prefix", return_value=None),
    ):
        win = GameLogsWindow(mock_plugin)
        try:
            with patch.object(win, "close") as mock_close:
                handled = _trigger_escape(win)
                assert handled is True
                mock_close.assert_called_once()
        finally:
            win.destroy()


def test_game_logs_window_open_path_safety(mock_plugin: BaseGamePlugin, tmp_path: Path) -> None:
    """Verify _open_path only launches default handler if path exists."""
    existing_dir = tmp_path / "valid_dir"
    existing_dir.mkdir(parents=True, exist_ok=True)
    non_existent = tmp_path / "non_existent_dir"

    with (
        patch(
            "dunamodmanager.gui.utils.async_helpers.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_logs_dialog.get_resolved_game_logs",
            return_value={"mod": [], "engine": []},
        ),
        patch("dunamodmanager.gui.game_logs_dialog.find_proton_prefix", return_value=None),
        patch("dunamodmanager.gui.game_logs_dialog.open_path") as mock_open,
    ):
        win = GameLogsWindow(mock_plugin)
        try:
            win._open_path(non_existent)
            mock_open.assert_not_called()

            win._open_path(existing_dir)
            mock_open.assert_called_once_with(existing_dir)
        finally:
            win.destroy()
