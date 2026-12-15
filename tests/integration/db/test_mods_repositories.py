"""Targeted tests for decomposed mods repository package and backward compatibility."""

from dunamodmanager.core.db.repositories.mods import (
    DownloadHistoryRepo,
    LocalFilesRepo,
    ModMaintenanceRepo,
    ModMetadataRepo,
    ModsRepository,
)
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_metadata_repo_operations(isolated_db):
    """Verify ModMetadataRepo CRUD operations."""
    conn_mgr = isolated_db.conn_mgr
    parent_1 = _mod_identity(conn_mgr, "testgame", "100")
    repo = ModMetadataRepo(conn_mgr)
    repo.save_mod_metadata(
        "testgame",
        parent_1,
        {"name": "Test Mod", "version": "1.0", "author": "Tester"},
    )
    meta = repo.get_mod_metadata("testgame", parent_1)
    assert meta is not None
    assert meta["name"] == "Test Mod"
    assert meta["version"] == "1.0"

    # Adult status
    assert not repo.is_mod_adult("testgame", parent_1)
    repo.set_mod_adult_status("testgame", parent_1, True)
    assert repo.is_mod_adult("testgame", parent_1)

    # Categories
    repo.save_categories("testgame", [{"category_id": 1, "name": "Armor"}])
    assert repo.get_category_name("testgame", 1) == "Armor"

    # Files and update chain
    repo.save_mod_files(
        "testgame",
        parent_1,
        [{"file_id": "10", "name": "v1.0.zip", "category_id": 1}],
        [{"old_file_id": "10", "new_file_id": "20", "uploaded_timestamp": 100}],
    )
    assert repo.get_latest_file_in_update_chain("testgame", parent_1, "10") == "20"
    assert len(repo.get_mod_files_all("testgame", parent_1)) == 1

    # Delete mod
    repo.delete_mod("testgame", parent_1)
    assert repo.get_mod_metadata("testgame", parent_1) is None


def test_metadata_repo_save_batch(isolated_db):
    """Verify save_mod_metadata_batch saves multiple records in a single transaction."""
    conn_mgr = isolated_db.conn_mgr
    parent_1 = _mod_identity(conn_mgr, "testgame", "100")
    parent_2 = _mod_identity(conn_mgr, "testgame", "101")
    repo = ModMetadataRepo(conn_mgr)
    mods_repo = ModsRepository(conn_mgr)
    batch = [
        ("testgame", parent_1, {"name": "Mod 101", "version": "1.0", "author": "Author A"}),
        ("testgame", parent_2, {"name": "Mod 102", "version": "2.0", "author": "Author B"}),
    ]
    mods_repo.save_mod_metadata_batch(batch)

    meta101 = repo.get_mod_metadata("testgame", parent_1)
    assert meta101 is not None
    assert meta101["name"] == "Mod 101"

    meta102 = repo.get_mod_metadata("testgame", parent_2)
    assert meta102 is not None
    assert meta102["version"] == "2.0"


def test_local_files_repo_operations(isolated_db):
    """Verify LocalFilesRepo operations and caching."""
    conn_mgr = isolated_db.conn_mgr
    parent_1 = _mod_identity(conn_mgr, "testgame", "100")
    repo = LocalFilesRepo(conn_mgr)
    repo.save_local_file("testgame", parent_1, "archive.zip", "Enabled")
    assert repo.get_local_file_status("testgame", "archive.zip") == "Enabled"

    repo.update_local_file_status("testgame", "archive.zip", "Disabled")
    assert repo.get_local_file_status("testgame", "archive.zip") == "Disabled"

    summaries = repo.get_installed_mod_summaries("testgame")
    assert len(summaries) == 1
    assert summaries[0]["mod_uid"] == parent_1

    repo.set_active_file("testgame", parent_1, "Main", "archive.zip")
    opts = repo.get_mod_user_options("testgame")
    assert f"{parent_1}_Main" in opts
    assert opts[f"{parent_1}_Main"]["active_file_name"] == "archive.zip"

    repo.delete_mod_user_option("testgame", parent_1, "Main")
    assert f"{parent_1}_Main" not in repo.get_mod_user_options("testgame")

    repo.delete_local_file("testgame", "archive.zip")
    assert repo.get_local_file_status("testgame", "archive.zip") == "Downloaded"


