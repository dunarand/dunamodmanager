"""Unit tests for ToolRunnerService command generation, path resolution, and process lifecycle."""

import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.models.enums import ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    HardlinkStrategy,
    SymlinkStrategy,
    compute_file_sha256,
)
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService


def test_tool_runner_path_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service = ToolRunnerService()

    staging_dir = tmp_path / "staging" / "example_tool"
    staging_dir.mkdir(parents=True)
    staged_exe = staging_dir / "ExampleTool.exe"
    staged_exe.write_text("dummy binary")

    deployment_root = tmp_path / "game"
    deployment_root.mkdir(parents=True)
    deployed_exe = deployment_root / "bin" / "x64" / "engine_hook.exe"
    deployed_exe.parent.mkdir(parents=True)
    deployed_exe.write_text("dummy hook")

    standalone_exe = tmp_path / "opt" / "tool.exe"
    standalone_exe.parent.mkdir(parents=True)
    standalone_exe.write_text("dummy standalone")

    # 1. Mod-backed isolated
    tool_isolated = Tool(
        tool_id="example_tool",
        game_id="test_game",
        mod_uid="29f598e6-5565-5b00-9107-5012adc17ec9",
        name="ExampleTool",
        executable_path="ExampleTool.exe",
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )
    resolved = service.resolve_executable_path(
        tool_isolated, deployment_root=deployment_root, staging_dir=staging_dir
    )
    assert resolved == staged_exe

    # 2. Mod-backed deployed
    tool_deployed = Tool(
        tool_id="hook",
        game_id="test_game",
        mod_uid="6dcf3a00-ca67-5330-b45d-a0288305979e",
        name="Engine Hook",
        executable_path="bin/x64/engine_hook.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
    )
    staged_hook = staging_dir / tool_deployed.executable_path
    staged_hook.parent.mkdir(parents=True)
    staged_hook.write_text("dummy hook")
    DeploymentManifest(
        mod_uid=tool_deployed.mod_uid,
        file_name="tool.zip",
        deployed_files=[DeploymentRecord("bin/x64/engine_hook.exe", "copy")],
    ).save(staging_dir / ".dmm_manifest.json")
    resolved_hook = service.resolve_executable_path(
        tool_deployed, deployment_root=deployment_root, staging_dir=staging_dir
    )
    assert resolved_hook == deployed_exe

    # 3. Standalone absolute path
    tool_standalone = Tool(
        tool_id="standalone",
        game_id="test_game",
        mod_uid=None,
        name="Standalone Tool",
        executable_path=str(standalone_exe),
    )
    resolved_standalone = service.resolve_executable_path(
        tool_standalone, deployment_root=deployment_root
    )
    assert resolved_standalone == standalone_exe

    # 4. Mod-backed isolated with mismatched staging_dir path falls back to mod_uid staging folder
    staging_root = tmp_path / "staging_root" / "test_game"
    real_mod_dir = staging_root / "Save_Editor_29f598e6-5565-5b00-9107-5012adc17ec9"
    real_mod_dir.mkdir(parents=True)
    real_exe = real_mod_dir / "CP2077SaveEditor.exe"
    real_exe.write_text("binary")

    from dunamodmanager.core.config import config

    monkeypatch.setattr(config, "get_game_staging_dir", lambda game_id: staging_root)

    tool_mismatched = Tool(
        tool_id="example_tool_save_editor",
        game_id="test_game",
        mod_uid="29f598e6-5565-5b00-9107-5012adc17ec9",
        name="Save_Editor__Project_ExampleTool-SimpleGUI_ (CP2077SaveEditor)",
        executable_path="CP2077SaveEditor.exe",
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )
    bogus_staging_dir = tmp_path / "bogus_dir"
    resolved_fallback = service.resolve_executable_path(
        tool_mismatched, staging_dir=bogus_staging_dir
    )
    assert resolved_fallback == real_exe


