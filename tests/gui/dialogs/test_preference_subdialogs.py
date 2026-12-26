import errno
from dataclasses import replace
from typing import Callable
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gio, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.plugins.registry import GamePluginRegistry, plugin_registry  # noqa: E402
from dunamodmanager.gui.components.search_picker import SearchPicker  # noqa: E402
from dunamodmanager.gui.dependency_graph.dialogs.add_ignored_dependency import (  # noqa: E402
    AddIgnoredDependencyDialog,
)
from dunamodmanager.gui.dependency_graph.dialogs.dependency_alias import (  # noqa: E402
    DependencyAliasDialog,
)
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402
from dunamodmanager.gui.preferences.dialogs.custom_game import AddCustomGameDialog  # noqa: E402
from dunamodmanager.gui.preferences.dialogs.ignored_updates import (  # noqa: E402
    IgnoredUpdatesDialog,
)
from dunamodmanager.gui.preferences.dialogs.keyword_rule import (  # noqa: E402
    KeywordRuleDialog,
)
from tests.async_helpers import wait_until  # noqa: E402


def _find_widgets(root: Gtk.Widget, predicate: Callable[[Gtk.Widget], bool]) -> list[Gtk.Widget]:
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


def _find_entry_rows(root: Gtk.Widget) -> dict[str, Adw.EntryRow]:
    rows = _find_widgets(root, lambda w: isinstance(w, Adw.EntryRow))
    return {r.get_title(): r for r in rows if isinstance(r, Adw.EntryRow)}


def _find_button_by_label(root: Gtk.Widget, label: str) -> Gtk.Button | None:
    def has_label(widget: Gtk.Widget) -> bool:
        if not isinstance(widget, Gtk.Button):
            return False
        child = widget.get_child()
        visible_label = (
            child.get_label() if isinstance(child, Adw.ButtonContent) else widget.get_label()
        )
        return visible_label == label

    btns = _find_widgets(root, has_label)
    return btns[0] if btns else None


# ==============================================================================
# DependencyAliasDialog Tests
# ==============================================================================


def test_dependency_alias_dialog_empty_validation():
    mock_manager = MagicMock()
    mock_manager.db.identities.get.return_value = None
    mock_manager.db.identities.get_by_provider_id.return_value = None
    mock_manager.db.get_installed_mod_summaries.return_value = []

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog = DependencyAliasDialog(manager=mock_manager)

    btn_save = _find_button_by_label(dialog, "Add")
    assert btn_save is not None

    # Clicking save with empty inputs should do nothing
    btn_save.emit("clicked")
    mock_manager.set_dependency_alias.assert_not_called()


