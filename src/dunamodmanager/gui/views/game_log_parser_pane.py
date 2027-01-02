"""Dedicated full-page diagnostic feed and crash triage view."""

import logging
import math
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, GLib, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GameSelected, event_bus
from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.models.game_logs import (
    DiagnosticSessionReport,
    LogEntry,
    LogLevel,
    LogTimeWindow,
)
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.logging.export_util import LogExportUtil
from dunamodmanager.gui.components.logging.level_filter_bar import LogLevelFilterBar
from dunamodmanager.gui.components.logging.pagination import LogPaginationBar
from dunamodmanager.gui.components.logging.search_bar import LogSearchBar
from dunamodmanager.gui.menus.wrapping import COMPACT_MENU_CLASS
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import open_path
from dunamodmanager.gui.utils.text_overflow import create_wrapping_menu_label

logger = logging.getLogger(__name__)

# Time window dropdown presets
_TIME_WINDOW_KEYS: list[tuple[str, LogTimeWindow]] = [
    ("ui.game_log_parser.time_windows.latest_session", LogTimeWindow.LATEST_SESSION),
    ("ui.game_log_parser.time_windows.last_15m", LogTimeWindow.LAST_15M),
    ("ui.game_log_parser.time_windows.last_1h", LogTimeWindow.LAST_1H),
    ("ui.game_log_parser.time_windows.last_24h", LogTimeWindow.LAST_24H),
    ("ui.game_log_parser.time_windows.all_available", LogTimeWindow.ALL),
]


