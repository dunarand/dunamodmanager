"""Launch-target resolution against the real game-scoped tool repository."""

from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import LaunchTarget
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from tests.integration.identity_helpers import local_mod_identity


@pytest.fixture
def registered_target(tmp_path, request):
    root = tmp_path / "game"
    root.mkdir()
    target = LaunchTarget(
        id="loader", name="Loader", runner="native", executable="bin/loader", requires_steam=False
    )
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=root,
        launch_targets=[target],
    )
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    runner = ToolRunnerService()
    service = GameLauncherService(db=db, tool_runner=runner)
    try:
        yield db, plugin, target, service
    finally:
        service.close()
        runner.close()


@pytest.mark.parametrize("registration_id", ["loader", "entry"])
def test_registered_target_uses_current_game_repository(
    registered_target, tmp_path, registration_id
):
    db, plugin, target, service = registered_target
    executable = tmp_path / "external" / "loader"
    executable.parent.mkdir()
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    if registration_id == "entry":
        target.id = registration_id
    db.tools.save_tool(
        Tool(
            "loader",
            plugin.game_id,
            "Registered loader",
            str(executable),
            runner_type=ToolRunnerType.CUSTOM,
            command_args="preserved custom command",
        )
    )

    resolved_target, resolved, fallback, _ = service.resolve_launch_target(
        plugin, target_id=target.id
    )

    assert resolved == executable
    assert not fallback
    assert resolved_target.runner == "native"
    assert db.tools.get_tool(plugin.game_id, "loader").command_args == "preserved custom command"


def test_registered_target_does_not_use_another_games_same_id(registered_target, tmp_path):
    db, plugin, target, service = registered_target
    executable = tmp_path / "other_loader"
    executable.write_text("#!/bin/sh\nexit 0\n")
    db.tools.save_tool(Tool(target.id, "other_game", "Other loader", str(executable)))

    with pytest.raises(FileNotFoundError):
        service.resolve_launch_target(plugin, target_id=target.id)

    assert db.tools.list_tools(plugin.game_id) == []
    assert db.tools.get_tool("other_game", target.id).executable_path == str(executable)


def test_native_registered_external_target_runs_with_existing_permissions(
    registered_target, tmp_path, monkeypatch
):
    db, plugin, target, service = registered_target
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    marker = tmp_path / "ran"
    executable = tmp_path / "loader.sh"
    executable.write_text(f"#!/bin/sh\nprintf registered > '{marker}'\n")
    executable.chmod(0o710)
    saved = Tool(target.id, plugin.game_id, "User Loader", str(executable), command_args="--user")
    db.tools.save_tool(saved)

    service.launch_game(plugin.game_id, target_id=target.id)
    service.wait_for_launch(plugin.game_id, timeout=5)

    assert marker.read_text() == "registered"
    assert executable.stat().st_mode & 0o777 == 0o710
    assert db.tools.get_tool(plugin.game_id, target.id).to_dict() == saved.to_dict()


def test_registered_deployed_target_cannot_use_remaining_staged_source(
    registered_target, tmp_path, monkeypatch
):
    db, plugin, target, service = registered_target
    uid = local_mod_identity(db, plugin.game_id).mod_uid
    staging_root = tmp_path / "staging"
    staging = staging_root / f"package_{uid}"
    staging.mkdir(parents=True)
    (staging / "loader").write_text("#!/bin/sh\nexit 0\n")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _game: staging_root)
    db.tools.save_tool(
        Tool(
            target.id,
            plugin.game_id,
            "Deployed loader",
            "loader",
            mod_uid=uid,
            deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        )
    )

    with pytest.raises(FileNotFoundError):
        service.resolve_launch_target(plugin, target_id=target.id)

    assert (staging / "loader").is_file()
    assert not (Path(plugin.deployment_root) / "loader").exists()
