"""Browse and switch managed games in a responsive grid or list."""

from __future__ import annotations

import logging
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Graphene, Gtk, Pango

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    GameCoverArtUpdated,
    GamePluginsChanged,
    GameSelected,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_markup, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.cache.texture_cache import texture_cache
from dunamodmanager.gui.components.artwork import Artwork
from dunamodmanager.gui.components.game_icon import GameIcon
from dunamodmanager.gui.components.rounded_image import RoundedAspectFrame
from dunamodmanager.gui.game_switcher.add_game_view import AddGameView
from dunamodmanager.gui.game_switcher.game_config_view import GameConfigView
from dunamodmanager.gui.game_switcher.layout import CARD_SPACING, CARD_WIDTHS, GRID_SIDE_MARGIN
from dunamodmanager.gui.menus import build_game_context_menu
from dunamodmanager.gui.utils.async_helpers import BackgroundTaskHandle, run_in_background
from dunamodmanager.gui.utils.markup import make_plain_action_row, safe_markup_escape
from dunamodmanager.gui.utils.paned_touch import has_active_modal_dialog, is_interactive_target
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)

MAX_COLUMN_OPTIONS = range(1, 7)
LIST_WIDTH = 760
PANE_STATE_KEY = "game_switcher"


class GameCard(Gtk.Box):
    """Visual card displaying a managed game with cover art, stats, and switch action."""

    def __init__(
        self,
        pane: GameSwitcherPane,
        game_id: str,
        display_name: str,
        *,
        card_width: int = CARD_WIDTHS["medium"],
        favorites: frozenset[str] | set[str] = frozenset(),
        load_cover: bool = True,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.pane: GameSwitcherPane | None = pane
        self.game_id = game_id
        self._destroyed = False
        self._signal_connections: list[tuple[Any, int]] = []
        self._stats_generation = 0
        self._stats_task: BackgroundTaskHandle | None = None
        self._list_row: Adw.ActionRow | None = None
        self._list_icon: GameIcon | None = None
        self.mod_count: int | None = None
        self._card_width = card_width
        self._connect_signal(self, "destroy", GameCard._on_destroy)
        self.display_name = display_name
        self.set_cursor_from_name("pointer")
        self.set_focusable(True)
        self.set_hexpand(True)
        self.set_vexpand(False)

        card_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        card_box.add_css_class("card")
        card_box.set_vexpand(True)
        self.card_box = card_box
        self.append(card_box)

        self.plugin = plugin_registry.get_plugin(game_id)
        domain = self.plugin.domain_name if self.plugin else get_game_domain(game_id)
        self.domain = domain
        engine = getattr(self.plugin, "engine", "") if self.plugin else ""
        self.engine = engine

        self._searchable_text = f"{display_name} {game_id} {domain} {engine}".lower()

        self.banner_box = RoundedAspectFrame()
        self.banner_box.set_vexpand(False)
        self.banner_box.set_overflow(Gtk.Overflow.HIDDEN)
        card_box.append(self.banner_box)

        self._placeholder_box = self._create_placeholder_banner()
        picture = Gtk.Picture(can_shrink=True, content_fit=Gtk.ContentFit.CONTAIN)
        picture.add_css_class("game-cover-banner")
        self._cover = Artwork(picture, self._placeholder_box)
        self.banner_box.set_child(self._cover.stack)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        info_box.set_margin_top(12)
        info_box.set_margin_bottom(14)
        info_box.set_margin_start(14)
        info_box.set_margin_end(14)
        info_box.set_vexpand(True)
        card_box.append(info_box)

        title_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title_lbl = Gtk.Label(
            label=f"<b>{safe_markup_escape(display_name)}</b>",
            use_markup=True,
            halign=Gtk.Align.START,
            hexpand=True,
            ellipsize=Pango.EllipsizeMode.END,
        )
        title_lbl.add_css_class("heading")
        title_row.append(title_lbl)

        self.active_badge = Gtk.Label(
            label=translate("ui.game_switcher.active_badge"), ellipsize=Pango.EllipsizeMode.END
        )
        self.active_badge.add_css_class("accent")
        self.active_badge.add_css_class("pill")
        self.active_badge.set_valign(Gtk.Align.CENTER)
        self.active_badge.set_visible(self._is_active_game())
        title_row.append(self.active_badge)
        info_box.append(title_row)

        sub_text = engine or domain or game_id
        sub_lbl = Gtk.Label(
            label=sub_text,
            halign=Gtk.Align.START,
            ellipsize=Pango.EllipsizeMode.END,
        )
        sub_lbl.add_css_class("dim-label")
        info_box.append(sub_lbl)

        self.stats_lbl = Gtk.Label(
            label=translate("ui.game_switcher.loading_mods"),
            halign=Gtk.Align.START,
            ellipsize=Pango.EllipsizeMode.END,
        )
        self.stats_lbl.add_css_class("dim-label")
        info_box.append(self.stats_lbl)

        spacer = Gtk.Box()
        spacer.set_vexpand(True)
        info_box.append(spacer)

        actions_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        actions_row.set_hexpand(True)

        self.action_btn = Gtk.Button()
        self.action_btn.set_hexpand(True)
        self.btn_icon = icons.create_symbolic_icon(icons.MANAGE_CURRENT_GAME)
        self.btn_label = Gtk.Label(ellipsize=Pango.EllipsizeMode.END)
        self.btn_content = self.btn_label
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_box.set_halign(Gtk.Align.CENTER)
        btn_box.append(self.btn_icon)
        btn_box.append(self.btn_label)
        self.action_btn.set_child(btn_box)
        self._connect_signal(self.action_btn, "clicked", self._on_action_clicked)
        actions_row.append(self.action_btn)

        self.favorite_btn = Gtk.ToggleButton(child=icons.create_symbolic_icon(icons.STAR))
        self.favorite_btn.add_css_class("flat")
        self.favorite_btn.set_active(self.domain in favorites)
        self._update_favorite_button()
        self._connect_signal(self.favorite_btn, "toggled", self._on_favorite_toggled)
        actions_row.append(self.favorite_btn)

        self.config_btn = icons.create_symbolic_button(
            icons.SETTINGS,
            css_classes=["image-button"],
            tooltip_text=translate("ui.game_switcher.configure_game_tooltip"),
        )
        self.config_btn.set_valign(Gtk.Align.CENTER)
        self._connect_signal(self.config_btn, "clicked", self._on_config_clicked)
        actions_row.append(self.config_btn)

        info_box.append(actions_row)
        self.update_active_state()

        # Gestures & keyboard: Left click activates; right/long-press/Menu opens context menu
        left_click = Gtk.GestureClick.new()
        left_click.set_button(1)
        self._connect_signal(left_click, "released", self._on_card_left_clicked)
        self.add_controller(left_click)
        self._left_click: Gtk.GestureClick | None = left_click

        right_click = Gtk.GestureClick.new()
        right_click.set_button(3)
        self._connect_signal(right_click, "pressed", self._on_card_right_clicked)
        self.add_controller(right_click)

        long_press = Gtk.GestureLongPress(touch_only=True)
        self._connect_signal(long_press, "begin", self._on_card_long_press_begin)
        self._connect_signal(long_press, "pressed", self._on_card_long_pressed)
        self.add_controller(long_press)
        long_press.group(left_click)

        key_controller = Gtk.EventControllerKey.new()
        self._connect_signal(key_controller, "key-pressed", self._on_card_key_pressed)
        self.add_controller(key_controller)

        if load_cover:
            self._load_cover_async()
        self._load_stats_async()

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _on_destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._stats_generation += 1
        if self._stats_task is not None:
            self._stats_task.cancel()
            self._stats_task = None
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            try:
                if handler_id and owner.handler_is_connected(handler_id):
                    owner.disconnect(handler_id)
            except Exception as err:
                logger.debug("Failed disconnecting GameCard signal %s: %s", handler_id, err)
        self._cover.reset()
        if self._list_icon is not None:
            self._list_icon.reset()
            self._list_icon = None
        list_row = self._list_row
        self._list_row = None
        if list_row is not None and list_row.get_parent() is None:
            dispose_detached_subtree(list_row)
        self._left_click = None
        self.pane = None
        self.plugin = None

    def _is_active_game(self) -> bool:
        active_id = config.get_active_game_id() or config.active_game_id
        return self.game_id == active_id

    def update_active_state(self) -> None:
        """Refresh active badge and action button according to current active game."""
        is_act = self._is_active_game()
        self.active_badge.set_visible(is_act)
        if self._list_row is not None:
            self._list_active.set_visible(is_act)
        if is_act:
            self.btn_label.set_text(translate("ui.game_switcher.manage_mods"))
            self.btn_icon.set_from_icon_name(icons.MANAGE_CURRENT_GAME)
            self.action_btn.remove_css_class("suggested-action")
            self.action_btn.add_css_class("flat")
        else:
            self.btn_label.set_text(translate("ui.game_switcher.switch_game"))
            self.btn_icon.set_from_icon_name(icons.SWITCH_GAME)
            self.action_btn.remove_css_class("flat")
            self.action_btn.add_css_class("suggested-action")

    def _create_placeholder_banner(self) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.set_valign(Gtk.Align.FILL)
        box.set_halign(Gtk.Align.FILL)
        box.set_vexpand(True)
        box.set_hexpand(True)
        icon = icons.create_symbolic_icon(icons.GAME, ["accent"])
        icon.set_pixel_size(48)
        icon.set_valign(Gtk.Align.CENTER)
        icon.set_halign(Gtk.Align.CENTER)
        icon.set_vexpand(True)
        icon.set_hexpand(True)
        box.append(icon)
        return box

    def _load_cover_async(self) -> None:
        if not self.plugin:
            self._cover.reset()
            return

        request = self._cover.begin(self.domain)
        card_ref = weakref.ref(self)

        def _success(tex: Gdk.Texture | None) -> None:
            card = card_ref()
            if card is not None and not card._destroyed:
                card._cover.complete(request, tex)

        texture_cache.load_game_cover_async(
            self.plugin,
            _success,
            self._card_width,
            self._card_width * 9 // 16,
        )

    def set_cover_width(self, width: int) -> None:
        """Request cover art at the selected card size."""
        if width != self._card_width:
            self._card_width = width
            self._load_cover_async()

    def get_list_row(self) -> Adw.ActionRow:
        """Create the compact row only when this game is displayed in List."""
        if self._list_row is not None:
            self._list_favorite.set_visible(self.favorite_btn.get_active())
            return self._list_row

        row = make_plain_action_row(title=self.display_name, subtitle=self.stats_lbl.get_text())
        row.set_title_lines(1)
        row.set_subtitle_lines(1)
        row.set_activatable(True)
        self._connect_signal(row, "activated", self._on_action_clicked)

        self._list_icon = GameIcon()
        row.add_prefix(self._list_icon)
        self._list_icon.load(self.plugin)

        self._list_active = Gtk.Label(
            label=translate("ui.game_switcher.active_badge"), valign=Gtk.Align.CENTER
        )
        self._list_active.add_css_class("accent")
        self._list_active.set_visible(self._is_active_game())
        row.add_suffix(self._list_active)

        self._list_favorite = icons.create_symbolic_icon(icons.STAR, ["accent"])
        self._list_favorite.set_valign(Gtk.Align.CENTER)
        self._list_favorite.set_visible(self.favorite_btn.get_active())
        row.add_suffix(self._list_favorite)

        more = icons.create_symbolic_button(
            icons.MORE_ACTIONS,
            tooltip_text=translate("ui.game_switcher.game_actions", name=self.display_name),
        )
        more.set_valign(Gtk.Align.CENTER)
        self._connect_signal(more, "clicked", self._on_list_actions_clicked)
        row.add_suffix(more)
        self._list_row = row
        return row

    def refresh_list_icon(self) -> None:
        if self._list_icon is not None:
            self._list_icon.load(self.plugin)

    def _on_list_actions_clicked(self, button: Gtk.Button) -> None:
        if not button.get_mapped() or self.pane is None:
            return
        favorite_item = Gio.MenuItem.new(self._favorite_label(), None)
        favorite_item.set_action_and_target_value(
            "games_view.toggle_favorite", GLib.Variant.new_string(self.domain)
        )
        self.pane.open_game_context_menu(
            self.game_id,
            button,
            favorite_item=favorite_item,
            has_arrow=True,
            position=Gtk.PositionType.BOTTOM,
        )

    def _load_stats_async(self) -> None:
        self._stats_generation += 1
        generation = self._stats_generation
        if self._stats_task is not None:
            self._stats_task.cancel()
            self._stats_task = None
        pane = self.pane
        if pane is None or pane.manager is None:
            return
        manager = pane.manager
        domain = self.domain
        card_ref = weakref.ref(self)

        def _task():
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

        def _success(res: tuple[int, int]) -> None:
            card = card_ref()
            if card is None or card._destroyed or card._stats_generation != generation:
                return
            card._stats_task = None
            total, active = res
            previous_count = card.mod_count
            card.mod_count = total
            if total == 0:
                card.stats_lbl.set_label(translate("ui.game_switcher.no_mods_installed"))
            else:
                card.stats_lbl.set_label(
                    translate_plural(
                        "ui.game_switcher.installed_mods_active",
                        total,
                        active=active,
                    )
                )
            if card._list_row is not None:
                card._list_row.set_subtitle(card.stats_lbl.get_text())
            if total != previous_count and card.pane is not None:
                card.pane.on_card_mod_count_changed(card)

        self._stats_task = run_in_background(_task, _success, lambda _err: None)

    def _on_action_clicked(self, _widget: Gtk.Widget) -> None:
        if self.pane is not None:
            self.pane.select_game(self.game_id)

    def _on_config_clicked(self, _btn: Gtk.Button) -> None:
        if self.pane is not None:
            self.pane.open_game_config(self.game_id, return_to_view=None)

    def _favorite_label(self) -> str:
        if self.favorite_btn.get_active():
            return translate("ui.game_switcher.favorite_remove")
        return translate("ui.game_switcher.favorite_add")

    def _update_favorite_button(self) -> None:
        label = self._favorite_label()
        self.favorite_btn.set_tooltip_text(label)
        self.favorite_btn.update_property([Gtk.AccessibleProperty.LABEL], [label])
        if self.favorite_btn.get_active():
            self.favorite_btn.add_css_class("accent")
        else:
            self.favorite_btn.remove_css_class("accent")

    def _on_favorite_toggled(self, button: Gtk.ToggleButton) -> None:
        self._update_favorite_button()
        if self.pane is not None:
            self.pane.set_game_favorite(self.domain, button.get_active())

    def _on_card_left_clicked(
        self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float
    ) -> None:
        if self.pane is not None:
            self.pane.select_game(self.game_id)

    def _show_context_menu(self, coords: tuple[float, float] | None = None) -> None:
        # A reload or relayout can detach the card before a gesture callback runs.
        if not self.get_mapped() or self.pane is None:
            return
        self.pane.open_game_context_menu(
            self.game_id,
            self,
            coords=coords,
            has_arrow=False,
        )

    def _on_card_right_clicked(self, gesture: Any, n_press: int, x: float, y: float) -> None:
        self._show_context_menu(coords=(x, y))

    def _on_card_long_press_begin(
        self, gesture: Gtk.GestureLongPress, sequence: Gdk.EventSequence | None
    ) -> None:
        if has_active_modal_dialog(self):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        ok, x, y = gesture.get_point(sequence)
        if ok and is_interactive_target(self, x, y):
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _on_card_long_pressed(
        self, gesture: Gtk.GestureLongPress | None, x: float, y: float
    ) -> None:
        if gesture is not None:
            if has_active_modal_dialog(self) or is_interactive_target(self, x, y):
                gesture.set_state(Gtk.EventSequenceState.DENIED)
                return
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)
            # Grouped gestures share the claim, so cancel the pending click explicitly.
            if self._left_click is not None:
                self._left_click.reset()
        self._show_context_menu(coords=(x, y))

    def _on_card_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        if keyval == Gdk.KEY_Menu or (keyval == Gdk.KEY_F10 and shift):
            self._show_context_menu()
            return True
        return False