def test_dependency_alias_dialog_add_success(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        lambda task, done=None, error=None: done(task()) if done else task(),
    )
    mock_manager = MagicMock()
    mock_manager.db.identities.get.return_value = None
    mock_manager.db.identities.get_by_provider_id.return_value = None
    mock_manager.db.get_installed_mod_summaries.return_value = []
    saved_called = []

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog = DependencyAliasDialog(
            manager=mock_manager,
            on_saved=lambda: saved_called.append(True),
        )

    entries = _find_entry_rows(dialog)
    entries["Outdated / Required Mod ID"].set_text("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    entries["Replacement Mod ID"].set_text("f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07")
    entries["Replacement Mod Name (Optional)"].set_text("Test Script Extender")
    entries["Notes / Reason (Optional)"].set_text("Updated core dependency")

    btn_save = _find_button_by_label(dialog, "Add")
    assert btn_save is not None

    with patch.object(dialog, "close") as mock_close:
        btn_save.emit("clicked")
        mock_manager.set_dependency_alias.assert_called_once_with(
            "test_game",
            source_mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
            target_mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            target_mod_name="Test Script Extender",
            is_global=True,
            notes="Updated core dependency",
        )
        assert len(saved_called) == 1
        mock_close.assert_called_once()


def test_dependency_alias_dialog_edit_mode_and_source_id_change(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        lambda task, done=None, error=None: done(task()) if done else task(),
    )
    mock_manager = MagicMock()
    mock_manager.db.identities.get.return_value = None
    mock_manager.db.identities.get_by_provider_id.return_value = None
    mock_manager.db.get_installed_mod_summaries.return_value = []
    saved_called = []

    existing = {
        "source_mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11",
        "target_mod_uid": "69ef0155-d7ae-5917-91a6-5575e802eac4",
        "target_mod_name": "Old Target",
        "notes": "Existing note",
    }

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog = DependencyAliasDialog(
            existing_alias=existing,
            manager=mock_manager,
            on_saved=lambda: saved_called.append(True),
        )

    assert dialog.get_title() == "Edit Global Replacement"
    entries = _find_entry_rows(dialog)
    assert (
        entries["Outdated / Required Mod ID"].get_text() == "c1eadddb-e1c2-5adf-9f58-198d45560e11"
    )
    assert entries["Replacement Mod ID"].get_text() == "69ef0155-d7ae-5917-91a6-5575e802eac4"
    assert entries["Replacement Mod Name (Optional)"].get_text() == "Old Target"
    assert entries["Notes / Reason (Optional)"].get_text() == "Existing note"

    # Change source ID to trigger removal of old alias
    entries["Outdated / Required Mod ID"].set_text("2e419a94-a0f6-57cf-9a91-e0fe00d68c79")

    btn_save = _find_button_by_label(dialog, "Save")
    assert btn_save is not None

    with patch.object(dialog, "close") as mock_close:
        btn_save.emit("clicked")
        mock_manager.remove_dependency_alias.assert_called_once_with(
            "test_game",
            "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            is_global=True,
        )
        mock_manager.set_dependency_alias.assert_called_once_with(
            "test_game",
            source_mod_uid="2e419a94-a0f6-57cf-9a91-e0fe00d68c79",
            target_mod_uid="69ef0155-d7ae-5917-91a6-5575e802eac4",
            target_mod_name="Old Target",
            is_global=True,
            notes="Existing note",
        )
        assert len(saved_called) == 1
        mock_close.assert_called_once()


def test_dependency_alias_dialog_cancel():
    mock_manager = MagicMock()
    mock_manager.db.identities.get.return_value = None
    mock_manager.db.identities.get_by_provider_id.return_value = None
    mock_manager.db.get_installed_mod_summaries.return_value = []

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog = DependencyAliasDialog(manager=mock_manager)

    btn_cancel = _find_button_by_label(dialog, "Cancel")
    assert btn_cancel is not None

    with patch.object(dialog, "close") as mock_close:
        btn_cancel.emit("clicked")
        mock_close.assert_called_once()
        mock_manager.set_dependency_alias.assert_not_called()


def test_dependency_alias_dialog_provider_id_propagation(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        lambda task, done=None, error=None: done(task()) if done else task(),
    )
    mock_manager = MagicMock()
    mock_manager.db.identities.get.return_value = None
    mock_manager.db.identities.get_by_provider_id.return_value = None
    mock_manager.db.get_installed_mod_summaries.return_value = [
        {
            "mod_uid": "uid-installed-tgt",
            "provider_mod_id": "999",
            "title": "Replacement Target Title",
        }
    ]
    saved_called = []

    existing = {
        "source_mod_uid": "uid-src-1234",
        "source_provider_mod_id": "101",
        "target_mod_uid": "uid-tgt-5678",
        "target_provider_mod_id": "202",
        "target_mod_name": "Target Display Name",
        "notes": "Custom replacement rule",
    }

    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog = DependencyAliasDialog(
            existing_alias=existing,
            manager=mock_manager,
            on_saved=lambda: saved_called.append(True),
        )

    entries = _find_entry_rows(dialog)
    assert entries["Outdated / Required Mod ID"].get_text() == "101"
    assert entries["Replacement Mod ID"].get_text() == "202"

    btn_save = _find_button_by_label(dialog, "Save")
    assert btn_save is not None
    with patch.object(dialog, "close"):
        btn_save.emit("clicked")
        mock_manager.set_dependency_alias.assert_called_once_with(
            "test_game",
            source_mod_uid="uid-src-1234",
            target_mod_uid="uid-tgt-5678",
            target_mod_name="Target Display Name",
            is_global=True,
            notes="Custom replacement rule",
        )

    # Picking an installed mod populates provider_mod_id in field and maps to mod_uid on save
    mock_manager.reset_mock()
    with patch(
        "dunamodmanager.gui.dependency_graph.dialogs.dependency_alias.config.get_active_game_id",
        return_value="test_game",
    ):
        dialog2 = DependencyAliasDialog(
            manager=mock_manager,
            on_saved=lambda: saved_called.append(True),
        )
    entries2 = _find_entry_rows(dialog2)
    entries2["Outdated / Required Mod ID"].set_text("custom-req-uid")

    (picker,) = _find_widgets(dialog2, lambda widget: isinstance(widget, SearchPicker))
    picker.search_entry.set_text("999")
    wait_until(lambda: picker.scrolled.get_visible())
    result = picker.suggestions_list.get_row_at_index(0)
    assert result is not None
    searches = []
    picker.search_entry.connect("search-changed", lambda entry: searches.append(entry.get_text()))
    picker.suggestions_list.emit("row-activated", result)
    wait_until(lambda: result.get_title() in searches)

    assert entries2["Replacement Mod ID"].get_text() == "999"
    assert entries2["Replacement Mod Name (Optional)"].get_text() == "Replacement Target Title"

    btn_add = _find_button_by_label(dialog2, "Add")
    assert btn_add is not None
    with patch.object(dialog2, "close"):
        btn_add.emit("clicked")
        mock_manager.set_dependency_alias.assert_called_once_with(
            "test_game",
            source_mod_uid="custom-req-uid",
            target_mod_uid="uid-installed-tgt",
            target_mod_name="Replacement Target Title",
            is_global=True,
            notes="",
        )


# ==============================================================================
# AddCustomGameDialog Tests
# ==============================================================================


@pytest.fixture
def pick_game_folder(monkeypatch):
    def pick(dialog, path):
        def select_folder(picker, _parent, _cancellable, callback):
            callback(picker, path)

        monkeypatch.setattr(Gtk.FileDialog, "select_folder", select_folder)
        monkeypatch.setattr(
            Gtk.FileDialog,
            "select_folder_finish",
            lambda _, result: Gio.File.new_for_path(str(result)),
        )
        _find_button_by_label(dialog, "Select Folder").emit("clicked")

    return pick


def test_add_custom_game_dialog_preserves_edited_domain(pick_game_folder, tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    (game_dir / "detected.exe").touch()
    dialog = AddCustomGameDialog()
    pick_game_folder(dialog, game_dir)
    add_button = _find_button_by_label(dialog, "Add Game")
    entries = _find_entry_rows(dialog)
    name = entries["Game Display Name"]
    domain = entries[translate("ui.preferences.dialogs.custom_game.nexus_domain_title")]
    wait_until(lambda: bool(name.get_text()))

    native = game_dir / "chosen.bin"
    native.touch()
    entries["Executable Name(s) (comma-separated)"].set_text(native.name)
    name.set_text("Synthetic Title")
    assert domain.get_text() == "synthetictitle"
    domain.set_text("manualslug")
    name.set_text("Edited Synthetic Title")
    with patch.object(dialog, "close") as close:
        add_button.emit("clicked")
        wait_until(lambda: close.called)

    saved = GamePluginRegistry(plugins_dir=plugin_registry.plugins_dir).find_plugin(
        "Edited Synthetic Title"
    )
    assert saved is not None
    assert saved.domain_name == "manualslug"
    from dunamodmanager.core.services.game_launcher_service import GameLauncherService

    saved.launch_method = "direct"
    service = GameLauncherService()
    try:
        _, executable, _, _ = service.resolve_launch_target(saved, target_id="direct")
        assert executable == native
    finally:
        service.close()


@pytest.mark.parametrize("finish_out_of_order", [False, True])
@pytest.mark.parametrize("second_exe", [None, "second.bin"])
def test_add_custom_game_dialog_saves_latest_folder_metadata(
    pick_game_folder, tmp_path, monkeypatch, finish_out_of_order, second_exe
):
    steam_folder = tmp_path / "Synthetic Steam"
    local_folder = tmp_path / "Synthetic Local"
    steam_folder.mkdir()
    local_folder.mkdir()
    (steam_folder / "first.exe").touch()
    if second_exe:
        (local_folder / second_exe).touch()
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path",
        lambda path: (
            {"appid": "123456", "name": steam_folder.name} if path == steam_folder else None
        ),
    )
    pending = []

    def queue_completion(task, success, _error):
        result = task()
        pending.append(lambda: success(result))

    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.run_in_background",
        queue_completion,
    )
    dialog = AddCustomGameDialog()
    add_button = _find_button_by_label(dialog, "Add Game")
    pick_game_folder(dialog, steam_folder)
    finish_first = pending.pop(0)
    if not finish_out_of_order:
        finish_first()
        entries = _find_entry_rows(dialog)
        assert entries["Steam App ID (optional)"].get_text() == "123456"
        assert entries["Cover Art URL (optional)"].get_text().endswith("/123456/header.jpg")
        assert entries["Executable Name(s) (comma-separated)"].get_text() == "first.exe"
    pick_game_folder(dialog, local_folder)
    assert not add_button.is_sensitive()
    add_button.emit("clicked")
    assert len(pending) == 1
    pending.pop(0)()
    if finish_out_of_order:
        finish_first()

    add_button.emit("clicked")
    pending.pop(0)()
    assert not pending
    saved = GamePluginRegistry(plugins_dir=plugin_registry.plugins_dir).find_plugin(
        local_folder.name
    )
    assert saved is not None
    assert saved.deployment_root == local_folder
    assert (saved.steam_app_id, saved.cover_url, saved.exe_names) == (
        None,
        None,
        [second_exe] if second_exe else [],
    )


