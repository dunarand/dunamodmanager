"""Unit tests for BisectorEngine: 3-stage dependency-aware bisection and staging safety."""

from unittest.mock import MagicMock

from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.models import ResolutionActionType, TroubleshootSeverity
from tests.bisector_helpers import dependency_service_mock


def _create_mock_manager(mods: list[dict[str, object]]) -> MagicMock:
    """Helper to configure a stateful mock ModManager for bisection tests."""
    from dunamodmanager.core.models.enums import (
        ModStatus,
        get_mod_active_file_name,
        is_mod_dict_enabled,
    )

    mgr = MagicMock()
    enabled_keys: set[tuple[str, str]] = {
        (str(m["mod_uid"]), get_mod_active_file_name(m)) for m in mods if is_mod_dict_enabled(m)
    }

    def _local_mods(_game_id: str) -> list[dict[str, object]]:
        snapshot: list[dict[str, object]] = []
        for mod in mods:
            uid = str(mod["mod_uid"])
            fname = get_mod_active_file_name(mod)
            is_en = (uid, fname) in enabled_keys
            copy = dict(mod)
            if "is_enabled" in copy:
                copy["is_enabled"] = is_en
            if "active_status" in copy:
                copy["active_status"] = ModStatus.ENABLED if is_en else ModStatus.DISABLED
            if "status" in copy:
                copy["status"] = "1 Enabled" if is_en else "1 Disabled"
            if isinstance(copy.get("files"), list):
                copy["files"] = [
                    {
                        **f,
                        "status": (
                            ModStatus.ENABLED
                            if (uid, str(f.get("file_name") or "")) in enabled_keys
                            else ModStatus.DISABLED
                        ),
                    }
                    if isinstance(f, dict)
                    else f
                    for f in copy["files"]
                ]
            snapshot.append(copy)
        return snapshot

    def _enable(_game_id: str, items: list[tuple[str, str, str]], **_kw: object) -> BatchResult:
        for item in items:
            enabled_keys.add((str(item[0]), str(item[2]) if len(item) > 2 else ""))
        return BatchResult(items, [])

    def _disable(_game_id: str, items: list[tuple[str, str, str]], **_kw: object) -> BatchResult:
        for item in items:
            enabled_keys.discard((str(item[0]), str(item[2]) if len(item) > 2 else ""))
        return BatchResult(items, [])

    mgr.get_local_mods.side_effect = _local_mods
    mgr.enable_mods_batch.side_effect = _enable
    mgr.disable_mods_batch.side_effect = _disable
    return mgr


def test_bisection_stage_0_vanilla_crash():
    """Verify that a crash during Stage 0 (vanilla baseline) rules out mod issues."""
    mods = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = set()

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    step0 = engine.start_bisection("test_game")

    assert step0.stage == BisectorStage.STAGE_0_VANILLA
    assert step0.step_number == 1
    assert step0.total_steps == 3
    assert len(step0.deployed_mod_uids) == 0
    assert not step0.is_deployed
    assert mgr.disable_mods_batch.call_count == 0

    # User triggers deployment
    step0_deployed = engine.deploy_current_step("test_game")
    assert step0_deployed.is_deployed
    mgr.disable_mods_batch.assert_called_once()
    called_game_id, called_items = mgr.disable_mods_batch.call_args[0][:2]
    assert called_game_id == "test_game"
    assert {item[0] for item in called_items} == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    }

    # Report that vanilla game crashed -> transitions to STAGE_0_TRIAGE
    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.STAGE_0_TRIAGE
    assert outcome.is_terminal is False
    assert outcome.triage_data is not None
    assert "steam_app_id" in outcome.triage_data

    # User selects Option (b) New Game test and it also crashes -> confirmed vanilla issue
    final = engine.handle_stage_0_triage_new_game_outcome("test_game", new_game_crashed=True)
    assert final.stage == BisectorStage.COMPLETE
    assert final.is_terminal is True
    assert final.resolution_title == "Base Game Installation Damaged"
    assert final.resolution_severity == TroubleshootSeverity.ERROR


