"""Unit tests for troubleshooting deployer coordination, batch failure recovery,
and baseline snapshots.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.deployer import BisectorDeployer
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
)
from dunamodmanager.core.troubleshooting.persistence import (
    get_session_file_path,
    has_saved_troubleshooting_session,
    list_saved_troubleshooting_sessions,
    load_troubleshooting_session,
    load_troubleshooting_session_data,
    save_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.session import (
    ModSnapshot,
    ModSnapshotEntry,
    TroubleshootingSessionManager,
)


class StatefulManagerDouble:
    """Deterministic, stateful ModManager double tracking actual physical enabled sets."""

    def __init__(self, mod_ids: list[str]) -> None:
        self.mod_ids = list(mod_ids)
        self.actual_enabled: set[str] = set(mod_ids)
        self.enable_calls: list[list[Any]] = []
        self.disable_calls: list[list[Any]] = []
        self.fail_disable_uids: set[str] = set()
        self.fail_enable_uids: set[str] = set()
        self.raise_disable_exc: Exception | None = None
        self.raise_enable_exc: Exception | None = None
        self.read_failure_exc: Exception | None = None
        self.read_calls: int = 0

    def get_local_mods(self, game_id: str) -> list[dict[str, Any]]:
        self.read_calls += 1
        if self.read_failure_exc:
            raise self.read_failure_exc
        return [
            {
                "mod_uid": mid,
                "title": f"Mod {mid}",
                "file_name": f"{mid}.zip",
                "is_enabled": mid in self.actual_enabled,
            }
            for mid in self.mod_ids
        ]

    def disable_mods_batch(self, game_id: str, items: list[Any], **kwargs: Any) -> BatchResult:
        if self.raise_disable_exc:
            raise self.raise_disable_exc

        self.disable_calls.append(list(items))
        succeeded: list[Any] = []
        failed: list[tuple[Any, Exception]] = []

        for item in items:
            uid = item[0] if isinstance(item, tuple) else str(item)
            if uid in self.fail_disable_uids:
                failed.append((item, PermissionError(f"Simulated EACCES disabling {uid}")))
            else:
                self.actual_enabled.discard(uid)
                succeeded.append(item)

        return BatchResult(succeeded, failed)

    def enable_mods_batch(self, game_id: str, items: list[Any], **kwargs: Any) -> BatchResult:
        if self.raise_enable_exc:
            raise self.raise_enable_exc

        self.enable_calls.append(list(items))
        succeeded: list[Any] = []
        failed: list[tuple[Any, Exception]] = []

        for item in items:
            uid = item[0] if isinstance(item, tuple) else str(item)
            if uid in self.fail_enable_uids:
                failed.append((item, OSError(f"Simulated ENOSPC enabling {uid}")))
            else:
                self.actual_enabled.add(uid)
                succeeded.append(item)

        return BatchResult(succeeded, failed)

    def disable_mod(self, game_id: str, mod_uid: str, title: str, file_name: str) -> None:
        self.actual_enabled.discard(mod_uid)

    def get_mod_title(self, game_id: str, mod_uid: str) -> str:
        return f"Mod {mod_uid}"


# ─────────────────────────────────────────────────────────────────────────────
# Desired vs Confirmed Deployed Sets in Conflict Mode
# ─────────────────────────────────────────────────────────────────────────────


def test_conflict_mode_separates_desired_and_confirmed_deployment_manual() -> None:
    """Conflict mode must not assign desired test group to confirmed deployed IDs

    before applying. In manual mode, observable state must remain initial until deploy_current_step.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c", "mod_d"])
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=False)

    step = engine.start_bisection("test_game")
    assert step.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE

    # Desired group is a subset (e.g. 2 mods)
    desired = set(step.deployed_mod_uids)
    assert len(desired) < 4

    # Confirmed deployment in engine and physical manager MUST remain initial 4 mods
    assert engine.currently_deployed_ids == {"mod_a", "mod_b", "mod_c", "mod_d"}
    assert mgr.actual_enabled == {"mod_a", "mod_b", "mod_c", "mod_d"}
    assert len(mgr.disable_calls) == 0

    # User triggers manual deployment
    deploy_info = engine.deploy_current_step("test_game")
    assert deploy_info.is_deployed is True

    # Now physical and confirmed sets match desired
    assert mgr.actual_enabled == desired
    assert engine.currently_deployed_ids == desired
    assert len(mgr.disable_calls) == 1


