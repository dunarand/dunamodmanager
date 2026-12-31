"""Unit tests for the Cairo drawing engine, charts, and social card renderer."""

import sys
from dataclasses import replace
from pathlib import Path

import cairo
import pytest

from dunamodmanager.core.analytics.models import (
    RGBA,
    AnalyticsCardConfig,
    CardLayoutMode,
    CardTheme,
    CategoryStat,
    FileTypeDistribution,
    GameSummaryMetric,
    HistogramBin,
    ModlistAnalyticsReport,
    ModSourceStat,
    StorageStats,
    Superlatives,
)
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.gui.drawing.cairo_primitives import (
    draw_gradient_rect,
    draw_pango_text,
    draw_rounded_rect,
)
from dunamodmanager.gui.drawing.card_renderer import CardRenderer
from dunamodmanager.gui.drawing.chart_renderers import (
    render_category_proportions,
    render_file_histogram,
    render_mod_source_composition,
    render_storage_allocation_bar,
)


@pytest.fixture
def sample_report() -> ModlistAnalyticsReport:
    """Provides a synthetic analytical report for drawing tests."""
    return ModlistAnalyticsReport(
        game_domain="test_game",
        game_display_name="Cybernetic Odyssey",
        total_mods=84,
        enabled_mods=76,
        disabled_mods=8,
        categories=[
            CategoryStat("Frameworks", 12, 12, 14.3),
            CategoryStat("Visual Enhancements", 35, 30, 41.7),
            CategoryStat("Audio Overhauls", 15, 14, 17.9),
        ],
        file_bins=[
            HistogramBin("1 archive", 1, 40),
            HistogramBin("2-5 archives", 2, 30),
            HistogramBin("6-15 archives", 3, 14),
        ],
        storage=StorageStats(
            total_archive_bytes=4200000000,
            total_archives=84,
            largest_archive_bytes=1200000000,
            staged_bytes=8400000000,
            dedup_saved_bytes=1000000000,
        ),
        superlatives=Superlatives(
            keystone_mod_uid="f2ce450f-565c-5709-83d2-beabcb7ef189",
            keystone_mod_name="Keystone Engine",
            keystone_dependent_count=18,
            veteran_mod_uid="d06d4956-134a-5080-9a0e-4676e7762e43",
            veteran_mod_name="Ancient Patch",
            veteran_updated_timestamp=1500000000,
            top_creator_name="CyberArtisan",
            top_creator_mod_count=12,
        ),
        source_composition=[
            ModSourceStat(ModSourceType.NEXUS, "Nexus Mods", 60, 71.4),
            ModSourceStat(ModSourceType.GITHUB, "GitHub Releases", 16, 19.0),
            ModSourceStat(ModSourceType.OFFSITE, "Offsite / Local", 8, 9.5),
        ],
    )


def test_cairo_primitives_execution():
    """Verify rounded rects, gradients, and Pango text layout execute cleanly."""
    surface = cairo.ImageSurface(cairo.Format.ARGB32, 200, 200)
    ctx = cairo.Context(surface)

    draw_rounded_rect(ctx, 10, 10, 80, 80, radius=8, fill_color=RGBA(0.1, 0.2, 0.3))
    # Test gradient with dithering and radius
    draw_gradient_rect(ctx, 100, 10, 80, 80, RGBA(1, 0, 0), RGBA(0, 0, 1), radius=4, dither=True)
    # Test flat gradient rect with dithering
    draw_gradient_rect(
        ctx, 0, 100, 100, 100, RGBA(0.1, 0.1, 0.1), RGBA(0.05, 0.05, 0.05), dither=True
    )
    # Test gradient without dithering
    draw_gradient_rect(
        ctx, 100, 100, 100, 100, RGBA(0.2, 0.2, 0.2), RGBA(0.1, 0.1, 0.1), dither=False
    )
    w, h = draw_pango_text(ctx, "Hello DMM", 10, 100, "Sans 10", RGBA(1, 1, 1))

    assert w > 0
    assert h > 0


