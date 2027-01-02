from __future__ import annotations

import logging
import weakref
from typing import Any

from gi.repository import Gdk, Gio, Graphene, Gtk, Pango  # type: ignore

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    GamePluginsChanged,
    GameSelected,
    ModListUpdated,
    ModStatusChanged,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.menus import build_game_context_menu
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.paned_touch import has_active_modal_dialog, is_interactive_target

logger = logging.getLogger(__name__)


def _load_banner(plugin: BaseGamePlugin, artwork: Artwork) -> None:
    request = artwork.begin(plugin.domain_name)
    banner_ref = weakref.ref(artwork)

    def loaded(tex: Gdk.Texture | None) -> None:
        banner = banner_ref()
        if banner is not None:
            banner.complete(request, tex)

    texture_cache.load_game_cover_async(plugin, loaded, 480, 270)


def _detach_widget(widget: Gtk.Widget) -> None:
    """Detach a widget from its parent after clearing focus held inside it."""
    parent = widget.get_parent()
    if parent is None:
        return
    root = widget.get_root()
    if isinstance(root, Gtk.Window):
        focus = root.get_focus()
        if focus is not None and (focus is widget or focus.is_ancestor(widget)):
            root.set_focus(None)
    if isinstance(parent, Gtk.Box):
        parent.remove(widget)
    else:
        widget.unparent()


