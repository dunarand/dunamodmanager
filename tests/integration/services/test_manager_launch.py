"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.registry import plugin_registry
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity
from tests.test_doubles import mod_identity as _mod_identity


@pytest.mark.parametrize("injected_db", [False, True])
def test_manager_context_closes_owned_resources(monkeypatch, injected_db):
    closed = []
    db = DatabaseManager(config.db_path)
    db_close = db.close
    monkeypatch.setattr(db, "close", lambda: closed.append("db"))
    monkeypatch.setattr("dunamodmanager.core.manager.DatabaseManager", lambda _: db)
    client = MagicMock()
    shared_client = MagicMock()
    monkeypatch.setattr("dunamodmanager.core.api.client.NexusAPIClient", lambda: client)
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client", shared_client)

    try:
        with ModManager(db if injected_db else None, own_nexus_client=not injected_db) as manager:
            assert manager.nexus_client is (shared_client if injected_db else client)
            service_names = (
                "nxm_service",
                "launcher_service",
                "tool_runner_service",
                "conflict_service",
                "thunderstore_service",
                "github_service",
            )
            for name in service_names:
                service = getattr(manager, name)
                close = service.close

                def record_close(name=name, close=close):
                    closed.append(name)
                    close()

                monkeypatch.setattr(service, "close", record_close)
        manager.close()

        assert closed == list(service_names) + ([] if injected_db else ["db"])
        if injected_db:
            client.close.assert_not_called()
            assert db.get_known_games() == []
        else:
            client.close.assert_called_once_with()
        shared_client.close.assert_not_called()
    finally:
        db_close()


def test_manager_rebinds_services_to_replacement_database_and_api(tmp_path, monkeypatch):
    owned_db = DatabaseManager(tmp_path / "owned.db")
    replacement = DatabaseManager(tmp_path / "replacement.db")
    owned_close = MagicMock(wraps=owned_db.close)
    replacement_close = MagicMock(wraps=replacement.close)
    monkeypatch.setattr(owned_db, "close", owned_close)
    monkeypatch.setattr(replacement, "close", replacement_close)
    monkeypatch.setattr(config, "db_path", tmp_path / "owned.db")
    monkeypatch.setattr("dunamodmanager.core.manager.DatabaseManager", lambda _: owned_db)
    first_client, second_client = MagicMock(), MagicMock()

    try:
        with ModManager() as manager:
            manager.db = owned_db
            owned_close.assert_not_called()
            manager.db = replacement
            owned_close.assert_called_once_with()
            for name in (
                "launcher_service",
                "nexus_service",
                "local_mod_scanner",
                "nxm_service",
                "mod_service",
                "dependency_service",
                "profile_service",
                "update_service",
                "repair_service",
                "activity_service",
                "offsite_service",
                "github_service",
                "thunderstore_service",
                "deploy_order_service",
                "conflict_service",
                "staging_recipe_service",
                "tool_discovery_service",
            ):
                assert getattr(manager, name).db is replacement

            manager.nexus_client = first_client
            assert manager.dependency_service.api is first_client
            assert manager.update_service.api is first_client
            manager.api = second_client
            assert manager.nexus_client is second_client
            assert manager.dependency_service.sync_service.api is second_client
            assert manager.update_service.api is second_client
        replacement_close.assert_not_called()
        first_client.close.assert_not_called()
        second_client.close.assert_not_called()
    finally:
        replacement.close()


def test_manager_defers_optional_services_until_accessed(tmp_path):
    db = DatabaseManager(tmp_path / "lazy.db")
    replacement = DatabaseManager(tmp_path / "lazy_replacement.db")
    try:
        with ModManager(db) as manager:
            assert manager.active_post_download_scheduler is None
            assert manager._github_service is None
            assert manager._thunderstore_service is None
            assert manager._conflict_service is None
            assert manager._dmm_update_service is None
            # Rebinding db must not eagerly construct untouched services.
            manager.db = replacement
            assert manager.db is replacement
            assert manager._github_service is None
            assert manager._conflict_service is None
        # Closing must not instantiate untouched services either.
        assert manager.active_post_download_scheduler is None
        assert manager._github_service is None
    finally:
        replacement.close()
        db.close()


# ── get_known_games ──────────────────────────────────────────────────────────


def test_save_api_key_delegates_to_set_api_key(tmp_path: Path, request) -> None:
    """save_api_key delegates to core.api.set_api_key."""
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        # Patch in the manager namespace: set_api_key is imported there
        patch("dunamodmanager.core.manager.set_api_key") as mock_set,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.save_api_key("my_secret_key")

    mock_set.assert_called_once_with("my_secret_key")


def test_get_api_key_delegates_to_get_api_key(tmp_path: Path, request) -> None:
    """get_api_key delegates to core.api.get_api_key."""
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        # Patch in the manager namespace: get_api_key is imported there
        patch(
            "dunamodmanager.core.manager.get_api_key",
            return_value="retrieved_key",
        ),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        key = manager.get_api_key()

    assert key == "retrieved_key"


