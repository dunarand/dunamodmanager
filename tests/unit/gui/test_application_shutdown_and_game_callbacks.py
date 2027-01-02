"""Application shutdown and game-scoped callbacks protect live state."""

import threading
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from gi.repository import GLib

from dunamodmanager.core.config import config
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.troubleshooting import persistence
from dunamodmanager.core.watcher import DirectoryWatcher
from dunamodmanager.gui import app as application
from dunamodmanager.gui import main_window
from dunamodmanager.gui.controllers import game_launcher
from dunamodmanager.gui.controllers.mod_actions.dependencies import DependencyActionsMixin
from dunamodmanager.gui.dmm_update_dialog import DmmUpdateDialog
from dunamodmanager.gui.mod_details.staging_watcher import StagingWatcher
from dunamodmanager.gui.utils import async_helpers

GAME_A = "test_game_a"
GAME_B = "test_game_b"


@pytest.fixture
def running_app(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setenv("DMM_DOWNLOAD_SOCKET", str(tmp_path / "downloads.sock"))

    def record(label, result=None):
        def action(*args):
            calls.append(label)
            return result

        return action

    app = application.DunaModManagerApp()
    app._runtime_started = True
    scheduler = SimpleNamespace(
        shutdown=record("scheduler shutdown"),
        stop=record("scheduler stop"),
        _worker_thread=SimpleNamespace(is_alive=lambda: False),
    )
    window = SimpleNamespace(
        manager=SimpleNamespace(
            post_download_scheduler=scheduler,
            stop_nexus_fetch_queue=record("fetch queue stop", True),
            close=record("manager close"),
        ),
        _cleanup_subscriptions=record("window subscriptions"),
        _cleanup_sources=record("window sources"),
        _capture_window_state=record("capture geometry"),
        _flush_troubleshooting_session=record("session save"),
        get_application=lambda: app,
        destroy=record("window destroy"),
    )
    windows = [window]
    app.win = window
    app.watcher = SimpleNamespace(stop=record("watcher stop", True))
    monkeypatch.setattr(app, "get_windows", lambda: windows)
    monkeypatch.setattr(app, "quit", record("quit"))
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.downloader",
        SimpleNamespace(
            stop=record("downloader stop"),
            add_observer=lambda _cb: lambda: None,
            register_progress_observer=lambda _cb: (lambda: None, [], 0),
            get_active_snapshots=lambda: [],
            _lock=threading.Lock(),
            _worker_thread=SimpleNamespace(is_alive=lambda: False),
            _workers={},
        ),
    )
    monkeypatch.setattr(async_helpers, "shutdown_background_tasks", record("drain gui", True))
    monkeypatch.setattr(
        "dunamodmanager.core.image_cache.shutdown_cover_executor", record("drain covers", True)
    )
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client.close", record("nexus close"))
    monkeypatch.setattr(config, "flush_background_persistence", record("flush queue"))
    monkeypatch.setattr(config, "save_ui_state", record("save geometry"))
    monkeypatch.setattr(config, "save_settings", record("save settings"))
    monkeypatch.setattr(dev_harness, "stop_scenario_runtime", record("scenario stop"))
    monkeypatch.setattr("dunamodmanager.core.logger.delete_logs_if_requested", lambda: None)

    return app, window, windows, calls


def test_window_close_tears_down_manager_after_gtk_removes_window(monkeypatch, running_app):
    app, window, windows, calls = running_app

    def gtk_run(_app, _argv):
        assert main_window.MainWindow._on_close_request(window, window) is False
        windows.clear()
        assert "manager close" not in calls
        return 0

    monkeypatch.setattr(application.Adw.Application, "run", gtk_run)
    assert app.run([]) == 0

    assert calls == [
        "window subscriptions",
        "window sources",
        "capture geometry",
        "quit",
        "window subscriptions",
        "window sources",
        "watcher stop",
        "fetch queue stop",
        "scheduler shutdown",
        "scheduler stop",
        "drain gui",
        "downloader stop",
        "drain covers",
        "session save",
        "flush queue",
        "save geometry",
        "save settings",
        "scenario stop",
        "manager close",
        "nexus close",
    ]


