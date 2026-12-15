from pathlib import Path

from dunamodmanager.core.plugins.detection import get_discoverable_games
from dunamodmanager.core.steam import (
    find_all_steam_apps,
    find_steam_app_by_id,
    find_steam_app_by_path,
    parse_acf_manifest,
    resolve_plugin_steam_app_id,
)


def test_parse_acf_manifest(tmp_path: Path) -> None:
    acf = tmp_path / "appmanifest_701101.acf"
    acf.write_text(
        """"AppState"
{
\t"appid"\t\t"701101"
\t"Universe"\t\t"1"
\t"name"\t\t"Pilot's Trial 3"
\t"StateFlags"\t\t"4"
\t"installdir"\t\t"Pilots Trial 3"
\t"LastUpdated"\t\t"1700000000"
}
""",
        encoding="utf-8",
    )

    data = parse_acf_manifest(acf)
    assert data is not None
    assert data.get("appid") == "701101"
    assert data.get("name") == "Pilot's Trial 3"
    assert data.get("installdir") == "Pilots Trial 3"


def test_find_steam_app_by_path(tmp_path: Path, monkeypatch) -> None:
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    game_dir = common / "SyntheticGame"
    game_dir.mkdir(parents=True)

    acf = steamapps / "appmanifest_701101.acf"
    acf.write_text(
        """"AppState"
{
\t"appid"\t\t"701101"
\t"name"\t\t"Synthetic Game"
\t"installdir"\t\t"SyntheticGame"
}
""",
        encoding="utf-8",
    )

    # Test direct detection via parent steamapps
    info = find_steam_app_by_path(game_dir)
    assert info is not None
    assert info["appid"] == "701101"
    assert info["name"] == "Synthetic Game"
    assert info["installdir"] == "SyntheticGame"

    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_libraries", lambda: [steam_root])
    standalone = tmp_path / "standalone" / game_dir.name
    standalone.mkdir(parents=True)
    assert find_steam_app_by_path(standalone) is None

    alias = tmp_path / "alias"
    alias.symlink_to(game_dir, target_is_directory=True)
    assert find_steam_app_by_path(alias) == info
    binary = game_dir / "bin" / "Fixture.exe"
    binary.parent.mkdir()
    binary.touch()
    assert find_steam_app_by_path(alias / "bin" / binary.name) == info


def test_find_all_steam_apps(tmp_path: Path, monkeypatch) -> None:
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    (common / "Synthetic Game 1").mkdir(parents=True)
    (common / "Synthetic Game 2").mkdir(parents=True)

    (steamapps / "appmanifest_701102.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701102"
\t"name"\t\t"Synthetic Game 1"
\t"installdir"\t\t"Synthetic Game 1"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701103.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701103"
\t"name"\t\t"Synthetic Game 2"
\t"installdir"\t\t"Synthetic Game 2"
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_libraries",
        lambda: [steam_root],
    )

    apps = find_all_steam_apps()
    assert len(apps) == 2
    appids = {a["appid"] for a in apps}
    assert "701102" in appids
    assert "701103" in appids


def test_find_steam_libraries_with_custom_paths(tmp_path: Path, monkeypatch) -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.core.steam import find_steam_libraries

    custom_lib = tmp_path / "CustomSteamLib"
    custom_lib.mkdir()

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_roots",
        lambda: [],
    )
    monkeypatch.setattr(config, "custom_steam_libraries", [str(custom_lib)])
    monkeypatch.setattr(config, "ignored_steam_libraries", [])

    libs = find_steam_libraries()
    assert custom_lib.resolve() in libs


def test_find_steam_libraries_ignored(tmp_path: Path, monkeypatch) -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.core.steam import find_steam_libraries

    root_lib = tmp_path / "SteamRoot"
    (root_lib / "steamapps").mkdir(parents=True)

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_roots",
        lambda: [root_lib],
    )
    monkeypatch.setattr(config, "custom_steam_libraries", [])
    monkeypatch.setattr(config, "ignored_steam_libraries", [str(root_lib.resolve())])

    libs = find_steam_libraries()
    assert root_lib.resolve() not in libs


