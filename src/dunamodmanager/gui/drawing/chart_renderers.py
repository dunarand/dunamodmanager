"""Interactive and exportable technical Cairo charts (Category bars, histograms, storage)."""

from __future__ import annotations

import io
import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING, Callable

import cairo
import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Pango, PangoCairo  # type: ignore

from dunamodmanager.core.analytics.models import RGBA, ModSourceStat
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.utils.formatting import format_size
from dunamodmanager.gui.drawing.cairo_primitives import (
    draw_gradient_rect,
    draw_pango_text,
    draw_rounded_rect,
)

if TYPE_CHECKING:
    from dunamodmanager.core.analytics.models import (
        CardTheme,
        CategoryStat,
        ChartExportConfig,
        FileTypeDistribution,
        GameSummaryMetric,
        HistogramBin,
        StorageStats,
    )


logger = logging.getLogger(__name__)


def _measure_pango_text(ctx: cairo.Context, text: str, font_desc_str: str) -> tuple[float, float]:
    """Measure pixel width and height of a single-line Pango string."""
    layout = PangoCairo.create_layout(ctx)
    layout.set_font_description(Pango.FontDescription.from_string(font_desc_str))
    layout.set_text(text, -1)
    width, height = layout.get_pixel_size()
    return float(width), float(height)


def _render_vertical_histogram(
    ctx: cairo.Context,
    w: float,
    h: float,
    labels: list[str],
    frequencies: list[int],
    theme: CardTheme,
    *,
    label_font_size: int = 8,
) -> None:
    """Render a vertical bar histogram with subtle gridlines and measured label spacing."""
    n_bins = len(frequencies)
    padding_x = 20.0
    top_pad = 28.0
    bottom_pad = 30.0
    chart_w = max(40.0, w - padding_x * 2.0)
    chart_h = max(40.0, h - top_pad - bottom_pad)
    base_y = top_pad + chart_h

    # Subtle horizontal reference gridlines + baseline
    ctx.set_line_width(1.0)
    for frac in (0.33, 0.66, 1.0):
        gy = base_y - chart_h * frac
        ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.08)
        ctx.move_to(padding_x, gy)
        ctx.line_to(padding_x + chart_w, gy)
        ctx.stroke()

    ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.22)
    ctx.move_to(padding_x, base_y)
    ctx.line_to(padding_x + chart_w, base_y)
    ctx.stroke()

    slot_w = chart_w / n_bins
    bar_w = min(64.0, max(16.0, slot_w * 0.58))
    max_freq = max(frequencies, default=1) or 1
    count_font = f"{theme.font_family} Bold 9"
    label_font = f"{theme.font_family} {label_font_size}"

    for idx, (label, freq) in enumerate(zip(labels, frequencies, strict=False)):
        bx = padding_x + (idx * slot_w) + (slot_w - bar_w) / 2.0
        bar_len = max(4.0, (freq / max_freq) * chart_h) if max_freq > 0 else 4.0
        by = base_y - bar_len

        draw_gradient_rect(
            ctx,
            bx,
            by,
            bar_w,
            bar_len,
            color_start=theme.primary_accent,
            color_end=theme.secondary_accent,
            radius=4.0,
            orientation="vertical",
        )

        freq_str = str(freq)
        _, num_h = _measure_pango_text(ctx, freq_str, count_font)
        slot_center_x = bx + (bar_w / 2.0)
        draw_pango_text(
            ctx,
            freq_str,
            slot_center_x - (slot_w / 2.0),
            max(4.0, by - num_h - 4.0),
            count_font,
            theme.text_primary,
            max_w=slot_w,
            alignment=Pango.Alignment.CENTER,
        )

        draw_pango_text(
            ctx,
            label,
            slot_center_x - (slot_w / 2.0),
            base_y + 7.0,
            label_font,
            theme.text_muted,
            max_w=max(20.0, slot_w - 4.0),
            alignment=Pango.Alignment.CENTER,
        )


