"""Unit tests for GameLauncherService target resolution, fallback, and tool hooks."""

from __future__ import annotations

import os
import stat
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.detection import detect_game_plugin_data
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRecord, LaunchTarget
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.game_launch_session import GameLaunchState
from dunamodmanager.core.services.game_launcher_service import GameLauncherService


@pytest.fixture
def launcher_service() -> GameLauncherService:
    proton_svc = MagicMock()
    proton_svc.is_running.return_value = False
    proton_svc.is_steam_running.return_value = True
    return GameLauncherService(proton_service=proton_svc)


@pytest.fixture
def launch_dispatch(launcher_service, monkeypatch):
    popen = MagicMock()
    steam_uri = MagicMock(return_value=True)
    monkeypatch.setattr("subprocess.Popen", popen)
    monkeypatch.setattr("webbrowser.open", steam_uri)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_libraries", lambda: [])
    try:
        yield launcher_service, popen, steam_uri
    finally:
        launcher_service.close()


@pytest.mark.parametrize("target_id", [None, "direct"])
@pytest.mark.parametrize("windows_present", [False, True])
def test_direct_launch_selects_installed_native_candidate(
    launch_dispatch, tmp_path, target_id, windows_present
):
    service, popen, steam_uri = launch_dispatch
    windows = tmp_path / "game.exe"
    native = tmp_path / "game.x86_64"
    if windows_present:
        windows.write_bytes(b"MZ")
    native.write_text("#!/bin/sh\nexit 0\n")
    native.chmod(0o755)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=tmp_path,
        launch_method="direct",
        steam_app_id="12345",
        exe_names=[windows.name, native.name],
    )
    plugin_registry.register(plugin)

    result = service.launch_game(plugin.game_id, target_id=target_id)

    assert result.target.id == "direct"
    assert not result.used_fallback
    popen.assert_called_once_with([str(native)], cwd=str(tmp_path))
    steam_uri.assert_not_called()
    service.proton_service.launch_proton_executable.assert_not_called()


@pytest.mark.parametrize("runner", ["direct", "native"])
def test_detected_mixed_game_resolves_native_candidate(tmp_path, launcher_service, runner):
    root = tmp_path / "Synthetic Mixed Game"
    root.mkdir()
    (root / "a.exe").touch()
    native = root / "z.x86_64"
    native.touch()
    plugin = detect_game_plugin_data(root)
    plugin.launch_method = runner

    _, executable, _, _ = launcher_service.resolve_launch_target(plugin, target_id=runner)
    assert executable == native


@pytest.mark.parametrize("use_active_target", [False, True])
def test_selected_target_uses_its_own_executable_and_arguments(
    launch_dispatch, tmp_path, use_active_target
):
    service, popen, steam_uri = launch_dispatch
    vanilla = tmp_path / "game"
    vanilla.touch()
    selected = tmp_path / "alternate"
    selected.touch()
    target = LaunchTarget(
        id="alternate",
        name="Alternate",
        runner="direct",
        executable=selected.name,
        command_args='--profile "two words"',
        default=True,
        requires_steam=False,
    )
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=tmp_path,
        exe_names=[vanilla.name, selected.name],
        preferred_exe=vanilla.name,
        launch_targets=[target],
        active_launch_target=target.id if use_active_target else None,
    )
    plugin_registry.register(plugin)
    target_id = None if use_active_target else target.id

    assert service.launch_game(plugin.game_id, target_id=target_id).target.id == target.id
    popen.assert_called_once_with([str(selected), "--profile", "two words"], cwd=str(tmp_path))
    service.wait_for_launch(plugin.game_id, timeout=2)

    selected.unlink()
    with pytest.raises(FileNotFoundError, match=selected.name):
        service.launch_game(plugin.game_id, target_id=target_id)
    assert popen.call_count == 1
    steam_uri.assert_not_called()


