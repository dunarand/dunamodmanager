"""Unit tests for ConflictHandoffPackage and recursive minimal reproducing group tracking."""

from unittest.mock import MagicMock

from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
from dunamodmanager.core.troubleshooting.conflict import (
    ConflictHandoffPackage,
    build_conflict_handoff_package,
)
from dunamodmanager.core.troubleshooting.models import TroubleshootSeverity


def test_conflict_handoff_package_serialization() -> None:
    """Verify ConflictHandoffPackage to_dict and from_dict roundtrip."""
    pkg = ConflictHandoffPackage(
        game_id="test_game",
        source_bisection_step=7,
        mod_uids=["mod_a", "mod_b", "mod_c"],
        mod_titles={"mod_a": "Mod A", "mod_b": "Mod B", "mod_c": "Mod C"},
        total_original_mods=50,
        narrowed_candidate_count=3,
        metadata={"cause": "combinatorial"},
    )

    data = pkg.to_dict()
    assert data["game_id"] == "test_game"
    assert data["source_bisection_step"] == 7
    assert data["mod_uids"] == ["mod_a", "mod_b", "mod_c"]
    assert data["narrowed_candidate_count"] == 3

    restored = ConflictHandoffPackage.from_dict(data)
    assert restored.game_id == pkg.game_id
    assert restored.source_bisection_step == pkg.source_bisection_step
    assert restored.mod_uids == pkg.mod_uids
    assert restored.mod_titles == pkg.mod_titles
    assert restored.narrowed_candidate_count == 3
    assert restored.metadata.get("cause") == "combinatorial"


def test_build_conflict_handoff_package_helper() -> None:
    """Verify build_conflict_handoff_package creates correct payload with title resolver."""
    resolver = {"m1": "First Mod", "m2": "Second Mod"}
    pkg = build_conflict_handoff_package(
        game_id="testgame",
        source_bisection_step=4,
        failing_mod_uids=["m1", "m2"],
        title_resolver=resolver,
        total_original_mods=20,
    )

    assert pkg.game_id == "testgame"
    assert pkg.source_bisection_step == 4
    assert pkg.mod_uids == ["m1", "m2"]
    assert pkg.mod_titles == {"m1": "First Mod", "m2": "Second Mod"}
    assert pkg.narrowed_candidate_count == 2
    assert pkg.total_original_mods == 20


def test_monotonic_shrinking_minimal_failing_group() -> None:
    """Verify minimal reproducing group shrinks monotonically across multiple crash rounds."""
    mock_mgr = MagicMock()
    mock_dep = MagicMock()
    mock_dep.resolve_dependencies.side_effect = lambda _gid, mids: (mids, set())

    engine = BisectorEngine(manager=mock_mgr, dependency_service=mock_dep, mode="culprit")
    engine.game_id = "test_game"
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.initial_active_ids = {f"m{i}" for i in range(1, 9)}
    engine.candidates = [f"m{i}" for i in range(1, 9)]
    engine.apply_deployment = MagicMock()  # type: ignore

    # Step 1: 8 candidates, current_test_group has 4 mods -> crashes!
    engine.step_number = 1
    engine.current_test_group = {"m1", "m2", "m3", "m4"}
    engine._handle_stage_2_outcome("test_game", crashed=True)

    assert engine.last_reproducing_step == 1
    assert len(engine.last_reproducing_group) == 4
    assert set(engine.last_reproducing_group) == {"m1", "m2", "m3", "m4"}

    # Step 2: Now candidates are 4 mods. Test group has 2 mods -> crashes!
    engine.step_number = 2
    engine.current_test_group = {"m1", "m2"}
    engine._handle_stage_2_outcome("test_game", crashed=True)

    assert engine.last_reproducing_step == 2
    assert len(engine.last_reproducing_group) == 2
    assert set(engine.last_reproducing_group) == {"m1", "m2"}


def test_isolated_verify_pass_attributes_to_failing_group_not_leaf() -> None:
    """Verify that when isolated candidate passes, conflict is attributed to failing group."""
    mock_mgr = MagicMock()
    mock_dep = MagicMock()
    mock_dep.resolve_dependencies.side_effect = lambda _gid, mids: (mids, set())

    engine = BisectorEngine(manager=mock_mgr, dependency_service=mock_dep, mode="culprit")
    engine.game_id = "test_game"
    engine.initial_active_ids = {"m1", "m2", "m3", "m4"}
    engine.apply_deployment = MagicMock()  # type: ignore

    # Simulate that Step 7 had a crash with 4 mods:
    engine.last_reproducing_step = 7
    engine.last_reproducing_group = ["m1", "m2", "m3", "m4"]
    engine.culprit_mod_uid = "m4"
    engine.candidates = ["m4"]
    engine.stage = BisectorStage.STAGE_ISOLATED_VERIFY

    # Isolated candidate "m4" passes (crashed=False):
    step_info = engine._handle_isolated_verify_outcome("test_game", crashed=False)

    assert step_info.is_terminal is True
    assert step_info.resolution_severity == TroubleshootSeverity.WARNING
    # Does NOT blame m4 as the culprit
    assert step_info.culprit_mod_uid is None
    # Mentions the 4 mods and Step 7 in the description
    assert "4 mods at step 7" in (step_info.resolution_description or "")
    assert step_info.conflict_handoff is not None
    assert step_info.conflict_handoff.source_bisection_step == 7
    assert step_info.conflict_handoff.mod_uids == ["m1", "m2", "m3", "m4"]

    analysis_act = next(
        action
        for action in step_info.resolution_actions
        if action.payload.get("action") == "start_conflict_bisection"
    )
    assert analysis_act.enabled is True
    assert analysis_act.payload["conflict_package"] == step_info.conflict_handoff.to_dict()
