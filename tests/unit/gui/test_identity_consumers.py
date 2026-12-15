"""GUI consumers retain UUIDs while resolving provider/file/component context."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.gui.dialogs import provider_mod_dialog
from dunamodmanager.gui.library_pane.filter_matcher import _match_dependencies
from dunamodmanager.gui.models import ModItem


def test_model_provider_association_preserves_parent_and_file_selection():
    uid = str(uuid4())
    item = ModItem(
        mod_uid=uid,
        title="Test component",
        active_file_name="part.zip",
        files=[{"file_name": "part.zip", "file_id": "17", "status": "Enabled"}],
    )
    notices = []
    item.connect("notify::provider-mod-id", lambda *_: notices.append(item.provider_mod_id))
    item.update_from_dict({"source": "nexus", "provider_mod_id": "72"})
    assert item.mod_uid == uid and item.active_file_name == "part.zip"
    assert item.is_nexus and item.provider_mod_id == "72"
    assert notices == ["72"]
    item.update_from_dict({"source": "github", "provider_mod_id": "TestTeam/TestRepo"})
    assert item.is_github and not item.is_nexus
    assert item.mod_uid == uid and item.files[0]["file_id"] == "17"
    assert notices == ["72", "TestTeam/TestRepo"]


def test_dependency_filter_uses_parent_uuid_not_provider_number():
    uid = str(uuid4())
    item = ModItem(mod_uid=uid, source="nexus", provider_mod_id="72")
    panel = SimpleNamespace(
        active_dependency_filters={"requirement"}, _cached_active_dependent_mod_uids={uid}
    )
    assert _match_dependencies(panel, item)
    panel._cached_active_dependent_mod_uids = {"72"}
    assert not _match_dependencies(panel, item)


@pytest.mark.parametrize("source", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE])
def test_provider_dialog_looks_up_uuid_in_worker_and_preserves_file_intent(
    source, tmp_path, monkeypatch
):
    db = DatabaseManager(tmp_path / "dialog.sqlite")
    try:
        uid = db.identities.get_or_create(
            ProviderModReference("test_game", source, "TestTeam/TestRepo")
        ).mod_uid
        manager = SimpleNamespace(
            db=db,
            is_github_asset_downloaded=Mock(return_value="part.zip"),
            is_thunderstore_package_downloaded=Mock(return_value="part.zip"),
        )
        github = source == ModSourceType.GITHUB
        dialog = SimpleNamespace(
            _confirm_generation=0,
            _closed=False,
            _confirming=False,
            selected_local_path=None,
            url_row=SimpleNamespace(
                get_text=lambda: (
                    "https://github.com/TestTeam/TestRepo"
                    if github
                    else "https://thunderstore.io/c/test_community/p/TestTeam/TestRepo/"
                )
            ),
            available_assets=[{"file_id": "17", "file_name": "part.zip"}],
            available_versions=[{"version": "2"}],
            fetched_summary=SimpleNamespace(provider_mod_id="TestTeam/TestRepo"),
            confirm_btn=Mock(),
            asset_combo=Mock(),
            version_combo=Mock(),
            manager=manager,
            game_id="test_game",
            get_selected_version=lambda: "2",
            _show_dialog_toast=Mock(),
        )
        dialog.asset_combo.get_selected.return_value = 0
        pending = []
        monkeypatch.setattr(
            provider_mod_dialog, "run_in_background", lambda *callbacks: pending.append(callbacks)
        )
        cls = (
            provider_mod_dialog.AddGitHubModDialog
            if github
            else provider_mod_dialog.AddThunderstoreModDialog
        )
        cls._update_confirm_state(dialog)
        check = (
            manager.is_github_asset_downloaded
            if github
            else manager.is_thunderstore_package_downloaded
        )
        check.assert_not_called()
        task, success, error = pending.pop()
        assert task() == "part.zip"
        assert check.call_args.args == ("test_game", uid)
        assert check.call_args.kwargs["version"] == "2"
        if github:
            assert check.call_args.kwargs["asset_id"] == "17"
            assert check.call_args.kwargs["file_name"] == "part.zip"
        success("part.zip")
        dialog.confirm_btn.set_sensitive.assert_called_with(False)
        dialog._confirm_generation += 1
        dialog.confirm_btn.reset_mock()
        success(None)
        dialog.confirm_btn.set_sensitive.assert_not_called()
        error(PermissionError("denied"))
        dialog._show_dialog_toast.assert_not_called()
    finally:
        db.close()


def test_download_navigation_resolves_browser_url_in_worker(monkeypatch):
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.gui.downloads import row

    uid = str(uuid4())
    resolver = Mock(return_value="https://github.com/TestTeam/TestRepo")
    monkeypatch.setattr(ModManager, "get_mod_browser_url", resolver)
    monkeypatch.setattr(ModManager, "__init__", lambda self: None)
    monkeypatch.setattr(ModManager, "close", lambda self: None)
    pending = []
    monkeypatch.setattr(row, "run_in_background", lambda *callbacks: pending.append(callbacks))
    opened = Mock()
    monkeypatch.setattr(row.Gio.AppInfo, "launch_default_for_uri", opened)
    widget = SimpleNamespace(
        job=SimpleNamespace(status="Downloading", game_domain="test_game", mod_uid=uid),
        _get_manager=None,
    )
    row.DownloadRow._handle_navigation(widget)
    resolver.assert_not_called()
    task, success, _error = pending.pop()
    success(task())
    resolver.assert_called_once_with("test_game", uid)
    opened.assert_called_once_with("https://github.com/TestTeam/TestRepo", None)


def test_component_disable_passes_parent_uuid_and_exact_archive(tmp_path, monkeypatch):
    from dunamodmanager.core.staging import StagingIndex
    from dunamodmanager.gui.views import deployment_health_view as health

    uid = str(uuid4())
    stage = tmp_path / f"variant_{uid}"
    index = StagingIndex({}, {uid: [stage]}, {stage}, tmp_path, {stage: "variant.zip"})
    monkeypatch.setattr(health, "build_staging_index", lambda _game: index)
    pending = []
    monkeypatch.setattr(health, "run_in_background", lambda *callbacks: pending.append(callbacks))
    view = SimpleNamespace(
        window=SimpleNamespace(),
        current_game="test_game",
        manager=Mock(),
        _destroyed=False,
        _scan_generation=0,
    )
    health.DeploymentHealthPane._on_disable_mod(view, f"{uid}::{stage.name}", "Test variant")
    task, _success, _error = pending.pop()
    task()
    view.manager.disable_mod.assert_called_once_with(
        "test_game", uid, "", "variant.zip", staging_index=index
    )
    health.DeploymentHealthPane._on_disable_mod(view, f"{uid}::other_folder", "Unknown")
    task, _success, _error = pending.pop()
    with pytest.raises(ValueError):
        task()
    assert view.manager.disable_mod.call_count == 1


def test_dependency_browser_fallback_uses_registry_uuid(monkeypatch):
    from dunamodmanager.gui.views import dependency_analyzer_pane as analyzer

    uid = str(uuid4())
    pending = []
    monkeypatch.setattr(analyzer, "run_in_background", lambda *callbacks: pending.append(callbacks))
    opened = Mock()
    monkeypatch.setattr(analyzer, "open_url", opened)
    view = SimpleNamespace(
        manager=Mock(), game_domain="test_game", _show_toast=Mock(), _destroyed=False
    )
    view.manager.get_mod_browser_url.return_value = "https://github.com/TestTeam/TestRepo"
    analyzer.DependencyAnalyzerPane._on_nexus_clicked(view, uid)
    view.manager.get_mod_browser_url.assert_not_called()
    task, success, _error = pending.pop()
    success(task())
    view.manager.get_mod_browser_url.assert_called_once_with("test_game", uid)
    opened.assert_called_once_with("https://github.com/TestTeam/TestRepo")


def test_cli_focus_selection_uses_uuid_or_name_without_database_reads(monkeypatch):
    from dunamodmanager.gui.controllers import navigation
    from dunamodmanager.gui.controllers.mod_sync import ModSyncController

    uid = str(uuid4())
    item = ModItem(mod_uid=uid, title="Test component")
    monkeypatch.setattr(navigation, "get_active_game_id", lambda: "test_game")
    monkeypatch.setattr(navigation, "_scroll_and_center_row", Mock())
    store = SimpleNamespace(get_n_items=lambda: 1, get_item=lambda _idx: item)
    window = SimpleNamespace(
        _scroll_to_mod_source_id=0,
        list_store=store,
        _search_query="",
        search_entry=Mock(),
        has_active_filters=False,
        nav_list=Mock(),
        stack=Mock(),
        selection_model=Mock(),
        details_pane=Mock(),
        column_view=Mock(),
        manager=Mock(),
        show_toast=Mock(),
    )
    window.search_entry.get_text.return_value = ""
    window.nav_list.get_first_child.return_value = None
    window.selection_model.get_n_items.return_value = 1
    window.selection_model.get_item.return_value = item
    window.mod_sync = ModSyncController(window)
    controller = navigation.NavigationController(window)
    for selection_key in (uid, "test COMPONENT"):
        controller.switch_to_mods_list("test_game", selection_key)
        window.details_pane.bind_item.assert_called_with(item)
    assert window.details_pane.bind_item.call_count == 2
    assert controller.manager.mock_calls == []


def test_update_browser_resolves_provider_registry_before_ui_actions(monkeypatch):
    from dunamodmanager.gui.controllers import update_checker as updates

    uid = str(uuid4())
    item = ModItem(mod_uid=uid, source="nexus", provider_mod_id="72", update_file_id="17")
    config = SimpleNamespace(active_game_id="test_game")
    monkeypatch.setattr(updates, "get_config", lambda: config)
    pending = []
    monkeypatch.setattr(updates, "run_in_background", lambda *callbacks: pending.append(callbacks))
    window = SimpleNamespace(current_game="test_game", manager=Mock())
    controller = updates.UpdateCheckController(window)
    resolved = Mock()
    monkeypatch.setattr(controller, "_open_update_urls_resolved", resolved)
    controller.manager.get_mod_browser_url.return_value = (
        "https://www.nexusmods.com/test_game/mods/72"
    )
    controller.manager.db.get_mod_files_all.return_value = [{"file_id": "17", "version": "2"}]
    controller.open_update_urls([item])
    assert controller.manager.mock_calls == []
    task, success, _error = pending.pop()
    provider_data = task()
    controller.manager.get_mod_browser_url.assert_called_once_with("test_game", uid)
    assert provider_data[uid]["files"][0]["file_id"] == "17"
    success(provider_data)
    resolved.assert_called_once_with([item], "test_game", provider_data)
    resolved.reset_mock()
    window.current_game = config.active_game_id = "other_game"
    success(provider_data)
    resolved.assert_not_called()
