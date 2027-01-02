"""Troubleshooting navigation retains recovery until the loadout is restored."""

import errno
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
from dunamodmanager.core.troubleshooting.models import ResolutionAction
from dunamodmanager.core.troubleshooting.persistence import (
    get_session_file_path,
    has_saved_troubleshooting_session,
    load_troubleshooting_session_data,
    save_troubleshooting_session,
)
from dunamodmanager.core.troubleshooting.session import (
    ModSnapshot,
    ModSnapshotEntry,
    TroubleshootingSessionManager,
)
from dunamodmanager.gui.views.troubleshooting_pane import TroubleshootingPane

MOD_A = "00000000-0000-4000-8000-000000000001"
MOD_B = "00000000-0000-4000-8000-000000000002"


class LoadoutManager:
    """Expose batch outcomes and the resulting enabled loadout."""

    def __init__(self) -> None:
        self.enabled: set[str] = set()
        self.fail_enable = False

    def get_local_mods(self, game_id: str) -> list[dict[str, Any]]:
        return [
            {
                "mod_uid": uid,
                "title": "Test Mod",
                "file_name": f"{uid}.zip",
                "is_enabled": uid in self.enabled,
            }
            for uid in (MOD_A, MOD_B)
        ]

    def enable_mods_batch(self, game_id: str, items: list[Any], **kwargs: Any) -> BatchResult:
        if self.fail_enable:
            return BatchResult([], [(item, PermissionError("EACCES")) for item in items])
        self.enabled.update(item[0] for item in items)
        return BatchResult(items, [])

    def disable_mods_batch(self, game_id: str, items: list[Any], **kwargs: Any) -> BatchResult:
        self.enabled.difference_update(item[0] for item in items)
        return BatchResult(items, [])

    def disable_mod(self, game_id: str, mod_uid: str, title: str, file_name: str) -> None:
        self.enabled.discard(mod_uid)


@pytest.fixture(autouse=True)
def synchronous_background_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as exc:
            if on_error is None:
                raise
            on_error(exc)
        else:
            if on_success is not None:
                on_success(result)

    monkeypatch.setattr("dunamodmanager.gui.views.troubleshooting_pane.run_in_background", dispatch)


def _controller(*, snapshot_ids: set[str] | None = None) -> SimpleNamespace:
    manager = LoadoutManager()
    engine = BisectorEngine(manager=manager)
    engine.game_id = "test_game"
    engine.initial_active_ids = {MOD_B}
    engine.currently_deployed_ids = set()
    engine.mod_metadata = {uid: (uid, "Test Mod", f"{uid}.zip") for uid in (MOD_A, MOD_B)}
    engine.stage = BisectorStage.COMPLETE
    session = TroubleshootingSessionManager()
    session.game_id = "test_game"
    session.is_active = True
    if snapshot_ids is not None:
        session.snapshot = ModSnapshot(
            "test_game",
            mods={
                uid: ModSnapshotEntry(uid, "Test Mod", f"{uid}.zip", True, "Enabled")
                for uid in snapshot_ids
            },
        )
    pane = SimpleNamespace(
        active_game_id="test_game",
        context=SimpleNamespace(game_id="test_game"),
        config=None,
        bisector_engine=engine,
        session_manager=session,
        manager=manager,
        _operation_generation=0,
        _destroyed=False,
        _owned_sources=set(),
        _pending_game_switch=None,
        _current_step_info=SimpleNamespace(is_terminal=True),
        _unsub_game_selected=None,
        _set_busy=MagicMock(),
        _hide_banner=MagicMock(),
        _show_toast=MagicMock(),
        _update_revert_button=MagicMock(),
        _pop_and_navigate_back=MagicMock(),
        _return_to_mod_list=MagicMock(),
        _open_game_log_parser=MagicMock(),
        load_for_active_game=MagicMock(),
    )
    for method in (
        "_restore_before_navigation",
        "_revert_and_exit",
        "_exit_without_revert",
        "reset_view_state",
    ):
        setattr(pane, method, MethodType(getattr(TroubleshootingPane, method), pane))
    return pane


