"""Behavioral GUI tests for GameConfigView and GameSwitcherPane integration."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import gi
import pytest

from dunamodmanager.core.dev.archive_server import TINY_PNG
from dunamodmanager.core.downloader import GameDownloadInProgressError
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.assets import CoverTooLargeError
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentRule,
    DeployOrderConfig,
    LaunchTarget,
    ProxyOverrideRule,
    TargetRootConfig,
)
from dunamodmanager.core.services.game_removal import GameRemovalOptions
from tests.async_helpers import BackgroundTaskQueue, find_widgets, run_in_background_sync

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk  # noqa: E402

from dunamodmanager.gui.components.tag_chip import TagChip  # noqa: E402
from dunamodmanager.gui.game_switcher import game_config_view, game_config_widgets  # noqa: E402
from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView  # noqa: E402
from dunamodmanager.gui.game_switcher.pane import GameSwitcherPane  # noqa: E402

pytestmark = pytest.mark.gui


def _make_rich_plugin(tmp_path: Path) -> BaseGamePlugin:
    game_dir = tmp_path / "game_root"
    game_dir.mkdir(exist_ok=True)
    log_dir = game_dir / "Logs"
    log_dir.mkdir(exist_ok=True)
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test & <Game>",
        deployment_root=game_dir,
        staging_root=tmp_path / "custom_staging",
        exe_names=["bin/game.exe", "bin/game_dx11.exe"],
        preferred_exe="bin/game_dx11.exe",
        launch_method="proton",
        steam_app_id="123456",
        domains={"nexus": "test_game", "thunderstore": "test-community"},
        launch_targets=[
            LaunchTarget(id="vanilla", name="Test Game (Steam)", runner="steam", default=True),
            LaunchTarget(
                id="skip_launcher",
                name="Test Game (Skip Launcher)",
                runner="proton",
                executable="bin/game.exe",
            ),
        ],
        target_roots={
            "game_root": TargetRootConfig(id="game_root", label="Game Directory", default=True),
            "appdata_mods": TargetRootConfig(
                id="appdata_mods",
                label="User Mods Dir",
                proton_path="%LOCALAPPDATA%/Studio/TestGame/Mods",
            ),
        },
        deployment_rules=[
            DeploymentRule(
                pattern="*.pak",
                strategy="hardlink",
                fallback="symlink",
                target_root="appdata_mods",
            ),
            DeploymentRule(
                pattern="bin/NativeMods/**",
                strategy="hardlink",
                fallback="copy",
                target_root="game_root",
            ),
            DeploymentRule(pattern="readme.txt", strategy="ignore"),
            DeploymentRule(pattern="fomod/**", strategy="ignore"),
        ],
        allowed_custom_folders=["Optional"],
        game_log_dirs=["Logs", "MissingLogs"],
        mod_log_dirs=["ModLogs"],
        deploy_order=DeployOrderConfig(enabled=True, strategy="lsx_manifest", rule="last_wins"),
        proxy_overrides=[
            ProxyOverrideRule(
                id="extender",
                name="Script Extender",
                target_dll="dwrite",
            )
        ],
    )


def test_game_icon_picker_rejects_bad_file_and_saves_then_resets_local_icon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _make_rich_plugin(tmp_path)
    plugin.steam_app_id = None
    plugin.cover_url = "https://example.test/existing-cover.png"
    saved: list[BaseGamePlugin] = []
    chooser_result = tmp_path / "game_root" / "icon.png"
    chooser_result.write_bytes(b"invalid image")

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda _p, cb, *_: cb(None)
    )
    remote_download = MagicMock()
    monkeypatch.setattr(game_config_view, "save_remote_game_cover", remote_download)
    monkeypatch.setattr(
        game_config_view.plugin_registry, "find_plugin", lambda _d: saved[-1] if saved else plugin
    )
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "save_plugin",
        lambda p: saved.append(p) or (tmp_path / "game.yaml"),
    )
    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    monkeypatch.setattr(view, "_choose_artwork_file", lambda _title, picked: picked(chooser_result))

    try:
        view.setup_game(plugin)
        select_icon = next(
            button
            for button in find_widgets(view.game_icon_row, Gtk.Button)
            if button.get_label() == translate("ui.game_config.general.select_file_btn")
        )
        select_icon.emit("clicked")
        view.save_btn.emit("clicked")
        assert not saved
        assert view.is_dirty()
        assert view.banner.get_revealed()

        chooser_result.write_bytes(TINY_PNG)
        view.save_btn.emit("clicked")
        assert saved[-1].custom_icon_path == chooser_result.name
        assert saved[-1].cover_url == plugin.cover_url
        assert not view.is_dirty()

        view.reset_icon_btn.emit("clicked")
        view.save_btn.emit("clicked")
        assert len(saved) == 2
        assert saved[-1].custom_icon_path is None
        remote_download.assert_not_called()
    finally:
        view.dispose()


def test_game_config_view_tabs_a11y_and_preserves_target_root_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving GameConfigView must preserve deployment rule target_root and fallback metadata."""
    plugin = _make_rich_plugin(tmp_path)
    saved: list[BaseGamePlugin] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(game_config_view, "refresh_game_cover", lambda _p: None)
    monkeypatch.setattr(game_config_view.plugin_registry, "find_plugin", lambda _d: plugin)
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "save_plugin",
        lambda p, **_kwargs: saved.append(p) or (tmp_path / "test_game.yaml"),
    )

    mock_window = MagicMock()
    view = GameConfigView(window=mock_window, manager=MagicMock())
    try:
        view.setup_game(plugin)

        # Verify all 3 tabs exist and are selectable
        for tab_name in ("general", "deployment", "advanced"):
            view.view_stack.set_visible_child_name(tab_name)
            assert view.view_stack.get_visible_child_name() == tab_name

        # Every symbolic icon-only button must carry a non-empty tooltip
        icon_buttons = [
            btn
            for btn in find_widgets(view, Gtk.Button)
            if isinstance(child := btn.get_child(), Gtk.Image)
            and (child.get_icon_name() or "").startswith("dmm-")
        ]
        assert len(icon_buttons) >= 10
        for btn in icon_buttons:
            tip = btn.get_tooltip_text()
            assert tip is not None and tip.strip() != ""

        # Plain-text title/subtitle safety for hostile characters (&, <, >)
        assert view.title_widget.get_title() == "Test & <Game>"
        assert "&amp;" not in (view.deployment_dir_row.get_subtitle() or "")
        assert view.staging_dir_row.get_subtitle() == str(tmp_path / "custom_staging")

        # Edit a pattern on Deployment tab and click Save
        pak_entries = [
            entry
            for entry in find_widgets(view.deployment_rules_group, Gtk.Entry)
            if entry.get_text() == "*.pak"
        ]
        assert len(pak_entries) == 1
        pak_entries[0].set_text("Mods/*.pak")
        assert view.is_dirty() is True

        view.save_btn.emit("clicked")
        assert len(saved) == 1
        persisted = saved[0]
        pak_rule = next(r for r in persisted.deployment_rules if r.pattern == "Mods/*.pak")
        assert pak_rule.target_root == "appdata_mods"
        assert pak_rule.strategy == "hardlink"
        assert pak_rule.fallback == "symlink"

        native_rule = next(
            r for r in persisted.deployment_rules if r.pattern == "bin/NativeMods/**"
        )
        assert native_rule.target_root == "game_root"
        assert native_rule.fallback == "copy"

        ignore_patterns = [r.pattern for r in persisted.deployment_rules if r.strategy == "ignore"]
        assert ignore_patterns == ["readme.txt", "fomod/**"]
        assert persisted.staging_root == tmp_path / "custom_staging"
        assert persisted.thunderstore_community == "test-community"
        assert view.is_dirty() is False

        # Log directories show folder-found vs folder-missing icons for existing vs absent dirs
        from dunamodmanager.gui import symbolic_icons as icons

        log_icons = [
            img.get_icon_name()
            for img in find_widgets(view.engine_logs_group, Gtk.Image)
            if img.get_visible()
            and img.get_icon_name() in (icons.FOLDER_FOUND, icons.FOLDER_MISSING)
        ]
        assert log_icons == [icons.FOLDER_FOUND, icons.FOLDER_MISSING]

        # Switching a rule strategy off hardlink toggles the fallback stack to 'none'
        fb_stacks = [
            stack
            for stack in find_widgets(view.deployment_rules_group, Gtk.Stack)
            if stack.get_child_by_name("dropdown") is not None
        ]
        assert fb_stacks
        assert fb_stacks[0].get_visible_child_name() == "dropdown"
        first_row_dropdowns = find_widgets(
            view.deployment_rules_group.tracked_rows[1], Gtk.DropDown
        )
        # Order: target_root, strategy, fallback
        first_row_dropdowns[1].set_selected(0)  # symlink
        assert fb_stacks[0].get_visible_child_name() == "none"
    finally:
        view.dispose()


