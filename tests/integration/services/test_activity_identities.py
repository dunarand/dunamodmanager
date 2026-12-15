"""Application consumers preserve parent UUID, activity, file and component identities."""

import errno
from types import SimpleNamespace
from uuid import uuid4

import pytest

from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.config import config
from dunamodmanager.core.events import ActivityFeedUpdated, event_bus
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.services.activity_service import ActivityService
from dunamodmanager.core.services.conflict_service import (
    CollisionType,
    ConflictService,
)
from dunamodmanager.core.troubleshooting.session import ModSnapshot, TroubleshootingSessionManager
from tests.integration.identity_helpers import local_mod_identity


def _mod(db, raw="100", source=ModSourceType.NEXUS, game="test_game"):
    identity = db.identities.get_or_create(ProviderModReference(game, source, raw))
    db.save_mod_metadata(game, identity.mod_uid, {"name": "Test Mod"})
    return identity.mod_uid


def _activity(uid, fid="1", name="Test file", timestamp=1):
    return {
        "mod_uid": uid,
        "game_id": "test_game",
        "file_id": fid,
        "file_name": name,
        "category_name": "MAIN",
        "uploaded_timestamp": timestamp,
    }


def test_activity_actions_do_not_collide_on_provider_file_id(isolated_db):
    db = isolated_db
    first, second = _mod(db), _mod(db, "200")
    db.record_activities([_activity(first), _activity(second)])
    service = ActivityService(db)
    rows = service.get_feed("test_game")
    assert len(rows) == 2
    assert service.get_known_activity_keys("test_game") == {(first, "1"), (second, "1")}
    target = next(row for row in rows if row["mod_uid"] == first)
    assert service.dismiss_activity("test_game", target["activity_uid"])
    assert [row["mod_uid"] for row in service.get_feed("test_game")] == [second]


def test_superseded_activity_deletes_its_activity_uuid_only(isolated_db):
    db = isolated_db
    first, second = _mod(db), _mod(db, "200")
    db.record_activities([_activity(first), _activity(second)])
    service = ActivityService(db)
    service._deduplicate_and_persist_activities(
        "test_game", "test_game", first, [_activity(first, "2", timestamp=2)], {}, []
    )
    assert service.get_known_activity_keys("test_game") == {(first, "2"), (second, "1")}


@pytest.mark.parametrize(
    ("source", "raw", "label"),
    [
        (ModSourceType.NEXUS, "100", "Nexus Mods"),
        (ModSourceType.GITHUB, "test_owner/test_repo", "GitHub"),
        (ModSourceType.THUNDERSTORE, "test_namespace/test_package", "Thunderstore"),
    ],
)
def test_unavailable_activity_resolves_source_from_registry(isolated_db, source, raw, label):
    db = isolated_db
    uid = _mod(db, raw, source)
    service = ActivityService(db)
    assert service.record_mod_unavailable("test_game", uid, "Test Mod", 404)
    assert not service.record_mod_unavailable("test_game", uid, "Test Mod", 404)
    row = service.get_feed("test_game")[0]
    assert row["mod_uid"] == uid
    assert label in row["description"]
    assert service.record_mod_deprecated("test_game", uid, "Test Mod", "v2")
    assert any(row["version"] == "v2" for row in service.get_feed("test_game"))


def test_local_identity_has_no_upstream_availability_alert(isolated_db):
    db = isolated_db
    uid = local_mod_identity(db, "test_game").mod_uid
    service = ActivityService(db)
    assert not service.record_mod_unavailable("test_game", uid, "Local Mod")
    assert not service.record_mod_deprecated("test_game", uid, "Local Mod")
    assert service.get_feed("test_game") == []


@pytest.mark.parametrize("uid", ["100", "00000000-0000-4000-8000-000000000003"])
def test_activity_rejects_unbound_parent(isolated_db, uid):
    db = isolated_db
    service = ActivityService(db)
    with pytest.raises(ValueError):
        service.record_mod_unavailable("test_game", uid, "Unknown Mod")
    assert service.get_feed("test_game") == []


def test_activity_rejects_wrong_game_parent(isolated_db):
    db = isolated_db
    uid = _mod(db, game="other_game")
    service = ActivityService(db)
    with pytest.raises(ValueError):
        service.record_mod_deprecated("test_game", uid, "Wrong Game Mod")
    assert service.get_feed("test_game") == []


@pytest.mark.parametrize("failure", [errno.ENOSPC, errno.EACCES])
def test_activity_persistence_error_propagates_without_notification(
    isolated_db, monkeypatch, failure
):
    db = isolated_db
    uid = _mod(db)
    service = ActivityService(db)
    events = []
    unsubscribe = event_bus.subscribe(ActivityFeedUpdated, events.append)

    def fail(_):
        raise OSError(failure, "injected storage failure")

    monkeypatch.setattr(db, "record_activities", fail)
    try:
        with pytest.raises(OSError) as error:
            service.record_mod_unavailable("test_game", uid, "Test Mod")
        assert error.value.errno == failure
        assert events == []
    finally:
        unsubscribe()


def test_activity_keeps_registered_file_id_when_metadata_is_missing(isolated_db):
    db = isolated_db
    service = ActivityService(db)
    result = service._match_unindexed_installed_file(
        "Test file.zip", "registered-file", {}, [{"file_id": "other-file", "name": "Test file"}]
    )
    assert result["file_id"] == "registered-file"


