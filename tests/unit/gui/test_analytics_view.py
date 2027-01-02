"""Integration tests for ModAnalyticsPane, CardStudioView, and TechAnalyticsView."""

from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.analytics.color_extractor import THEME_PRESETS
from dunamodmanager.core.analytics.models import (
    CardLayoutMode,
    CategoryStat,
    HistogramBin,
    LeaderboardEntry,
    ModlistAnalyticsReport,
    ModSourceStat,
    OutlierLeaderboards,
    StorageStats,
    Superlatives,
)
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.gui.views.analytics.analytics_view import ModAnalyticsPane
from dunamodmanager.gui.views.analytics.card_studio_view import CardStudioView
from dunamodmanager.gui.views.analytics.tech_analytics_view import TechAnalyticsView


def _theme_index(selector, label: str) -> int:
    model = selector.get_model()
    return next(i for i in range(model.get_n_items()) if model.get_string(i) == label)


@pytest.fixture
def mock_manager() -> MagicMock:
    """Provides a dummy ModManager collaborator for GUI view testing."""
    mgr = MagicMock()
    mgr.db = MagicMock()
    mgr.db.conn_mgr = MagicMock()
    return mgr


@pytest.fixture
def sample_report() -> ModlistAnalyticsReport:
    return ModlistAnalyticsReport(
        game_domain="test_game",
        game_display_name="Test Game Domain",
        total_mods=50,
        enabled_mods=45,
        disabled_mods=5,
        categories=[
            CategoryStat("Core Frameworks", 10, 10, 20.0),
            CategoryStat("Cosmetics", 40, 35, 80.0),
        ],
        file_bins=[
            HistogramBin("1 archive", 1, 30),
            HistogramBin("2-5 archives", 2, 20),
        ],
        storage=StorageStats(
            total_archive_bytes=1000000,
            total_archives=50,
            largest_archive_bytes=100000,
            staged_bytes=2000000,
            dedup_saved_bytes=500000,
        ),
        superlatives=Superlatives(
            keystone_mod_uid="8cb93927-b2ec-572d-829e-b6612a2e530d",
            keystone_mod_name="Core Mod",
            keystone_dependent_count=10,
        ),
        leaderboards=OutlierLeaderboards(
            top_disk_footprint=[
                LeaderboardEntry(1, "mod_large", "Heavy Armor Overhaul", 500000000, "500.0 MB"),
                LeaderboardEntry(2, "mod_med", "Texture Pack 4K", 250000000, "250.0 MB"),
            ],
            top_deployed_files=[
                LeaderboardEntry(1, "mod_files", "Sound Effects Redux", 450, "450 files"),
            ],
            top_dependencies=[
                LeaderboardEntry(1, "mod_complex", "Megamod Gameplay", 12, "12 dependencies"),
            ],
            top_depended_upon=[
                LeaderboardEntry(
                    1, "8cb93927-b2ec-572d-829e-b6612a2e530d", "Core Framework", 35, "35 dependents"
                ),
            ],
        ),
        source_composition=[
            ModSourceStat(ModSourceType.NEXUS, "Nexus Mods", 30, 60.0),
            ModSourceStat(ModSourceType.GITHUB, "GitHub Releases", 10, 20.0),
            ModSourceStat(ModSourceType.OFFSITE, "Offsite / Local", 10, 20.0),
        ],
    )


def test_card_studio_view_lifecycle(sample_report: ModlistAnalyticsReport):
    """Verify CardStudioView correctly updates controls and renders with report data."""
    from gi.repository import Gtk  # type: ignore

    studio = CardStudioView()
    studio.set_report(sample_report)

    # Test layout mode switch
    studio.layout_row.set_selected(1)  # Spec sheet
    assert studio.config.layout_mode == CardLayoutMode.SPEC_SHEET

    # Verify scrolling and canvas sizing across zoom levels
    h_policy, v_policy = studio.preview_scrolled.get_policy()
    assert h_policy == Gtk.PolicyType.AUTOMATIC
    assert v_policy == Gtk.PolicyType.AUTOMATIC
    base_w = studio.preview_canvas.get_content_width()
    base_h = studio.preview_canvas.get_content_height()
    assert base_w > 0
    assert base_h > 0

    # Test zoom controls and state transitions
    assert studio._zoom_level == 1.0
    studio.zoom_in()
    assert studio._zoom_level == 1.25
    assert studio.btn_zoom_reset.get_label() == "125%"
    assert studio.preview_canvas.get_content_width() > base_w
    assert studio.preview_canvas.get_content_height() > base_h

    studio.zoom_out()
    studio.zoom_out()
    assert studio._zoom_level == 0.75
    assert studio.btn_zoom_reset.get_label() == "75%"
    assert studio.preview_canvas.get_content_width() < base_w
    assert studio.preview_canvas.get_content_height() < base_h

    studio.reset_zoom()
    assert studio._zoom_level == 1.0
    assert studio.btn_zoom_reset.get_label() == "100%"
    assert studio.preview_canvas.get_content_width() == base_w
    assert studio.preview_canvas.get_content_height() == base_h

    # Test stat chip toggling and canonical defaults
    studio.layout_row.set_selected(0)
    assert "active_ratio" in studio._stat_switch_rows
    assert "endorsements" not in studio._stat_switch_rows
    assert studio._stat_switch_rows["active_ratio"].get_active()
    studio._stat_switch_rows["active_ratio"].set_active(False)
    assert studio.config.selected_stat_keys == ["favorite_category"]

    # Test artwork sourcing modes
    assert studio.artwork_source_row.get_selected() == 0
    # Switch to Minimalist mode (index 3)
    studio.artwork_source_row.set_selected(3)
    assert studio._artwork_source_index == 3
    assert studio.get_active_cover_pixbuf() is None

    # Switch to Custom File mode (index 2)
    studio.artwork_source_row.set_selected(2)
    assert studio._artwork_source_index == 2
    assert studio.custom_file_action_row.get_visible() is True

    # Test custom color overrides
    from gi.repository import Gdk  # type: ignore

    assert studio._btn_accent is not None
    assert studio._btn_card_surface is not None
    assert studio._btn_secondary_accent is not None
    assert studio._btn_text_muted is not None
    studio._on_custom_accent_changed(Gdk.RGBA(red=1.0, green=0.0, blue=0.0, alpha=1.0))
    assert studio.config.theme.primary_accent.r == 1.0
    assert "Custom" in studio.config.theme.name
    studio._on_custom_card_surface_changed(Gdk.RGBA(red=0.1, green=0.2, blue=0.3, alpha=0.9))
    assert pytest.approx(studio.config.theme.card_surface.r, rel=1e-3) == 0.1
    studio._on_custom_secondary_accent_changed(Gdk.RGBA(red=0.4, green=0.5, blue=0.6, alpha=1.0))
    assert pytest.approx(studio.config.theme.secondary_accent.r, rel=1e-3) == 0.4
    studio._on_custom_text_muted_changed(Gdk.RGBA(red=0.7, green=0.7, blue=0.7, alpha=0.8))
    assert pytest.approx(studio.config.theme.text_muted.r, rel=1e-3) == 0.7

    # Test typography font family selection
    assert studio.font_family_row.get_selected() == 0
    assert studio.config.theme.font_family == "Sans"
    # Find Cantarell or Monospace by name in dynamic options list
    cantarell_idx = next(
        (i for i, opt in enumerate(studio._font_options) if opt[0] == "Cantarell"),
        None,
    )
    if cantarell_idx is not None:
        studio.font_family_row.set_selected(cantarell_idx)
        assert studio.config.theme.font_family == "Cantarell"
    mono_idx = next(
        (i for i, opt in enumerate(studio._font_options) if opt[0] == "Monospace"),
        None,
    )
    if mono_idx is not None:
        studio.font_family_row.set_selected(mono_idx)
        assert studio.config.theme.font_family == "Monospace"

    # Test username and watermark
    assert studio.username_entry_row is not None
    studio.username_entry_row.set_text("DunaMaster")
    assert studio.config.username == "DunaMaster"
    studio.watermark_switch_row.set_active(False)
    assert studio.config.show_watermark is False

    # Test palette preset navigation persistence
    tokyo_idx = _theme_index(studio.theme_row, "Tokyo Night")
    studio.theme_row.set_selected(tokyo_idx)
    assert studio.config.theme.name == "Tokyo Night"
    studio.set_report(sample_report)
    assert studio.config.theme.name == "Tokyo Night"
    assert studio.theme_row.get_selected() == tokyo_idx

    # Test interactive artwork framing (scale, offset, and dragging)
    assert studio.art_scale_row is not None
    assert studio.art_offset_x_row is not None
    assert studio.art_offset_y_row is not None
    assert studio.art_scale_row.get_value() == 1.0
    assert studio.art_offset_x_row.get_value() == 0.0
    assert studio.art_offset_y_row.get_value() == 0.0

    # User adjusts scale spin row
    studio.art_scale_row.set_value(1.35)
    assert pytest.approx(studio.config.artwork_scale, rel=1e-2) == 1.35

    # User adjusts pan offsets
    studio.art_offset_x_row.set_value(40.0)
    studio.art_offset_y_row.set_value(-25.0)
    assert studio.config.artwork_offset_x == 40.0
    assert studio.config.artwork_offset_y == -25.0

    # Test canvas interactive pan drag updates configuration, spin rows, and live redraws
    mock_gesture = MagicMock()
    with patch.object(studio, "queue_render") as mock_render:
        studio._on_drag_begin(mock_gesture, 100.0, 100.0)
        studio._on_drag_update(mock_gesture, 15.0, 10.0)
        # Live redraw must be queued during active drag updates so artwork pans smoothly
        assert mock_render.call_count == 1
        studio._on_drag_end(mock_gesture, 15.0, 10.0)
        assert mock_render.call_count == 2
    assert studio.config.artwork_offset_x == 70.0  # 40.0 + 15.0 * 2.0
    assert studio.config.artwork_offset_y == -5.0  # -25.0 + 10.0 * 2.0
    assert studio.art_offset_x_row.get_value() == 70.0
    assert studio.art_offset_y_row.get_value() == -5.0

    # Test canvas scroll wheel zoom
    mock_scroll = MagicMock()
    handled = studio._on_canvas_scroll(mock_scroll, 0.0, -1.0)  # scroll up = zoom in
    assert handled is True
    assert pytest.approx(studio.config.artwork_scale, rel=1e-2) == 1.40

    # When switching to minimalist mode, framing controls are hidden
    studio.artwork_source_row.set_selected(3)
    assert studio._artwork_source_index == 3
    assert studio.art_scale_row.get_visible() is False
    assert studio.art_offset_x_row.get_visible() is False
    assert studio.art_offset_y_row.get_visible() is False
    assert studio.art_reset_row.get_visible() is False

    # Switch back to default DMM artwork and test reset button
    studio.artwork_source_row.set_selected(0)
    assert studio._artwork_source_index == 0
    assert studio.art_reset_row.get_visible() is True
    studio.art_scale_row.set_value(2.5)
    studio.art_offset_x_row.set_value(150.0)
    studio.art_offset_y_row.set_value(-80.0)
    studio._on_reset_artwork_framing()
    assert studio.art_scale_row.get_value() == 1.0
    assert studio.art_offset_x_row.get_value() == 0.0
    assert studio.art_offset_y_row.get_value() == 0.0

    # Verify universal color palette customization on preset theme
    assert studio.theme_row.get_selected() == tokyo_idx
    studio._on_custom_accent_changed(Gdk.RGBA(red=0.2, green=0.8, blue=0.2, alpha=1.0))
    assert pytest.approx(studio.config.theme.primary_accent.r, rel=1e-3) == 0.2
    assert studio.config.theme.name == "Tokyo Night (Custom)"
    studio.run_dispose()


