"""Bisection verdicts driven by the loadout actually tested."""

from __future__ import annotations

import json

import pytest

from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
from tests.bisector_helpers import bisector_manager_mock

GAME = "test_game"


def make_engine(*mod_ids: str, dependencies: dict[str, list[str]] | None = None, **options):
    mods = [{"mod_uid": uid, "title": uid, "file_name": f"{uid}.zip"} for uid in mod_ids]
    manager = bisector_manager_mock(mods, dependencies)
    return BisectorEngine(manager=manager, dependency_service=manager.dependency_service, **options)


@pytest.mark.parametrize("crashed", [False, True])
def test_single_candidate_requires_an_observed_crash(crashed):
    engine = make_engine("mod")
    engine.start_bisection(GAME)
    step = engine.record_outcome(GAME, crashed=False)
    assert not step.is_terminal
    assert step.deployed_mod_uids == {"mod"}

    result = engine.record_outcome(GAME, crashed=crashed)
    assert result.is_terminal
    assert result.culprit_mod_uid == ("mod" if crashed else None)
    assert engine.get_current_step_info().culprit_mod_uid == result.culprit_mod_uid
    assert result.conflict_handoff is None


@pytest.mark.parametrize("crashing_ids", [{"lib"}, {"candidate", "lib"}])
def test_dependency_control_survives_resume_and_undo(crashing_ids):
    engine = make_engine(
        "candidate",
        "lib",
        "disabled",
        dependencies={"candidate": ["lib"]},
        auto_deploy=True,
    )
    manager = engine.manager
    manager.disable_mods_batch(GAME, [("disabled", "disabled", "disabled.zip")])

    def enabled() -> set[str]:
        return {row["mod_uid"] for row in manager.get_local_mods(GAME) if row["is_enabled"]}

    step = engine.start_bisection(GAME, candidate_ids=["candidate"])
    assert step.deployed_mod_uids == enabled() == set()
    step = engine.record_outcome(GAME, crashed=crashing_ids <= enabled())
    assert step.deployed_mod_uids == enabled() == {"candidate", "lib"}
    step = engine.record_outcome(GAME, crashed=crashing_ids <= enabled())
    assert not step.is_terminal
    assert step.deployed_mod_uids == enabled() == {"lib"}

    saved = json.loads(json.dumps(engine.to_dict()))
    resumed = BisectorEngine.from_dict(saved, manager, manager.dependency_service)
    assert resumed.get_current_step_info().deployed_mod_uids == enabled() == {"lib"}
    previous = resumed.step_back(GAME)
    assert previous.deployed_mod_uids == enabled() == {"candidate", "lib"}
    control = resumed.record_outcome(GAME, crashed=crashing_ids <= enabled())
    assert control.deployed_mod_uids == {"lib"}
    control = resumed.deploy_current_step(GAME)
    assert control.deployed_mod_uids == enabled() == {"lib"}
    result = resumed.record_outcome(GAME, crashed=crashing_ids <= enabled())
    assert result.is_terminal
    assert result.culprit_mod_uid == ("candidate" if "candidate" in crashing_ids else None)
    assert resumed.get_current_step_info().culprit_mod_uid == result.culprit_mod_uid
    assert enabled() == {"candidate", "lib"}


@pytest.mark.parametrize("reproduces", [False, True])
def test_clean_halves_need_a_crashing_combined_test(reproduces):
    engine = make_engine("a", "b")
    step = engine.start_bisection(GAME)
    for expected in (set(), {"a"}, {"b"}):
        assert step.deployed_mod_uids == expected
        step = engine.record_outcome(GAME, crashed=False)

    assert not step.is_terminal
    assert step.deployed_mod_uids == {"a", "b"}
    result = engine.record_outcome(GAME, crashed=reproduces)
    assert result.is_terminal
    assert result.culprit_mod_uid is None
    if reproduces:
        assert result.conflict_handoff is not None
        assert set(result.conflict_handoff.mod_uids) == {"a", "b"}
    else:
        assert result.conflict_handoff is None


def test_framework_check_deploys_prerequisites_and_respects_exclusions():
    engine = make_engine(
        "framework", "library", "excluded", "other", dependencies={"framework": ["library"]}
    )
    engine.manager.dependency_service.get_core_mod_uids.return_value = {"framework", "excluded"}
    engine.manager.get_all_mod_tags.side_effect = None
    engine.manager.get_all_mod_tags.return_value = {"excluded": [{"tag_id": "dmm_never_include"}]}
    engine.start_bisection(GAME)
    step = engine.record_outcome(GAME, crashed=False)

    assert step.stage == BisectorStage.STAGE_1_FRAMEWORK
    assert step.deployed_mod_uids == {"framework", "library"}
    result = engine.record_outcome(GAME, crashed="library" in step.deployed_mod_uids)
    assert result.is_terminal
    assert result.culprit_mod_uid is None
    assert "framework" not in {action.target for action in result.resolution_actions}


