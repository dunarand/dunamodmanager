"""Unit tests for mod version selection, state preservation, and update tracking."""

import zipfile
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.manager import ModManager
from tests.unit.identity_support import seed_identity

MOD_UID_1 = "22012d30-e1d4-5495-8807-001d27175717"
MOD_UID_2 = "304917ab-cd61-5e75-91f9-e143bcee4922"


@pytest.fixture
def version_env(isolated_db, test_plugin):
    """Set up an isolated test environment for ModManager version operations."""
    domain = test_plugin.domain_name
    seed_identity(isolated_db, MOD_UID_1, domain)
    seed_identity(isolated_db, MOD_UID_2, domain)

    for version in (1, 2):
        name = f"mod_v{version}.zip"
        with zipfile.ZipFile(config.get_game_download_dir(domain) / name, "w") as archive:
            archive.writestr("mods/payload.txt", f"version {version}")
        isolated_db.save_local_file(domain, MOD_UID_1, name, "Downloaded")

    with ModManager(db=isolated_db) as manager:
        yield {
            "manager": manager,
            "game_domain": domain,
            "game_name": test_plugin.game_id,
            "deployment_root": test_plugin.deployment_root,
        }


def test_version_state_preservation(version_env: dict):
    """Test that set_active_version preserves previous status when enabled."""
    manager: ModManager = version_env["manager"]
    game_name = version_env["game_name"]
    domain = version_env["game_domain"]

    manager.enable_mod(game_name, MOD_UID_1, "TestMod", "mod_v1.zip")
    manager.db.set_active_file(domain, MOD_UID_1, "TestMod", "mod_v1.zip")
    deployed = version_env["deployment_root"] / "mods/payload.txt"
    assert deployed.read_text() == "version 1"

    # Change active version to mod_v2.zip with preserve_status=True
    result = manager.set_active_version(
        game_name,
        MOD_UID_1,
        "TestMod",
        "mod_v2.zip",
        preserve_status=True,
    )

    assert result["replaced_files"] == ["mod_v1.zip"]
    assert manager.db.get_local_file_status(domain, "mod_v1.zip") == "Downloaded"
    assert manager.db.get_local_file_status(domain, "mod_v2.zip") == "Enabled"
    options = manager.db.get_mod_user_options(domain, mod_uid=MOD_UID_1)
    assert options[f"{MOD_UID_1}_TestMod"]["active_file_name"] == "mod_v2.zip"
    assert deployed.read_text() == "version 2"


def test_active_version_selection_noop_guard(version_env: dict):
    """Test that selecting the currently active version is a safe no-op."""
    manager: ModManager = version_env["manager"]
    game_name = version_env["game_name"]
    domain = version_env["game_domain"]

    manager.enable_mod = MagicMock()
    manager.stage_mod = MagicMock()
    manager.unstage_mod = MagicMock()

    # Existing active file is mod_v1.zip with status Enabled
    manager.db.update_local_file_status(domain, "mod_v1.zip", "Enabled")
    manager.db.set_active_file(domain, MOD_UID_1, "TestMod", "mod_v1.zip")

    # Select the same version mod_v1.zip
    res = manager.set_active_version(game_name, MOD_UID_1, "TestMod", "mod_v1.zip")

    assert res["active_file"] == "mod_v1.zip"
    assert res["status"] == "Enabled"
    assert res["replaced_files"] == []
    options = manager.db.get_mod_user_options(domain, mod_uid=MOD_UID_1)
    assert options[f"{MOD_UID_1}_TestMod"]["active_file_name"] == "mod_v1.zip"
    assert manager.db.get_local_file_status(domain, "mod_v1.zip") == "Enabled"
    assert manager.db.get_local_file_status(domain, "mod_v2.zip") == "Downloaded"
    manager.enable_mod.assert_not_called()
    manager.stage_mod.assert_not_called()
    manager.unstage_mod.assert_not_called()


def test_ignore_updates_tracking(version_env: dict):
    """Test toggling and persisting update ignore status."""
    manager: ModManager = version_env["manager"]
    game_name = version_env["game_name"]

    assert not manager.is_mod_update_ignored(game_name, MOD_UID_2)

    # Toggle ignore on
    new_state = manager.toggle_mod_update_ignored(game_name, MOD_UID_2)
    assert new_state is True
    assert manager.is_mod_update_ignored(game_name, MOD_UID_2)

    all_ignored = manager.get_all_ignored_updates(game_name)
    assert MOD_UID_2 in all_ignored

    # Toggle ignore off
    new_state2 = manager.toggle_mod_update_ignored(game_name, MOD_UID_2)
    assert new_state2 is False
    assert not manager.is_mod_update_ignored(game_name, MOD_UID_2)