@pytest.mark.parametrize(
    "exit_action", ["cleanup", "game_switch", "reset_view_state", "parse_logs"]
)
@pytest.mark.parametrize("with_snapshot", [True, False])
def test_pending_complete_recovery_survives_lifecycle_exit(
    exit_action: str, with_snapshot: bool
) -> None:
    pane = _controller(snapshot_ids={MOD_A, MOD_B} if with_snapshot else None)
    original_session = pane.session_manager
    original_session.state["restore_pending"] = True
    assert not get_session_file_path("test_game").exists()

    if exit_action == "cleanup":
        TroubleshootingPane.cleanup(pane)
    elif exit_action == "game_switch":
        TroubleshootingPane._resolve_active_game_switch(pane, "other_test_game")
    elif exit_action == "reset_view_state":
        pane.reset_view_state()
    else:
        TroubleshootingPane._execute_resolution_action(pane, ResolutionAction.parse_logs())
        pane._open_game_log_parser.assert_called_once()

    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["state"]["restore_pending"] is True
    assert saved["bisector"]["initial_active_ids"] == [MOD_B]
    if with_snapshot:
        assert set(saved["session"]["snapshot"]["mods"]) == {MOD_A, MOD_B}
        assert original_session.snapshot is not None
    else:
        assert saved["session"]["snapshot"] is None
    assert pane.manager.enabled == set()
    assert has_saved_troubleshooting_session("test_game")


@pytest.mark.parametrize("with_engine", [True, False])
def test_pending_recovery_is_discoverable_with_complete_or_missing_engine(
    with_engine: bool,
) -> None:
    pane = _controller(snapshot_ids={MOD_A})
    pane.session_manager.state["restore_pending"] = True
    save_troubleshooting_session(
        pane.session_manager, pane.bisector_engine if with_engine else None
    )

    assert has_saved_troubleshooting_session("test_game")
    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["snapshot"]["mods"][MOD_A]["is_enabled"]


@pytest.mark.parametrize("navigation", ["reset", "back"])
def test_navigation_restores_full_snapshot_before_discarding_bisector_baseline(
    monkeypatch: pytest.MonkeyPatch, navigation: str
) -> None:
    from gi.repository import Adw

    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    original_session = pane.session_manager
    assert pane.bisector_engine.initial_active_ids == {MOD_B}
    save_troubleshooting_session(original_session, pane.bisector_engine)

    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: shown_alerts.append(dlg)
    )

    handler = (
        TroubleshootingPane._on_reset_clicked
        if navigation == "reset"
        else TroubleshootingPane._on_back_clicked
    )
    handler(pane)
    if navigation == "reset":
        assert len(shown_alerts) == 1
        assert shown_alerts[0].get_default_response() == "cancel"
        assert shown_alerts[0].get_close_response() == "cancel"
        shown_alerts[0].emit("response", "abort")

    assert pane.manager.enabled == {MOD_A, MOD_B}
    assert pane.bisector_engine is None
    assert not get_session_file_path("test_game").exists()
    assert not has_saved_troubleshooting_session("test_game")
    if navigation == "reset":
        assert original_session.snapshot is None
        pane.load_for_active_game.assert_called_once_with("test_game", force=True)
    else:
        pane._pop_and_navigate_back.assert_called_once()