def test_pattern_chips_group_add_deduplicate_and_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skip-deployment and custom-folder chip groups add, deduplicate, and remove items cleanly."""
    plugin = _make_rich_plugin(tmp_path)
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(plugin)

        chips = find_widgets(view.skip_patterns_group, TagChip)
        assert [c.tag_name for c in chips] == ["readme.txt", "fomod/**"]

        # Add a new pattern and attempt duplicate addition
        add_entry = find_widgets(view.skip_patterns_group, Gtk.Entry)[-1]
        add_entry.set_text("*.md")
        add_entry.emit("activate")
        assert [c.tag_name for c in find_widgets(view.skip_patterns_group, TagChip)] == [
            "readme.txt",
            "fomod/**",
            "*.md",
        ]
        assert view.is_dirty() is True

        add_entry = find_widgets(view.skip_patterns_group, Gtk.Entry)[-1]
        add_entry.set_text("*.md")
        add_entry.emit("activate")
        assert [c.tag_name for c in find_widgets(view.skip_patterns_group, TagChip)] == [
            "readme.txt",
            "fomod/**",
            "*.md",
        ]

        # Remove the first chip via its remove callback
        first_chip = find_widgets(view.skip_patterns_group, TagChip)[0]
        first_chip._on_remove_clicked(MagicMock())
        assert [c.tag_name for c in find_widgets(view.skip_patterns_group, TagChip)] == [
            "fomod/**",
            "*.md",
        ]
    finally:
        view.dispose()


def test_unsaved_changes_prompt_on_back_supports_cancel_discard_and_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Back button closes immediately when clean, or prompts Cancel/Discard/Save when dirty."""
    plugin = _make_rich_plugin(tmp_path)
    closed_calls: list[bool] = []
    saved: list[BaseGamePlugin] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(game_config_view, "refresh_game_cover", lambda _p: None)
    monkeypatch.setattr(game_config_view.plugin_registry, "find_plugin", lambda _d: plugin)
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "save_plugin",
        lambda p, **_kwargs: saved.append(p) or (tmp_path / "test_game.yaml"),
    )

    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    view = GameConfigView(
        window=MagicMock(),
        manager=MagicMock(),
        on_close_cb=lambda: closed_calls.append(True),
    )
    try:
        view.setup_game(plugin)

        # Clean close requires no prompt
        assert view.request_close() is True
        assert closed_calls == [True]
        assert dialogs == []

        # Dirty edit blocks and prompts with safe cancel defaults
        view.setup_game(plugin)
        closed_calls.clear()
        view.steam_id_row.set_text("999999")
        assert view.is_dirty() is True
        assert view.request_close() is False
        assert len(dialogs) == 1
        assert dialogs[0].get_default_response() == "cancel"
        assert dialogs[0].get_close_response() == "cancel"

        # Cancel keeps view open
        dialogs[0].emit("response", "cancel")
        assert closed_calls == []
        assert saved == []

        # Discard closes without saving
        assert view.request_close() is False
        dialogs[1].emit("response", "discard")
        assert closed_calls == [True]
        assert saved == []

        # Save persists and closes
        view.setup_game(plugin)
        closed_calls.clear()
        view.steam_id_row.set_text("777777")
        assert view.request_close() is False
        dialogs[2].emit("response", "save")
        assert len(saved) == 1
        assert saved[0].steam_app_id == "777777"
        assert closed_calls == [True]
    finally:
        view.dispose()


