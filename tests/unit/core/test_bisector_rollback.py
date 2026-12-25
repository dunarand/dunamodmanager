"""Unit tests for bisection step rollback history stack and state recovery."""

from unittest.mock import MagicMock

from dunamodmanager.core.troubleshooting.bisector import (
    BisectionHistoryFrame,
    BisectorEngine,
    BisectorStage,
)


def test_history_frame_serialization() -> None:
    """Verify BisectionHistoryFrame to_dict and from_dict roundtrip."""
    frame = BisectionHistoryFrame(
        step_number=3,
        stage=BisectorStage.STAGE_2_BISECTION,
        candidates=["m1", "m2", "m3"],
        current_test_group={"m1", "m2"},
        testing_complement=False,
        complement_candidates=[],
        last_reproducing_step=2,
        last_reproducing_group=["m1", "m2", "m3", "m4"],
        deployed_mod_uids={"m1", "m2", "core"},
    )

    data = frame.to_dict()
    assert data["step_number"] == 3
    assert data["stage"] == "stage_2_bisection"
    assert data["last_reproducing_step"] == 2

    restored = BisectionHistoryFrame.from_dict(data)
    assert restored.step_number == 3
    assert restored.stage == BisectorStage.STAGE_2_BISECTION
    assert restored.candidates == ["m1", "m2", "m3"]
    assert restored.current_test_group == {"m1", "m2"}
    assert restored.last_reproducing_step == 2
    assert restored.last_reproducing_group == ["m1", "m2", "m3", "m4"]
    assert restored.deployed_mod_uids == {"m1", "m2", "core"}


def test_bisector_engine_step_rollback() -> None:
    """Verify record_outcome pushes frames and step_back recovers previous step state."""
    mock_mgr = MagicMock()
    mock_dep = MagicMock()
    mock_dep.resolve_dependencies.side_effect = lambda _gid, mids: (mids, set())

    engine = BisectorEngine(manager=mock_mgr, dependency_service=mock_dep, mode="culprit")
    engine.game_id = "test_game"
    engine.apply_deployment = MagicMock()  # type: ignore

    # Step 1 setup
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.step_number = 1
    engine.candidates = ["m1", "m2", "m3", "m4"]
    engine.current_test_group = {"m1", "m2"}
    engine.currently_deployed_ids = {"m1", "m2"}

    assert engine.can_step_back() is False

    # Record outcome: crashes!
    engine.record_outcome("test_game", crashed=True)

    # Now step 2 is active, but we have 1 frame in history
    assert engine.can_step_back() is True
    assert len(engine.history_frames) == 1
    assert engine.step_number == 2
    assert engine.candidates == ["m1", "m2"]

    # Now step back
    prev_step_info = engine.step_back("test_game")
    assert prev_step_info.step_number == 1

    # State restored back to step 1!
    assert engine.step_number == 1
    assert engine.stage == BisectorStage.STAGE_2_BISECTION
    assert engine.candidates == ["m1", "m2", "m3", "m4"]
    assert engine.current_test_group == {"m1", "m2"}
    assert engine.can_step_back() is False
    engine.apply_deployment.assert_called_with(
        "test_game", to_deploy_ids={"m1", "m2"}, live_enabled_ids=set()
    )


def test_bisector_engine_history_frames_persistence() -> None:
    """Verify history_frames are persisted in to_dict and restored via from_dict."""
    mock_mgr = MagicMock()
    mock_dep = MagicMock()
    mock_dep.resolve_dependencies.side_effect = lambda _gid, mids: (mids, set())

    engine = BisectorEngine(manager=mock_mgr, dependency_service=mock_dep, mode="culprit")
    engine.game_id = "test_game"
    engine.stage = BisectorStage.STAGE_2_BISECTION
    engine.step_number = 2
    engine.candidates = ["m1", "m2"]
    engine.current_test_group = {"m1"}
    engine.last_reproducing_step = 1
    engine.last_reproducing_group = ["m1", "m2"]

    engine.history_frames = [
        BisectionHistoryFrame(
            step_number=1,
            stage=BisectorStage.STAGE_2_BISECTION,
            candidates=["m1", "m2", "m3", "m4"],
            current_test_group={"m1", "m2"},
            testing_complement=False,
            complement_candidates=[],
            last_reproducing_step=None,
            last_reproducing_group=[],
            deployed_mod_uids={"m1", "m2"},
        )
    ]

    data = engine.to_dict()
    assert "history_frames" in data
    assert len(data["history_frames"]) == 1
    assert data["last_reproducing_step"] == 1
    assert data["last_reproducing_group"] == ["m1", "m2"]

    restored = BisectorEngine.from_dict(data, manager=mock_mgr, dependency_service=mock_dep)
    assert restored.can_step_back() is True
    assert len(restored.history_frames) == 1
    assert restored.history_frames[0].step_number == 1
    assert restored.last_reproducing_step == 1
    assert restored.last_reproducing_group == ["m1", "m2"]