@pytest.mark.parametrize("failure", ["partial", "exception", "success"])
def test_engine_only_header_exit_keeps_recovery_until_successful_retry(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    pane = _controller()
    engine = pane.bisector_engine
    session = pane.session_manager
    original_abort = engine.abort_bisection
    if failure == "partial":
        pane.manager.fail_enable = True
    elif failure == "exception":
        monkeypatch.setattr(engine, "abort_bisection", MagicMock(side_effect=OSError("ENOSPC")))

    TroubleshootingPane._on_revert_clicked(pane)

    if failure != "success":
        assert pane.manager.enabled == set()
        assert pane.bisector_engine is engine
        assert pane.session_manager is session
        assert session.is_active
        assert has_saved_troubleshooting_session("test_game")
        saved = load_troubleshooting_session_data("test_game")
        assert saved is not None
        assert saved["session"]["snapshot"] is None
        assert saved["session"]["state"]["restore_pending"] is True
        assert saved["bisector"]["initial_active_ids"] == [MOD_B]
        pane._return_to_mod_list.assert_not_called()

        pane.manager.fail_enable = False
        monkeypatch.setattr(engine, "abort_bisection", original_abort)
        TroubleshootingPane._on_revert_clicked(pane)

    assert pane.manager.enabled == {MOD_B}
    assert pane.bisector_engine is None
    assert not get_session_file_path("test_game").exists()
    assert not has_saved_troubleshooting_session("test_game")
    pane._return_to_mod_list.assert_called_once()


@pytest.mark.parametrize("navigation", ["reset", "revert"])
def test_cleanup_before_restore_worker_starts_keeps_failed_recovery(
    monkeypatch: pytest.MonkeyPatch, navigation: str
) -> None:
    queued = []

    def dispatch(task, on_success=None, on_error=None):
        queued.append((task, on_success, on_error))

    monkeypatch.setattr("dunamodmanager.gui.views.troubleshooting_pane.run_in_background", dispatch)
    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    pane.manager.fail_enable = True
    save_troubleshooting_session(pane.session_manager, pane.bisector_engine)
    handler = (
        TroubleshootingPane._on_reset_clicked
        if navigation == "reset"
        else TroubleshootingPane._on_revert_clicked
    )

    from gi.repository import Adw

    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: shown_alerts.append(dlg)
    )

    handler(pane)
    if navigation == "reset":
        assert len(shown_alerts) == 1
        shown_alerts[0].emit("response", "abort")
    assert pane.session_manager.state["restore_pending"] is True
    TroubleshootingPane.cleanup(pane)

    assert has_saved_troubleshooting_session("test_game")

    # Shutdown saves recovery before the queued restoration starts.
    while queued:
        task, on_success, on_error = queued.pop(0)
        try:
            result = task()
        except Exception as exc:
            if on_error is None:
                raise
            on_error(exc)
        else:
            if on_success is not None:
                on_success(result)

    assert pane.manager.enabled == set()
    assert pane.session_manager.snapshot is not None
    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["state"]["restore_pending"] is True
    assert set(saved["session"]["snapshot"]["mods"]) == {MOD_A, MOD_B}
    assert has_saved_troubleshooting_session("test_game")


def test_successful_resolution_does_not_leave_a_snapshot_that_reverts_the_fix() -> None:
    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    pane.manager.enabled = {MOD_A, MOD_B}
    pane.engine = TroubleshootingEngine()
    pane.context = TroubleshootingContext(
        game_id="test_game", manager=pane.manager, session=pane.session_manager
    )
    save_troubleshooting_session(pane.session_manager, pane.bisector_engine)

    TroubleshootingPane._execute_resolution_action(pane, ResolutionAction.disable_mod(MOD_B))

    assert pane.manager.enabled == {MOD_A}
    pane._return_to_mod_list.assert_called_once_with(target_mod_uid=MOD_B)
    assert load_troubleshooting_session_data("test_game") is None


@pytest.mark.parametrize("navigation", ["reset", "back", "revert"])
def test_shutdown_checkpoint_is_removed_after_successful_restoration(monkeypatch, navigation):
    queued = []

    def dispatch(task, on_success=None, on_error=None):
        queued.append((task, on_success, on_error))

    monkeypatch.setattr("dunamodmanager.gui.views.troubleshooting_pane.run_in_background", dispatch)
    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    session, engine = pane.session_manager, pane.bisector_engine
    save_troubleshooting_session(session, engine)
    if navigation == "revert":
        pane._revert_and_exit()
    else:
        pane._restore_before_navigation(reset=navigation == "reset")
    TroubleshootingPane.cleanup(pane)

    task, on_success, _ = queued.pop(0)
    result = task()
    assert pane.manager.enabled == {MOD_A, MOD_B}
    assert load_troubleshooting_session_data("test_game") is None
    assert not queued
    on_success(result)
    assert not has_saved_troubleshooting_session("test_game")


