"""Page for discovering installed games and adding them to the library."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.events import GamePluginsChanged, GameSelected, event_bus
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.plugins.detection import get_discoverable_games
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.steam import fetch_steam_app_thumbnail_bytes
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import create_scaled_texture_from_bytes
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.rounded_image import RoundedAspectFrame
from dunamodmanager.gui.game_switcher.layout import CARD_SPACING, CARD_WIDTHS, GRID_SIDE_MARGIN
from dunamodmanager.gui.preferences.dialogs.custom_game import AddCustomGameDialog
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.text_overflow import configure_label_overflow

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)


class DiscoveredGameCard(Gtk.Box):
    """Compact game artwork, preset status, and an explicit Add action."""

    def __init__(self, candidate: dict[str, Any], on_add: Callable[[], None]) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.set_hexpand(True)
        self.set_size_request(CARD_WIDTHS["small"], -1)
        self.display_name = str(candidate["name"])
        self.appid = str(candidate.get("appid") or "")
        details = [self.display_name]
        if self.appid:
            details.append(
                translate("ui.game_switcher.add_game_dialog.steam_badge", appid=self.appid)
            )
        if candidate.get("path"):
            details.append(str(candidate["path"]))

        self.add_css_class("card")

        fallback = icons.create_symbolic_icon(icons.GAME, ["accent"])
        fallback.set_pixel_size(48)
        fallback.set_halign(Gtk.Align.CENTER)
        fallback.set_valign(Gtk.Align.CENTER)
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.COVER)
        self.artwork = Artwork(picture, fallback)
        banner = RoundedAspectFrame(ratio=460 / 215, child=self.artwork.stack)
        banner.set_overflow(Gtk.Overflow.HIDDEN)
        self.append(banner)

        info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, vexpand=True)
        info.set_margin_top(14)
        info.set_margin_bottom(14)
        info.set_margin_start(14)
        info.set_margin_end(14)
        self.append(info)

        title = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if candidate.get("preset_matched"):
            preset = icons.create_symbolic_icon(icons.BADGE_CHECK, ["success"])
            preset.set_tooltip_text(translate("ui.game_switcher.add_game_dialog.preset_badge"))
            preset.set_valign(Gtk.Align.START)
            title.append(preset)
        self.title_label = Gtk.Label(xalign=0)
        configure_label_overflow(self.title_label, self.display_name, lines=2, hexpand=True)
        self.title_label.add_css_class("heading")
        title.append(self.title_label)
        info.append(title)

        source = Gtk.Label(xalign=0, halign=Gtk.Align.START)
        source.set_text(translate("ui.game_switcher.add_game_dialog.steam_source"))
        source.set_tooltip_text("\n".join(details))
        source.add_css_class("dim-label")
        info.append(source)

        self.add_button = Gtk.Button(
            label=translate("ui.game_switcher.add_game_dialog.manage_btn"),
            valign=Gtk.Align.END,
            vexpand=True,
        )
        self._add_handler = self.add_button.connect("clicked", lambda _button: on_add())
        info.append(self.add_button)

    def dispose(self) -> None:
        """Release artwork and the page callback before detaching the card."""
        self.artwork.reset()
        if self._add_handler:
            self.add_button.disconnect(self._add_handler)
            self._add_handler = 0


class AddGameView(Gtk.Box):
    """Discover installed games inside the Managed Games page stack."""

    def __init__(
        self,
        window: MainWindow,
        manager: ModManager,
        on_close: Callable[[], None],
        on_game_added: Callable[[str], None],
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window = window
        self._manager = manager
        self._on_close = on_close
        self._on_game_added = on_game_added
        self._all_candidates: list[dict[str, Any]] = []
        self._candidate_cards: dict[int, DiscoveredGameCard] = {}
        self._closed = False
        self._saving = False
        self._folder_pending = False
        self._columns = 1
        self._breakpoints: dict[Adw.Breakpoint, int] = {}
        self._escape_controller = bind_escape_to_close(self, self.close)
        self._handlers: list[tuple[Gtk.Widget, int]] = []
        self._handlers.append((self, self.connect("destroy", self._on_destroy)))

        header = Adw.HeaderBar()
        header.set_show_start_title_buttons(False)
        self.back_button = icons.create_symbolic_button(
            icons.BACK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.game_switcher.add_game_dialog.back_tooltip"),
        )
        self._handlers.append(
            (self.back_button, self.back_button.connect("clicked", self._on_back))
        )
        header.pack_start(self.back_button)
        header.set_title_widget(
            Adw.WindowTitle(title=translate("ui.game_switcher.add_game_dialog.title"))
        )
        self.btn_manual_folder = icons.create_symbolic_button(
            icons.OPEN_FOLDER,
            css_classes=["header-icon-btn"],
            tooltip_text="\n".join(
                (
                    translate("ui.game_switcher.add_game_dialog.manual_hint"),
                    translate("ui.game_switcher.add_game_dialog.manual_folder_btn"),
                )
            ),
            accessible_label=translate("ui.game_switcher.add_game_dialog.select_folder_btn"),
        )
        self._handlers.append(
            (
                self.btn_manual_folder,
                self.btn_manual_folder.connect("clicked", self._on_manual_folder_clicked),
            )
        )
        header.pack_end(self.btn_manual_folder)
        self.append(header)

        self.stack = Gtk.Stack(vexpand=True, hexpand=True)
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.breakpoint_bin = Adw.BreakpointBin(child=self.stack, vexpand=True, hexpand=True)
        self.breakpoint_bin.set_size_request(300, 200)
        for columns in (2, 3):
            minimum = CARD_WIDTHS["small"] * columns + CARD_SPACING * (columns - 1)
            minimum += GRID_SIDE_MARGIN * 2
            condition = Adw.breakpoint_condition_parse(f"min-width: {minimum}px")
            breakpoint = Adw.Breakpoint.new(condition)
            self._breakpoints[breakpoint] = columns
            self.breakpoint_bin.add_breakpoint(breakpoint)
        self._handlers.append(
            (
                self.breakpoint_bin,
                self.breakpoint_bin.connect(
                    "notify::current-breakpoint", self._on_breakpoint_changed
                ),
            )
        )
        self.append(self.breakpoint_bin)

        scanning = Adw.StatusPage(
            title=translate("ui.game_switcher.add_game_dialog.scanning_title"),
            description=translate("ui.game_switcher.add_game_dialog.scanning_desc"),
        )
        scanning.set_child(Gtk.Spinner(spinning=True, halign=Gtk.Align.CENTER))
        self.stack.add_named(scanning, "scanning")
        self.stack.add_named(self._build_discovered_view(), "discovered")
        self.no_results_page = Adw.StatusPage(
            icon_name=icons.SEARCH,
            title=translate("ui.game_switcher.add_game_dialog.no_games_title"),
            description=translate("ui.game_switcher.add_game_dialog.no_games_desc"),
        )
        self.stack.add_named(self.no_results_page, "no_results")
        self._start_scan()

    def _build_discovered_view(self) -> Gtk.Widget:
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content.set_margin_top(GRID_SIDE_MARGIN)
        content.set_margin_bottom(GRID_SIDE_MARGIN)
        content.set_margin_start(GRID_SIDE_MARGIN)
        content.set_margin_end(GRID_SIDE_MARGIN)
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            translate("ui.game_switcher.add_game_dialog.search_placeholder")
        )
        self._handlers.append(
            (
                self.search_entry,
                self.search_entry.connect("search-changed", self._on_search_changed),
            )
        )
        content.append(self.search_entry)

        section = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        heading = Gtk.Label(
            label=translate("ui.game_switcher.add_game_dialog.discovered_heading"),
            xalign=0,
            hexpand=True,
        )
        heading.add_css_class("heading")
        section.append(heading)
        self.results_count = Gtk.Label()
        self.results_count.add_css_class("dim-label")
        section.append(self.results_count)
        content.append(section)

        self.results_grid = Gtk.Grid(
            column_homogeneous=True,
            row_spacing=CARD_SPACING,
            column_spacing=CARD_SPACING,
            valign=Gtk.Align.START,
        )
        content.append(self.results_grid)
        self.empty_search = Adw.StatusPage(
            icon_name=icons.SEARCH,
            title=translate("ui.game_switcher.empty_title"),
            description=translate("ui.game_switcher.empty_desc"),
            visible=False,
        )
        content.append(self.empty_search)
        clamp = Adw.Clamp(child=content)
        width = CARD_WIDTHS["medium"] * 3 + CARD_SPACING * 2 + GRID_SIDE_MARGIN * 2
        clamp.set_maximum_size(width)
        clamp.set_tightening_threshold(width)
        return Gtk.ScrolledWindow(
            child=clamp,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.AUTOMATIC,
        )

    def close(self) -> None:
        """Return to managed games without closing the application window."""
        if not self._closed and not self._saving:
            self._on_close()

    def _on_back(self, _button: Gtk.Button) -> None:
        self.close()

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._render_candidates()

    def _on_breakpoint_changed(self, _bin: Adw.BreakpointBin, _property: Any) -> None:
        current = self.breakpoint_bin.get_current_breakpoint()
        columns = self._breakpoints.get(current, 1) if current is not None else 1
        if columns != self._columns:
            self._columns = columns
            if self._all_candidates:
                self._render_candidates()

    def _on_destroy(self, _widget: Gtk.Widget) -> None:
        self.dispose()

    def dispose(self) -> None:
        """Invalidate callbacks and cancel owned artwork when leaving the page."""
        if self._closed:
            return
        self._closed = True
        for card in self._candidate_cards.values():
            card.dispose()
        self._candidate_cards.clear()
        for widget, handler in self._handlers:
            widget.disconnect(handler)
        self._handlers.clear()
        self.remove_controller(self._escape_controller)

    def _start_scan(self) -> None:
        def task() -> list[dict[str, Any]]:
            return get_discoverable_games(known_games=self._manager.get_known_games())

        def success(candidates: list[dict[str, Any]]) -> None:
            if self._closed:
                return
            self._all_candidates = candidates
            self._render_candidates()

        def error(err: Exception) -> None:
            if self._closed:
                return
            logger.error("Failed discovering games: %s", err, exc_info=True)
            self.no_results_page.set_title(
                translate("ui.game_switcher.add_game_dialog.scan_failed")
            )
            self.no_results_page.set_description(
                translate("ui.game_switcher.add_game_dialog.scan_failed_desc")
            )
            self.stack.set_visible_child_name("no_results")

        run_in_background(task, success, error)

    def _render_candidates(self) -> None:
        if self._closed:
            return
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        child = self.results_grid.get_first_child()
        while child:
            self.results_grid.remove(child)
            child = self.results_grid.get_first_child()
        query = self.search_entry.get_text().strip().casefold()
        matching = [
            c
            for c in self._all_candidates
            if any(query in str(c.get(field, "")).casefold() for field in ("name", "appid", "path"))
        ]
        self.results_count.set_text(
            translate_plural("ui.game_switcher.add_game_dialog.results_count", len(matching))
        )
        self.results_grid.set_visible(bool(matching))
        self.empty_search.set_visible(not matching)
        for index, candidate in enumerate(matching):
            key = id(candidate)
            card = self._candidate_cards.get(key)
            if card is None:
                card = DiscoveredGameCard(candidate, lambda c=candidate: self._on_manage_clicked(c))
                self._candidate_cards[key] = card
                self._load_artwork(card)
            self.results_grid.attach(card, index % self._columns, index // self._columns, 1, 1)
        self.stack.set_visible_child_name("discovered" if self._all_candidates else "no_results")
        if focus is not None and focus.is_ancestor(self.results_grid) and focus.get_mapped():
            focus.grab_focus()

    def _load_artwork(self, card: DiscoveredGameCard) -> None:
        if not card.appid:
            return
        request = card.artwork.begin(card.appid)

        def loaded(data: bytes | None) -> None:
            if self._closed:
                return
            texture: Gdk.Texture | None = None
            if data:
                try:
                    texture = create_scaled_texture_from_bytes(data, 460, 215)
                except Exception as err:
                    logger.debug("Failed creating thumbnail for %s: %s", card.appid, err)
            card.artwork.complete(request, texture)

        run_in_background(
            lambda: fetch_steam_app_thumbnail_bytes(card.appid), loaded, lambda _error: loaded(None)
        )

    def _set_saving(self, saving: bool) -> None:
        self._saving = saving
        self.back_button.set_sensitive(not saving)
        self.btn_manual_folder.set_sensitive(not saving)
        self.results_grid.set_sensitive(not saving)

    def _on_manage_clicked(self, candidate: dict[str, Any]) -> None:
        if self._closed or self._saving:
            return
        plugin = candidate["plugin"]
        game_name = plugin.display_name or plugin.game_id
        self._set_saving(True)

        def task() -> BaseGamePlugin:
            plugin_registry.save_plugin(plugin)
            config.active_game_id = game_name
            config.save_settings()
            return plugin

        def success(saved_plugin: BaseGamePlugin) -> None:
            if self._closed:
                return
            self._set_saving(False)
            event_bus.publish(GamePluginsChanged(domain_name=saved_plugin.domain_name))
            event_bus.publish(GameSelected(game_id=game_name))
            self.window.show_toast(
                translate("ui.game_switcher.add_game_dialog.added_toast", name=game_name)
            )
            self._on_game_added(game_name)
            if saved_plugin.deployment_root:
                from dunamodmanager.gui.utils.secondary_staging import (
                    check_and_prompt_secondary_staging,
                )

                check_and_prompt_secondary_staging(
                    parent_window=self.window,
                    plugin=saved_plugin,
                    game_path=saved_plugin.deployment_root,
                )

        def error(err: Exception) -> None:
            if self._closed:
                return
            logger.error("Failed saving game plugin %s: %s", game_name, err, exc_info=True)
            self._set_saving(False)
            self.window.show_toast(translate("ui.game_switcher.add_game_dialog.save_failed"))

        run_in_background(task, success, error)

    def _on_manual_folder_clicked(self, _button: Gtk.Button) -> None:
        if self._closed or self._saving or self._folder_pending:
            return
        self._folder_pending = True
        file_dialog = Gtk.FileDialog(
            title=translate("ui.preferences.dialogs.custom_game.select_game_dir_dialog")
        )

        def finish(dialog: Gtk.FileDialog, result: Gio.AsyncResult) -> None:
            self._folder_pending = False
            if self._closed:
                return
            try:
                folder = dialog.select_folder_finish(result)
                path = folder.get_path() if folder else None
                if path:
                    self.close()
                    custom = AddCustomGameDialog(parent=self.window, initial_path=Path(path))
                    custom.present()
            except Exception as err:
                logger.debug("Manual folder selection canceled or failed: %s", err)

        file_dialog.select_folder(self.window, None, finish)
