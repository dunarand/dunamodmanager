"""Main view pane for managing and reordering game mod deploy / load order."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import gi  # type: ignore

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk  # type: ignore

from dunamodmanager.core.config import config
from dunamodmanager.core.events import (
    DeployOrderUpdated,
    GameSelected,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins import BaseGamePlugin, plugin_registry
from dunamodmanager.core.services.deploy_order_service import DeployOrderCollisionError
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.search_picker import SearchPickerRow
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.markup import make_plain_toast, sanitize_display_text
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

logger = logging.getLogger(__name__)

ALIGN_CENTER = Gtk.Align.CENTER
BASELINE_CENTER = Gtk.BaselinePosition.CENTER
ORIENTATION_HORIZONTAL = Gtk.Orientation.HORIZONTAL
ORIENTATION_VERTICAL = Gtk.Orientation.VERTICAL
DRAG_ACTION_MOVE = Gdk.DragAction.MOVE
DEFAULT_ROW_HEIGHT = 54


@dataclass(frozen=True, slots=True)
class _OrderLoadResult:
    profile_name: str
    items: list[dict[str, Any]]
    conflicting_sources: list[Path]


class OrderListItem(GObject.Object):
    """A lightweight mod or section in the scrollable order model."""

    def __init__(self, item: dict[str, Any] | None = None, section: str = "") -> None:
        super().__init__()
        self.item = item
        self.section = section
        self.height: int = DEFAULT_ROW_HEIGHT


def _lcs_match_records(
    previous: list[OrderListItem], target: list[OrderListItem]
) -> list[tuple[int, int]]:
    """Return maximally long, order-preserving (old_idx, new_idx) pairs by record identity."""
    from dunamodmanager.gui.utils.lcs import lcs_match_keys

    return lcs_match_keys([id(rec) for rec in previous], [id(rec) for rec in target])


class DeployOrderPane(Gtk.Box):
    """Full-page view dedicated to viewing and reordering mod deploy / asset load priority."""

    MATERIALIZE_CHUNK = 4
    MAX_POOLED_ROWS = 48

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window: Any = window
        self.manager: Any = manager
        win_game = getattr(window, "current_game", None)
        active_gid = (
            win_game
            if isinstance(win_game, str) and win_game
            else (getattr(config, "active_game_id", None) or config.get_active_game_id() or "")
        )
        self.current_game = active_gid
        self._active_game_domain: str = get_game_domain(self.current_game)
        self._unsub_callbacks: list[Callable[[], None]] = []
        self._items: list[dict[str, Any]] = []
        self._item_index_map: dict[int, int] = {}
        self._row_widgets: set[Adw.ActionRow] = set()
        self._free_rows: list[Adw.ActionRow] = []
        self._bound_cells: dict[Gtk.ListItem, OrderListItem] = {}
        self._primed_records: set[OrderListItem] = set()
        self._suppress_bind_materialize: bool = False
        self._materialize_source: int = 0
        self._materialize_generation: int = 0
        self._viewport_dirty: bool = True
        self._viewport_seq: int = 0
        self._painted_viewport_seq: int = 0
        self._viewport_clock: Any = None
        self._viewport_handler: int = 0
        self._vadj: Any = None
        self._vadj_handlers: list[int] = []
        self._list_map_handler: int = 0
        self._list_unmap_handler: int = 0
        self._cached_search_query: str = ""
        self._is_destroyed: bool = False
        self._load_request_id: int = 0
        self._loading_orders = False
        self._entry_drafts: dict[str, str] = {}
        self._item_records: dict[str, OrderListItem] = {}
        self._data_generation = 0
        self._binding_context: tuple[str, str | None, int] | None = None
        self._is_updating_entry: bool = False
        self._is_dirty: bool = False
        self._applying_in_progress = False
        self._initial_state: dict[str, tuple[str, int | None]] = {}
        self._search_debounce_timer = DebounceTimer(150)
        self._last_progress_time: float = 0.0

        self._build_ui()
        self._connect_signals()

    def _build_ui(self) -> None:
        # ── 1. Top HeaderBar ─────────────────────────────────────────────────
        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.deploy_order.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        # Header action buttons
        self.relink_btn = icons.create_symbolic_button(
            icons.RELINK,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.relink_all_tooltip"),
        )
        self.relink_btn.connect("clicked", lambda _: self._on_relink_all())
        self.header_bar.pack_start(self.relink_btn)

        self.auto_sort_btn = icons.create_symbolic_button(
            icons.AUTO_SORT,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.auto_sort_tooltip"),
        )
        self.auto_sort_btn.connect("clicked", lambda _: self._on_auto_sort())
        self.header_bar.pack_start(self.auto_sort_btn)

        self.export_btn = icons.create_symbolic_button(
            icons.EXPORT_FILE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.export_tooltip"),
        )
        self.export_btn.connect("clicked", lambda _: self._on_export_order())
        self.header_bar.pack_start(self.export_btn)

        self.import_btn = icons.create_symbolic_button(
            icons.IMPORT_FILE,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.import_tooltip"),
        )
        self.import_btn.connect("clicked", lambda _: self._on_import_order())
        self.header_bar.pack_start(self.import_btn)

        self.sync_manifest_btn = icons.create_symbolic_button(
            icons.SYNC_MANIFEST,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.sync_manifest_tooltip"),
        )
        self.sync_manifest_btn.connect("clicked", lambda _: self._on_sync_manifest())
        self.sync_manifest_btn.set_visible(False)
        self.header_bar.pack_start(self.sync_manifest_btn)

        self.apply_btn = icons.create_symbolic_button(
            icons.APPLY,
            css_classes=["suggested-action", "header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.apply_changes_tooltip"),
        )
        self.apply_btn.remove_css_class("flat")
        self.apply_btn.set_sensitive(False)
        self.apply_btn.connect("clicked", lambda _: self._on_apply_changes())
        self.header_bar.pack_end(self.apply_btn)

        self.discard_btn = icons.create_symbolic_button(
            icons.DISMISS,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.discard_changes_tooltip"),
        )
        self.discard_btn.set_sensitive(False)
        self.discard_btn.connect("clicked", lambda _: self._on_discard_changes())
        self.header_bar.pack_end(self.discard_btn)

        self.reset_btn = icons.create_symbolic_button(
            icons.RESTORE_DEFAULTS,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.deploy_order.reset_order_tooltip"),
        )
        self.reset_btn.connect("clicked", lambda _: self._on_reset_order())
        self.header_bar.pack_end(self.reset_btn)

        self.append(self.header_bar)

        # ── 2. Rule Information Banner ───────────────────────────────────────
        self.rule_banner = Adw.Banner()
        self.rule_banner.set_revealed(False)
        self.rule_banner.connect("button-clicked", lambda _: self._on_sync_manifest())
        self.append(self.rule_banner)

        # ── 3. Content Scrolled Window & Stack ────────────────────────────────
        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)
        self.append(self.stack)

        # Content page (full-width boxed list)
        self.content_page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.content_page.set_hexpand(True)
        self.content_page.set_vexpand(True)

        # Scrolled window
        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_hexpand(True)
        self.scrolled.set_vexpand(True)

        # ── Global Search Bar (above all tiers) ──────────────────────────────
        self.search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.search_box.set_hexpand(True)
        self.search_box.set_margin_top(4)
        self.search_box.set_margin_bottom(4)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_hexpand(True)
        self.search_entry.set_placeholder_text(translate("ui.deploy_order.search_placeholder"))
        self.search_entry.connect("search-changed", self._on_search_changed)
        self.search_entry.connect("changed", self._on_search_text_changed)
        self.search_box.append(self.search_entry)

        # ── 1. Head Section (Early Load / Base Frameworks) ───────────────────
        self._head_expanded = True
        self.head_group = Adw.PreferencesGroup()
        self.head_group.set_title(translate("ui.deploy_order.tiers.head_title"))
        self.head_group.set_description(translate("ui.deploy_order.tiers.head_desc"))

        self.head_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deploy_order.collapse_section"),
        )
        self.head_toggle_btn.set_valign(Gtk.Align.CENTER)
        self.head_toggle_btn.connect("clicked", lambda _: self._toggle_section("head"))
        if hasattr(self.head_group, "set_header_suffix"):
            self.head_group.set_header_suffix(self.head_toggle_btn)

        self.head_search_row = SearchPickerRow(
            placeholder_text=translate("ui.deploy_order.search_add_head_placeholder"),
            on_item_selected=lambda m: self._on_mod_picked_for_tier(m, DeployOrderTier.HEAD),
        )
        self.head_group.add(self.head_search_row)

        # ── 2. Body / Middle Section (Standard Load Order) ───────────────────
        self._body_expanded = True
        self.body_group = Adw.PreferencesGroup()
        self.body_group.set_title(translate("ui.deploy_order.tiers.unordered_title"))
        self.body_group.set_description(translate("ui.deploy_order.tiers.unordered_desc"))
        self.unordered_group = self.body_group

        body_suffix_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        body_suffix_box.set_valign(Gtk.Align.CENTER)

        self.body_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deploy_order.collapse_section"),
        )
        self.body_toggle_btn.set_valign(Gtk.Align.CENTER)
        self.body_toggle_btn.connect("clicked", lambda _: self._toggle_section("body"))
        self.unordered_toggle_btn = self.body_toggle_btn
        body_suffix_box.append(self.body_toggle_btn)

        if hasattr(self.body_group, "set_header_suffix"):
            self.body_group.set_header_suffix(body_suffix_box)

        # ── 3. Tail Section (Late Load / Overwrites) ─────────────────────────
        self._tail_expanded = True
        self.tail_group = Adw.PreferencesGroup()
        self.tail_group.set_title(translate("ui.deploy_order.tiers.tail_title"))
        self.tail_group.set_description(translate("ui.deploy_order.tiers.tail_desc"))

        self.tail_toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.deploy_order.collapse_section"),
        )
        self.tail_toggle_btn.set_valign(Gtk.Align.CENTER)
        self.tail_toggle_btn.connect("clicked", lambda _: self._toggle_section("tail"))
        if hasattr(self.tail_group, "set_header_suffix"):
            self.tail_group.set_header_suffix(self.tail_toggle_btn)

        self.tail_search_row = SearchPickerRow(
            placeholder_text=translate("ui.deploy_order.search_add_tail_placeholder"),
            on_item_selected=lambda m: self._on_mod_picked_for_tier(m, DeployOrderTier.TAIL),
        )
        self.tail_group.add(self.tail_search_row)

        # A single virtual list owns the scrolling viewport, including section headers.
        self._sections = {
            "search": self.search_box,
            "head": self.head_group,
            "body": self.body_group,
            "tail": self.tail_group,
        }
        self._section_records = {
            section: OrderListItem(section=section)
            for section in (*self._sections, "head-empty", "tail-empty")
        }
        self.order_model = Gio.ListStore.new(OrderListItem)
        self.visible_model = Gio.ListStore.new(OrderListItem)
        factory = Gtk.SignalListItemFactory()
        factory.connect("setup", self._setup_list_item)
        factory.connect("bind", self._bind_list_item)
        factory.connect("unbind", self._unbind_list_item)
        factory.connect("teardown", self._teardown_list_item)
        self.order_list = Gtk.ListView.new(Gtk.NoSelection.new(self.visible_model), factory)
        self.order_list.set_single_click_activate(False)
        self.order_list.add_css_class("boxed-list")
        self.order_list.set_margin_start(16)
        self.order_list.set_margin_end(16)
        self._list_map_handler = self.order_list.connect("map", self._on_list_map)
        self._list_unmap_handler = self.order_list.connect("unmap", self._on_list_unmap)
        self._vadj = self.scrolled.get_vadjustment()
        if self._vadj is not None:
            self._vadj_handlers = [
                self._vadj.connect(signal, self._queue_viewport)
                for signal in ("value-changed", "changed")
            ]
        self.scrolled.set_child(self.order_list)
        self.content_page.append(self.scrolled)

        self.stack.add_named(self.content_page, "content")

        # Unsupported State Page
        self.unsupported_status = Adw.StatusPage()
        self.unsupported_status.set_icon_name(icons.DEPLOY_ORDER)
        self.unsupported_status.set_title(translate("ui.deploy_order.unsupported_title"))
        self.unsupported_status.set_description(translate("ui.deploy_order.unsupported_desc"))
        self.stack.add_named(self.unsupported_status, "unsupported")

        # Empty State Page
        self.empty_status = Adw.StatusPage()
        self.empty_status.set_icon_name(icons.DEPLOY_ORDER)
        self.empty_status.set_title(translate("ui.deploy_order.empty_title"))
        self.empty_status.set_description(translate("ui.deploy_order.empty_desc"))
        self.stack.add_named(self.empty_status, "empty")

    def _connect_signals(self) -> None:
        self.connect("destroy", self._on_destroy)

        # Auto-refresh on game switch
        def _on_game_selected(ev: GameSelected) -> None:
            target_game = getattr(ev, "game_id", "")

            def _apply() -> bool:
                if self._is_destroyed:
                    return GLib.SOURCE_REMOVE
                active_game = config.get_active_game_id()
                if target_game and active_game and target_game != active_game:
                    return GLib.SOURCE_REMOVE
                if target_game and target_game == self.current_game:
                    return GLib.SOURCE_REMOVE
                self._on_game_selected_evt(target_game)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply)

        unsub_game = event_bus.subscribe(GameSelected, _on_game_selected)
        self._unsub_callbacks.append(unsub_game)

        # Auto-refresh on deploy order change
        def _on_deploy_order(_ev: DeployOrderUpdated) -> None:
            if getattr(self, "_applying_in_progress", False):
                return

            def _apply() -> bool:
                self.load_orders()
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply)

        unsub_order = event_bus.subscribe(DeployOrderUpdated, _on_deploy_order)
        self._unsub_callbacks.append(unsub_order)

        # Auto-refresh on profile activation
        def _on_profile(_ev: ProfileActivated) -> None:
            if self._is_destroyed:
                return
            self._data_generation += 1
            self._load_request_id += 1
            if (
                hasattr(self.window, "stack")
                and self.window.stack
                and self.window.stack.get_visible_child_name() != "deploy_order"
            ):
                self._loading_orders = False
                self._items = []
                self._render_rows()
                return
            self.load_orders()

        unsub_prof = event_bus.subscribe(ProfileActivated, _on_profile, dispatch_to_ui=True)
        self._unsub_callbacks.append(unsub_prof)

    def _on_destroy(self, *_args: object) -> None:
        """Clean up event bus subscriptions, timers, and pooled widgets."""
        self._is_destroyed = True
        self._on_list_unmap()
        if self._vadj is not None:
            for handler in self._vadj_handlers:
                if GObject.signal_handler_is_connected(self._vadj, handler):
                    self._vadj.disconnect(handler)
        self._vadj_handlers.clear()
        self._vadj = None
        if self._list_map_handler and GObject.signal_handler_is_connected(
            self.order_list, self._list_map_handler
        ):
            self.order_list.disconnect(self._list_map_handler)
        self._list_map_handler = 0
        if self._list_unmap_handler and GObject.signal_handler_is_connected(
            self.order_list, self._list_unmap_handler
        ):
            self.order_list.disconnect(self._list_unmap_handler)
        self._list_unmap_handler = 0

        for row in list(self._row_widgets):
            row._drag_source.drag_cancel()
        self.visible_model.remove_all()
        self.order_model.remove_all()
        self.order_list.set_model(None)
        self.order_list.set_factory(None)
        for row in list(self._row_widgets):
            self._destroy_mod_row(row)
        self._row_widgets.clear()
        for row in self._free_rows:
            self._destroy_mod_row(row)
        self._free_rows.clear()
        self._bound_cells.clear()
        self._primed_records.clear()
        self._items.clear()
        self._item_index_map.clear()
        self._entry_drafts.clear()
        self._item_records.clear()
        for picker in (self.head_search_row, self.tail_search_row):
            picker.cleanup()
        if hasattr(self, "_sections") and self._sections:
            from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

            for section in list(self._sections.values()):
                if section.get_parent() is None:
                    dispose_detached_subtree(section)
            self._sections.clear()
        if hasattr(self, "_section_records"):
            self._section_records.clear()
        if hasattr(self, "_search_debounce_timer"):
            self._search_debounce_timer.cancel()
        self._load_request_id += 1

        for unsub in self._unsub_callbacks:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed unsubscribing deploy order listener: %s", e)
        self._unsub_callbacks.clear()

    def destroy(self) -> None:
        """Explicitly dispose the order pane and cancel pending work."""
        self._on_destroy()

    def _is_stale_request(
        self,
        req_id: int,
        game_domain: str,
        target_profile_id: str | None,
    ) -> bool:
        """Check if an asynchronous request completion is stale or if pane is destroyed."""
        if getattr(self, "_is_destroyed", False):
            return True
        if req_id != self._load_request_id:
            return True
        if get_game_domain(self.current_game) != game_domain:
            return True
        if self._get_target_profile_id() != target_profile_id:
            return True
        return False

    def _has_unsaved_or_active_changes(self) -> bool:
        return (
            bool(getattr(self, "_is_dirty", False))
            or bool(getattr(self, "_entry_drafts", None))
            or bool(getattr(self, "_applying_in_progress", False))
        )

    def _on_game_selected_evt(self, game_id: str) -> None:
        if self._is_destroyed:
            return
        if (
            hasattr(self.window, "stack")
            and self.window.stack
            and self.window.stack.get_visible_child_name() != "deploy_order"
        ):
            if self._has_unsaved_or_active_changes():
                return
            self._load_request_id += 1
            self.current_game = game_id
            self._active_game_domain = get_game_domain(game_id)
            self._loading_orders = False
            self._items.clear()
            self._render_rows()
            return
        self.on_game_changed(game_id)

    def on_game_changed(self, game_id: str) -> None:
        """Handle game switch from window or game switcher."""
        self._load_request_id += 1
        self.current_game = game_id
        self.load_orders()

    def on_game_selected(self, game_id: str) -> None:
        """Handle active game selection changes."""
        self.on_game_changed(game_id)

    def _get_target_profile_id(self) -> str | None:
        """Resolve currently active or inspected profile ID."""
        is_viewing_inactive = getattr(self.window, "is_viewing_inactive_profile", False) is True
        viewed_profile_id = (
            getattr(self.window, "viewed_profile_id", None) if is_viewing_inactive else None
        )
        return str(viewed_profile_id) if (is_viewing_inactive and viewed_profile_id) else None

    def load_orders(self) -> None:
        """Load and display deploy orders for the active game and profile."""
        if self._is_destroyed:
            return
        self._data_generation += 1
        self._loading_orders = False
        self._entry_drafts.clear()
        self._set_dirty(False)
        self._load_request_id += 1
        req_id = self._load_request_id

        game_domain = get_game_domain(self.current_game)
        self._active_game_domain = game_domain
        plugin = plugin_registry.find_plugin(game_domain)

        is_viewing_inactive = getattr(self.window, "is_viewing_inactive_profile", False) is True
        viewed_profile_id = (
            getattr(self.window, "viewed_profile_id", None) if is_viewing_inactive else None
        )
        target_profile_id = (
            str(viewed_profile_id) if (is_viewing_inactive and viewed_profile_id) else None
        )

        self.title_widget.set_subtitle("")

        if not plugin or not plugin.deploy_order or not plugin.deploy_order.enabled:
            self._items = []
            self._render_rows()
            self.rule_banner.set_revealed(False)
            self.relink_btn.set_sensitive(False)
            self.auto_sort_btn.set_sensitive(False)
            self.export_btn.set_sensitive(False)
            self.import_btn.set_sensitive(False)
            self.reset_btn.set_sensitive(False)
            self._set_dirty(False)
            self.stack.set_visible_child_name("unsupported")
            return

        self._loading_orders = True
        self.relink_btn.set_sensitive(not is_viewing_inactive)
        self.export_btn.set_sensitive(not is_viewing_inactive)
        self.import_btn.set_sensitive(not is_viewing_inactive)
        self.reset_btn.set_sensitive(True)

        is_manifest = getattr(plugin.deploy_order, "is_manifest_strategy", False)
        is_bethesda = getattr(plugin.deploy_order, "is_bethesda_strategy", False)
        self.sync_manifest_btn.set_visible(is_manifest or is_bethesda)
        self.sync_manifest_btn.set_sensitive(not is_viewing_inactive)
        self.relink_btn.set_visible(not is_manifest and not is_bethesda)

        if is_bethesda or is_manifest:
            if is_bethesda:
                label = translate("ui.deploy_order.sync_plugins_txt_btn")
                tooltip = translate("ui.deploy_order.sync_plugins_txt_tooltip")
            else:
                label = translate("ui.deploy_order.sync_manifest_btn")
                tooltip = translate("ui.deploy_order.sync_manifest_tooltip")
            self.sync_manifest_btn.set_tooltip_text(tooltip)
            self.sync_manifest_btn.update_property([Gtk.AccessibleProperty.LABEL], [label])

        is_sparse = bool(plugin.deploy_order.uses_prefix_rename)
        if is_sparse:
            self.auto_sort_btn.set_sensitive(False)
            self.auto_sort_btn.set_tooltip_text(
                translate("ui.deploy_order.auto_sort_disabled_sparse_tooltip")
            )
            self.body_group.set_title(translate("ui.deploy_order.tiers.unordered_title"))
            self.body_group.set_description(translate("ui.deploy_order.tiers.unordered_desc"))
        else:
            self.auto_sort_btn.set_sensitive(not is_viewing_inactive)
            self.auto_sort_btn.set_tooltip_text(translate("ui.deploy_order.auto_sort_tooltip"))
            self.body_group.set_title(translate("ui.deploy_order.tiers.body_title"))
            self.body_group.set_description(translate("ui.deploy_order.tiers.body_desc"))

        is_first_wins = plugin.deploy_order.rule == "first_wins"
        if is_first_wins:
            self.head_group.set_title(translate("ui.deploy_order.tiers.head_title_first_wins"))
            self.tail_group.set_title(translate("ui.deploy_order.tiers.tail_title_first_wins"))
            self.tail_group.set_description(translate("ui.deploy_order.tiers.tail_desc_first_wins"))
        else:
            self.head_group.set_title(translate("ui.deploy_order.tiers.head_title_last_wins"))
            self.tail_group.set_title(translate("ui.deploy_order.tiers.tail_title_last_wins"))
            self.tail_group.set_description(translate("ui.deploy_order.tiers.tail_desc_last_wins"))
        self.head_group.set_description(translate("ui.deploy_order.tiers.head_desc"))

        if is_bethesda:
            self._check_bethesda_sync_and_quotas(plugin, target_profile_id, req_id=req_id)
        elif is_manifest:
            self._check_manifest_sync_state(plugin, target_profile_id, req_id=req_id)
        else:
            self.rule_banner.set_button_label("")
            self.rule_banner.remove_css_class("warning")
            self.rule_banner.remove_css_class("error")
            if is_first_wins:
                self.rule_banner.set_title(translate("ui.deploy_order.rule_first_wins_desc"))
            else:
                self.rule_banner.set_title(translate("ui.deploy_order.rule_last_wins_desc"))
            self.rule_banner.set_revealed(True)

        def _fetch() -> _OrderLoadResult:
            active_profile = ""
            if hasattr(self.manager, "db") and hasattr(self.manager.db, "profiles"):
                try:
                    if is_viewing_inactive and viewed_profile_id:
                        p = self.manager.db.profiles.get_profile(game_domain, viewed_profile_id)
                        if p:
                            active_profile = (
                                p["name"] if isinstance(p, dict) else getattr(p, "name", "")
                            )
                    else:
                        p = self.manager.db.profiles.ensure_default_profile(game_domain)
                        if p:
                            active_profile = (
                                p["name"] if isinstance(p, dict) else getattr(p, "name", "")
                            )
                except Exception as e:
                    logger.debug("Failed fetching active profile name: %s", e)

            if not active_profile:
                active_profile = "Default"

            if target_profile_id:
                items = self.manager.get_deploy_order(game_domain, profile_id=target_profile_id)
            else:
                items = self.manager.get_deploy_order(game_domain)

            conflicting_sources: list[Path] = []
            if (
                not is_bethesda
                and not is_manifest
                and hasattr(self.manager, "deploy_order_service")
                and hasattr(self.manager.deploy_order_service, "get_conflicting_order_sources")
            ):
                try:
                    raw_conflicts = self.manager.deploy_order_service.get_conflicting_order_sources(
                        game_domain
                    )
                    if isinstance(raw_conflicts, list):
                        conflicting_sources = raw_conflicts
                except Exception as e:
                    logger.debug("Failed checking conflicting order sources: %s", e)

            return _OrderLoadResult(active_profile, items, conflicting_sources)

        def _on_success(result: _OrderLoadResult) -> None:
            if self._is_stale_request(req_id, game_domain, target_profile_id):
                return
            self._loading_orders = False
            if not is_bethesda and not is_manifest:
                self.rule_banner.set_button_label("")
                self.rule_banner.remove_css_class("error")
                if result.conflicting_sources:
                    self.rule_banner.add_css_class("warning")
                    self.rule_banner.set_title(
                        translate(
                            "ui.deploy_order.conflicting_external_order_banner",
                            path=result.conflicting_sources[0].name,
                        )
                    )
                else:
                    self.rule_banner.remove_css_class("warning")
                    if is_first_wins:
                        self.rule_banner.set_title(
                            translate("ui.deploy_order.rule_first_wins_desc")
                        )
                    else:
                        self.rule_banner.set_title(translate("ui.deploy_order.rule_last_wins_desc"))
                self.rule_banner.set_revealed(True)
            if is_viewing_inactive:
                self.title_widget.set_subtitle(
                    translate("ui.deploy_order.viewing_profile_subtitle", name=result.profile_name)
                )
            else:
                self.title_widget.set_subtitle("")
            self._items = result.items
            self._render_rows()
            self._initial_state = self._capture_orders_state()
            self._set_dirty(False)

        def _on_error(err: Exception) -> None:
            if self._is_stale_request(req_id, game_domain, target_profile_id):
                return
            self._loading_orders = False
            logger.error("Failed loading deploy orders for %s: %s", game_domain, err)
            self.title_widget.set_subtitle("")
            self._items = []
            self._render_rows()
            self._initial_state = {}
            self._set_dirty(False)

        run_in_background(_fetch, _on_success, _on_error)

    def _setup_list_item(self, _factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
        box = Gtk.Box.new(ORIENTATION_VERTICAL, 0)
        box.set_size_request(-1, DEFAULT_ROW_HEIGHT)
        cell._box = box
        cell._placeholder_height = DEFAULT_ROW_HEIGHT
        cell._placeholder_label = ""
        cell._mod_row = None
        cell._content_kind = "placeholder"
        cell.set_child(box)
        cell.set_activatable(False)

    def _set_cell_placeholder(
        self, cell: Gtk.ListItem, record: OrderListItem | None = None
    ) -> None:
        box = cell._box
        if cell._content_kind != "placeholder":
            while (child := box.get_first_child()) is not None:
                box.remove(child)
            cell._content_kind = "placeholder"
        target_height = record.height if record is not None else DEFAULT_ROW_HEIGHT
        if cell._placeholder_height != target_height:
            box.set_size_request(-1, target_height)
            cell._placeholder_height = target_height
        item = record.item if record is not None else None
        label = sanitize_display_text(item.get("title") or item.get("mod_uid")) if item else ""
        if not label:
            self._clear_placeholder_label(cell)
        elif cell._placeholder_label != label:
            box.update_property([Gtk.AccessibleProperty.LABEL], [label])
            cell._placeholder_label = label

    @staticmethod
    def _clear_placeholder_label(cell: Gtk.ListItem) -> None:
        if cell._placeholder_label:
            cell._box.reset_property(Gtk.AccessibleProperty.LABEL)
            cell._placeholder_label = ""

    def _acquire_mod_row(self) -> Adw.ActionRow:
        if self._free_rows:
            return self._free_rows.pop()
        return self._create_mod_row()

    def _destroy_mod_row(self, row: Adw.ActionRow) -> None:
        """Disconnect signal handlers and release references on a pooled row."""
        if getattr(row, "_is_bound", False):
            self._unbind_mod_row(row)
        else:
            row._context = None
            row._item = None
            row._mod_uid = None
            if getattr(row, "_focus_controller", None) is not None:
                row._focus_controller._edit_context = None
        for owner, handler in row._signal_connections:
            if GObject.signal_handler_is_connected(owner, handler):
                owner.disconnect(handler)
        row._signal_connections.clear()
        row._drag_source._row = None
        row._drop_target._row = None
        row._order_entry._row = None
        row._focus_controller._entry = None
        row_box = getattr(row, "_row_box", None)
        if row_box is not None:
            parent = row_box.get_parent()
            if parent is not None:
                parent.remove(row_box)
            if row.get_parent() is row_box:
                row_box.remove(row)
            row._row_box = None
        from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

        if row.get_parent() is None:
            dispose_detached_subtree(row)
        if row_box is not None and row_box.get_parent() is None:
            dispose_detached_subtree(row_box)

    def _materialize_cell(
        self,
        cell: Gtk.ListItem,
        record: OrderListItem,
        *,
        render_ctx: tuple[Any, bool, bool, str] | None = None,
    ) -> Adw.ActionRow | None:
        if record.item is None:
            return None
        row = getattr(cell, "_mod_row", None)
        if row is not None:
            if row._context != self._binding_context or row._item is not record.item:
                self._populate_mod_row_content(row, record.item, render_ctx=render_ctx)
            return row
        row = self._acquire_mod_row()
        box = cell._box
        self._clear_placeholder_label(cell)
        if cell._content_kind != "placeholder":
            while (child := box.get_first_child()) is not None:
                box.remove(child)
        if cell._placeholder_height != -1:
            box.set_size_request(-1, -1)
            cell._placeholder_height = -1
        row_box = row._row_box
        parent = row_box.get_parent()
        if parent is not None and parent is not box:
            parent.remove(row_box)
        self._bind_mod_row(row, record.item, render_ctx=render_ctx)
        box.append(row_box)
        cell._mod_row = row
        cell._content_kind = "row"
        self._row_widgets.add(row)
        return row

    def _dematerialize_cell(self, cell: Gtk.ListItem, record: OrderListItem | None = None) -> None:
        row = getattr(cell, "_mod_row", None)
        if row is None:
            return
        if record is not None:
            measured_h = row.get_height()
            if measured_h > 0:
                record.height = measured_h
        self._unbind_mod_row(row)
        self._row_widgets.discard(row)
        cell._mod_row = None
        row_box = row._row_box
        parent = row_box.get_parent()
        if parent is not None:
            parent.remove(row_box)
        cell._content_kind = "placeholder"
        self._set_cell_placeholder(cell, record)
        if not self._is_destroyed and len(self._free_rows) < self.MAX_POOLED_ROWS:
            self._free_rows.append(row)
        else:
            self._destroy_mod_row(row)

    def _bind_list_item(self, _factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
        if self._is_destroyed:
            return
        record = cell.get_item()
        box = getattr(cell, "_box", None)
        if not isinstance(record, OrderListItem) or not isinstance(box, Gtk.Box):
            return
        self._bound_cells[cell] = record
        if record.item is None:
            if cell._mod_row is not None:
                self._dematerialize_cell(cell, None)
            self._clear_placeholder_label(cell)
            while (child := box.get_first_child()) is not None:
                box.remove(child)
            if cell._placeholder_height != -1:
                box.set_size_request(-1, -1)
                cell._placeholder_height = -1
            if record.section.endswith("-empty"):
                label = Gtk.Label(label=translate("ui.deploy_order.empty_tier"))
                label.add_css_class("dim-label")
                box.append(label)
                cell._content_kind = "empty"
            else:
                widget = self._sections[record.section]
                parent = widget.get_parent()
                if parent is not None:
                    parent.remove(widget)
                box.append(widget)
                cell._content_kind = "section"
            return

        if not self._suppress_bind_materialize and record in self._primed_records:
            self._materialize_cell(cell, record)
        else:
            if cell._mod_row is not None:
                self._dematerialize_cell(cell, record)
            else:
                self._set_cell_placeholder(cell, record)
            if not self._suppress_bind_materialize:
                self._queue_viewport()

    def _unbind_list_item(self, _factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
        record = self._bound_cells.pop(cell, None)
        box = getattr(cell, "_box", None)
        if not isinstance(box, Gtk.Box):
            return
        if cell._mod_row is not None:
            self._dematerialize_cell(cell, record)
        elif cell._content_kind != "placeholder":
            while (child := box.get_first_child()) is not None:
                box.remove(child)
            box.set_size_request(-1, DEFAULT_ROW_HEIGHT)
            cell._placeholder_height = DEFAULT_ROW_HEIGHT
            cell._content_kind = "placeholder"
        self._clear_placeholder_label(cell)

    def _teardown_list_item(self, _factory: Gtk.SignalListItemFactory, cell: Gtk.ListItem) -> None:
        record = self._bound_cells.pop(cell, None)
        if getattr(cell, "_mod_row", None) is not None:
            self._dematerialize_cell(cell, record)
        cell._box = None
        cell._mod_row = None
        cell._content_kind = "placeholder"
        cell.set_child(None)

    def _on_list_map(self, *_args: object) -> None:
        if self._is_destroyed:
            return
        self._viewport_clock = self.order_list.get_frame_clock()
        if self._viewport_clock is not None and not self._viewport_handler:
            self._viewport_handler = self._viewport_clock.connect_after(
                "after-paint", self._after_viewport_paint
            )
        self._queue_viewport()

    def _on_list_unmap(self, *_args: object) -> None:
        if self._viewport_handler and self._viewport_clock is not None:
            if GObject.signal_handler_is_connected(self._viewport_clock, self._viewport_handler):
                self._viewport_clock.disconnect(self._viewport_handler)
            self._viewport_handler = 0
        self._viewport_clock = None
        self._cancel_materialization()

    def _cancel_materialization(self) -> None:
        self._materialize_generation += 1
        if self._materialize_source:
            GLib.source_remove(self._materialize_source)
            self._materialize_source = 0

    def _schedule_materialize_idle(self) -> None:
        if self._materialize_source or self._is_destroyed or self._loading_orders:
            return
        generation = self._materialize_generation

        def _materialize_tick() -> bool:
            if generation != self._materialize_generation or self._is_destroyed:
                return False
            return self._materialize_viewport()

        self._materialize_source = GLib.idle_add(_materialize_tick)

    def _queue_viewport(self, *_args: object) -> None:
        self._viewport_seq += 1
        self._viewport_dirty = True
        if self._is_destroyed:
            return
        if self._viewport_clock is not None:
            self.order_list.queue_draw()
        elif (
            not self._materialize_source
            and not self._loading_orders
            and self.order_list.get_mapped()
        ):
            self._schedule_materialize_idle()

    def _after_viewport_paint(self, _clock: Any) -> None:
        if self._is_destroyed:
            return
        self._painted_viewport_seq = self._viewport_seq
        if self._viewport_dirty and not self._materialize_source and not self._loading_orders:
            self._schedule_materialize_idle()

    def _compute_primed_records(self, visible_records: list[OrderListItem]) -> set[OrderListItem]:
        """Estimate records intersecting the current viewport for first-paint binding."""
        height = self.scrolled.get_height() or self.stack.get_height()
        if height <= 0:
            height = 700
        vadj = self._vadj if self._vadj is not None else self.scrolled.get_vadjustment()
        top = vadj.get_value() if vadj is not None else 0.0
        position = 0.0
        primed: set[OrderListItem] = set()
        for record in visible_records:
            if record.item is None:
                widget = self._sections.get(record.section)
                if widget is not None:
                    est = widget.get_height()
                    if est <= 0:
                        if record.section == "search":
                            est = 44
                        elif record.section in ("head", "tail"):
                            est = 150
                        else:
                            est = 64
                else:
                    est = 28
                position += est
                continue
            row_h = record.height
            if position < top + height and position + row_h > top:
                primed.add(record)
            position += row_h
            if position >= top + height:
                break
        return primed

    def _prime_viewport_bound_cells(
        self, *, render_ctx: tuple[Any, bool, bool, str] | None = None
    ) -> None:
        """Synchronously materialize only bound cells intersecting the estimated viewport."""
        if self._is_destroyed or not self._bound_cells or not self._primed_records:
            return
        ctx = render_ctx
        for cell, record in tuple(self._bound_cells.items()):
            if record.item is None or record not in self._primed_records:
                continue
            if ctx is None:
                ctx = self._get_row_render_context()
            self._materialize_cell(cell, record, render_ctx=ctx)

    def _materialize_viewport(self) -> bool:
        """Materialize viewport/overscan rows in idle chunks and recycle offscreen rows."""
        if self._is_destroyed or self._loading_orders or not self.order_list.get_mapped():
            self._materialize_source = 0
            return False
        painted_seq = self._painted_viewport_seq
        height = self.scrolled.get_height()
        if height <= 0:
            self._viewport_dirty = True
            self._materialize_source = 0
            return False
        overscan = height * 0.5
        root = self.get_root()
        focus = root.get_focus() if isinstance(root, Gtk.Window) else None
        visible_needed: list[tuple[Gtk.ListItem, OrderListItem]] = []
        overscan_needed: list[tuple[Gtk.ListItem, OrderListItem]] = []
        skipped_unallocated = False

        for cell, record in tuple(self._bound_cells.items()):
            if record.item is None:
                continue
            box = getattr(cell, "_box", None)
            if box is None:
                continue
            ok, bounds = box.compute_bounds(self.scrolled)
            if not ok or box.get_width() <= 1 or box.get_height() <= 0:
                if box.get_mapped() and getattr(cell, "_mod_row", None) is None:
                    skipped_unallocated = True
                continue
            top_y = bounds.get_y()
            bottom_y = top_y + bounds.get_height()
            in_overscan = top_y < height + overscan and bottom_y > -overscan
            row = getattr(cell, "_mod_row", None)
            if not in_overscan and row is not None:
                if focus is not None and (focus is row or focus.is_ancestor(row)):
                    continue
                self._dematerialize_cell(cell, record)
            elif in_overscan and row is None:
                if top_y < height and bottom_y > 0:
                    visible_needed.append((cell, record))
                else:
                    overscan_needed.append((cell, record))

        render_ctx = self._get_row_render_context() if (visible_needed or overscan_needed) else None
        created = 0
        pending = False
        for target_list in (visible_needed, overscan_needed):
            for cell, record in target_list:
                if created >= self.MATERIALIZE_CHUNK:
                    pending = True
                    break
                if self._bound_cells.get(cell) is not record:
                    continue
                self._materialize_cell(cell, record, render_ctx=render_ctx)
                created += 1
            if pending:
                break

        self._viewport_dirty = bool(
            created or pending or skipped_unallocated or self._viewport_seq != painted_seq
        )
        if skipped_unallocated and not created and not pending:
            self.order_list.queue_draw()
        if pending:
            return True
        self._materialize_source = 0
        return False

    def _context(self) -> tuple[str, str | None, int]:
        return (self.current_game, self._get_target_profile_id(), self._data_generation)

    def _bound_item(self, row: Adw.ActionRow) -> dict[str, Any] | None:
        if (
            self._is_destroyed
            or self._binding_context != self._context()
            or row._context != self._context()
        ):
            return None
        item = row._item
        if item is None:
            return None
        idx = self._item_index_map.get(id(item))
        if idx is not None and 0 <= idx < len(self._items) and self._items[idx] is item:
            return item
        return item if any(it is item for it in self._items) else None

    def _get_item_key(self, item: dict[str, Any]) -> str:
        return str(item.get("mod_uid") or id(item))

    def _record_for_item(self, item: dict[str, Any]) -> OrderListItem:
        key = self._get_item_key(item)
        record = self._item_records.get(key)
        if record is None:
            record = OrderListItem(item)
            self._item_records[key] = record
        else:
            record.item = item
        return record

    @staticmethod
    def _detect_single_move(
        prev: list[OrderListItem], rec: list[OrderListItem]
    ) -> tuple[int, int] | None:
        if len(prev) != len(rec) or prev == rec:
            return None
        p = 0
        n = len(prev)
        while p < n and prev[p] is rec[p]:
            p += 1
        s = 0
        while s < n - p and prev[-s - 1] is rec[-s - 1]:
            s += 1
        prev_mid = prev[p : n - s]
        rec_mid = rec[p : n - s]
        if prev_mid[0] is rec_mid[-1] and prev_mid[1:] == rec_mid[:-1]:
            return (p, n - s - 1)
        if prev_mid[-1] is rec_mid[0] and prev_mid[:-1] == rec_mid[1:]:
            return (n - s - 1, p)
        return None

    def _update_list_store(self, store: Gio.ListStore, target_records: list[OrderListItem]) -> None:
        previous = list(store)
        if len(previous) == len(target_records) and all(
            p is r for p, r in zip(previous, target_records)
        ):
            return
        move = self._detect_single_move(previous, target_records)
        if move is not None:
            old_idx, new_idx = move
            item = previous[old_idx]
            store.remove(old_idx)
            store.insert(new_idx, item)
            return
        matches = _lcs_match_records(previous, target_records)
        boundaries = [(-1, -1), *matches, (len(previous), len(target_records))]
        for (old_start, new_start), (old_end, new_end) in reversed(
            list(zip(boundaries, boundaries[1:], strict=False))
        ):
            removed = old_end - old_start - 1
            added = target_records[new_start + 1 : new_end]
            if removed or added:
                store.splice(old_start + 1, removed, added)

    def _render_rows(self) -> None:
        """Publish the complete dataset and materialize only the active viewport synchronously."""
        if self._is_destroyed or self._loading_orders:
            return
        self._cancel_materialization()
        self._data_generation += 1
        self._binding_context = self._context()

        active_keys = set()
        new_records = []
        index_map: dict[int, int] = {}
        for idx, item in enumerate(self._items):
            key = self._get_item_key(item)
            active_keys.add(key)
            index_map[id(item)] = idx
            new_records.append(self._record_for_item(item))
        self._item_index_map = index_map

        for key in list(self._item_records.keys()):
            if key not in active_keys:
                del self._item_records[key]

        self._update_list_store(self.order_model, new_records)
        self._refresh_visible_model()
        self._refresh_bound_rows()

        self.stack.set_visible_child_name("content" if self._items else "empty")
        self.head_search_row.clear()
        self.tail_search_row.clear()
        self.head_search_row.set_items(
            [it for it in self._items if it.get("tier") != DeployOrderTier.HEAD]
        )
        self.tail_search_row.set_items(
            [it for it in self._items if it.get("tier") != DeployOrderTier.TAIL]
        )

    def _refresh_visible_model(self) -> None:
        if self._is_destroyed:
            return
        query = getattr(self, "_cached_search_query", "")
        buckets: dict[str, list[tuple[int, OrderListItem]]] = {
            "head": [],
            "body": [],
            "tail": [],
        }
        for record in self.order_model:
            item = record.item
            if item is None:
                continue
            tier = item.get("tier") or DeployOrderTier.UNORDERED
            if tier == DeployOrderTier.HEAD:
                section = "head"
            elif tier == DeployOrderTier.TAIL:
                section = "tail"
            else:
                section = "body"
            if not getattr(self, f"_{section}_expanded"):
                continue
            if query:
                title = str(item.get("title", "")).lower()
                uid = str(item.get("mod_uid", "")).lower()
                if query not in title and query not in uid and query not in f"{title} {uid}":
                    continue
            buckets[section].append((item.get("tier_index", 0), record))

        records: list[OrderListItem] = [self._section_records["search"]]
        for section in ("head", "body", "tail"):
            records.append(self._section_records[section])
            if not getattr(self, f"_{section}_expanded"):
                continue
            matches = buckets[section]
            if matches:
                matches.sort(key=lambda match: match[0])
                records.extend(record for _, record in matches)
            elif section != "body":
                records.append(self._section_records[f"{section}-empty"])

        self._primed_records = self._compute_primed_records(records)
        # Preserve unchanged headers (especially the focused search entry) and
        # suppress mid-splice row allocations while reconciling the model.
        self._suppress_bind_materialize = True
        try:
            self._update_list_store(self.visible_model, records)
        finally:
            self._suppress_bind_materialize = False
        render_ctx = self._get_row_render_context()
        self._prime_viewport_bound_cells(render_ctx=render_ctx)
        self._queue_viewport()

    def _on_search_text_changed(self, entry: Gtk.SearchEntry) -> None:
        self._cached_search_query = entry.get_text().strip().lower() if entry else ""

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        """Invalidate filter across all three tiers when search changes with debouncing."""
        self._cached_search_query = entry.get_text().strip().lower() if entry else ""

        self._search_debounce_timer.start(self._refresh_visible_model)

    def _toggle_section(self, section: str) -> None:
        """Collapse section records while preserving the complete ordered model."""
        if section == "unordered":
            section = "body"
        if section not in ("head", "body", "tail"):
            return
        expanded = not getattr(self, f"_{section}_expanded")
        setattr(self, f"_{section}_expanded", expanded)
        btn = getattr(self, f"{section}_toggle_btn")
        btn.set_child(
            icons.create_symbolic_icon(icons.CHEVRON_UP if expanded else icons.CHEVRON_DOWN)
        )
        tooltip = translate(
            "ui.deploy_order.collapse_section" if expanded else "ui.deploy_order.expand_section"
        )
        btn.set_tooltip_text(tooltip)
        btn.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
        if section in ("head", "tail"):
            getattr(self, f"{section}_search_row").set_visible(expanded)
        self._refresh_visible_model()

    def _on_row_drag_prepare(self, source: Any, x: float, y: float) -> Any:
        r = getattr(source, "_row", None)
        if not r:
            return None
        try:
            r.set_opacity(1.0)
            paintable = Gtk.WidgetPaintable.new(r).get_current_image()
            source.set_icon(paintable, int(x), int(y))
        except Exception as e:
            logger.debug("Failed setting drag paintable icon: %s", e)
        item = self._bound_item(r)
        if item is None:
            return None
        payload = json.dumps([*self._context(), str(item["mod_uid"])])
        return Gdk.ContentProvider.new_for_value(payload)

    @staticmethod
    def _on_row_drag_begin(_source: Any, drag: Any) -> None:
        try:
            icon_widget = Gtk.DragIcon.get_for_drag(drag)
            if icon_widget:
                icon_widget.set_opacity(1.0)
                icon_widget.add_css_class("column-drag-row")
        except Exception as e:
            logger.debug("Failed styling drag icon: %s", e)

    @staticmethod
    def _on_row_drag_end(_source: Any, _drag: Any, _delete: Any) -> None:
        pass

    @staticmethod
    def _on_row_drag_enter(target: Any, _x: float, _y: float) -> Gdk.DragAction:
        r = getattr(target, "_row", None)
        if r:
            r.add_css_class("column-drop-highlight")
        return DRAG_ACTION_MOVE

    @staticmethod
    def _on_row_drag_leave(target: Any) -> None:
        r = getattr(target, "_row", None)
        if r:
            r.remove_css_class("column-drop-highlight")

    def _on_row_drop(self, target: Any, value: Any, _x: float, _y: float) -> bool:
        row = getattr(target, "_row", None)
        if row is None:
            return False
        row.remove_css_class("column-drop-highlight")
        destination = self._bound_item(row)
        if destination is None:
            return False
        try:
            game, profile, generation, uid = json.loads(value)
        except ValueError, TypeError:
            return False
        if (game, profile, generation) != self._context():
            return False
        source_index = next(
            (i for i, item in enumerate(self._items) if str(item["mod_uid"]) == uid), -1
        )
        destination_index = next(
            (i for i, item in enumerate(self._items) if item is destination), -1
        )
        return self._reorder_drag(source_index, destination_index)

    def _on_row_entry_activated(self, entry: Gtk.Entry) -> None:
        row = entry._row
        item = self._bound_item(row)
        if item is not None:
            self._handle_entry_change(entry, item)

    def _on_row_focus_leave(self, ctrl: Any) -> None:
        entry = ctrl._entry
        item = self._bound_item(entry._row)
        editing = ctrl._edit_context
        ctrl._edit_context = None
        if item is not None and editing == (self._context(), str(item["mod_uid"])):
            self._handle_entry_change(entry, item)

    def _on_row_focus_enter(self, ctrl: Any) -> None:
        item = self._bound_item(ctrl._entry._row)
        ctrl._edit_context = (self._context(), str(item["mod_uid"])) if item else None

    def _on_entry_text_changed(self, entry: Gtk.Entry) -> None:
        item = self._bound_item(entry._row)
        if item is not None and not self._is_updating_entry:
            uid = str(item["mod_uid"])
            if entry.get_text() == str(item.get("order_index") or ""):
                self._entry_drafts.pop(uid, None)
            else:
                self._entry_drafts[uid] = entry.get_text()

    def _row_action(self, row: Adw.ActionRow, action: str) -> None:
        item = self._bound_item(row)
        if item is None:
            return
        uid = str(item["mod_uid"])
        if action == "jump":
            self._on_jump_to_mod(uid)
        elif action == "remove":
            plugin = plugin_registry.find_plugin(get_game_domain(self.current_game))
            sparse = not plugin or not plugin.deploy_order or plugin.deploy_order.uses_prefix_rename
            self._on_change_mod_tier(
                uid, DeployOrderTier.UNORDERED if sparse else DeployOrderTier.BODY
            )
        else:
            self._on_change_mod_tier(uid, action)

    def _get_row_render_context(self) -> tuple[Any, bool, bool, str]:
        """Resolve per-game plugin metadata and order tooltip once per render/chunk."""
        game_domain = get_game_domain(self.current_game)
        plugin = plugin_registry.find_plugin(game_domain)
        is_sparse = not plugin or not plugin.deploy_order or plugin.deploy_order.uses_prefix_rename
        is_bethesda = bool(plugin and getattr(plugin.deploy_order, "is_bethesda_strategy", False))
        if not plugin or not plugin.deploy_order:
            order_tooltip = translate("ui.deploy_order.order_entry_tooltip")
        elif plugin.deploy_order.rule == "first_wins":
            order_tooltip = translate("ui.deploy_order.order_entry_tooltip_first_wins")
        else:
            order_tooltip = translate("ui.deploy_order.order_entry_tooltip_last_wins")
        return (plugin, is_sparse, is_bethesda, order_tooltip)

    def _create_mod_row(self) -> Adw.ActionRow:
        """Create reusable controls whose callbacks resolve the current binding."""
        row = Adw.ActionRow()
        row.set_use_markup(False)
        row.set_title_lines(1)
        if hasattr(row, "set_subtitle_lines"):
            row.set_subtitle_lines(1)
        row._signal_connections = []

        def connect(owner, signal, callback):
            row._signal_connections.append((owner, owner.connect(signal, callback)))

        row.set_size_request(-1, 50)
        row._item = None
        row._context = None
        row._mod_uid = None
        row._is_bound = False
        row._rendered_text_key = None
        row._order_tooltip = None
        row._prefix_box = Gtk.Box.new(ORIENTATION_HORIZONTAL, 6)
        row._prefix_box.set_valign(ALIGN_CENTER)
        row._prefix_box.set_baseline_position(BASELINE_CENTER)
        drag_handle = icons.create_symbolic_icon(icons.DRAG_TO_REORDER)
        drag_handle.set_size_request(24, 24)
        drag_handle.add_css_class("dim-label")
        drag_handle.set_cursor_from_name("grab")
        drag_handle.set_tooltip_text(translate("ui.deploy_order.drag_handle_tooltip"))
        row._prefix_box.append(drag_handle)
        row._drag_source = Gtk.DragSource.new()
        row._drag_source.set_actions(DRAG_ACTION_MOVE)
        row._drag_source._row = row
        connect(row._drag_source, "prepare", self._on_row_drag_prepare)
        connect(row._drag_source, "drag-begin", self._on_row_drag_begin)
        connect(row._drag_source, "drag-end", self._on_row_drag_end)
        drag_handle.add_controller(row._drag_source)
        row._drop_target = Gtk.DropTarget.new(str, DRAG_ACTION_MOVE)
        row._drop_target._row = row
        connect(row._drop_target, "enter", self._on_row_drag_enter)
        connect(row._drop_target, "leave", self._on_row_drag_leave)
        connect(row._drop_target, "drop", self._on_row_drop)
        row.add_controller(row._drop_target)
        row._seq_label = Gtk.Label()
        row._seq_label.add_css_class("dim-label")
        row._seq_label.add_css_class("monospace")
        row._seq_label.set_width_chars(5)
        row._prefix_box.append(row._seq_label)
        entry = Gtk.Entry()
        entry.set_max_length(5)
        entry.set_width_chars(3)
        entry.set_max_width_chars(5)
        entry.set_alignment(0.5)
        entry.add_css_class("monospace")
        entry.set_valign(ALIGN_CENTER)
        entry._row = row
        connect(entry, "activate", self._on_row_entry_activated)
        connect(entry, "changed", self._on_entry_text_changed)
        focus = Gtk.EventControllerFocus.new()
        focus._entry = entry
        focus._edit_context = None
        connect(focus, "enter", self._on_row_focus_enter)
        connect(focus, "leave", self._on_row_focus_leave)
        entry.add_controller(focus)
        row._focus_controller = focus
        row._order_entry = entry
        row._prefix_box.append(entry)
        row.add_prefix(row._prefix_box)
        suffix = Gtk.Box.new(ORIENTATION_HORIZONTAL, 6)
        suffix.set_valign(ALIGN_CENTER)
        for name, icon, tooltip, action in (
            (
                "remove",
                icons.REMOVE_FROM_TIER,
                translate("ui.deploy_order.remove_from_tier_tooltip"),
                "remove",
            ),
            (
                "pin_head",
                icons.PIN_TO_HEAD,
                translate("ui.deploy_order.pin_to_head_tooltip"),
                DeployOrderTier.HEAD,
            ),
            (
                "pin_tail",
                icons.PIN_TO_TAIL,
                translate("ui.deploy_order.pin_to_tail_tooltip"),
                DeployOrderTier.TAIL,
            ),
            ("jump", icons.JUMP_TO_MOD, translate("ui.deploy_order.jump_to_mod_tooltip"), "jump"),
        ):
            button = icons.create_symbolic_button(icon, tooltip_text=tooltip)
            connect(button, "clicked", lambda _, action=action: self._row_action(row, action))
            setattr(row, f"_{name}_button", button)
            suffix.append(button)
        row.add_suffix(suffix)
        row_box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        row_box.append(row)
        row._row_box = row_box
        return row

    def _unbind_mod_row(self, row: Adw.ActionRow) -> None:
        # Invalidate first: a focus-leave emitted during removal cannot commit a recycled entry.
        row._context = None
        row._item = None
        row._mod_uid = None
        row._is_bound = False
        row._rendered_text_key = None
        row._focus_controller._edit_context = None
        root = row.get_root()
        if isinstance(root, Gtk.Window):
            focused = root.get_focus()
            if focused is not None and focused.is_ancestor(row):
                root.set_focus(None)
        # The toolkit owns an in-flight drag's immutable identity payload and icon.
        # Recycling its source must not cancel a drop onto another visible row.
        row._drop_target.reject()
        for css in ("column-drop-highlight", "column-drag-row", "warning", "error"):
            row.remove_css_class(css)
        row.set_opacity(1.0)
        row.set_tooltip_text(None)
        row.set_title("")
        row.set_subtitle("")
        row._order_entry.set_text("")
        row._order_entry.select_region(0, 0)
        row._order_entry.set_tooltip_text(None)
        row._order_entry.reset_property(Gtk.AccessibleProperty.LABEL)
        row._order_tooltip = None
        row._seq_label.set_text("")
        row.reset_property(Gtk.AccessibleProperty.LABEL)
        row.reset_property(Gtk.AccessibleProperty.DESCRIPTION)

    def _refresh_bound_rows(self) -> None:
        """Update displayed values and context generation on surviving already-bound rows."""
        if not self._row_widgets:
            return
        target_context = self._binding_context
        stale_rows = [row for row in self._row_widgets if row._context != target_context]
        if not stale_rows:
            return
        items_by_uid = {self._get_item_key(it): it for it in self._items}
        render_ctx = self._get_row_render_context()
        for row in stale_rows:
            uid = getattr(row, "_mod_uid", None)
            if not uid or uid not in items_by_uid:
                continue
            self._populate_mod_row_content(row, items_by_uid[uid], render_ctx=render_ctx)

    def _bind_mod_row(
        self,
        row: Adw.ActionRow,
        item: dict[str, Any],
        *,
        render_ctx: tuple[Any, bool, bool, str] | None = None,
    ) -> None:
        if getattr(row, "_is_bound", False):
            self._unbind_mod_row(row)
        self._populate_mod_row_content(row, item, render_ctx=render_ctx)

    def _populate_mod_row_content(
        self,
        row: Adw.ActionRow,
        item: dict[str, Any],
        *,
        render_ctx: tuple[Any, bool, bool, str] | None = None,
    ) -> None:
        mod_uid = str(item.get("mod_uid", ""))
        title = str(item.get("title") or mod_uid)
        tier = str(item.get("tier") or DeployOrderTier.UNORDERED)
        if render_ctx is None:
            _plugin, is_sparse, is_bethesda, order_tooltip = self._get_row_render_context()
        else:
            _plugin, is_sparse, is_bethesda, order_tooltip = render_ctx
        is_drag_orderable = tier in (DeployOrderTier.HEAD, DeployOrderTier.TAIL) or (
            not is_sparse and tier == DeployOrderTier.BODY
        )
        orderable_files = item.get("orderable_files") or []
        file_count = len(orderable_files)
        base_sub = (
            translate("ui.common.mod_id_format", mod_id=item["provider_mod_id"])
            if item.get("provider_mod_id")
            else ""
        )
        row_tooltip: str | None = None
        if file_count > 0:
            first_few = [Path(f).name for f in orderable_files[:3]]
            summary = ", ".join(first_few)
            if file_count > 3:
                summary += f", +{file_count - 3}"
            count_str = translate("ui.deploy_order.orderable_files_count", count=file_count)
            subtitle_text = (
                f"{base_sub} • {count_str}: {summary}" if base_sub else f"{count_str}: {summary}"
            )
            tooltip_files = "\n".join(orderable_files)
            row_tooltip = translate(
                "ui.deploy_order.orderable_files_tooltip",
                count=file_count,
                files=tooltip_files,
            )
        else:
            subtitle_text = base_sub

        has_bethesda_warning = False
        if is_bethesda and orderable_files:
            badges = []
            has_esm = bool(item.get("has_master_plugin")) or any(
                f.lower().endswith(".esm") for f in orderable_files
            )
            has_esl = bool(item.get("has_light_plugin")) or any(
                f.lower().endswith(".esl") for f in orderable_files
            )
            if has_esm:
                badges.append("[ESM]")
            if has_esl:
                badges.append("[ESL]")
            if badges:
                title = f"{' '.join(badges)} {title}"

            report = getattr(self, "_bethesda_report", None)
            if report:
                mod_names = {Path(f).name.lower() for f in orderable_files}
                missing_list = [
                    m
                    for p, ms in report.missing_masters.items()
                    if p.lower() in mod_names
                    for m in ms
                ]
                disabled_list = [
                    m
                    for p, ms in report.disabled_masters.items()
                    if p.lower() in mod_names
                    for m in ms
                ]
                ooo_list = [
                    m
                    for p, ms in report.out_of_order_masters.items()
                    if p.lower() in mod_names
                    for m in ms
                ]
                malformed_list = [p for p in report.malformed_headers if p.lower() in mod_names]
                if missing_list:
                    subtitle_text += " • " + translate(
                        "ui.deploy_order.row_missing_masters", names=", ".join(missing_list[:2])
                    )
                    has_bethesda_warning = True
                elif disabled_list:
                    subtitle_text += " • " + translate(
                        "ui.deploy_order.row_disabled_masters", names=", ".join(disabled_list[:2])
                    )
                    has_bethesda_warning = True
                elif ooo_list:
                    subtitle_text += " • " + translate(
                        "ui.deploy_order.row_out_of_order_masters", names=", ".join(ooo_list[:2])
                    )
                    has_bethesda_warning = True
                elif malformed_list:
                    subtitle_text += " • " + translate("ui.deploy_order.row_malformed_header")
                    has_bethesda_warning = True

        if has_bethesda_warning:
            if not row.has_css_class("warning"):
                row.add_css_class("warning")
        elif row.has_css_class("warning"):
            row.remove_css_class("warning")

        text_key = (title, subtitle_text, row_tooltip)
        if getattr(row, "_rendered_text_key", None) != text_key:
            configure_action_row_overflow(
                row,
                title=title,
                subtitle=subtitle_text,
                title_lines=1,
                subtitle_lines=1,
                tooltip=row_tooltip,
                use_markup=False,
            )
            row._rendered_text_key = text_key
        row._prefix_box.set_visible(is_drag_orderable)
        row._order_entry.set_visible(is_drag_orderable)
        row._drag_source.set_actions(DRAG_ACTION_MOVE if is_drag_orderable else Gdk.DragAction(0))
        row._drop_target.set_actions(DRAG_ACTION_MOVE if is_drag_orderable else Gdk.DragAction(0))
        if is_drag_orderable and not row.has_css_class("column-drag-row"):
            row.add_css_class("column-drag-row")
        elif not is_drag_orderable and row.has_css_class("column-drag-row"):
            row.remove_css_class("column-drag-row")

        pinned = tier in (DeployOrderTier.HEAD, DeployOrderTier.TAIL)
        row._remove_button.set_visible(pinned)
        row._pin_head_button.set_visible(not pinned)
        row._pin_tail_button.set_visible(not pinned)

        tier_index = item.get("tier_index")
        if tier_index is None:
            idx = self._item_index_map.get(id(item))
            if idx is None:
                idx = self._items.index(item)
            tier_index = idx + 1
        new_seq = str(tier_index)
        if row._seq_label.get_text() != new_seq:
            row._seq_label.set_text(new_seq)

        new_order = self._entry_drafts.get(mod_uid, str(item.get("order_index") or ""))
        if row._order_entry.get_text() != new_order:
            row._order_entry.set_text(new_order)

        if getattr(row, "_order_tooltip", None) != order_tooltip:
            row._order_entry.set_tooltip_text(order_tooltip)
            row._order_entry.update_property([Gtk.AccessibleProperty.LABEL], [order_tooltip])
            row._order_tooltip = order_tooltip
        row._item = item
        row._mod_uid = mod_uid
        row._context = self._context()
        row._is_bound = True
        if (
            getattr(row, "_focus_controller", None)
            and row._focus_controller._edit_context is not None
        ):
            row._focus_controller._edit_context = (self._context(), mod_uid)

    def _on_mod_picked_for_tier(self, mod_item: dict[str, Any], target_tier: str) -> None:
        """Handle mod selection from a tier search picker."""
        if (
            self._is_destroyed
            or self._binding_context != self._context()
            or not any(item is mod_item for item in self._items)
        ):
            return
        mid = str(mod_item.get("mod_uid") or "")
        if mid:
            self._on_change_mod_tier(mid, target_tier)

    def _capture_orders_state(self) -> dict[str, tuple[str, int | None]]:
        """Capture current deploy order state across all items."""
        return {
            str(it.get("mod_uid")): (
                str(it.get("tier") or DeployOrderTier.UNORDERED),
                it.get("order_index"),
            )
            for it in self._items
            if it.get("mod_uid") is not None
        }

    def _check_and_update_dirty_state(self) -> None:
        """Check whether current state differs from initial state and update dirty state."""
        current_state = self._capture_orders_state()
        self._set_dirty(current_state != self._initial_state)

    def _on_change_mod_tier(self, mod_uid: str, target_tier: str) -> None:
        """Move a mod to the target tier and update in-memory state with zero-rebuild row swap."""
        target_item = None
        for it in self._items:
            if str(it.get("mod_uid")) == str(mod_uid):
                target_item = it
                it["tier"] = target_tier
                break

        if not target_item:
            return

        plugin = plugin_registry.find_plugin(get_game_domain(self.current_game))
        is_sparse = not plugin or not plugin.deploy_order or plugin.deploy_order.uses_prefix_rename

        def _tier_sort_key(it: dict[str, Any]) -> tuple[int, Any, str]:
            t = it.get("tier")
            if t == DeployOrderTier.HEAD:
                return (0, int(it.get("order_index") or 0), str(it.get("title", "")))
            if t in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED):
                if is_sparse:
                    files = it.get("orderable_files") or []
                    min_file = min((Path(f).name for f in files), default="")
                    return (1, min_file if min_file else "\uffff", str(it.get("title", "")))
                return (1, int(it.get("order_index") or 0), str(it.get("title", "")))
            if t == DeployOrderTier.TAIL:
                return (2, int(it.get("order_index") or 0), str(it.get("title", "")))
            return (1, "\uffff", str(it.get("title", "")))

        self._items.sort(key=_tier_sort_key)
        self._reindex_items()
        self._render_rows()

        self._check_and_update_dirty_state()

    def _reindex_items(self) -> None:
        """Re-index in-memory items preserving tier separation."""
        game_domain = get_game_domain(self.current_game)
        plugin = plugin_registry.find_plugin(game_domain)
        is_sparse = True
        if plugin and plugin.deploy_order:
            is_sparse = plugin.deploy_order.uses_prefix_rename
        step = (
            plugin.deploy_order.step_size
            if plugin and plugin.deploy_order and plugin.deploy_order.step_size > 1
            else 10
        )

        head = [it for it in self._items if it.get("tier") == DeployOrderTier.HEAD]
        tail = [it for it in self._items if it.get("tier") == DeployOrderTier.TAIL]
        body = [
            it
            for it in self._items
            if it.get("tier") not in (DeployOrderTier.HEAD, DeployOrderTier.TAIL)
        ]

        for idx, it in enumerate(head):
            it["tier"] = DeployOrderTier.HEAD
            it["tier_index"] = idx + 1
            it["order_index"] = 100 + (idx * step)

        if is_sparse:
            for idx, it in enumerate(body):
                it["tier"] = DeployOrderTier.UNORDERED
                it["tier_index"] = idx + 1
                it["order_index"] = None
        else:
            for idx, it in enumerate(body):
                it["tier"] = DeployOrderTier.BODY
                it["tier_index"] = idx + 1
                it["order_index"] = 1000 + (idx * step)

        for idx, it in enumerate(tail):
            it["tier"] = DeployOrderTier.TAIL
            it["tier_index"] = idx + 1
            it["order_index"] = 9000 + (idx * step)

        self._items = head + body + tail

    def _reorder_drag(self, src_idx: int, dest_idx: int) -> bool:
        """Handle drag and drop reordering between arbitrary indices within a tier."""
        if (
            0 <= src_idx < len(self._items)
            and 0 <= dest_idx < len(self._items)
            and src_idx != dest_idx
        ):
            src_item = self._items[src_idx]
            dest_item = self._items[dest_idx]
            tier = src_item.get("tier")
            if tier != dest_item.get("tier"):
                return False

            game_domain = get_game_domain(self.current_game)
            plugin = plugin_registry.find_plugin(game_domain)
            is_sparse = bool(
                plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename
            )
            if is_sparse and tier in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED):
                return False

            item = self._items.pop(src_idx)
            self._items.insert(dest_idx, item)

            self._reindex_items()
            self._render_rows()
            self._check_and_update_dirty_state()

            return True
        return False

    def _handle_entry_change(self, entry: Gtk.Entry, item: dict[str, Any]) -> None:
        """Handle updating an edited load order index in-memory."""
        if getattr(self, "_is_updating_entry", False):
            return

        text = entry.get_text().strip()
        current_val = item.get("order_index", 0) or 0
        try:
            new_val = int(text)
            if new_val < 0:
                raise ValueError("Negative priority")
        except ValueError as e:
            logger.debug("Invalid priority entry text %r, reverting: %s", text, e)
            entry.set_text(str(current_val))
            self._entry_drafts.pop(str(item["mod_uid"]), None)
            return

        if new_val == current_val:
            self._entry_drafts.pop(str(item["mod_uid"]), None)
            return

        try:
            self._is_updating_entry = True
            item["order_index"] = new_val

            game_domain = get_game_domain(self.current_game)
            plugin = plugin_registry.find_plugin(game_domain)
            is_sparse = bool(plugin and plugin.deploy_order.uses_prefix_rename)

            def _sort_key(x: dict[str, Any]) -> tuple[int, Any, str]:
                t = x.get("tier")
                if t == DeployOrderTier.HEAD:
                    return (0, int(x.get("order_index") or 0), str(x.get("title", "")))
                elif t in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED):
                    if is_sparse:
                        files = x.get("orderable_files") or []
                        min_file = min((Path(f).name for f in files), default="")
                        return (1, min_file if min_file else "\uffff", str(x.get("title", "")))
                    return (1, int(x.get("order_index") or 0), str(x.get("title", "")))
                elif t == DeployOrderTier.TAIL:
                    return (2, int(x.get("order_index") or 0), str(x.get("title", "")))
                return (1, "\uffff", str(x.get("title", "")))

            self._items.sort(key=_sort_key)
            self._reindex_items()
            self._entry_drafts.pop(str(item["mod_uid"]), None)
            self._render_rows()
            self._check_and_update_dirty_state()
        finally:
            self._is_updating_entry = False

    def _set_dirty(self, dirty: bool) -> None:
        """Update dirty state and toggle sensitivity of Apply and Discard buttons."""
        self._is_dirty = dirty
        if hasattr(self, "apply_btn"):
            self.apply_btn.set_sensitive(dirty)
        if hasattr(self, "discard_btn"):
            self.discard_btn.set_sensitive(dirty)

    def _on_discard_changes(self) -> None:
        """Discard unapplied in-memory changes and reload from database."""
        self._set_dirty(False)
        self.load_orders()

    def _on_apply_changes(self) -> None:
        """Persist in-memory order indices to database and update symlink prefixes in background."""
        if (
            not self._is_dirty
            or self._applying_in_progress
            or self._binding_context != self._context()
        ):
            return

        self._applying_in_progress = True
        game_domain = get_game_domain(self.current_game)
        orders: list[tuple[str, str, int, int | None]] = []
        for idx, it in enumerate(self._items):
            mid = str(it["mod_uid"])
            tier = str(it.get("tier") or DeployOrderTier.UNORDERED)
            ord_idx = it.get("order_index")
            t_idx = int(it.get("tier_index", idx + 1))
            orders.append((mid, tier, t_idx, ord_idx))
        total_items = len(orders)

        task_id = "deploy_order_apply"
        self._start_task_progress(
            task_id, translate("ui.deploy_order.applying_progress"), total=total_items
        )

        target_profile_id = self._get_target_profile_id()
        auto_relink = target_profile_id is None
        request_id = self._load_request_id
        applied_state = self._capture_orders_state()

        def _task() -> None:
            def _progress(current: int, total: int, item_name: str) -> None:
                self._update_task_progress(task_id, current, total, item_name)

            kwargs: dict[str, Any] = {
                "auto_relink": auto_relink,
                "progress_callback": _progress,
            }
            if target_profile_id:
                kwargs["profile_id"] = target_profile_id

            if hasattr(self.manager, "apply_deploy_orders"):
                self.manager.apply_deploy_orders(game_domain, orders, **kwargs)
            elif hasattr(self.manager, "deploy_order_service"):
                self.manager.deploy_order_service.apply_deploy_orders(game_domain, orders, **kwargs)

        def _on_success(_: Any) -> None:
            self._applying_in_progress = False
            self._finish_task_progress(
                task_id, translate("ui.deploy_order.applied_toast"), success=True
            )
            if self._is_stale_request(request_id, game_domain, target_profile_id):
                return
            logger.info("Successfully applied deploy order changes for %s", game_domain)
            self._initial_state = applied_state
            self._check_and_update_dirty_state()
            self._show_toast(translate("ui.deploy_order.applied_toast"))

        def _on_error(err: Exception) -> None:
            self._applying_in_progress = False
            self._finish_task_progress(task_id, translate("ui.common.error"), success=False)
            if self._is_stale_request(request_id, game_domain, target_profile_id):
                return
            logger.error("Failed applying deploy order changes: %s", err)
            if isinstance(err, DeployOrderCollisionError):
                self._show_destination_collision(err)
            else:
                self._show_toast(str(err))

        run_in_background(_task, _on_success, _on_error)

    def _show_destination_collision(self, error: DeployOrderCollisionError) -> None:
        """Keep rejected edits available and explain how to make their paths distinct."""
        titles = {str(item["mod_uid"]): str(item["title"]) for item in self._items}
        body = translate(
            "ui.deploy_order.destination_collision_body",
            path=str(error.destination),
            providers="\n".join(titles.get(uid, uid) for uid in error.competing_mod_uids),
        )
        parent = self.get_root()
        if not isinstance(parent, Gtk.Widget) and isinstance(self.window, Gtk.Widget):
            parent = self.window
        if not isinstance(parent, Gtk.Widget):
            self._show_toast(body)
            return
        dialog = Adw.AlertDialog.new(translate("ui.deploy_order.destination_collision_title"), body)
        dialog.set_body_use_markup(False)
        dialog.add_response("edit", translate("ui.deploy_order.keep_editing"))
        dialog.add_response("discard", translate("ui.deploy_order.discard_changes_tooltip"))
        dialog.set_default_response("edit")
        dialog.set_close_response("edit")
        request_context = self._context()

        def _on_response(_dialog: Adw.AlertDialog, response: str) -> None:
            if (
                response == "discard"
                and request_context == self._context()
                and not self._is_destroyed
            ):
                self._on_discard_changes()

        dialog.connect("response", _on_response)
        dialog.present(parent)

    def _reset_orders_confirmed(self) -> None:
        """Reset all in-memory items to default middle tier and reindex."""
        if self._is_destroyed or self._binding_context != self._context():
            return
        game_domain = get_game_domain(self.current_game)
        plugin = plugin_registry.find_plugin(game_domain)
        is_sparse = True
        if plugin and plugin.deploy_order:
            is_sparse = plugin.deploy_order.uses_prefix_rename
        default_tier = DeployOrderTier.UNORDERED if is_sparse else DeployOrderTier.BODY
        for it in self._items:
            it["tier"] = default_tier

        self._reindex_items()
        self._render_rows()
        self._check_and_update_dirty_state()

    def _on_reset_order(self) -> None:
        """Prompt confirmation and reset all mods to default tier assignment."""
        request_context = self._context()
        parent_win: Any = self.get_root()
        if not parent_win and isinstance(self.window, Gtk.Widget):
            parent_win = self.window

        if hasattr(Adw, "AlertDialog") and isinstance(parent_win, Gtk.Widget):
            dialog = Adw.AlertDialog.new(
                translate("ui.deploy_order.reset_dialog_title"),
                translate("ui.deploy_order.reset_dialog_body"),
            )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            dialog.add_response("reset", translate("ui.deploy_order.reset_confirm_button"))
            dialog.set_response_appearance("reset", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def _on_response(_dlg: Any, response: str) -> None:
                if (
                    response == "reset"
                    and request_context == self._context()
                    and not self._is_destroyed
                ):
                    self._reset_orders_confirmed()

            dialog.connect("response", _on_response)
            dialog.present(parent_win)
        else:
            self._reset_orders_confirmed()

    def _on_export_order(self) -> None:
        """Export current load order to a .txt file."""
        game_domain = get_game_domain(self.current_game)
        default_filename = f"{game_domain}_load_order.txt"
        file_dialog = getattr(Gtk, "FileDialog", None)
        if file_dialog:
            fd = Gtk.FileDialog.new()
            fd.set_initial_name(default_filename)
            fd.set_title(translate("ui.deploy_order.export_dialog_title"))

            def _on_save_finish(_fd: Any, task_res: Any) -> None:
                if self._is_destroyed or get_game_domain(self.current_game) != game_domain:
                    return
                try:
                    gfile = fd.save_finish(task_res)
                    path_str = gfile.get_path() if gfile else None
                    if path_str:
                        out_path = Path(path_str)
                        if hasattr(self.manager, "export_deploy_order"):
                            self.manager.export_deploy_order(game_domain, out_path)
                        elif hasattr(self.manager, "deploy_order_service"):
                            self.manager.deploy_order_service.export_deploy_order(
                                game_domain, out_path
                            )
                        self._show_toast(translate("ui.deploy_order.exported_toast"))
                except Exception as e:
                    logger.error("Failed exporting deploy order: %s", e)
                    self._show_toast(translate("ui.deploy_order.export_failed_toast", error=str(e)))

            parent_win: Any = self.get_root() or self.window
            fd.save(parent_win, None, _on_save_finish)

    def _on_import_order(self) -> None:
        """Import load order from a .txt file."""
        game_domain = get_game_domain(self.current_game)
        file_dialog = getattr(Gtk, "FileDialog", None)
        if file_dialog:
            fd = Gtk.FileDialog.new()
            fd.set_title(translate("ui.deploy_order.import_dialog_title"))

            try:
                filters = Gio.ListStore.new(Gtk.FileFilter)
                f_txt = Gtk.FileFilter()
                f_txt.set_name("Text Files (*.txt)")
                f_txt.add_pattern("*.txt")
                filters.append(f_txt)
                f_all = Gtk.FileFilter()
                f_all.set_name("All Files")
                f_all.add_pattern("*")
                filters.append(f_all)
                fd.set_filters(filters)
                fd.set_default_filter(f_txt)
            except Exception as e:
                logger.debug("Failed configuring import FileDialog filters: %s", e)

            def _on_open_finish(_fd: Any, task_res: Any) -> None:
                if self._is_destroyed or get_game_domain(self.current_game) != game_domain:
                    return
                try:
                    gfile = fd.open_finish(task_res)
                    path_str = gfile.get_path() if gfile else None
                    if path_str:
                        in_path = Path(path_str)
                        orders: list[tuple[str, str, int, int | None]] = []
                        if hasattr(self.manager, "import_deploy_order"):
                            orders = self.manager.import_deploy_order(game_domain, in_path)
                        elif hasattr(self.manager, "deploy_order_service"):
                            orders = self.manager.deploy_order_service.import_deploy_order(
                                game_domain, in_path
                            )

                        orders_map = {mid: (t, ti, oi) for mid, t, ti, oi in orders}
                        for it in self._items:
                            mid = str(it["mod_uid"])
                            if mid in orders_map:
                                t, ti, oi = orders_map[mid]
                                it["tier"] = t
                                it["tier_index"] = ti
                                it["order_index"] = oi

                        plugin = plugin_registry.find_plugin(game_domain)
                        is_sparse = bool(plugin and plugin.deploy_order.uses_prefix_rename)

                        def _sort_key(x: dict[str, Any]) -> tuple[int, Any, str]:
                            t = x.get("tier")
                            if t == DeployOrderTier.HEAD:
                                return (0, int(x.get("order_index") or 0), str(x.get("title", "")))
                            elif t in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED):
                                if is_sparse:
                                    files = x.get("orderable_files") or []
                                    min_file = min((Path(f).name for f in files), default="")
                                    return (
                                        1,
                                        min_file if min_file else "\uffff",
                                        str(x.get("title", "")),
                                    )
                                return (1, int(x.get("order_index") or 0), str(x.get("title", "")))
                            elif t == DeployOrderTier.TAIL:
                                return (2, int(x.get("order_index") or 0), str(x.get("title", "")))
                            return (1, "\uffff", str(x.get("title", "")))

                        self._items.sort(key=_sort_key)
                        self._render_rows()
                        self._check_and_update_dirty_state()
                        self._show_toast(translate("ui.deploy_order.imported_toast"))
                except Exception as e:
                    logger.error("Failed importing deploy order: %s", e)
                    self._show_toast(translate("ui.deploy_order.import_failed_toast", error=str(e)))

            parent_win: Any = self.get_root() or self.window
            fd.open(parent_win, None, _on_open_finish)

    def _on_auto_sort(self) -> None:
        """Topologically sort BODY mods using conflict rules and dependencies."""
        if self._is_destroyed:
            return
        game_domain = get_game_domain(self.current_game)
        request_id = self._load_request_id
        request_profile = self._get_target_profile_id()
        plugin = plugin_registry.find_plugin(game_domain)
        if plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename:
            self._show_toast(translate("ui.deploy_order.auto_sort_disabled_sparse_toast"))
            return
        target_profile_id = self._get_target_profile_id()

        def _task() -> None:
            if hasattr(self.manager, "deploy_order_service"):
                self.manager.deploy_order_service.sort_body_by_conflicts(
                    game_name=game_domain,
                    profile_id=target_profile_id,
                    auto_relink=True,
                )

        def _on_success(_: Any) -> None:
            if self._is_stale_request(request_id, game_domain, request_profile):
                return
            self._show_toast(translate("ui.deploy_order.auto_sorted_toast"))
            self.load_orders()

        def _on_error(err: Exception) -> None:
            if self._is_stale_request(request_id, game_domain, request_profile):
                return
            logger.error("Failed auto-sorting deploy order: %s", err, exc_info=True)
            self._show_toast(translate("ui.deploy_order.auto_sort_failed_toast", error=err))

        run_in_background(_task, _on_success, _on_error)

    def _check_manifest_sync_state(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None,
        req_id: int | None = None,
    ) -> None:
        """Query manifest synchronization state on background thread and update banner/button."""
        request_id = req_id if req_id is not None else self._load_request_id
        game_domain = plugin.domain_name

        def _task():
            from dunamodmanager.core.services.manifest.sync_service import ManifestSyncService

            svc = ManifestSyncService(self.manager.db)
            return svc.check_sync_state(plugin, profile_id=profile_id)

        def _success(status):
            if self._is_stale_request(request_id, game_domain, profile_id):
                return
            from dunamodmanager.core.services.manifest.sync_service import ManifestSyncStatus

            if status in (ManifestSyncStatus.DESYNCED, ManifestSyncStatus.MISSING_FILE):
                self.rule_banner.set_title(translate("ui.deploy_order.manifest_desynced_banner"))
                self.rule_banner.set_button_label(translate("ui.deploy_order.sync_manifest_btn"))
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.add_css_class("suggested-action")
            elif status == ManifestSyncStatus.EXTERNAL_CHANGES:
                self.rule_banner.set_title(
                    translate("ui.deploy_order.manifest_external_changes_banner")
                )
                self.rule_banner.set_button_label(translate("ui.deploy_order.sync_manifest_btn"))
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.add_css_class("suggested-action")
            elif status == ManifestSyncStatus.CONFLICT:
                self.rule_banner.set_title(translate("ui.deploy_order.manifest_conflict_banner"))
                self.rule_banner.set_button_label(translate("ui.deploy_order.sync_manifest_btn"))
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.add_css_class("suggested-action")
            elif status == ManifestSyncStatus.UNREADABLE:
                self.rule_banner.set_title(translate("ui.deploy_order.manifest_unreadable_banner"))
                self.rule_banner.set_button_label("")
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.remove_css_class("suggested-action")
            elif status == ManifestSyncStatus.INCOMPLETE_DISCOVERY:
                self.rule_banner.set_title(
                    translate("ui.deploy_order.manifest_incomplete_discovery_banner")
                )
                self.rule_banner.set_button_label("")
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.remove_css_class("suggested-action")
            elif status == ManifestSyncStatus.UNVERIFIED:
                self.rule_banner.set_title(translate("ui.deploy_order.manifest_unverified_banner"))
                self.rule_banner.set_button_label(translate("ui.deploy_order.sync_manifest_btn"))
                self.rule_banner.set_revealed(True)
                self.sync_manifest_btn.add_css_class("suggested-action")
            else:
                self.rule_banner.set_button_label("")
                self.sync_manifest_btn.remove_css_class("suggested-action")
                if plugin.deploy_order.rule == "last_wins":
                    self.rule_banner.set_title(translate("ui.deploy_order.rule_last_wins_desc"))
                else:
                    self.rule_banner.set_title(translate("ui.deploy_order.rule_first_wins_desc"))
                self.rule_banner.set_revealed(True)

        def _error(err: Exception) -> None:
            if self._is_stale_request(request_id, game_domain, profile_id):
                return
            logger.debug("Failed checking manifest sync state: %s", err)

        run_in_background(_task, _success, _error)

    def _check_bethesda_sync_and_quotas(
        self,
        plugin: BaseGamePlugin,
        target_profile_id: str | None = None,
        req_id: int | None = None,
    ) -> None:
        """Run Bethesda validation and slot quota check to update the banner and row warnings."""
        request_id = req_id if req_id is not None else self._load_request_id
        game_domain = plugin.domain_name

        def _task() -> Any:
            from dunamodmanager.core.services.bethesda.plugins_txt_service import (
                PluginsTxtSyncService,
            )

            svc = PluginsTxtSyncService(self.manager.db)
            return svc.validate_load_order(plugin, profile_id=target_profile_id)

        def _success(report: Any) -> None:
            if self._is_stale_request(request_id, game_domain, target_profile_id):
                return
            self._bethesda_report = report
            self.rule_banner.remove_css_class("warning")
            self.rule_banner.remove_css_class("error")

            banner_text = translate(
                "ui.deploy_order.bethesda_quota_banner",
                full=report.full_plugin_count,
                full_limit=report.full_plugin_limit,
                light=report.light_plugin_count,
                light_limit=report.light_plugin_limit,
            )

            if (
                report.is_over_full_limit
                or report.is_over_light_limit
                or report.is_over_medium_limit
            ):
                self.rule_banner.add_css_class("error")
                err_text = translate(
                    "ui.deploy_order.bethesda_quota_error",
                    full=report.full_plugin_count,
                    full_limit=report.full_plugin_limit,
                    light=report.light_plugin_count,
                    light_limit=report.light_plugin_limit,
                )
                self.rule_banner.set_title(err_text)
            elif report.missing_masters:
                self.rule_banner.add_css_class("error")
                msg = translate(
                    "ui.deploy_order.bethesda_missing_masters",
                    count=len(report.missing_masters),
                )
                self.rule_banner.set_title(f"{banner_text} • {msg}")
            elif report.disabled_masters:
                self.rule_banner.add_css_class("error")
                msg = translate(
                    "ui.deploy_order.bethesda_disabled_masters",
                    count=len(report.disabled_masters),
                )
                self.rule_banner.set_title(f"{banner_text} • {msg}")
            elif report.out_of_order_masters:
                self.rule_banner.add_css_class("error")
                msg = translate(
                    "ui.deploy_order.bethesda_out_of_order_masters",
                    count=len(report.out_of_order_masters),
                )
                self.rule_banner.set_title(f"{banner_text} • {msg}")
            elif report.cycles:
                self.rule_banner.add_css_class("error")
                msg = translate(
                    "ui.deploy_order.bethesda_cycles_error",
                    count=len(report.cycles),
                )
                self.rule_banner.set_title(f"{banner_text} • {msg}")
            elif report.malformed_headers:
                self.rule_banner.add_css_class("error")
                msg = translate(
                    "ui.deploy_order.bethesda_malformed_headers",
                    count=len(report.malformed_headers),
                )
                self.rule_banner.set_title(f"{banner_text} • {msg}")
            elif report.full_plugin_count >= 240:
                self.rule_banner.add_css_class("warning")
                limit_msg = translate("ui.deploy_order.bethesda_approaching_limit")
                self.rule_banner.set_title(f"{banner_text} ({limit_msg})")
            else:
                self.rule_banner.set_title(banner_text)

            self.rule_banner.set_revealed(True)
            # Re-render rows to reflect warning badges
            self._render_rows()

        def _error(err: Exception) -> None:
            if self._is_stale_request(request_id, game_domain, target_profile_id):
                return
            logger.debug("Failed validating Bethesda load order quotas: %s", err)

        run_in_background(_task, _success, _error)

    def _on_sync_manifest(self) -> None:
        """Synchronize active load order to the on-disk manifest file or plugins.txt."""
        game_domain = get_game_domain(self.current_game)
        plugin = plugin_registry.find_plugin(game_domain)
        if not plugin:
            return

        target_prof = self._get_target_profile_id()

        if getattr(plugin.deploy_order, "is_bethesda_strategy", False):
            request_id = self._load_request_id

            def _bethesda_task() -> tuple[str, Any]:
                from dunamodmanager.core.services.bethesda.plugins_txt_service import (
                    PluginsTxtSyncService,
                )

                svc = PluginsTxtSyncService(self.manager.db)
                if not getattr(self, "_is_dirty", False) and svc.check_external_modification(
                    plugin, target_prof
                ):
                    imported_count = svc.import_from_plugins_txt(plugin, target_prof)
                    return ("imported", imported_count)
                report = svc.sync_plugins_txt(plugin, profile_id=target_prof)
                return ("synced", report)

            def _bethesda_success(res: tuple[str, Any]) -> None:
                if self._is_stale_request(request_id, game_domain, target_prof):
                    return
                action, _ = res
                if action == "imported":
                    self._show_toast(translate("ui.deploy_order.imported_toast"))
                    self.load_orders()
                else:
                    self._show_toast(translate("ui.deploy_order.sync_plugins_txt_success"))
                    self._check_bethesda_sync_and_quotas(plugin, target_prof)

            def _bethesda_error(err: Exception) -> None:
                if self._is_stale_request(request_id, game_domain, target_prof):
                    return
                logger.error("Failed synchronizing plugins.txt: %s", err)
                from dunamodmanager.core.services.bethesda.models import LoadOrderValidationError

                if isinstance(err, LoadOrderValidationError):
                    self._show_toast(translate("ui.deploy_order.bethesda_sync_validation_error"))
                    self._bethesda_report = err.report
                    self._render_rows()
                else:
                    self._show_toast(
                        translate("ui.deploy_order.manifest_sync_failed_toast", error=str(err))
                    )

            run_in_background(_bethesda_task, _bethesda_success, _bethesda_error)
            return

        if not getattr(plugin.deploy_order, "is_manifest_strategy", False):
            return

        request_id = self._load_request_id

        def _task() -> tuple[str, Any]:
            from dunamodmanager.core.services.manifest.sync_service import (
                ManifestSyncService,
                ManifestSyncStatus,
            )

            svc = ManifestSyncService(self.manager.db)
            if not getattr(self, "_is_dirty", False):
                report = svc.inspect_sync_state(plugin, profile_id=target_prof)
                if report.status == ManifestSyncStatus.UNREADABLE:
                    return ("unreadable", report)
                if report.status == ManifestSyncStatus.INCOMPLETE_DISCOVERY:
                    return ("incomplete", report)
                if report.status in (
                    ManifestSyncStatus.EXTERNAL_CHANGES,
                    ManifestSyncStatus.CONFLICT,
                ):
                    import_res = svc.import_from_manifest(plugin, target_prof, return_result=True)
                    return ("imported", import_res)
            res = svc.sync_manifest(
                plugin,
                profile_id=target_prof,
                raise_on_error=True,
                return_result=True,
            )
            return ("synced", res)

        def _success(result: Any) -> None:
            if self._is_stale_request(request_id, game_domain, target_prof):
                return
            from dunamodmanager.core.services.manifest.sync_service import (
                ManifestImportStatus,
                ManifestSyncStatus,
            )

            if isinstance(result, tuple):
                action, val = result
                if action == "unreadable":
                    reason = getattr(val, "reason", None) or str(val)
                    self._show_toast(
                        translate("ui.deploy_order.manifest_unreadable_toast", error=reason)
                    )
                    self._check_manifest_sync_state(plugin, target_prof)
                    return
                if action == "incomplete":
                    reason = getattr(val, "reason", None) or str(val)
                    self._show_toast(
                        translate("ui.deploy_order.manifest_incomplete_toast", error=reason)
                    )
                    self._check_manifest_sync_state(plugin, target_prof)
                    return
                if action == "imported":
                    if bool(val):
                        self._show_toast(translate("ui.deploy_order.imported_toast"))
                        self.load_orders()
                    else:
                        imp_status = getattr(val, "status", None)
                        reason = getattr(val, "reason", None) or ""
                        if imp_status == ManifestImportStatus.EMPTY:
                            toast = translate("ui.deploy_order.import_empty_toast")
                        elif imp_status == ManifestImportStatus.UNREADABLE:
                            toast = translate(
                                "ui.deploy_order.import_unreadable_toast", error=reason
                            )
                        elif imp_status == ManifestImportStatus.NO_MATCHES:
                            toast = translate("ui.deploy_order.import_no_matches_toast")
                        elif imp_status == ManifestImportStatus.NO_CHANGES:
                            toast = translate("ui.deploy_order.import_no_changes_toast")
                        elif imp_status == ManifestImportStatus.STALE_TARGET:
                            toast = translate("ui.deploy_order.import_stale_toast")
                        elif imp_status == ManifestImportStatus.UNREPRESENTABLE:
                            toast = translate("ui.deploy_order.import_unrepresentable_toast")
                        else:
                            toast = translate("ui.deploy_order.import_failed_toast", error=reason)
                        self._show_toast(toast)
                        self._check_manifest_sync_state(plugin, target_prof)
                    return
                ok = bool(val)
                if not ok:
                    sync_status = getattr(val, "status", None)
                    reason = getattr(val, "declined_reason", None) or ""
                    if sync_status == ManifestSyncStatus.UNVERIFIED:
                        toast = translate("ui.deploy_order.manifest_unverified_toast", error=reason)
                    elif sync_status == ManifestSyncStatus.INCOMPLETE_DISCOVERY:
                        toast = translate("ui.deploy_order.manifest_incomplete_toast", error=reason)
                    else:
                        toast = translate(
                            "ui.deploy_order.manifest_sync_failed_toast", error=reason
                        )
                    self._show_toast(toast)
                    self._check_manifest_sync_state(plugin, target_prof)
                    return
            else:
                ok = bool(result)
            if ok:
                self._show_toast(translate("ui.deploy_order.manifest_synced_success"))
                self._check_manifest_sync_state(plugin, target_prof)

        def _error(err: Exception) -> None:
            if self._is_stale_request(request_id, game_domain, target_prof):
                return
            logger.error("Failed synchronizing manifest: %s", err)
            self._show_toast(
                translate("ui.deploy_order.manifest_sync_failed_toast", error=str(err))
            )

        run_in_background(_task, _success, _error)

    def _on_relink_all(self) -> None:
        """Relink all deploy order symlinks in deployment directory."""
        if self._is_destroyed:
            return
        game_domain = get_game_domain(self.current_game)
        request_id = self._load_request_id
        request_profile = self._get_target_profile_id()
        total_items = len(self._items)

        task_id = "deploy_order_relink"
        self._start_task_progress(
            task_id, translate("ui.deploy_order.relinking_progress"), total=total_items
        )

        def _task() -> None:
            def _progress(current: int, total: int, item_name: str) -> None:
                self._update_task_progress(task_id, current, total, item_name)

            if hasattr(self.manager, "relink_all_deploy_orders"):
                self.manager.relink_all_deploy_orders(game_domain, progress_callback=_progress)
            elif hasattr(self.manager, "deploy_order_service"):
                self.manager.deploy_order_service.relink_all_orders(
                    game_domain, progress_callback=_progress
                )

        def _on_success(_: Any) -> None:
            self._finish_task_progress(
                task_id, translate("ui.deploy_order.relinked_toast"), success=True
            )
            if self._is_stale_request(request_id, game_domain, request_profile):
                return
            self._show_toast(translate("ui.deploy_order.relinked_toast"))

        def _on_error(err: Exception) -> None:
            self._finish_task_progress(task_id, translate("ui.common.error"), success=False)
            if self._is_stale_request(request_id, game_domain, request_profile):
                return
            logger.error("Failed relinking all deploy orders: %s", err)
            self._show_toast(
                translate("ui.deploy_order.manifest_sync_failed_toast", error=str(err))
            )

        run_in_background(_task, _on_success, _on_error)

    def _start_task_progress(self, task_id: str, title: str, total: int = 0) -> None:
        """Start a named task on the window's batch progress widget."""

        def _apply() -> bool:
            if hasattr(self.window, "start_batch_task"):
                self.window.start_batch_task(task_id, title, total)
            elif hasattr(self.window, "start_batch_progress"):
                self.window.start_batch_progress(title, total)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def _update_task_progress(
        self, task_id: str, current: int, total: int, item_name: str = ""
    ) -> None:
        """Update a named task on the window's batch progress widget with rate-limiting."""
        now = time.monotonic()
        if (
            total > 0
            and current < total
            and (now - getattr(self, "_last_progress_time", 0.0)) < 0.05
        ):
            return
        self._last_progress_time = now

        def _apply() -> bool:
            if hasattr(self.window, "update_batch_task"):
                self.window.update_batch_task(task_id, current, total, item_name)
            elif hasattr(self.window, "update_batch_progress"):
                self.window.update_batch_progress(current, total, item_name)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def _finish_task_progress(
        self, task_id: str, summary: str = "Complete", success: bool = True
    ) -> None:
        """Finish a named task on the window's batch progress widget."""

        def _apply() -> bool:
            if hasattr(self.window, "finish_batch_task"):
                self.window.finish_batch_task(task_id, summary, success)
            elif hasattr(self.window, "finish_batch_progress"):
                self.window.finish_batch_progress(summary)
            return GLib.SOURCE_REMOVE

        GLib.idle_add(_apply)

    def _on_jump_to_mod(self, mod_uid: str) -> None:
        """Select target mod in library and switch to main list view."""
        if hasattr(self.window, "select_mod_by_id"):
            try:
                self.window.select_mod_by_id(mod_uid)
            except Exception as e:
                logger.error("Failed selecting mod %s in library: %s", mod_uid, e)

    def _show_toast(self, message: str) -> None:
        """Display toast notification on parent window toast overlay."""
        if hasattr(self.window, "toast_overlay") and self.window.toast_overlay:
            self.window.toast_overlay.add_toast(make_plain_toast(message))