def test_tech_analytics_view_lifecycle(sample_report: ModlistAnalyticsReport):
    """Verify TechAnalyticsView handles report binding and invalidation."""
    from gi.repository import Gtk  # type: ignore

    tech = TechAnalyticsView()
    tech.set_report(sample_report)
    assert tech.report == sample_report

    # Verify scrolling and expansion properties
    h_policy, v_policy = tech.get_policy()
    assert h_policy == Gtk.PolicyType.AUTOMATIC
    assert v_policy == Gtk.PolicyType.AUTOMATIC

    # Verify timeline and library comparison areas
    assert tech.timeline_area is not None
    assert tech.library_area is not None
    assert tech.source_comp_area is not None

    # Verify per-plot header action buttons exposure
    assert tech.btn_copy_cat is not None
    assert tech.btn_save_cat is not None
    assert tech.btn_copy_source is not None
    assert tech.btn_save_source is not None
    assert tech.btn_copy_hist is not None
    assert tech.btn_save_hist is not None
    assert tech.btn_copy_storage is not None
    assert tech.btn_save_storage is not None
    assert tech.btn_copy_timeline is not None
    assert tech.btn_save_timeline is not None
    assert tech.btn_copy_library is not None
    assert tech.btn_save_library is not None

    # Verify dropdown selectors exposure and initial state
    assert tech.dropdown_theme is not None
    assert tech.dropdown_theme.get_selected() == 0  # Native GTK default
    assert tech.dropdown_cat_limit is not None
    assert tech.dropdown_hist_bins is not None
    assert tech.dropdown_cat_limit.get_selected() == 1  # Top 8
    assert tech.dropdown_hist_bins.get_selected() == 0  # Adaptive
    assert tech._max_categories == 8
    assert tech._target_bins is None

    # Test global theme selector switching
    tech.dropdown_theme.set_selected(_theme_index(tech.dropdown_theme, "Tokyo Night"))
    assert tech.theme == THEME_PRESETS["Tokyo Night"]

    # Switch back to Native GTK
    tech.dropdown_theme.set_selected(0)
    assert tech.theme.name == "System"

    # Test category scope dropdown switching
    tech.dropdown_cat_limit.set_selected(0)  # Top 5
    assert tech._max_categories == 5
    tech.dropdown_cat_limit.set_selected(3)  # All Categories
    assert tech._max_categories is None

    # Test histogram bin count dropdown switching
    tech.dropdown_hist_bins.set_selected(2)  # 6 Bins
    assert tech._target_bins == 6
    tech.dropdown_hist_bins.set_selected(0)  # Adaptive
    assert tech._target_bins is None

    # Test copy plot execution

    # Verify outlier leaderboards exposure and row population
    assert tech.exp_disk is not None
    assert tech.exp_deployed is not None
    assert tech.exp_deps is not None
    assert tech.exp_depended is not None
    assert tech.btn_copy_md_disk is not None
    assert tech.btn_copy_md_deployed is not None
    assert tech.btn_copy_md_deps is not None
    assert tech.btn_copy_md_depended is not None

    # Check child rows populated from sample_report leaderboards
    assert len(getattr(tech.exp_disk, "_dmm_rows", [])) == 2
    assert len(getattr(tech.exp_deployed, "_dmm_rows", [])) == 1
    assert len(getattr(tech.exp_deps, "_dmm_rows", [])) == 1
    assert len(getattr(tech.exp_depended, "_dmm_rows", [])) == 1

    # Test copy leaderboard markdown
    tech._copy_leaderboard_to_clipboard(
        "Test Leaderboard", sample_report.leaderboards.top_disk_footprint
    )

    # Test category proportions rendering with multiple categories
    import cairo

    from dunamodmanager.core.analytics.models import CategoryStat

    multi_cat_report = ModlistAnalyticsReport(
        game_domain=sample_report.game_domain,
        game_display_name=sample_report.game_display_name,
        total_mods=100,
        enabled_mods=90,
        disabled_mods=10,
        categories=[CategoryStat(f"Category {i}", 10 * i, 10 * i, 10.0 * i) for i in range(1, 9)],
        file_bins=sample_report.file_bins,
        storage=sample_report.storage,
        superlatives=sample_report.superlatives,
    )
    tech.set_report(multi_cat_report)
    cat_surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 900, 300)
    cat_ctx = cairo.Context(cat_surface)
    tech._draw_categories(tech.cat_area, cat_ctx, 900, 300)
    tech._copy_plot_to_clipboard(
        lambda ctx, w, h: tech._draw_categories(tech.cat_area, ctx, int(w), int(h)),
        800,
        300,
    )


def test_analytics_pane_wiring(mock_manager: MagicMock, sample_report: ModlistAnalyticsReport):
    """Verify ModAnalyticsPane structure, scope toggles, and view stack switching."""
    window = MagicMock()
    pane = ModAnalyticsPane(window, mock_manager)

    assert pane.view_stack.get_visible_child_name() == "studio"
    assert pane.copy_btn.get_visible() is True
    assert pane.copy_md_btn.get_visible() is True
    assert pane.save_btn.get_visible() is True

    # Switch to tech analytics view mode
    pane.btn_mode_tech.set_active(True)
    assert pane.view_stack.get_visible_child_name() == "tech"
    assert pane.copy_btn.get_visible() is False
    assert pane.copy_md_btn.get_visible() is False
    assert pane.save_btn.get_visible() is False

    # Switch back to studio mode
    pane.btn_mode_studio.set_active(True)
    assert pane.view_stack.get_visible_child_name() == "studio"
    assert pane.copy_btn.get_visible() is True

    # Scope toggle
    pane.btn_scope_library.set_active(True)
    assert pane._is_library_scope is True

    # Header action buttons exposure
    assert pane.copy_btn is not None
    assert pane.copy_md_btn is not None
    assert pane.save_btn is not None

    # Test Markdown summary generation

    pane._current_report = sample_report

    # Test Copy Card action
    with patch(
        "dunamodmanager.gui.drawing.chart_renderers.copy_cairo_surface_to_clipboard"
    ) as mock_copy:
        pane._on_copy_card()
        mock_copy.assert_called_once()
    pane._on_copy_markdown()

    # Test Save Image action invokes Gtk.FileDialog
    with patch("gi.repository.Gtk.FileDialog") as mock_dialog_cls:
        mock_dlg_instance = MagicMock()
        mock_dialog_cls.return_value = mock_dlg_instance
        pane._on_save_image()
        mock_dlg_instance.save.assert_called_once()