def test_conflict_mode_deploys_and_restores_automatically() -> None:
    """In auto_deploy=True mode, physical enabled sets must match desired at each step

    and abort must restore the original active loadout.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c", "mod_d"])
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=True)

    step = engine.start_bisection("test_game")
    assert step.is_deployed is True
    assert mgr.actual_enabled == set(step.deployed_mod_uids)
    assert engine.currently_deployed_ids == set(step.deployed_mod_uids)

    # Abort bisection
    engine.abort_bisection("test_game")
    assert engine.stage == BisectorStage.ABORTED
    # Physical manager must have all 4 original mods enabled
    assert mgr.actual_enabled == {"mod_a", "mod_b", "mod_c", "mod_d"}
    assert engine.currently_deployed_ids == {"mod_a", "mod_b", "mod_c", "mod_d"}


def test_conflict_mode_multi_step_minimize_and_confirmation_actual_enabled() -> None:
    """Multi-step conflict bisection must physically update manager.actual_enabled
    at each minimization step, across all 3 confirmation steps (C1, C2, C3),
    and restore the full baseline upon terminal completion.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c", "mod_d"])
    engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=True)

    # ── Minimize Step 1 (Subset 0: mod_a, mod_b) ──
    step1 = engine.start_bisection("test_game")
    assert step1.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
    assert set(step1.deployed_mod_uids) == {"mod_a", "mod_b"}
    assert mgr.actual_enabled == {"mod_a", "mod_b"}
    assert engine.currently_deployed_ids == {"mod_a", "mod_b"}

    # Subset 0 passes clean (crashed=False) -> advance to Subset 1
    # ── Minimize Step 2 (Subset 1: mod_c, mod_d) ──
    step2 = engine.record_outcome("test_game", crashed=False)
    assert step2.stage == BisectorStage.STAGE_CONFLICT_MINIMIZE
    assert set(step2.deployed_mod_uids) == {"mod_c", "mod_d"}
    assert mgr.actual_enabled == {"mod_c", "mod_d"}
    assert engine.currently_deployed_ids == {"mod_c", "mod_d"}

    # Subset 1 reproduces crash -> minimal set is narrowed to {mod_c, mod_d}
    # Size is <= 2, so it immediately starts the 3-step confirmation proof
    # ── Confirmation Step C1 (Co-presence: mod_c + mod_d) ──
    step3 = engine.record_outcome("test_game", crashed=True)
    assert step3.stage == BisectorStage.STAGE_CONFLICT_CONFIRM
    assert engine.conflict_confirm_phase == "co_presence"
    assert set(step3.deployed_mod_uids) == {"mod_c", "mod_d"}
    assert mgr.actual_enabled == {"mod_c", "mod_d"}
    assert engine.currently_deployed_ids == {"mod_c", "mod_d"}

    # C1 crashes as expected for a mutual conflict -> advance to C2: Mod A control
    # ── Confirmation Step C2 (Isolated Mod A: mod_c alone) ──
    step4 = engine.record_outcome("test_game", crashed=True)
    assert step4.stage == BisectorStage.STAGE_CONFLICT_CONFIRM
    assert engine.conflict_confirm_phase == "isolated_a"
    assert set(step4.deployed_mod_uids) == {"mod_c"}
    assert mgr.actual_enabled == {"mod_c"}
    assert engine.currently_deployed_ids == {"mod_c"}

    # C2 passes clean (mod_c alone does NOT crash) -> advance to C3: Mod B control
    # ── Confirmation Step C3 (Isolated Mod B: mod_d alone) ──
    step5 = engine.record_outcome("test_game", crashed=False)
    assert step5.stage == BisectorStage.STAGE_CONFLICT_CONFIRM
    assert engine.conflict_confirm_phase == "isolated_b"
    assert set(step5.deployed_mod_uids) == {"mod_d"}
    assert mgr.actual_enabled == {"mod_d"}
    assert engine.currently_deployed_ids == {"mod_d"}

    # C3 passes clean (mod_d alone does NOT crash)
    # Mutual conflict confirmed! Terminal resolution restores pre-troubleshooting loadout
    # ── Post-Resolution (Complete) ──
    step6 = engine.record_outcome("test_game", crashed=False)
    assert step6.stage == BisectorStage.COMPLETE
    assert step6.is_terminal is True
    assert mgr.actual_enabled == {"mod_a", "mod_b", "mod_c", "mod_d"}
    assert engine.currently_deployed_ids == {"mod_a", "mod_b", "mod_c", "mod_d"}


# ─────────────────────────────────────────────────────────────────────────────
# Batch Failure Propagation, Coordinated Rollback, & Outcome Gating
# ─────────────────────────────────────────────────────────────────────────────