def test_chart_renderers_execution(sample_report: ModlistAnalyticsReport):
    """Verify technical charts render onto surface without errors."""
    surface = cairo.ImageSurface(cairo.Format.ARGB32, 500, 300)
    ctx = cairo.Context(surface)
    theme = CardTheme(
        name="Test",
        bg_gradient=(RGBA(0, 0, 0), RGBA(0, 0, 0)),
        card_surface=RGBA(0.1, 0.1, 0.1),
        primary_accent=RGBA(0.2, 0.6, 1.0),
        secondary_accent=RGBA(0.3, 0.8, 0.5),
        text_primary=RGBA(1, 1, 1),
        text_muted=RGBA(0.6, 0.6, 0.6),
    )

    render_category_proportions(ctx, 500, 300, sample_report.categories, theme)
    render_file_histogram(ctx, 500, 300, sample_report.file_bins, theme)
    render_storage_allocation_bar(ctx, 500, 300, sample_report.storage, theme)
    render_mod_source_composition(ctx, 500, 300, sample_report.source_composition, theme)

    data = surface.get_data()
    assert len(data) == 500 * 300 * 4
    assert surface.get_width() == 500
    assert surface.get_height() == 300


def test_card_renderer_layouts_and_exports(sample_report: ModlistAnalyticsReport, tmp_path: Path):
    """Verify rendering of Poster, Spec Sheet, and Mini Badge layouts plus PNG/SVG file saves."""
    # Test layout rendering with and without cover pixbuf
    from gi.repository import GdkPixbuf  # type: ignore

    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 400, 300)
    for mode in (CardLayoutMode.POSTER, CardLayoutMode.SPEC_SHEET, CardLayoutMode.MINI_BADGE):
        cfg = AnalyticsCardConfig(layout_mode=mode)
        # Test without cover (minimalist mode)
        surface_min = CardRenderer.render_to_surface(sample_report, cfg, cover_pixbuf=None)
        expected_w, expected_h = CardRenderer.DIMENSIONS[mode]
        assert surface_min.get_width() == expected_w
        assert surface_min.get_height() == expected_h

        # Test with cover artwork (hero + scrim mode)
        surface_art = CardRenderer.render_to_surface(sample_report, cfg, cover_pixbuf=pix)
        assert surface_art.get_width() == expected_w
        assert surface_art.get_height() == expected_h

        # Test personalized username and watermark toggle
        cfg_custom = AnalyticsCardConfig(layout_mode=mode, username="Samurai", show_watermark=False)
        surface_custom = CardRenderer.render_to_surface(sample_report, cfg_custom, cover_pixbuf=pix)
        assert surface_custom.get_width() == expected_w
        assert surface_custom.get_height() == expected_h

    # Test PNG export
    png_path = tmp_path / "test_card.png"
    ok_png = CardRenderer.render_to_png(png_path, sample_report, AnalyticsCardConfig())
    assert ok_png is True
    assert png_path.is_file()
    assert png_path.stat().st_size > 0

    # Test SVG export
    svg_path = tmp_path / "test_card.svg"
    ok_svg = CardRenderer.render_to_svg(svg_path, sample_report, AnalyticsCardConfig())
    assert ok_svg is True
    assert svg_path.is_file()
    assert svg_path.stat().st_size > 0

    # Test dynamic stat chip capacity: 8 chips rendered in Minimalist Poster & Mini Badge
    cfg_poster_artless = AnalyticsCardConfig(layout_mode=CardLayoutMode.POSTER)
    surf_poster_artless = CardRenderer.render_to_surface(
        sample_report, cfg_poster_artless, cover_pixbuf=None
    )
    assert surf_poster_artless.get_width() == 1200
    assert surf_poster_artless.get_height() == 675

    cfg_mini_artless = AnalyticsCardConfig(layout_mode=CardLayoutMode.MINI_BADGE)
    surf_mini_artless = CardRenderer.render_to_surface(
        sample_report, cfg_mini_artless, cover_pixbuf=None
    )
    assert surf_mini_artless.get_width() == 1080
    assert surf_mini_artless.get_height() == 1080