def test_copy_cairo_surface_to_clipboard_content_provider():
    """Verify clipboard helper configures Gdk.Clipboard with multi-format provider."""
    import cairo
    from gi.repository import Gdk

    from dunamodmanager.gui.drawing.chart_renderers import copy_cairo_surface_to_clipboard

    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 10, 10)
    mock_display = MagicMock()
    mock_clipboard = MagicMock()
    mock_display.get_clipboard.return_value = mock_clipboard

    with patch.object(Gdk.Display, "get_default", return_value=mock_display):
        copy_cairo_surface_to_clipboard(surf)

    mock_display.get_clipboard.assert_called_once()
    mock_clipboard.set_content.assert_called_once()
    content_provider = mock_clipboard.set_content.call_args[0][0]
    formats_str = content_provider.ref_formats().to_string()
    assert "image/png" in formats_str
    assert "GdkMemoryTexture" in formats_str


def test_tech_view_renders_file_type_donut(sample_report):
    """The donut renders populated and empty reports."""
    import cairo

    from dunamodmanager.core.analytics.models import FileTypeDistribution

    view = TechAnalyticsView()
    try:
        sample_report.file_types = [
            FileTypeDistribution(".archive", 30, 60.0),
            FileTypeDistribution(".lua", 20, 40.0),
        ]
        view.set_report(sample_report)

        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 600, 230)
        view._draw_file_type_donut(view.file_type_area, cairo.Context(surface), 600, 230)
        surface.flush()
        assert any(bytes(surface.get_data()))

        # Empty states must render the placeholder text without raising
        sample_report.file_types = []
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 600, 230)
        view._draw_file_type_donut(view.file_type_area, cairo.Context(surface), 600, 230)
        surface.flush()
        assert any(bytes(surface.get_data()))
    finally:
        view.run_dispose()


def test_tech_analytics_library_comparison_dynamic_height(sample_report):
    from dunamodmanager.core.analytics.models import GameSummaryMetric

    view = TechAnalyticsView()
    try:
        # Default report has no library_summaries
        assert view._get_library_chart_height() == 80

        # With 2 summaries
        sample_report.library_summaries = [
            GameSummaryMetric("game1", "Game 1", 10, 8, 2, 1000, 500, 1500, 150),
            GameSummaryMetric("game2", "Game 2", 20, 15, 5, 2000, 1000, 3000, 150),
        ]
        view.set_report(sample_report)
        # Height: max(80, 36 + 2 * 16 + 18) = 86
        assert view._get_library_chart_height() == 86

    finally:
        view.run_dispose()


def test_mod_analytics_pane_caching_and_scope_switching(mock_manager, sample_report):
    """Verify in-memory caching, instant scope switching, and event bus invalidation."""
    from dunamodmanager.core.events import ModListUpdated, event_bus

    pane = ModAnalyticsPane(window=MagicMock(), manager=mock_manager)
    try:
        # 1. Cache hit serving
        gid = pane.current_game_id
        pane._reports_cache[gid] = sample_report
        pane.load_analytics(force_refresh=False)
        assert pane._current_report is sample_report
        assert not pane.spinner.get_spinning()

        # 2. Scope toggle serving from cache
        lib_report = MagicMock()
        lib_report.game_display_name = "All Managed Games"
        pane._reports_cache["__library__"] = lib_report
        pane.btn_scope_game.set_active(False)
        assert pane._is_library_scope is True
        assert pane._current_report is lib_report
        assert not pane.spinner.get_spinning()

        # 3. Cache eviction on game change
        pane.on_game_changed("another_game")
        assert "another_game" not in pane._reports_cache
        assert "__library__" not in pane._reports_cache

        # 4. Cache invalidation via EventBus domain events (dispatched on the UI main loop)
        from tests.async_helpers import wait_until

        pane._reports_cache["sample_key"] = sample_report
        assert len(pane._reports_cache) > 0
        event_bus.publish(ModListUpdated(game_id="another_game"))
        wait_until(lambda: len(pane._reports_cache) == 0)
        assert len(pane._reports_cache) == 0
    finally:
        pane._on_destroy()
        pane.run_dispose()


@pytest.mark.parametrize("old_load_fails", [False, True])
@pytest.mark.parametrize("switch_to_library", [False, True])
def test_analytics_load_applies_latest_game_and_scope(
    monkeypatch, mock_manager, sample_report, old_load_fails, switch_to_library
):
    from dunamodmanager.gui.views.analytics import analytics_view

    jobs = []
    monkeypatch.setattr(
        analytics_view,
        "run_in_background",
        lambda task, success, error, **_: jobs.append((task, success, error)),
    )
    pane = ModAnalyticsPane(window=MagicMock(), manager=mock_manager)
    try:
        pane.collector = MagicMock()
        pane.collector.collect_game_report.side_effect = lambda game: replace(
            sample_report, game_domain=game
        )
        library_report = replace(sample_report, game_domain="all_games")
        pane.collector.collect_library_report.return_value = library_report
        pane.current_game_id = "first_game"
        pane.load_analytics()
        pane.on_game_changed("second_game")
        if switch_to_library:
            pane.btn_scope_game.set_active(False)
        assert len(jobs) == 1

        task, success, error = jobs.pop()
        if old_load_fails:
            error(OSError("read failed"))
        else:
            success(task())
            pane.collector.collect_game_report.assert_called_once_with("first_game")

        assert pane.tech_analytics.report is None
        task, success, _ = jobs.pop()
        success(task())
        if switch_to_library:
            assert pane.tech_analytics.report is library_report
            pane.btn_scope_game.set_active(True)
            task, success, _ = jobs.pop()
            success(task())
        assert pane.tech_analytics.report.game_domain == "second_game"
        assert not pane.spinner.get_spinning()
    finally:
        pane._on_destroy()
        pane.run_dispose()


def test_analytics_load_coalesces_identical_inflight_refresh_until_invalidated(
    monkeypatch, mock_manager, sample_report
):
    """Coalesce duplicate fresh loads for the same target unless invalidated or idle."""
    from dunamodmanager.core.events import ModListUpdated
    from dunamodmanager.gui.views.analytics import analytics_view

    jobs = []
    monkeypatch.setattr(
        analytics_view,
        "run_in_background",
        lambda task, success, error, **_: jobs.append((task, success, error)),
    )
    pane = ModAnalyticsPane(window=MagicMock(), manager=mock_manager)
    try:
        reports = [
            replace(sample_report, game_domain="first_game", total_mods=count)
            for count in (10, 20, 30)
        ]
        pane.collector = MagicMock()
        pane.collector.collect_game_report.side_effect = reports
        pane.current_game_id = "first_game"

        # 1. Fresh in-flight load coalesces an immediate force_refresh for the same target.
        pane.load_analytics()
        pane.load_analytics(force_refresh=True)
        assert len(jobs) == 1

        task, success, _ = jobs.pop()
        success(task())
        assert not jobs
        assert pane.collector.collect_game_report.call_count == 1
        assert pane._current_report is reports[0]
        assert not pane.spinner.get_spinning()

        # 2. When idle with a cached report, force_refresh bypasses the cache.
        pane.load_analytics(force_refresh=True)
        assert len(jobs) == 1

        # 3. Cache invalidation mid-load prevents coalescing a subsequent refresh.
        pane._on_modlist_invalidated(ModListUpdated(game_id="first_game"))
        pane.load_analytics(force_refresh=True)
        assert len(jobs) == 1

        task, success, _ = jobs.pop()
        success(task())
        assert pane._current_report is reports[0]
        assert len(jobs) == 1

        task, success, _ = jobs.pop()
        success(task())
        assert not jobs
        assert pane.collector.collect_game_report.call_count == 3
        assert pane._current_report is reports[2]
        assert not pane.spinner.get_spinning()
    finally:
        pane._on_destroy()
        pane.run_dispose()


