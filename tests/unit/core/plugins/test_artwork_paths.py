"""Read-only game cover and icon path resolution tests."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest

from dunamodmanager.core.plugins.artwork_paths import (
    game_artwork_cache_dir,
    game_cover_source_key,
    resolve_game_cover_path,
    resolve_game_icon_path,
)
from dunamodmanager.core.plugins.base import BaseGamePlugin


def _png_bytes(width: int = 32, height: int = 32) -> bytes:
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00" * 4
    )


def _jpeg_bytes(width: int = 32, height: int = 32) -> bytes:
    # Minimal SOI + APP0 + SOF0 + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 4) + b"\x00\x00"
    components = b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + components
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _webp_vp8x_bytes(width: int = 32, height: int = 32) -> bytes:
    w_bytes = (width - 1).to_bytes(3, "little")
    h_bytes = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w_bytes + h_bytes
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _write_cached_cover(
    cache_dir: Path,
    plugin: BaseGamePlugin,
    *,
    generation: str = "a" * 32,
    include_thumbnail: bool = True,
    source_override: str | None = None,
    mtime_ns: int | None = None,
) -> tuple[Path, Path]:
    root = game_artwork_cache_dir(plugin, cache_dir)
    gen_dir = root / generation
    gen_dir.mkdir(parents=True, exist_ok=True)
    original = gen_dir / "original"
    original_data = _png_bytes(640, 360)
    original.write_bytes(original_data)
    thumbnail = gen_dir / "thumbnail.png"
    manifest: dict[str, object] = {
        "generation": generation,
        "source": source_override or game_cover_source_key(plugin),
        "mtime_ns": mtime_ns,
        "original_size": len(original_data),
    }
    if include_thumbnail:
        thumb_data = _png_bytes(320, 180)
        thumbnail.write_bytes(thumb_data)
        manifest["thumbnail_size"] = len(thumb_data)
    (root / "current.json").write_text(json.dumps(manifest))
    return original, thumbnail


def test_resolve_game_cover_prefers_cached_thumbnail_and_falls_back_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [])
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="123456",
    )

    assert resolve_game_cover_path(plugin, cache_dir) is None
    assert not cache_dir.exists()

    original, thumbnail = _write_cached_cover(cache_dir, plugin, include_thumbnail=True)
    assert resolve_game_cover_path(plugin, cache_dir) == thumbnail
    assert resolve_game_cover_path(plugin, cache_dir, original=True) == original

    # Missing thumbnail falls back to original without regenerating thumbnail.
    thumbnail.unlink()
    assert resolve_game_cover_path(plugin, cache_dir) == original
    assert not thumbnail.exists()


def test_resolve_game_cover_handles_custom_cover_and_steam_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    steam = tmp_path / "steam"
    steam_cache = steam / "appcache" / "librarycache" / "123456"
    steam_cache.mkdir(parents=True)
    steam_banner = steam_cache / "library_hero.jpg"
    steam_banner.write_bytes(_jpeg_bytes(640, 360))
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [steam])

    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="123456",
    )
    assert resolve_game_cover_path(plugin, cache_dir) == steam_banner
    assert not cache_dir.exists()

    # Custom cover takes precedence over Steam artwork; damaged custom falls back.
    custom = tmp_path / "custom_cover.webp"
    custom.write_bytes(_webp_vp8x_bytes(640, 360))
    custom_plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="123456",
        custom_cover_path=str(custom),
    )
    assert resolve_game_cover_path(custom_plugin, cache_dir) == custom

    custom.write_bytes(b"not an image")
    assert resolve_game_cover_path(custom_plugin, cache_dir) == steam_banner


def test_resolve_game_cover_rejects_traversal_and_corrupt_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_dir = tmp_path / "cache"
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [])

    bad_plugin = BaseGamePlugin(
        game_id="bad",
        domain_name="../escape",
        display_name="Bad",
    )
    assert resolve_game_cover_path(bad_plugin, cache_dir) is None

    plugin = BaseGamePlugin(game_id="test_game", domain_name="test_game", display_name="Test Game")
    root = game_artwork_cache_dir(plugin, cache_dir)
    root.mkdir(parents=True)
    (root / "current.json").write_text("{corrupt json")
    assert resolve_game_cover_path(plugin, cache_dir) is None


def test_resolve_game_icon_prefers_custom_then_square_steam_icon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steam = tmp_path / "steam"
    cache = steam / "appcache" / "librarycache" / "123456"
    cache.mkdir(parents=True)
    monkeypatch.setattr("dunamodmanager.core.steam.find_steam_roots", lambda: [steam])

    non_square = cache / f"{'a' * 40}.jpg"
    square = cache / f"{'b' * 40}.jpg"
    non_square.write_bytes(_jpeg_bytes(64, 32))
    square.write_bytes(_jpeg_bytes(32, 32))

    custom = tmp_path / "custom_icon.png"
    custom.write_bytes(_png_bytes(32, 32))
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        steam_app_id="123456",
        deployment_root=tmp_path,
        custom_icon_path=custom.name,
    )
    assert resolve_game_icon_path(plugin) == custom

    # Damaged custom icon falls back to the square Steam icon (skipping non-square hashed jpg).
    custom.write_bytes(b"corrupt")
    assert resolve_game_icon_path(plugin) == square
