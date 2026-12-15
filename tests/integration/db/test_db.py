"""Unit tests for DatabaseManager (core/db.py)."""

import sqlite3
from pathlib import Path

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.db.schema import CURRENT_SCHEMA_VERSION
from tests.integration.identity_helpers import mod_identity as _mod_identity


@pytest.fixture
def tmp_db(tmp_path: Path, request) -> DatabaseManager:
    """Return a fresh DatabaseManager backed by a temp file for each test."""
    database = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(database.close)
    return database


# ── Schema ────────────────────────────────────────────────────────────────────


def test_init_creates_tables(tmp_db: DatabaseManager) -> None:
    """Schema initialisation creates all required tables."""
    with tmp_db.get_connection() as conn:
        cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = {row["name"] for row in cur.fetchall()}

    assert "mod_metadata" in tables
    assert "mod_files" in tables
    assert "local_files" in tables
    assert "downloaded_archives" in tables
    assert "mod_overwrites" in tables


def test_double_init_is_idempotent(tmp_path: Path, request) -> None:
    """Re-initialising on the same path must not raise."""
    db_path = tmp_path / "idem.db"
    db1 = DatabaseManager(db_path)
    request.addfinalizer(db1.close)
    db2 = DatabaseManager(db_path)  # second open – must be safe
    request.addfinalizer(db2.close)
    assert db_path.exists()
    assert db1.get_all_mods("test_game") == []
    assert db2.get_all_mods("test_game") == []


def test_user_options_can_be_scoped_to_one_parent(tmp_db: DatabaseManager) -> None:
    first = _mod_identity(tmp_db, "test_game", "101")
    second = _mod_identity(tmp_db, "test_game", "102")
    tmp_db.set_active_file("test_game", first, "First", "first.zip")
    tmp_db.set_active_file("test_game", second, "Second", "second.zip")
    all_options = tmp_db.get_mod_user_options("test_game")
    assert len(all_options) == 2
    assert tmp_db.get_mod_user_options("test_game", mod_uid=first) == {
        f"{first}_First": all_options[f"{first}_First"]
    }
    assert tmp_db.get_mod_user_options("test_game", mod_uid="missing") == {}


def test_init_db_runs_only_once(tmp_path: Path, request) -> None:
    """_init_db must only be executed once per resolved database path."""
    from unittest.mock import patch

    db_path = tmp_path / "single_init.db"
    first = DatabaseManager(db_path)
    request.addfinalizer(first.close)

    with patch.object(DatabaseManager, "_init_db") as mock_init:
        second = DatabaseManager(db_path)
        request.addfinalizer(second.close)
        mock_init.assert_not_called()


# ── Mod metadata ──────────────────────────────────────────────────────────────


def test_save_and_get_mod_metadata(tmp_db: DatabaseManager) -> None:
    """Saved metadata can be retrieved unchanged."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    payload = {
        "name": "My Mod",
        "version": "1.2.3",
        "author": "Tester",
        "description": "A test mod",
        "picture_url": "https://example.com/pic.jpg",
        "category_id": 7,
        "updated_timestamp": 1234567890,
    }
    tmp_db.save_mod_metadata("test_game", parent_1, payload)

    meta = tmp_db.get_mod_metadata("test_game", parent_1)
    assert meta is not None
    assert meta["name"] == "My Mod"
    assert meta["version"] == "1.2.3"
    assert meta["author"] == "Tester"


def test_get_mod_metadata_returns_none_when_missing(
    tmp_db: DatabaseManager,
) -> None:
    """Missing metadata returns None instead of raising."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    result = tmp_db.get_mod_metadata("other_game", parent_1)
    assert result is None


def test_save_mod_metadata_upserts(tmp_db: DatabaseManager) -> None:
    """Saving twice updates the existing row."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_mod_metadata("other_game", parent_1, {"name": "Old Name", "version": "0.1"})
    tmp_db.save_mod_metadata("other_game", parent_1, {"name": "New Name", "version": "0.2"})
    meta = tmp_db.get_mod_metadata("other_game", parent_1)
    assert meta is not None
    assert meta["name"] == "New Name"
    assert meta["version"] == "0.2"


# ── Local files ───────────────────────────────────────────────────────────────


def test_save_and_get_local_file_status(tmp_db: DatabaseManager) -> None:
    """Saved local file status can be retrieved."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_local_file("test_game", parent_1, "mod_file_v1.zip", "Downloaded")
    status = tmp_db.get_local_file_status("test_game", "mod_file_v1.zip")
    assert status == "Downloaded"


def test_get_local_file_status_default_when_missing(
    tmp_db: DatabaseManager,
) -> None:
    """get_local_file_status returns the default 'Downloaded' for missing rows.

    Note: the DB implementation returns 'Downloaded' as a default sentinel
    rather than None. This is intentional — callers treat a missing file the
    same as a freshly-downloaded one.
    """
    status = tmp_db.get_local_file_status("other_game", "ghost.zip")
    assert status == "Downloaded"


