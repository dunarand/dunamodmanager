"""Lifecycle boundaries for asynchronous GUI work."""

import threading
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest

from dunamodmanager.gui import profiles_dialog
from dunamodmanager.gui.downloads import pane as downloads
from dunamodmanager.gui.library_pane import batch_progress
from dunamodmanager.gui.views import dependency_analyzer_pane as dependency
from dunamodmanager.gui.views import deploy_order_view as order
from dunamodmanager.gui.views import deployment_health_view as health


def health_pane():
    widget = Mock()
    return SimpleNamespace(
        current_game="test_game",
        _destroyed=False,
        _is_scanning=False,
        _scan_generation=0,
        _needs_refresh=False,
        _scan_btn=widget,
        _initial_scan_btn=widget,
        _scan_icon=widget,
        _scan_spinner=widget,
        manager=Mock(),
        _reset_to_initial=Mock(),
        _render_results=Mock(),
        _update_mod_repair_status_in_library=Mock(),
        window=SimpleNamespace(),
    )


def test_scan_setup_failure_releases_scan_flag(monkeypatch):
    pane = health_pane()
    monkeypatch.setattr(health, "get_game_domain", Mock(side_effect=ValueError("bad game")))
    with pytest.raises(ValueError):
        health.DeploymentHealthPane.run_scan(pane)
    assert not pane._is_scanning


def test_scan_completion_does_not_cross_game(monkeypatch):
    pane = health_pane()
    pending = []
    monkeypatch.setattr(health, "run_in_background", lambda *args: pending.append(args))
    health.DeploymentHealthPane.run_scan(pane)
    health.DeploymentHealthPane.on_game_changed(pane, "other_game")
    pending[0][1]((object(), SimpleNamespace(issues_by_mod={})))
    pane._render_results.assert_not_called()
    assert not pane._is_scanning


def test_dependency_worker_captures_game_and_ignores_stale_completion(monkeypatch):
    pending = []
    monkeypatch.setattr(dependency, "run_in_background", lambda *args: pending.append(args))
    manager = Mock()
    pane = SimpleNamespace(
        current_game="test_game",
        _destroyed=False,
        _active_mutations=0,
        window=SimpleNamespace(current_game="test_game"),
        manager=manager,
        _show_toast=Mock(),
        refresh_data=Mock(),
        _invalidate_window_mod_caches=Mock(),
    )
    pane._run_mutation = MethodType(dependency.DependencyAnalyzerPane._run_mutation, pane)
    pane._invalidate_window_mod_caches_for_game = MethodType(
        dependency.DependencyAnalyzerPane._invalidate_window_mod_caches_for_game, pane
    )
    dependency.DependencyAnalyzerPane._on_ignore_clicked(pane, "req", "Mod")
    assert pane._active_mutations == 1
    pane.current_game = "other_game"
    pane.window.current_game = "other_game"
    task, success, error = pending[0]
    task()
    manager.set_ignored_dependency_for_all.assert_called_once_with(
        "test_game", "req", is_ignored=True
    )
    success(None)
    assert pane._active_mutations == 0
    error(RuntimeError("failure"))
    pane._show_toast.assert_not_called()
    pane._invalidate_window_mod_caches.assert_not_called()


def test_queued_start_cannot_resurrect_removed_task(monkeypatch):
    pending = []
    monkeypatch.setattr(batch_progress.GLib, "idle_add", lambda fn: pending.append(fn))
    pane = SimpleNamespace(
        _task_lock=threading.Lock(),
        _downloads_monitor_closed=False,
        _task_generations={},
        _tasks={},
        _last_task_update_times={},
        set_reveal_child=Mock(),
    )
    batch_progress.BatchProgressWidget.start_task(pane, "job", "Working")
    batch_progress.BatchProgressWidget.remove_task(pane, "job")
    pending.pop()()
    assert pane._tasks == {}


def test_destroyed_download_pane_does_not_restart_polling(monkeypatch):
    timeout = Mock()
    monkeypatch.setattr(downloads.GLib, "timeout_add", timeout)
    pane = SimpleNamespace(_closed=True, _poll_source_id=0, update_ui=Mock())
    downloads.DownloadsPane.start_polling(pane)
    assert not downloads.DownloadsPane._on_poll(pane)
    timeout.assert_not_called()
    pane.update_ui.assert_not_called()


def test_profiles_destroy_clears_singleton(monkeypatch):
    monkeypatch.setattr(profiles_dialog.ProfilesDialog, "refresh_profiles", lambda self: None)
    dialog = profiles_dialog.ProfilesDialog("test_game", Mock())
    assert profiles_dialog.ProfilesDialog._instance is dialog
    dialog.destroy()
    assert dialog._closed
    assert profiles_dialog.ProfilesDialog._instance is None


def test_stale_apply_finishes_progress_and_failure_is_visible(monkeypatch):
    pending = []
    monkeypatch.setattr(order, "run_in_background", lambda *args: pending.append(args))
    pane = SimpleNamespace(
        _is_dirty=True,
        _applying_in_progress=False,
        _binding_context="ctx",
        _context=lambda: "ctx",
        current_game="test_game",
        _items=[],
        _load_request_id=1,
        _start_task_progress=Mock(),
        _finish_task_progress=Mock(),
        _show_toast=Mock(),
        _get_target_profile_id=lambda: None,
        _capture_orders_state=Mock(),
        _is_stale_request=Mock(return_value=True),
    )
    order.DeployOrderPane._on_apply_changes(pane)
    pending.pop()[2](RuntimeError("disk failure"))
    pane._finish_task_progress.assert_called_once()
    pane._show_toast.assert_not_called()
    pane._is_stale_request.return_value = False
    order.DeployOrderPane._on_apply_changes(pane)
    pending.pop()[2](RuntimeError("disk failure"))
    pane._show_toast.assert_called_once_with("disk failure")
