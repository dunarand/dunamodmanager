from pathlib import Path

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import (
    find_proton_prefix,
    find_wine_user_dir,
    get_resolved_game_logs,
    resolve_portable_path,
    to_portable_plugin_path,
)
from dunamodmanager.core.services.logging.discovery import LogDiscoveryService


def test_find_wine_user_dir(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    users_dir = pfx / "drive_c" / "users"
    users_dir.mkdir(parents=True)

    # Empty
    assert find_wine_user_dir(pfx) is None

    # Public only -> None
    (users_dir / "Public").mkdir()
    assert find_wine_user_dir(pfx) is None

    # steamuser present -> steamuser
    (users_dir / "steamuser").mkdir()
    res = find_wine_user_dir(pfx)
    assert res == users_dir / "steamuser"


def test_resolve_portable_path_with_prefix(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    user_dir = pfx / "drive_c" / "users" / "steamuser"
    local_app_data = user_dir / "AppData" / "Local"
    local_app_data.mkdir(parents=True)

    dep_root = tmp_path / "game_root"
    dep_root.mkdir()

    # 1. Expand %LOCALAPPDATA%
    win_path = "%LOCALAPPDATA%/REDEngine/ReportQueue"
    resolved = resolve_portable_path(win_path, prefix_dir=pfx, deployment_root=dep_root)
    expected = local_app_data / "REDEngine" / "ReportQueue"
    assert resolved == expected

    # 2. Expand relative mod path
    rel_path = "engine/logs"
    res_rel = resolve_portable_path(rel_path, prefix_dir=pfx, deployment_root=dep_root)
    assert res_rel == dep_root / "engine" / "logs"

    # 3. Expand drive letter C:/Games
    drive_path = "C:/Games/Test Game"
    res_drive = resolve_portable_path(drive_path, prefix_dir=pfx)
    assert res_drive == pfx / "drive_c" / "Games" / "Test Game"


def test_find_proton_prefix_relative(tmp_path: Path) -> None:
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / "Test Game"
    game_dir.mkdir(parents=True)

    pfx_dir = steamapps / "compatdata" / "701101" / "pfx"
    pfx_dir.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        steam_app_id="701101",
    )

    found = find_proton_prefix(plugin)
    assert found == pfx_dir


def test_custom_proton_prefix_takes_precedence_over_a_stale_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dunamodmanager.core.services.proton.execution import ProtonExecutionService

    app_id = "701101"
    game_dir = tmp_path / "steamapps" / "common" / "Fixture"
    game_dir.mkdir(parents=True)
    (tmp_path / "steamapps" / "compatdata" / app_id / "pfx").mkdir(parents=True)
    compatdata = tmp_path / "Custom Prefix" / app_id
    base = tmp_path / "Custom Prefix"
    localconfig = tmp_path / "userdata" / "1" / "config" / "localconfig.vdf"
    localconfig.parent.mkdir(parents=True)
    options = rf"STEAM_COMPAT_DATA_PATH=\"{base}/${{STEAM_COMPAT_APP_ID}}\" %command%"
    localconfig.write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { '
        f'"apps" {{ "{app_id}" {{ "LaunchOptions" "{options}" }} }} '
        "} } } }"
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.steam.vdf.find_steam_roots", lambda: [tmp_path]
    )
    monkeypatch.setenv("STEAM_COMPAT_DATA_PATH", str(tmp_path / "inherited"))
    plugin = BaseGamePlugin(
        game_id="fixture",
        domain_name="fixture",
        display_name="Fixture",
        deployment_root=game_dir,
        steam_app_id=app_id,
    )

    assert find_proton_prefix(plugin, allow_simulation=False) is None

    custom = compatdata / "pfx"
    custom.mkdir(parents=True)
    assert find_proton_prefix(plugin, allow_simulation=False) == custom
    service = ProtonExecutionService()
    assert service.build_launch_environment(plugin, app_id)["STEAM_COMPAT_DATA_PATH"] == str(
        compatdata
    )


def test_get_resolved_game_logs(tmp_path: Path) -> None:
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / "Test Game"
    game_dir.mkdir(parents=True)

    pfx_dir = steamapps / "compatdata" / "701101" / "pfx"
    user_dir = pfx_dir / "drive_c" / "users" / "steamuser"
    local_dir = user_dir / "AppData" / "Local" / "REDEngine"
    local_dir.mkdir(parents=True)

    # Make mod log folder
    (game_dir / "r6" / "logs").mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        steam_app_id="701101",
        game_log_dirs=["%LOCALAPPDATA%/REDEngine"],
        mod_log_dirs=["r6/logs", "missing/dir"],
    )

    resolved = get_resolved_game_logs(plugin)

    assert len(resolved["engine"]) == 1
    assert resolved["engine"][0]["exists"] is True
    assert resolved["engine"][0]["path"] == local_dir

    assert len(resolved["mod"]) == 2
    assert resolved["mod"][0]["exists"] is True
    assert resolved["mod"][0]["path"] == game_dir / "r6" / "logs"
    assert resolved["mod"][1]["exists"] is False


