"""Manager-to-process launch behavior using disposable files and native children."""

import errno
import os
import selectors
import shlex
import sys
import threading
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.events import ToolProcessChanged, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ToolRunnerType
from dunamodmanager.core.models.process_execution import ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.process_execution_service import ProcessExecutionService
from dunamodmanager.core.services.proton.execution import ProtonExecutionService
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def execution(tmp_path, monkeypatch, request):
    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    tool = Tool(
        "test_tool",
        plugin.game_id,
        "Test Tool",
        sys.executable,
        runner_type=ToolRunnerType.NATIVE,
        command_args=shlex.join(["-c", "import sys; print(sys.argv[1])", "argument with spaces"]),
    )
    events = []
    event_bus.subscribe(ToolProcessChanged, events.append)
    try:
        yield manager, plugin, tool, events
    finally:
        manager.tool_runner_service.close(terminate=True)
        event_bus.unsubscribe(ToolProcessChanged, events.append)


@pytest.mark.parametrize("saved", [False, True])
def test_saved_and_unsaved_manager_launch_share_execution(execution, saved):
    manager, plugin, tool, events = execution
    if saved:
        manager.save_tool(tool)
    proc = manager.launch_tool(
        plugin.game_id, tool.tool_id, **({} if saved else {"tool_override": tool})
    )
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.EXITED and result.returncode == 0
    assert proc.returncode == 0
    assert "argument with spaces" in result.log_path.read_text()
    assert [e.snapshot.state for e in events] == [
        ProcessState.DISPATCHED,
        ProcessState.RUNNING,
        ProcessState.EXITED,
    ]
    assert bool(manager._db.tools.get_tool(plugin.game_id, tool.tool_id)) == saved


def test_override_identity_validation_and_missing_registration(execution):
    manager, plugin, tool, _ = execution
    with pytest.raises(KeyError):
        manager.launch_tool(plugin.game_id, tool.tool_id)
    for invalid in (replace(tool, game_id="other_game"), replace(tool, tool_id="other_tool")):
        with pytest.raises(ValueError):
            manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=invalid)
    assert manager._db.tools.list_tools(plugin.game_id) == []


def test_nonzero_exit_publishes_failure_and_can_launch_again(execution):
    manager, plugin, tool, events = execution
    tool.command_args = shlex.join(["-c", "import sys; print('failure evidence'); sys.exit(17)"])
    for _ in range(2):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
        result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
        assert result.state == ProcessState.FAILED and result.returncode == 17
        assert not manager.tool_runner_service.is_running(plugin.game_id, tool.tool_id)
        assert "failure evidence" in result.log_path.read_text()
    assert len([e for e in events if e.snapshot.state == ProcessState.FAILED]) == 2


def test_duplicate_launch_and_cross_game_identity(execution, tmp_path):
    manager, plugin, tool, _ = execution
    # Block on a FIFO using real native children; terminate without releasing it.
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    tool.command_args = shlex.join(["-c", "import sys; open(sys.argv[1]).read()", str(fifo)])
    runner = manager.tool_runner_service
    proc = manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    try:
        with pytest.raises(RuntimeError, match="already active"):
            manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
        other = replace(tool, game_id="other_game")
        other_proc = runner.launch_tool(other)
        assert other_proc.pid != proc.pid
        assert runner.terminate_tool(other.game_id, other.tool_id)
        assert runner.wait_for_tool(other.game_id, other.tool_id, 5).returncode != 0
        assert runner.is_running(tool.game_id, tool.tool_id)
        assert runner.terminate_tool(tool.game_id, tool.tool_id)
        assert runner.wait_for_tool(tool.game_id, tool.tool_id, 5).returncode != 0
    finally:
        runner.close(terminate=True)


def test_teardown_rejects_new_launch_and_reaps_owned_child(execution, tmp_path):
    manager, _, tool, _ = execution
    fifo = tmp_path / "gate"
    os.mkfifo(fifo)
    tool.command_args = shlex.join(["-c", "import sys; open(sys.argv[1]).read()", str(fifo)])
    runner = manager.tool_runner_service
    proc = runner.launch_tool(tool)
    runner.close(terminate=True)
    assert runner.wait_for_tool(tool.game_id, tool.tool_id, 5).returncode != 0
    assert proc.poll() is not None
    with pytest.raises(RuntimeError, match="closed"):
        runner.launch_tool(tool)