class GameLogParserPane(Gtk.Box):
    """Unified full-page diagnostic feed with live triage, search, and export."""

    PAGE_SIZE: int = 100

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0, **kwargs)
        self.window = window
        self.manager = manager
        self.set_vexpand(True)
        self.add_css_class("background")

        self.current_report: DiagnosticSessionReport | None = None
        self._current_game_id: str | None = None
        self._current_time_window: LogTimeWindow | None = None
        self._export_source_id = 0
        self._all_entries: list[LogEntry] = []
        self._filtered_entries: list[LogEntry] = []
        self._source_names: list[str] = []
        self._selected_source: str = ""
        self.current_page: int = 1
        self._render_generation: int = 0
        self._load_request_id: int = 0
        self._is_updating_dropdown: bool = False
        self._destroyed = False

        # ── HeaderBar ────────────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.game_log_parser.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        self.btn_refresh = icons.create_symbolic_button(
            icons.PARSE_GAME_LOGS,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.game_log_parser.parse_tooltip"),
        )
        self.btn_refresh.connect("clicked", lambda *_: self.load_logs(force_refresh=True))
        self.header_bar.pack_start(self.btn_refresh)

        # Open Folder MenuButton with Popover
        self.btn_open_menu = Gtk.MenuButton()
        self.btn_open_menu.add_css_class("flat")
        self.btn_open_menu.add_css_class("header-icon-btn")
        open_folder_label = translate("ui.game_log_parser.open_folder_tooltip")
        self.btn_open_menu.set_tooltip_text(open_folder_label)
        self.btn_open_menu.update_property([Gtk.AccessibleProperty.LABEL], [open_folder_label])
        self.btn_open_menu.set_child(icons.create_symbolic_icon(icons.OPEN_FOLDER))

        self._folder_popover = Gtk.Popover()
        self._folder_popover.add_css_class(COMPACT_MENU_CLASS)
        self.btn_open_menu.set_popover(self._folder_popover)
        self.header_bar.pack_end(self.btn_open_menu)

        self.btn_export = icons.create_symbolic_button(
            icons.EXPORT_FILE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.game_log_parser.export_tooltip"),
        )
        self.btn_export.connect("clicked", self._on_export_clicked)
        self.header_bar.pack_end(self.btn_export)

        self.append(self.header_bar)

        # ── Search Bar Row ───────────────────────────────────────────────────
        search_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        search_row.set_margin_top(8)
        search_row.set_margin_start(16)
        search_row.set_margin_end(16)
        search_row.set_margin_bottom(6)

        self.search_bar = LogSearchBar(
            placeholder=translate("ui.game_log_parser.search_placeholder"),
            on_search_changed=self._on_search_changed,
        )
        self.search_bar.set_hexpand(True)
        search_row.append(self.search_bar)
        self.append(search_row)

        # ── Toolbar: Level Filters & Dropdowns ───────────────────────────────
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        toolbar.set_margin_start(16)
        toolbar.set_margin_end(16)
        toolbar.set_margin_bottom(8)

        # Left: Level Filters (Critical, Error, Warning active by default)
        self.filter_bar = LogLevelFilterBar(
            default_levels={LogLevel.CRITICAL, LogLevel.ERROR, LogLevel.WARNING},
            on_filter_changed=self._on_filter_changed,
        )
        toolbar.append(self.filter_bar)

        filter_spacer = Gtk.Box()
        filter_spacer.set_hexpand(True)
        toolbar.append(filter_spacer)

        # Right: Source & Time Window Dropdowns + Wrap Toggle
        dropdown_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.source_dropdown = Gtk.DropDown.new_from_strings(
            [translate("ui.game_log_parser.all_sources")]
        )
        self.source_dropdown.connect("notify::selected", self._on_source_selected)
        dropdown_box.append(self.source_dropdown)

        time_labels = [translate(key) for key, _ in _TIME_WINDOW_KEYS]
        self.time_dropdown = Gtk.DropDown.new_from_strings(time_labels)
        self.time_dropdown.set_selected(0)
        self.time_dropdown.connect("notify::selected", self._on_time_window_changed)
        dropdown_box.append(self.time_dropdown)

        self.btn_wrap = Gtk.ToggleButton()
        self.btn_wrap.set_child(icons.create_symbolic_icon(icons.WRAP_TEXT))
        wrap_label = translate("ui.game_log_parser.toggle_wrap_tooltip")
        self.btn_wrap.set_tooltip_text(wrap_label)
        self.btn_wrap.update_property([Gtk.AccessibleProperty.LABEL], [wrap_label])
        self.btn_wrap.set_active(True)
        self.btn_wrap.connect("toggled", self._on_wrap_toggled)
        dropdown_box.append(self.btn_wrap)

        toolbar.append(dropdown_box)
        self.append(toolbar)
        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        # ── Content Stack (Loading, Clean, Feed) ───────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        # 1. Loading page
        loading_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        loading_box.set_valign(Gtk.Align.CENTER)
        loading_box.set_halign(Gtk.Align.CENTER)
        spinner = Gtk.Spinner()
        spinner.set_size_request(36, 36)
        spinner.start()
        loading_box.append(spinner)
        loading_lbl = Gtk.Label(label=translate("ui.game_log_parser.loading_label"))
        loading_lbl.add_css_class("dim-label")
        loading_box.append(loading_lbl)
        self.stack.add_named(loading_box, "loading")

        # 2. Clean State page
        self.clean_status = Adw.StatusPage()
        self.clean_status.set_icon_name(icons.HEALTHY)
        self.clean_status.set_title(translate("ui.game_log_parser.clean_title"))
        self.clean_status.set_description(translate("ui.game_log_parser.clean_desc"))
        self.stack.add_named(self.clean_status, "clean")

        # Unsupported State page
        self.unsupported_status = Adw.StatusPage()
        self.unsupported_status.set_icon_name(icons.DOCUMENT)
        self.unsupported_status.set_title(translate("ui.game_log_parser.unsupported_title"))
        self.unsupported_status.set_description(translate("ui.game_log_parser.unsupported_desc"))
        self.stack.add_named(self.unsupported_status, "unsupported")

        # Error State page
        self.error_status = Adw.StatusPage()
        self.error_status.set_icon_name(icons.WARNING)
        self.error_status.set_title(translate("ui.game_log_parser.error_title"))
        self.error_status.set_description(translate("ui.game_log_parser.error_desc"))
        retry_btn = Gtk.Button(label=translate("ui.common.retry"))
        retry_btn.add_css_class("suggested-action")
        retry_btn.set_halign(Gtk.Align.CENTER)
        retry_btn.connect("clicked", lambda *_: self.load_logs(force_refresh=True))
        self.error_status.set_child(retry_btn)
        self.stack.add_named(self.error_status, "error")

        # 3. Feed view page (mimicking LogsPane TextView)
        feed_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        # Alert Banner Container (for crash signatures / suspect mods)
        self.alert_banner_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.alert_banner_box.set_margin_start(16)
        self.alert_banner_box.set_margin_end(16)
        self.alert_banner_box.set_margin_top(6)
        self.alert_banner_box.set_visible(False)
        feed_container.append(self.alert_banner_box)

        # Top Pagination Bar
        self.top_pager = LogPaginationBar(on_page_changed=self._on_page_changed)
        self.top_pager.set_visible(False)
        feed_container.append(self.top_pager)

        # Scrolled Text View
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_vexpand(True)

        self.text_view = Gtk.TextView(editable=False, monospace=True)
        self.text_view.set_pixels_above_lines(2)
        self.text_view.set_pixels_below_lines(2)
        self.text_view.set_margin_start(12)
        self.text_view.set_margin_end(12)
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._setup_text_tags()
        self._style_manager = Adw.StyleManager.get_default()
        self._dark_handler_id = 0
        self._hc_handler_id = 0
        if self._style_manager is not None:
            self._dark_handler_id = self._style_manager.connect(
                "notify::dark", self._on_style_changed
            )
            self._hc_handler_id = self._style_manager.connect(
                "notify::high-contrast", self._on_style_changed
            )
        self._apply_tag_colors()
        self.scroll.set_child(self.text_view)
        feed_container.append(self.scroll)

        self.stack.add_named(feed_container, "feed")
        self.append(self.stack)

        # Event Bus Subscription for game selection changes
        self._unsub_game = event_bus.subscribe(
            GameSelected,
            lambda _e: self._on_game_selected(),
            dispatch_to_ui=True,
        )

        self.connect("destroy", GameLogParserPane._on_destroy)

    def _on_destroy(self) -> None:
        self.cleanup()

    def _setup_text_tags(self) -> None:
        """Create text formatting tags for log levels, timestamps, and sources."""
        buffer = self.text_view.get_buffer()
        buffer.create_tag("level_debug", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_info", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_warning", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_error", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_critical", weight=Pango.Weight.BOLD)
        buffer.create_tag("timestamp")
        buffer.create_tag("source", weight=Pango.Weight.BOLD)
        buffer.create_tag("tag")
        buffer.create_tag("traceback")

    def _get_tag_palette(self) -> dict[str, str]:
        """Return WCAG AA theme-aware foreground colors for diagnostic log tags."""
        from dunamodmanager.gui.components.logging.log_theme import get_log_tag_palette

        return get_log_tag_palette(
            getattr(self, "_style_manager", None), include_source_and_tag=True
        )

    def _apply_tag_colors(self) -> None:
        """Update text tag foreground colors for the active Light/Dark/High-Contrast scheme."""
        from dunamodmanager.gui.components.logging.log_theme import apply_log_tag_colors

        apply_log_tag_colors(self.text_view, self._get_tag_palette())

    def _on_style_changed(self, *_args: object) -> None:
        """React to Adw.StyleManager dark or high-contrast changes."""
        if not self._destroyed:
            self._apply_tag_colors()

    def _on_wrap_toggled(self, btn: Gtk.ToggleButton) -> None:
        """Toggles soft wrapping on the text view."""
        mode = Gtk.WrapMode.WORD_CHAR if btn.get_active() else Gtk.WrapMode.NONE
        self.text_view.set_wrap_mode(mode)

    def _get_active_game_id(self) -> str:
        """Returns the active game ID from configuration."""
        return config.get_active_game_id()

    def _on_game_selected(self) -> None:
        """Handles game switch event."""
        if self._destroyed:
            return
        self.reset_view_state()
        if (
            hasattr(self.window, "stack")
            and self.window.stack
            and self.window.stack.get_visible_child_name() == "game_logs"
        ):
            self.load_logs()

    def load_logs(self, force_refresh: bool = False, retain_page: bool = False) -> None:
        """Asynchronously loads, discovers, and parses game logs off the UI thread."""
        if self._destroyed:
            return
        game_id = self._get_active_game_id()

        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.find_plugin(game_id)
        if not plugin or (not plugin.game_log_dirs and not plugin.mod_log_dirs):
            self._load_request_id += 1
            self.btn_refresh.set_sensitive(False)
            self.stack.set_visible_child_name("unsupported")
            return

        idx = self.time_dropdown.get_selected()
        time_window = (
            _TIME_WINDOW_KEYS[idx][1]
            if 0 <= idx < len(_TIME_WINDOW_KEYS)
            else LogTimeWindow.LATEST_SESSION
        )

        # 0ms Instant Cache Display
        if not force_refresh:
            # If we already have entries rendered for this game and report, retain them
            if (
                self.current_report is not None
                and self._current_game_id == game_id
                and self._current_time_window == time_window
            ):
                self.btn_refresh.set_sensitive(True)
                return

        self._load_request_id += 1
        req_id = self._load_request_id
        if not force_refresh:
            cached = self.manager.get_cached_game_logs(game_id, time_window=time_window)
            if cached is not None:
                self._current_game_id = game_id
                self._current_time_window = time_window
                self.btn_refresh.set_sensitive(True)
                self._render_report(cached, retain_page=retain_page)
                return

        self.stack.set_visible_child_name("loading")
        self.btn_refresh.set_sensitive(False)

        def _task() -> DiagnosticSessionReport:
            return self.manager.analyze_game_logs(
                game_id,
                time_window=time_window,
                force_refresh=force_refresh,
            )

        def _on_success(report: DiagnosticSessionReport) -> None:
            if (
                self._destroyed
                or req_id != self._load_request_id
                or game_id != self._get_active_game_id()
            ):
                return
            self.btn_refresh.set_sensitive(True)
            self._current_game_id = game_id
            self._current_time_window = time_window
            self._render_report(report, retain_page=retain_page)

        def _on_error(exc: Exception) -> None:
            if (
                self._destroyed
                or req_id != self._load_request_id
                or game_id != self._get_active_game_id()
            ):
                return
            self.btn_refresh.set_sensitive(True)
            logger.exception("Failed to analyze game logs: %s", exc)
            err_detail = str(exc) or type(exc).__name__
            self.error_status.set_description(
                translate_markup("ui.game_log_parser.error_desc_detail", error=err_detail)
            )
            self.top_pager.set_visible(False)
            self.stack.set_visible_child_name("error")

        run_in_background(_task, on_success=_on_success, on_error=_on_error)

    def _render_report(self, report: DiagnosticSessionReport, retain_page: bool = False) -> None:
        """Renders parsed report events and updates metrics."""
        self.current_report = report
        self._all_entries = report.entries

        # Update Filter Bar counters
        counts: dict[LogLevel | str, int] = {
            LogLevel.CRITICAL: report.critical_count,
            LogLevel.ERROR: report.error_count,
            LogLevel.WARNING: report.warning_count,
            LogLevel.INFO: report.info_count,
            LogLevel.DEBUG: report.debug_count,
        }
        self.filter_bar.set_counts(counts)

        # Update Source Dropdown
        sources = {e.source_file for e in report.entries if e.source_file}
        self._source_names = sorted(sources)
        all_sources_label = translate("ui.game_log_parser.all_sources_count", count=len(sources))
        source_items = [all_sources_label] + self._source_names
        self._is_updating_dropdown = True
        try:
            self.source_dropdown.set_model(Gtk.StringList.new(source_items))
            self.source_dropdown.set_selected(0)
            self._selected_source = ""
        finally:
            self._is_updating_dropdown = False

        # Update Discovered Folders Popover
        self._update_folder_popover(report.sources)

        # Update Alert Banner (Crash / Suspect Mod)
        self._render_alert_banner(report)

        # Render filtered entries into text view
        self._render_filtered_entries(retain_page=retain_page)

    def _update_folder_popover(self, sources: list[dict[str, Any]]) -> None:
        """Resolve directories off-loop before publishing their controls."""
        request_id = self._load_request_id
        game_id = self._get_active_game_id()

        def loaded(entries: list[tuple[str, Path]]) -> None:
            if (
                not self._destroyed
                and request_id == self._load_request_id
                and game_id == self._get_active_game_id()
            ):
                self._set_folder_entries(entries)

        if not sources:
            loaded([])
            return
        run_in_background(
            lambda: self._resolve_folder_entries(sources),
            loaded,
            lambda error: logger.warning("Failed resolving game log directories: %s", error),
        )

    @staticmethod
    def _resolve_folder_entries(sources: list[dict[str, Any]]) -> list[tuple[str, Path]]:
        seen_dirs: set[Path] = set()
        entries: list[tuple[str, Path]] = []
        for source in sources:
            path = source.get("path")
            if not path:
                continue
            path = Path(path)
            folder = path if path.is_dir() else path.parent
            if folder not in seen_dirs and folder.exists():
                seen_dirs.add(folder)
                category = str(source.get("category", "log")).capitalize()
                entries.append((f"{category}: {folder.name} ({folder})", folder))
        return entries

    def _set_folder_entries(self, dir_entries: list[tuple[str, Path]]) -> None:
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        vbox.set_margin_start(8)
        vbox.set_margin_end(8)
        vbox.set_margin_top(8)
        vbox.set_margin_bottom(8)

        if not dir_entries:
            empty_lbl = Gtk.Label(label=translate("ui.game_log_parser.no_dirs_found"))
            empty_lbl.add_css_class("dim-label")
            vbox.append(empty_lbl)
        else:
            for display_name, folder_path in dir_entries:
                btn = Gtk.Button(child=create_wrapping_menu_label(display_name))
                btn.add_css_class("flat")
                btn.update_property([Gtk.AccessibleProperty.LABEL], [display_name])
                btn.connect(
                    "clicked",
                    lambda _, fp=folder_path: (
                        self._folder_popover.popdown(),
                        open_path(fp),
                    ),
                )
                vbox.append(btn)

        self._folder_popover.set_child(vbox)

    def _filter_entry(self, entry: LogEntry) -> bool:
        """Filters an entry according to severity toggles, source filter, and search text."""
        active_levels = self.filter_bar.get_active_levels()
        if entry.severity not in active_levels:
            return False

        if self._selected_source and entry.source_file != self._selected_source:
            return False

        query = self.search_bar.get_text().lower().strip()
        if query:
            in_msg = query in entry.message.lower()
            in_tag = query in (entry.tag or "").lower()
            in_tb = query in entry.full_traceback_text.lower()
            if not (in_msg or in_tag or in_tb):
                return False

        return True

    def _render_filtered_entries(self, retain_page: bool = False) -> None:
        """Filters entries in-memory and renders the active page."""
        matching = [e for e in self._all_entries if self._filter_entry(e)]
        self._filtered_entries = matching
        if not retain_page:
            self.current_page = 1

        # Switch to clean view if no matching entries and no active report errors
        has_crit_or_err = False
        if self.current_report:
            has_crit_or_err = (
                self.current_report.critical_count + self.current_report.error_count
            ) > 0

        query = self.search_bar.get_text().lower().strip()
        if not matching and not has_crit_or_err and not query and not self._selected_source:
            self.stack.set_visible_child_name("clean")
            self.top_pager.set_visible(False)
            return

        self.stack.set_visible_child_name("feed")
        self._populate_current_page()

    def _populate_current_page(self) -> None:
        """Populates the text view buffer with current page entries."""
        total_entries = len(self._filtered_entries)
        total_pages = max(1, math.ceil(total_entries / self.PAGE_SIZE))
        self.current_page = max(1, min(self.current_page, total_pages))

        # Update top pagination controls whenever entries exist
        show_pagers = total_entries > 0
        self.top_pager.set_visible(show_pagers)
        if show_pagers:
            self.top_pager.update_pagination(
                self.current_page, total_pages, total_entries, self.PAGE_SIZE
            )

        start_idx = (self.current_page - 1) * self.PAGE_SIZE
        end_idx = start_idx + self.PAGE_SIZE
        page_entries = self._filtered_entries[start_idx:end_idx]

        buffer = self.text_view.get_buffer()
        buffer.set_text("")
        for entry in page_entries:
            self._insert_entry_into_buffer(entry)

        # Scroll to top of view
        adj = self.scroll.get_vadjustment()
        adj.set_value(0.0)

    def _on_page_changed(self, page: int) -> None:
        """Invoked when top or bottom pagination bar changes page."""
        self.current_page = page
        self._populate_current_page()

    def _insert_entry_into_buffer(self, entry: LogEntry) -> None:
        """Inserts a structured LogEntry into the TextBuffer matching LogsPane format."""
        buffer = self.text_view.get_buffer()
        end = buffer.get_end_iter()

        # 1. Monospace Timestamp (dim)
        ts_str = self._format_timestamp(entry)
        buffer.insert_with_tags_by_name(end, f"{ts_str}  ", "timestamp")
        end = buffer.get_end_iter()

        # 2. Level Badge (bold colored text)
        lvl_key = f"level_{entry.severity.value.lower()}"
        lvl_text = f"[{entry.severity.value}]".ljust(10)
        buffer.insert_with_tags_by_name(end, f"{lvl_text} ", lvl_key)
        end = buffer.get_end_iter()

        # 3. Source File (accent bold)
        if entry.source_file:
            buffer.insert_with_tags_by_name(end, f"[{entry.source_file}]  ", "source")
            end = buffer.get_end_iter()

        # 4. Component Tag (if present)
        if entry.tag:
            buffer.insert_with_tags_by_name(end, f"[{entry.tag}]  ", "tag")
            end = buffer.get_end_iter()

        # 5. Message Text
        buffer.insert(end, f"{entry.message}\n")
        end = buffer.get_end_iter()

        # 6. Traceback Frames (indented dim lines)
        if entry.has_traceback:
            for tb_line in entry.traceback_lines:
                buffer.insert_with_tags_by_name(end, f"    {tb_line}\n", "traceback")
                end = buffer.get_end_iter()

    def _render_alert_banner(self, report: DiagnosticSessionReport) -> None:
        """Constructs a high-visibility alert banner if crash or suspect mods are identified."""
        while True:
            child = self.alert_banner_box.get_first_child()
            if child is None:
                break
            self.alert_banner_box.remove(child)

        if not report.crash_signature and not report.suspect_mods:
            self.alert_banner_box.set_visible(False)
            return

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        card.add_css_class("card")
        card.add_css_class("log-alert-card")
        card.set_margin_top(4)
        card.set_margin_bottom(4)

        if report.crash_signature:
            sig = report.crash_signature
            row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            icon = icons.create_symbolic_icon(icons.ERROR)
            icon.add_css_class("accent-error")
            row.append(icon)
            if sig.faulting_module:
                markup_text = translate_markup(
                    "ui.game_log_parser.alert.crash_in_module",
                    pattern=sig.pattern_name,
                    module=sig.faulting_module,
                )
            else:
                markup_text = translate_markup(
                    "ui.game_log_parser.alert.crash_pattern",
                    pattern=sig.pattern_name,
                )
            lbl = Gtk.Label()
            lbl.set_markup(markup_text)
            lbl.set_halign(Gtk.Align.START)
            lbl.set_wrap(True)
            row.append(lbl)
            card.append(row)

        if report.suspect_mods:
            for mod in report.suspect_mods:
                row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
                icon = icons.create_symbolic_icon(icons.WARNING)
                icon.add_css_class("accent-warning")
                row.append(icon)
                lbl = Gtk.Label()
                lbl.set_markup(
                    translate_markup(
                        "ui.game_log_parser.alert.suspect_mod",
                        mod_name=mod.mod_name,
                        file=mod.faulting_file,
                    )
                )
                lbl.set_halign(Gtk.Align.START)
                lbl.set_wrap(True)
                row.append(lbl)
                card.append(row)

        self.alert_banner_box.append(card)
        self.alert_banner_box.set_visible(True)

    @staticmethod
    def _format_timestamp(entry: LogEntry) -> str:
        """Formats timestamp into a standard 23-character monospace string."""
        if entry.timestamp:
            ms = entry.timestamp.microsecond // 1000
            return f"{entry.timestamp.strftime('%Y-%m-%d %H:%M:%S')}.{ms:03d}"
        if entry.raw_timestamp:
            raw = entry.raw_timestamp.strip()
            # Standard YYYY-MM-DD HH:MM:SS format: pad .000
            if len(raw) == 19 and raw[10] in (" ", "T"):
                return f"{raw}.000"
            if len(raw) == 8 and raw[2] == ":" and raw[5] == ":":
                return f"           {raw}.000"
            return raw.ljust(23)
        return "--:--:--.---".ljust(23)

    def _on_filter_changed(self, _active_levels: set[LogLevel]) -> None:
        """Invoked when severity pills are toggled."""
        self._render_filtered_entries()

    def _on_time_window_changed(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        idx = dropdown.get_selected()
        if 0 <= idx < len(_TIME_WINDOW_KEYS):
            self.load_logs(retain_page=False)

    def _on_source_selected(self, dropdown: Gtk.DropDown, _param: Any) -> None:
        """Invoked when source selector dropdown selection changes."""
        if getattr(self, "_is_updating_dropdown", False):
            return
        idx = dropdown.get_selected()
        if idx == 0 or idx > len(self._source_names):
            self._selected_source = ""
        else:
            self._selected_source = self._source_names[idx - 1]
        self._render_filtered_entries()

    def _on_search_changed(self, _query: str) -> None:
        """Invoked when search query changes."""
        self._render_filtered_entries()

    def _on_export_clicked(self, btn: Gtk.Button) -> None:
        """Exports sanitized diagnostic markdown to clipboard."""
        if not self.current_report:
            return
        markdown = LogExportUtil.format_game_diagnostic_report(self.current_report)
        if LogExportUtil.copy_to_clipboard(markdown):
            if self._export_source_id:
                GLib.source_remove(self._export_source_id)
            btn.set_tooltip_text(translate("ui.common.copied"))

            def _restore() -> bool:
                self._export_source_id = 0
                if not self._destroyed:
                    btn.set_tooltip_text(translate("ui.game_log_parser.export_tooltip"))
                return GLib.SOURCE_REMOVE

            self._export_source_id = GLib.timeout_add(1800, _restore)

    def reset_view_state(self) -> None:
        """Clears in-memory entries and buffers without unregistering event observers."""
        self._load_request_id += 1
        self._render_generation += 1
        self._all_entries = []
        self._filtered_entries = []
        self._source_names = []
        self._selected_source = ""
        self._is_updating_dropdown = True
        try:
            self.source_dropdown.set_model(
                Gtk.StringList.new([translate("ui.game_log_parser.all_sources")])
            )
        finally:
            self._is_updating_dropdown = False
        if self._destroyed:
            self._folder_popover.set_child(None)
        else:
            self._set_folder_entries([])
        self.current_page = 1
        self.current_report = None
        self._current_game_id = None
        self._current_time_window = None
        if hasattr(self, "text_view"):
            buf = self.text_view.get_buffer()
            buf.set_text("")
        self.manager.trim_logging_memory()

    def cleanup(self) -> None:
        """Unregisters observers and releases resources and cached reports."""
        if self._destroyed:
            return
        self._destroyed = True
        if self._export_source_id:
            GLib.source_remove(self._export_source_id)
            self._export_source_id = 0
        self.reset_view_state()
        if getattr(self, "_style_manager", None) is not None:
            if self._dark_handler_id and self._style_manager.handler_is_connected(
                self._dark_handler_id
            ):
                self._style_manager.disconnect(self._dark_handler_id)
            self._dark_handler_id = 0
            if self._hc_handler_id and self._style_manager.handler_is_connected(
                self._hc_handler_id
            ):
                self._style_manager.disconnect(self._hc_handler_id)
            self._hc_handler_id = 0
        if hasattr(self, "_unsub_game") and self._unsub_game:
            self._unsub_game()
            self._unsub_game = None
