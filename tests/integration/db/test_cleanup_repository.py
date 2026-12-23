"""Integration tests for CleanupRepository."""

from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_cleanup_queue_lifecycle(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_cleanup.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"

    # Initially empty
    assert len(db.cleanup.get_pending_cleanups()) == 0
    assert db.cleanup.get_cleanup_item(999) is None

    # Enqueue items
    id1 = db.cleanup.enqueue_cleanup(
        game_id, "file_removal", {"path": "r6/scripts/old.reds"}, mod_uid=parent_1
    )
    id2 = db.cleanup.enqueue_cleanup(
        game_id, "directory_purge", {"dir": "archive/pc/mod"}, mod_uid=parent_2
    )
    assert id1 > 0
    assert id2 > id1

    # Fetch pending
    pending = db.cleanup.get_pending_cleanups(limit=10)
    assert len(pending) == 2
    assert pending[0]["id"] == id1
    assert pending[0]["item_type"] == "file_removal"
    assert pending[0]["payload"] == {"path": "r6/scripts/old.reds"}
    assert pending[0]["mod_uid"] == parent_1
    assert pending[0]["status"] == "pending"

    # Fetch single item
    item = db.cleanup.get_cleanup_item(id1)
    assert item is not None
    assert item["id"] == id1
    assert item["payload"]["path"] == "r6/scripts/old.reds"

    # Mark status
    db.cleanup.mark_cleanup_status(id1, "failed", error_message="Permission denied")
    item_failed = db.cleanup.get_cleanup_item(id1)
    assert item_failed is not None
    assert item_failed["status"] == "failed"
    assert item_failed["error_message"] == "Permission denied"

    # Pending only includes 'pending' items
    remaining_pending = db.cleanup.get_pending_cleanups()
    assert len(remaining_pending) == 1
    assert remaining_pending[0]["id"] == id2

    # Delete single item
    db.cleanup.delete_cleanup_item(id1)
    assert db.cleanup.get_cleanup_item(id1) is None

    # Delete batch
    id3 = db.cleanup.enqueue_cleanup(game_id, "temp_clean", {"key": "val"})
    db.cleanup.delete_cleanup_items_batch([id2, id3])
    assert len(db.cleanup.get_pending_cleanups()) == 0


def test_delete_all_mod_subsidiary_records(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_subsidiary.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"
    mod_uid = parent_1
    other_mod_id = parent_2

    # Populate mod_metadata and subsidiary records
    db.save_mod_metadata(game_id, mod_uid, {"name": "Test Framework", "version": "1.0"})
    db.save_mod_metadata(game_id, other_mod_id, {"name": "Other Mod", "version": "1.0"})
    db.save_local_file(game_id, mod_uid, "framework.zip", "Installed")
    db.save_local_file(game_id, other_mod_id, "other.zip", "Installed")

    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO mod_files (game_id, mod_uid, file_id, name, version)
            VALUES (?, ?, ?, ?, ?)
            """,
            (game_id, mod_uid, "1001", "Test Framework-Main", "1.0"),
        )
        conn.execute(
            """
            INSERT INTO mod_file_updates (game_id, mod_uid, old_file_id, new_file_id)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, mod_uid, "1001", "1002"),
        )

    # Purge subsidiary records for mod_uid
    stats = db.cleanup.delete_all_mod_subsidiary_records(game_id, mod_uid)
    assert isinstance(stats, dict)
    assert stats.get("mod_metadata", 0) >= 1
    assert stats.get("local_files", 0) >= 1

    # Verify mod_files and mod_file_updates are completely gone (cascaded by SQLite)
    with db.get_connection() as conn:
        mf_count = conn.execute(
            "SELECT count(*) FROM mod_files WHERE game_id = ? AND mod_uid = ?",
            (game_id, mod_uid),
        ).fetchone()[0]
        mfu_count = conn.execute(
            "SELECT count(*) FROM mod_file_updates WHERE game_id = ? AND mod_uid = ?",
            (game_id, mod_uid),
        ).fetchone()[0]
    assert mf_count == 0
    assert mfu_count == 0

    # Verify other mod is untouched
    assert db.get_mod_metadata(game_id, other_mod_id) is not None
    assert db.get_local_file_status(game_id, "other.zip") == "Installed"