@pytest.mark.parametrize(
    "contents,mode,error",
    [
        ("#!/bin/sh\nexit 0\n", 0o644, PermissionError),
        ("echo missing shebang\n", 0o755, ValueError),
        ("#!/missing/interpreter\n", 0o755, ValueError),
        ("#!/usr/bin/env missing_test_interpreter\n", 0o755, ValueError),
    ],
)
def test_native_readiness_errors_do_not_modify_scripts(execution, tmp_path, contents, mode, error):
    manager, plugin, tool, events = execution
    script = tmp_path / "script with spaces.sh"
    script.write_text(contents)
    script.chmod(mode)
    tool.executable_path = str(script)
    with pytest.raises(error):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    assert script.stat().st_mode & 0o777 == mode
    assert events[-1].snapshot.state == ProcessState.FAILED


def test_native_script_launch_with_spaces_without_proton(execution, tmp_path, monkeypatch):
    manager, plugin, tool, _ = execution
    script = tmp_path / "script with spaces.sh"
    script.write_text('#!/bin/sh\nprintf "%s" "$1"\n')
    script.chmod(0o755)
    tool.executable_path = str(script)
    tool.command_args = shlex.quote("literal ' $() argument")
    monkeypatch.setattr(
        ProtonExecutionService,
        "launch_proton_executable",
        lambda *a, **kw: pytest.fail("native used Proton"),
    )
    manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.returncode == 0
    assert "literal ' $() argument" in result.log_path.read_text()


def test_missing_binary_is_preparation_failure(execution, tmp_path):
    manager, plugin, tool, events = execution
    tool.executable_path = str(tmp_path / "absent")
    with pytest.raises(FileNotFoundError):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    assert events[-1].snapshot.state == ProcessState.FAILED


@pytest.mark.parametrize("missing", ["app", "prefix", "uninitialized"])
def test_proton_preflight_through_manager(execution, tmp_path, monkeypatch, missing):
    manager, plugin, tool, events = execution
    exe = tmp_path / "tool.exe"
    exe.write_bytes(b"MZ tool")
    tool.executable_path = str(exe)
    tool.runner_type = ToolRunnerType.PROTON
    plugin.steam_app_id = "12345" if missing != "app" else None
    compatdata = tmp_path / "custom-compatdata"
    service = manager.tool_runner_service.proton_service
    service.vdf_service = MagicMock()
    service.vdf_service.get_launch_options.return_value = (
        f"STEAM_COMPAT_DATA_PATH={shlex.quote(str(compatdata))} %command%"
    )
    if missing == "uninitialized":
        (compatdata / "pfx").mkdir(parents=True)
    with pytest.raises(ValueError if missing == "app" else RuntimeError):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    assert events[-1].snapshot.state == ProcessState.FAILED


def test_proton_canonical_environment_and_tool_log_destination(execution, tmp_path, monkeypatch):
    manager, plugin, tool, _ = execution
    game = tmp_path / "steamapps" / "common" / "Test Game"
    game.mkdir(parents=True)
    plugin.deployment_root = game
    # Exercise detected identity without mutating the plugin singleton.
    monkeypatch.setattr(manager.launcher_service, "_detect_steam_app_id", lambda _: "12345")
    compatdata = tmp_path / "custom-compatdata"
    prefix = compatdata / "pfx"
    prefix.mkdir(parents=True)
    (prefix / "user.reg").write_text("WINE REGISTRY Version 2\n")
    stale_prefix = game.parent.parent / "compatdata/12345/pfx"
    stale_prefix.mkdir(parents=True)
    exe = game / "tool with spaces.exe"
    exe.write_bytes(b"MZ tool")
    tool.executable_path = str(exe)
    tool.runner_type = ToolRunnerType.PROTON
    service = manager.tool_runner_service.proton_service
    service.vdf_service = MagicMock()
    service.vdf_service.get_launch_options.return_value = (
        f"STEAM_COMPAT_DATA_PATH={shlex.quote(str(compatdata))} %command%"
    )
    service.vdf_service.parse_env_overrides_from_launch_options.return_value = {"steam_only": "n,b"}
    service.env_service = MagicMock()
    rule = MagicMock(target_dll="plugin_proxy", override_type="n,b")
    service.env_service.evaluate_game_overrides.return_value = [MagicMock(rule=rule)]
    # Substitute only the wrapper command; canonical preparation/capture remain real.
    monkeypatch.setattr(
        service,
        "build_proton_command",
        lambda **kw: [
            sys.executable,
            "-c",
            "import os; print(os.environ['SteamAppId']); "
            "print(os.environ['SteamGameId']); print(os.environ['WINEDLLOVERRIDES']); "
            "print(os.environ['STEAM_COMPAT_DATA_PATH'])",
        ],
    )
    manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.EXITED and result.tracking_scope == "proton_wrapper"
    content = result.log_path.read_text()
    assert "steam_only=n,b" in content and "plugin_proxy=n,b" in content
    assert "12345\n12345" in content
    assert str(compatdata) in content.splitlines() and plugin.steam_app_id is None
    assert result.log_path.parent == tmp_path / "logs"


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.ENOSPC])
def test_log_open_or_rotation_failure_prevents_dispatch(execution, monkeypatch, error_number):
    manager, plugin, tool, events = execution
    path = manager.tool_runner_service.get_tool_log_path(plugin.game_id, tool.tool_id)
    path.parent.mkdir()
    path.write_text("prior failure evidence")

    def denied(*args, **kwargs):
        raise OSError(error_number, "log rotation failed")

    monkeypatch.setattr(Path, "replace", denied)
    with pytest.raises(OSError) as raised:
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    assert raised.value.errno == error_number
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.FAILED and result.pid is None
    assert path.read_text() == "prior failure evidence"
    assert events[-1].snapshot.state == ProcessState.FAILED
    assert events[-1].snapshot.pid is None