@pytest.fixture
def deployed_tool(tmp_path: Path):
    staging = tmp_path / "staging"
    game = tmp_path / "game"
    staging.mkdir()
    game.mkdir()
    (staging / "loader.exe").write_text("loader")
    (game / "loader.exe").symlink_to(staging / "loader.exe")
    (game / "companion.dat").write_text("game companion")
    tool = Tool(
        tool_id="loader",
        game_id="test_game",
        name="Loader",
        mod_uid="00000000-0000-0000-0000-000000000001",
        executable_path="loader.exe",
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        runner_type=ToolRunnerType.NATIVE,
    )
    manifest = DeploymentManifest(
        mod_uid=tool.mod_uid,
        file_name="tool.zip",
        deployed_files=[DeploymentRecord("loader.exe", "symlink")],
    )
    manifest.save(staging / ".dmm_manifest.json")
    return tool, game, staging, manifest


def test_deployed_loader_keeps_game_path_and_companions(deployed_tool):
    tool, game, staging, _ = deployed_tool
    runner = ToolRunnerService()
    executable = runner.resolve_executable_path(tool, game, staging)
    working_dir = runner.resolve_working_directory(tool, executable, game)

    assert executable == game / "loader.exe"
    assert executable.is_symlink()
    assert executable.read_text() == "loader"
    assert (executable.parent / "companion.dat").read_text() == "game companion"
    assert (working_dir / "companion.dat").read_text() == "game companion"
    assert runner.build_launch_command(tool, executable, steam_app_id="999999")[-1] == str(
        game / "loader.exe"
    )


@pytest.mark.parametrize(
    "state", ["disabled", "empty", "missing", "superseded", "foreign", "other_root"]
)
def test_deployed_tool_rejects_inactive_or_missing_executable(deployed_tool, state):
    tool, game, staging, manifest = deployed_tool
    if state == "disabled":
        (staging / ".dmm_manifest.json").unlink()
        (game / "loader.exe").unlink()
        (game / "loader.exe").write_text("another provider")
    elif state == "missing":
        (game / "loader.exe").unlink()
    else:
        if state == "empty":
            manifest.deployed_files.clear()
        elif state == "superseded":
            manifest.deployed_files[0].strategy = "superseded"
        elif state == "foreign":
            manifest.mod_uid = "00000000-0000-0000-0000-000000000002"
        elif state == "other_root":
            manifest.deployed_files[0].target_root = "user_documents"
        manifest.save(staging / ".dmm_manifest.json")
    assert (staging / "loader.exe").is_file()
    with pytest.raises(FileNotFoundError):
        ToolRunnerService().resolve_executable_path(tool, game, staging)


def test_tool_uses_actual_manifest_destination(deployed_tool):
    tool, game, staging, manifest = deployed_tool
    (game / "loader.exe").rename(game / "renamed_loader.exe")
    manifest.deployed_files[0].source_rel_path = "loader.exe"
    manifest.deployed_files[0].rel_path = "renamed_loader.exe"
    manifest.save(staging / ".dmm_manifest.json")
    assert (
        ToolRunnerService().resolve_executable_path(tool, game, staging)
        == game / "renamed_loader.exe"
    )


def test_deployed_hook_locates_manifest_when_staging_not_supplied(deployed_tool, monkeypatch):
    tool, game, staging, _ = deployed_tool
    from dunamodmanager.core.config import config

    mod_staging = staging.with_name(f"Tool_{tool.mod_uid}")
    staging.rename(mod_staging)
    (game / "loader.exe").unlink()
    (game / "loader.exe").symlink_to(mod_staging / "loader.exe")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda game_id: mod_staging.parent)
    assert ToolRunnerService().resolve_executable_path(tool, game) == game / "loader.exe"


@pytest.mark.parametrize("path", ["../outside.exe", "/outside.exe", "C:\\outside.exe"])
def test_mod_backed_tool_rejects_nonrelative_paths(deployed_tool, path):
    tool, game, staging, _ = deployed_tool
    tool.executable_path = path
    with pytest.raises(ValueError):
        ToolRunnerService().resolve_executable_path(tool, game, staging)


def test_isolated_tool_rejects_escaping_symlink(deployed_tool):
    tool, game, staging, _ = deployed_tool
    tool.deployment_strategy = ToolDeploymentStrategy.ISOLATED
    (staging / "loader.exe").unlink()
    (staging / "loader.exe").symlink_to(game / "companion.dat")
    with pytest.raises(ValueError):
        ToolRunnerService().resolve_executable_path(tool, game, staging)