def test_deployer_partial_disable_failure_triggers_coordinated_rollback() -> None:
    """When disabling a batch partially fails, successfully disabled mods must be rolled

    back (re-enabled), confirmed deployed IDs must reflect reality, and outcome submission fails.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c"])
    mgr.fail_disable_uids = {"mod_c"}  # mod_b succeeds, mod_c fails with EACCES

    deployer = BisectorDeployer(manager=mgr)

    # Currently deployed: {a, b, c}. Target: {a}. (Need to disable b and c)
    confirmed = deployer.apply_deployment(
        game_id="test_game",
        to_deploy_ids={"mod_a"},
        initial_active_ids={"mod_a", "mod_b", "mod_c"},
        currently_deployed_ids={"mod_a", "mod_b", "mod_c"},
        mod_metadata={},
        mod_active_items={},
    )

    assert deployer.has_failure is True
    # mod_b was disabled, then rolled back (re-enabled). mod_c failed to disable.
    # Therefore all 3 mods remain enabled physically and confirmed.
    assert mgr.actual_enabled == {"mod_a", "mod_b", "mod_c"}
    assert confirmed == {"mod_a", "mod_b", "mod_c"}


def test_deployer_enable_failure_rolls_back_disables_and_enables() -> None:
    """When enabling fails after disabling succeeds, the deployer must roll back:

    disable the newly enabled mods and re-enable the previously disabled mods.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b"])
    mgr.actual_enabled = {"mod_a"}  # Initially only mod_a is active
    mgr.fail_enable_uids = {"mod_b"}  # Enabling mod_b fails with ENOSPC

    deployer = BisectorDeployer(manager=mgr)

    # Target: {mod_b}. Needs to disable mod_a and enable mod_b.
    confirmed = deployer.apply_deployment(
        game_id="test_game",
        to_deploy_ids={"mod_b"},
        initial_active_ids={"mod_a", "mod_b"},
        currently_deployed_ids={"mod_a"},
        mod_metadata={},
        mod_active_items={},
    )

    assert deployer.has_failure is True
    # mod_a was disabled, then enabling mod_b failed. Rollback re-enabled mod_a.
    assert mgr.actual_enabled == {"mod_a"}
    assert confirmed == {"mod_a"}


def test_engine_prohibits_outcome_submission_on_incomplete_deployment() -> None:
    """Submitting an outcome when deployment failed must raise a RuntimeError."""
    mgr = StatefulManagerDouble(["mod_a", "mod_b"])
    engine = BisectorEngine(manager=mgr)
    engine.initial_active_ids = {"mod_a", "mod_b"}
    engine.currently_deployed_ids = {"mod_a", "mod_b"}
    engine.game_id = "test_game"
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.current_test_group = {"mod_a"}

    # Inject disable failure
    mgr.raise_disable_exc = PermissionError("Simulated write denial")

    step_info = engine.deploy_current_step()
    assert step_info.is_deployed is False
    assert engine.currently_deployed_ids == {"mod_a", "mod_b"}
    assert mgr.actual_enabled == {"mod_a", "mod_b"}

    with pytest.raises(RuntimeError, match="incomplete"):
        engine.record_outcome("test_game", crashed=True)