@pytest.mark.parametrize(
    "failure", [None, "fetch timeout", "worker timeout", "cover timeout", "persistence error"]
)
def test_update_restart_replaces_process_only_after_runtime_drains(
    monkeypatch, running_app, failure
):
    app, window, _, calls = running_app
    dialog = SimpleNamespace(_closed=False, get_transient_for=lambda: window)

    def gtk_run(_app, _argv):
        DmmUpdateDialog._on_btn_restart_clicked(dialog, None)
        assert calls == ["capture geometry", "quit"]
        return 0

    def execv(executable, argv):
        assert executable == argv[0]
        calls.append("exec")

    monkeypatch.setattr(application.Adw.Application, "run", gtk_run)
    monkeypatch.setattr(application.os, "execv", execv)
    failed_flush = Mock(side_effect=OSError("write failed"))
    with monkeypatch.context() as patch:
        if failure == "fetch timeout":
            patch.setattr(
                window.manager,
                "stop_nexus_fetch_queue",
                lambda: calls.append("fetch queue stop") or False,
            )
        elif failure == "worker timeout":
            patch.setattr(async_helpers, "shutdown_background_tasks", lambda: False)
        elif failure == "cover timeout":
            patch.setattr("dunamodmanager.core.image_cache.shutdown_cover_executor", lambda: False)
        elif failure == "persistence error":
            patch.setattr(config, "flush_background_persistence", failed_flush)

        assert app.run([]) == (0 if failure is None else 1)
    if failure is None:
        assert calls.index("fetch queue stop") < calls.index("drain gui")
        assert calls.index("fetch queue stop") < calls.index("manager close")
        assert calls.index("session save") < calls.index("flush queue")
        assert calls.index("save settings") < calls.index("manager close")
        assert calls[-4:] == ["window destroy", "manager close", "nexus close", "exec"]
    elif failure in ("fetch timeout", "worker timeout", "cover timeout"):
        assert "downloader stop" in calls
        assert "flush queue" in calls
        assert "manager close" not in calls
        assert "nexus close" not in calls
        assert "exec" not in calls
    else:
        failed_flush.assert_called_once()
        assert calls[-2:] == ["manager close", "nexus close"]
        assert "exec" not in calls


@pytest.mark.parametrize(
    ("orig_tail", "expected_tail"),
    [
        (
            ["-m", "dunamodmanager.cli", "--gapplication-service"],
            ["-m", "dunamodmanager.cli"],
        ),
        (
            ["-m", "dunamodmanager.cli", "-v", "--gapplication-service"],
            ["-m", "dunamodmanager.cli", "-v"],
        ),
        (
            ["-I", "-m", "dunamodmanager.cli", "--gapplication-service"],
            ["-I", "-m", "dunamodmanager.cli"],
        ),
        (
            ["-m", "dunamodmanager.cli", "nxm://test_game/mods/42/files/99"],
            ["-m", "dunamodmanager.cli"],
        ),
        (
            ["-m", "dunamodmanager.cli", "ror2mm://v1/install/test_game/pkg/1.0.0/"],
            ["-m", "dunamodmanager.cli"],
        ),
        (
            ["-m", "dunamodmanager.cli", "--focus", "mod_42"],
            ["-m", "dunamodmanager.cli"],
        ),
        (
            ["-m", "dunamodmanager.cli", "--focus=mod_42"],
            ["-m", "dunamodmanager.cli"],
        ),
    ],
)
def test_update_restart_strips_service_and_oneshot_launch_arguments(
    monkeypatch, running_app, orig_tail, expected_tail
):
    app, window, _, _ = running_app
    dialog = SimpleNamespace(_closed=False, get_transient_for=lambda: window)
    recorded: list[tuple[str, list[str]]] = []

    def gtk_run(_app, _argv):
        DmmUpdateDialog._on_btn_restart_clicked(dialog, None)
        return 0

    def execv(executable, argv):
        recorded.append((executable, list(argv)))

    monkeypatch.setattr(application.Adw.Application, "run", gtk_run)
    monkeypatch.setattr(application.os, "execv", execv)
    monkeypatch.setattr(application.sys, "orig_argv", [application.sys.executable, *orig_tail])

    assert app.run([]) == 0
    assert recorded == [(application.sys.executable, [application.sys.executable, *expected_tail])]