def test_staged_deployment_root_triggers_secondary_staging_and_scan_only_on_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing Game Directory stages in memory and runs secondary-staging + scan only on Save."""
    plugin = _make_rich_plugin(tmp_path)
    plugin.dismissed_secondary_staging = True
    new_game_dir = tmp_path / "new_game_root"
    new_game_dir.mkdir()
    saved: list[BaseGamePlugin] = []
    staging_calls: list[tuple[Any, Any, Path]] = []
    scan_calls: list[tuple[str, Path]] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(game_config_view, "refresh_game_cover", lambda _p: None)
    monkeypatch.setattr(game_config_view.plugin_registry, "find_plugin", lambda _d: plugin)
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "save_plugin",
        lambda p, **_kwargs: saved.append(p) or (tmp_path / "test_game.yaml"),
    )

    def _fake_check_staging(
        parent_window: Any, plugin: BaseGamePlugin, game_path: Path, on_complete: Any = None
    ) -> None:
        staging_calls.append((parent_window, plugin, game_path))
        if on_complete:
            on_complete()

    monkeypatch.setattr(game_config_view, "check_and_prompt_secondary_staging", _fake_check_staging)
    monkeypatch.setattr(
        game_config_view,
        "trigger_game_scan",
        lambda _win, _mgr, gid, path: scan_calls.append((gid, path)),
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(plugin)

        # Stage a new directory directly as the picker completion does
        view._draft_deployment_root = new_game_dir
        view._refresh_directory_rows()
        view._on_field_changed()

        # Nothing written or scanned before clicking Save
        assert saved == []
        assert staging_calls == []
        assert scan_calls == []
        assert view.is_dirty() is True

        view.save_btn.emit("clicked")
        assert len(saved) == 1
        assert saved[0].deployment_root == new_game_dir
        assert saved[0].dismissed_secondary_staging is False
        assert len(staging_calls) == 1
        assert staging_calls[0][2] == new_game_dir
        assert scan_calls == [("test_game", new_game_dir)]
    finally:
        view.dispose()


@pytest.mark.parametrize("oversized", [False, True])
def test_remote_cover_save_confirms_after_preview_or_reports_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, oversized: bool
) -> None:
    """Saving a remote cover URL confirms after preview load or reports CoverTooLargeError."""
    plugin = BaseGamePlugin.generic("Test Game", "test_game")
    toasts: list[str] = []
    window = MagicMock()
    window.show_toast.side_effect = lambda msg: toasts.append(msg)

    textures = MagicMock()
    save_cover = MagicMock(side_effect=CoverTooLargeError if oversized else None)

    monkeypatch.setattr(game_config_view.texture_cache, "load_game_cover_async", textures)
    monkeypatch.setattr(game_config_view, "save_remote_game_cover", save_cover)
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_view.plugin_registry, "find_plugin", lambda _d: plugin)

    view = GameConfigView(window=window, manager=MagicMock())
    try:
        view.setup_game(plugin)
        textures.reset_mock()

        view.cover_source_row.set_selected(1)
        view.cover_url_row.set_text("https://example.test/cover.png")
        queue = BackgroundTaskQueue()
        with monkeypatch.context() as scoped:
            scoped.setattr(game_config_view, "run_in_background", queue)
            view.save_btn.emit("clicked")

        assert not view.save_btn.get_sensitive()
        assert toasts == []
        assert len(queue) == 1
        queue.run_next()

        assert save_cover.call_args.args[0].cover_url == "https://example.test/cover.png"
        if oversized:
            textures.assert_not_called()
            expected = translate("ui.game_config.general.cover_url_too_large", limit=10)
            assert toasts == [expected]
            assert view.banner.get_revealed() is True
        else:
            assert toasts == []
            texture = Gdk.MemoryTexture.new(
                1, 1, Gdk.MemoryFormat.R8G8B8A8, GLib.Bytes.new(b"\xff" * 4), 4
            )
            textures.call_args.args[1](texture)
            assert any(
                pic.get_paintable() == texture
                for pic in find_widgets(view.cover_preview_box, Gtk.Picture)
            )
            assert toasts == [translate("ui.game_config.saved_toast", name=plugin.display_name)]
        assert view.save_btn.get_sensitive()
    finally:
        view.dispose()


def test_reset_to_bundled_defaults_preserves_directories_and_delete_requires_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resetting bundled defaults keeps game/staging dirs; deleting requires confirmation."""
    plugin = _make_rich_plugin(tmp_path)
    bundled_raw = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test & <Game>",
        launch_method="steam",
        deployment_rules=[DeploymentRule(pattern="Data/**", strategy="symlink")],
    ).to_dict()

    saved: list[BaseGamePlugin] = []
    on_deleted_cb_calls: list[str] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )
    monkeypatch.setattr(
        game_config_view.plugin_registry.overlay_loader,
        "load_bundled_raw",
        lambda _d: bundled_raw,
    )
    monkeypatch.setattr(
        game_config_view.plugin_registry.overlay_loader,
        "load_user_overlay_raw",
        lambda _d: {"launch_method": "proton"},
    )
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "save_plugin",
        lambda p, **_kwargs: saved.append(p) or (tmp_path / "test_game.yaml"),
    )
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "find_plugin",
        lambda _d: saved[-1] if saved else plugin,
    )
    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    manager = MagicMock()
    view = GameConfigView(
        window=MagicMock(),
        manager=manager,
        on_deleted_cb=lambda d: on_deleted_cb_calls.append(d),
    )
    try:
        view.setup_game(plugin)
        assert view._is_bundled is True
        assert view._has_user_overrides is True

        # Reset to bundled defaults preserves deployment_root & staging_root
        view._confirm_reset_defaults()
        assert len(dialogs) == 1
        assert dialogs[0].get_default_response() == "cancel"
        dialogs[0].emit("response", "reset")

        assert len(saved) == 1
        restored = saved[0]
        assert restored.launch_method == "steam"
        assert restored.deployment_root == plugin.deployment_root
        assert restored.staging_root == plugin.staging_root
        assert [r.pattern for r in restored.deployment_rules] == ["Data/**"]

        # Delete profile requires confirmation
        view.confirm_delete_profile()
        assert len(dialogs) == 2
        assert dialogs[1].get_default_response() == "cancel"
        dialogs[1].emit("response", "cancel")
        manager.remove_game.assert_not_called()

        view.confirm_delete_profile()
        dialogs[2].emit("response", "continue")
        dialogs[3].emit("response", "cancel")
        manager.remove_game.assert_not_called()

        view.confirm_delete_profile()
        options = find_widgets(dialogs[4].get_extra_child(), Gtk.CheckButton)
        assert len(options) == 3
        assert not any(option.get_active() for option in options)
        options[1].set_active(True)
        dialogs[4].emit("response", "continue")
        dialogs[5].emit("response", "prune")
        manager.remove_game.assert_called_once_with(
            "test_game", GameRemovalOptions(downloads=True, prune_database=True)
        )
        assert on_deleted_cb_calls == ["test_game"]
    finally:
        view.dispose()


