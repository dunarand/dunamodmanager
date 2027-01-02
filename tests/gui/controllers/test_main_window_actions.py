from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
from gi.repository import Adw, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.i18n import translate, translate_plural  # noqa: E402
from dunamodmanager.core.plugins.registry import plugin_registry  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow, ModItem  # noqa: E402
from dunamodmanager.gui.views.status_cell import apply_status_css, get_next_status  # noqa: E402
from tests.async_helpers import (  # noqa: E402
    find_widgets,
    run_in_background_sync,
    widget_markup_label,
)
from tests.test_doubles import create_test_plugin  # noqa: E402


def test_main_window_launch_game_button(sync_background) -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with patch(
        "dunamodmanager.gui.main_window.ModManager",
        return_value=mock_manager,
    ):
        win = MainWindow()
        win.on_launch_game_clicked(None)
        mock_manager.launch_game.assert_called_once_with("test_game", cancel_event=ANY)

        # Verify on_play_clicked alias
        mock_manager.launch_game.reset_mock()
        win.on_play_clicked(None)
        mock_manager.launch_game.assert_called_once_with("test_game", cancel_event=ANY)


def test_clear_dependent_filter_action() -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.filter_panel.active_dependency_filters.add("required_mod")
        win.filter_panel.excluded_dependency_filters.add("excluded_mod")
        win._on_clear_dependent_filter_clicked()
        assert not win.filter_panel.active_dependency_filters
        assert not win.filter_panel.excluded_dependency_filters
        win.mod_actions.on_clear_dependent_filter_clicked()
        assert not win.filter_panel.has_active_filters


def test_main_window_game_context_menu_actions(tmp_path: Path, sync_background) -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    plugin = create_test_plugin(
        game_dir,
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        domains={"nexus": "test_game"},
    )
    plugin_registry.register(plugin)
    config.state.set_active_game_id("test_game", auto_save=False)
    dl_dir = config.get_game_download_dir("test_game")
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with (
        patch(
            "dunamodmanager.gui.main_window.ModManager",
            return_value=mock_manager,
        ),
        patch("subprocess.Popen") as mock_popen,
        patch("dunamodmanager.gui.controllers.game_launcher.reveal_in_file_manager") as mock_reveal,
    ):
        win = MainWindow()
        param = GLib.Variant.new_string("test_game")

        # 1. Launch
        win.on_launch_game_target(None, param)
        mock_manager.launch_game.assert_called_with("test_game", cancel_event=ANY)

        # 2. Browse Game Dir
        win.on_browse_game_dir(None, param)
        mock_reveal.assert_any_call(game_dir)

        # 3. Browse Downloads Dir
        win.on_browse_game_downloads(None, param)
        mock_reveal.assert_any_call(dl_dir)

        # 4. Verify Game Deployment
        with patch.object(win, "on_verify_game_target") as mock_verify:
            win.on_scan_game_target(None, param)
            mock_verify.assert_called_with(None, param)

        # 5. Open Nexus Mods
        win.on_open_game_nexus(None, param)
        mock_popen.assert_any_call(["xdg-open", "https://www.nexusmods.com/test_game"])


def test_main_window_verification_and_warning_status(sync_background) -> None:
    from dunamodmanager.core.services.conflict_service import DeploymentHealthReport
    from dunamodmanager.core.verifier import (
        GameScanReport,
        ModVerificationIssue,
    )

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "source": "nexus",
            "provider_mod_id": "100",
            "title": "Broken Mod",
            "active_file_name": "broken.zip",
            "files": [{"file_name": "broken.zip", "status": "Enabled"}],
        }
    ]

    report_with_issue = GameScanReport(
        game_name="test_game",
        total_enabled=1,
        healthy_count=0,
        issues_by_mod={
            "c1eadddb-e1c2-5adf-9f58-198d45560e11": [
                ModVerificationIssue(
                    mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
                    title="Broken Mod",
                    file_name="broken.zip",
                    issue_type="missing_symlink",
                    detail="Missing symlink",
                    rel_path="mods/broken.bin",
                )
            ]
        },
        mod_titles={"c1eadddb-e1c2-5adf-9f58-198d45560e11": "Broken Mod"},
        mod_files={"c1eadddb-e1c2-5adf-9f58-198d45560e11": "broken.zip"},
    )
    mock_manager.verify_game_deployment.return_value = report_with_issue
    mock_manager.verify_mods_integrity.return_value = report_with_issue
    mock_manager.repair_mods_batch.return_value = ["c1eadddb-e1c2-5adf-9f58-198d45560e11"]
    mock_manager.conflict_service.scan_for_collisions.return_value = DeploymentHealthReport(
        game_id="test_game",
        profile_id="default",
        physical_collisions=[],
        variant_collisions=[],
        order_collisions=[],
        checksum_mismatches=[],
        missing_links=[],
        is_healthy=True,
    )

    config.state.set_active_game_id("test_game", auto_save=False)
    sync_background(
        "dunamodmanager.gui.views.deployment_health_view.run_in_background",
        "dunamodmanager.gui.utils.async_helpers.run_in_background",
    )

    with patch(
        "dunamodmanager.gui.main_window.ModManager",
        return_value=mock_manager,
    ):
        win = MainWindow()
        win.refresh_mods()
        item = win.get_mod_item_by_id("c1eadddb-e1c2-5adf-9f58-198d45560e11")
        assert item is not None

        # 1. The registered verification action opens the pane with the report.
        verify = win.lookup_action("verify_game_target")
        assert verify is not None
        verify.activate(GLib.Variant.new_string("test_game"))
        assert item.needs_repair is True
        assert win.stack.get_visible_child_name() == "deployment_health"
        repair_rows = find_widgets(
            win.deployment_health_pane,
            Adw.ActionRow,
            predicate=lambda row: "mods/broken.bin" in widget_markup_label(row, "title"),
        )
        assert len(repair_rows) == 1

        # 2. Clicking primary on warning button triggers repair
        with patch.object(win, "on_repair_mod") as mock_repair_click:
            win._on_status_primary_clicked(MagicMock(), item)
            mock_repair_click.assert_called_once()

        # 3. Running repair clears warning
        win.on_repair_mod(None, GLib.Variant.new_string("c1eadddb-e1c2-5adf-9f58-198d45560e11"))
        assert item.needs_repair is False

        # 4. Test ignore repair
        item.needs_repair = True
        win.on_ignore_repair_mod(
            None, GLib.Variant.new_string("c1eadddb-e1c2-5adf-9f58-198d45560e11")
        )
        assert item.needs_repair is False
        mock_manager.ignore_mods_repair_batch.assert_called_with(
            "test_game", ["c1eadddb-e1c2-5adf-9f58-198d45560e11"], ignored=True
        )

        with patch.object(win, "on_verify_game_target") as mock_verify:
            win.on_verify_clicked(None)
            mock_verify.assert_called_once()


