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
from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.preferences.dialogs.custom_game import AddCustomGameDialog
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.markup import safe_markup_escape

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
        self.connect("destroy", FirstRunOnboardingView._on_destroy)
        self.set_hexpand(True)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_transition_duration(200)
        self.stack.set_vexpand(True)
        self.stack.set_hexpand(True)
        self.append(self.stack)

        self._build_welcome_view()
        self._build_scanning_view()
        self._build_results_view()
        self._build_no_results_view()

        self.stack.set_visible_child_name("welcome")

    def _on_destroy(self) -> None:
        self._destroyed = True
        self._scan_generation += 1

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
        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(860)
        clamp.set_tightening_threshold(600)
        clamp.set_margin_top(32)
        clamp.set_margin_bottom(32)
        clamp.set_margin_start(24)
        clamp.set_margin_end(24)
        scrolled.set_child(clamp)

        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        clamp.set_child(container)

        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        header_text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        header_text_box.set_hexpand(True)

        self.lbl_results_title = Gtk.Label(label=translate("ui.onboarding.discovered_heading"))
        self.lbl_results_title.set_halign(Gtk.Align.START)
        self.lbl_results_title.add_css_class("title-2")
        header_text_box.append(self.lbl_results_title)

        self.lbl_results_count = Gtk.Label()
        self.lbl_results_count.set_halign(Gtk.Align.START)
        self.lbl_results_count.add_css_class("dim-label")
        header_text_box.append(self.lbl_results_count)
        header_box.append(header_text_box)

        action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        action_box.set_valign(Gtk.Align.CENTER)

        btn_rescan = Gtk.Button(
            child=icons.create_symbolic_button_content(
                icons.SCAN, translate("ui.onboarding.rescan_btn")
            )
        )
        btn_rescan.add_css_class("flat")
        btn_rescan.connect("clicked", self._on_start_scan_clicked)
        action_box.append(btn_rescan)

        btn_add_manual = Gtk.Button(label=translate("ui.onboarding.add_manually_btn"))
        btn_add_manual.add_css_class("suggested-action")
        btn_add_manual.connect("clicked", self._on_add_manually_clicked)
        action_box.append(btn_add_manual)

        header_box.append(action_box)
        container.append(header_box)

        self.results_list = Gtk.ListBox()
        self.results_list.add_css_class("boxed-list")
        self.results_list.set_selection_mode(Gtk.SelectionMode.NONE)
        container.append(self.results_list)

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
        self.stack.set_visible_child_name("scanning")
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

    def _display_scan_results(self, apps: list[dict[str, Any]]) -> None:
        # Clear previous rows
        child = self.results_list.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.results_list.remove(child)
            child = next_child

        if not apps:
            self.stack.set_visible_child_name("no_results")
            return

        self.lbl_results_count.set_text(
            translate_plural("ui.onboarding.found_games_count", count=len(apps))
        )

        for app in apps:
            row = self._create_game_result_row(app)
            self.results_list.append(row)

        self.stack.set_visible_child_name("results")

    def _create_game_result_row(self, app: dict[str, Any]) -> AdaptiveActionRow:
        row = AdaptiveActionRow()
        row.set_use_markup(True)
        row.set_title(safe_markup_escape(app["name"]))

        appid_str = str(app.get("appid") or "")
        path_str = str(app.get("path") or "")

        badges: list[str] = []
        if app.get("preset_matched"):
            preset_lbl = translate("ui.game_switcher.add_game_dialog.preset_badge")
            badges.append(
                f"<span size='small' weight='bold' foreground='#26a269'>"
                f"{safe_markup_escape(preset_lbl)}</span>"
            )
        if appid_str:
            badge_text = translate("ui.onboarding.steam_app_badge", appid=appid_str)
            badges.append(f"<span size='small'>{safe_markup_escape(badge_text)}</span>")

        subtitle_parts: list[str] = []
        if badges:
            subtitle_parts.append(" • ".join(badges))
        if path_str:
            subtitle_parts.append(
                f"<span size='x-small' alpha='75%'><tt>{safe_markup_escape(path_str)}</tt></span>"
            )
        row.set_subtitle("\n".join(subtitle_parts))

        fallback = icons.create_symbolic_icon(icons.GAME, ["dim-label"])
        fallback.set_halign(Gtk.Align.CENTER)
        fallback.set_valign(Gtk.Align.CENTER)
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.COVER)
        picture.set_overflow(Gtk.Overflow.HIDDEN)
        artwork = Artwork(picture, fallback)
        cover_box = artwork.stack
        cover_box.set_size_request(80, 45)
        cover_box.set_valign(Gtk.Align.CENTER)
        cover_box.set_halign(Gtk.Align.CENTER)
        cover_box.add_css_class("card")

        if appid_str:
            request = artwork.begin(appid_str)

            def _fetch_thumb_task() -> bytes | None:
                return fetch_steam_app_thumbnail_bytes(appid_str)

            def _on_thumb_loaded(data: bytes | None) -> None:
                if self._destroyed:
                    return
                texture: Gdk.Texture | None = None
                if data:
                    try:
                        texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(data))
                    except Exception as err:
                        logger.debug("Failed decoding onboarding thumbnail %s: %s", appid_str, err)
                artwork.complete(request, texture)

            run_in_background(_fetch_thumb_task, _on_thumb_loaded, lambda _: _on_thumb_loaded(None))

        row.add_prefix(cover_box)

        # Action Button: Manage Game
        btn_manage = Gtk.Button(label=translate("ui.onboarding.manage_game_btn"))
        btn_manage.add_css_class("suggested-action")
        btn_manage.set_valign(Gtk.Align.CENTER)
        btn_manage.connect("clicked", lambda _b, a=app: self._on_manage_game_clicked(a))
        row.btn_manage = btn_manage
        row.add_action(btn_manage)

        return row

    def _on_manage_game_clicked(self, app: dict[str, Any]) -> None:
        existing_plugin = app.get("plugin")
        path = Path(app["path"])

        def _task() -> Any:
            plugin = (
                existing_plugin if existing_plugin is not None else detect_game_plugin_data(path)
            )
            plugin_registry.save_plugin(plugin)
            return plugin

        def _on_success(plugin: Any) -> None:
            if self._destroyed:
                return
            game_name = plugin.display_name or plugin.game_id
            config.active_game_id = game_name
            config.save_settings()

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
        dialog = AddCustomGameDialog(parent=self.window)
        dialog.present()