def test_orphan_cleanup_preserves_live_installation_with_missing_source_archive(
    tmp_path: Path, monkeypatch, request
) -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord

    db = DatabaseManager(tmp_path / "test_orphans.sqlite")
    request.addfinalizer(db.close)
    game_id = "test_game"
    downloads_root = tmp_path / "downloads"
    staging_root = tmp_path / "staging"
    deploy_root = tmp_path / "installation"
    dl_dir = downloads_root / game_id
    dl_dir.mkdir(parents=True)
    deploy_root.mkdir(parents=True)
    monkeypatch.setattr(config, "downloaded_mods_root", downloads_root)
    monkeypatch.setattr(config, "staging_root", staging_root)

    live_uid = _mod_identity(db, game_id, "100")
    present_uid = _mod_identity(db, game_id, "101")
    retired_uid = _mod_identity(db, game_id, "102")

    # Keep one tracked archive present so the download directory looks online.
    (dl_dir / "present.zip").write_bytes(b"zip")
    db.save_local_file(game_id, present_uid, "present.zip", ModStatus.DOWNLOADED)
    db.save_downloaded_archive(game_id, present_uid, "1", "present.zip", 3, "")

    # Enabled mod with live staging marker, manifest, and deployed symlink, but absent ZIP.
    stage_dir = staging_root / game_id / f"LiveMod_{live_uid}"
    stage_dir.mkdir(parents=True)
    staged_file = stage_dir / "mod.bin"
    staged_file.write_bytes(b"mod bytes")
    (stage_dir / ".dmm_staged").write_text("missing_live.zip", encoding="utf-8")
    deployed = deploy_root / "mod.bin"
    deployed.symlink_to(staged_file)
    DeploymentManifest(live_uid, "missing_live.zip", [DeploymentRecord("mod.bin", "symlink")]).save(
        stage_dir / ".dmm_manifest.json"
    )
    db.save_local_file(game_id, live_uid, "missing_live.zip", ModStatus.ENABLED)
    db.save_downloaded_archive(game_id, live_uid, "2", "missing_live.zip", 10, "")
    db.set_active_file(game_id, live_uid, "Live Mod", "missing_live.zip")

    # Genuinely retired download with no active status, staging marker, or manifest.
    db.save_local_file(game_id, retired_uid, "retired.zip", ModStatus.DOWNLOADED)
    db.save_downloaded_archive(game_id, retired_uid, "3", "retired.zip", 5, "")

    deleted = db.cleanup_orphaned_records()
    assert deleted["local_files"] == 1
    assert deleted["downloaded_archives"] == 1
    assert db.get_local_file_status(game_id, "missing_live.zip") == ModStatus.ENABLED
    assert db.is_archive_downloaded(game_id, live_uid, "2")
    assert (
        db.get_mod_user_options(game_id, mod_uid=live_uid)[f"{live_uid}_Live Mod"][
            "active_file_name"
        ]
        == "missing_live.zip"
    )
    assert db.get_existing_local_files(game_id, ["retired.zip"]) == set()
    assert not db.is_archive_downloaded(game_id, retired_uid, "3")
    assert deployed.read_bytes() == b"mod bytes"

    # Moving the download root offline preserves even a retired Download row.
    offline_root = tmp_path / "downloads_offline"
    downloads_root.rename(offline_root)
    db.save_local_file(game_id, retired_uid, "retired_offline.zip", ModStatus.DOWNLOADED)
    db.save_downloaded_archive(game_id, retired_uid, "4", "retired_offline.zip", 5, "")
    deleted_offline = db.cleanup_orphaned_records()
    assert deleted_offline["local_files"] == 0
    assert db.get_existing_local_files(game_id, ["retired_offline.zip"]) == {"retired_offline.zip"}
