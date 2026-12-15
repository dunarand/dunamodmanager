"""Integration tests for DownloadHistoryRepo."""

from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mods.download_history_repo import DownloadHistoryRepo
from tests.integration.identity_helpers import local_mod_identity
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_download_history_repo_crud(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_downloads.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "another_game", "101")
    repo = DownloadHistoryRepo(db.conn_mgr)
    game_id = "test_game"

    # Initially empty
    assert repo.get_download_history() == []
    count, total_size = repo.get_download_history_stats()
    assert count == 0
    assert total_size == 0

    # Save downloaded archive
    repo.save_downloaded_archive(
        game_id=game_id,
        mod_uid=parent_1,
        file_id="12345",
        file_name="Test Framework-1.0.zip",
        file_size=1048576,
        md5_hash="abcdef1234567890",
        status="Completed",
    )

    # Check existence and lookups
    assert repo.is_archive_downloaded(game_id, parent_1, "12345") is True
    assert repo.is_archive_downloaded(game_id, parent_1, "99999") is False
    assert (
        repo.get_downloaded_archive_filename(game_id, parent_1, "12345") == "Test Framework-1.0.zip"
    )
    assert repo.get_file_id_by_filename(game_id, parent_1, "Test Framework-1.0.zip") == "12345"

    # Stats
    count, total_size = repo.get_download_history_stats()
    assert count == 1
    assert total_size == 1048576

    # Add second archive for another game
    repo.save_downloaded_archive(
        game_id="another_game",
        mod_uid=parent_2,
        file_id="67890",
        file_name="W3Mod.zip",
        file_size=2097152,
        md5_hash="fedcba0987654321",
    )
    count, total_size = repo.get_download_history_stats()
    assert count == 2
    assert total_size == 1048576 + 2097152

    # History list
    history = repo.get_download_history(limit=10)
    assert len(history) == 2

    # Delete by ID
    repo.delete_downloaded_archive_by_id(game_id, parent_1, "12345")
    assert repo.is_archive_downloaded(game_id, parent_1, "12345") is False

    # Delete by name
    repo.delete_downloaded_archive_by_name("another_game", "W3Mod.zip")
    assert repo.get_download_history() == []


def test_download_history_repo_reset_and_clear(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_reset.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "game_a", "100")
    parent_2 = _mod_identity(db, "game_b", "101")
    repo = DownloadHistoryRepo(db.conn_mgr)

    repo.save_downloaded_archive("game_a", parent_1, "10", "a.zip", 100, "hash_a")
    repo.save_downloaded_archive("game_b", parent_2, "20", "b.zip", 200, "hash_b")
    assert repo.get_download_history_stats()[0] == 2

    # Scoped reset for game_a only
    repo.reset_download_history("game_a")
    assert repo.is_archive_downloaded("game_a", parent_1, "10") is False
    assert repo.is_archive_downloaded("game_b", parent_2, "20") is True
    assert repo.get_download_history_stats()[0] == 1

    # Clear all
    repo.clear_all_download_history()
    assert repo.get_download_history_stats()[0] == 0


def test_download_history_repo_excludes_offsite_mods(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_offsite.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "game_a", "100")
    parent_2 = local_mod_identity(db, "game_a").mod_uid
    repo = DownloadHistoryRepo(db.conn_mgr)

    repo.save_downloaded_archive("game_a", parent_1, "10", "nexus.zip", 500, "hash_1")
    repo.save_downloaded_archive("game_a", parent_2, "local_123", "offsite.zip", 1000, "hash_2")

    assert repo.is_archive_downloaded("game_a", parent_1, "10") is True
    assert repo.is_archive_downloaded("game_a", parent_2, "local_123") is True

    history = repo.get_download_history()
    assert len(history) == 1
    assert history[0]["mod_uid"] == parent_1

    count, size = repo.get_download_history_stats()
    assert count == 1
    assert size == 500
