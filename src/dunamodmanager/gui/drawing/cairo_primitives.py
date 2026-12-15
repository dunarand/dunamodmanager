"""Reusable PyCairo and PangoCairo vector graphics drawing primitives."""

from __future__ import annotations

import io
import logging
import math
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

import cairo
import gi

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import GdkPixbuf, Pango, PangoCairo  # type: ignore

if TYPE_CHECKING:
    from dunamodmanager.core.analytics.models import RGBA

logger = logging.getLogger(__name__)
_PIXBUF_SURFACE_CACHE: WeakKeyDictionary[GdkPixbuf.Pixbuf, cairo.ImageSurface] = WeakKeyDictionary()


def _pixbuf_to_surface(pixbuf: GdkPixbuf.Pixbuf) -> cairo.ImageSurface | None:
    """Convert a GdkPixbuf.Pixbuf to a cached cairo.ImageSurface."""
    try:
        cached = _PIXBUF_SURFACE_CACHE.get(pixbuf)
    except TypeError as exc:
        logger.debug("Skipping surface cache lookup for uncacheable pixbuf: %s", exc)
        cached = None
    if cached is not None:
        return cached
    ok, buf = pixbuf.save_to_bufferv("png", ["compression"], ["0"])
    if not ok or not buf:
        return None
    surface = cairo.ImageSurface.create_from_png(io.BytesIO(buf))
    try:
        _PIXBUF_SURFACE_CACHE[pixbuf] = surface
    except TypeError as exc:
        logger.debug("Skipping surface cache store for uncacheable pixbuf: %s", exc)
    return surface


def draw_rounded_rect(
    ctx: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
    fill_color: RGBA | None = None,
    stroke_color: RGBA | None = None,
    stroke_width: float = 1.0,
) -> None:
    """Draw a smooth rounded rectangle with optional fill and stroke."""
    r = min(radius, w / 2.0, h / 2.0)
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()

    if fill_color is not None:
        ctx.set_source_rgba(fill_color.r, fill_color.g, fill_color.b, fill_color.a)
        if stroke_color is not None:
            ctx.fill_preserve()
        else:
            ctx.fill()

    if stroke_color is not None:
        ctx.set_source_rgba(stroke_color.r, stroke_color.g, stroke_color.b, stroke_color.a)
        ctx.set_line_width(stroke_width)
        ctx.stroke()


_DITHER_DATA: bytearray | None = None
_DITHER_PATTERN: cairo.SurfacePattern | None = None


def _get_bayer_dither_pattern() -> cairo.SurfacePattern:
    """Precompute and cache an 8x8 Bayer ordered dithering pattern to eliminate 8-bit banding."""
    global _DITHER_DATA, _DITHER_PATTERN
    if _DITHER_PATTERN is not None:
        return _DITHER_PATTERN

    bayer8 = [
        [0, 32, 8, 40, 2, 34, 10, 42],
        [48, 16, 56, 24, 50, 18, 58, 26],
        [12, 44, 4, 36, 14, 46, 6, 38],
        [60, 28, 52, 20, 62, 30, 54, 22],
        [3, 35, 11, 43, 1, 33, 9, 41],
        [51, 19, 59, 27, 49, 17, 57, 25],
        [15, 47, 7, 39, 13, 45, 5, 37],
        [63, 31, 55, 23, 61, 29, 53, 21],
    ]
    data = bytearray(8 * 8 * 4)
    for r in range(8):
        for c in range(8):
            val = bayer8[r][c]
            if val >= 48:
                a = 2
            elif val >= 24:
                a = 1
            else:
                a = 0
            idx = (r * 8 + c) * 4
            data[idx] = a
            data[idx + 1] = a
            data[idx + 2] = a
            data[idx + 3] = a

    _DITHER_DATA = data
    surf = cairo.ImageSurface.create_for_data(_DITHER_DATA, cairo.Format.ARGB32, 8, 8, 8 * 4)
    pat = cairo.SurfacePattern(surf)
    pat.set_extend(cairo.Extend.REPEAT)
    pat.set_filter(cairo.Filter.NEAREST)
    _DITHER_PATTERN = pat
    return _DITHER_PATTERN


def draw_gradient_rect(
    ctx: cairo.Context,
    x: float,
    y: float,
    w: float,
    h: float,
    color_start: RGBA,
    color_end: RGBA,
    radius: float = 0.0,
    orientation: str = "vertical",
    dither: bool = True,
) -> None:
    """Draw a smooth continuous gradient-filled rectangle with optional spatial dithering."""
    if orientation == "horizontal":
        pat = cairo.LinearGradient(x, y, x + w, y)
    elif orientation == "diagonal":
        pat = cairo.LinearGradient(x, y, x + w, y + h)
    else:
        pat = cairo.LinearGradient(x, y, x, y + h)

    pat.add_color_stop_rgba(0.0, color_start.r, color_start.g, color_start.b, color_start.a)
    pat.add_color_stop_rgba(1.0, color_end.r, color_end.g, color_end.b, color_end.a)

    should_dither = dither and color_start.a >= 0.95 and color_end.a >= 0.95

    if radius > 0:
        r = min(radius, w / 2.0, h / 2.0)
        ctx.new_sub_path()
        ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        ctx.close_path()
        ctx.set_source(pat)
        if should_dither:
            ctx.fill_preserve()
            ctx.set_source(_get_bayer_dither_pattern())
            ctx.fill()
        else:
            ctx.fill()
    else:
        ctx.rectangle(x, y, w, h)
        ctx.set_source(pat)
        if should_dither:
            ctx.fill_preserve()
            ctx.set_source(_get_bayer_dither_pattern())
            ctx.fill()
        else:
            ctx.fill()


