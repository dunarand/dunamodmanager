"""Unit tests for bisection triage, save prerequisites, and scope configuration."""

from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
    TROUBLESHOOTING_INTERNAL_TAGS,
)
from tests.bisector_helpers import dependency_service_mock
from tests.unit.identity_support import seed_identity


@pytest.fixture
def db_manager(isolated_db):
    """Create a pristine test database with all migrations applied."""
    return isolated_db


# ── 1. 3-Tier Tag Taxonomy (Database Layer) ──────────────────────────────────


def test_internal_tags_creation_and_filtering(db_manager):
    """Verify internal tags are created with is_internal=1 and hidden from normal queries."""
    repo = db_manager.tags
    game_id = "testgame"

    # Seed troubleshooting tags
    repo.ensure_troubleshooting_tags(game_id)

    # Standard get_tags (include_internal=False) should NOT return internal tags
    default_tags = repo.get_tags(game_id, include_internal=False)
    default_tag_ids = {t["tag_id"] for t in default_tags}
    assert len(TROUBLESHOOTING_INTERNAL_TAGS) > 0
    for internal_def in TROUBLESHOOTING_INTERNAL_TAGS:
        assert internal_def["tag_id"] not in default_tag_ids

    # get_tags with include_internal=True must return them
    all_tags = repo.get_tags(game_id, include_internal=True)
    all_tag_ids = {t["tag_id"] for t in all_tags}
    assert TAG_ALWAYS_INCLUDE in all_tag_ids
    assert TAG_NEVER_INCLUDE in all_tag_ids
    assert TAG_SAVE_PREREQ in all_tag_ids

    # Verify attributes of internal tag
    always_inc = next(t for t in all_tags if t["tag_id"] == TAG_ALWAYS_INCLUDE)
    assert bool(always_inc["is_internal"]) is True
    assert bool(always_inc["is_system"]) is True


def test_mod_tags_internal_filtering(db_manager):
    """Verify get_tags_for_mod and get_all_mod_tags_for_game respect include_internal."""
    repo = db_manager.tags
    game_id = "testgame"
    mod_uid = "ec5d510c-9e39-5842-b45a-77ab27e9057a"

    repo.ensure_troubleshooting_tags(game_id)
    # Create a user tag
    user_tag_id = repo.create_tag(game_id, "User Gameplay", "#ffffff")

    # Assign both a normal tag and an internal tag
    seed_identity(db_manager, mod_uid, game_id)
    repo.add_mod_tags_batch(game_id, [mod_uid], user_tag_id)
    repo.add_mod_tags_batch(game_id, [mod_uid], TAG_ALWAYS_INCLUDE)

    # Default mod tags query must exclude internal tags
    mod_tags_default = repo.get_tags_for_mod(game_id, mod_uid, include_internal=False)
    assert len(mod_tags_default) == 1
    assert mod_tags_default[0]["tag_id"] == user_tag_id

    # Explicit include_internal=True must return both
    mod_tags_all = repo.get_tags_for_mod(game_id, mod_uid, include_internal=True)
    assert len(mod_tags_all) == 2
    mod_tag_ids = {t["tag_id"] for t in mod_tags_all}
    assert user_tag_id in mod_tag_ids
    assert TAG_ALWAYS_INCLUDE in mod_tag_ids

    # Check get_all_mod_tags_for_game
    all_game_tags_default = repo.get_all_mod_tags_for_game(game_id, include_internal=False)
    assert len(all_game_tags_default.get(mod_uid, [])) == 1

    all_game_tags_all = repo.get_all_mod_tags_for_game(game_id, include_internal=True)
    assert len(all_game_tags_all.get(mod_uid, [])) == 2