def test_global_library_spec_sheet_layout():
    """Verify spec sheet renders top managed games ranking when scope is all_games."""
    report = ModlistAnalyticsReport(
        game_domain="all_games",
        game_display_name="All Managed Games",
        total_mods=120,
        enabled_mods=100,
        disabled_mods=20,
        library_summaries=[
            GameSummaryMetric(
                "test_game_1", "Test Game 1", 80, 70, 10, 2000000, 1000000, 3000000, 37500
            ),
            GameSummaryMetric(
                "test_game_2", "Test Game 2", 40, 30, 10, 1000000, 500000, 1500000, 37500
            ),
        ],
    )
    cfg = AnalyticsCardConfig(layout_mode=CardLayoutMode.SPEC_SHEET)
    surf = CardRenderer.render_to_surface(report, cfg)
    assert surf.get_width() == 1200
    assert surf.get_height() == 800


def test_mini_badge_layout_proportions_and_bounds(sample_report: ModlistAnalyticsReport):
    """Verify 1:1 mini badge renders with proper square dimensions across art and artless modes."""
    from gi.repository import GdkPixbuf  # type: ignore

    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 400, 300)

    # 1. With artwork cover pixbuf + username
    cfg_art = AnalyticsCardConfig(layout_mode=CardLayoutMode.MINI_BADGE, username="PlayerOne")
    surf_art = CardRenderer.render_to_surface(sample_report, cfg_art, cover_pixbuf=pix)
    assert surf_art.get_width() == 1080
    assert surf_art.get_height() == 1080
    assert any(bytes(surf_art.get_data()))

    # 2. Artless / minimalist mode
    cfg_min = AnalyticsCardConfig(layout_mode=CardLayoutMode.MINI_BADGE)
    surf_min = CardRenderer.render_to_surface(sample_report, cfg_min, cover_pixbuf=None)
    assert surf_min.get_width() == 1080
    assert surf_min.get_height() == 1080
    assert any(bytes(surf_min.get_data()))

    # 3. Managed library scope in mini badge
    report_global = ModlistAnalyticsReport(
        game_domain="all_games",
        game_display_name="All Managed Games",
        total_mods=250,
        enabled_mods=200,
        disabled_mods=50,
    )
    surf_global = CardRenderer.render_to_surface(report_global, cfg_min, cover_pixbuf=None)
    assert surf_global.get_width() == 1080
    assert surf_global.get_height() == 1080
    assert any(bytes(surf_global.get_data()))


def test_multi_game_library_comparison_chart_fitting(sample_report: ModlistAnalyticsReport):
    """Verify multi-game library comparison renders within container width and without errors."""
    import cairo

    from dunamodmanager.core.analytics.models import GameSummaryMetric
    from dunamodmanager.gui.drawing.chart_renderers import render_multi_game_library_comparison

    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 800, 200)
    ctx = cairo.Context(surf)
    theme_obj = AnalyticsCardConfig().theme

    # Empty summaries
    render_multi_game_library_comparison(ctx, 800, 200, [], theme_obj)
    surf.flush()
    assert any(bytes(surf.get_data()))

    # With multiple summaries
    summaries = [
        GameSummaryMetric("g1", "Game Alpha", 150, 120, 30, 5000000, 2000000, 7000000, 46666),
        GameSummaryMetric("g2", "Game Beta", 50, 45, 5, 1000000, 500000, 1500000, 30000),
    ]
    render_multi_game_library_comparison(ctx, 800, 200, summaries, theme_obj)


