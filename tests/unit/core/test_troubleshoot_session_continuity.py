"""Unit tests for troubleshooting session continuity, delegate rebinding,
game isolation, and async dispatch.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import config as app_config
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
)
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
)
from dunamodmanager.core.troubleshooting.persistence import (
    clear_troubleshooting_session,
    get_session_file_path,
    has_saved_troubleshooting_session,
    load_troubleshooting_session_data,
    save_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.session import (
    TroubleshootingSessionManager,
)
from dunamodmanager.core.troubleshooting.state import BisectorState
from tests.bisector_helpers import bisector_manager_mock

# ==============================================================================
# Delegate and Hook Rebinding on Resumed Bisections
# ==============================================================================


class TestDelegateRebinding:
    """Verify deserialization constructs or rebinds delegates against restored state."""

    def test_from_dict_rebinds_conflict_and_prereq_strategy_states(self) -> None:
        """Verify deserialized BisectorEngine delegates share identity with engine.state."""
        mods = [
            {"mod_uid": "mod_a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "mod_b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "mod_c", "title": "Mod C", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)
        engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=False)
        engine.start_bisection("test_game", candidate_ids=["mod_a", "mod_b", "mod_c"])

        serialized = engine.to_dict()
        restored = BisectorEngine.from_dict(serialized, manager=mgr)

        # Both strategy delegates must reference restored engine.state, NOT stale constructor state
        assert restored.state is restored._conflict_strategy.state
        assert restored.state is restored._prereq_strategy.state

    def test_state_setter_rebinds_strategy_delegates(self) -> None:
        """Verify assigning to engine.state rebinds delegates to new state object."""
        mgr = bisector_manager_mock([])
        engine = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=False)

        new_state = BisectorState(game_id="test_game", bisection_mode="conflict")
        engine.state = new_state

        assert engine.state is new_state
        assert engine._conflict_strategy.state is new_state
        assert engine._prereq_strategy.state is new_state

    def test_conflict_continuation_parity_between_uninterrupted_and_restored(self) -> None:
        """Verify answering outcome on restored engine advances active state identically."""
        mods = [
            {"mod_uid": "mod_a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "mod_b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "mod_c", "title": "Mod C", "is_enabled": True},
            {"mod_uid": "mod_d", "title": "Mod D", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)

        # 1. Uninterrupted engine
        engine_uninterrupted = BisectorEngine(manager=mgr, mode="conflict", auto_deploy=False)
        _ = engine_uninterrupted.start_bisection(
            "test_game", candidate_ids=["mod_a", "mod_b", "mod_c", "mod_d"]
        )

        # 2. Restored engine serialized at step 1
        data = engine_uninterrupted.to_dict()
        engine_restored = BisectorEngine.from_dict(data, manager=mgr)

        # Record identical outcome (crashed=True) on both engines
        step_u = engine_uninterrupted.record_outcome("test_game", crashed=True)
        step_r = engine_restored.record_outcome("test_game", crashed=True)

        assert step_r.step_number == step_u.step_number
        assert step_r.stage == step_u.stage
        assert step_r.deployed_mod_uids == step_u.deployed_mod_uids
        assert engine_restored.state.stage == engine_uninterrupted.state.stage
        assert len(engine_restored.state.history) == len(engine_uninterrupted.state.history)

    @pytest.mark.parametrize("has_cached_record", [False, True])
    def test_resumed_conflict_step_resolves_missing_mod_title(
        self, has_cached_record: bool
    ) -> None:
        game_id = "test_game"
        mods = [
            {"mod_uid": "mod_a", "title": "Cached title", "is_enabled": True},
            {"mod_uid": "mod_b", "title": "Resolved title", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)
        # Local inventory can omit a title even when it is available in the manager.
        mgr.get_local_mods.side_effect = None
        mgr.get_local_mods.return_value = [mods[0], {"mod_uid": "mod_b", "is_enabled": True}]
        engine = BisectorEngine(manager=mgr, mode="conflict")
        expected_entries = {"mod_a": "Cached title", "mod_b": "Resolved title"}
        initial_step = engine.start_bisection(game_id)
        assert dict(initial_step.deployed_mod_entries) == expected_entries
        mgr.get_mod_title.assert_called_once_with(game_id, "mod_b")

        saved_step = engine.to_dict()
        if not has_cached_record:
            saved_step["mod_metadata"] = {"mod_a": saved_step["mod_metadata"]["mod_a"]}

        mgr.get_mod_title.reset_mock()
        restored = BisectorEngine.from_dict(saved_step, manager=mgr)
        visible_step = restored.get_current_step_info(allow_disk_probe=False)
        assert dict(visible_step.deployed_mod_entries) == {
            **expected_entries,
            "mod_b": "Resolved title" if has_cached_record else "Mod mod_b",
        }
        mgr.get_mod_title.assert_not_called()

        step = restored.get_current_step_info()
        assert dict(step.deployed_mod_entries) == expected_entries
        assert dict(
            restored.get_current_step_info(allow_disk_probe=False).deployed_mod_entries
        ) == (expected_entries)
        assert dict(restored.get_current_step_info().deployed_mod_entries) == expected_entries
        assert restored.to_dict()["mod_metadata"] == saved_step["mod_metadata"]
        if has_cached_record:
            mgr.get_mod_title.assert_not_called()
        else:
            mgr.get_mod_title.assert_called_once_with(game_id, "mod_b")

    @pytest.mark.parametrize("stage", [BisectorStage.STAGE_ISOLATED_VERIFY, BisectorStage.COMPLETE])
    def test_culprit_step_respects_cached_title_only_mode(self, stage: BisectorStage) -> None:
        mgr = bisector_manager_mock([])
        mgr.get_mod_title.side_effect = None
        mgr.get_mod_title.return_value = "Culprit title"
        engine = BisectorEngine(manager=mgr)
        engine.stage = stage
        engine.culprit_mod_uid = "mod_a"

        assert engine.get_current_step_info().culprit_mod_title == "Mod mod_a"
        mgr.get_mod_title.assert_not_called()

        engine.game_id = "test_game"
        assert engine.get_current_step_info(allow_disk_probe=False).culprit_mod_title == "Mod mod_a"
        mgr.get_mod_title.assert_not_called()

        assert engine.get_current_step_info().culprit_mod_title == "Culprit title"
        assert (
            engine.get_current_step_info(allow_disk_probe=False).culprit_mod_title
            == "Culprit title"
        )
        mgr.get_mod_title.assert_called_once_with("test_game", "mod_a")

    def test_conflict_step_only_looks_up_a_missing_title_once(self) -> None:
        mgr = bisector_manager_mock([])
        engine = BisectorEngine(manager=mgr, mode="conflict")
        engine.game_id = "test_game"
        engine.stage = BisectorStage.STAGE_CONFLICT_MINIMIZE
        engine.current_test_group = {"mod_a"}
        engine.conflict_minimal_set = ["mod_a"]

        assert engine.get_current_step_info(allow_disk_probe=False).conflicting_mod_titles == [
            "Mod mod_a"
        ]
        mgr.get_mod_title.assert_not_called()
        assert engine.get_current_step_info().conflicting_mod_titles == ["Mod mod_a"]
        assert engine.get_current_step_info().deployed_mod_names == ["Mod mod_a"]
        mgr.get_mod_title.assert_called_once_with("test_game", "mod_a")

    def test_resolution_hook_wiring_on_resumed_engine(self) -> None:
        """Verify resolution_hook_fn is correctly passed and invoked on restored conflict engine."""
        mods = [
            {"mod_uid": "mod_a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "mod_b", "title": "Mod B", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)

        hook_calls: list[tuple[str, str, str, str]] = []

        def sample_hook(
            game_id: str, mod_a: str, mod_b: str, title_a: str
        ) -> list[ResolutionAction]:
            hook_calls.append((game_id, mod_a, mod_b, title_a))
            return [
                ResolutionAction(
                    action_type=ResolutionActionType.OPEN_URL,
                    label="Custom Conflict Guide",
                    url="https://example.com/conflict",
                )
            ]

        engine = BisectorEngine(
            manager=mgr, mode="conflict", auto_deploy=False, resolution_hook_fn=sample_hook
        )
        engine.start_bisection("test_game", candidate_ids=["mod_a", "mod_b"])

        serialized = engine.to_dict()
        restored = BisectorEngine.from_dict(serialized, manager=mgr, resolution_hook_fn=sample_hook)

        assert restored._conflict_strategy.resolution_hook_fn is sample_hook

        # Alternatively set resolution hook dynamically
        restored.set_resolution_hook_fn(sample_hook)
        assert restored._conflict_strategy.resolution_hook_fn is sample_hook

    def test_prerequisite_continuation_parity_between_uninterrupted_and_restored(self) -> None:
        """Verify prerequisite outcome on restored engine advances active state identically."""
        mods = [
            {"mod_uid": "mod_a", "title": "Mod A", "is_enabled": True},
            {"mod_uid": "mod_b", "title": "Mod B", "is_enabled": True},
            {"mod_uid": "mod_c", "title": "Mod C", "is_enabled": True},
            {"mod_uid": "mod_d", "title": "Mod D", "is_enabled": True},
        ]
        mgr = bisector_manager_mock(mods)

        # 1. Uninterrupted engine
        engine_uninterrupted = BisectorEngine(manager=mgr, auto_deploy=False)
        engine_uninterrupted.start_bisection("test_game")
        _ = engine_uninterrupted.start_prerequisite_bisection("test_game")

        # 2. Restored engine serialized during prerequisite bisection
        data = engine_uninterrupted.to_dict()
        engine_restored = BisectorEngine.from_dict(data, manager=mgr)

        # Record identical prerequisite outcome on both engines
        step_u = engine_uninterrupted.record_prerequisite_outcome("test_game", boots=False)
        step_r = engine_restored.record_prerequisite_outcome("test_game", boots=False)

        assert step_r.step_number == step_u.step_number
        assert step_r.stage == step_u.stage
        assert step_r.deployed_mod_uids == step_u.deployed_mod_uids
        assert engine_restored.state.stage == engine_uninterrupted.state.stage
        assert len(engine_restored.state.history) == len(engine_uninterrupted.state.history)


# ==============================================================================
# Game Switching Isolation & Per-Game Persistence
# ==============================================================================


class TestGameSwitchingIsolation:
    """Verify separate persistence records per game and immutable job contexts."""

    def test_per_game_session_persistence_isolation(self, tmp_path: Path) -> None:
        """Verify saving and clearing sessions for Game A does not affect Game B."""
        with patch.object(app_config, "config_dir", tmp_path):
            mgr = bisector_manager_mock([])
            sm_a = TroubleshootingSessionManager()
            sm_a.start_session("game_a", mgr, entry_step="step_entry_a")
            engine_a = BisectorEngine(manager=mgr, auto_deploy=False)
            engine_a.state.game_id = "game_a"

            sm_b = TroubleshootingSessionManager()
            sm_b.start_session("game_b", mgr, entry_step="step_entry_b")
            engine_b = BisectorEngine(manager=mgr, auto_deploy=False)
            engine_b.state.game_id = "game_b"

            # Save both sessions
            save_troubleshooting_session(sm_a, engine_a)
            save_troubleshooting_session(sm_b, engine_b)

            file_a = get_session_file_path("game_a")
            file_b = get_session_file_path("game_b")

            assert file_a.exists()
            assert file_b.exists()
            assert file_a.name == "troubleshooting_session_game_a.json"
            assert file_b.name == "troubleshooting_session_game_b.json"

            # Verify has_saved_troubleshooting_session checks distinct files
            assert has_saved_troubleshooting_session("game_a") is True
            assert has_saved_troubleshooting_session("game_b") is True

            # Clear session for game_a only
            clear_troubleshooting_session("game_a")
            assert not file_a.exists()
            assert file_b.exists()
            assert has_saved_troubleshooting_session("game_a") is False
            assert has_saved_troubleshooting_session("game_b") is True

            # Load game_b session data
            data_b = load_troubleshooting_session_data("game_b")
            assert data_b is not None
            assert data_b["session"]["game_id"] == "game_b"

    def test_legacy_session_fallback_compatibility(self, tmp_path: Path) -> None:
        """Verify load_troubleshooting_session_data falls back to troubleshooting_session.json."""
        with patch.object(app_config, "config_dir", tmp_path):
            legacy_file = tmp_path / "troubleshooting_session.json"
            legacy_data = {
                "version": 1,
                "game_id": "legacy_game",
                "session": {"game_id": "legacy_game", "entry_step": "step_legacy"},
                "bisector": {"stage": "stage_2_bisection"},
            }
            legacy_file.write_text(json.dumps(legacy_data))

            # Querying with a game_id when game-specific file does not exist falls back to legacy
            assert has_saved_troubleshooting_session("legacy_game") is True
            data = load_troubleshooting_session_data("legacy_game")
            assert data is not None
            assert data["session"]["game_id"] == "legacy_game"