def test_update_restart_moves_cwd_out_of_backup_directory(monkeypatch, running_app, tmp_path):
    app, window, _, _ = running_app
    dialog = SimpleNamespace(_closed=False, get_transient_for=lambda: window)
    app_root = tmp_path / "app"
    venv_python = app_root / ".venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.write_text("", encoding="utf-8")
    backup_app = tmp_path / "app.backup.abc123" / "app"
    backup_app.mkdir(parents=True)

    cwd_at_exec: list[Path] = []

    def gtk_run(_app, _argv):
        DmmUpdateDialog._on_btn_restart_clicked(dialog, None)
        return 0

    def execv(_executable, _argv):
        cwd_at_exec.append(Path.cwd())

    monkeypatch.chdir(backup_app)
    monkeypatch.setattr(application.Adw.Application, "run", gtk_run)
    monkeypatch.setattr(application.os, "execv", execv)
    monkeypatch.setattr(application.sys, "executable", str(venv_python))
    monkeypatch.setattr(
        application.sys,
        "orig_argv",
        [str(venv_python), "-m", "dunamodmanager.cli", "--gapplication-service"],
    )

    assert app.run([]) == 0
    assert cwd_at_exec == [app_root]


def test_startup_cleanup_database_closes_after_worker_drains(monkeypatch, running_app):
    app, _, _, calls = running_app
    db = Mock()
    monkeypatch.setattr("dunamodmanager.core.db.DatabaseManager", Mock(return_value=db))
    monkeypatch.setattr("dunamodmanager.core.logger.setup_logging", Mock())
    monkeypatch.setattr(application.Adw.Application, "do_startup", Mock())
    monkeypatch.setattr(application, "apply_app_css", Mock())
    monkeypatch.setattr(dev_harness, "setup_scenario_runtime_async", Mock())

    app.do_startup()
    worker = app._cleanup_thread
    assert worker is not None
    db.close.assert_not_called()

    def close_db():
        assert not worker.is_alive()
        calls.append("cleanup database close")

    db.close.side_effect = close_db
    app._teardown_runtime()
    app._teardown_runtime()

    db.close.assert_called_once_with()
    assert calls.count("drain covers") == 1
    assert calls.index("drain covers") < calls.index("manager close")
    assert app.exit_code == 0


@pytest.mark.parametrize("argument", ["focus:test_mod", "nxm://test_game/mods/1/files/2"])
@pytest.mark.parametrize("phase", ["live", "closed", "shutdown"])
def test_ipc_dispatch_respects_window_and_application_lifetime(
    monkeypatch, running_app, argument, phase
):
    app, window, _, _ = running_app
    monkeypatch.setattr(app, "activate", Mock())
    monkeypatch.setattr(config, "get_active_game_id", lambda *_: GAME_A)
    window._subscriptions_cleaned = False
    window.switch_to_mods_list = Mock(return_value=True)
    window.present = Mock(return_value=True)
    window.handle_protocol_url = Mock(return_value=True)
    queue = {}

    def idle_add(callback):
        source = len(queue) + 1
        queue[source] = callback
        return source

    monkeypatch.setattr(GLib, "idle_add", idle_add)
    monkeypatch.setattr(GLib, "source_remove", queue.pop)
    assert app.do_command_line(Mock(get_arguments=lambda: ["dmm", argument])) == 0
    assert len(queue) == (2 if argument.startswith("focus:") else 1)

    if phase == "shutdown":
        app._teardown_runtime()
        assert not queue
    else:
        window._subscriptions_cleaned = phase == "closed"
        for source, callback in tuple(queue.items()):
            assert callback() == GLib.SOURCE_REMOVE
            del queue[source]
        app._teardown_runtime()

    if phase != "live":
        window.switch_to_mods_list.assert_not_called()
        window.present.assert_not_called()
        window.handle_protocol_url.assert_not_called()
    elif argument.startswith("focus:"):
        window.switch_to_mods_list.assert_called_once_with(GAME_A, "test_mod")
        window.present.assert_called_once_with()
    else:
        window.handle_protocol_url.assert_called_once_with(argument)


@pytest.fixture
def queued_callbacks(monkeypatch):
    tasks = []
    idles = []

    def queue_task(task, on_success=None, on_error=None):
        tasks.append((task, on_success, on_error))

    def queue_idle(callback, *args):
        idles.append((callback, args))
        return len(idles)

    monkeypatch.setattr(main_window, "run_in_background", queue_task)
    monkeypatch.setattr(async_helpers, "run_in_background", queue_task)
    monkeypatch.setattr(GLib, "idle_add", queue_idle)
    return tasks, idles