def test_add_custom_game_dialog_ignores_detection_after_destroy(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.run_in_background",
        lambda task, success, _error: pending.append(lambda: success(task())),
    )
    dialog = AddCustomGameDialog(initial_path=tmp_path)
    dialog.realize()
    name = _find_entry_rows(dialog)["Game Display Name"]
    changed = MagicMock()
    name.connect("notify::text", changed)
    dialog.destroy()

    pending.pop()()
    changed.assert_not_called()


@pytest.mark.parametrize("scan_steam", [False, True], ids=["manual", "steam-scan"])
def test_first_run_game_save_reaches_library(
    pick_game_folder, tmp_path, monkeypatch, test_plugin, scan_steam
):
    folder = tmp_path / "Synthetic First Game"
    folder.mkdir()
    (folder / "game.bin").touch()
    steam_app = {"appid": "123456", "name": folder.name, "path": str(folder)}
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path",
        lambda _: steam_app if scan_steam else None,
    )
    monkeypatch.setattr("dunamodmanager.core.steam.find_all_steam_apps", lambda: [steam_app])
    monkeypatch.setattr(
        "dunamodmanager.gui.views.onboarding_view.fetch_steam_app_thumbnail_bytes", lambda _: None
    )
    monkeypatch.setattr(test_plugin, "deployment_root", None)
    config.active_game_id = ""
    window = MainWindow()
    try:
        assert window.manager.get_known_games() == []
        assert window.stack.get_visible_child_name() == "onboarding"
        onboarding = window.onboarding_view.stack
        welcome = onboarding.get_visible_child()
        if scan_steam:
            _find_button_by_label(welcome, translate("ui.onboarding.scan_steam_btn")).emit(
                "clicked"
            )
            wait_until(lambda: onboarding.get_visible_child_name() == "results")
            _find_button_by_label(
                onboarding.get_visible_child(), translate("ui.onboarding.manage_game_btn")
            ).emit("clicked")
            cfg_view = window.game_switcher_pane.game_config_view
            wait_until(cfg_view.save_btn.is_sensitive)
            cfg_view.save_btn.emit("clicked")
        else:
            _find_button_by_label(welcome, "Add Game Manually").emit("clicked")
            cfg_view = window.game_switcher_pane.game_config_view

            def select_folder(picker, _parent, _cancellable, callback):
                callback(picker, folder)

            monkeypatch.setattr(Gtk.FileDialog, "select_folder", select_folder)
            monkeypatch.setattr(
                Gtk.FileDialog,
                "select_folder_finish",
                lambda _, result: Gio.File.new_for_path(str(result)),
            )
            cfg_view.select_dep_dir_btn.emit("clicked")
            wait_until(cfg_view.save_btn.is_sensitive)
            cfg_view.save_btn.emit("clicked")

        wait_until(lambda: window.stack.get_visible_child_name() == "empty")
        assert config.get_active_game_id() == folder.name
        assert window.current_game == folder.name
        assert window.manager.get_known_games() == [folder.name]
        saved = plugin_registry.find_plugin(folder.name)
        assert saved.is_configured
        assert saved.deployment_root == folder
    finally:
        window.destroy()