def test_batch_enable_skip_unrecognized_and_enable_safe(sync_background) -> None:
    """Choosing skip in structure warning enables only safe mods."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]

    def fake_get_mod_issues(game_name, mod_uid, title):
        if mod_uid == "eae8e872-47b0-53f8-bd40-5496760a9aff":
            return {
                "is_fomod": False,
                "nested_archives": [],
                "unrecognized_items": ["unknown_folder"],
            }
        return {
            "is_fomod": False,
            "nested_archives": [],
            "unrecognized_items": [],
        }

    mock_manager.get_mod_issues.side_effect = fake_get_mod_issues

    item_safe1 = ModItem(
        mod_uid="50a6f165-4e93-5520-a959-d9cb78e96bed", title="Safe 1", active_file_name="safe1.zip"
    )
    item_bad = ModItem(
        mod_uid="eae8e872-47b0-53f8-bd40-5496760a9aff", title="Bad Mod", active_file_name="bad.zip"
    )
    item_safe2 = ModItem(
        mod_uid="94f26dd3-4401-5923-b7f7-0b13d7e9218a", title="Safe 2", active_file_name="safe2.zip"
    )
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with (
        patch(
            "dunamodmanager.gui.main_window.ModManager",
            return_value=mock_manager,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.Adw.AlertDialog.new"
        ) as mock_dialog_cls,
    ):
        mock_dialog = MagicMock()
        mock_dialog_cls.return_value = mock_dialog

        win = MainWindow()

        # Capture response handler
        response_cb = None

        def fake_connect(signal, cb):
            nonlocal response_cb
            if signal == "response":
                response_cb = cb

        mock_dialog.connect.side_effect = fake_connect

        with patch.object(win, "_do_enable_items") as mock_do_enable:
            win._check_structure_and_enable("test_game", [item_safe1, item_bad, item_safe2])

            # Dialog created with "skip" option
            mock_dialog.add_response.assert_any_call(
                "skip",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.skip_enable_safe"),
            )
            assert response_cb is not None

            # Trigger "skip" response
            response_cb(mock_dialog, "skip")

            # Verify only safe items are enabled
            mock_do_enable.assert_called_once_with("test_game", [item_safe1, item_safe2])


def test_browse_staged_multifile_mod_target_isolation(
    tmp_path: Path, monkeypatch, sync_background
) -> None:
    """Browse staged files opens exact directory matching group_id."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]

    from dunamodmanager.core.staging import get_mod_staging_dir

    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    uid = "c1eadddb-e1c2-5adf-9f58-198d45560e11"
    main_title = "Sample Pack · Main"
    optional_title = "Sample Pack · Optional"
    dir1 = get_mod_staging_dir("test_game", uid, main_title)
    dir1.mkdir(parents=True)
    (dir1 / ".dmm_staged").write_text("main.zip", encoding="utf-8")
    dir2 = get_mod_staging_dir("test_game", uid, optional_title)
    dir2.mkdir(parents=True)
    (dir2 / ".dmm_staged").write_text("motel.zip", encoding="utf-8")

    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": uid,
            "source": "nexus",
            "provider_mod_id": "100",
            "title": title,
            "active_file_name": file_name,
            "files": [{"file_name": file_name, "status": "Disabled"}],
        }
        for title, file_name in ((main_title, "main.zip"), (optional_title, "motel.zip"))
    ]
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with (
        patch(
            "dunamodmanager.gui.main_window.ModManager",
            return_value=mock_manager,
        ),
        patch("subprocess.Popen") as mock_popen,
    ):
        win = MainWindow()
        win.refresh_mods()

        # Browse staged on item2 using group_id
        param_variant = GLib.Variant.new_string(f"{uid}_{optional_title}")
        win.on_browse_staged(None, param_variant)

        mock_popen.assert_called_once()
        args = mock_popen.call_args[0][0]
        assert str(dir2) in args[1]


def test_on_browse_staged_defers_disk_probe_off_main_thread(tmp_path: Path) -> None:
    """on_browse_staged performs get_staged_file_name in background rather than on GTK thread."""
    from dunamodmanager.gui.controllers.mod_actions.navigation import NavigationActionsMixin

    class DummyNav(NavigationActionsMixin):
        def __init__(self, win: MagicMock) -> None:
            self.window = win
            self.toasts: list[str] = []

        def show_toast(self, message: str) -> None:
            self.toasts.append(message)

    mod_dir = tmp_path / "staged_mod"
    mod_dir.mkdir()
    item = ModItem(
        mod_uid="aaaaaaaa-1111-4111-8111-111111111111",
        title="Async Browse Mod",
        active_file_name="browse.zip",
        files=[{"file_name": "browse.zip", "status": "Staged"}],
    )
    win = MagicMock()
    win._subscriptions_cleaned = False
    win._get_mod_item_by_id.return_value = item
    nav = DummyNav(win)

    queued: list[tuple] = []
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.navigation.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.navigation.get_staged_file_name",
            return_value="browse.zip",
        ) as mock_staged_name,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.navigation.get_mod_staging_dir",
            return_value=mod_dir,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.navigation.open_path",
        ) as mock_open,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.navigation.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None: queued.append(
                (task, on_success, on_error)
            ),
        ),
    ):
        nav.on_browse_staged(None, GLib.Variant.new_string(item.mod_uid))
        mock_staged_name.assert_not_called()
        mock_open.assert_not_called()
        assert len(queued) == 1

        task, on_success, _ = queued.pop()
        on_success(task())
        mock_staged_name.assert_called_once()
        mock_open.assert_called_once_with(mod_dir)


def test_main_window_add_mod_actions() -> None:
    """MainWindow correctly wires and dispatches add mod actions and split button."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            assert hasattr(win, "add_mod_btn")
            assert win.add_mod_btn.get_action_name() == "win.add_mod_archive"

            with patch.object(win.mod_actions, "on_add_mod_archive") as mock_archive:
                win.on_add_mod_archive(None, None)
                mock_archive.assert_called_once()

            with patch.object(win.mod_actions, "on_add_mod_folder") as mock_folder:
                win.on_add_mod_folder(None, None)
                mock_folder.assert_called_once()

            with patch.object(win.mod_actions, "on_add_mod_github") as mock_github:
                win.on_add_mod_github(None, None)
                mock_github.assert_called_once()
        finally:
            win.destroy()


def test_main_window_empty_state_add_mod_button() -> None:
    """Empty state exposes header and status page Add Local Mod split buttons."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_plugin = MagicMock()
    mock_plugin.is_configured = True
    mock_plugin.display_name = "test_game"
    mock_plugin.get_storefront_url.side_effect = lambda sf: (
        "https://www.nexusmods.com/test_game" if sf == "nexus" else None
    )

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.main_window.plugin_registry.get_plugin", return_value=mock_plugin
        ),
        patch("dunamodmanager.gui.main_window.get_game_domain", return_value="test_game"),
    ):
        win = MainWindow()
        try:
            assert hasattr(win, "empty_header_add_mod_btn")
            assert win.empty_header_add_mod_btn.get_action_name() == "win.add_mod_archive"
            assert win.empty_header_add_mod_btn.get_sensitive() is True

            assert hasattr(win, "empty_add_mod_btn")
            assert win.empty_add_mod_btn is not None
            assert win.empty_add_mod_btn.get_action_name() == "win.add_mod_archive"
            assert win.empty_nexus_btn is not None
            assert win.empty_settings_btn is not None
            assert "local" in (win.status_page.get_description() or "").lower()

            # Check unconfigured sensitivity
            mock_plugin.is_configured = False
            win._update_empty_status_page("test_game")
            assert win.empty_header_add_mod_btn.get_sensitive() is False
            assert win.empty_add_mod_btn is None
        finally:
            win.destroy()


def test_get_staged_entries_dynamic_and_ignores_markers(tmp_path: Path) -> None:
    """get_staged_entries returns live filesystem state and omits markers."""
    from dunamodmanager.gui.mod_details import get_staged_entries

    staging_dir = tmp_path / "MyMod_123"
    staging_dir.mkdir()
    (staging_dir / ".dmm_staged").write_text("mod.zip", encoding="utf-8")

    sub_dir = staging_dir / "r6" / "scripts"
    sub_dir.mkdir(parents=True)
    (sub_dir / "test.reds").write_text("// code", encoding="utf-8")

    entries = get_staged_entries(staging_dir)
    assert ".dmm_staged" not in entries
    assert "r6/" in entries
    assert "r6/scripts/" in entries
    assert "r6/scripts/test.reds" in entries

    # Dynamically add a file inside the subdirectory
    (sub_dir / "test2.reds").write_text("// code 2", encoding="utf-8")
    updated_entries = get_staged_entries(staging_dir)
    assert "r6/scripts/test2.reds" in updated_entries