@pytest.mark.parametrize("failure", [False, True])
def test_startup_restore_handles_engine_only_recovery_without_clearing_other_games(
    monkeypatch, failure
):
    from dunamodmanager.gui.main_window import MainWindow

    pane = _controller()
    pane.manager.fail_enable = failure
    pane.session_manager.state["restore_pending"] = True
    save_troubleshooting_session(pane.session_manager, pane.bisector_engine)
    other = TroubleshootingSessionManager()
    other.game_id = "other_test_game"
    other.is_active = True
    other.state["restore_pending"] = True
    save_troubleshooting_session(other)
    # Select the first game's recovery in the startup prompt.
    save_troubleshooting_session(pane.session_manager, pane.bisector_engine)
    dialog = MagicMock()
    monkeypatch.setattr("dunamodmanager.gui.main_window.Adw.AlertDialog", lambda **kw: dialog)
    monkeypatch.setattr(
        "dunamodmanager.gui.main_window.run_in_background",
        lambda task, on_success=None, on_error=None: on_success(task()),
    )
    window = SimpleNamespace(
        manager=pane.manager,
        show_toast=MagicMock(),
        refresh_mods=MagicMock(),
        get_mounted_pane=lambda _name: None,
    )

    MainWindow._check_interrupted_troubleshooting_session(window)
    callback = dialog.connect.call_args.args[1]
    callback(dialog, "restore")

    assert pane.manager.enabled == (set() if failure else {MOD_B})
    assert has_saved_troubleshooting_session("test_game") is failure
    assert has_saved_troubleshooting_session("other_test_game")


def test_reset_during_active_bisection_cancels_without_aborting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gi.repository import Adw

    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    engine = pane.bisector_engine
    session = pane.session_manager
    session.state["restore_pending"] = True
    save_troubleshooting_session(session, engine)
    assert has_saved_troubleshooting_session("test_game")

    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: shown_alerts.append(dlg)
    )

    TroubleshootingPane._on_reset_clicked(pane)
    assert len(shown_alerts) == 1
    alert = shown_alerts[0]
    assert alert.get_default_response() == "cancel"
    assert alert.get_close_response() == "cancel"
    assert alert.get_response_appearance("abort") == Adw.ResponseAppearance.DESTRUCTIVE

    alert.emit("response", "cancel")
    assert pane.bisector_engine is engine
    assert session.snapshot is not None
    assert has_saved_troubleshooting_session("test_game")
    pane.load_for_active_game.assert_not_called()


def test_terminal_restoration_persists_pending_recovery_before_mutating_loadout(monkeypatch):
    pane = _controller(snapshot_ids={MOD_A, MOD_B})
    pane.progress_bar = MagicMock()
    pane._render_terminal_step = MagicMock()
    pane.manager.fail_enable = True
    session = pane.session_manager
    restore = session.restore_snapshot

    def restore_after_durable_marker(manager):
        saved = load_troubleshooting_session_data("test_game")
        assert saved is not None
        assert saved["session"]["state"]["restore_pending"] is True
        return restore(manager)

    monkeypatch.setattr(session, "restore_snapshot", restore_after_durable_marker)
    TroubleshootingPane._present_bisector_step(pane, SimpleNamespace(is_terminal=True))

    assert pane.manager.enabled == set()
    assert has_saved_troubleshooting_session("test_game")


@pytest.fixture
def pane_and_loadout():
    manager = LoadoutManager()
    manager.enabled = {MOD_A, MOD_B}
    pane = TroubleshootingPane(SimpleNamespace(), manager)
    pane.load_for_active_game("test_game")
    yield pane, manager
    pane.cleanup()


def _advance_to_applied_culprit_control(pane, manager):
    pane._on_apply_bisector_step()
    assert manager.enabled == {MOD_A}
    pane._on_bisector_outcome(crashed=True)
    assert pane.bisector_engine.stage == BisectorStage.STAGE_ISOLATED_VERIFY
    pane._on_apply_bisector_step()
    assert manager.enabled == {MOD_A}
    pane._on_bisector_outcome(crashed=True)
    assert pane.bisector_engine.stage == BisectorStage.STAGE_ISOLATED_CONTROL
    pane._on_apply_bisector_step()
    assert manager.enabled == set()


