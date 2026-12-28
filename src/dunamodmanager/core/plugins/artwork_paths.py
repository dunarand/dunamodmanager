"""Read-only, GTK- and network-free game artwork path resolution."""

from __future__ import annotations

import json
import logging
import struct
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_portable_path
from dunamodmanager.core.steam import find_steam_app_artwork, iter_steam_app_icon_paths

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)

_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_IMAGE_DIMENSION = 8192
_MAX_IMAGE_PIXELS = 67_108_864
_JPEG_SOF_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
)


def _read_png_dimensions(header: bytes) -> tuple[int, int] | None:
    if len(header) < 24 or header[:8] != b"\x89PNG\r\n\x1a\n" or header[12:16] != b"IHDR":
        return None
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def _read_webp_dimensions(header: bytes) -> tuple[int, int] | None:
    if len(header) < 30 or header[:4] != b"RIFF" or header[8:12] != b"WEBP":
        return None
    chunk_type = header[12:16]
    if chunk_type == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
        raw_w, raw_h = struct.unpack("<HH", header[26:30])
        return raw_w & 0x3FFF, raw_h & 0x3FFF
    if chunk_type == b"VP8L" and header[20:21] == b"\x2f":
        bits = struct.unpack("<I", header[21:25])[0]
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if chunk_type == b"VP8X":
        width = int.from_bytes(header[24:27], "little") + 1
        height = int.from_bytes(header[27:30], "little") + 1
        return width, height
    return None


def _read_jpeg_dimensions(path: Path) -> tuple[int, int] | None:
    with path.open("rb") as stream:
        if stream.read(2) != b"\xff\xd8":
            return None
        while True:
            byte = stream.read(1)
            if not byte:
                return None
            if byte != b"\xff":
                continue
            marker_byte = stream.read(1)
            while marker_byte == b"\xff":
                marker_byte = stream.read(1)
            if not marker_byte:
                return None
            marker = marker_byte[0]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
                continue
            length_bytes = stream.read(2)
            if len(length_bytes) < 2:
                return None
            segment_length = struct.unpack(">H", length_bytes)[0]
            if segment_length < 2:
                return None
            if marker in _JPEG_SOF_MARKERS:
                sof = stream.read(5)
                if len(sof) < 5:
                    return None
                height, width = struct.unpack(">HH", sof[1:5])
                return width, height
            stream.seek(segment_length - 2, 1)


def _read_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Inspect PNG, JPEG, or WebP header dimensions without decoding pixels or importing GI."""
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        if not 0 < size <= _MAX_IMAGE_BYTES:
            return None
        with path.open("rb") as stream:
            header = stream.read(30)
        dims: tuple[int, int] | None = None
        if header.startswith(b"\x89PNG\r\n\x1a\n"):
            dims = _read_png_dimensions(header)
        elif header.startswith(b"RIFF") and header[8:12] == b"WEBP":
            dims = _read_webp_dimensions(header)
        elif header.startswith(b"\xff\xd8"):
            dims = _read_jpeg_dimensions(path)
        if dims is None:
            return None
        width, height = dims
        if not (0 < width <= _MAX_IMAGE_DIMENSION and 0 < height <= _MAX_IMAGE_DIMENSION):
            return None
        if width * height > _MAX_IMAGE_PIXELS:
            return None
        return width, height
    except (OSError, ValueError) as err:
        logger.debug("Could not inspect image %s: %s", path, err)
        return None


def game_cover_source_key(plugin: BaseGamePlugin) -> str:
    """Build the cache-source identity key for a plugin's configured cover art."""
    if plugin.custom_cover_path:
        return f"custom:{Path(plugin.custom_cover_path).absolute()}"
    return f"default:{plugin.steam_app_id}:{plugin.cover_url}"


def game_artwork_cache_dir(plugin: BaseGamePlugin, image_cache_dir: Path) -> Path:
    """Return the validated cache directory for a plugin's cover artwork."""
    domain = plugin.domain_name
    if not domain or Path(domain).name != domain or domain in (".", ".."):
        raise ValueError("Invalid game artwork cache identity")
    base = image_cache_dir / "games" / "originals"
    root = base / domain
    if not root.resolve().is_relative_to(base.resolve()):
        raise ValueError("Game artwork cache escapes its root")
    return root