def test_log_retention_bounds_output_and_keeps_failure_tail(execution):
    manager, plugin, tool, _ = execution
    runner = manager.tool_runner_service
    runner.proton_service.process_service = ProcessExecutionService(max_log_bytes=2048)
    tool.command_args = shlex.join(
        ["-c", "import sys; print('x' * 20000); print('final failure'); sys.exit(7)"]
    )
    for _ in range(4):
        runner.launch_tool(tool)
        result = runner.wait_for_tool(plugin.game_id, tool.tool_id, 5)
        assert result.state == ProcessState.FAILED
        assert result.log_path.stat().st_size <= 2048
        assert "final failure" in result.log_path.read_text()
    assert len(list(result.log_path.parent.iterdir())) == 3


def test_log_identity_is_contained_and_unambiguous(tmp_path, monkeypatch):
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path)
    paths = [
        ToolRunnerService.get_tool_log_path(game, tool)
        for game, tool in [("a_b", "c"), ("a", "b_c"), ("test_game", "../../escape")]
    ]
    assert len(set(paths)) == 3
    assert all(path.parent == tmp_path for path in paths)


@pytest.mark.parametrize("stage", ["open", "header", "output", "close"])
@pytest.mark.parametrize("error_number", [errno.EACCES, errno.ENOSPC])
def test_log_storage_failures_are_observable(execution, monkeypatch, stage, error_number):
    manager, plugin, tool, events = execution
    runner = manager.tool_runner_service
    log_path = runner.get_tool_log_path(plugin.game_id, tool.tool_id)
    original_os_open = os.open
    original_fdopen = os.fdopen

    class FaultyLog:
        def __init__(self, stream):
            self.stream = stream

        def write(self, data):
            if stage == "header":
                raise OSError(error_number, "log write denied")
            return self.stream.write(data)

        def close(self):
            self.stream.close()
            if stage == "close":
                raise OSError(error_number, "log close denied")

        def __getattr__(self, name):
            return getattr(self.stream, name)

    def fake_os_open(path, flags, mode=0o777, *args, **kwargs):
        if Path(path) == log_path and stage == "open":
            raise OSError(error_number, "log open denied")
        return original_os_open(path, flags, mode, *args, **kwargs)

    def fake_fdopen(fd, *args, **kwargs):
        stream = original_fdopen(fd, *args, **kwargs)
        if stage in ("header", "close"):
            return FaultyLog(stream)
        return stream

    if stage == "open":
        monkeypatch.setattr(
            "dunamodmanager.core.services.process_execution_service.os.open", fake_os_open
        )
    elif stage in ("header", "close"):
        monkeypatch.setattr(
            "dunamodmanager.core.services.process_execution_service.os.fdopen", fake_fdopen
        )
    elif stage == "output":

        def fail_atomic_write(*_a, **_kw):
            raise OSError(error_number, "log write denied")

        monkeypatch.setattr(
            "dunamodmanager.core.services.process_execution_service._write_log_snapshot_atomic",
            fail_atomic_write,
        )

    if stage in ("open", "header"):
        with pytest.raises(OSError) as raised:
            manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
        assert raised.value.errno == error_number
    else:
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    result = runner.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    if stage in ("open", "header"):
        assert result.state == ProcessState.FAILED and result.error
        assert events[-1].snapshot.state == ProcessState.FAILED
        assert result.pid is None
    else:
        assert result.state == ProcessState.EXITED
        assert result.returncode == 0
        assert result.error is None
        assert result.log_error
        assert events[-1].snapshot.state == ProcessState.EXITED
        assert events[-1].snapshot.log_error