def test_step_back_sets_is_step_deployed_false_on_batch_failure() -> None:
    """step_back must set is_step_deployed=False and deployment_failed=True
    when apply_deployment encounters a batch failure, blocking subsequent outcome submission.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c", "mod_d"])
    engine = BisectorEngine(manager=mgr, auto_deploy=True)
    engine.game_id = "test_game"

    step1 = engine.skip_to_bisection("test_game")
    assert step1.is_deployed is True
    assert engine.is_step_deployed is True
    assert engine.can_step_back() is False
    assert mgr.actual_enabled == {"mod_a", "mod_b"}

    # Advance to step 2 by recording outcome
    step2 = engine.record_outcome("test_game", crashed=True)
    assert engine.can_step_back() is True
    assert len(engine.history_frames) == 1
    assert step2.is_deployed is True
    assert mgr.actual_enabled == {"mod_a"}

    # Inject failure on re-enabling mod_b during step-back to step 1
    mgr.fail_enable_uids = {"mod_b"}

    # Trigger step_back
    step_info = engine.step_back("test_game")

    # Step-back must truthfully register deployment failure
    assert engine.is_step_deployed is False
    assert engine.deployment_failed is True
    assert step_info.is_deployed is False

    # Prohibit outcome submission while deployment is incomplete
    with pytest.raises(RuntimeError, match="incomplete"):
        engine.record_outcome("test_game", crashed=False)


def test_deployer_tolerance_and_retained_recovery_on_rollback_failure() -> None:
    """Deployer must be tolerant and maintain truthful state even when rollback
    itself encounters a batch failure. The original recovery baseline must be retained.
    """
    mgr = StatefulManagerDouble(["mod_a", "mod_b", "mod_c"])
    deployer = BisectorDeployer(manager=mgr)

    # Initial state: all 3 mods enabled
    # Target: {"mod_a"}. Needs to disable {"mod_b", "mod_c"}.
    # Inject primary failure on disabling mod_c (mod_b succeeds)
    mgr.fail_disable_uids = {"mod_c"}
    # Inject secondary failure on rollback: re-enabling mod_b fails with ENOSPC
    mgr.fail_enable_uids = {"mod_b"}

    confirmed = deployer.apply_deployment(
        game_id="test_game",
        to_deploy_ids={"mod_a"},
        initial_active_ids={"mod_a", "mod_b", "mod_c"},
        currently_deployed_ids={"mod_a", "mod_b", "mod_c"},
        mod_metadata={},
        mod_active_items={},
    )

    # Deployer must tolerate rollback failure without raising an unhandled exception
    assert deployer.has_failure is True
    assert deployer.last_error is not None
    assert {item[0] for item, _ in deployer.last_failed_items} == {"mod_b", "mod_c"}

    # Reality on manager:
    # mod_b was disabled, but re-enabling failed -> mod_b is disabled
    # mod_c failed to disable -> mod_c is still enabled
    # mod_a was never touched -> mod_a is enabled
    # Physical state: {"mod_a", "mod_c"}
    assert mgr.actual_enabled == {"mod_a", "mod_c"}
    # Confirmed deployed set returned by deployer must match actual enabled set
    assert confirmed == {"mod_a", "mod_c"}

    # Now verify BisectorEngine integration with retained baseline
    engine = BisectorEngine(manager=mgr)
    engine.game_id = "test_game"
    engine.initial_active_ids = {"mod_a", "mod_b", "mod_c"}
    engine.currently_deployed_ids = {"mod_a", "mod_c"}
    engine.current_test_group = {"mod_a"}

    # Attempting deployment with failed deployer propagates failure and retains initial baseline
    success = engine.apply_deployment("test_game", to_deploy_ids={"mod_a"})
    assert success is False
    assert engine.deployment_failed is True
    assert engine.is_step_deployed is False
    assert engine.currently_deployed_ids == {"mod_a", "mod_c"}
    assert engine.initial_active_ids == {"mod_a", "mod_b", "mod_c"}  # Baseline preserved!

    # Outcome submission must be blocked
    with pytest.raises(RuntimeError, match="incomplete"):
        engine.record_outcome("test_game", crashed=True)


# ─────────────────────────────────────────────────────────────────────────────
# Startup Recovery Reconstructs Game Identity & Restores Baseline
# ─────────────────────────────────────────────────────────────────────────────


def test_startup_restore_sets_game_id_and_restores_loadout(tmp_path: Path) -> None:
    """Startup _bg_restore must reconstruct game_id, read current mods, restore snapshot,

    and only clear saved session on success.
    """
    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.actual_enabled = set()  # Mod is currently disabled in game

    snap = ModSnapshot(
        game_id="test_game",
        mods={
            uid: ModSnapshotEntry(
                mod_uid=uid,
                title="Synthetic Mod",
                file_name="mod.zip",
                is_enabled=True,
                status="enabled",
            )
        },
    )

    source = Path("src/dunamodmanager/gui/main_window.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_bg_restore"
    )
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)

    cleared: list[str] = []
    saved: list[bool] = []
    namespace = {
        "Any": Any,
        "bisector_data": {},
        "snap_data": snap.to_dict(),
        "gid": "test_game",
        "session_data": {"game_id": "test_game", "snapshot": snap.to_dict()},
        "live_session": None,
        "self": SimpleNamespace(manager=mgr),
    }

    exec(compile(module, str(source), "exec"), namespace)
    with (
        patch(
            "dunamodmanager.core.troubleshooting.persistence.save_troubleshooting_session",
            side_effect=lambda sess, *_a, **_kw: saved.append(
                bool(sess.state.get("restore_pending"))
            ),
        ),
        patch(
            "dunamodmanager.core.troubleshooting.persistence.clear_troubleshooting_session",
            side_effect=lambda gid, **_kw: cleared.append(gid),
        ),
    ):
        result = namespace["_bg_restore"]()

    # Must have persisted restore_pending, restored mod to enabled, and retired recovery file
    assert saved == [True]
    assert mgr.read_calls >= 1
    assert uid in mgr.actual_enabled
    assert result.error_count == 0
    assert cleared == ["test_game"]


def test_startup_restore_preserves_recovery_on_error() -> None:
    """If startup restoration encounters errors, recovery file must NOT be cleared."""
    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.actual_enabled = set()
    mgr.fail_enable_uids = {uid}  # Enabling fails

    snap = ModSnapshot(
        game_id="test_game",
        mods={
            uid: ModSnapshotEntry(
                mod_uid=uid,
                title="Synthetic Mod",
                file_name="mod.zip",
                is_enabled=True,
                status="enabled",
            )
        },
    )

    source = Path("src/dunamodmanager/gui/main_window.py")
    tree = ast.parse(source.read_text(encoding="utf-8"))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_bg_restore"
    )
    module = ast.Module(body=[function], type_ignores=[])
    ast.fix_missing_locations(module)

    cleared: list[str] = []
    saved: list[bool] = []
    namespace = {
        "Any": Any,
        "bisector_data": {},
        "snap_data": snap.to_dict(),
        "gid": "test_game",
        "session_data": {"game_id": "test_game", "snapshot": snap.to_dict()},
        "live_session": None,
        "self": SimpleNamespace(manager=mgr),
    }

    exec(compile(module, str(source), "exec"), namespace)
    with (
        patch(
            "dunamodmanager.core.troubleshooting.persistence.save_troubleshooting_session",
            side_effect=lambda sess, *_a, **_kw: saved.append(
                bool(sess.state.get("restore_pending"))
            ),
        ),
        patch(
            "dunamodmanager.core.troubleshooting.persistence.clear_troubleshooting_session",
            side_effect=lambda gid, **_kw: cleared.append(gid),
        ),
    ):
        result = namespace["_bg_restore"]()

    assert result.error_count > 0
    # Pre-restore and post-error states must persist restore_pending; file must NOT be cleared!
    assert saved == [True, True]
    assert cleared == []


# ─────────────────────────────────────────────────────────────────────────────
# Retryable Baseline on Inventory Failure & Mutation Blocking
# ─────────────────────────────────────────────────────────────────────────────


def test_snapshot_capture_failure_is_retryable() -> None:
    """Inventory failure during snapshot capture must return None (not an empty snapshot),

    must not cache an empty baseline, and must succeed on subsequent retry.
    """
    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.read_failure_exc = PermissionError("Simulated EACCES")

    session = TroubleshootingSessionManager()
    session.start_session("test_game", mgr, capture_snapshot=False)

    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        first = session.capture_session_snapshot(mgr)
        assert first is None
        assert session.snapshot is None

        # Resolve inventory read failure
        mgr.read_failure_exc = None
        second = session.capture_session_snapshot(mgr)
        assert second is not None
        assert uid in second.mods
        assert session.snapshot is second


def test_engine_blocks_mutation_actions_when_snapshot_capture_failed() -> None:
    """Destructive resolution actions (e.g. DISABLE_MOD) must be blocked if baseline

    snapshot cannot be captured, and no side-effects must occur on the manager.
    """
    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.read_failure_exc = PermissionError("Simulated EACCES")

    session = TroubleshootingSessionManager()
    session.game_id = "test_game"
    session.is_active = True
    session.snapshot = None

    context = TroubleshootingContext(
        game_id="test_game",
        session=session,
        manager=mgr,
    )
    engine = TroubleshootingEngine()

    action = ResolutionAction(
        type=ResolutionActionType.DISABLE_MOD,
        label="Disable Mod",
        target=uid,
    )

    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        res = engine.execute_resolution_action(action, context)

    assert res["success"] is False
    assert "baseline" in res["error"].lower()
    # Mod must NOT have been disabled!
    assert uid in mgr.actual_enabled


def test_pending_recovery_cannot_use_the_modified_loadout_as_its_baseline() -> None:
    mod_uid = "00000000-0000-4000-8000-000000000001"
    manager = StatefulManagerDouble([mod_uid])
    manager.actual_enabled.clear()
    session = TroubleshootingSessionManager()
    session.start_session("test_game", manager, capture_snapshot=False)
    session.state["restore_pending"] = True
    context = TroubleshootingContext(game_id="test_game", session=session, manager=manager)

    result = TroubleshootingEngine().execute_resolution_action(
        ResolutionAction.disable_mod(mod_uid), context
    )

    assert result["success"] is False
    assert session.snapshot is None
    assert manager.read_calls == 0


def test_capture_snapshot_zero_installed_mods_produces_valid_empty_snapshot() -> None:
    """capture_snapshot with 0 installed mods must produce a valid ModSnapshot
    with mods={} rather than None, distinguishing empty loadouts from capture failures.
    """
    mgr = StatefulManagerDouble([])  # 0 installed mods
    session = TroubleshootingSessionManager()

    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        snapshot = session.capture_snapshot("test_game", mgr)

    assert snapshot is not None
    assert isinstance(snapshot, ModSnapshot)
    assert snapshot.game_id == "test_game"
    assert snapshot.mods == {}
    assert len(snapshot.mods) == 0

    # Also verify start_session caches this valid empty snapshot rather than treating it as failure
    session2 = TroubleshootingSessionManager()
    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        snap2 = session2.start_session("test_game", mgr, capture_snapshot=True)

    assert snap2 is not None
    assert session2.snapshot is snap2
    assert session2.snapshot.mods == {}


# ─────────────────────────────────────────────────────────────────────────────
# Retention of Snapshot and Session on Partial Restore Failure
# ─────────────────────────────────────────────────────────────────────────────


def test_end_session_preserves_snapshot_on_partial_restore_failure() -> None:
    """end_session(restore=True) must retain snapshot, game_id, and active status

    when restore_snapshot returns errors, leaving baseline available for retry.
    """
    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.fail_enable_uids = {uid}  # Re-enabling fails

    snap = ModSnapshot(
        game_id="test_game",
        mods={
            uid: ModSnapshotEntry(
                mod_uid=uid,
                title="Synthetic Mod",
                file_name="mod.zip",
                is_enabled=True,
                status="enabled",
            )
        },
    )

    session = TroubleshootingSessionManager()
    session.game_id = "test_game"
    session.is_active = True
    session.snapshot = snap

    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        result = session.end_session(restore=True, manager=mgr)

    assert result is not None
    assert result.error_count > 0
    # Snapshot, game_id, and active session must be retained!
    assert session.snapshot is snap
    assert session.game_id == "test_game"
    assert session.is_active is True
    assert "last_restore_errors" in session.state

    # Now fix error and retry restoration
    mgr.fail_enable_uids.clear()
    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        retry_result = session.end_session(restore=True, manager=mgr)

    assert retry_result is not None
    assert retry_result.error_count == 0
    # Once verified clean, session is terminated
    assert session.snapshot is None
    assert session.is_active is False


@pytest.mark.gui
@pytest.mark.parametrize("navigation", ["reset", "back"])
@pytest.mark.parametrize("failure", ["partial", "exception", "complete_stage"])
def test_navigation_retains_recovery_until_restore_succeeds(
    monkeypatch: pytest.MonkeyPatch, navigation: str, failure: str
) -> None:
    from types import MethodType
    from unittest.mock import MagicMock

    from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

    uid = "00000000-0000-4000-8000-000000000001"
    mgr = StatefulManagerDouble([uid])
    mgr.actual_enabled = set()
    mgr.fail_enable_uids = {uid}
    engine = BisectorEngine(manager=mgr)
    engine.game_id = "test_game"
    engine.initial_active_ids = {uid}
    engine.currently_deployed_ids = set()
    engine.mod_metadata = {uid: (uid, "Test Mod", "test.zip")}
    engine.stage = (
        BisectorStage.COMPLETE if failure == "complete_stage" else BisectorStage.STAGE_2_BISECTION
    )
    session = TroubleshootingSessionManager()
    session.game_id = "test_game"
    session.is_active = True
    session.snapshot = ModSnapshot(
        "test_game", mods={uid: ModSnapshotEntry(uid, "Test Mod", "test.zip", True, "Enabled")}
    )
    snapshot = session.snapshot
    save_troubleshooting_session(session, engine)
    pane = SimpleNamespace(
        bisector_engine=engine,
        active_game_id="test_game",
        context=None,
        session_manager=session,
        manager=mgr,
        _operation_generation=0,
        _set_busy=MagicMock(),
        _hide_banner=MagicMock(),
        _show_toast=MagicMock(),
        _update_revert_button=MagicMock(),
        _pop_and_navigate_back=MagicMock(),
        load_for_active_game=MagicMock(),
    )
    pane._restore_before_navigation = MethodType(
        TroubleshootingPane._restore_before_navigation, pane
    )

    def dispatch(task, on_success, on_error):
        try:
            result = task()
        except Exception as exc:
            on_error(exc)
        else:
            on_success(result)

    from gi.repository import Adw

    monkeypatch.setattr("dunamodmanager.gui.views.troubleshooting_pane.run_in_background", dispatch)
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: dlg.emit("response", "abort")
    )
    handler = (
        TroubleshootingPane._on_reset_clicked
        if navigation == "reset"
        else TroubleshootingPane._on_back_clicked
    )
    original_restore = session.restore_snapshot
    if failure == "exception":
        monkeypatch.setattr(
            session, "restore_snapshot", MagicMock(side_effect=PermissionError("EACCES"))
        )
    handler(pane)
    assert mgr.actual_enabled == set()
    assert pane.bisector_engine is engine
    assert session.snapshot is snapshot
    assert session.is_active
    assert get_session_file_path("test_game").is_file()
    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["snapshot"]["mods"][uid]["is_enabled"]
    pane.load_for_active_game.assert_not_called()
    pane._pop_and_navigate_back.assert_not_called()
    pane._update_revert_button.assert_called_once()

    # Retry the same public action after the storage/permissions problem is resolved.
    mgr.fail_enable_uids.clear()
    monkeypatch.setattr(session, "restore_snapshot", original_restore)
    handler(pane)
    assert mgr.actual_enabled == {uid}
    assert pane.bisector_engine is None
    assert not get_session_file_path("test_game").exists()
    if navigation == "reset":
        assert session.snapshot is None
        pane.load_for_active_game.assert_called_once_with("test_game", force=True)
    else:
        pane._pop_and_navigate_back.assert_called_once()


def test_disk_persistence_restart_cycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Disk persistence restart cycle:
    1. Start session with baseline snapshot.
    2. Attempt restoration which partially fails (simulating interrupted/failed recovery).
    3. Serialize session state to disk.
    4. Simulate application restart by loading from disk into fresh manager/session instances.
    5. Retry restoration after resolving the failure condition and verify clean recovery.
    """
    monkeypatch.setattr(config, "config_dir", tmp_path)

    uid = "00000000-0000-4000-8000-000000000001"
    mgr1 = StatefulManagerDouble([uid])
    mgr1.actual_enabled = {uid}

    session1 = TroubleshootingSessionManager()
    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        session1.start_session("test_game", mgr1, capture_snapshot=True)

    assert session1.snapshot is not None
    assert uid in session1.snapshot.mods

    engine1 = BisectorEngine(manager=mgr1)
    engine1.game_id = "test_game"
    engine1.stage = BisectorStage.STAGE_2_BISECTION
    engine1.step_number = 1

    # Simulate mod disabled during testing
    mgr1.actual_enabled = set()

    # Step 2: Attempt restoration which encounters a batch failure (e.g. simulated ENOSPC)
    mgr1.fail_enable_uids = {uid}
    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        restore_result1 = session1.end_session(restore=True, manager=mgr1)

    assert restore_result1.error_count > 0
    assert session1.is_active is True
    assert session1.snapshot is not None

    # Step 3: Serialize to disk
    save_troubleshooting_session(session1, bisector=engine1)
    session_file = get_session_file_path("test_game")
    assert session_file.is_file()
    assert has_saved_troubleshooting_session("test_game") is True

    # Step 4: Simulate application restart with fresh objects
    del session1
    del engine1
    del mgr1

    mgr2 = StatefulManagerDouble([uid])
    mgr2.actual_enabled = set()  # Remained disabled from before restart
    mgr2.fail_enable_uids = set()  # Resolution of issue (e.g. permission/disk space restored)

    loaded = load_troubleshooting_session(manager=mgr2, game_id="test_game")
    assert loaded is not None
    session2, engine2 = loaded

    assert session2.is_active is True
    assert session2.game_id == "test_game"
    assert session2.snapshot is not None
    assert uid in session2.snapshot.mods
    assert engine2 is not None
    assert engine2.stage == BisectorStage.STAGE_2_BISECTION

    # Step 5: Successful retry
    with patch("dunamodmanager.core.staging.build_staging_index", return_value=None):
        restore_result2 = session2.end_session(restore=True, manager=mgr2)

    assert restore_result2.error_count == 0
    assert uid in mgr2.actual_enabled  # Physically re-enabled on manager!
    assert session2.snapshot is None
    assert session2.is_active is False

    # Persisting the finished session clears disk persistence
    save_troubleshooting_session(session2, bisector=None)
    assert not session_file.is_file()
    assert has_saved_troubleshooting_session("test_game") is False
    assert load_troubleshooting_session_data("test_game") is None


