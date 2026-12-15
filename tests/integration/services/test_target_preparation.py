"""Target-specific preparation with real native children and isolated game files."""

import json
import shlex
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.game_hook_service import GameHookService, HookExecutionError
from dunamodmanager.core.services.game_launch_session import GameLaunchState
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def preparation(tmp_path, monkeypatch, request):
    root = tmp_path / "game with spaces"
    (root / "bin").mkdir(parents=True)
    (root / "tools").mkdir()
    trace = tmp_path / "events.jsonl"

    def write_child(path, event, exit_code=0):
        path.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"with open({str(trace)!r}, 'a') as stream:\n"
            f"    stream.write(json.dumps([{event!r}, sys.argv[1:], os.getcwd()]) + '\\n')\n"
            f"raise SystemExit({exit_code})\n"
        )
        path.chmod(0o755)

    tool_path = root / "tools" / "prepare_tool"
    write_child(tool_path, "prepare")
    write_child(root / "bin" / "game", "game")
    plugin_dir = tmp_path / "plugins" / "test_game"
    plugin_dir.mkdir(parents=True)
    game_yaml = plugin_dir / "game.yaml"
    game_yaml.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "game_id": "test_game",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "deployment_root": str(root),
                "exe_names": ["bin/game"],
                "active_launch_target": "prepared",
                "launch_targets": [
                    {
                        "id": "prepared",
                        "name": "Prepared game",
                        "runner": "native",
                        "requires_steam": False,
                        "executable": "bin/game",
                        "working_dir": "bin",
                        "command_args": '--modded "two words"',
                        "pre_launch_tools": ["prepare"],
                    },
                    {
                        "id": "vanilla",
                        "name": "Vanilla",
                        "runner": "native",
                        "requires_steam": False,
                        "executable": "bin/game",
                    },
                ],
            }
        )
    )
    tools_yaml = plugin_dir / "tools.yaml"
    tools_yaml.write_text(
        yaml.safe_dump(
            {
                "tools": [
                    {
                        "id": "prepare",
                        "name": "Prepare assets",
                        "match": {"exe_names": ["prepare_tool"]},
                        "config": {
                            "executable_path": "tools/prepare_tool",
                            "runner_type": "native",
                            "deployment_strategy": "game_directory",
                            "working_dir": ".",
                            "command_args": 'deploy "--root={game_dir}"',
                        },
                    }
                ]
            }
        )
    )
    plugin = BaseGamePlugin.from_dict(yaml.safe_load(game_yaml.read_text()))
    loader = ToolConfigLoader(bundled_dir=plugin_dir.parent, user_dir=tmp_path / "overrides")
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_hook_service.ToolConfigLoader", lambda: loader
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _: tmp_path / "staging")
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "tool_logs")
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    runner = ToolRunnerService()
    launcher = GameLauncherService(db=db, tool_runner=runner)
    try:
        yield SimpleNamespace(
            plugin=plugin,
            root=root,
            trace=trace,
            db=db,
            runner=runner,
            launcher=launcher,
            hook=GameHookService(db, runner),
            tool_path=tool_path,
            write_child=write_child,
            configs=(game_yaml, tools_yaml),
        )
    finally:
        launcher.close()
        runner.close(terminate=True)


def events(scenario):
    return [json.loads(line) for line in scenario.trace.read_text().splitlines()]


def test_unregistered_game_local_preparation_runs_before_active_target_without_installation(
    preparation,
):
    scenario = preparation
    before = {path: path.read_bytes() for path in scenario.root.rglob("*") if path.is_file()}
    config_before = {path: path.read_bytes() for path in scenario.configs}
    with scenario.db.get_connection() as connection:
        database_before = list(connection.iterdump())
    result = scenario.launcher.launch_game("test_game")
    state = scenario.launcher.wait_for_launch("test_game", timeout=5)
    assert state.state == GameLaunchState.EXITED
    assert result.target.id == "prepared"
    assert result.pre_launch_tools_ran == ["Prepare assets"]
    assert events(scenario) == [
        ["prepare", ["deploy", f"--root={scenario.root}"], str(scenario.root / "tools")],
        ["game", ["--modded", "two words"], str(scenario.root / "bin")],
    ]
    assert scenario.db.tools.list_tools("test_game") == []
    with scenario.db.get_connection() as connection:
        assert list(connection.iterdump()) == database_before
    assert {
        path: path.read_bytes() for path in scenario.root.rglob("*") if path.is_file()
    } == before
    assert {path: path.read_bytes() for path in scenario.configs} == config_before