class GameSwitcherPane(Gtk.Box):
    """Dedicated view for browsing, searching, and switching managed games."""

    def __init__(self, window: MainWindow) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.window: MainWindow = window
        self.manager: ModManager = window.manager
        self.add_css_class("background")
        self._destroyed = False
        self._reload_generation = 0
        self._sources: set[int] = set()
        self._unsubscribers: list[Any] = []
        self._signal_connections: list[tuple[Any, int]] = []
        self._cards: list[GameCard] = []
        self._columns = 1
        self._breakpoints: dict[Adw.Breakpoint, int] = {}
        self._sort_refresh_pending = False
        self._config_return_view: str | None = None
        self._game_context_popover: Gtk.PopoverMenu | None = None
        preferences = config.get_ui_state(PANE_STATE_KEY)
        if not isinstance(preferences, dict):
            preferences = {}
        self._view_mode = "list" if preferences.get("view_mode") == "list" else "grid"
        card_size = preferences.get("card_size")
        self._card_size = (
            card_size if isinstance(card_size, str) and card_size in CARD_WIDTHS else "medium"
        )
        max_columns = preferences.get("max_columns")
        self._max_columns = (
            max_columns if type(max_columns) is int and max_columns in MAX_COLUMN_OPTIONS else 3
        )
        self._sort_labels = {
            "title_ascending": translate("ui.game_switcher.sort_title_ascending"),
            "title_descending": translate("ui.game_switcher.sort_title_descending"),
            "most_mods": translate("ui.game_switcher.sort_most_mods"),
            "fewest_mods": translate("ui.game_switcher.sort_fewest_mods"),
        }
        sort_order = preferences.get("sort_order")
        self._sort_order = (
            sort_order
            if isinstance(sort_order, str) and sort_order in self._sort_labels
            else "title_ascending"
        )
        favorites = preferences.get("favorites")
        self._favorites = (
            {value for value in favorites if isinstance(value, str)}
            if isinstance(favorites, list)
            else set()
        )

        self.main_stack = Gtk.Stack()
        self.main_stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)
        self.main_stack.set_hexpand(True)
        self.main_stack.set_vexpand(True)
        self.append(self.main_stack)

        self.grid_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.grid_container.set_hexpand(True)
        self.grid_container.set_vexpand(True)
        self.main_stack.add_named(self.grid_container, "grid")

        self.header = Adw.HeaderBar()
        self.header.set_show_start_title_buttons(False)
        self.header.set_show_end_title_buttons(True)

        self.back_btn = icons.create_symbolic_button(
            icons.BACK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.game_switcher.back_tooltip"),
        )
        self._connect_signal(self.back_btn, "clicked", self._on_back_clicked)
        self.header.pack_start(self.back_btn)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.game_switcher.title"),
            subtitle="",
        )
        self.header.set_title_widget(self.title_widget)

        self.add_game_btn = icons.create_symbolic_button(
            icons.ADD,
            css_classes=["suggested-action", "header-icon-btn"],
            tooltip_text=translate("ui.game_switcher.add_game_tooltip"),
        )
        self.add_game_btn.remove_css_class("flat")
        self._connect_signal(self.add_game_btn, "clicked", self._on_add_game_clicked)
        self.header.pack_end(self.add_game_btn)
        self._setup_view_controls()

        self.grid_container.append(self.header)

        self.breakpoint_bin = Adw.BreakpointBin()
        self.breakpoint_bin.set_size_request(360, 200)
        self.breakpoint_bin.set_vexpand(True)
        self.breakpoint_bin.set_hexpand(True)
        self.grid_container.append(self.breakpoint_bin)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_vexpand(True)
        self.scrolled.set_hexpand(True)
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.breakpoint_bin.set_child(self.scrolled)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
        content_box.set_margin_top(16)
        content_box.set_margin_bottom(24)
        content_box.set_margin_start(GRID_SIDE_MARGIN)
        content_box.set_margin_end(GRID_SIDE_MARGIN)
        self.scrolled.set_child(content_box)

        self._search_clamp = Adw.Clamp()
        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(translate("ui.game_switcher.search_placeholder"))
        self._connect_signal(self.search_entry, "search-changed", self._on_search_changed)
        self._search_clamp.set_child(self.search_entry)
        content_box.append(self._search_clamp)

        self.view_stack = Gtk.Stack()
        self.view_stack.set_vexpand(True)
        self.view_stack.set_hexpand(True)
        content_box.append(self.view_stack)

        self.cards_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=CARD_SPACING)
        self.cards_container.set_valign(Gtk.Align.START)
        self.cards_container.set_hexpand(True)
        self.view_stack.add_named(self.cards_container, "grid")

        self.list_container = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list_container.add_css_class("boxed-list")
        list_clamp = Adw.Clamp(child=self.list_container, valign=Gtk.Align.START)
        self._set_clamp_width(list_clamp, LIST_WIDTH)
        self.view_stack.add_named(list_clamp, "list")

        self.empty_status = Adw.StatusPage()
        self.empty_status.set_icon_name(icons.SEARCH)
        self.empty_status.set_title(translate("ui.game_switcher.empty_title"))
        self.empty_status.set_description(translate("ui.game_switcher.empty_desc"))

        empty_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        empty_btn_box.append(icons.create_symbolic_icon(icons.ADD))
        empty_btn_box.append(Gtk.Label(label=translate("ui.game_switcher.add_game_btn")))
        self.empty_add_btn = Gtk.Button(child=empty_btn_box)
        self.empty_add_btn.add_css_class("suggested-action")
        self.empty_add_btn.set_halign(Gtk.Align.CENTER)
        self._connect_signal(self.empty_add_btn, "clicked", self._on_add_game_clicked)

        self.view_stack.add_named(self.empty_status, "empty")

        self._breakpoint_handler = self._connect_signal(
            self.breakpoint_bin, "notify::current-breakpoint", self._on_breakpoint_changed
        )
        self._update_breakpoints()
        self._relayout()

        self._game_config_view: GameConfigView | None = None
        self._add_game_view: AddGameView | None = None
        self.main_stack.add_named(Gtk.Box(), "config")

        def _on_game_evt(_e: Any) -> None:
            self._schedule_idle(self._on_game_selected_evt)

        def _on_plugins_evt(_e: Any) -> None:
            self._schedule_idle(self._request_reload)

        unsub_game = event_bus.subscribe(
            GameSelected,
            _on_game_evt,
            dispatch_to_ui=True,
        )
        unsub_plugins = event_bus.subscribe(
            GamePluginsChanged,
            _on_plugins_evt,
            dispatch_to_ui=True,
        )
        unsub_cover = event_bus.subscribe(
            GameCoverArtUpdated, self._on_cover_updated, dispatch_to_ui=True
        )
        self._unsubscribers.extend([unsub_game, unsub_plugins, unsub_cover])
        self._connect_signal(self, "destroy", self._on_destroy)
        self._needs_refresh = True
        self._signal_connections.append(
            (self, self.connect_after("map", lambda _widget: self.reload(refresh_covers=False)))
        )

    def _connect_signal(self, owner: Any, signal_name: str, callback: Any) -> int:
        handler_id = owner.connect(signal_name, callback)
        self._signal_connections.append((owner, handler_id))
        return handler_id

    def _setup_view_controls(self) -> None:
        actions = Gio.SimpleActionGroup()
        self.insert_action_group("games_view", actions)
        toggle_favorite = Gio.SimpleAction.new("toggle_favorite", GLib.VariantType.new("s"))
        self._connect_signal(toggle_favorite, "activate", self._on_toggle_favorite)
        actions.add_action(toggle_favorite)

        def choices(name: str, value: str, items: list[tuple[str, str]]) -> Gio.Menu:
            action = Gio.SimpleAction.new_stateful(
                name, GLib.VariantType.new("s"), GLib.Variant.new_string(value)
            )
            self._connect_signal(action, "change-state", self._on_view_setting_changed)
            actions.add_action(action)
            menu = Gio.Menu()
            for target, label in items:
                item = Gio.MenuItem.new(label, None)
                item.set_action_and_target_value(
                    f"games_view.{name}", GLib.Variant.new_string(target)
                )
                menu.append_item(item)
            return menu

        def menu_button(icon: str, label: str, menu: Gio.Menu) -> Gtk.MenuButton:
            button = Gtk.MenuButton(child=icons.create_symbolic_icon(icon), menu_model=menu)
            button.add_css_class("flat")
            button.add_css_class("header-icon-btn")
            button.set_tooltip_text(label)
            button.update_property([Gtk.AccessibleProperty.LABEL], [label])
            return button

        self._layout_menu = Gio.Menu()
        self._mode_choices = choices(
            "view_mode",
            self._view_mode,
            [
                ("grid", translate("ui.game_switcher.view_grid")),
                ("list", translate("ui.game_switcher.view_list")),
            ],
        )
        self._layout_menu.append_section(None, self._mode_choices)
        self._card_size_choices = choices(
            "card_size",
            self._card_size,
            [
                ("small", translate("ui.game_switcher.card_size_small")),
                ("medium", translate("ui.game_switcher.card_size_medium")),
                ("large", translate("ui.game_switcher.card_size_large")),
            ],
        )
        self._column_choices = choices(
            "max_columns",
            str(self._max_columns),
            [(str(count), str(count)) for count in MAX_COLUMN_OPTIONS],
        )
        self._update_layout_menu()
        self.header.pack_end(
            menu_button(
                icons.LAYOUT_GRID, translate("ui.game_switcher.view_options"), self._layout_menu
            )
        )
        sort_menu = choices("sort_order", self._sort_order, list(self._sort_labels.items()))
        self.header.pack_end(
            menu_button(icons.AUTO_SORT, translate("ui.game_switcher.sort_by"), sort_menu)
        )

    def _update_layout_menu(self) -> None:
        while self._layout_menu.get_n_items() > 1:
            self._layout_menu.remove(1)
        if self._view_mode == "grid":
            self._layout_menu.append_section(
                translate("ui.game_switcher.card_size"), self._card_size_choices
            )
            self._layout_menu.append_section(
                translate("ui.game_switcher.max_columns"), self._column_choices
            )

    def _on_view_setting_changed(self, action: Gio.SimpleAction, state: GLib.Variant) -> None:
        current = action.get_state()
        if current is not None and state.equal(current):
            return
        value = state.get_string()
        match action.get_name():
            case "view_mode" if value in ("grid", "list"):
                self._view_mode = value
                self._update_layout_menu()
                for card in self._cards:
                    if value == "grid":
                        card._load_cover_async()
                    else:
                        card.refresh_list_icon()
            case "card_size" if value in CARD_WIDTHS:
                self._card_size = value
                self._update_breakpoints()
                for card in self._cards:
                    card.set_cover_width(CARD_WIDTHS[value])
            case "max_columns" if value in {str(count) for count in MAX_COLUMN_OPTIONS}:
                self._max_columns = int(value)
                self._update_breakpoints()
            case "sort_order" if value in self._sort_labels:
                self._sort_order = value
            case _:
                return
        action.set_state(state)
        self._relayout()
        self._save_preferences()

    def _save_preferences(self) -> None:
        config.set_ui_state(
            PANE_STATE_KEY,
            {
                "card_size": self._card_size,
                "favorites": sorted(self._favorites),
                "max_columns": self._max_columns,
                "sort_order": self._sort_order,
                "view_mode": self._view_mode,
            },
            auto_save=False,
        )
        run_in_background(config.save_ui_state)

    def _on_toggle_favorite(self, _action: Gio.SimpleAction, target: GLib.Variant) -> None:
        domain = target.get_string()
        for card in self._cards:
            if card.domain == domain:
                card.favorite_btn.set_active(domain not in self._favorites)
                return

    def set_game_favorite(self, domain: str, favorite: bool) -> None:
        """Update the pinned group after the user toggles a game's star."""
        if favorite:
            self._favorites.add(domain)
        else:
            self._favorites.discard(domain)
        self._relayout()
        self._save_preferences()

    def on_card_mod_count_changed(self, card: GameCard) -> None:
        """Reapply mod-count sorting when asynchronously loaded counts change."""
        if (
            self._sort_order not in {"most_mods", "fewest_mods"}
            or card not in self._cards
            or self._sort_refresh_pending
        ):
            return
        self._sort_refresh_pending = True

        def refresh() -> None:
            self._sort_refresh_pending = False
            if self._sort_order in {"most_mods", "fewest_mods"}:
                self._relayout()

        self._schedule_idle(refresh)

    def _schedule_idle(self, callback: Any) -> None:
        if self._destroyed:
            return
        source_id = 0

        def _run() -> bool:
            self._sources.discard(source_id)
            if not self._destroyed:
                callback()
            return GLib.SOURCE_REMOVE

        source_id = GLib.idle_add(_run)
        self._sources.add(source_id)

    @property
    def game_config_view(self) -> GameConfigView:
        if self._game_config_view is None:
            view = GameConfigView(
                window=self.window,
                manager=self.manager,
                on_close_cb=self._on_config_closed,
                on_deleted_cb=self._on_game_deleted,
                on_saved_cb=self._on_game_saved,
            )
            self._game_config_view = view
            placeholder = self.main_stack.get_child_by_name("config")
            was_visible = self.main_stack.get_visible_child_name() == "config"
            if placeholder is not None and placeholder is not view:
                self.main_stack.remove(placeholder)
            if view.get_parent() is None:
                self.main_stack.add_named(view, "config")
            if was_visible:
                self.main_stack.set_visible_child(view)
        return self._game_config_view

    @game_config_view.setter
    def game_config_view(self, value: GameConfigView) -> None:
        self._game_config_view = value

    def _dismiss_game_context_menu(self) -> None:
        """Hide the retained game context popover without destroying its surface."""
        popover = self._game_context_popover
        if popover is not None:
            try:
                popover.popdown()
            except Exception as e:
                logger.debug("Failed dismissing game switcher popover: %s", e)

    def _release_game_context_menu(self) -> None:
        """Unparent the retained game context popover during pane teardown."""
        popover = self._game_context_popover
        self._game_context_popover = None
        if popover is not None:
            try:
                popover.popdown()
                if popover.get_parent() is not None:
                    popover.unparent()
            except Exception as e:
                logger.debug("Failed releasing game switcher popover: %s", e)

    def open_game_context_menu(
        self,
        game_id: str,
        anchor: Gtk.Widget,
        *,
        coords: tuple[float, float] | None = None,
        favorite_item: Gio.MenuItem | None = None,
        has_arrow: bool = False,
        position: Gtk.PositionType = Gtk.PositionType.BOTTOM,
    ) -> Gtk.PopoverMenu | None:
        """Present the pane-owned game context menu positioned relative to anchor."""
        if self._destroyed or not self.get_mapped():
            return None
        if self._game_context_popover is None:
            self._game_context_popover = Gtk.PopoverMenu.new_from_model(Gio.Menu.new())

        translated_coords: tuple[float, float] | None = coords
        anchor_rect: Gdk.Rectangle | None = None
        if coords is not None:
            ok, point = anchor.compute_point(self, Graphene.Point().init(coords[0], coords[1]))
            if ok:
                translated_coords = (point.x, point.y)
        else:
            ok, point = anchor.compute_point(self, Graphene.Point().init(0.0, 0.0))
            if ok:
                rect = Gdk.Rectangle()
                rect.x = int(point.x)
                rect.y = int(point.y)
                rect.width = max(1, anchor.get_width())
                rect.height = max(1, anchor.get_height())
                anchor_rect = rect

        popover = build_game_context_menu(
            window=self.window,
            game_id=game_id,
            coords=translated_coords,
            parent_widget=self,
            favorite_item=favorite_item,
            popover=self._game_context_popover,
        )
        if anchor_rect is not None:
            popover.set_pointing_to(anchor_rect)
        popover.set_has_arrow(has_arrow)
        popover.set_position(position)
        popover.popup()
        return popover

    def _on_destroy(self, *_args: Any) -> None:
        if self._destroyed:
            self._release_game_context_menu()
            return
        self._destroyed = True
        self._reload_generation += 1
        self._release_game_context_menu()
        self.insert_action_group("games_view", None)
        connections = self._signal_connections
        self._signal_connections = []
        for owner, handler_id in connections:
            try:
                if handler_id and owner.handler_is_connected(handler_id):
                    owner.disconnect(handler_id)
            except Exception as err:
                logger.debug("Failed disconnecting GameSwitcherPane signal %s: %s", handler_id, err)
        self._breakpoint_handler = 0
        for bp in list(self._breakpoints):
            try:
                self.breakpoint_bin.remove_breakpoint(bp)
            except Exception as err:
                logger.debug("Failed removing GameSwitcherPane breakpoint: %s", err)
        self._breakpoints.clear()
        if self._game_config_view is not None:
            self._game_config_view.dispose()
            self._game_config_view = None
        if self._add_game_view is not None:
            self._add_game_view.dispose()
            self._add_game_view = None
        context = GLib.MainContext.default()
        for source_id in self._sources:
            if context.find_source_by_id(source_id) is not None:
                GLib.source_remove(source_id)
        self._sources.clear()
        cards = list(self._cards)
        self._cards.clear()
        for card in cards:
            parent = card.get_parent()
            if isinstance(parent, Gtk.Box):
                parent.remove(card)
            card._on_destroy()
            if card.get_parent() is None:
                dispose_detached_subtree(card)
        if (
            getattr(self, "empty_add_btn", None) is not None
            and self.empty_add_btn.get_parent() is None
        ):
            dispose_detached_subtree(self.empty_add_btn)
        for unsub in self._unsubscribers:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed unsubscribing switcher event: %s", e)
        self._unsubscribers.clear()
        self.window = None  # type: ignore[assignment]
        self.manager = None  # type: ignore[assignment]

    def _row_width(self, columns: int) -> int:
        return CARD_WIDTHS[self._card_size] * columns + CARD_SPACING * (columns - 1)

    def _update_breakpoints(self) -> None:
        self.breakpoint_bin.handler_block(self._breakpoint_handler)
        try:
            for breakpoint in self._breakpoints:
                self.breakpoint_bin.remove_breakpoint(breakpoint)
            self._breakpoints.clear()
            self._columns = 1
            width = self.breakpoint_bin.get_width()
            for columns in range(2, self._max_columns + 1):
                minimum = self._row_width(columns) + 2 * GRID_SIDE_MARGIN
                condition = f"min-width: {minimum}px"
                if columns < self._max_columns:
                    maximum = self._row_width(columns + 1) + 2 * GRID_SIDE_MARGIN - 1
                    condition += f" and max-width: {maximum}px"
                breakpoint = Adw.Breakpoint.new(Adw.breakpoint_condition_parse(condition))
                self._breakpoints[breakpoint] = columns
                self.breakpoint_bin.add_breakpoint(breakpoint)
                if width >= minimum:
                    self._columns = columns
        finally:
            self.breakpoint_bin.handler_unblock(self._breakpoint_handler)

    def _on_breakpoint_changed(self, _bin: Adw.BreakpointBin, _property: Any) -> None:
        current = self.breakpoint_bin.get_current_breakpoint()
        columns = self._breakpoints.get(current, 1) if current is not None else 1
        if columns != self._columns:
            self._columns = columns
            if self._view_mode == "grid":
                self._relayout()

    @staticmethod
    def _set_clamp_width(clamp: Adw.Clamp, width: int) -> None:
        clamp.set_maximum_size(width)
        clamp.set_tightening_threshold(width)

    def _relayout(self) -> None:
        """Apply the same filter and ordering to either presentation."""
        self._dismiss_game_context_menu()
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        for card in self._cards:
            parent = card.get_parent()
            if parent and isinstance(parent, Gtk.Box):
                parent.remove(card)

        child = self.cards_container.get_first_child()
        while child:
            self.cards_container.remove(child)
            child = self.cards_container.get_first_child()
        row = self.list_container.get_first_child()
        while row is not None:
            self.list_container.remove(row)
            row = self.list_container.get_first_child()

        query = self.search_entry.get_text().strip().lower()
        matching = [card for card in self._cards if query in card._searchable_text]
        matching.sort(
            key=lambda card: (card.display_name.casefold(), card.game_id),
            reverse=self._sort_order == "title_descending",
        )
        if self._sort_order in {"most_mods", "fewest_mods"}:
            direction = -1 if self._sort_order == "most_mods" else 1
            matching.sort(
                key=lambda card: (
                    card.mod_count is None,
                    direction * (card.mod_count or 0),
                )
            )
        matching.sort(key=lambda card: card.domain not in self._favorites)

        if self._view_mode == "list":
            self._set_clamp_width(self._search_clamp, LIST_WIDTH)
            for card in matching:
                self.list_container.append(card.get_list_row())
            container = self.list_container
        else:
            self._layout_grid(matching)
            container = self.cards_container

        self._update_visibility(query, bool(matching))
        if focus is not None and focus.get_mapped() and focus.is_ancestor(container):
            focus.grab_focus()

    def _layout_grid(self, matching: list[GameCard]) -> None:
        cols = min(self._columns, len(matching)) or 1
        self._set_clamp_width(self._search_clamp, self._row_width(cols))
        for i in range(0, len(matching), cols):
            row_slice = matching[i : i + cols]
            row_box = Gtk.Box(
                orientation=Gtk.Orientation.HORIZONTAL, spacing=CARD_SPACING, homogeneous=True
            )
            for c in row_slice:
                row_box.append(c)
            row_clamp = Adw.Clamp(child=row_box)
            self._set_clamp_width(row_clamp, self._row_width(len(row_slice)))
            self.cards_container.append(row_clamp)

    def _request_reload(self) -> None:
        """Defer automatic refreshes until this pane is shown."""
        if not self.get_mapped():
            self._needs_refresh = True
            return
        self.reload()

    def reload(self, *, refresh_covers: bool = True) -> None:
        """Reload known games for an explicit refresh or map request."""
        manager = self.manager
        if self._destroyed or manager is None:
            return
        self._needs_refresh = self._needs_refresh or refresh_covers
        refresh_covers = self._needs_refresh
        self._reload_generation += 1
        generation = self._reload_generation

        def _task():
            return manager.get_known_games()

        def _success(games: list[str]) -> None:
            if self._destroyed or generation != self._reload_generation:
                return
            self._needs_refresh = False

            # If current active game was deleted, safely fallback to first available game
            active_game = config.get_active_game_id() or config.active_game_id
            active_plugin = plugin_registry.find_plugin(active_game) if active_game else None
            active_in_games = False
            if active_game:
                active_keys = {active_game.strip().lower()}
                if active_plugin is not None:
                    active_keys.update(
                        {
                            active_plugin.domain_name.strip().lower(),
                            active_plugin.game_id.strip().lower(),
                            active_plugin.display_name.strip().lower(),
                        }
                    )
                active_in_games = any(g.strip().lower() in active_keys for g in games)
            if games and active_game and (active_plugin is None or not active_in_games):
                fallback = games[0]
                if hasattr(self.window, "on_game_selected"):
                    self.window.on_game_selected(fallback, force_reload=True)

            existing_cards = {card.game_id: card for card in self._cards}
            cards = []
            for game_id in games:
                plugin = plugin_registry.find_plugin(game_id) or plugin_registry.get_plugin(game_id)
                display_name = plugin.display_name if plugin else game_id
                domain = plugin.domain_name if plugin else get_game_domain(game_id)
                engine = getattr(plugin, "engine", "") if plugin else ""
                card = existing_cards.get(game_id)
                if card and (card.display_name, card.domain, card.engine) == (
                    display_name,
                    domain,
                    engine,
                ):
                    existing_cards.pop(game_id)
                    card.plugin = plugin
                    card.update_active_state()
                    card._load_stats_async()
                    if refresh_covers:
                        if self._view_mode == "grid":
                            card._load_cover_async()
                        else:
                            card.refresh_list_icon()
                else:
                    card = GameCard(
                        pane=self,
                        game_id=game_id,
                        display_name=display_name,
                        card_width=CARD_WIDTHS[self._card_size],
                        favorites=self._favorites,
                        load_cover=self._view_mode == "grid",
                    )
                cards.append(card)

            for card in existing_cards.values():
                parent = card.get_parent()
                if isinstance(parent, Gtk.Box):
                    parent.remove(card)
                card._on_destroy()
                if card.get_parent() is None:
                    dispose_detached_subtree(card)
            if cards != self._cards:
                self._cards = cards
                self._relayout()

        run_in_background(_task, _success)

    def _on_game_selected_evt(self) -> None:
        for card in self._cards:
            card.update_active_state()

    def _on_cover_updated(self, event: GameCoverArtUpdated) -> None:
        if self._destroyed or self._view_mode != "grid":
            return
        for card in self._cards:
            if card.domain == event.domain_name:
                card._load_cover_async()

    def open_game_config(
        self,
        game_id: str,
        *,
        return_to_view: str | None = None,
        initial_tab: str = "general",
    ) -> None:
        """Open the dedicated full-page configuration view for a managed game."""
        if self._destroyed or (
            self._game_config_view is not None and self._game_config_view.removing_profile
        ):
            return
        plugin = plugin_registry.find_plugin(game_id) or plugin_registry.get_plugin(game_id)
        if plugin is None:
            return
        self._config_return_view = return_to_view
        self.game_config_view.setup_game(plugin, initial_tab=initial_tab)
        self.main_stack.set_visible_child_name("config")

    def open_new_game_config(
        self,
        *,
        initial_path: Path | None = None,
        initial_name: str | None = None,
        initial_domain: str | None = None,
        return_to_view: str | None = None,
        on_created_cb: Callable[[Any], None] | None = None,
    ) -> None:
        """Open the tabbed game configuration editor in create mode for a new game."""
        if self._destroyed:
            return
        if self._game_config_view is not None and self._game_config_view.removing_profile:
            return
        self._config_return_view = return_to_view
        self.game_config_view.setup_new_game(
            initial_path=initial_path,
            initial_name=initial_name,
            initial_domain=initial_domain,
            on_created_cb=on_created_cb,
        )
        self.main_stack.set_visible_child_name("config")

    def confirm_delete_game_profile(self, game_id: str) -> None:
        """Prompt for removal of a registered game's configuration from the current view."""
        if self._destroyed:
            return
        plugin = plugin_registry.find_plugin(game_id)
        if plugin is not None:
            self.game_config_view.confirm_delete_profile(plugin)

    def show_grid(self, *, force: bool = False) -> None:
        """Return to Managed Games from configuration or discovery."""
        if self._destroyed:
            return
        if self.main_stack.get_visible_child_name() == "add_game":
            self._close_add_game()
            return
        if self.main_stack.get_visible_child_name() != "config":
            return
        if self._game_config_view is not None:
            if not force and self._game_config_view.is_dirty():
                self._config_return_view = None
                self._game_config_view.request_close()
                return
            self._game_config_view.invalidate()
        self._config_return_view = None
        self.main_stack.set_visible_child_name("grid")

    def _on_config_closed(self) -> None:
        self.main_stack.set_visible_child_name("grid")
        return_to = self._config_return_view
        self._config_return_view = None
        if not return_to:
            return
        if return_to == "list" and hasattr(self.window, "switch_to_mods"):
            self.window.switch_to_mods()
        elif hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name(return_to)

    def _on_game_deleted(self, domain: str) -> None:
        if self._game_config_view is not None and self._game_config_view.game_domain == domain:
            self._config_return_view = None
            self.main_stack.set_visible_child_name("grid")
        self.reload()

    def _on_game_saved(self, _plugin: Any) -> None:
        self._request_reload()

    def select_game(self, game_id: str) -> None:
        """Switch active game and transition stack to mod list."""
        if hasattr(self.window, "on_game_selected"):
            self.window.on_game_selected(game_id)
        if hasattr(self.window, "switch_to_mods"):
            self.window.switch_to_mods()
        elif hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("list")

    def _on_back_clicked(self, _btn: Gtk.Button) -> None:
        """Return to the active game's mod list or empty state."""
        active_id = config.get_active_game_id()
        if hasattr(self.window, "on_game_selected"):
            self.window.on_game_selected(active_id)
        if hasattr(self.window, "switch_to_mods"):
            self.window.switch_to_mods()
        elif hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("list")

    def _on_add_game_clicked(self, _btn: Gtk.Button) -> None:
        if self._destroyed:
            return
        if self._add_game_view is None:
            self._add_game_view = AddGameView(
                window=self.window,
                manager=self.manager,
                on_close=self._close_add_game,
                on_game_added=self._on_discovered_game_added,
                on_open_new_game=self._on_open_new_game_from_discovery,
            )
            self.main_stack.add_named(self._add_game_view, "add_game")
        self.main_stack.set_visible_child_name("add_game")

    def _on_open_new_game_from_discovery(
        self, initial_path: Path, initial_name: str | None
    ) -> None:
        self._close_add_game()
        self.open_new_game_config(
            initial_path=initial_path,
            initial_name=initial_name,
            on_created_cb=self._on_custom_game_created,
        )

    def _on_custom_game_created(self, saved_plugin: Any) -> None:
        self._config_return_view = None
        game_name = saved_plugin.display_name or saved_plugin.game_id

        def _persist_active() -> None:
            config.active_game_id = game_name
            config.save_settings()

        def _on_persisted(_: None) -> None:
            event_bus.publish(GamePluginsChanged(domain_name=saved_plugin.domain_name))
            event_bus.publish(GameSelected(game_id=game_name))
            if not self._destroyed:
                self.main_stack.set_visible_child_name("grid")
                self._schedule_idle(self.reload)

        def _on_persist_error(err: Exception) -> None:
            logger.error("Failed persisting active game %s: %s", game_name, err, exc_info=True)
            _on_persisted(None)

        run_in_background(_persist_active, _on_persisted, _on_persist_error)

    def _close_add_game(self) -> None:
        self.main_stack.set_visible_child_name("grid")
        if self._add_game_view is not None:
            self._add_game_view.dispose()
            self.main_stack.remove(self._add_game_view)
            self._add_game_view = None
        self.add_game_btn.grab_focus()

    def _on_discovered_game_added(self, _name: str) -> None:
        self._close_add_game()
        self._schedule_idle(self.reload)

    def _on_search_changed(self, _entry: Gtk.SearchEntry) -> None:
        self._relayout()

    def _update_visibility(self, query: str, has_match: bool) -> None:
        if not self._cards:
            self.empty_status.set_title(translate("ui.game_switcher.no_managed_title"))
            self.empty_status.set_description(translate("ui.game_switcher.no_managed_desc"))
            if self.empty_status.get_child() is not self.empty_add_btn:
                self.empty_status.set_child(self.empty_add_btn)
            self.view_stack.set_visible_child_name("empty")
            return

        if not has_match:
            self.empty_status.set_title(translate("ui.game_switcher.no_games_matched_title"))
            self.empty_status.set_description(
                translate_markup(
                    "ui.game_switcher.no_games_matched_desc",
                    query=query,
                )
            )
            self.empty_status.set_child(None)
            self.view_stack.set_visible_child_name("empty")
            return

        self.view_stack.set_visible_child_name(self._view_mode)