def test_update_local_file_status(tmp_db: DatabaseManager) -> None:
    """Status transitions are persisted correctly."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_local_file("other_game", parent_1, "file.zip", "Downloaded")
    tmp_db.update_local_file_status("other_game", "file.zip", "Disabled")
    assert tmp_db.get_local_file_status("other_game", "file.zip") == "Disabled"


def test_update_local_files_status_batch(tmp_db: DatabaseManager) -> None:
    """Batch status updates are persisted correctly in a single transaction."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    parent_2 = _mod_identity(tmp_db, "other_game", "101")
    tmp_db.save_local_file("other_game", parent_1, "f1.zip", "Downloaded")
    tmp_db.save_local_file("other_game", parent_2, "f2.zip", "Downloaded")
    tmp_db.update_local_files_status_batch(
        "other_game", [("f1.zip", "Enabled"), ("f2.zip", "Disabled")]
    )
    assert tmp_db.get_local_file_status("other_game", "f1.zip") == "Enabled"
    assert tmp_db.get_local_file_status("other_game", "f2.zip") == "Disabled"


def test_delete_local_file_removes_db_record(
    tmp_db: DatabaseManager,
) -> None:
    """After deletion, the status query returns the default sentinel value."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_local_file("other_game", parent_1, "del_me.zip", "Enabled")
    # First confirm the record exists with a non-default status
    assert tmp_db.get_local_file_status("other_game", "del_me.zip") == "Enabled"

    tmp_db.delete_local_file("other_game", "del_me.zip")
    # After deletion the default sentinel is returned, not the old value
    assert tmp_db.get_local_file_status("other_game", "del_me.zip") == "Downloaded"


def test_delete_local_file_row_gone_in_raw_query(
    tmp_db: DatabaseManager,
) -> None:
    """After deletion the row is physically absent from the table."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_local_file("other_game", parent_1, "gone.zip", "Disabled")
    tmp_db.delete_local_file("other_game", "gone.zip")

    with tmp_db.get_connection() as conn:
        cur = conn.execute(
            "SELECT 1 FROM local_files WHERE game_id=? AND file_name=?",
            ("other_game", "gone.zip"),
        )
        assert cur.fetchone() is None


# ── Downloaded archives ──────────────────────────────────────────────────────


def test_save_and_check_downloaded_archive(tmp_db: DatabaseManager) -> None:
    """is_archive_downloaded returns True after saving."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_downloaded_archive(
        game_id="test_game",
        mod_uid=parent_1,
        file_id="888",
        file_name="archive.zip",
        file_size=1024,
        md5_hash="abc123",
    )
    assert tmp_db.is_archive_downloaded("test_game", parent_1, "888")


def test_is_archive_downloaded_false_when_missing(
    tmp_db: DatabaseManager,
) -> None:
    """is_archive_downloaded returns False for unknown IDs."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    assert not tmp_db.is_archive_downloaded("other_game", parent_1, "0")


def test_get_downloaded_archive_filename(tmp_db: DatabaseManager) -> None:
    """Correct filename is returned after saving."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_downloaded_archive(
        game_id="other_game",
        mod_uid=parent_1,
        file_id="20",
        file_name="mod.zip",
        file_size=512,
        md5_hash="",
    )
    name = tmp_db.get_downloaded_archive_filename("other_game", parent_1, "20")
    assert name == "mod.zip"


def test_get_downloaded_archive_filename_returns_none_when_missing(
    tmp_db: DatabaseManager,
) -> None:
    """Returns None when the archive does not exist."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    assert tmp_db.get_downloaded_archive_filename("other_game", parent_1, "0") is None


def test_delete_downloaded_archive_by_id(tmp_db: DatabaseManager) -> None:
    """Deleted archive no longer shows up in is_archive_downloaded."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_downloaded_archive(
        game_id="other_game",
        mod_uid=parent_1,
        file_id="2",
        file_name="x.zip",
        file_size=0,
        md5_hash="",
    )
    tmp_db.delete_downloaded_archive_by_id("other_game", parent_1, "2")
    assert not tmp_db.is_archive_downloaded("other_game", parent_1, "2")


def test_delete_downloaded_archive_by_name(tmp_db: DatabaseManager) -> None:
    """Archive can be removed by filename lookup."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_downloaded_archive(
        game_id="other_game",
        mod_uid=parent_1,
        file_id="4",
        file_name="byname.zip",
        file_size=0,
        md5_hash="",
    )
    tmp_db.delete_downloaded_archive_by_name("other_game", "byname.zip")
    assert not tmp_db.is_archive_downloaded("other_game", parent_1, "4")


def test_get_download_history_ordered(tmp_db: DatabaseManager) -> None:
    """Download history is returned sorted by descending timestamp."""
    # Insert two archives with known timestamps directly to avoid sleep
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    parent_2 = _mod_identity(tmp_db, "other_game", "101")
    with tmp_db.get_connection() as conn:
        conn.execute(
            "INSERT INTO downloaded_archives "
            "(game_id, mod_uid, file_id, file_name, file_size, md5_hash,"
            " downloaded_timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("other_game", parent_1, "1", "first.zip", 100, "", 1000),
        )
        conn.execute(
            "INSERT INTO downloaded_archives "
            "(game_id, mod_uid, file_id, file_name, file_size, md5_hash,"
            " downloaded_timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("other_game", parent_2, "2", "second.zip", 200, "", 2000),
        )

    history = tmp_db.get_download_history()
    assert len(history) >= 2
    # Most recent timestamp (2000) should come first
    assert history[0]["file_name"] == "second.zip"
    assert history[1]["file_name"] == "first.zip"


