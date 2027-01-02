"""First-run onboarding view for clean installations and neutral environments."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gdk, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GamePluginsChanged, GameSelected, event_bus
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.plugins.detection import detect_game_plugin_data, get_discoverable_games
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.game_switcher.discovered_game_card import DiscoveredGameCard
from dunamodmanager.gui.game_switcher.layout import CARD_SPACING, CARD_WIDTHS, GRID_SIDE_MARGIN
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)


class FirstRunOnboardingView(Gtk.Box):
    """
    Onboarding view presented when no games are currently managed.
    Offers Steam library scanning, installed game detection, and manual setup.
    """

    def __init__(self, window: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window = window
        self.set_vexpand(True)
        self._destroyed = False
        self._scan_generation = 0
        self._results_generation = 0
        self._apps: list[dict[str, Any]] = []
        self._cards: dict[int, DiscoveredGameCard] = {}
        self._columns = 1
        self._breakpoints: dict[Adw.Breakpoint, int] = {}
        self.connect("destroy", FirstRunOnboardingView._on_destroy)
        self.set_hexpand(True)

        self.stack = Gtk.Stack()
        self.stack.set_hhomogeneous(False)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(200)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.breakpoint_bin = Adw.BreakpointBin(child=self.stack, vexpand=True, hexpand=True)
        self.breakpoint_bin.set_size_request(300, 200)
        for columns in (2, 3):
            minimum = CARD_WIDTHS["small"] * columns + CARD_SPACING * (columns - 1)
            minimum += GRID_SIDE_MARGIN * 2
            condition = Adw.breakpoint_condition_parse(f"min-width: {minimum}px")
            breakpoint = Adw.Breakpoint.new(condition)
            self._breakpoints[breakpoint] = columns
            self.breakpoint_bin.add_breakpoint(breakpoint)
        self._breakpoint_handler = self.breakpoint_bin.connect(
            "notify::current-breakpoint", self._on_breakpoint_changed
        )
        self.append(self.breakpoint_bin)

        self._build_welcome_view()
        self._build_scanning_view()
        self._build_results_view()
        self._build_no_results_view()

        self.stack.set_visible_child_name("welcome")

    def _on_destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._scan_generation += 1
        self._clear_cards()
        if self._breakpoint_handler and self.breakpoint_bin.handler_is_connected(
            self._breakpoint_handler
        ):
            self.breakpoint_bin.disconnect(self._breakpoint_handler)
        self._breakpoint_handler = 0
        for bp in list(self._breakpoints):
            try:
                self.breakpoint_bin.remove_breakpoint(bp)
            except Exception as err:
                logger.debug("Failed removing onboarding breakpoint: %s", err)
        self._breakpoints.clear()

    def _on_breakpoint_changed(self, _bin: Adw.BreakpointBin, _property: Any) -> None:
        current = self.breakpoint_bin.get_current_breakpoint()
        columns = self._breakpoints.get(current, 1) if current is not None else 1
        if columns != self._columns:
            self._columns = columns
            if self._apps and not self._destroyed:
                self._render_results()

    # ── 1. Welcome State ──────────────────────────────────────────────────────

    def _build_welcome_view(self) -> None:
        welcome_page = Adw.StatusPage()
        welcome_page.set_icon_name(icons.GAME)
        welcome_page.set_title(translate("ui.onboarding.title"))
        welcome_page.set_description(translate("ui.onboarding.description"))

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.set_margin_top(16)

        btn_scan = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.SCAN, translate("ui.onboarding.scan_steam_btn")
            )
        )
        btn_scan.add_css_class("suggested-action")
        btn_scan.connect("clicked", self._on_start_scan_clicked)
        btn_box.append(btn_scan)

        btn_manual = Gtk.Button(label=translate("ui.onboarding.add_manually_btn"))
        btn_manual.connect("clicked", self._on_add_manually_clicked)
        btn_box.append(btn_manual)

        welcome_page.set_child(btn_box)
        self.stack.add_named(welcome_page, "welcome")

    # ── 2. Scanning State ─────────────────────────────────────────────────────

    def _build_scanning_view(self) -> None:
        scanning_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        scanning_box.set_valign(Gtk.Align.CENTER)
        scanning_box.set_halign(Gtk.Align.CENTER)
        scanning_box.set_vexpand(True)

        spinner = Gtk.Spinner()
        spinner.set_size_request(48, 48)
        spinner.start()
        scanning_box.append(spinner)

        title_lbl = Gtk.Label(label=translate("ui.onboarding.scanning_title"))
        title_lbl.add_css_class("title-2")
        scanning_box.append(title_lbl)

        desc_lbl = Gtk.Label(label=translate("ui.onboarding.scanning_desc"))
        desc_lbl.add_css_class("dim-label")
        scanning_box.append(desc_lbl)

        self.stack.add_named(scanning_box, "scanning")

    # ── 3. Results State ──────────────────────────────────────────────────────

    def _build_results_view(self) -> None:
        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        container.set_margin_top(GRID_SIDE_MARGIN)
        container.set_margin_bottom(GRID_SIDE_MARGIN)
        container.set_margin_start(GRID_SIDE_MARGIN)
        container.set_margin_end(GRID_SIDE_MARGIN)

        toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.search_entry = Gtk.SearchEntry(hexpand=True)
        self.search_entry.set_width_chars(1)
        self.search_entry.set_placeholder_text(
            translate("ui.game_switcher.add_game_dialog.search_placeholder")
        )
        self.search_entry.connect("search-changed", self._on_search_changed)
        toolbar.append(self.search_entry)
        self.rescan_button = icons.create_symbolic_button(
            icons.SCAN,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.onboarding.rescan_btn"),
        )
        self.rescan_button.connect("clicked", self._on_start_scan_clicked)
        toolbar.append(self.rescan_button)
        self.manual_button = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.onboarding.add_manually_btn"),
        )
        self.manual_button.connect("clicked", self._on_add_manually_clicked)
        toolbar.append(self.manual_button)
        container.append(toolbar)

        heading = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.lbl_results_title = Gtk.Label(
            label=translate("ui.onboarding.discovered_heading"),
            xalign=0,
            hexpand=True,
        )
        self.lbl_results_title.add_css_class("heading")
        heading.append(self.lbl_results_title)
        self.lbl_results_count = Gtk.Label()
        self.lbl_results_count.add_css_class("dim-label")
        heading.append(self.lbl_results_count)
        container.append(heading)

        self.results_grid = Gtk.Grid(
            column_homogeneous=True,
            row_spacing=CARD_SPACING,
            column_spacing=CARD_SPACING,
            valign=Gtk.Align.START,
        )
        container.append(self.results_grid)
        self.empty_search = Adw.StatusPage(
            icon_name=icons.SEARCH,
            title=translate("ui.game_switcher.empty_title"),
            description=translate("ui.game_switcher.empty_desc"),
            visible=False,
        )
        container.append(self.empty_search)
        clamp = Adw.Clamp(child=container)
        width = CARD_WIDTHS["medium"] * 3 + CARD_SPACING * 2 + GRID_SIDE_MARGIN * 2
        clamp.set_maximum_size(width)
        clamp.set_tightening_threshold(width)
        scrolled = Gtk.ScrolledWindow(
            child=clamp,
            vexpand=True,
            hexpand=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        )
        self.stack.add_named(scrolled, "results")

    # ── 4. No Results State ───────────────────────────────────────────────────

    def _build_no_results_view(self) -> None:
        no_res_page = Adw.StatusPage()
        no_res_page.set_icon_name(icons.SEARCH)
        no_res_page.set_title(translate("ui.onboarding.no_steam_games_title"))
        no_res_page.set_description(translate("ui.onboarding.no_steam_games_desc"))

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.set_margin_top(16)

        btn_add = Gtk.Button(label=translate("ui.onboarding.add_manually_btn"))
        btn_add.add_css_class("suggested-action")
        btn_add.connect("clicked", self._on_add_manually_clicked)
        btn_box.append(btn_add)

        btn_retry = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.SCAN, translate("ui.onboarding.rescan_btn")
            )
        )
        btn_retry.connect("clicked", self._on_start_scan_clicked)
        btn_box.append(btn_retry)

        no_res_page.set_child(btn_box)
        self.stack.add_named(no_res_page, "no_results")

    # ── Action Handlers ───────────────────────────────────────────────────────

    def _on_start_scan_clicked(self, _btn: Gtk.Button) -> None:
        if self._destroyed:
            return
        self.stack.set_visible_child_name("scanning")
        self._clear_cards()
        self._scan_generation += 1
        gen = self._scan_generation
        mgr = getattr(self.window, "manager", None)

        def _task() -> list[dict[str, Any]]:
            known: list[str] | None = None
            if mgr and hasattr(mgr, "get_known_games"):
                candidate_known = mgr.get_known_games()
                if isinstance(candidate_known, list):
                    known = candidate_known
            return get_discoverable_games(known_games=known)

        def _on_success(apps: list[dict[str, Any]]) -> None:
            if self._destroyed or self._scan_generation != gen:
                return
            self._display_scan_results(apps)

        def _on_error(err: Exception) -> None:
            if self._destroyed or self._scan_generation != gen:
                return
            logger.error("Steam library scan failed: %s", err, exc_info=True)
            self.stack.set_visible_child_name("no_results")

        run_in_background(_task, _on_success, _on_error)

    def _clear_cards(self) -> None:
        self._results_generation += 1
        for card in self._cards.values():
            card.dispose()
        self._cards.clear()
        self._apps = []
        child = self.results_grid.get_first_child()
        while child:
            self.results_grid.remove(child)
            child = self.results_grid.get_first_child()

    def _display_scan_results(self, apps: list[dict[str, Any]]) -> None:
        self._clear_cards()
        self._apps = apps
        self._render_results()
        self.stack.set_visible_child_name("results" if apps else "no_results")

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._render_results()

    def _render_results(self) -> None:
        if self._destroyed:
            return
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        child = self.results_grid.get_first_child()
        while child:
            self.results_grid.remove(child)
            child = self.results_grid.get_first_child()
        query = self.search_entry.get_text().strip().casefold()
        matching = [
            app
            for app in self._apps
            if any(
                query in str(app.get(field, "")).casefold() for field in ("name", "appid", "path")
            )
        ]
        self.lbl_results_count.set_text(
            translate_plural("ui.onboarding.found_games_count", len(matching))
        )
        self.empty_search.set_visible(not matching)
        self.results_grid.set_visible(bool(matching))
        for index, app in enumerate(matching):
            key = id(app)
            card = self._cards.get(key)
            if card is None:
                card = self._create_game_card(app)
                self._cards[key] = card
            self.results_grid.attach(card, index % self._columns, index // self._columns, 1, 1)
        if focus is not None and focus.is_ancestor(self.results_grid) and focus.get_mapped():
            focus.grab_focus()

    def _create_game_card(self, app: dict[str, Any]) -> DiscoveredGameCard:
        appid = str(app.get("appid") or "")
        card = DiscoveredGameCard(
            app,
            lambda: self._on_manage_game_clicked(app),
            action_label=translate("ui.onboarding.manage_game_btn"),
            steam_app_label=(
                translate("ui.onboarding.steam_app_badge", appid=appid) if appid else None
            ),
        )
        if appid:
            request = card.artwork.begin(appid)
            generation = self._results_generation

            def fetch() -> bytes | None:
                return fetch_steam_app_thumbnail_bytes(appid)

            def loaded(data: bytes | None) -> None:
                if self._destroyed or generation != self._results_generation:
                    return
                texture: Gdk.Texture | None = None
                if data:
                    try:
                        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                    except Exception as err:
                        logger.debug("Failed decoding onboarding thumbnail %s: %s", appid, err)
                card.artwork.complete(request, texture)

            run_in_background(fetch, loaded, lambda _error: loaded(None))
        return card

    def _open_new_game_in_config_view(
        self,
        *,
        initial_path: Path | None = None,
        initial_name: str | None = None,
    ) -> None:
        window = self.window
        switcher = getattr(window, "game_switcher_pane", None)
        if switcher is None or not hasattr(switcher, "open_new_game_config"):
            return

        def _on_custom_saved(saved_plugin: Any) -> None:
            game_name = saved_plugin.display_name or saved_plugin.game_id
            if hasattr(switcher, "_config_return_view"):
                switcher._config_return_view = None

            def _persist_active() -> None:
                config.active_game_id = game_name
                config.save_settings()

            def _on_persisted(_: None) -> None:
                if getattr(window, "_subscriptions_cleaned", False) is True:
                    return
                event_bus.publish(GamePluginsChanged(domain_name=saved_plugin.domain_name))
                event_bus.publish(GameSelected(game_id=game_name))
                if getattr(switcher, "_destroyed", False) is not True and hasattr(
                    switcher, "main_stack"
                ):
                    switcher.main_stack.set_visible_child_name("grid")
                if hasattr(window, "on_game_selected"):
                    window.on_game_selected(game_name)
                if hasattr(window, "switch_to_mods"):
                    window.switch_to_mods()
                elif hasattr(window, "stack") and window.stack:
                    window.stack.set_visible_child_name("list")

            def _on_persist_error(err: Exception) -> None:
                logger.error("Failed persisting active game %s: %s", game_name, err, exc_info=True)
                _on_persisted(None)

            run_in_background(_persist_active, _on_persisted, _on_persist_error)

        if hasattr(window, "stack") and window.stack:
            window.stack.set_visible_child_name("game_switcher")
        switcher.open_new_game_config(
            initial_path=initial_path,
            initial_name=initial_name,
            return_to_view="onboarding",
            on_created_cb=_on_custom_saved,
        )

    def _on_manage_game_clicked(self, app: dict[str, Any]) -> None:
        if app.get("preset_matched") is False and app.get("path"):
            path = Path(app["path"])
            candidate_name = str(app.get("name") or "").strip() or None
            self._open_new_game_in_config_view(initial_path=path, initial_name=candidate_name)
            return

        existing_plugin = app.get("plugin")
        path = Path(app["path"])

        def _task() -> Any:
            plugin = (
                existing_plugin if existing_plugin is not None else detect_game_plugin_data(path)
            )
            plugin_registry.save_plugin(plugin)
            config.active_game_id = plugin.display_name or plugin.game_id
            config.save_settings()
            return plugin

        def _on_success(plugin: Any) -> None:
            if self._destroyed:
                return
            game_name = plugin.display_name or plugin.game_id
            event_bus.publish(GamePluginsChanged(domain_name=plugin.domain_name))
            event_bus.publish(GameSelected(game_id=game_name))

            if hasattr(self.window, "on_game_selected"):
                self.window.on_game_selected(game_name)
            elif hasattr(self.window, "stack") and self.window.stack:
                self.window.stack.set_visible_child_name("list")

        def _on_error(err: Exception) -> None:
            if self._destroyed:
                return
            logger.error("Failed to configure game from Steam app: %s", err, exc_info=True)

        run_in_background(_task, _on_success, _on_error)

    def _on_add_manually_clicked(self, _btn: Gtk.Button) -> None:
        self._open_new_game_in_config_view()