def test_nonzero_required_preparation_cannot_be_made_optional(preparation):
    scenario = preparation
    scenario.write_child(scenario.tool_path, "prepare", exit_code=17)
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game(
            "test_game", optional_tool_ids=frozenset({"prepare", "game_local_prepare"})
        )
    assert [event[0] for event in events(scenario)] == ["prepare"]
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED
    process = scenario.runner.get_process_state("test_game", "game_local_prepare")
    assert process.returncode == 17


def test_missing_required_executable_prevents_game_dispatch(preparation):
    scenario = preparation
    scenario.tool_path.unlink()
    with pytest.raises(FileNotFoundError):
        scenario.launcher.launch_game(
            "test_game", optional_tool_ids=frozenset({"prepare", "game_local_prepare"})
        )
    assert not scenario.trace.exists()
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED


def test_executable_is_rechecked_after_preparation(preparation):
    scenario = preparation
    selected = scenario.root / "bin/game"
    outside = scenario.root.parent / "external"
    scenario.write_child(outside, "external")
    original = outside.read_bytes()
    outside.chmod(0o600)
    with scenario.tool_path.open("w") as script:
        script.write(
            f"#!{sys.executable}\n"
            "from pathlib import Path\n"
            f"selected = Path({str(selected)!r})\n"
            "selected.unlink()\n"
            f"selected.symlink_to({str(outside)!r})\n"
        )

    with pytest.raises(PermissionError, match="changed during preparation"):
        scenario.launcher.launch_game("test_game")

    assert not scenario.trace.exists()
    assert outside.stat().st_mode & 0o777 == 0o600
    assert outside.read_bytes() == original
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED


def test_unusable_required_executable_cannot_bypass_native_preflight(preparation):
    scenario = preparation
    scenario.tool_path.chmod(0o644)
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game(
            "test_game",
            ignore_validation_errors=True,
            optional_tool_ids=frozenset({"game_local_prepare"}),
        )
    assert not scenario.trace.exists()
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED
    assert scenario.tool_path.stat().st_mode & 0o111 == 0


def test_disabled_registered_source_blocks_required_target(preparation):
    scenario = preparation
    candidate = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])[0]
    uid = local_mod_identity(scenario.db, "test_game").mod_uid
    scenario.db.save_local_file("test_game", uid, "package.zip", ModStatus.DISABLED)
    saved = replace(candidate, tool_id="saved_prepare", mod_uid=uid, executable_path="prepare_tool")
    scenario.db.tools.save_tool(saved)
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game("test_game", optional_tool_ids=frozenset({saved.tool_id}))
    assert not scenario.trace.exists()
    assert scenario.db.tools.get_tool("test_game", saved.tool_id).mod_uid == uid


def test_ambiguous_required_registrations_prevent_game_dispatch(preparation):
    scenario = preparation
    candidate = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])[0]
    for tool_id in ("first", "second"):
        scenario.db.tools.save_tool(replace(candidate, tool_id=tool_id))
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game("test_game", optional_tool_ids=frozenset({"first", "second"}))
    assert not scenario.trace.exists()
    assert len(scenario.db.tools.list_tools("test_game")) == 2


def test_generic_registration_needs_explicit_hook_setting_to_satisfy_target(preparation):
    scenario = preparation
    config_root = scenario.configs[1].parent.parent
    discovery = ToolDiscoveryService(ToolConfigLoader(bundled_dir=config_root), scenario.db)
    uid = local_mod_identity(scenario.db, "test_game").mod_uid
    staged = scenario.root.parent / "package"
    staged.mkdir()
    # A generic scan can suggest this filename, but the registration only approves manual use.
    scenario.write_child(staged / "prepare_tool", "package")
    candidates = discovery.discover_tools_in_staging("test_game", uid, "Package", staged, False)
    assert len(candidates) == 1
    candidate = candidates[0]
    assert not candidate.is_pre_launch
    scenario.db.tools.save_tool(candidate)

    (fallback,) = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])
    assert fallback.executable_path == str(scenario.tool_path)

    approved = replace(candidate, is_pre_launch=True, command_args="--user-args")
    scenario.db.tools.save_tool(approved)
    (selected,) = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])
    assert selected.tool_id == approved.tool_id
    assert selected.mod_uid == uid
    assert selected.command_args == "--user-args"