# ── Mod deletion ──────────────────────────────────────────────────────────────


def test_delete_mod_removes_metadata(tmp_db: DatabaseManager) -> None:
    """delete_mod removes metadata so get_mod_metadata returns None."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_mod_metadata("other_game", parent_1, {"name": "Deletable Mod"})
    tmp_db.delete_mod("other_game", parent_1)
    assert tmp_db.get_mod_metadata("other_game", parent_1) is None


def test_delete_mod_purges_owned_records_and_preserves_identity(tmp_db: DatabaseManager) -> None:
    """Deleting library-owned records retains the permanent parent identity."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_mod_metadata("other_game", parent_1, {"name": "Deletable Mod"})
    tmp_db.save_local_file("other_game", parent_1, "deletable.zip", "Downloaded")

    tmp_db.delete_mod("other_game", parent_1)

    # Metadata is gone
    assert tmp_db.get_mod_metadata("other_game", parent_1) is None
    with tmp_db.get_connection() as conn:
        cur = conn.execute(
            "SELECT 1 FROM local_files WHERE game_id=? AND mod_uid=?",
            ("other_game", parent_1),
        )
        assert cur.fetchone() is None
    assert tmp_db.identities.get(parent_1) is not None


def test_delete_mod_user_option(tmp_db: DatabaseManager) -> None:
    """delete_mod_user_option removes options for specific title only."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.set_active_file("other_game", parent_1, "Variant A", "file_a.zip")
    tmp_db.set_active_file("other_game", parent_1, "Variant B", "file_b.zip")

    tmp_db.delete_mod_user_option("other_game", parent_1, "Variant A")
    opts = tmp_db.get_mod_user_options("other_game")
    assert f"{parent_1}_Variant A" not in opts
    assert f"{parent_1}_Variant B" in opts
    assert opts[f"{parent_1}_Variant B"]["active_file_name"] == "file_b.zip"


def test_delete_mod_cleans_user_options(tmp_db: DatabaseManager) -> None:
    """delete_mod cleans up all mod_user_options for that mod_uid."""
    parent_1 = _mod_identity(tmp_db, "other_game", "100")
    tmp_db.save_mod_metadata("other_game", parent_1, {"name": "Deletable Mod"})
    tmp_db.set_active_file("other_game", parent_1, "Variant A", "file_a.zip")
    tmp_db.set_active_file("other_game", parent_1, "Variant B", "file_b.zip")

    tmp_db.delete_mod("other_game", parent_1)
    opts = tmp_db.get_mod_user_options("other_game")
    assert f"{parent_1}_Variant A" not in opts
    assert f"{parent_1}_Variant B" not in opts


# ── Mod file updates ──────────────────────────────────────────────────────────


def test_save_mod_files_persists_files_and_updates(
    tmp_db: DatabaseManager,
) -> None:
    """save_mod_files persists both file rows and file_updates rows."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    files_data = [
        {
            "file_id": 100,
            "name": "Cool Mod 1.0",
            "version": "1.0.0",
            "category_name": "OLD_VERSION",
            "uploaded_timestamp": 1000,
        },
        {
            "file_id": 101,
            "name": "Cool Mod 2.0",
            "version": "2.0.0",
            "category_name": "MAIN",
            "uploaded_timestamp": 2000,
        },
    ]
    updates_data = [
        {
            "old_file_id": 100,
            "new_file_id": 101,
            "old_file_name": "Cool Mod 1.0",
            "new_file_name": "Cool Mod 2.0",
            "uploaded_timestamp": 2000,
        }
    ]

    tmp_db.save_mod_files("test_game", parent_1, files_data, updates_data)

    all_files = tmp_db.get_mod_files_all("test_game", parent_1)
    assert len(all_files) == 2

    updates = tmp_db.get_mod_file_updates("test_game", parent_1)
    assert len(updates) == 1
    assert updates[0]["old_file_id"] == "100"
    assert updates[0]["new_file_id"] == "101"


def test_get_latest_file_in_update_chain_single_step(
    tmp_db: DatabaseManager,
) -> None:
    """Single step chain correctly returns the new file ID."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_mod_files(
        "test_game",
        parent_1,
        [{"file_id": 100, "name": "V1"}, {"file_id": 101, "name": "V2"}],
        [{"old_file_id": 100, "new_file_id": 101, "uploaded_timestamp": 2000}],
    )
    latest = tmp_db.get_latest_file_in_update_chain("test_game", parent_1, "100")
    assert latest == "101"


def test_get_latest_file_in_update_chain_multi_step(
    tmp_db: DatabaseManager,
) -> None:
    """Multi-step chain traverses 100 -> 101 -> 102 to return 102."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_mod_files(
        "test_game",
        parent_1,
        [
            {"file_id": 100, "name": "V1"},
            {"file_id": 101, "name": "V2"},
            {"file_id": 102, "name": "V3"},
        ],
        [
            {
                "old_file_id": 100,
                "new_file_id": 101,
                "uploaded_timestamp": 2000,
            },
            {
                "old_file_id": 101,
                "new_file_id": 102,
                "uploaded_timestamp": 3000,
            },
        ],
    )
    latest = tmp_db.get_latest_file_in_update_chain("test_game", parent_1, "100")
    assert latest == "102"