def resolve_cached_game_cover_pair(
    plugin: BaseGamePlugin,
    image_cache_dir: Path,
    *,
    allow_previous_source: bool = False,
) -> tuple[Path, Path | None] | None:
    """Return cached (original, thumbnail_or_none) paths without creating or rewriting files."""
    try:
        root = game_artwork_cache_dir(plugin, image_cache_dir)
        manifest_path = root / "current.json"
        if not manifest_path.is_file():
            return None
        metadata = json.loads(manifest_path.read_text())
        if not isinstance(metadata, dict):
            return None
        source = game_cover_source_key(plugin)
        cached_source = metadata.get("source")
        if cached_source != source and not (
            allow_previous_source
            and isinstance(cached_source, str)
            and cached_source.startswith("default:")
            and source.startswith("default:")
        ):
            return None
        generation = metadata.get("generation")
        if not isinstance(generation, str) or len(generation) != 32:
            return None
        if any(c not in "0123456789abcdef" for c in generation):
            return None
        original = root / generation / "original"
        if not original.is_file():
            return None
        original_size = original.stat().st_size
        if not original_size or original_size != metadata.get("original_size", original_size):
            return None
        if plugin.custom_cover_path and not allow_previous_source:
            source_path = Path(plugin.custom_cover_path)
            if source_path.is_file() and source_path.stat().st_mtime_ns != metadata.get("mtime_ns"):
                return None
        thumbnail = original.with_name("thumbnail.png")
        valid_thumbnail: Path | None = None
        if thumbnail.is_file():
            thumb_size = thumbnail.stat().st_size
            if thumb_size and thumb_size == metadata.get("thumbnail_size", thumb_size):
                valid_thumbnail = thumbnail
        return original, valid_thumbnail
    except (OSError, ValueError, TypeError) as err:
        logger.debug("Game artwork cache unavailable for %s: %s", plugin.domain_name, err)
        return None


def resolve_game_cover_path(
    plugin: BaseGamePlugin,
    image_cache_dir: Path,
    *,
    original: bool = False,
) -> Path | None:
    """Resolve an existing local game cover path without network I/O or cache mutation."""
    pair = resolve_cached_game_cover_pair(plugin, image_cache_dir)
    if pair is not None:
        cached_original, cached_thumbnail = pair
        return cached_original if original or cached_thumbnail is None else cached_thumbnail

    if plugin.custom_cover_path:
        custom_path = Path(plugin.custom_cover_path)
        if _read_image_dimensions(custom_path) is not None:
            return custom_path

    if not plugin.cover_url:
        steam_artwork = find_steam_app_artwork(plugin.steam_app_id, prefer_high_resolution=True)
        if steam_artwork is not None and _read_image_dimensions(steam_artwork) is not None:
            return steam_artwork

    fallback_pair = resolve_cached_game_cover_pair(
        plugin, image_cache_dir, allow_previous_source=True
    )
    if fallback_pair is not None:
        cached_original, cached_thumbnail = fallback_pair
        return cached_original if original or cached_thumbnail is None else cached_thumbnail

    return None


def resolve_custom_icon_path(plugin: BaseGamePlugin) -> Path | None:
    """Resolve a plugin's configured custom_icon_path, expanding portable path tokens."""
    custom_path = plugin.custom_icon_path
    if not isinstance(custom_path, str) or not custom_path.strip():
        return None
    try:
        path = Path(custom_path)
        if not path.is_absolute():
            prefix = (
                find_proton_prefix(plugin, allow_simulation=False) if "%" in custom_path else None
            )
            path = resolve_portable_path(custom_path, prefix, plugin.deployment_root)
        return path
    except (OSError, RuntimeError, ValueError) as err:
        logger.debug("Could not resolve the configured icon for %s: %s", plugin.domain_name, err)
        return None


def resolve_game_icon_path(plugin: BaseGamePlugin) -> Path | None:
    """Resolve an existing local game icon path without decoding pixels or importing GI."""
    custom_path = resolve_custom_icon_path(plugin)
    if custom_path is not None and _read_image_dimensions(custom_path) is not None:
        return custom_path

    for candidate in iter_steam_app_icon_paths(plugin.steam_app_id):
        dims = _read_image_dimensions(candidate)
        if dims is not None and dims[0] == dims[1]:
            return candidate
    return None
