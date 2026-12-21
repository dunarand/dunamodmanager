"""Placeholder metadata and explicit adult edits retain distinct durable ownership."""

import sqlite3
from contextlib import closing
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import requests

from dunamodmanager.core.constants.database import CURRENT_SCHEMA_VERSION
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.read_only import open_database
from dunamodmanager.core.db.schema import create_tables, init_schema
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.mod_metadata_sync import (
    _batch_verify_unavailable_mods,
    _persist_fetched_mod_result,
)


def identity(db, mid="101"):
    return db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, mid)
    ).mod_uid


def test_placeholder_false_adult_is_distinct_from_explicit_false_edit(isolated_db):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    repo.save_mod_metadata(
        "test_game",
        uid,
        {
            "name": "Pending",
            "contains_adult_content": False,
            "metadata_placeholder": True,
        },
    )
    assert repo.get_metadata_provenance("test_game", uid) == (True, False)
    assert not repo.is_mod_adult("test_game", uid)
    repo.set_mod_adult_status("test_game", uid, False)
    assert not repo.is_mod_adult("test_game", uid)
    assert repo.get_metadata_provenance("test_game", uid) == (True, True)


def test_ordinary_save_preserves_provenance_and_authoritative_marker_only_clears_placeholder(
    isolated_db,
):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    assert repo.get_metadata_provenance("test_game", uid) == (False, False)
    repo.save_mod_metadata("test_game", uid, {"name": "Pending", "metadata_placeholder": True})
    repo.set_mod_adult_status("test_game", uid, False)
    repo.save_mod_metadata("test_game", uid, {"name": "Scanner refresh"})
    assert repo.get_metadata_provenance("test_game", uid) == (True, True)
    repo.save_mod_metadata(
        "test_game", uid, {"name": "Provider result", "metadata_placeholder": False}
    )
    assert repo.get_metadata_provenance("test_game", uid) == (False, True)
    assert repo.get_mod_metadata("test_game", uid)["name"] == "Provider result"


@pytest.mark.parametrize("adult", [False, True])
def test_explicit_adult_edit_before_metadata_marks_override(isolated_db, adult):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    repo.set_mod_adult_status("test_game", uid, adult)
    assert repo.is_mod_adult("test_game", uid) is adult
    assert repo.get_metadata_provenance("test_game", uid) == (False, True)


def test_batch_updates_provenance_only_for_explicit_markers(isolated_db):
    repo = isolated_db.mods.metadata
    first, second, third = [identity(isolated_db, str(mid)) for mid in range(101, 104)]
    repo.save_mod_metadata("test_game", first, {"name": "First", "metadata_placeholder": True})
    repo.set_mod_adult_status("test_game", first, False)
    repo.save_mod_metadata("test_game", second, {"name": "Second", "metadata_placeholder": True})
    repo.save_mod_metadata_batch(
        [
            ("test_game", first, {"name": "First ready", "metadata_placeholder": False}),
            ("test_game", second, {"name": "Second pending"}),
            ("test_game", third, {"name": "Third pending", "metadata_placeholder": True}),
        ]
    )
    assert repo.get_metadata_provenance("test_game", first) == (False, True)
    assert repo.get_metadata_provenance("test_game", second) == (True, False)
    assert repo.get_metadata_provenance("test_game", third) == (True, False)
    assert repo.get_mod_metadata("test_game", first)["name"] == "First ready"


def test_provenance_survives_database_close_and_reopen(tmp_path):
    path = tmp_path / "library.db"
    with closing(DatabaseManager(path)) as db:
        uid = identity(db)
        db.mods.metadata.save_mod_metadata(
            "test_game", uid, {"name": "Pending", "metadata_placeholder": True}
        )
        db.mods.metadata.set_mod_adult_status("test_game", uid, False)
    with closing(DatabaseManager(path)) as reopened:
        repo = reopened.mods.metadata
        assert repo.get_mod_metadata("test_game", uid)["name"] == "Pending"
        assert repo.get_metadata_provenance("test_game", uid) == (True, True)
        repo.save_mod_metadata("test_game", uid, {"name": "Ready", "metadata_placeholder": False})
    with closing(DatabaseManager(path)) as reopened:
        assert reopened.mods.metadata.get_metadata_provenance("test_game", uid) == (False, True)


def test_optional_table_initialization_preserves_baseline_and_read_only_access(tmp_path):
    path = tmp_path / "baseline.db"
    uid = str(uuid4())
    with sqlite3.connect(path) as conn:
        create_tables(conn)
        conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
        conn.execute(
            "INSERT INTO mod_identities (game_domain, mod_uid, source, provider_mod_id) "
            "VALUES ('test_game', ?, 'nexus', '101')",
            (uid,),
        )
        conn.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, contains_adult_content) "
            "VALUES ('test_game', ?, 'Existing record', 1)",
            (uid,),
        )
    with open_database(path) as conn:
        assert conn.execute("SELECT name FROM mod_metadata").fetchone()[0] == "Existing record"
    with closing(DatabaseManager(path)) as db:
        init_schema(db.conn_mgr)
        repo = db.mods.metadata
        assert repo.get_mod_metadata("test_game", uid)["name"] == "Existing record"
        assert repo.is_mod_adult("test_game", uid)
        assert repo.get_metadata_provenance("test_game", uid) == (False, False)
        with db.get_connection() as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == CURRENT_SCHEMA_VERSION
            assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with open_database(path) as conn:
        assert conn.execute("SELECT contains_adult_content FROM mod_metadata").fetchone()[0] == 1