@pytest.mark.parametrize("kind", ["card_png", "card_svg", "chart_png"])
@pytest.mark.parametrize("write_fails", [False, True])
def test_analytics_export_defers_rendering_and_writes(
    monkeypatch, mock_manager, sample_report, tmp_path, kind, write_fails
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import get_ident

    from gi.repository import Gio, Gtk

    from dunamodmanager.gui.views.analytics import analytics_view, tech_analytics_view

    is_chart = kind == "chart_png"
    module = tech_analytics_view if is_chart else analytics_view
    suffix = ".svg" if kind == "card_svg" else ".png"
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    target = export_dir / ("report.svg" if suffix == ".svg" else "report")
    expected = target.with_suffix(suffix)
    saved_file = expected
    if write_fails and is_chart:
        expected.mkdir()
        saved_file = expected / "existing.txt"
    if write_fails:
        saved_file.write_bytes(b"existing export")
    jobs = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, on_success=None, on_error=None, **_: jobs.append((task, on_success, on_error)),
    )
    file_dialog = MagicMock()
    file_dialog.save_finish.return_value = Gio.File.new_for_path(str(target))
    monkeypatch.setattr(Gtk, "FileDialog", MagicMock(return_value=file_dialog))
    window = MagicMock()
    pane = ModAnalyticsPane(window=window, manager=mock_manager)
    pane._apply_report(sample_report)
    try:
        if is_chart:
            chart = pane.tech_analytics
            toast = MagicMock()
            monkeypatch.setattr(chart, "_show_toast", toast)
            button = chart.btn_save_cat
            renderer_owner, renderer_name = TechAnalyticsView, "_render_chart_to_surface"
        else:
            toast = window.add_toast
            button = pane.save_btn
            renderer_owner = analytics_view.CardRenderer
            renderer_name = "render_to_svg" if suffix == ".svg" else "render_to_png"

        render_threads = []
        original = getattr(renderer_owner, renderer_name)

        def render(*args, **kwargs):
            render_threads.append(get_ident())
            if write_fails and not is_chart:
                args[0].write_bytes(b"incomplete export")
                return False
            return original(*args, **kwargs)

        monkeypatch.setattr(renderer_owner, renderer_name, staticmethod(render))
        button.emit("clicked")
        finish = file_dialog.save.call_args.args[2]
        finish(file_dialog, MagicMock())
        assert not render_threads
        assert saved_file.exists() == write_fails

        task, success, error = jobs.pop()
        with ThreadPoolExecutor(max_workers=1) as executor:
            try:
                result = executor.submit(task).result()
            except OSError as exc:
                error(exc)
            else:
                if success:
                    success(result)

        assert len(render_threads) == 1
        assert render_threads[0] != get_ident()
        assert list(export_dir.iterdir()) == [expected]
        if write_fails:
            assert saved_file.read_bytes() == b"existing export"
            toast.assert_called_once()
            pane._on_destroy()
            error(OSError("late failure"))
            finish(file_dialog, MagicMock())
            toast.assert_called_once()
            assert not jobs
        else:
            contents = expected.read_bytes()
            assert (b"<svg" in contents) if suffix == ".svg" else contents.startswith(b"\x89PNG")
            toast.assert_not_called()
    finally:
        pane._on_destroy()
        pane.run_dispose()


def test_card_studio_preserves_explicit_selection_across_layouts(
    sample_report: ModlistAnalyticsReport,
):
    """Layout changes preserve an empty selection and stats hidden by capacity."""
    from dunamodmanager.core.analytics.stats import resolve_stat_descriptors

    studio = CardStudioView()
    studio.set_report(sample_report)

    studio._stat_switch_rows["active_ratio"].set_active(False)
    studio._stat_switch_rows["favorite_category"].set_active(False)
    assert studio.config.selected_stat_keys == []

    studio.layout_row.set_selected(1)  # Spec Sheet
    assert not studio.stats_group.get_visible()
    studio.layout_row.set_selected(2)  # Mini Badge without artwork
    assert studio.stats_group.get_visible()
    assert studio.config.selected_stat_keys == []

    keys = [
        "active_ratio",
        "favorite_category",
        "total_mods",
        "staged_assets",
        "archive_storage",
        "largest_archive",
    ]
    for key in keys:
        studio._stat_switch_rows[key].set_active(True)
    assert studio.config.selected_stat_keys == keys

    studio.layout_row.set_selected(0)  # Poster has space for five stats
    assert studio.config.selected_stat_keys == keys
    overflow = studio._stat_switch_rows[keys[-1]]
    assert overflow.get_active() and overflow.get_tooltip_text()

    studio.layout_row.set_selected(2)
    assert overflow.get_active() and overflow.get_tooltip_text() is None
    assert [
        s.key for s in resolve_stat_descriptors(sample_report, 8, studio.config.selected_stat_keys)
    ] == keys

    studio._reset_stats_button.emit("clicked")
    assert studio.config.selected_stat_keys is None
    assert not overflow.get_active()


def test_card_studio_title_customization_controls(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch
):
    """Verify title controls correctly mutate AnalyticsCardConfig and visibility."""
    from gi.repository import GdkPixbuf

    studio = CardStudioView()
    studio.set_report(sample_report)
    assert not studio.title_position_row.get_visible()
    assert studio.title_size_row.get_visible()

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 100, 100)
    monkeypatch.setattr(studio, "get_active_cover_pixbuf", lambda: cover)
    studio.set_report(sample_report)

    # In POSTER mode with title shown: position and size controls are visible
    assert studio.config.show_game_title is True
    assert studio.title_position_row.get_visible() is True
    assert studio.title_size_row.get_visible() is True

    # Switching to SPEC_SHEET hides position and size controls
    studio.layout_row.set_selected(1)  # SPEC_SHEET
    assert studio.title_position_row.get_visible() is False
    assert studio.title_size_row.get_visible() is False

    # Switching to MINI_BADGE hides position and size controls
    studio.layout_row.set_selected(2)  # MINI_BADGE
    assert studio.title_position_row.get_visible() is False
    assert studio.title_size_row.get_visible() is False

    # Switching back to POSTER restores them
    studio.layout_row.set_selected(0)  # POSTER
    assert studio.title_position_row.get_visible() is True
    assert studio.title_size_row.get_visible() is True

    # Toggling title off in POSTER also hides position and size controls
    studio.show_title_switch_row.set_active(False)
    assert studio.config.show_game_title is False
    assert studio.title_position_row.get_visible() is False
    assert studio.title_size_row.get_visible() is False

    studio.show_title_switch_row.set_active(True)
    studio.title_position_row.set_selected(1)  # top_left
    assert studio.config.title_position == "top_left"

    studio.title_size_row.set_selected(2)  # large
    assert studio.config.title_size == "large"

    studio.set_report(replace(sample_report, game_domain="all_games"))
    assert not studio.title_position_row.get_visible()
    assert studio.title_size_row.get_visible()


def test_card_studio_custom_artwork_survives_failed_replacement_and_scope_change(
    sample_report: ModlistAnalyticsReport, tmp_path, monkeypatch
):
    from gi.repository import GdkPixbuf, Gio, GLib, Gtk

    from dunamodmanager.gui.views.analytics import card_studio_view, theme_selection

    source = tmp_path / "cover.png"
    image = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 8, 8)
    image.fill(0xFF00FFFF)
    image.savev(str(source), "png", [], [])
    broken_source = tmp_path / "broken.png"
    broken_source.write_bytes(b"invalid image")

    dialog = MagicMock()
    dialog.open.side_effect = lambda _window, _cancellable, callback: callback(dialog, None)
    dialog.open_finish.return_value = Gio.File.new_for_path(str(source))
    monkeypatch.setattr(Gtk, "FileDialog", lambda **_kwargs: dialog)
    monkeypatch.setattr(card_studio_view.plugin_registry, "get_plugin", lambda _domain: None)
    pending = []
    monkeypatch.setattr(
        card_studio_view,
        "run_in_background",
        lambda task, done, fail: pending.append((task, done, fail)),
    )
    monkeypatch.setattr(
        theme_selection, "run_in_background", lambda task, done, _fail: done(task())
    )

    studio = CardStudioView()
    window = Gtk.Window(child=studio)
    try:
        studio.set_report(sample_report)
        studio.theme_row.set_selected(_theme_index(studio.theme_row, "Artwork Derived"))
        studio.artwork_source_row.set_selected(2)
        assert studio.get_active_cover_pixbuf() is None
        load, loaded, _ = pending.pop()
        loaded(load())
        cover = studio.get_active_cover_pixbuf()
        palette = studio.config.theme
        assert cover is not None
        assert palette.name == "Artwork Derived"

        dialog.open_finish.return_value = Gio.File.new_for_path(str(broken_source))
        studio.btn_pick_custom_file.emit("clicked")
        load, _, failed = pending.pop()
        with pytest.raises(GLib.Error) as err:
            load()
        failed(err.value)
        studio.set_report(replace(sample_report, game_domain="all_games"))
        assert studio.get_active_cover_pixbuf() is cover
        assert studio.config.theme == palette
    finally:
        window.destroy()
        studio.run_dispose()