def test_card_renderer_title_options(sample_report: ModlistAnalyticsReport):
    """Verify rendering with title hidden, varied positions, and sizes across layouts."""
    for layout in (CardLayoutMode.POSTER, CardLayoutMode.SPEC_SHEET, CardLayoutMode.MINI_BADGE):
        # 1. Title hidden
        cfg_hidden = AnalyticsCardConfig(layout_mode=layout, show_game_title=False)
        surf1 = CardRenderer.render_to_surface(sample_report, cfg_hidden, cover_pixbuf=None)
        surf1.flush()
        pixels_hidden = bytes(surf1.get_data())
        assert any(pixels_hidden)

        # 2. Title top_left, large
        cfg_top = AnalyticsCardConfig(
            layout_mode=layout, title_position="top_left", title_size="large"
        )
        surf2 = CardRenderer.render_to_surface(sample_report, cfg_top, cover_pixbuf=None)
        surf2.flush()
        pixels_top = bytes(surf2.get_data())
        assert any(pixels_top)

        # 3. Title center, small
        cfg_center = AnalyticsCardConfig(
            layout_mode=layout, title_position="center", title_size="small"
        )
        surf3 = CardRenderer.render_to_surface(sample_report, cfg_center, cover_pixbuf=None)
        surf3.flush()
        pixels_center = bytes(surf3.get_data())
        assert any(pixels_center)

        assert pixels_hidden != pixels_top
        assert pixels_hidden != pixels_center
        if layout == CardLayoutMode.POSTER:
            assert pixels_top != pixels_center


def test_poster_renders_complete_long_title_over_artwork(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    from gi.repository import GdkPixbuf

    from dunamodmanager.gui.drawing import card_renderer

    title = "The Long Adventure: Definitive Edition of the Northern Realms"
    report = replace(sample_report, game_display_name=title)
    art = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 640, 360)
    art.fill(0xFFFFFFFF)
    layouts = []
    draw = card_renderer.draw_pango_layout

    def capture_title(ctx, layout, x, y, color):
        if layout.get_text() == title:
            layouts.append((layout.get_line_count(), layout.is_ellipsized()))
        draw(ctx, layout, x, y, color)

    monkeypatch.setattr(card_renderer, "draw_pango_layout", capture_title)
    config = AnalyticsCardConfig(username="Example user", title_size="large")
    assert CardRenderer.render_to_png(tmp_path / "poster.png", report, config, art)
    assert CardRenderer.render_to_svg(tmp_path / "poster.svg", report, config, art)
    assert len(layouts) == 2
    assert all(lines > 1 and not ellipsized for lines, ellipsized in layouts)


