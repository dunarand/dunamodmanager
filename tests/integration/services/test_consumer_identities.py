"""Application facade and event boundaries keep parent UUIDs separate from provider IDs."""

from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.events import (
    DependenciesUpdated,
    DownloadCompleted,
    EventBus,
    ModStatusChanged,
    ModVersionSwitched,
)
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def manager(tmp_path: Path, request):
    db = DatabaseManager(tmp_path / "consumer.sqlite")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    manager.nexus_client = Mock()
    return manager


def test_provider_actions_resolve_registry_and_reject_other_game(manager):
    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "72")
    uid = manager.db.identities.get_or_create(reference).mod_uid
    other = manager.db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.GITHUB, "TestTeam/TestRepo")
    ).mod_uid
    manager.endorse_mod("test_game", uid, "2")
    manager.api.endorse_mod.assert_called_once_with("test_game", 72, "2")
    manager.track_mod("test_game", uid)
    manager.api.track_mod.assert_called_once_with("test_game", 72)
    assert manager.endorse_mod("test_game", other) is None
    with pytest.raises(ValueError):
        manager.track_mod("other_game", uid)
    with pytest.raises(ValueError):
        manager.track_mod("test_game", "72")
    assert manager.get_mod_browser_url("test_game", other) == "https://github.com/TestTeam/TestRepo"


def test_download_facade_queues_uuid_and_explicit_reference(manager, monkeypatch):
    import inspect

    from dunamodmanager.core.downloader import DownloadManager, downloader

    reference = ProviderModReference("test_game", ModSourceType.NEXUS, "72")
    uid = manager.db.identities.get_or_create(reference).mod_uid
    manager.nexus_client.get_download_link.return_value = [{"URI": "https://example.invalid/a"}]
    queued = Mock()
    monkeypatch.setattr(downloader, "queue_download", queued)
    manager.download_mod("test_game", uid, "9")
    manager.nexus_client.get_download_link.assert_called_once_with("test_game", "72", "9")
    bound = inspect.signature(DownloadManager.queue_download).bind(
        None, *queued.call_args.args, **queued.call_args.kwargs
    )
    bound.apply_defaults()
    assert bound.arguments["mod_uid"] == uid
    assert bound.arguments["reference"] == reference
    assert bound.arguments["file_id"] == "9"
    with pytest.raises(ValueError):
        manager.download_mod("other_game", uid, "9")
    assert queued.call_count == 1


def test_missing_download_links_do_not_enqueue(manager, monkeypatch):
    from dunamodmanager.core.downloader import downloader

    uid = manager.db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "72")
    ).mod_uid
    manager.nexus_client.get_download_link.return_value = []
    queued = Mock()
    monkeypatch.setattr(downloader, "queue_download", queued)
    assert manager.download_mod("test_game", uid, "9") is None
    queued.assert_not_called()


def test_uuid_events_publish_same_identity_without_changing_file(manager, tmp_path):
    uid = local_mod_identity(manager.db, "test_game").mod_uid
    bus = EventBus()
    seen = []
    for event_type in (
        ModStatusChanged,
        DependenciesUpdated,
        DownloadCompleted,
        ModVersionSwitched,
    ):
        assert "mod_uid" in {field.name for field in fields(event_type)}
        assert "mod_id" not in {field.name for field in fields(event_type)}
        bus.subscribe(event_type, seen.append)
    event = DownloadCompleted("test_game", uid, "9", "part.zip", tmp_path / "part.zip")
    bus.publish(event)
    assert seen == [event]
    assert seen[0].mod_uid == uid and seen[0].file_id == "9"


def test_activity_facade_keeps_action_identity_separate(manager):
    service = SimpleNamespace(
        get_known_activity_keys=Mock(return_value={("parent", "9")}),
        dismiss_activity=Mock(return_value=True),
    )
    manager.activity_service = service
    assert manager.get_known_activity_keys("test_game") == {("parent", "9")}
    assert manager.dismiss_activity("test_game", "activity-uuid")
    service.dismiss_activity.assert_called_once_with("test_game", "activity-uuid")