def test_get_latest_file_in_update_chain_cycle_prevention(
    tmp_db: DatabaseManager,
) -> None:
    """Circular links (100 -> 101 -> 100) do not cause infinite loops."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_mod_files(
        "test_game",
        parent_1,
        [{"file_id": 100, "name": "V1"}, {"file_id": 101, "name": "V2"}],
        [
            {
                "old_file_id": 100,
                "new_file_id": 101,
                "uploaded_timestamp": 2000,
            },
            {
                "old_file_id": 101,
                "new_file_id": 100,
                "uploaded_timestamp": 3000,
            },
        ],
    )
    latest = tmp_db.get_latest_file_in_update_chain("test_game", parent_1, "100")
    assert latest == "101"


def test_get_latest_file_in_update_chain_returns_none_when_no_update(
    tmp_db: DatabaseManager,
) -> None:
    """Returns None when the file has no outgoing update."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_mod_files(
        "test_game",
        parent_1,
        [{"file_id": 101, "name": "V2"}],
        [{"old_file_id": 100, "new_file_id": 101, "uploaded_timestamp": 2000}],
    )
    assert tmp_db.get_latest_file_in_update_chain("test_game", parent_1, "101") is None


def test_schema_columns_simplified(tmp_db: DatabaseManager) -> None:
    """Verify that unused legacy columns are excluded from schema."""
    with tmp_db.get_connection() as conn:
        cur = conn.execute("PRAGMA table_info(mod_metadata)")
        meta_cols = {row["name"] for row in cur.fetchall()}
        assert "global_mod_id" not in meta_cols
        assert "local_version" not in meta_cols
        assert "file_name" not in meta_cols
        assert "status" not in meta_cols

        cur = conn.execute("PRAGMA table_info(mod_files)")
        files_cols = {row["name"] for row in cur.fetchall()}
        assert "update_chain_id" not in files_cols
        assert "update_chain_position" not in files_cols

        cur = conn.execute("PRAGMA table_info(mod_user_options)")
        user_opts_cols = {row["name"] for row in cur.fetchall()}
        assert "tags" not in user_opts_cols
        assert "is_dependency" not in user_opts_cols