@pytest.mark.parametrize("stale", [None, "closed", "switched"])
def test_fetch_error_queues_rate_limit_logging_for_current_game(
    monkeypatch, queued_callbacks, stale
):
    tasks, _ = queued_callbacks
    monkeypatch.setattr(
        config, "get_active_game_id", lambda: GAME_B if stale == "switched" else GAME_A
    )
    log_limits = Mock()
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client.log_api_limits", log_limits)
    window = SimpleNamespace(_subscriptions_cleaned=stale == "closed", show_toast=Mock())

    main_window.MainWindow.on_fetch_error(window, OSError("offline"), GAME_A)

    log_limits.assert_not_called()
    if stale:
        window.show_toast.assert_not_called()
        assert not tasks
    else:
        window.show_toast.assert_called_once()
        task, _, _ = tasks.pop()
        task()
        log_limits.assert_called_once_with()


def test_startup_presents_each_games_saved_session_in_order(monkeypatch, queued_callbacks):
    tasks, _ = queued_callbacks
    read_sessions = Mock(return_value=[{"game_id": GAME_A}, {"game_id": GAME_B}])
    clear_session = Mock()
    monkeypatch.setattr(persistence, "list_saved_troubleshooting_sessions", read_sessions)
    monkeypatch.setattr(persistence, "clear_troubleshooting_session", clear_session)
    dialogs = [Mock(), Mock()]
    make_dialog = Mock(side_effect=dialogs)
    monkeypatch.setattr(main_window.Adw, "AlertDialog", make_dialog)
    window = SimpleNamespace(
        _subscriptions_cleaned=False,
        show_toast=Mock(),
        get_mounted_pane=lambda _name: None,
    )

    main_window.MainWindow._check_interrupted_troubleshooting_session(window)
    read_sessions.assert_not_called()
    task, success, _ = tasks.pop()
    success(task())
    dialogs[0].present.assert_called_once()
    dialogs[1].present.assert_not_called()

    dialogs[0].connect.call_args.args[1](dialogs[0], "discard")
    task, success, _ = tasks.pop()
    success(task())
    clear_session.assert_called_once_with(GAME_A, session=None)
    dialogs[1].present.assert_called_once()

    dialogs[1].connect.call_args.args[1](dialogs[1], "discard")
    task, success, _ = tasks.pop()
    success(task())
    assert [call.args[0] for call in clear_session.call_args_list] == [GAME_A, GAME_B]


def test_troubleshooting_recovery_resume_selects_game_and_opens_pane(monkeypatch):
    dialog = Mock()
    monkeypatch.setattr(main_window.Adw, "AlertDialog", Mock(return_value=dialog))
    order: list[str] = []
    window = SimpleNamespace(
        _subscriptions_cleaned=False,
        on_game_selected=Mock(side_effect=lambda gid: order.append(f"select:{gid}")),
        navigation=SimpleNamespace(
            switch_to_troubleshoot=Mock(side_effect=lambda: order.append("nav"))
        ),
        troubleshoot_pane=SimpleNamespace(
            resume_saved_session=Mock(side_effect=lambda: order.append("resume"))
        ),
    )

    present_next = Mock()
    main_window.MainWindow._present_troubleshooting_recovery(
        window, {"game_id": GAME_B}, present_next
    )
    dialog.connect.call_args.args[1](dialog, "resume")

    assert order == [f"select:{GAME_B}", "nav", "resume"]
    present_next.assert_called_once_with()


def test_directory_watcher_stop_reports_a_scan_that_outlives_its_deadline():
    watcher = DirectoryWatcher(Mock())
    scan = Future()
    assert scan.set_running_or_notify_cancel()
    watcher._pending_scans.add(scan)
    assert watcher.stop(timeout=0) is False
    scan.set_result(None)
    assert watcher.stop(timeout=0) is True


def test_staging_watcher_disconnects_handlers_before_cancel(monkeypatch, tmp_path):
    monitor = Mock()
    monitor.connect.return_value = 42
    monitor.handler_is_connected.return_value = True
    gio_file = Mock()
    gio_file.monitor_directory.return_value = monitor
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.staging_watcher.Gio.File.new_for_path", lambda _: gio_file
    )
    watcher = StagingWatcher(Mock())
    watcher._add_single_monitor(tmp_path)

    watcher.stop_watching()
    watcher.stop_watching()

    assert [call[0] for call in monitor.mock_calls] == [
        "connect",
        "handler_is_connected",
        "disconnect",
        "cancel",
    ]
    monitor.disconnect.assert_called_once_with(42)