@pytest.mark.parametrize("legacy_file", [False, True])
def test_revisiting_completed_bisection_preserves_later_mod_edits(
    pane_and_loadout, legacy_file: bool
) -> None:
    pane, manager = pane_and_loadout
    pane._on_skip_to_bisection(initial_conflict_check=False)
    engine = pane.bisector_engine
    assert engine is not None
    assert pane.session_manager.snapshot is not None
    baseline = pane.session_manager
    _advance_to_applied_culprit_control(pane, manager)
    pane._on_bisector_outcome(crashed=False)

    assert engine.stage == BisectorStage.COMPLETE
    assert manager.enabled == {MOD_A, MOD_B}
    assert load_troubleshooting_session_data("test_game") is None

    if legacy_file:
        baseline.capture_session_snapshot(manager)
        save_troubleshooting_session(baseline, engine)
        primary = get_session_file_path("test_game")
        primary.rename(get_session_file_path())
    pane.reset_view_state()
    manager.enabled = {MOD_A}

    pane.load_for_active_game("test_game")
    assert pane.bisector_engine is None
    assert manager.enabled == {MOD_A}
    assert not pane._is_initializing
    assert not pane.busy_revealer.get_reveal_child()

    pane.resume_saved_session()
    assert manager.enabled == {MOD_A}
    assert not pane._is_initializing


def test_terminal_deployment_failure_keeps_recovery_and_reports_error(pane_and_loadout):
    pane, manager = pane_and_loadout
    pane._on_skip_to_bisection(initial_conflict_check=False)
    _advance_to_applied_culprit_control(pane, manager)
    engine = pane.bisector_engine
    assert engine is not None
    manager.fail_enable = True
    pane._show_toast = MagicMock()

    pane._on_bisector_outcome(crashed=False)

    assert engine.stage != BisectorStage.COMPLETE
    assert manager.enabled == set()
    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["state"]["restore_pending"]
    pane._show_toast.assert_called_once()
    assert pane._show_toast.call_args.args[0] != translate(
        "ui.troubleshooting.toasts.restored_success"
    )
    assert not pane.busy_revealer.get_reveal_child()


@pytest.mark.parametrize("dismissal", ["parse_logs", "header"])
def test_dismissal_clears_completed_checkpoint_without_restoring(pane_and_loadout, dismissal):
    pane, manager = pane_and_loadout
    session = pane.session_manager
    session.capture_session_snapshot(manager)
    engine = BisectorEngine(manager)
    engine.game_id = "test_game"
    engine.stage = BisectorStage.COMPLETE
    save_troubleshooting_session(session, engine)
    assert get_session_file_path("test_game").exists()
    session.snapshot = None
    manager.enabled = {MOD_A}

    if dismissal == "parse_logs":
        pane._execute_resolution_action(ResolutionAction.parse_logs())
    else:
        pane._on_revert_clicked()

    assert load_troubleshooting_session_data("test_game") is None
    assert manager.enabled == {MOD_A}


def test_skip_deployment_interruption_recovers_original_loadout(pane_and_loadout, monkeypatch):
    pane, manager = pane_and_loadout
    monkeypatch.setattr(
        pane.engine, "create_bisector", lambda *_a, **_kw: BisectorEngine(manager, auto_deploy=True)
    )

    class InterruptedDeployment(BaseException):
        pass

    disable = manager.disable_mods_batch

    def interrupt_after_unlink(game_id, items, **kwargs):
        disable(game_id, items, **kwargs)
        raise InterruptedDeployment

    with monkeypatch.context() as fault:
        fault.setattr(manager, "disable_mods_batch", interrupt_after_unlink)
        with pytest.raises(InterruptedDeployment):
            pane._on_skip_to_bisection(initial_conflict_check=False)

    assert len(manager.enabled) == 1
    saved = load_troubleshooting_session_data("test_game")
    assert saved is not None
    assert saved["session"]["state"]["restore_pending"] is True
    assert set(saved["session"]["snapshot"]["mods"]) == {MOD_A, MOD_B}
    assert all(mod["is_enabled"] for mod in saved["session"]["snapshot"]["mods"].values())

    # The scan can retain the pre-batch status after an interrupted physical unlink.
    stale_rows = [{**row, "is_enabled": True} for row in manager.get_local_mods("test_game")]
    monkeypatch.setattr(manager, "get_local_mods", lambda _: stale_rows)
    restarted = TroubleshootingPane(SimpleNamespace(), manager)
    try:
        restarted.load_for_active_game("test_game")
        assert manager.enabled == {MOD_A, MOD_B}
        assert load_troubleshooting_session_data("test_game") is None
        assert not restarted._is_initializing
        assert not restarted.busy_revealer.get_reveal_child()
    finally:
        restarted.cleanup()
        # The interrupted pane models a dead process and must never publish state again.
        pane.session_manager = TroubleshootingSessionManager()
        pane.bisector_engine = None