def test_find_all_steam_apps_filters_proton_and_runtimes(tmp_path: Path, monkeypatch) -> None:
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    (common / "Proton 9.0").mkdir(parents=True)
    (common / "SteamLinuxRuntime_sniper").mkdir(parents=True)
    (common / "Synthetic Regular Game").mkdir(parents=True)
    (common / "Sniper Challenge 4").mkdir(parents=True)
    (common / "Sniper Challenge 5").mkdir(parents=True)
    (common / "Sniper Target Course 2").mkdir(parents=True)
    (common / "Medic Field Rescue").mkdir(parents=True)
    (common / "Pacific Road Trip").mkdir(parents=True)

    (steamapps / "appmanifest_701102.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701102"
\t"name"\t\t"Synthetic Regular Game"
\t"installdir"\t\t"Synthetic Regular Game"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701104.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701104"
\t"name"\t\t"Sniper Challenge 4"
\t"installdir"\t\t"Sniper Challenge 4"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701105.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701105"
\t"name"\t\t"Sniper Challenge 5"
\t"installdir"\t\t"Sniper Challenge 5"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701106.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701106"
\t"name"\t\t"Sniper: Target Course 2"
\t"installdir"\t\t"Sniper Target Course 2"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701107.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701107"
\t"name"\t\t"Medic: Field Rescue"
\t"installdir"\t\t"Medic Field Rescue"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701108.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701108"
\t"name"\t\t"Pacific Road Trip"
\t"installdir"\t\t"Pacific Road Trip"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701109.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701109"
\t"name"\t\t"Proton 9.0"
\t"installdir"\t\t"Proton 9.0"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_701110.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"701110"
\t"name"\t\t"Steam Linux Runtime 3.0 (sniper)"
\t"installdir"\t\t"SteamLinuxRuntime_sniper"
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_libraries",
        lambda: [steam_root],
    )

    apps = find_all_steam_apps()
    appids = {a["appid"] for a in apps}

    # Verify real games are included
    assert "701102" in appids  # Regular game
    assert "701104" in appids  # Sniper Challenge 4
    assert "701105" in appids  # Sniper Challenge 5
    assert "701106" in appids  # Sniper: Target Course 2
    assert "701107" in appids  # Medic: Field Rescue
    assert "701108" in appids  # Pacific Road Trip

    # Verify Proton and Steam Linux Runtime are excluded
    assert "701109" not in appids  # Proton 9.0
    assert "701110" not in appids  # Steam Linux Runtime (sniper)
    assert len(apps) == 6


def test_fetch_steam_app_thumbnail_bytes_local(tmp_path: Path, monkeypatch) -> None:
    """Test reading local Steam thumbnail bytes without caching."""
    from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes

    dummy_img = tmp_path / "header.jpg"
    dummy_img.write_bytes(b"local_raw_image_data")

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_app_artwork",
        lambda sid: dummy_img if sid == "999" else None,
    )

    data = fetch_steam_app_thumbnail_bytes("999")
    assert data == b"local_raw_image_data"


def test_fetch_steam_app_thumbnail_bytes_cdn(monkeypatch) -> None:
    """Test in-memory CDN thumbnail retrieval without writing to disk."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_app_artwork",
        lambda sid: None,
    )

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b"cdn_image_bytes"

    monkeypatch.setattr("requests.get", lambda url, **kwargs: mock_resp)

    data = fetch_steam_app_thumbnail_bytes("888")
    assert data == b"cdn_image_bytes"


def test_fetch_steam_app_thumbnail_bytes_missing(monkeypatch) -> None:
    """Test graceful fallback when neither local nor CDN thumbnail exists."""
    from unittest.mock import MagicMock

    from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_app_artwork",
        lambda sid: None,
    )

    mock_resp = MagicMock()
    mock_resp.status_code = 404
    mock_resp.content = b""

    monkeypatch.setattr("requests.get", lambda url, **kwargs: mock_resp)

    assert fetch_steam_app_thumbnail_bytes("777") is None
    assert fetch_steam_app_thumbnail_bytes(None) is None


def test_find_steam_app_by_id(tmp_path: Path, monkeypatch) -> None:
    """Test fast O(1) app lookup by Steam App ID."""
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"
    game_dir = common / "Synthetic Game"
    game_dir.mkdir(parents=True)

    acf = steamapps / "appmanifest_12345.acf"
    acf.write_text(
        """"AppState"
{
\t"appid"\t\t"12345"
\t"name"\t\t"Synthetic Game"
\t"installdir"\t\t"Synthetic Game"
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_libraries",
        lambda: [steam_root],
    )

    # 1. Existing App ID
    info = find_steam_app_by_id("12345")
    assert info is not None
    assert info["appid"] == "12345"
    assert info["name"] == "Synthetic Game"
    assert info["path"] == game_dir
    assert info["installed"] is True

    # 2. Integer App ID conversion
    info_int = find_steam_app_by_id(12345)
    assert info_int is not None
    assert info_int["appid"] == "12345"

    # 3. Missing App ID
    assert find_steam_app_by_id("99999") is None

    # 4. Invalid App ID format
    assert find_steam_app_by_id("") is None
    assert find_steam_app_by_id("invalid_id") is None


