"""Unit tests for ActivityService delta detection, seeding, and event dispatch."""

from pathlib import Path

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import ActivityFeedUpdated, event_bus
from dunamodmanager.core.services.activity_service import ActivityService
from tests.unit.identity_support import seed_identity


@pytest.mark.parametrize("parameter", ["existing_fids", "local_file_names"])
def test_activity_file_sets_reject_legacy_list_arguments(parameter, tmp_path):
    db = DatabaseManager(tmp_path / "activity.db")
    try:
        service = ActivityService(db)
        with pytest.raises(TypeError, match=parameter):
            service.evaluate_mod_files_activity(
                "test_game", "test_mod", "Test Mod", [], **{parameter: [{"file_id": "1"}]}
            )
    finally:
        db.close()


def test_activity_service_evaluate_mod_files_activity(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    events_received: list[ActivityFeedUpdated] = []
    unsub = event_bus.subscribe(ActivityFeedUpdated, lambda e: events_received.append(e))

    try:
        game_domain = "test_game"
        mod_uid = "320dc82c-5fdb-553c-ab76-0691521ee216"
        mod_title = "Example Mod"

        # User already has file 10 locally installed
        seed_identity(db, mod_uid, game_domain)
        db.save_local_file(game_domain, mod_uid, "example_v1.zip", "Installed")
        existing_fids = {"10"}

        online_files = [
            {
                "file_id": "10",
                "name": "example_v1.zip",
                "version": "1.0",
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            },
            {
                "file_id": "11",
                "name": "example_v2_addon.zip",
                "version": "2.0",
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1700005000,
                "size_kb": 2048,
                "description": "New addon",
            },
        ]

        # Evaluate delta: only file 11 is newly added upstream and uninstalled
        activities = service.evaluate_mod_files_activity(
            game_domain,
            mod_uid,
            mod_title,
            online_files,
            existing_fids=existing_fids,
            local_file_names={"example_v1.zip"},
        )

        assert len(activities) == 1
        assert activities[0]["file_id"] == "11"
        assert activities[0]["category_name"] == "OPTIONAL"

        feed = service.get_feed(game_domain)
        assert len(feed) == 1
        assert feed[0]["file_id"] == "11"
        assert service.get_unread_count(game_domain) == 1
        assert len(events_received) == 1
        assert events_received[0].unread_count == 1
    finally:
        unsub()


def test_activity_service_evaluate_update_classification(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "0ca0bdea-fbd3-5706-94ac-383b202c05ee"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {"name": "Test Mod", "version": "1.0", "author": "Tester"},
    )
    # Save an installed file
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "main_v1.zip", "Downloaded")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "main_v1.zip", 1024, "hash100")

    # Update chain: 100 -> 101
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [{"file_id": "100", "name": "main_v1.zip", "category_name": "MAIN", "category_id": 1}],
        [
            {
                "old_file_id": "100",
                "new_file_id": "101",
                "old_file_name": "main_v1.zip",
                "new_file_name": "main_v2.zip",
                "uploaded_timestamp": 1700000000,
            }
        ],
    )

    online_files = [
        {
            "file_id": 101,
            "name": "main_v2.zip",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": 102,
            "name": "optional_addon.zip",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Test Mod",
        online_files,
    )
    assert len(activities) == 2
    act_101 = next(a for a in activities if a["file_id"] == "101")
    act_102 = next(a for a in activities if a["file_id"] == "102")
    assert act_101["category_name"] == "UPDATE"
    assert act_102["category_name"] == "OPTIONAL"


def test_activity_service_archived_files_handling(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "f459a49e-d457-5598-96cc-21b86f89183d"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Archived Test Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "deprecated_file.zip", "Downloaded")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "200", "deprecated_file.zip", 1024, "hash200")

    online_files = [
        # Upstream file newly seen but is ARCHIVED -> should not be added as new
        {
            "file_id": 205,
            "name": "random_old_patch.zip",
            "version": "0.5",
            "category_name": "ARCHIVED",
            "category_id": 7,
        },
        # Installed file now flagged as ARCHIVED upstream without replacement -> should alert
        {
            "file_id": 200,
            "name": "deprecated_file.zip",
            "version": "1.0",
            "category_name": "ARCHIVED",
            "category_id": 7,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Archived Test Mod",
        online_files,
    )
    assert len(activities) == 1
    assert activities[0]["category_name"] == "FILE_ARCHIVED"
    assert activities[0]["file_name"] == "deprecated_file.zip"


def test_activity_service_record_mod_unavailable(isolated_db) -> None:
    service = ActivityService(isolated_db)

    game_domain = "test_game"
    mod_uid = "33f71111-8876-55e2-895c-521dce7eb1b6"

    seed_identity(isolated_db, mod_uid, game_domain)
    recorded = service.record_mod_unavailable(game_domain, mod_uid, "Removed Mod", 404)
    assert recorded is True

    feed = service.get_feed(game_domain)
    assert len(feed) == 1
    assert feed[0]["category_name"] == "MOD_DELETED"
    assert "404" in feed[0]["file_name"]


def test_activity_service_multi_hop_and_optional_updates(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "f459a49e-d457-5598-96cc-21b86f89183d"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {"name": "Multi Mod", "version": "1.0", "author": "Author"},
    )
    # User has an optional texture pack installed
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "4K_Textures_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "199", "4K_Textures_v1.0.zip", 1024, "hash199")
    # And a main mod installed (file_id 200)
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Main_Mod_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "200", "Main_Mod_v1.0.zip", 2048, "hash200")

    # Multi-hop update chain: 200 -> 201 -> 202
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "199",
                "name": "4K Textures",
                "version": "1.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
            },
            {
                "file_id": "200",
                "name": "Main Mod",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
            },
            {
                "file_id": "201",
                "name": "Main Mod",
                "version": "1.1",
                "category_id": 1,
                "category_name": "MAIN",
            },
        ],
        [
            {"old_file_id": "200", "new_file_id": "201"},
            {"old_file_id": "201", "new_file_id": "202"},
        ],
    )

    online_files = [
        # Multi-hop replacement for file 200
        {
            "file_id": 202,
            "name": "Main Mod v1.2",
            "version": "1.2",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
        # Update to the optional 4K textures (no update chain,
        # but clean name matches & newer version)
        {
            "file_id": 203,
            "name": "4K Textures v2.0",
            "version": "2.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1700000000,
        },
        # Brand new optional file the user doesn't have installed
        {
            "file_id": 204,
            "name": "Soundtrack Addon",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Multi Mod",
        online_files,
    )
    assert len(activities) == 3
    act_202 = next(a for a in activities if a["file_id"] == "202")
    act_203 = next(a for a in activities if a["file_id"] == "203")
    act_204 = next(a for a in activities if a["file_id"] == "204")

    # 202 should be UPDATE via multi-hop chain
    assert act_202["category_name"] == "UPDATE"
    # 203 should be UPDATE via optional file matching
    assert act_203["category_name"] == "UPDATE"
    # 204 should be OPTIONAL since user doesn't have it
    assert act_204["category_name"] == "OPTIONAL"


def test_activity_service_no_false_positive_archived_and_no_old_version_additions(
    isolated_db,
) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "e0d2095b-9a88-58d1-8871-55334406790c"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(
        game_domain,
        mod_uid,
        {"name": "Named Saves", "version": "2.6.4", "author": "Author"},
    )
    # User has Named_Saves-1111-2-6-4.zip installed without downloaded_archive record
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Named_Saves-1111-2-6-4.zip", "Enabled")

    online_files = [
        # Old archived file from 4 years ago
        {
            "file_id": 100,
            "name": "Named Saves v1.0.0",
            "version": "1.0.0",
            "category_name": "ARCHIVED",
            "category_id": 7,
            "uploaded_timestamp": 1600000000,
        },
        # Intermediate old version
        {
            "file_id": 150,
            "name": "Named Saves v2.0.0",
            "version": "2.0.0",
            "category_name": "OLD_VERSION",
            "category_id": 4,
            "uploaded_timestamp": 1650000000,
        },
        # Current active main file that user has installed
        {
            "file_id": 200,
            "name": "Named Saves v2.6.4",
            "version": "2.6.4",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Named Saves",
        online_files,
    )
    # Should NOT flag as archived, and should NOT report OLD_VERSION as new file
    assert len(activities) == 0


def test_activity_service_file_demoted_to_miscellaneous(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "b0b18a36-92f1-58d7-b1d8-0f4fa2f73998"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Interface Widget", "version": "3.1.7"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Interface_Widget.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(
        game_domain, mod_uid, "159162", "Interface_Widget.zip", 60000, "hash"
    )

    # Mod files previously recorded as MAIN
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "159162",
                "name": "Interface Widget",
                "version": "3.1.7",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            }
        ],
    )

    online_files = [
        # The installed file was renamed and moved to Miscellaneous
        {
            "file_id": 159162,
            "name": "Interface Widget - Script variant",
            "version": "3.1.7",
            "category_name": "MISCELLANEOUS",
            "category_id": 5,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Interface Widget",
        online_files,
    )
    assert len(activities) == 1
    act = activities[0]
    assert act["category_name"] == "FILE_DEMOTED"
    assert act["category_id"] == 9
    assert act["file_name"] == "Interface Widget - Script variant"
    assert "Miscellaneous" in act["description"]


def test_activity_service_file_demoted_with_update_chain_suppressed(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "b0b18a36-92f1-58d7-b1d8-0f4fa2f73998"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Interface Widget", "version": "3.1.7"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Interface_Widget.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(
        game_domain, mod_uid, "159162", "Interface_Widget.zip", 60000, "hash"
    )

    # Author set update chain from 159162 to 160659
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "159162",
                "name": "Interface Widget",
                "version": "3.1.7",
                "category_id": 1,
                "category_name": "MAIN",
            }
        ],
        [{"old_file_id": "159162", "new_file_id": "160659"}],
    )

    online_files = [
        {
            "file_id": 159162,
            "name": "Interface Widget - Script variant",
            "version": "3.1.7",
            "category_name": "MISCELLANEOUS",
            "category_id": 5,
        },
        {
            "file_id": 160659,
            "name": "Interface Widget",
            "version": "3.2.0.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1705000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Interface Widget",
        online_files,
    )
    # Demotion warning is suppressed because update chain exists
    assert len(activities) == 1
    assert activities[0]["file_id"] == "160659"
    assert activities[0]["category_name"] == "UPDATE"


def test_activity_service_new_main_branch_and_demotion(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "b0b18a36-92f1-58d7-b1d8-0f4fa2f73998"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Interface Widget", "version": "3.1.7"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Interface_Widget.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(
        game_domain, mod_uid, "159162", "Interface_Widget.zip", 60000, "hash"
    )

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "159162",
                "name": "Interface Widget",
                "version": "3.1.7",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            }
        ],
    )

    # Mod author moves Script variant to Miscellaneous and adds new CompilerTool Main file
    online_files = [
        {
            "file_id": 159162,
            "name": "Interface Widget - Script variant",
            "version": "3.1.7",
            "category_name": "MISCELLANEOUS",
            "category_id": 5,
            "uploaded_timestamp": 1700000000,
        },
        {
            "file_id": 160658,
            "name": "E3 Interface Widget",
            "version": "3.2.0.1",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1705000000,
        },
        {
            "file_id": 160659,
            "name": "Interface Widget",
            "version": "3.2.0.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1705000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Interface Widget",
        online_files,
    )
    assert len(activities) == 3
    demoted = next(a for a in activities if a["file_id"] == "demoted_159162")
    branch = next(a for a in activities if a["file_id"] == "160659")
    optional = next(a for a in activities if a["file_id"] == "160658")

    assert demoted["category_name"] == "FILE_DEMOTED"
    assert demoted["category_id"] == 9
    assert branch["category_name"] == "NEW_MAIN_BRANCH"
    assert branch["category_id"] == 10
    assert optional["category_name"] == "OPTIONAL"


def test_activity_service_archived_with_new_main_branch_suppresses_archived(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "acea6134-f6f5-59a3-984f-3430bf298c88"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Framework Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "framework_v1.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "500", "framework_v1.zip", 1024, "hash500")

    # Author archived file 500 and created a new file 600 without update chain
    online_files = [
        {
            "file_id": 500,
            "name": "Legacy Framework",
            "version": "1.0",
            "category_name": "ARCHIVED",
            "category_id": 7,
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 600,
            "name": "Modern Framework 2.0",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Framework Mod",
        online_files,
    )
    # The unneeded FILE_ARCHIVED card is suppressed because a new main branch replacement exists
    assert len(activities) == 1
    branch = activities[0]
    assert branch["file_id"] == "600"
    assert branch["category_name"] == "NEW_MAIN_BRANCH"
    assert branch["category_id"] == 10

    # Conversely, if file 600 was NOT uploaded, file 500 does alert as FILE_ARCHIVED
    with db.get_connection() as conn:
        conn.execute("DELETE FROM mod_activity_feed WHERE mod_uid = ?", (mod_uid,))
    activities_abandoned = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Framework Mod",
        [online_files[0]],
    )
    assert len(activities_abandoned) == 1
    assert activities_abandoned[0]["file_id"] == "archived_500"
    assert activities_abandoned[0]["category_name"] == "FILE_ARCHIVED"


def test_activity_service_same_name_archived_replacement_is_update(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "3a3cc849-77ba-52c1-ac43-568d9a6827f3"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Cool Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "cool_mod_v1.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "cool_mod_v1.zip", 1024, "hash100")

    # Author archived v1.0 and uploaded v1.1 with same clean title without update chain
    online_files = [
        {
            "file_id": 100,
            "name": "Cool Mod v1.0",
            "version": "1.0",
            "category_name": "ARCHIVED",
            "category_id": 7,
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 101,
            "name": "Cool Mod v1.1",
            "version": "1.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Cool Mod",
        online_files,
    )
    # Categorized as UPDATE and zero FILE_ARCHIVED cards
    assert len(activities) == 1
    assert activities[0]["file_id"] == "101"
    assert activities[0]["category_name"] == "UPDATE"


def test_activity_service_auto_discard_older_update_same_file(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "a43cdf6a-33d0-569d-99b6-776ca885e1cf"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Test Mod 123", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "file_a_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "1000", "file_a_v1.0.zip", 1024, "hash1000")

    # Day 0: Update check finds file A update v1.1 (file 1001)
    online_day0 = [
        {
            "file_id": 1000,
            "name": "File A",
            "version": "1.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 1001,
            "name": "File A v1.1",
            "version": "1.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1610000000,
        },
    ]
    activities_day0 = service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Test Mod 123", online_day0
    )
    assert len(activities_day0) == 1
    assert activities_day0[0]["file_id"] == "1001"

    feed = service.get_feed(game_domain)
    assert len(feed) == 1
    assert feed[0]["file_id"] == "1001"

    # Day 3: Update check finds file A has another update v1.2 (file 1002)
    online_day3 = [
        online_day0[0],
        online_day0[1],
        {
            "file_id": 1002,
            "name": "File A v1.2",
            "version": "1.2",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1620000000,
        },
    ]
    activities_day3 = service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Test Mod 123", online_day3, existing_fids={"1000", "1001"}
    )
    assert len(activities_day3) == 1
    assert activities_day3[0]["file_id"] == "1002"

    # Auto-discard must discard the card from 3 days ago and show only the most recent (1002)
    feed_after = service.get_feed(game_domain)
    assert len(feed_after) == 1
    assert feed_after[0]["file_id"] == "1002"
    assert service.get_unread_count(game_domain) == 1


def test_activity_service_auto_discard_isolation_between_distinct_files(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "207d3ffd-c94c-5931-96d7-326a70dea244"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Modular Mod", "version": "1.0"})
    # Mod has two different files: File A (Main) and File B (Optional Textures)
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "mod_core_v1.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "mod_core_v1.zip", 1024, "hash100")
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "mod_textures_4k.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "200", "mod_textures_4k.zip", 2048, "hash200")

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "100",
                "name": "Mod Core",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1600000000,
            },
            {
                "file_id": "200",
                "name": "Mod Textures 4K",
                "version": "1.0",
                "category_id": 3,
                "category_name": "OPTIONAL",
                "uploaded_timestamp": 1600000000,
            },
        ],
    )

    # 1. File B gets an update (file 201)
    online_step1 = [
        {
            "file_id": 100,
            "name": "Mod Core",
            "version": "1.0",
            "category_id": 1,
            "category_name": "MAIN",
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 200,
            "name": "Mod Textures 4K",
            "version": "1.0",
            "category_id": 3,
            "category_name": "OPTIONAL",
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 201,
            "name": "Mod Textures 4K v1.1",
            "version": "1.1",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1610000000,
        },
    ]
    service.evaluate_mod_files_activity(game_domain, mod_uid, "Modular Mod", online_step1)
    feed1 = service.get_feed(game_domain)
    assert len(feed1) == 1
    assert feed1[0]["file_id"] == "201"

    # 2. Later, File A gets an update (file 101). File B has NO change.
    online_step2 = online_step1 + [
        {
            "file_id": 101,
            "name": "Mod Core v2.0",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1620000000,
        }
    ]
    service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Modular Mod", online_step2, existing_fids={"100", "200", "201"}
    )
    # File A's update should NOT discard File B's card! Both must be present.
    feed2 = service.get_feed(game_domain)
    assert len(feed2) == 2
    fids_in_feed = {f["file_id"] for f in feed2}
    assert "101" in fids_in_feed
    assert "201" in fids_in_feed

    # 3. Later, File B gets another update (file 202).
    online_step3 = online_step2 + [
        {
            "file_id": 202,
            "name": "Mod Textures 4K v1.2",
            "version": "1.2",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1630000000,
        }
    ]
    service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Modular Mod",
        online_step3,
        existing_fids={"100", "101", "200", "201"},
    )
    # File B's older card (201) is discarded for 202, while File A's card (101) stays untouched!
    feed3 = service.get_feed(game_domain)
    assert len(feed3) == 2
    fids_in_feed3 = {f["file_id"] for f in feed3}
    assert "101" in fids_in_feed3
    assert "202" in fids_in_feed3
    assert "201" not in fids_in_feed3