def _render_donut_with_legend(
    ctx: cairo.Context,
    w: float,
    h: float,
    slices: list[tuple[int, RGBA]],
    legend_rows: list[tuple[str, str, RGBA]],
    total_count: int,
    center_label: str,
    theme: CardTheme,
) -> None:
    """Render a centered [donut + legend] composition with optically aligned swatches."""
    padding_x = 20.0
    padding_y = 14.0
    dot_size = 8.0
    dot_gap = 10.0
    col_gap = 14.0
    label_font = f"{theme.font_family} Bold 10"
    val_font = f"{theme.font_family} 10"

    max_label_w = 0.0
    max_val_w = 0.0
    sample_text_h = 16.0
    for lbl, val, _ in legend_rows:
        lw, lh = _measure_pango_text(ctx, lbl, label_font)
        vw, vh = _measure_pango_text(ctx, val, val_font)
        max_label_w = max(max_label_w, lw)
        max_val_w = max(max_val_w, vw)
        sample_text_h = max(sample_text_h, lh, vh)

    chart_gap = min(32.0, max(18.0, w * 0.045))
    max_donut_d = max(96.0, (w - 2.0 * padding_x) * 0.40)
    outer_r = min((h - 2.0 * padding_y) / 2.0, max_donut_d / 2.0, 76.0)
    natural_legend_w = dot_size + dot_gap + max_label_w + col_gap + max_val_w + 12.0
    max_space = w - 2.0 * padding_x - chart_gap
    if (2.0 * outer_r) + natural_legend_w > max_space:
        outer_r = min(outer_r, max(54.0, (max_space - natural_legend_w) / 2.0))
    outer_r = max(38.0, outer_r)
    inner_r = outer_r * 0.58

    avail_legend_w = max(130.0, max_space - (2.0 * outer_r))
    legend_w = min(avail_legend_w, max(natural_legend_w, min(avail_legend_w, 210.0)))

    total_block_w = (2.0 * outer_r) + chart_gap + legend_w
    block_x = max(padding_x, (w - total_block_w) / 2.0)
    donut_center_x = block_x + outer_r
    donut_center_y = h / 2.0
    legend_x = block_x + (2.0 * outer_r) + chart_gap

    curr_angle = -math.pi / 2.0
    gap = 0.03 if len(slices) > 1 else 0.0
    for count, color in slices:
        frac = count / total_count
        sweep = frac * 2.0 * math.pi
        if sweep > gap:
            start_a = curr_angle + (gap / 2.0)
            end_a = curr_angle + sweep - (gap / 2.0)
            ctx.save()
            ctx.new_sub_path()
            ctx.arc(donut_center_x, donut_center_y, outer_r, start_a, end_a)
            ctx.arc_negative(donut_center_x, donut_center_y, inner_r, end_a, start_a)
            ctx.close_path()
            ctx.set_source_rgba(color.r, color.g, color.b, color.a)
            ctx.fill()
            ctx.restore()
        curr_angle += sweep

    # Center total count & caption vertically inside donut hole
    total_str = f"{total_count}"
    num_font = f"{theme.font_family} Bold 13"
    sub_font = f"{theme.font_family} 9"
    _, num_h = _measure_pango_text(ctx, total_str, num_font)
    _, sub_h = _measure_pango_text(ctx, center_label, sub_font)
    hole_box_w = inner_r * 1.85
    stack_h = num_h + 1.0 + sub_h
    stack_top = donut_center_y - (stack_h / 2.0)

    draw_pango_text(
        ctx,
        total_str,
        donut_center_x - hole_box_w / 2.0,
        stack_top,
        num_font,
        theme.text_primary,
        max_w=hole_box_w,
        alignment=Pango.Alignment.CENTER,
    )
    draw_pango_text(
        ctx,
        center_label,
        donut_center_x - hole_box_w / 2.0,
        stack_top + num_h + 1.0,
        sub_font,
        theme.text_muted,
        max_w=hole_box_w,
        alignment=Pango.Alignment.CENTER,
    )

    # Legend rows with optically centered swatches
    n_rows = max(1, len(legend_rows))
    row_h = min(24.0, max(sample_text_h + 2.0, (h - 2.0 * padding_y) / n_rows))
    start_y = max(padding_y, (h - (n_rows * row_h)) / 2.0)
    val_col_w = min(max_val_w + 6.0, legend_w * 0.45)
    label_col_w = max(48.0, legend_w - dot_size - dot_gap - col_gap - val_col_w)

    for idx, (lbl, val_str, color) in enumerate(legend_rows):
        ly = start_y + (idx * row_h)
        text_y = ly + max(0.0, (row_h - sample_text_h) / 2.0)
        _, drawn_h = draw_pango_text(
            ctx,
            lbl,
            legend_x + dot_size + dot_gap,
            text_y,
            label_font,
            theme.text_primary,
            max_w=label_col_w,
        )
        dot_y = text_y + max(0.0, (drawn_h - dot_size) / 2.0) + 0.5
        draw_rounded_rect(
            ctx,
            legend_x,
            dot_y,
            dot_size,
            dot_size,
            radius=dot_size / 2.0,
            fill_color=color,
        )
        draw_pango_text(
            ctx,
            val_str,
            legend_x + legend_w - val_col_w,
            text_y,
            val_font,
            theme.text_muted,
            max_w=val_col_w,
            alignment=Pango.Alignment.RIGHT,
        )