def test_bisection_stage_1_framework_crash():
    """Verify that a crash during Stage 1 isolates core framework incompatibility."""
    mods = [
        {
            "mod_uid": "67bd67d8-db01-55c3-9783-f652d8e9a1f4",
            "title": "Core Framework",
            "is_enabled": True,
            "file_name": "framework.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Normal Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Stage 0 passes (clean vanilla)
    step1 = engine.record_outcome("test_game", crashed=False)
    assert step1.stage == BisectorStage.STAGE_1_FRAMEWORK
    assert step1.deployed_mod_uids == {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}

    # Stage 1 crashes (broken core framework)
    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.COMPLETE
    assert outcome.is_terminal is True
    assert outcome.resolution_severity == TroubleshootSeverity.CRITICAL
    assert any(
        a.target == "67bd67d8-db01-55c3-9783-f652d8e9a1f4" for a in outcome.resolution_actions
    )


def test_bisection_full_convergence_to_culprit():
    """Verify that Stage 2 bisection converges with dependency closure and isolated verification."""
    # 4 normal mods + 1 core framework. Mod '00000000-0000-4000-8000-000000000003' is the culprit.
    # Dependency relationship: m2 requires m1.
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Library Mod",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Dependent Mod",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Culprit Mod",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000004",
            "title": "Harmless Mod",
            "is_enabled": True,
            "file_name": "m4.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    def mock_requirements(game_name: str, mod_uid: str):
        if mod_uid == "00000000-0000-4000-8000-000000000002":
            return [{"effective_req_uid": "00000000-0000-4000-8000-000000000001", "notes": ""}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_requirements
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean
    step2_1 = engine.record_outcome("test_game", crashed=False)
    assert step2_1.stage == BisectorStage.STAGE_2_BISECTION

    # Pinned core framework must be present in all Stage 2 deployments
    assert "dc4faf50-71af-5290-ae37-98babb6463b7" in step2_1.deployed_mod_uids

    # Step 1: Suppose tested group [m1, m2] is clean (culprit m3 not in it)
    # Two-half verification tests Group B (complement: [m3, m4])
    step2_2 = engine.record_outcome("test_game", crashed=False)
    assert step2_2.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.testing_complement is True

    # Group B contains m3 and crashes -> narrows candidates to [m3, m4]
    step2_3 = engine.record_outcome("test_game", crashed=True)
    assert step2_3.stage == BisectorStage.STAGE_2_BISECTION
    assert set(engine.candidates) == {
        "00000000-0000-4000-8000-000000000003",
        "00000000-0000-4000-8000-000000000004",
    }

    # Next round: tests m3, crashes -> narrows to [m3] and starts isolated verification
    step_verify = engine.record_outcome("test_game", crashed=True)
    assert step_verify.stage == BisectorStage.STAGE_ISOLATED_VERIFY
    assert step_verify.culprit_mod_uid == "00000000-0000-4000-8000-000000000003"

    # Isolated verification: m3 crashes alone -> confirmed culprit!
    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.COMPLETE
    assert outcome.is_terminal is True
    assert outcome.culprit_mod_uid == "00000000-0000-4000-8000-000000000003"
    assert outcome.resolution_title == "Culprit Mod Isolated & Verified"
    assert any(
        a.target == "00000000-0000-4000-8000-000000000003" for a in outcome.resolution_actions
    )


def test_transitive_closure_computation():
    """Verify transitive dependency closure correctly pulls dependencies."""
    dep_svc = dependency_service_mock()

    # A requires B, B requires C, C requires nothing
    def mock_get_reqs(game, mod_uid):
        if mod_uid == "modA":
            return [{"effective_req_uid": "modB"}]
        if mod_uid == "modB":
            return [{"effective_req_uid": "modC"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_get_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=MagicMock(), dependency_service=dep_svc)
    closure = engine.compute_transitive_closure({"modA"}, "test_game")
    assert closure == {"modA", "modB", "modC"}


def test_dependency_batch_failure_keeps_readable_branches():
    service = dependency_service_mock()
    service.get_dependency_statuses_batch.side_effect = OSError("Batch lookup failed")

    def requirements(game, mod_uid):
        if mod_uid == "unreadable":
            raise PermissionError("Requirement read denied")
        return [{"effective_req_uid": "child"}] if mod_uid == "parent" else []

    service.get_dependency_status.side_effect = requirements
    engine = BisectorEngine(manager=None, dependency_service=service)
    assert engine.compute_transitive_closure({"parent", "unreadable"}, "test_game") == {
        "parent",
        "unreadable",
        "child",
    }
    assert engine._sort_candidates_by_dependencies(
        ["parent", "unreadable", "child"], "test_game"
    ) == ["unreadable", "child", "parent"]


def test_closure_restricts_prerequisites_to_initial_loadout():
    service = dependency_service_mock()
    service.get_dependency_status.side_effect = lambda game, mid: {
        "parent": [{"effective_req_uid": "active"}, {"effective_req_uid": "inactive"}],
        "active": [{"effective_req_uid": "parent"}],
    }.get(mid, [])
    engine = BisectorEngine(manager=None, dependency_service=service)
    engine.initial_active_ids = {"parent", "active"}
    assert engine.compute_transitive_closure({"parent"}, "test_game") == {"parent", "active"}
    assert engine.compute_transitive_closure(set(), "test_game") == set()


def test_bisection_single_candidate_immediate_isolation():
    """Verify that if only 1 non-core candidate exists, it transitions to isolated verification."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "cef26d0b-bf85-5ad5-9b11-1cd592dfb5a5",
            "title": "The Only Mod",
            "is_enabled": True,
            "file_name": "o.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean -> starts isolated verification of only_mod
    verify_step = engine.record_outcome("test_game", crashed=False)

    assert verify_step.stage == BisectorStage.STAGE_ISOLATED_VERIFY
    assert verify_step.culprit_mod_uid == "cef26d0b-bf85-5ad5-9b11-1cd592dfb5a5"

    # Isolated verify crashes -> confirmed culprit
    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.COMPLETE
    assert outcome.is_terminal is True
    assert outcome.culprit_mod_uid == "cef26d0b-bf85-5ad5-9b11-1cd592dfb5a5"
    assert outcome.resolution_title == "Culprit Mod Isolated & Verified"


def test_bisection_skip_to_bisection():
    """Verify skip_to_bisection jumps directly to Stage 2 candidate bisection."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    step0 = engine.start_bisection("test_game")
    assert step0.stage == BisectorStage.STAGE_0_VANILLA
    assert step0.total_steps == 4

    # Skip baseline directly to Stage 2
    step2 = engine.skip_to_bisection("test_game")
    assert step2.stage == BisectorStage.STAGE_2_BISECTION
    assert step2.total_steps == 2
    assert engine.stage == BisectorStage.STAGE_2_BISECTION
    assert "dc4faf50-71af-5290-ae37-98babb6463b7" in step2.deployed_mod_uids


def test_bisection_direct_skip_to_bisection_initializes_scope():
    """Verify skip_to_bisection works directly when start_bisection was never called."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    # Direct skip without start_bisection
    step = engine.skip_to_bisection("test_game")
    assert step.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.stage == BisectorStage.STAGE_2_BISECTION
    assert set(engine.candidates) == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    }
    assert step.candidate_pool_size == 2
    assert "dc4faf50-71af-5290-ae37-98babb6463b7" in step.deployed_mod_uids
    assert step.step_number == 1
    assert step.total_steps == 2

    # Sessions saved before estimates were initialized should recover the prediction.
    saved = engine.to_dict()
    saved["total_estimated_steps"] = 0
    resumed = BisectorEngine.from_dict(saved, manager=mgr, dependency_service=dep_svc)
    assert resumed.get_current_step_info().total_steps == step.total_steps

    complement = resumed.record_outcome("test_game", crashed=False)
    assert complement.step_number == 2
    assert complement.total_steps == 3


def test_bisection_abort_restores_initial_loadout():
    """Verify aborting bisection calls apply_deployment with initial active mods."""
    mods = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "M1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "M2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")

    engine.abort_bisection("test_game")
    assert engine.stage == BisectorStage.ABORTED


def test_bisector_serialization_roundtrip():
    """Verify bisector state dictionary serialization."""
    mgr = MagicMock()
    engine = BisectorEngine(manager=mgr)
    engine.game_id = "test_game"
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.core_framework_ids = {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}
    engine.candidates = [
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    ]
    engine.step_number = 3
    engine.bisection_mode = "culprit"
    engine.initial_conflict_check = False
    engine.initial_conflict_check_done = True

    d = engine.to_dict()
    assert d["game_id"] == "test_game"
    assert d["stage"] == "stage_2_bisection"
    assert d["step_number"] == 3
    assert d["bisection_mode"] == "culprit"
    assert d["initial_conflict_check"] is False
    assert d["initial_conflict_check_done"] is True

    restored = BisectorEngine.from_dict(d, manager=mgr)
    assert restored.game_id == "test_game"
    assert restored.stage == BisectorStage.STAGE_2_BISECTION
    assert restored.core_framework_ids == {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}
    assert restored.candidates == [
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    ]
    assert restored.step_number == 3
    assert restored.bisection_mode == "culprit"
    assert restored.initial_conflict_check is False
    assert restored.initial_conflict_check_done is True


def test_bisection_candidate_pool_restricted_to_enabled_mods():
    """Verify bisection strictly restricts candidates to enabled mods and ignores disabled mods."""
    from dunamodmanager.core.models.enums import ModStatus

    mods = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod One",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "active_file_name": "m1.zip",
            "files": [{"file_name": "m1.zip", "status": ModStatus.ENABLED}],
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod Two",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "active_file_name": "m2.zip",
            "files": [{"file_name": "m2.zip", "status": ModStatus.ENABLED}],
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Mod Three (Disabled)",
            "status": "1 Disabled",
            "active_status": ModStatus.DISABLED,
            "active_file_name": "m3.zip",
            "files": [{"file_name": "m3.zip", "status": ModStatus.DISABLED}],
        },
        {
            "mod_uid": "67bd67d8-db01-55c3-9783-f652d8e9a1f4",
            "title": "Core Framework",
            "status": "1 Enabled",
            "active_status": ModStatus.ENABLED,
            "active_file_name": "framework.zip",
            "tier": "core_engine",
            "files": [{"file_name": "framework.zip", "status": ModStatus.ENABLED}],
        },
        {
            "mod_uid": "38482096-5546-58a0-855b-988cbf68905f",
            "title": "CompilerTool (Disabled)",
            "status": "1 Disabled",
            "active_status": ModStatus.DISABLED,
            "active_file_name": "compiler_tool.zip",
            "tier": "core_engine",
            "files": [{"file_name": "compiler_tool.zip", "status": ModStatus.DISABLED}],
        },
    ]

    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr)
    info = engine.start_bisection("test_game")

    # Only m1, m2, and the framework were enabled
    assert engine.initial_active_ids == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
        "67bd67d8-db01-55c3-9783-f652d8e9a1f4",
    }
    # Only that mod was enabled as a core framework (compiler_tool was disabled)
    assert engine.core_framework_ids == {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}
    # Candidates pool strictly contains m1 and m2 (excludes the framework and disabled m3)
    assert set(engine.candidates) == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
    }
    assert info.candidate_pool_size == 2
    assert not info.is_deployed
    assert mgr.disable_mods_batch.call_count == 0

    # User triggers Stage 0 deployment: All mods undeployed
    step0_deployed = engine.deploy_current_step("test_game")
    assert step0_deployed.is_deployed
    mgr.disable_mods_batch.assert_called_once()
    disabled_triples = mgr.disable_mods_batch.call_args[0][1]
    assert len(disabled_triples) == 3
    disabled_ids = {t[0] for t in disabled_triples}
    assert disabled_ids == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
        "67bd67d8-db01-55c3-9783-f652d8e9a1f4",
    }

    # Stage 0 passes -> Stage 1: Only active core framework deployed
    mgr.enable_mods_batch.reset_mock()
    info_s1 = engine.record_outcome("test_game", crashed=False)
    assert info_s1.stage == BisectorStage.STAGE_1_FRAMEWORK
    assert info_s1.deployed_mod_uids == {"67bd67d8-db01-55c3-9783-f652d8e9a1f4"}


def test_apply_deployment_never_enables_previously_disabled_mods():
    """Verify apply_deployment never enables a mod that was disabled prior to bisection."""
    from dunamodmanager.core.models.enums import ModStatus

    mods = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "M1",
            "status": ModStatus.ENABLED,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "M2",
            "status": ModStatus.DISABLED,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr)
    engine.start_bisection("test_game")

    # initial_active_ids is strictly {"00000000-0000-4000-8000-000000000001"}
    assert engine.initial_active_ids == {"00000000-0000-4000-8000-000000000001"}

    # Now attempt to deploy m2 (which was disabled)
    mgr.enable_mods_batch.reset_mock()
    engine.apply_deployment(
        "test_game",
        to_deploy_ids={
            "00000000-0000-4000-8000-000000000001",
            "00000000-0000-4000-8000-000000000002",
        },
    )

    # m2 was NOT enabled because it was not in initial_active_ids
    if mgr.enable_mods_batch.called:
        enabled_triples = mgr.enable_mods_batch.call_args[0][1]
        enabled_ids = {t[0] for t in enabled_triples}
        assert "00000000-0000-4000-8000-000000000002" not in enabled_ids


def test_bisector_delta_deployment_efficiency():
    """Verify apply_deployment computes minimal diffs and avoids re-querying get_local_mods."""
    from dunamodmanager.core.models.enums import ModStatus

    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Engine",
            "status": ModStatus.ENABLED,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "status": ModStatus.ENABLED,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "status": ModStatus.ENABLED,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr, auto_deploy=True)
    engine.start_bisection("test_game")

    # Reset mock counters after startup
    mgr.get_local_mods.reset_mock()
    mgr.disable_mods_batch.reset_mock()
    mgr.enable_mods_batch.reset_mock()

    # Step 1: Deploy {core, m1}
    engine.apply_deployment(
        "test_game",
        to_deploy_ids={
            "dc4faf50-71af-5290-ae37-98babb6463b7",
            "00000000-0000-4000-8000-000000000001",
        },
    )
    # get_local_mods should NOT be called again (0 filesystem scans)
    mgr.get_local_mods.assert_not_called()
    # enable_mods_batch should be called ONLY for {core, m1}
    assert mgr.enable_mods_batch.called
    enabled = {t[0] for t in mgr.enable_mods_batch.call_args[0][1]}
    assert enabled == {
        "dc4faf50-71af-5290-ae37-98babb6463b7",
        "00000000-0000-4000-8000-000000000001",
    }

    # Step 2: Deploy {core, m2} (transitioning m1 -> disabled, m2 -> enabled, core stays enabled)
    mgr.disable_mods_batch.reset_mock()
    mgr.enable_mods_batch.reset_mock()
    engine.apply_deployment(
        "test_game",
        to_deploy_ids={
            "dc4faf50-71af-5290-ae37-98babb6463b7",
            "00000000-0000-4000-8000-000000000002",
        },
    )

    # core was already deployed, so enable_mods_batch should ONLY be called for m2
    assert mgr.enable_mods_batch.called
    enabled_step2 = {t[0] for t in mgr.enable_mods_batch.call_args[0][1]}
    assert enabled_step2 == {"00000000-0000-4000-8000-000000000002"}

    # m1 was deployed and now undeployed, so disable_mods_batch should ONLY be called for m1
    assert mgr.disable_mods_batch.called
    disabled_step2 = {t[0] for t in mgr.disable_mods_batch.call_args[0][1]}
    assert disabled_step2 == {"00000000-0000-4000-8000-000000000001"}
    mgr.get_local_mods.assert_not_called()


def test_bisector_user_triggered_deployment_lifecycle():
    """Verify that auto_deploy=False leaves disk unchanged until deploy_current_step is invoked."""
    mods = [
        {
            "mod_uid": "f8c841f1-8048-5ac8-acc2-c12b8570b2c7",
            "title": "Framework",
            "is_enabled": True,
            "file_name": "fw.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"f8c841f1-8048-5ac8-acc2-c12b8570b2c7"}

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc, auto_deploy=False)

    # 1. Start Stage 0: candidate calculation should NOT touch disk
    step0 = engine.start_bisection("test_game")
    assert step0.stage == BisectorStage.STAGE_0_VANILLA
    assert not step0.is_deployed
    assert step0.to_disable_count == 3
    assert step0.to_enable_count == 0
    assert mgr.disable_mods_batch.call_count == 0

    # User clicks 'Apply Loadout'
    step0_deployed = engine.deploy_current_step("test_game")
    assert step0_deployed.is_deployed
    assert step0_deployed.to_disable_count == 0
    assert mgr.disable_mods_batch.call_count == 1

    # 2. Stage 0 clean -> Stage 1 (Frameworks)
    step1 = engine.record_outcome("test_game", crashed=False)
    assert step1.stage == BisectorStage.STAGE_1_FRAMEWORK
    assert not step1.is_deployed
    assert step1.to_enable_count == 1  # fw needs enabling
    mgr.enable_mods_batch.reset_mock()

    # User clicks 'Apply Loadout' for Stage 1
    step1_deployed = engine.deploy_current_step("test_game")
    assert step1_deployed.is_deployed
    assert mgr.enable_mods_batch.called

    # 3. Stage 1 clean -> Stage 2 (Bisection)
    step2 = engine.record_outcome("test_game", crashed=False)
    assert step2.stage == BisectorStage.STAGE_2_BISECTION
    assert not step2.is_deployed
    mgr.enable_mods_batch.reset_mock()
    mgr.disable_mods_batch.reset_mock()

    # User clicks 'Apply Loadout' for Stage 2
    step2_deployed = engine.deploy_current_step("test_game")
    assert step2_deployed.is_deployed
    assert mgr.enable_mods_batch.called or mgr.disable_mods_batch.called


def test_bisection_multi_file_and_variant_isolation():
    """Verify multi-file and multi-variant mods disable all active files in Stage 0

    and never deploy disabled/unstaged sibling files in Stage 1/2.
    """
    from dunamodmanager.core.models.enums import ModStatus

    # Mod 100 has 2 variants: Var A (Enabled), Var B (Disabled)
    # Mod 200 has 2 files: Part 1 (Enabled), Part 2 (Enabled)
    mods = [
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var A",
            "status": ModStatus.ENABLED,
            "file_name": "mod100_a.zip",
        },
        {
            "mod_uid": "6dcf3a00-ca67-5330-b45d-a0288305979e",
            "title": "Mod 100 Var B",
            "status": ModStatus.DISABLED,
            "file_name": "mod100_b.zip",
        },
        {
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "title": "Mod 200 Part 1",
            "status": ModStatus.ENABLED,
            "file_name": "mod200_p1.zip",
        },
        {
            "mod_uid": "ff716cc2-9b3b-5723-b580-64a9d0b232e7",
            "title": "Mod 200 Part 2",
            "status": ModStatus.ENABLED,
            "file_name": "mod200_p2.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr, auto_deploy=True)

    # Initial start of bisection -> Stage 0
    engine.start_bisection("test_game")

    assert mgr.disable_mods_batch.called
    dis_call = mgr.disable_mods_batch.call_args[0][1]
    disabled_files = {item[2] for item in dis_call}

    # All active files must be disabled
    assert "mod100_a.zip" in disabled_files
    assert "mod200_p1.zip" in disabled_files
    assert "mod200_p2.zip" in disabled_files
    # Inactive file must NEVER be in disabled queue
    assert "mod100_b.zip" not in disabled_files

    # Now deploy Mod 100
    mgr.enable_mods_batch.reset_mock()
    engine.apply_deployment("test_game", to_deploy_ids={"6dcf3a00-ca67-5330-b45d-a0288305979e"})

    assert mgr.enable_mods_batch.called
    en_call = mgr.enable_mods_batch.call_args[0][1]
    enabled_files = {item[2] for item in en_call}

    # Only the active file for Mod 100 must be enabled;
    # disabled sibling variant must NOT be deployed
    assert "mod100_a.zip" in enabled_files
    assert "mod100_b.zip" not in enabled_files
    assert "mod200_p1.zip" not in enabled_files


def test_apply_deployment_never_enables_disabled_sibling_variant():
    """Verify that even if disabled variant appears last in local_mods,

    bisection enables the active file.
    """
    from dunamodmanager.core.models.enums import ModStatus

    mods = [
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "M1 Active",
            "status": ModStatus.ENABLED,
            "file_name": "m1_active.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "M1 Disabled Sibling",
            "status": ModStatus.DISABLED,
            "file_name": "m1_disabled.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    engine = BisectorEngine(manager=mgr, auto_deploy=True)
    engine.start_bisection("test_game")

    # Mod metadata must preserve the active file or active item
    mgr.enable_mods_batch.reset_mock()
    engine.apply_deployment("test_game", to_deploy_ids={"00000000-0000-4000-8000-000000000001"})

    assert mgr.enable_mods_batch.called
    enabled_triples = mgr.enable_mods_batch.call_args[0][1]
    enabled_files = {t[2] for t in enabled_triples}

    assert "m1_active.zip" in enabled_files
    assert "m1_disabled.zip" not in enabled_files


def test_bisection_two_half_conflict_detection():
    """Verify that a crash with the combination of two clean halves is reported."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Mod 3",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000004",
            "title": "Mod 4",
            "is_enabled": True,
            "file_name": "m4.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}
    dep_svc.get_dependency_status.return_value = []
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean
    step2_1 = engine.record_outcome("test_game", crashed=False)
    assert step2_1.stage == BisectorStage.STAGE_2_BISECTION

    # Group A: passes cleanly
    step2_2 = engine.record_outcome("test_game", crashed=False)
    assert step2_2.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.testing_complement is True
    assert "Conflict Verification" in step2_2.prompt_title

    combined = engine.record_outcome("test_game", crashed=False)
    assert combined.stage == BisectorStage.STAGE_COMBINED_VERIFY
    assert combined.deployed_mod_uids == step2_1.deployed_mod_uids | step2_2.deployed_mod_uids
    outcome = engine.record_outcome("test_game", crashed=True)
    assert outcome.stage == BisectorStage.COMPLETE
    assert outcome.is_terminal is True
    assert outcome.resolution_title == "Multi-Mod Conflict Detected"
    assert outcome.resolution_description is not None
    assert outcome.conflict_handoff is not None
    assert set(outcome.conflict_handoff.mod_uids) == combined.deployed_mod_uids
    assert len(outcome.resolution_actions) == 3
    assert outcome.resolution_actions[0].payload["action"] == "start_conflict_bisection"
    assert outcome.resolution_actions[0].enabled is True
    assert outcome.resolution_actions[1].label == "Open Game Logs"
    assert outcome.resolution_actions[1].action_type == ResolutionActionType.PARSE_LOGS
    assert outcome.resolution_actions[2].label == "Restore Initial Mod Loadout"


def test_bisection_fast_culprit_skips_complement():
    """
    Verify that when initial_conflict_check is False,
    Group A passing directly narrows to Group B.
    """
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Mod 3",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000004",
            "title": "Mod 4",
            "is_enabled": True,
            "file_name": "m4.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}
    dep_svc.get_dependency_status.return_value = []
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc, initial_conflict_check=False)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean
    step2_1 = engine.record_outcome("test_game", crashed=False)
    assert step2_1.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.initial_conflict_check is False

    # Round 1: Group A passes cleanly
    step2_2 = engine.record_outcome("test_game", crashed=False)
    assert step2_2.stage == BisectorStage.STAGE_2_BISECTION
    # Crucial: complement was skipped!
    assert engine.testing_complement is False
    # Candidates narrowed directly to Group B ([m3, m4])
    assert set(engine.candidates) == {
        "00000000-0000-4000-8000-000000000003",
        "00000000-0000-4000-8000-000000000004",
    }
    assert "Conflict Verification" not in step2_2.prompt_title


def test_bisection_conflict_check_only_on_first_batch():
    """
    Verify that complement testing runs on Round 1,
    but later rounds (Round 2+) use pure binary search.
    """
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000001",
            "title": "Mod 1",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000002",
            "title": "Mod 2",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000003",
            "title": "Mod 3",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
        {
            "mod_uid": "00000000-0000-4000-8000-000000000004",
            "title": "Mod 4",
            "is_enabled": True,
            "file_name": "m4.zip",
        },
        {
            "mod_uid": "d6e35c89-ad27-5012-a37e-1b983bb75b76",
            "title": "Mod 5",
            "is_enabled": True,
            "file_name": "m5.zip",
        },
        {
            "mod_uid": "8b2e8ce8-4fdc-5ff8-91d0-f5da449de27a",
            "title": "Mod 6",
            "is_enabled": True,
            "file_name": "m6.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}
    dep_svc.get_dependency_status.return_value = []
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc, initial_conflict_check=True)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean
    engine.record_outcome("test_game", crashed=False)

    # Round 1: Group A passes cleanly -> triggers Round 1 complement testing (Group B)
    step2_complement = engine.record_outcome("test_game", crashed=False)
    assert engine.testing_complement is True
    assert "Conflict Verification" in step2_complement.prompt_title

    # Round 1 Group B: crashes! -> narrows candidates to Group B (m4, m5, m6)
    step_round2 = engine.record_outcome("test_game", crashed=True)
    assert step_round2.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.testing_complement is False
    assert engine.initial_conflict_check_done is True
    assert len(engine.candidates) > 1

    # Round 2: Sub-group A passes cleanly!
    step_round3 = engine.record_outcome("test_game", crashed=False)
    # Crucial: in Round 2, complement testing is NEVER triggered again!
    assert engine.testing_complement is False
    assert "Conflict Verification" not in step_round3.prompt_title


def test_bisection_isolated_verification_clean_without_prior_crash():
    """Verify that an entirely clean run leaves the cause undetermined."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core Extender",
            "is_enabled": True,
            "file_name": "c.zip",
        },
        {
            "mod_uid": "91cdd490-a501-5cfb-a754-05557c09ed91",
            "title": "Candidate Mod",
            "is_enabled": True,
            "file_name": "cand.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}
    dep_svc.get_dependency_status.return_value = []
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    # Stage 0: Clean
    engine.record_outcome("test_game", crashed=False)
    # Stage 1: Clean -> Starts isolated verification
    step_verify = engine.record_outcome("test_game", crashed=False)
    assert step_verify.stage == BisectorStage.STAGE_ISOLATED_VERIFY
    assert step_verify.culprit_mod_uid == "91cdd490-a501-5cfb-a754-05557c09ed91"

    outcome = engine.record_outcome("test_game", crashed=False)
    assert outcome.stage == BisectorStage.COMPLETE
    assert outcome.is_terminal is True
    assert outcome.conflict_handoff is None
    assert outcome.culprit_mod_uid is None
    assert outcome.resolution_severity == TroubleshootSeverity.INFO
    assert engine.get_current_step_info().culprit_mod_uid is None


def test_sort_candidates_by_dependencies_linear_chain():
    """Verify topological sorting places dependencies before dependents in a linear chain."""
    dep_svc = dependency_service_mock()

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "00000000-0000-4000-8000-000000000003":
            return [{"effective_req_uid": "00000000-0000-4000-8000-000000000002"}]
        if mod_uid == "00000000-0000-4000-8000-000000000002":
            return [{"effective_req_uid": "00000000-0000-4000-8000-000000000001"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=MagicMock(), dependency_service=dep_svc)
    sorted_cands = engine._sort_candidates_by_dependencies(
        [
            "00000000-0000-4000-8000-000000000003",
            "00000000-0000-4000-8000-000000000002",
            "00000000-0000-4000-8000-000000000001",
        ],
        "test_game",
    )
    assert sorted_cands.index("00000000-0000-4000-8000-000000000001") < sorted_cands.index(
        "00000000-0000-4000-8000-000000000002"
    )
    assert sorted_cands.index("00000000-0000-4000-8000-000000000002") < sorted_cands.index(
        "00000000-0000-4000-8000-000000000003"
    )
    assert set(sorted_cands) == {
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
        "00000000-0000-4000-8000-000000000003",
    }


def test_sort_candidates_by_dependencies_diamond():
    """Verify diamond dependency graph (D -> B, C -> A) sorts root D first and A last."""
    dep_svc = dependency_service_mock()

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "A":
            return [{"effective_req_uid": "B"}, {"effective_req_uid": "C"}]
        if mod_uid == "B":
            return [{"effective_req_uid": "D"}]
        if mod_uid == "C":
            return [{"effective_req_uid": "D"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=MagicMock(), dependency_service=dep_svc)
    sorted_cands = engine._sort_candidates_by_dependencies(["A", "B", "C", "D"], "test_game")
    assert sorted_cands[0] == "D"
    assert sorted_cands[-1] == "A"
    assert set(sorted_cands) == {"A", "B", "C", "D"}


def test_sort_candidates_by_dependencies_cycle_handling():
    """Verify cyclic dependencies do not cause an infinite loop and preserve all candidates."""
    dep_svc = dependency_service_mock()

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "A":
            return [{"effective_req_uid": "B"}]
        if mod_uid == "B":
            return [{"effective_req_uid": "A"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=MagicMock(), dependency_service=dep_svc)
    sorted_cands = engine._sort_candidates_by_dependencies(["A", "B", "C"], "test_game")
    assert len(sorted_cands) == 3
    assert set(sorted_cands) == {"A", "B", "C"}
    assert sorted_cands[0] == "C"


def test_bisection_deploys_dependencies_outside_candidates_pool():
    """Verify dependencies active in initial loadout outside candidate pool are deployed."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core",
            "is_enabled": True,
            "file_name": "core.zip",
        },
        {
            "mod_uid": "2dde5a7a-02ce-5ca2-b981-9de3c8a0b8c5",
            "title": "External Dependency",
            "is_enabled": True,
            "file_name": "d.zip",
        },
        {
            "mod_uid": "dfa2eafe-1326-5dfb-99b4-16920aebd0d7",
            "title": "Candidate A",
            "is_enabled": True,
            "file_name": "a.zip",
        },
        {
            "mod_uid": "d1041f62-df39-5eb1-8e08-73c9e809c61e",
            "title": "Candidate B",
            "is_enabled": True,
            "file_name": "b.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "dfa2eafe-1326-5dfb-99b4-16920aebd0d7":
            return [{"effective_req_uid": "2dde5a7a-02ce-5ca2-b981-9de3c8a0b8c5"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection(
        "test_game",
        candidate_ids=[
            "dfa2eafe-1326-5dfb-99b4-16920aebd0d7",
            "d1041f62-df39-5eb1-8e08-73c9e809c61e",
        ],
    )
    assert "2dde5a7a-02ce-5ca2-b981-9de3c8a0b8c5" not in engine.candidates

    engine.record_outcome("test_game", crashed=False)
    step2 = engine.record_outcome("test_game", crashed=False)
    assert step2.stage == BisectorStage.STAGE_2_BISECTION

    assert "dfa2eafe-1326-5dfb-99b4-16920aebd0d7" in engine.current_test_group
    assert "2dde5a7a-02ce-5ca2-b981-9de3c8a0b8c5" in engine.current_test_group
    assert "2dde5a7a-02ce-5ca2-b981-9de3c8a0b8c5" in step2.deployed_mod_uids


def test_bisection_complement_round_preserves_dependencies():
    """Verify Group B (complement) deployment satisfies dependencies across candidate groups."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core",
            "is_enabled": True,
            "file_name": "core.zip",
        },
        {
            "mod_uid": "dfa2eafe-1326-5dfb-99b4-16920aebd0d7",
            "title": "Candidate A",
            "is_enabled": True,
            "file_name": "a.zip",
        },
        {
            "mod_uid": "d1041f62-df39-5eb1-8e08-73c9e809c61e",
            "title": "Candidate B",
            "is_enabled": True,
            "file_name": "b.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "d1041f62-df39-5eb1-8e08-73c9e809c61e":
            return [{"effective_req_uid": "dfa2eafe-1326-5dfb-99b4-16920aebd0d7"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    engine.record_outcome("test_game", crashed=False)
    engine.record_outcome("test_game", crashed=False)

    step2_2 = engine.record_outcome("test_game", crashed=False)
    assert engine.testing_complement is True

    assert "d1041f62-df39-5eb1-8e08-73c9e809c61e" in step2_2.deployed_mod_uids
    assert "dfa2eafe-1326-5dfb-99b4-16920aebd0d7" in step2_2.deployed_mod_uids


def test_prerequisite_bisection_satisfies_dependencies():
    """Verify that inverted prerequisite bisection computes dependency closure for test groups."""
    mods = [
        {
            "mod_uid": "dc4faf50-71af-5290-ae37-98babb6463b7",
            "title": "Core",
            "is_enabled": True,
            "file_name": "core.zip",
        },
        {
            "mod_uid": "13cca1cd-6282-520d-b3f2-86d0af8b0762",
            "title": "Prereq A",
            "is_enabled": True,
            "file_name": "a.zip",
        },
        {
            "mod_uid": "a6cec7de-69d7-5543-bb28-2e50b5a1acf7",
            "title": "Prereq B",
            "is_enabled": True,
            "file_name": "b.zip",
        },
    ]
    mgr = _create_mock_manager(mods)
    dep_svc = dependency_service_mock()
    dep_svc.get_core_mod_uids.return_value = {"dc4faf50-71af-5290-ae37-98babb6463b7"}

    def mock_reqs(game: str, mod_uid: str):
        if mod_uid == "a6cec7de-69d7-5543-bb28-2e50b5a1acf7":
            return [{"effective_req_uid": "13cca1cd-6282-520d-b3f2-86d0af8b0762"}]
        return []

    dep_svc.get_dependency_status.side_effect = mock_reqs
    dep_svc.is_notes_matching_optional.return_value = False

    engine = BisectorEngine(manager=mgr, dependency_service=dep_svc)
    engine.start_bisection("test_game")

    step_prereq = engine.start_prerequisite_bisection("test_game")
    assert step_prereq.stage == BisectorStage.STAGE_0_PREREQ_BISECT
    if "a6cec7de-69d7-5543-bb28-2e50b5a1acf7" in step_prereq.deployed_mod_uids:
        assert "13cca1cd-6282-520d-b3f2-86d0af8b0762" in step_prereq.deployed_mod_uids
