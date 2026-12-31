"""Preparation hook outcomes using disposable databases and native processes."""

import os
import shlex
import sys
import threading
from concurrent.futures import CancelledError, ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import Mock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ModStatus, ToolRunnerType
from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.services.game_hook_service import GameHookService, HookExecutionError
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.core.staging import get_mod_staging_dir
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def hooks(isolated_db, tmp_path, monkeypatch):
    root = tmp_path / "game with spaces"
    root.mkdir()
    plugin = BaseGamePlugin(
        game_id="test_game", domain_name="test_game", display_name="Test Game", deployment_root=root
    )
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: tmp_path / "staging")
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    runner = ToolRunnerService()
    tool = Tool(
        "prepare",
        plugin.game_id,
        "Prepare",
        sys.executable,
        runner_type=ToolRunnerType.NATIVE,
        command_args=shlex.join(["-c", "print('prepared')"]),
    )
    try:
        yield GameHookService(isolated_db, runner), plugin, tool
    finally:
        runner.close(terminate=True)


def test_success_and_nonzero_exit_are_distinct(hooks):
    service, plugin, tool = hooks
    assert service.run(plugin, [tool], threading.Event()) == [tool.name]
    failed = replace(tool, command_args=shlex.join(["-c", "raise SystemExit(17)"]))
    with pytest.raises(HookExecutionError):
        service.run(plugin, [failed], threading.Event())
    state = service.runner.get_process_state(plugin.game_id, tool.tool_id)
    assert state.returncode == 17
    assert state.state == ProcessState.FAILED


@pytest.mark.parametrize("optional", [False, True])
def test_missing_hook_required_or_optional_policy(hooks, tmp_path, optional):
    service, plugin, tool = hooks
    missing = replace(tool, executable_path=str(tmp_path / "missing"))
    if optional:
        assert (
            service.run(
                plugin, [missing], threading.Event(), optional_tool_ids=frozenset({tool.tool_id})
            )
            == []
        )
    else:
        with pytest.raises(HookExecutionError) as failure:
            service.run(plugin, [missing], threading.Event())
        assert isinstance(failure.value.__cause__, FileNotFoundError)


def test_optional_failure_does_not_prevent_next_hook(hooks):
    service, plugin, tool = hooks
    failed = replace(
        tool, tool_id="optional", command_args=shlex.join(["-c", "raise SystemExit(2)"])
    )
    assert service.run(
        plugin, [failed, tool], threading.Event(), optional_tool_ids=frozenset({failed.tool_id})
    ) == [tool.name]


def test_cancel_before_dispatch_even_if_optional(hooks):
    service, plugin, tool = hooks
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(CancelledError):
        service.run(plugin, [tool], cancelled, optional_tool_ids=frozenset({tool.tool_id}))
    assert service.runner.get_process_state(plugin.game_id, tool.tool_id) is None


def test_blocked_native_hook_can_be_cancelled(hooks, tmp_path, monkeypatch):
    service, plugin, tool = hooks
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    blocked = replace(
        tool, command_args=shlex.join(["-c", "import sys; open(sys.argv[1]).read()", str(fifo)])
    )
    dispatched = threading.Event()
    cancelled = threading.Event()
    original = service.runner.launch_tool
    processes = []

    def launch(*args, **kwargs):
        proc = original(*args, **kwargs)
        processes.append(proc)
        dispatched.set()
        return proc

    monkeypatch.setattr(service.runner, "launch_tool", launch)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, plugin, [blocked], cancelled)
        assert dispatched.wait(5)
        cancelled.set()
        with pytest.raises(CancelledError):
            future.result(timeout=5)
    assert processes[0].wait(timeout=5) != 0


def test_blocked_hook_timeout_is_failure(hooks, tmp_path):
    service, plugin, tool = hooks
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    blocked = replace(
        tool, command_args=shlex.join(["-c", "import sys; open(sys.argv[1]).read()", str(fifo)])
    )
    with pytest.raises(HookExecutionError) as failure:
        service.run(plugin, [blocked], threading.Event(), timeout=0.05)
    assert isinstance(failure.value.__cause__, TimeoutError)
    assert service.runner.wait_for_tool(plugin.game_id, tool.tool_id, 5).returncode != 0


def test_log_capture_failure_is_not_success(hooks, monkeypatch, tmp_path):
    service, plugin, tool = hooks
    runner = Mock()
    proc = runner.launch_tool.return_value
    proc.pid = 42
    result = ProcessSnapshot(
        "key", ProcessState.FAILED, tmp_path / "log", pid=42, returncode=0, error="disk full"
    )

    def launch(*args, **kwargs):
        kwargs["on_state_callback"](result)
        return proc

    runner.launch_tool.side_effect = launch
    with pytest.raises(HookExecutionError, match="disk full"):
        GameHookService(service.db, runner).run(plugin, [tool], threading.Event())


