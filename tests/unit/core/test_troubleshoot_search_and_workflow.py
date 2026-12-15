"""Unit tests for troubleshooting search strategies, candidate filtering,
and workflow transitions.
"""

from __future__ import annotations

from types import MethodType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
)
from tests.bisector_helpers import bisector_manager_mock

# ── Undo & Status Reconstruction ──────────────────────────────────────────


class TestUndoDecisionState:
    """Verify undo from isolated verification, complement, and terminal stages."""

    def test_undo_from_isolated_verify_restores_unverified_stage2(self) -> None:
        """Stepping back from isolated verification must not fabricate a complete diagnosis."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "c", "title": "Mod C", "is_enabled": True},
            {"mod_uid": "d", "title": "Mod D", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr)
        engine.skip_to_bisection("test_game")

        # Step 1: Narrow candidates to {'a', 'b'}
        engine.record_outcome("test_game", crashed=True)
        assert set(engine.candidates) == {"a", "b"}
        assert engine.stage == BisectorStage.STAGE_2_BISECTION

        # Step 2: Narrow candidates to {'a'} -> Isolated verify reached
        step2 = engine.record_outcome("test_game", crashed=True)
        assert engine.stage == BisectorStage.STAGE_ISOLATED_VERIFY
        assert engine.culprit_mod_uid == "a"
        assert step2.is_terminal is False

        # Undo Step 2 (Back from isolated verification)
        assert engine.can_step_back() is True
        restored_step = engine.step_back("test_game")

        # Must be back in Stage 2 with 2 candidates, NOT complete or terminal!
        assert restored_step.stage == BisectorStage.STAGE_2_BISECTION
        assert restored_step.is_terminal is False
        assert set(engine.candidates) == {"a", "b"}
        assert engine.culprit_mod_uid is None

        # Change previous answer to clean (crashed=False): search advances along alternate path
        alt_step = engine.record_outcome("test_game", crashed=False)
        assert alt_step.stage in (
            BisectorStage.STAGE_2_BISECTION,
            BisectorStage.STAGE_ISOLATED_VERIFY,
        )
        assert engine.stage != BisectorStage.COMPLETE

    def test_get_current_step_info_does_not_mutate_stage(self) -> None:
        """Status reconstruction must be pure query and never trigger stage transitions."""
        mgr = bisector_manager_mock([{"mod_uid": "a", "title": "Mod A", "is_enabled": True}])
        engine = BisectorEngine(mgr)
        engine.stage = BisectorStage.STAGE_2_BISECTION
        engine.candidates = ["a", "b"]
        engine.culprit_mod_uid = "a"

        info = engine.get_current_step_info()
        assert info.stage == BisectorStage.STAGE_2_BISECTION
        assert info.is_terminal is False
        assert engine.stage == BisectorStage.STAGE_2_BISECTION


# ── Dependency Cycles & Bounded Group Diagnosis ──────────────────────────


class TestDependencyCycleBounding:
    """Verify handling of mutual dependencies and cycle progress bounding."""

    def test_cycle_terminates_with_bounded_group_diagnosis(self) -> None:
        """Inseparable dependency cycle (a<->b) must terminate without looping."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
        ]
        deps = {"a": ["b"], "b": ["a"]}
        mgr = bisector_manager_mock(mods, dependencies=deps)
        engine = BisectorEngine(mgr, dependency_service=mgr.dependency_service)
        step = engine.skip_to_bisection("test_game")
        assert set(step.deployed_mod_uids) == {"a", "b"}

        # User reports crash with the mutual pair
        outcome_step = engine.record_outcome("test_game", crashed=True)

        # Must terminate with group diagnosis, never loop or claim single verified culprit
        assert outcome_step.is_terminal is True
        assert outcome_step.stage == BisectorStage.COMPLETE
        assert outcome_step.culprit_mod_uid is None
        assert "Inseparable Dependency Group" in (outcome_step.resolution_title or "")
        assert outcome_step.conflict_handoff is not None
        assert set(outcome_step.conflict_handoff.mod_uids) == {"a", "b"}

        # Subsequent outcomes must remain terminal without advancing step number indefinitely
        repeated_step = engine.record_outcome("test_game", crashed=True)
        assert repeated_step.is_terminal is True

    def test_cycle_within_larger_pool_narrows_before_group_termination(self) -> None:
        """Independent mod c is separable from cycle {a,b}; cycle group diagnosed when reached."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "c", "title": "Mod C", "is_enabled": True},
        ]
        deps = {"a": ["b"], "b": ["a"], "c": []}
        mgr = bisector_manager_mock(mods, dependencies=deps)
        engine = BisectorEngine(mgr, dependency_service=mgr.dependency_service)
        step = engine.skip_to_bisection("test_game")

        # Cycle {a,b} causes the crash; mod c is clean
        def is_crash(deployed: set[str]) -> bool:
            return "a" in deployed and "b" in deployed

        while not step.is_terminal:
            crashed = is_crash(step.deployed_mod_uids)
            step = engine.record_outcome("test_game", crashed=crashed)

        assert step.is_terminal is True
        assert step.culprit_mod_uid is None
        assert step.conflict_handoff is not None
        assert set(step.conflict_handoff.mod_uids) == {"a", "b"}


# ── Conflict Mode Candidate Filtering ────────────────────────────────────


class TestConflictCandidateFiltering:
    """Verify conflict mode consumes canonical filtered candidate pool."""

    def test_conflict_mode_honors_path_patterns_and_never_include(self) -> None:
        """Excluded tags and non-matching path rules must not leak into conflict candidates."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True, "file_name": "a.zip"},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True, "file_name": "b.zip"},
            {"mod_uid": "c", "title": "Mod C", "is_enabled": True, "file_name": "c.zip"},
        ]
        tags = {"c": ["dmm_never_include"]}
        mgr = bisector_manager_mock(mods, tags=tags)
        engine = BisectorEngine(
            mgr,
            mode="conflict",
            filter_rules={"path_patterns": ["never_matches_anything"]},
        )
        step = engine.start_bisection("test_game")

        # All candidates filtered out by path rule -> empty resulting scope
        assert engine.candidates == []
        assert step.is_terminal is True
        assert step.resolution_title == "No Mod Conflict Isolated"

    def test_conflict_mode_preserves_supplied_explicit_candidate_ids(self) -> None:
        """Supplied candidate IDs override initial pool while respecting exclusions."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "c", "title": "Mod C", "is_enabled": True},
        ]
        tags = {"b": ["dmm_never_include"]}
        mgr = bisector_manager_mock(mods, tags=tags)
        engine = BisectorEngine(mgr, mode="conflict")
        engine.start_bisection("test_game", candidate_ids=["a", "b"])

        # Candidate 'b' excluded by never_include, only 'a' remains
        assert engine.candidates == ["a"]


# ── Conflict Singleton Verification ──────────────────────────────────────


class TestConflictSingletonVerification:
    """Verify conflict mode singleton candidate requires isolated verification."""

    def test_conflict_singleton_starts_untested_confirmation_step(self) -> None:
        """Starting conflict mode with 1 candidate must not immediately declare it verified."""
        mods = [{"mod_uid": "a", "title": "Mod A", "is_enabled": True}]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr, mode="conflict", auto_deploy=True)
        step = engine.start_bisection("test_game")

        # Step must be an active test step, NOT terminal and NOT yet verified!
        assert step.is_terminal is False
        assert step.resolution_title is None
        assert step.stage == BisectorStage.STAGE_CONFLICT_CONFIRM
        assert "a" in step.deployed_mod_uids

    def test_conflict_singleton_crash_confirms_sole_culprit(self) -> None:
        """A singleton crash followed by a clean control confirms the culprit."""
        mods = [{"mod_uid": "a", "title": "Mod A", "is_enabled": True}]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr, mode="conflict")
        engine.start_bisection("test_game")

        control = engine.record_outcome("test_game", crashed=True)
        assert control.stage == BisectorStage.STAGE_ISOLATED_CONTROL
        assert control.deployed_mod_uids == set()
        outcome = engine.record_outcome("test_game", crashed=False)
        assert outcome.is_terminal is True
        assert outcome.resolution_title == "Culprit Mod Isolated & Verified"
        assert outcome.culprit_mod_uid == "a"

    def test_conflict_singleton_clean_exits_without_culprit(self) -> None:
        """When singleton candidate passes clean, no conflict is isolated."""
        mods = [{"mod_uid": "a", "title": "Mod A", "is_enabled": True}]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr, mode="conflict")
        engine.start_bisection("test_game")

        outcome = engine.record_outcome("test_game", crashed=False)
        assert outcome.is_terminal is True
        assert outcome.resolution_title == "No Mod Conflict Isolated"
        assert outcome.culprit_mod_uid is None

    def test_singleton_requires_outcome_before_verified_resolution(self) -> None:
        """Before receiving user answer, conflict singleton must prohibit verified resolution."""
        mods = [{"mod_uid": "sole", "title": "Sole Mod", "is_enabled": True}]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr, mode="conflict")
        step = engine.start_bisection("test_game")

        assert step.is_terminal is False
        assert step.culprit_mod_uid is None
        assert step.resolution_title is None


# ── Save Prerequisite Minimization & Boot Confirmation ───────────────────


class TestSavePrerequisiteDiscovery:
    """Verify removal trials, distributed requirements, and boot test confirmation."""

    def test_prereq_removal_trials_distributed_across_halves(self) -> None:
        """When requirements span both halves, removal trials preserve all needed mods."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "c", "title": "Mod C", "is_enabled": True},
            {"mod_uid": "d", "title": "Mod D", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr)
        engine.skip_to_bisection("test_game")
        step = engine.start_prerequisite_bisection("test_game")
        assert step.stage == BisectorStage.STAGE_0_PREREQ_BISECT

        # Save requires BOTH 'b' and 'c'
        def save_boots(deployed: set[str]) -> bool:
            return "b" in deployed and "c" in deployed

        while step.stage == BisectorStage.STAGE_0_PREREQ_BISECT:
            boots = save_boots(step.deployed_mod_uids)
            step = engine.record_prerequisite_outcome("test_game", boots=boots)

        # Must conclude with BOTH 'b' and 'c' tagged as prerequisites
        assert step.stage == BisectorStage.STAGE_SCOPE_CONFIG
        assert "b" in engine.save_prereq_ids
        assert "c" in engine.save_prereq_ids
        # Unneeded 'a' and 'd' must not be tagged
        assert "a" not in engine.save_prereq_ids
        assert "d" not in engine.save_prereq_ids

    def test_failed_test_half_does_not_tag_untested_complement(self) -> None:
        """When testing half {a} fails, {b} must not be tagged without testing."""
        mods = [
            {"mod_uid": "a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "b", "title": "Mod B", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(mgr)
        engine.skip_to_bisection("test_game")
        step = engine.start_prerequisite_bisection("test_game")
        assert "a" in step.deployed_mod_uids

        # Test with {a} fails to boot
        step = engine.record_prerequisite_outcome("test_game", boots=False)

        # Must NOT tag 'b' immediately! Must remain in bisection
        assert engine.save_prereq_ids == set()
        assert step.stage == BisectorStage.STAGE_0_PREREQ_BISECT


# ── GUI Workflow Transitions ────────────────────────────────────


class TestGUIWorkflowTransitions:
    """Verify GUI transitions: culprit-to-conflict handover, Reset, and scoping return."""

    @pytest.mark.gui
    def test_conflict_handoff_preserves_context_and_starts_flow(self) -> None:
        """Culprit-to-conflict resolution handover must preserve game context and start flow."""
        from dunamodmanager.gui.views import troubleshooting_pane as tp_module

        pane_cls = tp_module.TroubleshootingPane
        pane = SimpleNamespace(
            context=SimpleNamespace(game_id="test_game"),
            config=object(),
            active_game_id="test_game",
            bisector_engine=object(),
            session_manager=MagicMock(),
            manager=MagicMock(),
            _update_revert_button=MagicMock(),
            progress_bar=MagicMock(),
            btn_back=MagicMock(),
            _hide_banner=MagicMock(),
            step_container=MagicMock(),
            stack=MagicMock(),
            _present_pre_bisection=MagicMock(),
            _show_toast=MagicMock(),
            _current_step_info=None,
        )
        pane.step_container.get_first_child.return_value = None
        for name in ("reset_view_state", "_start_bisection_flow"):
            setattr(pane, name, MethodType(getattr(pane_cls, name), pane))

        action = ResolutionAction(
            type="custom",
            payload={
                "action": "start_conflict_bisection",
                "conflict_package": {"mod_uids": ["mod_a", "mod_b"]},
            },
        )
        with patch.object(tp_module, "clear_troubleshooting_session"):
            pane_cls._execute_resolution_action(pane, action)

        assert pane.context is not None
        assert pane.context.game_id == "test_game"
        assert pane._present_pre_bisection.called is True
        args, kwargs = pane._present_pre_bisection.call_args
        assert kwargs.get("mode") == "conflict"
        assert kwargs.get("candidate_ids") == ["mod_a", "mod_b"]

    @pytest.mark.gui
    def test_reset_clears_old_workflow_and_schedules_fresh_init(self) -> None:
        """Reset button must clear old context and schedule fresh session initialization."""
        from dunamodmanager.gui.views import troubleshooting_pane as tp_module

        pane_cls = tp_module.TroubleshootingPane
        pane = SimpleNamespace(
            context=SimpleNamespace(game_id="test_game"),
            active_game_id="test_game",
            bisector_engine=None,
            session_manager=MagicMock(),
            stack=MagicMock(),
            _is_initializing=False,
            _is_busy=False,
            _operation_generation=1,
            manager=MagicMock(),
            _show_loading=MagicMock(),
            _set_busy=MagicMock(),
        )
        pane.stack.get_visible_child_name.return_value = "step"
        pane.session_manager.snapshot = None
        for name in ("load_for_active_game", "_initialize_for_game"):
            setattr(pane, name, MethodType(getattr(pane_cls, name), pane))

        with (
            patch.object(tp_module, "clear_troubleshooting_session") as clear_sess,
            patch.object(tp_module, "run_in_background") as bg_mock,
        ):
            pane_cls._on_reset_clicked(pane)
            clear_sess.assert_not_called()
            task = bg_mock.call_args.args[0]
            task()
            clear_sess.assert_called_with("test_game", session=pane.session_manager)
            on_success = bg_mock.call_args.kwargs["on_success"]
            on_success(None)
        pane.session_manager.end_session.assert_called_with(restore=False)
        assert pane.context is None
        assert bg_mock.call_count == 2

    @pytest.mark.gui
    def test_scope_return_retains_pending_conflict_mode_and_candidates(self) -> None:
        """Returning from scoping mode must forward pending mode and candidates to pre-bisection."""
        from dunamodmanager.gui.views import troubleshooting_pane as tp_module

        pane_cls = tp_module.TroubleshootingPane
        pane = SimpleNamespace(
            context=SimpleNamespace(game_id="test_game"),
            bisector_engine=None,
            _pending_bisection_mode="conflict",
            _pending_candidate_ids=["c1", "c2"],
            _present_pre_bisection=MagicMock(),
        )

        pane_cls._on_scoping_mode_done(pane)

        pane._present_pre_bisection.assert_called_once_with(
            mode="conflict", candidate_ids=["c1", "c2"]
        )