def test_poster_preserves_artwork_across_the_canvas_with_stats(sample_report):
    from gi.repository import GdkPixbuf

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 640, 360)
    cover.fill(0xF02918FF)
    poster = CardRenderer.render_to_surface(sample_report, AnalyticsCardConfig(), cover)

    pixels = poster.get_data()
    for x in (poster.get_width() // 8, poster.get_width() * 7 // 8):
        offset = 20 * poster.get_stride() + x * 4
        pixel = int.from_bytes(pixels[offset : offset + 4], sys.byteorder)
        red = (pixel >> 16) & 0xFF
        assert red > 175


def test_poster_hero_label_above_counter_and_watermark_clearance(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch
):
    """Poster renders featured label above the counter and keeps facts clear of the watermark."""
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.drawing import card_renderer

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 640, 360)
    cover.fill(0x202020FF)

    drawn_layouts: list[tuple[str, float, float]] = []
    drawn_texts: list[tuple[str, float, float]] = []
    orig_layout = card_renderer.draw_pango_layout
    orig_text = card_renderer.draw_pango_text

    def capture_layout(ctx, layout, x, y, color):
        _ix, iy, _iw, ih = card_renderer.pango_ink_extents(layout)
        drawn_layouts.append((layout.get_text(), float(y) + iy, float(y) + iy + ih))
        orig_layout(ctx, layout, x, y, color)

    def capture_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs):
        w, h = orig_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs)
        drawn_texts.append((text, float(y), float(h)))
        return w, h

    monkeypatch.setattr(card_renderer, "draw_pango_layout", capture_layout)
    monkeypatch.setattr(card_renderer, "draw_pango_text", capture_text)

    cfg = AnalyticsCardConfig(
        layout_mode=CardLayoutMode.POSTER,
        show_watermark=True,
        selected_stat_keys=[
            "active_ratio",
            "favorite_category",
            "veteran_mod",
            "top_creator",
            "largest_archive",
        ],
    )
    CardRenderer.render_to_surface(sample_report, cfg, cover)

    label_bottom = next(
        bottom
        for txt, _top, bottom in drawn_layouts
        if txt == translate("ui.analytics.stats.active_mods")
    )
    val_top = next(
        top for txt, top, _bottom in drawn_layouts if txt == str(sample_report.enabled_mods)
    )
    assert label_bottom < val_top

    watermark_y = next(
        y for txt, y, _h in drawn_texts if txt == translate("ui.analytics.card.powered_by")
    )
    creator_sub_bottom = next(
        bottom
        for txt, _top, bottom in drawn_layouts
        if "12" in txt and txt != str(sample_report.enabled_mods)
    )
    assert creator_sub_bottom < watermark_y


def test_spec_sheet_renders_charts_and_adapts_hidden_title(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch
):
    """Spec Sheet renders storage/timeline/file-type sections and aligns watermark right."""
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.drawing import card_renderer

    enriched = replace(
        sample_report,
        timeline_bins=[
            HistogramBin("2022", 1, 10),
            HistogramBin("2023", 2, 24),
            HistogramBin("2024", 3, 50),
        ],
        file_types=[
            FileTypeDistribution(".archive", 120, 60.0),
            FileTypeDistribution(".lua", 50, 25.0),
            FileTypeDistribution(".reds", 30, 15.0),
        ],
    )

    drawn_texts: list[tuple[str, float, float]] = []
    orig_text = card_renderer.draw_pango_text

    def capture_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs):
        w, h = orig_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs)
        drawn_texts.append((text, float(x), float(y)))
        return w, h

    monkeypatch.setattr(card_renderer, "draw_pango_text", capture_text)

    cfg = AnalyticsCardConfig(
        layout_mode=CardLayoutMode.SPEC_SHEET,
        show_game_title=False,
        username="Tester",
        show_watermark=True,
    )
    surf = CardRenderer.render_to_surface(enriched, cfg, cover_pixbuf=None)
    assert surf.get_width() == 1200
    assert surf.get_height() == 800

    rendered_strings = {txt for txt, _x, _y in drawn_texts}
    assert translate("ui.analytics.card.mod_timeline") in rendered_strings
    assert translate("ui.analytics.card.file_types") in rendered_strings
    assert translate("ui.analytics.card.mod_sources") in rendered_strings
    watermark_x = next(
        x for txt, x, _y in drawn_texts if txt == translate("ui.analytics.card.powered_by")
    )
    assert watermark_x >= 600.0