def test_add_custom_game_dialog_validation_empty():
    dialog = AddCustomGameDialog()
    assert dialog.get_title() == translate("ui.preferences.dialogs.custom_game.window_title")

    btn_add = _find_button_by_label(dialog, "Add Game")
    assert btn_add is not None

    with patch(
        "dunamodmanager.gui.preferences.dialogs.custom_game.plugin_registry.save_plugin"
    ) as mock_save:
        btn_add.emit("clicked")
        mock_save.assert_not_called()


def test_add_custom_game_dialog_rejects_folderless_save():
    dialog = AddCustomGameDialog()
    entries = _find_entry_rows(dialog)
    entries["Game Display Name"].set_text("Folderless Game")
    add_button = _find_button_by_label(dialog, "Add Game")
    folder_row = _find_widgets(
        dialog,
        lambda widget: (
            isinstance(widget, Adw.ActionRow) and _find_button_by_label(widget, "Select Folder")
        ),
    )[0]
    assert not add_button.is_sensitive()
    assert folder_row.get_subtitle() == translate(
        "ui.preferences.dialogs.custom_game.game_dir_subtitle"
    )
    add_button.emit("clicked")
    assert not tuple(plugin_registry.plugins_dir.glob("*.yaml"))


def test_add_custom_game_dialog_rejects_folder_removed_before_save(
    pick_game_folder, tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    folder = tmp_path / "Synthetic Game"
    folder.mkdir()
    dialog = AddCustomGameDialog(initial_path=folder)
    add_button = _find_button_by_label(dialog, "Add Game")
    wait_until(add_button.is_sensitive)
    folder.rmdir()
    add_button.emit("clicked")

    folder_row = _find_widgets(
        dialog,
        lambda widget: (
            isinstance(widget, Adw.ActionRow) and _find_button_by_label(widget, "Select Folder")
        ),
    )[0]
    message = translate("ui.preferences.dialogs.custom_game.game_dir_unavailable")
    wait_until(lambda: folder_row.get_subtitle() == message)
    assert not add_button.is_sensitive()
    assert not tuple(plugin_registry.plugins_dir.glob("*.yaml"))

    folder.mkdir()
    pick_game_folder(dialog, folder)
    wait_until(add_button.is_sensitive)
    assert folder_row.get_subtitle() == str(folder)


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_add_custom_game_dialog_can_retry_failed_save(tmp_path, monkeypatch, error_number):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    folder = tmp_path / "Synthetic Game"
    folder.mkdir()
    dialog = AddCustomGameDialog(initial_path=folder)
    add_button = _find_button_by_label(dialog, "Add Game")
    wait_until(add_button.is_sensitive)

    with patch.object(dialog, "close") as close:
        with patch.object(
            plugin_registry.overlay_loader,
            "save_plugin_overlay",
            side_effect=OSError(error_number, "write failed"),
        ):
            add_button.emit("clicked")
            assert not add_button.is_sensitive()
            wait_until(add_button.is_sensitive)
            close.assert_not_called()
            assert plugin_registry.find_plugin(folder.name) is None

        add_button.emit("clicked")
        wait_until(lambda: close.called)
    assert plugin_registry.find_plugin(folder.name).deployment_root == folder


def test_add_custom_game_dialog_steam_id_auto_cover():
    dialog = AddCustomGameDialog()
    entries = _find_entry_rows(dialog)

    steam_row = entries["Steam App ID (optional)"]
    cover_row = entries["Cover Art URL (optional)"]

    assert cover_row.get_text() == ""
    steam_row.set_text("123456")

    assert (
        cover_row.get_text()
        == "https://cdn.cloudflare.steamstatic.com/steam/apps/123456/header.jpg"
    )


def test_add_custom_game_dialog_saves_edits_with_initial_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    folder = tmp_path / "Synthetic Game"
    folder.mkdir()
    dialog = AddCustomGameDialog(initial_path=folder, initial_domain="supplieddomain")
    btn_add = _find_button_by_label(dialog, "Add Game")
    wait_until(btn_add.is_sensitive)

    entries = _find_entry_rows(dialog)
    entries["Game Display Name"].set_text("Custom Game")
    entries["Steam App ID (optional)"].set_text("123456")
    entries["Executable Name(s) (comma-separated)"].set_text("game.exe, game.bin")

    with patch.object(dialog, "close") as close:
        btn_add.emit("clicked")
        wait_until(lambda: close.called)
    saved = GamePluginRegistry(plugins_dir=plugin_registry.plugins_dir).find_plugin("Custom Game")
    assert saved is not None
    assert saved.deployment_root == folder
    assert saved.domain_name == "supplieddomain"
    assert saved.steam_app_id == "123456"
    assert saved.cover_url == "https://cdn.cloudflare.steamstatic.com/steam/apps/123456/header.jpg"
    assert saved.exe_names == ["game.exe", "game.bin"]


def test_add_custom_game_dialog_with_parent_callbacks(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    folder = tmp_path / "Synthetic Game"
    folder.mkdir()
    parent = Gtk.Window()
    parent.add_toast = MagicMock()

    dialog = AddCustomGameDialog(parent=parent, initial_path=folder)
    btn_add = _find_button_by_label(dialog, "Add Game")
    wait_until(btn_add.is_sensitive)
    _find_entry_rows(dialog)["Game Display Name"].set_text("Another Custom Game")
    with (
        patch.object(dialog, "close") as close,
        patch(
            "dunamodmanager.gui.utils.secondary_staging.check_and_prompt_secondary_staging"
        ) as mock_staging,
    ):
        btn_add.emit("clicked")
        wait_until(lambda: parent.add_toast.called)
        close.assert_called_once()

    saved = plugin_registry.find_plugin("Another Custom Game")
    assert saved is not None
    mock_staging.assert_called_once_with(
        parent_window=parent,
        plugin=saved,
        game_path=folder,
    )
    parent.destroy()


def test_add_custom_game_dialog_cancel():
    dialog = AddCustomGameDialog()
    btn_cancel = _find_button_by_label(dialog, "Cancel")
    assert btn_cancel is not None

    with patch.object(dialog, "close") as mock_close:
        btn_cancel.emit("clicked")
        mock_close.assert_called_once()
    dialog.destroy()


def test_keyword_rule_dialog():
    cb = MagicMock()
    with patch("dunamodmanager.core.config.config.save_settings"):
        dlg = KeywordRuleDialog(old_pat="testpat", on_saved=cb)
        btn_save = _find_button_by_label(dlg, "Save")
        assert btn_save is not None
        rows = _find_widgets(dlg, lambda w: isinstance(w, Adw.EntryRow))
        assert len(rows) > 0
        rows[0].set_text("newpat")
        btn_save.emit("clicked")
        cb.assert_called_once()
        dlg.destroy()


def test_ignored_updates_dialog(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.ignored_updates.run_in_background",
        lambda task, done=None, error=None: done(task()) if done else task(),
    )
    mgr = MagicMock()
    mgr.get_all_ignored_updates.return_value = {"e85f46ad-2490-538b-844a-e8aa2e22df0c": "1.0"}
    mgr.db = MagicMock()
    mgr.db.get_installed_mod_summaries.return_value = [
        {"mod_uid": "e85f46ad-2490-538b-844a-e8aa2e22df0c", "title": "Mod Ten"}
    ]
    cb = MagicMock()
    parent = Gtk.Window()
    dlg = IgnoredUpdatesDialog(parent=parent, manager=mgr, game_name="Test Game", on_changed=cb)
    assert len(dlg._child_rows) >= 1

    dlg.search_entry.set_text("Mod Ten")
    dlg._on_search_changed(dlg.search_entry)
    assert len(dlg._child_rows) == 1
    assert "Mod Ten" in dlg._child_rows[0].get_title()

    dlg.search_entry.set_text("Nonexistent")
    dlg._on_search_changed(dlg.search_entry)
    assert len(dlg._child_rows) == 1
    assert "No Matching" in dlg._child_rows[0].get_title()

    dlg.destroy()
    parent.destroy()


def test_add_ignored_dependency_dialog():
    mgr = MagicMock()
    mgr.db = MagicMock()
    mgr.db.get_installed_mod_summaries.return_value = [
        {"mod_uid": "c1eadddb-e1c2-5adf-9f58-198d45560e11", "title": "Framework"}
    ]
    cb = MagicMock()
    parent = Gtk.Window()
    dlg = AddIgnoredDependencyDialog(parent=parent, manager=mgr, on_saved=cb)
    rows = _find_widgets(dlg, lambda w: isinstance(w, Adw.EntryRow))
    assert len(rows) >= 2
    dlg.destroy()
    parent.destroy()


def test_add_custom_game_dialog_preserves_initial_name_and_user_edits_on_async_detect(
    tmp_path, monkeypatch
):
    """Async folder detection must not overwrite initial_name or user-edited fields."""
    game_dir = tmp_path / "DetectedFolder"
    game_dir.mkdir()
    (game_dir / "detected.exe").touch()
    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path",
        lambda _: {"appid": "999999", "name": "Detected Name"},
    )
    pending: list[Callable[[], None]] = []

    def _queue_bg(task, on_success, _on_error):
        result = task()
        pending.append(lambda: on_success(result))

    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.run_in_background",
        _queue_bg,
    )

    dialog = AddCustomGameDialog(initial_path=game_dir, initial_name="Caller Supplied Name")
    try:
        entries = _find_entry_rows(dialog)
        assert entries["Game Display Name"].get_text() == "Caller Supplied Name"

        # User edits optional fields before background detection completes
        entries["Steam App ID (optional)"].set_text("111222")
        entries["Cover Art URL (optional)"].set_text("https://example.invalid/custom.jpg")
        entries["Executable Name(s) (comma-separated)"].set_text("custom.bin")

        assert len(pending) == 1
        pending.pop(0)()

        assert entries["Game Display Name"].get_text() == "Caller Supplied Name"
        domain_title = translate("ui.preferences.dialogs.custom_game.nexus_domain_title")
        assert entries[domain_title].get_text() == "callersuppliedname"
        assert entries["Steam App ID (optional)"].get_text() == "111222"
        assert (
            entries["Cover Art URL (optional)"].get_text() == "https://example.invalid/custom.jpg"
        )
        assert entries["Executable Name(s) (comma-separated)"].get_text() == "custom.bin"
    finally:
        dialog.destroy()


