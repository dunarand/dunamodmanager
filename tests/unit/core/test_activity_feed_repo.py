"""Unit tests for ActivityFeedRepository CRUD operations and deduplication."""

import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.activity_feed_repo import ActivityFeedRepository
from dunamodmanager.core.db.schema import init_schema
from tests.unit.identity_support import seed_identity


def test_activity_feed_record_and_deduplicate(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)

    repo = ActivityFeedRepository(conn_mgr)

    activities = [
        {
            "file_id": "1001",
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "game_id": "test_game",
            "mod_title": "Cool Mod",
            "file_name": "cool_mod_v2.zip",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "file_size": 10240,
            "description": "Added cool features",
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": "1002",
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "game_id": "test_game",
            "mod_title": "Cool Mod",
            "file_name": "cool_mod_addon.zip",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 2,
            "file_size": 5120,
            "description": "Optional addon",
            "uploaded_timestamp": 1700001000,
        },
    ]

    for act in activities:
        seed_identity(conn_mgr, act["mod_uid"], act["game_id"])
    inserted = repo.record_activities(activities)
    assert inserted == 2

    # Second insertion with same file_ids should be ignored (0 new inserts)
    repeated = repo.record_activities(activities)
    assert repeated == 0

    feed = repo.get_active_feed("test_game")
    assert len(feed) == 2
    # Ordered by uploaded_timestamp DESC
    assert feed[0]["file_id"] == "1002"
    assert feed[1]["file_id"] == "1001"

    count = repo.get_unread_count("test_game")
    assert count == 2


def test_activity_feed_dismiss_and_dismiss_all(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)

    repo = ActivityFeedRepository(conn_mgr)

    activities = [
        {
            "file_id": "2001",
            "mod_uid": "a9a7be79-d95d-5279-9202-b8e211bbef7a",
            "game_id": "test_game",
            "mod_title": "Mod A",
            "file_name": "a.zip",
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": "2002",
            "mod_uid": "53041a4c-9650-5c0e-9c21-1aca0ee00dc1",
            "game_id": "test_game",
            "mod_title": "Mod B",
            "file_name": "b.zip",
            "uploaded_timestamp": 1700002000,
        },
    ]
    for act in activities:
        seed_identity(conn_mgr, act["mod_uid"], act["game_id"])
    repo.record_activities(activities)

    # Dismiss individual item
    target = next(row for row in repo.get_active_feed("test_game") if row["file_id"] == "2001")
    assert repo.dismiss_activity(target["activity_uid"]) is True
    feed = repo.get_active_feed("test_game")
    assert len(feed) == 1
    assert feed[0]["file_id"] == "2002"
    assert repo.get_unread_count("test_game") == 1

    # Re-inserting dismissed item must not revive it
    repo.record_activities([activities[0]])
    feed_after_reinsert = repo.get_active_feed("test_game")
    assert len(feed_after_reinsert) == 1

    # Dismiss all remaining
    assert repo.dismiss_all_activities("test_game") == 1
    assert repo.get_unread_count("test_game") == 0
    assert len(repo.get_active_feed("test_game")) == 0


def test_activity_feed_unread_count_capped_at_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "activity_feed_history_limit", 100)
    db_file = tmp_path / "test.db"
    conn_mgr = ConnectionManager(db_file)
    init_schema(conn_mgr)

    repo = ActivityFeedRepository(conn_mgr)

    # Insert 120 unique activities
    activities = [
        {
            "file_id": f"bulk_{i}",
            "mod_uid": str(uuid4()),
            "game_id": "test_game",
            "mod_title": f"Mod {i}",
            "file_name": f"mod_{i}.zip",
            "uploaded_timestamp": 1700000000 + i,
        }
        for i in range(120)
    ]
    for act in activities:
        seed_identity(conn_mgr, act["mod_uid"], act["game_id"])
    repo.record_activities(activities)

    # Unread count must be capped to active feed capacity (100)
    assert repo.get_unread_count("test_game") == 100
    assert len(repo.get_active_feed("test_game")) == 100


def test_activity_feed_rolls_back_batch_with_invalid_foreign_key(isolated_db):
    repo = isolated_db.activity_feed
    mod_uid = str(uuid4())
    seed_identity(isolated_db, mod_uid, "test_game")
    activity = {"game_id": "test_game", "mod_uid": mod_uid, "file_id": "1"}
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        repo.record_activities([activity, {**activity, "game_id": "other_game", "file_id": "2"}])

    assert repo.get_known_activity_keys("test_game") == set()
    assert repo.get_active_feed("other_game") == []
    assert repo.record_activities([activity]) == 1


def test_activity_feed_empty_batches_and_dismissal_are_game_scoped(isolated_db):
    repo = isolated_db.activity_feed
    activities = []
    for game in ("test_game", "other_game"):
        mod_uid = str(uuid4())
        seed_identity(isolated_db, mod_uid, game)
        activities.append({"game_id": game, "mod_uid": mod_uid, "file_id": "1"})

    assert repo.record_activities(activities) == 2
    assert repo.record_activities([]) == 0
    assert repo.dismiss_activities([]) == 0
    assert repo.delete_activities(set()) == 0
    for activity in activities:
        feed = repo.get_active_feed(activity["game_id"])
        assert [(row["mod_uid"], row["file_id"]) for row in feed] == [(activity["mod_uid"], "1")]

    assert repo.dismiss_all_activities("test_game") == 1
    assert repo.get_unread_count("test_game") == 0
    assert repo.get_unread_count("other_game") == 1
    assert repo.get_known_activity_keys("other_game") == {(activities[1]["mod_uid"], "1")}