def test_activity_service_auto_discard_main_archived_and_new_main_uploaded(
    isolated_db,
) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "33f71111-8876-55e2-895c-521dce7eb1b6"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Legacy Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "legacy_v1.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "300", "legacy_v1.zip", 1024, "hash300")

    # Step 1: Upstream archived file 300, author hasn't uploaded new version yet.
    online_archived_only = [
        {
            "file_id": 300,
            "name": "Legacy Mod",
            "version": "1.0",
            "category_name": "ARCHIVED",
            "category_id": 7,
            "uploaded_timestamp": 1600000000,
        }
    ]
    act1 = service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Legacy Mod", online_archived_only
    )
    assert len(act1) == 1
    assert act1[0]["file_id"] == "archived_300"
    assert act1[0]["category_name"] == "FILE_ARCHIVED"
    assert len(service.get_feed(game_domain)) == 1

    # Step 2: Mod author uploads a new main file 400.
    online_new_main = [
        online_archived_only[0],
        {
            "file_id": 400,
            "name": "Modern Mod 2.0",
            "version": "2.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700000000,
        },
    ]
    act2 = service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Legacy Mod", online_new_main, existing_fids={"300"}
    )
    assert len(act2) == 1
    assert act2[0]["file_id"] == "400"
    assert act2[0]["category_name"] == "NEW_MAIN_BRANCH"

    # archived_300 should be auto-discarded because new main file 400 arrived!
    feed = service.get_feed(game_domain)
    assert len(feed) == 1
    assert feed[0]["file_id"] == "400"