@pytest.mark.parametrize("failure_errno", [errno.ENOSPC, errno.EACCES])
def test_save_failure_before_apply_leaves_loadout_untouched(
    pane_and_loadout, monkeypatch, failure_errno
):
    pane, manager = pane_and_loadout
    pane._on_skip_to_bisection(initial_conflict_check=False)
    saved_before_apply = get_session_file_path("test_game").read_bytes()
    assert pane.bisector_engine is not None
    assert pane.bisector_engine.current_test_group != manager.enabled

    def fail_save(*_args, **_kwargs):
        raise OSError(failure_errno, "Checkpoint unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(
            "dunamodmanager.core.troubleshooting.persistence.atomic_write_json", fail_save
        )
        pane._on_apply_bisector_step()

        assert get_session_file_path("test_game").read_bytes() == saved_before_apply
        assert manager.enabled == {MOD_A, MOD_B}
        assert not pane.bisector_engine.is_step_deployed
        assert not pane.busy_revealer.get_reveal_child()

    pane._on_apply_bisector_step()
    assert manager.enabled == pane.bisector_engine.current_test_group
    saved_after_apply = load_troubleshooting_session_data("test_game")
    assert saved_after_apply is not None
    assert saved_after_apply["bisector"]["is_step_deployed"] is True
    assert not saved_after_apply["session"]["state"].get("restore_pending")


@pytest.mark.parametrize("entry", ["skip", "vanilla", "conflict"])
def test_failed_baseline_capture_blocks_bisection_start(pane_and_loadout, monkeypatch, entry):
    pane, manager = pane_and_loadout

    def fail_capture(_game_id):
        raise PermissionError("Cannot read original loadout")

    factory = MagicMock(side_effect=lambda *_a, **_kw: BisectorEngine(manager, auto_deploy=True))
    monkeypatch.setattr(manager, "get_local_mods", fail_capture)
    monkeypatch.setattr(pane.engine, "create_bisector", factory)

    if entry == "skip":
        pane._on_skip_to_bisection(initial_conflict_check=False)
    elif entry == "vanilla":
        pane._begin_stage_0_vanilla()
    else:
        pane._start_conflict_bisection_engine()

    assert manager.enabled == {MOD_A, MOD_B}
    assert pane.session_manager.snapshot is None
    assert not get_session_file_path("test_game").exists()
    assert not pane.busy_revealer.get_reveal_child()


def test_resume_without_checkpoint_releases_initialization(pane_and_loadout):
    pane, manager = pane_and_loadout
    pane.resume_saved_session()
    assert not pane._is_initializing
    pane.load_for_active_game("test_game")
    assert pane.context is not None
    assert pane.stack.get_visible_child_name() == "step"
    assert manager.enabled == {MOD_A, MOD_B}


def test_stale_preflight_completion_and_reset_release_header_and_overlay(
    pane_and_loadout, monkeypatch
):
    pane, _ = pane_and_loadout
    queued = []
    pane.session_manager.push_step("test_step")
    monkeypatch.setattr(
        "dunamodmanager.gui.views.troubleshooting_pane.run_in_background",
        lambda task, on_success=None, on_error=None: queued.append((task, on_success, on_error)),
    )
    pane._run_preflights()
    assert pane.busy_revealer.get_reveal_child()
    assert not any(
        button.get_sensitive() for button in (pane.btn_back, pane.btn_reset, pane.btn_revert)
    )

    pane._operation_generation += 1
    _, on_success, _ = queued.pop()
    on_success([])
    assert not pane.busy_revealer.get_reveal_child()
    assert all(
        button.get_sensitive() for button in (pane.btn_back, pane.btn_reset, pane.btn_revert)
    )

    pane._run_preflights()
    assert pane.busy_revealer.get_reveal_child()
    pane.reset_view_state()
    assert not pane.busy_revealer.get_reveal_child()
    assert pane.btn_reset.get_sensitive()
    assert pane.btn_revert.get_sensitive()
    _, on_success, _ = queued.pop()
    on_success([])
    assert pane.stack.get_visible_child_name() == "empty"
