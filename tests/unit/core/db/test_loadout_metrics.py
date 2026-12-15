"""Unit tests for centralized game loadout and profile metrics architecture."""

from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.services.profile_service import ProfileService
from tests.unit.identity_support import seed_identity


def test_get_game_loadout_metrics_canonical(isolated_db):
    """Verify get_game_loadout_metrics correctly joins mod_user_options with local_files."""
    repo = LocalFilesRepo(isolated_db.conn_mgr)
    game_id = "test_game"

    # Mod 1: Enabled multi-file mod (active: file1.zip, optional: file1_opt.zip)
    seed_identity(repo, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", game_id)
    repo.save_local_file(
        game_id, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "file1.zip", ModStatus.ENABLED
    )
    seed_identity(repo, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", game_id)
    repo.save_local_file(
        game_id, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "file1_opt.zip", ModStatus.DOWNLOADED
    )
    seed_identity(repo, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", game_id)
    repo.set_active_file(game_id, "8d5699c8-8534-5c29-9f9f-17eb2662aae8", "Mod One", "file1.zip")

    # Mod 2: Disabled mod
    seed_identity(repo, "9843189b-edb8-51dc-be40-602089fb1754", game_id)
    repo.save_local_file(
        game_id, "9843189b-edb8-51dc-be40-602089fb1754", "file2.zip", ModStatus.DISABLED
    )
    seed_identity(repo, "9843189b-edb8-51dc-be40-602089fb1754", game_id)
    repo.set_active_file(game_id, "9843189b-edb8-51dc-be40-602089fb1754", "Mod Two", "file2.zip")

    # Mod 3: Active Tool
    seed_identity(repo, "71a5c5c7-bd45-5775-ad0c-3240ab3a5204", game_id)
    repo.save_local_file(
        game_id, "71a5c5c7-bd45-5775-ad0c-3240ab3a5204", "tool.zip", ModStatus.ACTIVE_TOOL
    )
    seed_identity(repo, "71a5c5c7-bd45-5775-ad0c-3240ab3a5204", game_id)
    repo.set_active_file(game_id, "71a5c5c7-bd45-5775-ad0c-3240ab3a5204", "Tool Mod", "tool.zip")

    # Mod 4: Downloaded only
    seed_identity(repo, "4e393b32-8d39-59d9-af99-1afd8007d080", game_id)
    repo.save_local_file(
        game_id, "4e393b32-8d39-59d9-af99-1afd8007d080", "dl.zip", ModStatus.DOWNLOADED
    )
    seed_identity(repo, "4e393b32-8d39-59d9-af99-1afd8007d080", game_id)
    repo.set_active_file(game_id, "4e393b32-8d39-59d9-af99-1afd8007d080", "DL Mod", "dl.zip")

    metrics = repo.get_game_loadout_metrics(game_id)
    assert metrics["total_mods"] == 4
    assert metrics["total_nexus_mods"] == 4
    assert metrics["enabled_mods"] == 1
    assert metrics["disabled_mods"] == 1
    assert metrics["active_tools"] == 1
    assert metrics["downloaded_mods"] == 1
    assert metrics["total_files"] == 5

    # Check cache hit returns identical metrics
    cached_metrics = repo.get_game_loadout_metrics(game_id)
    assert cached_metrics == metrics

    # Invalidation on status update
    repo.update_local_file_status(game_id, "file2.zip", ModStatus.ENABLED)
    updated = repo.get_game_loadout_metrics(game_id)
    assert updated["enabled_mods"] == 2
    assert updated["disabled_mods"] == 0


def test_get_game_loadout_metrics_fallback_without_user_options(isolated_db):
    """Verify get_game_loadout_metrics falls back gracefully if mod_user_options is empty."""
    repo = LocalFilesRepo(isolated_db.conn_mgr)
    game_id = "test_game_fallback"

    seed_identity(repo, "15d1ed71-0276-5632-8a50-73447bf8d6fb", game_id)
    repo.save_local_file(
        game_id, "15d1ed71-0276-5632-8a50-73447bf8d6fb", "f1.zip", ModStatus.ENABLED
    )
    seed_identity(repo, "31b31562-6b59-5acc-bb3f-89c86a2a9dae", game_id)
    repo.save_local_file(
        game_id, "31b31562-6b59-5acc-bb3f-89c86a2a9dae", "f2.zip", ModStatus.DISABLED
    )
    seed_identity(repo, "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571", game_id)
    repo.save_local_file(
        game_id, "16f9c2ab-bc2d-58a2-9b29-41ae8ce22571", "f3.zip", ModStatus.ACTIVE_TOOL
    )

    metrics = repo.get_game_loadout_metrics(game_id)
    assert metrics["total_mods"] == 3
    assert metrics["total_nexus_mods"] == 3
    assert metrics["enabled_mods"] == 1
    assert metrics["disabled_mods"] == 1
    assert metrics["active_tools"] == 1
    assert metrics["total_files"] == 3


def test_profile_metrics_repository_and_service(isolated_db):
    """Verify ProfilesRepository and ProfileService return aligned profile metrics."""
    db_mgr = isolated_db
    service = ProfileService(db_mgr)
    game_id = "testgame"

    # Setup profiles
    db_mgr.profiles.ensure_default_profile(game_id)
    db_mgr.profiles.create_profile(game_id, "secondary", "Secondary Profile")

    # Setup mods
    seed_identity(db_mgr, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", game_id)
    db_mgr.save_local_file(
        game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "main.zip", ModStatus.ENABLED
    )
    seed_identity(db_mgr, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", game_id)
    db_mgr.save_local_file(
        game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "opt.zip", ModStatus.DOWNLOADED
    )
    seed_identity(db_mgr, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", game_id)
    db_mgr.set_active_file(game_id, "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "Mod Ten", "main.zip")

    seed_identity(db_mgr, "fb13a247-cf42-5d50-ab49-290c947d9e1d", game_id)
    db_mgr.save_local_file(
        game_id, "fb13a247-cf42-5d50-ab49-290c947d9e1d", "disabled.zip", ModStatus.DISABLED
    )
    seed_identity(db_mgr, "fb13a247-cf42-5d50-ab49-290c947d9e1d", game_id)
    db_mgr.set_active_file(
        game_id, "fb13a247-cf42-5d50-ab49-290c947d9e1d", "Mod Twenty", "disabled.zip"
    )

    # Snapshot default profile states
    db_mgr.profiles.update_single_profile_state(
        game_id, "default", "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "main.zip", ModStatus.ENABLED
    )
    db_mgr.profiles.update_single_profile_state(
        game_id, "default", "7a048ce3-9001-57c2-a9a0-b5b2efbae201", "opt.zip", ModStatus.DOWNLOADED
    )
    db_mgr.profiles.update_single_profile_state(
        game_id,
        "default",
        "fb13a247-cf42-5d50-ab49-290c947d9e1d",
        "disabled.zip",
        ModStatus.DISABLED,
    )

    all_metrics = service.get_all_profile_metrics(game_id)
    assert "default" in all_metrics
    assert "secondary" in all_metrics

    # Default profile metrics reflect active files
    default_m = all_metrics["default"]
    assert default_m["total_mods"] == 2
    assert default_m["enabled_mods"] == 1
    assert default_m["disabled_mods"] == 1
    assert default_m["downloaded_mods"] == 0

    # Secondary profile has no active enabled/disabled states -> all downloaded
    sec_m = service.get_profile_metrics(game_id, "secondary")
    assert sec_m["total_mods"] == 2
    assert sec_m["enabled_mods"] == 0
    assert sec_m["disabled_mods"] == 0
    assert sec_m["downloaded_mods"] == 2