@pytest.mark.parametrize("selection", ["explicit", "active", "auto"])
def test_vanilla_steam_target_dispatches_uri_with_direct_default(
    launch_dispatch, tmp_path, selection
):
    service, popen, steam_uri = launch_dispatch
    native = tmp_path / "game"
    if selection != "auto":
        native.touch()
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=tmp_path,
        launch_method="direct",
        steam_app_id="12345",
        exe_names=[native.name],
        active_launch_target="vanilla" if selection == "active" else None,
    )
    plugin_registry.register(plugin)

    result = service.launch_game(
        plugin.game_id, target_id="vanilla" if selection == "explicit" else None
    )

    assert result.target.runner == "steam"
    assert result.used_fallback is (selection == "auto")
    steam_uri.assert_called_once_with("steam://rungameid/12345")
    popen.assert_not_called()
    service.proton_service.launch_proton_executable.assert_not_called()


@pytest.mark.parametrize("permissions", [0o644, 0o755])
@pytest.mark.parametrize("runner", ["steam", "direct", "native", "proton"])
def test_non_steam_windows_game_needs_runner_setup(launch_dispatch, tmp_path, permissions, runner):
    service, popen, steam_uri = launch_dispatch
    root = tmp_path / "test_game"
    root.mkdir()
    exe = root / "Game.EXE"
    exe.write_bytes(b"MZ" + b"\0" * 60)
    exe.chmod(permissions)
    plugin = detect_game_plugin_data(root)
    assert plugin.launch_method == "steam"
    assert plugin.steam_app_id is None
    assert plugin.exe_names == [exe.name]
    plugin.launch_method = runner
    plugin_registry.register(plugin)

    with pytest.raises(ValueError, match="Steam App ID") as error:
        service.launch_game(plugin.game_id)

    assert "Preferences" in str(error.value)
    assert "launcher" in str(error.value)
    assert service.get_launch_state(plugin.game_id).state == GameLaunchState.FAILED
    popen.assert_not_called()
    steam_uri.assert_not_called()
    service.proton_service.launch_proton_executable.assert_not_called()


def test_unavailable_steam_dispatch_never_runs_windows_executable(
    launch_dispatch, tmp_path, monkeypatch
):
    service, popen, steam_uri = launch_dispatch
    steam_uri.return_value = False
    monkeypatch.setattr("shutil.which", lambda _: None)
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")
    exe.chmod(0o755)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=tmp_path,
        steam_app_id="12345",
        exe_names=[exe.name],
    )
    plugin_registry.register(plugin)

    with pytest.raises(ValueError, match="choose Proton"):
        service.launch_game(plugin.game_id)

    steam_uri.assert_called_once_with("steam://rungameid/12345")
    popen.assert_not_called()
    service.proton_service.launch_proton_executable.assert_not_called()


@pytest.mark.parametrize("target_app_id", [" 23456 ", "   "])
def test_selected_proton_target_uses_configured_app_and_executable(
    launch_dispatch, tmp_path, target_app_id
):
    service, popen, steam_uri = launch_dispatch
    root = tmp_path / "install"
    working_dir = root / "bin"
    working_dir.mkdir(parents=True)
    exe = working_dir / "game.exe"
    exe.write_bytes(b"MZ")
    target = LaunchTarget(
        id="windows",
        name="Windows",
        runner="proton",
        executable="bin/game.exe",
        steam_app_id=target_app_id,
        command_args="--launch",
        working_dir="bin",
        env_vars={"TEST_LAUNCH": "1"},
    )
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=root,
        steam_app_id="34567",
        launch_method="direct",
        exe_names=[exe.relative_to(root).as_posix()],
        launch_targets=[target],
    )
    plugin_registry.register(plugin)

    result = service.launch_game(plugin.game_id, target_id=target.id)

    assert result.target.id == target.id
    assert not result.used_fallback
    dispatch = service.proton_service.launch_proton_executable
    dispatch.assert_called_once()
    assert dispatch.call_args.kwargs["steam_app_id"] == (target_app_id.strip() or "34567")
    assert dispatch.call_args.kwargs["executable_path"] == exe
    assert dispatch.call_args.kwargs["working_dir"] == working_dir
    assert dispatch.call_args.kwargs["args"] == target.command_args
    assert dispatch.call_args.kwargs["env_overrides"] == target.env_vars
    assert dispatch.call_args.kwargs["require_initialized_prefix"] is True
    popen.assert_not_called()
    steam_uri.assert_not_called()