@pytest.mark.parametrize("failed_phase", ["disable", "enable"])
def test_snapshot_restore_reports_batch_exception_and_retries(failed_phase: str) -> None:
    baseline_uid = "00000000-0000-4000-8000-000000000001"
    added_uid = "00000000-0000-4000-8000-000000000002"
    manager = StatefulManagerDouble([baseline_uid])
    session = TroubleshootingSessionManager()
    assert session.start_session("test_game", manager)
    manager.mod_ids.append(added_uid)
    manager.actual_enabled = {added_uid}

    if failed_phase == "disable":
        manager.raise_disable_exc = PermissionError("Disable denied")
    else:
        manager.raise_enable_exc = PermissionError("Enable denied")

    result = session.restore_snapshot(manager)
    assert result.error_count == 1
    if failed_phase == "disable":
        assert result.failed_items == [(added_uid, "Disable denied")]
        assert manager.actual_enabled == {added_uid}
        assert not manager.enable_calls
    else:
        assert result.failed_items == [(baseline_uid, "Enable denied")]
        assert manager.actual_enabled == set()

    manager.raise_disable_exc = manager.raise_enable_exc = None
    assert session.restore_snapshot(manager).error_count == 0
    assert manager.actual_enabled == {baseline_uid}


@pytest.mark.parametrize("mode", ["culprit", "conflict"])
def test_terminal_deployment_failure_leaves_bisection_unfinished(mode: str) -> None:
    culprit_uid = "00000000-0000-4000-8000-000000000001"
    baseline_uid = "00000000-0000-4000-8000-000000000002"
    manager = StatefulManagerDouble([culprit_uid, baseline_uid])
    engine = BisectorEngine(manager, mode=mode, auto_deploy=True)
    game = "test_game"
    if mode == "conflict":
        engine.start_bisection(game, candidate_ids=[culprit_uid])
    else:
        engine.skip_to_bisection(game, candidate_ids=[culprit_uid])
        engine.record_outcome(game, crashed=culprit_uid in manager.actual_enabled)

    control = engine.record_outcome(game, crashed=culprit_uid in manager.actual_enabled)
    assert control.stage == BisectorStage.STAGE_ISOLATED_CONTROL
    assert control.deployed_mod_uids == manager.actual_enabled == set()
    manager.fail_enable_uids = {baseline_uid}
    with pytest.raises(RuntimeError, match="Could not restore"):
        engine.record_outcome(game, crashed=culprit_uid in manager.actual_enabled)

    assert engine.stage != BisectorStage.COMPLETE
    assert not engine.get_current_step_info().is_terminal
    assert manager.actual_enabled == set()