@pytest.mark.parametrize("strategy", list(ToolDeploymentStrategy))
def test_relative_working_directory_follows_executable(deployed_tool, strategy):
    tool, game, staging, _ = deployed_tool
    tool.deployment_strategy = strategy
    tool.working_dir = "workspace"
    root = staging if strategy == ToolDeploymentStrategy.ISOLATED else game
    (root / "workspace").mkdir()
    runner = ToolRunnerService()
    executable = runner.resolve_executable_path(tool, game, staging)
    assert runner.resolve_working_directory(tool, executable, game) == root / "workspace"
    tool.working_dir = "game_dir"
    assert runner.resolve_working_directory(tool, executable, game) == game
    with pytest.raises(ValueError):
        runner.resolve_working_directory(tool, executable)


def test_missing_custom_working_directory_fails(deployed_tool):
    tool, game, _, _ = deployed_tool
    tool.working_dir = "missing"
    with pytest.raises(FileNotFoundError):
        ToolRunnerService().resolve_working_directory(tool, game / "loader.exe", game)


@pytest.mark.parametrize("strategy_name", ["symlink", "hardlink", "copy", "legacy_copy"])
def test_deployed_tool_rejects_executable_replaced_by_another_provider(
    deployed_tool, strategy_name
):
    tool, game, staging, manifest = deployed_tool
    source = staging / "loader.exe"
    destination = game / "loader.exe"
    strategy = {
        "symlink": SymlinkStrategy(),
        "hardlink": HardlinkStrategy(),
        "copy": CopyStrategy(),
        "legacy_copy": CopyStrategy(),
    }[strategy_name]
    destination.unlink()
    strategy.deploy(source, destination, game)
    manifest.deployed_files[0].strategy = (
        "copy" if strategy_name == "legacy_copy" else strategy_name
    )
    if strategy_name == "copy":
        manifest.deployed_files[0].sha256 = compute_file_sha256(source)
    manifest.save(staging / ".dmm_manifest.json")
    runner = ToolRunnerService()
    assert runner.resolve_executable_path(tool, game, staging) == destination

    competitor = staging.parent / "other_provider"
    competitor.mkdir()
    competitor_exe = competitor / "loader.exe"
    competitor_exe.write_text("other tool")
    strategy.deploy(competitor_exe, destination, game)
    assert destination.read_text() == "other tool"
    assert source.read_text() == "loader"
    with pytest.raises(FileNotFoundError):
        runner.resolve_executable_path(tool, game, staging)


def test_copy_tool_validates_recorded_deployed_bytes(deployed_tool):
    tool, game, staging, manifest = deployed_tool
    source = staging / "loader.exe"
    destination = game / "loader.exe"
    destination.unlink()
    CopyStrategy().deploy(source, destination, game)
    manifest.deployed_files[0].strategy = "copy"
    manifest.deployed_files[0].sha256 = compute_file_sha256(source)
    manifest.save(staging / ".dmm_manifest.json")
    source.write_text("edited staging version")
    runner = ToolRunnerService()
    assert runner.resolve_executable_path(tool, game, staging) == destination
    assert destination.read_text() == "loader"
    destination.write_text("changed deployed bytes")
    with pytest.raises(FileNotFoundError):
        runner.resolve_executable_path(tool, game, staging)