def test_windows_launch_infers_proton_from_steam_installation(
    launch_dispatch, tmp_path, monkeypatch
):
    service, popen, steam_uri = launch_dispatch
    steam_root = tmp_path / "library"
    steamapps = steam_root / "steamapps"
    install = steamapps / "common" / "Test Game"
    install.mkdir(parents=True)
    exe = install / "game.exe"
    exe.write_bytes(b"MZ")
    (steamapps / "appmanifest_23456.acf").write_text(
        '"AppState" { "appid" "23456" "installdir" "Test Game" }', encoding="utf-8"
    )
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_libraries", lambda: [steam_root])
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=install,
        launch_method="native",
        exe_names=[exe.name],
    )
    plugin_registry.register(plugin)

    result = service.launch_game(plugin.game_id)

    assert not result.used_fallback
    dispatch = service.proton_service.launch_proton_executable
    dispatch.assert_called_once()
    assert dispatch.call_args.kwargs["steam_app_id"] == "23456"
    assert dispatch.call_args.kwargs["executable_path"] == exe
    popen.assert_not_called()
    steam_uri.assert_not_called()


def test_effective_launch_targets_synthesis() -> None:
    # 1. Steam plugin
    p_steam = BaseGamePlugin(
        game_id="game_steam",
        domain_name="game_steam",
        display_name="Game Steam",
        launch_method="steam",
        steam_app_id="111",
    )
    targets = p_steam.get_effective_launch_targets()
    assert len(targets) == 1
    assert targets[0].id == "steam"
    assert targets[0].runner == "steam"
    assert targets[0].default is True

    # 2. Proton plugin with steam_app_id
    p_proton = BaseGamePlugin(
        game_id="game_proton",
        domain_name="game_proton",
        display_name="Game Proton",
        launch_method="proton",
        preferred_exe="loader.exe",
        steam_app_id="222",
    )
    targets_p = p_proton.get_effective_launch_targets()
    assert len(targets_p) == 2
    assert targets_p[0].id == "proton"
    assert targets_p[0].runner == "proton"
    assert targets_p[0].executable == "loader.exe"
    assert targets_p[0].default is True
    assert targets_p[1].id == "vanilla"
    assert targets_p[1].runner == "steam"
    assert targets_p[1].default is False

    # 3. Explicit targets take precedence
    custom_target = LaunchTarget(
        id="custom_loader",
        name="Custom Loader",
        runner="proton",
        executable="custom.exe",
        default=True,
    )
    p_custom = BaseGamePlugin(
        game_id="game_custom",
        domain_name="game_custom",
        display_name="Game Custom",
        launch_targets=[custom_target],
    )
    assert p_custom.get_effective_launch_targets() == [custom_target]


def test_plugin_serialization_roundtrip_with_launch_targets() -> None:
    target = LaunchTarget(
        id="loader_id",
        name="Loader Target",
        runner="proton",
        executable="bin/loader.exe",
        command_args="--test",
        default=True,
        requires_steam=True,
        env_vars={"KEY": "VAL"},
    )
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        launch_targets=[target],
        active_launch_target="loader_id",
    )

    data = plugin.to_dict()
    assert data["active_launch_target"] == "loader_id"
    assert len(data["launch_targets"]) == 1
    assert data["launch_targets"][0]["id"] == "loader_id"

    loaded = BaseGamePlugin.from_dict(data)
    assert loaded.active_launch_target == "loader_id"
    assert len(loaded.launch_targets) == 1
    assert loaded.launch_targets[0].id == "loader_id"
    assert loaded.launch_targets[0].executable == "bin/loader.exe"
    assert loaded.launch_targets[0].env_vars == {"KEY": "VAL"}