def test_mini_badge_combined_kpi_strip_and_watermark_right(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch
):
    """Mini Badge groups compact stats into a KPI strip and places watermark bottom-right."""
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.drawing import card_renderer

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 640, 360)
    cover.fill(0x303040FF)

    drawn_texts: list[tuple[str, float]] = []
    orig_text = card_renderer.draw_pango_text

    def capture_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs):
        w, h = orig_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs)
        drawn_texts.append((text, float(x)))
        return w, h

    monkeypatch.setattr(card_renderer, "draw_pango_text", capture_text)

    # Separate budgets: 3 compact + 4 highlight = 7 stats simultaneously
    selected = [
        "active_ratio",
        "total_mods",
        "archive_storage",
        "hardlink_savings",  # 4th compact -> trimmed
        "favorite_category",
        "top_creator",
        "veteran_mod",
        "keystone_mod",
    ]
    resolved_keys = [
        s.key for s in CardRenderer.resolve_mini_badge_stats(sample_report, selected, True)
    ]
    assert resolved_keys == [
        "active_ratio",
        "total_mods",
        "archive_storage",
        "favorite_category",
        "top_creator",
        "veteran_mod",
        "keystone_mod",
    ]

    cfg = AnalyticsCardConfig(
        layout_mode=CardLayoutMode.MINI_BADGE,
        username="Tester",
        show_watermark=True,
        selected_stat_keys=selected,
    )
    surf = CardRenderer.render_to_surface(sample_report, cfg, cover_pixbuf=cover)
    assert surf.get_width() == 1080
    assert surf.get_height() == 1080

    watermark_x = next(
        x for txt, x in drawn_texts if txt == translate("ui.analytics.card.powered_by")
    )
    assert watermark_x >= 540.0


def test_managed_library_cards_use_consistent_theme_and_library_headings(
    monkeypatch: pytest.MonkeyPatch,
):
    """Managed Library cards preserve the active theme and render library-specific charts."""
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.drawing import card_renderer

    report = ModlistAnalyticsReport(
        game_domain="all_games",
        game_display_name="All Managed Games",
        total_mods=200,
        enabled_mods=175,
        disabled_mods=25,
        library_summaries=[
            GameSummaryMetric("g1", "Game Alpha", 120, 110, 10, 4000000, 3000000, 7000000, 58000),
            GameSummaryMetric("g2", "Game Beta", 80, 65, 15, 2000000, 1500000, 3500000, 43000),
        ],
    )
    cfg_poster = AnalyticsCardConfig(layout_mode=CardLayoutMode.POSTER, username="Tester")
    assert CardRenderer.effective_theme(cfg_poster, has_artwork=False) == cfg_poster.theme

    drawn_texts: list[str] = []
    orig_text = card_renderer.draw_pango_text

    def capture_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs):
        drawn_texts.append(text)
        return orig_text(ctx, text, x, y, font_desc_str, color, *args, **kwargs)

    monkeypatch.setattr(card_renderer, "draw_pango_text", capture_text)

    for mode in (CardLayoutMode.POSTER, CardLayoutMode.SPEC_SHEET, CardLayoutMode.MINI_BADGE):
        surf = CardRenderer.render_to_surface(
            report, AnalyticsCardConfig(layout_mode=mode, username="Tester"), cover_pixbuf=None
        )
        assert surf.get_width() == CardRenderer.DIMENSIONS[mode][0]
        assert surf.get_height() == CardRenderer.DIMENSIONS[mode][1]

    assert translate("ui.analytics.card.library_activity") in drawn_texts
    assert translate("ui.analytics.stats.leading_games") in drawn_texts

    # Library Poster keeps upper panels separate from the 4-stat bottom rail
    rich_library = replace(
        report,
        storage=StorageStats(
            total_archive_bytes=5_000_000,
            total_archives=50,
            largest_archive_bytes=500_000,
            staged_bytes=4_000_000,
            dedup_saved_bytes=3_000_000,
        ),
        superlatives=Superlatives(top_creator_name="CreatorX", top_creator_mod_count=10),
    )
    selected = [
        "active_ratio",
        "managed_games",
        "leading_games",
        "total_mods",
        "archive_storage",
        "staged_assets",
        "top_creator",
        "hardlink_savings",  # 5th bottom-rail stat -> trimmed
    ]
    resolved_keys = [s.key for s in CardRenderer.resolve_poster_stats(rich_library, selected)]
    assert resolved_keys == [
        "active_ratio",
        "managed_games",
        "leading_games",
        "total_mods",
        "archive_storage",
        "staged_assets",
        "top_creator",
    ]