def test_set_active_file_replaces_stale_title_variant_without_cleanup_churn(isolated_db):
    """Updating the title for an active file replaces the stale variant and avoids cleanup churn."""
    conn_mgr = isolated_db.conn_mgr
    mod_uid = _mod_identity(conn_mgr, "test_game", "100")
    meta_repo = ModMetadataRepo(conn_mgr)
    local_repo = LocalFilesRepo(conn_mgr)
    maint_repo = ModMaintenanceRepo(conn_mgr)

    meta_repo.save_mod_metadata("test_game", mod_uid, {"name": "Example Mod"})
    local_repo.save_local_file("test_game", mod_uid, "main_variant.zip", "Enabled")
    local_repo.save_local_file("test_game", mod_uid, "extra_variant.zip", "Enabled")

    # Initial active file stored under the bare mod title, plus a distinct sibling file.
    local_repo.set_active_file("test_game", mod_uid, "Example Mod", "main_variant.zip")
    local_repo.set_active_file(
        "test_game", mod_uid, "Example Mod · Extra Variant", "extra_variant.zip"
    )

    # Re-binding the same active file under a compound title must replace the stale title row
    # without disturbing sibling files of the same mod.
    local_repo.set_active_file(
        "test_game", mod_uid, "Example Mod · Main Variant", "main_variant.zip"
    )

    opts = local_repo.get_mod_user_options("test_game", mod_uid)
    assert set(opts.keys()) == {
        f"{mod_uid}_Example Mod · Main Variant",
        f"{mod_uid}_Example Mod · Extra Variant",
    }
    assert opts[f"{mod_uid}_Example Mod · Main Variant"]["active_file_name"] == "main_variant.zip"
    assert opts[f"{mod_uid}_Example Mod · Extra Variant"]["active_file_name"] == "extra_variant.zip"

    # Startup maintenance must not treat the updated title row as a duplicate or orphan.
    deleted = maint_repo.cleanup_orphaned_records()
    assert deleted["mod_user_options"] == 0
    assert set(local_repo.get_mod_user_options("test_game", mod_uid).keys()) == {
        f"{mod_uid}_Example Mod · Main Variant",
        f"{mod_uid}_Example Mod · Extra Variant",
    }


def test_download_history_repo_operations(isolated_db):
    """Verify DownloadHistoryRepo operations."""
    conn_mgr = isolated_db.conn_mgr
    parent_1 = _mod_identity(conn_mgr, "testgame", "100")
    repo = DownloadHistoryRepo(conn_mgr)
    repo.save_downloaded_archive("testgame", parent_1, "55", "archive.zip", 1024, "abc123md5")
    assert repo.is_archive_downloaded("testgame", parent_1, "55")
    assert repo.get_downloaded_archive_filename("testgame", parent_1, "55") == "archive.zip"
    assert repo.get_file_id_by_filename("testgame", parent_1, "archive.zip") == "55"

    count, total_size = repo.get_download_history_stats()
    assert count == 1
    assert total_size == 1024

    history = repo.get_download_history()
    assert len(history) == 1

    repo.delete_downloaded_archive_by_id("testgame", parent_1, "55")
    assert not repo.is_archive_downloaded("testgame", parent_1, "55")


def test_maintenance_repo_operations(isolated_db):
    """Verify ModMaintenanceRepo operations."""
    conn_mgr = isolated_db.conn_mgr
    parent_1 = _mod_identity(conn_mgr, "testgame", "100")
    parent_2 = _mod_identity(conn_mgr, "testgame", "101")
    repo = ModMaintenanceRepo(conn_mgr)
    assert not repo.is_mod_repair_ignored("testgame", parent_1)
    repo.set_mod_repair_ignored("testgame", parent_1, True)
    assert repo.is_mod_repair_ignored("testgame", parent_1)
    assert parent_1 in repo.get_ignored_repairs("testgame")

    repo.delete_mod_repair_ignored("testgame", parent_1)
    assert not repo.is_mod_repair_ignored("testgame", parent_1)

    # Granular file-level repair ignore
    repo.set_mod_repair_ignored("testgame", parent_2, True, rel_path="bin/x64/test.lua")
    assert repo.is_mod_repair_ignored("testgame", parent_2, rel_path="bin/x64/test.lua")
    assert not repo.is_mod_repair_ignored("testgame", parent_2, rel_path="other/path.lua")
    assert parent_2 in repo.get_ignored_repairs("testgame")
    rep_map = repo.get_ignored_repairs_map("testgame")
    assert parent_2 in rep_map
    assert "bin/x64/test.lua" in rep_map[parent_2]

    # Delete specific file ignore
    repo.set_mod_repair_ignored("testgame", parent_2, False, rel_path="bin/x64/test.lua")
    assert not repo.is_mod_repair_ignored("testgame", parent_2, rel_path="bin/x64/test.lua")

    repo.reset_mods_db("testgame")
    repo.reset_entire_db("testgame")
