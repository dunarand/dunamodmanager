"""Integration tests for ManifestSyncService dirty-state tracking, sync, and launch guard."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.manifest.sync_service import (
    ManifestSyncService,
    ManifestSyncStatus,
)


def _setup_test_plugin(game_dir: Path, out_filename: str = "mod_order.txt") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=game_dir,
        exe_names=["game"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="text_lines",
            output_file=out_filename,
            backup_retention=3,
        ),
    )


def test_manifest_sync_service_lifecycle(tmp_path: Path) -> None:
    parent_1 = _fixture_uid("mod_1")
    parent_2 = _fixture_uid("mod_2")
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()

    plugin = _setup_test_plugin(game_dir, "mod_order.txt")

    mock_db = MagicMock()
    mock_deploy_order_svc = MagicMock()
    mock_deploy_order_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "name": "First Mod", "order_index": 100, "enabled": True},
        {"mod_uid": parent_2, "name": "Second Mod", "order_index": 200, "enabled": True},
    ]

    svc = ManifestSyncService(db=mock_db, deploy_order_service=mock_deploy_order_svc)

    # 1. Target file does not exist yet -> MISSING_FILE
    status = svc.check_sync_state(plugin)
    assert status == ManifestSyncStatus.MISSING_FILE

    # 2. Sync manifest -> Writes file
    ok = svc.sync_manifest(plugin)
    assert ok is True
    target_path = game_dir / "mod_order.txt"
    assert target_path.exists()
    assert target_path.read_text(encoding="utf-8") == "First Mod\nSecond Mod\n"

    # 3. Now checked state -> SYNCED
    status_synced = svc.check_sync_state(plugin)
    assert status_synced == ManifestSyncStatus.SYNCED

    # 4. Mod order changes in memory -> DESYNCED
    mock_deploy_order_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_2, "name": "Second Mod", "order_index": 100, "enabled": True},
        {"mod_uid": parent_1, "name": "First Mod", "order_index": 200, "enabled": True},
    ]
    status_desynced = svc.check_sync_state(plugin)
    assert status_desynced == ManifestSyncStatus.DESYNCED

    # 5. Read on-disk order
    order_on_disk = svc.read_manifest_order(plugin)
    assert order_on_disk == ["First Mod", "Second Mod"]


def test_game_launcher_pre_launch_manifest_guard(tmp_path: Path) -> None:
    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()
    plugin = _setup_test_plugin(game_dir, "loadorder.txt")
    executable = game_dir / plugin.exe_names[0]
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)

    mock_db = MagicMock()
    mock_proton = MagicMock()
    mock_proton.is_steam_running.return_value = True

    launcher = GameLauncherService(db=mock_db, proton_service=mock_proton)

    # Mock ManifestSyncService to assert it gets called before launch
    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.find_plugin", return_value=plugin
        ),
        patch(
            "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService.check_sync_state"
        ) as mock_check,
        patch(
            "dunamodmanager.core.services.manifest.sync_service.ManifestSyncService.sync_manifest"
        ) as mock_sync,
        patch("subprocess.Popen") as mock_popen,
    ):
        mock_check.return_value = ManifestSyncStatus.DESYNCED
        mock_sync.return_value = True
        mock_popen.return_value = MagicMock()

        launcher.launch_game("test_domain", db=mock_db)

        # Pre-launch guard should have checked sync state and triggered sync
        mock_check.assert_called_once()
        mock_sync.assert_called_once()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