def test_open_update_urls_triggers_nmm(sync_background) -> None:
    """_open_update_urls appends &nmm=1 to trigger Mod Manager NXM flow."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_mod_browser_url.return_value = "https://www.nexusmods.com/test_game/mods/123"
    mock_manager.db.get_mod_files_all.return_value = []

    item = ModItem(
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        source="nexus",
        provider_mod_id="123",
        title="Test Mod",
        url="https://www.nexusmods.com/test_game/mods/123",
        update_file_id="456",
        is_outdated=True,
    )
    sync_background("dunamodmanager.gui.controllers.update_checker.run_in_background")

    with (
        patch(
            "dunamodmanager.gui.main_window.ModManager",
            return_value=mock_manager,
        ),
        patch("subprocess.Popen") as mock_popen,
    ):
        win = MainWindow()
        win._open_update_urls([item])

        mock_popen.assert_called_once_with(
            [
                "xdg-open",
                "https://www.nexusmods.com/test_game/mods/123?tab=files&file_id=456&nmm=1",
            ]
        )


def test_main_window_variant_deletion_ui_update_and_no_auto_selection(sync_background) -> None:
    """
    Deleting one variant immediately removes it from list_store and does not
    auto-select the remaining variants with the same mod_uid.
    """
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with patch(
        "dunamodmanager.gui.main_window.ModManager",
        return_value=mock_manager,
    ):
        win = MainWindow()
        mock_manager.get_local_mods.return_value = [
            {
                "mod_uid": "6baa154a-df8a-5e9c-9d0c-0747973dda05",
                "title": "Test Mod - Variant A",
                "author": "A",
            },
        ]
        # Directly populate two variants of same mod_uid
        item_v1 = ModItem(
            mod_uid="6baa154a-df8a-5e9c-9d0c-0747973dda05",
            source="nexus",
            provider_mod_id="5592",
            title="Test Mod - Variant A",
            author="A",
        )
        item_v2 = ModItem(
            mod_uid="6baa154a-df8a-5e9c-9d0c-0747973dda05",
            source="nexus",
            provider_mod_id="5592",
            title="Test Mod - Variant B",
            author="A",
        )
        win.list_store.append(item_v1)
        win.list_store.append(item_v2)

        # Select the second variant.
        win.selection_model.select_item(1, unselect_rest=True)
        selected = win._get_selected_mods()
        assert len(selected) == 1
        assert selected[0].title == item_v2.title

        # Reload mods from DB (where variant 2 is now absent)
        win._do_load_mods_from_db()

        # Variant 2 is removed from list_store immediately
        assert win.list_store.get_n_items() == 1
        remaining_item = win.list_store.get_item(0)
        assert isinstance(remaining_item, ModItem)
        assert remaining_item.title == item_v1.title

        # Variant 1 is NOT auto-selected
        selected_after = win._get_selected_mods()
        assert len(selected_after) == 0


def test_main_window_apply_status_css_caching() -> None:
    """_apply_status_css caches active class and swaps classes cleanly."""
    btn = Gtk.Button()
    apply_status_css(btn, "Enabled")
    assert getattr(btn, "_active_status_class") == "mod-status-enabled"
    assert btn.has_css_class("mod-status-enabled")

    # Re-applying same status is a fast no-op
    apply_status_css(btn, "Enabled")
    assert getattr(btn, "_active_status_class") == "mod-status-enabled"

    # Switching to Downloaded removes enabled and adds downloaded
    apply_status_css(btn, "Downloaded")
    assert getattr(btn, "_active_status_class") == "mod-status-downloaded"
    assert btn.has_css_class("mod-status-downloaded")
    assert not btn.has_css_class("mod-status-enabled")


def test_check_structure_and_enable_blocks_no_deployable_files(sync_background) -> None:
    """Mods with 0 deployable files trigger the no deployable files dialog."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "unrecognized_items": ["archive/pc/mod/Palette_Colors/blue.archive"],
        "has_deployable_files": False,
    }
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.Adw.AlertDialog.new"
        ) as mock_dialog_cls,
    ):
        mock_dialog = MagicMock()
        mock_dialog_cls.return_value = mock_dialog

        win = MainWindow()
        win._do_enable_items = MagicMock()
        item = ModItem(
            mod_uid="03ffdce4-013c-5f50-8dec-2c5d99c109f8",
            source="nexus",
            provider_mod_id="17460",
            title="Test Vehicle · Colors",
            author="Author",
            active_file_name="Palette_Colors.rar",
        )

        win._check_structure_and_enable("test_game", [item])

        # _do_enable_items must NOT be called when no deployable files exist
        win._do_enable_items.assert_not_called()
        mock_dialog.present.assert_called_once()


def test_on_enable_mod_forces_recheck_and_enables_after_staging_modified(sync_background) -> None:
    """When a mod previously had issues, enabling it forces a fresh issues check."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mod_uid = "03ffdce4-013c-5f50-8dec-2c5d99c109f8"
    mock_manager.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "source": "nexus",
            "provider_mod_id": "17460",
            "title": "Test Vehicle · Colors",
            "author": "Author",
            "active_file_name": "colors.rar",
            "files": [{"file_name": "colors.rar", "status": "Staged"}],
        }
    ]
    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "unrecognized_items": [],
        "has_deployable_files": True,
    }
    sync_background("dunamodmanager.gui.utils.async_helpers.run_in_background")

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win._do_enable_items = MagicMock()
        win.refresh_mods()
        item = win.get_mod_item_by_id(mod_uid)
        assert item is not None
        item.cached_issues = {
            "is_fomod": False,
            "nested_archives": [],
            "unrecognized_items": ["foo"],
            "has_deployable_files": False,
        }
        win.on_enable_mod(None, GLib.Variant.new_string(item.group_id))

        # Verify that get_mod_issues was invoked despite cached_issues existing prior
        mock_manager.get_mod_issues.assert_called_once()
        assert item.cached_issues["has_deployable_files"] is True
        win._do_enable_items.assert_called_once()


def test_main_window_operations_do_not_call_switch_to_mods_list() -> None:
    """Mod actions do not invoke switch_to_mods_list."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.stage_mods_batch.return_value = MagicMock(
        __iter__=lambda s: iter([[], []]), replaced={}
    )
    mock_manager.unstage_mods_batch.return_value = ([], [])
    mock_manager.disable_mods_batch.return_value = ([], [])
    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "unrecognized_items": [],
        "has_deployable_files": True,
    }

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        win.switch_to_mods_list = MagicMock()
        win._check_structure_and_enable = MagicMock()
        item = ModItem(
            mod_uid="69ef0155-d7ae-5917-91a6-5575e802eac4",
            source="nexus",
            provider_mod_id="200",
            title="Action Mod",
            author="Author",
            active_file_name="act.zip",
            active_status="Downloaded",
        )
        win.list_store.append(item)

        # Primary click on status button
        split_btn = Adw.SplitButton()
        win._on_status_primary_clicked(split_btn, item)
        win.switch_to_mods_list.assert_not_called()

        # on_stage_mod
        win.on_stage_mod(None, GLib.Variant.new_string("200_Action Mod"))
        win.switch_to_mods_list.assert_not_called()

        # on_unstage_mod
        win.on_unstage_mod(None, GLib.Variant.new_string("200_Action Mod"))
        win.switch_to_mods_list.assert_not_called()

        # on_enable_mod
        win.on_enable_mod(None, GLib.Variant.new_string("200_Action Mod"))
        win.switch_to_mods_list.assert_not_called()

        # on_disable_mod
        win.on_disable_mod(None, GLib.Variant.new_string("200_Action Mod"))
        win.switch_to_mods_list.assert_not_called()


def test_downloaded_mod_status_cycle() -> None:
    """Verify state machine transitions and primary click actions cycle properly."""
    assert get_next_status("Downloaded") == "Disabled"
    assert get_next_status("Disabled") == "Enabled"
    assert get_next_status("Enabled") == "Disabled"
    assert get_next_status("Staged") == "Enabled"

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item = ModItem(
            mod_uid="999ffa3d-a076-544c-9cbb-8636320d0c9e",
            source="nexus",
            provider_mod_id="300",
            title="Cycle Mod",
            author="Author",
            active_file_name="cycle.zip",
            status="Downloaded",
        )
        split_btn = Adw.SplitButton()
        actions_called: list[tuple[str, str]] = []

        def fake_lookup(name: str):
            mock = MagicMock()
            mock.activate.side_effect = lambda param: actions_called.append(
                (name, param.get_string())
            )
            return mock

        with patch.object(win, "lookup_action", side_effect=fake_lookup):
            # Downloaded -> activates stage_mod
            win._on_status_primary_clicked(split_btn, item)
            assert actions_called[-1] == (
                "stage_mod",
                "999ffa3d-a076-544c-9cbb-8636320d0c9e_Cycle Mod",
            )

            # Disabled -> activates enable_mod
            item._active_status = "Disabled"
            win._on_status_primary_clicked(split_btn, item)
            assert actions_called[-1] == (
                "enable_mod",
                "999ffa3d-a076-544c-9cbb-8636320d0c9e_Cycle Mod",
            )

            # Enabled -> activates disable_mod
            item._active_status = "Enabled"
            win._on_status_primary_clicked(split_btn, item)
            assert actions_called[-1] == (
                "disable_mod",
                "999ffa3d-a076-544c-9cbb-8636320d0c9e_Cycle Mod",
            )