def test_cleanup_orphaned_records(tmp_db, tmp_path, monkeypatch):
    """Sweep genuine dangling rows while retaining registered parent state."""
    from uuid import uuid4

    live = _mod_identity(tmp_db, "test_game", "100")
    orphan = _mod_identity(tmp_db, "test_game", "200")
    download_dir = tmp_path / "downloads" / "test_game"
    download_dir.mkdir(parents=True)
    (download_dir / "live.zip").write_bytes(b"archive")
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.downloaded_mods_root", download_dir.parent
    )
    tmp_db.save_mod_metadata("test_game", live, {"name": "Active Mod"})
    for uid in (live, orphan):
        tmp_db.save_mod_files(
            "test_game",
            uid,
            [{"file_id": "10", "name": "Main"}],
            [{"old_file_id": "10", "new_file_id": "20"}],
        )
        tmp_db.set_active_file(
            "test_game", uid, "Active Mod" if uid == live else "Orphan Mod", "live.zip"
        )
    tmp_db.save_local_file("test_game", live, "live.zip", "Downloaded")
    tmp_db.save_local_file("test_game", live, "missing.zip", "Downloaded")
    tmp_db.save_downloaded_archive("test_game", live, "10", "live.zip", 7, "")
    tmp_db.save_downloaded_archive("test_game", live, "20", "missing.zip", 7, "")
    tmp_db.record_activities(
        [
            {
                "activity_uid": str(uuid4()),
                "game_id": "test_game",
                "mod_uid": live,
                "file_id": "old",
                "category_id": 4,
                "category_name": "OLD_VERSION",
            },
            {
                "activity_uid": str(uuid4()),
                "game_id": "test_game",
                "mod_uid": live,
                "file_id": "archived",
                "category_id": 8,
                "category_name": "FILE_ARCHIVED",
            },
            {
                "activity_uid": str(uuid4()),
                "game_id": "test_game",
                "mod_uid": orphan,
                "file_id": "orphan",
                "category_id": 1,
                "category_name": "MAIN",
            },
        ]
    )
    dependency = _mod_identity(tmp_db, "test_game", "300")
    for uid in (live, orphan):
        tmp_db.requirements.add_custom_mod_requirement("test_game", uid, dependency)
        tmp_db.requirements.set_requirement_override("test_game", uid, dependency, is_ignored=True)

    # Corruption is arranged explicitly; normal writes enforce UUID foreign keys.
    with tmp_db.get_connection() as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            with conn:
                conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (orphan,))
        finally:
            conn.execute("PRAGMA foreign_keys = ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    stats = tmp_db.cleanup_orphaned_records()
    assert stats["custom_mod_requirements"] == 1
    assert stats["mod_requirement_overrides"] == 1
    with tmp_db.get_connection() as conn:
        for table in ("custom_mod_requirements", "mod_requirement_overrides"):
            rows = conn.execute(
                f"SELECT mod_uid, req_mod_uid FROM {table} WHERE game_id = ?", ("test_game",)
            ).fetchall()
            assert [tuple(row) for row in rows] == [(live, dependency)]
    assert stats["mod_files"] == 1 and stats["mod_file_updates"] == 1
    assert stats["local_files"] == 1 and stats["downloaded_archives"] == 1
    assert tmp_db.get_mod_metadata("test_game", live) is not None
    assert tmp_db.get_mod_files_all("test_game", live)
    assert tmp_db.get_mod_files_all("test_game", orphan) == []
    assert tmp_db.get_mod_file_updates("test_game", orphan) == []
    assert tmp_db.get_local_file_status("test_game", "live.zip") == "Downloaded"
    assert tmp_db.is_archive_downloaded("test_game", live, "10")
    assert not tmp_db.is_archive_downloaded("test_game", live, "20")
    assert {row["file_id"] for row in tmp_db.get_activity_feed("test_game")} == {"archived"}


def test_cleanup_mod_user_options_preserves_canonical_variants(
    tmp_db: DatabaseManager, tmp_path: Path, monkeypatch
) -> None:
    """Startup cleanup preserves canonical metadata variants and purges stale/simulated options."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    game_id = "test_game"
    dl_dir = tmp_path / "downloads" / game_id
    dl_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.downloaded_mods_root",
        dl_dir.parent,
    )

    # Mod 1: Metadata exists with name "Awesome Mod".
    # User options contain a stale shorter "Simulated Mod" title and the canonical title.
    tmp_db.save_mod_metadata(game_id, parent_1, {"name": "Awesome Mod", "version": "1.0"})
    archive1 = dl_dir / "mod1_variant.zip"
    archive1.write_bytes(b"data1")
    tmp_db.save_local_file(game_id, parent_1, "mod1_variant.zip", "Downloaded")
    tmp_db.save_downloaded_archive(game_id, parent_1, "1001", "mod1_variant.zip", 5, "")

    # Mod 2: Metadata name is "Renamed Mod".
    # Options contain an old title without dot separator and a canonical title with variant.
    tmp_db.save_mod_metadata(game_id, parent_2, {"name": "Renamed Mod", "version": "2.0"})
    archive2 = dl_dir / "mod2_comp.zip"
    archive2.write_bytes(b"data2")
    tmp_db.save_local_file(game_id, parent_2, "mod2_comp.zip", "Downloaded")
    tmp_db.save_downloaded_archive(game_id, parent_2, "1002", "mod2_comp.zip", 5, "")

    with tmp_db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, parent_1, "Simulated Mod 101 · Variant", "mod1_variant.zip"),
        )
        conn.execute(
            """
            INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, parent_1, "Awesome Mod · Variant", "mod1_variant.zip"),
        )
        conn.execute(
            """
            INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, parent_2, "Old Mod Name Pre Rename", "mod2_comp.zip"),
        )
        conn.execute(
            """
            INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name)
            VALUES (?, ?, ?, ?)
            """,
            (game_id, parent_2, "Renamed Mod · Component", "mod2_comp.zip"),
        )

    # First cleanup run should remove the 2 stale options
    stats1 = tmp_db.cleanup_orphaned_records()
    assert stats1["mod_user_options"] == 2

    # Verify canonical options survived
    opts = tmp_db.get_mod_user_options(game_id)
    assert f"{parent_1}_Awesome Mod · Variant" in opts
    assert "101_Simulated Mod 101 · Variant" not in opts
    assert f"{parent_2}_Renamed Mod · Component" in opts
    assert "102_Old Mod Name Pre Rename" not in opts

    # Second cleanup run must be idempotent and remove 0 records
    stats2 = tmp_db.cleanup_orphaned_records()
    assert stats2["mod_user_options"] == 0


# ── Database resets ───────────────────────────────────────────────────────────


def test_reset_mods_db_global(tmp_db: DatabaseManager) -> None:
    """Library groups, user choices, requirements and history survive cache clearing."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    tmp_db.save_mod_metadata("test_game", parent_1, {"name": "Mod 1", "version": "1.0"})
    tmp_db.save_mod_files(
        "test_game",
        parent_1,
        [{"file_id": 10, "name": "File 10"}],
        [{"old_file_id": 9, "new_file_id": 10}],
    )
    tmp_db.save_categories("test_game", [{"category_id": 1, "name": "Cat"}])
    tmp_db.save_local_file("test_game", parent_1, "f.zip", "Downloaded")
    tmp_db.set_active_file("test_game", parent_1, "Mod 1", "f.zip")
    tmp_db.set_mod_repair_ignored("test_game", parent_1, True)
    tmp_db.updates.set_mod_update_ignored("test_game", parent_1, "1.0", True)
    tag_id = tmp_db.tags.create_tag("test_game", "Gameplay", "#ff0000")
    tmp_db.tags.add_mod_tag("test_game", parent_1, tag_id)
    tmp_db.profiles.create_profile("test_game", "p1", "Profile 1")
    tmp_db.profiles.save_profile_state(
        "test_game",
        "p1",
        [{"mod_uid": parent_1, "file_name": "f.zip", "status": "Enabled"}],
    )

    # Dependency table & download history to verify isolation
    tmp_db.save_mod_requirements(
        "test_game", parent_1, [{"req_mod_uid": parent_2, "req_mod_name": "Req"}]
    )
    tmp_db.save_downloaded_archive("test_game", parent_1, "10", "f.zip", 100, "")

    tmp_db.reset_mods_db()

    assert tmp_db.get_mod_metadata("test_game", parent_1)["name"] == "Mod 1"
    assert len(tmp_db.get_mod_files_all("test_game", parent_1)) == 1
    assert len(tmp_db.get_mod_file_updates("test_game", parent_1)) == 1
    assert tmp_db.get_category_name("test_game", 1) is None
    options = tmp_db.get_mod_user_options("test_game")[f"{parent_1}_Mod 1"]
    assert options["active_file_name"] == "f.zip"
    assert tmp_db.is_mod_repair_ignored("test_game", parent_1)
    assert tmp_db.updates.is_mod_update_ignored("test_game", parent_1, "1.0")
    assert len(tmp_db.tags.get_tags_for_mod("test_game", parent_1)) == 1
    assert len(tmp_db.profiles.get_profile_states("test_game", "p1")) == 1

    # Deps and download history remain
    assert len(tmp_db.get_mod_requirements("test_game", parent_1)) == 1
    assert tmp_db.is_archive_downloaded("test_game", parent_1, "10") is True


