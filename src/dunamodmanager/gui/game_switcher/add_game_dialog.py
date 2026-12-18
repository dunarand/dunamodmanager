"""Dialog for discovering and adding installed games to dunamodmanager."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GamePluginsChanged, GameSelected, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.detection import get_discoverable_games
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import create_scaled_texture_from_bytes
from dunamodmanager.gui.components.adaptive_row import AdaptiveActionRow
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.preferences.dialogs.custom_game import AddCustomGameDialog
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast, safe_markup_escape

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager

logger = logging.getLogger(__name__)

THUMB_WIDTH = 160
THUMB_HEIGHT = 90  # Strict 16:9 ratio (160 * 9 / 16)


class AddGameDialog(Adw.Window):
    """Modal dialog presenting auto-detected Steam games and manual directory configuration."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        manager: ModManager | None = None,
        on_game_added: Any | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_title(translate("ui.game_switcher.add_game_dialog.title"))
        self.set_modal(True)
        if parent and isinstance(parent, Gtk.Window):
            self.set_transient_for(parent)
        self.set_default_size(840, 680)
        self.set_size_request(600, 480)
        bind_escape_to_close(self)

        self._manager = manager
        self._on_game_added = on_game_added
        self._all_candidates: list[dict[str, Any]] = []
        self._candidate_rows: dict[int, AdaptiveActionRow] = {}
        self._closed = False
        self.connect("close-request", self._on_close_request)
        self.connect("destroy", self._on_destroy)

        toolbar_view = Adw.ToolbarView()
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_end_title_buttons(False)

        self.btn_cancel = Gtk.Button(label=translate("ui.common.cancel"))
        self.btn_cancel.connect("clicked", lambda _: self.close())
        self.header_bar.pack_start(self.btn_cancel)

        title_lbl = Gtk.Label(label=translate("ui.game_switcher.add_game_dialog.title"))
        title_lbl.add_css_class("heading")
        self.header_bar.set_title_widget(title_lbl)

        self.btn_manual_folder = Gtk.Button(
            label=translate("ui.game_switcher.add_game_dialog.manual_folder_btn")
        )
        self.btn_manual_folder.add_css_class("flat")
        self.btn_manual_folder.connect("clicked", self._on_manual_folder_clicked)
        self.header_bar.pack_end(self.btn_manual_folder)

        toolbar_view.add_top_bar(self.header_bar)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)

        self.scanning_box = self._build_scanning_view()
        self.stack.add_named(self.scanning_box, "scanning")

        self.discovered_box = self._build_discovered_view()
        self.stack.add_named(self.discovered_box, "discovered")

        self.no_results_page = self._build_no_results_view()
        self.stack.add_named(self.no_results_page, "no_results")

        toolbar_view.set_content(self.stack)
        self.set_content(toolbar_view)

        self._start_scan()

    def _on_close_request(self, *_args: Any) -> bool:
        self._closed = True
        return False

    def _on_destroy(self, *_args: Any) -> None:
        self._closed = True
        self._candidate_rows.clear()

    def _build_scanning_view(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        box.set_valign(Gtk.Align.CENTER)
        box.set_halign(Gtk.Align.CENTER)
        box.set_vexpand(True)

        spinner = Gtk.Spinner()
        spinner.set_size_request(48, 48)
        spinner.start()
        box.append(spinner)

        title = Gtk.Label(label=translate("ui.game_switcher.add_game_dialog.scanning_title"))
        title.add_css_class("title-2")
        box.append(title)

        desc = Gtk.Label(label=translate("ui.game_switcher.add_game_dialog.scanning_desc"))
        desc.add_css_class("dim-label")
        box.append(desc)

        return box

    def _build_discovered_view(self) -> Gtk.Box:
        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        container.set_margin_top(16)
        container.set_margin_bottom(20)
        container.set_margin_start(24)
        container.set_margin_end(24)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            translate("ui.game_switcher.add_game_dialog.search_placeholder")
        )
        self.search_entry.connect("search-changed", self._on_search_changed)
        container.append(self.search_entry)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_hexpand(True)
        scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(800)
        clamp.set_tightening_threshold(700)
        scrolled.set_child(clamp)

        self.results_list = Gtk.ListBox()
        self.results_list.add_css_class("boxed-list")
        self.results_list.set_selection_mode(Gtk.SelectionMode.NONE)
        clamp.set_child(self.results_list)

        container.append(scrolled)
        return container

    def _build_no_results_view(self) -> Adw.StatusPage:
        page = Adw.StatusPage()
        page.set_icon_name(icons.SEARCH)
        page.set_title(translate("ui.game_switcher.add_game_dialog.no_games_title"))
        page.set_description(translate("ui.game_switcher.add_game_dialog.no_games_desc"))

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.set_margin_top(16)

        btn_manual = Gtk.Button(
            label=translate("ui.game_switcher.add_game_dialog.select_folder_btn")
        )
        btn_manual.add_css_class("suggested-action")
        btn_manual.connect("clicked", self._on_manual_folder_clicked)
        btn_box.append(btn_manual)

        page.set_child(btn_box)
        return page

    def _start_scan(self) -> None:
        self.stack.set_visible_child_name("scanning")

        known: list[str] = []
        if self._manager and hasattr(self._manager, "get_known_games"):
            known = self._manager.get_known_games()
        elif hasattr(self.get_transient_for(), "manager"):
            mgr = getattr(self.get_transient_for(), "manager", None)
            if mgr and hasattr(mgr, "get_known_games"):
                known = mgr.get_known_games()

        def _task() -> list[dict[str, Any]]:
            return get_discoverable_games(known_games=known)

        def _success(candidates: list[dict[str, Any]]) -> None:
            if self._closed:
                return
            self._candidate_rows.clear()
            self._all_candidates = candidates
            self._render_candidates()

        def _error(err: Exception) -> None:
            if self._closed:
                return
            logger.error("Failed discovering games: %s", err, exc_info=True)
            self.stack.set_visible_child_name("no_results")

        run_in_background(_task, _success, _error)

    def _render_candidates(self) -> None:
        child = self.results_list.get_first_child()
        while child:
            next_child = child.get_next_sibling()
            self.results_list.remove(child)
            child = next_child

        query = self.search_entry.get_text().strip().lower()
        matching = [
            c
            for c in self._all_candidates
            if not query
            or query in str(c.get("name", "")).lower()
            or query in str(c.get("appid", "")).lower()
            or query in str(c.get("path", "")).lower()
        ]

        if not matching:
            if not self._all_candidates:
                self.stack.set_visible_child_name("no_results")
            else:
                empty_row = Adw.ActionRow()
                empty_row.set_title(translate("ui.game_switcher.empty_title"))
                empty_row.set_subtitle(translate("ui.game_switcher.empty_desc"))
                self.results_list.append(empty_row)
                self.stack.set_visible_child_name("discovered")
            return

        for cand in matching:
            key = id(cand)
            row = self._candidate_rows.get(key)
            if row is None:
                row = self._create_candidate_row(cand)
                self._candidate_rows[key] = row
            self.results_list.append(row)

        self.stack.set_visible_child_name("discovered")

    def _create_candidate_row(self, cand: dict[str, Any]) -> AdaptiveActionRow:
        row = AdaptiveActionRow()
        row.set_use_markup(True)

        title_esc = safe_markup_escape(cand["name"])
        row.set_title(f"<span size='14000' weight='bold'>{title_esc}</span>")

        appid_str = str(cand.get("appid") or "")
        path_str = str(cand.get("path") or "")

        badges: list[str] = []
        if cand.get("preset_matched"):
            preset_lbl = translate("ui.game_switcher.add_game_dialog.preset_badge")
            esc_preset = safe_markup_escape(preset_lbl)
            badges.append(
                f"<span size='10000' weight='bold' foreground='#26a269'>{esc_preset}</span>"
            )
        if appid_str:
            steam_lbl = translate(
                "ui.game_switcher.add_game_dialog.steam_badge",
                appid=appid_str,
            )
            esc_steam = safe_markup_escape(steam_lbl)
            badges.append(f"<span size='10000' alpha='85%'>{esc_steam}</span>")

        badge_markup = " • ".join(badges) if badges else ""
        subtitle_parts = []
        if badge_markup:
            subtitle_parts.append(badge_markup)
        if path_str:
            subtitle_parts.append(
                f"<span size='9500' alpha='85%'><tt>{safe_markup_escape(path_str)}</tt></span>"
            )

        row.set_subtitle("\n".join(subtitle_parts))
        row.set_subtitle_lines(3)
        row.set_margin_top(8)
        row.set_margin_bottom(8)

        fallback = icons.create_symbolic_icon(icons.GAME, ["accent"])
        fallback.set_valign(Gtk.Align.CENTER)
        fallback.set_halign(Gtk.Align.CENTER)
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
        artwork = Artwork(picture, fallback)
        cover_box = artwork.stack
        cover_box.set_size_request(THUMB_WIDTH, THUMB_HEIGHT)
        cover_box.set_valign(Gtk.Align.CENTER)
        cover_box.set_halign(Gtk.Align.CENTER)
        cover_box.set_hexpand(False)
        cover_box.set_vexpand(False)
        cover_box.set_overflow(Gtk.Overflow.HIDDEN)
        cover_box.add_css_class("game-cover-banner")

        if appid_str:
            request = artwork.begin(appid_str)

            def _fetch_thumb(sid=appid_str) -> bytes | None:
                return fetch_steam_app_thumbnail_bytes(sid)

            def _on_thumb_loaded(data: bytes | None) -> None:
                if self._closed:
                    return
                tex: Gdk.Texture | None = None
                if data:
                    try:
                        tex = create_scaled_texture_from_bytes(data, THUMB_WIDTH, THUMB_HEIGHT)
                    except Exception as err:
                        logger.debug("Failed creating scaled thumbnail for %s: %s", appid_str, err)
                artwork.complete(request, tex)

            run_in_background(_fetch_thumb, _on_thumb_loaded, lambda _: _on_thumb_loaded(None))

        row.add_prefix(cover_box)

        btn_manage = Gtk.Button(label=translate("ui.game_switcher.add_game_dialog.manage_btn"))
        btn_manage.add_css_class("suggested-action")
        btn_manage.set_valign(Gtk.Align.CENTER)
        btn_manage.connect("clicked", lambda _b, c=cand: self._on_manage_clicked(c))
        row.add_action(btn_manage)

        return row

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._render_candidates()

    def _on_manage_clicked(self, cand: dict[str, Any]) -> None:
        plugin = cand["plugin"]
        game_name = plugin.display_name or plugin.game_id

        def _task() -> Any:
            plugin_registry.save_plugin(plugin)
            return plugin

        def _on_success(saved_plugin: Any) -> None:
            if self._closed:
                return
            config.active_game_id = game_name
            config.save_settings()

            event_bus.publish(GamePluginsChanged(domain_name=saved_plugin.domain_name))
            event_bus.publish(GameSelected(game_id=game_name))

            parent = self.get_transient_for()
            if parent and hasattr(parent, "add_toast"):
                toast_msg = translate(
                    "ui.game_switcher.add_game_dialog.added_toast", name=game_name
                )
                cast(Any, parent).add_toast(make_plain_toast(toast_msg))

            if callable(self._on_game_added):
                self._on_game_added(game_name)
            elif parent and hasattr(parent, "on_game_selected"):
                cast(Any, parent).on_game_selected(game_name)

            if parent and saved_plugin.deployment_root:
                from dunamodmanager.gui.utils.secondary_staging import (
                    check_and_prompt_secondary_staging,
                )

                check_and_prompt_secondary_staging(
                    parent_window=parent,
                    plugin=saved_plugin,
                    game_path=saved_plugin.deployment_root,
                )

            self.close()

        def _on_error(err: Exception) -> None:
            logger.error("Failed saving game plugin %s: %s", game_name, err, exc_info=True)

        run_in_background(_task, _on_success, _on_error)

    def _on_manual_folder_clicked(self, _btn: Gtk.Button) -> None:
        file_dlg = Gtk.FileDialog(
            title=translate("ui.preferences.dialogs.custom_game.select_game_dir_dialog")
        )

        def _on_finish(dlg: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
            if self._closed:
                return
            try:
                folder = dlg.select_folder_finish(res)
                path_str = folder.get_path() if folder else None
                if path_str:
                    folder_path = Path(path_str)
                    parent = self.get_transient_for()
                    self.close()
                    custom_dlg = AddCustomGameDialog(
                        parent=parent,
                        initial_path=folder_path,
                    )
                    custom_dlg.present()
            except Exception as e:
                logger.debug("Manual folder selection canceled or failed: %s", e)

        file_dlg.select_folder(self, None, _on_finish)