def test_to_portable_plugin_path(tmp_path: Path) -> None:
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / "Test Game"
    game_dir.mkdir(parents=True)

    pfx_dir = steamapps / "compatdata" / "701101" / "pfx"
    user_dir = pfx_dir / "drive_c" / "users" / "steamuser"
    local_dir = user_dir / "AppData" / "Local" / "REDEngine" / "ReportQueue"
    local_dir.mkdir(parents=True)

    roaming_dir = user_dir / "AppData" / "Roaming" / "TestGame"
    roaming_dir.mkdir(parents=True)

    temp_file = user_dir / "AppData" / "Local" / "Temp" / "crash.log"
    temp_file.parent.mkdir(parents=True, exist_ok=True)

    prog_data = pfx_dir / "drive_c" / "ProgramData" / "GOG.com"
    prog_data.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        steam_app_id="701101",
    )

    # Relative to game dir
    assert to_portable_plugin_path(game_dir / "r6" / "logs", plugin) == "r6/logs"
    assert to_portable_plugin_path(game_dir / "engine" / "tools", plugin) == "engine/tools"

    # In Local AppData
    assert to_portable_plugin_path(local_dir, plugin) == "%LOCALAPPDATA%/REDEngine/ReportQueue"

    # In Temp
    assert to_portable_plugin_path(temp_file, plugin) == "%TEMP%/crash.log"

    # In Roaming AppData
    assert to_portable_plugin_path(roaming_dir, plugin) == "%APPDATA%/TestGame"

    # In ProgramData
    assert to_portable_plugin_path(prog_data, plugin) == "%PROGRAMDATA%/GOG.com"

    # Unrelated absolute path
    other_path = tmp_path / "somewhere" / "else"
    assert to_portable_plugin_path(other_path, plugin) == other_path.resolve().as_posix()


def test_resolve_portable_path_xdg_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Ensure no environment overrides are set
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    home = Path.home()
    expected_config = home / ".config" / "unity3d" / "TestStudio" / "TestGame"
    expected_data = home / ".local" / "share" / "TestGame" / "ErrorLogs"
    expected_state = home / ".local" / "state" / "game" / "state.log"
    expected_cache = home / ".cache" / "game" / "cache.log"
    expected_home = home / "Games"

    # $VAR syntax
    assert resolve_portable_path("$XDG_CONFIG_HOME/unity3d/TestStudio/TestGame") == expected_config
    assert resolve_portable_path("$XDG_DATA_HOME/TestGame/ErrorLogs") == expected_data
    assert resolve_portable_path("$XDG_STATE_HOME/game/state.log") == expected_state
    assert resolve_portable_path("$XDG_CACHE_HOME/game/cache.log") == expected_cache
    assert resolve_portable_path("$HOME/Games") == expected_home

    # ${VAR} syntax
    assert (
        resolve_portable_path("${XDG_CONFIG_HOME}/unity3d/TestStudio/TestGame") == expected_config
    )
    assert resolve_portable_path("${XDG_DATA_HOME}/TestGame/ErrorLogs") == expected_data


def test_resolve_portable_path_xdg_env_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom_cfg = tmp_path / "custom_config"
    custom_data = tmp_path / "custom_data"
    custom_state = tmp_path / "custom_state"
    custom_cache = tmp_path / "custom_cache"

    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_cfg))
    monkeypatch.setenv("XDG_DATA_HOME", str(custom_data))
    monkeypatch.setenv("XDG_STATE_HOME", str(custom_state))
    monkeypatch.setenv("XDG_CACHE_HOME", str(custom_cache))

    assert (
        resolve_portable_path("$XDG_CONFIG_HOME/testgame/logs")
        == (custom_cfg / "testgame" / "logs").resolve()
    )
    assert (
        resolve_portable_path("${XDG_DATA_HOME}/game/data")
        == (custom_data / "game" / "data").resolve()
    )
    assert (
        resolve_portable_path("$XDG_STATE_HOME/state.log") == (custom_state / "state.log").resolve()
    )
    assert (
        resolve_portable_path("$XDG_CACHE_HOME/cache.log") == (custom_cache / "cache.log").resolve()
    )