def test_game_switcher_pane_slide_navigation_and_return_to_mods(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Clicking GameCard config button or opening with return_to_view transitions cleanly."""
    plugin = _make_rich_plugin(tmp_path)
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )

    mock_window = MagicMock()
    mock_window.manager.get_known_games.return_value = ["test_game"]
    mock_window.manager.db.get_game_loadout_metrics.return_value = {
        "total_mods": 0,
        "enabled_mods": 0,
    }

    with (
        patch(
            "dunamodmanager.gui.game_switcher.pane.run_in_background",
            side_effect=run_in_background_sync,
        ),
        patch(
            "dunamodmanager.gui.game_switcher.pane.plugin_registry.find_plugin",
            return_value=plugin,
        ),
        patch(
            "dunamodmanager.gui.game_switcher.pane.plugin_registry.get_plugin",
            return_value=plugin,
        ),
        patch(
            "dunamodmanager.gui.game_switcher.pane.texture_cache.load_game_cover_async",
            lambda *a, **k: None,
        ),
    ):
        pane = GameSwitcherPane(mock_window)
        try:
            pane.reload()
            assert len(pane._cards) == 1
            assert pane.main_stack.get_visible_child_name() == "grid"

            # Clicking card config button opens config subview without selecting mods
            pane._cards[0].config_btn.emit("clicked")
            assert pane.main_stack.get_visible_child_name() == "config"
            mock_window.switch_to_mods.assert_not_called()

            # Back returns to grid
            pane.game_config_view.back_btn.emit("clicked")
            assert pane.main_stack.get_visible_child_name() == "grid"
            mock_window.switch_to_mods.assert_not_called()

            # Opening from mods list returns back to mods list on Back
            pane.open_game_config("test_game", return_to_view="list")
            assert pane.main_stack.get_visible_child_name() == "config"
            pane.game_config_view.back_btn.emit("clicked")
            assert pane.main_stack.get_visible_child_name() == "grid"
            mock_window.switch_to_mods.assert_called_once()
        finally:
            pane._on_destroy()


def test_delete_profile_reports_incomplete_cleanup_and_clears_loaded_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Completed removal clears game_domain after callback and warns if cleanup was incomplete."""
    plugin = _make_rich_plugin(tmp_path)
    toasts: list[str] = []
    domains_at_cb: list[str | None] = []
    window = MagicMock()
    window.show_toast.side_effect = lambda msg: toasts.append(msg)

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )
    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    manager = MagicMock()
    manager.remove_game.return_value = False
    view = GameConfigView(
        window=window,
        manager=manager,
        on_deleted_cb=lambda _d: domains_at_cb.append(view.game_domain),
    )
    try:
        view.setup_game(plugin)
        assert view.game_domain == "test_game"

        view.confirm_delete_profile()
        options = find_widgets(dialogs[0].get_extra_child(), Gtk.CheckButton)
        options[0].set_active(True)
        dialogs[0].emit("response", "continue")

        assert len(dialogs) == 2
        assert translate("ui.game_config.delete_staging") in dialogs[1].get_body()
        assert dialogs[1].get_response_label("keep") == translate(
            "ui.game_config.delete_database_keep"
        )
        assert dialogs[1].get_response_label("prune") == translate(
            "ui.game_config.delete_database_prune"
        )
        dialogs[1].emit("response", "keep")

        assert domains_at_cb == ["test_game"]
        assert view.game_domain is None
        assert view.removing_profile is False
        assert view.save_btn.get_sensitive() is True
        expected_msg = translate(
            "ui.game_config.delete_cleanup_incomplete", name=plugin.display_name
        )
        assert toasts == [expected_msg]
        window.start_batch_task.assert_called_once()
        window.finish_batch_task.assert_called_once_with(
            "remove-game:test_game", expected_msg, success=False
        )
    finally:
        view.dispose()