@pytest.mark.parametrize("selected_only", [True, False])
@pytest.mark.parametrize("destroyed", [True, False])
def test_requirement_sync_suppresses_cancelled_or_destroyed_results(
    monkeypatch, queued_callbacks, selected_only, destroyed
):
    monkeypatch.setattr(config, "get_active_game_id", lambda *_: GAME_A)
    tasks, idles = queued_callbacks
    mod = SimpleNamespace(
        mod_uid="test_mod",
        title="Test mod",
        is_nexus=True,
        invalidate_requirements_cache=Mock(),
    )
    window = SimpleNamespace(
        _subscriptions_cleaned=False,
        _requirement_sync=None,
        _start_spinner=Mock(),
        _stop_spinner=Mock(),
        show_toast=Mock(),
        start_batch_task=Mock(),
        finish_batch_task=Mock(),
        update_batch_task=Mock(),
        details_pane=SimpleNamespace(current_item=mod, refresh_requirements=Mock()),
        _build_filter_panel_content=Mock(),
        _get_selected_mods=lambda: [mod],
        manager=Mock(),
    )
    manager = window.manager
    manager.get_synced_mod_uids.return_value = set()

    def fetch_all(_game, *, progress_cb, cancel_token):
        progress_cb(1, 1, mod.title)
        return 1, 0, []

    manager.fetch_all_requirements.side_effect = fetch_all

    controller = DependencyActionsMixin()
    controller.window = window
    if selected_only:
        controller.on_fetch_requirements_mod(None, GLib.Variant.new_string("BATCH"))
    else:
        window.mod_actions = controller
        main_window.MainWindow._on_sync_all_requirements_clicked(window)

    manager.get_synced_mod_uids.assert_not_called()
    manager.fetch_all_requirements.assert_not_called()
    task, success, _ = tasks.pop()
    if destroyed:
        result = task()
        assert idles, "Expected a progress callback waiting for the GTK loop"
        window._subscriptions_cleaned = True
    else:
        window.start_batch_task.call_args.kwargs["cancel_token"].set()
        result = task()
        manager.get_synced_mod_uids.assert_not_called()
        manager.fetch_all_requirements.assert_not_called()
    for callback, args in idles:
        callback(*args)
    success(result)

    window.update_batch_task.assert_not_called()
    window.details_pane.refresh_requirements.assert_not_called()
    window._build_filter_panel_content.assert_not_called()
    mod.invalidate_requirements_cache.assert_not_called()
    if destroyed:
        window.finish_batch_task.assert_not_called()
    else:
        window.finish_batch_task.assert_called_once()
    window._start_spinner.assert_not_called()
    window._stop_spinner.assert_not_called()


@pytest.mark.parametrize("check", ["verify", "repair", "integrity", "prelaunch"])
@pytest.mark.parametrize("close_window", [True, False])
def test_game_launcher_ignores_callbacks_for_closed_window_or_different_game(
    monkeypatch, queued_callbacks, check, close_window
):
    tasks, _ = queued_callbacks
    active = GAME_A
    monkeypatch.setattr(game_launcher, "get_active_game_id", lambda: active)
    window = SimpleNamespace(
        manager=Mock(),
        spinner=Mock(),
        show_toast=Mock(),
        start_batch_task=Mock(),
        finish_batch_task=Mock(),
        remove_batch_task=Mock(),
        list_store=Mock(),
        deployment_health_pane=Mock(),
        _get_mod_item_by_id=lambda _: SimpleNamespace(mod_uid="test_mod", needs_repair=False),
    )
    launcher = game_launcher.GameLauncher(window)
    target = GLib.Variant.new_string(GAME_A)
    if check == "verify":
        launcher.on_verify_game_target(None, target)
    elif check == "repair":
        launcher._on_repair_dialog_finished(GAME_A, ["test_mod"], [])
    elif check == "integrity":
        launcher.on_check_integrity_mod(None, GLib.Variant.new_string("test_mod"))
    else:
        monkeypatch.setattr(game_launcher.plugin_registry, "find_plugin", lambda _: object())
        launcher._prompt_unmanaged_dlls_before_launch = Mock()
        launcher._do_launch_game = Mock()
        launcher.launch_game(GAME_A)

    if check != "prelaunch":
        window.spinner.start.assert_not_called()
        window.start_batch_task.assert_called_once()
    _, success, error = tasks.pop()
    window.show_toast.reset_mock()
    window.spinner.reset_mock()
    if close_window:
        launcher.close()
    else:
        active = GAME_B

    # These results would touch the model or open a dialog if the callback ran.
    result = (["example.dll"], []) if check == "prelaunch" else object()
    success(result)
    error(OSError("operation interrupted"))

    window.list_store.get_n_items.assert_not_called()
    window.deployment_health_pane.run_scan.assert_not_called()
    window.finish_batch_task.assert_not_called()
    window.show_toast.assert_not_called()
    window.spinner.stop.assert_not_called()
    if check == "prelaunch":
        launcher._prompt_unmanaged_dlls_before_launch.assert_not_called()
        launcher._do_launch_game.assert_not_called()