def test_crashing_complement_keeps_candidates_pulled_in_as_dependencies():
    engine = make_engine("a", "b", dependencies={"b": ["a"]})
    engine.start_bisection(GAME)
    first = engine.record_outcome(GAME, crashed=False)
    assert first.deployed_mod_uids == {"a"}
    complement = engine.record_outcome(GAME, crashed=False)
    assert complement.deployed_mod_uids == {"a", "b"}

    # Undoing the first result must restore the choice to test the complement.
    engine.step_back(GAME)
    assert engine.record_outcome(GAME, crashed=False).deployed_mod_uids == {"a", "b"}

    next_step = engine.record_outcome(GAME, crashed=True)
    assert next_step.candidate_pool_size == 2
    assert not next_step.is_terminal
    assert next_step.deployed_mod_uids == {"a"}
    isolated = engine.record_outcome(GAME, crashed=False)
    assert isolated.deployed_mod_uids == {"a", "b"}
    result = engine.record_outcome(GAME, crashed=True)
    assert result.culprit_mod_uid == "b"


def test_cyclic_prerequisites_cannot_supply_a_valid_control():
    engine = make_engine("a", "b", dependencies={"a": ["b"], "b": ["a"]})
    engine.start_bisection(GAME, candidate_ids=["a"])
    isolated = engine.record_outcome(GAME, crashed=False)
    assert isolated.deployed_mod_uids == {"a", "b"}
    result = engine.record_outcome(GAME, crashed=True)
    assert result.is_terminal
    assert result.culprit_mod_uid is None
    assert result.conflict_handoff is not None
    assert set(result.conflict_handoff.mod_uids) == {"a", "b"}


def test_abort_restores_the_original_loadout_from_the_control_step():
    engine = make_engine("a", "b", dependencies={"a": ["b"]}, auto_deploy=True)
    engine.start_bisection(GAME, candidate_ids=["a"])
    engine.record_outcome(GAME, crashed=False)
    control = engine.record_outcome(GAME, crashed=True)
    assert control.stage == BisectorStage.STAGE_ISOLATED_CONTROL
    assert control.is_deployed
    assert not engine.manager.get_local_mods(GAME)[0]["is_enabled"]

    assert engine.abort_bisection(GAME)
    assert engine.get_current_step_info().stage == BisectorStage.ABORTED
    assert all(mod["is_enabled"] for mod in engine.manager.get_local_mods(GAME))


def test_crash_in_an_empty_control_is_preserved_when_baseline_was_skipped():
    engine = make_engine("mod")
    engine.skip_to_bisection(GAME)
    isolated = engine.record_outcome(GAME, crashed=True)
    assert isolated.deployed_mod_uids == {"mod"}
    control = engine.record_outcome(GAME, crashed=True)
    assert control.stage == BisectorStage.STAGE_ISOLATED_CONTROL
    assert control.deployed_mod_uids == set()
    result = engine.record_outcome(GAME, crashed=True)
    assert result.is_terminal
    assert result.culprit_mod_uid is None
    assert "all mods disabled" in result.resolution_description


def test_conflict_mode_checks_supporting_mods_before_promoting_a_single_candidate():
    engine = make_engine("a", "b", dependencies={"a": ["b"]}, mode="conflict")
    step = engine.start_bisection(GAME, candidate_ids=["a"])
    assert step.deployed_mod_uids == {"a", "b"}
    control = engine.record_outcome(GAME, crashed="b" in step.deployed_mod_uids)
    assert control.deployed_mod_uids == {"b"}
    assert not control.is_terminal
    result = engine.record_outcome(GAME, crashed="b" in control.deployed_mod_uids)
    assert result.is_terminal
    assert result.culprit_mod_uid is None


def test_conflict_mode_leaves_a_clean_pair_unconfirmed():
    engine = make_engine("a", "b", mode="conflict")
    step = engine.start_bisection(GAME)
    assert step.deployed_mod_uids == {"a", "b"}
    result = engine.record_outcome(GAME, crashed=False)
    assert result.is_terminal
    assert result.conflicting_mod_uids == []
    assert all(action.target not in {"a", "b"} for action in result.resolution_actions)


def test_conflict_mode_rejects_identical_loadouts_as_pair_proof():
    engine = make_engine("a", "b", dependencies={"b": ["a"]}, mode="conflict")
    combined = engine.start_bisection(GAME)
    assert combined.deployed_mod_uids == {"a", "b"}
    only_a = engine.record_outcome(GAME, crashed=True)
    assert only_a.deployed_mod_uids == {"a"}
    with_b = engine.record_outcome(GAME, crashed=False)
    assert with_b.deployed_mod_uids == combined.deployed_mod_uids
    # The second outcome for the identical loadout contradicts the first.
    result = engine.record_outcome(GAME, crashed=False)
    assert result.is_terminal
    assert result.conflicting_mod_uids == []
    assert engine.get_current_step_info().conflicting_mod_uids == []