@pytest.mark.parametrize("invalid", [1, "true", None])
def test_invalid_provenance_rolls_back_single_metadata_write(isolated_db, invalid):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    repo.save_mod_metadata("test_game", uid, {"name": "Before", "metadata_placeholder": True})
    with pytest.raises(ValueError):
        repo.save_mod_metadata("test_game", uid, {"name": "After", "metadata_placeholder": invalid})
    assert repo.get_mod_metadata("test_game", uid)["name"] == "Before"
    assert repo.get_metadata_provenance("test_game", uid) == (True, False)


def test_invalid_provenance_rolls_back_entire_batch(isolated_db):
    first, second = identity(isolated_db), identity(isolated_db, "102")
    repo = isolated_db.mods.metadata
    repo.save_mod_metadata("test_game", first, {"name": "Before", "metadata_placeholder": True})
    with pytest.raises(ValueError):
        repo.save_mod_metadata_batch(
            [
                ("test_game", first, {"name": "After", "metadata_placeholder": False}),
                ("test_game", second, {"name": "Invalid", "metadata_placeholder": "yes"}),
            ]
        )
    assert repo.get_mod_metadata("test_game", first)["name"] == "Before"
    assert repo.get_metadata_provenance("test_game", first) == (True, False)
    assert repo.get_mod_metadata("test_game", second) is None


def test_rejected_provenance_write_rolls_back_metadata(isolated_db):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    repo.save_mod_metadata("test_game", uid, {"name": "Before"})
    with isolated_db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER reject_metadata_provenance BEFORE INSERT ON mod_metadata_provenance "
            "BEGIN SELECT RAISE(ABORT, 'Write rejected'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        repo.save_mod_metadata("test_game", uid, {"name": "After", "metadata_placeholder": True})
    assert repo.get_mod_metadata("test_game", uid)["name"] == "Before"
    assert repo.get_metadata_provenance("test_game", uid) == (False, False)


def test_purging_metadata_removes_obsolete_provenance(isolated_db):
    uid = identity(isolated_db)
    repo = isolated_db.mods.metadata
    repo.save_mod_metadata("test_game", uid, {"name": "Pending", "metadata_placeholder": True})
    repo.set_mod_adult_status("test_game", uid, False)
    repo.delete_mod("test_game", uid)
    assert repo.get_mod_metadata("test_game", uid) is None
    assert repo.get_metadata_provenance("test_game", uid) == (False, False)
    repo.save_mod_metadata("test_game", uid, {"name": "New download", "metadata_placeholder": True})
    assert repo.get_metadata_provenance("test_game", uid) == (True, False)


def test_batch_verify_unavailable_preserves_non_placeholder_provenance(isolated_db):
    repo = isolated_db.mods.metadata
    real_uid = identity(isolated_db, "101")
    placeholder_uid = identity(isolated_db, "102")
    missing_uid = identity(isolated_db, "103")

    repo.save_mod_metadata(
        "test_game",
        real_uid,
        {"name": "Real Mod", "author": "Author", "version": "1.0", "metadata_placeholder": False},
    )
    repo.set_mod_adult_status("test_game", real_uid, True)
    repo.save_mod_metadata(
        "test_game",
        placeholder_uid,
        {"name": "Pending", "metadata_placeholder": True},
    )

    client = MagicMock()
    client.get_mods_batch.return_value = [
        {"mod_id": "101", "status": "hidden", "thumbnail_url": ""},
        {"mod_id": "102", "status": "removed", "thumbnail_url": ""},
        {"mod_id": "103", "status": "not_found", "thumbnail_url": ""},
    ]

    unavailable = _batch_verify_unavailable_mods(
        "test_game", [real_uid, placeholder_uid, missing_uid], client, isolated_db
    )

    assert unavailable == {real_uid, placeholder_uid, missing_uid}
    assert repo.get_metadata_provenance("test_game", real_uid) == (False, True)
    assert repo.get_metadata_provenance("test_game", placeholder_uid) == (True, False)
    assert repo.get_metadata_provenance("test_game", missing_uid) == (True, False)


def test_persist_unavailable_404_preserves_non_placeholder_provenance(isolated_db):
    repo = isolated_db.mods.metadata
    real_uid = identity(isolated_db, "101")
    placeholder_uid = identity(isolated_db, "102")
    missing_uid = identity(isolated_db, "103")

    repo.save_mod_metadata(
        "test_game",
        real_uid,
        {"name": "Real Mod", "author": "Author", "version": "1.0", "metadata_placeholder": False},
    )
    repo.set_mod_adult_status("test_game", real_uid, False)
    repo.save_mod_metadata(
        "test_game",
        placeholder_uid,
        {"name": "Pending", "metadata_placeholder": True},
    )

    response = requests.Response()
    response.status_code = 404
    err = requests.HTTPError("Not Found", response=response)

    _persist_fetched_mod_result(
        "test_game",
        isolated_db,
        real_uid,
        None,
        None,
        None,
        dict(repo.get_mod_metadata("test_game", real_uid)),
        err,
    )
    _persist_fetched_mod_result(
        "test_game",
        isolated_db,
        placeholder_uid,
        None,
        None,
        None,
        dict(repo.get_mod_metadata("test_game", placeholder_uid)),
        err,
    )
    _persist_fetched_mod_result(
        "test_game",
        isolated_db,
        missing_uid,
        None,
        None,
        None,
        None,
        err,
    )

    assert repo.get_metadata_provenance("test_game", real_uid) == (False, True)
    assert repo.get_metadata_provenance("test_game", placeholder_uid) == (True, False)
    assert repo.get_metadata_provenance("test_game", missing_uid) == (True, False)