def test_tool_runner_command_generation(tmp_path: Path) -> None:
    service = ToolRunnerService()
    fake_exe = tmp_path / "test.exe"
    fake_exe.write_text("binary")

    # 1. Native command
    tool_native = Tool(
        tool_id="native_tool",
        game_id="test_game",
        name="Native Tool",
        executable_path=str(fake_exe),
        command_args="--flag value",
        runner_type=ToolRunnerType.NATIVE,
    )
    cmd = service.build_launch_command(tool_native, fake_exe)
    assert cmd == [str(fake_exe), "--flag", "value"]

    # 2. Proton command with protontricks-launch
    tool_proton = Tool(
        tool_id="proton_tool",
        game_id="test_game",
        name="Proton Tool",
        executable_path=str(fake_exe),
        command_args="-opt",
        runner_type=ToolRunnerType.PROTON,
    )
    with patch("shutil.which") as mock_which:
        mock_which.side_effect = lambda cmd: (
            "/usr/bin/protontricks-launch" if cmd == "protontricks-launch" else None
        )
        proton_cmd = service.build_launch_command(tool_proton, fake_exe, steam_app_id="1091500")
        assert proton_cmd == [
            "/usr/bin/protontricks-launch",
            "--appid",
            "1091500",
            str(fake_exe),
            "-opt",
        ]

    # 3. Proton command missing steam_app_id raises ValueError
    with pytest.raises(ValueError, match="Steam App ID is not configured"):
        service.build_launch_command(tool_proton, fake_exe, steam_app_id=None)

    # 4. Custom command interpolation
    tool_custom = Tool(
        tool_id="custom_tool",
        game_id="test_game",
        name="Custom Tool",
        executable_path=str(fake_exe),
        command_args="echo %exe% in %game_dir%",
        runner_type=ToolRunnerType.CUSTOM,
    )
    custom_cmd = service.build_launch_command(
        tool_custom, fake_exe, deployment_root="/games/test_game"
    )
    assert custom_cmd == ["echo", str(fake_exe), "in", "/games/test_game"]


def test_tool_runner_launch_and_tracking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Use python executable as a safe test binary
    service = ToolRunnerService()
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: log_dir)

    tool = Tool(
        tool_id="echo_tool",
        game_id="test_game",
        name="Echo Tool",
        executable_path=sys.executable,
        command_args="-c \"print('Hello from tool')\"",
        runner_type=ToolRunnerType.NATIVE,
    )

    proc = service.launch_tool(tool)
    assert isinstance(proc, subprocess.Popen)
    assert service.is_running("test_game", "echo_tool") or proc.poll() is not None

    # Wait for short script to complete
    proc.wait(timeout=5)
    service.wait_for_tool("test_game", "echo_tool", 5)
    assert not service.is_running("test_game", "echo_tool")

    log_path = service.get_tool_log_path("test_game", "echo_tool")
    assert log_path.exists()
    content = log_path.read_text(encoding="utf-8")
    assert "Hello from tool" in content
    assert "Launching tool: Echo Tool" in content


def test_tool_runner_is_flatpak_steam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    flatpak_app = fake_home / ".var" / "app" / "com.valvesoftware.Steam"
    flatpak_steam_data = flatpak_app / "data" / "Steam"
    native_steam = fake_home / ".local" / "share" / "Steam"

    # 1. No directories exist at all
    assert ToolRunnerService.is_flatpak_steam() is False

    # 2. Only empty flatpak config exists (like an abandoned or partial directory)
    (flatpak_app / "config").mkdir(parents=True)
    assert ToolRunnerService.is_flatpak_steam() is False

    # 3. Flatpak steam data exists and native steam does not
    flatpak_steam_data.mkdir(parents=True)
    assert ToolRunnerService.is_flatpak_steam() is True

    # 4. Game is inside flatpak Steam hierarchy
    game_in_flatpak = flatpak_app / "games" / "Test Game"
    game_in_flatpak.mkdir(parents=True)
    assert ToolRunnerService.is_flatpak_steam(game_in_flatpak) is True

    # 5. Both flatpak and native steam exist, no process running -> defaults to native (False)
    game_in_native = native_steam / "steamapps" / "common" / "Test Game"
    game_in_native.mkdir(parents=True)
    assert ToolRunnerService.is_flatpak_steam() is False

    # 6. Game is explicitly in native Steam directory -> False
    assert ToolRunnerService.is_flatpak_steam(game_in_native) is False

    # 7. Secondary drive when native Steam exists and not in flatpak vdf -> False
    secondary_game = tmp_path / "mnt" / "games" / "steamapps" / "common" / "Test Game"
    secondary_game.mkdir(parents=True)
    assert ToolRunnerService.is_flatpak_steam(secondary_game) is False

    # 8. Secondary drive when referenced in Flatpak libraryfolders.vdf -> True
    vdf_file = flatpak_steam_data / "steamapps" / "libraryfolders.vdf"
    vdf_file.parent.mkdir(parents=True, exist_ok=True)
    vdf_file.write_text(
        f'"libraryfolders" {{ "1" {{ "path" "{tmp_path / "mnt" / "games"}" }} }}',
        encoding="utf-8",
    )
    assert ToolRunnerService.is_flatpak_steam(secondary_game) is True