@pytest.mark.parametrize(
    ("entered_steam_id", "detected_cover", "expected_steam_id"),
    [
        (None, None, "999999"),
        ("111222", None, "111222"),
        ("111222", "https://example.invalid/detected.jpg", "111222"),
    ],
    ids=["missing-detected-cover", "entered-id-without-detected-cover", "entered-id-wins"],
)
def test_add_custom_game_dialog_keeps_steam_cover_on_detection(
    tmp_path, monkeypatch, entered_steam_id, detected_cover, expected_steam_id
):
    from dunamodmanager.core.plugins.detection import detect_game_plugin_data

    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path",
        lambda _: {"appid": "999999", "name": "Detected Game"},
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.detect_game_plugin_data",
        lambda path: replace(detect_game_plugin_data(path), cover_url=detected_cover),
    )
    pending: list[Callable[[], None]] = []

    def queue_completion(task, success, _error):
        result = task()
        pending.append(lambda: success(result))

    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.run_in_background",
        queue_completion,
    )

    dialog = AddCustomGameDialog(initial_path=tmp_path)
    try:
        entries = _find_entry_rows(dialog)
        steam_id = entries[translate("ui.preferences.dialogs.custom_game.steam_appid_title")]
        cover_url = entries[translate("ui.preferences.dialogs.custom_game.cover_url_title")]
        expected_cover = (
            f"https://cdn.cloudflare.steamstatic.com/steam/apps/{expected_steam_id}/header.jpg"
        )
        if entered_steam_id is not None:
            steam_id.set_text(entered_steam_id)
            assert cover_url.get_text() == expected_cover

        pending.pop(0)()

        assert steam_id.get_text() == expected_steam_id
        assert cover_url.get_text() == expected_cover
    finally:
        dialog.destroy()


