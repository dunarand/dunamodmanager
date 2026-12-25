"""Unit tests for unavailable/deleted mod detection and Activity Feed notification."""

from unittest.mock import MagicMock

import pytest
import requests

from dunamodmanager.core.events import ActivityFeedUpdated, event_bus
from dunamodmanager.core.services.activity_service import ActivityService
from dunamodmanager.core.services.mod_metadata_sync import (
    _batch_verify_unavailable_mods,
    _persist_fetched_mod_result,
)
from tests.unit.identity_support import seed_identity


@pytest.fixture
def temp_db(isolated_db):
    for uid in [
        "1075a1a4-f8e8-53da-8e2a-697aca9d2988",
        "2a6bba76-135e-5f07-8b1c-854ff1f5438e",
        "6dcf3a00-ca67-5330-b45d-a0288305979e",
        "a18431b5-f1a5-579e-8d61-63feb214cf1c",
    ]:
        seed_identity(isolated_db, uid, "test_game")
    return isolated_db


def test_record_mod_unavailable_http_code(temp_db):
    """Test recording an unavailable mod activity using HTTP status code."""
    events_received = []

    def _handler(ev: ActivityFeedUpdated) -> None:
        events_received.append(ev)

    unsub = event_bus.subscribe(ActivityFeedUpdated, _handler)
    try:
        service = ActivityService(temp_db)
        res = service.record_mod_unavailable(
            game_domain="test_game",
            mod_uid="2a6bba76-135e-5f07-8b1c-854ff1f5438e",
            mod_title="Arasaka Cyberware",
            status_code=404,
        )
        assert res is True
        assert len(events_received) == 1
        assert events_received[0].game_id == "test_game"
        assert events_received[0].unread_count == 1

        feed = service.get_feed("test_game")
        assert len(feed) == 1
        item = feed[0]
        assert item["file_id"] == "deleted_test_game_2a6bba76-135e-5f07-8b1c-854ff1f5438e"
        assert item["mod_uid"] == "2a6bba76-135e-5f07-8b1c-854ff1f5438e"
        assert item["mod_title"] == "Arasaka Cyberware"
        assert item["category_name"] == "MOD_DELETED"
        assert "HTTP 404" in item["file_name"]
        assert "404" in item["description"]
    finally:
        unsub()


def test_record_mod_unavailable_string_status(temp_db):
    """Test recording an unavailable mod activity using string status (e.g. from v3 /mods/batch)."""
    service = ActivityService(temp_db)
    res = service.record_mod_unavailable(
        game_domain="test_game",
        mod_uid="1075a1a4-f8e8-53da-8e2a-697aca9d2988",
        mod_title="Hidden Weapon Pack",
        status_code="removed",
    )
    assert res is True

    feed = service.get_feed("test_game")
    assert len(feed) == 1
    item = feed[0]
    assert item["file_id"] == "deleted_test_game_1075a1a4-f8e8-53da-8e2a-697aca9d2988"
    assert item["category_name"] == "MOD_DELETED"
    assert "Removed" in item["file_name"]
    assert "Removed" in item["description"]


def test_record_mod_unavailable_deduplication(temp_db):
    """Test that duplicate unavailable records for the same mod/game are ignored."""
    service = ActivityService(temp_db)
    res1 = service.record_mod_unavailable(
        game_domain="test_game",
        mod_uid="a18431b5-f1a5-579e-8d61-63feb214cf1c",
        mod_title="Unique Mod",
        status_code=404,
    )
    assert res1 is True

    # Second call should be ignored (INSERT OR IGNORE)
    res2 = service.record_mod_unavailable(
        game_domain="test_game",
        mod_uid="a18431b5-f1a5-579e-8d61-63feb214cf1c",
        mod_title="Unique Mod",
        status_code=404,
    )
    assert res2 is False

    feed = service.get_feed("test_game")
    assert len(feed) == 1