def test_to_portable_plugin_path_xdg_and_roundtrip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom_cfg = tmp_path / "custom_config"
    custom_data = tmp_path / "custom_data"
    custom_cfg.mkdir(parents=True)
    custom_data.mkdir(parents=True)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_cfg))
    monkeypatch.setenv("XDG_DATA_HOME", str(custom_data))

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="Test Unity Game",
        domain_name="test_unity_game",
        display_name="Test Unity Game",
        deployment_root=game_dir,
        steam_app_id="1030300",
    )

    testgame_log_dir = custom_cfg / "unity3d" / "TestStudio" / "TestGame"
    testgame_log_dir.mkdir(parents=True)

    portable_str = to_portable_plugin_path(testgame_log_dir, plugin)
    assert portable_str == "$XDG_CONFIG_HOME/unity3d/TestStudio/TestGame"

    # Bidirectional roundtrip
    resolved = resolve_portable_path(portable_str)
    assert resolved == testgame_log_dir.resolve()
    assert to_portable_plugin_path(resolved, plugin) == portable_str

    # Test XDG_DATA_HOME portable path
    data_log_dir = custom_data / "TestPublisher" / "TestSim" / "Logs"
    data_log_dir.mkdir(parents=True)
    assert (
        to_portable_plugin_path(data_log_dir, plugin) == "$XDG_DATA_HOME/TestPublisher/TestSim/Logs"
    )


def test_get_resolved_game_logs_native_linux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom_cfg = tmp_path / "custom_config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(custom_cfg))

    game_dir = tmp_path / "TestUnityGame"
    game_dir.mkdir(parents=True)

    unity_log_dir = custom_cfg / "unity3d" / "TestStudio" / "TestGame"
    unity_log_dir.mkdir(parents=True)

    bepinex_log_dir = game_dir / "BepInEx"
    bepinex_log_dir.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id="Test Unity Game",
        domain_name="test_unity_game",
        display_name="Test Unity Game",
        deployment_root=game_dir,
        steam_app_id="1030300",
        game_log_dirs=["$XDG_CONFIG_HOME/unity3d/TestStudio/TestGame"],
        mod_log_dirs=["BepInEx", "BepInEx/LogOutput.log"],
    )

    resolved = get_resolved_game_logs(plugin)

    assert len(resolved["engine"]) == 1
    assert resolved["engine"][0]["exists"] is True
    assert resolved["engine"][0]["path"] == unity_log_dir.resolve()

    assert len(resolved["mod"]) == 2
    assert resolved["mod"][0]["exists"] is True
    assert resolved["mod"][0]["path"] == bepinex_log_dir.resolve()
    assert resolved["mod"][1]["exists"] is False


def test_resolve_portable_path_unresolved_without_prefix(tmp_path: Path) -> None:
    dep_root = tmp_path / "game"
    dep_root.mkdir()

    # Windows environment variables without a prefix must return None, not join onto deployment_root
    assert (
        resolve_portable_path("%LOCALAPPDATA%/Game/Logs", prefix_dir=None, deployment_root=dep_root)
        is None
    )
    assert (
        resolve_portable_path("%APPDATA%/Game", prefix_dir=None, deployment_root=dep_root) is None
    )
    assert (
        resolve_portable_path("C:/Game/crash.log", prefix_dir=None, deployment_root=dep_root)
        is None
    )

    # Normal relative paths still resolve against deployment_root
    assert (
        resolve_portable_path("logs/game.log", prefix_dir=None, deployment_root=dep_root)
        == (dep_root / "logs/game.log").resolve()
    )

    # In plugin logs, unresolvable paths must report path: None, exists: False
    plugin = BaseGamePlugin(
        game_id="Test Game",
        domain_name="testgame",
        display_name="Test Game",
        deployment_root=dep_root,
        game_log_dirs=["%LOCALAPPDATA%/TestGame/Logs"],
        mod_log_dirs=["C:/Games/TestGame/mods.log"],
    )
    logs = get_resolved_game_logs(plugin, read_only=True)
    assert logs["engine"][0]["path"] is None
    assert logs["engine"][0]["exists"] is False
    assert logs["mod"][0]["path"] is None
    assert logs["mod"][0]["exists"] is False


@pytest.mark.parametrize("read_only", [False, True])
def test_plugin_log_glob_controls_temp_file_discovery(tmp_path, read_only):
    temp = tmp_path / "Temp"
    temp.mkdir()
    for name in ("sample-engine.txt", "other-engine.txt", "crash.json"):
        (temp / name).write_text("test log")
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Sample Game",
        deployment_root=tmp_path,
        game_log_dirs=["Temp", "Temp/*sample-engine*.*"],
    )
    discovery = LogDiscoveryService(read_only=read_only)

    assert set(discovery.scan_candidate_files(plugin)) == {
        (temp / "sample-engine.txt", "engine"),
        (temp / "crash.json", "engine"),
    }
    plugin.game_log_dirs.pop()
    assert discovery.scan_candidate_files(plugin) == [(temp / "crash.json", "engine")]