def test_symlink_non_dereferencing_executable_resolution(
    launch_dispatch, tmp_path, monkeypatch
) -> None:
    """A managed loader runs by its deployment path and gains only owner execute."""
    launcher_service, popen, _ = launch_dispatch
    staging_root = tmp_path / "staging"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda *_args, **_kw: staging_root)
    uid = "00000000-0000-4000-8000-000000000001"
    package = staging_root / f"loader_{uid}"
    package.mkdir(parents=True)
    real_exe = package / "source.sh"
    real_exe.write_text("#!/bin/sh\nexit 0\n")
    real_exe.chmod(0o600)
    manifest = DeploymentManifest(
        uid, "loader.zip", [DeploymentRecord("loader.sh", "symlink", "source.sh")]
    )
    manifest.save(package / ".dmm_manifest.json")

    dep_root = tmp_path / "game_root"
    dep_root.mkdir(parents=True)
    symlinked_exe = dep_root / "loader.sh"
    os.symlink(real_exe, symlinked_exe)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=dep_root,
        launch_method="native",
        preferred_exe=symlinked_exe.name,
    )
    plugin_registry.register(plugin)

    target, resolved_exe, used_fallback, _ = launcher_service.resolve_launch_target(plugin)

    assert target.id == "native"
    assert used_fallback is False
    assert resolved_exe == symlinked_exe
    launcher_service.launch_game(plugin.game_id)
    assert popen.call_args.args[0] == [str(symlinked_exe)]
    assert popen.call_args.kwargs["cwd"] == str(dep_root)
    assert stat.S_IMODE(real_exe.stat().st_mode) == 0o700
    assert symlinked_exe.readlink() == real_exe
    launcher_service.wait_for_launch(plugin.game_id, timeout=2)


@pytest.mark.parametrize("runner", ["native", "direct"])
@pytest.mark.parametrize("layout", ["outside_leaf", "outside_parent", "staging_without_record"])
def test_unmanaged_executable_links_are_rejected(
    launch_dispatch, tmp_path, monkeypatch, runner, layout
):
    service, popen, steam_uri = launch_dispatch
    root = tmp_path / "game"
    root.mkdir()
    staging = tmp_path / "staging"
    monkeypatch.setattr(config, "get_game_staging_dir", lambda *_args, **_kw: staging)
    source_dir = (
        staging / "package_00000000-0000-4000-8000-000000000001"
        if layout == "staging_without_record"
        else tmp_path / "outside"
    )
    source_dir.mkdir(parents=True)
    outside = source_dir / "loader.sh"
    content = "#!/bin/sh\nexit 0\n"
    outside.write_text(content)
    outside.chmod(0o600)
    if layout == "outside_parent":
        (root / "bin").symlink_to(source_dir, target_is_directory=True)
        name = "bin/loader.sh"
    else:
        name = outside.name
        (root / name).symlink_to(outside)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=root,
        launch_method=runner,
        preferred_exe=name,
        steam_app_id="12345",
    )
    plugin_registry.register(plugin)

    with pytest.raises(PermissionError):
        service.launch_game(plugin.game_id)

    popen.assert_not_called()
    steam_uri.assert_not_called()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_text() == content


def test_native_launch_leaves_unselected_loaders_alone(launch_dispatch, tmp_path):
    service, popen, _ = launch_dispatch
    root = tmp_path / "game"
    root.mkdir()
    executable = root / "game.sh"
    sibling = root / "start_game_bepinex.sh"
    outside = tmp_path / "outside.sh"
    for path in (executable, sibling, outside):
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o600)
    (root / "run_bepinex.sh").symlink_to(outside)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=root,
        launch_method="native",
        exe_names=[executable.name],
    )
    plugin_registry.register(plugin)

    service.launch_game(plugin.game_id)
    service.wait_for_launch(plugin.game_id, timeout=2)

    assert popen.call_args.args[0] == [str(executable)]
    assert stat.S_IMODE(executable.stat().st_mode) == 0o700
    assert stat.S_IMODE(sibling.stat().st_mode) == 0o600
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_text() == "#!/bin/sh\nexit 0\n"