def paint_chart_card_background(
    ctx: cairo.Context,
    w: float,
    h: float,
    theme: CardTheme,
) -> None:
    """Paint an opaque card background for offscreen exports and non-native chart themes."""
    base = theme.bg_gradient[1] if theme.bg_gradient else theme.card_surface
    ctx.save()
    ctx.rectangle(0.0, 0.0, w, h)
    ctx.set_source_rgba(base.r, base.g, base.b, 1.0)
    ctx.fill()
    ctx.rectangle(0.0, 0.0, w, h)
    ctx.set_source_rgba(
        theme.card_surface.r,
        theme.card_surface.g,
        theme.card_surface.b,
        theme.card_surface.a,
    )
    ctx.fill()
    ctx.restore()


_TITLE_FONT_SIZES: dict[str, int] = {
    "small": 11,
    "medium": 13,
    "large": 16,
}


def compute_chart_chrome_heights(
    config: ChartExportConfig,
    *,
    has_subtitle: bool = False,
) -> tuple[float, float]:
    """Return (top_chrome_height, bottom_chrome_height) reserved for title and footer chrome."""
    top_h = 0.0
    if config.show_title:
        title_pt = _TITLE_FONT_SIZES.get(config.title_size, 13)
        # Approximate line height (~1.45 * pt) + top/bottom padding + optional subtitle
        top_h = 12.0 + (title_pt * 1.55) + 6.0
        if config.show_subtitle and has_subtitle:
            top_h += 17.0

    has_user = config.show_username and bool(config.username.strip())
    bottom_h = 26.0 if (has_user or config.show_watermark) else 0.0
    return top_h, bottom_h