@pytest.mark.parametrize("malformed", [[], {"invalid_uuid": 2}, "broken"])
def test_malformed_snapshot_is_quarantined_without_losing_other_games(malformed) -> None:
    manager = StatefulManagerDouble([])
    corrupt = TroubleshootingSessionManager()
    corrupt.start_session("damaged_game", manager)
    corrupt.state["restore_pending"] = True
    save_troubleshooting_session(corrupt)
    primary = get_session_file_path("damaged_game")
    legacy = get_session_file_path()
    legacy.write_bytes(primary.read_bytes())
    payload = json.loads(primary.read_text())
    payload["session"]["snapshot"]["mods"] = malformed
    original_bytes = json.dumps(payload).encode()
    primary.write_bytes(original_bytes)

    other = TroubleshootingSessionManager()
    other.start_session("other_test_game", manager)
    other.state["restore_pending"] = True
    save_troubleshooting_session(other)

    assert load_troubleshooting_session(manager, game_id="damaged_game") is None
    assert not has_saved_troubleshooting_session("damaged_game")
    assert not primary.exists()
    assert [p.read_bytes() for p in primary.parent.glob(f"{primary.name}.*.corrupt")] == [
        original_bytes
    ]
    assert [record["game_id"] for record in list_saved_troubleshooting_sessions()] == [
        "other_test_game"
    ]