def test_batch_verify_unavailable_mods_preserves_metadata_and_records_activity(temp_db):
    """Test that _batch_verify_unavailable_mods preserves existing metadata and records activity."""
    seed_identity(temp_db, "2a6bba76-135e-5f07-8b1c-854ff1f5438e", "test_game")
    temp_db.save_mod_metadata(
        "test_game",
        "2a6bba76-135e-5f07-8b1c-854ff1f5438e",
        {
            "name": "Original Cyberware",
            "author": "AwesomeAuthor",
            "version": "2.0.1",
            "description": "A great mod.",
            "picture_url": "https://example.com/pic.jpg",
            "category_id": 5,
            "updated_timestamp": 1700000000,
        },
    )

    client = MagicMock()
    client.get_mods_batch.return_value = [
        {
            "mod_id": temp_db.identities.get(
                "2a6bba76-135e-5f07-8b1c-854ff1f5438e"
            ).provider_mod_id,
            "status": "removed",
            "thumbnail_url": "",
        }
    ]

    unavailable_ids = _batch_verify_unavailable_mods(
        "test_game", ["2a6bba76-135e-5f07-8b1c-854ff1f5438e"], client, temp_db
    )
    assert "2a6bba76-135e-5f07-8b1c-854ff1f5438e" in unavailable_ids

    # Metadata should preserve original name, author, and version
    meta = temp_db.get_mod_metadata("test_game", "2a6bba76-135e-5f07-8b1c-854ff1f5438e")
    assert meta is not None
    assert meta["name"] == "Original Cyberware"
    assert meta["author"] == "AwesomeAuthor"
    assert meta["version"] == "2.0.1"
    assert meta["description"] == "A great mod."
    assert (
        temp_db.mods.metadata.get_upstream_status(
            "test_game", "2a6bba76-135e-5f07-8b1c-854ff1f5438e"
        )
        == "removed"
    )
    assert meta["picture_url"] == "https://example.com/pic.jpg"

    # Activity feed should contain deleted alert with original title
    act_service = ActivityService(temp_db)
    feed = act_service.get_feed("test_game")
    assert len(feed) == 1
    assert feed[0]["mod_title"] == "Original Cyberware"
    assert feed[0]["category_name"] == "MOD_DELETED"


def test_persist_fetched_mod_result_preserves_metadata_and_records_activity(temp_db):
    """Test that _persist_fetched_mod_result on 404 preserves metadata and notifies."""
    seed_identity(temp_db, "1075a1a4-f8e8-53da-8e2a-697aca9d2988", "test_game")
    temp_db.save_mod_metadata(
        "test_game",
        "1075a1a4-f8e8-53da-8e2a-697aca9d2988",
        {
            "name": "Custom Vehicle",
            "author": "VehicleDev",
            "version": "1.0",
            "description": "Fast car.",
            "picture_url": "https://example.com/car.jpg",
            "category_id": 3,
            "updated_timestamp": 1700000000,
        },
    )
    was_existing = temp_db.get_mod_metadata("test_game", "1075a1a4-f8e8-53da-8e2a-697aca9d2988")

    mock_resp = MagicMock()
    mock_resp.status_code = 404
    http_err = requests.HTTPError(response=mock_resp)

    _persist_fetched_mod_result(
        game_domain="test_game",
        db=temp_db,
        mod_uid="1075a1a4-f8e8-53da-8e2a-697aca9d2988",
        data=None,
        files=None,
        file_updates=None,
        was_existing=dict(was_existing) if was_existing else None,
        err=http_err,
    )

    meta = temp_db.get_mod_metadata("test_game", "1075a1a4-f8e8-53da-8e2a-697aca9d2988")
    assert meta is not None
    assert meta["name"] == "Custom Vehicle"
    assert meta["author"] == "VehicleDev"
    assert meta["description"] == "Fast car."
    assert (
        temp_db.mods.metadata.get_upstream_status(
            "test_game", "1075a1a4-f8e8-53da-8e2a-697aca9d2988"
        )
        == "404"
    )

    act_service = ActivityService(temp_db)
    feed = act_service.get_feed("test_game")
    assert len(feed) == 1
    assert feed[0]["mod_title"] == "Custom Vehicle"
    assert feed[0]["category_name"] == "MOD_DELETED"


@pytest.mark.gui
def test_mod_item_is_unavailable_property():
    """Test ModItem is_unavailable property and notification."""
    from dunamodmanager.gui.models import ModItem

    item_normal = ModItem(mod_uid="6dcf3a00-ca67-5330-b45d-a0288305979e", title="Active Mod")
    assert item_normal.is_unavailable is False

    item_unavail = ModItem(
        mod_uid="2a6bba76-135e-5f07-8b1c-854ff1f5438e",
        title="Deleted Mod",
        is_unavailable=True,
    )
    assert item_unavail.is_unavailable is True

    # Description fallback detection
    item_desc = ModItem(
        mod_uid="1075a1a4-f8e8-53da-8e2a-697aca9d2988",
        title="Deleted Mod via Desc",
        description="Unavailable on Nexus Mods (404)",
    )
    assert item_desc.is_unavailable is True

    # Setter and notification
    notifications = []
    item_normal.connect(
        "notify::is-unavailable", lambda it, pspec: notifications.append(it.is_unavailable)
    )
    item_normal.is_unavailable = True
    assert item_normal.is_unavailable is True
    assert notifications == [True]