@pytest.mark.parametrize(
    ("error_factory", "expected_key"),
    [
        (lambda: GameDownloadInProgressError("busy"), "ui.game_config.delete_downloads_busy"),
        (lambda: OSError("disk error"), "ui.game_config.delete_failed_toast"),
    ],
)
def test_delete_profile_error_recovers_ui_state_and_surfaces_toast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_factory: Any,
    expected_key: str,
) -> None:
    """Download-in-progress and generic removal errors restore controls and report toasts."""
    plugin = _make_rich_plugin(tmp_path)
    toasts: list[str] = []
    window = MagicMock()
    window.show_toast.side_effect = lambda msg: toasts.append(msg)

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )

    manager = MagicMock()
    manager.remove_game.side_effect = error_factory()
    view = GameConfigView(window=window, manager=manager)
    try:
        view.setup_game(plugin)
        queue = BackgroundTaskQueue()
        with monkeypatch.context() as scoped:
            scoped.setattr(game_config_view, "run_in_background", queue)
            view._execute_delete_profile(plugin, GameRemovalOptions())

        assert view.removing_profile is True
        assert view.save_btn.get_sensitive() is False
        assert view._act_delete_profile.get_enabled() is False

        assert len(queue) == 1
        queue.run_next()

        assert view.removing_profile is False
        assert view.save_btn.get_sensitive() is True
        assert view._act_delete_profile.get_enabled() is True
        assert view.game_domain == "test_game"
        expected_msg = translate(expected_key, name=plugin.display_name)
        assert toasts == [expected_msg]
        window.finish_batch_task.assert_called_once_with(
            "remove-game:test_game", expected_msg, success=False
        )
    finally:
        view.dispose()