def test_analytics_source_composition_uses_registry(isolated_db):
    db = isolated_db
    for source, raw in [
        (ModSourceType.NEXUS, "100"),
        (ModSourceType.GITHUB, "owner/repo"),
        (ModSourceType.THUNDERSTORE, "namespace/package"),
    ]:
        uid = _mod(db, raw, source)
        db.save_local_file("test_game", uid, f"{source}.zip", ModStatus.ENABLED)
    local = local_mod_identity(db, "test_game")
    db.save_local_file("test_game", local.mod_uid, "local.zip", ModStatus.ENABLED)
    other = _mod(db, game="other_game")
    db.save_local_file("other_game", other, "other.zip", ModStatus.ENABLED)
    collector = AnalyticsCollector(db.conn_mgr)
    distribution = collector.collect_game_report("test_game").source_composition
    assert {row.source_type: row.mod_count for row in distribution} == {
        source: 1 for source in ModSourceType
    }
    assert sum(row.percentage for row in distribution) == 100


@pytest.mark.parametrize("same_parent", [False, True], ids=["physical", "variant"])
def test_deployment_health_preserves_collision_identities(isolated_db, test_plugin, same_parent):
    db = isolated_db
    game_id = test_plugin.domain_name
    first = _mod(db, game=game_id)
    second = first if same_parent else _mod(db, "200", game=game_id)
    disabled = _mod(db, "300", game=game_id)
    staging = config.get_game_staging_dir(game_id)
    components = []
    rel_path = "shared.txt"
    for option, uid, status in (
        ("first", first, ModStatus.ENABLED),
        ("second", second, ModStatus.ENABLED),
        ("disabled", disabled, ModStatus.DISABLED),
    ):
        file_name = f"{option}.zip"
        db.save_local_file(game_id, uid, file_name, status)
        folder = staging / f"{option}_{uid}"
        folder.mkdir()
        (folder / ".dmm_staged").write_text(file_name, encoding="utf-8")
        DeploymentManifest(
            mod_uid=uid,
            file_name=file_name,
            deployed_files=[DeploymentRecord(rel_path, "symlink", rel_path, sha256=option)],
        ).save(folder / ".dmm_manifest.json")
        components.append(ModComponent(uid, folder.name).key)

    with ConflictService(db) as service:
        report = service.scan_for_collisions(game_id)

    assert report.unresolved_conflicts_count == 1
    (collision,) = report.unresolved_collisions
    assert collision.rel_path == rel_path
    if same_parent:
        assert collision.collision_type == CollisionType.VARIANT
        assert set(collision.competing_selectors) == set(components[:2])
    else:
        assert collision.collision_type == CollisionType.PHYSICAL
        assert set(collision.competing_selectors) == {first, second}


def test_snapshot_round_trip_retains_files_and_parent_uuid():
    uid = str(uuid4())
    manager = SimpleNamespace(
        get_local_mods=lambda _: [
            {
                "mod_uid": uid,
                "title": "Option A",
                "active_file_name": "first.zip",
                "status": ModStatus.ENABLED,
            },
            {
                "mod_uid": uid,
                "title": "Option B",
                "active_file_name": "second.zip",
                "status": ModStatus.ENABLED,
            },
        ]
    )
    captured = TroubleshootingSessionManager.capture_snapshot("test_game", manager)
    restored = ModSnapshot.from_dict(captured.to_dict())
    assert restored.active_mod_uids == {uid}
    assert restored.mods[uid].enabled_files == [
        ("Option A", "first.zip"),
        ("Option B", "second.zip"),
    ]
    corrupted = restored.to_dict()
    corrupted["mods"][str(uuid4())] = corrupted["mods"].pop(uid)
    with pytest.raises(ValueError):
        ModSnapshot.from_dict(corrupted)


def test_activity_dismissal_is_game_scoped(isolated_db):
    db = isolated_db
    uid = _mod(db)
    db.record_activities([_activity(uid)])
    service = ActivityService(db)
    row = service.get_feed("test_game")[0]
    assert row["source"] == ModSourceType.NEXUS
    assert row["provider_mod_id"] == "100"
    assert not service.dismiss_activity("other_game", row["activity_uid"])
    assert service.get_unread_count("test_game") == 1


def test_analytics_dependency_sql_and_leaderboards_return_uuid_parents(isolated_db):
    db = isolated_db
    parent, target = _mod(db), _mod(db, "200")
    db.save_local_file("test_game", parent, "parent.zip", ModStatus.ENABLED)
    db.save_local_file("test_game", target, "target.zip", ModStatus.DISABLED)
    db.save_mod_requirements(
        "test_game", parent, [{"req_mod_uid": target, "req_mod_name": "Target"}]
    )
    collector = AnalyticsCollector(db.conn_mgr)
    report = collector.collect_game_report("test_game")
    assert report.total_mods == 2
    assert sum(row.mod_count for row in report.categories) == 2
    assert report.superlatives.keystone_mod_uid == target
    boards = report.leaderboards
    assert [entry.mod_uid for entry in boards.top_dependencies] == [parent]
    assert [entry.mod_uid for entry in boards.top_depended_upon] == [target]


def test_successful_dismissal_event_identifies_only_the_persisted_activity(isolated_db):
    db = isolated_db
    service = ActivityService(db)
    uid = _mod(db)
    assert service.record_mod_deprecated("test_game", uid, "Test Mod", "v2")
    activity_uid = service.get_feed("test_game")[0]["activity_uid"]
    events = []
    unsubscribe = event_bus.subscribe(ActivityFeedUpdated, events.append)
    try:
        assert not service.dismiss_activity("other_game", activity_uid)
        assert events == []
        assert service.dismiss_activity("test_game", activity_uid)
        assert service.get_feed("test_game") == []
        assert len(events) == 1
        assert events[0].game_id == "test_game"
        assert events[0].dismissed_activity_uid == activity_uid
    finally:
        unsubscribe()