class GamesSection:
    """
    Manages the streamlined 2-row sidebar games section:
    - Row 0: "Manage Different Game" button to open the Game Switcher view.
    - Row 1: Active Game Card displaying cover banner, title, mod stats, and context menu.
    """

    def __init__(
        self, window: Any, nav_list: Gtk.ListBox, tools_section: Any | None = None
    ) -> None:
        self.window = window
        self.nav_list = nav_list
        self.tools_section = tools_section
        self._unsub_game = None
        self._unsub_plugins = None
        self._unsub_mod_list = None
        self._unsub_mod_status = None
        self._unsub_profile = None
        self._is_refreshing = False
        self._is_destroyed = False
        self._stats_lbl: Gtk.Label | None = None
        self._active_game_id: str | None = None
        self._cached_known_games: list[str] | None = None
        self._known_games_req_id: int = 0
        self._stats_req_id: int = 0
        self._stats_debounce = DebounceTimer(delay_ms=200)
        self._game_context_popover: Gtk.PopoverMenu | None = None
        self._switcher_row: Gtk.ListBoxRow | None = None
        self._switcher_label: Gtk.Label | None = None
        self._game_row: Gtk.ListBoxRow | None = None
        self._game_title_lbl: Gtk.Label | None = None
        self._game_banner_artwork: Artwork | None = None
        self._game_banner_game_id: str | None = None
        self._game_actions_box: Gtk.Box | None = None

        # Subscribe to GameSelected and GamePluginsChanged to refresh
        # when active game or plugins change
        self._unsub_game = event_bus.subscribe(
            GameSelected,
            self._on_game_selected_event,
            dispatch_to_ui=True,
        )
        self._unsub_plugins = event_bus.subscribe(
            GamePluginsChanged,
            self._on_game_plugins_changed_event,
            dispatch_to_ui=True,
        )
        self._unsub_mod_list = event_bus.subscribe(
            ModListUpdated,
            self._on_mod_list_updated,
            dispatch_to_ui=True,
        )
        self._unsub_mod_status = event_bus.subscribe(
            ModStatusChanged,
            self._on_mod_status_changed,
            dispatch_to_ui=True,
        )
        self._unsub_profile = event_bus.subscribe(
            ProfileActivated,
            self._on_profile_activated,
            dispatch_to_ui=True,
        )
        # GTK can emit destroy while Python is collecting the sidebar's object graph.
        section_ref = weakref.ref(self)

        def _on_nav_list_destroy(_nav_list: Gtk.ListBox) -> None:
            section = section_ref()
            if section is not None and not section._is_destroyed:
                section._stop_updates()
                section._release_game_context_menu()

        self.nav_list.connect("destroy", _on_nav_list_destroy)

    def cleanup(self) -> None:
        """Release game rows, pending updates, and event subscriptions."""
        if self._is_destroyed:
            self._release_game_context_menu()
            return
        self._stop_updates()
        self._release_game_context_menu()
        self._clear_game_rows()

    def _dismiss_game_context_menu(self) -> None:
        """Hide the retained game context popover while preserving its native surface."""
        popover = self._game_context_popover
        if popover is not None:
            try:
                popover.popdown()
            except Exception as e:
                logger.debug("Failed dismissing sidebar game popover: %s", e)

    def _release_game_context_menu(self) -> None:
        """Unparent and discard the retained game context popover during teardown."""
        popover = self._game_context_popover
        self._game_context_popover = None
        if popover is not None:
            try:
                popover.popdown()
                if popover.get_parent() is not None:
                    popover.unparent()
            except Exception as e:
                logger.debug("Failed releasing sidebar game popover: %s", e)

    def _stop_updates(self) -> None:
        """Cancel pending updates without accessing the GTK widget hierarchy."""
        self._is_destroyed = True
        self._known_games_req_id += 1
        self._stats_lbl = None
        self._stats_debounce.cancel()
        if self._unsub_game:
            try:
                self._unsub_game()
            except Exception as e:
                logger.debug("Failed unsubscribing game selected event in sidebar: %s", e)
            self._unsub_game = None
        if self._unsub_plugins:
            try:
                self._unsub_plugins()
            except Exception as e:
                logger.debug("Failed unsubscribing game plugins event in sidebar: %s", e)
            self._unsub_plugins = None
        if self._unsub_mod_list:
            try:
                self._unsub_mod_list()
            except Exception as e:
                logger.debug("Failed unsubscribing mod list event in sidebar: %s", e)
            self._unsub_mod_list = None
        if self._unsub_mod_status:
            try:
                self._unsub_mod_status()
            except Exception as e:
                logger.debug("Failed unsubscribing mod status event in sidebar: %s", e)
            self._unsub_mod_status = None
        if self._unsub_profile:
            try:
                self._unsub_profile()
            except Exception as e:
                logger.debug("Failed unsubscribing profile event in sidebar: %s", e)
            self._unsub_profile = None

    def _clear_game_rows(self) -> None:
        self._dismiss_game_context_menu()
        self._stats_lbl = None
        self._switcher_row = None
        self._switcher_label = None
        self._game_row = None
        self._game_title_lbl = None
        self._game_banner_artwork = None
        self._game_banner_game_id = None
        self._game_actions_box = None
        for button_name in ("launch_game_btn", "profile_btn"):
            button = getattr(self.window, button_name, None)
            if isinstance(button, Gtk.Widget):
                _detach_widget(button)

        child = self.nav_list.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            if getattr(child, "_is_game_row", False) or getattr(child, "_is_switcher_row", False):
                connections = getattr(child, "_context_menu_connections", None)
                if connections is not None:
                    removed_controllers: set[Gtk.EventController] = set()
                    for controller, handler_id in connections:
                        if handler_id and controller.handler_is_connected(handler_id):
                            controller.disconnect(handler_id)
                        if controller not in removed_controllers:
                            if controller.get_widget() is child:
                                child.remove_controller(controller)
                            removed_controllers.add(controller)
                    delattr(child, "_context_menu_connections")
                connection = getattr(child, "_context_menu_connection", None)
                if connection is not None:
                    gesture, handler_id = connection
                    if connections is None:
                        if handler_id and gesture.handler_is_connected(handler_id):
                            gesture.disconnect(handler_id)
                        if gesture.get_widget() is child:
                            child.remove_controller(gesture)
                    delattr(child, "_context_menu_connection")

                banner = getattr(child, "_banner_artwork", None)
                if banner is not None:
                    banner.reset()
                    delattr(child, "_banner_artwork")

                self.nav_list.remove(child)
            child = next_child

    def _is_same_game(self, game_id: str | None) -> bool:
        if not game_id or not self._active_game_id:
            return False
        try:
            return get_game_domain(game_id) == get_game_domain(self._active_game_id)
        except Exception as e:
            logger.debug(
                "Failed resolving domain for %s or %s: %s",
                game_id,
                self._active_game_id,
                e,
            )
            return str(game_id).lower() == str(self._active_game_id).lower()

    def _schedule_stats_refresh(self) -> None:
        if self._stats_lbl is None or not self._active_game_id:
            return
        self._stats_debounce.debounce(self.refresh_stats)

    def _on_mod_list_updated(self, evt: ModListUpdated) -> None:
        if self._is_same_game(getattr(evt, "game_id", None)):
            self._schedule_stats_refresh()

    def _on_mod_status_changed(self, evt: ModStatusChanged) -> None:
        if self._is_same_game(getattr(evt, "game_id", None)):
            self._schedule_stats_refresh()

    def _on_profile_activated(self, evt: ProfileActivated) -> None:
        if self._is_same_game(getattr(evt, "game_id", None)):
            self._schedule_stats_refresh()

    def refresh_stats(self) -> None:
        """Asynchronously query and update the mod count and active count label."""
        if self._stats_lbl is None or not self._active_game_id:
            return

        if hasattr(self, "_stats_debounce") and self._stats_debounce:
            self._stats_debounce.cancel()
        self._stats_req_id += 1
        req_id = self._stats_req_id
        active_gid = self._active_game_id
        target_lbl = self._stats_lbl

        manager = self.window.manager

        def _fetch_stats(gid=active_gid):
            domain = get_game_domain(gid)
            try:
                metrics = manager.db.get_game_loadout_metrics(domain)
            except Exception as e:
                logger.debug("Failed getting loadout metrics for %s: %s", domain, e)
                metrics = None

            if isinstance(metrics, dict) and "total_mods" in metrics:
                total = metrics["total_mods"]
                active = metrics["enabled_mods"] + metrics.get("active_tools", 0)
                return total, active

            summaries = manager.db.get_installed_mod_summaries(domain)
            if isinstance(summaries, list):
                total = len(summaries)
                active = sum(
                    1
                    for s in summaries
                    if s.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                )
                return total, active
            return 0, 0

        def _stats_success(res: tuple[int, int]):
            if req_id != self._stats_req_id or self._stats_lbl is not target_lbl:
                return
            total, active = res
            if total == 0:
                target_lbl.set_label(
                    translate_plural("ui.navigation.sidebar.mods_installed_count", 0)
                )
            else:
                target_lbl.set_label(
                    translate(
                        "ui.navigation.sidebar.mods_installed_with_active",
                        total=total,
                        staged=active,
                    )
                )

        run_in_background(_fetch_stats, _stats_success, lambda _: None)

    def _on_game_selected_event(self, _evt: Any) -> None:
        if not self._is_destroyed:
            self.refresh_game_list(fetch_known_games=False)

    def _on_game_plugins_changed_event(self, _evt: Any) -> None:
        if not self._is_destroyed:
            self.refresh_game_list(fetch_known_games=True)

    def _refresh_known_games_async(self) -> None:
        """Fetch known games off the main thread and re-render if the list changed."""
        if self._is_destroyed or not hasattr(self.window, "manager") or self.window.manager is None:
            return
        self._known_games_req_id += 1
        req_id = self._known_games_req_id
        manager = self.window.manager

        def _fetch() -> list[str]:
            return manager.get_known_games()

        def _on_success(known_games: list[str]) -> None:
            if self._is_destroyed or req_id != self._known_games_req_id:
                return
            if not isinstance(known_games, list):
                return
            if self._cached_known_games != known_games:
                self.refresh_game_list(known_games=known_games)

        run_in_background(
            _fetch,
            _on_success,
            lambda err: logger.debug("Failed refreshing sidebar known games: %s", err),
        )

    def refresh_game_list(
        self,
        known_games: list[str] | None = None,
        *,
        fetch_known_games: bool = False,
    ) -> None:
        """Populate the sidebar with Row 0 (Manage Different Game) and Row 1 (Active Game Card)."""
        if self._is_refreshing or self._is_destroyed:
            return
        self._is_refreshing = True

        try:
            active_game_id = config.get_active_game_id() or config.active_game_id
            if known_games is not None:
                self._cached_known_games = list(known_games)
                effective_known_games = self._cached_known_games
            elif self._cached_known_games is not None:
                effective_known_games = list(self._cached_known_games)
                if active_game_id and not effective_known_games:
                    effective_known_games = [active_game_id]
            else:
                effective_known_games = [active_game_id] if active_game_id else []

            if known_games is None and fetch_known_games:
                self._refresh_known_games_async()

            has_active_game = bool(active_game_id and effective_known_games)
            self._active_game_id = active_game_id if has_active_game else None

            # Update game-specific tools visibility
            tools_sec = self.tools_section or getattr(
                getattr(self.window, "library_pane", None), "tools_section", None
            )
            if tools_sec and hasattr(tools_sec, "set_visible"):
                tools_sec.set_visible(has_active_game)

            managed_title = translate("ui.navigation.sidebar.managed_games")
            if (
                has_active_game
                and self._game_row is not None
                and self._game_row.get_parent() is self.nav_list
                and self._switcher_row is not None
                and self._switcher_row.get_parent() is self.nav_list
            ):
                self._dismiss_game_context_menu()
                self._switcher_row.target_id = "game_switcher"  # type: ignore[attr-defined]
                self._switcher_row.set_tooltip_text(
                    translate("ui.navigation.sidebar.switch_games_tooltip")
                )
                if self._switcher_label is not None:
                    self._switcher_label.set_label(managed_title)

                self._game_row.game_id = active_game_id  # type: ignore[attr-defined]
                from dunamodmanager.core.plugins.registry import plugin_registry

                plugin = plugin_registry.get_plugin(active_game_id) if active_game_id else None
                display_name = (
                    plugin.display_name
                    if plugin and plugin.display_name
                    else (active_game_id or translate("ui.navigation.sidebar.no_game_selected"))
                )
                if self._game_title_lbl is not None:
                    self._game_title_lbl.set_markup(f"<b>{safe_markup_escape(display_name)}</b>")
                if self._game_banner_artwork is not None:
                    if plugin is not None:
                        if self._game_banner_game_id != active_game_id:
                            _load_banner(plugin, self._game_banner_artwork)
                            self._game_banner_game_id = active_game_id
                    else:
                        self._game_banner_artwork.reset()
                        self._game_banner_game_id = None
                if self._game_actions_box is not None:
                    for button_name in ("launch_game_btn", "profile_btn"):
                        btn = getattr(self.window, button_name, None)
                        if (
                            isinstance(btn, Gtk.Widget)
                            and btn.get_parent() is not self._game_actions_box
                        ):
                            _detach_widget(btn)
                            self._game_actions_box.append(btn)
                self.refresh_stats()
                if hasattr(self.window, "update_header_profile_label"):
                    self.window.update_header_profile_label()
                current_view = getattr(self.window, "stack", None)
                visible_name = current_view.get_visible_child_name() if current_view else None
                library_pane = getattr(self.window, "library_pane", None)
                if visible_name not in (None, "list", "empty") and library_pane is not None:
                    library_pane.sync_selection_to_view(visible_name)
                else:
                    self._select_row_silently(self._game_row)
                self.window._is_initializing_games = False
                return

            self._clear_game_rows()
            self._active_game_id = active_game_id if has_active_game else None

            # ── Row 0: "Manage Different Game" / "No Games Managed" ───────────
            switcher_row = Gtk.ListBoxRow()
            switcher_row._is_switcher_row = True  # type: ignore[attr-defined]
            switcher_row._is_game_row = False  # type: ignore[attr-defined]
            switcher_row.target_id = "game_switcher" if effective_known_games else "onboarding"  # type: ignore[attr-defined]
            switcher_row.set_cursor_from_name("pointer")
            switcher_row.set_tooltip_text(
                translate("ui.navigation.sidebar.switch_games_tooltip")
                if effective_known_games
                else translate("ui.onboarding.unmanaged_sidebar_hint")
            )

            sbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            sbox.set_margin_top(6)
            sbox.set_margin_bottom(6)
            sbox.set_margin_start(12)
            sbox.set_margin_end(12)

            icon = icons.create_symbolic_icon(icons.GAME, ["accent"])
            sbox.append(icon)

            lbl_switcher = Gtk.Label(
                label=f"{managed_title} ({len(effective_known_games)})"
                if not has_active_game
                else managed_title
            )
            lbl_switcher.set_halign(Gtk.Align.START)
            lbl_switcher.set_hexpand(True)
            sbox.append(lbl_switcher)
            self._switcher_row = switcher_row
            self._switcher_label = lbl_switcher

            chevron = icons.create_symbolic_icon(icons.CHEVRON_RIGHT, ["dim-label"])
            sbox.append(chevron)

            switcher_row.set_child(sbox)
            self.nav_list.insert(switcher_row, 0)

            if not has_active_game:
                self.nav_list.select_row(switcher_row)
                self.window._is_initializing_games = False
                return

            # ── Row 1: Active Game Card ───────────────────────────────────────
            game_row = Gtk.ListBoxRow()
            game_row._is_game_row = True  # type: ignore[attr-defined]
            game_row._is_switcher_row = False  # type: ignore[attr-defined]
            game_row.game_id = active_game_id  # type: ignore[attr-defined]
            game_row.set_cursor_from_name("pointer")

            gbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            gbox.set_vexpand(False)
            gbox.set_margin_top(4)
            gbox.set_margin_bottom(6)
            gbox.set_margin_start(10)
            gbox.set_margin_end(10)

            # Banner container (16:9 ratio, strictly preserving image proportions)
            banner_frame = Gtk.AspectFrame.new(0.5, 0.5, 16.0 / 9.0, False)
            banner_frame.set_hexpand(True)
            banner_frame.set_vexpand(False)
            banner_frame.set_valign(Gtk.Align.START)
            banner_frame.set_size_request(-1, 124)
            banner_frame.set_overflow(Gtk.Overflow.HIDDEN)
            gbox.append(banner_frame)

            # Retrieve plugin and cover path
            from dunamodmanager.core.plugins.registry import plugin_registry

            plugin = plugin_registry.get_plugin(active_game_id) if active_game_id else None
            display_name = (
                plugin.display_name
                if plugin and plugin.display_name
                else (active_game_id or translate("ui.navigation.sidebar.no_game_selected"))
            )

            fallback = icons.create_symbolic_icon(icons.GAME, ["accent"])
            fallback.set_valign(Gtk.Align.CENTER)
            fallback.set_halign(Gtk.Align.CENTER)
            picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
            picture.set_size_request(-1, 124)
            picture.add_css_class("game-cover-banner")
            artwork = Artwork(picture, fallback)
            banner_frame.set_child(artwork.stack)
            game_row._banner_artwork = artwork  # type: ignore[attr-defined]
            self._game_banner_artwork = artwork

            if plugin:
                _load_banner(plugin, artwork)
                self._game_banner_game_id = active_game_id
            else:
                self._game_banner_game_id = None

            # Title label
            lbl_title = Gtk.Label(
                label=f"<b>{safe_markup_escape(display_name)}</b>",
                use_markup=True,
                halign=Gtk.Align.START,
                ellipsize=Pango.EllipsizeMode.END,
            )
            gbox.append(lbl_title)
            self._game_title_lbl = lbl_title

            # Subtitle stats label
            stats_lbl = Gtk.Label(
                label=translate("ui.navigation.sidebar.loading_mods"),
                halign=Gtk.Align.START,
                ellipsize=Pango.EllipsizeMode.END,
            )
            stats_lbl.add_css_class("dim-label")
            gbox.append(stats_lbl)
            self._stats_lbl = stats_lbl

            # Game Actions Container (Launch Game + Profile Switcher side-by-side)
            actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            actions_box.set_homogeneous(True)
            actions_box.set_hexpand(True)
            actions_box.set_halign(Gtk.Align.FILL)
            actions_box.set_margin_top(6)
            actions_box.set_margin_bottom(2)

            launch_btn = getattr(self.window, "launch_game_btn", None)
            if isinstance(launch_btn, Gtk.Widget):
                _detach_widget(launch_btn)
                actions_box.append(launch_btn)

            prof_btn = getattr(self.window, "profile_btn", None)
            if isinstance(prof_btn, Gtk.Widget):
                _detach_widget(prof_btn)
                actions_box.append(prof_btn)

            gbox.append(actions_box)
            self._game_actions_box = actions_box
            self._game_row = game_row

            self.refresh_stats()
            if hasattr(self.window, "update_header_profile_label"):
                self.window.update_header_profile_label()

            game_row.set_child(gbox)

            # Right-click, touch long-press, and keyboard (Menu / Shift+F10) context menu
            gesture = Gtk.GestureClick.new()
            gesture.set_button(3)
            handler_id = gesture.connect("pressed", self.on_game_row_right_clicked, active_game_id)
            game_row.add_controller(gesture)

            long_press = Gtk.GestureLongPress(touch_only=True)
            long_press_begin_id = long_press.connect(
                "begin", self._on_game_row_long_press_begin, game_row
            )
            long_press_id = long_press.connect(
                "pressed", self._on_game_row_long_pressed, active_game_id, game_row
            )
            game_row.add_controller(long_press)

            key_controller = Gtk.EventControllerKey.new()
            key_handler_id = key_controller.connect(
                "key-pressed", self._on_game_row_key_pressed, active_game_id, game_row
            )
            game_row.add_controller(key_controller)

            game_row._context_menu_connection = (  # type: ignore[attr-defined]
                gesture,
                handler_id,
            )
            game_row._context_menu_connections = [  # type: ignore[attr-defined]
                (gesture, handler_id),
                (long_press, long_press_begin_id),
                (long_press, long_press_id),
                (key_controller, key_handler_id),
            ]

            self.nav_list.insert(game_row, 1)

            # Keep the current page selected when rebuilding the game rows.
            current_view = getattr(self.window, "stack", None)
            visible_name = current_view.get_visible_child_name() if current_view else None
            library_pane = getattr(self.window, "library_pane", None)
            if visible_name not in (None, "list", "empty") and library_pane is not None:
                library_pane.sync_selection_to_view(visible_name)
            else:
                self._select_row_silently(game_row)

            self.window._is_initializing_games = False
        finally:
            self._is_refreshing = False

    def _select_row_silently(self, row: Gtk.ListBoxRow | None) -> None:
        """Select a sidebar row without triggering a redundant navigation callback."""
        library_pane = getattr(self.window, "library_pane", None)
        handler_id = getattr(library_pane, "_nav_selected_handler", None)
        if handler_id is not None and self.nav_list.handler_is_connected(handler_id):
            with self.nav_list.handler_block(handler_id):
                self.nav_list.select_row(row)
        else:
            self.nav_list.select_row(row)

    def refresh_game_banner(self, game_id: str) -> None:
        """Refresh the cover banner image for the active game row in the sidebar."""
        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.get_plugin(game_id)
        if not plugin:
            return

        child = self.nav_list.get_first_child()
        while child:
            if getattr(child, "_is_game_row", False):
                row_gid = getattr(child, "game_id", None)
                if row_gid in (plugin.game_id, plugin.domain_name, plugin.display_name):
                    artwork = getattr(child, "_banner_artwork", None)
                    if artwork is not None:
                        _load_banner(plugin, artwork)
            child = child.get_next_sibling()

    def _show_game_context_menu(
        self,
        game_id: str,
        row: Gtk.ListBoxRow,
        coords: tuple[float, float] | None = None,
    ) -> None:
        """Build and pop up the retained game context menu anchored to the sidebar."""
        if self._is_destroyed:
            return
        host = self.nav_list.get_ancestor(Gtk.Box) or self.nav_list
        if not host.get_mapped():
            return
        source_widget = row.get_child() or row
        translated_coords: tuple[float, float] | None = coords
        if coords is not None:
            ok, point = row.compute_point(host, Graphene.Point().init(coords[0], coords[1]))
            if ok:
                translated_coords = (point.x, point.y)
        elif source_widget.get_width() > 0 and source_widget.get_height() > 0:
            ok, point = source_widget.compute_point(
                host,
                Graphene.Point().init(
                    source_widget.get_width() / 2.0,
                    source_widget.get_height() / 2.0,
                ),
            )
            if ok:
                translated_coords = (point.x, point.y)

        if self._game_context_popover is None:
            self._game_context_popover = Gtk.PopoverMenu.new_from_model(Gio.Menu.new())

        popover = build_game_context_menu(
            window=self.window,
            game_id=game_id,
            coords=translated_coords,
            parent_widget=host,
            popover=self._game_context_popover,
        )
        popover.popup()

    def _on_game_row_long_press_begin(
        self,
        gesture: Gtk.GestureLongPress,
        sequence: Gdk.EventSequence | None,
        row: Gtk.ListBoxRow,
    ) -> None:
        if has_active_modal_dialog(row):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        ok, x, y = gesture.get_point(sequence)
        if ok and is_interactive_target(row, x, y):
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _on_game_row_long_pressed(
        self,
        gesture: Gtk.GestureLongPress,
        x: float,
        y: float,
        game_id: str,
        row: Gtk.ListBoxRow,
    ) -> None:
        """Show game context menu on touch long-press without activating the row."""
        if has_active_modal_dialog(row) or is_interactive_target(row, x, y):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        resolved_game_id = getattr(row, "game_id", None) or game_id
        self._show_game_context_menu(resolved_game_id, row, coords=(x, y))

    def _on_game_row_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
        game_id: str,
        row: Gtk.ListBoxRow,
    ) -> bool:
        """Open game context menu via Menu key or Shift+F10."""
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Menu or (keyval == Gdk.KEY_F10 and shift):
            resolved_game_id = getattr(row, "game_id", None) or game_id
            self._show_game_context_menu(resolved_game_id, row)
            return True
        return False

    def on_game_row_right_clicked(
        self,
        gesture: Gtk.GestureClick,
        n_press: int,
        x: float,
        y: float,
        game_id: str,
        row: Gtk.ListBoxRow | None = None,
    ) -> None:
        """Show context menu for active game item in the sidebar without focusing modlist."""
        if row is None:
            widget = gesture.get_widget()
            if not isinstance(widget, Gtk.ListBoxRow):
                return
            row = widget

        resolved_game_id = getattr(row, "game_id", None) or game_id
        self._show_game_context_menu(resolved_game_id, row, coords=(x, y))