def test_handle_nxm_url_duplicate_notifies_on_error(tmp_path: Path, request) -> None:
    """handle_nxm_url calls on_error with detailed duplicate message."""
    parent_1 = _fixture_uid("100")
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    fname = "mod_100_archive.zip"
    (dl_dir / fname).write_bytes(b"archive-data")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_download_dir.return_value = dl_dir

    mock_client = MagicMock()
    mock_client.hourly_remaining = 100
    mock_client.daily_remaining = 1000
    mock_client.get_mod_files.return_value = {
        "files": [
            {
                "file_id": 101,
                "file_name": fname,
                "name": "Test file",
                "version": "1",
                "category_id": 1,
                "category_name": "MAIN",
                "size_kb": 1,
                "uploaded_timestamp": 1,
            }
        ],
        "file_updates": [],
    }

    mock_downloader = MagicMock()
    error_callback = MagicMock()

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.api.nexus_client", mock_client),
        patch("dunamodmanager.core.downloader.downloader", mock_downloader),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "test_game", "100")
        _mod_identity(manager.db, "test_game", "100")
        parent_1 = _mod_identity(manager.db, "test_game", "100")
        manager.db.save_downloaded_archive("test_game", parent_1, "101", fname, 1024, "")

        manager.handle_nxm_url(
            "nxm://test_game/mods/100/files/101?key=abc&expires=123",
            on_error=error_callback,
        )

    error_callback.assert_called_once()
    assert "already downloaded" in error_callback.call_args[0][0]
    assert fname in error_callback.call_args[0][0]
    mock_downloader.queue_download.assert_not_called()


def test_manager_launch_game_via_steam_url(tmp_path: Path, request) -> None:
    deploy_dir = tmp_path / "game_root"
    deploy_dir.mkdir(parents=True)

    plugin = next(p for p in plugin_registry.get_all_plugins() if p.steam_app_id)
    plugin.deployment_root = deploy_dir

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("webbrowser.open", return_value=True) as mock_open,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.launch_game(plugin.display_name)
        mock_open.assert_called_once_with(f"steam://rungameid/{plugin.steam_app_id}")


def test_manager_launch_game_auto_detect_steam(tmp_path: Path, request) -> None:
    steamapps = tmp_path / "steamapps"
    steamapps.mkdir(parents=True)
    common_dir = steamapps / "common" / "MyCustomGame"
    common_dir.mkdir(parents=True)

    acf_file = steamapps / "appmanifest_99999.acf"
    acf_file.write_text('"AppState" { "installdir" "MyCustomGame" }')

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    custom_plugin = BaseGamePlugin(
        game_id="custom",
        domain_name="custom",
        display_name="Custom Game",
        deployment_root=common_dir,
        steam_app_id=None,
    )

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch.object(plugin_registry, "get_plugin", return_value=custom_plugin),
        patch("webbrowser.open", return_value=True) as mock_open,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.launch_game("custom")
        mock_open.assert_called_once_with("steam://rungameid/99999")


def test_manager_launch_game_fallback_binary(tmp_path: Path, request) -> None:
    deploy_dir = tmp_path / "non_steam_game"
    deploy_dir.mkdir(parents=True)
    exe_file = deploy_dir / "game"
    exe_file.write_text("#!/bin/sh\nexit 0\n")
    exe_file.chmod(0o755)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    custom_plugin = BaseGamePlugin(
        game_id="custom",
        domain_name="custom",
        display_name="Custom Game",
        deployment_root=deploy_dir,
        exe_names=[exe_file.name],
        steam_app_id=None,
    )

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch.object(plugin_registry, "get_plugin", return_value=custom_plugin),
        patch("subprocess.Popen") as mock_popen,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.launch_game("custom")
        mock_popen.assert_called_once_with([str(exe_file)], cwd=str(deploy_dir))


def test_manager_launch_game_steam_binary_fallback(tmp_path: Path, request) -> None:
    deploy_dir = tmp_path / "steam_game"
    deploy_dir.mkdir(parents=True)

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    custom_plugin = BaseGamePlugin(
        game_id="custom",
        domain_name="custom",
        display_name="Custom Game",
        deployment_root=deploy_dir,
        steam_app_id="12345",
    )

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch.object(plugin_registry, "get_plugin", return_value=custom_plugin),
        patch("webbrowser.open", return_value=False),
        patch("shutil.which", return_value="/usr/bin/steam"),
        patch("subprocess.Popen") as mock_popen,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.launch_game("custom")
        mock_popen.assert_called_once_with(["/usr/bin/steam", "steam://rungameid/12345"])
        assert mock_popen.called


def test_manager_launch_game_not_found(tmp_path: Path, request) -> None:
    deploy_dir = tmp_path / "empty_game_root"
    deploy_dir.mkdir(parents=True)

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"

    from dunamodmanager.core.plugins.base import BaseGamePlugin

    custom_plugin = BaseGamePlugin(
        game_id="custom",
        domain_name="custom",
        display_name="Custom Game",
        deployment_root=deploy_dir,
        exe_names=["game.exe"],
        steam_app_id=None,
    )

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch.object(plugin_registry, "get_plugin", return_value=custom_plugin),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        with pytest.raises(FileNotFoundError, match="Could not locate game"):
            manager.launch_game("custom")


def test_manager_launcher_and_nexus_services(tmp_path: Path, request) -> None:
    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    assert hasattr(manager, "launcher_service")
    assert hasattr(manager, "nexus_service")

    with (
        patch.object(manager.launcher_service, "launch_game") as mock_launch,
        patch.object(manager.nexus_service, "batch_mod_action") as mock_batch,
    ):
        manager.launch_game("Test Game")
        mock_launch.assert_called_once_with("Test Game")

        manager.batch_nexus_action("Test Game", ["101"], "endorse")
        mock_batch.assert_called_once_with("Test Game", ["101"], "endorse")


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))
