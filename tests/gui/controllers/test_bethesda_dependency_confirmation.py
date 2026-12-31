"""Bethesda warning decisions happen after the deployment worker settles."""

import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.plugins.base import BaseGamePlugin  # noqa: E402
from dunamodmanager.core.plugins.models import DeployOrderConfig  # noqa: E402
from dunamodmanager.core.services.batch_mod_service import BatchResult  # noqa: E402
from dunamodmanager.core.services.bethesda.models import LoadOrderValidationReport  # noqa: E402
from dunamodmanager.gui.controllers.mod_actions import ModActionsController, lifecycle  # noqa: E402
from dunamodmanager.gui.utils.bethesda_confirmation import (  # noqa: E402
    BethesdaDependencyConfirmation,
    BethesdaDependencyConfirmationError,
)
from tests.integration.services.batch_helpers import build_batch_manager_env  # noqa: E402


@pytest.fixture
def batch_manager_env(tmp_path, monkeypatch, request):
    return build_batch_manager_env(tmp_path, monkeypatch, request)


def _report():
    return LoadOrderValidationReport(
        missing_masters={"Child<&>.esp": ["Absent.esm"]},
        disabled_masters={"Second.esp": ["Disabled.esm"]},
        out_of_order_masters={"Patch.esp": ["Parent.esm"]},
    )


@pytest.mark.parametrize(
    ("policy", "response", "accepted"),
    [
        ("warn", "proceed", True),
        ("warn", "cancel", False),
        ("strict", "cancel", False),
        ("strict", "proceed", False),
    ],
)
def test_warning_uses_plain_text_and_worker_finishes_before_user_decides(
    monkeypatch, policy, response, accepted
):
    parent = Gtk.Window()
    dialogs = []
    main_thread = threading.get_ident()

    def present(dialog, _parent):
        assert threading.get_ident() == main_thread
        dialogs.append(dialog)

    monkeypatch.setattr(Adw.AlertDialog, "present", present)
    request = BethesdaDependencyConfirmation(parent, lambda: True, threading.Event(), policy)
    proceed, cancel = Mock(), Mock()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(request.confirm, _report())
            with pytest.raises(BethesdaDependencyConfirmationError) as error:
                result.result(timeout=5)
            # No worker remains blocked on a UI response.
            assert pool.submit(lambda: True).result(timeout=5)
            request.present(error.value.report, proceed, cancel)
            dialog = dialogs[0]
            assert not dialog.get_body_use_markup()
            assert "Child<&>.esp" in dialog.get_body() and "Parent.esm" in dialog.get_body()
            assert dialog.get_default_response() == "cancel"
            assert dialog.has_response("proceed") == (policy == "warn")
            dialog.emit("response", response)
            assert proceed.called is accepted and cancel.called is not accepted
            if accepted:
                assert pool.submit(request.confirm, _report()).result(timeout=5)
    finally:
        request.dispose()
        parent.destroy()


@pytest.mark.parametrize(
    "how", ["cleanup", "cancel_token", "stale_response", "stale_before", "dialog_failure", "off"]
)
def test_pending_warning_handles_cancellation_stale_context_and_off_policy(monkeypatch, how):
    parent = Gtk.Window()
    dialogs = []
    current = [how != "stale_before"]
    token = threading.Event()
    request = BethesdaDependencyConfirmation(
        parent, lambda: current[0], token, "off" if how == "off" else "warn"
    )
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog))
    proceed, cancel = Mock(), Mock()
    if how == "dialog_failure":
        monkeypatch.setattr(
            Adw.AlertDialog, "new", Mock(side_effect=RuntimeError("dialog unavailable"))
        )
    try:
        if how == "off":
            assert request.confirm(_report())
            assert dialogs == []
            return
        if how == "cancel_token":
            token.set()
        request.present(_report(), proceed, cancel)
        if how == "cleanup":
            controller = SimpleNamespace(_bethesda_confirmations={request})
            ModActionsController.cleanup(controller)
        elif how == "stale_response":
            current[0] = False
            dialogs[0].emit("response", "proceed")
        cancel.assert_called_once()
        proceed.assert_not_called()
        with pytest.raises(CancelledError):
            request.confirm(_report())
        request.cancel()
        cancel.assert_called_once()
    finally:
        request.dispose()
        parent.destroy()


def test_changed_requirements_need_new_approval_but_resolved_issues_do_not(monkeypatch):
    parent = Gtk.Window()
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog))
    request = BethesdaDependencyConfirmation(parent, lambda: True, threading.Event(), "warn")
    try:
        report = _report()
        request.present(report, Mock(), Mock())
        dialogs[0].emit("response", "proceed")
        assert request.confirm(LoadOrderValidationReport(missing_masters=report.missing_masters))
        changed = LoadOrderValidationReport(missing_masters={"Child<&>.esp": ["New.esm"]})
        with pytest.raises(BethesdaDependencyConfirmationError):
            request.confirm(changed)
    finally:
        request.dispose()
        parent.destroy()