def test_delete_other_plugin_keeps_loaded_game_form_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deleting a non-loaded plugin from the grid must not invalidate the open form."""
    loaded_plugin = _make_rich_plugin(tmp_path)
    other_plugin = BaseGamePlugin.generic("Other Game", "other_game")
    deleted_domains: list[str] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )
    dialogs: list[Adw.AlertDialog] = []
    real_new = Adw.AlertDialog.new
    monkeypatch.setattr(
        Adw.AlertDialog, "new", lambda h, b: dialogs.append(d := real_new(h, b)) or d
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda _self, _parent=None: None)

    manager = MagicMock()
    manager.remove_game.return_value = True
    view = GameConfigView(
        window=MagicMock(),
        manager=manager,
        on_deleted_cb=lambda d: deleted_domains.append(d),
    )
    try:
        view.setup_game(loaded_plugin)
        view.steam_id_row.set_text("888888")
        gen_before = view._generation
        assert view.is_dirty() is True

        view.confirm_delete_profile(other_plugin)
        dialogs[0].emit("response", "continue")
        dialogs[1].emit("response", "keep")

        assert deleted_domains == ["other_game"]
        assert view.game_domain == "test_game"
        assert view._generation == gen_before
        assert view.is_dirty() is True
    finally:
        view.dispose()


def test_game_config_view_edits_and_clears_storefront_domains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GameConfigView loads, edits, and clears both Nexus and Thunderstore domain slugs."""
    Adw.init()
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(game_config_view, "refresh_game_cover", lambda _p: None)

    plugin = _make_rich_plugin(tmp_path)
    saved: list[BaseGamePlugin] = []

    with (
        patch.object(
            game_config_view.plugin_registry,
            "find_plugin",
            side_effect=lambda _d: saved[-1] if saved else plugin,
        ),
        patch.object(
            game_config_view.plugin_registry,
            "save_plugin",
            side_effect=lambda p: saved.append(p) or (tmp_path / "test_game.yaml"),
        ),
    ):
        view = GameConfigView(window=MagicMock(), manager=MagicMock())
        try:
            view.setup_game(plugin)
            assert view.nexus_domain_row.get_text() == "test_game"
            assert view.thunderstore_row.get_text() == "test-community"
            assert view.is_dirty() is False

            # Update both storefronts
            view.nexus_domain_row.set_text("updated_nexus_slug")
            view.thunderstore_row.set_text("updated-ts-slug")
            assert view.is_dirty() is True

            view.save_btn.emit("clicked")
            assert len(saved) == 1
            assert saved[-1].nexus_domain == "updated_nexus_slug"
            assert saved[-1].thunderstore_community == "updated-ts-slug"
            assert saved[-1].domains["nexus"] == "updated_nexus_slug"
            assert saved[-1].domains["thunderstore"] == "updated-ts-slug"
            assert view.is_dirty() is False

            # Clear Nexus domain to None while keeping Thunderstore
            view.nexus_domain_row.set_text("   ")
            assert view.is_dirty() is True

            view.save_btn.emit("clicked")
            assert len(saved) == 2
            assert saved[-1].nexus_domain is None
            assert saved[-1].domains["nexus"] is None
            assert saved[-1].thunderstore_community == "updated-ts-slug"
            assert view.is_dirty() is False
        finally:
            view.dispose()


def test_saving_custom_game_preserves_ignore_rule_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ignore and skip patterns stay ahead of broad deployment rules after saving."""
    from dunamodmanager.core.plugins.strategies import IgnoreStrategy

    plugin = BaseGamePlugin(
        game_id="sample_custom",
        domain_name="sample_custom",
        display_name="Sample Custom",
        deployment_root=tmp_path / "game",
        deployment_rules=[
            DeploymentRule(pattern="fomod/**", strategy="ignore"),
            DeploymentRule(pattern="*.txt", strategy="ignore"),
            DeploymentRule(pattern="Data/readme.md", strategy="ignore"),
            DeploymentRule(pattern="Data/**", strategy="copy"),
            DeploymentRule(pattern="**", strategy="hardlink", fallback="symlink"),
        ],
    )
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(plugin)
        collected = view._collect_plugin(plugin)
        assert isinstance(
            collected.get_deployment_strategy(Path("fomod/ModuleConfig.xml")), IgnoreStrategy
        )
        assert isinstance(collected.get_deployment_strategy(Path("README.txt")), IgnoreStrategy)
        assert isinstance(collected.get_deployment_strategy(Path("Data/readme.md")), IgnoreStrategy)
        assert not isinstance(
            collected.get_deployment_strategy(Path("Data/mod.pak")), IgnoreStrategy
        )
    finally:
        view.dispose()


def test_saving_game_keeps_catch_all_ignore_rule_after_deployment_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catch-all ignore rules stay after deployment rules so matching files still deploy."""
    from dunamodmanager.core.plugins.strategies import IgnoreStrategy

    plugin = BaseGamePlugin(
        game_id="sample_allowlist",
        domain_name="sample_allowlist",
        display_name="Sample Allowlist",
        deployment_root=tmp_path / "game",
        deployment_rules=[
            DeploymentRule(pattern="Content/Scripts/**", strategy="hardlink", fallback="copy"),
            DeploymentRule(pattern="manifest.json", strategy="ignore"),
            DeploymentRule(pattern="*.md", strategy="ignore"),
            DeploymentRule(pattern="**", strategy="ignore"),
        ],
    )
    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(plugin)
        collected = view._collect_plugin(plugin)
        assert not isinstance(
            collected.get_deployment_strategy(Path("Content/Scripts/Sample.lua")), IgnoreStrategy
        )
        assert isinstance(collected.get_deployment_strategy(Path("manifest.json")), IgnoreStrategy)
        assert isinstance(collected.get_deployment_strategy(Path("README.md")), IgnoreStrategy)
        assert isinstance(
            collected.get_deployment_strategy(Path("Other/extra.bin")), IgnoreStrategy
        )
        assert collected.deployment_rules[-1].pattern == "**"
        assert collected.deployment_rules[-1].strategy == "ignore"
    finally:
        view.dispose()