def render_framed_chart(
    ctx: cairo.Context,
    w: float,
    h: float,
    draw_plot: Callable[[cairo.Context, float, float], None],
    theme: CardTheme,
    config: ChartExportConfig,
    *,
    title: str = "",
    subtitle: str = "",
    paint_background: bool = False,
) -> None:
    """Render a technical chart with optional title, subtitle, and attribution footer."""
    if paint_background and not config.transparent_background:
        paint_chart_card_background(ctx, w, h, theme)

    has_subtitle = bool(subtitle.strip())
    top_h, bottom_h = compute_chart_chrome_heights(config, has_subtitle=has_subtitle)
    padding_x = 20.0

    if config.show_title and title:
        title_pt = _TITLE_FONT_SIZES.get(config.title_size, 13)
        title_font = f"{config.title_font_family} Bold {title_pt}"
        _, title_h = draw_pango_text(
            ctx,
            title,
            padding_x,
            12.0,
            title_font,
            theme.text_primary,
            max_w=max(60.0, w - padding_x * 2.0),
        )
        if config.show_subtitle and has_subtitle:
            sub_font = f"{config.body_font_family} 9"
            draw_pango_text(
                ctx,
                subtitle,
                padding_x,
                12.0 + title_h + 2.0,
                sub_font,
                theme.text_muted,
                max_w=max(60.0, w - padding_x * 2.0),
            )
        # Subtle header rule
        rule_y = top_h - 1.0
        ctx.save()
        ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)
        ctx.set_line_width(1.0)
        ctx.move_to(padding_x, rule_y)
        ctx.line_to(max(padding_x, w - padding_x), rule_y)
        ctx.stroke()
        ctx.restore()

    body_h = max(40.0, h - top_h - bottom_h)
    ctx.save()
    ctx.translate(0.0, top_h)
    draw_plot(ctx, w, body_h)
    ctx.restore()

    if bottom_h > 0.0:
        footer_font = f"{config.body_font_family} 8.5"
        _, footer_h = _measure_pango_text(ctx, "Ag", footer_font)
        footer_y = h - bottom_h + max(0.0, (bottom_h - footer_h) / 2.0) - 2.0
        avail_w = max(80.0, w - padding_x * 2.0)

        username = config.username.strip() if config.show_username else ""
        if username:
            user_text = translate("ui.analytics.card.user_library", username=username)
            draw_pango_text(
                ctx,
                user_text,
                padding_x,
                footer_y,
                footer_font,
                theme.text_muted,
                max_w=avail_w * 0.55 if config.show_watermark else avail_w,
            )

        if config.show_watermark:
            wm_text = translate("ui.analytics.card.powered_by")
            wm_w = avail_w * 0.55 if username else avail_w
            draw_pango_text(
                ctx,
                wm_text,
                w - padding_x - wm_w,
                footer_y,
                footer_font,
                theme.text_muted,
                max_w=wm_w,
                alignment=Pango.Alignment.RIGHT,
            )


def render_framed_chart_to_surface(
    draw_plot: Callable[[cairo.Context, float, float], None],
    theme: CardTheme,
    config: ChartExportConfig,
    w: int,
    h: int,
    *,
    title: str = "",
    subtitle: str = "",
) -> cairo.ImageSurface:
    """Render a framed chart to a 32-bit ARGB surface honoring export scale and transparency."""
    scale = max(1, int(config.export_scale))
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w * scale, h * scale)
    ctx = cairo.Context(surface)
    if scale > 1:
        ctx.scale(float(scale), float(scale))
    render_framed_chart(
        ctx,
        float(w),
        float(h),
        draw_plot,
        theme,
        config,
        title=title,
        subtitle=subtitle,
        paint_background=True,
    )
    surface.flush()
    return surface


def render_framed_chart_to_svg(
    target_path: Path | str,
    draw_plot: Callable[[cairo.Context, float, float], None],
    theme: CardTheme,
    config: ChartExportConfig,
    w: int,
    h: int,
    *,
    title: str = "",
    subtitle: str = "",
) -> None:
    """Render a framed chart directly to a vector SVG file."""
    surface = cairo.SVGSurface(str(target_path), float(w), float(h))
    try:
        ctx = cairo.Context(surface)
        render_framed_chart(
            ctx,
            float(w),
            float(h),
            draw_plot,
            theme,
            config,
            title=title,
            subtitle=subtitle,
            paint_background=True,
        )
    finally:
        surface.finish()


