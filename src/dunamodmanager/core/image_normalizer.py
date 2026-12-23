"""Centralized image normalization with contain transform and transparent padding.

Eliminates rigid aspect ratio cropping and letterbox black bars across dark and light themes
by scaling images proportionally within target boundaries and centering them on an RGBA
canvas padded with transparent pixels.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from dunamodmanager.core.image_cache import (
    MAX_COVER_BYTES,
    MAX_COVER_DIMENSION,
    MAX_COVER_PIXELS,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_bytes

if TYPE_CHECKING:
    from gi.repository import GdkPixbuf

logger = logging.getLogger(__name__)

# Default banner dimensions adhering to standard 16:9 canvas
DEFAULT_BANNER_WIDTH = 1920
DEFAULT_BANNER_HEIGHT = 1080


def load_gdk_pixbuf():
    """Load the image decoder only when an image operation needs it."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    return GdkPixbuf


def contain_and_pad_pixbuf(
    src: GdkPixbuf.Pixbuf,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
) -> GdkPixbuf.Pixbuf:
    """Scale an image proportionally to fit inside target bounds with transparent padding.

    Preserves 100% of the original artwork without cropping or distortion. Fills remaining
    space with transparent pixels (RGBA 0,0,0,0) so container theme backgrounds show through
    naturally without black or blurred bars in dark or light mode.
    """
    gdk_pixbuf = load_gdk_pixbuf()
    sw = src.get_width()
    sh = src.get_height()
    if sw <= 0 or sh <= 0 or target_w <= 0 or target_h <= 0:
        raise ValueError(
            f"Invalid dimensions for contain transform: src=({sw}x{sh}), "
            f"target=({target_w}x{target_h})"
        )

    scale = min(target_w / sw, target_h / sh)
    scaled_w = min(target_w, max(1, int(round(sw * scale))))
    scaled_h = min(target_h, max(1, int(round(sh * scale))))

    # Scale proportionally
    scaled = src.scale_simple(scaled_w, scaled_h, gdk_pixbuf.InterpType.BILINEAR)
    if not scaled:
        raise RuntimeError(f"Failed scaling Pixbuf from {sw}x{sh} to {scaled_w}x{scaled_h}")

    # Fast path: exact match with alpha already present
    if scaled_w == target_w and scaled_h == target_h and scaled.get_has_alpha():
        return scaled

    # Create destination canvas initialized to fully transparent RGBA
    canvas = gdk_pixbuf.Pixbuf.new(gdk_pixbuf.Colorspace.RGB, True, 8, target_w, target_h)
    if not canvas:
        raise RuntimeError("Failed creating target canvas Pixbuf")
    canvas.fill(0x00000000)

    # Promote scaled image to alpha channel if needed
    if not scaled.get_has_alpha():
        scaled_with_alpha = scaled.add_alpha(False, 0, 0, 0)
        if not scaled_with_alpha:
            raise RuntimeError("Failed adding alpha channel to scaled Pixbuf")
        scaled = scaled_with_alpha

    ox = max(0, (target_w - scaled_w) // 2)
    oy = max(0, (target_h - scaled_h) // 2)

    scaled.copy_area(0, 0, scaled_w, scaled_h, canvas, ox, oy)
    return canvas


def cover_and_crop_pixbuf(
    src: GdkPixbuf.Pixbuf,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
) -> GdkPixbuf.Pixbuf:
    """Scale an image proportionally to fill target bounds and center-crop the overflow."""
    gdk_pixbuf = load_gdk_pixbuf()
    sw = src.get_width()
    sh = src.get_height()
    if sw <= 0 or sh <= 0 or target_w <= 0 or target_h <= 0:
        raise ValueError(
            f"Invalid dimensions for cover transform: src=({sw}x{sh}), "
            f"target=({target_w}x{target_h})"
        )

    scale = max(target_w / sw, target_h / sh)
    scaled_w = max(target_w, int(round(sw * scale)))
    scaled_h = max(target_h, int(round(sh * scale)))

    scaled = src.scale_simple(scaled_w, scaled_h, gdk_pixbuf.InterpType.BILINEAR)
    if not scaled:
        raise RuntimeError(f"Failed scaling Pixbuf from {sw}x{sh} to {scaled_w}x{scaled_h}")

    if not scaled.get_has_alpha():
        scaled_with_alpha = scaled.add_alpha(False, 0, 0, 0)
        if not scaled_with_alpha:
            raise RuntimeError("Failed adding alpha channel to scaled Pixbuf")
        scaled = scaled_with_alpha

    if scaled_w == target_w and scaled_h == target_h:
        return scaled

    canvas = gdk_pixbuf.Pixbuf.new(gdk_pixbuf.Colorspace.RGB, True, 8, target_w, target_h)
    if not canvas:
        raise RuntimeError("Failed creating target canvas Pixbuf")
    canvas.fill(0x00000000)

    ox = max(0, (scaled_w - target_w) // 2)
    oy = max(0, (scaled_h - target_h) // 2)

    scaled.copy_area(ox, oy, target_w, target_h, canvas, 0, 0)
    return canvas


def _dimensions_within_limits(width: int, height: int) -> bool:
    return (
        width > 0
        and height > 0
        and width <= MAX_COVER_DIMENSION
        and height <= MAX_COVER_DIMENSION
        and width * height <= MAX_COVER_PIXELS
    )


def normalize_image_from_file(
    image_path: Path | str,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
) -> GdkPixbuf.Pixbuf | None:
    """Load an image file and normalize it with a contain transform and transparent padding."""
    p = Path(image_path)
    try:
        if not p.is_file():
            return None
        file_size = p.stat().st_size
        if file_size == 0 or file_size > MAX_COVER_BYTES:
            return None
        gdk_pixbuf = load_gdk_pixbuf()
        image_format, width, height = gdk_pixbuf.Pixbuf.get_file_info(str(p))
        if image_format is None or not _dimensions_within_limits(width, height):
            logger.debug("Rejected image %s outside decode limits (%dx%d)", p, width, height)
            return None
        src = gdk_pixbuf.Pixbuf.new_from_file(str(p))
        if not src or not _dimensions_within_limits(src.get_width(), src.get_height()):
            return None
        return contain_and_pad_pixbuf(src, target_w, target_h)
    except Exception as e:
        logger.debug("Failed normalizing image from %s: %s", image_path, e)
        return None


def normalize_image_from_bytes(
    data: bytes,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
    *,
    fit: Literal["contain", "cover"] = "contain",
) -> GdkPixbuf.Pixbuf | None:
    """Decode raw image bytes and normalize with a contain or cover transform."""
    if not data or len(data) > MAX_COVER_BYTES:
        return None
    try:
        gdk_pixbuf = load_gdk_pixbuf()
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(data)
            tmp.flush()
            image_format, width, height = gdk_pixbuf.Pixbuf.get_file_info(tmp.name)
            if image_format is None or not _dimensions_within_limits(width, height):
                logger.debug("Rejected image bytes outside decode limits (%dx%d)", width, height)
                return None
            src = gdk_pixbuf.Pixbuf.new_from_file(tmp.name)
        if not src or not _dimensions_within_limits(src.get_width(), src.get_height()):
            return None
        if fit == "cover":
            return cover_and_crop_pixbuf(src, target_w, target_h)
        return contain_and_pad_pixbuf(src, target_w, target_h)
    except Exception as e:
        logger.debug("Failed normalizing image from bytes: %s", e)
        return None


def normalize_and_save_image(
    source: Path | str | bytes | GdkPixbuf.Pixbuf,
    target_path: Path | str,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
    format: str = "png",
) -> bool:
    """Normalize image using contain transform and atomically save to disk with transparency."""
    tgt_p = Path(target_path)
    try:
        gdk_pixbuf = load_gdk_pixbuf()
        if isinstance(source, gdk_pixbuf.Pixbuf):
            normalized = contain_and_pad_pixbuf(source, target_w, target_h)
        elif isinstance(source, bytes):
            normalized = normalize_image_from_bytes(source, target_w, target_h)
        else:
            normalized = normalize_image_from_file(source, target_w, target_h)

        if not normalized:
            return False

        saved, payload = normalized.save_to_bufferv(format, [], [])
        if not saved:
            return False
        atomic_write_bytes(tgt_p, bytes(payload))
        return True
    except Exception as e:
        logger.warning("Failed to normalize and save image to %s: %s", target_path, e)
        return False