def test_delete_tag_protects_internal_tags(db_manager):
    """Verify delete_tag refuses to delete internal or system tags."""
    repo = db_manager.tags
    game_id = "testgame"
    repo.ensure_troubleshooting_tags(game_id)

    with pytest.raises(ValueError, match="Cannot delete system tag"):
        repo.delete_tag(game_id, TAG_ALWAYS_INCLUDE)
    with pytest.raises(ValueError, match="Cannot delete system tag"):
        repo.delete_tag(game_id, TAG_NEVER_INCLUDE)
    with pytest.raises(ValueError, match="Cannot delete system tag"):
        repo.delete_tag(game_id, TAG_SAVE_PREREQ)


# ── 2. Stage 0 Triage & Prerequisite Bisection ────────────────────────────────


def test_stage_0_vanilla_crash_to_triage():
    """Verify vanilla crash leads to STAGE_0_TRIAGE with steam validate URL."""
    from tests.bisector_helpers import bisector_manager_mock

    mgr = bisector_manager_mock(
        [
            {
                "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
                "title": "Mod 1",
                "is_enabled": True,
            },
            {
                "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
                "title": "Mod 2",
                "is_enabled": True,
            },
        ]
    )
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")
    engine.deploy_current_step("test_game")

    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.STAGE_0_TRIAGE
    assert outcome.is_terminal is False
    assert outcome.triage_data is not None
    assert outcome.triage_data["steam_app_id"] is None


def test_stage_0_triage_new_game_success_starts_prereq_bisect():
    """Verify Option (b) New Game boots fine routes to prerequisite discovery."""
    from tests.bisector_helpers import bisector_manager_mock

    mgr = bisector_manager_mock(
        [
            {
                "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
                "title": "Mod 1",
                "is_enabled": True,
            },
            {
                "mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc",
                "title": "Mod 2",
                "is_enabled": True,
            },
        ]
    )
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")
    engine.deploy_current_step("test_game")
    engine.record_outcome("test_game", crashed=True)

    # Option (b): New game test succeeded (new_game_crashed=False)
    triage_step = engine.handle_stage_0_triage_new_game_outcome("test_game", new_game_crashed=False)
    assert triage_step.stage == BisectorStage.STAGE_0_TRIAGE
    assert triage_step.is_terminal is False
    assert triage_step.triage_data is not None
    assert triage_step.triage_data.get("save_dependent_confirmed") is True

    # User initiates Prerequisite Discovery
    prereq_step = engine.start_prerequisite_bisection("test_game")
    assert prereq_step.stage == BisectorStage.STAGE_0_PREREQ_BISECT
    assert len(engine.prereq_pool) == 2


def test_prerequisite_bisection_flow_and_auto_tagging():
    """Verify prerequisite bisection discovers minimal bootable set and stamps TAG_SAVE_PREREQ."""
    from tests.bisector_helpers import bisector_manager_mock

    mgr = bisector_manager_mock(
        [
            {
                "mod_uid": "51cd1790-ec23-5205-a50d-3bef4c952674",
                "title": "Prereq 1",
                "is_enabled": True,
            },
            {
                "mod_uid": "8b72e2ff-3e71-50f1-a66a-3a2433a01784",
                "title": "Prereq 2",
                "is_enabled": True,
            },
            {
                "mod_uid": "cd59effc-771a-5ac1-9ed2-7219b996003b",
                "title": "Other Mod",
                "is_enabled": True,
            },
        ]
    )
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("testgame")
    engine.deploy_current_step("testgame")
    engine.record_outcome("testgame", crashed=True)

    # Start prerequisite bisection directly
    step = engine.start_prerequisite_bisection("testgame")
    assert step.stage == BisectorStage.STAGE_0_PREREQ_BISECT
    assert len(step.deployed_mod_uids) > 0

    # Simulate testing subsets until bootable set is found
    # Case 1: First test failed to boot (boots=False)
    step = engine.record_prerequisite_outcome("testgame", boots=False)
    assert step.stage in (BisectorStage.STAGE_0_PREREQ_BISECT, BisectorStage.STAGE_SCOPE_CONFIG)

    # Advance until completion
    while step.stage == BisectorStage.STAGE_0_PREREQ_BISECT:
        step = engine.record_prerequisite_outcome("testgame", boots=True)

    assert step.stage == BisectorStage.STAGE_SCOPE_CONFIG
    # Batch tag stamping must have been invoked
    if engine.save_prereq_ids:
        mgr.add_mod_tags_batch.assert_called()