def _controller(monkeypatch, bethesda, declined=False):
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deploy_order=DeployOrderConfig(
            enabled=True, strategy="plugins_txt" if bethesda else "prefix_rename"
        ),
    )
    monkeypatch.setattr(lifecycle.plugin_registry, "get_plugin", lambda _game: plugin)
    item = SimpleNamespace(mod_uid="00000000-0000-4000-8000-000000000123", title="Sample")
    manager = SimpleNamespace(enable_mods_batch=Mock(return_value=BatchResult(successful=[item])))
    if declined:
        manager.enable_mods_batch.side_effect = CancelledError()
    window = SimpleNamespace(
        is_viewing_inactive_profile=False,
        start_batch_task=Mock(),
        finish_batch_task=Mock(),
        _refresh_items_batch=Mock(),
        _check_dependencies_and_proceed=lambda game, items, proceed: proceed(),
    )
    controller = lifecycle.LifecycleActionsMixin()
    controller.window = window
    controller.manager = manager
    for method in (
        "_begin_busy",
        "_end_busy",
        "show_toast",
        "schedule_collision_check",
        "_check_proton_overrides_after_enable",
    ):
        monkeypatch.setattr(controller, method, Mock())
    monkeypatch.setattr(controller, "_lifecycle_context_current", lambda _game: True)
    monkeypatch.setattr(config, "dependency_check_on_deploy", "warn")
    tasks = []
    monkeypatch.setattr(
        lifecycle,
        "run_in_background",
        lambda task, success, error, **kwargs: tasks.append((task, success, error)),
    )
    return controller, manager, window, item, tasks


@pytest.mark.parametrize(("bethesda", "declined"), [(False, False), (True, False), (True, True)])
def test_enable_only_supplies_confirmation_for_bethesda_and_cancels_without_failure_toast(
    monkeypatch, bethesda, declined
):
    controller, manager, window, item, tasks = _controller(monkeypatch, bethesda, declined)
    confirmation = Mock()
    factory = Mock(return_value=confirmation)
    monkeypatch.setattr(lifecycle, "BethesdaDependencyConfirmation", factory)
    controller._do_enable_items("test_game", [item])
    task, success, _ = tasks[0]
    success(task())
    supplied = manager.enable_mods_batch.call_args.kwargs
    assert ("confirm_bethesda_dependencies" in supplied) == bethesda
    if bethesda:
        assert supplied["confirm_bethesda_dependencies"] == confirmation.confirm
        confirmation.dispose.assert_called_once()
        assert not controller._bethesda_confirmations
    else:
        factory.assert_not_called()
    if declined:
        controller.show_toast.assert_not_called()
        window._refresh_items_batch.assert_not_called()
        assert supplied["cancel_token"].is_set()
    else:
        window._refresh_items_batch.assert_called_once()
        controller.show_toast.assert_called_once()


@pytest.mark.parametrize("response", ["proceed", "cancel"])
def test_enable_retries_only_after_warning_is_accepted(monkeypatch, response):
    controller, manager, window, item, tasks = _controller(monkeypatch, True)
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog))

    def enable(_game, items, **kwargs):
        kwargs["confirm_bethesda_dependencies"](_report())
        return BatchResult(successful=items)

    manager.enable_mods_batch.side_effect = enable
    controller._do_enable_items("test_game", [item])
    task, success, _ = tasks[0]
    success(task())
    assert len(tasks) == 1 and manager.enable_mods_batch.call_count == 1
    window._refresh_items_batch.assert_not_called()
    controller.show_toast.assert_not_called()
    dialogs[0].emit("response", response)
    if response == "proceed":
        assert len(tasks) == 2
        task, success, _ = tasks[1]
        success(task())
        assert manager.enable_mods_batch.call_count == 2
        window._refresh_items_batch.assert_called_once()
        controller.show_toast.assert_called_once()
    else:
        assert len(tasks) == 1
        window.finish_batch_task.assert_called_once()
        controller.show_toast.assert_not_called()
    assert not controller._bethesda_confirmations


def test_warning_releases_database_and_files_before_dialog_then_retries(
    monkeypatch, batch_manager_env, caplog
):
    from dunamodmanager.core.models.enums import ModStatus
    from tests.unit.core.test_bethesda_header_parser import _build_tes4_record

    game, root, db, plugin, manager, add_mod = batch_manager_env
    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="plugins_txt",
        plugins_txt_path=str(root / "plugins.txt"),
        loadorder_txt_path=str(root / "loadorder.txt"),
    )
    item, _ = add_mod(
        "Child", {"Data/Child.esp": _build_tes4_record(masters=["Absent.esm"])}, enabled=False
    )
    manager.stage_mod(game, *item)
    parent = Gtk.Window()
    dialogs = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, _parent: dialogs.append(dialog))
    confirmation = BethesdaDependencyConfirmation(parent, lambda: True, threading.Event(), "warn")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(
                manager.enable_mods_batch,
                game,
                [item],
                confirm_bethesda_dependencies=confirmation.confirm,
            )
            with pytest.raises(BethesdaDependencyConfirmationError) as error:
                first.result(timeout=5)
            assert "Load order dependencies need attention" in caplog.text
            assert "Bethesda load order validation failed" not in caplog.text
            assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED
            assert not (root / "Data/Child.esp").exists()
            # Another worker can write while the user is considering the warning.
            confirmation.present(error.value.report, Mock(), Mock())
            pool.submit(db.save_mod_metadata, game, item[0], {"name": "Child"}).result(timeout=5)
            dialogs[0].emit("response", "proceed")
            result = pool.submit(
                manager.enable_mods_batch,
                game,
                [item],
                confirm_bethesda_dependencies=confirmation.confirm,
            ).result(timeout=5)
            assert result.successful == [item] and not result.failed
            assert (root / "plugins.txt").read_bytes() == b"*Child.esp\r\n"
            assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED
    finally:
        confirmation.dispose()
        parent.destroy()