def test_get_discoverable_games(tmp_path: Path, monkeypatch) -> None:
    """Test aggregation of discoverable games with preset matching."""
    steam_root = tmp_path / "steam_root"
    steamapps = steam_root / "steamapps"
    common = steamapps / "common"

    game_a_dir = common / "Discovered App A"
    game_b_dir = common / "Discovered App B"
    game_a_dir.mkdir(parents=True)
    game_b_dir.mkdir(parents=True)

    (steamapps / "appmanifest_1111.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"1111"
\t"name"\t\t"Discovered App A"
\t"installdir"\t\t"Discovered App A"
}
""",
        encoding="utf-8",
    )

    (steamapps / "appmanifest_2222.acf").write_text(
        """"AppState"
{
\t"appid"\t\t"2222"
\t"name"\t\t"Discovered App B"
\t"installdir"\t\t"Discovered App B"
}
""",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        "dunamodmanager.core.steam.find_steam_libraries",
        lambda: [steam_root],
    )

    # Mock presets in registry: preset matches app 1111
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry

    mock_preset = BaseGamePlugin.generic()
    mock_preset.game_id = "Discovered App A"
    mock_preset.display_name = "Discovered App A"
    mock_preset.domain_name = "discoveredappa"
    mock_preset.steam_app_id = "1111"

    monkeypatch.setattr(
        plugin_registry,
        "get_all_plugins",
        lambda include_templates=False: [mock_preset],
    )

    # 1. Discover without known games
    candidates = get_discoverable_games()
    assert len(candidates) == 2
    # Preset matched game should be first
    assert candidates[0]["appid"] == "1111"
    assert candidates[0]["preset_matched"] is True
    assert candidates[0]["plugin"].deployment_root == game_a_dir

    assert candidates[1]["appid"] == "2222"
    assert candidates[1]["preset_matched"] is False

    # 2. Exclude known games
    filtered = get_discoverable_games(known_games=["Discovered App A"])
    assert len(filtered) == 1
    assert filtered[0]["appid"] == "2222"


def test_resolve_plugin_steam_app_id(tmp_path: Path, monkeypatch) -> None:
    """Verify plugin Steam App ID resolution covers metadata, path fallback, and misses."""
    from types import SimpleNamespace

    assert resolve_plugin_steam_app_id(None) is None

    # Static metadata wins without touching the filesystem scanner
    def _fail_if_called(_path: Path):
        raise AssertionError("Filesystem scan should not run when static steam_app_id is present")

    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_app_by_path", _fail_if_called)
    assert (
        resolve_plugin_steam_app_id(
            SimpleNamespace(steam_app_id=" 701201 ", deployment_root=tmp_path)
        )
        == "701201"
    )
    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id=701202, deployment_root=tmp_path))
        == "701202"
    )

    # Empty or missing steam_app_id falls back to find_steam_app_by_path(deployment_root)
    steam_root = tmp_path / "steam_lib"
    steamapps = steam_root / "steamapps"
    game_dir = steamapps / "common" / "SyntheticFallbackGame"
    game_dir.mkdir(parents=True)
    (steamapps / "appmanifest_701203.acf").write_text(
        '"AppState"\n'
        "{\n"
        '\t"appid"\t\t"701203"\n'
        '\t"name"\t\t"Synthetic Fallback"\n'
        '\t"installdir"\t\t"SyntheticFallbackGame"\n'
        "}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_app_by_path", find_steam_app_by_path)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_libraries", lambda: [steam_root])

    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id=None, deployment_root=game_dir))
        == "701203"
    )
    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id="   ", deployment_root=game_dir))
        == "701203"
    )
    for invalid_app_id in (0, -1):
        assert (
            resolve_plugin_steam_app_id(
                SimpleNamespace(steam_app_id=invalid_app_id, deployment_root=game_dir)
            )
            == "701203"
        )

    # Non-Steam path or missing deployment_root returns None
    unmatched = tmp_path / "standalone_game"
    unmatched.mkdir()
    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id=None, deployment_root=unmatched))
        is None
    )
    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id=None, deployment_root=None))
        is None
    )

    # OSError from path scanning degrades cleanly to None
    def _raise_oserror(_path: Path):
        raise OSError("unreadable steamapps directory")

    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_app_by_path", _raise_oserror)
    assert (
        resolve_plugin_steam_app_id(SimpleNamespace(steam_app_id=None, deployment_root=game_dir))
        is None
    )