def test_main_window_set_active_version_noop_guard() -> None:
    """Verify on_set_active_version safely does nothing when selecting currently active version."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        item = ModItem(
            mod_uid="a64de2b6-3a97-5b27-8eff-983ceaac9da1",
            source="nexus",
            provider_mod_id="400",
            title="Version Mod",
            author="Author",
            active_file_name="v1.zip",
            status="Enabled",
        )
        win.list_store.append(item)
        win.manager.set_active_version = MagicMock()

        # Selecting already active version "v1.zip"
        variant = GLib.Variant.new_tuple(
            GLib.Variant.new_string("400_Version Mod"),
            GLib.Variant.new_string("v1.zip"),
        )
        win.on_set_active_version(None, variant)
        win.manager.set_active_version.assert_not_called()


def test_main_window_batch_fetch_and_remove_requirements() -> None:
    """Test batch fetch and remove requirements actions and failure surfacing in MainWindow."""
    from dunamodmanager.gui.main_window import MainWindow
    from dunamodmanager.gui.models import ModItem

    synced_uid = "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    unsynced_uid = "7de77ab8-a9ad-530a-a2d0-6818cd9293c6"
    failing_uid = "9f10b7d1-2b4d-56b1-9431-5ab3f97498c0"

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_synced_mod_uids.return_value = {synced_uid}
    mock_manager.fetch_and_store_mod_requirements.return_value = {"requirements": []}

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

    item1 = ModItem(
        mod_uid=synced_uid,
        source="nexus",
        provider_mod_id="101",
        title="Synced Mod",
    )
    item1.has_requirements_synced = True
    item2 = ModItem(
        mod_uid=unsynced_uid,
        source="nexus",
        provider_mod_id="102",
        title="Unsynced Mod",
    )
    item2.has_requirements_synced = False
    item3 = ModItem(
        mod_uid=failing_uid,
        source="nexus",
        provider_mod_id="103",
        title="Failing Mod",
    )
    item3.has_requirements_synced = False

    win._get_selected_mods = MagicMock(return_value=[item1, item2])
    win.show_toast = MagicMock()
    win.finish_batch_task = MagicMock()

    # 1. Batch fetch (only item2 unsynced)
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_bg,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        action_param = GLib.Variant.new_string("BATCH")
        win.on_fetch_requirements_mod(MagicMock(), action_param)
        mock_bg.assert_called_once()
        mock_manager.fetch_and_store_mod_requirements.assert_called_once_with(
            "test_game", unsynced_uid, overwrite_overrides=False
        )
        expected_fetch_toast = translate(
            "ui.controllers.mod_actions.dependencies.fetching_single",
            title=item2.title,
        )
        expected_done_toast = translate(
            "ui.controllers.mod_actions.dependencies.fetch_success_single",
            title=item2.title,
        )
        win.show_toast.assert_any_call(expected_fetch_toast)
        win.show_toast.assert_any_call(expected_done_toast)
        win.finish_batch_task.assert_called_once_with("requirements", expected_done_toast, True)
        assert item2.has_requirements_synced is True

    # 2. Batch fetch failure path surfaces error without marking item synced
    win._get_selected_mods = MagicMock(return_value=[item3])
    win.show_toast.reset_mock()
    win.finish_batch_task.reset_mock()
    mock_manager.fetch_and_store_mod_requirements.reset_mock()
    mock_manager.fetch_and_store_mod_requirements.side_effect = RuntimeError("backend error")
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        win.on_fetch_requirements_mod(MagicMock(), GLib.Variant.new_string("BATCH"))
        mock_manager.fetch_and_store_mod_requirements.assert_called_once_with(
            "test_game", failing_uid, overwrite_overrides=False
        )
        expected_partial = translate(
            "ui.controllers.mod_actions.dependencies.fetch_success_multiple",
            success=0,
            total=1,
        )
        win.finish_batch_task.assert_called_once_with("requirements", expected_partial, False)
        win.show_toast.assert_any_call(expected_partial)
        assert item3.has_requirements_synced is False

    # 3. Batch remove (only item1 synced)
    win._get_selected_mods = MagicMock(return_value=[item1, item2])
    win.show_toast.reset_mock()
    mock_manager.fetch_and_store_mod_requirements.side_effect = None
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_run_bg,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        action_param = GLib.Variant.new_string("BATCH")
        win.on_remove_requirements_mod(MagicMock(), action_param)
        mock_run_bg.assert_called_once()
        mock_manager.delete_mod_requirements_batch.assert_called_once_with(
            "test_game", [synced_uid]
        )
        expected_remove_toast = translate(
            "ui.controllers.mod_actions.dependencies.removing_single",
            title=item1.title,
        )
        expected_removed_toast = translate(
            "ui.controllers.mod_actions.dependencies.remove_success_single",
            title=item1.title,
        )
        win.show_toast.assert_any_call(expected_remove_toast)
        win.show_toast.assert_any_call(expected_removed_toast)
        assert item1.has_requirements_synced is False

    # 4. Batch remove failure path surfaces error toast and preserves synced flag
    item1.has_requirements_synced = True
    win._get_selected_mods = MagicMock(return_value=[item1])
    win.show_toast.reset_mock()
    mock_manager.delete_mod_requirements_batch.reset_mock()
    mock_manager.delete_mod_requirements_batch.side_effect = OSError("disk error")
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        win.on_remove_requirements_mod(MagicMock(), GLib.Variant.new_string("BATCH"))
        mock_manager.delete_mod_requirements_batch.assert_called_once_with(
            "test_game", [synced_uid]
        )
        win.show_toast.assert_any_call(
            translate("ui.controllers.mod_actions.dependencies.remove_failed")
        )
        assert item1.has_requirements_synced is True


def test_main_window_batch_tag_assignment_and_removal_cache_sync() -> None:
    """Test batch tag assignment, removal, and in-place cache sync across all selected mods."""
    from dunamodmanager.gui.main_window import MainWindow
    from dunamodmanager.gui.models import ModItem

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_tags.return_value = [
        {"tag_id": "tag1", "name": "Gameplay", "color": "#3584e4", "is_hidden": 0},
        {"tag_id": "tag2", "name": "Visuals", "color": "#e01b24", "is_hidden": 0},
    ]

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod One",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod Two",
    )
    item3 = ModItem(
        mod_uid="78f2f25b-9833-5654-b6f6-50294bc54538",
        source="nexus",
        provider_mod_id="103",
        title="Mod Three",
    )

    win.list_store.append(item1)
    win.list_store.append(item2)
    win.list_store.append(item3)

    # 1. Verify update_multiple_mod_tags_in_place updates ALL matching items
    test_tags = [{"tag_id": "tag1", "name": "Gameplay", "color": "#3584e4"}]
    mod_tags_map = {
        "08a14791-9e48-57c1-98f4-efb2b6df2c25": test_tags,
        "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": test_tags,
        "78f2f25b-9833-5654-b6f6-50294bc54538": test_tags,
    }
    win.update_multiple_mod_tags_in_place(mod_tags_map)

    assert item1.user_tags == test_tags
    assert item2.user_tags == test_tags
    assert item3.user_tags == test_tags
    assert "gameplay" in item1.search_index
    assert "gameplay" in item2.search_index
    assert "gameplay" in item3.search_index

    # 2. Test batch removal via on_batch_remove_tags_mod
    win._get_selected_mods = MagicMock(return_value=[item1, item2, item3])
    win.show_toast = MagicMock()

    mock_manager.get_all_mod_tags.return_value = {
        "08a14791-9e48-57c1-98f4-efb2b6df2c25": [],
        "7de77ab8-a9ad-530a-a2d0-6818cd9293c6": [],
        "78f2f25b-9833-5654-b6f6-50294bc54538": [],
    }

    action_param = MagicMock()
    action_param.get_string.return_value = "Gameplay"

    with patch("dunamodmanager.gui.utils.async_helpers.run_in_background") as mock_run_bg:
        win.on_batch_remove_tags_mod(MagicMock(), action_param)
        assert mock_run_bg.called
        # Execute the background task and success callback
        task_fn = mock_run_bg.call_args[0][0]
        success_fn = mock_run_bg.call_args[0][1]
        result_map = task_fn()
        mock_manager.remove_mod_tags_batch.assert_called_once_with(
            "test_game",
            [
                "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
                "78f2f25b-9833-5654-b6f6-50294bc54538",
            ],
            "tag1",
        )
        success_fn(result_map)

    # Verify all items in list store had their tags cleared in-place
    assert item1.user_tags == []
    assert item2.user_tags == []
    assert item3.user_tags == []
    assert "gameplay" not in item1.search_index
    assert "gameplay" not in item2.search_index
    assert "gameplay" not in item3.search_index
    win.show_toast.assert_called_with(
        translate_plural(
            "ui.controllers.mod_actions.tags.removed_tag_from_mods",
            3,
            tag="Gameplay",
        )
    )


def test_main_window_language_switching_action() -> None:
    """Test change_language action registration and language state updates."""
    from gi.repository import GLib  # type: ignore

    from dunamodmanager.gui.main_window import MainWindow

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

    lang_action = win.lookup_action("change_language")
    assert lang_action is not None
    assert lang_action.get_state_type() is not None

    with (
        patch("dunamodmanager.core.config.config.save_settings") as mock_save,
        patch("dunamodmanager.core.i18n.set_locale") as mock_set_locale,
        patch("dunamodmanager.gui.utils.async_helpers.run_in_background", run_in_background_sync),
    ):
        win.on_change_language(lang_action, GLib.Variant.new_string("en-US"))
        assert lang_action.get_state().get_string() == "en-US"
        mock_set_locale.assert_called_with("en-US")
        mock_save.assert_called_once()


def test_main_window_launch_game_warns_on_missing_overrides(sync_background) -> None:
    from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
    from dunamodmanager.core.plugins.models import ProxyOverrideRule
    from dunamodmanager.core.services.proton.environment import OverrideEvaluationResult

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    mock_rule = ProxyOverrideRule(
        id="test_framework",
        name="Test Framework",
        target_dll="winhttp",
        override_type="native,builtin",
    )
    mock_eval = OverrideEvaluationResult(
        rule=mock_rule,
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.UNINITIALIZED,
    )
    mock_plugin = MagicMock()
    mock_plugin.proxy_overrides = [mock_rule]
    sync_background("dunamodmanager.gui.controllers.game_launcher.run_in_background")

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.game_launcher.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.core.services.proton.environment.ProtonEnvironmentService.evaluate_game_overrides",
            return_value=[mock_eval],
        ),
    ):
        win = MainWindow()
        with patch.object(
            win.game_launcher, "_prompt_missing_overrides_before_launch"
        ) as mock_prompt:
            win.on_launch_game_clicked(None)
            mock_prompt.assert_called_once()
            mock_manager.launch_game.assert_not_called()


def test_game_launcher_missing_overrides_dialog_responses() -> None:
    from dunamodmanager.core.models.enums import OverrideStatus, ProtonPrefixState
    from dunamodmanager.core.plugins.models import ProxyOverrideRule
    from dunamodmanager.core.services.proton.environment import OverrideEvaluationResult
    from dunamodmanager.gui.controllers.game_launcher import GameLauncher

    mock_rule = ProxyOverrideRule(
        id="test_framework",
        name="Test Framework",
        target_dll="winhttp",
        override_type="native,builtin",
    )
    mock_eval = OverrideEvaluationResult(
        rule=mock_rule,
        status=OverrideStatus.MISSING,
        prefix_state=ProtonPrefixState.UNINITIALIZED,
    )
    mock_win = MagicMock()
    mock_service = MagicMock()

    launcher = GameLauncher(mock_win)

    # Test 'proceed' response
    with patch.object(launcher, "_do_launch_game") as mock_launch:
        with patch("gi.repository.Adw.AlertDialog") as mock_dlg_cls:
            mock_dlg = MagicMock()
            mock_dlg_cls.new.return_value = mock_dlg
            launcher._prompt_missing_overrides_before_launch("TestGame", [mock_eval], mock_service)
            response_cb = mock_dlg.connect.call_args[0][1]
            response_cb(mock_dlg, "proceed")
            mock_launch.assert_called_once_with("TestGame")

    # Test 'review' response
    with patch.object(launcher, "_open_override_detail_dialog") as mock_open:
        with patch("gi.repository.Adw.AlertDialog") as mock_dlg_cls:
            mock_dlg = MagicMock()
            mock_dlg_cls.new.return_value = mock_dlg
            launcher._prompt_missing_overrides_before_launch("TestGame", [mock_eval], mock_service)
            response_cb = mock_dlg.connect.call_args[0][1]
            response_cb(mock_dlg, "review")
            mock_open.assert_called_once_with("TestGame", mock_eval, mock_service)


def test_on_fetch_requirements_offsite_and_mixed() -> None:
    from dunamodmanager.gui.main_window import MainWindow
    from dunamodmanager.gui.models import ModItem

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_synced_mod_uids.return_value = set()
    mock_manager.has_mod_requirements_synced.return_value = False
    mock_manager.fetch_and_store_mod_requirements.return_value = {"requirements": []}

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

    offsite_item = ModItem(mod_uid="de3ffe9a-9ef4-5206-9d35-645db6ea8976", title="Offsite Tool")
    offsite_item.has_requirements_synced = False
    nexus_item = ModItem(
        mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
        source="nexus",
        provider_mod_id="202",
        title="Nexus Mod",
    )
    nexus_item.has_requirements_synced = False

    # 1. Sole offsite mod selected -> shows offsite toast, no fetch started
    win._get_selected_mods = MagicMock(return_value=[offsite_item])
    win.show_toast = MagicMock()
    win.finish_batch_task = MagicMock()
    with patch(
        "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background"
    ) as mock_bg:
        action_param = GLib.Variant.new_string("BATCH")
        win.on_fetch_requirements_mod(MagicMock(), action_param)
        mock_bg.assert_not_called()
        mock_manager.fetch_and_store_mod_requirements.assert_not_called()
        win.finish_batch_task.assert_not_called()
        win.show_toast.assert_called_with(
            translate("ui.controllers.mod_actions.dependencies.no_nexus_mods_to_fetch")
        )

    # 2. Mixed offsite + Nexus mod selected -> only Nexus mod fetched and completed
    win._get_selected_mods = MagicMock(return_value=[offsite_item, nexus_item])
    win.show_toast = MagicMock()
    win.finish_batch_task = MagicMock()
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ) as mock_bg,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        action_param = GLib.Variant.new_string("BATCH")
        win.on_fetch_requirements_mod(MagicMock(), action_param)
        mock_bg.assert_called_once()
        mock_manager.fetch_and_store_mod_requirements.assert_called_once_with(
            "test_game", nexus_item.mod_uid, overwrite_overrides=False
        )
        expected_done_toast = translate(
            "ui.controllers.mod_actions.dependencies.fetch_success_single",
            title=nexus_item.title,
        )
        win.show_toast.assert_any_call(
            translate(
                "ui.controllers.mod_actions.dependencies.fetching_single",
                title=nexus_item.title,
            )
        )
        win.show_toast.assert_any_call(expected_done_toast)
        win.finish_batch_task.assert_called_once_with("requirements", expected_done_toast, True)
        assert nexus_item.has_requirements_synced is True
        assert offsite_item.has_requirements_synced is False

    # 3. Backend failure surfaces unsuccessful completion instead of marking synced
    nexus_item.has_requirements_synced = False
    win.show_toast.reset_mock()
    win.finish_batch_task.reset_mock()
    mock_manager.fetch_and_store_mod_requirements.reset_mock()
    mock_manager.fetch_and_store_mod_requirements.return_value = {"error": "upstream unavailable"}
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.dependencies.GLib.idle_add",
            side_effect=lambda fn, *args: fn(*args),
        ),
    ):
        win.on_fetch_requirements_mod(MagicMock(), GLib.Variant.new_string("BATCH"))
        mock_manager.fetch_and_store_mod_requirements.assert_called_once_with(
            "test_game", nexus_item.mod_uid, overwrite_overrides=False
        )
        expected_partial = translate(
            "ui.controllers.mod_actions.dependencies.fetch_success_multiple",
            success=0,
            total=1,
        )
        win.finish_batch_task.assert_called_once_with("requirements", expected_partial, False)
        win.show_toast.assert_any_call(expected_partial)
        assert nexus_item.has_requirements_synced is False


def test_github_mod_ingestion_preferences_and_context_menu(tmp_path) -> None:
    """Verify AddGitHubModDialog, Preferences, UpdateChecker, and ContextMenu for GitHub mods."""
    from types import SimpleNamespace

    from dunamodmanager.core.config import config
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.dialogs.provider_mod_dialog import AddGitHubModDialog
    from dunamodmanager.gui.menus.mod_context_menu import (
        _build_dependencies_section,
        _build_links_menu,
    )
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.preferences import PreferencesWindow

    # 1. Empty state button label is "Add Mod"
    assert translate("ui.navigation.empty_state.add_local_mod_btn") == "Add Mod"

    # 2. AddGitHubModDialog summary population & confirm actions
    from dunamodmanager.core.services.github_service import GitHubReleaseAsset

    mock_ctrl = MagicMock()
    mock_ctrl.window = MagicMock(current_game="test_game")
    mock_ctrl.manager = MagicMock()
    mock_ctrl.manager.db.identities.get_by_provider.return_value = None
    dlg = AddGitHubModDialog(controller=mock_ctrl, game_id="test_game")
    try:
        dlg.url_row.set_text("https://github.com/owner/repo")
        gh_asset = GitHubReleaseAsset(
            asset_id="gh_asset_100",
            name="repo-mod-1.2.0.zip",
            display_name="Repo Mod (v1.2.0)",
            size_bytes=1024,
            download_url="https://github.com/owner/repo/releases/download/v1.2.0/repo-mod-1.2.0.zip",
            uploaded_timestamp=1700000000,
            version="v1.2.0",
            tag_name="v1.2.0",
            release_name="v1.2.0",
        )
        summary = SimpleNamespace(
            provider_mod_id="owner/repo",
            name="Repo Mod",
            author="owner",
            latest_version="v1.2.0",
            latest_assets=[gh_asset],
            all_files=[{"file_id": "gh_asset_100", "file_name": "repo-mod-1.2.0.zip"}],
        )
        dlg.apply_fetched_summary(summary)
        assert dlg.summary_group.get_visible() is True
        assert dlg.name_row.get_text() == "Repo Mod"
        assert dlg.confirm_btn.get_sensitive() is True

        # Switch to local path link mode
        local_zip = tmp_path / "repo-mod.zip"
        local_zip.write_bytes(b"PK")
        dlg.set_local_path(local_zip)
        assert dlg.confirm_btn.get_label() == translate("ui.dialogs.add_github_mod.add_local_btn")
        assert dlg.confirm_btn.get_sensitive() is True
        dlg.confirm_btn.emit("clicked")
        mock_ctrl.manager.ingest_github_mod_from_path.assert_called_once()

        dlg.destroy()
        dlg = AddGitHubModDialog(controller=mock_ctrl, game_id="test_game")
        dlg.url_row.set_text("https://github.com/owner/repo")
        dlg.apply_fetched_summary(summary)
        assert dlg.confirm_btn.get_label() == translate("ui.dialogs.add_github_mod.download_btn")
        assert dlg.confirm_btn.get_sensitive() is True
        dlg.confirm_btn.emit("clicked")
        mock_ctrl.manager.download_github_release_asset.assert_called_once_with(
            "test_game",
            "https://github.com/owner/repo",
            asset_id="gh_asset_100",
            custom_name="Repo Mod",
            custom_version="v1.2.0",
        )

        dlg.destroy()
        dlg = AddGitHubModDialog(controller=mock_ctrl, game_id="test_game")
        dlg.url_row.set_text("https://github.com/owner/repo")
        dlg.apply_fetched_summary(summary)

        # Test multiple releases and release selection
        from dunamodmanager.core.services.github_service import GitHubRelease

        rel_2 = GitHubRelease(
            release_id="rel_2",
            tag_name="v2.0.0",
            name="Version 2.0.0",
            version="2.0.0",
            published_at="2026-05-01",
            is_prerelease=False,
            assets=[
                GitHubReleaseAsset(
                    asset_id="gh_asset_200",
                    name="repo-mod-2.0.0.zip",
                    display_name="Repo Mod (v2.0.0)",
                    size_bytes=2048,
                    download_url="https://github.com/owner/repo/releases/download/v2.0.0/repo-mod-2.0.0.zip",
                    uploaded_timestamp=1710000000,
                    version="2.0.0",
                    tag_name="v2.0.0",
                    release_name="v2.0.0",
                )
            ],
        )
        rel_1 = GitHubRelease(
            release_id="rel_1",
            tag_name="v1.0.0",
            name="Version 1.0.0",
            version="1.0.0",
            published_at="2026-01-01",
            is_prerelease=False,
            assets=[
                GitHubReleaseAsset(
                    asset_id="gh_asset_100",
                    name="repo-mod-1.0.0.zip",
                    display_name="Repo Mod (v1.0.0)",
                    size_bytes=1024,
                    download_url="https://github.com/owner/repo/releases/download/v1.0.0/repo-mod-1.0.0.zip",
                    uploaded_timestamp=1700000000,
                    version="1.0.0",
                    tag_name="v1.0.0",
                    release_name="v1.0.0",
                )
            ],
        )
        multi_summary = SimpleNamespace(
            name="Repo Mod",
            author="owner",
            latest_version="2.0.0",
            latest_assets=rel_2.assets,
            all_files=[],
            releases=[rel_2, rel_1],
        )
        dlg.apply_fetched_summary(multi_summary)
        assert len(dlg.available_releases) == 2
        assert dlg.release_combo.get_selected() == 0
        assert dlg.available_assets[0].asset_id == "gh_asset_200"

        # Verify already-downloaded guard runs when selecting the older release.
        mock_ctrl.manager.reset_mock()
        mock_ctrl.manager.db.identities.get_by_provider.return_value = SimpleNamespace(
            mod_uid="a52110dc-2a16-5883-8b8f-980c9b427dd3"
        )
        mock_ctrl.manager.is_github_asset_downloaded.return_value = "repo-mod-1.0.0.zip"
        dlg.release_combo.set_selected(1)
        assert dlg.available_assets[0].asset_id == "gh_asset_100"
        assert dlg.get_selected_version() == "1.0.0"
        assert dlg.confirm_btn.get_sensitive() is False
        assert dlg.confirm_btn.get_label() == translate(
            "ui.dialogs.add_github_mod.already_downloaded_btn"
        )
        assert "repo-mod-1.0.0.zip" in (dlg.asset_combo.get_subtitle() or "")

        # When switching to an asset/release that is not downloaded, button is re-enabled
        mock_ctrl.manager.is_github_asset_downloaded.return_value = None
        dlg.release_combo.set_selected(0)
        assert dlg.confirm_btn.get_sensitive() is True
        dlg.release_combo.set_selected(1)
        assert dlg.confirm_btn.get_sensitive() is True
        assert dlg.confirm_btn.get_label() == translate("ui.dialogs.add_github_mod.download_btn")
        assert dlg.asset_combo.get_subtitle() == ""
        dlg.confirm_btn.emit("clicked")
        mock_ctrl.manager.download_github_release_asset.assert_called_once_with(
            "test_game",
            "https://github.com/owner/repo",
            asset_id="gh_asset_100",
            custom_name="Repo Mod",
            custom_version="1.0.0",
        )
    finally:
        dlg.destroy()

    # 3. PreferencesWindow GitHub PAT row & update browser switches
    mock_mgr = MagicMock()
    mock_mgr.get_api_key.return_value = None
    mock_mgr.get_oauth_tokens.return_value = None
    mock_mgr.get_github_token.return_value = "ghp_test123"
    pref_win = PreferencesWindow(manager=mock_mgr)
    try:
        from tests.async_helpers import wait_until
        from tests.preferences_helpers import select_preferences_tab

        assert hasattr(pref_win, "github_token_row")
        wait_until(lambda: pref_win.github_token_row.get_text() == "ghp_test123")
        assert pref_win.github_token_row.get_text() == "ghp_test123"
        select_preferences_tab(pref_win, "behavior")
        assert pref_win.open_nexus_updates_in_browser_switch.get_active() is True
        assert pref_win.open_github_updates_in_browser_switch.get_active() is True
    finally:
        pref_win.close()
        pref_win.destroy()

    # 4. Context menu and UpdateChecker behavior for GitHub mod
    gh_item = ModItem(
        mod_uid="a52110dc-2a16-5883-8b8f-980c9b427dd3",
        source="github",
        provider_mod_id="owner/repo",
        title="Repo Mod",
        url="https://github.com/owner/repo",
        custom_url="https://github.com/owner/repo",
        latest_version="v2.0.0",
        update_file_id="gh_asset_200",
        is_outdated=True,
    )
    assert gh_item.is_github is True
    assert gh_item.is_offsite is False

    variant = GLib.Variant.new_string(gh_item.mod_uid)
    dep_sec = _build_dependencies_section([gh_item], True, gh_item, variant, variant)
    dep_actions = [
        dep_sec.get_item_attribute_value(i, "action", GLib.VariantType.new("s")).get_string()
        for i in range(dep_sec.get_n_items())
        if dep_sec.get_item_attribute_value(i, "action", GLib.VariantType.new("s")) is not None
    ]
    assert "win.fetch_requirements_mod" not in dep_actions

    bot_sec = _build_links_menu([gh_item], True, gh_item, variant, variant)
    bot_labels = [
        bot_sec.get_item_attribute_value(i, "label", GLib.VariantType.new("s")).get_string()
        for i in range(bot_sec.get_n_items())
        if bot_sec.get_item_attribute_value(i, "label", GLib.VariantType.new("s")) is not None
    ]
    assert translate("ui.menus.mod.open_on_github") in bot_labels

    # 5. UpdateCheckController._open_update_urls respects open_github_updates_in_browser
    mock_manager = MagicMock()
    mock_manager.get_mod_browser_url.return_value = "https://github.com/owner/repo"
    mock_manager.db.get_mod_files_all.return_value = []
    mock_manager.get_known_games.return_value = ["test_game"]
    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            old_gh_pref = config.open_github_updates_in_browser
            try:
                config.open_github_updates_in_browser = True
                with patch(
                    "dunamodmanager.gui.controllers.update_checker.open_url"
                ) as mock_open_url:
                    win.update_checker._open_update_urls([gh_item])
                    mock_open_url.assert_called_once_with(
                        "https://github.com/owner/repo/releases/tag/v2.0.0"
                    )

                config.open_github_updates_in_browser = False
                win.update_checker._open_update_urls([gh_item])
                mock_manager.download_github_release_asset.assert_called_once()
            finally:
                config.open_github_updates_in_browser = old_gh_pref
        finally:
            win.destroy()


def test_main_window_launch_target_selection(sync_background) -> None:
    from dunamodmanager.core.plugins.models import LaunchTarget

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    mock_plugin = MagicMock()
    mock_plugin.domain_name = "test_game"
    mock_plugin.game_id = "test_game"
    mock_plugin.display_name = "test_game"
    mock_plugin.active_launch_target = None
    mock_plugin.get_effective_launch_targets.return_value = [
        LaunchTarget(id="loader", name="Custom Loader", runner="proton", executable="loader.exe"),
        LaunchTarget(id="vanilla", name="Steam Vanilla", runner="steam"),
    ]
    sync_background("dunamodmanager.gui.controllers.game_launcher.run_in_background")

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.game_launcher.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.gui.controllers.game_launcher.plugin_registry.save_plugin"
        ) as mock_save,
    ):
        win = MainWindow()
        try:
            param = GLib.Variant("(ss)", ("test_game", "loader"))
            act = win.lookup_action("select_launch_target")
            assert act is not None
            act.activate(param)

            assert mock_plugin.active_launch_target == "loader"
            mock_save.assert_called_once_with(mock_plugin)
        finally:
            win.destroy()


def test_main_window_launch_with_target(sync_background) -> None:
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    mock_plugin = MagicMock()
    mock_plugin.domain_name = "test_game"
    mock_plugin.game_id = "test_game"
    mock_plugin.proxy_overrides = []
    sync_background("dunamodmanager.gui.controllers.game_launcher.run_in_background")

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.game_launcher.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
    ):
        win = MainWindow()
        try:
            param = GLib.Variant("(ss)", ("test_game", "vanilla"))
            act = win.lookup_action("launch_game_with_target")
            assert act is not None
            act.activate(param)
            mock_manager.launch_game.assert_called_once_with(
                "test_game", target_id="vanilla", cancel_event=ANY
            )
        finally:
            win.destroy()


def test_troubleshooting_stage0_launch_vanilla() -> None:
    from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

    mock_manager = MagicMock()
    mock_parent = MagicMock()
    mock_parent.game_launcher = MagicMock()

    pane = TroubleshootingPane(manager=mock_manager, parent_window=mock_parent)
    pane.active_game_id = "test_game"

    pane._on_launch_game(target_id="vanilla")
    mock_parent.game_launcher.launch_game.assert_called_once_with("test_game", target_id="vanilla")


def test_game_config_view_launch_method_and_target() -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import LaunchTarget
    from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView

    plugin = BaseGamePlugin(
        game_id="testgame",
        domain_name="testgame",
        display_name="test_game",
        launch_method="proton",
        active_launch_target="loader",
        launch_targets=[
            LaunchTarget(
                id="loader", name="Script Loader", runner="proton", executable="loader.exe"
            ),
            LaunchTarget(id="vanilla", name="Vanilla", runner="steam"),
        ],
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(plugin)
        assert view.launch_method_row.get_selected() == 1
        assert view.launch_target_row.get_selected() == 1
        assert view.pref_exe_row.get_visible() is False

        view.launch_target_row.set_selected(0)
        assert view.pref_exe_row.get_visible() is True
    finally:
        view.dispose()


def test_rebuild_launch_target_menu_and_context_menu() -> None:
    from dunamodmanager.core.plugins.models import LaunchTarget
    from dunamodmanager.gui.menus.game_context_menu import build_game_context_menu
    from dunamodmanager.gui.profiles_dialog import ProfilesDialog

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []

    plugin = create_test_plugin(
        deployment_root=None,
        game_id="test_game",
        domain_name="test_game",
        display_name="test_game",
        active_launch_target="loader",
        steam_app_id="12345",
        launch_targets=[
            LaunchTarget(
                id="loader", name="Custom Loader", runner="proton", executable="loader.exe"
            ),
            LaunchTarget(id="vanilla", name="Steam Vanilla", runner="steam"),
        ],
    )
    plugin_registry.register(plugin)
    config.state.set_active_game_id("test_game", auto_save=False)

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            win._rebuild_launch_target_menu("test_game")
            menu = win.launch_game_btn.get_menu_model()
            assert menu is not None
            assert menu.get_n_items() >= 2

            popover = build_game_context_menu(
                win, "test_game", parent_widget=win.game_switcher_pane
            )
            try:
                model = popover.get_menu_model()
                assert model is not None
                entry_type = GLib.VariantType.new("s")
                delete_action = "win.delete_game_profile_target"
                targets = []
                for index in range(model.get_n_items()):
                    section = model.get_item_link(index, "section")
                    assert section is not None
                    for item in range(section.get_n_items()):
                        action = section.get_item_attribute_value(item, "action", entry_type)
                        if action is not None and action.get_string() == delete_action:
                            targets.append(
                                section.get_item_attribute_value(item, "target", entry_type)
                            )

                assert len(targets) == 1
                assert targets[0].get_string() == "test_game"
                config.state.set_active_game_id("other_game", auto_save=False)
                with patch.object(ProfilesDialog, "open") as open_profiles:
                    assert popover.activate_action("win.manage_game_profiles", targets[0])
                assert open_profiles.call_args.kwargs["game_name"] == "test_game"
                current_page = win.stack.get_visible_child_name()
                with patch.object(
                    win.game_switcher_pane.game_config_view, "confirm_delete_profile"
                ) as confirm:
                    assert popover.activate_action(delete_action, targets[0])
                confirm.assert_called_once_with(plugin)
                assert win.stack.get_visible_child_name() == current_page
            finally:
                popover.unparent()
        finally:
            win.destroy()


def test_header_bar_declutter_and_sidebar_actions() -> None:
    """Verify header bar declutter with left overflow menu and sidebar actions."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["test_game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_active_profile.return_value = {"profile_id": "default", "name": "Default"}
    mock_manager.get_profiles.return_value = [{"profile_id": "default", "name": "Default"}]

    plugin = create_test_plugin(
        deployment_root=None,
        game_id="test_game",
        domain_name="test_game",
        display_name="test_game",
        active_launch_target="vanilla",
        steam_app_id="12345",
    )
    plugin_registry.register(plugin)
    config.state.set_active_game_id("test_game", auto_save=False)

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            # 1. Header Bar Left-most Overflow Menu
            assert hasattr(win, "modlist_options_btn")
            assert win.modlist_options_btn is not None
            menu = win.modlist_options_btn.get_menu_model()
            assert menu is not None
            assert menu.get_n_items() == 3

            # 2. Window Actions Registered
            assert win.lookup_action("refresh_modlist") is not None
            assert win.lookup_action("check_updates") is not None
            assert win.lookup_action("sync_all_requirements") is not None

            # 3. Sidebar contains Launch Game and Profile Switcher widgets
            assert hasattr(win, "launch_game_btn")
            assert hasattr(win, "profile_btn")
            assert win.launch_game_btn.get_parent() is not None
            assert win.profile_btn.get_parent() is not None
            from tests.async_helpers import wait_until

            wait_until(lambda: "Default" in (win.profile_btn.get_tooltip_text() or ""))

            # 4. Re-refreshing sidebar correctly preserves and re-parents the widgets
            win.library_pane.refresh_game_list()
            assert win.launch_game_btn.get_parent() is not None
            assert win.profile_btn.get_parent() is not None
        finally:
            win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture(autouse=True)
