"""Unit tests for ModManager (core/manager.py)."""

from pathlib import Path
from unittest.mock import MagicMock, patch

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from tests.integration.identity_helpers import arrange_mod_identity as _arrange_identity

# ── get_known_games ──────────────────────────────────────────────────────────


def test_get_unrecognized_items_and_allow(tmp_path: Path, request) -> None:
    parent_1 = _fixture_uid("42")
    deployment_root = tmp_path / "game_dir"
    deployment_root.mkdir()
    (deployment_root / "bin").mkdir()
    (deployment_root / "r6").mkdir()

    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    mod_dir = staging_root / f"Test_Mod_{parent_1}"
    mod_dir.mkdir()
    (mod_dir / "r6").mkdir()
    (mod_dir / "custom_extension").mkdir()
    (mod_dir / "custom_extension" / "payload.bin").write_bytes(b"custom content")

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deployment_root
    plugin.allowed_custom_folders = []
    plugin.deployment_rules = [DeploymentRule("r6/**", "symlink"), DeploymentRule("**", "ignore")]

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_staging_dir.return_value = staging_root

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "test_game", "42")
        # Reset vanilla dirs cache
        manager._vanilla_dirs_cache.clear()

        unrec = manager.get_unrecognized_items("Test Game", parent_1, "Test Mod")
        assert unrec == ["custom_extension"]
        assert not manager.validate_mod_structure("Test Game", parent_1, "Test Mod")

        # Allow the custom folder
        manager.allow_custom_folders("Test Game", ["custom_extension"])
        assert "custom_extension" in plugin.allowed_custom_folders

        assert manager.validate_mod_structure("Test Game", parent_1, "Test Mod")


def test_get_unrecognized_items_with_zip_and_files(tmp_path: Path, request) -> None:
    """Test detecting straight zip files and unrecognized root files."""
    parent_1 = _fixture_uid("101")
    staging_dir = tmp_path / "staging" / "test_game"
    deploy_dir = tmp_path / "deploy" / "test_game"
    deploy_dir.mkdir(parents=True)
    (deploy_dir / "r6").mkdir()
    (deploy_dir / "test_game.exe").touch()

    plugin = plugin_registry.get_plugin("Test Game")
    plugin.deployment_root = deploy_dir
    plugin.allowed_custom_folders = []
    plugin.deployment_rules = [DeploymentRule("r6/**", "symlink"), DeploymentRule("**", "ignore")]

    # Create mod staging directory with a top-level zip,
    # an unrecognized dir, and a valid dir
    mod_dir = staging_dir / f"BadMod_{parent_1}"
    mod_dir.mkdir(parents=True)
    (mod_dir / "r6").mkdir()
    (mod_dir / "NestedMod.zip").write_text("dummy zip content")
    (mod_dir / "RandomFolder").mkdir()
    (mod_dir / "RandomFolder" / "payload.bin").write_bytes(b"unknown content")
    (mod_dir / "loose_file.bin").write_text("random")

    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.get_game_staging_dir.return_value = staging_dir

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.staging.config", mock_config),
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "test_game", "101")
        unrec = manager.get_unrecognized_items("Test Game", parent_1, "BadMod")
        assert "NestedMod.zip" in unrec
        assert "RandomFolder" in unrec
        assert "loose_file.bin" in unrec
        assert "r6" not in unrec
        assert manager.validate_mod_structure("Test Game", parent_1, "BadMod") is False


def test_manager_verify_and_repair_methods(tmp_path: Path, request) -> None:
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test_verify.db"

    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(mock_config.db_path)
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    parent_3 = _mod_identity(db, "test_game", "200")

    with (
        patch("dunamodmanager.core.manager.config", mock_config),
        patch("dunamodmanager.core.manager.DatabaseManager", return_value=db),
        patch("dunamodmanager.core.verifier.verify_game_deployment") as mock_v,
        patch("dunamodmanager.core.verifier.repair_mod_deployment") as mock_r,
    ):
        manager = ModManager()
        request.addfinalizer(manager.close)
        manager.db = db

        # Test verify_game_deployment
        manager.verify_game_deployment("Test Game")
        mock_v.assert_called_once_with("Test Game", skip_ignored=True, manager=manager)

        # Test ignore repair
        manager.ignore_mod_repair("Test Game", parent_1, ignored=True)
        assert db.is_mod_repair_ignored("test_game", parent_1) is True

        manager.ignore_mods_repair_batch("Test Game", [parent_2, parent_3], ignored=True)
        assert db.get_ignored_repairs("test_game") == {parent_1, parent_2, parent_3}

        # Test repair batch
        manager.get_local_mods = MagicMock(
            return_value=[
                {
                    "mod_uid": parent_2,
                    "title": "Mod 100",
                    "active_file_name": "m100.zip",
                }
            ]
        )
        mock_r.return_value = True
        repaired = manager.repair_mods_batch("Test Game", [parent_2])
        assert repaired == [parent_2]
        mock_r.assert_called_once_with(
            "Test Game",
            parent_2,
            "Mod 100",
            "m100.zip",
            conflict_service=manager.conflict_service,
            require_enabled=True,
        )


def test_get_active_dependents_for_mods(tmp_path: Path, request) -> None:
    """Test get_active_dependents_for_mods correctly identifies enabled/staged dependents."""
    parent_1 = _fixture_uid("20")
    parent_2 = _fixture_uid("10")
    mock_config = MagicMock()
    mock_config.db_path = tmp_path / "test.db"
    mock_config.active_game_id = "Test Game"
    mock_config.get_game_download_dir.return_value = tmp_path / "downloads"

    with patch("dunamodmanager.core.manager.config", mock_config):
        manager = ModManager()
        request.addfinalizer(manager.close)
        _arrange_identity(manager.db, parent_1, "test_game", "20")
        _arrange_identity(manager.db, parent_2, "test_game", "10")
        # Mod 10 is required by Mod 20 (which is Enabled)
        manager.db.save_mod_requirements(
            "test_game",
            parent_1,
            [{"req_mod_uid": parent_2, "req_mod_name": "Core Extender"}],
        )
        manager.db.save_mod_metadata(
            "test_game",
            parent_1,
            {"name": "Dependent Mod"},
        )

        with patch.object(manager, "get_local_mods") as mock_local:
            mock_local.return_value = [
                {"mod_uid": parent_2, "title": "Core Extender", "active_status": "Enabled"},
                {"mod_uid": parent_1, "title": "Dependent Mod", "active_status": "Enabled"},
            ]
            active_deps = manager.get_active_dependents_for_mods("Test Game", [parent_2])
            assert parent_2 in active_deps
            assert len(active_deps[parent_2]) == 1
            assert active_deps[parent_2][0]["name"] == "Dependent Mod"

            # Mod 20 has no dependents
            active_deps_20 = manager.get_active_dependents_for_mods("Test Game", [parent_1])
            assert parent_1 not in active_deps_20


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
