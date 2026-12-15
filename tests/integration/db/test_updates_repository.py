"""Integration tests for UpdatesRepository."""

from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_updates_repository_ignore_and_query(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_updates.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    game_id = "test_game"

    # Initially not ignored
    assert db.updates.is_mod_update_ignored(game_id, parent_1) is False
    assert db.updates.get_all_ignored_updates(game_id) == {}

    # Ignore all updates for mod 100 (empty ignored_version)
    db.updates.set_mod_update_ignored(game_id, parent_1, ignored_version="", ignored=True)
    assert db.updates.is_mod_update_ignored(game_id, parent_1) is True
    assert db.updates.is_mod_update_ignored(game_id, parent_1, candidate_version="2.0.0") is True

    # Ignore specific version for mod 200
    db.updates.set_mod_update_ignored(game_id, parent_2, ignored_version="1.5.0", ignored=True)
    assert db.updates.is_mod_update_ignored(game_id, parent_2, candidate_version="1.5.0") is True
    assert db.updates.is_mod_update_ignored(game_id, parent_2, candidate_version="1.6.0") is False
    # If no candidate version is supplied, version-pinned ignore is not global
    assert db.updates.is_mod_update_ignored(game_id, parent_2) is False

    # Mapping of all ignored updates
    all_ignored = db.updates.get_all_ignored_updates(game_id)
    assert len(all_ignored) == 2
    assert all_ignored[parent_1] == ""
    assert all_ignored[parent_2] == "1.5.0"

    # Different game is isolated
    assert db.updates.get_all_ignored_updates("another_game") == {}

    # Unmark ignored
    db.updates.set_mod_update_ignored(game_id, parent_1, ignored=False)
    assert db.updates.is_mod_update_ignored(game_id, parent_1) is False
    assert len(db.updates.get_all_ignored_updates(game_id)) == 1


def test_metadata_repository_chain_traversal(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    game_id = "test_game"
    mod_uid = _mod_identity(db, game_id, "100")

    # Seed parent metadata to satisfy foreign key constraints
    db.save_mod_metadata(game_id, mod_uid, {"name": "Test Framework", "version": "1.0"})

    edges = [
        {"old_file_id": "101", "new_file_id": "102"},
        {"old_file_id": "102", "new_file_id": "103"},
    ]
    db.save_mod_files(game_id, mod_uid, [], edges)

    assert db.get_latest_file_in_update_chain(game_id, mod_uid, "102") == "103"
    assert db.get_latest_file_in_update_chain(game_id, mod_uid, "101") == "103"
    assert db.get_latest_file_in_update_chain(game_id, mod_uid, "103") is None
    assert db.get_latest_file_in_update_chain(game_id, mod_uid, "999") is None

    edges.append({"old_file_id": "103", "new_file_id": "101"})
    db.save_mod_files(game_id, mod_uid, [], edges)
    assert db.get_latest_file_in_update_chain(game_id, mod_uid, "101") == "103"
