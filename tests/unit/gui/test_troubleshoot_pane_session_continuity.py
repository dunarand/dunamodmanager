"""GUI tests for TroubleshootingPane session continuity, game switching, and async dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import config as app_config
from dunamodmanager.core.troubleshooting.bisector import (
    BisectorEngine,
    BisectorStage,
    BisectorStepInfo,
)
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.models import StepResult
from dunamodmanager.core.troubleshooting.persistence import get_session_file_path
from dunamodmanager.core.troubleshooting.session import (
    ModSnapshot,
    ModSnapshotEntry,
    RestoreResult,
    TroubleshootingSessionManager,
)
from tests.async_helpers import BackgroundTaskQueue
from tests.bisector_helpers import bisector_manager_mock

pytestmark = pytest.mark.gui


class TestTroubleshootingPaneGameSwitchingIsolation:
    """Verify queued background jobs retain target game and discard stale results."""

    def test_immutable_job_closure_prevents_retargeting(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        ctx_a = TroubleshootingContext(game_id="game_a", manager=mock_mgr)
        engine_a = BisectorEngine(manager=mock_mgr, auto_deploy=False)
        engine_a.start_bisection("game_a", candidate_ids=["mod_1", "mod_2"])

        pane.active_game_id = "game_a"
        pane.context = ctx_a
        pane.bisector_engine = engine_a
        pane._operation_generation = 1

        executed_game_id = None
        executed_engine = None

        target_game_id = pane.context.game_id
        target_engine = pane.bisector_engine
        op_gen = getattr(pane, "_operation_generation", 0)

        def _worker() -> BisectorStepInfo:
            nonlocal executed_game_id, executed_engine
            executed_game_id = target_game_id
            executed_engine = target_engine
            return target_engine.record_outcome(target_game_id, crashed=False)

        pane.active_game_id = "game_b"
        ctx_b = TroubleshootingContext(game_id="game_b", manager=mock_mgr)
        pane.context = ctx_b
        pane.bisector_engine = BisectorEngine(manager=mock_mgr, auto_deploy=False)
        pane._operation_generation = 2

        result_step = _worker()
        assert executed_game_id == "game_a"
        assert executed_engine is engine_a

        presented = False

        def _on_done(step_info: BisectorStepInfo) -> None:
            nonlocal presented
            active_gid = getattr(pane, "active_game_id", None)
            if (
                getattr(pane, "_operation_generation", 0) != op_gen
                or (
                    active_gid is not None
                    and target_game_id is not None
                    and active_gid != target_game_id
                )
                or getattr(pane, "bisector_engine", None) is not target_engine
            ):
                return
            presented = True

        _on_done(result_step)
        assert presented is False
        pane.cleanup()

    def test_pane_resolves_active_game_switch_safely(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        pane.active_game_id = "game_a"
        pane.context = TroubleshootingContext(game_id="game_a", manager=mock_mgr)
        pane.bisector_engine = BisectorEngine(manager=mock_mgr, auto_deploy=False)
        pane.session_manager = TroubleshootingSessionManager()
        pane.session_manager.start_session("game_a", mock_mgr, entry_step="step_1")
        initial_gen = pane._operation_generation

        old_sm = pane.session_manager
        old_engine = pane.bisector_engine

        with (
            patch(
                "dunamodmanager.gui.views.troubleshooting_pane.save_troubleshooting_session"
            ) as mock_save,
            patch(
                "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
                side_effect=lambda task: task(),
            ),
        ):
            pane._resolve_active_game_switch("game_b")

            mock_save.assert_called_once_with(
                old_sm,
                old_engine,
                config_dir=app_config.config_dir,
                expected_revision=old_sm.persistence_revision,
            )
            assert pane.bisector_engine is None
            assert pane._operation_generation == initial_gen + 1

        pane.cleanup()

    def test_selecting_game_while_busy_queues_and_triggers_on_clear(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        pane.active_game_id = "game_a"
        pane._set_busy(True, "Simulated busy state")
        assert pane._is_busy is True
        assert pane._pending_game_switch is None

        pane._on_game_selected("game_b")
        assert pane._pending_game_switch == "game_b"
        assert pane.active_game_id == "game_a"

        with patch.object(pane, "load_for_active_game") as mock_load:
            with patch("gi.repository.GLib.idle_add", side_effect=lambda cb, *args: cb(*args)):
                pane._set_busy(False)
                assert pane._is_busy is False
                assert pane._pending_game_switch is None
                mock_load.assert_called_once_with("game_b", force=True)

        pane.cleanup()


class TestAsyncDispatchOffMainLoop:
    """Verify blocking snapshot, restore, and abort I/O runs in run_in_background."""

    def test_back_button_aborts_bisection_in_background(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        engine = BisectorEngine(manager=mock_mgr, auto_deploy=False)
        engine.state.stage = BisectorStage.STAGE_2_BISECTION
        pane.bisector_engine = engine
        pane.context = TroubleshootingContext(game_id="test_game", manager=mock_mgr)

        with patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg:
            pane._on_back_clicked()
            mock_bg.assert_called_once()
            assert callable(mock_bg.call_args[0][0])
            assert callable(mock_bg.call_args.kwargs.get("on_success"))
            assert callable(mock_bg.call_args.kwargs.get("on_error"))

        pane.cleanup()

    def test_revert_and_exit_dispatches_in_background(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        pane.active_game_id = "test_game"
        pane.context = TroubleshootingContext(game_id="test_game", manager=mock_mgr)
        pane.session_manager = TroubleshootingSessionManager()
        pane.session_manager.start_session("test_game", mock_mgr, entry_step="step_1")

        with patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg:
            pane._revert_and_exit()
            mock_bg.assert_called_once()
            assert callable(mock_bg.call_args[0][0])
            assert callable(mock_bg.call_args.kwargs.get("on_success"))
            assert callable(mock_bg.call_args.kwargs.get("on_error"))

        pane.cleanup()

    def test_start_conflict_bisection_engine_dispatches_in_background(self) -> None:
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)
        pane.context = TroubleshootingContext(game_id="test_game", manager=mock_mgr)
        pane.active_game_id = "test_game"

        with patch("dunamodmanager.gui.views.troubleshooting_pane.run_in_background") as mock_bg:
            pane._start_conflict_bisection_engine(candidate_ids=["mod_1", "mod_2"])
            mock_bg.assert_called_once()
            assert callable(mock_bg.call_args[0][0])
            assert callable(mock_bg.call_args.kwargs.get("on_success"))
            assert callable(mock_bg.call_args.kwargs.get("on_error"))

        pane.cleanup()

    def test_handle_step_result_resolution_dispatches_restore_and_retains_on_error(
        self, tmp_path: Path
    ) -> None:
        from dunamodmanager.gui.components.troubleshooting.resolution_step_view import (
            ResolutionStepView,
        )
        from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

        mock_window = MagicMock()
        mock_mgr = bisector_manager_mock([])
        pane = TroubleshootingPane(mock_window, mock_mgr)

        session = TroubleshootingSessionManager()
        session.game_id = "test_game"
        mod_uid = "b6cc3ced-c898-5804-8ee6-4221d2a23247"
        session.snapshot = ModSnapshot(
            game_id="test_game",
            mods={
                mod_uid: ModSnapshotEntry(
                    mod_uid=mod_uid,
                    title="Mod 1",
                    file_name="m1.zip",
                    is_enabled=True,
                    status="enabled",
                    enabled_files=[("Mod 1", "m1.zip")],
                )
            },
        )
        pane.session_manager = session
        pane.active_game_id = "test_game"
        pane.config = MagicMock()
        pane.context = TroubleshootingContext(
            game_id="test_game", manager=mock_mgr, session=session
        )

        res = StepResult.resolution(
            title="Diagnosis Complete",
            description="Culprit found",
            step_id="step_final",
        )

        queue = BackgroundTaskQueue()
        with patch(
            "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
            side_effect=queue,
        ):
            pane._handle_step_result("step_final", res)
            assert len(queue) == 1
            assert pane._is_busy is True

        job = queue.jobs[0]
        assert job.on_success is not None

        with patch.object(app_config, "config_dir", tmp_path):
            session_file = get_session_file_path("test_game")
            session_file.write_text('{"game_id": "test_game", "step": "step_final"}')
            assert session_file.exists()

            with patch.object(
                session,
                "restore_snapshot",
                return_value=RestoreResult(
                    restored_count=0, error_count=1, failed_items=[("mod_1", "error")]
                ),
            ):
                restore_result: Any = job.task()
                assert restore_result.error_count == 1
                assert session_file.exists()

            with patch.object(
                session,
                "restore_snapshot",
                return_value=RestoreResult(restored_count=1, error_count=0),
            ):
                restore_result = job.task()
                assert restore_result.error_count == 0
                assert not session_file.exists()

        job.on_success(restore_result)
        assert pane._is_busy is False
        assert isinstance(pane.step_container.get_first_child(), ResolutionStepView)
        assert pane.stack.get_visible_child_name() == "step"

        pane._operation_generation += 1
        while pane.step_container.get_first_child():
            pane.step_container.remove(pane.step_container.get_first_child())
        job.on_success(restore_result)
        assert pane.step_container.get_first_child() is None

        pane.cleanup()
