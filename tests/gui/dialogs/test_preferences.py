from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Adw, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.preferences import PreferencesWindow
from tests.async_helpers import find_widgets
from tests.preferences_helpers import select_preferences_tab


def test_application_update_switch_changes_setting_and_reenables_checks():
    config.auto_check_app_updates = True
    config.enable_background_persistence()
    parent = Gtk.Window()
    parent.update_checker = MagicMock()
    win = PreferencesWindow(manager=MagicMock(), transient_for=parent)
    try:
        assert win.auto_check_app_updates_switch.get_active()
        win.auto_check_app_updates_switch.set_active(False)
        assert config.auto_check_app_updates is False
        parent.update_checker.check_for_dmm_updates_async.assert_not_called()
        win.auto_check_app_updates_switch.set_active(True)
        assert config.auto_check_app_updates is True
        parent.update_checker.check_for_dmm_updates_async.assert_called_once_with(manual=False)
    finally:
        win.destroy()
        parent.destroy()
        config.flush_background_persistence()


def test_preferences_window_initialization() -> None:
    """Check preference controls and their effects on application settings."""
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"
    mock_manager.get_known_games.return_value = ["Test Game"]

    win = PreferencesWindow(manager=mock_manager)

    # Check window dimensions
    w, h = win.get_default_size()
    assert w == 700
    assert h == 620

    # Check API key row (loaded asynchronously off main thread)
    from tests.async_helpers import wait_until

    wait_until(lambda: win.api_row.get_text() == "dummy_key")
    assert win.api_row.get_text() == "dummy_key"

    select_preferences_tab(win, "behavior")

    # Test toggling switch updates config
    win.smart_update_switch.set_active(True)
    assert config.smart_update_enabled is True

    win.smart_update_switch.set_active(False)
    assert config.smart_update_enabled is False

    # Test changing spin button
    win.smart_spin.set_value(5)
    assert config.smart_update_value == 5

    # Test changing unit
    win.smart_unit_drop.set_selected(1)  # "weeks"
    assert config.smart_update_unit == "weeks"

    # Test auto filter updates switch
    assert hasattr(win, "auto_filter_updates_switch")
    win.auto_filter_updates_switch.set_active(True)
    assert config.auto_filter_updates_on_check is True
    win.auto_filter_updates_switch.set_active(False)
    assert config.auto_filter_updates_on_check is False

    # Check legacy smart_all_games_switch is removed
    assert not hasattr(win, "smart_all_games_switch")

    # Test scheduled update interval subtitle display
    assert hasattr(win, "smart_scheduled_switch")
    assert hasattr(win, "smart_interval_row")
    win.smart_scheduled_switch.set_active(False)
    assert "disabled" in (win.smart_interval_row.get_subtitle() or "").lower()

    win.smart_scheduled_switch.set_active(True)
    assert "next check:" in (win.smart_interval_row.get_subtitle() or "").lower()

    win.smart_interval_spin.set_value(48)
    assert config.smart_update_schedule_interval_hours == 48
    assert "next check:" in (win.smart_interval_row.get_subtitle() or "").lower()

    # Check Activity Feed history limit control
    assert hasattr(win, "activity_history_limit_row")
    assert hasattr(win, "activity_history_limit_spin")
    win.activity_history_limit_spin.set_value(300)
    assert config.activity_feed_history_limit == 300
    assert hasattr(win, "steam_libs_group")

    # Check Games tab has moved out of Preferences into Managed Games
    assert not hasattr(win, "games_page")
    assert hasattr(win, "general_page")
    assert hasattr(win, "behavior_page")
    assert hasattr(win, "logging_page")
    assert hasattr(win, "reset_page")

    # Check API Limits row and button
    assert hasattr(win, "check_limits_row")
    assert hasattr(win, "check_limits_btn")

    # Check Dependency Management rows and buttons
    assert hasattr(win, "fetch_missing_btn")
    assert hasattr(win, "fetch_all_btn")

    # Check Column switches
    select_preferences_tab(win, "appearance")
    assert hasattr(win, "col_switches")
    assert "active_version" in win.col_switches
    assert "author" in win.col_switches
    win.col_switches["active_version"].set_active(False)
    assert config.ui_state.get("visible_columns", {}).get("active_version") is False
    win.col_switches["active_version"].set_active(True)
    assert config.ui_state.get("visible_columns", {}).get("active_version") is True