def test_list_saved_sessions_deduplicates_legacy_and_ignores_completed_games() -> None:
    manager = StatefulManagerDouble([])
    for game_id in ("first_game", "second_game", "completed_game"):
        session = TroubleshootingSessionManager()
        session.start_session(game_id, manager)
        engine = BisectorEngine(manager)
        engine.game_id = game_id
        if game_id == "completed_game":
            engine.stage = BisectorStage.COMPLETE
        save_troubleshooting_session(session, engine)
    get_session_file_path().write_bytes(get_session_file_path("first_game").read_bytes())

    assert [data["game_id"] for data in list_saved_troubleshooting_sessions()] == [
        "second_game",
        "first_game",
    ]
    assert load_troubleshooting_session_data()["game_id"] == "second_game"


def test_corrupt_bisector_payload_is_quarantined_during_session_enumeration() -> None:
    manager = StatefulManagerDouble([])
    session = TroubleshootingSessionManager()
    session.start_session("corrupt_bisector_game", manager)
    session.state["restore_pending"] = True
    save_troubleshooting_session(session)

    path = get_session_file_path("corrupt_bisector_game")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["bisector"] = {"game_id": "corrupt_bisector_game", "stage": "not_a_valid_stage"}
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert list_saved_troubleshooting_sessions() == []
    assert not path.exists()
    assert list(path.parent.glob(f"{path.name}.*.corrupt"))