@pytest.mark.parametrize("scope", [None, ""], ids=["default", "empty-scope"])
def test_reset_entire_db(tmp_db: DatabaseManager, scope: str | None) -> None:
    """reset_entire_db purges all tables across mod and dependency repositories."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    tmp_db.save_mod_metadata("test_game", parent_1, {"name": "Mod 1"})
    tmp_db.save_mod_requirements(
        "test_game", parent_1, [{"req_mod_uid": parent_2, "req_mod_name": "Req"}]
    )
    tmp_db.save_downloaded_archive("test_game", parent_1, "10", "f.zip", 100, "")

    tmp_db.reset_entire_db(scope)

    assert tmp_db.get_mod_metadata("test_game", parent_1) is None
    assert len(tmp_db.get_mod_requirements("test_game", parent_1)) == 0
    assert tmp_db.is_archive_downloaded("test_game", parent_1, "10") is False


def test_reset_mods_db_scoped(tmp_db: DatabaseManager) -> None:
    """reset_mods_db with game_id only clears records for that game."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "other_game", "101")
    tmp_db.save_mod_metadata("test_game", parent_1, {"name": "Test Game Mod"})
    tmp_db.save_mod_metadata("other_game", parent_2, {"name": "Other Game Mod"})

    tmp_db.reset_mods_db("test_game")

    assert tmp_db.get_mod_metadata("test_game", parent_1) is None
    assert tmp_db.get_mod_metadata("other_game", parent_2) is not None


def test_mod_cache_reset_rolls_back_partial_deletion(tmp_db: DatabaseManager) -> None:
    uid = _mod_identity(tmp_db, "test_game", "100")
    tmp_db.save_mod_metadata("test_game", uid, {"name": "Cached Mod"})
    tmp_db.save_mod_files("test_game", uid, [{"file_id": 10, "name": "File"}], [])
    with tmp_db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_cache_delete BEFORE DELETE ON mod_files BEGIN "
            "SELECT RAISE(ABORT, 'cache delete failed'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="cache delete failed"):
        tmp_db.reset_mods_db()
    assert tmp_db.get_mod_metadata("test_game", uid)["name"] == "Cached Mod"
    assert len(tmp_db.get_mod_files_all("test_game", uid)) == 1
    with tmp_db.get_connection() as conn:
        conn.execute("DROP TRIGGER fail_cache_delete")
    tmp_db.reset_mods_db()
    assert tmp_db.get_mod_metadata("test_game", uid) is None
    assert tmp_db.get_mod_files_all("test_game", uid) == []