def test_open_yaml_reveals_corrupt_overlay_without_saving_and_keeps_banner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open YAML reveals an existing corrupt overlay directly and preserves its bytes."""
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader

    bundled_dir = tmp_path / "bundled"
    user_dir = tmp_path / "user"
    bundled_game = bundled_dir / "ctrlgame"
    bundled_game.mkdir(parents=True)
    (bundled_game / "game.yaml").write_text(
        "game_id: ctrlgame\ndomain_name: ctrlgame\ndisplay_name: Ctrl Game\n",
        encoding="utf-8",
    )
    user_dir.mkdir(parents=True)
    corrupt_file = user_dir / "ctrlgame.yaml"
    corrupt_text = "deployment_root: [broken\n"
    corrupt_file.write_text(corrupt_text, encoding="utf-8")

    loader = PluginOverlayLoader(bundled_dir=bundled_dir, user_dir=user_dir)
    assert loader.load_user_overlay_raw("ctrlgame") is None
    revealed: list[Path] = []

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache, "load_game_cover_async", lambda *a, **k: None
    )
    monkeypatch.setattr(game_config_view.plugin_registry, "overlay_loader", loader)
    monkeypatch.setattr(
        game_config_view.plugin_registry,
        "find_plugin",
        lambda _d: BaseGamePlugin("ctrlgame", "ctrlgame", "Ctrl Game"),
    )
    monkeypatch.setattr(
        game_config_view,
        "reveal_in_file_manager",
        lambda path: revealed.append(path),
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_game(BaseGamePlugin("ctrlgame", "ctrlgame", "Ctrl Game"))
        assert view._overlay_error is not None
        assert view.banner.get_revealed() is True

        # Editing an unrelated field must not hide the corrupt-overlay banner
        view._on_field_changed()
        assert view.banner.get_revealed() is True

        view._on_open_yaml()
        assert revealed == [corrupt_file]
        assert corrupt_file.read_text(encoding="utf-8") == corrupt_text
    finally:
        view.dispose()


def test_has_active_game_mods_uses_real_db_candidates_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_has_active_game_mods queries DatabaseManager.get_local_file_candidates and fails closed."""
    from types import SimpleNamespace

    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.models.enums import ModStatus

    db = DatabaseManager(tmp_path / "test.db")
    monkeypatch.setattr(game_config_view.config, "staging_root", tmp_path / "staging")
    view = GameConfigView(window=MagicMock(), manager=SimpleNamespace(db=db))
    try:
        assert view._has_active_game_mods("test_game", tmp_path / "game") is False

        mod_uid = "00000000-0000-4000-8000-000000000042"
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
                "VALUES (?, ?, 'offsite', NULL)",
                (mod_uid, "test_game"),
            )
            conn.execute(
                "INSERT INTO local_files (game_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?)",
                ("test_game", mod_uid, "mod.zip", ModStatus.ENABLED),
            )
        assert view._has_active_game_mods("test_game", None) is True

        # Database query failures fail closed (return True)
        broken_view = GameConfigView(
            window=MagicMock(),
            manager=SimpleNamespace(
                db=SimpleNamespace(
                    get_local_file_candidates=lambda _d: (_ for _ in ()).throw(
                        RuntimeError("db locked")
                    )
                )
            ),
        )
        try:
            assert broken_view._has_active_game_mods("test_game", None) is True
        finally:
            broken_view.dispose()
    finally:
        view.dispose()
        db.close()


def test_game_config_view_create_mode_applies_template_live_and_saves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create mode populates deployment rules/transforms live when selecting a starter template."""
    from dunamodmanager.core.constants.starters import STARTER_TYPES

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    monkeypatch.setattr(game_config_view, "check_and_prompt_secondary_staging", lambda **_: None)

    game_dir = tmp_path / "Synthetic Custom Game"
    game_dir.mkdir()
    (game_dir / "synthetic.exe").touch()

    saved: list[BaseGamePlugin] = []
    created: list[BaseGamePlugin] = []
    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        with patch.object(
            game_config_view.plugin_registry,
            "save_plugin",
            side_effect=lambda p, **_: saved.append(p) or (tmp_path / f"{p.domain_name}.yaml"),
        ):
            view.setup_new_game(initial_path=game_dir, on_created_cb=created.append)

            assert view.new_game_group.get_visible() is True
            assert view.more_btn.get_visible() is False
            assert view.open_yaml_btn.get_sensitive() is False
            assert view.display_name_row.get_text() == "Synthetic Custom Game"
            assert view.domain_slug_row.get_text() == "syntheticcustomgame"
            assert view.save_btn.get_sensitive() is True

            # Switching starter template live-populates rules, transforms, and capabilities
            view.template_row.set_selected(STARTER_TYPES.index("unity-bepinex"))
            assert any(r["pattern"] == "BepInEx/**" for r in view._working_rules)
            assert len(view._working_transforms) >= 1

            # Reject reserved domain before persisting
            view.domain_slug_row.set_text("tools")
            view.save_btn.emit("clicked")
            assert saved == []
            assert view.banner.get_revealed() is True

            # Fix domain and save
            view.domain_slug_row.set_text("syntheticcustomgame")
            view.save_btn.emit("clicked")

            assert len(saved) == 1
            assert len(created) == 1
            assert saved[0].domain_name == "syntheticcustomgame"
            assert saved[0].deployment_root == game_dir
            assert saved[0].exe_names == ["synthetic.exe"]
            assert any(rule.pattern == "BepInEx/**" for rule in saved[0].deployment_rules)
            assert any(override.id == "bepinex" for override in saved[0].proxy_overrides)
            assert view.new_game_group.get_visible() is False
            assert view.more_btn.get_visible() is True
    finally:
        view.dispose()


def test_game_config_view_create_mode_auto_suggests_template_without_overwriting_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Async folder detection suggests a starter template unless the user already picked one."""
    from dunamodmanager.core.constants.starters import STARTER_TYPES

    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    unity_dir = tmp_path / "Synthetic Unity"
    (unity_dir / "Synthetic_Data").mkdir(parents=True)

    queue = BackgroundTaskQueue()
    monkeypatch.setattr(game_config_view, "run_in_background", queue)

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        view.setup_new_game(initial_path=unity_dir)
        assert view.save_btn.get_sensitive() is False
        queue.run_next()
        assert view.template_row.get_selected() == STARTER_TYPES.index("unity-bepinex")
        assert view.save_btn.get_sensitive() is True

        # Reset and pick a template before async detection finishes
        view.setup_new_game(initial_path=unity_dir)
        view.template_row.set_selected(STARTER_TYPES.index("unreal-engine"))
        queue.drain()
        assert view.template_row.get_selected() == STARTER_TYPES.index("unreal-engine")
    finally:
        view.dispose()