def test_monitor_start_failure_reaps_dispatched_process(execution, monkeypatch):
    manager, plugin, tool, events = execution
    start = threading.Thread.start

    def start_monitor(thread):
        if thread.name.startswith("process-output-"):
            raise RuntimeError("monitor could not start")
        return start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_monitor)
    with pytest.raises(RuntimeError, match="monitor could not start"):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.FAILED
    assert not manager.tool_runner_service.is_running(plugin.game_id, tool.tool_id)
    assert events[-1].snapshot.state == ProcessState.FAILED


def test_state_callback_can_wait_and_start_another_tool(execution):
    manager, plugin, tool, _ = execution
    runner = manager.tool_runner_service
    observed = []
    completed = threading.Event()
    other = replace(tool, tool_id="other_tool")

    def callback(snapshot):
        if snapshot.state == ProcessState.RUNNING:
            observed.append(runner.wait_for_tool(plugin.game_id, tool.tool_id, 5).returncode)
            runner.launch_tool(other)
            observed.append(runner.wait_for_tool(plugin.game_id, other.tool_id, 5).returncode)
            completed.set()

    runner.launch_tool(tool, on_state_callback=callback)
    assert completed.wait(5)
    assert observed == [0, 0]
    runner.wait_for_tool(plugin.game_id, tool.tool_id, 5)


def test_repeated_preparation_failure_and_mutable_tool_identity(execution, tmp_path):
    manager, plugin, tool, events = execution
    runner = manager.tool_runner_service
    missing = replace(tool, executable_path=str(tmp_path / "missing"))
    for _ in range(2):
        with pytest.raises(FileNotFoundError):
            runner.launch_tool(missing)
    assert len(events) == 2
    runner.launch_tool(tool)
    original_game, original_id = tool.game_id, tool.tool_id
    tool.game_id, tool.tool_id = "other_game", "other_tool"
    runner.wait_for_tool(original_game, original_id, 5)
    assert events[-1].game_id == original_game and events[-1].tool_id == original_id


def test_custom_default_command_preserves_executable_spaces(execution, tmp_path):
    manager, _, tool, _ = execution
    exe = tmp_path / "tool with spaces.sh"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    tool = replace(
        tool, runner_type=ToolRunnerType.CUSTOM, executable_path=str(exe), command_args=""
    )
    manager.tool_runner_service.launch_tool(tool)
    result = manager.tool_runner_service.wait_for_tool(tool.game_id, tool.tool_id, 5)
    assert result.returncode == 0


def test_observer_start_failure_releases_identity(execution, monkeypatch):
    manager, plugin, tool, events = execution

    def no_threads(thread):
        raise RuntimeError("observer could not start")

    monkeypatch.setattr(threading.Thread, "start", no_threads)
    with pytest.raises(RuntimeError, match="observer could not start"):
        manager.launch_tool(plugin.game_id, tool.tool_id, tool_override=tool)
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.FAILED and result.pid is None
    assert events[-1].snapshot.state == ProcessState.FAILED


def test_wrapper_exit_keeps_detached_child_pipe_usable(execution, tmp_path):
    manager, _, tool, _ = execution
    gate = tmp_path / "gate"
    os.mkfifo(gate)
    result_path = tmp_path / "child_result"
    completion_fifo = tmp_path / "complete"
    os.mkfifo(completion_fifo)
    completion_fd = os.open(completion_fifo, os.O_RDWR | os.O_NONBLOCK)
    child_code = (
        "import pathlib, sys; "
        "open(sys.argv[1]).read(); "
        "print('child output after wrapper exit', flush=True); "
        "pathlib.Path(sys.argv[2]).write_text('survived'); "
        "open(sys.argv[3], 'w').write('done')"
    )
    wrapper_code = (
        "import subprocess, sys; "
        "p = subprocess.Popen([sys.executable, '-c', "
        "sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]]); "
        "print(p.pid, flush=True)"
    )
    tool.command_args = shlex.join(
        ["-c", wrapper_code, child_code, str(gate), str(result_path), str(completion_fifo)]
    )
    runner = manager.tool_runner_service
    runner.launch_tool(tool)
    result = runner.wait_for_tool(tool.game_id, tool.tool_id, 5)
    assert result.state == ProcessState.EXITED
    # Reader has detached from capture, but must keep draining inherited stdout.
    with gate.open("w") as stream:
        stream.write("release")
    selector = selectors.DefaultSelector()
    try:
        selector.register(completion_fd, selectors.EVENT_READ)
        assert selector.select(timeout=5)
        assert os.read(completion_fd, 32) == b"done"
    finally:
        selector.close()
        os.close(completion_fd)
    assert result_path.read_text() == "survived"


