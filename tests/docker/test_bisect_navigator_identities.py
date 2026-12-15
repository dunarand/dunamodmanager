"""Behavioral tests for BisectNavigator identity handling and verification assertions.

Demonstrates verification for bisection identity handling:
1. Valid UUID dependency closure and candidate pruning cases pass.
2. Deliberately incorrect dependency closures (missing required parent in Stage 2
   or Isolated Verify) are rejected.
3. Deliberately unpruned candidates (non-script candidate in path filter,
   non-dependent in dep filter) are rejected.
4. Unevaluated candidate runs (where candidates are skipped or never tested) are rejected.
5. All identity comparisons against deployed sets enforce UUID format with zero
   raw provider identifiers.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from docker.scenarios.scenario_lib.bisect_navigator import BisectNavigator
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.troubleshooting.state import BisectorStage, BisectorStepInfo


class DeterministicEngineDouble:
    """Deterministic bisector engine double that returns a scripted sequence of steps."""

    def __init__(self, db: DatabaseManager, steps: list[BisectorStepInfo]) -> None:
        self.manager = MagicMock()
        self.manager.db = db
        self.steps = list(steps)
        self.index = 0
        self.recorded_outcomes: list[bool] = []

    def start_bisection(self, game_id: str, **kwargs: Any) -> BisectorStepInfo:
        step = self.steps[self.index]
        self.index += 1
        return step

    def record_outcome(self, game_id: str, crashed: bool = False) -> BisectorStepInfo:
        self.recorded_outcomes.append(crashed)
        step = self.steps[self.index]
        self.index += 1
        return step


@pytest.fixture
def bisect_db(tmp_path: Path) -> DatabaseManager:
    """Fixture providing an isolated sqlite database for identity resolution."""
    return DatabaseManager(tmp_path / "test_bisect_identities.sqlite")


@pytest.fixture
def bisect_uuids(bisect_db: DatabaseManager) -> dict[str, str]:
    """Fixture providing resolved UUID identities for standard scenario candidates."""
    game_id = "test_game"
    parents = {str(raw): scenario_mod_uid(bisect_db, game_id, raw) for raw in range(900301, 900311)}
    parents["900901"] = scenario_mod_uid(bisect_db, game_id, "900901")
    return parents


def test_bisect_navigator_valid_dependency_propagation_uuid_closure(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that valid UUID dependency closure in Stage 2 is verified and accepted."""
    dep_uid = bisect_uuids["900308"]
    req_uid = bisect_uuids["900301"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={dep_uid, req_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    res = nav.run_scenario(
        case="dependency_propagation",
        candidate_ids=[dep_uid],
        dependent_uid=dep_uid,
        dep_req_uid=req_uid,
    )
    assert res.is_terminal is True
    assert res.resolution_title == "No Mod Issues Detected"
    assert engine.recorded_outcomes == [False, False, False]


def test_bisect_navigator_valid_isolated_verify_uuid_closure(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that valid UUID dependency closure in Isolated Verify is accepted."""
    dep_uid = bisect_uuids["900308"]
    req_uid = bisect_uuids["900301"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=3,
        total_steps=3,
        prompt_title="Isolated Verification",
        culprit_mod_uid=dep_uid,
        deployed_mod_uids={dep_uid, req_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=4,
        total_steps=3,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    res = nav.run_scenario(
        case="dependency_propagation",
        candidate_ids=[dep_uid],
        dependent_uid=dep_uid,
        dep_req_uid=req_uid,
    )
    assert res.is_terminal is True
    assert res.resolution_title == "No Mod Issues Detected"


def test_bisect_navigator_rejects_deliberately_broken_closure_in_group_stage(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that a missing dependency in Stage 2 bisection is rejected."""
    dep_uid = bisect_uuids["900308"]
    req_uid = bisect_uuids["900301"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    # Deliberately broken deployment: dep_uid deployed WITHOUT req_uid
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={dep_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError, match="Required dependency B01 .* was not pulled into closure!"
    ):
        nav.run_scenario(
            case="dependency_propagation",
            candidate_ids=[dep_uid],
            dependent_uid=dep_uid,
            dep_req_uid=req_uid,
        )


def test_bisect_navigator_rejects_deliberately_broken_closure_in_isolated_verify(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that a missing dependency in Isolated Verification is rejected."""
    dep_uid = bisect_uuids["900308"]
    req_uid = bisect_uuids["900301"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    # Deliberately broken deployment in isolated verify: dep_uid without req_uid
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=3,
        total_steps=3,
        prompt_title="Isolated Verification",
        culprit_mod_uid=dep_uid,
        deployed_mod_uids={dep_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=4,
        total_steps=3,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError,
        match="Required dependency B01 .* was not pulled into closure in isolated verify!",
    ):
        nav.run_scenario(
            case="dependency_propagation",
            candidate_ids=[dep_uid],
            dependent_uid=dep_uid,
            dep_req_uid=req_uid,
        )


def test_bisect_navigator_valid_filtered_path_uuid(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that filtered_path accepts candidate groups with valid path-pruning."""
    culprit_uid = bisect_uuids["900303"]
    script_peer_uid = bisect_uuids["900309"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    # Deploys only valid script candidates
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={culprit_uid, script_peer_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=4,
        total_steps=4,
        prompt_title="Isolated Verification",
        culprit_mod_uid=culprit_uid,
        deployed_mod_uids={culprit_uid},
    )
    step5 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=5,
        total_steps=4,
        prompt_title="Resolution",
        is_terminal=True,
        culprit_mod_uid=culprit_uid,
        resolution_title="Culprit Isolated",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4, step5])
    nav = BisectNavigator(engine, game_id="test_game")
    res = nav.run_scenario(case="filtered_path", culprit_id=culprit_uid)
    assert res.is_terminal is True
    assert res.culprit_mod_uid == culprit_uid
    # Crashes on step 3 (culprit in group) and step 4 (isolated culprit)
    assert engine.recorded_outcomes == [False, False, True, True]


def test_bisect_navigator_rejects_unpruned_path_candidate_in_group_stage(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that non-script candidate in Stage 2 is rejected."""
    culprit_uid = bisect_uuids["900303"]
    unpruned_weapon_uid = bisect_uuids["900304"]  # Archive/weapon mod

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    # Deliberately invalid deployment: contains unpruned non-script candidate
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={culprit_uid, unpruned_weapon_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError, match="Non-script candidates .* were not pruned by path_patterns filter!"
    ):
        nav.run_scenario(case="filtered_path", culprit_id=culprit_uid)


def test_bisect_navigator_rejects_unpruned_path_candidate_in_isolated_verify(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that non-script candidate in Isolated Verify is rejected."""
    culprit_uid = bisect_uuids["900303"]
    unpruned_texture_uid = bisect_uuids["900310"]  # Archive/texture mod

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=3,
        total_steps=3,
        prompt_title="Isolated Verification",
        culprit_mod_uid=culprit_uid,
        deployed_mod_uids={culprit_uid, unpruned_texture_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=4,
        total_steps=3,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError,
        match="Non-script candidates .* were not pruned by path_patterns filter",
    ):
        nav.run_scenario(case="filtered_path", culprit_id=culprit_uid)


def test_bisect_navigator_valid_filtered_dep_uuid(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that filtered_dep accepts candidate groups with valid dependency-pruning."""
    dep_uid = bisect_uuids["900308"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={dep_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    res = nav.run_scenario(case="filtered_dep")
    assert res.is_terminal is True
    assert res.resolution_title == "No Mod Issues Detected"


def test_bisect_navigator_rejects_unpruned_dep_candidate_in_group_stage(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that non-dependent candidate in Stage 2 is rejected."""
    unpruned_weapon_uid = bisect_uuids["900304"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={unpruned_weapon_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError, match="Non-dependent candidates .* were not pruned by depends_on filter!"
    ):
        nav.run_scenario(case="filtered_dep")


def test_bisect_navigator_rejects_unpruned_dep_candidate_in_isolated_verify(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that non-dependent candidate in Isolated Verify is rejected."""
    unpruned_clothing_uid = bisect_uuids["900305"]
    dep_uid = bisect_uuids["900308"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=3,
        total_steps=3,
        prompt_title="Isolated Verification",
        culprit_mod_uid=dep_uid,
        deployed_mod_uids={dep_uid, unpruned_clothing_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_ISOLATED_VERIFY,
        step_number=4,
        total_steps=3,
        prompt_title="Terminal",
        is_terminal=True,
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError,
        match="Non-dependent candidates .* were not pruned by depends_on filter",
    ):
        nav.run_scenario(case="filtered_dep")


def test_bisect_navigator_rejects_unevaluated_dependency_candidate(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that an engine run skipping the dependent candidate is rejected."""
    unrelated_uid = bisect_uuids["900302"]

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    # Step deploys unrelated mod; dependent_uid (900308) is never evaluated!
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group",
        deployed_mod_uids={unrelated_uid},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError, match="was never deployed or evaluated for transitive closure!"
    ):
        nav.run_scenario(case="dependency_propagation")


def test_bisect_navigator_rejects_unevaluated_filtered_path(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that skipping candidate evaluation under path_patterns is rejected."""
    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    # Immediately returns terminal with zero candidate groups evaluated
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=3,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError,
        match="No candidate bisection groups or isolated verifications were evaluated",
    ):
        nav.run_scenario(case="filtered_path")


def test_bisect_navigator_rejects_unevaluated_filtered_dep(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that skipping candidate evaluation under depends_on is rejected."""
    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=3, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=3,
        prompt_title="Framework",
    )
    # Immediately returns terminal with zero candidate groups evaluated
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=3,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3])
    nav = BisectNavigator(engine, game_id="test_game")
    with pytest.raises(
        AssertionError,
        match="No candidate bisection groups or isolated verifications were evaluated",
    ):
        nav.run_scenario(case="filtered_dep")


def test_bisect_navigator_identities_are_valid_uuids_never_raw_strings(
    bisect_db: DatabaseManager, bisect_uuids: dict[str, str]
) -> None:
    """Demonstrate that all identities compared by BisectNavigator are valid RFC 4122 UUIDs.

    Ensures raw numeric provider strings ("900301", "900308", etc.) are never treated
    as deployed-domain identities.
    """
    for raw_id, resolved_uid in bisect_uuids.items():
        assert raw_id.isdigit(), f"Raw ID {raw_id} was expected to be a numeric string"
        # Verify resolved_uid is a valid RFC 4122 UUID
        parsed_uuid = uuid.UUID(resolved_uid)
        assert str(parsed_uuid) == resolved_uid
        assert resolved_uid != raw_id

    # An engine double returning raw provider numbers in deployed_mod_uids instead of UUIDs
    # must fail closure assertions because the raw provider string is not the deployed UUID.
    raw_dep = "900308"
    raw_req = "900301"

    step1 = BisectorStepInfo(
        stage=BisectorStage.STAGE_0_VANILLA, step_number=1, total_steps=4, prompt_title="Vanilla"
    )
    step2 = BisectorStepInfo(
        stage=BisectorStage.STAGE_1_FRAMEWORK,
        step_number=2,
        total_steps=4,
        prompt_title="Framework",
    )
    step3 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=3,
        total_steps=4,
        prompt_title="Testing group with raw strings",
        deployed_mod_uids={raw_dep, raw_req},
    )
    step4 = BisectorStepInfo(
        stage=BisectorStage.STAGE_2_BISECTION,
        step_number=4,
        total_steps=4,
        prompt_title="Resolution",
        is_terminal=True,
        resolution_title="No Mod Issues Detected",
    )

    engine = DeterministicEngineDouble(bisect_db, [step1, step2, step3, step4])
    nav = BisectNavigator(engine, game_id="test_game")
    # Because deployed_mod_uids has raw strings, the valid UUID dependent_uid was never evaluated
    with pytest.raises(
        AssertionError, match="was never deployed or evaluated for transitive closure!"
    ):
        nav.run_scenario(case="dependency_propagation")