def test_game_config_view_create_mode_previews_local_steam_artwork_before_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create mode previews local Steam artwork and icon once Steam App ID is detected."""
    import base64

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)

    game_dir = tmp_path / "Synthetic Steam Game"
    game_dir.mkdir()
    cover_file = tmp_path / "library_hero.png"
    cover_file.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
        )
    )

    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path",
        lambda _: {"appid": "777888", "name": "Synthetic Steam Game"},
    )
    monkeypatch.setattr(
        game_config_view,
        "find_steam_app_artwork",
        lambda app_id, **_kwargs: cover_file if str(app_id) == "777888" else None,
    )

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        with patch.object(view._game_icon, "load") as icon_load:
            view.setup_new_game(initial_path=game_dir)

            preview_child = view.cover_preview_box.get_first_child()
            assert isinstance(preview_child, game_config_view._FixedCoverPicture)
            assert preview_child.get_paintable() is not None
            assert icon_load.call_count >= 1
            last_loaded_plugin = icon_load.call_args.args[0]
            assert last_loaded_plugin.steam_app_id == "777888"
            assert last_loaded_plugin.deployment_root == game_dir
    finally:
        view.dispose()


def test_game_config_view_create_mode_resubstitutes_domain_and_recovers_cover_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Domain edits refresh starter template placeholders and cover errors allow clean retry."""
    from dunamodmanager.core.constants.starters import STARTER_TYPES
    from dunamodmanager.core.plugins.assets import CoverDownloadError

    monkeypatch.setattr(game_config_view, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(game_config_widgets, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(
        game_config_view.texture_cache,
        "load_game_cover_async",
        lambda _p, cb, *_a, **_k: cb(None),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    monkeypatch.setattr(game_config_view, "check_and_prompt_secondary_staging", lambda **_: None)

    game_dir = tmp_path / "Synthetic Unreal"
    game_dir.mkdir()
    saved: list[BaseGamePlugin] = []

    view = GameConfigView(window=MagicMock(), manager=MagicMock())
    try:
        # 1. Opening with initial_path does not falsely mark the untouched form dirty
        view.setup_new_game(initial_path=game_dir)
        assert view.is_dirty() is False

        # 2. Selecting template before changing domain refreshes __DOMAIN__ placeholders
        view.setup_new_game()
        view.template_row.set_selected(STARTER_TYPES.index("unreal-engine"))
        assert any(r["pattern"].startswith("game/") for r in view._working_rules)
        view.domain_slug_row.set_text("customunreal")
        assert any(r["pattern"].startswith("customunreal/") for r in view._working_rules)
        assert not any(r["pattern"].startswith("game/") for r in view._working_rules)

        # 3. Remote cover failure during create does not leave a partial YAML on disk
        view.display_name_row.set_text("Custom Unreal")
        view._draft_deployment_root = game_dir
        view._update_save_button_sensitivity()
        view.cover_source_row.set_selected(1)
        view.cover_url_row.set_text("https://example.invalid/broken.jpg")

        with (
            patch.object(
                game_config_view,
                "save_remote_game_cover",
                side_effect=CoverDownloadError("download failed"),
            ),
            patch.object(
                game_config_view.plugin_registry,
                "save_plugin",
                side_effect=lambda p, **_: saved.append(p) or (tmp_path / f"{p.domain_name}.yaml"),
            ),
        ):
            view.save_btn.emit("clicked")
            assert saved == []
            assert view._creating is True
            assert view.banner.get_revealed() is True

            # Switching back to Default and retrying succeeds cleanly
            view.cover_source_row.set_selected(0)
            view.save_btn.emit("clicked")
            assert len(saved) == 1
            assert saved[0].domain_name == "customunreal"
            assert view._creating is False
    finally:
        view.dispose()
