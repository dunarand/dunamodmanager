"""Integration tests for ModMaintenanceRepo."""

from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mods.maintenance_repo import ModMaintenanceRepo
from tests.integration.identity_helpers import mod_identity as _mod_identity


def test_maintenance_repo_ignored_repairs(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_maint.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "test_game", "100")
    parent_2 = _mod_identity(db, "test_game", "101")
    repo = ModMaintenanceRepo(db.conn_mgr)
    game_id = "test_game"

    # Initially empty
    assert repo.is_mod_repair_ignored(game_id, parent_1) is False
    assert repo.get_ignored_repairs(game_id) == set()
    assert repo.get_ignored_repairs_map(game_id) == {}

    # Ignore entire mod (wildcard '*')
    repo.set_mod_repair_ignored(game_id, parent_1, ignored=True, rel_path="*")
    assert repo.is_mod_repair_ignored(game_id, parent_1) is True
    assert repo.is_mod_repair_ignored(game_id, parent_1, rel_path="bin/x64/some.dll") is True
    assert repo.get_ignored_repairs(game_id) == {parent_1}

    # Ignore specific relative path for mod 200
    repo.set_mod_repair_ignored(game_id, parent_2, ignored=True, rel_path="r6/scripts/skip.reds")
    assert repo.is_mod_repair_ignored(game_id, parent_2, rel_path="r6/scripts/skip.reds") is True
    assert repo.is_mod_repair_ignored(game_id, parent_2, rel_path="r6/scripts/other.reds") is False
    # Wildcard or default checks whether ANY repair is ignored for that mod
    assert repo.is_mod_repair_ignored(game_id, parent_2, rel_path="*") is True
    assert repo.is_mod_repair_ignored(game_id, parent_2) is True

    # Check ignored repairs map
    repairs_map = repo.get_ignored_repairs_map(game_id)
    assert repairs_map[parent_1] == {"*"}
    assert repairs_map[parent_2] == {"r6/scripts/skip.reds"}

    # Unmark specific path
    repo.set_mod_repair_ignored(game_id, parent_2, ignored=False, rel_path="r6/scripts/skip.reds")
    assert repo.is_mod_repair_ignored(game_id, parent_2, rel_path="r6/scripts/skip.reds") is False

    # Delete all ignored repairs for mod
    repo.delete_mod_repair_ignored(game_id, parent_1)
    assert repo.is_mod_repair_ignored(game_id, parent_1) is False
    assert repo.get_ignored_repairs(game_id) == set()


def test_maintenance_repo_reset_mods_db_and_entire_db(tmp_path: Path, request) -> None:
    db = DatabaseManager(tmp_path / "test_resets.sqlite")
    request.addfinalizer(db.close)
    parent_1 = _mod_identity(db, "game1", "100")
    parent_2 = _mod_identity(db, "game2", "101")
    repo = ModMaintenanceRepo(db.conn_mgr)

    # Seed data across two games
    db.save_mod_metadata("game1", parent_1, {"name": "Mod 1", "version": "1.0"})
    db.save_mod_metadata("game2", parent_2, {"name": "Mod 2", "version": "1.0"})
    db.save_local_file("game1", parent_1, "file1.zip", "Installed")
    db.save_local_file("game2", parent_2, "file2.zip", "Installed")

    # Scoped reset for game1 mod list
    repo.reset_mods_db("game1")
    for game, uid, filename in (("game1", parent_1, "file1.zip"), ("game2", parent_2, "file2.zip")):
        assert db.get_mod_metadata(game, uid) is not None
        assert db.get_local_file_status(game, filename) == "Installed"

    # Global reset of entire DB
    repo.reset_entire_db()
    assert db.get_mod_metadata("game2", parent_2) is None
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM local_files").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM mod_metadata").fetchone()[0] == 0