def render_category_proportions(
    ctx: cairo.Context,
    w: float,
    h: float,
    categories: list[CategoryStat],
    theme: CardTheme,
    max_categories: int | None = 8,
) -> None:
    """Render horizontal category proportion bars with balanced padding, counts, and percentages."""
    if not categories:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.categories_no_data"),
            w / 2.0 - 80,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
        )
        return

    padding_x = 20.0
    start_y = 20.0
    top_cats = categories[:max_categories] if max_categories is not None else categories
    bar_height = 18.0
    gap = 12.0
    label_w = 160.0
    value_w = 80.0
    bar_x = padding_x + label_w + 10.0
    bar_max_w = max(50.0, w - bar_x - padding_x - value_w)

    max_count = max((c.mod_count for c in top_cats), default=1) or 1

    for idx, cat in enumerate(top_cats):
        y = start_y + idx * (bar_height + gap)
        if y + bar_height > h:
            break

        draw_pango_text(
            ctx,
            cat.category_name,
            padding_x,
            y + 1.0,
            f"{theme.font_family} Medium 10",
            theme.text_primary,
            max_w=label_w,
        )

        draw_rounded_rect(
            ctx,
            bar_x,
            y + 1.0,
            bar_max_w,
            bar_height - 2.0,
            radius=4.0,
            fill_color=RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.18),
        )

        fill_w = max(4.0, (cat.mod_count / max_count) * bar_max_w)
        accent = theme.primary_accent if idx == 0 else theme.secondary_accent
        draw_rounded_rect(
            ctx,
            bar_x,
            y + 1.0,
            fill_w,
            bar_height - 2.0,
            radius=4.0,
            fill_color=accent,
        )

        val_str = f"{cat.mod_count} ({cat.percentage}%)"
        draw_pango_text(
            ctx,
            val_str,
            bar_x + bar_max_w + 12.0,
            y + 1.0,
            f"{theme.font_family} 10",
            theme.text_muted,
            max_w=value_w,
        )


def render_file_histogram(
    ctx: cairo.Context,
    w: float,
    h: float,
    bins: list[HistogramBin],
    theme: CardTheme,
) -> None:
    """Render vertical binned histogram of mod file/archive complexity."""
    if not bins:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.complexity_no_data"),
            0.0,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
            max_w=w,
            alignment=Pango.Alignment.CENTER,
        )
        return

    labels = [b.bin_name.split("(")[0].strip() for b in bins]
    frequencies = [b.frequency for b in bins]
    _render_vertical_histogram(ctx, w, h, labels, frequencies, theme, label_font_size=8)


