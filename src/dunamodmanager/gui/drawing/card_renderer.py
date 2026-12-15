"""High-resolution social card compositing and export engine (Poster, Spec Sheet, Mini Badge)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

import cairo
import gi

gi.require_version("GdkPixbuf", "2.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import GdkPixbuf, Pango, PangoCairo  # type: ignore

from dunamodmanager.core.analytics.models import RGBA, CardLayoutMode, CardTheme
from dunamodmanager.core.analytics.stats import (
    StatDescriptor,
    leading_games,
    resolve_stat_descriptors,
)
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.utils.formatting import format_size
from dunamodmanager.gui.drawing.cairo_primitives import (
    draw_gradient_rect,
    draw_pango_layout,
    draw_pango_text,
    draw_pixbuf_fitted,
    draw_rounded_rect,
    fit_pango_layout,
    measure_pango_text,
    pango_ink_extents,
)

if TYPE_CHECKING:
    from dunamodmanager.core.analytics.models import (
        AnalyticsCardConfig,
        GameSummaryMetric,
        HistogramBin,
        ModlistAnalyticsReport,
        ModSourceStat,
    )

logger = logging.getLogger(__name__)


class CardRenderer:
    """Composites production-grade social cards for mod lists onto Cairo surfaces."""

    DIMENSIONS: dict[CardLayoutMode, tuple[int, int]] = {
        CardLayoutMode.POSTER: (1200, 675),  # Standard 16:9 widescreen
        CardLayoutMode.SPEC_SHEET: (1200, 800),  # Dense technical sheet
        CardLayoutMode.MINI_BADGE: (1080, 1080),  # 1:1 Square
    }

    @classmethod
    def render_to_surface(
        cls,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None = None,
        *,
        scale: int = 1,
    ) -> cairo.ImageSurface:
        """Render high-resolution card into offscreen ARGB32 Cairo surface."""
        w, h = cls.DIMENSIONS.get(config.layout_mode, (1200, 675))
        eff_scale = max(1, int(scale))
        surface = cairo.ImageSurface(cairo.Format.ARGB32, w * eff_scale, h * eff_scale)
        ctx = cairo.Context(surface)
        if eff_scale > 1:
            ctx.scale(float(eff_scale), float(eff_scale))

        if config.layout_mode == CardLayoutMode.POSTER:
            cls._render_poster_layout(ctx, w, h, report, config, cover_pixbuf)
        elif config.layout_mode == CardLayoutMode.SPEC_SHEET:
            cls._render_spec_sheet_layout(ctx, w, h, report, config, cover_pixbuf)
        else:
            cls._render_mini_badge_layout(ctx, w, h, report, config, cover_pixbuf)

        return surface

    @classmethod
    def render_to_png(
        cls,
        target_path: Path | str,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None = None,
        *,
        scale: int | None = None,
    ) -> bool:
        """Render and save card directly to a PNG file."""
        try:
            eff_scale = config.export_scale if scale is None else scale
            surface = cls.render_to_surface(report, config, cover_pixbuf, scale=eff_scale)
            surface.write_to_png(str(target_path))
            return True
        except Exception as e:
            logger.error("Failed saving card to PNG %s: %s", target_path, e)
            return False

    @classmethod
    def render_to_svg(
        cls,
        target_path: Path | str,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None = None,
    ) -> bool:
        """Render card as vector SVG."""
        try:
            w, h = cls.DIMENSIONS.get(config.layout_mode, (1200, 675))
            surface = cairo.SVGSurface(str(target_path), w, h)
            ctx = cairo.Context(surface)

            if config.layout_mode == CardLayoutMode.POSTER:
                cls._render_poster_layout(ctx, w, h, report, config, cover_pixbuf)
            elif config.layout_mode == CardLayoutMode.SPEC_SHEET:
                cls._render_spec_sheet_layout(ctx, w, h, report, config, cover_pixbuf)
            else:
                cls._render_mini_badge_layout(ctx, w, h, report, config, cover_pixbuf)

            surface.finish()
            return True
        except Exception as e:
            logger.error("Failed saving card to SVG %s: %s", target_path, e)
            return False

    _COMPACT_STAT_KEYS: frozenset[str] = frozenset(
        {
            "active_ratio",
            "total_mods",
            "managed_games",
            "archive_storage",
            "staged_assets",
            "largest_archive",
            "hardlink_savings",
        }
    )
    POSTER_GAME_FEATURED_KEYS: frozenset[str] = frozenset({"active_ratio"})
    POSTER_LIBRARY_FEATURED_KEYS: frozenset[str] = frozenset(
        {"active_ratio", "managed_games", "leading_games"}
    )
    POSTER_RAIL_CAPACITY: int = 4
    MINI_BADGE_COMPACT_CAPACITY: int = 3
    MINI_BADGE_HIGHLIGHT_CAPACITY: int = 4

    @classmethod
    def poster_featured_keys(cls, is_library: bool) -> frozenset[str]:
        """Return stat keys that occupy dedicated upper/hero slots on Poster cards."""
        return cls.POSTER_LIBRARY_FEATURED_KEYS if is_library else cls.POSTER_GAME_FEATURED_KEYS

    @classmethod
    def resolve_poster_stats(
        cls,
        report: ModlistAnalyticsReport,
        selected_stat_keys: list[str] | None,
    ) -> list[StatDescriptor]:
        """Resolve Poster stats with dedicated featured slots plus up to 4 bottom rail stats."""
        featured_keys = cls.poster_featured_keys(report.game_domain == "all_games")
        all_selected = resolve_stat_descriptors(report, 100, selected_stat_keys)
        featured: list[StatDescriptor] = []
        rail: list[StatDescriptor] = []
        for desc in all_selected:
            if desc.key in featured_keys:
                featured.append(desc)
            elif len(rail) < cls.POSTER_RAIL_CAPACITY:
                rail.append(desc)
        return featured + rail

    @classmethod
    def is_compact_stat(cls, key: str) -> bool:
        """Return whether a stat key renders in Mini Badge's compact KPI strip."""
        return key in cls._COMPACT_STAT_KEYS

    @classmethod
    def resolve_mini_badge_stats(
        cls,
        report: ModlistAnalyticsReport,
        selected_stat_keys: list[str] | None,
        has_artwork: bool,
    ) -> list[StatDescriptor]:
        """Resolve Mini Badge stats using separate compact and highlight budgets with artwork."""
        if not has_artwork:
            return resolve_stat_descriptors(
                report,
                cls.stat_capacity(CardLayoutMode.MINI_BADGE, False),
                selected_stat_keys,
            )
        all_selected = resolve_stat_descriptors(report, 100, selected_stat_keys)
        compact: list[StatDescriptor] = []
        highlights: list[StatDescriptor] = []
        for desc in all_selected:
            if desc.key in cls._COMPACT_STAT_KEYS:
                if len(compact) < cls.MINI_BADGE_COMPACT_CAPACITY:
                    compact.append(desc)
            elif len(highlights) < cls.MINI_BADGE_HIGHLIGHT_CAPACITY:
                highlights.append(desc)
        return compact + highlights

    @staticmethod
    def stat_capacity(layout: CardLayoutMode, has_artwork: bool) -> int:
        """Number of selectable stats the layout can present at a readable size."""
        if layout == CardLayoutMode.POSTER:
            return 5
        if layout == CardLayoutMode.MINI_BADGE:
            return (
                CardRenderer.MINI_BADGE_COMPACT_CAPACITY
                + CardRenderer.MINI_BADGE_HIGHLIGHT_CAPACITY
                if has_artwork
                else 8
            )
        return 0

    @classmethod
    def _render_poster_layout(
        cls,
        ctx: cairo.Context,
        w: int,
        h: int,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None,
    ) -> None:
        theme = cls.effective_theme(config, cover_pixbuf is not None)
        stats = cls.resolve_poster_stats(report, config.selected_stat_keys)
        draw_gradient_rect(
            ctx, 0, 0, w, h, theme.bg_gradient[0], theme.bg_gradient[1], orientation="diagonal"
        )

        if cover_pixbuf is not None and report.game_domain != "all_games":
            cls._draw_illustrated_poster(ctx, w, h, report, config, cover_pixbuf, theme, stats)
        else:
            cls._draw_typographic_poster(ctx, w, h, report, config, cover_pixbuf, theme, stats)

        if config.show_watermark:
            draw_pango_text(
                ctx,
                translate("ui.analytics.card.powered_by"),
                w / 2,
                h - 28,
                f"{theme.font_family} 10",
                theme.text_muted,
                max_w=w / 2 - 48,
                alignment=Pango.Alignment.RIGHT,
            )

    @staticmethod
    def effective_theme(config: AnalyticsCardConfig, has_artwork: bool) -> CardTheme:
        """Return the active theme consistently across artwork and typographic layouts."""
        _ = has_artwork
        return config.theme

    @staticmethod
    def _effective_username(config: AnalyticsCardConfig) -> str:
        """Return display username when enabled, or empty string when hidden."""
        return config.username.strip() if config.show_username else ""

    @staticmethod
    def _paint_layout(
        ctx: cairo.Context,
        layout: Pango.Layout,
        x: float,
        y: float,
        color: RGBA,
        *,
        shadow: bool = False,
    ) -> None:
        """Paint a Pango layout with an optional soft drop shadow."""
        if shadow:
            ctx.save()
            for dx, dy, alpha in ((1.0, 1.5, 0.5), (2.0, 3.0, 0.28)):
                ctx.move_to(x + dx, y + dy)
                ctx.set_source_rgba(0.0, 0.0, 0.0, alpha * color.a)
                PangoCairo.show_layout(ctx, layout)
            ctx.restore()
        draw_pango_layout(ctx, layout, x, y, color)

    @staticmethod
    def _poster_identity(
        ctx: cairo.Context,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        theme: CardTheme,
        width: float,
        *,
        illustrated: bool,
    ) -> list[tuple[Pango.Layout, RGBA]]:
        layouts = []
        family = theme.font_family
        username = CardRenderer._effective_username(config)
        if username:
            text = (
                translate("ui.analytics.card.user_library", username=username)
                if report.game_domain == "all_games"
                else translate("ui.analytics.card.user_mod_loadout", username=username)
            )
            byline = fit_pango_layout(
                ctx,
                text,
                f"{family} Bold 14" if not illustrated else f"{family} 16",
                width,
                min_size=12,
                lines=2,
            )
            layouts.append((byline, theme.text_primary if illustrated else theme.primary_accent))
        if config.show_game_title:
            sizes = (
                {"small": 41, "medium": 55, "large": 68}
                if illustrated
                else {"small": 34, "medium": 46, "large": 53}
            )
            size = sizes.get(config.title_size, sizes["medium"])
            title = fit_pango_layout(
                ctx,
                report.game_display_name,
                f"{family} Bold {size}",
                width,
                min_size=27,
                lines=2,
                overflow_lines=3 if illustrated else 2,
            )
            layouts.append((title, theme.text_primary))
        return layouts

    @classmethod
    def _draw_poster_identity(
        cls,
        ctx: cairo.Context,
        layouts: list[tuple[Pango.Layout, RGBA]],
        x: float,
        y: float,
        *,
        shadow: bool = False,
    ) -> None:
        for layout, color in layouts:
            cls._paint_layout(ctx, layout, x, y, color, shadow=shadow)
            y += layout.get_pixel_size()[1]

    @classmethod
    def _draw_illustrated_poster(
        cls,
        ctx: cairo.Context,
        w: float,
        h: float,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover: GdkPixbuf.Pixbuf,
        theme: CardTheme,
        stats: list[StatDescriptor],
    ) -> None:
        margin = 48.0
        featured = next((stat for stat in stats if stat.key == "active_ratio"), None)
        facts = [stat for stat in stats if stat != featured][:4]
        footer_h = 36.0 if config.show_watermark else 18.0
        fact_entries, facts_h = (
            cls._layout_poster_facts(ctx, facts, w - margin * 2, theme) if facts else ([], 0.0)
        )
        rail_y = h - footer_h - facts_h - 16.0 if facts else h - footer_h
        baseline = rail_y - (26.0 if facts else 32.0)
        title_w = w * 0.62 if featured else w - margin * 2
        identity = cls._poster_identity(ctx, report, config, theme, title_w, illustrated=True)
        title_h = sum(layout.get_pixel_size()[1] for layout, _ in identity)
        if identity:
            last_layout = identity[-1][0]
            _ix, last_iy, _iw, last_ih = pango_ink_extents(last_layout)
            last_logical_h = float(last_layout.get_pixel_size()[1])
            bottom_pad = max(0.0, last_logical_h - (last_iy + last_ih))
        else:
            bottom_pad = 0.0
        title_y = baseline - title_h + bottom_pad
        if config.title_position == "top_left":
            title_y = margin
        elif config.title_position == "center":
            title_y = (rail_y - title_h) / 2

        draw_pixbuf_fitted(
            ctx,
            cover,
            0,
            0,
            w,
            h,
            offset_x=config.artwork_offset_x,
            offset_y=config.artwork_offset_y,
            user_scale=config.artwork_scale,
        )
        if identity or featured or facts or config.show_watermark:
            cls._draw_poster_tone(ctx, w, h, rail_y, theme)
        if identity and config.title_position in {"top_left", "center"}:
            cls._draw_title_tone(ctx, w, h, title_y, title_h, title_w, theme)
        if featured:
            metric_w = w - 3 * margin - title_w
            value, caption = cls._poster_metric(
                ctx, metric_w, featured, theme, size=76, alignment=Pango.Alignment.RIGHT
            )
            _vx, val_iy, _vw, val_ih = pango_ink_extents(value)
            val_y = baseline - (val_iy + val_ih)
            cap_h = float(caption.get_pixel_size()[1])
            cap_y = val_y + val_iy - cap_h - 6.0
            cls._draw_metric_tone(ctx, w, (cap_y + baseline) / 2, theme)
            cap_color = RGBA(*theme.text_primary[:3], 0.84)
            cls._paint_layout(
                ctx, caption, w - margin - metric_w, cap_y, cap_color, shadow=config.text_shadow
            )
            cls._paint_layout(
                ctx,
                value,
                w - margin - metric_w,
                val_y,
                theme.text_primary,
                shadow=config.text_shadow,
            )
        cls._draw_poster_identity(ctx, identity, margin, title_y, shadow=config.text_shadow)

        if facts:
            cls._draw_poster_rule(ctx, margin, w - margin * 2, rail_y, theme.text_muted)
            ctx.set_source_rgba(*theme.primary_accent)
            ctx.rectangle(margin, rail_y, 64, 3)
            ctx.fill()
            cls._paint_poster_facts(
                ctx, fact_entries, margin, rail_y + 15, theme, shadow=config.text_shadow
            )

    @staticmethod
    def _poster_shade(theme: CardTheme) -> RGBA:
        surface = theme.card_surface
        white_ink = theme.text_primary.luminance >= 0.5
        neutral = 0.01 if white_ink else 0.99
        base = neutral * 0.78
        return RGBA(base + surface.r * 0.22, base + surface.g * 0.22, base + surface.b * 0.22)

    @classmethod
    def _draw_poster_tone(
        cls, ctx: cairo.Context, w: float, h: float, rail_y: float, theme: CardTheme
    ) -> None:
        shade = cls._poster_shade(theme)
        ramp = cairo.LinearGradient(0, 0, 0, h)
        # Start the grade in the scene and carry it across the entire canvas.
        rail = rail_y / h
        for pos, alpha in [
            (0, 0),
            (0.30, 0),
            (0.47, 0.19),
            (0.62, 0.58),
            (rail - 0.10, 0.79),
            (rail, 0.95),
            (1, 0.99),
        ]:
            ramp.add_color_stop_rgba(pos, *shade[:3], alpha)
        ctx.set_source(ramp)
        ctx.rectangle(0, 0, w, h)
        ctx.fill()

    @classmethod
    def _draw_metric_tone(cls, ctx: cairo.Context, w: float, y: float, theme: CardTheme) -> None:
        shade = cls._poster_shade(theme)
        tone = cairo.RadialGradient(w * 0.91, y, 0, w * 0.91, y, w * 0.44)
        tone.add_color_stop_rgba(0, *shade[:3], 0.64)
        tone.add_color_stop_rgba(0.35, *shade[:3], 0.60)
        tone.add_color_stop_rgba(0.70, *shade[:3], 0.24)
        tone.add_color_stop_rgba(1, *shade[:3], 0)
        ctx.set_source(tone)
        ctx.paint()

    @classmethod
    def _draw_title_tone(
        cls,
        ctx: cairo.Context,
        w: float,
        h: float,
        y: float,
        text_h: float,
        width: float,
        theme: CardTheme,
    ) -> None:
        shade = cls._poster_shade(theme)
        ramp = cairo.LinearGradient(0, 0, 0, h)
        fade = 180.0
        if y > fade:
            ramp.add_color_stop_rgba((y - fade) / h, *shade[:3], 0)
        ramp.add_color_stop_rgba(y / h, *shade[:3], 0.83)
        ramp.add_color_stop_rgba((y + text_h) / h, *shade[:3], 0.83)
        ramp.add_color_stop_rgba(min(h, y + text_h + fade) / h, *shade[:3], 0)
        mask = cairo.LinearGradient(0, 0, w, 0)
        mask.add_color_stop_rgba(min(1, (width + 48) / w), 0, 0, 0, 1)
        mask.add_color_stop_rgba(1, 0, 0, 0, 0)
        ctx.set_source(ramp)
        ctx.mask(mask)

    @classmethod
    def _draw_typographic_poster(
        cls,
        ctx: cairo.Context,
        w: float,
        h: float,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover: GdkPixbuf.Pixbuf | None,
        theme: CardTheme,
        stats: list[StatDescriptor],
    ) -> None:
        margin = 48.0
        width = w - margin * 2
        header_w = width if cover is None else width * 0.66
        identity = cls._poster_identity(ctx, report, config, theme, header_w, illustrated=False)
        header_h = sum(layout.get_pixel_size()[1] for layout, _ in identity)
        if cover is not None:
            art_w = width * 0.28
            draw_pixbuf_fitted(
                ctx,
                cover,
                w - margin - art_w,
                margin,
                art_w,
                max(92, header_h),
                radius=12.0,
                offset_x=config.artwork_offset_x,
                offset_y=config.artwork_offset_y,
                user_scale=config.artwork_scale,
            )
        cls._draw_poster_identity(ctx, identity, margin, margin, shadow=config.text_shadow)
        if not stats:
            return

        rule_y = margin + max(header_h, 92 if cover else 0) + 18 if identity or cover else margin
        cls._draw_poster_rule(ctx, margin, width, rule_y, theme.text_muted)
        ctx.set_source_rgba(*theme.primary_accent)
        ctx.rectangle(margin, rule_y, 64, 3)
        ctx.fill()

        body_top = rule_y + 24.0
        footer_h = 42.0 if config.show_watermark else 28.0
        featured = next((stat for stat in stats if stat.key == "active_ratio"), None)
        game_count = next((stat for stat in stats if stat.key == "managed_games"), None)
        if featured is None:
            featured, game_count = game_count, None
        has_ranking = any(stat.key == "leading_games" for stat in stats)
        facts = [
            stat
            for stat in stats
            if stat not in (featured, game_count) and stat.key != "leading_games"
        ]

        # Reserve clean bottom rail when extra facts are present
        if facts:
            fact_entries, facts_h = cls._layout_poster_facts(ctx, facts, width, theme)
            rail_y = h - footer_h - facts_h - 14.0
            cards_bottom = rail_y - 22.0
        else:
            fact_entries = []
            rail_y = h - footer_h
            cards_bottom = h - footer_h

        cards_h = max(140.0, cards_bottom - body_top)
        chart_x = margin
        if featured is not None:
            block_w = width * 0.35 if has_ranking else width
            chart_x += block_w + 22.0
            cls._draw_poster_summary(
                ctx,
                margin,
                body_top,
                block_w,
                cards_h,
                featured,
                game_count,
                theme,
                horizontal=not has_ranking and game_count is not None,
            )

        if has_ranking:
            chart_w = w - margin - chart_x
            max_leaders = 4 if facts else 5
            leaders = leading_games(report, limit=max_leaders)
            cls._draw_poster_chart(ctx, chart_x, body_top, chart_w, cards_h, leaders, theme)

        if facts:
            cls._draw_poster_rule(ctx, margin, width, rail_y, theme.text_muted)
            cls._paint_poster_facts(
                ctx, fact_entries, margin, rail_y + 14.0, theme, shadow=config.text_shadow
            )

    @staticmethod
    def _draw_poster_rule(
        ctx: cairo.Context, x: float, width: float, y: float, color: RGBA
    ) -> None:
        ctx.set_source_rgba(*color[:3], color.a * 0.33)
        ctx.rectangle(x, y, width, 1)
        ctx.fill()

    @staticmethod
    def _poster_metric(
        ctx: cairo.Context,
        width: float,
        stat: StatDescriptor,
        theme: CardTheme,
        *,
        size: int,
        alignment: Pango.Alignment = Pango.Alignment.LEFT,
    ) -> tuple[Pango.Layout, Pango.Layout]:
        family = theme.font_family
        value = fit_pango_layout(
            ctx, stat.value, f"{family} Bold {size}", width, min_size=28, lines=1
        )
        label = fit_pango_layout(ctx, stat.label, f"{family} 17", width, min_size=14, lines=2)
        for layout in (value, label):
            layout.set_auto_dir(False)
            layout.set_alignment(alignment)
        return value, label

    @classmethod
    def _draw_poster_summary(
        cls,
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        featured: StatDescriptor,
        game_count: StatDescriptor | None,
        theme: CardTheme,
        *,
        horizontal: bool = False,
    ) -> None:
        family = theme.font_family
        stroke = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16)
        draw_rounded_rect(
            ctx, x, y, w, h, radius=16.0, fill_color=theme.card_surface, stroke_color=stroke
        )
        draw_rounded_rect(
            ctx, x + 12.0, y + 24.0, 4.0, h - 48.0, radius=2.0, fill_color=theme.primary_accent
        )

        inner_x = x + 32.0
        inner_w = max(80.0, w - 56.0)

        if horizontal and game_count is not None:
            col_gap = 40.0
            col_w = (inner_w - col_gap) / 2.0
            items = (
                (featured, theme.primary_accent, min(68, max(38, int(h * 0.28)))),
                (game_count, theme.text_primary, min(58, max(32, int(h * 0.24)))),
            )
            for idx, (stat, val_col, val_sz) in enumerate(items):
                cx = inner_x + idx * (col_w + col_gap)
                if idx > 0:
                    ctx.set_source_rgba(
                        theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16
                    )
                    ctx.rectangle(cx - col_gap / 2.0, y + 28.0, 1.0, h - 56.0)
                    ctx.fill()
                lbl_lay = fit_pango_layout(
                    ctx, stat.label, f"{family} 15", col_w, min_size=12, lines=2
                )
                val_lay = fit_pango_layout(
                    ctx, stat.value, f"{family} Bold {val_sz}", col_w, min_size=26, lines=1
                )
                lbl_h = float(lbl_lay.get_pixel_size()[1])
                val_h = float(val_lay.get_pixel_size()[1])
                top = y + max(20.0, (h - (lbl_h + 8.0 + val_h)) / 2.0)
                draw_pango_layout(ctx, lbl_lay, cx, top, theme.text_muted)
                draw_pango_layout(ctx, val_lay, cx, top + lbl_h + 8.0, val_col)
            return

        lbl_lay = fit_pango_layout(
            ctx, featured.label, f"{family} 14", inner_w, min_size=11, lines=2
        )
        val_size = min(66, max(36, int(h * 0.22)))
        val_lay = fit_pango_layout(
            ctx, featured.value, f"{family} Bold {val_size}", inner_w, min_size=26, lines=1
        )
        lbl_h = float(lbl_lay.get_pixel_size()[1])
        val_h = float(val_lay.get_pixel_size()[1])

        sec_h = 0.0
        gc_lbl = gc_val = None
        if game_count is not None:
            gc_lbl = fit_pango_layout(
                ctx, game_count.label, f"{family} 13", inner_w, min_size=11, lines=1
            )
            gc_val = fit_pango_layout(
                ctx, game_count.value, f"{family} Bold 30", inner_w, min_size=18, lines=1
            )
            sec_h = (
                22.0
                + 18.0
                + float(gc_lbl.get_pixel_size()[1])
                + 4.0
                + float(gc_val.get_pixel_size()[1])
            )

        total_h = lbl_h + 6.0 + val_h + sec_h
        cur_y = y + max(20.0, (h - total_h) / 2.0)

        draw_pango_layout(ctx, lbl_lay, inner_x, cur_y, theme.text_muted)
        cur_y += lbl_h + 6.0
        draw_pango_layout(ctx, val_lay, inner_x, cur_y, theme.primary_accent)
        cur_y += val_h

        if gc_lbl is not None and gc_val is not None:
            cur_y += 22.0
            cls._draw_poster_rule(ctx, inner_x, inner_w, cur_y, theme.text_muted)
            cur_y += 18.0
            draw_pango_layout(ctx, gc_lbl, inner_x, cur_y, theme.text_muted)
            cur_y += float(gc_lbl.get_pixel_size()[1]) + 4.0
            draw_pango_layout(ctx, gc_val, inner_x, cur_y, theme.text_primary)

    @staticmethod
    def _allocate_fact_widths(
        ctx: cairo.Context,
        facts: list[StatDescriptor],
        total_w: float,
        gap: float,
        family: str,
    ) -> list[float]:
        """Distribute horizontal space proportionally to measured text widths."""
        count = len(facts)
        if count == 0:
            return []
        avail_w = max(1.0, total_w - gap * (count - 1))
        if count == 1:
            return [avail_w]

        natural = []
        for stat in facts:
            lbl_w = measure_pango_text(ctx, stat.label, f"{family} 13")[0]
            val_w = measure_pango_text(ctx, stat.value, f"{family} Bold 22")[0]
            sub_w = (
                measure_pango_text(ctx, stat.subtitle, f"{family} 12")[0] if stat.subtitle else 0.0
            )
            natural.append(max(lbl_w, val_w, sub_w, 96.0))

        total_nat = sum(natural)
        if total_nat <= avail_w:
            extra = (avail_w - total_nat) / count
            return [nw + extra for nw in natural]

        min_col = min(135.0, avail_w / count * 0.65)
        spare = max(0.0, avail_w - min_col * count)
        excess = [max(0.0, nw - min_col) for nw in natural]
        total_excess = sum(excess)
        if total_excess <= 0:
            return [avail_w / count] * count
        return [min_col + spare * (ex / total_excess) for ex in excess]

    @classmethod
    def _layout_poster_facts(
        cls,
        ctx: cairo.Context,
        facts: list[StatDescriptor],
        w: float,
        theme: CardTheme,
    ) -> tuple[list[tuple[float, Pango.Layout, Pango.Layout, Pango.Layout | None]], float]:
        """Measure non-ellipsizing wrapped poster facts and return (entries, max_height)."""
        if not facts:
            return [], 0.0
        gap = 22.0 if len(facts) >= 4 else 28.0
        family = theme.font_family
        col_widths = cls._allocate_fact_widths(ctx, facts, w, gap, family)
        entries: list[tuple[float, Pango.Layout, Pango.Layout, Pango.Layout | None]] = []
        offset = 0.0
        max_h = 0.0
        for stat, col_w in zip(facts, col_widths, strict=True):
            lbl = fit_pango_layout(
                ctx, stat.label, f"{family} 13", col_w, min_size=11, lines=2, ellipsize=False
            )
            val_lines = 1 if len(stat.value.split()) <= 1 else 2
            val = fit_pango_layout(
                ctx,
                stat.value,
                f"{family} Bold 21",
                col_w,
                min_size=14,
                lines=val_lines,
                ellipsize=False,
            )
            sub = (
                fit_pango_layout(
                    ctx,
                    stat.subtitle,
                    f"{family} 12",
                    col_w,
                    min_size=10,
                    lines=2,
                    ellipsize=False,
                )
                if stat.subtitle
                else None
            )
            col_h = (
                float(lbl.get_pixel_size()[1])
                + 3.0
                + float(val.get_pixel_size()[1])
                + (3.0 + float(sub.get_pixel_size()[1]) if sub is not None else 0.0)
            )
            max_h = max(max_h, col_h)
            entries.append((offset, lbl, val, sub))
            offset += col_w + gap
        return entries, min(170.0, max_h)

    @classmethod
    def _paint_poster_facts(
        cls,
        ctx: cairo.Context,
        entries: list[tuple[float, Pango.Layout, Pango.Layout, Pango.Layout | None]],
        x: float,
        y: float,
        theme: CardTheme,
        *,
        shadow: bool = False,
    ) -> None:
        for offset, lbl, val, sub in entries:
            left = x + offset
            cls._paint_layout(ctx, lbl, left, y, theme.text_muted, shadow=shadow)
            val_y = y + float(lbl.get_pixel_size()[1]) + 3.0
            cls._paint_layout(ctx, val, left, val_y, theme.text_primary, shadow=shadow)
            if sub is not None:
                sub_y = val_y + float(val.get_pixel_size()[1]) + 3.0
                cls._paint_layout(ctx, sub, left, sub_y, theme.text_muted, shadow=shadow)

    @staticmethod
    def _draw_poster_chart(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        height: float,
        leaders: list[GameSummaryMetric],
        theme: CardTheme,
    ) -> float:
        family = theme.font_family
        stroke = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16)
        draw_rounded_rect(
            ctx, x, y, w, height, radius=16.0, fill_color=theme.card_surface, stroke_color=stroke
        )

        pad_x = 28.0
        inner_x = x + pad_x
        inner_w = max(80.0, w - pad_x * 2.0)

        ctx.set_source_rgba(*theme.primary_accent)
        ctx.rectangle(inner_x, y + 22.0, 28.0, 3.0)
        ctx.fill()
        _hw, hh = draw_pango_text(
            ctx,
            translate("ui.analytics.stats.leading_games"),
            inner_x,
            y + 32.0,
            f"{family} 13",
            theme.text_muted,
            max_w=inner_w,
        )
        if not leaders:
            return height

        scale = max(1, leaders[0].enabled_mods)
        list_top = y + 32.0 + hh + 18.0
        avail_h = max(60.0, (y + height - 24.0) - list_top)
        row_step = min(76.0, max(42.0, avail_h / len(leaders)))
        bar_h = 8.0 if row_step >= 56.0 else 6.0
        track_col = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)

        for index, game in enumerate(leaders):
            row_y = list_top + index * row_step
            count_text = translate_plural("ui.analytics.stats.enabled_count", game.enabled_mods)
            count_w = min(
                inner_w * 0.36,
                max(90.0, measure_pango_text(ctx, count_text, f"{family} 12")[0] + 10.0),
            )
            title = fit_pango_layout(
                ctx,
                game.display_name,
                f"{family} Bold 16",
                inner_w - count_w - 12.0,
                min_size=12,
                lines=1,
            )
            draw_pango_layout(ctx, title, inner_x, row_y, theme.text_primary)
            th = float(title.get_pixel_size()[1])
            draw_pango_text(
                ctx,
                count_text,
                inner_x + inner_w - count_w,
                row_y + 3.0,
                f"{family} 12",
                theme.text_muted,
                max_w=count_w,
                alignment=Pango.Alignment.RIGHT,
            )
            bar_y = row_y + th + 8.0
            draw_rounded_rect(
                ctx, inner_x, bar_y, inner_w, bar_h, radius=bar_h / 2.0, fill_color=track_col
            )
            fill = (
                theme.primary_accent
                if index == 0
                else RGBA(
                    theme.primary_accent.r, theme.primary_accent.g, theme.primary_accent.b, 0.68
                )
            )
            fill_w = max(bar_h, inner_w * game.enabled_mods / scale)
            draw_rounded_rect(
                ctx, inner_x, bar_y, fill_w, bar_h, radius=bar_h / 2.0, fill_color=fill
            )
        return height

    # ── 2. Spec Sheet Layout (Technical Data-Dense) ───────────────────────────

    @staticmethod
    def _draw_spec_section_header(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        title: str,
        theme: CardTheme,
        accent: RGBA | None = None,
    ) -> float:
        """Draw a crisp technical section heading with accent notch and hairline."""
        bar_color = accent or theme.primary_accent
        ctx.set_source_rgba(*bar_color)
        ctx.rectangle(x, y + 3.0, 22.0, 3.0)
        ctx.fill()
        _tw, th = draw_pango_text(
            ctx,
            title,
            x,
            y + 11.0,
            f"{theme.font_family} Bold 11",
            bar_color,
            max_w=w,
        )
        rule_y = y + 11.0 + th + 6.0
        ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16)
        ctx.rectangle(x, rule_y, w, 1.0)
        ctx.fill()
        return rule_y + 12.0

    @staticmethod
    def _draw_spec_highlight(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        label: str,
        value: str,
        detail: str,
        theme: CardTheme,
    ) -> float:
        """Draw a flowing highlight block (label, adaptive value, detail) and return next Y."""
        family = theme.font_family
        _lw, lh = draw_pango_text(
            ctx, label, x, y, f"{family} Bold 9.5", theme.secondary_accent, max_w=w
        )
        val_layout = fit_pango_layout(ctx, value, f"{family} Bold 13", w, min_size=11, lines=2)
        val_y = y + lh + 3.0
        draw_pango_layout(ctx, val_layout, x, val_y, theme.text_primary)
        next_y = val_y + float(val_layout.get_pixel_size()[1]) + 3.0
        if detail:
            _dw, dh = draw_pango_text(
                ctx, detail, x, next_y, f"{family} 9.5", theme.text_muted, max_w=w
            )
            next_y += dh
        return next_y + 14.0

    @staticmethod
    def _draw_spec_bar_row(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        label: str,
        meta: str,
        ratio: float,
        fill_color: RGBA,
        theme: CardTheme,
        *,
        bar_height: float = 6.0,
    ) -> float:
        """Draw a labeled progress bar with full-width track and generous text-to-bar padding."""
        family = theme.font_family
        meta_w = min(w * 0.42, max(64.0, measure_pango_text(ctx, meta, f"{family} 9.5")[0] + 8.0))
        _lw, lh = draw_pango_text(
            ctx, label, x, y, f"{family} Medium 10", theme.text_primary, max_w=w - meta_w - 8.0
        )
        draw_pango_text(
            ctx,
            meta,
            x + w - meta_w,
            y + 1.0,
            f"{family} 9.5",
            theme.text_muted,
            max_w=meta_w,
            alignment=Pango.Alignment.RIGHT,
        )
        bar_y = y + lh + 6.0
        track_color = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)
        draw_rounded_rect(
            ctx, x, bar_y, w, bar_height, radius=bar_height / 2.0, fill_color=track_color
        )
        clamped = max(0.0, min(1.0, ratio))
        if clamped > 0.0:
            fill_w = max(bar_height, w * clamped)
            draw_rounded_rect(
                ctx, x, bar_y, fill_w, bar_height, radius=bar_height / 2.0, fill_color=fill_color
            )
        return bar_y + bar_height + 11.0

    @staticmethod
    def _draw_spec_timeline(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        bins: list[HistogramBin],
        theme: CardTheme,
    ) -> None:
        """Render a compact vertical bar histogram for mod release/update timeline."""
        if not bins or h < 70.0:
            return
        family = theme.font_family
        visible = bins[-8:]
        max_freq = max((b.frequency for b in visible), default=0)
        if max_freq <= 0:
            return

        label_h = 18.0
        val_h = 15.0
        chart_top = y + val_h + 2.0
        chart_bottom = y + h - label_h - 4.0
        chart_h = max(24.0, chart_bottom - chart_top)

        count = len(visible)
        gap = 8.0 if count <= 6 else 6.0
        bar_w = max(10.0, (w - gap * (count - 1)) / count)

        # Baseline rule
        ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.22)
        ctx.rectangle(x, chart_bottom, w, 1.0)
        ctx.fill()

        peak_color = theme.primary_accent
        bar_color = RGBA(peak_color.r, peak_color.g, peak_color.b, 0.52)

        for idx, item in enumerate(visible):
            bx = x + idx * (bar_w + gap)
            ratio = item.frequency / max_freq
            bh = max(4.0, chart_h * ratio) if item.frequency > 0 else 0.0
            by = chart_bottom - bh
            if bh > 0.0:
                draw_rounded_rect(
                    ctx,
                    bx,
                    by,
                    bar_w,
                    bh,
                    radius=min(3.5, bar_w / 2.0),
                    fill_color=peak_color if item.frequency == max_freq else bar_color,
                )
                if item.frequency == max_freq or count <= 6:
                    draw_pango_text(
                        ctx,
                        str(item.frequency),
                        bx - 4.0,
                        max(y, by - val_h),
                        f"{family} 8.5",
                        theme.text_muted,
                        max_w=bar_w + 8.0,
                        alignment=Pango.Alignment.CENTER,
                    )
            short_lbl = item.bin_name[-4:] if len(item.bin_name) > 5 else item.bin_name
            draw_pango_text(
                ctx,
                short_lbl,
                bx - 4.0,
                chart_bottom + 5.0,
                f"{family} 8.5",
                theme.text_muted,
                max_w=bar_w + 8.0,
                alignment=Pango.Alignment.CENTER,
            )

    @staticmethod
    def _draw_spec_sources(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        avail_h: float,
        sources: list[ModSourceStat],
        theme: CardTheme,
    ) -> None:
        """Render a stacked horizontal source composition bar and compact legend."""
        active = [s for s in sources if s.mod_count > 0]
        if not active or avail_h < 50.0:
            return
        family = theme.font_family
        palette = (
            theme.primary_accent,
            theme.secondary_accent,
            RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.72),
            RGBA(theme.primary_accent.r, theme.primary_accent.g, theme.primary_accent.b, 0.45),
        )
        total = sum(s.mod_count for s in active) or 1

        # Stacked horizontal bar clipped to a rounded pill
        bar_h = 8.0
        ctx.save()
        r = bar_h / 2.0
        ctx.new_sub_path()
        ctx.arc(x + w - r, y + r, r, -1.5707963267948966, 0.0)
        ctx.arc(x + w - r, y + bar_h - r, r, 0.0, 1.5707963267948966)
        ctx.arc(x + r, y + bar_h - r, r, 1.5707963267948966, 3.141592653589793)
        ctx.arc(x + r, y + r, r, 3.141592653589793, 4.71238898038469)
        ctx.close_path()
        ctx.clip()

        seg_x = x
        for idx, src in enumerate(active):
            seg_w = w * (src.mod_count / total)
            if idx == len(active) - 1:
                seg_w = max(0.0, x + w - seg_x)
            col = palette[idx % len(palette)]
            ctx.set_source_rgba(*col)
            ctx.rectangle(seg_x, y, seg_w, bar_h)
            ctx.fill()
            if idx > 0:
                ctx.set_source_rgba(*theme.card_surface[:3], 1.0)
                ctx.rectangle(seg_x, y, 2.0, bar_h)
                ctx.fill()
            seg_x += seg_w
        ctx.restore()

        row_y = y + bar_h + 14.0
        max_rows = max(1, min(4, int((avail_h - bar_h - 14.0) // 22.0)))
        for idx, src in enumerate(active[:max_rows]):
            col = palette[idx % len(palette)]
            draw_rounded_rect(ctx, x, row_y + 4.0, 8.0, 8.0, radius=2.5, fill_color=col)
            meta = f"{src.percentage:.1f}% ({src.mod_count})"
            meta_w = min(
                w * 0.44, max(68.0, measure_pango_text(ctx, meta, f"{family} 9.5")[0] + 8.0)
            )
            draw_pango_text(
                ctx,
                src.display_name,
                x + 16.0,
                row_y,
                f"{family} Medium 10",
                theme.text_primary,
                max_w=w - 16.0 - meta_w - 8.0,
            )
            draw_pango_text(
                ctx,
                meta,
                x + w - meta_w,
                row_y + 1.0,
                f"{family} 9.5",
                theme.text_muted,
                max_w=meta_w,
                alignment=Pango.Alignment.RIGHT,
            )
            row_y += 22.0

    @classmethod
    def _render_spec_sheet_layout(
        cls,
        ctx: cairo.Context,
        w: int,
        h: int,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None,
    ) -> None:
        theme = config.theme
        family = theme.font_family
        draw_gradient_rect(ctx, 0, 0, w, h, theme.bg_gradient[0], theme.bg_gradient[1])

        margin = 32.0
        content_w = w - margin * 2.0
        stroke_subtle = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)

        # ── Adaptive Header Strip ─────────────────────────────────────────────
        is_library = report.game_domain == "all_games"
        show_lib_games_kpi = is_library and bool(report.library_summaries)
        hero_w = 310.0 if show_lib_games_kpi else 190.0
        thumb_w = 154.0 if cover_pixbuf else 0.0
        thumb_h = 86.0
        title_x = margin + (thumb_w + 30.0 if cover_pixbuf else 22.0)
        title_max_w = max(120.0, w - margin - hero_w - 24.0 - title_x)

        header_lines: list[tuple[Pango.Layout, RGBA, float]] = []
        username = cls._effective_username(config)
        if username:
            byline_key = (
                "ui.analytics.card.user_library_spec"
                if is_library
                else "ui.analytics.card.user_loadout_spec"
            )
            byline = fit_pango_layout(
                ctx,
                translate(byline_key, username=username),
                f"{family} Bold 11",
                title_max_w,
                min_size=9,
                lines=1,
            )
            header_lines.append((byline, theme.primary_accent, 2.0))
        if config.show_game_title:
            title_layout = fit_pango_layout(
                ctx,
                report.game_display_name,
                f"{family} Bold 24",
                title_max_w,
                min_size=15,
                lines=1,
            )
            header_lines.append((title_layout, theme.text_primary, 4.0))
        subtitle_key = (
            "ui.analytics.card.system_metrics" if username else "ui.analytics.card.tech_spec"
        )
        sub_layout = fit_pango_layout(
            ctx,
            translate(subtitle_key),
            f"{family} Medium 9.5",
            title_max_w,
            min_size=8,
            lines=1,
        )
        header_lines.append((sub_layout, theme.text_muted, 0.0))

        stack_h = sum(
            float(lay.get_pixel_size()[1]) + (gap if idx < len(header_lines) - 1 else 0.0)
            for idx, (lay, _col, gap) in enumerate(header_lines)
        )
        strip_y = 24.0
        min_strip_h = thumb_h + 24.0 if cover_pixbuf else 84.0
        strip_h = max(min_strip_h, stack_h + 28.0)

        draw_rounded_rect(
            ctx,
            margin,
            strip_y,
            content_w,
            strip_h,
            radius=16.0,
            fill_color=theme.card_surface,
            stroke_color=stroke_subtle,
        )

        if cover_pixbuf:
            draw_pixbuf_fitted(
                ctx,
                cover_pixbuf,
                margin + 12.0,
                strip_y + (strip_h - thumb_h) / 2.0,
                thumb_w,
                thumb_h,
                radius=10.0,
                content_fit="cover",
                offset_x=config.artwork_offset_x,
                offset_y=config.artwork_offset_y,
                user_scale=config.artwork_scale,
            )

        cursor_y = strip_y + (strip_h - stack_h) / 2.0
        for idx, (lay, col, gap) in enumerate(header_lines):
            cls._paint_layout(ctx, lay, title_x, cursor_y, col, shadow=config.text_shadow)
            cursor_y += float(lay.get_pixel_size()[1]) + (
                gap if idx < len(header_lines) - 1 else 0.0
            )

        # Header right-side hero KPI(s)
        hero_right_x = w - margin - 20.0
        hero_items = [
            (
                translate("ui.analytics.stats.active_mods"),
                str(report.enabled_mods),
                theme.text_primary,
            )
        ]
        if show_lib_games_kpi:
            hero_items.insert(
                0,
                (
                    translate("ui.analytics.stats.managed_games"),
                    str(len(report.library_summaries)),
                    theme.primary_accent,
                ),
            )
        slot_w = 148.0 if len(hero_items) > 1 else hero_w
        slot_gap = 20.0
        total_hero_w = slot_w * len(hero_items) + slot_gap * (len(hero_items) - 1)
        hero_start_x = hero_right_x - total_hero_w
        for idx, (h_label_txt, h_val_txt, h_val_col) in enumerate(hero_items):
            hx = hero_start_x + idx * (slot_w + slot_gap)
            if idx > 0:
                ctx.set_source_rgba(
                    theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16
                )
                ctx.rectangle(hx - slot_gap / 2.0, strip_y + 20.0, 1.0, strip_h - 40.0)
                ctx.fill()
            hero_lbl = fit_pango_layout(
                ctx, h_label_txt, f"{family} 10", slot_w, min_size=9, lines=1
            )
            hero_lbl.set_alignment(Pango.Alignment.RIGHT)
            hero_val = fit_pango_layout(
                ctx, h_val_txt, f"{family} Bold 30", slot_w, min_size=18, lines=1
            )
            hero_val.set_alignment(Pango.Alignment.RIGHT)
            _hx, h_iy, _hw, h_ih = pango_ink_extents(hero_val)
            hero_lbl_h = float(hero_lbl.get_pixel_size()[1])
            hero_total_h = hero_lbl_h + 4.0 + h_ih
            hero_top = strip_y + (strip_h - hero_total_h) / 2.0
            draw_pango_layout(ctx, hero_lbl, hx, hero_top, theme.text_muted)
            draw_pango_layout(ctx, hero_val, hx, hero_top + hero_lbl_h + 4.0 - h_iy, h_val_col)

        # ── 3-Column Technical Body ───────────────────────────────────────────
        col_gap = 16.0
        col_w = (content_w - col_gap * 2.0) / 3.0
        body_y = strip_y + strip_h + 16.0
        footer_h = 36.0 if config.show_watermark else 20.0
        body_h = h - body_y - footer_h
        body_bottom = body_y + body_h
        inner_pad = 20.0
        inner_max_w = col_w - inner_pad * 2.0

        for c_idx in range(3):
            cx = margin + c_idx * (col_w + col_gap)
            draw_rounded_rect(
                ctx,
                cx,
                body_y,
                col_w,
                body_h,
                radius=14.0,
                fill_color=theme.card_surface,
                stroke_color=stroke_subtle,
            )

        # ── Column 1: Loadout / Library Activity, Highlights, & File Types ───
        c1_x = margin + inner_pad
        activity_title_key = (
            "ui.analytics.card.library_activity"
            if is_library
            else "ui.analytics.card.loadout_activity"
        )
        y1 = cls._draw_spec_section_header(
            ctx,
            c1_x,
            body_y + 16.0,
            inner_max_w,
            translate(activity_title_key),
            theme,
        )

        # 3-up KPI metrics: Tracked / Enabled / Disabled
        kpi_w = inner_max_w / 3.0
        kpis = (
            (
                translate("ui.analytics.card.kpi_tracked"),
                str(report.total_mods),
                theme.text_primary,
            ),
            (
                translate("ui.analytics.card.kpi_enabled"),
                str(report.enabled_mods),
                theme.primary_accent,
            ),
            (
                translate("ui.analytics.card.kpi_disabled"),
                str(report.disabled_mods),
                theme.text_muted,
            ),
        )
        max_kpi_h = 0.0
        for idx, (k_lbl, k_val, k_col) in enumerate(kpis):
            kx = c1_x + idx * kpi_w
            _lw, lh = draw_pango_text(
                ctx, k_lbl, kx, y1, f"{family} 9.5", theme.text_muted, max_w=kpi_w - 6.0
            )
            val_lay = fit_pango_layout(
                ctx, k_val, f"{family} Bold 19", kpi_w - 6.0, min_size=13, lines=1
            )
            draw_pango_layout(ctx, val_lay, kx, y1 + lh + 2.0, k_col)
            max_kpi_h = max(max_kpi_h, lh + 2.0 + float(val_lay.get_pixel_size()[1]))
        y1 += max_kpi_h + 10.0

        # Active ratio bar
        active_ratio = (report.enabled_mods / report.total_mods) if report.total_mods > 0 else 0.0
        track_col = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)
        draw_rounded_rect(ctx, c1_x, y1, inner_max_w, 6.0, radius=3.0, fill_color=track_col)
        if active_ratio > 0.0:
            draw_rounded_rect(
                ctx,
                c1_x,
                y1,
                max(6.0, inner_max_w * min(1.0, active_ratio)),
                6.0,
                radius=3.0,
                fill_color=theme.primary_accent,
            )
        y1 += 20.0

        superlatives = report.superlatives
        if superlatives.keystone_mod_name:
            y1 = cls._draw_spec_highlight(
                ctx,
                c1_x,
                y1,
                inner_max_w,
                translate("ui.analytics.card.keystone_mod"),
                superlatives.keystone_mod_name,
                translate_plural(
                    "ui.analytics.card.keystone_dependents",
                    superlatives.keystone_dependent_count,
                ),
                theme,
            )
        if superlatives.veteran_mod_name:
            y1 = cls._draw_spec_highlight(
                ctx,
                c1_x,
                y1,
                inner_max_w,
                translate("ui.analytics.card.veteran_asset"),
                superlatives.veteran_mod_name,
                translate("ui.analytics.stats.oldest_maintained"),
                theme,
            )

        # File Types chart (Priority #3) in lower portion of Column 1
        if report.file_types and (body_bottom - y1) >= 115.0:
            y1 = cls._draw_spec_section_header(
                ctx,
                c1_x,
                y1 + 4.0,
                inner_max_w,
                translate("ui.analytics.card.file_types"),
                theme,
                accent=theme.secondary_accent,
            )
            max_ft_rows = max(1, min(5, int((body_bottom - y1 - 12.0) // 34.0)))
            for idx, ft in enumerate(report.file_types[:max_ft_rows]):
                ft_color = (
                    theme.secondary_accent
                    if idx == 0
                    else RGBA(
                        theme.secondary_accent.r,
                        theme.secondary_accent.g,
                        theme.secondary_accent.b,
                        0.68,
                    )
                )
                y1 = cls._draw_spec_bar_row(
                    ctx,
                    c1_x,
                    y1,
                    inner_max_w,
                    ft.extension,
                    f"{ft.percentage:.1f}% ({ft.file_count})",
                    ft.percentage / 100.0,
                    ft_color,
                    theme,
                    bar_height=5.0,
                )

        # ── Column 2: Storage Comparison Bar, Footprint & Mod Timeline ────────
        c2_x = margin + col_w + col_gap + inner_pad
        y2 = cls._draw_spec_section_header(
            ctx,
            c2_x,
            body_y + 16.0,
            inner_max_w,
            translate("ui.analytics.card.storage_footprint"),
            theme,
        )

        storage = report.storage
        unknown = translate("ui.analytics.card.unknown_size")
        max_storage = max(
            storage.total_archive_bytes,
            storage.staged_bytes,
            storage.dedup_saved_bytes,
            1,
        )
        storage_bars = [
            (
                translate("ui.analytics.card.storage_downloads"),
                format_size(storage.total_archive_bytes)
                if storage.total_archive_bytes > 0
                else unknown,
                storage.total_archive_bytes / max_storage,
                theme.primary_accent,
            ),
            (
                translate("ui.analytics.card.storage_staging"),
                format_size(storage.staged_bytes) if storage.staged_bytes > 0 else unknown,
                storage.staged_bytes / max_storage,
                theme.secondary_accent,
            ),
        ]
        if storage.dedup_saved_bytes > 0:
            storage_bars.append(
                (
                    translate("ui.analytics.card.storage_hardlinked"),
                    format_size(storage.dedup_saved_bytes),
                    storage.dedup_saved_bytes / max_storage,
                    RGBA(
                        theme.primary_accent.r, theme.primary_accent.g, theme.primary_accent.b, 0.65
                    ),
                )
            )
        for s_lbl, s_meta, s_ratio, s_col in storage_bars:
            y2 = cls._draw_spec_bar_row(
                ctx, c2_x, y2, inner_max_w, s_lbl, s_meta, s_ratio, s_col, theme, bar_height=6.0
            )

        # 2-up secondary storage KPIs (download files + largest download)
        sub_kpis: list[tuple[str, str]] = []
        if storage.total_archives > 0:
            sub_kpis.append(
                (translate("ui.analytics.card.storage_files"), str(storage.total_archives))
            )
        if storage.largest_archive_bytes > 0:
            sub_kpis.append(
                (
                    translate("ui.analytics.stats.largest_archive"),
                    format_size(storage.largest_archive_bytes),
                )
            )
        if sub_kpis:
            y2 += 4.0
            pair_w = inner_max_w / len(sub_kpis)
            pair_h = 0.0
            for idx, (p_lbl, p_val) in enumerate(sub_kpis):
                px = c2_x + idx * pair_w
                _lw, lh = draw_pango_text(
                    ctx, p_lbl, px, y2, f"{family} 9.5", theme.text_muted, max_w=pair_w - 8.0
                )
                val_lay = fit_pango_layout(
                    ctx, p_val, f"{family} Bold 14", pair_w - 8.0, min_size=11, lines=1
                )
                draw_pango_layout(ctx, val_lay, px, y2 + lh + 2.0, theme.text_primary)
                pair_h = max(pair_h, lh + 2.0 + float(val_lay.get_pixel_size()[1]))
            y2 += pair_h + 14.0

        if superlatives.largest_mod_name and superlatives.largest_mod_bytes > 0:
            y2 = cls._draw_spec_highlight(
                ctx,
                c2_x,
                y2,
                inner_max_w,
                translate("ui.analytics.card.largest_package"),
                superlatives.largest_mod_name,
                format_size(superlatives.largest_mod_bytes),
                theme,
            )

        # Mod Timeline histogram (Priority #2) in lower portion of Column 2
        if report.timeline_bins and (body_bottom - y2) >= 125.0:
            y2 = cls._draw_spec_section_header(
                ctx,
                c2_x,
                y2 + 2.0,
                inner_max_w,
                translate("ui.analytics.card.mod_timeline"),
                theme,
                accent=theme.primary_accent,
            )
            chart_h = min(185.0, body_bottom - y2 - 14.0)
            cls._draw_spec_timeline(
                ctx, c2_x, y2, inner_max_w, chart_h, report.timeline_bins, theme
            )

        # ── Column 3: Category Composition (or Top Games) & Top Creator ──────
        c3_x = margin + (col_w + col_gap) * 2.0 + inner_pad

        if report.game_domain == "all_games" and report.library_summaries:
            y3 = cls._draw_spec_section_header(
                ctx,
                c3_x,
                body_y + 16.0,
                inner_max_w,
                translate("ui.analytics.card.top_games"),
                theme,
            )
            top_games = leading_games(report, limit=6)
            max_mods = top_games[0].enabled_mods if top_games else 1
            for idx, g in enumerate(top_games):
                g_col = (
                    theme.primary_accent
                    if idx == 0
                    else RGBA(
                        theme.primary_accent.r, theme.primary_accent.g, theme.primary_accent.b, 0.72
                    )
                )
                y3 = cls._draw_spec_bar_row(
                    ctx,
                    c3_x,
                    y3,
                    inner_max_w,
                    g.display_name,
                    translate_plural("ui.analytics.stats.enabled_count", g.enabled_mods),
                    g.enabled_mods / max_mods,
                    g_col,
                    theme,
                    bar_height=6.0,
                )
        else:
            y3 = cls._draw_spec_section_header(
                ctx,
                c3_x,
                body_y + 16.0,
                inner_max_w,
                translate("ui.analytics.card.category_composition"),
                theme,
            )
            top_cats = report.categories[:6] if report.categories else []
            for idx, cat in enumerate(top_cats):
                c_col = (
                    theme.primary_accent
                    if idx == 0
                    else RGBA(
                        theme.primary_accent.r, theme.primary_accent.g, theme.primary_accent.b, 0.74
                    )
                )
                y3 = cls._draw_spec_bar_row(
                    ctx,
                    c3_x,
                    y3,
                    inner_max_w,
                    cat.category_name,
                    f"{cat.percentage:.1f}% ({cat.mod_count})",
                    cat.percentage / 100.0,
                    c_col,
                    theme,
                    bar_height=6.0,
                )
            if not top_cats:
                _nw, nh = draw_pango_text(
                    ctx,
                    translate("ui.analytics.card.no_categories"),
                    c3_x,
                    y3,
                    f"{family} 10",
                    theme.text_muted,
                    max_w=inner_max_w,
                )
                y3 += nh + 14.0

        # Subtle divider + Top Mod Creator flowing dynamically below categories
        y3 += 4.0
        ctx.set_source_rgba(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.14)
        ctx.rectangle(c3_x, y3, inner_max_w, 1.0)
        ctx.fill()
        y3 += 14.0
        y3 = cls._draw_spec_highlight(
            ctx,
            c3_x,
            y3,
            inner_max_w,
            translate("ui.analytics.card.top_creator"),
            report.superlatives.top_creator_name or translate("ui.common.unknown"),
            translate_plural(
                "ui.analytics.stats.creator_mods_count",
                report.superlatives.top_creator_mod_count,
            ),
            theme,
        )

        # Mod Sources stacked composition chart in lower portion of Column 3
        if report.source_composition and (body_bottom - y3) >= 95.0:
            y3 = cls._draw_spec_section_header(
                ctx,
                c3_x,
                y3,
                inner_max_w,
                translate("ui.analytics.card.mod_sources"),
                theme,
                accent=theme.secondary_accent,
            )
            cls._draw_spec_sources(
                ctx,
                c3_x,
                y3,
                inner_max_w,
                body_bottom - y3 - 12.0,
                report.source_composition,
                theme,
            )

        if config.show_watermark:
            draw_pango_text(
                ctx,
                translate("ui.analytics.card.powered_by"),
                w / 2.0,
                h - 26.0,
                f"{family} 10",
                theme.text_muted,
                max_w=w / 2.0 - margin,
                alignment=Pango.Alignment.RIGHT,
            )

    # ── 3. Mini Badge Layout (1:1 Square) ─────────────────────────────────────

    @staticmethod
    def _draw_mini_kpi_strip(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        stats: list[StatDescriptor],
        theme: CardTheme,
    ) -> None:
        """Render 2-3 compact numeric metrics together inside one sleek divided strip."""
        family = theme.font_family
        stroke = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16)
        draw_rounded_rect(
            ctx, x, y, w, h, radius=16.0, fill_color=theme.card_surface, stroke_color=stroke
        )
        # Left accent pill inside the strip
        draw_rounded_rect(
            ctx,
            x + 12.0,
            y + 22.0,
            4.0,
            h - 44.0,
            radius=2.0,
            fill_color=theme.primary_accent,
        )

        count = len(stats)
        inner_x = x + 28.0
        inner_w = w - 44.0
        cell_w = inner_w / count
        for idx, desc in enumerate(stats):
            cx = inner_x + idx * cell_w
            if idx > 0:
                ctx.set_source_rgba(
                    theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.16
                )
                ctx.rectangle(cx - 10.0, y + 24.0, 1.0, h - 48.0)
                ctx.fill()

            cell_pad = 8.0 if idx > 0 else 4.0
            tx = cx + cell_pad
            tw = max(40.0, cell_w - cell_pad - 14.0)
            lbl_lay = fit_pango_layout(ctx, desc.label, f"{family} 12", tw, min_size=10, lines=1)
            val_lay = fit_pango_layout(
                ctx, desc.value, f"{family} Bold 30", tw, min_size=18, lines=1
            )
            lbl_h = float(lbl_lay.get_pixel_size()[1])
            val_h = float(val_lay.get_pixel_size()[1])
            block_h = lbl_h + 6.0 + val_h
            top = y + (h - block_h) / 2.0
            draw_pango_layout(ctx, lbl_lay, tx, top, theme.text_muted)
            val_color = (
                theme.primary_accent
                if desc.key == "active_ratio" or idx == 0
                else theme.text_primary
            )
            draw_pango_layout(ctx, val_lay, tx, top + lbl_h + 6.0, val_color)

    @staticmethod
    def _draw_mini_stat_card(
        ctx: cairo.Context,
        x: float,
        y: float,
        w: float,
        h: float,
        desc: StatDescriptor,
        theme: CardTheme,
        *,
        accent: RGBA,
    ) -> None:
        """Render a modernized Mini Badge highlight card (label -> adaptive value -> subtitle)."""
        family = theme.font_family
        stroke = RGBA(theme.text_muted.r, theme.text_muted.g, theme.text_muted.b, 0.15)
        draw_rounded_rect(
            ctx, x, y, w, h, radius=16.0, fill_color=theme.card_surface, stroke_color=stroke
        )

        pad_x = 26.0
        inner_w = w - pad_x * 2.0

        # Subtle top-left accent notch
        ctx.set_source_rgba(*accent)
        ctx.rectangle(x + pad_x, y + 20.0, 28.0, 3.0)
        ctx.fill()

        lbl_lay = fit_pango_layout(ctx, desc.label, f"{family} 13", inner_w, min_size=10, lines=1)
        val_lay = fit_pango_layout(
            ctx, desc.value, f"{family} Bold 23", inner_w, min_size=15, lines=2
        )
        sub_lay = (
            fit_pango_layout(ctx, desc.subtitle, f"{family} 12", inner_w, min_size=10, lines=1)
            if desc.subtitle
            else None
        )

        lbl_h = float(lbl_lay.get_pixel_size()[1])
        val_h = float(val_lay.get_pixel_size()[1])
        sub_h = float(sub_lay.get_pixel_size()[1]) if sub_lay is not None else 0.0
        content_h = lbl_h + 8.0 + val_h + (6.0 + sub_h if sub_lay is not None else 0.0)

        avail_top = y + 30.0
        avail_h = max(content_h, h - 46.0)
        cur_y = avail_top + max(0.0, (avail_h - content_h) / 2.0)

        draw_pango_layout(ctx, lbl_lay, x + pad_x, cur_y, theme.text_muted)
        cur_y += lbl_h + 8.0
        draw_pango_layout(ctx, val_lay, x + pad_x, cur_y, theme.text_primary)
        if sub_lay is not None:
            draw_pango_layout(ctx, sub_lay, x + pad_x, cur_y + val_h + 6.0, theme.text_muted)

    @classmethod
    def _render_mini_badge_layout(
        cls,
        ctx: cairo.Context,
        w: int,
        h: int,
        report: ModlistAnalyticsReport,
        config: AnalyticsCardConfig,
        cover_pixbuf: GdkPixbuf.Pixbuf | None,
    ) -> None:
        theme = config.theme
        family = theme.font_family
        draw_gradient_rect(
            ctx, 0, 0, w, h, theme.bg_gradient[0], theme.bg_gradient[1], orientation="vertical"
        )

        padding_x = 44.0
        grid_w = w - (padding_x * 2.0)
        col_gap = 18.0
        col_w = (grid_w - col_gap) / 2.0
        mini_descriptors = cls.resolve_mini_badge_stats(
            report,
            config.selected_stat_keys,
            cover_pixbuf is not None,
        )

        # Split selected stats into compact KPIs, optional leading games chart, and highlights
        has_leaders_chart = any(d.key == "leading_games" for d in mini_descriptors) and bool(
            leading_games(report, limit=5)
        )
        compact_all = [d for d in mini_descriptors if d.key in cls._COMPACT_STAT_KEYS]
        highlights = [
            d
            for d in mini_descriptors
            if d.key not in cls._COMPACT_STAT_KEYS
            and not (has_leaders_chart and d.key == "leading_games")
        ]

        header_featured: StatDescriptor | None = None
        kpi_strip: list[StatDescriptor] = []
        grid_stats: list[StatDescriptor] = []

        if len(compact_all) >= 2:
            kpi_strip = compact_all[:3]
            grid_stats = compact_all[3:] + highlights
        elif (
            len(compact_all) == 1
            and compact_all[0].key == "active_ratio"
            and cover_pixbuf is not None
        ):
            header_featured = compact_all[0]
            grid_stats = highlights
        else:
            grid_stats = compact_all + highlights

        if cover_pixbuf is not None:
            banner_h = 450.0
            draw_pixbuf_fitted(
                ctx,
                cover_pixbuf,
                0.0,
                0.0,
                w,
                banner_h,
                content_fit="cover",
                offset_x=config.artwork_offset_x,
                offset_y=config.artwork_offset_y,
                user_scale=config.artwork_scale,
            )
            # Seamless atmospheric scrim blending artwork into the dark body
            bg0 = theme.bg_gradient[0]
            scrim = cairo.LinearGradient(0, 0, 0, banner_h)
            for stop, alpha in (
                (0.0, 0.0),
                (0.38, 0.0),
                (0.66, 0.56),
                (0.88, 0.92),
                (1.0, 1.0),
            ):
                scrim.add_color_stop_rgba(stop, bg0.r, bg0.g, bg0.b, alpha)
            ctx.set_source(scrim)
            ctx.rectangle(0, 0, w, banner_h)
            ctx.fill()

            hero_baseline = banner_h - 24.0
            title_w = grid_w * 0.66 if header_featured else grid_w
            id_layouts: list[tuple[Pango.Layout, RGBA]] = []
            username = cls._effective_username(config)
            if username:
                byline_text = (
                    translate("ui.analytics.card.user_library", username=username)
                    if report.game_domain == "all_games"
                    else translate("ui.analytics.card.user_mod_loadout", username=username)
                )
                id_layouts.append(
                    (
                        fit_pango_layout(
                            ctx, byline_text, f"{family} Bold 14", title_w, min_size=11, lines=1
                        ),
                        theme.primary_accent,
                    )
                )
            if config.show_game_title:
                id_layouts.append(
                    (
                        fit_pango_layout(
                            ctx,
                            report.game_display_name,
                            f"{family} Bold 38",
                            title_w,
                            min_size=22,
                            lines=2,
                        ),
                        theme.text_primary,
                    )
                )

            if id_layouts:
                id_h = sum(float(lay.get_pixel_size()[1]) for lay, _ in id_layouts) + (
                    4.0 if len(id_layouts) > 1 else 0.0
                )
                last_lay = id_layouts[-1][0]
                _ix, last_iy, _iw, last_ih = pango_ink_extents(last_lay)
                bottom_pad = max(0.0, float(last_lay.get_pixel_size()[1]) - (last_iy + last_ih))
                cur_y = hero_baseline - id_h + bottom_pad
                for lay, col in id_layouts:
                    cls._paint_layout(ctx, lay, padding_x, cur_y, col, shadow=config.text_shadow)
                    cur_y += float(lay.get_pixel_size()[1]) + 4.0

            if header_featured is not None:
                metric_w = grid_w - title_w - 20.0
                val_lay = fit_pango_layout(
                    ctx, header_featured.value, f"{family} Bold 62", metric_w, min_size=30, lines=1
                )
                val_lay.set_alignment(Pango.Alignment.RIGHT)
                cap_lay = fit_pango_layout(
                    ctx, header_featured.label, f"{family} 13", metric_w, min_size=10, lines=1
                )
                cap_lay.set_alignment(Pango.Alignment.RIGHT)
                _vx, val_iy, _vw, val_ih = pango_ink_extents(val_lay)
                val_y = hero_baseline - (val_iy + val_ih)
                cap_y = val_y + val_iy - float(cap_lay.get_pixel_size()[1]) - 5.0
                mx = w - padding_x - metric_w
                cls._paint_layout(
                    ctx,
                    cap_lay,
                    mx,
                    cap_y,
                    RGBA(*theme.text_primary[:3], 0.82),
                    shadow=config.text_shadow,
                )
                cls._paint_layout(
                    ctx, val_lay, mx, val_y, theme.text_primary, shadow=config.text_shadow
                )

            # Subtle divider + accent notch separating hero from body
            cls._draw_poster_rule(ctx, padding_x, grid_w, banner_h, theme.text_muted)
            ctx.set_source_rgba(*theme.primary_accent)
            ctx.rectangle(padding_x, banner_h, 52.0, 3.0)
            ctx.fill()
            body_top = banner_h + 22.0
        else:
            cur_y = 48.0
            username = cls._effective_username(config)
            if username:
                byline_text = (
                    translate("ui.analytics.card.user_library", username=username)
                    if report.game_domain == "all_games"
                    else translate("ui.analytics.card.user_mod_loadout", username=username)
                )
                byline_lay = fit_pango_layout(
                    ctx, byline_text, f"{family} Bold 15", grid_w, min_size=12, lines=1
                )
                cls._paint_layout(
                    ctx,
                    byline_lay,
                    padding_x,
                    cur_y,
                    theme.primary_accent,
                    shadow=config.text_shadow,
                )
                cur_y += float(byline_lay.get_pixel_size()[1]) + 6.0
            if config.show_game_title:
                title_lay = fit_pango_layout(
                    ctx, report.game_display_name, f"{family} Bold 36", grid_w, min_size=22, lines=2
                )
                cls._paint_layout(
                    ctx, title_lay, padding_x, cur_y, theme.text_primary, shadow=config.text_shadow
                )
                cur_y += float(title_lay.get_pixel_size()[1]) + 16.0
            if username or config.show_game_title:
                cls._draw_poster_rule(ctx, padding_x, grid_w, cur_y, theme.text_muted)
                ctx.set_source_rgba(*theme.primary_accent)
                ctx.rectangle(padding_x, cur_y, 52.0, 3.0)
                ctx.fill()
                body_top = cur_y + 24.0
            else:
                body_top = 48.0

        footer_h = 48.0 if config.show_watermark else 32.0
        avail_h = max(120.0, h - footer_h - body_top)

        # Compute vertical layout for KPI strip + optional leading games chart + highlight grid
        strip_h = 124.0 if kpi_strip else 0.0
        section_gap = 18.0
        num_rows = (len(grid_stats) + 1) // 2 if grid_stats else 0
        row_gap = 18.0

        if has_leaders_chart:
            chart_limit = 4 if grid_stats else 5
            chart_leaders = leading_games(report, limit=chart_limit)
            if grid_stats:
                chart_h = min(280.0, max(195.0, 92.0 + len(chart_leaders) * 48.0))
            else:
                chart_h = min(460.0, max(240.0, 100.0 + len(chart_leaders) * 68.0))
        else:
            chart_leaders = []
            chart_h = 0.0

        used_fixed = (
            strip_h
            + (section_gap if kpi_strip and (has_leaders_chart or grid_stats) else 0.0)
            + chart_h
            + (section_gap if has_leaders_chart and grid_stats else 0.0)
        )

        if num_rows > 0:
            rem_h = max(110.0, avail_h - used_fixed)
            max_row_h = 200.0 if cover_pixbuf else 190.0
            row_h = max(120.0, min(max_row_h, (rem_h - row_gap * (num_rows - 1)) / num_rows))
            grid_h = num_rows * row_h + max(0, num_rows - 1) * row_gap
        else:
            row_h = 0.0
            grid_h = 0.0

        total_body_h = used_fixed + grid_h
        slack = max(0.0, avail_h - total_body_h)
        # Keep artless cards gently top-weighted rather than floating in empty space.
        top_offset = slack / 2.0 if cover_pixbuf is not None else min(48.0, slack / 3.0)
        cur_y = body_top + top_offset

        if kpi_strip:
            cls._draw_mini_kpi_strip(ctx, padding_x, cur_y, grid_w, strip_h, kpi_strip, theme)
            cur_y += strip_h + section_gap

        if has_leaders_chart and chart_leaders:
            cls._draw_poster_chart(ctx, padding_x, cur_y, grid_w, chart_h, chart_leaders, theme)
            cur_y += chart_h + section_gap

        for idx, desc in enumerate(grid_stats):
            col = idx % 2
            row = idx // 2
            is_last_orphan = idx == len(grid_stats) - 1 and col == 0
            card_w = grid_w if is_last_orphan else col_w
            cx = padding_x if is_last_orphan else padding_x + col * (col_w + col_gap)
            cy = cur_y + row * (row_h + row_gap)
            accent = theme.primary_accent if idx == 0 else theme.secondary_accent
            cls._draw_mini_stat_card(ctx, cx, cy, card_w, row_h, desc, theme, accent=accent)

        if config.show_watermark:
            draw_pango_text(
                ctx,
                translate("ui.analytics.card.powered_by"),
                w / 2.0,
                h - 32.0,
                f"{family} 10",
                theme.text_muted,
                max_w=w / 2.0 - padding_x,
                alignment=Pango.Alignment.RIGHT,
            )