def test_reset_dependency_db_global(tmp_db: DatabaseManager) -> None:
    """reset_dependency_db clears dependency tables while preserving mods."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    parent_3 = _mod_identity(tmp_db, "test_game", "102")
    parent_4 = _mod_identity(tmp_db, "test_game", "103")
    tmp_db.save_mod_metadata("test_game", parent_1, {"name": "Mod 1"})
    tmp_db.save_mod_requirements(
        "test_game",
        parent_1,
        [{"req_mod_uid": parent_2, "req_mod_name": "Req"}],
        [{"dlc_id": "dlc1", "dlc_name": "DLC"}],
    )
    tmp_db.set_requirement_override("test_game", parent_1, parent_2, True, False)
    tmp_db.set_dependency_alias("test_game", parent_2, parent_3, "Alias")
    tmp_db.add_custom_mod_requirement("test_game", parent_1, parent_4, "Custom")
    tmp_db.set_framework_override("test_game", parent_1, True)

    tmp_db.reset_dependency_db()

    assert len(tmp_db.get_mod_requirements("test_game", parent_1)) == 0
    assert len(tmp_db.get_mod_dlc_requirements("test_game", parent_1)) == 0
    assert tmp_db.has_mod_requirements_synced("test_game", parent_1) is False
    assert len(tmp_db.get_requirement_overrides("test_game", parent_1)) == 0
    assert len(tmp_db.get_dependency_aliases("test_game")) == 0
    assert len(tmp_db.get_custom_mod_requirements("test_game")) == 0
    assert tmp_db.get_framework_overrides("test_game") == {}

    # Metadata intact
    assert tmp_db.get_mod_metadata("test_game", parent_1) is not None


def test_reset_dependency_db_scoped(tmp_db: DatabaseManager) -> None:
    """reset_dependency_db with game_id only clears records for that game."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "other_game", "101")
    parent_3 = _mod_identity(tmp_db, "test_game", "102")
    parent_4 = _mod_identity(tmp_db, "other_game", "103")
    tmp_db.save_mod_requirements(
        "test_game", parent_1, [{"req_mod_uid": parent_3, "req_mod_name": "Req"}]
    )
    tmp_db.save_mod_requirements(
        "other_game", parent_2, [{"req_mod_uid": parent_4, "req_mod_name": "Req"}]
    )

    tmp_db.reset_dependency_db("test_game")

    assert len(tmp_db.get_mod_requirements("test_game", parent_1)) == 0
    assert len(tmp_db.get_mod_requirements("other_game", parent_2)) == 1