def test_manager_launches_deployed_script_at_logical_game_location(
    execution, tmp_path, monkeypatch
):
    from dunamodmanager.core.config import config
    from dunamodmanager.core.models.enums import ToolDeploymentStrategy
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord

    manager, plugin, tool, _ = execution
    uid = local_mod_identity(manager._db, plugin.game_id).mod_uid
    manager._db.save_mod_metadata(plugin.game_id, uid, {"name": "Tool Package"})
    staging_root = tmp_path / "staging"
    staging = staging_root / f"Tool Package_{uid}"
    staging.mkdir(parents=True)
    script = staging / "loader.sh"
    script.write_text('#!/bin/sh\ncat "$(dirname "$0")/companion.dat"\n')
    script.chmod(0o755)
    game = tmp_path / "game with spaces"
    game.mkdir()
    (game / "loader.sh").symlink_to(script)
    (game / "companion.dat").write_text("game companion")
    plugin.deployment_root = game
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: staging_root)
    tool = replace(
        tool,
        mod_uid=uid,
        executable_path="loader.sh",
        command_args="",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    DeploymentManifest(
        mod_uid=uid, file_name="tool.zip", deployed_files=[DeploymentRecord("loader.sh", "symlink")]
    ).save(staging / ".dmm_manifest.json")
    manager._db.tools.save_tool(tool)
    manager.launch_tool(plugin.game_id, tool.tool_id)
    result = manager.tool_runner_service.wait_for_tool(plugin.game_id, tool.tool_id, 5)
    assert result.returncode == 0
    assert "game companion" in result.log_path.read_text()


def test_process_execution_rejects_symlink_log_and_restores_rotation_on_spawn_error(
    tmp_path: Path,
) -> None:
    service = ProcessExecutionService(max_log_bytes=4096, retained_logs=2)
    victim = tmp_path / "outside.txt"
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    symlink_log = log_dir / "tool.log"
    symlink_log.symlink_to(victim)

    with pytest.raises(ValueError, match="symlink"):
        service.launch("sym", [sys.executable, "-c", "pass"], tmp_path, {}, symlink_log, "hdr\n")
    assert not victim.exists()

    fail_log = log_dir / "fail.log"
    fail_log.write_text("GOOD_RUN_1\n", encoding="utf-8")
    Path(f"{fail_log}.1").write_text("GOOD_RUN_0\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError):
        service.launch(
            "missing", [str(tmp_path / "nonexistent_bin")], tmp_path, {}, fail_log, "hdr\n"
        )
    assert fail_log.read_text(encoding="utf-8") == "GOOD_RUN_1\n"
    assert Path(f"{fail_log}.1").read_text(encoding="utf-8") == "GOOD_RUN_0\n"


def test_process_execution_mid_write_enospc_preserves_prior_log_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import tempfile

    service = ProcessExecutionService(max_log_bytes=4096, retained_logs=1)
    log_path = tmp_path / "capture.log"
    orig_ntf = tempfile.NamedTemporaryFile

    class FailingTemp:
        def __init__(self, real):
            self._real = real

        def __enter__(self):
            self._fh = self._real.__enter__()
            return self

        def __exit__(self, *args):
            return self._real.__exit__(*args)

        def write(self, data):
            if b"SECOND" in data:
                self._fh.write(data[:4])
                raise OSError(errno.ENOSPC, "No space left on device")
            return self._fh.write(data)

        def __getattr__(self, name):
            return getattr(self._fh, name)

    monkeypatch.setattr(
        "dunamodmanager.core.services.process_execution_service.tempfile.NamedTemporaryFile",
        lambda *a, **kw: FailingTemp(orig_ntf(*a, **kw)),
    )
    script = (
        "import sys; "
        "print('FIRST_VALID_CHUNK', flush=True); "
        "print('SECOND_FAILING_CHUNK', flush=True)"
    )
    service.launch("enospc", [sys.executable, "-c", script], tmp_path, {}, log_path, "HEADER\n")
    result = service.wait("enospc", timeout=5)
    assert result.state == ProcessState.EXITED
    assert result.returncode == 0
    assert result.error is None
    assert result.log_error and "No space left" in result.log_error
    # Header was written cleanly and prior valid snapshot wasn't truncated in place
    assert log_path.read_text(encoding="utf-8").startswith("HEADER\n")
    assert list(tmp_path.glob("*.tmp")) == []