def draw_pango_text(
    ctx: cairo.Context,
    text: str,
    x: float,
    y: float,
    font_desc_str: str,
    color: RGBA,
    max_w: float | None = None,
    ellipsize: bool = True,
    alignment: Pango.Alignment = Pango.Alignment.LEFT,
    shadow: bool = False,
) -> tuple[float, float]:
    """Render crisp text using PangoCairo with typography layout and metrics."""
    layout = PangoCairo.create_layout(ctx)
    desc = Pango.FontDescription.from_string(font_desc_str)
    layout.set_font_description(desc)
    layout.set_text(text, -1)
    layout.set_alignment(alignment)

    if max_w is not None and max_w > 0:
        layout.set_width(int(max_w * Pango.SCALE))
        if ellipsize:
            layout.set_ellipsize(Pango.EllipsizeMode.END)

    draw_pango_layout(ctx, layout, x, y, color, shadow=shadow)
    width, height = layout.get_pixel_size()
    return float(width), float(height)


def fit_pango_layout(
    ctx: cairo.Context,
    text: str,
    font: str,
    width: float,
    *,
    min_size: int,
    lines: int,
    overflow_lines: int | None = None,
    ellipsize: bool = True,
) -> Pango.Layout:
    """Wrap text and reduce its font size before applying an optional bounded ellipsis."""
    layout = PangoCairo.create_layout(ctx)
    layout.set_text(" ".join(text.splitlines()), -1)
    layout.set_width(int(width * Pango.SCALE))
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    desc = Pango.FontDescription.from_string(font)
    size = desc.get_size() // Pango.SCALE
    for font_size in range(size, min_size - 1, -1):
        desc.set_size(font_size * Pango.SCALE)
        layout.set_font_description(desc)
        if layout.get_line_count() <= lines:
            return layout

    if ellipsize:
        layout.set_height(-(overflow_lines or lines))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
    return layout


def pango_ink_extents(layout: Pango.Layout) -> tuple[float, float, float, float]:
    """Return optical ink bounds (x, y, width, height) in pixels for a Pango layout."""
    ink, _logical = layout.get_extents()
    scale = float(Pango.SCALE)
    return (
        ink.x / scale,
        ink.y / scale,
        ink.width / scale,
        ink.height / scale,
    )


def measure_pango_text(ctx: cairo.Context, text: str, font_desc_str: str) -> tuple[float, float]:
    """Measure unconstrained natural (width, height) in pixels for a single-line string."""
    layout = PangoCairo.create_layout(ctx)
    layout.set_font_description(Pango.FontDescription.from_string(font_desc_str))
    layout.set_text(" ".join(text.splitlines()), -1)
    width, height = layout.get_pixel_size()
    return float(width), float(height)


def draw_pango_layout(
    ctx: cairo.Context,
    layout: Pango.Layout,
    x: float,
    y: float,
    color: RGBA,
    *,
    shadow: bool = False,
) -> None:
    """Paint a previously measured layout at its final position with optional drop shadow."""
    ctx.save()
    if shadow:
        for dx, dy, alpha in ((1.0, 1.5, 0.45), (2.0, 3.0, 0.25)):
            ctx.move_to(x + dx, y + dy)
            ctx.set_source_rgba(0.0, 0.0, 0.0, alpha * color.a)
            PangoCairo.show_layout(ctx, layout)
    ctx.move_to(x, y)
    ctx.set_source_rgba(color.r, color.g, color.b, color.a)
    PangoCairo.show_layout(ctx, layout)
    ctx.restore()


def draw_pixbuf_fitted(
    ctx: cairo.Context,
    pixbuf: GdkPixbuf.Pixbuf,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float = 0.0,
    content_fit: str = "cover",
    clip: bool = True,
    offset_x: float = 0.0,
    offset_y: float = 0.0,
    user_scale: float = 1.0,
) -> None:
    """Draw a GdkPixbuf onto Cairo context with aspect fitting, clipping, offset, and scale."""
    pw = pixbuf.get_width()
    ph = pixbuf.get_height()
    if pw <= 0 or ph <= 0 or w <= 0 or h <= 0:
        return

    ctx.save()

    # Clip to target box (with optional rounded corners)
    if clip:
        if radius > 0:
            r = min(radius, w / 2.0, h / 2.0)
            ctx.new_sub_path()
            ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
            ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
            ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
            ctx.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
            ctx.close_path()
            ctx.clip()
        else:
            ctx.rectangle(x, y, w, h)
            ctx.clip()

    # Calculate scale factor
    scale_x = w / pw
    scale_y = h / ph

    eff_scale = max(0.1, user_scale)
    if content_fit == "cover":
        scale = max(scale_x, scale_y) * eff_scale
        dest_w = pw * scale
        dest_h = ph * scale
        dest_x = x + (w - dest_w) / 2.0 + offset_x
        dest_y = y + (h - dest_h) / 2.0 + offset_y
    else:  # contain
        scale = min(scale_x, scale_y) * eff_scale
        dest_w = pw * scale
        dest_h = ph * scale
        dest_x = x + (w - dest_w) / 2.0 + offset_x
        dest_y = y + (h - dest_h) / 2.0 + offset_y

    ctx.translate(dest_x, dest_y)
    ctx.scale(scale, scale)
    surface = _pixbuf_to_surface(pixbuf)
    if surface is not None:
        ctx.set_source_surface(surface, 0, 0)
        ctx.paint()
    ctx.restore()
