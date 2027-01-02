"""Full-page view for inspecting, downloading, and resolving mod dependencies."""

from __future__ import annotations

import logging
from collections.abc import Hashable
from dataclasses import dataclass
from typing import Any, Callable, Sequence

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, GObject, Gtk

from dunamodmanager.core.events import (
    DependenciesUpdated,
    GameSelected,
    ModStatusChanged,
    ProfileActivated,
    event_bus,
)
from dunamodmanager.core.i18n import translate, translate_markup, translate_plural
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.dependency.requirement_checker import AffectedMod
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components import MetricCard, SearchPickerDialog
from dunamodmanager.gui.constants import LOADING_INDICATOR_DELAY_MS
from dunamodmanager.gui.utils.async_helpers import DebounceTimer, run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_toast,
    safe_markup_escape,
    sanitize_display_text,
)
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)


class AnalyzerSection(Gtk.Box):
    """
    A collapsible section header in the overview's shared scrolling list.
    """

    def __init__(
        self,
        title: str,
        description: str = "",
        on_toggle: Callable[[bool], None] | None = None,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.set_hexpand(True)
        self._expanded: bool = True
        self._on_toggle = on_toggle

        # Header row with title/description on left, and collapsible toggle chevron button on right
        header_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        header_row.set_margin_bottom(2)
        header_row.set_hexpand(True)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        text_box.set_hexpand(True)
        self.title_label = Gtk.Label(label=title, xalign=0.0)
        self.title_label.add_css_class("heading")
        text_box.append(self.title_label)

        if description:
            self.desc_label = Gtk.Label(label=description, xalign=0.0)
            self.desc_label.add_css_class("caption")
            self.desc_label.add_css_class("dim-label")
            self.desc_label.set_wrap(True)
            text_box.append(self.desc_label)
        else:
            self.desc_label = None

        header_row.append(text_box)

        self.toggle_btn = icons.create_symbolic_button(
            icons.CHEVRON_UP,
            css_classes=["flat", "circular"],
            tooltip_text=translate("ui.dependency_analyzer.collapse_section"),
        )
        self.toggle_btn.set_valign(Gtk.Align.CENTER)
        # GTK represents this optional boolean as a gint in update_state().
        self.toggle_btn.update_state([Gtk.AccessibleState.EXPANDED], [1])
        self._toggle_handler_id = self.toggle_btn.connect(
            "clicked", lambda _: self.toggle_expanded()
        )
        header_row.append(self.toggle_btn)

        self.append(header_row)

    def cleanup(self) -> None:
        """Disconnect signal handlers and callbacks before disposal."""
        if self._toggle_handler_id and self.toggle_btn.handler_is_connected(
            self._toggle_handler_id
        ):
            self.toggle_btn.disconnect(self._toggle_handler_id)
        self._toggle_handler_id = 0
        self._on_toggle = None

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded == expanded:
            return
        self._expanded = expanded
        icon_name = icons.CHEVRON_UP if expanded else icons.CHEVRON_DOWN
        self.toggle_btn.set_child(icons.create_symbolic_icon(icon_name))
        tooltip = (
            translate("ui.dependency_analyzer.collapse_section")
            if expanded
            else translate("ui.dependency_analyzer.expand_section")
        )
        self.toggle_btn.set_tooltip_text(tooltip)
        self.toggle_btn.update_state([Gtk.AccessibleState.EXPANDED], [int(expanded)])
        if self._on_toggle:
            self._on_toggle(expanded)

    def toggle_expanded(self) -> None:
        self.set_expanded(not self._expanded)


@dataclass(frozen=True, slots=True)
class _RowSpec:
    slot_idx: int
    section: str
    key: tuple[Any, ...]
    tokens: str
    accessible_label: str
    factory: Callable[[], Adw.ActionRow]


class AnalyzerListItem(GObject.Object):
    """Logical row with a lazily materialized action widget."""

    def __init__(self, spec: _RowSpec | None = None, widget: Gtk.Widget | None = None) -> None:
        super().__init__()
        self.spec = spec
        self.widget = widget
        self.cell: Gtk.ListBox | None = None
        self.height = 64


def _item_row_key(game_id: str, kind: str, item: dict[str, Any]) -> tuple[Any, ...]:
    req_by = item.get("required_by") or ()
    parents = tuple((p.get("mod_uid"), p.get("title")) for p in req_by)
    return (
        game_id,
        kind,
        item.get("req_mod_uid"),
        item.get("provider_mod_id"),
        item.get("replacement_mod_uid"),
        item.get("req_mod_name"),
        bool(item.get("is_optional")),
        bool(item.get("is_downloaded")),
        item.get("notes"),
        item.get("url"),
        parents,
    )


def _conflict_row_key(game_id: str, conflict: dict[str, Any]) -> tuple[Any, ...]:
    return (
        game_id,
        "conflicts",
        conflict.get("type"),
        conflict.get("title"),
        conflict.get("description"),
        tuple(conflict.get("cycle_ids") or ()),
    )


def _alias_row_key(game_id: str, alias: dict[str, Any]) -> tuple[Any, ...]:
    return (
        game_id,
        "alias",
        alias.get("source_mod_uid"),
        alias.get("target_mod_uid"),
        alias.get("source_provider_mod_id"),
        alias.get("target_provider_mod_id"),
        alias.get("source_mod_name"),
        alias.get("target_mod_name"),
        bool(alias.get("is_global", True)),
        alias.get("scoped_mod_uid"),
        alias.get("notes"),
    )


def _ignored_row_key(game_id: str, ignored: dict[str, Any]) -> tuple[Any, ...]:
    return (
        game_id,
        "ignored",
        ignored.get("req_mod_uid"),
        ignored.get("provider_mod_id"),
        ignored.get("req_mod_name"),
        ignored.get("is_altogether"),
        ignored.get("total_dependents"),
        tuple(p["title"] for p in ignored.get("ignored_parents", [])),
    )


def _lcs_match_indices(
    old_keys: Sequence[Hashable], new_keys: Sequence[Hashable]
) -> list[tuple[int, int]]:
    """Return maximally long, order-preserving (old_idx, new_idx) pairs for identical row keys."""
    from dunamodmanager.gui.utils.lcs import lcs_match_keys

    return lcs_match_keys(old_keys, new_keys)


class DependencyAnalyzerPane(Gtk.Box):
    """Full-page view for analyzing, downloading, and resolving mod dependencies and conflicts."""

    MATERIALIZE_CHUNK = 4

    def __init__(self, window: Any, manager: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window: Any = window
        self.manager: Any = manager
        current_game = getattr(window, "current_game", None)
        if not current_game:
            try:
                from dunamodmanager.core.config import config

                current_game = config.get_active_game_id() or ""
            except Exception as e:
                logger.debug("Failed resolving active game id from config: %s", e)
                current_game = ""
        self.current_game: str = current_game or ""
        self.game_domain: str = get_game_domain(self.current_game) if self.current_game else ""

        self._unsub_callbacks: list[Callable[[], None]] = []
        self._data: dict[str, Any] | None = None
        self._rendered_data: dict[str, Any] | None = None
        self._rendered_signature: tuple[Any, ...] | None = None
        self._current_filter: str = "all"
        self._search_text: str = ""
        self._show_all_optional: bool = False
        self._needs_game_refresh: bool = False
        self._card_filters: dict[str, MetricCard] = {}
        self._card_buttons: dict[str, Gtk.ToggleButton] = {}
        self.row_model = Gio.ListStore.new(AnalyzerListItem)
        self.visible_model = Gio.ListStore.new(AnalyzerListItem)
        self._bound_records: dict[Gtk.ListItem, AnalyzerListItem] = {}
        self._retired_records: set[AnalyzerListItem] = set()
        self._release_source = 0
        self._materialize_source = 0
        self._materialize_generation = 0
        self._viewport_dirty = True
        self._viewport_clock = None
        self._viewport_handler = 0
        self._refresh_focus: Gtk.Widget | None = None
        self._opt_toggle_btn: Gtk.Button | None = None
        self._override_actions: list[tuple[Gio.SimpleAction, int]] = []
        self._refresh_request_id: int = 0
        self._active_mutations: int = 0
        self._destroyed = False
        self._loading = False
        self._filter_buttons: dict[str, Any] = {}
        self._search_debounce = DebounceTimer(150)
        self._refresh_debounce = DebounceTimer(250)
        self._loading_delay = DebounceTimer(LOADING_INDICATOR_DELAY_MS)

        self.set_hexpand(True)
        self.set_vexpand(True)

        self._build_ui()
        self._connect_signals()

    def _build_ui(self) -> None:
        self.toast_overlay = Adw.ToastOverlay()
        self.toast_overlay.set_hexpand(True)
        self.toast_overlay.set_vexpand(True)
        self.append(self.toast_overlay)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        main_box.set_hexpand(True)
        main_box.set_vexpand(True)
        self.toast_overlay.set_child(main_box)

        self.header_bar = Adw.HeaderBar()
        self.header_bar.set_show_start_title_buttons(False)
        self.header_bar.set_show_end_title_buttons(True)

        self.title_widget = Adw.WindowTitle(
            title=translate("ui.dependency_analyzer.title"),
            subtitle="",
        )
        self.header_bar.set_title_widget(self.title_widget)

        self.refresh_btn = icons.create_symbolic_button(
            icons.REFRESH,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.dependency_analyzer.refresh_tooltip"),
        )
        self.refresh_btn.connect("clicked", lambda _: self.refresh_data())
        self.header_bar.pack_start(self.refresh_btn)

        self.btn_enable_all = icons.create_symbolic_button(
            icons.APPLY,
            css_classes=["suggested-action", "header-icon-btn"],
            tooltip_text=translate("ui.dependency_analyzer.enable_all_tooltip"),
        )
        self.btn_enable_all.remove_css_class("flat")
        self.btn_enable_all.set_visible(False)
        self.btn_enable_all.connect("clicked", lambda _: self._on_enable_all_clicked())
        self.header_bar.pack_start(self.btn_enable_all)

        self.btn_graph = icons.create_symbolic_button(
            icons.DEPENDENCY_GRAPH,
            css_classes=["header-icon-btn"],
            tooltip_text=translate("ui.dependency_analyzer.open_graph_tooltip"),
        )
        self.btn_graph.connect("clicked", lambda _: self._on_open_dep_graph())
        self.header_bar.pack_end(self.btn_graph)
        self._build_override_menu()

        main_box.append(self.header_bar)

        # ── 2. Top Metric Cards (2-Column Grid as Clickable Filters) ───────────
        cards_grid = Gtk.Grid()
        cards_grid.set_column_spacing(8)
        cards_grid.set_row_spacing(8)
        cards_grid.set_margin_start(16)
        cards_grid.set_margin_end(16)
        cards_grid.set_margin_top(8)
        cards_grid.set_margin_bottom(6)
        cards_grid.set_hexpand(True)

        self.card_missing_required = MetricCard(
            title=translate("ui.dependency_analyzer.cards.missing_required"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.missing_required_sub"),
            icon_name=icons.MISSING_REQUIRED,
        )
        self.card_missing_required.add_css_class("card-metric-required")
        self.card_missing_required.add_css_class("metric-card-clickable")

        self.card_downloaded = MetricCard(
            title=translate("ui.dependency_analyzer.cards.downloaded_disabled"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.downloaded_disabled_sub"),
            icon_name=icons.STAGED,
        )
        self.card_downloaded.add_css_class("card-metric-downloaded")
        self.card_downloaded.add_css_class("metric-card-clickable")

        self.card_missing_optional = MetricCard(
            title=translate("ui.dependency_analyzer.cards.missing_optional"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.missing_optional_sub"),
            icon_name=icons.OPTIONAL_DEPENDENCY,
        )
        self.card_missing_optional.add_css_class("card-metric-optional")
        self.card_missing_optional.add_css_class("metric-card-clickable")

        self.card_affected = MetricCard(
            title=translate("ui.dependency_analyzer.cards.affected_mods"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.affected_mods_sub"),
            icon_name=icons.AFFECTED_MODS,
        )
        self.card_affected.add_css_class("card-metric-affected")
        self.card_affected.add_css_class("metric-card-clickable")

        self.card_conflicts = MetricCard(
            title=translate("ui.dependency_analyzer.cards.conflicts"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.conflicts_sub"),
            icon_name=icons.CLASH,
        )
        self.card_conflicts.add_css_class("card-metric-conflicts")
        self.card_conflicts.add_css_class("metric-card-clickable")

        self.card_overrides = MetricCard(
            title=translate("ui.dependency_analyzer.cards.overrides"),
            value=0,
            subtitle=translate("ui.dependency_analyzer.cards.overrides_sub"),
            icon_name=icons.DEPENDENCY_ALIAS,
        )
        self.card_overrides.add_css_class("card-metric-overrides")
        self.card_overrides.add_css_class("metric-card-clickable")

        self._card_filters = {
            "required": self.card_missing_required,
            "downloaded": self.card_downloaded,
            "optional": self.card_missing_optional,
            "affected": self.card_affected,
            "conflicts": self.card_conflicts,
            "overrides": self.card_overrides,
        }

        for index, (key, card) in enumerate(self._card_filters.items()):
            card.set_hexpand(True)
            button = Gtk.ToggleButton(child=card, has_frame=False, hexpand=True)
            button.add_css_class("metric-card-button")
            button.update_property(
                [Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                [card.title_label.get_text(), card.subtitle_label.get_text()],
            )
            button.connect("clicked", lambda _button, f_key=key: self._on_card_clicked(f_key))
            self._card_buttons[key] = button
            cards_grid.attach(button, index % 2, index // 2, 1, 1)

        main_box.append(cards_grid)

        search_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        search_box.set_margin_start(16)
        search_box.set_margin_end(16)
        search_box.set_margin_top(4)
        search_box.set_margin_bottom(8)
        search_box.set_hexpand(True)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            translate("ui.dependency_analyzer.search_placeholder")
        )
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("search-changed", self._on_search_changed)
        search_box.append(self.search_entry)
        main_box.append(search_box)

        self.stack = Gtk.Stack()
        self.stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self.stack.set_hexpand(True)
        self.stack.set_vexpand(True)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_hexpand(True)
        self.scrolled.set_vexpand(True)
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_margin_start(16)
        self.scrolled.set_margin_end(16)
        self.scrolled.set_margin_bottom(16)

        self.group_missing_required = AnalyzerSection(
            title=translate("ui.dependency_analyzer.group_missing_required_title"),
            description=translate("ui.dependency_analyzer.group_missing_required_desc"),
        )

        self.group_downloaded = AnalyzerSection(
            title=translate("ui.dependency_analyzer.group_downloaded_title"),
            description=translate("ui.dependency_analyzer.group_downloaded_desc"),
        )

        self.group_missing_optional = AnalyzerSection(
            title=translate("ui.dependency_analyzer.group_missing_optional_title"),
            description=translate("ui.dependency_analyzer.group_missing_optional_desc"),
        )

        self.group_affected = AnalyzerSection(
            title=translate("ui.dependency_analyzer.cards.affected_mods"),
        )

        self.group_conflicts = AnalyzerSection(
            title=translate("ui.dependency_analyzer.group_conflicts_title"),
            description=translate("ui.dependency_analyzer.group_conflicts_desc"),
        )

        self.group_overrides = AnalyzerSection(
            title=translate("ui.dependency_analyzer.group_overrides_title"),
            description=translate("ui.dependency_analyzer.group_overrides_desc"),
        )
        self.group_overrides.set_expanded(False)
        self._section_records = {
            key: AnalyzerListItem(widget=group) for key, group in self._sections_by_key().items()
        }
        for group in self._sections_by_key().values():
            group._on_toggle = lambda _expanded: self._apply_filter_and_search()
        self._optional_record: AnalyzerListItem | None = None
        factory = Gtk.SignalListItemFactory()
        factory.connect("bind", self._bind_list_item)
        factory.connect("unbind", self._unbind_list_item)
        factory.connect("teardown", self._teardown_list_item)
        self.row_list = Gtk.ListView.new(Gtk.NoSelection.new(self.visible_model), factory)
        self.row_list.set_single_click_activate(False)
        self.row_list.add_css_class("boxed-list")
        self.row_list.connect("map", self._on_list_map)
        self.row_list.connect("unmap", self._on_list_unmap)
        self._vadj = self.scrolled.get_vadjustment()
        self._vadj_handlers = [
            self._vadj.connect(signal, self._queue_viewport)
            for signal in ("value-changed", "changed")
        ]
        self.scrolled.set_child(self.row_list)

        def _make_btn_child(icon_name: str, label_text: str) -> Gtk.Box:
            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            box.append(icons.create_symbolic_icon(icon_name))
            box.append(Gtk.Label(label=label_text))
            return box

        self.empty_status = Adw.StatusPage()
        self.empty_status.set_icon_name(icons.HEALTHY)
        self.empty_status.set_title(translate("ui.dependency_analyzer.empty_title"))
        self.empty_status.set_description(
            translate_markup("ui.dependency_analyzer.empty_desc", game=self.current_game or "")
        )

        empty_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        empty_actions.set_halign(Gtk.Align.CENTER)

        empty_refresh_btn = Gtk.Button()
        empty_refresh_btn.add_css_class("suggested-action")
        empty_refresh_btn.set_child(
            _make_btn_child(icons.REFRESH, translate("ui.dependency_analyzer.empty_refresh_btn"))
        )
        empty_refresh_btn.connect("clicked", lambda _: self.refresh_data())
        empty_actions.append(empty_refresh_btn)

        empty_graph_btn = Gtk.Button()
        empty_graph_btn.set_child(
            _make_btn_child(
                icons.DEPENDENCY_GRAPH, translate("ui.dependency_analyzer.empty_graph_btn")
            )
        )
        empty_graph_btn.connect("clicked", lambda _: self._on_open_dep_graph())
        empty_actions.append(empty_graph_btn)

        empty_library_btn = Gtk.Button()
        empty_library_btn.set_child(
            _make_btn_child(icons.LIBRARY, translate("ui.dependency_analyzer.empty_library_btn"))
        )
        empty_library_btn.connect("clicked", lambda _: self._on_go_to_library())
        empty_actions.append(empty_library_btn)

        self.empty_status.set_child(empty_actions)

        self.empty_search_status = Adw.StatusPage()
        self.empty_search_status.set_icon_name(icons.SEARCH)
        self.empty_search_status.set_title(translate("ui.dependency_analyzer.empty_search_title"))
        self.empty_search_status.set_description(
            translate("ui.dependency_analyzer.empty_search_desc")
        )
        reset_btn = Gtk.Button()
        reset_btn.set_halign(Gtk.Align.CENTER)
        reset_btn.set_child(
            _make_btn_child(
                icons.RESET_FILTER, translate("ui.dependency_analyzer.reset_filter_btn")
            )
        )
        reset_btn.connect("clicked", lambda _: self._reset_search_and_filter())
        self.empty_search_status.set_child(reset_btn)

        self.loading_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12, valign=Gtk.Align.CENTER
        )
        self.loading_spinner = Gtk.Spinner()
        self.loading_spinner.set_size_request(48, 48)
        self.loading_box.append(self.loading_spinner)
        self.loading_lbl = Gtk.Label(label=translate("ui.dependency_analyzer.refresh_tooltip"))
        self.loading_lbl.add_css_class("dim-label")
        self.loading_box.append(self.loading_lbl)

        self.stack.add_named(self.scrolled, "content")
        self.stack.add_named(self.empty_status, "empty")
        self.stack.add_named(self.empty_search_status, "empty_search")
        self.stack.add_named(Gtk.Box(), "pending")
        self.stack.add_named(self.loading_box, "loading")
        main_box.append(self.stack)

    def _build_override_menu(self) -> None:
        label = translate("ui.dependency_analyzer.add_override_tooltip")
        self.override_menu = Gtk.MenuButton(icon_name=icons.ADD, tooltip_text=label)
        self.override_menu.add_css_class("header-icon-btn")
        self.override_menu.update_property([Gtk.AccessibleProperty.LABEL], [label])
        menu = Gio.Menu()
        actions = Gio.SimpleActionGroup()
        for name, title, callback in (
            (
                "replacement",
                translate("ui.dependency_analyzer.dependency_alias.add_title"),
                self._open_alias_dialog,
            ),
            (
                "ignored",
                translate("ui.dependency_analyzer.add_ignored_dependency.window_title"),
                self._open_add_ignored_dialog,
            ),
        ):
            menu.append(title, f"overrides.{name}")
            action = Gio.SimpleAction.new(name, None)
            hid = action.connect("activate", lambda *_args, open_dialog=callback: open_dialog())
            self._override_actions.append((action, hid))
            actions.add_action(action)
        self.override_menu.insert_action_group("overrides", actions)
        self.override_menu.set_menu_model(menu)
        self.override_menu.set_sensitive(bool(self.current_game and self.manager))
        self.header_bar.pack_end(self.override_menu)

    def _connect_signals(self) -> None:
        def _on_status_change(_event: ModStatusChanged) -> None:
            if self._destroyed:
                return
            if (
                hasattr(self.window, "stack")
                and self.window.stack
                and self.window.stack.get_visible_child_name() != "dependency_analyzer"
            ):
                self._needs_game_refresh = True
                return
            self._refresh_debounce.debounce(self.refresh_data)

        def _on_profile(event: ProfileActivated) -> None:
            if self._destroyed or (
                event.game_id and event.game_id not in (self.current_game, self.game_domain)
            ):
                return
            self._invalidate_refresh()
            self._data = None
            self._rendered_data = None
            self._rendered_signature = None
            self._loading = True
            self._update_metrics({})
            self.stack.set_visible_child_name("pending")
            if (
                hasattr(self.window, "stack")
                and self.window.stack
                and self.window.stack.get_visible_child_name() != "dependency_analyzer"
            ):
                self._needs_game_refresh = True
                return
            self._refresh_debounce.debounce(self.refresh_data)

        def _on_game(_event: GameSelected) -> None:
            if self._destroyed:
                return
            self._invalidate_refresh()
            self._rendered_data = None
            self._rendered_signature = None
            if (
                hasattr(self.window, "stack")
                and self.window.stack
                and self.window.stack.get_visible_child_name() != "dependency_analyzer"
            ):
                self.current_game = _event.game_id
                self.game_domain = get_game_domain(_event.game_id)
                self._clear_stale_data()
                self._needs_game_refresh = True
                return
            self.on_game_changed(_event.game_id)

        def _on_deps_updated(event: DependenciesUpdated) -> None:
            if self._destroyed:
                return
            if (
                event.game_id
                and self.current_game
                and event.game_id != self.current_game
                and event.game_id != self.game_domain
            ):
                return
            if (
                hasattr(self.window, "stack")
                and self.window.stack
                and self.window.stack.get_visible_child_name() != "dependency_analyzer"
            ):
                self._needs_game_refresh = True
                return
            self._refresh_debounce.debounce(self.refresh_data)

        self._unsub_callbacks.append(
            event_bus.subscribe(ModStatusChanged, _on_status_change, dispatch_to_ui=True)
        )
        self._unsub_callbacks.append(
            event_bus.subscribe(ProfileActivated, _on_profile, dispatch_to_ui=True)
        )
        self._unsub_callbacks.append(
            event_bus.subscribe(GameSelected, _on_game, dispatch_to_ui=True)
        )
        self._unsub_callbacks.append(
            event_bus.subscribe(DependenciesUpdated, _on_deps_updated, dispatch_to_ui=True)
        )
        self.connect("destroy", self._on_destroy)

    @staticmethod
    def _dispose_detached_widget(widget: Gtk.Widget | None) -> None:
        if widget is not None and widget.get_parent() is None:
            dispose_detached_subtree(widget)

    def _release_record_widget(self, record: AnalyzerListItem) -> None:
        widget = record.widget
        if widget is None:
            return
        record.widget = None
        parent = widget.get_parent()
        if parent is not None and hasattr(parent, "remove"):
            parent.remove(widget)
        self._dispose_detached_widget(widget)

    def _clear_stale_data(self) -> None:
        """Release cached analysis payloads and list models when switching games while hidden."""
        self._refresh_debounce.cancel()
        self._invalidate_refresh()
        self._loading = False
        self._data = None
        self._rendered_data = None
        self._rendered_signature = None
        if self._release_source:
            GLib.source_remove(self._release_source)
            self._release_source = 0
        for record in list(self._retired_records):
            self._release_record_widget(record)
        self._retired_records.clear()
        self.visible_model.remove_all()
        for record in list(self.row_model):
            self._release_record_widget(record)
            record.cell = None
        self.row_model.remove_all()
        self._remove_opt_toggle_btn()
        self._update_metrics({})
        self.stack.set_visible_child_name("pending")

    def _on_destroy(self, *_args: object) -> None:
        self._destroyed = True
        self._invalidate_refresh()
        self._data = None
        self._rendered_data = None
        self._rendered_signature = None
        self._refresh_debounce.cancel()
        self._search_debounce.cancel()
        self._on_list_unmap()
        for handler in self._vadj_handlers:
            self._vadj.disconnect(handler)
        self._vadj_handlers.clear()
        self.override_menu.insert_action_group("overrides", None)
        for action, hid in self._override_actions:
            if hid and action.handler_is_connected(hid):
                action.disconnect(hid)
        self._override_actions.clear()
        self.row_list.set_model(None)
        self.row_list.set_factory(None)
        self._bound_records.clear()
        if self._release_source:
            GLib.source_remove(self._release_source)
            self._release_source = 0
        self._release_unbound()
        self.visible_model.remove_all()
        for record in list(self.row_model):
            self._release_record_widget(record)
            record.cell = None
        self.row_model.remove_all()
        self._remove_opt_toggle_btn()
        for group in self._sections_by_key().values():
            group.cleanup()
            self._dispose_detached_widget(group)
        self._section_records.clear()
        self._card_filters.clear()
        self._card_buttons.clear()
        for unsub in self._unsub_callbacks:
            try:
                unsub()
            except Exception as e:
                logger.debug(f"Failed to unsubscribe from event: {e}")
        self._unsub_callbacks.clear()

    def _invalidate_window_mod_caches(self) -> None:
        """Invalidate cached requirements across MainWindow's mod list and refresh Details pane."""
        if getattr(self.window, "_subscriptions_cleaned", False):
            return
        list_store = getattr(self.window, "list_store", None)
        if list_store is not None and hasattr(list_store, "get_n_items"):
            try:
                n_items = list_store.get_n_items()
                if isinstance(n_items, int):
                    for i in range(n_items):
                        it = list_store.get_item(i)
                        if it is not None and hasattr(it, "invalidate_requirements_cache"):
                            it.invalidate_requirements_cache()
            except Exception as e:
                logger.debug("Skipping list_store cache invalidation: %s", e)

        details_pane = getattr(self.window, "details_pane", None)
        if details_pane is not None and hasattr(details_pane, "refresh_requirements"):
            details_pane.refresh_requirements()

    def _invalidate_window_mod_caches_for_game(self, target_game: str) -> None:
        """Invalidate window mod requirement caches when the window still targets this game."""
        if getattr(self.window, "_subscriptions_cleaned", False):
            return
        if not self._destroyed and self.current_game != target_game:
            return
        window_game = getattr(self.window, "current_game", None)
        if isinstance(window_game, str) and window_game and window_game != target_game:
            return
        self._invalidate_window_mod_caches()

    def _run_mutation(
        self,
        task: Callable[[], Any],
        on_success: Callable[[Any], None],
        on_error: Callable[[Exception], None],
    ) -> None:
        """Run a background write while tracking in-flight mutations for pane teardown safety."""
        self._active_mutations += 1

        def _wrapped_success(res: Any) -> None:
            self._active_mutations = max(0, self._active_mutations - 1)
            on_success(res)

        def _wrapped_error(err: Exception) -> None:
            self._active_mutations = max(0, self._active_mutations - 1)
            on_error(err)

        try:
            run_in_background(task, _wrapped_success, _wrapped_error)
        except Exception:
            self._active_mutations = max(0, self._active_mutations - 1)
            raise

    def on_game_changed(self, game_name: str) -> None:
        """Called when the active game changes in MainWindow."""
        if self.current_game != (game_name or ""):
            self._clear_stale_data()
        self._rendered_data = None
        self._rendered_signature = None
        self.current_game = game_name or ""
        self.game_domain = get_game_domain(self.current_game) if self.current_game else ""
        self.empty_status.set_description(
            translate_markup("ui.dependency_analyzer.empty_desc", game=self.current_game or "")
        )
        self._search_text = ""
        self.search_entry.set_text("")
        self.set_filter("all")
        self.refresh_data()

    def refresh_data(self) -> None:
        """Fetch all dependency analysis data in background."""
        if self._destroyed:
            return
        self._invalidate_refresh()
        self._refresh_debounce.cancel()
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        self._refresh_focus = (
            focus if focus is not None and focus.is_ancestor(self.row_list) else None
        )
        request_id = self._refresh_request_id
        game = self.current_game
        self.override_menu.set_sensitive(bool(game and self.manager))
        self._loading = bool(game)
        if not self.current_game:
            self._data = {}
            self._update_metrics({})
            self._populate_rows()
            self.stack.set_visible_child_name("empty")
            return

        if self._data is None:
            if self.stack.get_visible_child_name() == "loading":
                self.loading_spinner.start()
            else:
                self.stack.set_visible_child_name("pending")
                self._loading_delay.start(self._show_loading)

        def _task() -> dict[str, Any]:
            if not self.manager:
                return {}
            try:
                return self.manager.find_dependencies_overview(game)
            except Exception as e:
                logger.error("Error fetching dependency analysis for %s: %s", game, e)
                raise

        def _is_current() -> bool:
            return not self._destroyed and request_id == self._refresh_request_id

        def _on_success(data: dict[str, Any]) -> None:
            if not _is_current():
                return
            self._loading_delay.cancel()
            self.loading_spinner.stop()
            self._loading = False
            self._data = data
            self._update_metrics(data)
            self._render_items()

        def _on_error(err: Exception) -> None:
            if not _is_current():
                return
            logger.error("Error fetching dependency analysis for %s: %s", self.current_game, err)
            self._show_analysis_error(err)

        run_in_background(_task, _on_success, _on_error)

    def _show_loading(self) -> None:
        self.stack.set_visible_child_name("loading")
        self.loading_spinner.start()

    def _show_analysis_error(self, err: Exception) -> None:
        self._loading_delay.cancel()
        self.loading_spinner.stop()
        self._loading = False
        self._refresh_focus = None
        self._data = {}
        self._rendered_data = None
        self._rendered_signature = None
        self._update_metrics({})
        self._populate_rows()
        self._show_toast(translate("ui.dependency_analyzer.toasts.analysis_error", error=str(err)))
        self.stack.set_visible_child_name("empty")

    def _invalidate_refresh(self) -> None:
        self._refresh_request_id += 1
        self._loading_delay.cancel()
        self.loading_spinner.stop()
        self._search_debounce.cancel()
        self._refresh_focus = None
        self._cancel_materialization()

    def _update_metrics(self, data: dict[str, Any]) -> None:
        items = data.get("items", [])
        hard_missing = [i for i in items if not i.get("is_optional") and not i.get("is_downloaded")]
        downloaded = [i for i in items if i.get("is_downloaded")]
        opt_missing = [i for i in items if i.get("is_optional") and not i.get("is_downloaded")]
        conflicts = data.get("conflicts", [])
        aliases = data.get("aliases", [])
        ignored = data.get("ignored_rules", [])
        affected_count = len(data.get("affected_mods", []))

        self.card_missing_required.set_value(len(hard_missing))
        self.card_downloaded.set_value(len(downloaded))
        self.card_missing_optional.set_value(len(opt_missing))
        self.card_affected.set_value(affected_count)
        self.card_conflicts.set_value(len(conflicts))
        self.card_overrides.set_value(len(aliases) + len(ignored))

        self.card_missing_required.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_required", count=len(hard_missing))
        )
        self.card_downloaded.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_downloaded", count=len(downloaded))
        )
        self.card_missing_optional.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_optional", count=len(opt_missing))
        )
        self.card_affected.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_affected", count=affected_count)
        )
        self.card_conflicts.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_conflicts", count=len(conflicts))
        )
        self.card_overrides.set_tooltip_text(
            translate("ui.dependency_analyzer.filter_overrides", count=len(aliases) + len(ignored))
        )

        # Update sidebar badge strictly with hard missing requirements
        # (circular references are informational and excluded)
        total_alert_count = len(hard_missing)
        if hasattr(self.window, "update_missing_deps_badge"):
            self.window.update_missing_deps_badge(total_alert_count)

        if downloaded:
            btn_label = translate("ui.dependency_analyzer.enable_all_btn", count=len(downloaded))
            btn_tip = translate("ui.dependency_analyzer.enable_all_tooltip")
            self.btn_enable_all.set_tooltip_text(f"{btn_label} — {btn_tip}")
            self.btn_enable_all.set_visible(True)
        else:
            self.btn_enable_all.set_visible(False)

    def _on_card_clicked(self, filter_key: str) -> None:
        """Handle clicking a metric card to toggle filtering."""
        if self._current_filter == filter_key:
            self.set_filter("all")
        else:
            self.set_filter(filter_key)

    def set_filter(self, filter_key: str) -> None:
        """Activate filter and update card border styling."""
        self._current_filter = filter_key
        if filter_key == "overrides":
            self.group_overrides.set_expanded(True)
        for k, card in self._card_filters.items():
            self._card_buttons[k].set_active(k == filter_key)
            if k == filter_key:
                card.add_css_class("active-filter")
            else:
                card.remove_css_class("active-filter")
        self._apply_filter_and_search()

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        text = entry.get_text().strip().lower()
        self._search_debounce.debounce(self._apply_search, text)

    def _apply_search(self, text: str) -> None:
        self._search_text = text
        self._apply_filter_and_search()

    def _reset_search_and_filter(self) -> None:
        """Clear search query and active filter back to default."""
        self.search_entry.set_text("")
        self._search_text = ""
        self.set_filter("all")

    def _toggle_show_all_optional(self, show_all: bool) -> None:
        self._show_all_optional = show_all
        self._apply_filter_and_search()

    def _render_items(self) -> None:
        """Populate widgets and apply active filter."""
        self._populate_rows()

    def _sections_by_key(self) -> dict[str, AnalyzerSection]:
        return {
            "required": self.group_missing_required,
            "downloaded": self.group_downloaded,
            "optional": self.group_missing_optional,
            "affected": self.group_affected,
            "conflicts": self.group_conflicts,
            "overrides": self.group_overrides,
        }

    def _remove_opt_toggle_btn(self) -> None:
        btn = self._opt_toggle_btn
        self._opt_toggle_btn = None
        if self._optional_record is not None:
            self._optional_record.widget = None
            self._optional_record.cell = None
            self._optional_record = None
        if btn is not None:
            parent = btn.get_parent()
            if parent is not None and hasattr(parent, "remove"):
                parent.remove(btn)
            self._dispose_detached_widget(btn)

    @staticmethod
    def _item_search_tokens(it: dict[str, Any]) -> str:
        req_id = str(it.get("req_mod_uid") or "")
        prov_id = str(it.get("provider_mod_id") or "")
        display_id = prov_id or req_id
        name = str(it.get("req_mod_name") or f"Mod #{display_id}")
        notes = str(it.get("notes") or "")
        req_by = it.get("required_by", [])
        parents_str = ", ".join(p.get("title", "") for p in req_by)
        return f"{name} {req_id} {prov_id} {notes} {parents_str}".lower()

    def _build_row_specs(self) -> tuple[list[_RowSpec], int]:
        data = self._data or {}
        items = data.get("items", [])
        affected_mods: list[AffectedMod] = data.get("affected_mods", [])
        conflicts = data.get("conflicts", [])
        aliases = data.get("aliases", [])
        ignored = data.get("ignored_rules", [])
        game = self.current_game

        specs: list[_RowSpec] = []
        optional_count = 0
        for it in items:
            slot_idx = len(specs)
            is_opt = bool(it.get("is_optional"))
            is_dl = bool(it.get("is_downloaded"))
            tokens = self._item_search_tokens(it)
            label = self._requirement_label(it)
            if is_dl:
                specs.append(
                    _RowSpec(
                        slot_idx=slot_idx,
                        section="downloaded",
                        key=_item_row_key(game, "downloaded", it),
                        tokens=tokens,
                        accessible_label=label,
                        factory=lambda itm=it: self._create_downloaded_row(itm),
                    )
                )
            elif is_opt:
                optional_count += 1
                specs.append(
                    _RowSpec(
                        slot_idx=slot_idx,
                        section="optional",
                        key=_item_row_key(game, "optional", it),
                        tokens=tokens,
                        accessible_label=label,
                        factory=lambda itm=it: self._create_missing_row(itm, is_optional=True),
                    )
                )
            else:
                specs.append(
                    _RowSpec(
                        slot_idx=slot_idx,
                        section="required",
                        key=_item_row_key(game, "required", it),
                        tokens=tokens,
                        accessible_label=label,
                        factory=lambda itm=it: self._create_missing_row(itm, is_optional=False),
                    )
                )

        for mod in affected_mods:
            mod_uid = mod["mod_uid"]
            title = sanitize_display_text(mod["title"]) or translate("ui.common.mod_id", id=mod_uid)
            subtitle = self._affected_subtitle(mod)
            specs.append(
                _RowSpec(
                    slot_idx=len(specs),
                    section="affected",
                    key=(game, "affected", mod_uid, title, subtitle),
                    tokens=f"{title} {mod_uid} {subtitle}".lower(),
                    accessible_label=title,
                    factory=lambda uid=mod_uid, name=title, sub=subtitle: self._create_affected_row(
                        uid, name, sub
                    ),
                )
            )

        for conf in conflicts:
            title = str(conf.get("title") or "")
            desc = str(conf.get("description") or "")
            specs.append(
                _RowSpec(
                    slot_idx=len(specs),
                    section="conflicts",
                    key=_conflict_row_key(game, conf),
                    tokens=f"{title} {desc}".lower(),
                    accessible_label=sanitize_display_text(title)
                    or translate("ui.dependency_analyzer.cards.conflicts"),
                    factory=lambda c=conf: self._create_conflict_row(c),
                )
            )

        for al in aliases:
            src_id = str(al.get("source_mod_uid", ""))
            tgt_id = str(al.get("target_mod_uid", ""))
            src_disp = str(al.get("source_provider_mod_id") or src_id)
            tgt_disp = str(al.get("target_provider_mod_id") or tgt_id)
            tgt_name = str(al.get("target_mod_name") or f"Mod #{tgt_disp}")
            specs.append(
                _RowSpec(
                    slot_idx=len(specs),
                    section="overrides",
                    key=_alias_row_key(game, al),
                    tokens=f"{src_id} {src_disp} {tgt_id} {tgt_disp} {tgt_name}".lower(),
                    accessible_label=translate(
                        "ui.dependency_analyzer.row.alias_format",
                        source=sanitize_display_text(
                            al.get("source_mod_name")
                            or self._provider_label(al.get("source_provider_mod_id"))
                        ),
                        target=sanitize_display_text(
                            al.get("target_mod_name")
                            or self._provider_label(al.get("target_provider_mod_id"))
                        ),
                    ),
                    factory=lambda a=al: self._create_alias_row(a),
                )
            )

        for ig in ignored:
            name = str(ig.get("req_mod_name") or "")
            req_id = str(ig.get("req_mod_uid") or "")
            prov_id = str(ig.get("provider_mod_id") or "")
            display_id = prov_id or req_id
            specs.append(
                _RowSpec(
                    slot_idx=len(specs),
                    section="overrides",
                    key=_ignored_row_key(game, ig),
                    tokens=f"{name} {req_id} {display_id}".lower(),
                    accessible_label=self._requirement_label(ig),
                    factory=lambda i=ig: self._create_ignored_row(i),
                )
            )

        return specs, optional_count

    @staticmethod
    def _affected_subtitle(mod: AffectedMod) -> str:
        missing = (
            translate(
                "ui.dependency_analyzer.row.affected_missing", names=", ".join(mod["missing"])
            )
            if mod["missing"]
            else ""
        )
        disabled = (
            translate(
                "ui.dependency_analyzer.row.affected_disabled", names=", ".join(mod["disabled"])
            )
            if mod["disabled"]
            else ""
        )
        if missing and disabled:
            return translate(
                "ui.dependency_analyzer.row.affected_summary", missing=missing, disabled=disabled
            )
        return missing or disabled

    def _requirement_label(self, item: dict[str, Any]) -> str:
        return sanitize_display_text(item.get("req_mod_name") or "") or self._provider_label(
            item.get("provider_mod_id")
        )

    @staticmethod
    def _provider_label(provider_id: str | None) -> str:
        if provider_id:
            return translate("ui.common.mod_id_format", mod_id=sanitize_display_text(provider_id))
        return translate("ui.common.unknown")

    def _ensure_opt_toggle_btn(self, total_optional: int) -> None:
        if total_optional <= 25:
            self._remove_opt_toggle_btn()
            return
        if self._opt_toggle_btn is None:
            toggle_btn = Gtk.Button()
            toggle_btn.add_css_class("flat")
            toggle_btn.set_margin_top(4)
            toggle_btn.set_margin_bottom(4)
            lbl = (
                translate("ui.dependency_analyzer.row.show_fewer_optional")
                if self._show_all_optional
                else translate(
                    "ui.dependency_analyzer.row.show_more_optional", count=total_optional
                )
            )
            toggle_btn.set_label(lbl)
            toggle_btn.connect(
                "clicked", lambda _: self._toggle_show_all_optional(not self._show_all_optional)
            )
            self._opt_toggle_btn = toggle_btn
            self._optional_record = AnalyzerListItem(widget=toggle_btn)

    @staticmethod
    def _reconcile_model(model: Gio.ListStore, records: list[AnalyzerListItem]) -> None:
        """Splice only changed ranges so surviving bound rows keep their widgets/focus."""
        previous = list(model)
        matches = _lcs_match_indices(
            [id(record) for record in previous], [id(record) for record in records]
        )
        boundaries = [(-1, -1), *matches, (len(previous), len(records))]
        for (old_start, new_start), (old_end, new_end) in reversed(
            list(zip(boundaries, boundaries[1:], strict=False))
        ):
            removed = old_end - old_start - 1
            added = records[new_start + 1 : new_end]
            if removed or added:
                model.splice(old_start + 1, removed, added)

    def _populate_rows(self) -> None:
        """Reconcile logical rows; the native list owns visible widget materialization."""
        specs, optional_count = self._build_row_specs()
        signature = (self.current_game, tuple(spec.key for spec in specs))
        if self._rendered_signature is not None and self._rendered_signature == signature:
            self._rendered_data = self._data
            self._apply_filter_and_search()
            return
        self._rendered_data = None
        self._rendered_signature = None
        previous = list(self.row_model)
        matches = _lcs_match_indices(
            [record.spec.key for record in previous], [spec.key for spec in specs]
        )
        reused = {new: previous[old] for old, new in matches}
        records = []
        for index, spec in enumerate(specs):
            record = reused.get(index)
            if record is None:
                record = AnalyzerListItem(spec=spec)
            else:
                # Search metadata may change on an unchanged row.
                record.spec = spec
            records.append(record)
        self._reconcile_model(self.row_model, records)
        self._ensure_opt_toggle_btn(optional_count)
        self._apply_filter_and_search()
        self._rendered_signature = signature
        self._rendered_data = self._data

    def _bind_list_item(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        if self._destroyed:
            return
        record = item.get_item()
        if not isinstance(record, AnalyzerListItem):
            raise TypeError("Unexpected dependency list item")
        self._bound_records[item] = record
        if record.spec is not None:
            record.cell = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
            if record.widget is not None:
                record.cell.append(record.widget)
            else:
                self._append_placeholder(record)
            item.set_child(record.cell)
        else:
            item.set_child(record.widget)
        item.set_activatable(False)
        self._queue_viewport()

    def _unbind_list_item(self, _factory: Gtk.SignalListItemFactory, item: Gtk.ListItem) -> None:
        bound_records = getattr(self, "_bound_records", None)
        record = bound_records.pop(item, None) if bound_records is not None else None
        if record is not None and record.spec is not None and record.widget is not None:
            record.height = record.widget.get_height() or record.height
            parent = record.widget.get_parent()
            if parent is not None:
                parent.remove(record.widget)
        item.set_child(None)
        if record is not None and record.spec is not None:
            record.cell = None
            if self._destroyed:
                self._release_record_widget(record)
            else:
                # A splice may bind the same logical record again in this turn.
                # Release only rows still unbound once that reconciliation ends.
                self._retired_records.add(record)
                if not self._release_source:
                    self._release_source = GLib.idle_add(self._release_unbound)

    def _release_unbound(self) -> bool:
        self._release_source = 0
        for record in list(self._retired_records):
            if record.cell is None:
                self._release_record_widget(record)
        self._retired_records.clear()
        return False

    def _teardown_list_item(self, _factory, item: Gtk.ListItem) -> None:
        bound_records = getattr(self, "_bound_records", None)
        record = bound_records.pop(item, None) if bound_records is not None else None
        if record is not None and record.spec is not None:
            self._release_record_widget(record)
            record.cell = None

    @staticmethod
    def _append_placeholder(record: AnalyzerListItem) -> None:
        if record.spec is None or record.cell is None:
            raise ValueError("A dependency placeholder requires a bound row")
        placeholder = Gtk.Box(height_request=record.height)
        placeholder.update_property([Gtk.AccessibleProperty.LABEL], [record.spec.accessible_label])
        record.cell.append(placeholder)

    def _on_list_map(self, *_args) -> None:
        if self._destroyed:
            return
        self._viewport_clock = self.row_list.get_frame_clock()
        if self._viewport_clock is not None and not self._viewport_handler:
            self._viewport_handler = self._viewport_clock.connect_after(
                "after-paint", self._after_viewport_paint
            )
        self._queue_viewport()

    def _on_list_unmap(self, *_args) -> None:
        if self._viewport_handler and self._viewport_clock is not None:
            self._viewport_clock.disconnect(self._viewport_handler)
            self._viewport_handler = 0
        self._viewport_clock = None
        self._cancel_materialization()

    def _cancel_materialization(self) -> None:
        self._materialize_generation += 1
        if self._materialize_source:
            GLib.source_remove(self._materialize_source)
            self._materialize_source = 0

    def _queue_viewport(self, *_args) -> None:
        self._viewport_dirty = True
        if not self._destroyed:
            self.row_list.queue_draw()

    def _after_viewport_paint(self, _clock) -> None:
        if self._destroyed:
            return
        if not self._loading and self._refresh_focus is not None:
            focus = self._refresh_focus
            self._refresh_focus = None
            if focus.get_root() is self.get_root() and focus.get_mapped():
                focus.grab_focus()
        if self._viewport_dirty and not self._materialize_source:
            # Consume this frame's request here so a newer scroll or bind can
            # still request work while the idle callback is pending.
            self._viewport_dirty = False
            generation = self._materialize_generation

            def _materialize_tick() -> bool:
                if generation != self._materialize_generation:
                    return False
                return self._materialize_viewport()

            self._materialize_source = GLib.idle_add(_materialize_tick)

    def _materialize_viewport(self) -> bool:
        """Bound expensive native rows to the viewport and one screen of overscan."""
        if self._destroyed or not self.row_list.get_mapped():
            self._materialize_source = 0
            return False
        height = self.scrolled.get_height()
        if height <= 0:
            self._viewport_dirty = True
            self._materialize_source = 0
            return False
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        created = 0
        pending = False
        skipped_unallocated = False
        for record in tuple(self._bound_records.values()):
            if record.spec is None or record.cell is None:
                continue
            ok, bounds = record.cell.compute_bounds(self.scrolled)
            if not ok or record.cell.get_width() <= 1 or record.cell.get_height() <= 0:
                if record.widget is None and record.cell.get_mapped():
                    skipped_unallocated = True
                continue
            wanted = bounds.get_y() < height * 2 and bounds.get_y() + bounds.get_height() > -height
            if not wanted and record.widget is not None:
                if focus is not None and (
                    focus is record.widget or focus.is_ancestor(record.widget)
                ):
                    continue
                record.height = record.widget.get_height() or record.height
                self._release_record_widget(record)
                self._append_placeholder(record)
            elif wanted and record.widget is None:
                if created >= self.MATERIALIZE_CHUNK:
                    pending = True
                    continue
                try:
                    row = record.spec.factory()
                except Exception as err:
                    logger.exception("Failed materializing dependency row")
                    self._materialize_source = 0
                    self._show_analysis_error(err)
                    return False
                placeholder = record.cell.get_first_child()
                if placeholder is not None:
                    record.cell.remove(placeholder)
                record.widget = row
                record.cell.append(record.widget)
                # Warm only this batch at its allocated width, never a unit width.
                record.widget.measure(Gtk.Orientation.HORIZONTAL, -1)
                record.widget.measure(Gtk.Orientation.VERTICAL, record.cell.get_width())
                created += 1
        if created or skipped_unallocated:
            self._viewport_dirty = True
            if skipped_unallocated and not created and not pending:
                self.row_list.queue_draw()
        if pending:
            return True
        self._materialize_source = 0
        return False

    def _prime_viewport(self, records: list[AnalyzerListItem]) -> bool:
        """Prepare the estimated viewport so publication can paint useful content immediately."""
        if not self.get_mapped():
            return True
        height = float(self.scrolled.get_height() or self.stack.get_height())
        if height <= 0:
            height = 700.0
        width = self.scrolled.get_width() or self.stack.get_width() or self.get_width()
        if width <= 1:
            width = 900
        est_total_height = 0.0
        offsets: list[tuple[AnalyzerListItem, float]] = []
        for record in records:
            offsets.append((record, est_total_height))
            if record.spec is None:
                if record.widget is not None:
                    est_total_height += record.widget.measure(Gtk.Orientation.VERTICAL, width)[1]
            else:
                est_total_height += record.height
        top = float(self.scrolled.get_vadjustment().get_value())
        top = max(0.0, min(top, max(0.0, est_total_height - height)))
        wanted = set()
        for record, position in offsets:
            if record.spec is None:
                continue
            if position < top + height and position + record.height > top:
                wanted.add(record)
                if record.widget is None:
                    try:
                        record.widget = record.spec.factory()
                    except Exception as err:
                        logger.exception("Failed preparing dependency viewport")
                        self._show_analysis_error(err)
                        return False
                    if record.cell is not None:
                        placeholder = record.cell.get_first_child()
                        if placeholder is not None:
                            record.cell.remove(placeholder)
                        record.cell.append(record.widget)
                    record.widget.measure(Gtk.Orientation.HORIZONTAL, -1)
                    record.widget.measure(Gtk.Orientation.VERTICAL, width)
        for record in self.row_model:
            if record.cell is None and record not in wanted:
                self._release_record_widget(record)
        return True

    def _apply_filter_and_search(self) -> None:
        """Filter logical records, including rows not currently realized by GTK."""
        if self._destroyed or (self._loading and self._data is None):
            return
        flt = self._current_filter
        query = self._search_text
        sections = self._sections_by_key()
        matching: dict[str, list[AnalyzerListItem]] = {key: [] for key in sections}
        total_matching_opt = 0
        for record in self.row_model:
            spec = record.spec
            if flt != "all" and flt != spec.section:
                continue
            if query and query not in spec.tokens:
                continue
            if spec.section == "optional":
                total_matching_opt += 1
                if not self._show_all_optional and total_matching_opt > 25:
                    continue
            matching[spec.section].append(record)

        show_toggle = total_matching_opt > 25 and flt in ("all", "optional")
        if self._opt_toggle_btn is not None:
            self._opt_toggle_btn.set_visible(show_toggle)
            self._opt_toggle_btn.set_label(
                translate("ui.dependency_analyzer.row.show_fewer_optional")
                if self._show_all_optional
                else translate(
                    "ui.dependency_analyzer.row.show_more_optional", count=total_matching_opt
                )
            )

        visible = []
        for key, group in sections.items():
            group.set_visible(bool(matching[key]))
            if not matching[key]:
                continue
            visible.append(self._section_records[key])
            if group.is_expanded:
                visible.extend(matching[key])
                if key == "optional" and show_toggle and self._optional_record is not None:
                    visible.append(self._optional_record)
        root = self.get_root()
        focus = root.get_focus() if root is not None else None
        if not self._prime_viewport(visible):
            return
        self._reconcile_model(self.visible_model, visible)
        if focus is not None and focus.get_root() is root and focus.is_ancestor(self.row_list):
            focus.grab_focus()
        self._queue_viewport()
        if visible:
            self.stack.set_visible_child_name("content")
        elif not query and flt == "all":
            self.stack.set_visible_child_name("empty")
        else:
            self.stack.set_visible_child_name("empty_search")

    def _create_affected_row(self, mod_uid: str, title: str, subtitle: str) -> Adw.ActionRow:
        row = make_plain_action_row(title, subtitle)
        row.add_suffix(self._create_focus_button(mod_uid, title))
        return row

    def _create_focus_button(self, mod_uid: str, name: str) -> Gtk.Button:
        button = icons.create_symbolic_button(
            icons.JUMP_TO_MOD,
            tooltip_text=translate("ui.dependency_analyzer.row.focus_tooltip", name=name),
        )
        button.connect("clicked", lambda _: self._on_focus_in_library(mod_uid, name))
        return button

    def _create_missing_row(self, item: dict[str, Any], is_optional: bool) -> Adw.ActionRow:
        req_id = str(item.get("req_mod_uid") or "")
        display_id = str(item.get("provider_mod_id") or req_id)
        name = str(item.get("req_mod_name") or f"Mod #{display_id}")
        fallback_title = f"Mod #{display_id}"
        raw_title = f"{name} (#{display_id})" if display_id and name != fallback_title else name

        req_by = item.get("required_by", [])
        parent_titles = ", ".join(p.get("title", "") for p in req_by[:3])
        if len(req_by) > 3:
            parent_titles += f" (+{len(req_by) - 3} more)"

        sub_parts: list[str] = []
        if parent_titles:
            sub_parts.append(
                translate("ui.dependency_analyzer.row.required_by", parents=parent_titles)
            )
        if item.get("notes"):
            sub_parts.append(translate("ui.dependency_analyzer.row.notes", notes=item["notes"]))

        row = Adw.ActionRow(
            title=safe_markup_escape(raw_title),
            subtitle=safe_markup_escape(" • ".join(sub_parts)),
        )
        row.add_prefix(
            icons.create_symbolic_icon(
                icons.OPTIONAL_DEPENDENCY if is_optional else icons.MISSING_REQUIRED,
                css_classes=(
                    "analyzer-icon-optional" if is_optional else "analyzer-icon-required",
                ),
            )
        )

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions_box.set_valign(Gtk.Align.CENTER)

        btn_nexus = icons.create_symbolic_button(
            icons.OPEN_IN_BROWSER,
            tooltip_text=translate("ui.dependency_analyzer.row.nexus_tooltip"),
        )
        btn_nexus.connect(
            "clicked",
            lambda _: self._on_nexus_clicked(req_id, item.get("url")),
        )
        actions_box.append(btn_nexus)

        btn_alias = icons.create_symbolic_button(
            icons.DEPENDENCY_ALIAS,
            tooltip_text=translate("ui.dependency_analyzer.row.alias_tooltip"),
        )
        btn_alias.connect(
            "clicked",
            lambda _: self._on_alias_clicked(req_id, name),
        )
        actions_box.append(btn_alias)

        if not is_optional:
            btn_opt = icons.create_symbolic_button(
                icons.OPTIONAL_DEPENDENCY,
                tooltip_text=translate("ui.dependency_analyzer.row.optional_tooltip"),
            )
            btn_opt.connect(
                "clicked",
                lambda _: self._on_optional_clicked(req_id, name),
            )
            actions_box.append(btn_opt)

        btn_ign = icons.create_symbolic_button(
            icons.IGNORED_DEPENDENCY,
            tooltip_text=translate("ui.dependency_analyzer.row.ignore_tooltip"),
        )
        btn_ign.connect(
            "clicked",
            lambda _: self._on_ignore_clicked(req_id, name),
        )
        actions_box.append(btn_ign)

        row.add_suffix(actions_box)
        return row

    def _create_downloaded_row(self, item: dict[str, Any]) -> Adw.ActionRow:
        req_id = str(item.get("req_mod_uid") or "")
        display_id = str(item.get("provider_mod_id") or req_id)
        replacement_id = str(item.get("replacement_mod_uid") or "")
        target_id = replacement_id if replacement_id else req_id
        name = str(item.get("req_mod_name") or f"Mod #{display_id}")
        fallback_title = f"Mod #{display_id}"
        raw_title = f"{name} (#{display_id})" if display_id and name != fallback_title else name

        req_by = item.get("required_by", [])
        parent_titles = ", ".join(p.get("title", "") for p in req_by[:3])
        if len(req_by) > 3:
            parent_titles += f" (+{len(req_by) - 3} more)"

        sub_parts = [
            translate("ui.dependency_analyzer.row.required_by", parents=parent_titles)
            if parent_titles
            else ""
        ]
        if item.get("notes"):
            sub_parts.append(translate("ui.dependency_analyzer.row.notes", notes=item["notes"]))

        row = Adw.ActionRow(
            title=safe_markup_escape(raw_title),
            subtitle=safe_markup_escape(" • ".join(p for p in sub_parts if p)),
        )
        row.add_prefix(
            icons.create_symbolic_icon(icons.DISABLED, css_classes=("analyzer-icon-downloaded",))
        )

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions_box.set_valign(Gtk.Align.CENTER)

        btn_enable = icons.create_symbolic_button(
            icons.ENABLED,
            css_classes=("success",),
            tooltip_text=translate("ui.dependency_analyzer.row.enable_tooltip"),
        )
        btn_enable.connect(
            "clicked",
            lambda _: self._on_enable_mod(target_id, name),
        )
        actions_box.append(btn_enable)

        actions_box.append(self._create_focus_button(target_id, name))

        btn_alias = icons.create_symbolic_button(
            icons.DEPENDENCY_ALIAS,
            tooltip_text=translate("ui.dependency_analyzer.row.alias_tooltip"),
        )
        btn_alias.connect(
            "clicked",
            lambda _: self._on_alias_clicked(req_id, name),
        )
        actions_box.append(btn_alias)

        btn_ign = icons.create_symbolic_button(
            icons.IGNORED_DEPENDENCY,
            tooltip_text=translate("ui.dependency_analyzer.row.ignore_tooltip"),
        )
        btn_ign.connect(
            "clicked",
            lambda _: self._on_ignore_clicked(req_id, name),
        )
        actions_box.append(btn_ign)

        row.add_suffix(actions_box)
        return row

    def _create_conflict_row(self, conflict: dict[str, Any]) -> Adw.ActionRow:
        title = str(conflict.get("title") or "Circular Reference")
        desc = str(conflict.get("description") or "")

        row = Adw.ActionRow(
            title=safe_markup_escape(title),
            subtitle=safe_markup_escape(desc),
        )
        row.add_prefix(
            icons.create_symbolic_icon(icons.CLASH, css_classes=("analyzer-icon-conflicts",))
        )

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions_box.set_valign(Gtk.Align.CENTER)

        btn_graph = icons.create_symbolic_button(
            icons.DEPENDENCY_GRAPH,
            tooltip_text=translate("ui.dependency_analyzer.open_graph_tooltip"),
        )
        btn_graph.connect("clicked", lambda _: self._on_open_dep_graph())
        actions_box.append(btn_graph)

        row.add_suffix(actions_box)
        return row

    def _create_alias_row(self, alias: dict[str, Any]) -> Adw.ActionRow:
        src_id = str(alias.get("source_mod_uid", ""))
        tgt_id = str(alias.get("target_mod_uid", ""))
        src_disp = str(alias.get("source_provider_mod_id") or src_id)
        tgt_disp = str(alias.get("target_provider_mod_id") or tgt_id)
        tgt_name = str(alias.get("target_mod_name") or f"Mod #{tgt_disp}")
        src_name = str(alias.get("source_mod_name") or "")
        is_glob = bool(alias.get("is_global", True))
        scoped_id = str(alias.get("scoped_mod_uid") or "")

        source_label = f"{src_name} (#{src_disp})" if src_name else f"Mod #{src_disp}"
        target_label = (
            f"{tgt_name} (#{tgt_disp})"
            if tgt_name and not tgt_name.startswith("Mod #")
            else f"Mod #{tgt_disp}"
        )

        title = translate(
            "ui.dependency_analyzer.row.alias_format",
            source=source_label,
            target=target_label,
        )
        subtitle = str(
            alias.get("notes")
            or translate(
                "ui.dependency_analyzer.row.alias_subtitle"
                if is_glob
                else "ui.dependency_analyzer.row.scoped_alias_subtitle"
            )
        )

        row = Adw.ActionRow(
            title=safe_markup_escape(title),
            subtitle=safe_markup_escape(subtitle),
        )
        row.add_prefix(
            icons.create_symbolic_icon(
                icons.DEPENDENCY_ALIAS, css_classes=("analyzer-icon-overrides",)
            )
        )

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions_box.set_valign(Gtk.Align.CENTER)

        btn_focus = icons.create_symbolic_button(
            icons.JUMP_TO_MOD,
            tooltip_text=translate("ui.dependency_analyzer.row.jump_tooltip", name=tgt_name),
        )
        btn_focus.connect("clicked", lambda _: self._on_focus_in_library(tgt_id, tgt_name))
        actions_box.append(btn_focus)

        if is_glob:
            btn_edit = icons.create_symbolic_button(
                icons.EDIT,
                tooltip_text=translate("ui.dependency_analyzer.row.edit_alias_tooltip"),
            )
            btn_edit.connect("clicked", lambda _: self._open_alias_dialog(alias))
            actions_box.append(btn_edit)

        btn_remove = icons.create_symbolic_button(
            icons.REMOVE_ALIAS,
            tooltip_text=translate("ui.dependency_analyzer.row.remove_override_tooltip"),
        )
        btn_remove.connect(
            "clicked",
            lambda _: self._on_remove_alias(
                src_id, tgt_id, is_global=is_glob, scoped_mod_uid=scoped_id
            ),
        )
        actions_box.append(btn_remove)

        row.add_suffix(actions_box)
        return row

    def _create_ignored_row(self, ignored: dict[str, Any]) -> Adw.ActionRow:
        req_id = str(ignored.get("req_mod_uid", ""))
        display_id = str(ignored.get("provider_mod_id") or req_id)
        name = str(ignored.get("req_mod_name") or f"Mod #{display_id}")
        if name == f"Mod #{req_id}":
            name = f"Mod #{display_id}"

        title = (
            name
            if name == f"Mod #{display_id}"
            else translate("ui.dependency_analyzer.row.ignored_format", name=name, id=display_id)
        )
        parents = ignored.get("ignored_parents", [])
        if ignored.get("is_altogether"):
            subtitle = translate_plural(
                "ui.dependency_analyzer.row.ignored_altogether_count",
                ignored.get("total_dependents", 0),
            )
        elif parents:
            subtitle = translate(
                "ui.dependency_analyzer.row.ignored_for_parents",
                parents=", ".join(p["title"] for p in parents),
            )
        else:
            subtitle = translate("ui.dependency_analyzer.row.ignored_subtitle")

        row = Adw.ActionRow(
            title=safe_markup_escape(title),
            subtitle=safe_markup_escape(subtitle),
        )
        row.add_prefix(
            icons.create_symbolic_icon(
                icons.IGNORED_DEPENDENCY, css_classes=("analyzer-icon-overrides",)
            )
        )

        actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        actions_box.set_valign(Gtk.Align.CENTER)

        btn_edit = icons.create_symbolic_button(
            icons.EDIT,
            tooltip_text=translate("ui.dependency_analyzer.row.edit_ignored_tooltip"),
        )
        btn_edit.connect("clicked", lambda _: self._open_edit_ignored_dialog(req_id, name))
        actions_box.append(btn_edit)

        btn_remove = icons.create_symbolic_button(
            icons.REMOVE_IGNORED_RULE,
            tooltip_text=translate("ui.dependency_analyzer.row.remove_override_tooltip"),
        )
        btn_remove.connect("clicked", lambda _: self._on_remove_ignored(req_id))
        actions_box.append(btn_remove)

        row.add_suffix(actions_box)
        return row

    def _on_enable_mod(self, mod_uid: str, name: str) -> None:
        """Enable an inactive dependency mod and refresh."""
        if not self.current_game:
            return
        target_game = self.current_game

        if hasattr(self.window, "on_enable_mod"):
            self.window.on_enable_mod(None, GLib.Variant.new_string(mod_uid))
            self._invalidate_window_mod_caches()
            self.refresh_data()
        else:

            def _task() -> bool:
                if not self.manager or not target_game:
                    return False
                local_mods = self.manager.get_local_mods(target_game)
                target = next((m for m in local_mods if str(m.get("mod_uid")) == mod_uid), None)
                if target:
                    title = target.get("title", name)
                    fname = target.get("active_file_name", "")
                    self.manager.enable_mod(target_game, mod_uid, title, fname)
                    return True
                return False

            def _success(enabled: bool) -> None:
                if not enabled:
                    return
                self._invalidate_window_mod_caches_for_game(target_game)
                if self._destroyed or self.current_game != target_game:
                    return
                self._show_toast(
                    translate("ui.dependency_analyzer.toasts.enabled_success", name=name)
                )
                self.refresh_data()

            def _error(err: Exception) -> None:
                if self._destroyed or self.current_game != target_game:
                    return
                self._show_toast(
                    translate(
                        "ui.dependency_analyzer.toasts.enable_failed",
                        name=name,
                        error=str(err),
                    )
                )

            self._run_mutation(_task, _success, _error)

    def _on_enable_all_clicked(self) -> None:
        """Batch enable all downloaded but disabled dependencies."""
        if not self.current_game:
            return
        target_game = self.current_game

        items = (self._data or {}).get("items", [])
        downloaded = [i for i in items if i.get("is_downloaded")]
        if not downloaded:
            return

        def _task() -> None:
            if not self.manager or not target_game:
                return
            local_mods = self.manager.get_local_mods(target_game)
            for it in downloaded:
                req_id = str(it.get("req_mod_uid") or "")
                replacement_id = str(it.get("replacement_mod_uid") or "")
                target_id = replacement_id if replacement_id else req_id
                target = next((m for m in local_mods if str(m.get("mod_uid")) == target_id), None)
                if target:
                    title = target.get("title", it.get("req_mod_name", f"Mod #{target_id}"))
                    fname = target.get("active_file_name", "")
                    self.manager.enable_mod(target_game, target_id, title, fname)

        def _success(_res: Any) -> None:
            self._invalidate_window_mod_caches_for_game(target_game)
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate(
                    "ui.dependency_analyzer.toasts.enabled_batch_success", count=len(downloaded)
                )
            )
            self.refresh_data()

        def _error(err: Exception) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate(
                    "ui.dependency_analyzer.toasts.batch_enable_failed",
                    error=str(err),
                )
            )

        self._run_mutation(_task, _success, _error)

    def _on_focus_in_library(self, mod_uid: str, name: str) -> None:
        """Focus mod in mod list if downloaded/installed."""
        self._on_go_to_library()
        if hasattr(self.window, "focus_mod_in_list"):
            self.window.focus_mod_in_list(mod_uid)
        elif hasattr(self.window, "select_mod_by_id"):
            self.window.select_mod_by_id(mod_uid)

    def _on_nexus_clicked(self, req_id: str, direct_url: str | None = None) -> None:
        """Open browser to Nexus Mods page."""
        if direct_url and direct_url.startswith(("https://", "http://")):
            open_url(direct_url)
            return
        if not req_id or not self.game_domain:
            self._show_toast(translate("ui.dependency_analyzer.toasts.no_url"))
            return
        game_domain = self.game_domain

        def _success(url: str | None) -> None:
            if self._destroyed or self.game_domain != game_domain:
                return
            if url:
                open_url(url)
            else:
                self._show_toast(translate("ui.dependency_analyzer.toasts.no_url"))

        run_in_background(
            lambda: self.manager.get_mod_browser_url(game_domain, req_id),
            _success,
            lambda err: logger.warning("Failed resolving dependency URL: %s", err),
        )

    def _on_override_saved(self, game: str) -> None:
        self._invalidate_window_mod_caches_for_game(game)
        if self._destroyed or self.current_game != game:
            return
        self.refresh_data()

    def _open_alias_dialog(self, alias: dict[str, Any] | None = None) -> None:
        from dunamodmanager.gui.dependency_graph.dialogs.dependency_alias import (
            DependencyAliasDialog,
        )

        game = self.current_game
        if game and self.manager:
            DependencyAliasDialog(
                parent=self.window,
                manager=self.manager,
                game_name=game,
                existing_alias=alias,
                on_saved=lambda: self._on_override_saved(game),
            ).present()

    def _open_add_ignored_dialog(self) -> None:
        from dunamodmanager.gui.dependency_graph.dialogs.add_ignored_dependency import (
            AddIgnoredDependencyDialog,
        )

        game = self.current_game
        if game and self.manager:
            AddIgnoredDependencyDialog(
                parent=self.window,
                manager=self.manager,
                game_name=game,
                on_saved=lambda: self._on_override_saved(game),
            ).present()

    def _open_edit_ignored_dialog(self, req_id: str, name: str) -> None:
        from dunamodmanager.gui.dependency_graph import IgnoredDependencySelectorDialog

        game = self.current_game
        if game and self.manager:
            IgnoredDependencySelectorDialog(
                parent=self.window,
                manager=self.manager,
                game_name=game,
                req_mod_uid=req_id,
                req_mod_name=name,
                on_saved=lambda: self._on_override_saved(game),
            ).present()

    def _on_alias_clicked(self, req_id: str, mod_name: str) -> None:
        """Open SearchPicker to pick an installed mod to alias requirement to."""
        if not self.current_game or not self.manager:
            return

        target_game = self.current_game

        def _load_picker_items() -> list[dict[str, str]]:
            local_mods = self.manager.get_local_mods(target_game) if self.manager else []
            items: list[dict[str, str]] = []
            for m in local_mods:
                m_id = str(m.get("mod_uid") or "")
                disp_id = str(m.get("provider_mod_id") or m_id)
                m_title = str(m.get("title", f"Mod #{disp_id}"))
                if m_id and m_id != req_id:
                    items.append(
                        {
                            "id": m_id,
                            "title": m_title,
                            "provider_mod_id": str(m.get("provider_mod_id") or ""),
                            "source": str(m.get("source") or ""),
                            "active_status": str(m.get("active_status") or m.get("status") or ""),
                        }
                    )
            return items

        def _on_item_chosen(item: dict[str, Any]) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            target_id = str(item.get("id") or "")
            target_name = str(item.get("title") or "")
            if not target_id:
                return

            def _task() -> None:
                self.manager.set_dependency_alias(
                    target_game,
                    source_mod_uid=req_id,
                    target_mod_uid=target_id,
                    target_mod_name=target_name,
                    is_global=True,
                )

            def _success(_res: Any) -> None:
                self._invalidate_window_mod_caches_for_game(target_game)
                if self._destroyed or self.current_game != target_game:
                    return
                self._show_toast(
                    translate(
                        "ui.dependency_analyzer.toasts.aliased_success",
                        source=mod_name,
                        target=target_name,
                    )
                )
                self.refresh_data()

            def _error(err: Exception) -> None:
                if self._destroyed or self.current_game != target_game:
                    return
                self._show_toast(
                    translate("ui.dependency_analyzer.toasts.alias_failed", error=str(err))
                )

            self._run_mutation(_task, _success, _error)

        def _open_picker(picker_items: list[dict[str, str]]) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            picker = SearchPickerDialog(
                parent=self.window,
                title=translate("ui.dependency_analyzer.alias_dialog.title", req_name=mod_name),
                items=picker_items,
                on_selected=_on_item_chosen,
            )
            picker.present()

        run_in_background(_load_picker_items, _open_picker)

    def _on_ignore_clicked(self, req_id: str, mod_name: str) -> None:
        """Mark requirement ignored across all parent mods."""
        if not self.current_game or not self.manager:
            return

        target_game = self.current_game

        def _task() -> None:
            self.manager.set_ignored_dependency_for_all(target_game, req_id, is_ignored=True)

        def _success(_res: Any) -> None:
            self._invalidate_window_mod_caches_for_game(target_game)
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.ignored_success", name=mod_name)
            )
            self.refresh_data()

        def _error(err: Exception) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.ignore_failed", error=str(err))
            )

        self._run_mutation(_task, _success, _error)

    def _on_optional_clicked(self, req_id: str, mod_name: str) -> None:
        """Mark requirement optional across all parent mods."""
        if not self.current_game or not self.manager:
            return

        target_game = self.current_game

        def _task() -> None:
            self.manager.set_optional_dependency_for_all(target_game, req_id, True)

        def _success(_res: Any) -> None:
            self._invalidate_window_mod_caches_for_game(target_game)
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.marked_optional_success", name=mod_name)
            )
            self.refresh_data()

        def _error(err: Exception) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.optional_failed", error=str(err))
            )

        self._run_mutation(_task, _success, _error)

    def _on_remove_alias(
        self,
        source_id: str,
        target_id: str,
        is_global: bool = True,
        scoped_mod_uid: str = "",
    ) -> None:
        """Remove an alias override."""
        if not self.current_game or not self.manager:
            return

        target_game = self.current_game

        def _task() -> None:
            self.manager.remove_dependency_alias(
                target_game,
                source_id,
                is_global=is_global,
                scoped_mod_uid=scoped_mod_uid,
                target_mod_uid=target_id,
            )

        def _success(_res: Any) -> None:
            self._invalidate_window_mod_caches_for_game(target_game)
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(translate("ui.dependency_analyzer.toasts.override_removed"))
            self.refresh_data()

        def _error(err: Exception) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.override_remove_failed", error=str(err))
            )

        self._run_mutation(_task, _success, _error)

    def _on_remove_ignored(self, req_id: str) -> None:
        """Remove an ignored dependency override across all parents."""
        if not self.current_game or not self.manager:
            return

        target_game = self.current_game

        def _task() -> None:
            self.manager.set_ignored_dependency_for_all(target_game, req_id, is_ignored=False)

        def _success(_res: Any) -> None:
            self._invalidate_window_mod_caches_for_game(target_game)
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(translate("ui.dependency_analyzer.toasts.override_removed"))
            self.refresh_data()

        def _error(err: Exception) -> None:
            if self._destroyed or self.current_game != target_game:
                return
            self._show_toast(
                translate("ui.dependency_analyzer.toasts.override_remove_failed", error=str(err))
            )

        self._run_mutation(_task, _success, _error)

    def _on_open_dep_graph(self) -> None:
        """Open or activate the dependency graph."""
        if not self.current_game:
            return
        if hasattr(self.window, "open_dependency_graph"):
            self.window.open_dependency_graph()
        elif hasattr(self.window, "on_view_dependency_graph"):
            self.window.on_view_dependency_graph(None, None)
        else:
            try:
                from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

                DependencyGraphWindow.open(
                    self.current_game, self.manager, parent_window=self.window
                )
            except Exception as e:
                logger.error("Failed to open dependency graph: %s", e)

    def _on_go_to_library(self) -> None:
        """Switch back to the mod library list view."""
        if hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("list")

    def _show_toast(self, message: str) -> None:
        """Display an Adwaita toast notification on parent window or overlay."""
        if self.toast_overlay:
            self.toast_overlay.add_toast(make_plain_toast(message))
        elif hasattr(self.window, "add_toast"):
            self.window.add_toast(make_plain_toast(message))
