"""Main Mod Analytics container pane with HeaderBar and scope switchers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # type: ignore

from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.analytics.models import ModlistAnalyticsReport
from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    DeployOrderUpdated,
    ModListUpdated,
    ModStatusChanged,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.utils.formatting import format_size
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.drawing.card_renderer import CardRenderer
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast
from dunamodmanager.gui.views.analytics.card_studio_view import CardStudioView
from dunamodmanager.gui.views.analytics.tech_analytics_view import TechAnalyticsView
from dunamodmanager.gui.views.analytics.theme_selection import AnalyticsThemeSelection

logger = logging.getLogger(__name__)


class ModAnalyticsPane(Gtk.Box):
    """Full-page view dedicated to Mod Analytics and shareable card generation."""

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window: Any = window
        self.manager: Any = manager
        self.collector = AnalyticsCollector(manager.db.conn_mgr)

        self.current_game_id: str = config.get_active_game_id()
        self._is_library_scope: bool = False
        self._current_report: ModlistAnalyticsReport | None = None
        self._load_generation = 0
        self._loading_generation: int | None = None
        self._loading_request: tuple[str, bool, int] | None = None
        self._load_task: Any = None
        self._pending_force_refresh = False
        self._cache_generation = 0
        self._reports_cache: dict[str, ModlistAnalyticsReport] = {}

        self._unsub_callbacks: list[Callable[[], None]] = [
            event_bus.subscribe(ModListUpdated, self._on_modlist_invalidated, dispatch_to_ui=True),
            event_bus.subscribe(
                ModStatusChanged, self._on_modlist_invalidated, dispatch_to_ui=True
            ),
            event_bus.subscribe(
                DeployOrderUpdated, self._on_modlist_invalidated, dispatch_to_ui=True
            ),
        ]
        self._is_destroyed: bool = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._theme_selection = AnalyticsThemeSelection()
        self._connect_signal(self, "destroy", self._on_destroy)

        self._build_ui()
        self._signal_connections.append(
            (self, self.connect_after("map", lambda _widget: self.load_analytics()))
        )

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _build_ui(self) -> None:
        # ── 1. Top HeaderBar ─────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.analytics.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        # Refresh button with spinner
        self.refresh_btn = icons.create_symbolic_button(
            icons.REFRESH,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.analytics.refresh_tooltip"),
        )
        self._connect_signal(
            self.refresh_btn, "clicked", lambda _: self.load_analytics(force_refresh=True)
        )
        self.header_bar.pack_start(self.refresh_btn)

        self.spinner = Gtk.Spinner()
        self.spinner.set_visible(False)
        self.header_bar.pack_start(self.spinner)

        # Save card button
        self.save_btn = icons.create_symbolic_button(
            icons.SAVE_IMAGE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.analytics.save_image_tooltip"),
        )
        self._connect_signal(self.save_btn, "clicked", lambda _: self._on_save_image())
        self.header_bar.pack_end(self.save_btn)

        # Copy markdown button
        self.copy_md_btn = icons.create_symbolic_button(
            icons.COPY_MARKDOWN,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.analytics.copy_markdown_tooltip"),
        )
        self._connect_signal(self.copy_md_btn, "clicked", lambda _: self._on_copy_markdown())
        self.header_bar.pack_end(self.copy_md_btn)

        # Copy card button
        self.copy_btn = icons.create_symbolic_button(
            icons.COPY,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.analytics.copy_card_tooltip"),
        )
        self._connect_signal(self.copy_btn, "clicked", lambda _: self._on_copy_card())
        self.header_bar.pack_end(self.copy_btn)

        self.append(self.header_bar)

        # ── 2. Scope & View Switcher Subheader ────────────────────────────────
        sub_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        sub_bar.set_margin_top(8)
        sub_bar.set_margin_bottom(8)
        sub_bar.set_margin_start(16)
        sub_bar.set_margin_end(16)

        # Scope buttons (Active Game vs Library)
        scope_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        scope_box.add_css_class("linked")

        self.btn_scope_game = Gtk.ToggleButton(label=translate("ui.analytics.scope_game"))
        self.btn_scope_game.set_active(True)
        self._connect_signal(self.btn_scope_game, "toggled", self._on_scope_toggled)
        scope_box.append(self.btn_scope_game)

        self.btn_scope_library = Gtk.ToggleButton(
            label=translate("ui.analytics.scope_library"),
            group=self.btn_scope_game,
        )
        scope_box.append(self.btn_scope_library)
        sub_bar.append(scope_box)

        # Center spacer
        spacer = Gtk.Box()
        spacer.set_hexpand(True)
        sub_bar.append(spacer)

        # View Mode switcher (Card Studio vs Tech Analytics) with glyphs
        mode_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        mode_box.add_css_class("linked")

        studio_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        studio_box.append(icons.create_symbolic_icon(icons.CARD_STUDIO))
        studio_box.append(Gtk.Label(label=translate("ui.analytics.mode_studio")))
        self.btn_mode_studio = Gtk.ToggleButton(child=studio_box)
        self.btn_mode_studio.set_active(True)
        self._connect_signal(self.btn_mode_studio, "toggled", self._on_mode_toggled)
        mode_box.append(self.btn_mode_studio)

        tech_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        tech_box.append(icons.create_symbolic_icon(icons.TECHNICAL_ANALYTICS))
        tech_box.append(Gtk.Label(label=translate("ui.analytics.mode_tech")))
        self.btn_mode_tech = Gtk.ToggleButton(
            child=tech_box,
            group=self.btn_mode_studio,
        )
        self._connect_signal(self.btn_mode_tech, "toggled", self._on_mode_toggled)
        mode_box.append(self.btn_mode_tech)
        sub_bar.append(mode_box)

        self.append(sub_bar)

        # ── 3. View Stack hosting Card Studio and Tech Analytics ──────────────
        self.view_stack = Gtk.Stack()
        self.view_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.view_stack.set_transition_duration(150)
        self.view_stack.set_hexpand(True)
        self.view_stack.set_vexpand(True)

        self.card_studio = CardStudioView(theme_selection=self._theme_selection)
        self.tech_analytics = TechAnalyticsView(theme_selection=self._theme_selection)

        self.view_stack.add_named(self.card_studio, "studio")
        self.view_stack.add_named(self.tech_analytics, "tech")
        self.view_stack.set_visible_child_name("studio")

        self.append(self.view_stack)

    def _on_destroy(self, *_args: Any) -> None:
        """Disconnect event_bus and widget signal subscriptions on destruction."""
        if self._is_destroyed:
            return
        self._is_destroyed = True
        for unsub in self._unsub_callbacks:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed unsubscribing callback: %s", e)
        self._unsub_callbacks.clear()
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        self._reports_cache.clear()
        self._current_report = None
        self._loading_generation = None
        self._loading_request = None
        load_task = getattr(self, "_load_task", None)
        if load_task is not None:
            self._load_task = None
            cancel = getattr(load_task, "cancel", None)
            if callable(cancel):
                cancel()
        if hasattr(self, "card_studio") and hasattr(self.card_studio, "_on_destroy"):
            self.card_studio._on_destroy()
        if hasattr(self, "tech_analytics") and self.tech_analytics is not None:
            if hasattr(self.tech_analytics, "_on_destroy"):
                self.tech_analytics._on_destroy()
            if hasattr(self, "view_stack") and self.tech_analytics.get_parent() is self.view_stack:
                self.view_stack.remove(self.tech_analytics)
        self._theme_selection.close()
        self.window = None
        self.manager = None

    def _on_modlist_invalidated(self, event: Any) -> None:
        """Invalidate analytics cache on modlist, deployment, or status updates."""
        if self._is_destroyed:
            return
        self._cache_generation += 1
        self._reports_cache.clear()

    def on_game_changed(self, game_id: str) -> None:
        """Handle active game transition in MainWindow."""
        if self._is_destroyed:
            return
        self.current_game_id = game_id
        self._cache_generation += 1
        self._reports_cache.clear()
        if not self._is_library_scope and (
            self.get_mapped() or self._loading_generation is not None
        ):
            self.load_analytics()
        elif not self.get_mapped():
            self._current_report = None
            if hasattr(self, "card_studio") and self.card_studio is not None:
                self.card_studio.report = None
                self.card_studio._preview_surface = None
                self.card_studio._cover_pixbuf = None
                self.card_studio._library_banner_pixbuf = None
                self.card_studio._custom_file_pixbuf = None
            if hasattr(self, "tech_analytics") and self.tech_analytics is not None:
                self.tech_analytics.report = None

    def _apply_report(self, report: ModlistAnalyticsReport) -> None:
        """Bind analytics report to UI and subviews."""
        self._current_report = report
        self.card_studio.set_report(report)
        self.tech_analytics.set_report(report)

    def load_analytics(self, force_refresh: bool = False) -> None:
        """Fetch analytical aggregations in background thread or serve immediately from cache."""
        if self._is_destroyed:
            return
        request_key = (self.current_game_id, self._is_library_scope, self._cache_generation)
        if (
            self._loading_generation is not None
            and self._loading_generation == self._load_generation
            and self._loading_request == request_key
        ):
            return
        self._load_generation += 1
        self._pending_force_refresh |= force_refresh
        if self._loading_generation is None:
            self._load_latest_request()

    def _load_latest_request(self) -> None:
        force_refresh = self._pending_force_refresh
        self._pending_force_refresh = False
        is_lib, gid = self._is_library_scope, self.current_game_id
        cache_key = "__library__" if is_lib else gid
        if not force_refresh and cache_key in self._reports_cache:
            self._apply_report(self._reports_cache[cache_key])
            return

        generation = self._load_generation
        cache_generation = self._cache_generation
        collector = self.collector
        self._loading_generation = generation
        self._loading_request = (gid, is_lib, cache_generation)
        self.spinner.set_visible(True)
        self.spinner.start()

        def _worker() -> ModlistAnalyticsReport:
            if is_lib:
                return collector.collect_library_report()
            return collector.collect_game_report(gid)

        def _finish() -> None:
            self._load_task = None
            self._loading_generation = None
            self._loading_request = None
            self.spinner.stop()
            self.spinner.set_visible(False)
            if generation != self._load_generation:
                self._load_latest_request()

        def _on_success(report: ModlistAnalyticsReport) -> None:
            if self._is_destroyed:
                return
            if cache_generation == self._cache_generation:
                self._reports_cache[cache_key] = report
            is_latest = generation == self._load_generation
            _finish()
            if is_latest:
                self._apply_report(report)

        def _on_error(_exc: Exception) -> None:
            if not self._is_destroyed:
                _finish()

        self._load_task = run_in_background(_worker, _on_success, _on_error, heavy=True)

    def _on_scope_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._is_library_scope = not self.btn_scope_game.get_active()
        self.load_analytics()

    def _on_mode_toggled(self, btn: Gtk.ToggleButton) -> None:
        is_studio = self.btn_mode_studio.get_active()
        mode = "studio" if is_studio else "tech"
        self.view_stack.set_visible_child_name(mode)
        self.copy_btn.set_visible(is_studio)
        self.copy_md_btn.set_visible(is_studio)
        self.save_btn.set_visible(is_studio)

    def _on_copy_card(self) -> None:
        if not self._current_report:
            return
        active_cover = self.card_studio.get_active_cover_pixbuf()
        surface = CardRenderer.render_to_surface(
            self._current_report,
            self.card_studio.config,
            active_cover,
            scale=self.card_studio.config.export_scale,
        )
        from dunamodmanager.gui.drawing.chart_renderers import copy_cairo_surface_to_clipboard

        copy_cairo_surface_to_clipboard(surface)

    def _build_markdown_summary(self) -> str:
        """Build a Markdown summary matching the current Card Studio layout and selected stats."""
        report = self._current_report
        if report is None:
            return ""
        from dunamodmanager.core.analytics.models import CardLayoutMode
        from dunamodmanager.core.analytics.stats import leading_games

        config = self.card_studio.config
        has_artwork = self.card_studio.get_active_cover_pixbuf() is not None
        username = config.username.strip() if config.show_username else ""

        title_parts: list[str] = []
        if username:
            title_parts.append(f"{username}'s")
        if config.show_game_title:
            title_parts.append(report.game_display_name)
        heading = " ".join(title_parts) if title_parts else translate("ui.analytics.title")
        if config.show_watermark:
            heading = f"{heading} (Duna Mod Manager)"
        md_lines = [f"### {heading}"]

        if config.layout_mode == CardLayoutMode.SPEC_SHEET:
            pct = (
                int(round((report.enabled_mods / report.total_mods * 100)))
                if report.total_mods > 0
                else 0
            )
            md_lines.append(
                f"* **Mods:** {report.enabled_mods} enabled / {report.total_mods} total ({pct}%)"
            )
            if report.storage.total_archive_bytes > 0 or report.storage.staged_bytes > 0:
                dl_size = format_size(report.storage.total_archive_bytes)
                staged_size = format_size(report.storage.staged_bytes)
                dedup = (
                    f", {format_size(report.storage.dedup_saved_bytes)} hardlinked"
                    if report.storage.dedup_saved_bytes > 0
                    else ""
                )
                md_lines.append(f"* **Storage:** {dl_size} downloads, {staged_size} staging{dedup}")
            if report.superlatives.keystone_mod_name:
                md_lines.append(
                    f"* **Keystone Mod:** {report.superlatives.keystone_mod_name} "
                    f"({report.superlatives.keystone_dependent_count} dependents)"
                )
            if report.superlatives.top_creator_name:
                md_lines.append(
                    f"* **Top Mod Creator:** {report.superlatives.top_creator_name} "
                    f"({report.superlatives.top_creator_mod_count} mods)"
                )
            if report.game_domain == "all_games" and report.library_summaries:
                top_games = leading_games(report, limit=6)
                if top_games:
                    md_lines.append("* **Top Managed Games:**")
                    for g in top_games:
                        count_lbl = translate_plural(
                            "ui.analytics.stats.enabled_count", g.enabled_mods
                        )
                        md_lines.append(f"  * {g.display_name} — {count_lbl}")
            elif report.categories:
                md_lines.append("* **Categories:**")
                for c in report.categories[:6]:
                    md_lines.append(f"  * {c.category_name} — {c.percentage:.1f}% ({c.mod_count})")
            if report.file_types:
                md_lines.append("* **File Types:**")
                for ft in report.file_types[:5]:
                    md_lines.append(f"  * {ft.extension} — {ft.percentage:.1f}% ({ft.file_count})")
            if report.source_composition:
                active_srcs = [s for s in report.source_composition if s.mod_count > 0]
                if active_srcs:
                    md_lines.append("* **Mod Sources:**")
                    for s in active_srcs:
                        md_lines.append(
                            f"  * {s.display_name} — {s.mod_count} ({s.percentage:.1f}%)"
                        )
        else:
            if config.layout_mode == CardLayoutMode.POSTER:
                stats = CardRenderer.resolve_poster_stats(report, config.selected_stat_keys)
            else:
                stats = CardRenderer.resolve_mini_badge_stats(
                    report, config.selected_stat_keys, has_artwork=has_artwork
                )
            for stat in stats:
                if stat.key == "leading_games" and report.library_summaries:
                    leaders = leading_games(report, limit=5)
                    if leaders:
                        md_lines.append(f"* **{stat.label}:**")
                        for g in leaders:
                            count_lbl = translate_plural(
                                "ui.analytics.stats.enabled_count", g.enabled_mods
                            )
                            md_lines.append(f"  * {g.display_name} — {count_lbl}")
                        continue
                suffix = f" ({stat.subtitle})" if stat.subtitle else ""
                md_lines.append(f"* **{stat.label}:** {stat.value}{suffix}")

        return "\n".join(md_lines) + "\n"

    def _on_copy_markdown(self) -> None:
        """Format current card configuration as Markdown and copy to clipboard."""
        md_text = self._build_markdown_summary()
        if not md_text:
            return
        display = Gdk.Display.get_default()
        if display:
            clipboard = display.get_clipboard()
            clipboard.set(md_text)
            logger.info("Copied loadout markdown summary to clipboard")

        if hasattr(self.window, "add_toast"):
            self.window.add_toast(Adw.Toast.new(translate("ui.analytics.export.markdown_copied")))

    def _on_save_image(self) -> None:
        """Open Gtk.FileDialog to export PNG raster or SVG vector analytics card."""
        report = self._current_report
        if self._is_destroyed or report is None:
            return
        card_config = deepcopy(self.card_studio.config)
        active_cover = self.card_studio.get_active_cover_pixbuf()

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

        prefer_svg = card_config.export_format == "svg"
        filters = Gio.ListStore.new(Gtk.FileFilter)
        if prefer_svg:
            filters.append(svg_filter)
            filters.append(png_filter)
        else:
            filters.append(png_filter)
            filters.append(svg_filter)

        default_suffix = ".svg" if prefer_svg else ".png"
        dialog = Gtk.FileDialog(
            title=translate("ui.analytics.export.file_dialog_title"),
            filters=filters,
            initial_name=f"analytics_{report.game_domain}{default_suffix}",
        )

        def _on_error(error: Exception) -> None:
            if not self._is_destroyed and hasattr(self.window, "add_toast"):
                message = translate("ui.profiles.toasts.export_failed", error=str(error))
                self.window.add_toast(make_plain_toast(message))

        def _on_save_finish(dlg: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            if self._is_destroyed:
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
            if dest_path.suffix.lower() == ".svg":
                render = CardRenderer.render_to_svg
            else:
                render = CardRenderer.render_to_png

            def _write_image() -> bool:
                with TemporaryDirectory(dir=dest_path.parent) as directory:
                    temporary_path = Path(directory) / dest_path.name
                    if not render(temporary_path, report, card_config, active_cover):
                        return False
                    temporary_path.replace(dest_path)
                    return True

            def _on_written(saved: bool) -> None:
                if saved:
                    logger.info("Saved mod analytics card to %s", dest_path)
                else:
                    _on_error(OSError(str(dest_path)))

            run_in_background(_write_image, _on_written, _on_error, heavy=True)

        dialog.save(parent_win, None, _on_save_finish)
