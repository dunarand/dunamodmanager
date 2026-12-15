"""Manual saved and unsaved tools share game-root argument preparation."""

import json
import shlex
import sys
from dataclasses import replace

import pytest

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ToolRunnerType
from dunamodmanager.core.models.process_execution import ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService


@pytest.fixture
def arguments(tmp_path, monkeypatch, request):
    root = tmp_path / "library with spaces" / "game root"
    root.mkdir(parents=True)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=root,
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    tool = Tool(
        "prepare_tool",
        "test_game",
        "Prepare assets",
        sys.executable,
        runner_type=ToolRunnerType.NATIVE,
        command_args=shlex.join(
            [
                "-c",
                "import json, sys; print(json.dumps(sys.argv[1:]))",
                "--root={game_dir}",
                "literal two words",
            ]
        ),
    )
    try:
        yield manager, plugin, tool
    finally:
        manager.tool_runner_service.close(terminate=True)


@pytest.mark.parametrize("saved", [False, True])
def test_manual_native_root_expansion_preserves_arguments_and_registration(arguments, saved):
    manager, plugin, tool = arguments
    original_args = tool.command_args
    if saved:
        manager.save_tool(tool)
    before_plugin = plugin.to_dict()
    with manager._db.get_connection() as connection:
        before_database = list(connection.iterdump())
    manager.launch_tool("test_game", tool.tool_id, **({} if saved else {"tool_override": tool}))
    result = manager.tool_runner_service.wait_for_tool("test_game", tool.tool_id, 5)
    assert result.state == ProcessState.EXITED and result.returncode == 0
    expected = [f"--root={plugin.deployment_root}", "literal two words"]
    assert json.dumps(expected) in result.log_path.read_text().splitlines()
    assert tool.command_args == original_args
    assert plugin.to_dict() == before_plugin
    with manager._db.get_connection() as connection:
        assert list(connection.iterdump()) == before_database
    persisted = manager._db.tools.get_tool("test_game", tool.tool_id)
    if saved:
        assert persisted.command_args == original_args
    else:
        assert persisted is None


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("specific_mapping", [False, True])
def test_manual_windows_root_uses_real_prefix_mapping_without_mutating_settings(
    arguments, tmp_path, monkeypatch, saved, specific_mapping
):
    manager, plugin, native = arguments
    prefix = tmp_path / "pfx"
    drives = prefix / "dosdevices"
    drives.mkdir(parents=True)
    (drives / "z:").symlink_to(tmp_path)
    if specific_mapping:
        (drives / "q:").symlink_to(plugin.deployment_root.parent)
    contexts = []

    def find_prefix(context, *, allow_simulation):
        assert allow_simulation is False
        contexts.append(context.steam_app_id)
        return prefix

    monkeypatch.setattr(
        "dunamodmanager.core.services.tool_arguments.find_proton_prefix", find_prefix
    )
    monkeypatch.setattr(manager.launcher_service, "_detect_steam_app_id", lambda _: "12345")
    executable = plugin.deployment_root / "prepare tool.exe"
    executable.write_bytes(b"MZ synthetic executable")
    tool = replace(
        native,
        executable_path=str(executable),
        runner_type=ToolRunnerType.PROTON,
        command_args='deploy "-root={game_dir_windows}" "literal two words"',
    )
    if saved:
        manager.save_tool(tool)
    before_plugin = plugin.to_dict()
    original_args = tool.command_args
    dispatched = []

    def canonical_dispatch(*args, **kwargs):
        dispatched.append((args, kwargs))
        raise RuntimeError("isolated dispatch boundary reached")

    monkeypatch.setattr(
        manager.tool_runner_service.proton_service,
        "launch_proton_executable",
        canonical_dispatch,
    )
    with pytest.raises(RuntimeError, match="isolated dispatch boundary reached"):
        manager.launch_tool("test_game", tool.tool_id, **({} if saved else {"tool_override": tool}))
    assert len(dispatched) == 1
    args, kwargs = dispatched[0]
    expected = "Q:\\game root" if specific_mapping else "Z:\\library with spaces\\game root"
    assert shlex.split(kwargs["args"]) == ["deploy", f"-root={expected}", "literal two words"]
    assert args[1] == "12345"
    assert args[2] == executable
    assert kwargs["plugin"].steam_app_id == "12345"
    assert contexts == ["12345"]
    assert plugin.to_dict() == before_plugin
    assert tool.command_args == original_args
    persisted = manager._db.tools.get_tool("test_game", tool.tool_id)
    assert (persisted.command_args if persisted else None) == (original_args if saved else None)


@pytest.mark.parametrize("failure", ["missing_prefix", "unmapped_root", "native_token", "no_root"])
def test_invalid_game_root_arguments_fail_before_process_dispatch(
    arguments, tmp_path, monkeypatch, failure
):
    manager, plugin, original = arguments
    prefix = tmp_path / "pfx"
    drives = prefix / "dosdevices"
    drives.mkdir(parents=True)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (drives / "c:").symlink_to(unrelated)
    monkeypatch.setattr(
        "dunamodmanager.core.services.tool_arguments.find_proton_prefix",
        lambda *args, **kwargs: None if failure == "missing_prefix" else prefix,
    )
    plugin.steam_app_id = "12345"
    if failure == "no_root":
        plugin.deployment_root = None
    tool = replace(
        original,
        runner_type=ToolRunnerType.NATIVE if failure == "native_token" else ToolRunnerType.PROTON,
        command_args='deploy "-root={game_dir_windows}"',
    )
    before_plugin = plugin.to_dict()

    def forbidden_dispatch(*args, **kwargs):
        pytest.fail("Invalid game-root arguments reached process dispatch")

    monkeypatch.setattr(manager.tool_runner_service, "launch_tool", forbidden_dispatch)
    error = FileNotFoundError if failure == "missing_prefix" else ValueError
    with pytest.raises(error):
        manager.launch_tool("test_game", tool.tool_id, tool_override=tool)
    assert tool.command_args == 'deploy "-root={game_dir_windows}"'
    assert plugin.to_dict() == before_plugin
    assert manager._db.tools.list_tools("test_game") == []