def test_native_launch_does_not_chmod_shared_inode(launch_dispatch, tmp_path):
    service, popen, _ = launch_dispatch
    root = tmp_path / "game"
    root.mkdir()
    outside = tmp_path / "shared.sh"
    outside.write_text("#!/bin/sh\nexit 0\n")
    outside.chmod(0o600)
    (root / "loader.sh").hardlink_to(outside)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=root,
        launch_method="native",
        preferred_exe="loader.sh",
    )
    plugin_registry.register(plugin)

    with pytest.raises(PermissionError):
        service.launch_game(plugin.game_id)

    popen.assert_not_called()
    assert stat.S_IMODE(outside.stat().st_mode) == 0o600
    assert outside.read_text() == "#!/bin/sh\nexit 0\n"


def test_native_launch_rejects_intra_package_double_hop_symlink(launch_dispatch, tmp_path):
    service, popen, _ = launch_dispatch
    root = tmp_path / "game"
    staging = tmp_path / "staging"
    mod_uid = "3939f9a2-5806-4475-b053-65f95f97fd01"
    package = staging / f"Mod_{mod_uid}"
    root.mkdir()
    package.mkdir(parents=True)
    real_target = package / "real_loader.sh"
    real_target.write_text("#!/bin/sh\nexit 0\n")
    real_target.chmod(0o600)
    hop = package / "loader.sh"
    hop.symlink_to(real_target)
    (root / "loader.sh").symlink_to(hop)
    DeploymentManifest(
        mod_uid,
        "mod.zip",
        [DeploymentRecord("loader.sh", "symlink", "loader.sh")],
    ).save(package / ".dmm_manifest.json")

    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=root,
        staging_root=staging,
        launch_method="native",
        preferred_exe="loader.sh",
    )
    plugin_registry.register(plugin)

    with pytest.raises(PermissionError):
        service.launch_game(plugin.game_id)

    popen.assert_not_called()
    assert stat.S_IMODE(real_target.stat().st_mode) == 0o600


def test_smart_vanilla_fallback_in_auto_mode(
    launcher_service: GameLauncherService, tmp_path: Path
) -> None:
    dep_root = tmp_path / "game_root"
    dep_root.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=dep_root,
        launch_method="proton",
        preferred_exe="missing_loader.exe",
        steam_app_id="12345",
    )

    # In Auto mode (target_id=None, active_launch_target=None), missing loader falls back to vanilla
    target, resolved_exe, used_fallback, reason = launcher_service.resolve_launch_target(plugin)

    assert used_fallback is True
    assert target.id == "vanilla"
    assert target.runner == "steam"
    assert resolved_exe is None
    assert "Falling back to vanilla Steam launch" in reason


def test_explicit_missing_target_raises_error(
    launcher_service: GameLauncherService, tmp_path: Path
) -> None:
    dep_root = tmp_path / "game_root"
    dep_root.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=dep_root,
        launch_method="proton",
        preferred_exe="missing_loader.exe",
        steam_app_id="12345",
    )

    # When user explicitly asks for 'proton' target, do NOT silently fall back
    with pytest.raises(FileNotFoundError, match="Could not locate game executable"):
        launcher_service.resolve_launch_target(plugin, target_id="proton")


def test_is_game_running_detection(launcher_service: GameLauncherService, tmp_path: Path) -> None:
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        launch_method="proton",
        preferred_exe="loader.exe",
        deployment_root=tmp_path,
    )

    with patch.object(plugin_registry, "get_plugin", return_value=plugin):
        # 1. Not running
        assert launcher_service.is_game_running("test_game") is False

        # 2. Running in ProtonExecutionService
        launcher_service.proton_service.is_running.return_value = True
        assert launcher_service.is_game_running("test_game") is True
        launcher_service.proton_service.is_running.return_value = False

        # 3. Running as tracked child process
        mock_proc = MagicMock()
        mock_proc.poll.return_value = None
        launcher_service._active_processes["test_game"] = mock_proc
        assert launcher_service.is_game_running("test_game") is True

        # When process exits
        mock_proc.poll.return_value = 0
        assert launcher_service.is_game_running("test_game") is False