def test_card_studio_library_scope_short_circuits_plugin_registry(
    sample_report: ModlistAnalyticsReport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify switching to Managed Library scope ('all_games') suppresses plugin lookup."""
    from dunamodmanager.core.plugins.registry import plugin_registry

    called: list[str] = []

    def _mock_get_plugin(identifier: str):
        called.append(identifier)
        raise AssertionError(f"plugin_registry.get_plugin should not be called with {identifier}")

    monkeypatch.setattr(plugin_registry, "get_plugin", _mock_get_plugin)

    library_report = replace(
        sample_report,
        game_domain="all_games",
        game_display_name="All Managed Games",
    )
    studio = CardStudioView()
    studio.set_report(library_report)

    assert called == []
    assert studio._cover_pixbuf is None
    assert studio._library_banner_pixbuf is None


def test_card_studio_loads_original_in_worker_and_ignores_superseded_results(
    tmp_path,
    sample_report: ModlistAnalyticsReport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.views.analytics import card_studio_view as module

    pending = []
    requests = []
    paths = {}
    for domain, width in (("first_game", 1800), ("second_game", 2400)):
        image = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, 900)
        image.fill(0x336699FF)
        path = tmp_path / f"{domain}.png"
        image.savev(str(path), "png", [], [])
        paths[domain] = path

    def resolve(plugin, *, original=False):
        requests.append(original)
        return paths[plugin.domain_name].read_bytes()

    monkeypatch.setattr(module, "get_game_cover_bytes", resolve)
    monkeypatch.setattr(
        module.plugin_registry,
        "get_plugin",
        lambda domain: BaseGamePlugin(
            game_id=domain,
            domain_name=domain,
            display_name="Test Game",
        ),
    )
    monkeypatch.setattr(
        module, "run_in_background", lambda task, done, fail: pending.append((task, done, fail))
    )
    studio = CardStudioView()
    try:
        studio.set_report(replace(sample_report, game_domain="first_game"))
        studio.set_report(replace(sample_report, game_domain="second_game"))
        assert requests == []  # Main-loop setup performs no artwork I/O.
        first, second = pending
        first_result = first[0]()
        second_result = second[0]()
        assert requests == [True, True]
        second[1](second_result)
        first[1](first_result)
        active = studio.get_active_cover_pixbuf()
        assert active is second_result and active.get_width() == 2400
        studio.set_report(replace(sample_report, game_domain="all_games"))
        second[1](second_result)
        assert studio.get_active_cover_pixbuf() is None
    finally:
        studio._on_destroy()


def test_card_studio_artwork_failure_and_late_completion_after_teardown(
    sample_report: ModlistAnalyticsReport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gi.repository import GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.views.analytics import card_studio_view as module

    pending = []
    monkeypatch.setattr(
        module.plugin_registry,
        "get_plugin",
        lambda domain: BaseGamePlugin(
            game_id=domain,
            domain_name=domain,
            display_name="Test Game",
        ),
    )
    monkeypatch.setattr(
        module, "run_in_background", lambda task, done, fail: pending.append((task, done, fail))
    )
    studio = CardStudioView()
    studio.set_report(sample_report)
    _, done, failed = pending[0]
    failed(OSError("artwork unavailable"))
    assert studio.get_active_cover_pixbuf() is None
    studio._on_destroy()
    image = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 1200, 600)
    done(image)
    assert studio.get_active_cover_pixbuf() is None


def test_analytics_theme_selection_syncs_both_views(mock_manager):
    from gi.repository import Adw, Gdk

    style_manager = Adw.StyleManager.get_default()
    original_scheme = style_manager.get_color_scheme()
    style_manager.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
    pane = ModAnalyticsPane(MagicMock(), mock_manager)
    studio, tech = pane.card_studio, pane.tech_analytics
    try:
        assert studio.config.theme == tech.theme
        assert studio.config.theme.name == "System"
        light = tech.theme.bg_gradient
        style_manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        assert studio.config.theme == tech.theme
        assert tech.theme.bg_gradient[0].luminance < light[0].luminance

        nord = _theme_index(studio.theme_row, "Nord")
        studio.theme_row.set_selected(nord)
        assert tech.dropdown_theme.get_selected() == nord
        assert studio.config.theme == tech.theme == THEME_PRESETS["Nord"]

        studio._on_custom_accent_changed(Gdk.RGBA(red=1.0, green=0.0, blue=0.0, alpha=1.0))
        assert studio.config.theme.primary_accent.r == 1.0
        assert tech.theme.primary_accent == THEME_PRESETS["Nord"].primary_accent

        studio.config.theme.font_family = "Monospace"
        tech.chart_config.body_font_family = "Serif"
        dracula = _theme_index(tech.dropdown_theme, "Dracula")
        tech.dropdown_theme.set_selected(dracula)
        assert studio.theme_row.get_selected() == dracula
        assert studio.config.theme == replace(THEME_PRESETS["Dracula"], font_family="Monospace")
        assert tech.theme == replace(THEME_PRESETS["Dracula"], font_family="Serif")
    finally:
        pane.run_dispose()
        style_manager.set_color_scheme(original_scheme)


def test_shared_artwork_palette_fallback_and_stale_results(
    mock_manager, sample_report, monkeypatch
):
    from gi.repository import Gdk, GdkPixbuf

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.views.analytics import card_studio_view, theme_selection

    pending_covers, pending_palettes = [], []
    monkeypatch.setattr(
        card_studio_view.plugin_registry,
        "get_plugin",
        lambda domain: BaseGamePlugin(game_id=domain, domain_name=domain, display_name="Test Game"),
    )
    monkeypatch.setattr(
        card_studio_view,
        "run_in_background",
        lambda task, done, fail: pending_covers.append((task, done, fail)),
    )
    monkeypatch.setattr(
        theme_selection,
        "run_in_background",
        lambda task, done, fail: pending_palettes.append((task, done, fail)),
    )

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
    cover.fill(0xAE3080FF)
    transparent_cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
    transparent_cover.fill(0xAE308000)
    pane = ModAnalyticsPane(MagicMock(), mock_manager)
    studio, tech = pane.card_studio, pane.tech_analytics
    try:
        system = tech.theme
        artwork = _theme_index(tech.dropdown_theme, "Artwork Derived")
        tech.dropdown_theme.set_selected(artwork)
        assert studio.theme_row.get_selected() == artwork
        assert studio.config.theme == tech.theme == system

        pane._apply_report(sample_report)
        _, cover_loaded, _ = pending_covers.pop()
        cover_loaded(transparent_cover)
        extract, extracted, _ = pending_palettes.pop()
        extracted(extract())
        assert studio.config.theme == tech.theme == system
        assert studio.theme_row.get_selected() == artwork

        pane._apply_report(sample_report)
        _, cover_loaded, _ = pending_covers.pop()
        cover_loaded(cover)
        extract, extracted, failed = pending_palettes.pop()
        failed(ValueError("palette extraction failed"))
        assert studio.config.theme == tech.theme == system

        studio.artwork_source_row.set_selected(3)  # Minimalist
        extracted(extract())  # A superseded result cannot recolor either view.
        assert studio.config.theme == tech.theme == system
        assert studio.theme_row.get_selected() == artwork

        studio.artwork_source_row.set_selected(0)
        extract, extracted, _ = pending_palettes.pop()
        studio._on_custom_accent_changed(Gdk.RGBA(red=0.0, green=1.0, blue=0.0, alpha=1.0))
        extracted(extract())
        assert tech.theme.name == "Artwork Derived"
        assert tech.theme.bg_gradient != system.bg_gradient
        assert studio.config.theme.bg_gradient == tech.theme.bg_gradient
        assert studio.config.theme.primary_accent.g == 1.0
        assert studio.config.theme.primary_accent != tech.theme.primary_accent
        studio._reset_colors_button.emit("clicked")
        assert studio.config.theme == tech.theme

        studio.artwork_source_row.set_selected(1)  # Steam Cover
        artwork_palette = tech.theme
        library_report = replace(sample_report, game_domain="all_games")
        pane._apply_report(library_report)
        pane._apply_report(library_report)  # A library refresh preserves the saved cover choice.
        assert studio.get_active_cover_pixbuf() is None
        assert studio.config.theme == tech.theme == system
        assert tech.dropdown_theme.get_selected() == artwork

        pane._apply_report(sample_report)
        assert studio.artwork_source_row.get_selected() == 1
        _, cover_loaded, _ = pending_covers.pop()
        cover_loaded(cover)
        extract, extracted, _ = pending_palettes.pop()
        extracted(extract())
        assert studio.get_active_cover_pixbuf() is cover
        assert studio.config.theme == tech.theme == artwork_palette
    finally:
        pane.run_dispose()


def test_tech_analytics_destroy_disconnects_signals_and_reclaims(mock_manager):
    """Verify TechAnalyticsView cleanup is idempotent, avoids AttributeError, and reclaims."""
    import weakref

    from dunamodmanager.core.events import (
        DeployOrderUpdated,
        ModListUpdated,
        ModStatusChanged,
        event_bus,
    )
    from tests.async_helpers import reclaim_weakrefs

    pane = ModAnalyticsPane(window=MagicMock(), manager=mock_manager)
    # All EventBus subscriptions on ModAnalyticsPane must dispatch to the UI main loop.
    for ev_type in (ModListUpdated, ModStatusChanged, DeployOrderUpdated):
        matching = [
            sub.dispatch_to_ui
            for sub in event_bus._subscribers.get(ev_type, [])
            if getattr(sub.handler, "__self__", None) is pane
        ]
        assert matching == [True]

    pane_ref = weakref.ref(pane)
    tech_ref = weakref.ref(pane.tech_analytics)

    # Direct teardown on TechAnalyticsView followed by ModAnalyticsPane teardown is idempotent.
    pane.tech_analytics._on_destroy()
    pane._on_destroy()
    pane._on_destroy()
    del pane
    reclaim_weakrefs(tech_ref, pane_ref)

    assert tech_ref() is None
    assert pane_ref() is None


def test_tech_analytics_offscreen_export_and_non_native_background_are_opaque(
    sample_report: ModlistAnalyticsReport, tmp_path
) -> None:
    """Offscreen PNG export and non-native theme rendering paint opaque card backgrounds."""
    import cairo

    from dunamodmanager.gui.drawing.chart_renderers import render_category_proportions

    view = TechAnalyticsView()
    try:
        view.set_report(sample_report)

        # Native GTK theme offscreen surface export must be completely opaque (no alpha=0 pixels)
        surf = view._render_chart_to_surface(
            lambda ctx, w, h: view._draw_categories(view.cat_area, ctx, int(w), int(h)),
            view.theme,
            400,
            240,
        )
        out_png = tmp_path / "chart.png"
        surf.write_to_png(str(out_png))
        assert out_png.stat().st_size > 0
        surf_data = bytes(surf.get_data())
        stride = surf.get_stride()
        # Corner pixel (0, 0) in BGRA premultiplied ARGB32 has alpha at byte 3
        corner_alpha = surf_data[3]
        bottom_right_alpha = surf_data[(239 * stride) + (399 * 4) + 3]
        assert corner_alpha == 255
        assert bottom_right_alpha == 255

        # Non-native preset theme fills card_surface even on an empty transparent surface
        view.dropdown_theme.set_selected(_theme_index(view.dropdown_theme, "Tokyo Night"))
        preset_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 240)
        preset_ctx = cairo.Context(preset_surf)
        view._draw_categories(view.cat_area, preset_ctx, 400, 240)
        preset_surf.flush()
        preset_data = bytes(preset_surf.get_data())
        assert preset_data[3] == 255

        # Category proportion bar track is visibly distinct from the opaque card background
        track_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 500, 200)
        track_ctx = cairo.Context(track_surf)
        track_ctx.set_source_rgba(
            view.theme.card_surface.r,
            view.theme.card_surface.g,
            view.theme.card_surface.b,
            1.0,
        )
        track_ctx.paint()
        render_category_proportions(track_ctx, 500.0, 200.0, sample_report.categories, view.theme)
        track_surf.flush()
        tdata = bytes(track_surf.get_data())
        tstride = track_surf.get_stride()
        # Unfilled right end of row 0 track (bar_x=190, bar_max_w=210, y=20..36; x=395, y=28)
        bg_px = tuple(tdata[:3])
        track_off = (28 * tstride) + (395 * 4)
        track_px = tuple(tdata[track_off : track_off + 3])
        assert track_px != bg_px
    finally:
        view._on_destroy()


def test_card_studio_queries_font_map_on_main_thread_and_destroys_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CardStudioView populates fonts on the main thread during map and cleans up on destroy."""
    import threading

    from gi.repository import PangoCairo

    from dunamodmanager.gui.views.analytics import card_studio_view as module

    font_threads: list[threading.Thread] = []
    orig_get_default = PangoCairo.FontMap.get_default

    def spy_get_default():
        font_threads.append(threading.current_thread())
        return orig_get_default()

    pending = []
    monkeypatch.setattr(PangoCairo.FontMap, "get_default", staticmethod(spy_get_default))
    monkeypatch.setattr(
        module, "run_in_background", lambda task, done: pending.append((task, done))
    )

    studio = CardStudioView()
    studio._on_first_map(studio)
    assert font_threads == [threading.main_thread()]
    assert len(pending) == 1
    assert len(studio._font_options) >= 1

    studio.run_dispose()
    assert studio._is_destroyed is True


def test_card_studio_qol_controls_and_library_artwork_filtering(
    sample_report: ModlistAnalyticsReport,
) -> None:
    """Verify show_username, text_shadow, reset colors, and Managed Library artwork options."""
    from gi.repository import Gdk

    studio = CardStudioView()
    studio.set_report(sample_report)

    # Active game exposes all 4 artwork sources
    assert len(studio._artwork_source_modes) == 4

    # Show username toggle hides entry row without clearing text
    studio.username_entry_row.set_text("ModderOne")
    assert studio.config.username == "ModderOne"
    studio.show_username_switch_row.set_active(False)
    assert studio.config.show_username is False
    assert studio.username_entry_row.get_visible() is False
    assert studio.config.username == "ModderOne"

    # Text shadow toggle mutates config
    studio.text_shadow_switch_row.set_active(True)
    assert studio.config.text_shadow is True

    # Reset colors row appears only on custom edit and hides again after reset
    assert studio._reset_colors_row.get_visible() is False
    studio._on_custom_accent_changed(Gdk.RGBA(red=0.9, green=0.1, blue=0.2, alpha=1.0))
    assert studio._reset_colors_row.get_visible() is True
    assert studio.config.theme.name.endswith(" (Custom)")
    studio._reset_colors_button.emit("clicked")
    assert not studio.config.theme.name.endswith(" (Custom)")
    assert studio._reset_colors_row.get_visible() is False

    # Managed Library omits game-specific artwork sources
    lib_report = replace(sample_report, game_domain="all_games", game_display_name="Mod Library")
    studio.set_report(lib_report)
    assert studio._artwork_source_modes == [3, 2]
    assert studio._artwork_source_index == 3

    studio.set_report(sample_report)
    assert studio.artwork_source_row.get_selected() == 0
    studio.artwork_source_row.set_selected(3)  # Explicit Colors Only choice
    studio.set_report(lib_report)
    studio.set_report(sample_report)
    assert studio.artwork_source_row.get_selected() == 3
    assert studio.get_active_cover_pixbuf() is None

    studio.run_dispose()


def test_markdown_summary_matches_card_studio_selection(
    mock_manager: MagicMock, sample_report: ModlistAnalyticsReport
) -> None:
    """Markdown summary reflects the active Card Studio config and selected stats."""
    pane = ModAnalyticsPane(MagicMock(), mock_manager)
    pane._current_report = sample_report
    pane.card_studio.set_report(sample_report)

    pane.card_studio.config.username = "PlayerX"
    pane.card_studio.config.show_username = True
    pane.card_studio.config.show_watermark = False
    pane.card_studio.config.selected_stat_keys = ["active_ratio", "keystone_mod"]

    md = pane._build_markdown_summary()
    assert "PlayerX's" in md
    assert "(Duna Mod Manager)" not in md
    assert "Core Mod" in md
    assert "Cosmetics" not in md

    pane.card_studio.config.show_username = False
    md_hidden = pane._build_markdown_summary()
    assert "PlayerX" not in md_hidden

    # Spec Sheet renders graph breakdowns as nested lists
    pane.card_studio.config.layout_mode = CardLayoutMode.SPEC_SHEET
    md_spec = pane._build_markdown_summary()
    assert "* **Categories:**\n  * Core Frameworks" in md_spec
    assert "* **Mod Sources:**\n  * Nexus Mods" in md_spec

    pane._on_destroy()
    pane.run_dispose()


def test_card_studio_zoom_steps_scale_monotonically_against_viewport(
    sample_report: ModlistAnalyticsReport,
) -> None:
    """Every zoom step from 50% to 250% strictly changes preview canvas dimensions."""
    studio = CardStudioView()
    studio.set_report(sample_report)

    with (
        patch.object(studio.preview_scrolled, "get_width", return_value=560),
        patch.object(studio.preview_scrolled, "get_height", return_value=780),
    ):
        studio.reset_zoom()
        w_100 = studio.preview_canvas.get_content_width()
        h_100 = studio.preview_canvas.get_content_height()
        # 100% fits cleanly within the available preview viewport
        assert w_100 <= 560
        assert h_100 <= 780

        # Step down to 50%, then walk all the way up to 250%
        studio.zoom_out()
        studio.zoom_out()
        assert studio._zoom_level == 0.5
        assert studio.btn_zoom_out.get_sensitive() is False

        sizes: list[tuple[int, int]] = [
            (
                studio.preview_canvas.get_content_width(),
                studio.preview_canvas.get_content_height(),
            )
        ]
        while studio._zoom_level < 2.5:
            studio.zoom_in()
            sizes.append(
                (
                    studio.preview_canvas.get_content_width(),
                    studio.preview_canvas.get_content_height(),
                )
            )

        assert studio._zoom_level == 2.5
        assert studio.btn_zoom_in.get_sensitive() is False
        assert len(sizes) == 9  # 50%, 75%, 100%, 125%, 150%, 175%, 200%, 225%, 250%
        for (prev_w, prev_h), (cur_w, cur_h) in zip(sizes, sizes[1:], strict=False):
            assert cur_w > prev_w
            assert cur_h > prev_h

    studio._on_destroy()
    studio.run_dispose()


def test_card_studio_drag_pan_cursor_and_live_coalesced_rendering(
    sample_report: ModlistAnalyticsReport,
) -> None:
    """Dragging artwork uses grab/grabbing cursors, 1:1 zoom scaling, and live coalesced renders."""
    from gi.repository import GLib  # type: ignore

    studio = CardStudioView()
    studio.set_report(sample_report)
    # Clear any pending timer from set_report
    if studio._debounce_timer_id > 0:
        GLib.source_remove(studio._debounce_timer_id)
        studio._debounce_timer_id = 0

    # Hover cursor is grab when artwork is active, None in minimalist mode
    cursor = studio.preview_canvas.get_cursor()
    assert cursor is not None
    assert cursor.get_name() == "grab"

    mock_gesture = MagicMock()
    scheduled_callbacks: list[object] = []

    def _fake_timeout(_ms: int, cb: object) -> int:
        scheduled_callbacks.append(cb)
        return len(scheduled_callbacks)

    with (
        patch.object(GLib, "timeout_add", side_effect=_fake_timeout),
        patch.object(GLib, "source_remove") as mock_remove,
    ):
        studio._on_drag_begin(mock_gesture, 50.0, 50.0)
        drag_cursor = studio.preview_canvas.get_cursor()
        assert drag_cursor is not None
        assert drag_cursor.get_name() == "grabbing"

        # Rapid drag updates coalesce into one pending frame without cancelling/starving it
        studio._on_drag_update(mock_gesture, 10.0, 5.0)
        studio._on_drag_update(mock_gesture, 20.0, 10.0)
        assert len(scheduled_callbacks) == 1
        mock_remove.assert_not_called()

        studio._on_drag_end(mock_gesture, 20.0, 10.0)
        end_cursor = studio.preview_canvas.get_cursor()
        assert end_cursor is not None
        assert end_cursor.get_name() == "grab"

    # At 200% zoom, displayed canvas is twice as wide so drag delta maps 1:1 to fewer canvas pixels
    studio._debounce_timer_id = 0
    studio.config.artwork_offset_x = 0.0
    studio.config.artwork_offset_y = 0.0
    studio._zoom_level = 2.0
    studio._apply_zoom()
    with patch.object(studio, "queue_render"):
        studio._on_drag_begin(mock_gesture, 0.0, 0.0)
        studio._on_drag_update(mock_gesture, 15.0, 10.0)
    assert studio.config.artwork_offset_x == 15.0
    assert studio.config.artwork_offset_y == 10.0

    # Minimalist mode clears the grab cursor
    studio.artwork_source_row.set_selected(3)
    assert studio.preview_canvas.get_cursor() is None

    studio._on_destroy()
    studio.run_dispose()


def test_tech_analytics_paired_charts_adapt_to_viewport_width(
    sample_report: ModlistAnalyticsReport,
) -> None:
    """Paired donut and histogram rows sit side-by-side when wide and stack when narrow."""
    from gi.repository import Gtk  # type: ignore

    tech = TechAnalyticsView()
    tech.set_report(sample_report)

    with patch.object(tech, "get_width", return_value=960):
        tech._on_viewport_width_changed()
    assert tech._donut_pair_box.get_orientation() == Gtk.Orientation.HORIZONTAL
    assert tech._histogram_pair_box.get_orientation() == Gtk.Orientation.HORIZONTAL

    with patch.object(tech, "get_width", return_value=640):
        tech._on_viewport_width_changed()
    assert tech._donut_pair_box.get_orientation() == Gtk.Orientation.VERTICAL
    assert tech._histogram_pair_box.get_orientation() == Gtk.Orientation.VERTICAL

    tech._on_destroy()
    tech.run_dispose()


def test_tech_analytics_library_limit_selector_updates_scope_and_height(
    sample_report: ModlistAnalyticsReport,
) -> None:
    """Multi-Game Library Comparison limit selector controls visible games and canvas height."""
    from dunamodmanager.core.analytics.models import GameSummaryMetric

    summaries = [
        GameSummaryMetric(
            f"game_{i}",
            f"Test Game {i}",
            max(0, 100 - i * 10),
            max(0, 90 - i * 10),
            10 if i < 10 else 0,
            1024 * 1024 * (i + 1),
            512 * 1024 * (i + 1),
            1536 * 1024 * (i + 1),
            100,
        )
        for i in range(12)
    ]
    report = replace(sample_report, game_domain="all_games", library_summaries=summaries)

    tech = TechAnalyticsView()
    tech.set_report(report)
    assert tech._max_library_games == 5
    h_5 = tech._get_library_chart_height()

    tech.dropdown_library_limit.set_selected(1)  # Top 10
    assert tech._max_library_games == 10
    h_10 = tech._get_library_chart_height()
    assert h_10 > h_5

    tech.dropdown_library_limit.set_selected(2)  # All Games
    assert tech._max_library_games is None
    h_all = tech._get_library_chart_height()
    assert h_all > h_10

    tech._on_destroy()
    tech.run_dispose()


def test_tech_analytics_appearance_and_export_controls(
    sample_report: ModlistAnalyticsReport, tmp_path
) -> None:
    """Technical Analytics appearance/export controls mutate config, heights, and exports."""
    from dunamodmanager.gui.drawing.chart_renderers import (
        render_file_histogram,
        render_framed_chart_to_surface,
        render_framed_chart_to_svg,
    )

    tech = TechAnalyticsView()
    tech.set_report(sample_report)

    # Defaults: title + subtitle + watermark active
    assert tech.chart_config.show_title is True
    assert tech.chart_title_size_row.get_visible() is True
    assert tech.chart_title_font_row.get_visible() is True
    assert tech.show_context_subtitle_row.get_visible() is True
    h_with_chrome = tech._chart_chrome_total_height()
    assert h_with_chrome > 0

    # Disabling chart title hides title-specific rows and reduces chrome height
    tech.show_chart_title_row.set_active(False)
    assert tech.chart_config.show_title is False
    assert tech.chart_title_size_row.get_visible() is False
    assert tech.chart_title_font_row.get_visible() is False
    assert tech.show_context_subtitle_row.get_visible() is False
    h_no_title = tech._chart_chrome_total_height()
    assert h_no_title < h_with_chrome

    # Re-enable title and test size/username/watermark/export format/scale/transparency
    tech.show_chart_title_row.set_active(True)
    tech.chart_title_size_row.set_selected(2)
    assert tech.chart_config.title_size == "large"

    tech.chart_username_row.set_text("ModderTwo")
    assert tech.chart_config.username == "ModderTwo"
    tech.chart_show_username_row.set_active(False)
    assert tech.chart_username_row.get_visible() is False
    tech.chart_watermark_row.set_active(False)
    assert tech.chart_config.show_watermark is False

    # Export format switches scale row visibility
    assert tech.chart_export_scale_row.get_visible() is True
    tech.chart_export_format_row.set_selected(1)
    assert tech.chart_config.export_format == "svg"
    assert tech.chart_export_scale_row.get_visible() is False
    tech.chart_export_format_row.set_selected(0)
    assert tech.chart_config.export_format == "png"
    assert tech.chart_export_scale_row.get_visible() is True

    tech.chart_export_scale_row.set_selected(1)
    assert tech.chart_config.export_scale == 2
    tech.chart_transparent_bg_row.set_active(True)
    assert tech.chart_config.transparent_background is True

    # Verify 2x surface dimensions, transparent corner pixel, and SVG file output
    draw_fn = lambda c, w, h: render_file_histogram(c, w, h, sample_report.file_bins, tech.theme)  # noqa: E731
    surf = render_framed_chart_to_surface(
        draw_fn,
        tech.theme,
        tech.chart_config,
        400,
        200,
        title="Complexity",
        subtitle=tech._chart_context_subtitle(),
    )
    assert surf.get_width() == 800
    assert surf.get_height() == 400
    # Top-left corner pixel has 0 alpha when transparent_background=True
    data = bytes(surf.get_data())
    assert data[3] == 0

    svg_path = tmp_path / "chart.svg"
    render_framed_chart_to_svg(
        svg_path,
        draw_fn,
        tech.theme,
        tech.chart_config,
        400,
        200,
        title="Complexity",
        subtitle=tech._chart_context_subtitle(),
    )
    assert svg_path.exists()
    assert svg_path.stat().st_size > 100

    tech._on_destroy()
    tech.run_dispose()


def test_card_studio_export_format_and_2x_scale(
    sample_report: ModlistAnalyticsReport, tmp_path
) -> None:
    """Card Studio export format & scale controls update config and produce 2x PNG output."""
    from dunamodmanager.gui.drawing.card_renderer import CardRenderer

    studio = CardStudioView()
    studio.set_report(sample_report)

    assert studio.config.export_format == "png"
    assert studio.config.export_scale == 1
    assert studio.export_scale_row.get_visible() is True

    studio.export_format_row.set_selected(1)
    assert studio.config.export_format == "svg"
    assert studio.export_scale_row.get_visible() is False

    studio.export_format_row.set_selected(0)
    studio.export_scale_row.set_selected(1)
    assert studio.config.export_format == "png"
    assert studio.config.export_scale == 2

    surf_2x = CardRenderer.render_to_surface(
        sample_report, studio.config, scale=studio.config.export_scale
    )
    assert surf_2x.get_width() == 2400
    assert surf_2x.get_height() == 1350

    out_png = tmp_path / "card_2x.png"
    assert CardRenderer.render_to_png(out_png, sample_report, studio.config) is True
    assert out_png.exists() and out_png.stat().st_size > 0

    studio._on_destroy()
    studio.run_dispose()


def test_analytics_theme_selection_keeps_artwork_palette_while_reextracting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching artwork keeps the previous derived palette until re-extraction settles."""
    from gi.repository import GdkPixbuf

    from dunamodmanager.gui.views.analytics import theme_selection as module
    from dunamodmanager.gui.views.analytics.theme_selection import AnalyticsThemeSelection

    pending = []
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, done, fail: pending.append((task, done, fail)),
    )

    cover_a = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
    cover_a.fill(0xCC2244FF)
    cover_b = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
    cover_b.fill(0x2288CCFF)
    cover_c = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, 8, 8)
    cover_c.fill(0x33AA44FF)

    selection = AnalyticsThemeSelection()
    try:
        system = selection.palette
        selection.select(1)  # Artwork Derived
        selection.set_artwork(cover_a)
        extract_a, done_a, _ = pending.pop()
        done_a(extract_a())
        palette_a = selection.palette
        assert palette_a.name == "Artwork Derived"
        assert palette_a != system

        # Switching to cover_b retains palette_a while extraction is in flight.
        selection.set_artwork(cover_b)
        assert len(pending) == 1
        assert selection.palette == palette_a
        assert not selection.uses_system_palette

        extract_b, done_b, _ = pending.pop()
        done_b(extract_b())
        palette_b = selection.palette
        assert palette_b.name == "Artwork Derived"
        assert palette_b != palette_a

        # Stale completion from an older cover is ignored; None result falls back to system.
        selection.set_artwork(cover_c)
        _, done_c, fail_c = pending.pop()
        done_a(palette_a)
        assert selection.palette == palette_b
        done_c(None)
        assert selection.palette == system
        assert selection.uses_system_palette

        # Extraction failure also falls back cleanly to system palette.
        selection.set_artwork(cover_a)
        extract_a2, done_a2, _ = pending.pop()
        done_a2(extract_a2())
        assert selection.palette == palette_a
        selection.set_artwork(cover_c)
        _, _, fail_c2 = pending.pop()
        fail_c2(ValueError("extraction failed"))
        assert selection.palette == system
        assert selection.uses_system_palette
    finally:
        selection.close()


def test_card_studio_defers_initial_render_until_cover_resolves_or_fails(
    sample_report: ModlistAnalyticsReport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CardStudioView avoids painting the no-artwork fallback while initial cover loads."""
    from gi.repository import GdkPixbuf, GLib

    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.views.analytics import card_studio_view as module

    pending = []
    rendered_covers: list[object] = []
    fallback_timers: list[tuple[int, object]] = []
    removed_timers: list[int] = []

    monkeypatch.setattr(
        module.plugin_registry,
        "get_plugin",
        lambda domain: BaseGamePlugin(game_id=domain, domain_name=domain, display_name="Test Game"),
    )
    monkeypatch.setattr(
        module,
        "run_in_background",
        lambda task, done, fail: pending.append((task, done, fail)),
    )

    orig_render = module.CardRenderer.render_to_surface

    def spy_render(report, config, cover=None, **kwargs):
        rendered_covers.append(cover)
        return orig_render(report, config, cover, **kwargs)

    monkeypatch.setattr(module.CardRenderer, "render_to_surface", staticmethod(spy_render))

    orig_timeout_add = GLib.timeout_add
    orig_source_remove = GLib.source_remove

    def fake_timeout_add(interval: int, callback, *args):
        if interval == 300:
            timer_id = 9000 + len(fallback_timers) + 1
            fallback_timers.append((timer_id, callback))
            return timer_id
        return orig_timeout_add(interval, callback, *args)

    def fake_source_remove(timer_id: int) -> bool:
        if timer_id >= 9000:
            removed_timers.append(timer_id)
            return True
        return orig_source_remove(timer_id)

    monkeypatch.setattr(GLib, "timeout_add", fake_timeout_add)
    monkeypatch.setattr(GLib, "source_remove", fake_source_remove)

    cover = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 640, 360)
    cover.fill(0x224466FF)

    studio = CardStudioView()
    try:
        studio.set_report(replace(sample_report, game_domain="first_game"))
        assert len(pending) == 1
        assert len(fallback_timers) == 1

        # Triggering a render while cover load is pending must not paint the no-artwork fallback.
        studio._render_preview_now()
        assert rendered_covers == []

        # Completing the cover load cancels the fallback timer and paints with artwork.
        _, done, _ = pending.pop()
        done(cover)
        assert fallback_timers[0][0] in removed_timers
        studio._render_preview_now()
        assert rendered_covers == [cover]

        # When cover loading fails for a newly selected game, fallback renders once failure settles.
        studio.set_report(replace(sample_report, game_domain="second_game"))
        studio._render_preview_now()
        assert rendered_covers == [cover]
        _, _, failed = pending.pop()
        failed(OSError("cover missing"))
        assert fallback_timers[1][0] in removed_timers
        studio._render_preview_now()
        assert rendered_covers == [cover, None]

        # If cover loading stalls past the fallback timeout, fallback renders cleanly.
        studio.set_report(replace(sample_report, game_domain="third_game"))
        assert len(fallback_timers) == 3
        studio._render_preview_now()
        assert rendered_covers == [cover, None]
        assert fallback_timers[2][1]() is False
        studio._render_preview_now()
        assert rendered_covers == [cover, None, None]

        # Switching to Minimalist while loading cancels the fallback timer and renders immediately;
        # switching back to Library Banner while still loading re-arms it, and destroy cancels it.
        studio.set_report(replace(sample_report, game_domain="fourth_game"))
        assert len(fallback_timers) == 4
        studio.artwork_source_row.set_selected(3)  # Minimalist
        assert fallback_timers[3][0] in removed_timers
        studio._render_preview_now()
        assert rendered_covers == [cover, None, None, None]

        studio.artwork_source_row.set_selected(0)  # Library Banner (still loading)
        assert len(fallback_timers) == 5
        studio._on_destroy()
        assert fallback_timers[4][0] in removed_timers
    finally:
        studio._on_destroy()
        studio.run_dispose()
