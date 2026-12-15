"""Resolve square artwork for managed games."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.image_cache import MAX_COVER_BYTES, MAX_COVER_DIMENSION, MAX_COVER_PIXELS
from dunamodmanager.core.image_normalizer import load_gdk_pixbuf, normalize_image_from_file
from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_portable_path
from dunamodmanager.core.steam import iter_steam_app_icon_paths

if TYPE_CHECKING:
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)
GAME_ICON_SIZE = 32


class InvalidGameIconError(ValueError):
    """The requested game icon could not be read or decoded."""


def load_icon_image(path: Path, *, square_only: bool = False) -> GdkPixbuf.Pixbuf | None:
    """Decode a bounded local raster image into the game icon canvas."""
    try:
        if not path.is_file() or not 0 < path.stat().st_size <= MAX_COVER_BYTES:
            return None
        image_format, width, height = load_gdk_pixbuf().Pixbuf.get_file_info(str(path))
        if (
            image_format is None
            or image_format.get_name() not in ("png", "jpeg", "webp")
            or not (0 < width <= MAX_COVER_DIMENSION and 0 < height <= MAX_COVER_DIMENSION)
            or width * height > MAX_COVER_PIXELS
            or (square_only and width != height)
        ):
            return None
        return normalize_image_from_file(path, target_w=GAME_ICON_SIZE, target_h=GAME_ICON_SIZE)
    except (OSError, ValueError) as err:
        logger.debug("Could not read game icon %s: %s", path, err)
        return None


def load_game_icon(plugin: BaseGamePlugin) -> GdkPixbuf.Pixbuf | None:
    """Try the user's local image, then the Steam App Icon."""
    custom_path = plugin.custom_icon_path
    if isinstance(custom_path, str) and custom_path.strip():
        try:
            path = Path(custom_path)
            if not path.is_absolute():
                prefix = (
                    find_proton_prefix(plugin, allow_simulation=False)
                    if "%" in custom_path
                    else None
                )
                path = resolve_portable_path(custom_path, prefix, plugin.deployment_root)
            if path is not None and (icon := load_icon_image(path)) is not None:
                return icon
        except (OSError, RuntimeError, ValueError) as err:
            logger.debug(
                "Could not resolve the configured icon for %s: %s", plugin.domain_name, err
            )

    for path in iter_steam_app_icon_paths(plugin.steam_app_id):
        if (icon := load_icon_image(path, square_only=True)) is not None:
            return icon
    return None