def test_add_custom_game_dialog_applies_selected_starter_template(tmp_path, monkeypatch):
    from dunamodmanager.core.constants.starters import STARTER_TYPES

    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    folder = tmp_path / "Synthetic Game"
    folder.mkdir()
    (folder / "game.exe").touch()
    dialog = AddCustomGameDialog(initial_path=folder)
    try:
        btn_add = _find_button_by_label(dialog, "Add Game")
        wait_until(btn_add.is_sensitive)

        combo = _find_widgets(dialog, lambda w: isinstance(w, Adw.ComboRow))[0]
        assert combo.get_selected() == STARTER_TYPES.index("generic")
        combo.set_selected(STARTER_TYPES.index("unity-bepinex"))

        with patch.object(dialog, "close") as close:
            btn_add.emit("clicked")
            wait_until(lambda: close.called)

        saved = GamePluginRegistry(plugins_dir=plugin_registry.plugins_dir).find_plugin(
            "Synthetic Game"
        )
        assert saved is not None
        assert saved.deployment_root == folder
        assert saved.exe_names == ["game.exe"]
        assert any(rule.pattern == "BepInEx/**" for rule in saved.deployment_rules)
        assert any(override.id == "bepinex" for override in saved.proxy_overrides)
        assert len(saved.archive_transforms) >= 1
    finally:
        dialog.destroy()