def test_run_in_background_keeps_ui_callbacks_off_worker_thread_and_releases_on_error(monkeypatch):
    """Callbacks stay in main-thread ownership and are dropped on the main thread even on error."""
    import weakref

    idle_calls: list[tuple[object, tuple[object, ...]]] = []
    submitted: list[object] = []

    class _InlineFuture:
        def add_done_callback(self, _cb):
            pass

        def done(self):
            return True

    class _CaptureExecutor:
        def submit(self, fn):
            submitted.append(fn)
            return _InlineFuture()

    monkeypatch.setattr(async_helpers, "_executor", _CaptureExecutor())
    monkeypatch.setattr(
        async_helpers.GLib, "idle_add", lambda cb, *args: idle_calls.append((cb, args)) or 1
    )

    class _Owner:
        pass

    owner = _Owner()
    owner_ref = weakref.ref(owner)

    def _on_success(_result, _owner=owner):
        return _owner

    async_helpers.run_in_background(
        lambda: (_ for _ in ()).throw(RuntimeError("boom")), _on_success
    )
    worker = submitted.pop()
    # The worker closure must not retain references to UI callbacks.
    worker_closure_objs = [cell.cell_contents for cell in (worker.__closure__ or ())]
    assert _on_success not in worker_closure_objs
    del _on_success
    del owner

    # Running the worker on a background thread must not drop the callback owner yet.
    worker()
    assert owner_ref() is not None
    assert len(idle_calls) == 1

    # Delivering on the GTK main loop pops and releases the callback even without on_error.
    deliver, deliver_args = idle_calls.pop()
    assert deliver(*deliver_args) is False
    assert owner_ref() is None


def test_app_startup_and_teardown_confine_cyclic_gc_to_main_thread(monkeypatch, running_app):
    """Startup confines cyclic GC to a main-thread timer; teardown restores automatic GC."""
    import gc

    app, _, _, _ = running_app
    timeout_sources: dict[int, tuple[int, object]] = {}
    idle_sources: dict[int, object] = {}

    def fake_timeout_add_seconds(interval, callback, *args, priority=0):
        source_id = 700 + len(timeout_sources)
        timeout_sources[source_id] = (interval, callback)
        return source_id

    def fake_idle_add(callback, *args, priority=0):
        source_id = 900 + len(idle_sources)
        idle_sources[source_id] = callback
        return source_id

    def fake_source_remove(source_id):
        if source_id in timeout_sources:
            timeout_sources.pop(source_id)
            return True
        if source_id in idle_sources:
            idle_sources.pop(source_id)
            return True
        raise KeyError(source_id)

    collect = Mock()
    monkeypatch.setattr("dunamodmanager.core.db.DatabaseManager", Mock(return_value=Mock()))
    monkeypatch.setattr("dunamodmanager.core.logger.setup_logging", Mock())
    monkeypatch.setattr(application.Adw.Application, "do_startup", Mock())
    monkeypatch.setattr(application, "apply_app_css", Mock())
    monkeypatch.setattr(application.gc, "collect", collect)
    monkeypatch.setattr(dev_harness, "setup_scenario_runtime_async", Mock())
    monkeypatch.setattr(GLib, "timeout_add_seconds", fake_timeout_add_seconds)
    monkeypatch.setattr(GLib, "idle_add", fake_idle_add)
    monkeypatch.setattr(GLib, "source_remove", fake_source_remove)

    was_enabled = gc.isenabled()
    gc.enable()
    try:
        app.do_startup()
        assert gc.isenabled() is False
        assert len(timeout_sources) == 1
        interval, gc_callback = next(iter(timeout_sources.values()))
        assert interval > 0
        assert gc_callback() == GLib.SOURCE_CONTINUE
        collect.assert_called_once_with()

        app._teardown_runtime()
        assert not timeout_sources
        assert not idle_sources
        assert gc.isenabled() is True
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()