def render_storage_allocation_bar(
    ctx: cairo.Context,
    w: float,
    h: float,
    storage: StorageStats,
    theme: CardTheme,
) -> None:
    """Render segmented progress bar showing Archives vs Staged vs Deduplication savings."""
    bar_h = 22.0
    gap_y = 14.0
    bar_w = max(50.0, w - 40.0)
    bar_x = 20.0
    radius = 6.0
    badge_size = 10.0
    badge_radius = 2.0
    font_desc = f"{theme.font_family} 10"

    legend_items = [
        (
            translate(
                "ui.analytics.tech.storage_archives",
                size=format_size(storage.total_archive_bytes),
                count=f"{storage.total_archives:,}",
            ),
            theme.primary_accent,
        ),
        (
            translate(
                "ui.analytics.tech.storage_staged",
                size=format_size(storage.staged_bytes),
            ),
            theme.secondary_accent,
        ),
        (
            translate(
                "ui.analytics.tech.storage_saved",
                size=format_size(storage.dedup_saved_bytes),
            ),
            RGBA(0.2, 0.85, 0.5, 0.9),
        ),
    ]

    measured = [_measure_pango_text(ctx, label, font_desc) for label, _ in legend_items]
    legend_th = max((th for _, th in measured), default=16.0)
    total_content_h = bar_h + gap_y + legend_th
    bar_y = max(12.0, (h - total_content_h) / 2.0)

    total_footprint = storage.total_archive_bytes + storage.staged_bytes + storage.dedup_saved_bytes
    if total_footprint <= 0:
        total_footprint = 1

    arch_frac = storage.total_archive_bytes / total_footprint
    stage_frac = storage.staged_bytes / total_footprint
    dedup_frac = storage.dedup_saved_bytes / total_footprint

    draw_rounded_rect(
        ctx,
        bar_x,
        bar_y,
        bar_w,
        bar_h,
        radius=radius,
        fill_color=RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.18),
    )

    # Use rounded container clipping so interior segment boundaries remain sharp and flat
    ctx.save()
    r = min(radius, bar_w / 2.0, bar_h / 2.0)
    ctx.new_sub_path()
    ctx.arc(bar_x + bar_w - r, bar_y + r, r, -math.pi / 2, 0)
    ctx.arc(bar_x + bar_w - r, bar_y + bar_h - r, r, 0, math.pi / 2)
    ctx.arc(bar_x + r, bar_y + bar_h - r, r, math.pi / 2, math.pi)
    ctx.arc(bar_x + r, bar_y + r, r, math.pi, 3 * math.pi / 2)
    ctx.close_path()
    ctx.clip()

    divider_gap = 1.0
    arch_w = max(4.0, bar_w * arch_frac)
    stage_w = max(4.0, bar_w * stage_frac) if stage_frac > 0 else 0.0
    dedup_w = max(4.0, bar_w * dedup_frac) if dedup_frac > 0 else 0.0

    w1 = arch_w - (divider_gap if stage_w > 0 or dedup_w > 0 else 0.0)
    ctx.rectangle(bar_x, bar_y, max(0.0, w1), bar_h)
    ctx.set_source_rgba(
        theme.primary_accent.r,
        theme.primary_accent.g,
        theme.primary_accent.b,
        theme.primary_accent.a,
    )
    ctx.fill()

    if stage_w > 0:
        w2 = stage_w - (divider_gap if dedup_w > 0 else 0.0)
        ctx.rectangle(bar_x + arch_w, bar_y, max(0.0, w2), bar_h)
        ctx.set_source_rgba(
            theme.secondary_accent.r,
            theme.secondary_accent.g,
            theme.secondary_accent.b,
            theme.secondary_accent.a,
        )
        ctx.fill()

    if dedup_w > 0:
        dedup_color = RGBA(0.2, 0.85, 0.5, 0.9)
        ctx.rectangle(bar_x + arch_w + stage_w, bar_y, dedup_w, bar_h)
        ctx.set_source_rgba(dedup_color.r, dedup_color.g, dedup_color.b, dedup_color.a)
        ctx.fill()

    ctx.restore()

    # Distribute the 3 legend items cleanly across the bar width when space allows
    legend_y = bar_y + bar_h + gap_y
    item_widths = [badge_size + 6.0 + tw for tw, _ in measured]
    total_items_w = sum(item_widths)
    n_items = len(legend_items)
    if n_items > 1 and total_items_w + (n_items - 1) * 16.0 <= bar_w:
        gap_x = (bar_w - total_items_w) / (n_items - 1)
    else:
        gap_x = 18.0

    cur_x = bar_x
    for (label, color), (tw, th) in zip(legend_items, measured, strict=False):
        draw_pango_text(
            ctx,
            label,
            cur_x + badge_size + 6.0,
            legend_y,
            font_desc,
            theme.text_primary,
        )
        badge_y = legend_y + max(0.0, (th - badge_size) / 2.0) + 0.5
        draw_rounded_rect(
            ctx,
            cur_x,
            badge_y,
            badge_size,
            badge_size,
            badge_radius,
            fill_color=color,
        )
        cur_x += badge_size + 6.0 + tw + gap_x


def render_release_timeline_histogram(
    ctx: cairo.Context,
    w: float,
    h: float,
    bins: list[HistogramBin],
    theme: CardTheme,
) -> None:
    """Render mod update/release timeline histogram binned by year."""
    if not bins:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.timeline_no_data"),
            0.0,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
            max_w=w,
            alignment=Pango.Alignment.CENTER,
        )
        return

    labels = [b.bin_name for b in bins]
    frequencies = [b.frequency for b in bins]
    _render_vertical_histogram(ctx, w, h, labels, frequencies, theme, label_font_size=9)