@pytest.mark.parametrize(
    "status,expected",
    [
        (ModStatus.DISABLED, []),
        (ModStatus.ACTIVE_TOOL, ["Prepare"]),
        (ModStatus.ENABLED, ["Prepare"]),
    ],
)
def test_only_active_source_package_runs(hooks, status, expected):
    service, plugin, tool = hooks
    uid = local_mod_identity(service.db, plugin.game_id).mod_uid
    service.db.save_mod_metadata(plugin.game_id, uid, {"name": "Package"})
    service.db.save_local_file(plugin.game_id, uid, "package.zip", status)
    staging = get_mod_staging_dir(plugin.game_id, uid, "Package")
    staging.mkdir(parents=True)
    (staging / ".dmm_staged").write_text("package.zip")
    script = staging / "prepare"
    script.write_text("#!/bin/sh\nprintf prepared\n")
    script.chmod(0o755)
    backed = replace(tool, mod_uid=uid, executable_path="prepare", command_args="")
    assert service.run(plugin, [backed], threading.Event()) == expected
    assert (service.runner.get_process_state(plugin.game_id, tool.tool_id) is not None) == bool(
        expected
    )


def test_cross_game_source_identity_is_rejected(hooks):
    service, plugin, tool = hooks
    uid = local_mod_identity(service.db, "other_game").mod_uid
    with pytest.raises(HookExecutionError):
        service.run(plugin, [replace(tool, mod_uid=uid)], threading.Event())
    with pytest.raises(HookExecutionError):
        service.run(plugin, [replace(tool, game_id="other_game")], threading.Event())
    assert service.runner.get_process_state(plugin.game_id, tool.tool_id) is None


def test_active_package_missing_staging_is_rejected(hooks):
    service, plugin, tool = hooks
    uid = local_mod_identity(service.db, plugin.game_id).mod_uid
    service.db.save_local_file(plugin.game_id, uid, "package.zip", ModStatus.ACTIVE_TOOL)
    with pytest.raises(HookExecutionError):
        service.run(
            plugin, [replace(tool, mod_uid=uid, executable_path="prepare")], threading.Event()
        )
    assert service.runner.get_process_state(plugin.game_id, tool.tool_id) is None


def test_game_root_argument_is_one_argument_and_tool_remains_unchanged(hooks):
    service, plugin, tool = hooks
    args = shlex.join(["-c", "import sys; print(repr(sys.argv[1:]))", "{game_dir}"])
    expanded = replace(tool, command_args=args)
    assert service.run(plugin, [expanded], threading.Event()) == [tool.name]
    state = service.runner.get_process_state(plugin.game_id, tool.tool_id)
    assert repr([str(plugin.deployment_root)]) in state.log_path.read_text()
    assert expanded.command_args == args


def test_windows_game_root_uses_actual_longest_drive_mapping(hooks, tmp_path, monkeypatch):
    service, plugin, tool = hooks
    prefix = tmp_path / "prefix"
    drives = prefix / "dosdevices"
    drives.mkdir(parents=True)
    (drives / "z:").symlink_to(tmp_path)
    (drives / "q:").symlink_to(plugin.deployment_root)
    monkeypatch.setattr(
        "dunamodmanager.core.services.tool_arguments.find_proton_prefix", lambda *a, **k: prefix
    )
    runner = Mock()
    proc = runner.launch_tool.return_value
    proc.pid = 42
    result = ProcessSnapshot("key", ProcessState.EXITED, tmp_path / "log", pid=42, returncode=0)

    def launch(*args, **kwargs):
        kwargs["on_state_callback"](result)
        return proc

    runner.launch_tool.side_effect = launch
    windows = replace(
        tool, runner_type=ToolRunnerType.PROTON, command_args='--root "{game_dir_windows}"'
    )
    assert GameHookService(service.db, runner).run(plugin, [windows], threading.Event()) == [
        tool.name
    ]
    dispatched = runner.launch_tool.call_args.args[0]
    assert shlex.split(dispatched.command_args) == ["--root", "Q:\\"]
    (drives / "q:").unlink()
    runner.reset_mock()
    GameHookService(service.db, runner).run(plugin, [windows], threading.Event())
    assert shlex.split(runner.launch_tool.call_args.args[0].command_args) == [
        "--root",
        "Z:\\game with spaces",
    ]
    (drives / "z:").unlink()
    runner.reset_mock()
    with pytest.raises(HookExecutionError):
        GameHookService(service.db, runner).run(plugin, [windows], threading.Event())
    runner.launch_tool.assert_not_called()


