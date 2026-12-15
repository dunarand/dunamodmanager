"""Unit tests for staging isolation when mods are configured as isolated tools."""

from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
from dunamodmanager.core.services.tool_discovery_service import ToolDiscoveryService
from dunamodmanager.core.staging import stage_mod


def test_stage_mod_isolated_tool(tmp_path: Path) -> None:
    mod_dir = tmp_path / "staging" / "tool_86cbd242-da56-5c14-91ce-4ee3a107d035"
    mod_dir.mkdir(parents=True)
    exe_file = mod_dir / "ExampleTool.exe"
    exe_file.write_text("dummy binary")
    sub_dll = mod_dir / "lib" / "helper.dll"
    sub_dll.parent.mkdir()
    sub_dll.write_text("dummy dll")

    deployment_root = tmp_path / "game_root"
    deployment_root.mkdir(parents=True)

    mock_plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )

    # 1. Stage in isolated mode
    deployed = stage_mod(mod_dir, deployment_root, plugin=mock_plugin, is_isolated_tool=True)
    assert deployed == []

    # 2. Verify game root has NO files or symlinks
    assert not (deployment_root / "ExampleTool.exe").exists()
    assert not (deployment_root / "lib").exists()

    # 3. Verify manifest was written with 0 deployed files
    manifest_path = mod_dir / ".dmm_manifest.json"
    assert manifest_path.exists()
    manifest = DeploymentManifest.load(manifest_path)
    assert manifest is not None
    assert len(manifest.deployed_files) == 0

    # 4. Now stage normally (non-isolated) to verify regular deployment
    deployed_normal = stage_mod(
        mod_dir, deployment_root, plugin=mock_plugin, is_isolated_tool=False
    )
    assert len(deployed_normal) == 2
    assert (deployment_root / "ExampleTool.exe").exists()
    assert (deployment_root / "lib" / "helper.dll").exists()

    # 5. Switch back to isolated: must clean up deployed files from game directory
    deployed_switched = stage_mod(
        mod_dir, deployment_root, plugin=mock_plugin, is_isolated_tool=True
    )
    assert deployed_switched == []
    assert not (deployment_root / "ExampleTool.exe").exists()
    assert not (deployment_root / "lib" / "helper.dll").exists()


def test_discover_all_staged_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staging_root = tmp_path / "staging" / "test_game"
    mod_folder = staging_root / "compiler_86cbd242-da56-5c14-91ce-4ee3a107d035" / "engine" / "tools"
    mod_folder.mkdir(parents=True)
    exe_file = mod_folder / "scc.exe"
    exe_file.write_text("binary")

    monkeypatch.setattr(config, "get_game_staging_dir", lambda gid: staging_root)

    discovery = ToolDiscoveryService()
    tools = discovery.discover_all_staged_tools("test_game")
    assert len(tools) == 1
    tool = tools[0]
    assert tool.mod_uid == "86cbd242-da56-5c14-91ce-4ee3a107d035"
    assert "scc" in tool.tool_id
    assert tool.executable_path == "engine/tools/scc.exe"
    assert tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY


def test_discover_all_staged_tools_deduplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging_root = tmp_path / "staging" / "test_game"
    mod_folder = staging_root / "compiler_86cbd242-da56-5c14-91ce-4ee3a107d035" / "engine" / "tools"
    mod_folder.mkdir(parents=True)
    exe_file = mod_folder / "scc.exe"
    exe_file.write_text("binary")

    monkeypatch.setattr(config, "get_game_staging_dir", lambda gid: staging_root)

    discovery = ToolDiscoveryService()
    # Call discover_tools_in_staging and discover_all_staged_tools
    staged_tools = discovery.discover_tools_in_staging(
        "test_game",
        "86cbd242-da56-5c14-91ce-4ee3a107d035",
        "compiler",
        staging_root / "compiler_86cbd242-da56-5c14-91ce-4ee3a107d035",
    )
    assert len(staged_tools) == 1

    all_tools = discovery.discover_all_staged_tools("test_game")
    assert len(all_tools) == 1


def test_discover_tools_in_directory(tmp_path: Path) -> None:
    """Test discovering executables in an external standalone directory."""
    tool_dir = tmp_path / "StandaloneTools"
    tool_dir.mkdir()
    (tool_dir / "ExampleTool.exe").write_text("binary")
    (tool_dir / "run_native.sh").write_text("#!/bin/sh\necho hi")
    (tool_dir / "unins000.exe").write_text("uninstaller")
    (tool_dir / "notes.txt").write_text("documentation")

    discovery = ToolDiscoveryService()
    tools = discovery.discover_tools_in_directory("test_game", tool_dir)

    assert len(tools) == 2
    names = {t.name for t in tools}
    assert any("ExampleTool" in n for n in names)
    assert any("run_native" in n for n in names)

    # Check runners
    exe_tool = next(t for t in tools if t.executable_path.endswith(".exe"))
    assert exe_tool.runner_type == ToolRunnerType.PROTON
    assert exe_tool.working_dir == str(tool_dir.resolve())
    assert exe_tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED

    sh_tool = next(t for t in tools if t.executable_path.endswith(".sh"))
    assert sh_tool.runner_type == ToolRunnerType.NATIVE
    assert sh_tool.working_dir == str(tool_dir.resolve())