def test_activity_service_intra_batch_multiple_updates_deduplicated(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "44fde16c-4c06-5b7f-9492-26135b4118ec"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Rapid Release Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "rapid_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "50", "rapid_v1.0.zip", 1024, "hash50")

    # Author released 1.1, 1.2, and 1.3 between user checks
    online_files = [
        {
            "file_id": 50,
            "name": "Rapid Release Mod",
            "version": "1.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1600000000,
        },
        {
            "file_id": 51,
            "name": "Rapid Release Mod v1.1",
            "version": "1.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1610000000,
        },
        {
            "file_id": 52,
            "name": "Rapid Release Mod v1.2",
            "version": "1.2",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1620000000,
        },
        {
            "file_id": 53,
            "name": "Rapid Release Mod v1.3",
            "version": "1.3",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1630000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Rapid Release Mod",
        online_files,
    )
    # Intra-batch deduplication: only the most recent update (53) is kept
    assert len(activities) == 1
    assert activities[0]["file_id"] == "53"
    assert activities[0]["version"] == "1.3"

    feed = service.get_feed(game_domain)
    assert len(feed) == 1
    assert feed[0]["file_id"] == "53"


def test_activity_service_auto_discard_permanently_deletes_superseded_records(
    isolated_db,
) -> None:
    """Superseded older cards are hard-deleted on auto-discard rather than left in DB."""
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "207d3ffd-c94c-5931-96d7-326a70dea244"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Test Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "test_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "test_v1.0.zip", 1024, "hash100")

    # Step 1: Upstream releases 1.1
    online_v1 = [
        {
            "file_id": 100,
            "name": "Test Mod",
            "version": "1.0",
            "category_id": 1,
            "uploaded_timestamp": 1000,
        },
        {
            "file_id": 101,
            "name": "Test Mod v1.1",
            "version": "1.1",
            "category_id": 1,
            "uploaded_timestamp": 2000,
        },
    ]
    service.evaluate_mod_files_activity(game_domain, mod_uid, "Test Mod", online_v1)
    with db.get_connection() as conn:
        cur = conn.execute("SELECT COUNT(*) FROM mod_activity_feed WHERE file_id = '101'")
        assert cur.fetchone()[0] == 1

    # Step 2: Upstream releases 1.2
    online_v2 = [
        online_v1[0],
        online_v1[1],
        {
            "file_id": 102,
            "name": "Test Mod v1.2",
            "version": "1.2",
            "category_id": 1,
            "uploaded_timestamp": 3000,
        },
    ]
    service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Test Mod", online_v2, existing_fids={"100", "101"}
    )

    # 101 must be completely deleted from the database
    with db.get_connection() as conn:
        cur = conn.execute("SELECT COUNT(*) FROM mod_activity_feed WHERE file_id = '101'")
        assert cur.fetchone()[0] == 0
        cur = conn.execute("SELECT COUNT(*) FROM mod_activity_feed WHERE file_id = '102'")
        assert cur.fetchone()[0] == 1


def test_activity_service_startup_maintenance_drops_stale_dismissed_records(
    isolated_db,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup cleanup purges aged or unneeded dismissed records while keeping tombstones."""
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "dunamodmanager.core.config.config.downloaded_mods_root",
        dl_dir.parent,
    )
    (dl_dir / "installed.zip").write_bytes(b"data")

    game_domain = "test_game"
    mod_uid = "d30d74c3-24b3-5f00-b9f8-dae1c62ff0ee"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Maint Mod", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "installed.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "200", "installed.zip", 1024, "hash200")

    with db.get_connection() as conn:
        # 1. Active un-dismissed record (must remain)
        conn.execute(
            """
            INSERT INTO mod_activity_feed (
                activity_uid, file_id, mod_uid, game_id, mod_title, file_name, version,
                category_name, category_id, is_dismissed
            ) VALUES (
                '00000000-0000-4000-8000-000000000001',
                'active_1', 'd30d74c3-24b3-5f00-b9f8-dae1c62ff0ee',
                'test_game', 'Maint Mod', 'active.zip', '2.0',
                'UPDATE', 2, 0
            )
            """
        )
        # 2. Dismissed record older than 30 days (must be purged)
        conn.execute(
            """
            INSERT INTO mod_activity_feed (
                activity_uid, file_id, mod_uid, game_id, mod_title, file_name, version,
                category_name, category_id, is_dismissed, created_at
            ) VALUES (
                '00000000-0000-4000-8000-000000000002',
                'old_dismissed', 'd30d74c3-24b3-5f00-b9f8-dae1c62ff0ee',
                'test_game', 'Maint Mod', 'old.zip', '1.1',
                'UPDATE', 2, 1, datetime('now', '-35 days')
            )
            """
        )
        # 3. Recent dismissed update (<30 days) (preserved)
        conn.execute(
            """
            INSERT INTO mod_activity_feed (
                activity_uid, file_id, mod_uid, game_id, mod_title, file_name, version,
                category_name, category_id, is_dismissed, created_at
            ) VALUES (
                '00000000-0000-4000-8000-000000000003',
                'recent_dismissed', 'd30d74c3-24b3-5f00-b9f8-dae1c62ff0ee',
                'test_game', 'Maint Mod', 'rec.zip', '1.2',
                'UPDATE', 2, 1, datetime('now', '-5 days')
            )
            """
        )
        # 4. Dismissed archived record whose file 99 is NO LONGER in downloaded_archives (purged)
        conn.execute(
            """
            INSERT INTO mod_activity_feed (
                activity_uid, file_id, mod_uid, game_id, mod_title, file_name, version,
                category_name, category_id, is_dismissed, created_at
            ) VALUES (
                '00000000-0000-4000-8000-000000000004',
                'archived_99', 'd30d74c3-24b3-5f00-b9f8-dae1c62ff0ee',
                'test_game', 'Maint Mod', 'arch99.zip', '1.0',
                'FILE_ARCHIVED', 8, 1, datetime('now', '-2 days')
            )
            """
        )
        # 5. Dismissed archived record whose file 200 IS STILL in downloaded_archives (tombstone)
        conn.execute(
            """
            INSERT INTO mod_activity_feed (
                activity_uid, file_id, mod_uid, game_id, mod_title, file_name, version,
                category_name, category_id, is_dismissed, created_at
            ) VALUES (
                '00000000-0000-4000-8000-000000000005',
                'archived_200', 'd30d74c3-24b3-5f00-b9f8-dae1c62ff0ee',
                'test_game', 'Maint Mod', 'installed.zip', '1.0',
                'FILE_ARCHIVED', 8, 1, datetime('now', '-2 days')
            )
            """
        )

    # Run cleanup sweep
    db.cleanup_orphaned_records()

    with db.get_connection() as conn:
        cur = conn.execute("SELECT file_id FROM mod_activity_feed")
        remaining_ids = {row[0] for row in cur.fetchall()}

    assert "active_1" in remaining_ids
    assert "recent_dismissed" in remaining_ids
    assert "archived_200" in remaining_ids
    assert "old_dismissed" not in remaining_ids
    assert "archived_99" not in remaining_ids


def test_activity_service_optional_loose_match_not_update(isolated_db) -> None:
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "3d41dbd2-c317-586c-bbef-83307bd5a2b7"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Widget Tool", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Widget_Tool.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "901", "Widget_Tool.zip", 1024, "hash")
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "901",
                "name": "Widget Tool",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
            }
        ],
    )

    online_files = [
        # Upstream adds an optional theme pack with partial substring match
        {
            "file_id": 902,
            "name": "Widget Tool Extra Themes",
            "version": "2.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1700000000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "Widget Tool",
        online_files,
    )
    assert len(activities) == 1
    assert activities[0]["file_id"] == "902"
    assert activities[0]["category_name"] == "OPTIONAL"


def test_activity_service_dev_harness_dismiss(isolated_db) -> None:
    """Verify that synthetic dev harness activities can be dismissed and notify observers."""
    from dunamodmanager.core.dev import dev_harness
    from dunamodmanager.core.events import ActivityFeedUpdated, event_bus

    service = ActivityService(isolated_db)

    events: list[ActivityFeedUpdated] = []
    unsub = event_bus.subscribe(ActivityFeedUpdated, lambda e: events.append(e))

    try:
        dev_harness.set_override("fake_activity", True)
        initial_feed = service.get_feed("test_game")
        assert len(initial_feed) > 0
        initial_count = service.get_unread_count("test_game")
        assert initial_count == len(initial_feed)

        # Dismiss one synthetic activity
        first_id = str(initial_feed[0]["activity_uid"])
        res = service.dismiss_activity("test_game", first_id)
        assert res is True
        assert service.get_unread_count("test_game") == initial_count - 1
        assert len(events) >= 1
        assert events[-1].unread_count == initial_count - 1
        assert events[-1].dismissed_activity_uid == first_id

        # Dismiss all
        dismissed_count = service.dismiss_all("test_game")
        assert dismissed_count == initial_count - 1
        assert service.get_unread_count("test_game") == 0
        assert events[-1].unread_count == 0
    finally:
        unsub()
        dev_harness.reset()


def test_activity_service_uninstalled_file_update_not_new_main_branch(isolated_db) -> None:
    """Verify that updating an uninstalled downloaded archive emits UPDATE, not NEW_MAIN_BRANCH."""
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "320dc82c-5fdb-553c-ab76-0691521ee216"

    # User has an installed companion file and an uninstalled main archive v1.0.2
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "Companion_Addon.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "AwesomeMod_1.0.2.zip", 1024, "hash")
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_files(
        game_domain,
        mod_uid,
        [
            {
                "file_id": "100",
                "name": "AwesomeMod",
                "file_name": "AwesomeMod_1.0.2.zip",
                "version": "1.0.2",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 1700000000,
            }
        ],
    )

    # Upstream publishes v1.0.3
    online_files = [
        {
            "file_id": 101,
            "name": "AwesomeMod",
            "file_name": "AwesomeMod_1.0.3.zip",
            "version": "1.0.3",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1700001000,
        },
    ]

    activities = service.evaluate_mod_files_activity(
        game_domain,
        mod_uid,
        "AwesomeMod",
        online_files,
    )
    assert len(activities) == 1
    assert activities[0]["file_id"] == "101"
    assert activities[0]["category_name"] == "UPDATE"


def test_activity_service_uninstalled_optional_file_update_replaces_old_card(
    isolated_db,
) -> None:
    """Updating an uninstalled optional file supersedes its prior card (1 card per file)."""
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "0ca0bdea-fbd3-5706-94ac-383b202c05ee"
    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Armor Mod", "version": "1.0"})

    # Check 1: Author uploads Variant B v1.0 (uninstalled optional file)
    online_v1 = [
        {
            "file_id": 10,
            "name": "Variant B v1.0",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1000,
        }
    ]
    activities1 = service.evaluate_mod_files_activity(game_domain, mod_uid, "Armor Mod", online_v1)
    assert len(activities1) == 1
    assert activities1[0]["file_id"] == "10"
    assert activities1[0]["version"] == "1.0"

    feed1 = service.get_feed(game_domain)
    assert len(feed1) == 1
    assert feed1[0]["file_id"] == "10"

    # Check 2: Author subsequently uploads Variant B v1.1 without user dismissing v1.0
    online_v2 = [
        online_v1[0],
        {
            "file_id": 11,
            "name": "Variant B v1.1",
            "version": "1.1",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 2000,
        },
    ]
    activities2 = service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Armor Mod", online_v2, existing_fids={"10"}
    )
    assert len(activities2) == 1
    assert activities2[0]["file_id"] == "11"
    assert activities2[0]["version"] == "1.1"

    # Crucial assertion: feed must contain ONLY Variant B v1.1, and v1.0 must be hard-deleted
    feed2 = service.get_feed(game_domain)
    assert len(feed2) == 1
    assert feed2[0]["file_id"] == "11"
    assert feed2[0]["version"] == "1.1"

    with db.get_connection() as conn:
        cur = conn.execute("SELECT COUNT(*) FROM mod_activity_feed WHERE file_id = '10'")
        assert cur.fetchone()[0] == 0
        cur = conn.execute("SELECT COUNT(*) FROM mod_activity_feed WHERE file_id = '11'")
        assert cur.fetchone()[0] == 1


def test_activity_service_distinct_files_each_get_one_card(isolated_db) -> None:
    """Each unique file gets 1 card: main file update, optional pack A, optional pack B."""
    db = isolated_db
    service = ActivityService(db)

    game_domain = "test_game"
    mod_uid = "f459a49e-d457-5598-96cc-21b86f89183d"

    seed_identity(db, mod_uid, game_domain)
    db.save_mod_metadata(game_domain, mod_uid, {"name": "Outfit Pack", "version": "1.0"})
    seed_identity(db, mod_uid, game_domain)
    db.save_local_file(game_domain, mod_uid, "outfit_main_v1.0.zip", "Enabled")
    seed_identity(db, mod_uid, game_domain)
    db.save_downloaded_archive(game_domain, mod_uid, "100", "outfit_main_v1.0.zip", 1024, "hash100")

    # Initial online files: Main v1.0, Pack A v1.0, Pack B v1.0
    online_v1 = [
        {
            "file_id": 100,
            "name": "Outfit Main",
            "version": "1.0",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 1000,
        },
        {
            "file_id": 101,
            "name": "Pack A - Red Shoes",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1000,
        },
        {
            "file_id": 102,
            "name": "Pack B - Blue Hat",
            "version": "1.0",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 1000,
        },
    ]
    service.evaluate_mod_files_activity(game_domain, mod_uid, "Outfit Pack", online_v1)
    feed1 = service.get_feed(game_domain)
    # Pack A and Pack B are uninstalled optionals, so both get active cards
    assert len(feed1) == 2
    feed_names1 = {item["file_name"] for item in feed1}
    assert "Pack A - Red Shoes" in feed_names1
    assert "Pack B - Blue Hat" in feed_names1

    # Later: Main file is updated to v1.1, and Pack A is updated to v1.1
    online_v2 = [
        online_v1[0],
        online_v1[1],
        online_v1[2],
        {
            "file_id": 103,
            "name": "Outfit Main v1.1",
            "version": "1.1",
            "category_name": "MAIN",
            "category_id": 1,
            "uploaded_timestamp": 2000,
        },
        {
            "file_id": 104,
            "name": "Pack A - Red Shoes v1.1",
            "version": "1.1",
            "category_name": "OPTIONAL",
            "category_id": 3,
            "uploaded_timestamp": 2000,
        },
    ]
    service.evaluate_mod_files_activity(
        game_domain, mod_uid, "Outfit Pack", online_v2, existing_fids={"100", "101", "102"}
    )
    feed2 = service.get_feed(game_domain)
    # Must have exactly 3 cards total: 1 for Main (v1.1), 1 for Pack A (v1.1), 1 for Pack B (v1.0)
    assert len(feed2) == 3
    feed_fids = {item["file_id"] for item in feed2}
    assert feed_fids == {"103", "104", "102"}
    # Older Pack A v1.0 (101) must be discarded
    assert "101" not in feed_fids


@pytest.mark.parametrize("fail", [False, True])
def test_metadata_batch_notifies_final_persisted_count(tmp_path, monkeypatch, fail):
    from unittest.mock import Mock

    db = DatabaseManager(tmp_path / "activity.db")
    service = ActivityService(db)
    from uuid import uuid4

    uids = [str(uuid4()) for _ in range(3)]
    for uid in uids:
        seed_identity(db, uid, "test_game")
    received = []
    unsubscribe = event_bus.subscribe(ActivityFeedUpdated, received.append)
    count = Mock(wraps=db.get_activity_unread_count)
    monkeypatch.setattr(db, "get_activity_unread_count", count)
    try:

        def fetch():
            with service.batch_notifications():
                for uid in uids:
                    # The parser constructs services per result; they share this batch.
                    other = ActivityService(db)
                    with other.batch_notifications():
                        assert other.record_mod_unavailable("test_game", uid, "Test mod")
                assert received == []
                assert count.call_count == 0
                if fail:
                    raise OSError("provider disconnected")

        if fail:
            with pytest.raises(OSError):
                fetch()
        else:
            fetch()
        assert len(service.get_feed("test_game")) == 3
        assert len(received) == 1
        assert received[0].unread_count == 3
        assert count.call_count == 1
    finally:
        unsubscribe()
        db.close()


def test_activity_supersede_crash_preserves_prior_active_card(tmp_path: Path) -> None:
    import subprocess
    import sys

    db_path = tmp_path / "activity_crash.db"
    mod_uid = "320dc82c-5fdb-553c-ab76-0691521ee216"

    crash_script = """
import os
import sys
from pathlib import Path
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.activity_service import ActivityService

db_path, mod_uid = Path(sys.argv[1]), sys.argv[2]
db = DatabaseManager(db_path)
db.identities.get_or_create(ProviderModReference("test_game", ModSourceType.NEXUS, "100"))
with db.get_connection() as conn:
    conn.execute(
        "INSERT INTO mod_identities (mod_uid, game_domain, source, provider_mod_id) "
        "VALUES (?, 'test_game', 'nexus', '101')",
        (mod_uid,),
    )
db.record_activities([
    {
        "file_id": "10",
        "mod_uid": mod_uid,
        "game_id": "test_game",
        "mod_title": "Sample Mod",
        "file_name": "Sample Mod v1.0.zip",
        "version": "1.0",
        "category_name": "MAIN",
        "uploaded_timestamp": 1000,
    }
])

service = ActivityService(db)

def crash_on_insert(_activities):
    os._exit(43)

db.record_activities = crash_on_insert
service._deduplicate_and_persist_activities(
    "test_game",
    "test_game",
    mod_uid,
    [
        {
            "file_id": "11",
            "mod_uid": mod_uid,
            "game_id": "test_game",
            "mod_title": "Sample Mod",
            "file_name": "Sample Mod v1.1.zip",
            "version": "1.1",
            "category_name": "MAIN",
            "uploaded_timestamp": 2000,
        }
    ],
    {},
    [],
)
"""
    proc = subprocess.run(
        [sys.executable, "-c", crash_script, str(db_path), mod_uid],
        check=False,
    )
    assert proc.returncode == 43

    reopen_script = """
import json
import sys
from pathlib import Path
from dunamodmanager.core.db.manager import DatabaseManager

db = DatabaseManager(Path(sys.argv[1]))
try:
    rows = db.activity_feed.get_active_feed("test_game")
    print(json.dumps([r["file_id"] for r in rows]))
finally:
    db.close()
"""
    reopened = subprocess.run(
        [sys.executable, "-c", reopen_script, str(db_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert reopened.stdout.strip() == '["10"]'