# ── 3. Mod Scoping Configuration & Candidate Pool ────────────────────────────


def test_candidate_pool_scoping_formula():
    """Verify Candidates = Initial Enabled - (Always Include + Never Include)."""
    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {"mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d", "title": "Mod 1", "is_enabled": True},
        {"mod_uid": "45688498-368f-55af-bbdd-d7725b902bfc", "title": "Mod 2", "is_enabled": True},
        {"mod_uid": "6ae1a438-b5b3-527a-8400-328f64e81c07", "title": "Mod 3", "is_enabled": True},
        {"mod_uid": "a1f3d1c7-eb8a-5675-9722-a916e43115bc", "title": "Mod 4", "is_enabled": True},
        {
            "mod_uid": "3066444a-5bc5-5c34-b945-377e90f61d2e",
            "title": "Disabled Mod",
            "is_enabled": False,
        },
    ]
    mgr.get_all_mod_tags.return_value = {
        "aa28c91d-6eaa-5f16-9034-419d9585236d": [{"tag_id": TAG_ALWAYS_INCLUDE, "name": "Always"}],
        "45688498-368f-55af-bbdd-d7725b902bfc": [{"tag_id": TAG_NEVER_INCLUDE, "name": "Never"}],
    }

    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")

    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" in engine.always_include_ids
    assert "45688498-368f-55af-bbdd-d7725b902bfc" in engine.never_include_ids
    # Candidates must strictly be {m3, m4}
    assert set(engine.candidates) == {
        "6ae1a438-b5b3-527a-8400-328f64e81c07",
        "a1f3d1c7-eb8a-5675-9722-a916e43115bc",
    }
    assert "aa28c91d-6eaa-5f16-9034-419d9585236d" not in engine.candidates
    assert "45688498-368f-55af-bbdd-d7725b902bfc" not in engine.candidates
    assert "3066444a-5bc5-5c34-b945-377e90f61d2e" not in engine.candidates


def test_dependency_conflict_warning_and_temporary_deployment():
    """Verify dependent on never_include mod is temporarily deployed with a warning."""
    mgr = MagicMock()
    mgr.get_local_mods.return_value = [
        {"mod_uid": "89b3999f-7846-5c7e-a77c-227c9179f3fe", "title": "Weapon", "is_enabled": True},
        {
            "mod_uid": "9bd7f2c8-a0e4-5a94-a113-603869bf52c4",
            "title": "Excluded Lib",
            "is_enabled": True,
        },
    ]
    mgr.get_all_mod_tags.return_value = {
        "9bd7f2c8-a0e4-5a94-a113-603869bf52c4": [{"tag_id": TAG_NEVER_INCLUDE, "name": "Never"}],
    }

    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()
    # weapon_mod depends on excluded_framework
    dep_svc.get_dependency_status.side_effect = lambda g_id, m_id: (
        [{"effective_req_uid": "9bd7f2c8-a0e4-5a94-a113-603869bf52c4", "notes": ""}]
        if m_id == "89b3999f-7846-5c7e-a77c-227c9179f3fe"
        else []
    )
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Compute closure for weapon_mod
    closure = engine.compute_transitive_closure(
        {"89b3999f-7846-5c7e-a77c-227c9179f3fe"}, "test_game"
    )
    # Excluded framework should be in closure so game doesn't crash from missing dependency
    assert "9bd7f2c8-a0e4-5a94-a113-603869bf52c4" in closure
    # Conflict warning must be recorded
    assert len(engine.dependency_conflicts) > 0
    assert any("9bd7f2c8-a0e4-5a94-a113-603869bf52c4" in c for c in engine.dependency_conflicts)