def provider_dialog_workers(monkeypatch):
    from dunamodmanager.gui.controllers import update_checker
    from dunamodmanager.gui.controllers.mod_actions import ingestion
    from dunamodmanager.gui.dialogs import provider_mod_dialog

    monkeypatch.setattr(ingestion, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(update_checker, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        update_checker.UpdateCheckController,
        "check_for_dmm_updates_async",
        lambda *args, **kwargs: None,
    )


def test_open_game_storefront_actions(tmp_path: Path) -> None:
    """open_game_nexus and open_game_thunderstore dispatch plugin storefront URLs."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    game_dir = tmp_path / "game"
    game_dir.mkdir()
    both_plugin = BaseGamePlugin(
        game_id="both_sf_game",
        domain_name="both_sf_game",
        display_name="Both Storefronts",
        deployment_root=game_dir,
        domains={"nexus": "nexus_slug", "thunderstore": "ts-slug"},
    )
    ts_only_plugin = BaseGamePlugin(
        game_id="ts_only_game",
        domain_name="ts_only_game",
        display_name="TS Only",
        deployment_root=game_dir,
        domains={"thunderstore": "ts-only-slug"},
    )
    plugin_registry.register(both_plugin)
    plugin_registry.register(ts_only_plugin)

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["both_sf_game", "ts_only_game"]
    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.controllers.game_launcher.open_url") as mock_open_url,
    ):
        win = MainWindow()
        try:
            win.on_open_game_nexus(None, GLib.Variant.new_string("both_sf_game"))
            mock_open_url.assert_called_once_with("https://www.nexusmods.com/nexus_slug")

            mock_open_url.reset_mock()
            win.on_open_game_thunderstore(None, GLib.Variant.new_string("both_sf_game"))
            mock_open_url.assert_called_once_with("https://thunderstore.io/c/ts-slug/")

            # Thunderstore-only plugin must not open Nexus
            mock_open_url.reset_mock()
            win.on_open_game_nexus(None, GLib.Variant.new_string("ts_only_game"))
            mock_open_url.assert_not_called()

            # Unregistered game falls back to get_game_domain for Nexus
            win.on_open_game_nexus(None, GLib.Variant.new_string("unregistered_game"))
            mock_open_url.assert_called_once_with("https://www.nexusmods.com/unregistered_game")
        finally:
            win.destroy()


@pytest.mark.parametrize(
    ("domains", "expect_nexus", "expect_ts", "expected_nexus_url", "expected_ts_url"),
    [
        (
            {"nexus": "nexus_slug"},
            True,
            False,
            "https://www.nexusmods.com/nexus_slug",
            None,
        ),
        (
            {"thunderstore": "ts-slug"},
            False,
            True,
            None,
            "https://thunderstore.io/c/ts-slug/",
        ),
        (
            {"nexus": "nexus_slug", "thunderstore": "ts-slug"},
            True,
            True,
            "https://www.nexusmods.com/nexus_slug",
            "https://thunderstore.io/c/ts-slug/",
        ),
        (
            {},
            True,
            True,
            "https://www.nexusmods.com/games?keyword=Test+Storefront+Game",
            "https://thunderstore.io/communities/?q=Test+Storefront+Game",
        ),
    ],
)
def test_empty_state_storefront_buttons(
    tmp_path: Path,
    domains: dict[str, str | None],
    expect_nexus: bool,
    expect_ts: bool,
    expected_nexus_url: str | None,
    expected_ts_url: str | None,
) -> None:
    """Empty library state renders storefront browse or lookup buttons matching domains."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    game_dir = tmp_path / "empty_game"
    game_dir.mkdir()
    plugin = BaseGamePlugin(
        game_id="empty_sf_game",
        domain_name="empty_sf_game",
        display_name="Test Storefront Game",
        deployment_root=game_dir,
        domains=domains,
    )
    plugin_registry.register(plugin)

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["empty_sf_game"]
    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.main_window.open_url") as mock_open_url,
    ):
        win = MainWindow()
        try:
            win._update_empty_status_page("empty_sf_game")
            assert (win.empty_nexus_btn is not None) is expect_nexus
            assert (win.empty_thunderstore_btn is not None) is expect_ts

            if expect_nexus:
                assert win.empty_nexus_btn is not None
                mock_open_url.reset_mock()
                win.empty_nexus_btn.emit("clicked")
                mock_open_url.assert_called_once_with(expected_nexus_url)

            if expect_ts:
                assert win.empty_thunderstore_btn is not None
                mock_open_url.reset_mock()
                win.empty_thunderstore_btn.emit("clicked")
                mock_open_url.assert_called_once_with(expected_ts_url)
        finally:
            win.destroy()