def test_close_disables_proton_process_service(launcher_service):
    launcher_service.close()
    launcher_service.close()

    launcher_service.proton_service.process_service.close.assert_called_once_with()


def test_resolve_launch_target_normalizes_display_name_plugin_game_id(
    launcher_service: GameLauncherService, tmp_path: Path
) -> None:
    from dunamodmanager.core.models.tool import Tool
    from dunamodmanager.core.plugins.models import LaunchTarget

    loader = tmp_path / "loader.sh"
    loader.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    loader.chmod(0o755)
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=tmp_path,
        launch_targets=[
            LaunchTarget(
                id="custom_loader", name="Custom Loader", runner="native", executable="missing.sh"
            )
        ],
    )
    saved_tool = Tool(
        tool_id="custom_loader",
        game_id="test_game",
        name="Custom Loader",
        executable_path=str(loader),
    )
    tools_repo = MagicMock()
    tools_repo.get_tool.side_effect = lambda gid, tid: (
        saved_tool if (gid, tid) == ("test_game", "custom_loader") else None
    )
    runner = MagicMock()
    runner.resolve_executable_path.return_value = loader

    target, exe_path, fallback, _ = launcher_service.resolve_launch_target(
        plugin, target_id="custom_loader", db=tools_repo, tool_runner=runner
    )
    assert target.id == "custom_loader"
    assert exe_path == loader
    assert fallback is False


def test_launch_target_working_dir_rejects_traversal(tmp_path: Path) -> None:
    from dunamodmanager.core.services.game_launcher_service import _resolve_target_working_dir

    with pytest.raises(ValueError, match="traverse parent directories"):
        _resolve_target_working_dir(tmp_path, "../escape", tmp_path)


def test_finished_process_probe_keeps_newer_launch_tracked(launch_dispatch, tmp_path, monkeypatch):
    service, popen, _ = launch_dispatch
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        preferred_exe="game",
        deployment_root=tmp_path,
    )
    executable = tmp_path / "game"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(service, "_start_reaper", lambda *_: None)
    checking_old = Event()
    release_old = Event()

    def poll_old():
        checking_old.set()
        assert release_old.wait(5)
        return 0

    old = MagicMock()
    old.poll.side_effect = poll_old
    new = MagicMock()
    new.poll.return_value = None
    popen.side_effect = [old, new]
    service._launch_executable(plugin, tmp_path)
    with ThreadPoolExecutor() as worker:
        checking = worker.submit(service.is_game_running, plugin.game_id)
        try:
            assert checking_old.wait(5)
            service._launch_executable(plugin, tmp_path)
        finally:
            release_old.set()
        checking.result(timeout=5)
    assert service.is_game_running(plugin.game_id)


@pytest.mark.parametrize("override", [False, True])
def test_launch_handles_unexpected_plugins_sync_failure(
    launch_dispatch, tmp_path, monkeypatch, override
):
    from dunamodmanager.core.plugins.models import DeployOrderConfig
    from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService

    service, popen, _ = launch_dispatch
    executable = tmp_path / "game"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    plugin = BaseGamePlugin(
        "test_game",
        "test_game",
        "Test Game",
        deployment_root=tmp_path,
        launch_method="direct",
        exe_names=["game"],
        deploy_order=DeployOrderConfig(enabled=True, strategy="plugins_txt"),
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    monkeypatch.setattr(
        PluginsTxtSyncService, "sync_plugins_txt", MagicMock(side_effect=OSError("disk full"))
    )
    if override:
        service.launch_game("test_game", db=MagicMock(), ignore_validation_errors=True)
        popen.assert_called_once()
    else:
        with pytest.raises(OSError, match="disk full"):
            service.launch_game("test_game", db=MagicMock())
        popen.assert_not_called()
