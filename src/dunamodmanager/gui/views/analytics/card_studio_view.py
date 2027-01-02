"""Card Studio interactive presentation view: Live preview canvas and customizer controls."""

from __future__ import annotations

import logging
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
gi.require_version("Gdk", "4.0")
gi.require_version("GdkPixbuf", "2.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Adw, Gdk, GdkPixbuf, Gio, GLib, Gtk, PangoCairo  # type: ignore

from dunamodmanager.core.analytics.models import (
    RGBA,
    AnalyticsCardConfig,
    CardLayoutMode,
    CardTheme,
    ModlistAnalyticsReport,
)
from dunamodmanager.core.analytics.stats import (
    compute_all_stat_descriptors,
    resolve_stat_descriptors,
)
from dunamodmanager.core.api import nexus_client
from dunamodmanager.core.api.auth import get_api_key, get_oauth_tokens
from dunamodmanager.core.events import GameCoverArtUpdated, event_bus
from dunamodmanager.core.i18n import translate, translate_markup, translate_plural
from dunamodmanager.core.plugins.assets import get_game_cover_bytes
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.drawing.card_renderer import CardRenderer
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.views.analytics.theme_selection import AnalyticsThemeSelection

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


class CardStudioView(Gtk.Box):
    """Interactive customizer pane with live offscreen card canvas."""

    def __init__(
        self, *, theme_selection: AnalyticsThemeSelection | None = None, **kwargs: Any
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=14, **kwargs)
        self.set_margin_top(8)
        self.set_margin_bottom(8)
        self.set_margin_start(10)
        self.set_margin_end(10)
        self.set_hexpand(True)
        self.set_vexpand(True)

        self.report: ModlistAnalyticsReport | None = None
        self.config: AnalyticsCardConfig = AnalyticsCardConfig(username="")
        self._defaults_requested = False
        self._cover_pixbuf: GdkPixbuf.Pixbuf | None = None
        self._library_banner_pixbuf: GdkPixbuf.Pixbuf | None = None
        self._custom_file_pixbuf: GdkPixbuf.Pixbuf | None = None
        self._custom_file_path: Path | None = None
        self._artwork_source_index: int = (
            0  # 0: Library Banner, 1: Steam Cover, 2: Custom File, 3: Colors Only
        )
        self._cover_source_before_library: int | None = None
        self._artwork_source_modes: list[int] = [0, 1, 2, 3]
        self._debounce_timer_id: int = 0
        self._is_updating_controls: bool = False
        self._zoom_level: float = 1.0
        self._preview_surface: cairo.ImageSurface | None = None
        self._last_viewport_size: tuple[int, int] = (0, 0)
        self._viewport_signal_handlers: list[tuple[Any, int]] = []
        self._artwork_drag_start_offset: list[float] = [0.0, 0.0]
        self._owns_theme_selection = theme_selection is None
        self._theme_selection = theme_selection or AnalyticsThemeSelection()
        self._color_overrides: dict[str, RGBA] = {}

        self._cover_task_id = 0
        self._custom_file_task_id = 0
        self._cover_loading = False
        self._cover_domain = ""
        self._cover_fallback_timer_id = 0
        self._is_destroyed = False
        self._build_ui()
        self._theme_handler_id = self._theme_selection.connect("changed", self._on_palette_changed)
        self._on_palette_changed(self._theme_selection, False)
        self.connect("map", self._on_first_map)
        self.connect("destroy", self._on_destroy)
        self._cover_unsubscribe = event_bus.subscribe(
            GameCoverArtUpdated, self._on_cover_updated, dispatch_to_ui=True
        )

    def _on_first_map(self, _widget: Gtk.Widget) -> None:
        if self._defaults_requested or self._is_destroyed:
            return
        self._defaults_requested = True

        # PangoCairo.FontMap must only be queried on the GTK main thread.
        options = self._build_font_options()
        self._font_options = options
        self._is_updating_controls = True
        try:
            self.font_family_row.set_model(Gtk.StringList.new([label for _, label in options]))
            selected = next(
                (i for i, (name, _) in enumerate(options) if name == self.config.theme.font_family),
                0,
            )
            self.font_family_row.set_selected(selected)
        finally:
            self._is_updating_controls = False

        def loaded(username: str) -> None:
            if getattr(self, "_is_destroyed", False):
                return
            if not self.config.username and not self.username_entry_row.get_text():
                self.config.username = username
                self.username_entry_row.set_text(username)

        run_in_background(self._resolve_default_nexus_username, loaded)

    @staticmethod
    def _resolve_default_nexus_username() -> str:
        """Resolve current authenticated Nexus Mods username as default card signature."""
        if not (get_api_key() or get_oauth_tokens()):
            return ""
        try:
            name = nexus_client.transport.get_account_name()
            if name and str(name).strip() and str(name).strip() != "Unknown":
                return str(name).strip()
        except Exception as e:
            logger.debug("Failed resolving default Nexus username for card studio: %s", e)
        return ""

    @staticmethod
    def _build_font_options() -> list[tuple[str, str]]:
        """Query installed fonts via Pango and provide a clean, unified alphabetical list."""
        all_families: list[str] = []
        try:
            fm = PangoCairo.FontMap.get_default()
            all_families = sorted([f.get_name() for f in fm.list_families()], key=str.casefold)
        except Exception as e:
            logger.debug("Failed querying system fonts via PangoCairo: %s", e)

        options: list[tuple[str, str]] = [
            ("Sans", translate("ui.analytics.typography.system_default"))
        ]
        for fam in all_families:
            if fam.casefold() in ("sans", "monospace", "serif"):
                continue
            options.append((fam, fam))

        fam_casefold = {f.casefold() for f in all_families}
        if "monospace" not in fam_casefold:
            options.append(("Monospace", translate("ui.analytics.typography.monospace")))
        if "serif" not in fam_casefold:
            options.append(("Serif", translate("ui.analytics.typography.display_serif")))

        return options

    @staticmethod
    def _create_subtle_divider() -> Gtk.Separator:
        """Create a subtle horizontal divider between stacked controls sections."""
        sep = Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL)
        sep.add_css_class("card-studio-separator")
        return sep

    def _build_ui(self) -> None:
        preview_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        preview_box.set_hexpand(True)
        preview_box.set_vexpand(True)

        self.preview_scrolled = Gtk.ScrolledWindow()
        self.preview_scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.preview_scrolled.set_hexpand(True)
        self.preview_scrolled.set_vexpand(True)
        self.preview_scrolled.set_has_frame(False)
        self.preview_scrolled.set_kinetic_scrolling(False)
        self.preview_scrolled.set_overlay_scrolling(False)

        self.preview_canvas = Gtk.DrawingArea()
        self.preview_canvas.set_draw_func(self._on_preview_draw)
        self.preview_canvas.set_halign(Gtk.Align.CENTER)
        self.preview_canvas.set_valign(Gtk.Align.CENTER)
        self.preview_canvas.add_css_class("card-preview-canvas")

        self.drag_gesture = Gtk.GestureDrag()
        self.drag_gesture.set_button(1)
        self.drag_gesture.connect("drag-begin", self._on_drag_begin)
        self.drag_gesture.connect("drag-update", self._on_drag_update)
        self.drag_gesture.connect("drag-end", self._on_drag_end)
        self.preview_canvas.add_controller(self.drag_gesture)

        self.scroll_controller = Gtk.EventControllerScroll.new(
            Gtk.EventControllerScrollFlags.VERTICAL
        )
        self.scroll_controller.connect("scroll", self._on_canvas_scroll)
        self.preview_canvas.add_controller(self.scroll_controller)

        preview_card = Adw.Bin()
        preview_card.add_css_class("card")
        preview_card.set_hexpand(True)
        preview_card.set_vexpand(True)
        preview_card.set_child(self.preview_canvas)
        self.preview_scrolled.set_child(preview_card)
        for adj in (
            self.preview_scrolled.get_hadjustment(),
            self.preview_scrolled.get_vadjustment(),
        ):
            if adj is not None:
                hid = adj.connect("notify::page-size", self._on_preview_viewport_resized)
                self._viewport_signal_handlers.append((adj, hid))
        preview_box.append(self.preview_scrolled)

        self.zoom_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        self.zoom_bar.set_halign(Gtk.Align.CENTER)
        self.zoom_bar.add_css_class("linked")

        self.btn_zoom_out = icons.create_symbolic_button(
            icons.ZOOM_OUT,
            tooltip_text=translate("ui.analytics.zoom_out"),
        )
        self.btn_zoom_out.connect("clicked", lambda _: self.zoom_out())
        self.zoom_bar.append(self.btn_zoom_out)

        self.btn_zoom_reset = Gtk.Button(label="100%")
        self.btn_zoom_reset.set_tooltip_text(translate("ui.analytics.zoom_reset"))
        self.btn_zoom_reset.connect("clicked", lambda _: self.reset_zoom())
        self.zoom_bar.append(self.btn_zoom_reset)

        self.btn_zoom_in = icons.create_symbolic_button(
            icons.ZOOM_IN,
            tooltip_text=translate("ui.analytics.zoom_in"),
        )
        self.btn_zoom_in.connect("clicked", lambda _: self.zoom_in())
        self.zoom_bar.append(self.btn_zoom_in)

        preview_box.append(self.zoom_bar)
        self.append(preview_box)

        controls_scrolled = Gtk.ScrolledWindow()
        controls_scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        controls_scrolled.set_size_request(310, -1)
        controls_scrolled.set_hexpand(False)
        controls_scrolled.set_vexpand(True)

        controls_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        controls_box.set_margin_start(4)
        controls_box.set_margin_end(4)
        controls_scrolled.set_child(controls_box)
        self.append(controls_scrolled)

        identity_section, identity_group, _ = icons.create_icon_preferences_section(
            icons.LAYOUT_GRID,
            translate("ui.analytics.identity_group"),
        )

        self.layout_row = Adw.ComboRow()
        self.layout_row.set_title(safe_markup_escape(translate("ui.analytics.layout_row")))
        layout_model = Gtk.StringList.new(
            [
                translate("ui.analytics.layout.poster"),
                translate("ui.analytics.layout.spec_sheet"),
                translate("ui.analytics.layout.mini_badge"),
            ]
        )
        self.layout_row.set_model(layout_model)
        self.layout_row.connect("notify::selected", self._on_layout_selected)
        self.layout_row.add_css_class("compact-studio-row")
        identity_group.add(self.layout_row)

        self.show_username_switch_row = Adw.SwitchRow()
        self.show_username_switch_row.set_title(
            safe_markup_escape(translate("ui.analytics.show_username"))
        )
        self.show_username_switch_row.add_css_class("compact-studio-row")
        self.show_username_switch_row.set_active(True)
        self.show_username_switch_row.connect("notify::active", self._on_show_username_toggled)
        identity_group.add(self.show_username_switch_row)

        self.username_entry_row = Adw.EntryRow()
        self.username_entry_row.set_title(
            safe_markup_escape(translate("ui.analytics.username_row"))
        )
        self.username_entry_row.add_css_class("compact-studio-row")
        self.username_entry_row.connect("changed", self._on_username_changed)
        identity_group.add(self.username_entry_row)

        self.watermark_switch_row = Adw.SwitchRow()
        self.watermark_switch_row.set_title(
            safe_markup_escape(translate("ui.analytics.show_watermark"))
        )
        self.watermark_switch_row.add_css_class("compact-studio-row")
        self.watermark_switch_row.set_active(True)
        self.watermark_switch_row.connect("notify::active", self._on_watermark_toggled)
        identity_group.add(self.watermark_switch_row)

        self.show_title_switch_row = Adw.SwitchRow()
        self.show_title_switch_row.set_title(
            safe_markup_escape(translate("ui.analytics.show_title"))
        )
        self.show_title_switch_row.add_css_class("compact-studio-row")
        self.show_title_switch_row.set_active(True)
        self.show_title_switch_row.connect("notify::active", self._on_show_title_toggled)
        identity_group.add(self.show_title_switch_row)

        self.title_position_row = Adw.ComboRow()
        self.title_position_row.set_title(
            safe_markup_escape(translate("ui.analytics.title_position"))
        )
        pos_model = Gtk.StringList.new(
            [
                translate("ui.analytics.pos_bottom_left"),
                translate("ui.analytics.pos_top_left"),
                translate("ui.analytics.pos_center"),
            ]
        )
        self.title_position_row.set_model(pos_model)
        self.title_position_row.connect("notify::selected", self._on_title_position_selected)
        self.title_position_row.add_css_class("compact-studio-row")
        identity_group.add(self.title_position_row)

        self.title_size_row = Adw.ComboRow()
        self.title_size_row.set_title(safe_markup_escape(translate("ui.analytics.title_size")))
        size_model = Gtk.StringList.new(
            [
                translate("ui.analytics.size_small"),
                translate("ui.analytics.size_normal"),
                translate("ui.analytics.size_large"),
            ]
        )
        self.title_size_row.set_model(size_model)
        self.title_size_row.connect("notify::selected", self._on_title_size_selected)
        self.title_size_row.add_css_class("compact-studio-row")
        identity_group.add(self.title_size_row)

        controls_box.append(identity_section)
        controls_box.append(self._create_subtle_divider())

        artwork_section, artwork_group, _ = icons.create_icon_preferences_section(
            icons.WALLPAPER,
            translate("ui.analytics.artwork.source_group"),
        )

        self.artwork_source_row = Adw.ComboRow()
        self.artwork_source_row.set_title(
            safe_markup_escape(translate("ui.analytics.artwork.source_row"))
        )
        artwork_model = Gtk.StringList.new(
            [
                translate("ui.analytics.artwork.game_banner"),
                translate("ui.analytics.artwork.steam_cover"),
                translate("ui.analytics.artwork.custom_file"),
                translate("ui.analytics.artwork.minimalist"),
            ]
        )
        self.artwork_source_row.set_model(artwork_model)
        self.artwork_source_row.connect("notify::selected", self._on_artwork_source_selected)
        self.artwork_source_row.add_css_class("compact-studio-row")
        artwork_group.add(self.artwork_source_row)

        self.custom_file_action_row = Adw.ActionRow()
        self.custom_file_action_row.set_title(
            safe_markup_escape(translate("ui.analytics.artwork.custom_file"))
        )
        self.custom_file_action_row.set_visible(False)
        self.custom_file_action_row.add_css_class("compact-studio-row")

        self.btn_pick_custom_file = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            tooltip_text=translate("ui.analytics.artwork.select_file"),
        )
        self.btn_pick_custom_file.add_css_class("flat")
        self.btn_pick_custom_file.set_valign(Gtk.Align.CENTER)
        self.btn_pick_custom_file.connect("clicked", lambda _: self._pick_custom_image_file())
        self.custom_file_action_row.add_suffix(self.btn_pick_custom_file)
        artwork_group.add(self.custom_file_action_row)

        self.art_scale_row = Adw.SpinRow.new_with_range(0.2, 5.0, 0.05)
        self.art_scale_row.set_title(safe_markup_escape(translate("ui.analytics.artwork.scale")))
        self.art_scale_row.add_css_class("compact-studio-row")
        self.art_scale_row.set_digits(2)
        self.art_scale_row.set_value(1.0)
        self.art_scale_row.connect("notify::value", self._on_artwork_scale_changed)
        artwork_group.add(self.art_scale_row)

        self.art_offset_x_row = Adw.SpinRow.new_with_range(-1000.0, 1000.0, 5.0)
        self.art_offset_x_row.set_title(
            safe_markup_escape(translate("ui.analytics.artwork.focal_x"))
        )
        self.art_offset_x_row.add_css_class("compact-studio-row")
        self.art_offset_x_row.set_digits(0)
        self.art_offset_x_row.set_value(0.0)
        self.art_offset_x_row.connect("notify::value", self._on_artwork_offset_x_changed)
        artwork_group.add(self.art_offset_x_row)

        self.art_offset_y_row = Adw.SpinRow.new_with_range(-1000.0, 1000.0, 5.0)
        self.art_offset_y_row.set_title(
            safe_markup_escape(translate("ui.analytics.artwork.focal_y"))
        )
        self.art_offset_y_row.add_css_class("compact-studio-row")
        self.art_offset_y_row.set_digits(0)
        self.art_offset_y_row.set_value(0.0)
        self.art_offset_y_row.connect("notify::value", self._on_artwork_offset_y_changed)
        artwork_group.add(self.art_offset_y_row)

        self.art_reset_row = Adw.ActionRow()
        self.art_reset_row.set_title(
            safe_markup_escape(translate("ui.analytics.artwork.reset_framing"))
        )
        self.art_reset_row.add_css_class("compact-studio-row")
        self.btn_reset_artwork = Gtk.Button(label=translate("ui.analytics.artwork.reset_btn"))
        self.btn_reset_artwork.set_valign(Gtk.Align.CENTER)
        self.btn_reset_artwork.connect("clicked", lambda _: self._on_reset_artwork_framing())
        self.art_reset_row.add_suffix(self.btn_reset_artwork)
        artwork_group.add(self.art_reset_row)

        controls_box.append(artwork_section)
        controls_box.append(self._create_subtle_divider())

        theme_section, theme_group, _ = icons.create_icon_preferences_section(
            icons.CARD_STUDIO,
            translate("ui.analytics.theme_group"),
        )

        self.font_family_row = Adw.ComboRow()
        self.font_family_row.set_title(
            safe_markup_escape(translate("ui.analytics.typography.font_family"))
        )
        self._font_options = [("Sans", translate("ui.analytics.typography.system_default"))]
        font_model = Gtk.StringList.new([label for _, label in self._font_options])
        self.font_family_row.set_model(font_model)
        self.font_family_row.connect("notify::selected", self._on_font_family_selected)
        self.font_family_row.add_css_class("compact-studio-row")
        theme_group.add(self.font_family_row)

        self.text_shadow_switch_row = Adw.SwitchRow()
        self.text_shadow_switch_row.set_title(
            safe_markup_escape(translate("ui.analytics.typography.text_shadow"))
        )
        self.text_shadow_switch_row.add_css_class("compact-studio-row")
        self.text_shadow_switch_row.set_active(False)
        self.text_shadow_switch_row.connect("notify::active", self._on_text_shadow_toggled)
        theme_group.add(self.text_shadow_switch_row)

        self.theme_row = Adw.ComboRow()
        self.theme_row.set_title(safe_markup_escape(translate("ui.analytics.theme.title")))
        self.theme_row.set_subtitle(safe_markup_escape(translate("ui.analytics.theme.description")))
        self.theme_row.set_model(self._theme_selection.options)
        self.theme_row.connect("notify::selected", self._on_theme_selected)
        self.theme_row.add_css_class("compact-studio-row")
        theme_group.add(self.theme_row)

        self.color_overrides_expander = Adw.ExpanderRow()
        self.color_overrides_expander.set_title(
            safe_markup_escape(translate("ui.analytics.colors.custom_color_group"))
        )
        self.color_overrides_expander.set_subtitle(
            safe_markup_escape(translate("ui.analytics.colors.custom_color_desc"))
        )
        self.color_overrides_expander.set_expanded(False)
        self.color_overrides_group = self.color_overrides_expander

        def _create_color_row(title: str, on_changed: Any) -> tuple[Adw.ActionRow, Any]:
            row = Adw.ActionRow()
            row.set_title(safe_markup_escape(title))
            row.add_css_class("compact-studio-row")
            btn = None
            if hasattr(Gtk, "ColorDialogButton"):
                color_dialog = Gtk.ColorDialog()
                btn = Gtk.ColorDialogButton(dialog=color_dialog)
                btn.set_valign(Gtk.Align.CENTER)
                btn.connect("notify::rgba", lambda b, _: on_changed(b.get_rgba()))
                row.add_suffix(btn)
            elif hasattr(Gtk, "ColorButton"):
                btn = Gtk.ColorButton()
                btn.set_valign(Gtk.Align.CENTER)
                btn.connect("color-set", lambda b: on_changed(b.get_rgba()))
                row.add_suffix(btn)
            return row, btn

        row_bg_start, self._btn_bg_start = _create_color_row(
            translate("ui.analytics.colors.background_start"),
            self._on_custom_bg_start_changed,
        )
        self.color_overrides_expander.add_row(row_bg_start)

        row_bg_end, self._btn_bg_end = _create_color_row(
            translate("ui.analytics.colors.background_end"),
            self._on_custom_bg_end_changed,
        )
        self.color_overrides_expander.add_row(row_bg_end)

        row_card_surface, self._btn_card_surface = _create_color_row(
            translate("ui.analytics.colors.card_surface"),
            self._on_custom_card_surface_changed,
        )
        self.color_overrides_expander.add_row(row_card_surface)

        row_accent, self._btn_accent = _create_color_row(
            translate("ui.analytics.colors.accent_color"),
            self._on_custom_accent_changed,
        )
        self.color_overrides_expander.add_row(row_accent)

        row_secondary_accent, self._btn_secondary_accent = _create_color_row(
            translate("ui.analytics.colors.secondary_accent"),
            self._on_custom_secondary_accent_changed,
        )
        self.color_overrides_expander.add_row(row_secondary_accent)

        row_text, self._btn_text = _create_color_row(
            translate("ui.analytics.colors.text_color"),
            self._on_custom_text_changed,
        )
        self.color_overrides_expander.add_row(row_text)

        row_text_muted, self._btn_text_muted = _create_color_row(
            translate("ui.analytics.colors.text_muted"),
            self._on_custom_text_muted_changed,
        )
        self.color_overrides_expander.add_row(row_text_muted)

        theme_group.add(self.color_overrides_expander)

        self._reset_colors_row = Adw.ActionRow()
        self._reset_colors_row.set_title(
            safe_markup_escape(translate("ui.analytics.colors.reset_colors"))
        )
        self._reset_colors_row.add_css_class("compact-studio-row")
        self._reset_colors_row.set_visible(False)
        self._reset_colors_button = icons.create_symbolic_button(
            icons.RESTORE_DEFAULTS,
            tooltip_text=translate("ui.analytics.colors.reset_colors"),
        )
        self._reset_colors_button.add_css_class("flat")
        self._reset_colors_button.set_valign(Gtk.Align.CENTER)
        self._reset_colors_button.connect("clicked", self._on_reset_colors)
        self._reset_colors_row.add_suffix(self._reset_colors_button)
        theme_group.add(self._reset_colors_row)

        controls_box.append(theme_section)
        self.stats_divider = self._create_subtle_divider()
        controls_box.append(self.stats_divider)

        self._reset_stats_button = icons.create_symbolic_button(
            icons.RESTORE_DEFAULTS,
            tooltip_text=translate("ui.analytics.stats_reset"),
        )
        self._reset_stats_button.add_css_class("flat")
        self._reset_stats_button.set_valign(Gtk.Align.CENTER)
        self._reset_stats_button.connect("clicked", self._on_reset_stats)
        self._stats_section, self.stats_group, self._stats_desc_label = (
            icons.create_icon_preferences_section(
                icons.CHART_BAR,
                translate("ui.analytics.stats_group"),
                header_suffix=self._reset_stats_button,
                dynamic_description=True,
            )
        )

        self._stat_switch_rows: dict[str, Adw.SwitchRow] = {}
        stat_chip_configs = [
            ("active_ratio", translate("ui.analytics.stats.active_mods")),
            ("managed_games", translate("ui.analytics.stats.managed_games")),
            ("leading_games", translate("ui.analytics.stats.leading_games")),
            ("total_mods", translate("ui.analytics.stats.total_mods")),
            ("archive_storage", translate("ui.analytics.stats.archive_storage")),
            ("staged_assets", translate("ui.analytics.stats.staged_assets")),
            ("largest_archive", translate("ui.analytics.stats.largest_archive")),
            ("hardlink_savings", translate("ui.analytics.stats.hardlink_savings")),
            ("favorite_category", translate("ui.analytics.stats.favorite_category")),
            ("disk_devourer", translate("ui.analytics.stats.disk_devourer")),
            ("keystone_mod", translate("ui.analytics.stats.keystone_mod")),
            ("veteran_mod", translate("ui.analytics.stats.veteran_mod")),
            ("top_creator", translate("ui.analytics.stats.top_creator")),
        ]

        for key, title in stat_chip_configs:
            s_row = Adw.SwitchRow()
            s_row.set_title(safe_markup_escape(title))
            s_row.set_active(False)
            s_row.connect(
                "notify::active", lambda _row, _pspec, k=key: self._on_stat_chip_toggled(k)
            )
            self.stats_group.add(s_row)
            self._stat_switch_rows[key] = s_row

        controls_box.append(self._stats_section)
        controls_box.append(self._create_subtle_divider())

        export_section, export_group, _ = icons.create_icon_preferences_section(
            icons.EXPORT_FILE,
            translate("ui.analytics.export.group_title"),
        )

        self.export_format_row = Adw.ComboRow()
        self.export_format_row.set_title(
            safe_markup_escape(translate("ui.analytics.export.format_row"))
        )
        self.export_format_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.analytics.export.format_png"),
                    translate("ui.analytics.export.format_svg"),
                ]
            )
        )
        self.export_format_row.add_css_class("compact-studio-row")
        self.export_format_row.connect("notify::selected", self._on_export_format_selected)
        export_group.add(self.export_format_row)

        self.export_scale_row = Adw.ComboRow()
        self.export_scale_row.set_title(
            safe_markup_escape(translate("ui.analytics.export.scale_row"))
        )
        self.export_scale_row.set_model(
            Gtk.StringList.new(
                [
                    translate("ui.analytics.export.scale_1x"),
                    translate("ui.analytics.export.scale_2x"),
                ]
            )
        )
        self.export_scale_row.add_css_class("compact-studio-row")
        self.export_scale_row.connect("notify::selected", self._on_export_scale_selected)
        export_group.add(self.export_scale_row)

        controls_box.append(export_section)
        self._apply_zoom()

    def set_report(self, report: ModlistAnalyticsReport) -> None:
        """Bind analytics report and re-render preview canvas."""
        self.report = report

        self._sync_controls()
        self._load_cover_pixbuf(report.game_domain, keep_current=True)

    def _on_cover_updated(self, event: GameCoverArtUpdated) -> None:
        if (
            not getattr(self, "_is_destroyed", False)
            and self.report
            and self.report.game_domain == event.domain_name
        ):
            self._load_cover_pixbuf(event.domain_name, keep_current=True)

    def _cancel_cover_fallback_timer(self) -> None:
        if self._cover_fallback_timer_id > 0:
            GLib.source_remove(self._cover_fallback_timer_id)
            self._cover_fallback_timer_id = 0

    def _arm_cover_fallback_timer(self, ticket: int) -> None:
        if self._cover_fallback_timer_id > 0 or getattr(self, "_is_destroyed", False):
            return

        def _on_cover_fallback_timeout() -> bool:
            self._cover_fallback_timer_id = 0
            if (
                ticket != self._cover_task_id
                or getattr(self, "_is_destroyed", False)
                or not self._cover_loading
            ):
                return False
            self._cover_loading = False
            self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
            self._sync_layout_controls()
            self.queue_render()
            return False

        self._cover_fallback_timer_id = GLib.timeout_add(300, _on_cover_fallback_timeout)

    def _is_waiting_for_game_cover(self) -> bool:
        return self._cover_loading and self._artwork_source_index in (0, 1)

    def _load_cover_pixbuf(self, game_domain: str, *, keep_current: bool = False) -> None:
        """Load original artwork off the main loop; ignore superseded results."""
        self._cover_task_id += 1
        ticket = self._cover_task_id
        self._cancel_cover_fallback_timer()

        normalized_domain = game_domain.strip() if game_domain else ""
        plugin = (
            None
            if not normalized_domain or normalized_domain.lower() == "all_games"
            else plugin_registry.get_plugin(game_domain)
        )
        if not plugin:
            self._cover_loading = False
            self._cover_domain = ""
            self._cover_pixbuf = None
            self._library_banner_pixbuf = None
            self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
            self._sync_layout_controls()
            self.queue_render()
            return

        preserve_existing = (
            keep_current and self._cover_domain == game_domain and self._cover_pixbuf is not None
        )
        self._cover_domain = game_domain
        if not preserve_existing:
            self._cover_pixbuf = None
            self._library_banner_pixbuf = None
            self._cover_loading = True
            self._sync_layout_controls()
            if not self._is_waiting_for_game_cover():
                self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
                self.queue_render()
            else:
                self._arm_cover_fallback_timer(ticket)
        else:
            self._cover_loading = False
            self._sync_layout_controls()
            self.queue_render()

        def load() -> GdkPixbuf.Pixbuf | None:
            data = get_game_cover_bytes(plugin, original=True)
            if not data:
                return None
            loader = GdkPixbuf.PixbufLoader()
            loader.write(data)
            loader.close()
            return loader.get_pixbuf()

        def loaded(pixbuf: GdkPixbuf.Pixbuf | None) -> None:
            if ticket != self._cover_task_id or getattr(self, "_is_destroyed", False):
                return
            self._cancel_cover_fallback_timer()
            self._cover_loading = False
            self._cover_pixbuf = pixbuf
            self._library_banner_pixbuf = pixbuf
            self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
            self._sync_layout_controls()
            self.queue_render()

        def failed(error: Exception) -> None:
            logger.warning("Failed loading analytics card artwork for %s: %s", game_domain, error)
            if ticket != self._cover_task_id or getattr(self, "_is_destroyed", False):
                return
            self._cancel_cover_fallback_timer()
            if self._cover_loading:
                self._cover_loading = False
                self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
                self._sync_layout_controls()
                self.queue_render()

        run_in_background(load, loaded, failed)

    def _update_artwork_source_model(self) -> None:
        """Rebuild artwork source choices, omitting game-only covers in Managed Library mode."""
        is_library = self.report is not None and self.report.game_domain == "all_games"
        if is_library:
            self._artwork_source_modes = [3, 2]
            labels = [
                translate("ui.analytics.artwork.minimalist"),
                translate("ui.analytics.artwork.custom_file"),
            ]
            if self._artwork_source_index not in self._artwork_source_modes:
                self._cover_source_before_library = self._artwork_source_index
                self._artwork_source_index = 3
        else:
            if self._cover_source_before_library is not None and self._artwork_source_index == 3:
                self._artwork_source_index = self._cover_source_before_library
            self._cover_source_before_library = None
            self._artwork_source_modes = [0, 1, 2, 3]
            labels = [
                translate("ui.analytics.artwork.game_banner"),
                translate("ui.analytics.artwork.steam_cover"),
                translate("ui.analytics.artwork.custom_file"),
                translate("ui.analytics.artwork.minimalist"),
            ]
        self.artwork_source_row.set_model(Gtk.StringList.new(labels))
        self.artwork_source_row.set_selected(
            self._artwork_source_modes.index(self._artwork_source_index)
        )

    def _sync_color_buttons_from_theme(self) -> None:
        """Sync RGBA color buttons to reflect current config theme colors."""
        was_updating = self._is_updating_controls
        self._is_updating_controls = True
        try:
            theme = self.config.theme
            if self._btn_bg_start and hasattr(self._btn_bg_start, "set_rgba"):
                self._btn_bg_start.set_rgba(
                    Gdk.RGBA(
                        red=theme.bg_gradient[0].r,
                        green=theme.bg_gradient[0].g,
                        blue=theme.bg_gradient[0].b,
                        alpha=theme.bg_gradient[0].a,
                    )
                )
            if self._btn_bg_end and hasattr(self._btn_bg_end, "set_rgba"):
                self._btn_bg_end.set_rgba(
                    Gdk.RGBA(
                        red=theme.bg_gradient[1].r,
                        green=theme.bg_gradient[1].g,
                        blue=theme.bg_gradient[1].b,
                        alpha=theme.bg_gradient[1].a,
                    )
                )
            if self._btn_card_surface and hasattr(self._btn_card_surface, "set_rgba"):
                self._btn_card_surface.set_rgba(
                    Gdk.RGBA(
                        red=theme.card_surface.r,
                        green=theme.card_surface.g,
                        blue=theme.card_surface.b,
                        alpha=theme.card_surface.a,
                    )
                )
            if self._btn_accent and hasattr(self._btn_accent, "set_rgba"):
                self._btn_accent.set_rgba(
                    Gdk.RGBA(
                        red=theme.primary_accent.r,
                        green=theme.primary_accent.g,
                        blue=theme.primary_accent.b,
                        alpha=theme.primary_accent.a,
                    )
                )
            if self._btn_secondary_accent and hasattr(self._btn_secondary_accent, "set_rgba"):
                self._btn_secondary_accent.set_rgba(
                    Gdk.RGBA(
                        red=theme.secondary_accent.r,
                        green=theme.secondary_accent.g,
                        blue=theme.secondary_accent.b,
                        alpha=theme.secondary_accent.a,
                    )
                )
            if self._btn_text and hasattr(self._btn_text, "set_rgba"):
                self._btn_text.set_rgba(
                    Gdk.RGBA(
                        red=theme.text_primary.r,
                        green=theme.text_primary.g,
                        blue=theme.text_primary.b,
                        alpha=theme.text_primary.a,
                    )
                )
            if self._btn_text_muted and hasattr(self._btn_text_muted, "set_rgba"):
                self._btn_text_muted.set_rgba(
                    Gdk.RGBA(
                        red=theme.text_muted.r,
                        green=theme.text_muted.g,
                        blue=theme.text_muted.b,
                        alpha=theme.text_muted.a,
                    )
                )
            self._reset_colors_row.set_visible(bool(self._color_overrides))
        finally:
            self._is_updating_controls = was_updating

    def _sync_layout_controls(self) -> None:
        is_poster = self.config.layout_mode == CardLayoutMode.POSTER
        has_artwork = self.get_active_cover_pixbuf() is not None
        is_library = self.report is not None and self.report.game_domain == "all_games"
        show_title_controls = is_poster and self.config.show_game_title
        self.title_position_row.set_visible(show_title_controls and has_artwork and not is_library)
        self.title_size_row.set_visible(show_title_controls)
        capacity = CardRenderer.stat_capacity(self.config.layout_mode, has_artwork)
        self._stats_section.set_visible(capacity > 0)
        self.stats_group.set_visible(capacity > 0)
        self.stats_divider.set_visible(capacity > 0)
        if self.report is None or capacity == 0:
            return

        available = compute_all_stat_descriptors(self.report)
        use_split_mini = self.config.layout_mode == CardLayoutMode.MINI_BADGE and has_artwork
        use_split_poster = self.config.layout_mode == CardLayoutMode.POSTER
        poster_featured = CardRenderer.poster_featured_keys(is_library)
        if use_split_mini:
            visible_stats = CardRenderer.resolve_mini_badge_stats(
                self.report, self.config.selected_stat_keys, has_artwork=True
            )
        elif use_split_poster:
            visible_stats = CardRenderer.resolve_poster_stats(
                self.report, self.config.selected_stat_keys
            )
        else:
            visible_stats = resolve_stat_descriptors(
                self.report, capacity, self.config.selected_stat_keys
            )
        visible_keys = {stat.key for stat in visible_stats}
        selected_keys = (
            visible_keys
            if self.config.selected_stat_keys is None
            else set(self.config.selected_stat_keys)
        )
        self._reset_stats_button.set_sensitive(self.config.selected_stat_keys is not None)
        compact_visible = 0
        highlight_visible = 0
        rail_visible = 0
        if use_split_mini:
            desc_markup = translate_markup(
                "ui.analytics.stats_limit_split",
                compact=CardRenderer.MINI_BADGE_COMPACT_CAPACITY,
                highlights=CardRenderer.MINI_BADGE_HIGHLIGHT_CAPACITY,
            )
            if self._stats_desc_label is not None:
                self._stats_desc_label.set_markup(desc_markup)
                self._stats_desc_label.set_visible(True)
            compact_visible = sum(1 for k in visible_keys if CardRenderer.is_compact_stat(k))
            highlight_visible = len(visible_keys) - compact_visible
        elif use_split_poster:
            desc_key = (
                "ui.analytics.stats_limit_poster_library"
                if is_library
                else "ui.analytics.stats_limit_poster"
            )
            desc_markup = translate_markup(desc_key, rail=CardRenderer.POSTER_RAIL_CAPACITY)
            if self._stats_desc_label is not None:
                self._stats_desc_label.set_markup(desc_markup)
                self._stats_desc_label.set_visible(True)
            rail_visible = sum(1 for k in visible_keys if k not in poster_featured)
        else:
            desc_text = translate_plural("ui.analytics.stats_limit", capacity)
            if self._stats_desc_label is not None:
                self._stats_desc_label.set_text(desc_text)
                self._stats_desc_label.set_visible(True)
        was_updating = self._is_updating_controls
        self._is_updating_controls = True
        try:
            for key, row in self._stat_switch_rows.items():
                row.set_visible(key in available)
                row.set_active(key in selected_keys)
                if use_split_mini:
                    can_enable = (
                        compact_visible < CardRenderer.MINI_BADGE_COMPACT_CAPACITY
                        if CardRenderer.is_compact_stat(key)
                        else highlight_visible < CardRenderer.MINI_BADGE_HIGHLIGHT_CAPACITY
                    )
                elif use_split_poster:
                    can_enable = (
                        True
                        if key in poster_featured
                        else rail_visible < CardRenderer.POSTER_RAIL_CAPACITY
                    )
                else:
                    can_enable = len(visible_keys) < capacity
                row.set_sensitive(key in selected_keys or can_enable)
                row.set_tooltip_text(
                    translate("ui.analytics.stats_hidden")
                    if key in selected_keys - visible_keys
                    else None
                )
        finally:
            self._is_updating_controls = was_updating

    def _sync_controls(self) -> None:
        """Update combo rows according to current analytics card configuration."""
        self._is_updating_controls = True
        try:
            layout_map = {
                CardLayoutMode.POSTER: 0,
                CardLayoutMode.SPEC_SHEET: 1,
                CardLayoutMode.MINI_BADGE: 2,
            }
            self.layout_row.set_selected(layout_map.get(self.config.layout_mode, 0))

            self.show_username_switch_row.set_active(self.config.show_username)
            self.username_entry_row.set_visible(self.config.show_username)
            self.username_entry_row.set_text(self.config.username)
            self.watermark_switch_row.set_active(self.config.show_watermark)
            self.show_title_switch_row.set_active(self.config.show_game_title)
            self.text_shadow_switch_row.set_active(self.config.text_shadow)
            pos_map = {"bottom_left": 0, "top_left": 1, "center": 2}
            self.title_position_row.set_selected(pos_map.get(self.config.title_position, 0))
            size_map = {"small": 0, "medium": 1, "large": 2}
            self.title_size_row.set_selected(size_map.get(self.config.title_size, 1))

            self._update_artwork_source_model()
            self.custom_file_action_row.set_visible(self._artwork_source_index == 2)
            if self._custom_file_path:
                self.custom_file_action_row.set_subtitle(
                    safe_markup_escape(
                        translate(
                            "ui.analytics.artwork.custom_file_subtitle",
                            filename=self._custom_file_path.name,
                        )
                    )
                )

            is_artwork_active = self._artwork_source_index != 3
            self.art_scale_row.set_visible(is_artwork_active)
            self.art_offset_x_row.set_visible(is_artwork_active)
            self.art_offset_y_row.set_visible(is_artwork_active)
            self.art_reset_row.set_visible(is_artwork_active)
            self.art_scale_row.set_value(self.config.artwork_scale)
            self.art_offset_x_row.set_value(self.config.artwork_offset_x)
            self.art_offset_y_row.set_value(self.config.artwork_offset_y)

            self._sync_color_buttons_from_theme()

            font_family_map = {opt[0]: idx for idx, opt in enumerate(self._font_options)}
            self.font_family_row.set_selected(font_family_map.get(self.config.theme.font_family, 0))
            self.export_format_row.set_selected(1 if self.config.export_format == "svg" else 0)
            self.export_scale_row.set_selected(1 if self.config.export_scale == 2 else 0)
            self.export_scale_row.set_visible(self.config.export_format == "png")
        finally:
            self._is_updating_controls = False

    def _apply_palette(self, palette: CardTheme) -> None:
        overrides = self._color_overrides.copy()
        self.config.theme = replace(
            palette,
            name=f"{palette.name} (Custom)" if overrides else palette.name,
            font_family=self.config.theme.font_family,
            bg_gradient=(
                overrides.pop("bg_start", palette.bg_gradient[0]),
                overrides.pop("bg_end", palette.bg_gradient[1]),
            ),
            **overrides,
        )
        self._sync_color_buttons_from_theme()
        self.queue_render()

    def _apply_custom_theme(self, **overrides: RGBA) -> None:
        self._color_overrides.update(overrides)
        self._apply_palette(self._theme_selection.palette)

    def _on_custom_bg_start_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_start = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(bg_start=new_start)

    def _on_custom_bg_end_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_end = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(bg_end=new_end)

    def _on_custom_card_surface_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_surface = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(card_surface=new_surface)

    def _on_custom_accent_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_accent = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(primary_accent=new_accent)

    def _on_custom_secondary_accent_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_sec_accent = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(secondary_accent=new_sec_accent)

    def _on_custom_text_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_text = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(text_primary=new_text)

    def _on_custom_text_muted_changed(self, gdk_rgba: Gdk.RGBA) -> None:
        if self._is_updating_controls:
            return
        new_muted = RGBA(gdk_rgba.red, gdk_rgba.green, gdk_rgba.blue, gdk_rgba.alpha)
        self._apply_custom_theme(text_muted=new_muted)

    def _on_artwork_scale_changed(self, spin: Adw.SpinRow, _param: Any = None) -> None:
        """Handle user adjustments to artwork zoom scale."""
        if self._is_updating_controls:
            return
        val = spin.get_value()
        self.config.artwork_scale = round(float(val), 2)
        self.queue_render()

    def _on_artwork_offset_x_changed(self, spin: Adw.SpinRow, _param: Any = None) -> None:
        """Handle user adjustments to artwork horizontal pan offset."""
        if self._is_updating_controls:
            return
        val = spin.get_value()
        self.config.artwork_offset_x = round(float(val), 1)
        self.queue_render()

    def _on_artwork_offset_y_changed(self, spin: Adw.SpinRow, _param: Any = None) -> None:
        """Handle user adjustments to artwork vertical pan offset."""
        if self._is_updating_controls:
            return
        val = spin.get_value()
        self.config.artwork_offset_y = round(float(val), 1)
        self.queue_render()

    def _on_reset_artwork_framing(self) -> None:
        """Reset artwork zoom scale and focal offsets to defaults."""
        self.art_scale_row.set_value(1.0)
        self.art_offset_x_row.set_value(0.0)
        self.art_offset_y_row.set_value(0.0)

    def get_active_cover_pixbuf(self) -> GdkPixbuf.Pixbuf | None:
        """Resolve current active artwork pixbuf based on user selected source mode."""
        if self._artwork_source_index == 0:
            return self._library_banner_pixbuf or self._cover_pixbuf
        if self._artwork_source_index == 1:
            return self._cover_pixbuf or self._library_banner_pixbuf
        if self._artwork_source_index == 2:
            return self._custom_file_pixbuf
        return None

    def _on_artwork_source_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        sel = row.get_selected()
        if not 0 <= sel < len(self._artwork_source_modes):
            return
        self._artwork_source_index = self._artwork_source_modes[sel]
        self.custom_file_action_row.set_visible(self._artwork_source_index == 2)
        is_artwork_active = self._artwork_source_index != 3
        self.art_scale_row.set_visible(is_artwork_active)
        self.art_offset_x_row.set_visible(is_artwork_active)
        self.art_offset_y_row.set_visible(is_artwork_active)
        self.art_reset_row.set_visible(is_artwork_active)

        # Immediately open file picker if Custom Image File is chosen
        if self._artwork_source_index == 2:
            self._pick_custom_image_file()

        if self._is_waiting_for_game_cover():
            self._arm_cover_fallback_timer(self._cover_task_id)
        else:
            self._cancel_cover_fallback_timer()

        # Update stat chips capacity based on artwork presence
        self._sync_layout_controls()
        self._update_canvas_cursor()
        self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
        self.queue_render()

    def _pick_custom_image_file(self) -> None:
        """Open native Gtk.FileDialog to choose arbitrary local artwork for the card."""
        root_win = self.get_root()
        parent_win = root_win if isinstance(root_win, Gtk.Window) else None
        if not parent_win:
            return

        file_filter = Gtk.FileFilter()
        file_filter.set_name(translate("ui.analytics.artwork.custom_picker_filter"))
        file_filter.add_mime_type("image/png")
        file_filter.add_mime_type("image/jpeg")
        file_filter.add_mime_type("image/webp")

        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(file_filter)

        dialog = Gtk.FileDialog(
            title=translate("ui.analytics.artwork.custom_picker_title"),
            filters=filters,
        )

        def _on_open_finish(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            if self._is_destroyed:
                return
            try:
                gfile = dlg.open_finish(result)
            except Exception as e:
                logger.debug("Failed opening custom card artwork: %s", e)
                return
            raw_path = gfile.get_path() if gfile else None
            if not raw_path:
                return
            chosen_path = Path(raw_path)
            self._custom_file_task_id += 1
            ticket = self._custom_file_task_id

            def load() -> GdkPixbuf.Pixbuf | None:
                return GdkPixbuf.Pixbuf.new_from_file(raw_path)

            def loaded(pixbuf: GdkPixbuf.Pixbuf | None) -> None:
                if self._is_destroyed or ticket != self._custom_file_task_id or pixbuf is None:
                    return
                self._custom_file_path = chosen_path
                self._custom_file_pixbuf = pixbuf
                self.custom_file_action_row.set_subtitle(
                    safe_markup_escape(
                        translate(
                            "ui.analytics.artwork.custom_file_subtitle", filename=chosen_path.name
                        )
                    )
                )
                self._theme_selection.set_artwork(self.get_active_cover_pixbuf())
                self._sync_layout_controls()
                self.queue_render()

            def failed(error: Exception) -> None:
                logger.debug("Failed loading custom card artwork: %s", error)

            run_in_background(load, loaded, failed)

        dialog.open(parent_win, None, _on_open_finish)

    def _on_stat_chip_toggled(self, key: str) -> None:
        if self._is_updating_controls:
            return
        switch = self._stat_switch_rows.get(key)
        if not switch:
            return
        if self.config.selected_stat_keys is None:
            self.config.selected_stat_keys = (
                [stat.key for stat in resolve_stat_descriptors(self.report)] if self.report else []
            )
        is_active = switch.get_active()
        if is_active and key not in self.config.selected_stat_keys:
            self.config.selected_stat_keys.append(key)
        elif not is_active and key in self.config.selected_stat_keys:
            self.config.selected_stat_keys.remove(key)
        self._sync_layout_controls()
        self.queue_render()

    def _on_reset_stats(self, _button: Gtk.Button) -> None:
        self.config.selected_stat_keys = None
        self._sync_layout_controls()
        self.queue_render()

    def _on_show_username_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.config.show_username = switch.get_active()
        self.username_entry_row.set_visible(self.config.show_username)
        self.queue_render()

    def _on_username_changed(self, entry: Adw.EntryRow) -> None:
        if self._is_updating_controls:
            return
        self.config.username = entry.get_text().strip()
        self.queue_render()

    def _on_text_shadow_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.config.text_shadow = switch.get_active()
        self.queue_render()

    def _on_reset_colors(self, _button: Gtk.Button) -> None:
        """Restore color overrides to the currently selected theme preset or derived palette."""
        self._color_overrides.clear()
        self._apply_palette(self._theme_selection.palette)

    def _on_watermark_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.config.show_watermark = switch.get_active()
        self.queue_render()

    def _on_show_title_toggled(self, switch: Adw.SwitchRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        self.config.show_game_title = switch.get_active()
        self._sync_layout_controls()
        self.queue_render()

    def _on_title_position_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        pos_list = ["bottom_left", "top_left", "center"]
        idx = row.get_selected()
        if 0 <= idx < len(pos_list):
            self.config.title_position = pos_list[idx]
            self.queue_render()

    def _on_title_size_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        size_list = ["small", "medium", "large"]
        idx = row.get_selected()
        if 0 <= idx < len(size_list):
            self.config.title_size = size_list[idx]
            self.queue_render()

    def _on_layout_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        idx = row.get_selected()
        layouts = [CardLayoutMode.POSTER, CardLayoutMode.SPEC_SHEET, CardLayoutMode.MINI_BADGE]
        if 0 <= idx < len(layouts):
            self.config.layout_mode = layouts[idx]
            self._sync_layout_controls()
            self._sync_color_buttons_from_theme()
            self._apply_zoom()
            self.queue_render()

    def _on_theme_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if not self._is_destroyed:
            self._theme_selection.select(row.get_selected())

    def _on_palette_changed(
        self, selection: AnalyticsThemeSelection, selection_changed: bool
    ) -> None:
        if selection_changed:
            self._color_overrides.clear()
        self.theme_row.set_selected(selection.selected)
        self._apply_palette(selection.palette)

    def _on_font_family_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        idx = row.get_selected()
        if 0 <= idx < len(self._font_options):
            font_family = self._font_options[idx][0]
            self.config.theme.font_family = font_family
            self.queue_render()

    def _on_export_format_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        formats = ["png", "svg"]
        idx = row.get_selected()
        if 0 <= idx < len(formats):
            self.config.export_format = formats[idx]
            self.export_scale_row.set_visible(self.config.export_format == "png")

    def _on_export_scale_selected(self, row: Adw.ComboRow, _param: Any) -> None:
        if self._is_updating_controls:
            return
        scales = [1, 2]
        idx = row.get_selected()
        if 0 <= idx < len(scales):
            self.config.export_scale = scales[idx]

    def _on_preview_draw(
        self,
        _area: Gtk.DrawingArea,
        cr: cairo.Context,
        width: int,
        height: int,
    ) -> None:
        """Draw the rendered offscreen card surface scaled to the current preview canvas size."""
        surface = self._preview_surface
        if surface is None or width <= 0 or height <= 0:
            return
        sw = surface.get_width()
        sh = surface.get_height()
        if sw <= 0 or sh <= 0:
            return
        cr.save()
        cr.scale(width / sw, height / sh)
        cr.set_source_surface(surface, 0, 0)
        cr.get_source().set_filter(cairo.FILTER_GOOD)
        cr.paint()
        cr.restore()

    def _on_preview_viewport_resized(self, *_args: Any) -> None:
        """Recompute fit-relative preview size when the preview viewport resizes."""
        if self._is_destroyed:
            return
        size = (self.preview_scrolled.get_width(), self.preview_scrolled.get_height())
        if size[0] <= 0 or size[1] <= 0 or size == self._last_viewport_size:
            return
        self._last_viewport_size = size
        self._apply_zoom()

    def _render_preview_now(self) -> None:
        """Render the current analytics card surface and schedule a canvas repaint."""
        if not self.report or self._is_destroyed or self._is_waiting_for_game_cover():
            return
        try:
            active_cover = self.get_active_cover_pixbuf()
            self._preview_surface = CardRenderer.render_to_surface(
                self.report, self.config, active_cover
            )
            self._apply_zoom()
            self.preview_canvas.queue_draw()
        except Exception as e:
            logger.debug("Failed rendering card studio preview: %s", e)

    def queue_render(self) -> None:
        """Coalesce rapid updates into a single render pass at up to ~60Hz."""
        if self._debounce_timer_id > 0 or self._is_destroyed:
            return

        def _do_render() -> bool:
            self._debounce_timer_id = 0
            if getattr(self, "_is_destroyed", False):
                return False
            self._render_preview_now()
            return False

        self._debounce_timer_id = GLib.timeout_add(16, _do_render)

    def _on_destroy(self, *_args: Any) -> None:
        """Cancel pending render timers and release preview resources on widget destruction."""
        if self._is_destroyed:
            return
        self._is_destroyed = True
        self._cover_task_id += 1
        self._custom_file_task_id += 1
        self._cover_loading = False
        self._cancel_cover_fallback_timer()
        self._theme_selection.disconnect(self._theme_handler_id)
        if self._owns_theme_selection:
            self._theme_selection.close()
        cover_unsub = getattr(self, "_cover_unsubscribe", None)
        self._cover_unsubscribe = None
        if cover_unsub is not None:
            cover_unsub()
        if self._debounce_timer_id > 0:
            GLib.source_remove(self._debounce_timer_id)
            self._debounce_timer_id = 0
        for obj, hid in self._viewport_signal_handlers:
            if obj.handler_is_connected(hid):
                obj.disconnect(hid)
        self._viewport_signal_handlers.clear()
        for attr in ("drag_gesture", "scroll_controller"):
            controller = getattr(self, attr, None)
            if controller is not None:
                setattr(self, attr, None)
                try:
                    self.preview_canvas.remove_controller(controller)
                except Exception as exc:
                    logger.debug("Error removing card studio controller %s: %s", attr, exc)
                controller.run_dispose()
        self.report = None
        self._cover_pixbuf = None
        self._library_banner_pixbuf = None
        self._custom_file_pixbuf = None
        self._custom_file_path = None
        self._preview_surface = None
        self.preview_canvas.set_draw_func(None)

    def zoom_in(self) -> None:
        """Zoom into preview canvas by 25% up to 250%."""
        if self._zoom_level < 2.5:
            self._zoom_level = min(2.5, round(self._zoom_level + 0.25, 2))
            self._apply_zoom()

    def zoom_out(self) -> None:
        """Zoom out of preview canvas by 25% down to 50%."""
        if self._zoom_level > 0.5:
            self._zoom_level = max(0.5, round(self._zoom_level - 0.25, 2))
            self._apply_zoom()

    def reset_zoom(self) -> None:
        """Reset preview zoom to default scale (100%)."""
        self._zoom_level = 1.0
        self._apply_zoom()

    def _compute_preview_dimensions(self) -> tuple[int, int]:
        """Compute preview canvas pixel dimensions relative to the available preview viewport."""
        base_w, base_h = CardRenderer.DIMENSIONS.get(self.config.layout_mode, (1200, 675))
        vp_w = self.preview_scrolled.get_width()
        vp_h = self.preview_scrolled.get_height()
        if vp_w > 16 and vp_h > 16:
            avail_w = vp_w - 8
            avail_h = vp_h - 8
            fit_scale = min(avail_w / base_w, avail_h / base_h)
        else:
            fit_scale = 0.5
        scale = fit_scale * self._zoom_level
        return max(1, int(round(base_w * scale))), max(1, int(round(base_h * scale)))

    def _update_canvas_cursor(self, *, dragging: bool = False) -> None:
        """Set appropriate grab cursor when artwork panning is available."""
        if self._artwork_source_index != 3:
            self.preview_canvas.set_cursor_from_name("grabbing" if dragging else "grab")
        else:
            self.preview_canvas.set_cursor_from_name(None)

    def _apply_zoom(self) -> None:
        """Apply zoom transformation to preview canvas dimensions and label."""
        self.btn_zoom_reset.set_label(f"{int(round(self._zoom_level * 100))}%")
        self.btn_zoom_out.set_sensitive(self._zoom_level > 0.5)
        self.btn_zoom_in.set_sensitive(self._zoom_level < 2.5)

        req_w, req_h = self._compute_preview_dimensions()
        if (
            self.preview_canvas.get_content_width() != req_w
            or self.preview_canvas.get_content_height() != req_h
        ):
            self.preview_canvas.set_content_width(req_w)
            self.preview_canvas.set_content_height(req_h)
            self.preview_canvas.queue_draw()

        self._update_canvas_cursor()

    def _drag_canvas_scale(self) -> tuple[float, float]:
        """Return card-pixels-per-preview-pixel ratio for 1:1 interactive artwork panning."""
        base_w, base_h = CardRenderer.DIMENSIONS.get(self.config.layout_mode, (1200, 675))
        disp_w = self.preview_canvas.get_width() or self.preview_canvas.get_content_width()
        disp_h = self.preview_canvas.get_height() or self.preview_canvas.get_content_height()
        if disp_w > 0 and disp_h > 0:
            return base_w / disp_w, base_h / disp_h
        return 2.0, 2.0

    def _on_canvas_scroll(
        self,
        _controller: Gtk.EventControllerScroll,
        _dx: float,
        dy: float,
    ) -> bool:
        """Scroll wheel adjusts artwork zoom scale when hovering canvas at 100% zoom."""
        if self._zoom_level > 1.0 or self._artwork_source_index == 3:
            return False
        # dy > 0: scroll down (zoom out), dy < 0: scroll up (zoom in)
        delta = -0.05 if dy > 0 else 0.05
        new_scale = max(0.2, min(5.0, round(self.config.artwork_scale + delta, 2)))
        if new_scale != self.config.artwork_scale:
            self.config.artwork_scale = new_scale
            self._is_updating_controls = True
            try:
                self.art_scale_row.set_value(new_scale)
            finally:
                self._is_updating_controls = False
            self.queue_render()
            return True
        return False

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, _start_x: float, _start_y: float) -> None:
        """Record artwork pan offsets at drag inception."""
        if self._artwork_source_index != 3:
            self._artwork_drag_start_offset[0] = self.config.artwork_offset_x
            self._artwork_drag_start_offset[1] = self.config.artwork_offset_y
            self._update_canvas_cursor(dragging=True)

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, offset_x: float, offset_y: float) -> None:
        """Interactive artwork framing pan with live preview redraws."""
        if self._artwork_source_index != 3:
            scale_x, scale_y = self._drag_canvas_scale()
            new_ox = round(
                max(
                    -1000.0,
                    min(1000.0, self._artwork_drag_start_offset[0] + offset_x * scale_x),
                ),
                1,
            )
            new_oy = round(
                max(
                    -1000.0,
                    min(1000.0, self._artwork_drag_start_offset[1] + offset_y * scale_y),
                ),
                1,
            )
            if new_ox == self.config.artwork_offset_x and new_oy == self.config.artwork_offset_y:
                return
            self.config.artwork_offset_x = new_ox
            self.config.artwork_offset_y = new_oy
            self._is_updating_controls = True
            try:
                self.art_offset_x_row.set_value(new_ox)
                self.art_offset_y_row.set_value(new_oy)
            finally:
                self._is_updating_controls = False
            self.queue_render()

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, _offset_x: float, _offset_y: float) -> None:
        """Restore hover cursor when drag completes and ensure final artwork pan is rendered."""
        self._update_canvas_cursor(dragging=False)
        if self._artwork_source_index != 3:
            self.queue_render()
