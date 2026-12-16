import logging
import re
import threading
from collections import deque
from itertools import islice
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Pango", "1.0")
from gi.repository import Adw, GLib, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.logger import gui_handler
from dunamodmanager.core.models.game_logs import LogLevel
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.logging.export_util import LogExportUtil
from dunamodmanager.gui.components.logging.level_filter_bar import LogLevelFilterBar
from dunamodmanager.gui.components.logging.pagination import LogPaginationBar
from dunamodmanager.gui.components.logging.search_bar import LogSearchBar
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)


class LogsPane(Gtk.Box):
    """A pane that displays real-time application logs."""

    _LOG_PATTERN = re.compile(r"\[(DEBUG|INFO|WARNING|WARN|ERROR|CRITICAL)\]")
    _LOG_TAG_MAP = {
        "DEBUG": "level_debug",
        "INFO": "level_info",
        "WARNING": "level_warning",
        "WARN": "level_warning",
        "ERROR": "level_error",
        "CRITICAL": "level_critical",
    }

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.set_orientation(Gtk.Orientation.VERTICAL)
        self.set_spacing(0)
        self.set_vexpand(True)
        self.add_css_class("background")

        self.PAGE_SIZE: int = 250
        self.MAX_LINES: int = 5000
        self._current_page: int = 1
        self._raw_lines: deque[str] = deque()
        self._filtered_lines: deque[str] = deque()
        self._pending_logs: deque[str] = deque(maxlen=self.MAX_LINES)
        self._pending_lock = threading.Lock()
        self._drain_source_id = 0
        self._export_source_id = 0
        self._scroll_restore_source_id = 0
        self._scroll_restore_changed_handler_id = 0
        self._logs_mapped = False
        self._closed = False
        self.connect("map", self._on_logs_mapped)
        self.connect("unmap", self._on_logs_unmapped)
        self._counts: dict[LogLevel, int] = {lvl: 0 for lvl in LogLevel}

        # HeaderBar
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.navigation.sidebar.management.logs"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        self.btn_open_dir = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.logs.open_dir_tooltip"),
        )
        self.btn_open_dir.connect("clicked", self.on_open_dir_clicked)
        self.header_bar.pack_end(self.btn_open_dir)

        self.btn_open_log = icons.create_symbolic_button(
            icons.OPEN_LOGS,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.logs.open_log_tooltip"),
        )
        self.btn_open_log.connect("clicked", self.on_open_log_clicked)
        self.header_bar.pack_end(self.btn_open_log)

        self.btn_export = icons.create_symbolic_button(
            icons.EXPORT_FILE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.logs.export_tooltip"),
        )
        self.btn_export.connect("clicked", self.on_export_clicked)
        self.header_bar.pack_end(self.btn_export)

        self.append(self.header_bar)

        # Filter & Search Toolbar
        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        toolbar.set_margin_start(12)
        toolbar.set_margin_end(12)
        toolbar.set_margin_top(8)
        toolbar.set_margin_bottom(8)

        all_levels = {
            LogLevel.CRITICAL,
            LogLevel.ERROR,
            LogLevel.WARNING,
            LogLevel.INFO,
            LogLevel.DEBUG,
        }
        self.filter_bar = LogLevelFilterBar(
            default_levels=all_levels,
            on_filter_changed=self._on_filter_changed,
        )
        toolbar.append(self.filter_bar)

        self.search_bar = LogSearchBar(
            placeholder=translate("ui.logs.search_placeholder"),
            on_search_changed=self._on_search_changed,
        )
        self.search_bar.set_hexpand(True)
        toolbar.append(self.search_bar)

        self.btn_wrap = Gtk.ToggleButton()
        self.btn_wrap.set_child(icons.create_symbolic_icon(icons.WRAP_TEXT))
        wrap_tooltip = translate("ui.logs.toggle_wrap_tooltip")
        self.btn_wrap.set_tooltip_text(wrap_tooltip)
        self.btn_wrap.update_property([Gtk.AccessibleProperty.LABEL], [wrap_tooltip])
        self.btn_wrap.set_active(config.log_soft_wrap)
        self.btn_wrap.connect("toggled", self._on_wrap_toggled)
        toolbar.append(self.btn_wrap)

        self.append(toolbar)
        self.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        self.pager = LogPaginationBar(on_page_changed=self._on_page_changed)
        self.pager.set_margin_top(4)
        self.pager.set_margin_bottom(4)
        self.pager.update_pagination(1, 1, 0, self.PAGE_SIZE)
        self.append(self.pager)

        # Text view
        self.text_view = Gtk.TextView(editable=False, monospace=True)
        self.set_soft_wrap(config.log_soft_wrap)
        self.text_view.set_pixels_above_lines(2)
        self.text_view.set_pixels_below_lines(2)
        self.text_view.set_margin_start(8)
        self.text_view.set_margin_end(8)
        self.text_view.set_vexpand(True)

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

        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_vexpand(True)
        self.scroll.set_child(self.text_view)

        self.append(self.scroll)

        # Register callback
        gui_handler.register_callback(self.on_log_message)
        self.connect("destroy", LogsPane._on_destroy)

    def _on_destroy(self) -> None:
        self.cleanup()

    def _setup_text_tags(self) -> None:
        """Create text formatting tags for log levels, timestamps, and tracebacks."""
        buffer = self.text_view.get_buffer()
        buffer.create_tag("level_debug", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_info", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_warning", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_error", weight=Pango.Weight.BOLD)
        buffer.create_tag("level_critical", weight=Pango.Weight.BOLD)
        buffer.create_tag("timestamp")
        buffer.create_tag("traceback")

    def _get_tag_palette(self) -> dict[str, str]:
        """Return WCAG AA theme-aware foreground colors for log tags."""
        from dunamodmanager.gui.components.logging.log_theme import get_log_tag_palette

        return get_log_tag_palette(self._style_manager)

    def _apply_tag_colors(self) -> None:
        """Update text tag foreground colors for the active Light/Dark/High-Contrast scheme."""
        from dunamodmanager.gui.components.logging.log_theme import apply_log_tag_colors

        apply_log_tag_colors(self.text_view, self._get_tag_palette())

    def _on_style_changed(self, *_args: object) -> None:
        """React to Adw.StyleManager dark or high-contrast changes."""
        if not self._closed:
            self._apply_tag_colors()

    def _on_wrap_toggled(self, btn: Gtk.ToggleButton) -> None:
        """Toggles soft wrapping on the text view and updates configuration."""
        active = btn.get_active()
        self.set_soft_wrap(active)
        config.log_soft_wrap = active
        config.save_settings()

    def set_soft_wrap(self, enabled: bool) -> None:
        """Set whether log lines wrap or display on a single line."""
        mode = Gtk.WrapMode.WORD_CHAR if enabled else Gtk.WrapMode.NONE
        self.text_view.set_wrap_mode(mode)
        if hasattr(self, "btn_wrap") and self.btn_wrap.get_active() != enabled:
            self.btn_wrap.set_active(enabled)

    def cleanup(self) -> None:
        """Unsubscribe from global logging callbacks and style notifications."""
        self._cancel_scroll_restore()
        if self._export_source_id:
            GLib.source_remove(self._export_source_id)
            self._export_source_id = 0
        with self._pending_lock:
            self._closed = True
            if self._drain_source_id:
                GLib.source_remove(self._drain_source_id)
                self._drain_source_id = 0
            self._pending_logs.clear()
        if self._style_manager is not None:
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
        gui_handler.unregister_callback(self.on_log_message)

    def on_log_message(self, msg: str) -> None:
        with self._pending_lock:
            if self._closed:
                return
            self._pending_logs.append(msg)
            if self._logs_mapped and not self._drain_source_id:
                self._drain_source_id = GLib.timeout_add(50, self._drain_logs)

    def _on_logs_mapped(self, _widget: Gtk.Widget) -> None:
        with self._pending_lock:
            self._logs_mapped = True
        self._drain_logs(keep_position=True)

    def _on_logs_unmapped(self, _widget: Gtk.Widget) -> None:
        with self._pending_lock:
            self._logs_mapped = False
            if self._drain_source_id:
                GLib.source_remove(self._drain_source_id)
                self._drain_source_id = 0

    def _drain_logs(self, *, keep_position: bool = False) -> bool:
        with self._pending_lock:
            self._drain_source_id = 0
            messages = list(self._pending_logs)
            self._pending_logs.clear()
        if not messages:
            return GLib.SOURCE_REMOVE

        adj = self.scroll.get_vadjustment()
        following_tail = (
            not keep_position and adj.get_value() >= adj.get_upper() - adj.get_page_size() - 1
        )
        for message in messages:
            self._append_log(message, render=False)
        self.filter_bar.set_counts(self._counts)
        still_on_latest_page = len(self._filtered_lines) <= self._current_page * self.PAGE_SIZE
        self._rebuild_buffer(preserve_scroll=not (following_tail and still_on_latest_page))
        return GLib.SOURCE_REMOVE

    def on_open_log_clicked(self, btn: Gtk.Button) -> None:
        from dunamodmanager.core.config import config
        from dunamodmanager.core.logger import get_current_log_file
        from dunamodmanager.gui.utils.desktop import open_path

        def _find_log():
            current = get_current_log_file()
            if current and current.exists():
                return current
            if not config.logs_dir.exists():
                return None
            logs = list(config.logs_dir.glob("dmm_*.log")) or list(config.logs_dir.glob("*.log"))
            return max(logs, key=lambda f: f.stat().st_mtime) if logs else None

        def _open(log):
            if not self._closed and log is not None:
                open_path(log)

        run_in_background(
            _find_log, _open, lambda err: logger.warning("Failed to find log: %s", err)
        )

    def on_open_dir_clicked(self, btn: Gtk.Button) -> None:
        from dunamodmanager.core.config import config
        from dunamodmanager.gui.utils.desktop import open_path

        def _find_dir() -> Path | None:
            logs_dir = config.logs_dir
            return logs_dir if logs_dir.exists() else None

        def _open(logs_dir: Path | None) -> None:
            if not self._closed and logs_dir is not None:
                open_path(logs_dir)

        run_in_background(
            _find_dir,
            _open,
            lambda err: logger.warning("Failed to inspect logs directory: %s", err),
        )

    def on_export_clicked(self, btn: Gtk.Button) -> None:
        """Exports sanitized application logs to clipboard."""
        markdown = LogExportUtil.format_app_logs_report(list(self._raw_lines))
        if LogExportUtil.copy_to_clipboard(markdown):
            if self._export_source_id:
                GLib.source_remove(self._export_source_id)
            btn.set_tooltip_text(translate("ui.common.copied"))

            def _restore() -> bool:
                self._export_source_id = 0
                if not self._closed:
                    btn.set_tooltip_text(translate("ui.logs.export_tooltip"))
                return GLib.SOURCE_REMOVE

            self._export_source_id = GLib.timeout_add(1800, _restore)

    def _get_line_level(self, msg: str) -> LogLevel:
        """Detects the LogLevel enum of a message line."""
        match = self._LOG_PATTERN.search(msg)
        if match:
            lvl_str = match.group(1).upper()
            if lvl_str == "WARN":
                return LogLevel.WARNING
            try:
                return LogLevel(lvl_str)
            except ValueError as e:
                logger.debug("Unmapped log severity string %r: %s", lvl_str, e)
        return LogLevel.INFO

    def _should_display_line(self, msg: str) -> bool:
        """Checks if a log message satisfies current level and search filters."""
        line_level = self._get_line_level(msg)
        active_levels = self.filter_bar.get_active_levels()
        if line_level not in active_levels:
            return False

        query = self.search_bar.get_text().lower()
        if query and query not in msg.lower():
            return False

        return True

    def _on_filter_changed(self, _active_levels: set[LogLevel]) -> None:
        """Re-populates buffer when severity filters change."""
        self._current_page = 1
        self._rebuild_buffer()

    def _on_search_changed(self, _query: str) -> None:
        """Re-populates buffer when search query changes."""
        self._current_page = 1
        self._rebuild_buffer()

    def _on_page_changed(self, page: int) -> None:
        """Invoked when user changes page in the pagination bar."""
        self._current_page = page
        self._populate_current_page()

    def _cancel_scroll_restore(self) -> None:
        if self._scroll_restore_source_id:
            GLib.source_remove(self._scroll_restore_source_id)
            self._scroll_restore_source_id = 0
        adj = self.scroll.get_vadjustment()
        if self._scroll_restore_changed_handler_id:
            if adj is not None and adj.handler_is_connected(
                self._scroll_restore_changed_handler_id
            ):
                adj.disconnect(self._scroll_restore_changed_handler_id)
            self._scroll_restore_changed_handler_id = 0

    def _populate_current_page(self, *, preserve_scroll: bool = False) -> None:
        """Populates the text view buffer with current page entries."""
        self._cancel_scroll_restore()
        buffer = self.text_view.get_buffer()
        adj = self.scroll.get_vadjustment()
        scroll_position = adj.get_value() if preserve_scroll and buffer.get_char_count() else None
        buffer.set_text("")
        start_idx = (self._current_page - 1) * self.PAGE_SIZE
        end_idx = start_idx + self.PAGE_SIZE
        page_lines = islice(self._filtered_lines, start_idx, end_idx)
        for line in page_lines:
            self._insert_formatted_line(line)

        # A deliberate page change starts at the top of older pages and the end of the latest page.
        total = len(self._filtered_lines)
        total_pages = max(1, (total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        if scroll_position is None and self._current_page != total_pages:
            adj.set_value(0)
            return

        observed_upper = adj.get_upper()

        def apply_scroll() -> bool:
            max_value = max(adj.get_lower(), adj.get_upper() - adj.get_page_size())
            target = max_value if scroll_position is None else min(scroll_position, max_value)
            adj.set_value(target)
            return scroll_position is not None and max_value >= scroll_position

        def on_adjustment_changed(_adj: Gtk.Adjustment) -> None:
            nonlocal observed_upper
            observed_upper = adj.get_upper()
            if apply_scroll():
                self._cancel_scroll_restore()

        def restore_scroll() -> bool:
            nonlocal observed_upper
            current_upper = adj.get_upper()
            reached = apply_scroll()
            if not reached and current_upper != observed_upper:
                observed_upper = current_upper
                return GLib.SOURCE_CONTINUE
            self._scroll_restore_source_id = 0
            self._cancel_scroll_restore()
            return GLib.SOURCE_REMOVE

        # GtkTextView validates lines incrementally and resets its adjustment while laying out.
        if self.get_mapped():
            self._scroll_restore_changed_handler_id = adj.connect("changed", on_adjustment_changed)
            self._scroll_restore_source_id = GLib.idle_add(
                restore_scroll, priority=GLib.PRIORITY_LOW
            )
        else:
            apply_scroll()

    def _rebuild_buffer(self, *, preserve_scroll: bool = False) -> None:
        """Clears and re-inserts matching lines from raw log history."""
        self._filtered_lines = deque(
            line for line in self._raw_lines if self._should_display_line(line)
        )
        total = len(self._filtered_lines)
        self.search_bar.set_match_count(total)

        total_pages = max(1, (total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
        self._current_page = max(1, min(self._current_page, total_pages))
        self.pager.update_pagination(self._current_page, total_pages, total, self.PAGE_SIZE)
        self._populate_current_page(preserve_scroll=preserve_scroll)

    def _insert_formatted_line(self, msg: str) -> None:
        """Formats and inserts a single line into the text buffer."""
        buffer = self.text_view.get_buffer()
        end_iter = buffer.get_end_iter()

        match = self._LOG_PATTERN.search(msg)
        if match:
            start_idx = match.start()
            end_idx = match.end()
            level = match.group(1)
            tag_name = self._LOG_TAG_MAP.get(level)
            badge_str = match.group(0).ljust(10)

            prefix = msg[:start_idx].strip()
            suffix = msg[end_idx:].lstrip()

            if prefix:
                buffer.insert_with_tags_by_name(end_iter, f"{prefix}  ", "timestamp")
                end_iter = buffer.get_end_iter()

            if tag_name:
                buffer.insert_with_tags_by_name(end_iter, f"{badge_str} ", tag_name)
            else:
                buffer.insert(end_iter, f"{badge_str} ")
            end_iter = buffer.get_end_iter()

            buffer.insert(end_iter, suffix + "\n")
        else:
            if msg.strip().startswith("Traceback") or msg.startswith(" ") or msg.startswith("\t"):
                buffer.insert_with_tags_by_name(end_iter, msg + "\n", "traceback")
            else:
                buffer.insert(end_iter, msg + "\n")

    def _append_log(self, msg: str, *, render: bool = True) -> None:
        # Record raw line and maintain sliding window
        self._raw_lines.append(msg)
        if len(self._raw_lines) > self.MAX_LINES:
            popped = self._raw_lines.popleft()
            popped_level = self._get_line_level(popped)
            self._counts[popped_level] = max(0, self._counts.get(popped_level, 0) - 1)
            if self._filtered_lines and self._should_display_line(popped):
                self._filtered_lines.popleft()

        # Update level counter
        level = self._get_line_level(msg)
        self._counts[level] = self._counts.get(level, 0) + 1
        if render:
            self.filter_bar.set_counts(self._counts)

        # Check if line should be visible under active filters
        if not self._should_display_line(msg):
            return

        self._filtered_lines.append(msg)
        if not render:
            return
        total = len(self._filtered_lines)
        self.search_bar.set_match_count(total)
        total_pages = max(1, (total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

        buffer = self.text_view.get_buffer()

        # Prevent unbounded buffer memory growth
        line_count = buffer.get_line_count()
        if line_count > 2000:
            start_iter = buffer.get_start_iter()
            _, cutoff_iter = buffer.get_iter_at_line(line_count - 1500)
            buffer.delete(start_iter, cutoff_iter)

        # Check if we should append to currently displayed page
        if self._current_page == total_pages or total <= self.PAGE_SIZE:
            self._insert_formatted_line(msg)
            # Scroll to bottom
            adj = self.scroll.get_vadjustment()
            adj.set_value(adj.get_upper() - adj.get_page_size())
        elif (
            self._current_page == total_pages - 1
            and len(self._filtered_lines) % self.PAGE_SIZE == 1
        ):
            # We spilled over into a new page while following live tail
            self._current_page = total_pages
            self._populate_current_page()

        self.pager.update_pagination(self._current_page, total_pages, total, self.PAGE_SIZE)