def test_preferences_on_check_api_limits() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"
    mock_manager.check_api_limits.return_value = {
        "user_id": 1,
        "name": "Tester",
        "is_premium": False,
        "daily_remaining": 2000,
        "daily_limit": 2500,
        "hourly_remaining": 90,
        "hourly_limit": 100,
    }

    with patch(
        "dunamodmanager.gui.preferences.general_page.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        win = PreferencesWindow(manager=mock_manager)
        win.on_check_api_limits(win.check_limits_btn)
        assert "Daily: 2000 / 2500" in win.check_limits_row.get_subtitle()
        assert "Hourly: 90 / 100" in win.check_limits_row.get_subtitle()


def test_preferences_column_reordering() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"

    win = PreferencesWindow(manager=mock_manager)
    select_preferences_tab(win, "appearance")
    initial_order = list(config.ui_state.get("columns_order", win._default_col_order))
    assert len(initial_order) >= 2

    # Move first column down
    win._move_column(0, 1)
    new_order = config.ui_state.get("columns_order")
    assert isinstance(new_order, list)
    assert new_order[0] == initial_order[1]
    assert new_order[1] == initial_order[0]

    # Move back up
    win._move_column(1, -1)
    restored_order = config.ui_state.get("columns_order")
    assert isinstance(restored_order, list)
    assert restored_order[0] == initial_order[0]
    assert restored_order[1] == initial_order[1]


def test_preferences_keyword_rules_no_duplication() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"

    win = PreferencesWindow(manager=mock_manager)
    try:
        select_preferences_tab(win, "behavior")
        expander = win.keywords_expander
        assert not find_widgets(expander, Adw.EntryRow)
        expander.set_expanded(True)
        existing_keywords = list(config.optional_dependency_keywords)
        assert existing_keywords

        (entry,) = find_widgets(expander, Adw.EntryRow)
        add_tooltip = translate("ui.preferences.behavior.dependencies.add_keyword_tooltip")
        (add_button,) = (
            button
            for button in find_widgets(entry, Gtk.Button)
            if button.get_tooltip_text() == add_tooltip
        )
        entry.set_text(" Extra Rule ")
        add_button.emit("clicked")

        assert config.optional_dependency_keywords == [*existing_keywords, "extra rule"]
        assert len(find_widgets(expander, Adw.EntryRow)) == 1
        titles = [row.get_title() for row in find_widgets(expander, Adw.ActionRow)]
        for title in [
            *existing_keywords,
            "extra rule",
            translate("ui.preferences.behavior.dependencies.restore_defaults_title"),
        ]:
            assert titles.count(title) == 1
    finally:
        win.destroy()


def test_preferences_reset_tab_initialization() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"

    win = PreferencesWindow(manager=mock_manager)
    select_preferences_tab(win, "reset")
    assert hasattr(win, "reset_mods_row")
    assert hasattr(win, "reset_mods_btn")
    assert hasattr(win, "reset_dep_row")
    assert hasattr(win, "reset_dep_btn")
    assert hasattr(win, "reset_history_row")
    assert hasattr(win, "reset_history_btn")


def test_preferences_reset_actions() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"

    with patch(
        "dunamodmanager.gui.preferences.reset_page.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        win = PreferencesWindow(manager=mock_manager)
        select_preferences_tab(win, "reset")

        # Mock two-step confirmation to immediately confirm
        with patch.object(
            win,
            "_confirm_two_step_action",
            side_effect=lambda **kwargs: kwargs["on_confirmed"](),
        ):
            win.reset_mods_btn.emit("clicked")
            mock_manager.reset_mods_db.assert_called_once()
            assert mock_manager.reset_mods_db.called

            win.reset_dep_btn.emit("clicked")
            mock_manager.reset_dependency_db.assert_called_once()
            assert mock_manager.reset_dependency_db.called

            win.reset_history_btn.emit("clicked")
            mock_manager.reset_download_history.assert_called_once()
            assert mock_manager.reset_download_history.called


@pytest.mark.parametrize(
    ("responses", "expected_resets"),
    [(("cancel",), 0), (("proceed", "cancel"), 0), (("proceed", "confirmed"), 1)],
)
def test_preferences_mod_cache_confirmations(responses, expected_resets, monkeypatch) -> None:
    from gi.repository import Adw

    from dunamodmanager.core.manager import ModManager
    from tests.async_helpers import find_widgets, wait_until

    manager = ModManager()
    manager.db.save_categories("test_game", [{"category_id": 1, "name": "Sample"}])
    reset = MagicMock(wraps=manager.reset_mods_db)
    monkeypatch.setattr(manager, "reset_mods_db", reset)
    win = PreferencesWindow(manager=manager)
    dialogs = []
    create_dialog = Adw.AlertDialog.new

    def capture_dialog(heading, body):
        dialog = create_dialog(heading, body)
        dialogs.append(dialog)
        return dialog

    monkeypatch.setattr(Adw.AlertDialog, "new", capture_dialog)
    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.reset_page.run_in_background",
        lambda task, success, error: success(task()),
    )
    try:
        Gtk.Widget.set_visible(win, True)
        wait_until(win.get_mapped)
        select_preferences_tab(win, "reset")
        win.reset_mods_btn.emit("clicked")
        for index, response in enumerate(responses):
            assert len(dialogs) == index + 1
            assert reset.call_count == 0
            dialog = dialogs[index]
            received = []
            dialog.connect("response", lambda _dialog, value: received.append(value))
            wait_until(dialog.get_mapped)
            expected_label = dialog.get_response_label(response)
            button = next(
                btn for btn in find_widgets(dialog, Gtk.Button) if btn.get_label() == expected_label
            )
            button.emit("clicked")
            wait_until(lambda: received == [response])
        assert len(dialogs) == len(responses)
        assert reset.call_count == expected_resets
        assert manager.db.get_category_name("test_game", 1) == (
            None if expected_resets else "Sample"
        )
    finally:
        win.destroy()
        manager.db.close()


def test_preferences_logging_retention_options() -> None:
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "dummy_key"

    win = PreferencesWindow(manager=mock_manager)
    select_preferences_tab(win, "logging")

    assert hasattr(win, "log_retention_row")
    assert not hasattr(win, "del_log_row")

    model = win.log_retention_row.get_model()
    assert model.get_n_items() == 4
    assert "1 session log" in model.get_string(0)
    assert "5 session logs" in model.get_string(1)
    assert "10 session logs" in model.get_string(2)
    assert "Keep all logs" in model.get_string(3)

    win.log_retention_row.set_selected(0)
    assert config.log_retention == 1

    win.log_retention_row.set_selected(1)
    assert config.log_retention == 5


@pytest.fixture
def complete_staging_job(monkeypatch):
    from dunamodmanager.core.utils import fs
    from dunamodmanager.gui.utils import secondary_staging

    jobs = []

    def capture(task, on_success, on_error):
        jobs.append((task, on_success, on_error))

    monkeypatch.setattr(secondary_staging, "run_in_background", capture)
    monkeypatch.setattr(fs, "is_same_device", lambda _a, _b: False)

    with ThreadPoolExecutor(max_workers=1) as worker:

        def complete_next():
            task, on_success, _on_error = jobs.pop(0)
            on_success(worker.submit(task).result(timeout=5))

        yield complete_next
    assert not jobs


def test_check_and_prompt_secondary_staging_default_response(
    tmp_path: Path, complete_staging_job
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    captured_cb = None
    mock_dialog = MagicMock()

    def _mock_choose(_parent: Any, _cancel: Any, callback: Any) -> None:
        nonlocal captured_cb
        captured_cb = callback

    mock_dialog.choose.side_effect = _mock_choose
    mock_dialog.choose_finish.return_value = "default"

    staging_target = tmp_path / "mock_staging_root"
    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new", return_value=mock_dialog),
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch(
            "dunamodmanager.core.utils.fs.get_default_secondary_staging_dir",
            return_value=staging_target,
        ),
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()

        assert captured_cb is not None
        mock_async_res = MagicMock()
        captured_cb(mock_dialog, mock_async_res)
        complete_staging_job()

        mock_dialog.choose_finish.assert_called_once_with(mock_async_res)
        assert plugin.staging_root == staging_target
        assert staging_target.exists()
        mock_save.assert_called_once_with(plugin)
        assert on_complete_called is True


def test_check_and_prompt_secondary_staging_skip_response(
    tmp_path: Path, complete_staging_job
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    captured_cb = None
    mock_dialog = MagicMock()

    def _mock_choose(_parent: Any, _cancel: Any, callback: Any) -> None:
        nonlocal captured_cb
        captured_cb = callback

    mock_dialog.choose.side_effect = _mock_choose
    mock_dialog.choose_finish.return_value = "skip"

    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new", return_value=mock_dialog),
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()

        assert captured_cb is not None
        mock_async_res = MagicMock()
        captured_cb(mock_dialog, mock_async_res)
        complete_staging_job()

        assert plugin.staging_root is None
        assert plugin.dismissed_secondary_staging is True
        mock_save.assert_called_once_with(plugin)
        assert on_complete_called is True


def test_check_and_prompt_secondary_staging_target_already_exists(
    tmp_path: Path, complete_staging_job
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    captured_cb = None
    mock_dialog = MagicMock()

    def _mock_choose(_parent: Any, _cancel: Any, callback: Any) -> None:
        nonlocal captured_cb
        captured_cb = callback

    mock_dialog.choose.side_effect = _mock_choose
    mock_dialog.choose_finish.return_value = "adopt"

    staging_target = tmp_path / "existing_staging_root"
    staging_target.mkdir()
    (staging_target / "some_mod").mkdir()

    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new", return_value=mock_dialog),
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch(
            "dunamodmanager.core.utils.fs.get_default_secondary_staging_dir",
            return_value=staging_target,
        ),
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()

        assert captured_cb is not None
        mock_async_res = MagicMock()
        captured_cb(mock_dialog, mock_async_res)
        complete_staging_job()

        mock_dialog.choose_finish.assert_called_once_with(mock_async_res)
        assert plugin.staging_root == staging_target
        assert (staging_target / "some_mod").exists()
        mock_save.assert_called_once_with(plugin)
        assert on_complete_called is True


def test_check_and_prompt_secondary_staging_empty_auto_attaches(
    tmp_path: Path, complete_staging_job
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    staging_target = tmp_path / "empty_staging_root"
    staging_target.mkdir()

    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new") as mock_dialog_new,
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch(
            "dunamodmanager.core.utils.fs.get_default_secondary_staging_dir",
            return_value=staging_target,
        ),
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()
        complete_staging_job()

        # Should auto-attach without prompting
        mock_dialog_new.assert_not_called()
        assert plugin.staging_root == staging_target
        mock_save.assert_called_once_with(plugin)
        assert on_complete_called is True


def test_check_and_prompt_secondary_staging_existing_clean_slate(
    tmp_path: Path, complete_staging_job
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    captured_cb = None
    mock_dialog = MagicMock()

    def _mock_choose(_parent: Any, _cancel: Any, callback: Any) -> None:
        nonlocal captured_cb
        captured_cb = callback

    mock_dialog.choose.side_effect = _mock_choose
    mock_dialog.choose_finish.return_value = "clean"

    staging_target = tmp_path / "existing_staging_root"
    staging_target.mkdir()
    test_file = staging_target / "old_mod.txt"
    test_file.write_text("old content")

    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new", return_value=mock_dialog),
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch(
            "dunamodmanager.core.utils.fs.get_default_secondary_staging_dir",
            return_value=staging_target,
        ),
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()

        assert captured_cb is not None
        mock_async_res = MagicMock()
        captured_cb(mock_dialog, mock_async_res)
        complete_staging_job()

        mock_dialog.choose_finish.assert_called_once_with(mock_async_res)
        assert plugin.staging_root == staging_target
        # Original file was cleaned (trashed)
        assert not test_file.exists()
        mock_save.assert_called_once_with(plugin)
        assert on_complete_called is True


def test_check_and_prompt_secondary_staging_dismissed_skips(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
        dismissed_secondary_staging=True,
    )

    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    with (
        patch("gi.repository.Adw.AlertDialog.new") as mock_dialog_new,
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )

        mock_dialog_new.assert_not_called()
        assert plugin.staging_root is None
        assert on_complete_called is True


def test_secondary_staging_escape_cancels_without_persisting_dismissal(
    tmp_path: Path, complete_staging_job
) -> None:
    """Dismissing secondary staging with Escape/close must not persist dismissal."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils.secondary_staging import check_and_prompt_secondary_staging

    game_dir = tmp_path / "game_deployment"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )

    captured_cb = None
    captured_heading_body: list[tuple[str, str]] = []
    added_responses: list[tuple[str, str]] = []
    mock_dialog = MagicMock()

    def _mock_choose(_parent: Any, _cancel: Any, callback: Any) -> None:
        nonlocal captured_cb
        captured_cb = callback

    mock_dialog.choose.side_effect = _mock_choose
    mock_dialog.choose_finish.return_value = "close"
    mock_dialog.add_response.side_effect = lambda rid, label: added_responses.append((rid, label))

    staging_target = tmp_path / "deep" / "sd_card" / "staging_root"
    on_complete_called = False

    def _on_complete() -> None:
        nonlocal on_complete_called
        on_complete_called = True

    def _capture_new(heading: str, body: str) -> Any:
        captured_heading_body.append((heading, body))
        return mock_dialog

    with (
        patch("gi.repository.Adw.AlertDialog.new", side_effect=_capture_new),
        patch("dunamodmanager.gui.utils.secondary_staging.config") as mock_cfg,
        patch(
            "dunamodmanager.core.utils.fs.get_default_secondary_staging_dir",
            return_value=staging_target,
        ),
        patch("dunamodmanager.core.plugins.registry.plugin_registry.save_plugin") as mock_save,
    ):
        mock_cfg.staging_root = Path("/different_device/staging")
        check_and_prompt_secondary_staging(
            parent_window=MagicMock(),
            plugin=plugin,
            game_path=game_dir,
            on_complete=_on_complete,
        )
        complete_staging_job()

        # Full staging path must live in the body, not inside any button label
        assert len(captured_heading_body) == 1
        assert str(staging_target) in captured_heading_body[0][1]
        assert added_responses
        for _rid, label in added_responses:
            assert str(staging_target) not in label

        mock_dialog.set_close_response.assert_called_once_with("close")

        assert captured_cb is not None
        captured_cb(mock_dialog, MagicMock())
        assert plugin.dismissed_secondary_staging is False
        assert plugin.staging_root is None
        mock_save.assert_not_called()
        assert on_complete_called is True


def test_secondary_staging_surfaces_background_save_errors(tmp_path: Path, monkeypatch) -> None:
    """Background save/trash errors must surface via plain error toasts."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin, DeploymentRule
    from dunamodmanager.gui.utils import secondary_staging

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="*", strategy="hardlink")],
    )
    suggestion = secondary_staging.SecondaryStagingSuggestion(
        mount=tmp_path,
        path=tmp_path / "staging",
        directory_state="empty",
    )

    toasts: list[str] = []
    parent_win = MagicMock()
    parent_win._closed = False
    parent_win._subscriptions_cleaned = False
    parent_win._unsub_plugins = lambda: None
    parent_win.show_toast.side_effect = lambda msg: toasts.append(msg)

    def _run_sync(task: Any, on_success: Any, on_error: Any) -> None:
        try:
            res = task()
        except Exception as err:
            if on_error:
                on_error(err)
            return
        if on_success:
            on_success(res)

    monkeypatch.setattr(secondary_staging, "run_in_background", _run_sync)
    with patch(
        "dunamodmanager.core.plugins.registry.plugin_registry.save_plugin",
        side_effect=OSError("disk full"),
    ):
        secondary_staging.present_secondary_staging(parent_win, plugin, suggestion)

    assert len(toasts) == 1
    assert "disk full" in toasts[0]


def test_nexus_disconnect_requires_confirmation_and_runs_off_main_thread(monkeypatch) -> None:
    """Disconnecting Nexus credentials must confirm first and clear keyring off the main thread."""
    import threading

    from gi.repository import Adw

    from tests.async_helpers import wait_until

    worker_threads: list[int] = []
    main_tid = threading.get_ident()
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = "secret_key"
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None
    mock_manager.validate_user.return_value = {
        "name": "Alice & Bob's <Mod>",
        "user_id": "42",
        "is_premium": True,
    }
    mock_manager.delete_api_key.side_effect = lambda: worker_threads.append(threading.get_ident())
    mock_manager.clear_oauth_tokens.side_effect = lambda: worker_threads.append(
        threading.get_ident()
    )

    win = PreferencesWindow(manager=mock_manager)
    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    try:
        wait_until(lambda: win.api_row.get_text() == "secret_key")
        wait_until(lambda: "Alice" in (win.account_row.get_title() or ""))
        # Verify translate_markup did not double-escape ampersand/apostrophe
        from tests.async_helpers import widget_markup_label

        account_title = widget_markup_label(win.account_row, "title")
        assert "&amp;amp;" not in account_title
        assert "&amp;apos;" not in account_title

        win.disconnect_account_btn.emit("clicked")
        assert len(dialogs) == 1
        assert dialogs[0].get_default_response() == "cancel"
        assert dialogs[0].get_close_response() == "cancel"
        assert worker_threads == []

        dialogs[0].emit("response", "cancel")
        assert worker_threads == []

        win.disconnect_account_btn.emit("clicked")
        dialogs[1].emit("response", "disconnect")
        wait_until(lambda: len(worker_threads) == 2)
        assert all(tid != main_tid for tid in worker_threads)
    finally:
        win.close()
        win.destroy()


@pytest.mark.parametrize("pending_edit", [False, True], ids=["loading-key", "debounced-edit"])
def test_nexus_disconnect_leaves_credentials_deleted(monkeypatch, pending_edit) -> None:
    from gi.repository import Adw, GLib

    from dunamodmanager.gui.preferences import general_page

    manager = MagicMock()
    manager.get_api_key.return_value = "saved_key"
    manager.get_github_token.return_value = None
    manager.delete_api_key.side_effect = lambda: setattr(manager.get_api_key, "return_value", None)
    jobs = []
    monkeypatch.setattr(
        general_page, "run_in_background", lambda *callbacks: jobs.append(callbacks)
    )
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _win: dialogs.append(dialog))

    win = PreferencesWindow(manager=manager)
    try:
        load, on_loaded, _ = next(
            callbacks for callbacks in jobs if callbacks[0].__name__ == "_load_saved_credentials"
        )
        saved_credentials = load()
        jobs.clear()

        if pending_edit:
            on_loaded(saved_credentials)
            win.api_row.set_text("edited_key")
            timer_id = win._api_key_debounce_id
            context = GLib.MainContext.default()
            assert context.find_source_by_id(timer_id) is not None

        win.disconnect_account_btn.emit("clicked")
        dialogs.pop().emit("response", "disconnect")
        disconnect, on_disconnected, _ = jobs.pop()

        if pending_edit:
            assert context.find_source_by_id(timer_id) is None
            win._on_preferences_close(win)
            assert jobs == []
            disconnect()
        else:
            on_disconnected(disconnect())
            on_loaded(saved_credentials)
            assert win.api_row.get_text() == ""

        manager.delete_api_key.assert_called_once_with()
        assert manager.get_api_key() is None
        manager.save_api_key.assert_not_called()
    finally:
        win.close()
        win.destroy()


def test_preferences_close_flushes_debounce_and_guards_steam_scan(monkeypatch) -> None:
    """Closing PreferencesWindow flushes debounced saves and ignores stale Steam scans."""
    from dunamodmanager.gui.preferences import general_page
    from tests.async_helpers import wait_until

    saved_keys: list[str] = []
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = None
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None
    mock_manager.save_api_key.side_effect = lambda k: saved_keys.append(k)

    pending_steam_callbacks: list[Any] = []
    real_run_in_bg = general_page.run_in_background

    def _intercept_bg(task: Any, on_success: Any, on_error: Any = None) -> None:
        if task.__name__ == "_task" and on_success is not None and on_success.__name__ == "_apply":
            pending_steam_callbacks.append(lambda: on_success([Path("/fake/steam/lib")]))
            return
        real_run_in_bg(task, on_success, on_error)

    monkeypatch.setattr(general_page, "run_in_background", _intercept_bg)
    win = PreferencesWindow(manager=mock_manager)
    try:
        win.api_row.set_text("new_api_key_value")
        assert getattr(win, "_api_key_debounce_id", None) is not None

        # Close before 350ms debounce fires: timer must be cancelled and save flushed
        win._on_preferences_close(win)
        assert getattr(win, "_api_key_debounce_id", None) is None
        wait_until(lambda: saved_keys == ["new_api_key_value"])

        # Late Steam library scan callback after close must not add rows
        assert len(pending_steam_callbacks) >= 1
        rows_before = len(win._steam_lib_rows)
        pending_steam_callbacks[0]()
        assert len(win._steam_lib_rows) == rows_before
    finally:
        win.destroy()


def test_preferences_column_move_buttons_reorder_columns() -> None:
    """Move Up and Move Down in Appearance reorder the mod-list columns."""
    from gi.repository import Gtk

    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = None
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None

    win = PreferencesWindow(manager=mock_manager)
    try:
        select_preferences_tab(win, "appearance")
        initial_order = list(config.ui_state.get("columns_order", win._default_col_order))

        def _find_buttons(root: Gtk.Widget) -> list[Gtk.Button]:
            found: list[Gtk.Button] = []
            child = root.get_first_child()
            while child:
                if isinstance(child, Gtk.Button):
                    found.append(child)
                found.extend(_find_buttons(child))
                child = child.get_next_sibling()
            return found

        first_row_btns = [
            b for b in _find_buttons(win._col_rows[0]) if not isinstance(b, Gtk.CheckButton)
        ]
        assert len(first_row_btns) == 2
        up_btn, down_btn = first_row_btns
        assert up_btn.get_sensitive() is False
        assert down_btn.get_sensitive() is True

        down_btn.emit("clicked")
        reordered = config.ui_state.get("columns_order")
        assert isinstance(reordered, list)
        assert reordered[0] == initial_order[1]
        assert reordered[1] == initial_order[0]
    finally:
        win.close()
        win.destroy()


def test_behavior_keyword_reset_requires_confirmation(monkeypatch) -> None:
    """Resetting custom keyword rules must require confirmation before mutating config."""
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = None
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None

    original_keywords = list(config.optional_dependency_keywords)
    config.optional_dependency_keywords = ["custom_only_rule"]

    win = PreferencesWindow(manager=mock_manager)
    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    try:
        select_preferences_tab(win, "behavior")
        expander = win.keywords_expander
        expander.set_expanded(True)
        reset_label = translate("ui.preferences.behavior.dependencies.reset_defaults_button")
        (reset_btn,) = (
            button
            for button in find_widgets(expander, Gtk.Button)
            if button.get_label() == reset_label
        )

        reset_btn.emit("clicked")
        assert len(dialogs) == 1
        assert dialogs[0].get_default_response() == "cancel"
        assert dialogs[0].get_close_response() == "cancel"

        dialogs[0].emit("response", "cancel")
        assert config.optional_dependency_keywords == ["custom_only_rule"]

        reset_btn.emit("clicked")
        dialogs[1].emit("response", "reset")
        assert "optional" in config.optional_dependency_keywords
        assert "custom_only_rule" not in config.optional_dependency_keywords
    finally:
        config.optional_dependency_keywords = original_keywords
        win.close()
        win.destroy()


def test_preferences_markup_and_plain_text_safety(tmp_path: Path, monkeypatch) -> None:
    """Preferences plain rows must not blank on '&' or leak '&amp;' entities."""
    from gi.repository import Gio

    from dunamodmanager.gui.preferences import general_page
    from tests.async_helpers import run_in_background_sync

    monkeypatch.setattr(general_page, "run_in_background", run_in_background_sync)

    # Verify plain-text directory subtitle update does not leak '&amp;'
    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = None
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None
    win = PreferencesWindow(manager=mock_manager)
    try:
        dl_amp_dir = tmp_path / "Downloads & Mods"
        st_amp_dir = tmp_path / "Staging & Mods"
        dl_amp_dir.mkdir()
        st_amp_dir.mkdir()
        dl_dlg = MagicMock()
        dl_dlg.select_folder_finish.return_value = Gio.File.new_for_path(str(dl_amp_dir))
        st_dlg = MagicMock()
        st_dlg.select_folder_finish.return_value = Gio.File.new_for_path(str(st_amp_dir))
        with patch.object(config, "save_settings"):
            general_page.on_dl_dir_selected(win, dl_dlg, MagicMock())
            general_page.on_st_dir_selected(win, st_dlg, MagicMock())
        assert win.dl_row.get_subtitle() == str(dl_amp_dir)
        assert "&amp;" not in win.dl_row.get_subtitle()
        assert win.st_row.get_subtitle() == str(st_amp_dir)
        assert "&amp;" not in win.st_row.get_subtitle()
    finally:
        win.close()
        win.destroy()


@pytest.mark.parametrize("target", ["downloads", "staging"])
def test_library_root_selection_validates_in_background_before_applying(
    tmp_path: Path, monkeypatch, target: str
) -> None:
    """Global library root changes must validate off-thread and apply only on callback success."""
    from gi.repository import Gio

    from dunamodmanager.core.events import LibraryRootsChanged, event_bus
    from dunamodmanager.gui.preferences import general_page

    queued: list[tuple[Any, Any, Any]] = []
    monkeypatch.setattr(
        general_page,
        "run_in_background",
        lambda task, on_success=None, on_error=None: queued.append((task, on_success, on_error)),
    )

    orig_dl = config.downloaded_mods_root
    orig_st = config.staging_root
    new_root = tmp_path / f"next_{target}"
    new_root.mkdir()
    published: list[LibraryRootsChanged] = []
    unsub = event_bus.subscribe(LibraryRootsChanged, published.append)

    mock_manager = MagicMock()
    mock_manager.get_api_key.return_value = None
    mock_manager.get_oauth_tokens.return_value = None
    mock_manager.get_github_token.return_value = None
    mock_manager.db = MagicMock()
    mock_manager.db.get_local_file_candidates.return_value = []
    win = PreferencesWindow(manager=mock_manager)
    toasts: list[str] = []
    monkeypatch.setattr(win, "add_toast", lambda t: toasts.append(t.get_title()))
    dlg = MagicMock()
    dlg.select_folder_finish.return_value = Gio.File.new_for_path(str(new_root))
    handler = (
        general_page.on_dl_dir_selected
        if target == "downloads"
        else general_page.on_st_dir_selected
    )
    row = win.dl_row if target == "downloads" else win.st_row
    attr = "downloaded_mods_root" if target == "downloads" else "staging_root"
    orig_root = orig_dl if target == "downloads" else orig_st
    queued.clear()

    try:
        with patch.object(config, "save_settings", return_value=True):
            # 1. Rejection leaves config untouched and does not publish event.
            monkeypatch.setattr(
                general_page,
                "_check_library_root_change",
                lambda **_kw: "blocked",
            )
            handler(win, dlg, MagicMock())
            assert len(queued) == 1
            assert getattr(config, attr) == orig_root
            assert published == []
            task, on_success, _on_error = queued.pop()
            on_success(task())
            assert getattr(config, attr) == orig_root
            assert published == []
            assert toasts == ["blocked"]

            # 2. Validation error fails closed without mutating config or publishing.
            handler(win, dlg, MagicMock())
            _task, _on_success, on_error = queued.pop()
            on_error(RuntimeError("boom"))
            assert getattr(config, attr) == orig_root
            assert published == []
            assert len(toasts) == 2

            # 3. Allowed result applies root, updates subtitle, and publishes event on callback.
            monkeypatch.setattr(
                general_page,
                "_check_library_root_change",
                lambda **_kw: None,
            )
            handler(win, dlg, MagicMock())
            assert len(queued) == 1
            assert getattr(config, attr) == orig_root
            assert published == []
            task, on_success, _on_error = queued.pop()
            on_success(task())
            assert getattr(config, attr) == new_root
            assert row.get_subtitle() == str(new_root)
            assert len(published) == 1

            # 4. Callback after window close is ignored.
            win._closed = True
            handler(win, dlg, MagicMock())
            task, on_success, _on_error = queued.pop()
            on_success(task())
            assert len(published) == 1
    finally:
        unsub()
        config.downloaded_mods_root = orig_dl
        config.staging_root = orig_st
        win._closed = False
        win.close()
        win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_preferences_destroy_closes_owned_manager(monkeypatch):
    manager = MagicMock()
    monkeypatch.setattr("dunamodmanager.core.manager.ModManager", lambda: manager)
    win = PreferencesWindow()
    win.destroy()
    assert win._closed
    assert PreferencesWindow._instance is None
    manager.close.assert_called_once()


@pytest.fixture
def preference_actions(monkeypatch):
    from gi.repository import Adw

    from dunamodmanager.gui.preferences import general_page
    from tests.async_helpers import run_in_background_sync

    monkeypatch.setattr(general_page, "run_in_background", run_in_background_sync)
    manager = MagicMock()
    manager.get_api_key.return_value = None
    manager.get_oauth_tokens.return_value = None
    manager.get_github_token.return_value = None
    parent = Adw.Window()
    parent.load_mods_from_db = MagicMock()
    parent.downloads_pane = MagicMock()
    win = PreferencesWindow(manager=manager, transient_for=parent)
    toasts = MagicMock()
    monkeypatch.setattr(win, "add_toast", toasts)
    monkeypatch.setattr(win, "_notify_graph_and_main_windows", MagicMock())
    try:
        yield win, manager, toasts
    finally:
        if not win._closed:
            win.destroy()
        parent.destroy()


@pytest.mark.parametrize(
    ("scope", "result", "message"),
    [
        ("missing", (0, 0, []), "already_synced"),
        ("missing", (2, 1, ["Unavailable mod"]), "fetched_partial"),
        ("missing", (3, 0, []), "fetched_partial"),
        ("all", (2, 1, ["Unavailable mod"]), "sync_complete"),
        ("all", (3, 0, []), "sync_complete"),
        ("missing", OSError("offline <source> & retry"), "fetch_failed"),
        ("all", OSError("offline <source> & retry"), "fetch_failed"),
    ],
)
@pytest.mark.parametrize("close_during_fetch", [False, True])
def test_preferences_fetch_requirements(
    preference_actions, monkeypatch, scope, result, message, close_during_fetch
):
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.preferences import behavior_page
    from tests.async_helpers import run_in_background_sync

    win, manager, toasts = preference_actions
    select_preferences_tab(win, "behavior")
    btn = getattr(win, f"fetch_{scope}_btn")
    fetch = getattr(manager, f"fetch_{scope}_requirements")
    if isinstance(result, Exception):
        fetch.side_effect = result
        details = {"error": str(result)}
    else:
        fetch.return_value = result
        details = {"success": result[0], "failed": result[1]}
    pending = MagicMock()
    monkeypatch.setattr(behavior_page, "run_in_background", pending)

    btn.emit("clicked")
    assert not btn.get_sensitive()
    toasts.assert_called_once()
    assert toasts.call_args.args[0].get_title() == translate(
        f"ui.preferences.behavior.dependencies.fetching_{scope}"
    )
    fetch.assert_not_called()
    pending.assert_called_once()
    if close_during_fetch:
        win.destroy()
    run_in_background_sync(*pending.call_args.args)
    fetch.assert_called_once_with(config.get_active_game_id())

    if close_during_fetch:
        assert not btn.get_sensitive()
        toasts.assert_called_once()
    else:
        assert btn.get_sensitive()
        assert toasts.call_count == 2
        toast = toasts.call_args.args[0]
        assert toast.get_title() == translate(
            f"ui.preferences.behavior.dependencies.{message}", **details
        )
        if isinstance(result, Exception):
            assert not toast.get_use_markup()


@pytest.mark.parametrize(
    ("operation", "button_name", "toast_name"),
    [
        ("reset_mods_db", "reset_mods_btn", "mods"),
        ("reset_dependency_db", "reset_dep_btn", "dep"),
        ("reset_download_history", "reset_history_btn", "history"),
    ],
)
@pytest.mark.parametrize(
    "outcome", ["cancel_first", "cancel_second", "success", "error", "closed", "closed_error"]
)
def test_preferences_reset_confirmation_and_completion(
    preference_actions, monkeypatch, operation, button_name, toast_name, outcome
):
    from sqlite3 import OperationalError

    from gi.repository import Adw

    from dunamodmanager.core.events import DependenciesUpdated
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.preferences import reset_page
    from tests.async_helpers import run_in_background_sync

    win, manager, toasts = preference_actions
    select_preferences_tab(win, "reset")
    parent = win.get_transient_for()
    events = MagicMock()
    monkeypatch.setattr(reset_page, "event_bus", events)
    refresh = {
        "mods": parent.load_mods_from_db,
        "dep": win._notify_graph_and_main_windows,
        "history": parent.downloads_pane.reload_history,
    }[toast_name]
    button = getattr(win, button_name)
    reset = getattr(manager, operation)
    error = (
        OSError("cannot write <history> & retry")
        if toast_name == "history"
        else OperationalError("database <locked> & unavailable")
    )
    if outcome in {"error", "closed_error"}:
        reset.side_effect = error
    pending = MagicMock()
    monkeypatch.setattr(reset_page, "run_in_background", pending)
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog))

    button.emit("clicked")
    (first,) = dialogs
    assert first.get_default_response() == first.get_close_response() == "cancel"
    first.emit("response", "cancel" if outcome == "cancel_first" else "proceed")
    pending.assert_not_called()
    reset.assert_not_called()
    assert button.get_sensitive()
    if outcome == "cancel_first":
        assert dialogs == [first]
        toasts.assert_not_called()
        return

    _, second = dialogs
    assert second is not first
    assert second.get_default_response() == second.get_close_response() == "cancel"
    second.emit("response", "cancel" if outcome == "cancel_second" else "confirmed")
    if outcome == "cancel_second":
        pending.assert_not_called()
        reset.assert_not_called()
        toasts.assert_not_called()
        assert button.get_sensitive()
        return

    pending.assert_called_once()
    assert not button.get_sensitive()
    toasts.assert_called_once()
    if outcome in {"closed", "closed_error"}:
        win.destroy()
    run_in_background_sync(*pending.call_args.args)
    reset.assert_called_once_with()

    if outcome in {"closed", "closed_error"}:
        assert not button.get_sensitive()
        toasts.assert_called_once()
    else:
        assert button.get_sensitive()
        assert toasts.call_count == 2
        toast = toasts.call_args.args[0]
        if outcome == "error":
            assert toast.get_title() == translate(
                f"ui.preferences.reset.toasts.reset_{toast_name}_error", error=str(error)
            )
            assert not toast.get_use_markup()
        else:
            assert toast.get_title() == translate(
                f"ui.preferences.reset.toasts.reset_{toast_name}_success"
            )

    if outcome == "success":
        if toast_name == "mods":
            refresh.assert_called_once_with(immediate=True)
        else:
            refresh.assert_called_once_with()
    else:
        refresh.assert_not_called()
        win._notify_graph_and_main_windows.assert_not_called()

    if toast_name == "dep" and outcome in {"success", "closed"}:
        events.publish.assert_called_once_with(DependenciesUpdated(game_id=""))
    else:
        events.publish.assert_not_called()
