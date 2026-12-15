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