def test_reset_download_history_scoped_and_global(
    tmp_db: DatabaseManager,
) -> None:
    """reset_download_history clears records appropriately."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "other_game", "101")
    tmp_db.save_downloaded_archive("test_game", parent_1, "10", "cp.zip", 100, "")
    tmp_db.save_downloaded_archive("other_game", parent_2, "20", "sky.zip", 200, "")

    tmp_db.reset_download_history("test_game")
    assert tmp_db.is_archive_downloaded("test_game", parent_1, "10") is False
    assert tmp_db.is_archive_downloaded("other_game", parent_2, "20") is True

    tmp_db.reset_download_history()
    assert tmp_db.is_archive_downloaded("other_game", parent_2, "20") is False


def test_multi_target_aliases_and_get_for_target(tmp_db: DatabaseManager) -> None:
    """Test 1-to-N aliases and get_aliases_for_target."""
    # Mod 99 satisfies Mod 10 and Mod 20
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    parent_3 = _mod_identity(tmp_db, "test_game", "102")
    tmp_db.set_dependency_alias("test_game", parent_1, parent_2, "Replacement Mod", is_global=True)
    tmp_db.set_dependency_alias("test_game", parent_3, parent_2, "Replacement Mod", is_global=True)

    aliases_for_99 = tmp_db.get_aliases_for_target("test_game", parent_2)
    assert len(aliases_for_99) == 2
    sources = {str(a["source_mod_uid"]) for a in aliases_for_99}
    assert sources == {parent_1, parent_3}

    # Remove only the alias for 10
    tmp_db.remove_dependency_alias("test_game", parent_1, is_global=True, target_mod_uid=parent_2)
    remaining = tmp_db.get_aliases_for_target("test_game", parent_2)
    assert len(remaining) == 1
    assert str(remaining[0]["source_mod_uid"]) == parent_3


def test_batch_custom_requirements_and_unresolved(tmp_db: DatabaseManager) -> None:
    """Test batch custom requirement addition and querying unresolved requirements."""
    parent_1 = _mod_identity(tmp_db, "test_game", "100")
    parent_2 = _mod_identity(tmp_db, "test_game", "101")
    parent_3 = _mod_identity(tmp_db, "test_game", "102")
    parent_4 = _mod_identity(tmp_db, "test_game", "103")
    tmp_db.add_custom_mod_requirements_batch(
        "test_game",
        [parent_2, parent_3, parent_4],
        req_mod_uid=parent_1,
        req_mod_name="Shared PreReq",
    )

    reqs_100 = tmp_db.get_custom_mod_requirements("test_game", parent_2)
    reqs_101 = tmp_db.get_custom_mod_requirements("test_game", parent_3)
    reqs_102 = tmp_db.get_custom_mod_requirements("test_game", parent_4)
    assert len(reqs_100) == 1 and str(reqs_100[0]["req_mod_uid"]) == parent_1
    assert len(reqs_101) == 1 and str(reqs_101[0]["req_mod_uid"]) == parent_1
    assert len(reqs_102) == 1 and str(reqs_102[0]["req_mod_uid"]) == parent_1

    # Since 500 is not in local_files, it should show as unresolved
    unresolved = tmp_db.get_all_unresolved_external_requirements("test_game")
    unresolved_ids = {str(u["mod_uid"]) for u in unresolved}
    assert parent_1 in unresolved_ids


def test_schema_user_version_stamped_on_fresh_db(tmp_db: DatabaseManager) -> None:
    """A freshly created database has PRAGMA user_version equal to CURRENT_SCHEMA_VERSION."""
    from dunamodmanager.core.constants.database import (
        CURRENT_SCHEMA_VERSION as CONST_SCHEMA_VERSION,
    )

    assert CURRENT_SCHEMA_VERSION == CONST_SCHEMA_VERSION == 1

    with tmp_db.get_connection() as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == CURRENT_SCHEMA_VERSION


def test_schema_unversioned_baseline_db_stamped(tmp_path: Path, request) -> None:
    """An unversioned database (user_version=0) matching baseline layout is stamped."""
    import sqlite3

    from dunamodmanager.core.db.schema import create_tables

    db_path = tmp_path / "unversioned_baseline.db"
    conn = sqlite3.connect(db_path)
    try:
        create_tables(conn)
        conn.execute("PRAGMA user_version = 0;")
        conn.commit()
    finally:
        conn.close()

    # Opening with DatabaseManager should validate and stamp user_version
    mgr = DatabaseManager(db_path)
    request.addfinalizer(mgr.close)
    with mgr.get_connection() as conn:
        ver = conn.execute("PRAGMA user_version").fetchone()[0]
    assert ver == CURRENT_SCHEMA_VERSION


def test_schema_incompatible_tables_rejected(tmp_path: Path) -> None:
    """A database missing baseline tables/columns is rejected with ObservationError."""
    import sqlite3

    from dunamodmanager.core.db.read_only import validate_schema
    from dunamodmanager.core.observation import ObservationError

    db_path = tmp_path / "incompatible.db"
    conn = sqlite3.connect(db_path)
    try:
        # Create a partial/legacy schema missing mod_identities and modern columns
        conn.execute("CREATE TABLE mod_metadata (game_id TEXT, legacy_col TEXT);")
        conn.commit()

        with pytest.raises(ObservationError) as exc_info:
            validate_schema(conn)
        assert exc_info.value.code == "unsupported_schema"
    finally:
        conn.close()


def test_schema_future_version_rejected(tmp_path: Path) -> None:
    """A database with a future user_version is rejected with ObservationError."""
    import sqlite3

    from dunamodmanager.core.db.read_only import validate_schema
    from dunamodmanager.core.observation import ObservationError

    db_path = tmp_path / "future.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA user_version = 99;")
        conn.commit()

        with pytest.raises(ObservationError) as exc_info:
            validate_schema(conn)
        assert exc_info.value.code == "unsupported_schema"
    finally:
        conn.close()


def test_reinitializing_schema_keeps_indexed_mod_file_lookup(tmp_path):
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.db.schema import init_schema
    from tests.unit.identity_support import seed_identity

    db = DatabaseManager(tmp_path / "indexes.sqlite")
    uid = "00000000-0000-4000-8000-000000000001"
    other = "00000000-0000-4000-8000-000000000002"
    try:
        for mod_uid in (uid, other):
            seed_identity(db, mod_uid, "test_game")
            db.save_local_file("test_game", mod_uid, f"{mod_uid}.zip", "Downloaded")
        with db.get_connection() as conn:
            conn.execute("DROP INDEX idx_activity_game_dismissed")
        init_schema(db.conn_mgr)
        init_schema(db.conn_mgr)
        with db.get_connection() as conn:
            feed_plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT file_id FROM mod_activity_feed "
                "WHERE game_id = ? AND is_dismissed = 0 ORDER BY uploaded_timestamp DESC",
                ("test_game",),
            ).fetchall()
            assert any("idx_activity_game_dismissed" in row["detail"] for row in feed_plan)
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT file_name FROM local_files "
                "WHERE game_id = ? AND mod_uid = ?",
                ("test_game", uid),
            ).fetchall()
            assert any("game_id=? AND mod_uid=?" in row["detail"] for row in plan)
            conn.execute("DELETE FROM mod_identities WHERE mod_uid = ?", (uid,))
            rows = conn.execute("SELECT mod_uid FROM local_files").fetchall()
            assert [row["mod_uid"] for row in rows] == [other]
    finally:
        db.close()


def test_orphan_cleanup_preserves_files_reingested_during_disk_probe(tmp_path, monkeypatch):
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from tests.unit.identity_support import seed_identity

    db = DatabaseManager(tmp_path / "cleanup.sqlite")
    writer = DatabaseManager(tmp_path / "cleanup.sqlite")
    uid = "00000000-0000-4000-8000-000000000001"
    seed_identity(db, uid, "test_game")
    db.save_local_file("test_game", uid, "payload.zip", "Downloaded")
    archive = config.get_game_download_dir("test_game") / "payload.zip"
    archive.parent.mkdir(parents=True, exist_ok=True)
    db.save_local_file("test_game", uid, "present.zip", "Downloaded")
    (archive.parent / "present.zip").touch()
    archive.touch()
    stat = Path.stat
    repaired = False

    def probe(path, *args, **kwargs):
        nonlocal repaired
        if path == archive and not repaired:
            repaired = True
            archive.write_bytes(b"reingested")
            writer.update_local_file_status("test_game", "payload.zip", "Enabled")
            raise FileNotFoundError(path)
        return stat(path, *args, **kwargs)

    try:
        monkeypatch.setattr(Path, "stat", probe)
        counts = db.cleanup_orphaned_records()
        assert repaired
        assert counts["local_files"] == 0
        assert db.get_local_file_status("test_game", "payload.zip") == "Enabled"
        assert archive.read_bytes() == b"reingested"
    finally:
        writer.close()
        db.close()
