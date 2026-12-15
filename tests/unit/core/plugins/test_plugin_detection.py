from pathlib import Path

from dunamodmanager.core.plugins.detection import (
    detect_game_plugin_data,
    scan_executables,
    standardize_nexus_domain,
)
from dunamodmanager.core.plugins.models import LaunchTarget


def test_standardize_nexus_domain() -> None:
    assert standardize_nexus_domain("Warrior's Quest 3") == "warriorsquest3"
    assert standardize_nexus_domain("Future City 2077") == "futurecity2077"
    assert (
        standardize_nexus_domain("The Ancient Scrolls V: Special Edition")
        == "theancientscrollsvspecialedition"
    )
    assert standardize_nexus_domain("Spacefield") == "spacefield"


def test_scan_executables(tmp_path: Path) -> None:
    game_dir = tmp_path / "TestGame"
    game_dir.mkdir()
    (game_dir / "TestGame.exe").write_text("dummy binary")
    (game_dir / "UnityCrashHandler64.exe").write_text("crash handler")
    (game_dir / "unins000.exe").write_text("uninstaller")

    bin_dir = game_dir / "bin" / "x64"
    bin_dir.mkdir(parents=True)
    (bin_dir / "GameLauncher.exe").write_text("launcher")

    redist = game_dir / "_CommonRedist" / "vcredist.exe"
    redist.parent.mkdir(parents=True)
    redist.write_text("redist")

    exes = scan_executables(game_dir)
    assert "TestGame.exe" in exes
    assert "bin/x64/GameLauncher.exe" in exes
    assert "UnityCrashHandler64.exe" not in exes
    assert "unins000.exe" not in exes
    assert "_CommonRedist/vcredist.exe" not in exes


def test_detect_game_plugin_data_preset_match(tmp_path: Path, test_plugin) -> None:
    app_id = "701101"
    test_plugin.steam_app_id = app_id
    test_plugin.launch_targets = [
        LaunchTarget(id="default", name="Launch", runner="steam", steam_app_id=app_id)
    ]
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / test_plugin.display_name
    game_dir.mkdir(parents=True)
    (game_dir / "SampleGame.exe").write_text("exe")

    (steamapps / f"appmanifest_{app_id}.acf").write_text(
        f''' "AppState"
{{
    "appid" "{app_id}"
    "name" "{test_plugin.display_name}"
    "installdir" "{game_dir.name}"
}}
'''.lstrip(),
        encoding="utf-8",
    )

    plugin = detect_game_plugin_data(game_dir)
    assert plugin.domain_name == test_plugin.domain_name
    assert plugin.steam_app_id == app_id
    assert (
        plugin.cover_url == f"https://cdn.cloudflare.steamstatic.com/steam/apps/{app_id}/header.jpg"
    )
    assert plugin.exe_names == ["SampleGame.exe"]
    assert plugin.deployment_rules == test_plugin.deployment_rules

    standalone = tmp_path / "standalone" / game_dir.name
    standalone.mkdir(parents=True)
    standalone_plugin = detect_game_plugin_data(standalone)
    assert standalone_plugin.deployment_rules == test_plugin.deployment_rules
    assert standalone_plugin.deployment_root == standalone
    assert standalone_plugin.steam_app_id is None
    assert [target.steam_app_id for target in standalone_plugin.launch_targets] == [None]


def test_detect_game_plugin_data_generic_unlisted(tmp_path: Path) -> None:
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    game_dir = common / "Unlisted Game"
    game_dir.mkdir(parents=True)
    (game_dir / "bin").mkdir()
    (game_dir / "bin" / "sample.exe").write_text("exe")
    (game_dir / "bin" / "sample_dx11.exe").write_text("exe")

    (steamapps / "appmanifest_701102.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701102"
\t"name"\t\t"Unlisted Game"
\t"installdir"\t\t"Unlisted Game"
}
""",
        encoding="utf-8",
    )

    plugin = detect_game_plugin_data(game_dir)
    assert plugin.display_name == "Unlisted Game"
    assert plugin.domain_name == "unlistedgame"
    assert plugin.steam_app_id == "701102"
    assert plugin.cover_url == "https://cdn.cloudflare.steamstatic.com/steam/apps/701102/header.jpg"
    assert "bin/sample.exe" in plugin.exe_names
    assert "bin/sample_dx11.exe" in plugin.exe_names


def test_scan_executables_filters_asset_files_and_helpers(tmp_path: Path) -> None:
    game_dir = tmp_path / "Unlisted Game"
    game_dir.mkdir()

    (game_dir / "InstallScript.vdf").write_text("vdf")
    bin_dir = game_dir / "bin"
    bin_dir.mkdir()
    (bin_dir / "sample.exe").write_text("sample")
    (bin_dir / "sample_dx11.exe").write_text("sample dx11")
    (bin_dir / "DisplayAppInfo.xml").write_text("xml")

    data_dir = game_dir / "Data"
    data_dir.mkdir()
    (data_dir / "Assets.pak").write_text("pak")
    (data_dir / "Engine.pak").write_text("pak")

    launcher_dir = game_dir / "Launcher"
    launcher_dir.mkdir()
    (launcher_dir / "GameLauncher.exe").write_text("launcher")
    (launcher_dir / "DriverVersionChecker.exe").write_text("checker")

    dotnet_dir = game_dir / "DotNetCore"
    dotnet_dir.mkdir()
    (dotnet_dir / "windowsdesktop-runtime-6.0.11-win-x64.exe").write_text("runtime")

    exes = scan_executables(game_dir)
    assert "bin/sample.exe" in exes
    assert "bin/sample_dx11.exe" in exes
    assert "InstallScript.vdf" not in exes
    assert "bin/DisplayAppInfo.xml" not in exes
    assert "Data/Assets.pak" not in exes
    assert "Launcher/DriverVersionChecker.exe" not in exes
    assert "DotNetCore/windowsdesktop-runtime-6.0.11-win-x64.exe" not in exes


def test_plugin_skip_deployment_and_validation(tmp_path: Path) -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule

    plugin = BaseGamePlugin(
        game_id="TestGame",
        domain_name="testgame",
        display_name="Test Game",
        deployment_rules=[
            DeploymentRule(pattern="fomod/**", strategy="ignore"),
            DeploymentRule(pattern="*.txt", strategy="ignore"),
            DeploymentRule(pattern="*.md", strategy="ignore"),
            DeploymentRule(pattern="*.pdf", strategy="ignore"),
            DeploymentRule(pattern="archive/pc/mod/**", strategy="hardlink"),
            DeploymentRule(pattern="bin/x64/**", strategy="hardlink"),
        ],
        preferred_exe="bin/x64/TestGame.exe",
        launch_method="direct",
    )

    staged_dir = tmp_path / "staged_mod"
    staged_dir.mkdir()
    (staged_dir / "fomod").mkdir()
    (staged_dir / "fomod" / "info.xml").write_text("<xml/>")
    (staged_dir / "readme.txt").write_text("instructions")
    (staged_dir / "guide.pdf").write_text("pdf data")
    (staged_dir / "bin" / "x64").mkdir(parents=True)
    (staged_dir / "bin" / "x64" / "mod.dll").write_text("dll")

    # Staged valid files + skip deployment files: no unrecognized items!
    unrecognized = plugin.validate_mod_structure(staged_dir)
    assert len(unrecognized) == 0

    # Add a nested .rar or unexpected file
    (staged_dir / "nested_archive.rar").write_bytes(b"Rar!")
    unrecognized_with_rar = plugin.validate_mod_structure(staged_dir)
    assert "nested_archive.rar" in unrecognized_with_rar