def test_activity_feed_reads_do_not_delete_duplicates_or_allow_reinsert(tmp_path: Path) -> None:
    conn_mgr = ConnectionManager(tmp_path / "readonly_dedup.db")
    init_schema(conn_mgr)
    repo = ActivityFeedRepository(conn_mgr)
    mod_uid = str(uuid4())
    seed_identity(conn_mgr, mod_uid, "test_game")

    older = {
        "file_id": "f1",
        "mod_uid": mod_uid,
        "game_id": "test_game",
        "mod_title": "Sample Mod",
        "file_name": "Sample Mod v1.0.zip",
        "uploaded_timestamp": 1700000000,
    }
    newer = {
        "file_id": "f2",
        "mod_uid": mod_uid,
        "game_id": "test_game",
        "mod_title": "Sample Mod",
        "file_name": "Sample Mod v1.1.zip",
        "uploaded_timestamp": 1700001000,
    }
    assert repo.record_activities([older, newer]) == 2
    assert repo.get_known_activity_keys("test_game") == {(mod_uid, "f1"), (mod_uid, "f2")}

    assert repo.get_unread_count("test_game") == 1
    feed = repo.get_active_feed("test_game")
    assert [row["file_id"] for row in feed] == ["f2"]
    assert repo.get_known_activity_keys("test_game") == {(mod_uid, "f1"), (mod_uid, "f2")}
    assert repo.record_activities([older]) == 0


def test_activity_feed_sql_limit_and_dismissed_retention_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "activity_feed_history_limit", 10)
    conn_mgr = ConnectionManager(tmp_path / "retention.db")
    init_schema(conn_mgr)
    repo = ActivityFeedRepository(conn_mgr)

    activities = []
    for idx in range(25):
        mod_uid = str(uuid4())
        seed_identity(conn_mgr, mod_uid, "test_game")
        activities.append(
            {
                "file_id": f"item_{idx}",
                "mod_uid": mod_uid,
                "game_id": "test_game",
                "mod_title": f"Mod {idx}",
                "file_name": f"mod_{idx}.zip",
                "uploaded_timestamp": 1700000000 + idx,
            }
        )
    assert repo.record_activities(activities) == 25
    assert len(repo.get_active_feed("test_game")) == 10
    assert repo.dismiss_all_activities("test_game") == 25

    with conn_mgr.get_connection() as conn:
        retained = [
            row[0]
            for row in conn.execute(
                "SELECT file_id FROM mod_activity_feed "
                "WHERE game_id = 'test_game' AND is_dismissed = 1 "
                "ORDER BY uploaded_timestamp DESC"
            ).fetchall()
        ]
    assert retained == [f"item_{idx}" for idx in range(24, 14, -1)]

    # Keep active rows intact when explicitly pruning dismissed history further.
    active_uid = str(uuid4())
    seed_identity(conn_mgr, active_uid, "test_game")
    repo.record_activities(
        [
            {
                "file_id": "still_active",
                "mod_uid": active_uid,
                "game_id": "test_game",
                "mod_title": "Active Mod",
                "file_name": "active.zip",
                "uploaded_timestamp": 1700005000,
            }
        ]
    )
    assert repo.prune_dismissed_activities("test_game", max_retained=3) == 7
    with conn_mgr.get_connection() as conn:
        dismissed_count = conn.execute(
            "SELECT COUNT(*) FROM mod_activity_feed WHERE is_dismissed = 1"
        ).fetchone()[0]
        active_ids = [
            row[0]
            for row in conn.execute(
                "SELECT file_id FROM mod_activity_feed WHERE is_dismissed = 0"
            ).fetchall()
        ]
    assert dismissed_count == 3
    assert active_ids == ["still_active"]


def test_get_active_feed_deduplicates_before_limit_and_handles_zero(tmp_path: Path) -> None:
    conn_mgr = ConnectionManager(tmp_path / "dedup_limit.db")
    init_schema(conn_mgr)
    repo = ActivityFeedRepository(conn_mgr)

    dup_mod = str(uuid4())
    seed_identity(conn_mgr, dup_mod, "test_game")
    activities = [
        # Three duplicates of the same grouped file in the newest window
        {
            "file_id": "dup_1",
            "mod_uid": dup_mod,
            "game_id": "test_game",
            "mod_title": "Dup Mod",
            "file_name": "Shared Pack 1.0",
            "uploaded_timestamp": 1700000100,
        },
        {
            "file_id": "dup_2",
            "mod_uid": dup_mod,
            "game_id": "test_game",
            "mod_title": "Dup Mod",
            "file_name": "Shared Pack 1.1",
            "uploaded_timestamp": 1700000099,
        },
        {
            "file_id": "dup_3",
            "mod_uid": dup_mod,
            "game_id": "test_game",
            "mod_title": "Dup Mod",
            "file_name": "Shared Pack 1.2",
            "uploaded_timestamp": 1700000098,
        },
    ]
    for idx in range(3):
        uid = str(uuid4())
        seed_identity(conn_mgr, uid, "test_game")
        activities.append(
            {
                "file_id": f"unique_{idx}",
                "mod_uid": uid,
                "game_id": "test_game",
                "mod_title": f"Unique Mod {idx}",
                "file_name": f"Unique Archive {idx}",
                "uploaded_timestamp": 1700000050 - idx,
            }
        )

    assert repo.record_activities(activities) == 6
    feed = repo.get_active_feed("test_game", limit=3)
    assert [row["file_id"] for row in feed] == ["dup_1", "unique_0", "unique_1"]
    assert [row["file_id"] for row in repo.get_active_feed("test_game", limit=0)] == [
        "dup_1",
        "unique_0",
        "unique_1",
        "unique_2",
    ]