@pytest.mark.parametrize("legacy_flatpak_vdf", [False, True])
def test_tool_runner_distinguishes_native_and_flatpak_secondary_libraries(
    tmp_path, monkeypatch, legacy_flatpak_vdf
):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    native = home / ".local/share/Steam/steamapps"
    flatpak = home / ".var/app/com.valvesoftware.Steam/data/Steam/steamapps"
    native.mkdir(parents=True)
    flatpak.mkdir(parents=True)

    flatpak_library = tmp_path / "drive" / "Library"
    native_library = flatpak_library.with_name("LibraryNative")
    flatpak_game = flatpak_library / "steamapps/common/test_game"
    native_game = native_library / "steamapps/common/test_game"
    flatpak_game.mkdir(parents=True)
    native_game.mkdir(parents=True)
    flatpak_alias = tmp_path / "flatpak-drive-alias"
    flatpak_alias.symlink_to(flatpak_library, target_is_directory=True)

    flatpak_entry = (
        f'"1" "{flatpak_alias}"'
        if legacy_flatpak_vdf
        else f'"1" {{ "path" "{flatpak_alias}" "label" "{native_library}" }}'
    )
    (flatpak / "libraryfolders.vdf").write_text(
        f'"libraryfolders" {{\n// "0" {{ "path" "{native_library}" }}\n{flatpak_entry}\n}}',
        encoding="utf-8",
    )
    (native / "libraryfolders.vdf").write_text(
        f'"libraryfolders" {{ "1" {{ "path" "{native_library}" }} }}',
        encoding="utf-8",
    )
    proc_entry = tmp_path / "proc" / "123"
    proc_entry.mkdir(parents=True)
    (proc_entry / "cmdline").write_bytes(b"flatpak\0run\0com.valvesoftware.Steam\0")
    glob = Path.glob
    monkeypatch.setattr(
        Path,
        "glob",
        lambda path, pattern: iter([proc_entry]) if path == Path("/proc") else glob(path, pattern),
    )

    assert ToolRunnerService.is_flatpak_steam() is True
    assert ToolRunnerService.is_flatpak_steam(native_game) is False
    assert ToolRunnerService.is_flatpak_steam(flatpak_game) is True


def test_resolve_working_directory_rejects_parent_traversal(tmp_path: Path) -> None:
    exe = tmp_path / "sub" / "tool.sh"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    tool = Tool("trav", "test_game", "Trav", str(exe), working_dir="../..")
    with pytest.raises(ValueError, match="parent directories"):
        ToolRunnerService().resolve_working_directory(tool, exe, tmp_path)


def test_standalone_relative_executable_requires_game_root() -> None:
    tool = Tool("rel", "test_game", "Rel", "sub/tool.sh", runner_type=ToolRunnerType.NATIVE)
    with pytest.raises(ValueError, match="without a configured game root"):
        ToolRunnerService().resolve_executable_path(tool, deployment_root=None)


def test_custom_runner_requires_exe_placeholder(tmp_path: Path) -> None:
    target = tmp_path / "not_executable.txt"
    target.write_text("plain text", encoding="utf-8")
    tool = Tool(
        "custom",
        "test_game",
        "Custom",
        str(target),
        runner_type=ToolRunnerType.CUSTOM,
        command_args=f"{sys.executable} -c 'print(1)'",
    )
    with pytest.raises(ValueError, match="%exe%"):
        ToolRunnerService().launch_tool(tool)


def test_tool_log_path_normalizes_game_domain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = BaseGamePlugin(game_id="Test Game", domain_name="test_game", display_name="Test Game")
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda gid: plugin if gid in ("Test Game", "test_game") else None,
    )
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path)
    assert ToolRunnerService.get_tool_log_path(
        "Test Game", "mytool"
    ) == ToolRunnerService.get_tool_log_path("test_game", "mytool")
