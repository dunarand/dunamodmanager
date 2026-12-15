"""Game icon selection from local overrides and Steam artwork."""

from dataclasses import replace
from pathlib import Path

import pytest

from dunamodmanager.core.image_normalizer import load_gdk_pixbuf
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.icons import load_game_icon


def _save_icon(path: Path, color: int, *, width: int = 32, height: int = 32) -> None:
    pixbuf = load_gdk_pixbuf()
    image = pixbuf.Pixbuf.new(pixbuf.Colorspace.RGB, False, 8, width, height)
    image.fill(color)
    image.savev(str(path), "jpeg" if path.suffix == ".jpg" else "png", [], [])


def test_game_icon_prefers_local_then_uses_hashed_steam_artwork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_id = "123456"
    steam = tmp_path / "steam"
    cache = steam / "appcache" / "librarycache" / app_id
    cache.mkdir(parents=True)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [steam])
    _save_icon(cache / f"{'a' * 40}.jpg", 0x00FF00FF, width=64)
    _save_icon(cache / f"{'b' * 40}.jpg", 0x0000FFFF)

    custom = tmp_path / "custom.png"
    _save_icon(custom, 0xFF0000FF)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id=app_id,
        deployment_root=tmp_path,
        custom_icon_path=custom.name,
    )
    local = load_game_icon(plugin)
    assert local is not None
    assert local.get_pixels()[:3] == bytes([255, 0, 0])
    assert BaseGamePlugin.from_dict(plugin.to_dict()).custom_icon_path == custom.name

    original_stat = Path.stat

    def deny_selected_icon(path, *args, **kwargs):
        if path == custom:
            raise PermissionError(path)
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as denied:
        denied.setattr(Path, "stat", deny_selected_icon)
        steam_icon = load_game_icon(plugin)
        assert steam_icon is not None
        assert steam_icon.get_pixels()[2] > 240

    custom.write_bytes(b"damaged image")
    steam_icon = load_game_icon(plugin)
    assert steam_icon is not None
    assert steam_icon.get_pixels()[2] > 240
    assert load_game_icon(replace(plugin, steam_app_id=None)) is None
    previous_config = plugin.to_dict()
    del previous_config["custom_icon_path"]
    assert BaseGamePlugin.from_dict(previous_config).custom_icon_path is None


def test_steam_icon_lookup_skips_files_outside_library_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "appcache" / "librarycache"
    cache.mkdir(parents=True)
    outside = tmp_path / "outside.jpg"
    _save_icon(outside, 0xFF0000FF)
    (cache / "123456_icon.jpg").symlink_to(outside)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [tmp_path])
    plugin = BaseGamePlugin("test_game", "test_game", "Test Game", steam_app_id="123456")
    assert load_game_icon(plugin) is None

    _save_icon(cache / "123456_icon.png", 0x0000FFFF)
    steam_icon = load_game_icon(plugin)
    assert steam_icon is not None
    assert steam_icon.get_pixels()[:3] == bytes([0, 0, 255])