def test_registered_required_prehook_executes_once_and_preserves_user_arguments(preparation):
    scenario = preparation
    candidate = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])[0]
    saved = replace(
        candidate,
        tool_id="saved_prepare",
        is_pre_launch=True,
        command_args=shlex.join(["custom", "value with spaces"]),
    )
    scenario.db.tools.save_tool(saved)
    scenario.launcher.launch_game("test_game")
    assert scenario.launcher.wait_for_launch("test_game", 5).state == GameLaunchState.EXITED
    observed = events(scenario)
    assert [event[0] for event in observed] == ["prepare", "game"]
    assert observed[0][1] == ["custom", "value with spaces"]
    assert scenario.db.tools.get_tool("test_game", saved.tool_id).command_args == saved.command_args


@pytest.mark.parametrize("blank_args", ["", "   "])
def test_legacy_blank_required_arguments_fail_without_rewriting_registration(
    preparation, blank_args
):
    scenario = preparation
    candidate = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])[0]
    saved = replace(candidate, tool_id="saved_prepare", command_args=blank_args)
    scenario.db.tools.save_tool(saved)
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game(
            "test_game", optional_tool_ids=frozenset({saved.tool_id}), ignore_validation_errors=True
        )
    assert not scenario.trace.exists()
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED
    assert scenario.db.tools.get_tool("test_game", saved.tool_id).command_args == blank_args


def test_explicit_vanilla_target_does_not_require_unregistered_local_tool(preparation):
    scenario = preparation
    scenario.tool_path.unlink()
    result = scenario.launcher.launch_game("test_game", target_id="vanilla")
    assert scenario.launcher.wait_for_launch("test_game", 5).state == GameLaunchState.EXITED
    assert result.target.id == "vanilla"
    assert result.pre_launch_tools_ran == []
    assert events(scenario) == [["game", [], str(scenario.root / "bin")]]


def test_target_app_identity_reaches_pre_and_post_hooks_without_mutating_plugin(
    preparation, monkeypatch
):
    scenario = preparation
    scenario.plugin.steam_app_id = "11111"
    scenario.plugin.launch_targets[0].steam_app_id = "22222"
    candidate = scenario.hook.resolve_required_tools(scenario.plugin, ["prepare"])[0]
    scenario.db.tools.save_tool(replace(candidate, tool_id="saved_prepare", is_post_launch=True))
    before = scenario.plugin.to_dict()
    original_run = GameHookService.run
    observed_contexts = []

    def run(service, plugin, *args, **kwargs):
        observed_contexts.append(plugin.steam_app_id)
        return original_run(service, plugin, *args, **kwargs)

    monkeypatch.setattr(GameHookService, "run", run)
    result = scenario.launcher.launch_game("test_game")
    assert scenario.launcher.wait_for_launch("test_game", 5).state == GameLaunchState.EXITED
    assert result.target.steam_app_id == "22222"
    assert observed_contexts == ["22222", "22222"]
    assert [event[0] for event in events(scenario)] == ["prepare", "game", "prepare"]
    assert scenario.plugin.to_dict() == before


def test_unknown_target_requirement_prevents_game_dispatch(preparation):
    scenario = preparation
    scenario.plugin.launch_targets[0].pre_launch_tools = ["unknown_tool"]
    with pytest.raises(HookExecutionError):
        scenario.launcher.launch_game("test_game")
    assert not scenario.trace.exists()
    assert scenario.launcher.get_launch_state("test_game").state == GameLaunchState.FAILED


@pytest.mark.parametrize("missing", ["database", "runner"])
def test_required_target_rejects_missing_launch_services(preparation, missing):
    scenario = preparation
    launcher = GameLauncherService(
        db=None if missing == "database" else scenario.db,
        tool_runner=None if missing == "runner" else scenario.runner,
    )
    try:
        with pytest.raises(RuntimeError):
            launcher.launch_game("test_game")
        assert not scenario.trace.exists()
        assert launcher.get_launch_state("test_game").state == GameLaunchState.FAILED
    finally:
        launcher.close()