def test_scoping_serialization_roundtrip():
    """Serialization preserves scope selections, save prerequisites, and dependency conflicts."""
    mgr = MagicMock()
    engine = BisectorEngine(manager=mgr)
    engine.game_id = "testgame"
    engine.stage = BisectorStage.STAGE_SCOPE_CONFIG
    engine.always_include_ids = {"pin1", "pin2"}
    engine.never_include_ids = {"ex1"}
    engine.save_prereq_ids = {"pr1"}
    engine.dependency_conflicts = ["Conflict warning 1"]

    data = engine.to_dict()
    assert set(data["always_include_ids"]) == {"pin1", "pin2"}
    assert data["never_include_ids"] == ["ex1"]
    assert data["save_prereq_ids"] == ["pr1"]
    assert data["dependency_conflicts"] == ["Conflict warning 1"]

    restored = BisectorEngine.from_dict(data, manager=mgr)
    assert restored.stage == BisectorStage.STAGE_SCOPE_CONFIG
    assert restored.always_include_ids == {"pin1", "pin2"}
    assert restored.never_include_ids == {"ex1"}
    assert restored.save_prereq_ids == {"pr1"}
    assert restored.dependency_conflicts == ["Conflict warning 1"]


def test_bisector_detect_steam_app_id_without_manager_and_path_fallback(tmp_path, monkeypatch):
    """Verify Steam App ID detection works without a manager and caches path-based fallbacks."""
    from types import SimpleNamespace

    from dunamodmanager.core.plugins.registry import plugin_registry

    game_dir = tmp_path / "steamapps" / "common" / "SyntheticGame"
    game_dir.mkdir(parents=True)
    plugin = SimpleNamespace(steam_app_id=None, deployment_root=game_dir)

    scan_calls: list[str] = []

    def _fake_find_steam_app_by_path(path):
        scan_calls.append(str(path))
        return {"appid": "701301"}

    monkeypatch.setattr(
        plugin_registry, "find_plugin", lambda gid: plugin if gid == "test_game" else None
    )
    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_app_by_path", _fake_find_steam_app_by_path
    )

    # Standalone detection succeeds even when manager=None
    standalone_engine = BisectorEngine(manager=None)
    assert standalone_engine._detect_steam_app_id("test_game") == "701301"
    assert len(scan_calls) == 1

    # Repeated detection hits cache without re-scanning disk
    assert standalone_engine._detect_steam_app_id("test_game") == "701301"
    assert len(scan_calls) == 1

    # Stage 0 triage populates steam_app_id and subsequent get_current_step_info uses cache
    scan_calls.clear()
    from tests.bisector_helpers import bisector_manager_mock

    mgr = bisector_manager_mock(
        [
            {
                "mod_uid": "aa28c91d-6eaa-5f16-9034-419d9585236d",
                "title": "Mod 1",
                "is_enabled": True,
            },
        ]
    )
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")
    engine.deploy_current_step("test_game")
    triage_step = engine.record_outcome("test_game", crashed=True)

    assert triage_step.stage == BisectorStage.STAGE_0_TRIAGE
    assert triage_step.steam_app_id == "701301"
    assert triage_step.triage_data["steam_app_id"] == "701301"
    assert len(scan_calls) == 1

    # Subsequent get_current_step_info calls must not re-scan the filesystem
    refreshed_step = engine.get_current_step_info()
    assert refreshed_step.steam_app_id == "701301"
    assert refreshed_step.triage_data["steam_app_id"] == "701301"
    assert len(scan_calls) == 1

    # UI-thread callers with allow_disk_probe=False must never hit disk even on cache miss
    plugin.deployment_root = tmp_path / "relocated_game"
    non_probing_step = engine.get_current_step_info(allow_disk_probe=False)
    assert non_probing_step.steam_app_id is None
    assert len(scan_calls) == 1
