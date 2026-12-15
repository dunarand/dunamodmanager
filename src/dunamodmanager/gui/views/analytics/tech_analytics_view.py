"""Technical Analytics interactive presentation view hosting native Cairo charts."""

from __future__ import annotations

import logging
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # type: ignore

from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.analytics.models import (
    CardTheme,
    ChartExportConfig,
    HistogramBin,
    LeaderboardEntry,
    ModlistAnalyticsReport,
)
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.drawing.chart_renderers import (
    compute_chart_chrome_heights,
    copy_cairo_surface_to_clipboard,
    paint_chart_card_background,
    render_category_proportions,
    render_file_histogram,
    render_file_type_donut,
    render_framed_chart,
    render_framed_chart_to_surface,
    render_framed_chart_to_svg,
    render_mod_source_composition,
    render_multi_game_library_comparison,
    render_release_timeline_histogram,
    render_storage_allocation_bar,
)
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape
from dunamodmanager.gui.views.analytics.card_studio_view import CardStudioView
from dunamodmanager.gui.views.analytics.theme_selection import AnalyticsThemeSelection

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)
ChartDraw = Callable[[cairo.Context, float, float], None]


class TechAnalyticsView(Gtk.ScrolledWindow):
    """Vertically scrolling view of technical Cairo performance and loadout charts."""

    def __init__(
        self, *, theme_selection: AnalyticsThemeSelection | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.report: ModlistAnalyticsReport | None = None

        # Interactive chart parameters
        self._max_categories: int | None = 8
        self._max_library_games: int | None = 5
        self._target_bins: int | None = None
        self.chart_config: ChartExportConfig = ChartExportConfig()
        self._defaults_requested: bool = False
        self._is_updating_controls: bool = False
        self._font_options: list[tuple[str, str]] = [
            ("Sans", translate("ui.analytics.typography.system_default"))
        ]

        self._owns_theme_selection = theme_selection is None
        self._theme_selection = theme_selection or AnalyticsThemeSelection()
        self.theme = replace(
            self._theme_selection.palette, font_family=self.chart_config.body_font_family
        )

        self._cleaned_up = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._paired_chart_boxes: list[Gtk.Box] = []
        self._connect_signal(self, "map", self._on_first_map)
        self._connect_signal(self, "destroy", self._on_destroy)

        self._build_ui()
        self._connect_signal(self._theme_selection, "changed", self._on_palette_changed)
        hadj = self.get_hadjustment()
        if hadj is not None:
            self._connect_signal(hadj, "notify::page-size", self._on_viewport_width_changed)

    def _on_first_map(self, _widget: Gtk.Widget) -> None:
        """Populate system font pickers and default Nexus username on first map."""
        if self._defaults_requested or self._cleaned_up:
            return
        self._defaults_requested = True

        options = CardStudioView._build_font_options()
        self._font_options = options
        labels = [label for _, label in options]
        self._is_updating_controls = True
        try:
            self.chart_title_font_row.set_model(Gtk.StringList.new(labels))
            title_idx = next(
                (
                    i
                    for i, (name, _) in enumerate(options)
                    if name == self.chart_config.title_font_family
                ),
                0,
            )
            self.chart_title_font_row.set_selected(title_idx)

            self.chart_body_font_row.set_model(Gtk.StringList.new(labels))
            body_idx = next(
                (
                    i
                    for i, (name, _) in enumerate(options)
                    if name == self.chart_config.body_font_family
                ),
                0,
            )
            self.chart_body_font_row.set_selected(body_idx)
        finally:
            self._is_updating_controls = False

        def _loaded_username(username: str) -> None:
            if self._cleaned_up or not username:
                return
            if not self.chart_config.username and not self.chart_username_row.get_text():
                self.chart_config.username = username
                self._is_updating_controls = True
                try:
                    self.chart_username_row.set_text(username)
                finally:
                    self._is_updating_controls = False
                self._update_all_chart_heights()
                self._queue_redraw_all()

        run_in_background(CardStudioView._resolve_default_nexus_username, _loaded_username)

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _on_viewport_width_changed(self, *_args: Any) -> None:
        """Switch paired compact chart rows between 2-column and stacked layouts."""
        if self._cleaned_up:
            return
        width = self.get_width()
        if width <= 0:
            return
        orientation = Gtk.Orientation.HORIZONTAL if width >= 780 else Gtk.Orientation.VERTICAL
        for box in self._paired_chart_boxes:
            if box.get_orientation() != orientation:
                box.set_orientation(orientation)
                box.set_homogeneous(orientation == Gtk.Orientation.HORIZONTAL)

    def _create_paired_chart_row(self, left_section: Gtk.Box, right_section: Gtk.Box) -> Gtk.Box:
        """Place two compact chart sections side-by-side with aligned headers."""
        pair_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=20)
        pair_box.set_homogeneous(True)
        pair_box.set_hexpand(True)

        header_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.VERTICAL)
        for section in (left_section, right_section):
            section.set_hexpand(True)
            header = section.get_first_child()
            if header is not None:
                header_group.add_widget(header)
            pair_box.append(section)

        self._paired_chart_boxes.append(pair_box)
        return pair_box

    def _build_ui(self) -> None:
        clamp = Adw.Clamp()
        clamp.set_maximum_size(1000)
        clamp.set_tightening_threshold(800)
        self.set_child(clamp)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        content_box.set_margin_top(20)
        content_box.set_margin_bottom(30)
        content_box.set_margin_start(16)
        content_box.set_margin_end(16)
        clamp.set_child(content_box)

        # ── 0. Global Chart Theme & Appearance Controls ───────────────────────
        theme_group = Adw.PreferencesGroup()
        self.theme_row = Adw.ActionRow()
        self.theme_row.set_title(safe_markup_escape(translate("ui.analytics.theme.title")))
        self.theme_row.set_subtitle(safe_markup_escape(translate("ui.analytics.theme.description")))
        self.theme_row.add_prefix(icons.create_symbolic_icon(icons.CHART_THEME))

        self.dropdown_theme = Gtk.DropDown(model=self._theme_selection.options)
        self.dropdown_theme.set_selected(self._theme_selection.selected)
        self.dropdown_theme.set_valign(Gtk.Align.CENTER)
        self._connect_signal(self.dropdown_theme, "notify::selected", self._on_theme_selected)
        self.theme_row.add_suffix(self.dropdown_theme)
        theme_group.add(self.theme_row)

        self.appearance_expander = Adw.ExpanderRow()
        self.appearance_expander.set_title(
            safe_markup_escape(translate("ui.analytics.tech.appearance_group"))
        )
        self.appearance_expander.set_subtitle(
            safe_markup_escape(translate("ui.analytics.tech.appearance_desc"))
        )
        self.appearance_expander.add_prefix(icons.create_symbolic_icon(icons.SETTINGS))
        self.appearance_expander.set_expanded(False)

        self.show_chart_title_row = Adw.SwitchRow()
        self.show_chart_title_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.show_chart_title"))
        )
        self.show_chart_title_row.set_active(self.chart_config.show_title)
        self._connect_signal(
            self.show_chart_title_row, "notify::active", self._on_show_chart_title_toggled
        )
        self.appearance_expander.add_row(self.show_chart_title_row)

        self.chart_title_size_row = Adw.ComboRow()
        self.chart_title_size_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.chart_title_size"))
        )
        self.chart_title_size_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.analytics.size_small"),
                    translate("ui.analytics.size_normal"),
                    translate("ui.analytics.size_large"),
                ]
            )
        )
        self.chart_title_size_row.set_selected(1)
        self._connect_signal(
            self.chart_title_size_row, "notify::selected", self._on_chart_title_size_selected
        )
        self.appearance_expander.add_row(self.chart_title_size_row)

        self.chart_title_font_row = Adw.ComboRow()
        self.chart_title_font_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.chart_title_font"))
        )
        self.chart_title_font_row.set_model(
            Gtk.StringList.new([label for _, label in self._font_options])
        )
        self._connect_signal(
            self.chart_title_font_row, "notify::selected", self._on_chart_title_font_selected
        )
        self.appearance_expander.add_row(self.chart_title_font_row)

        self.show_context_subtitle_row = Adw.SwitchRow()
        self.show_context_subtitle_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.show_context_subtitle"))
        )
        self.show_context_subtitle_row.set_active(self.chart_config.show_subtitle)
        self._connect_signal(
            self.show_context_subtitle_row, "notify::active", self._on_show_subtitle_toggled
        )
        self.appearance_expander.add_row(self.show_context_subtitle_row)

        self.chart_body_font_row = Adw.ComboRow()
        self.chart_body_font_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.chart_text_font"))
        )
        self.chart_body_font_row.set_model(
            Gtk.StringList.new([label for _, label in self._font_options])
        )
        self._connect_signal(
            self.chart_body_font_row, "notify::selected", self._on_chart_body_font_selected
        )
        self.appearance_expander.add_row(self.chart_body_font_row)

        self.chart_show_username_row = Adw.SwitchRow()
        self.chart_show_username_row.set_title(
            safe_markup_escape(translate("ui.analytics.show_username"))
        )
        self.chart_show_username_row.set_active(self.chart_config.show_username)
        self._connect_signal(
            self.chart_show_username_row, "notify::active", self._on_chart_show_username_toggled
        )
        self.appearance_expander.add_row(self.chart_show_username_row)

        self.chart_username_row = Adw.EntryRow()
        self.chart_username_row.set_title(
            safe_markup_escape(translate("ui.analytics.username_row"))
        )
        self._connect_signal(self.chart_username_row, "changed", self._on_chart_username_changed)
        self.appearance_expander.add_row(self.chart_username_row)

        self.chart_watermark_row = Adw.SwitchRow()
        self.chart_watermark_row.set_title(
            safe_markup_escape(translate("ui.analytics.show_watermark"))
        )
        self.chart_watermark_row.set_active(self.chart_config.show_watermark)
        self._connect_signal(
            self.chart_watermark_row, "notify::active", self._on_chart_watermark_toggled
        )
        self.appearance_expander.add_row(self.chart_watermark_row)

        self.chart_export_format_row = Adw.ComboRow()
        self.chart_export_format_row.set_title(
            safe_markup_escape(translate("ui.analytics.export.format_row"))
        )
        self.chart_export_format_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.analytics.export.format_png"),
                    translate("ui.analytics.export.format_svg"),
                ]
            )
        )
        self.chart_export_format_row.set_selected(0)
        self._connect_signal(
            self.chart_export_format_row, "notify::selected", self._on_chart_export_format_selected
        )
        self.appearance_expander.add_row(self.chart_export_format_row)

        self.chart_export_scale_row = Adw.ComboRow()
        self.chart_export_scale_row.set_title(
            safe_markup_escape(translate("ui.analytics.export.scale_row"))
        )
        self.chart_export_scale_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.analytics.export.scale_1x"),
                    translate("ui.analytics.export.scale_2x"),
                ]
            )
        )
        self.chart_export_scale_row.set_selected(1 if self.chart_config.export_scale == 2 else 0)
        self._connect_signal(
            self.chart_export_scale_row, "notify::selected", self._on_chart_export_scale_selected
        )
        self.appearance_expander.add_row(self.chart_export_scale_row)

        self.chart_transparent_bg_row = Adw.SwitchRow()
        self.chart_transparent_bg_row.set_title(
            safe_markup_escape(translate("ui.analytics.tech.transparent_bg_export"))
        )
        self.chart_transparent_bg_row.set_active(self.chart_config.transparent_background)
        self._connect_signal(
            self.chart_transparent_bg_row, "notify::active", self._on_chart_transparent_bg_toggled
        )
        self.appearance_expander.add_row(self.chart_transparent_bg_row)

        theme_group.add(self.appearance_expander)
        content_box.append(theme_group)

        # ── 1. Category Proportions Card ──────────────────────────────────────
        cat_limit_labels = [
            translate("ui.analytics.tech.scope_format", count=5),
            translate("ui.analytics.tech.scope_format", count=8),
            translate("ui.analytics.tech.scope_format", count=12),
            translate("ui.analytics.tech.scope_all"),
        ]
        self._cat_limit_values: list[int | None] = [5, 8, 12, None]
        self.dropdown_cat_limit = Gtk.DropDown.new_from_strings(cat_limit_labels)
        self.dropdown_cat_limit.set_selected(1)  # Default: Top 8
        self.dropdown_cat_limit.set_tooltip_text(translate("ui.analytics.tech.scope_tooltip"))
        self._connect_signal(
            self.dropdown_cat_limit, "notify::selected", self._on_cat_limit_changed
        )

        self.btn_copy_cat, self.btn_save_cat, cat_actions = self._create_chart_header_actions(
            lambda report, theme: partial(
                render_category_proportions,
                categories=report.categories,
                theme=theme,
                max_categories=self._max_categories,
            ),
            "chart_categories.png",
            chart_title=translate("ui.analytics.tech.categories_title"),
            default_w=900,
            default_h=self._get_cat_chart_height,
            extra_widget=self.dropdown_cat_limit,
        )
        cat_section, cat_group, _ = icons.create_icon_preferences_section(
            icons.TAG,
            translate("ui.analytics.tech.categories_title"),
            description=translate("ui.analytics.tech.categories_desc"),
            header_suffix=cat_actions,
        )

        self.cat_area = Gtk.DrawingArea()
        self.cat_area.set_size_request(-1, 300)
        self.cat_area.set_draw_func(self._draw_categories)

        cat_bin = Adw.Bin()
        cat_bin.add_css_class("card")
        cat_bin.set_child(self.cat_area)
        cat_group.add(cat_bin)
        content_box.append(cat_section)

        # ── 2. Paired Donut Charts (Mod Sources + Deployed File Types) ────────
        self.btn_copy_source, self.btn_save_source, source_actions = (
            self._create_chart_header_actions(
                lambda report, theme: partial(
                    render_mod_source_composition, sources=report.source_composition, theme=theme
                ),
                "chart_mod_sources.png",
                chart_title=translate("ui.analytics.tech.source_composition_title"),
                default_w=560,
                default_h=230,
            )
        )
        source_comp_section, self.source_comp_group, _ = icons.create_icon_preferences_section(
            icons.GLOBE,
            translate("ui.analytics.tech.source_composition_title"),
            description=translate("ui.analytics.tech.source_composition_desc"),
            header_suffix=source_actions,
        )

        self.source_comp_area = Gtk.DrawingArea()
        self.source_comp_area.set_size_request(-1, 230)
        self.source_comp_area.set_draw_func(self._draw_source_composition)

        source_comp_bin = Adw.Bin()
        source_comp_bin.add_css_class("card")
        source_comp_bin.set_child(self.source_comp_area)
        self.source_comp_group.add(source_comp_bin)

        self.btn_copy_file_type, self.btn_save_file_type, file_type_actions = (
            self._create_chart_header_actions(
                lambda report, theme: partial(
                    render_file_type_donut, file_types=report.file_types, theme=theme
                ),
                "chart_file_types.png",
                chart_title=translate("ui.analytics.tech.file_type_title"),
                default_w=560,
                default_h=230,
            )
        )
        file_type_section, self.file_type_group, _ = icons.create_icon_preferences_section(
            icons.FILE_TYPES,
            translate("ui.analytics.tech.file_type_title"),
            description=translate("ui.analytics.tech.file_type_desc"),
            header_suffix=file_type_actions,
        )

        self.file_type_area = Gtk.DrawingArea()
        self.file_type_area.set_size_request(-1, 230)
        self.file_type_area.set_draw_func(self._draw_file_type_donut)

        file_type_bin = Adw.Bin()
        file_type_bin.add_css_class("card")
        file_type_bin.set_child(self.file_type_area)
        self.file_type_group.add(file_type_bin)

        self._donut_pair_box = self._create_paired_chart_row(source_comp_section, file_type_section)
        content_box.append(self._donut_pair_box)

        # ── 3. Paired Histograms (Complexity + Release Timeline) ──────────────
        hist_bin_labels = [
            translate("ui.analytics.tech.bins_adaptive"),
            translate("ui.analytics.tech.bins_format", count=4),
            translate("ui.analytics.tech.bins_format", count=6),
            translate("ui.analytics.tech.bins_format", count=8),
        ]
        self._hist_bin_values: list[int | None] = [None, 4, 6, 8]
        self.dropdown_hist_bins = Gtk.DropDown.new_from_strings(hist_bin_labels)
        self.dropdown_hist_bins.set_selected(0)  # Default: Adaptive
        self.dropdown_hist_bins.set_tooltip_text(translate("ui.analytics.tech.bins_tooltip"))
        self._connect_signal(
            self.dropdown_hist_bins, "notify::selected", self._on_hist_bins_changed
        )

        self.btn_copy_hist, self.btn_save_hist, hist_actions = self._create_chart_header_actions(
            lambda report, theme: partial(
                TechAnalyticsView._render_histogram_chart,
                report=report,
                theme=theme,
                target_bins=self._target_bins,
            ),
            "chart_complexity.png",
            chart_title=translate("ui.analytics.tech.complexity_title"),
            default_w=580,
            default_h=220,
            extra_widget=self.dropdown_hist_bins,
        )
        hist_section, hist_group, _ = icons.create_icon_preferences_section(
            icons.HISTOGRAM,
            translate("ui.analytics.tech.complexity_title"),
            description=translate("ui.analytics.tech.complexity_desc"),
            header_suffix=hist_actions,
        )

        self.hist_area = Gtk.DrawingArea()
        self.hist_area.set_size_request(-1, 220)
        self.hist_area.set_draw_func(self._draw_histogram)

        hist_bin = Adw.Bin()
        hist_bin.add_css_class("card")
        hist_bin.set_child(self.hist_area)
        hist_group.add(hist_bin)

        self.btn_copy_timeline, self.btn_save_timeline, timeline_actions = (
            self._create_chart_header_actions(
                lambda report, theme: partial(
                    render_release_timeline_histogram, bins=report.timeline_bins, theme=theme
                ),
                "chart_timeline.png",
                chart_title=translate("ui.analytics.tech.timeline_title"),
                default_w=580,
                default_h=220,
            )
        )
        timeline_section, self.timeline_group, _ = icons.create_icon_preferences_section(
            icons.DOWNLOAD_HISTORY,
            translate("ui.analytics.tech.timeline_title"),
            description=translate("ui.analytics.tech.timeline_desc"),
            header_suffix=timeline_actions,
        )

        self.timeline_area = Gtk.DrawingArea()
        self.timeline_area.set_size_request(-1, 220)
        self.timeline_area.set_draw_func(self._draw_timeline)

        timeline_bin = Adw.Bin()
        timeline_bin.add_css_class("card")
        timeline_bin.set_child(self.timeline_area)
        self.timeline_group.add(timeline_bin)

        self._histogram_pair_box = self._create_paired_chart_row(hist_section, timeline_section)
        content_box.append(self._histogram_pair_box)

        # ── 4. Storage Allocation Footprint ───────────────────────────────────
        self.btn_copy_storage, self.btn_save_storage, storage_actions = (
            self._create_chart_header_actions(
                lambda report, theme: partial(
                    render_storage_allocation_bar, storage=report.storage, theme=theme
                ),
                "chart_storage.png",
                chart_title=translate("ui.analytics.tech.storage_title"),
                default_w=900,
                default_h=84,
            )
        )
        storage_section, storage_group, _ = icons.create_icon_preferences_section(
            icons.STORAGE_DRIVE,
            translate("ui.analytics.tech.storage_title"),
            description=translate("ui.analytics.tech.storage_desc"),
            header_suffix=storage_actions,
        )

        self.storage_area = Gtk.DrawingArea()
        self.storage_area.set_size_request(-1, 78)
        self.storage_area.set_draw_func(self._draw_storage)

        storage_bin = Adw.Bin()
        storage_bin.add_css_class("card")
        storage_bin.set_child(self.storage_area)
        storage_group.add(storage_bin)
        content_box.append(storage_section)

        # ── 5. Multi-Game Library Comparison ──────────────────────────────────
        library_limit_labels = [
            translate("ui.analytics.tech.scope_format", count=5),
            translate("ui.analytics.tech.scope_format", count=10),
            translate("ui.analytics.tech.library_scope_all"),
        ]
        self._library_limit_values: list[int | None] = [5, 10, None]
        self.dropdown_library_limit = Gtk.DropDown.new_from_strings(library_limit_labels)
        self.dropdown_library_limit.set_selected(0)  # Default: Top 5
        self.dropdown_library_limit.set_tooltip_text(
            translate("ui.analytics.tech.library_scope_tooltip")
        )
        self._connect_signal(
            self.dropdown_library_limit, "notify::selected", self._on_library_limit_changed
        )

        self.btn_copy_library, self.btn_save_library, library_actions = (
            self._create_chart_header_actions(
                lambda report, theme: partial(
                    render_multi_game_library_comparison,
                    summaries=report.library_summaries,
                    theme=theme,
                    max_games=self._max_library_games,
                ),
                "chart_library_comparison.png",
                chart_title=translate("ui.analytics.tech.library_title"),
                default_w=900,
                default_h=self._get_library_chart_height,
                extra_widget=self.dropdown_library_limit,
            )
        )
        self._library_section, self.library_group, _ = icons.create_icon_preferences_section(
            icons.LIBRARY_COMPARISON,
            translate("ui.analytics.tech.library_title"),
            description=translate("ui.analytics.tech.library_desc"),
            header_suffix=library_actions,
        )

        self.library_area = Gtk.DrawingArea()
        self.library_area.set_size_request(-1, self._get_library_chart_height())
        self.library_area.set_draw_func(self._draw_library_comparison)

        library_bin = Adw.Bin()
        library_bin.add_css_class("card")
        library_bin.set_child(self.library_area)
        self.library_group.add(library_bin)
        content_box.append(self._library_section)

        # ── 8. Outlier Leaderboards (Top 10 Deep Metric Tables) ───────────────
        leaderboards_section, self.leaderboards_group, _ = icons.create_icon_preferences_section(
            icons.LEADERBOARD,
            translate("ui.analytics.leaderboard.section_title"),
            description=translate("ui.analytics.leaderboard.section_desc"),
        )

        # 8.a Disk Footprint Table Expander
        self.exp_disk, self.btn_copy_md_disk = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.disk_footprint_title"),
            translate("ui.analytics.leaderboard.disk_footprint_desc"),
            lambda: self.report.leaderboards.top_disk_footprint if self.report else [],
            icon_name=icons.STORAGE_DRIVE,
        )
        self.leaderboards_group.add(self.exp_disk)

        # 6.b Deployed File Count Table Expander
        self.exp_deployed, self.btn_copy_md_deployed = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.deployed_files_title"),
            translate("ui.analytics.leaderboard.deployed_files_desc"),
            lambda: self.report.leaderboards.top_deployed_files if self.report else [],
            icon_name=icons.STAGED,
        )
        self.leaderboards_group.add(self.exp_deployed)

        # 6.c Dependency Count (Out-Degree) Table Expander
        self.exp_deps, self.btn_copy_md_deps = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.dependencies_title"),
            translate("ui.analytics.leaderboard.dependencies_desc"),
            lambda: self.report.leaderboards.top_dependencies if self.report else [],
            icon_name=icons.DEPENDENCIES,
        )
        self.leaderboards_group.add(self.exp_deps)

        # 6.d Most Depended Upon (Keystones / In-Degree) Table Expander
        self.exp_depended, self.btn_copy_md_depended = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.depended_upon_title"),
            translate("ui.analytics.leaderboard.depended_upon_desc"),
            lambda: self.report.leaderboards.top_depended_upon if self.report else [],
            icon_name=icons.KEYSTONE_MOD,
        )
        self.leaderboards_group.add(self.exp_depended)

        # 6.e Top Mod Creators Table Expander
        self.exp_creators, self.btn_copy_md_creators = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.top_creators_title"),
            translate("ui.analytics.leaderboard.top_creators_desc"),
            lambda: self.report.leaderboards.top_creators if self.report else [],
            icon_name=icons.VIEW_PROFILE,
        )
        self.leaderboards_group.add(self.exp_creators)

        # 6.f Oldest / Veteran Mods Table Expander
        self.exp_oldest, self.btn_copy_md_oldest = self._create_leaderboard_expander(
            translate("ui.analytics.leaderboard.oldest_mods_title"),
            translate("ui.analytics.leaderboard.oldest_mods_desc"),
            lambda: self.report.leaderboards.oldest_mods if self.report else [],
            icon_name=icons.DOWNLOAD_HISTORY,
        )
        self.leaderboards_group.add(self.exp_oldest)

        content_box.append(leaderboards_section)
        self._sync_appearance_controls()
        self._update_all_chart_heights()

    def _create_leaderboard_expander(
        self,
        title: str,
        subtitle: str,
        entries_provider: Callable[[], list[LeaderboardEntry]],
        *,
        icon_name: str | None = None,
    ) -> tuple[Adw.ExpanderRow, Gtk.Button]:
        """Create collapsible Adw.ExpanderRow with a top-right [Copy Markdown Table] button."""
        expander = Adw.ExpanderRow()
        expander.set_title(safe_markup_escape(title))
        expander.set_subtitle(safe_markup_escape(subtitle))
        expander.set_expanded(False)
        if icon_name:
            expander.add_prefix(icons.create_symbolic_icon(icon_name))

        btn_copy = icons.create_symbolic_button(
            icons.COPY_MARKDOWN,
            css_classes=["flat"],
            tooltip_text=translate("ui.analytics.leaderboard.copy_markdown_tooltip"),
        )
        self._connect_signal(
            btn_copy,
            "clicked",
            lambda _: self._copy_leaderboard_to_clipboard(title, entries_provider()),
        )
        expander.add_suffix(btn_copy)
        return expander, btn_copy

    def _copy_leaderboard_to_clipboard(
        self,
        title: str,
        entries: list[LeaderboardEntry],
    ) -> None:
        """Format a single leaderboard table as clean GitHub markdown and copy to clipboard."""
        has_game = any(bool(e.game_name) for e in entries)
        if has_game:
            lines = [
                f"### {title}",
                "| Rank | Mod Name | Game | Value |",
                "| :---: | :--- | :--- | :--- |",
            ]
        else:
            lines = [
                f"### {title}",
                "| Rank | Mod Name | Value |",
                "| :---: | :--- | :--- |",
            ]
        if not entries:
            no_data = translate("ui.analytics.leaderboard.no_data")
            if has_game:
                lines.append(f"| - | *{no_data}* | - | - |")
            else:
                lines.append(f"| - | *{no_data}* | - |")
        else:
            for e in entries:
                clean_name = e.mod_name.replace("|", "/")
                if has_game:
                    clean_game = (e.game_name or "").replace("|", "/")
                    lines.append(
                        f"| {e.rank} | {clean_name} | {clean_game} | {e.formatted_value} |"
                    )
                else:
                    lines.append(f"| {e.rank} | {clean_name} | {e.formatted_value} |")

        md_text = "\n".join(lines) + "\n"
        display = Gdk.Display.get_default()
        if display:
            clipboard = display.get_clipboard()
            clipboard.set(md_text)
            logger.info("Copied leaderboard '%s' table to clipboard", title)

        self._show_toast(translate("ui.analytics.leaderboard.markdown_copied", title=title))

    def _show_toast(self, message: str) -> None:
        toast = make_plain_toast(message)
        cur = self.get_parent()
        while cur is not None:
            if isinstance(cur, Adw.ToastOverlay):
                cur.add_toast(toast)
                return
            cur = cur.get_parent()
        root = self.get_root()
        if root is not None and hasattr(root, "add_toast"):
            root.add_toast(toast)

    def _populate_leaderboard_rows(
        self,
        expander: Adw.ExpanderRow,
        entries: list[LeaderboardEntry],
    ) -> None:
        """Populate Adw.ExpanderRow with ranked child rows."""
        # Clear existing rows if any
        prev_rows: list[Adw.ActionRow] = getattr(expander, "_dmm_rows", [])
        for r in prev_rows:
            try:
                expander.remove(r)
            except Exception as e:
                logger.debug("Failed removing row from expander: %s", e)
        prev_rows.clear()

        if not entries:
            empty_row = Adw.ActionRow()
            empty_row.set_title(safe_markup_escape(translate("ui.analytics.leaderboard.no_data")))
            expander.add_row(empty_row)
            prev_rows.append(empty_row)
            expander._dmm_rows = prev_rows  # type: ignore[attr-defined]
            return

        for e in entries:
            row = Adw.ActionRow()
            # Monospace rank tag and mod name
            row.set_title(f"<b>#{int(e.rank)}</b>  {safe_markup_escape(e.mod_name)}")
            if e.game_name:
                row.set_subtitle(safe_markup_escape(e.game_name))

            val_label = Gtk.Label(label=e.formatted_value)
            val_label.add_css_class("dim-label")
            val_label.set_valign(Gtk.Align.CENTER)
            row.add_suffix(val_label)

            expander.add_row(row)
            prev_rows.append(row)

        expander._dmm_rows = prev_rows  # type: ignore[attr-defined]

    def _create_chart_header_actions(
        self,
        prepare_draw: Callable[[ModlistAnalyticsReport, CardTheme], ChartDraw],
        default_filename: str,
        *,
        chart_title: str = "",
        default_w: int = 800,
        default_h: int | Callable[[], int] = 300,
        extra_widget: Gtk.Widget | None = None,
    ) -> tuple[Gtk.Button, Gtk.Button, Gtk.Box]:
        """Create standard [Copy Plot] and [Save Image] header action buttons."""
        action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)

        if extra_widget is not None:
            action_box.append(extra_widget)

        def _get_total_h() -> int:
            base_h = default_h() if callable(default_h) else default_h
            return base_h + self._chart_chrome_total_height()

        def _copy(_btn: Gtk.Button) -> None:
            if self.report is not None:
                self._copy_plot_to_clipboard(
                    prepare_draw(self.report, self.theme),
                    default_w,
                    _get_total_h(),
                    title=chart_title,
                )

        def _save(_btn: Gtk.Button) -> None:
            if self._cleaned_up or self.report is None:
                return
            theme = replace(self.theme)
            config = replace(self.chart_config)
            subtitle = self._chart_context_subtitle()
            self._save_plot_image(
                prepare_draw(self.report, theme),
                theme,
                config,
                default_filename,
                default_w,
                _get_total_h(),
                title=chart_title,
                subtitle=subtitle,
            )

        btn_copy = icons.create_symbolic_button(
            icons.COPY,
            css_classes=["flat"],
            tooltip_text=translate("ui.analytics.tech.copy_plot_tooltip"),
        )
        self._connect_signal(btn_copy, "clicked", _copy)
        action_box.append(btn_copy)

        btn_save = icons.create_symbolic_button(
            icons.SAVE_IMAGE,
            css_classes=["flat"],
            tooltip_text=translate("ui.analytics.tech.save_plot_tooltip"),
        )
        self._connect_signal(btn_save, "clicked", _save)
        action_box.append(btn_save)

        return btn_copy, btn_save, action_box

    @staticmethod
    def _render_chart_to_surface(
        render_func: ChartDraw,
        theme: CardTheme,
        w: int,
        h: int,
        *,
        config: ChartExportConfig | None = None,
        title: str = "",
        subtitle: str = "",
    ) -> cairo.ImageSurface:
        """Render chart offscreen onto a 32-bit ARGB Cairo surface."""
        if config is None:
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
            ctx = cairo.Context(surface)
            paint_chart_card_background(ctx, float(w), float(h), theme)
            render_func(ctx, float(w), float(h))
            surface.flush()
            return surface
        return render_framed_chart_to_surface(
            render_func,
            theme,
            config,
            w,
            h,
            title=title,
            subtitle=subtitle,
        )

    def _copy_plot_to_clipboard(
        self,
        render_func: ChartDraw,
        w: int,
        h: int,
        *,
        title: str = "",
    ) -> None:
        """Render offscreen Cairo surface of chart and copy as texture to clipboard."""
        if not self.report:
            return
        surface = self._render_chart_to_surface(
            render_func,
            self.theme,
            w,
            h,
            config=self.chart_config,
            title=title,
            subtitle=self._chart_context_subtitle(),
        )
        copy_cairo_surface_to_clipboard(surface)

    def _save_plot_image(
        self,
        render_func: ChartDraw,
        theme: CardTheme,
        config: ChartExportConfig,
        default_filename: str,
        w: int,
        h: int,
        *,
        title: str = "",
        subtitle: str = "",
    ) -> None:
        """Open native Gtk.FileDialog to export chart as PNG raster or SVG vector."""
        root_win = self.get_root()
        parent_win = root_win if isinstance(root_win, Gtk.Window) else None

        png_filter = Gtk.FileFilter()
        png_filter.set_name(translate("ui.analytics.export.png_filter"))
        png_filter.add_mime_type("image/png")
        png_filter.add_pattern("*.png")

        svg_filter = Gtk.FileFilter()
        svg_filter.set_name(translate("ui.analytics.export.svg_filter"))
        svg_filter.add_mime_type("image/svg+xml")
        svg_filter.add_pattern("*.svg")

        prefer_svg = config.export_format == "svg"
        filters = Gio.ListStore.new(Gtk.FileFilter)
        if prefer_svg:
            filters.append(svg_filter)
            filters.append(png_filter)
        else:
            filters.append(png_filter)
            filters.append(svg_filter)

        default_suffix = ".svg" if prefer_svg else ".png"
        initial_name = str(Path(default_filename).with_suffix(default_suffix))

        dialog = Gtk.FileDialog(
            title=translate("ui.analytics.tech.save_plot_title"),
            filters=filters,
            initial_name=initial_name,
        )

        def _on_error(error: Exception) -> None:
            if not self._cleaned_up:
                self._show_toast(translate("ui.profiles.toasts.export_failed", error=str(error)))

        def _on_save_finish(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            if self._cleaned_up:
                return
            try:
                gfile = dlg.save_finish(result)
            except GLib.Error as error:
                if error.matches(
                    Gtk.dialog_error_quark(), Gtk.DialogError.DISMISSED
                ) or error.matches(Gtk.dialog_error_quark(), Gtk.DialogError.CANCELLED):
                    return
                _on_error(error)
                return
            raw_path = gfile.get_path() if gfile else None
            if not raw_path:
                return
            dest_path = Path(raw_path)
            if dest_path.suffix.lower() not in (".png", ".svg"):
                dest_path = dest_path.with_suffix(default_suffix)

            def _write_image() -> None:
                with TemporaryDirectory(dir=dest_path.parent) as directory:
                    temporary_path = Path(directory) / dest_path.name
                    if dest_path.suffix.lower() == ".svg":
                        render_framed_chart_to_svg(
                            temporary_path,
                            render_func,
                            theme,
                            config,
                            w,
                            h,
                            title=title,
                            subtitle=subtitle,
                        )
                    else:
                        surface = TechAnalyticsView._render_chart_to_surface(
                            render_func,
                            theme,
                            w,
                            h,
                            config=config,
                            title=title,
                            subtitle=subtitle,
                        )
                        surface.write_to_png(str(temporary_path))
                    temporary_path.replace(dest_path)
                logger.info("Saved chart plot to %s", dest_path)

            run_in_background(_write_image, on_error=_on_error, heavy=True)

        dialog.save(parent_win, None, _on_save_finish)

    def _on_destroy(self, *_args: Any) -> None:
        """Disconnect singleton and child signal handlers and draw funcs on destruction."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        if self._owns_theme_selection:
            self._theme_selection.close()
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        for area_name in (
            "cat_area",
            "source_comp_area",
            "hist_area",
            "storage_area",
            "timeline_area",
            "library_area",
            "file_type_area",
        ):
            area = getattr(self, area_name, None)
            if area is not None:
                area.set_draw_func(None)
        self.report = None

    def _on_theme_selected(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        self._theme_selection.select(dropdown.get_selected())

    def _on_palette_changed(
        self, selection: AnalyticsThemeSelection, _selection_changed: bool
    ) -> None:
        self.dropdown_theme.set_selected(selection.selected)
        self.theme = replace(selection.palette, font_family=self.chart_config.body_font_family)
        self._queue_redraw_all()

    def _sync_appearance_controls(self) -> None:
        """Update dependent control visibility inside Chart Appearance & Export."""
        show_title = self.chart_config.show_title
        self.chart_title_size_row.set_visible(show_title)
        self.chart_title_font_row.set_visible(show_title)
        self.show_context_subtitle_row.set_visible(show_title)
        self.chart_username_row.set_visible(self.chart_config.show_username)
        self.chart_export_scale_row.set_visible(self.chart_config.export_format == "png")

    def _on_show_chart_title_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.show_title = switch.get_active()
        self._sync_appearance_controls()
        self._update_all_chart_heights()
        self._queue_redraw_all()

    def _on_chart_title_size_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        sizes = ["small", "medium", "large"]
        idx = row.get_selected()
        if 0 <= idx < len(sizes):
            self.chart_config.title_size = sizes[idx]
            self._update_all_chart_heights()
            self._queue_redraw_all()

    def _on_chart_title_font_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._font_options):
            self.chart_config.title_font_family = self._font_options[idx][0]
            self._queue_redraw_all()

    def _on_show_subtitle_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.show_subtitle = switch.get_active()
        self._update_all_chart_heights()
        self._queue_redraw_all()

    def _on_chart_body_font_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._font_options):
            font_family = self._font_options[idx][0]
            self.chart_config.body_font_family = font_family
            self.theme = replace(self.theme, font_family=font_family)
            self._queue_redraw_all()

    def _on_chart_show_username_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.show_username = switch.get_active()
        self._sync_appearance_controls()
        self._update_all_chart_heights()
        self._queue_redraw_all()

    def _on_chart_username_changed(self, entry: Adw.EntryRow) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.username = entry.get_text().strip()
        self._update_all_chart_heights()
        self._queue_redraw_all()

    def _on_chart_watermark_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.show_watermark = switch.get_active()
        self._update_all_chart_heights()
        self._queue_redraw_all()

    def _on_chart_export_format_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        formats = ["png", "svg"]
        idx = row.get_selected()
        if 0 <= idx < len(formats):
            self.chart_config.export_format = formats[idx]
            self._sync_appearance_controls()

    def _on_chart_export_scale_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        scales = [1, 2]
        idx = row.get_selected()
        if 0 <= idx < len(scales):
            self.chart_config.export_scale = scales[idx]

    def _on_chart_transparent_bg_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.chart_config.transparent_background = switch.get_active()

    def _chart_context_subtitle(self) -> str:
        """Build a concise game or library scope subtitle for framed charts."""
        if not self.report:
            return ""
        if self.report.game_domain == "all_games":
            return translate(
                "ui.analytics.tech.context_library_subtitle",
                games=len(self.report.library_summaries),
                enabled=self.report.enabled_mods,
                total=self.report.total_mods,
            )
        return translate(
            "ui.analytics.tech.context_game_subtitle",
            game=self.report.game_display_name,
            enabled=self.report.enabled_mods,
            total=self.report.total_mods,
        )

    def _chart_chrome_total_height(self) -> int:
        """Return total extra height reserved for chart title header and attribution footer."""
        top_h, bottom_h = compute_chart_chrome_heights(
            self.chart_config,
            has_subtitle=bool(self._chart_context_subtitle()),
        )
        return int(round(top_h + bottom_h))

    def _update_all_chart_heights(self) -> None:
        """Resize all chart canvases to include active title/footer chrome height."""
        chrome_h = self._chart_chrome_total_height()
        self.cat_area.set_size_request(-1, self._get_cat_chart_height() + chrome_h)
        self.library_area.set_size_request(-1, self._get_library_chart_height() + chrome_h)
        self.source_comp_area.set_size_request(-1, 230 + chrome_h)
        self.file_type_area.set_size_request(-1, 230 + chrome_h)
        self.hist_area.set_size_request(-1, 220 + chrome_h)
        self.timeline_area.set_size_request(-1, 220 + chrome_h)
        self.storage_area.set_size_request(-1, 78 + chrome_h)

    def _queue_redraw_all(self) -> None:
        self.cat_area.queue_draw()
        self.source_comp_area.queue_draw()
        self.hist_area.queue_draw()
        self.storage_area.queue_draw()
        self.timeline_area.queue_draw()
        self.library_area.queue_draw()
        self.file_type_area.queue_draw()

    def _on_cat_limit_changed(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        idx = dropdown.get_selected()
        if 0 <= idx < len(self._cat_limit_values):
            self._max_categories = self._cat_limit_values[idx]
            self._update_cat_area_height()
            self.cat_area.queue_draw()

    def _get_cat_chart_height(self) -> int:
        if not self.report or not self.report.categories:
            return 300
        cat_count = (
            min(len(self.report.categories), self._max_categories)
            if self._max_categories
            else len(self.report.categories)
        )
        bar_height = 18.0
        gap = 12.0
        padding_y = 20.0
        return int((padding_y * 2.0) + (cat_count * bar_height) + max(0, cat_count - 1) * gap)

    def _update_cat_area_height(self) -> None:
        calc_h = self._get_cat_chart_height() + self._chart_chrome_total_height()
        self.cat_area.set_size_request(-1, calc_h)

    def _on_library_limit_changed(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        idx = dropdown.get_selected()
        if 0 <= idx < len(self._library_limit_values):
            self._max_library_games = self._library_limit_values[idx]
            self._update_library_area_height()
            self.library_area.queue_draw()

    def _get_library_chart_height(self) -> int:
        if not self.report or not self.report.library_summaries:
            return 80
        total_games = len(self.report.library_summaries)
        game_count = (
            min(total_games, self._max_library_games)
            if self._max_library_games is not None
            else total_games
        )
        bar_h = 16.0
        row_gap = 18.0
        padding_y = 18.0
        return max(
            80, int((padding_y * 2.0) + (game_count * bar_h) + max(0, game_count - 1) * row_gap)
        )

    def _update_library_area_height(self) -> None:
        calc_h = self._get_library_chart_height() + self._chart_chrome_total_height()
        self.library_area.set_size_request(-1, calc_h)

    def _on_hist_bins_changed(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        idx = dropdown.get_selected()
        if 0 <= idx < len(self._hist_bin_values):
            self._target_bins = self._hist_bin_values[idx]
            self.hist_area.queue_draw()

    def set_report(self, report: ModlistAnalyticsReport) -> None:
        """Bind analytics report and trigger redraw across all technical charts."""
        self.report = report
        self._update_all_chart_heights()
        self.cat_area.queue_draw()
        self.source_comp_area.queue_draw()
        self.hist_area.queue_draw()
        self.storage_area.queue_draw()
        self.timeline_area.queue_draw()
        self.library_area.queue_draw()
        self.file_type_area.queue_draw()

        # Populate outlier leaderboard tables
        self._populate_leaderboard_rows(self.exp_disk, report.leaderboards.top_disk_footprint)
        self._populate_leaderboard_rows(self.exp_deployed, report.leaderboards.top_deployed_files)
        self._populate_leaderboard_rows(self.exp_deps, report.leaderboards.top_dependencies)
        self._populate_leaderboard_rows(self.exp_depended, report.leaderboards.top_depended_upon)
        self._populate_leaderboard_rows(self.exp_creators, report.leaderboards.top_creators)
        self._populate_leaderboard_rows(self.exp_oldest, report.leaderboards.oldest_mods)

        # Show library comparison only when cross-game summary data is present or in library scope
        has_library_data = bool(report.library_summaries and len(report.library_summaries) > 1)
        show_library = has_library_data or report.game_domain == "all_games"
        self._library_section.set_visible(show_library)
        self.library_group.set_visible(show_library)

    def _paint_non_native_background(self, ctx: cairo.Context, width: int, height: int) -> None:
        """Fill card background when a custom/preset theme overrides the GTK surface."""
        if not self._theme_selection.uses_system_palette:
            paint_chart_card_background(ctx, float(width), float(height), self.theme)

    def _draw_framed(
        self,
        ctx: cairo.Context,
        width: int,
        height: int,
        title: str,
        draw_plot: ChartDraw,
    ) -> None:
        """Render a live chart inside its card with active theme, title, and footer chrome."""
        self._paint_non_native_background(ctx, width, height)
        render_framed_chart(
            ctx,
            float(width),
            float(height),
            draw_plot,
            self.theme,
            self.chart_config,
            title=title,
            subtitle=self._chart_context_subtitle(),
            paint_background=False,
        )

    def _draw_categories(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.categories_title"),
            lambda c, w, h: render_category_proportions(
                c, w, h, report.categories, self.theme, max_categories=self._max_categories
            ),
        )

    def _draw_histogram(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.complexity_title"),
            lambda c, w, h: self._render_histogram_chart(
                c, w, h, report, self.theme, self._target_bins
            ),
        )

    @staticmethod
    def _render_histogram_chart(
        ctx: cairo.Context,
        width: float,
        height: float,
        report: ModlistAnalyticsReport,
        theme: CardTheme,
        target_bins: int | None,
    ) -> None:
        bins: list[HistogramBin] = report.file_bins
        if target_bins is not None and report.raw_file_counts:
            bins = AnalyticsCollector.calculate_adaptive_file_bins(
                report.raw_file_counts, target_bins=target_bins
            )

        render_file_histogram(ctx, width, height, bins, theme)

    def _draw_storage(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.storage_title"),
            lambda c, w, h: render_storage_allocation_bar(c, w, h, report.storage, self.theme),
        )

    def _draw_timeline(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.timeline_title"),
            lambda c, w, h: render_release_timeline_histogram(
                c, w, h, report.timeline_bins, self.theme
            ),
        )

    def _draw_library_comparison(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.library_title"),
            lambda c, w, h: render_multi_game_library_comparison(
                c,
                w,
                h,
                report.library_summaries,
                self.theme,
                max_games=self._max_library_games,
            ),
        )

    def _draw_file_type_donut(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.file_type_title"),
            lambda c, w, h: render_file_type_donut(c, w, h, report.file_types, self.theme),
        )

    def _draw_source_composition(
        self, area: Gtk.DrawingArea, ctx: cairo.Context, width: int, height: int
    ) -> None:
        if not self.report:
            return
        report = self.report
        self._draw_framed(
            ctx,
            width,
            height,
            translate("ui.analytics.tech.source_composition_title"),
            lambda c, w, h: render_mod_source_composition(
                c, w, h, report.source_composition, self.theme
            ),
        )