def test_add_custom_game_dialog_auto_suggests_template_without_overwriting_user_choice(
    tmp_path, monkeypatch
):
    from dunamodmanager.core.constants.starters import STARTER_TYPES

    monkeypatch.setattr(
        "dunamodmanager.core.plugins.detection.find_steam_app_by_path", lambda _: None
    )
    unity_dir = tmp_path / "Synthetic Unity"
    (unity_dir / "Synthetic_Data").mkdir(parents=True)
    pending: list[Callable[[], None]] = []

    def queue_completion(task, success, _error):
        result = task()
        pending.append(lambda: success(result))

    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.custom_game.run_in_background",
        queue_completion,
    )

    # 1. Without manual edit, async detection auto-selects unity-bepinex
    dialog_auto = AddCustomGameDialog(initial_path=unity_dir)
    try:
        combo_auto = _find_widgets(dialog_auto, lambda w: isinstance(w, Adw.ComboRow))[0]
        pending.pop(0)()
        assert combo_auto.get_selected() == STARTER_TYPES.index("unity-bepinex")
    finally:
        dialog_auto.destroy()

    # 2. With manual user edit before detection completes, user's selection is preserved
    dialog_manual = AddCustomGameDialog(initial_path=unity_dir)
    try:
        combo_manual = _find_widgets(dialog_manual, lambda w: isinstance(w, Adw.ComboRow))[0]
        combo_manual.set_selected(STARTER_TYPES.index("unreal-engine"))
        pending.pop(0)()
        assert combo_manual.get_selected() == STARTER_TYPES.index("unreal-engine")
    finally:
        dialog_manual.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_ignored_updates_search_and_closed_completion(monkeypatch):
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.preferences.dialogs.ignored_updates.run_in_background",
        lambda task, done=None, error=None: pending.append((task, done)),
    )
    manager = MagicMock()
    manager.get_all_ignored_updates.return_value = {"mod-1": "1"}
    manager.db.get_installed_mod_summaries.return_value = [{"mod_uid": "mod-1", "title": "Example"}]
    parent = Gtk.Window()
    dialog = IgnoredUpdatesDialog(parent, manager, "test_game")
    task, done = pending.pop(0)
    result = task()
    done(result)
    manager.reset_mock()
    dialog.search_entry.set_text("example")
    dialog._on_search_changed(dialog.search_entry)
    manager.get_all_ignored_updates.assert_not_called()
    manager.db.get_installed_mod_summaries.assert_not_called()
    dialog._load_list()
    task, done = pending.pop(0)
    result = task()
    dialog.destroy()
    manager.reset_mock()
    done(result)
    manager.get_all_ignored_updates.assert_not_called()
    parent.destroy()


