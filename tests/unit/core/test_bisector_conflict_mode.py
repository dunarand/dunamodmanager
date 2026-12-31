"""Unit tests for BisectorEngine Deep Conflict Resolution Mode.

Verifies:
- Delta Debugging (ddmin) candidate subset/complement partitioning.
- 3-step confirmation sequence (co-presence, mod A control, mod B control).
- Sole-culprit promotion when an individual mod fails in isolation.
- Transitive dependency preservation during combinatorial test rounds.
- Step history tracking and rollback (step_back).
- Serialization round-trip for conflict-specific state fields.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.hooks import TroubleshootingHookLoader
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    TroubleshootSeverity,
)
from dunamodmanager.core.troubleshooting.state import BisectorState
from tests.bisector_helpers import bisector_manager_mock


def test_conflict_bisection_pairwise_isolation():
    """Verify that a mutual conflict between two mods is correctly isolated and confirmed."""
    game_id = "test_game"
    mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod Alpha",
            "is_enabled": True,
            "file_name": "mod_a.zip",
        },
        {
            "mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "title": "Mod Beta",
            "is_enabled": True,
            "file_name": "mod_b.zip",
        },
        {
            "mod_uid": "71b95046-ef28-52af-8368-b0b06a9fc459",
            "title": "Mod Gamma",
            "is_enabled": True,
            "file_name": "mod_c.zip",
        },
        {
            "mod_uid": "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
            "title": "Mod Delta",
            "is_enabled": True,
            "file_name": "mod_d.zip",
        },
    ]
    mgr = bisector_manager_mock(mods)
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=True)

    step_info = engine.start_bisection(game_id)
    assert step_info.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
    assert step_info.bisection_mode == "conflict"

    # Define conflict condition: crash occurs ONLY when BOTH mod_b and mod_d are present
    def is_crash(deployed_ids: set[str]) -> bool:
        return (
            "c2408a40-9ab7-5be3-a727-eee836d96fe0" in deployed_ids
            and "caabb8d5-2e7d-5b6f-802a-2091e2c87f20" in deployed_ids
        )

    # Step through bisection loop
    max_steps = 30
    steps_taken = 0
    while not step_info.is_terminal and steps_taken < max_steps:
        steps_taken += 1
        crashed = is_crash(step_info.deployed_mod_uids)
        step_info = engine.record_outcome(game_id, crashed=crashed)

    assert step_info.is_terminal is True
    assert step_info.stage == BisectorStage.COMPLETE
    assert set(step_info.conflicting_mod_uids) == {
        "c2408a40-9ab7-5be3-a727-eee836d96fe0",
        "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
    }
    assert step_info.resolution_severity == TroubleshootSeverity.WARNING
    assert "Mod Conflict" in (step_info.resolution_title or "")

    # Ensure pre-troubleshooting loadout was restored to disk
    assert mgr.enable_mods_batch.called or mgr.disable_mods_batch.called


def test_conflict_bisection_sole_culprit_promotion():
    """Verify that if an individual mod crashes alone during conflict testing,
    it is promoted to sole culprit.
    """
    game_id = "test_game"
    mods = [
        {
            "mod_uid": "7611bb1f-8a6a-56b7-aea3-9195dcd2ba40",
            "title": "Mod One",
            "is_enabled": True,
            "file_name": "m1.zip",
        },
        {
            "mod_uid": "40689e5a-7d46-5d47-8d0a-054b57c8de99",
            "title": "Mod Two",
            "is_enabled": True,
            "file_name": "m2.zip",
        },
        {
            "mod_uid": "b846c612-b7ac-532e-b80d-1dae808ad628",
            "title": "Mod Three",
            "is_enabled": True,
            "file_name": "m3.zip",
        },
    ]
    mgr = bisector_manager_mock(mods)
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=True)

    step_info = engine.start_bisection(game_id)

    # Mod 2 crashes whenever it is present, regardless of other mods
    def is_crash(deployed_ids: set[str]) -> bool:
        return "40689e5a-7d46-5d47-8d0a-054b57c8de99" in deployed_ids

    max_steps = 12
    steps_taken = 0
    while not step_info.is_terminal and steps_taken < max_steps:
        steps_taken += 1
        crashed = is_crash(step_info.deployed_mod_uids)
        step_info = engine.record_outcome(game_id, crashed=crashed)

    assert step_info.is_terminal is True
    assert step_info.culprit_mod_uid == "40689e5a-7d46-5d47-8d0a-054b57c8de99"
    assert step_info.resolution_severity == TroubleshootSeverity.ERROR
    assert "Culprit" in (step_info.resolution_title or "")


def test_conflict_bisection_preserves_transitive_dependencies():
    """Verify that tested subsets deploy their required transitive dependencies."""
    game_id = "test_game"
    mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod Alpha",
            "is_enabled": True,
            "file_name": "mod_a.zip",
        },
        {
            "mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "title": "Mod Beta",
            "is_enabled": True,
            "file_name": "mod_b.zip",
        },
        {
            "mod_uid": "b0fddffd-6f0c-54cc-b9ab-4f36f17cca5c",
            "title": "Core Dependency",
            "is_enabled": True,
            "file_name": "dep_core.zip",
        },
    ]
    deps = {"2df141d1-4517-5148-8259-ba73a581f972": ["b0fddffd-6f0c-54cc-b9ab-4f36f17cca5c"]}
    mgr = bisector_manager_mock(mods, dependencies=deps)

    engine = BisectorEngine(manager=mgr, mode="conflict")
    step_info = engine.start_bisection(game_id)

    steps = 1
    while (
        "2df141d1-4517-5148-8259-ba73a581f972" not in step_info.deployed_mod_uids
        and not step_info.is_terminal
        and steps < 6
    ):
        step_info = engine.record_outcome(game_id, crashed=False)
        steps += 1

    # Mod Alpha must be exercised in a step and dep_core MUST be deployed with it
    assert "2df141d1-4517-5148-8259-ba73a581f972" in step_info.deployed_mod_uids
    assert "b0fddffd-6f0c-54cc-b9ab-4f36f17cca5c" in step_info.deployed_mod_uids


def test_conflict_bisection_step_rollback():
    """Verify that step_back restores candidates and state during conflict minimization."""
    game_id = "test_game"
    mods = [
        {
            "mod_uid": "2df141d1-4517-5148-8259-ba73a581f972",
            "title": "Mod Alpha",
            "is_enabled": True,
            "file_name": "mod_a.zip",
        },
        {
            "mod_uid": "c2408a40-9ab7-5be3-a727-eee836d96fe0",
            "title": "Mod Beta",
            "is_enabled": True,
            "file_name": "mod_b.zip",
        },
        {
            "mod_uid": "71b95046-ef28-52af-8368-b0b06a9fc459",
            "title": "Mod Gamma",
            "is_enabled": True,
            "file_name": "mod_c.zip",
        },
        {
            "mod_uid": "caabb8d5-2e7d-5b6f-802a-2091e2c87f20",
            "title": "Mod Delta",
            "is_enabled": True,
            "file_name": "mod_d.zip",
        },
    ]
    mgr = bisector_manager_mock(mods)
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=True)

    step_info = engine.start_bisection(game_id)
    initial_step = step_info.step_number
    initial_deployed = set(step_info.deployed_mod_uids)

    # Advance one step with crash
    next_step = engine.record_outcome(game_id, crashed=True)
    assert next_step.step_number > initial_step

    # Roll back
    assert engine.can_step_back() is True
    reverted_step = engine.step_back(game_id)
    assert reverted_step.step_number == initial_step
    assert reverted_step.deployed_mod_uids == initial_deployed


def test_conflict_bisection_custom_resolution_hook():
    """Verify that game plugins can hook custom resolution actions when conflicts are isolated."""
    game_id = "test_game"
    mods = [
        {
            "mod_uid": "153ecf59-97ac-5c42-9fa9-29638db9b038",
            "title": "Mod X",
            "is_enabled": True,
            "file_name": "x.zip",
        },
        {
            "mod_uid": "1cb22adf-1e07-59d7-82b4-bbcf0d2d17f6",
            "title": "Mod Y",
            "is_enabled": True,
            "file_name": "y.zip",
        },
    ]
    mgr = bisector_manager_mock(mods)

    def custom_hook(ctx, mod_a, mod_b, title_a, title_b):
        return [
            ResolutionAction(
                type=ResolutionActionType.OPEN_URL,
                label=f"Open Compatibility Patch for {title_a} and {title_b}",
                url="https://example.com/patch",
            )
        ]

    loader = MagicMock(spec=TroubleshootingHookLoader)
    loader.load_module.return_value = SimpleNamespace(resolve_mod_conflict=custom_hook)
    context = TroubleshootingContext(game_id, manager=mgr)
    engine = TroubleshootingEngine(hook_loader=loader).create_bisector(context, mode="conflict")
    engine.start_bisection(game_id)

    # Step C1 (Co-presence): Crash
    engine.record_outcome(game_id, crashed=True)
    # Step C2 (Mod A Control): Clean
    engine.record_outcome(game_id, crashed=False)
    # Step C3 (Mod B Control): Clean
    step_info = engine.record_outcome(game_id, crashed=False)

    assert step_info.is_terminal is True
    patch = next(a for a in step_info.resolution_actions if a.url == "https://example.com/patch")
    assert patch.label in {
        "Open Compatibility Patch for Mod X and Mod Y",
        "Open Compatibility Patch for Mod Y and Mod X",
    }
    mgr.get_mod_title.assert_called_once_with(game_id, step_info.conflicting_mod_uids[1])


def test_conflict_bisection_state_serialization_roundtrip():
    """Verify that BisectorState preserves conflict-specific fields during serialization."""
    state = BisectorState(
        game_id="test_game",
        stage=BisectorStage.STAGE_CONFLICT_MINIMIZE,
        bisection_mode="conflict",
        conflict_granularity=4,
        conflict_subsets=[["m1", "m2"], ["m3", "m4"]],
        conflict_subset_index=1,
        conflict_testing_complements=True,
        conflict_minimal_set=["m1", "m2", "m3", "m4"],
        conflict_confirm_phase="co_presence",
        conflict_pair=("m1", "m2"),
    )

    data = state.to_dict()
    restored = BisectorState.from_dict(data)

    assert restored.bisection_mode == "conflict"
    assert restored.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
    assert restored.conflict_granularity == 4
    assert restored.conflict_subsets == [["m1", "m2"], ["m3", "m4"]]
    assert restored.conflict_subset_index == 1
    assert restored.conflict_testing_complements is True
    assert restored.conflict_minimal_set == ["m1", "m2", "m3", "m4"]
    assert restored.conflict_confirm_phase == "co_presence"
    assert restored.conflict_pair == ("m1", "m2")