def test_resolve_portable_path_rejects_escape_and_missing_deployment_root(
    tmp_path: Path,
) -> None:
    """Relative target paths cannot escape deployment_root or resolve against cwd."""
    from dunamodmanager.core.plugins.models import TargetRootConfig

    dep_root = tmp_path / "games" / "nested" / "sample_game"
    dep_root.mkdir(parents=True)

    assert resolve_portable_path("../../escaped_target", deployment_root=dep_root) is None
    assert resolve_portable_path("sub/dir", deployment_root=None) is None
    assert (
        resolve_portable_path("sub/../ok", deployment_root=dep_root) == (dep_root / "ok").resolve()
    )

    plugin = BaseGamePlugin(
        game_id="sample",
        domain_name="sample",
        display_name="Sample",
        deployment_root=None,
        target_roots={
            "rel": TargetRootConfig(id="rel", label="Rel", path="sub"),
            "escape": TargetRootConfig(id="escape", label="Escape", path="../../escaped_target"),
        },
    )
    resolved_none = plugin.resolve_target_roots()
    assert "game_root" not in resolved_none
    assert "rel" not in resolved_none
    assert "escape" not in resolved_none

    plugin.deployment_root = dep_root
    resolved_with_root = plugin.resolve_target_roots()
    assert resolved_with_root["game_root"] == dep_root.resolve()
    assert resolved_with_root["rel"] == (dep_root / "sub").resolve()
    assert "escape" not in resolved_with_root


def test_find_proton_prefix_searches_custom_steam_libraries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """find_proton_prefix discovers prefixes located in config.custom_steam_libraries."""
    from dunamodmanager.core import config as config_mod

    custom_lib = tmp_path / "extra_steam_lib"
    pfx = custom_lib / "steamapps" / "compatdata" / "88888" / "pfx"
    pfx.mkdir(parents=True)
    game_dir = tmp_path / "standalone_game"
    game_dir.mkdir()

    monkeypatch.setattr(config_mod.config, "custom_steam_libraries", [str(custom_lib)])
    monkeypatch.delenv("STEAM_COMPAT_DATA_PATH", raising=False)
    plugin = BaseGamePlugin(
        game_id="standalone",
        domain_name="standalone",
        display_name="Standalone",
        deployment_root=game_dir,
        steam_app_id="88888",
    )
    assert find_proton_prefix(plugin, allow_simulation=False) == pfx


def test_find_proton_prefix_discovers_flatpak_data_steam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """find_proton_prefix discovers compatdata under Flatpak Steam's data/Steam path."""
    home = tmp_path / "home"
    pfx = (
        home
        / ".var"
        / "app"
        / "com.valvesoftware.Steam"
        / "data"
        / "Steam"
        / "steamapps"
        / "compatdata"
        / "99999"
        / "pfx"
    )
    pfx.mkdir(parents=True)
    game_dir = tmp_path / "test_game"
    game_dir.mkdir()

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr("dunamodmanager.core.services.steam.vdf.find_steam_roots", lambda: [])
    monkeypatch.delenv("STEAM_COMPAT_DATA_PATH", raising=False)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        steam_app_id="99999",
    )
    assert find_proton_prefix(plugin, allow_simulation=False) == pfx


def test_ambient_steam_compat_data_path_is_ignored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambient host STEAM_COMPAT_DATA_PATH is never inherited into unrelated games."""
    from dunamodmanager.core.plugins.paths import resolve_compatdata_override

    ambient = tmp_path / "ambient_compat"
    (ambient / "pfx").mkdir(parents=True)
    game_dir = tmp_path / "test_game"
    game_dir.mkdir()
    monkeypatch.setenv("STEAM_COMPAT_DATA_PATH", str(ambient))
    monkeypatch.setattr("dunamodmanager.core.services.steam.vdf.find_steam_roots", lambda: [])

    assert resolve_compatdata_override(None, "701102") is None

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        steam_app_id="701102",
    )
    assert find_proton_prefix(plugin, allow_simulation=False) is None

    override = tmp_path / "override_compat"
    override_pfx = override / "pfx"
    override_pfx.mkdir(parents=True)
    assert (
        resolve_compatdata_override(f'STEAM_COMPAT_DATA_PATH="{override}" %command%', "701102")
        == override
    )
    localconfig = tmp_path / "steam" / "userdata" / "1" / "config" / "localconfig.vdf"
    localconfig.parent.mkdir(parents=True)
    localconfig.write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { '
        f'"apps" {{ "701102" {{ '
        f'"LaunchOptions" "STEAM_COMPAT_DATA_PATH=\\"{override}\\" %command%" }} }} '
        "} } } }",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.steam.vdf.find_steam_roots", lambda: [tmp_path / "steam"]
    )
    assert find_proton_prefix(plugin, allow_simulation=False) == override_pfx