def test_deployment_lock_held_across_hook_lifetime(hooks, tmp_path):
    service, plugin, tool = hooks
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    started = tmp_path / "started"
    script = (
        "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('ok'); open(sys.argv[2]).read()"
    )
    blocked = replace(tool, command_args=shlex.join(["-c", script, str(started), str(fifo)]))
    lock_free = []
    done = threading.Event()

    def run_hook():
        try:
            service.run(plugin, [blocked], threading.Event(), timeout=5)
        finally:
            done.set()

    worker = threading.Thread(target=run_hook, daemon=True)
    worker.start()
    while not started.exists():
        if done.wait(0.01):
            break
    assert started.exists(), "Hook terminated before writing readiness marker"
    lock = service.db.get_deployment_lock(plugin.game_id)
    acquired = lock.acquire(blocking=False)
    if acquired:
        lock.release()
    lock_free.append(acquired)
    with fifo.open("w") as writer:
        writer.write("release")
    assert done.wait(5)
    worker.join(timeout=5)
    assert lock_free == [False]


def test_stubborn_hook_escalates_to_sigkill_and_reports_completed_hooks(
    hooks, tmp_path, monkeypatch
):
    service, plugin, tool = hooks
    marker1 = tmp_path / "hook1.txt"
    ready2 = tmp_path / "hook2_ready.txt"
    marker2 = tmp_path / "hook2_late.txt"
    hook1 = replace(
        tool,
        tool_id="hook1",
        name="Hook One",
        command_args=shlex.join(
            ["-c", "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('1')", str(marker1)]
        ),
    )
    stubborn = replace(
        tool,
        tool_id="hook2",
        name="Hook Two",
        command_args=shlex.join(
            [
                "-c",
                "import pathlib, signal, sys, threading; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "pathlib.Path(sys.argv[1]).write_text('ready'); "
                "threading.Event().wait(10.0); "
                "pathlib.Path(sys.argv[2]).write_text('LATE')",
                str(ready2),
                str(marker2),
            ]
        ),
    )
    real_launch_tool = service.runner.launch_tool

    def _launch_and_await_ready(launched_tool, *args, **kwargs):
        proc = real_launch_tool(launched_tool, *args, **kwargs)
        if launched_tool.tool_id == "hook2":
            # Ensure the child has ignored SIGTERM before the hook timeout clock begins.
            wait_event = threading.Event()
            for _ in range(500):
                if ready2.exists() or proc.poll() is not None:
                    break
                wait_event.wait(0.01)
        return proc

    monkeypatch.setattr(service.runner, "launch_tool", _launch_and_await_ready)
    with pytest.raises(HookExecutionError, match="Hook One"):
        service.run(plugin, [hook1, stubborn], threading.Event(), timeout=0.25)
    assert ready2.exists()
    assert marker1.read_text(encoding="utf-8") == "1"
    assert not marker2.exists()


def test_windows_game_root_missing_dosdevices_raises_value_error(hooks, tmp_path, monkeypatch):
    from dunamodmanager.core.services.tool_arguments import expand_tool_arguments

    _, plugin, tool = hooks
    prefix = tmp_path / "empty_prefix"
    prefix.mkdir()
    monkeypatch.setattr(
        "dunamodmanager.core.services.tool_arguments.find_proton_prefix", lambda *a, **k: prefix
    )
    windows = replace(
        tool, runner_type=ToolRunnerType.PROTON, command_args='--root "{game_dir_windows}"'
    )
    with pytest.raises(ValueError, match="dosdevices"):
        expand_tool_arguments(plugin, windows)


def test_hook_succeeds_with_warning_when_exit_zero_has_log_error(isolated_db, tmp_path, caplog):
    from pathlib import Path

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
    )
    tool = Tool(
        "prepare",
        plugin.game_id,
        "Prepare",
        sys.executable,
        runner_type=ToolRunnerType.NATIVE,
    )
    fake_proc = Mock(pid=4321)
    runner = Mock()

    def launch_with_log_error(*args, on_state_callback=None, **kwargs):
        assert on_state_callback is not None
        on_state_callback(
            ProcessSnapshot(
                "test_game:prepare",
                ProcessState.EXITED,
                Path(tmp_path / "hook.log"),
                pid=4321,
                returncode=0,
                error=None,
                log_error="ENOSPC: No space left on device",
            )
        )
        return fake_proc

    runner.launch_tool.side_effect = launch_with_log_error
    service = GameHookService(isolated_db, runner)

    with caplog.at_level("WARNING"):
        completed = service.run(plugin, [tool], threading.Event())

    assert completed == [tool.name]
    assert "log capture failed" in caplog.text
    assert "ENOSPC" in caplog.text
