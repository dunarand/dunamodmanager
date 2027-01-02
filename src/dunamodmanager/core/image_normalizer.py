"""Centralized image normalization with contain transform and transparent padding.

Eliminates rigid aspect ratio cropping and letterbox black bars across dark and light themes
by scaling images proportionally within target boundaries and centering them on an RGBA
canvas padded with transparent pixels.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from dunamodmanager.core.image_cache import (
    MAX_COVER_BYTES,
    MAX_COVER_DIMENSION,
    MAX_COVER_PIXELS,
    parse_image_header_dimensions,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_bytes
from dunamodmanager.core.webp_decoder import decode_webp_rgba_scaled, is_webp_bytes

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

    # Reuse already-scaled pixbuf when decoded directly at target dimensions
    if sw == scaled_w and sh == scaled_h:
        scaled = src
    else:
        scaled = src.scale_simple(scaled_w, scaled_h, gdk_pixbuf.InterpType.BILINEAR)
        if not scaled:
            raise RuntimeError(f"Failed scaling Pixbuf from {sw}x{sh} to {scaled_w}x{scaled_h}")

    # Fast path: exact match (avoid allocating/filling a transparent canvas)
    if scaled_w == target_w and scaled_h == target_h:
        if scaled.get_has_alpha():
            return scaled
        scaled_with_alpha = scaled.add_alpha(False, 0, 0, 0)
        if not scaled_with_alpha:
            raise RuntimeError("Failed adding alpha channel to scaled Pixbuf")
        return scaled_with_alpha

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

    if sw == scaled_w and sh == scaled_h:
        scaled = src
    else:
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


_COVER_FORMATS = frozenset({"png", "jpeg", "webp"})
_SAFE_RASTER_FORMATS = frozenset({"png", "jpeg", "webp", "bmp", "gif", "tiff"})


def _dimensions_within_limits(width: int, height: int) -> bool:
    return (
        width > 0
        and height > 0
        and width <= MAX_COVER_DIMENSION
        and height <= MAX_COVER_DIMENSION
        and width * height <= MAX_COVER_PIXELS
    )


def _scaled_dimensions(
    sw: int,
    sh: int,
    target_w: int,
    target_h: int,
    fit: Literal["contain", "cover"],
) -> tuple[int, int]:
    if fit == "cover":
        scale = max(target_w / sw, target_h / sh)
        scaled_w = max(target_w, int(round(sw * scale)))
        scaled_h = max(target_h, int(round(sh * scale)))
        if not _dimensions_within_limits(scaled_w, scaled_h):
            raise ValueError(
                f"Cover scale exceeds decode limits: ({scaled_w}x{scaled_h}) from ({sw}x{sh})"
            )
        return scaled_w, scaled_h
    scale = min(target_w / sw, target_h / sh)
    return (
        min(target_w, max(1, int(round(sw * scale)))),
        min(target_h, max(1, int(round(sh * scale)))),
    )


def _decode_bytes_scaled(
    data: bytes,
    target_w: int,
    target_h: int,
    *,
    fit: Literal["contain", "cover"],
    allowed_formats: frozenset[str] = _COVER_FORMATS,
) -> GdkPixbuf.Pixbuf | None:
    """Decode raw image bytes directly at scaled dimensions in memory via PixbufLoader."""
    header_info = parse_image_header_dimensions(data)
    if header_info is not None:
        hdr_fmt, hdr_w, hdr_h = header_info
        if hdr_fmt not in allowed_formats or not _dimensions_within_limits(hdr_w, hdr_h):
            logger.debug("Rejected image bytes outside decode limits (%dx%d)", hdr_w, hdr_h)
            return None

    gdk_pixbuf = load_gdk_pixbuf()
    loader = gdk_pixbuf.PixbufLoader()
    rejected = False
    size_seen = False

    def _on_size_prepared(ldr: Any, width: int, height: int) -> None:
        nonlocal rejected, size_seen
        size_seen = True
        fmt = ldr.get_format()
        fmt_name = fmt.get_name() if fmt is not None else None
        if fmt_name not in allowed_formats or not _dimensions_within_limits(width, height):
            rejected = True
            logger.debug("Rejected image bytes outside decode limits (%dx%d)", width, height)
            ldr.set_size(1, 1)
            return
        try:
            scaled_w, scaled_h = _scaled_dimensions(width, height, target_w, target_h, fit)
        except ValueError:
            rejected = True
            ldr.set_size(1, 1)
            return
        ldr.set_size(scaled_w, scaled_h)

    handler_id = loader.connect("size-prepared", _on_size_prepared)
    try:
        loader.write(data)
        loader.close()
    except Exception:
        try:
            loader.close()
        except Exception as close_err:
            logger.debug("Ignoring PixbufLoader close error after decode failure: %s", close_err)
        raise
    finally:
        if loader.handler_is_connected(handler_id):
            loader.disconnect(handler_id)

    if rejected or not size_seen:
        return None
    return loader.get_pixbuf()


def _rgba_to_pixbuf(width: int, height: int, rgba: bytes) -> GdkPixbuf.Pixbuf | None:
    """Wrap RGBA pixel bytes in a GLib-owned GdkPixbuf."""
    gdk_pixbuf = load_gdk_pixbuf()
    from gi.repository import GLib

    gbytes = GLib.Bytes.new(rgba)
    return gdk_pixbuf.Pixbuf.new_from_bytes(
        gbytes, gdk_pixbuf.Colorspace.RGB, True, 8, width, height, width * 4
    )


def normalize_image_from_file(
    image_path: Path | str,
    target_w: int = DEFAULT_BANNER_WIDTH,
    target_h: int = DEFAULT_BANNER_HEIGHT,
    *,
    allowed_formats: frozenset[str] = _SAFE_RASTER_FORMATS,
) -> GdkPixbuf.Pixbuf | None:
    """Load an image file and normalize it with a contain transform and transparent padding."""
    p = Path(image_path)
    try:
        if target_w <= 0 or target_h <= 0:
            raise ValueError(f"Invalid target dimensions: ({target_w}x{target_h})")
        if not p.is_file():
            return None
        file_size = p.stat().st_size
        if file_size == 0 or file_size > MAX_COVER_BYTES:
            return None

        # Fast path for WebP: native streaming scaled decode via libwebp avoids
        # gdk-pixbuf/glycin full-resolution intermediate allocations.
        with p.open("rb") as fh:
            header = fh.read(32)
            if is_webp_bytes(header) and "webp" in allowed_formats:
                hdr_info = parse_image_header_dimensions(header)
                if hdr_info is not None and not _dimensions_within_limits(hdr_info[1], hdr_info[2]):
                    logger.debug(
                        "Rejected image %s outside decode limits (%dx%d)",
                        p,
                        hdr_info[1],
                        hdr_info[2],
                    )
                    return None
                rest = fh.read(MAX_COVER_BYTES + 1 - len(header))
                raw_data = header + rest
                if len(raw_data) > MAX_COVER_BYTES:
                    return None
                decoded = decode_webp_rgba_scaled(
                    raw_data,
                    target_w,
                    target_h,
                    max_dimension=MAX_COVER_DIMENSION,
                    max_pixels=MAX_COVER_PIXELS,
                    fit="contain",
                )
                if decoded is False:
                    return None
                if decoded is not None:
                    return _rgba_to_pixbuf(*decoded)

        gdk_pixbuf = load_gdk_pixbuf()
        image_format, width, height = gdk_pixbuf.Pixbuf.get_file_info(str(p))
        fmt_name = image_format.get_name() if image_format is not None else None
        if fmt_name not in allowed_formats or not _dimensions_within_limits(width, height):
            logger.debug("Rejected image %s outside decode limits (%dx%d)", p, width, height)
            return None
        scaled_w, scaled_h = _scaled_dimensions(width, height, target_w, target_h, "contain")
        src = gdk_pixbuf.Pixbuf.new_from_file_at_scale(str(p), scaled_w, scaled_h, False)
        if not src:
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
    if target_w <= 0 or target_h <= 0:
        return None
    try:
        if is_webp_bytes(data):
            decoded = decode_webp_rgba_scaled(
                data,
                target_w,
                target_h,
                max_dimension=MAX_COVER_DIMENSION,
                max_pixels=MAX_COVER_PIXELS,
                fit=fit,
            )
            if decoded is False:
                return None
            if decoded is not None:
                return _rgba_to_pixbuf(*decoded)
        src = _decode_bytes_scaled(data, target_w, target_h, fit=fit)
        if not src:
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