def render_multi_game_library_comparison(
    ctx: cairo.Context,
    w: float,
    h: float,
    summaries: list[GameSummaryMetric],
    theme: CardTheme,
    max_games: int | None = 5,
) -> None:
    """Render grouped bar comparison across managed games (mods, active, and disk usage)."""
    if not summaries:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.library_no_data"),
            0.0,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
            max_w=w,
            alignment=Pango.Alignment.CENTER,
        )
        return

    visible = summaries[:max_games] if max_games is not None else summaries
    padding_x = 20.0
    padding_y = 18.0
    bar_h = 16.0
    row_gap = 18.0
    row_step = bar_h + row_gap
    max_mods = max((s.total_mods for s in visible), default=1) or 1

    name_w = 160.0
    stats_w = 180.0
    bar_gap = 12.0

    bar_x = padding_x + name_w + bar_gap
    stats_x = w - padding_x - stats_w
    track_w = max(40.0, stats_x - bar_gap - bar_x)
    radius = 4.0

    name_font = f"{theme.font_family} Bold 10"
    stats_font = f"{theme.font_family} 9"
    _, name_h = _measure_pango_text(ctx, "Ag", name_font)
    _, stats_h = _measure_pango_text(ctx, "0/0", stats_font)

    for idx, s in enumerate(visible):
        by = padding_y + (idx * row_step)
        if by + bar_h > h:
            break

        draw_pango_text(
            ctx,
            s.display_name,
            padding_x,
            by + (bar_h - name_h) / 2.0,
            name_font,
            theme.text_primary,
            max_w=name_w,
        )

        # Background track
        draw_rounded_rect(
            ctx,
            bar_x,
            by,
            track_w,
            bar_h,
            radius=radius,
            fill_color=RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.18),
        )

        if s.total_mods > 0:
            bar_w = max(6.0, (s.total_mods / max_mods) * track_w)
            enabled_frac = max(0.0, min(1.0, s.enabled_mods / s.total_mods))
            enabled_w = bar_w * enabled_frac if s.enabled_mods > 0 else 0.0
            if s.enabled_mods > 0 and enabled_w < 4.0:
                enabled_w = min(bar_w, 4.0)

            # Clip to a single outer rounded pill so enabled/disabled segments join seamlessly
            ctx.save()
            r = min(radius, bar_w / 2.0, bar_h / 2.0)
            ctx.new_sub_path()
            ctx.arc(bar_x + bar_w - r, by + r, r, -math.pi / 2, 0)
            ctx.arc(bar_x + bar_w - r, by + bar_h - r, r, 0, math.pi / 2)
            ctx.arc(bar_x + r, by + bar_h - r, r, math.pi / 2, math.pi)
            ctx.arc(bar_x + r, by + r, r, math.pi, 3 * math.pi / 2)
            ctx.close_path()
            ctx.clip()

            if s.disabled_mods > 0:
                ctx.rectangle(bar_x, by, bar_w, bar_h)
                ctx.set_source_rgba(
                    theme.text_muted.r,
                    theme.text_muted.g,
                    theme.text_muted.b,
                    0.40,
                )
                ctx.fill()

            if enabled_w > 0.0:
                ctx.rectangle(bar_x, by, enabled_w, bar_h)
                ctx.set_source_rgba(
                    theme.primary_accent.r,
                    theme.primary_accent.g,
                    theme.primary_accent.b,
                    theme.primary_accent.a,
                )
                ctx.fill()

            ctx.restore()

        stats_str = translate(
            "ui.analytics.tech.game_mods_summary",
            enabled=s.enabled_mods,
            total=s.total_mods,
            size=format_size(s.total_disk_bytes),
        )
        draw_pango_text(
            ctx,
            stats_str,
            stats_x,
            by + (bar_h - stats_h) / 2.0,
            stats_font,
            theme.text_muted,
            max_w=stats_w,
            alignment=Pango.Alignment.RIGHT,
        )