def test_alias_save_completion_after_destroy_is_suppressed(monkeypatch):
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
        lambda task, done=None, error=None: pending.append((task, done)),
    )
    manager = MagicMock()
    manager.db.get_installed_mod_summaries.return_value = []
    manager.db.identities.get.return_value = None
    manager.db.identities.get_by_provider_id.return_value = None
    saved = MagicMock()
    dialog = DependencyAliasDialog(manager=manager, on_saved=saved)
    load, loaded = pending.pop(0)
    loaded(load())
    entries = _find_entry_rows(dialog)
    entries["Outdated / Required Mod ID"].set_text("source")
    entries["Replacement Mod ID"].set_text("target")
    button = _find_button_by_label(dialog, "Add")
    assert button is not None
    button.emit("clicked")
    task, done = pending.pop(0)
    assert not manager.set_dependency_alias.called
    task()
    manager.set_dependency_alias.assert_called_once()
    dialog.destroy()
    done(None)
    saved.assert_not_called()


@pytest.mark.parametrize("dialog_kind", ["alias", "add_ignored", "selector"])
@pytest.mark.parametrize("close_during_load", [False, True])
def test_standalone_dependency_dialogs_close_owned_manager_after_inflight_work(
    monkeypatch, dialog_kind, close_during_load
):
    """Standalone dialogs defer closing an internally owned ModManager until async work settles."""
    from dunamodmanager.gui.dependency_graph.dialogs.add_ignored_dependency import (
        AddIgnoredDependencyDialog,
    )
    from dunamodmanager.gui.dependency_graph.dialogs.ignored_dependency import (
        IgnoredDependencySelectorDialog,
    )

    pending = []
    owned_manager = MagicMock()
    owned_manager.db.get_installed_mod_summaries.return_value = []
    owned_manager.db.get_all_requirements_for_game.return_value = []
    owned_manager.db.identities.get.return_value = None

    monkeypatch.setattr("dunamodmanager.core.manager.ModManager", lambda: owned_manager)
    monkeypatch.setattr(
        "dunamodmanager.gui.dependency_graph.dialogs.ignored_dependency.ModManager",
        lambda: owned_manager,
    )

    if dialog_kind == "alias":
        monkeypatch.setattr(
            "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
            lambda task, done=None, err=None: pending.append((task, done, err)),
        )
        dialog = DependencyAliasDialog(manager=None)
    elif dialog_kind == "add_ignored":
        monkeypatch.setattr(
            "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
            lambda task, done=None, err=None: pending.append((task, done, err)),
        )
        dialog = AddIgnoredDependencyDialog(manager=None)
    else:
        monkeypatch.setattr(
            "dunamodmanager.gui.dependency_graph.dialogs.base.run_in_background",
            lambda task, done=None, err=None: pending.append((task, done, err)),
        )
        dialog = IgnoredDependencySelectorDialog(
            parent=None,
            game_name="test_game",
            req_mod_uid="req-1",
            req_mod_name="Required Mod",
            manager=None,
        )

    assert len(pending) == 1
    task, done, _err = pending.pop(0)
    if close_during_load:
        dialog.destroy()
        owned_manager.close.assert_not_called()
        done(task())
        owned_manager.close.assert_called_once_with()
    else:
        done(task())
        owned_manager.close.assert_not_called()
        dialog.destroy()
        owned_manager.close.assert_called_once_with()