def test_empty_state_refreshes_on_game_plugins_changed(tmp_path: Path) -> None:
    """Updating storefront domains for the active game refreshes empty-state buttons."""
    from dunamodmanager.core.events import GamePluginsChanged
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    game_dir = tmp_path / "refresh_empty_game"
    game_dir.mkdir()
    initial = BaseGamePlugin(
        game_id="refresh_sf_game",
        domain_name="refresh_sf_game",
        display_name="Refresh Storefront Game",
        deployment_root=game_dir,
        domains={"nexus": "initial_slug", "thunderstore": None},
    )
    plugin_registry.register(initial)

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["refresh_sf_game"]
    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch("dunamodmanager.gui.main_window.open_url") as mock_open_url,
    ):
        win = MainWindow()
        try:
            win.current_game = "refresh_sf_game"
            win._update_empty_status_page("refresh_sf_game")
            assert win.empty_nexus_btn is not None
            assert win.empty_thunderstore_btn is None

            updated = BaseGamePlugin(
                game_id="refresh_sf_game",
                domain_name="refresh_sf_game",
                display_name="Refresh Storefront Game",
                deployment_root=game_dir,
                domains={"nexus": None, "thunderstore": "updated-ts-slug"},
            )
            plugin_registry.register(updated)
            win._on_game_plugins_changed(GamePluginsChanged(domain_name="refresh_sf_game"))

            assert win.empty_nexus_btn is None
            assert win.empty_thunderstore_btn is not None
            win.empty_thunderstore_btn.emit("clicked")
            mock_open_url.assert_called_once_with("https://thunderstore.io/c/updated-ts-slug/")
        finally:
            win.destroy()