def render_file_type_donut(
    ctx: cairo.Context,
    w: float,
    h: float,
    file_types: list[FileTypeDistribution],
    theme: CardTheme,
) -> None:
    """Render circular donut chart breakdown of deployed file types with side legend."""
    if not file_types:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.file_type_no_data"),
            0.0,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
            max_w=w,
            alignment=Pango.Alignment.CENTER,
        )
        return

    total_files = sum(ft.file_count for ft in file_types)
    if total_files <= 0:
        return

    base_colors = [
        theme.primary_accent,
        theme.secondary_accent,
        RGBA(0.95, 0.65, 0.25),  # Amber
        RGBA(0.85, 0.35, 0.45),  # Rose
        RGBA(0.45, 0.75, 0.95),  # Cyan
        RGBA(0.65, 0.45, 0.90),  # Purple
        RGBA(0.50, 0.85, 0.50),  # Mint
        RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.6),
    ]

    slices = [
        (item.file_count, base_colors[idx % len(base_colors)])
        for idx, item in enumerate(file_types)
    ]
    legend_rows = [
        (
            item.extension,
            f"{item.file_count} ({item.percentage}%)",
            base_colors[idx % len(base_colors)],
        )
        for idx, item in enumerate(file_types)
    ]
    _render_donut_with_legend(
        ctx,
        w,
        h,
        slices,
        legend_rows,
        total_files,
        translate("ui.analytics.tech.file_type_center_label"),
        theme,
    )


def render_mod_source_composition(
    ctx: cairo.Context,
    w: float,
    h: float,
    sources: list[ModSourceStat],
    theme: CardTheme,
) -> None:
    """Render circular donut chart breakdown of mod origin sources with side legend."""
    total_mods = sum(s.mod_count for s in sources) if sources else 0
    if total_mods <= 0:
        draw_pango_text(
            ctx,
            translate("ui.analytics.tech.source_composition_no_data"),
            0.0,
            h / 2.0 - 10,
            f"{theme.font_family} 11",
            theme.text_muted,
            max_w=w,
            alignment=Pango.Alignment.CENTER,
        )
        return

    source_colors: dict[ModSourceType, RGBA] = {
        ModSourceType.NEXUS: RGBA(0.95, 0.60, 0.20),
        ModSourceType.THUNDERSTORE: RGBA(0.13, 0.52, 0.82),
        ModSourceType.GITHUB: RGBA(0.60, 0.40, 0.88),
        ModSourceType.OFFSITE: RGBA(0.20, 0.75, 0.55),
    }

    slices = [
        (item.mod_count, source_colors.get(item.source_type, theme.primary_accent))
        for item in sources
        if item.mod_count > 0
    ]
    legend_rows = [
        (
            item.display_name,
            f"{item.mod_count} ({item.percentage}%)",
            source_colors.get(item.source_type, theme.primary_accent),
        )
        for item in sources
    ]
    _render_donut_with_legend(
        ctx,
        w,
        h,
        slices,
        legend_rows,
        total_mods,
        translate("ui.analytics.tech.source_composition_center_label"),
        theme,
    )


def copy_cairo_surface_to_clipboard(surface: cairo.ImageSurface) -> None:
    """Serialize Cairo image surface to Gdk.MemoryTexture and PNG for Wayland/X11 clipboard."""
    surface.flush()
    width = surface.get_width()
    height = surface.get_height()
    data = surface.get_data()
    stride = surface.get_stride()

    bytes_data = GLib.Bytes.new(bytes(data))
    texture = Gdk.MemoryTexture.new(
        width,
        height,
        Gdk.MemoryFormat.B8G8R8A8_PREMULTIPLIED,
        bytes_data,
        stride,
    )

    display = Gdk.Display.get_default()
    if not display:
        return

    clipboard = display.get_clipboard()

    # Provide both GdkMemoryTexture (for native GTK apps) and image/png bytes
    # (for standard Wayland/X11 targets like browsers, image editors, chat apps).
    providers: list[Gdk.ContentProvider] = [Gdk.ContentProvider.new_for_value(texture)]
    try:
        buf = io.BytesIO()
        surface.write_to_png(buf)
        png_glib_bytes = GLib.Bytes.new(buf.getvalue())
        providers.append(Gdk.ContentProvider.new_for_bytes("image/png", png_glib_bytes))
    except Exception as exc:
        logger.debug("Failed serializing Cairo surface to PNG for clipboard: %s", exc)

    if len(providers) > 1:
        union_provider = Gdk.ContentProvider.new_union(providers)
        clipboard.set_content(union_provider)
    else:
        clipboard.set_content(providers[0])