def test_language_switch_only_publishes_latest_preload(monkeypatch, tmp_path):
    from dunamodmanager.core import i18n
    from dunamodmanager.core.config import config
    from dunamodmanager.gui.window.action_handlers import MainWindowActionsMixin

    monkeypatch.setattr(i18n, "_default_manager", i18n.I18nManager(tmp_path))
    monkeypatch.setattr(config, "locale", "en-US")
    saved = []
    monkeypatch.setattr(config, "save_settings", lambda: saved.append(config.locale) or True)
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.utils.async_helpers.run_in_background",
        lambda task, success, error: pending.append((task, success)),
    )
    window = MagicMock(_language_generation=0)
    window.get_mounted_pane.side_effect = lambda name: {
        "troubleshoot": window.troubleshoot_pane,
        "modding_tools": window._modding_tools_pane,
    }.get(name)
    action = MagicMock()
    for code in ("de-DE", "fr-FR"):
        MainWindowActionsMixin.on_change_language(window, action, GLib.Variant.new_string(code))
    assert i18n.get_locale() == "en-US"
    for index in (1, 0, 0):
        task, success = pending.pop(index)
        success(task())
    assert i18n.get_locale() == config.locale == "fr-FR"
    assert saved == ["fr-FR"]
    action.set_state.assert_called_once()
    window.troubleshoot_pane.refresh_language.assert_called_once()


def test_language_saves_ignore_superseded_jobs(monkeypatch):
    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "locale", "en-US")
    saved = []
    monkeypatch.setattr(config, "save_settings", lambda: saved.append(config.locale) or True)
    first = config.prepare_locale_save("de-DE")
    second = config.prepare_locale_save("fr-FR")
    assert second()
    assert not first()
    assert config.locale == "fr-FR"
    assert saved == ["fr-FR"]
