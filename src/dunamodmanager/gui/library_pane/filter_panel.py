from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Callable, Sequence
from typing import Any

from gi.repository import Gdk, GLib, Gtk, Pango  # type: ignore

from dunamodmanager.core.config import config
from dunamodmanager.core.db.filter_query import execute_filter_query
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.troubleshooting import (
    TS_FILTER_EXCLUDED,
    TS_FILTER_PINNED,
    TS_FILTER_SAVE_PREREQ,
)
from dunamodmanager.core.utils.search import score_search_match
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.library_pane.filter_controls import (
    bind_tristate_property_checkbox,
    bind_tristate_set_checkbox,
)
from dunamodmanager.gui.library_pane.filter_matcher import contextual_counts, match_mod
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.mod_display import mod_source_label
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

logger = logging.getLogger(__name__)


class FilterPanel(Gtk.Box):
    """Encapsulates advanced search and collapsible filter accordion groups."""

    _GROUP_PAGE_SIZE = 50

    def __init__(self, window: Any, pane: Any = None, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.set_vexpand(True)
        self.window = window
        self.pane = pane

        self.active_source_filters: set[str] = set()
        self.excluded_source_filters: set[str] = set()
        self.filter_has_dependents = False
        self.exclude_has_dependents = False
        self.filter_untagged = False
        self.exclude_untagged = False
        self._cached_has_dependents_ids: set[str] = set()
        self._cached_dependents_by_uid: dict[str, set[str]] = {}
        self._available_tags: list[dict[str, Any]] = []
        self._metadata_generation = 0
        self._counts_dirty = True
        self._content_dirty = False
        self._destroyed = False
        self.connect_after("map", self._on_map)
        self.connect("destroy", FilterPanel._on_destroy)
        self._metadata_game_id: str | None = None
        self._count_badges: dict[tuple[str, str], Gtk.Label] = {}

        self.active_category_filters: set[str] = set()
        self.excluded_category_filters: set[str] = set()
        self.active_author_filters: set[str] = set()
        self.excluded_author_filters: set[str] = set()
        self.active_status_filters: set[str] = set()
        self.excluded_status_filters: set[str] = set()
        self.active_troubleshooting_filters: set[str] = set()
        self.excluded_troubleshooting_filters: set[str] = set()
        self.active_tag_filters: set[str] = set()
        self.excluded_tag_filters: set[str] = set()
        self.active_dependency_filters: set[str] = set()
        self.excluded_dependency_filters: set[str] = set()
        self.show_hidden_tags: bool = False

        self.filter_multiple_versions: bool = False
        self.exclude_multiple_versions: bool = False
        self.filter_can_be_updated: bool = False
        self.exclude_can_be_updated: bool = False

        self.filter_core_mods: bool = False
        self.exclude_core_mods: bool = False
        self.filter_utility_mods: bool = False
        self.exclude_utility_mods: bool = False
        self.filter_unsatisfied_deps: bool = False
        self.exclude_unsatisfied_deps: bool = False
        self.filter_needs_repair: bool = False
        self.exclude_needs_repair: bool = False

        self._cached_active_dependent_mod_uids: set[str] = set()
        self._cached_excluded_dependent_mod_uids: set[str] = set()
        self._dependency_mod_cache: dict[str, Any] = {}

        self._cached_core_ids: set[str] = set()
        self._cached_utility_ids: set[str] = set()
        self._cached_unsatisfied_ids: set[str] = set()
        self._filter_cached_sets: (
            tuple[
                frozenset[str],
                frozenset[str],
                frozenset[str],
                frozenset[tuple[str, int]],
                bool,
            ]
            | None
        ) = None
        self._filter_item_rows: list[tuple[Gtk.Widget, str, Gtk.Expander]] = []
        self._filter_expanders: list[Gtk.Expander] = []
        self._deferred_filter_populators: dict[Gtk.Expander, Callable[[], None]] = {}
        self._facet_searchers: dict[Gtk.Expander, Callable[[], None]] = {}
        self._filter_key_query = ""
        self._saved_sidebar_paned_pos: int | None = None
        self.filter_search_entry: Gtk.SearchEntry | None = None

        # Filter action controls (hosted in MainWindow.right_header)
        self.filter_actions_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)

        # Expand / Collapse All Accordions Button
        self.filter_expand_all_btn = icons.create_symbolic_button(
            icons.EXPAND_ALL_FILTERS,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.library.filter.expand_collapse_tooltip"),
        )
        self.filter_expand_all_btn.connect("clicked", self.toggle_expand_all_filters)
        self.filter_actions_box.append(self.filter_expand_all_btn)

        self.f_reset_btn = icons.create_symbolic_button(
            icons.RESET_FILTERS,
            css_classes=("header-icon-btn",),
            tooltip_text=translate("ui.library.filter.reset_tooltip"),
        )
        self.f_reset_btn.connect("clicked", self.reset_filters)
        self.filter_actions_box.append(self.f_reset_btn)

        # Collapsible filters content panel (occupies remainder of bottom pane)
        self.filters_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.filters_panel.set_vexpand(True)
        self.filters_panel.set_margin_start(8)
        self.filters_panel.set_margin_end(8)
        self.filters_panel.set_margin_top(2)
        self.filters_panel.set_margin_bottom(4)
        self.append(self.filters_panel)

        # Header row displaying count of currently shown mods
        count_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        count_box.add_css_class("filter-count-row")
        count_box.set_margin_start(4)
        count_box.set_margin_end(4)
        count_box.set_margin_top(2)
        count_box.set_margin_bottom(2)

        self.mod_count_lbl = Gtk.Label()
        self.mod_count_lbl.add_css_class("dim-label")
        self.mod_count_lbl.add_css_class("caption")
        self.mod_count_lbl.set_halign(Gtk.Align.START)
        self.mod_count_lbl.set_hexpand(True)
        count_box.append(self.mod_count_lbl)
        self.filters_panel.append(count_box)

        # Filter search entries per category
        self.category_search_entries: dict[str, Gtk.SearchEntry] = {}
        self.dep_search_entry: Gtk.SearchEntry | None = None

        # Filter accordions scrolled area
        self.filter_scroll = Gtk.ScrolledWindow()
        self.filter_scroll.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.AUTOMATIC)
        self.filter_scroll.set_propagate_natural_width(False)
        self.filter_scroll.set_vexpand(True)

        filter_scroll_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.filter_groups_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        filter_scroll_content.append(self.filter_groups_box)

        # Collapsible Raw SQL filter section at the bottom of the library filters
        self.sql_matched_ids: set[str] | None = None
        self.sql_expander = Gtk.Expander(label=translate("ui.library.filter.sql_query.title"))
        self.sql_expander.set_expanded(False)
        self.sql_expander.add_css_class("compact-filter-expander")
        self.sql_expander.set_margin_top(6)
        self.sql_expander.set_margin_bottom(6)

        sql_content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        sql_content_box.add_css_class("compact-filter-box")
        sql_content_box.set_margin_start(4)
        sql_content_box.set_margin_end(4)
        sql_content_box.set_margin_top(2)
        sql_content_box.set_margin_bottom(2)

        sql_hint_lbl = Gtk.Label(label=translate("ui.library.filter.sql_query.subtitle"))
        sql_hint_lbl.add_css_class("dim-label")
        sql_hint_lbl.add_css_class("caption")
        sql_hint_lbl.set_halign(Gtk.Align.START)
        sql_hint_lbl.set_wrap(True)
        sql_content_box.append(sql_hint_lbl)

        self.sql_entry = Gtk.Entry()
        self.sql_entry.set_placeholder_text(translate("ui.library.filter.sql_query.placeholder"))
        self.sql_entry.connect("activate", self._on_execute_sql_query)

        # Multi-line expandable text area spanning side panel width
        self.sql_text_view = Gtk.TextView()
        self.sql_text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.sql_text_view.set_monospace(True)
        self.sql_text_view.add_css_class("monospace")
        self.sql_text_view.set_hexpand(True)
        self.sql_text_view.set_vexpand(True)
        self.sql_buffer = self.sql_text_view.get_buffer()

        key_controller = Gtk.EventControllerKey.new()
        key_controller.connect("key-pressed", self._on_sql_key_pressed)
        self.sql_text_view.add_controller(key_controller)

        self.sql_scroll = Gtk.ScrolledWindow()
        self.sql_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self.sql_scroll.set_hexpand(True)
        self.sql_scroll.set_min_content_height(85)
        self.sql_scroll.set_propagate_natural_height(True)
        self.sql_scroll.add_css_class("card")
        configure_touch_friendly_nested_scroller(self.sql_scroll)
        self.sql_scroll.set_child(self.sql_text_view)
        sql_content_box.append(self.sql_scroll)

        sql_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self.sql_run_btn = Gtk.Button(label=translate("ui.library.filter.sql_query.run_button"))
        self.sql_run_btn.connect("clicked", self._on_execute_sql_query)
        sql_btn_box.append(self.sql_run_btn)

        self.sql_clear_btn = Gtk.Button(label=translate("ui.library.filter.sql_query.clear_button"))
        self.sql_clear_btn.connect("clicked", self._on_clear_sql_query)
        sql_btn_box.append(self.sql_clear_btn)

        self.sql_stubs_btn = Gtk.MenuButton()
        self.sql_stubs_btn.set_child(icons.create_symbolic_icon(icons.SQL_TEMPLATES))
        stubs_label = translate("ui.library.filter.sql_query.stubs_button_tooltip")
        self.sql_stubs_btn.set_tooltip_text(stubs_label)
        self.sql_stubs_btn.update_property([Gtk.AccessibleProperty.LABEL], [stubs_label])
        self.sql_stubs_btn.add_css_class("flat")
        self.sql_stubs_btn.set_popover(self._create_sql_stubs_popover())
        sql_btn_box.append(self.sql_stubs_btn)
        sql_content_box.append(sql_btn_box)

        self.sql_status_lbl = Gtk.Label()
        self.sql_status_lbl.add_css_class("caption")
        self.sql_status_lbl.set_halign(Gtk.Align.START)
        self.sql_status_lbl.set_wrap(True)
        self.sql_status_lbl.set_visible(False)
        sql_content_box.append(self.sql_status_lbl)

        self.sql_expander.set_child(sql_content_box)
        filter_scroll_content.append(self.sql_expander)

        self.filter_scroll.set_child(filter_scroll_content)
        self.filters_panel.append(self.filter_scroll)

    @property
    def is_scoping_mode(self) -> bool:
        """Return True if the main window is currently in bisection scoping mode."""
        return bool(getattr(self.window, "_bisection_scoping_game_id", None))

    def _on_map(self, _widget: Gtk.Widget) -> None:
        if self._destroyed:
            return
        if self._content_dirty:
            self.build_filter_panel_content(refresh_metadata=False)
        elif self._counts_dirty:
            self.update_contextual_counts()

    def _on_destroy(self) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        self._destroyed = True
        self._metadata_generation += 1
        self._sql_query_generation = getattr(self, "_sql_query_generation", 0) + 1
        self._dependency_mod_cache.clear()
        self._clear_filter_groups_widgets()

    @property
    def has_active_filters(self) -> bool:
        """Return True if any inclusion or exclusion filter is active."""
        return bool(
            self.active_source_filters
            or self.excluded_source_filters
            or self.filter_has_dependents
            or self.exclude_has_dependents
            or self.filter_untagged
            or self.exclude_untagged
            or self.active_category_filters
            or self.excluded_category_filters
            or self.active_author_filters
            or self.excluded_author_filters
            or self.active_status_filters
            or self.excluded_status_filters
            or self.active_troubleshooting_filters
            or self.excluded_troubleshooting_filters
            or self.active_tag_filters
            or self.excluded_tag_filters
            or self.active_dependency_filters
            or self.excluded_dependency_filters
            or self.filter_multiple_versions
            or self.exclude_multiple_versions
            or self.filter_can_be_updated
            or self.exclude_can_be_updated
            or self.filter_core_mods
            or self.exclude_core_mods
            or self.filter_utility_mods
            or self.exclude_utility_mods
            or self.filter_unsatisfied_deps
            or self.exclude_unsatisfied_deps
            or self.filter_needs_repair
            or self.exclude_needs_repair
            or (self.sql_matched_ids is not None)
        )

    def _has_metadata_dependent_filters(self) -> bool:
        """Return True if any active filter relies on asynchronously refreshed metadata sets."""
        return bool(
            self.filter_core_mods
            or self.exclude_core_mods
            or self.filter_utility_mods
            or self.exclude_utility_mods
            or self.filter_unsatisfied_deps
            or self.exclude_unsatisfied_deps
            or self.filter_has_dependents
            or self.exclude_has_dependents
            or self.active_dependency_filters
            or self.excluded_dependency_filters
        )

    def _notify_filter_changed(self) -> None:
        if self._destroyed:
            return
        if hasattr(self.window, "filter") and self.window.filter:
            self.window.filter.changed(Gtk.FilterChange.DIFFERENT)
        if hasattr(self.window, "update_filter_button_state"):
            self.window.update_filter_button_state()
        self.update_mod_count_header()

    def update_mod_count_header(self) -> None:
        """Update contextual badges and the displayed library row count."""
        if self.get_mapped():
            self.update_contextual_counts()
        else:
            self._counts_dirty = True
        if not hasattr(self, "mod_count_lbl") or self.mod_count_lbl is None:
            return
        filter_model = getattr(self.window, "filter_model", None)
        list_store = getattr(self.window, "list_store", None)
        if filter_model is None or list_store is None:
            self.mod_count_lbl.set_text("")
            return
        try:
            displayed = int(filter_model.get_n_items())
            total = int(list_store.get_n_items())
        except (TypeError, ValueError) as e:
            logger.debug("Failed getting n_items from filter_model or list_store: %s", e)
            displayed = 0
            total = 0
        if self.has_active_filters or getattr(self.window, "_search_query", ""):
            self.mod_count_lbl.set_text(
                translate(
                    "ui.library.filter.showing_count",
                    displayed=displayed,
                    total=total,
                )
            )
        else:
            self.mod_count_lbl.set_text(
                translate(
                    "ui.library.filter.showing_all",
                    total=total,
                )
                if total > 0
                else translate("ui.library.filter.zero_mods")
            )

    def _add_count_badge(self, row: Gtk.Box, group: str, value: str) -> None:
        badge = Gtk.Label(label="0")
        badge.add_css_class("dim-label")
        badge.add_css_class("caption")
        row.append(badge)
        self._count_badges[group, value] = badge

    def update_contextual_counts(self) -> None:
        self._counts_dirty = False
        list_store = getattr(self.window, "list_store", None)
        if list_store is None or not self._count_badges:
            return
        items = (
            item
            for index in range(list_store.get_n_items())
            if isinstance(item := list_store.get_item(index), ModItem)
        )
        counts = contextual_counts(self, items)
        for key, badge in self._count_badges.items():
            count = counts[key]
            badge.set_text(str(count))
            badge.set_tooltip_text(translate("ui.library.filter.available_count", count=count))

    def _bind_tristate_set_checkbox(
        self,
        check: Gtk.CheckButton,
        val: str,
        active_set: set[str],
        excluded_set: set[str],
        base_tooltip: str = "",
        on_change_extra: Callable[[], Any] | None = None,
    ) -> None:
        def _cb():
            if on_change_extra:
                on_change_extra()
            self._notify_filter_changed()

        bind_tristate_set_checkbox(
            check,
            val,
            active_set,
            excluded_set,
            base_tooltip=base_tooltip,
            on_changed=_cb,
        )

    def _bind_tristate_property_checkbox(
        self,
        check: Gtk.CheckButton,
        get_states: Callable[[], tuple[bool, bool]],
        set_states: Callable[[bool, bool], Any],
        base_tooltip: str = "",
        on_change_extra: Callable[[], Any] | None = None,
    ) -> None:
        bind_tristate_property_checkbox(
            check,
            get_states,
            set_states,
            base_tooltip=base_tooltip,
            on_changed=self._notify_filter_changed,
            on_change_extra=on_change_extra,
        )

    def _create_prop_row(
        self,
        container: Gtk.Box,
        title: str,
        get_states: Callable[[], tuple[bool, bool]],
        set_states: Callable[[bool, bool], Any],
        search_keywords: str = "",
        expander: Gtk.Expander | None = None,
        on_change_extra: Callable[[], Any] | None = None,
    ) -> Gtk.Box:
        row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        row_box.add_css_class("compact-filter-row")
        check = Gtk.CheckButton()
        check_lbl = Gtk.Label(label=title)
        check_lbl.set_halign(Gtk.Align.START)
        check_lbl.set_ellipsize(Pango.EllipsizeMode.END)
        check_lbl.set_hexpand(True)
        check.set_child(check_lbl)
        check.set_hexpand(True)
        self._bind_tristate_property_checkbox(
            check,
            get_states,
            set_states,
            base_tooltip=title,
            on_change_extra=on_change_extra,
        )
        row_box.append(check)
        container.append(row_box)
        search_key = f"{title} {search_keywords}".lower() if search_keywords else title.lower()
        if expander:
            self._filter_item_rows.append((row_box, search_key, expander))
        return row_box

    def build_filter_panel_content(self, *, refresh_metadata: bool = True) -> None:
        """Dynamically populate filter accordion groups from mod list store."""
        if self._destroyed:
            return
        list_store = getattr(self.window, "list_store", None)
        if list_store is None:
            return

        if refresh_metadata:
            self.refresh_filter_ids()

        # Keep metadata/filter state current while a collapsed sidebar is hidden.
        # Its controls are rebuilt from the latest model when it becomes visible.
        if self.get_root() is not None and not self.get_mapped():
            self._content_dirty = True
            self._counts_dirty = True
            return
        self._content_dirty = False

        cats: set[str] = set()
        authors: set[str] = set()
        statuses: set[str] = {
            ModStatus.ENABLED,
            ModStatus.ACTIVE_TOOL,
            ModStatus.DISABLED,
            ModStatus.DOWNLOADED,
        }

        tag_counts: dict[str, int] = defaultdict(int)
        for i in range(list_store.get_n_items()):
            item = list_store.get_item(i)
            if not isinstance(item, ModItem):
                continue
            if item.categories:
                cats.add(item.categories)
            if item.author:
                authors.add(item.author)
            if item.active_status:
                if item.active_status in (ModStatus.DISABLED, ModStatus.STAGED):
                    statuses.add(ModStatus.DISABLED)
                elif item.active_status in (
                    ModStatus.ENABLED,
                    ModStatus.DOWNLOADED,
                    ModStatus.ACTIVE_TOOL,
                ):
                    statuses.add(item.active_status)
            for t in getattr(item, "user_tags", []):
                if isinstance(t, dict) and "name" in t:
                    tag_counts[str(t["name"])] += 1

        current_sets = (
            frozenset(cats),
            frozenset(authors),
            frozenset(statuses),
            frozenset(tag_counts.items()),
            self.is_scoping_mode,
        )
        if self._filter_cached_sets is not None and self._filter_cached_sets == current_sets:
            self.update_mod_count_header()
            return

        self._filter_cached_sets = current_sets

        # Snapshot current expander state before rebuilding
        saved_expanded_states: dict[str, bool] = {
            exp.get_label(): exp.get_expanded()
            for exp in getattr(self, "_filter_expanders", [])
            if hasattr(exp, "get_label") and exp.get_label()
        }
        saved_group_searches = {
            group: self.category_search_entries[group].get_text()
            for group in ("authors", "categories")
            if group in self.category_search_entries
        }

        self._clear_filter_groups_widgets()

        def add_filter_group(
            title: str,
            values: Sequence[str] | set[str],
            active_set: set[str],
            excluded_set: set[str] | None = None,
            expanded: bool = False,
            sort_values: bool = True,
            searchable: bool = False,
            display_values: dict[str, str] | None = None,
            count_group: str | None = None,
        ) -> Gtk.Expander | None:
            if not values:
                return None

            group_keys = {
                "Troubleshooting": "ui.library.filter.groups.troubleshooting",
                "Status": "ui.library.filter.groups.status",
                "Sources": "ui.library.filter.groups.sources",
                "Versions": "ui.library.filter.groups.versions",
                "Maintenance": "ui.library.filter.groups.maintenance",
                "Tier": "ui.library.filter.groups.tier",
                "Dependencies": "ui.library.filter.groups.dependencies",
                "Categories": "ui.library.filter.groups.categories",
                "Authors": "ui.library.filter.groups.authors",
                "User Tags": "ui.library.filter.groups.user_tags",
            }
            display_title = translate(group_keys[title]) if title in group_keys else title
            expander = Gtk.Expander(label=display_title)
            was_expanded = saved_expanded_states.get(
                display_title, saved_expanded_states.get(title, expanded)
            )
            expander.set_expanded(was_expanded)
            expander.add_css_class("compact-filter-expander")
            self.filter_groups_box.append(expander)
            self._filter_expanders.append(expander)

            content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            content_box.add_css_class("compact-filter-box")
            expander.set_child(content_box)

            ordered_values = sorted(values) if sort_values else list(values)
            eff_excluded_set = excluded_set if excluded_set is not None else set()
            is_bounded = len(ordered_values) > self._GROUP_PAGE_SIZE

            rows_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            created_rows: dict[str, Gtk.Box] = {}
            value_display: dict[str, str] = {
                v: (display_values.get(v, v) if display_values else v) for v in ordered_values
            }
            value_search_keys: dict[str, str] = {
                v: f"{value_display[v].lower()} {v.lower()}" for v in ordered_values
            }
            shown_limit = self._GROUP_PAGE_SIZE
            group_key = title.lower()
            group_search_text = saved_group_searches.get(group_key, "")
            local_query = group_search_text.strip().lower()
            more_btn: Gtk.Button | None = None

            def _refresh_pins() -> None:
                if not self._destroyed and expander in self._facet_searchers:
                    _render_rows(update_counts=False)

            def _get_or_create_row(v: str) -> Gtk.Box:
                existing = created_rows.get(v)
                if existing is not None:
                    return existing
                row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                row_box.add_css_class("compact-filter-row")

                check = Gtk.CheckButton()
                display_value = value_display[v]
                check_lbl = Gtk.Label(label=display_value)
                check_lbl.set_halign(Gtk.Align.START)
                check_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                check_lbl.set_hexpand(True)
                check.set_child(check_lbl)
                check.set_hexpand(True)

                self._bind_tristate_set_checkbox(
                    check,
                    v,
                    active_set,
                    eff_excluded_set,
                    base_tooltip=display_value,
                    on_change_extra=_refresh_pins if is_bounded else None,
                )

                row_box.append(check)
                if count_group:
                    self._add_count_badge(row_box, count_group, v)
                rows_container.append(row_box)
                created_rows[v] = row_box
                self._filter_item_rows.append((row_box, display_value.lower(), expander))
                return row_box

            def _render_rows(*, update_counts: bool = True) -> bool:
                setattr(expander, "_dmm_populated", True)
                self._deferred_filter_populators.pop(expander, None)
                candidates = ordered_values
                global_query = self._filter_key_query
                if searchable and (global_query or local_query):
                    candidates = [
                        v
                        for v in ordered_values
                        if global_query in value_search_keys[v]
                        and local_query in value_search_keys[v]
                    ]
                if is_bounded:
                    pinned_values = active_set | eff_excluded_set
                    pinned = [v for v in candidates if v in pinned_values]
                    rest = [v for v in candidates if v not in pinned_values]
                    candidates = pinned + rest
                    visible_values = candidates[: max(shown_limit, len(pinned))]
                else:
                    visible_values = candidates

                for v in visible_values if is_bounded else ordered_values:
                    _get_or_create_row(v)
                visible_set = set(visible_values)
                for v, row_box in created_rows.items():
                    row_box.set_visible(v in visible_set)

                if more_btn is not None:
                    if len(candidates) > len(visible_values):
                        more_btn.set_label(translate("ui.library.filter.show_more"))
                        more_btn.set_visible(True)
                    else:
                        more_btn.set_visible(False)

                if update_counts and count_group:
                    self.update_mod_count_header()
                return bool(visible_values)

            if searchable:
                cat_search = Gtk.SearchEntry()
                cat_search.set_placeholder_text(
                    translate(
                        "ui.library.filter.search_category_placeholder",
                        category=display_title.lower(),
                    )
                )
                cat_search.add_css_class("compact-search-entry")
                cat_search.set_margin_bottom(2)
                cat_search.set_text(group_search_text)
                self.category_search_entries[group_key] = cat_search

                def _on_cat_search_changed(entry: Gtk.SearchEntry) -> None:
                    nonlocal local_query, shown_limit
                    q = entry.get_text().strip().lower()
                    if q != local_query and expander in self._facet_searchers:
                        local_query = q
                        shown_limit = self._GROUP_PAGE_SIZE
                        _render_rows()

                cat_search.connect("search-changed", _on_cat_search_changed)
                content_box.append(cat_search)

            content_box.append(rows_container)

            if is_bounded:
                more_btn = Gtk.Button()
                more_btn.add_css_class("flat")
                more_btn.add_css_class("caption")
                more_btn.set_visible(False)

                def _on_show_more(_btn: Gtk.Button) -> None:
                    nonlocal shown_limit
                    shown_limit += self._GROUP_PAGE_SIZE
                    _render_rows()

                more_btn.connect("clicked", _on_show_more)
                content_box.append(more_btn)

            if searchable:

                def _on_global_search() -> None:
                    nonlocal shown_limit
                    shown_limit = self._GROUP_PAGE_SIZE
                    if self._filter_key_query or getattr(expander, "_dmm_populated", False):
                        matched = _render_rows()
                        if self._filter_key_query and matched:
                            expander.set_visible(True)
                            expander.set_expanded(True)

                self._facet_searchers[expander] = _on_global_search

            def _populate_rows(*, update_counts: bool = True) -> None:
                if not getattr(expander, "_dmm_populated", False):
                    _render_rows(update_counts=update_counts)

            if was_expanded or bool(active_set) or bool(eff_excluded_set):
                # The completed rebuild updates all badges together below.
                _populate_rows(update_counts=False)
            else:
                self._deferred_filter_populators[expander] = _populate_rows

                def _on_notify_expanded(exp: Gtk.Expander, _pspec: Any) -> None:
                    if exp.get_expanded():
                        _populate_rows()

                expander.connect("notify::expanded", _on_notify_expanded)

            return expander

        # Troubleshooting is only visible during bisection scoping.
        if self.is_scoping_mode:
            ts_options = [
                TS_FILTER_PINNED,
                TS_FILTER_EXCLUDED,
                TS_FILTER_SAVE_PREREQ,
            ]
            add_filter_group(
                "Troubleshooting",
                ts_options,
                self.active_troubleshooting_filters,
                self.excluded_troubleshooting_filters,
                expanded=True,
                sort_values=False,
                searchable=False,
            )

        # Status (strictly Enabled, Disabled, Downloaded; expanded by default)
        status_priority = [
            ModStatus.ENABLED,
            ModStatus.ACTIVE_TOOL,
            ModStatus.DISABLED,
            ModStatus.DOWNLOADED,
        ]
        ordered_statuses = [st for st in status_priority if st in statuses]
        add_filter_group(
            "Status",
            ordered_statuses,
            self.active_status_filters,
            self.excluded_status_filters,
            expanded=True,
            sort_values=False,
            searchable=False,
            display_values={
                ModStatus.ENABLED: translate("ui.common.mod_status.enabled"),
                ModStatus.ACTIVE_TOOL: translate("ui.common.mod_status.active_tool"),
                ModStatus.DISABLED: translate("ui.common.mod_status.disabled"),
                ModStatus.DOWNLOADED: translate("ui.common.mod_status.downloaded"),
            },
        )

        add_filter_group(
            "Sources",
            [
                ModSourceType.OFFSITE,
                ModSourceType.GITHUB,
                ModSourceType.THUNDERSTORE,
                ModSourceType.NEXUS,
            ],
            self.active_source_filters,
            self.excluded_source_filters,
            expanded=True,
            sort_values=False,
            display_values={source: mod_source_label(source) for source in ModSourceType},
            count_group="sources",
        )

        # Versions (Updates available, Multiple versions available)
        vers_title = translate("ui.library.filter.groups.versions")
        vers_expander = Gtk.Expander(label=vers_title)
        vers_expander.set_expanded(
            saved_expanded_states.get(vers_title, saved_expanded_states.get("Versions", False))
        )
        vers_expander.add_css_class("compact-filter-expander")
        self.filter_groups_box.append(vers_expander)
        self._filter_expanders.append(vers_expander)

        vers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        vers_box.add_css_class("compact-filter-box")
        vers_expander.set_child(vers_box)

        self._create_prop_row(
            vers_box,
            translate("ui.library.filter.properties.updates_available"),
            lambda: (self.filter_can_be_updated, self.exclude_can_be_updated),
            lambda inc, exc: (
                setattr(self, "filter_can_be_updated", inc),
                setattr(self, "exclude_can_be_updated", exc),
            ),
            expander=vers_expander,
        )
        self._create_prop_row(
            vers_box,
            translate("ui.library.filter.properties.multiple_versions"),
            lambda: (self.filter_multiple_versions, self.exclude_multiple_versions),
            lambda inc, exc: (
                setattr(self, "filter_multiple_versions", inc),
                setattr(self, "exclude_multiple_versions", exc),
            ),
            expander=vers_expander,
        )

        # Maintenance (Missing dependencies, Needs repair)
        maint_title = translate("ui.library.filter.groups.maintenance")
        maint_expander = Gtk.Expander(label=maint_title)
        maint_expander.set_expanded(
            saved_expanded_states.get(maint_title, saved_expanded_states.get("Maintenance", False))
        )
        maint_expander.add_css_class("compact-filter-expander")
        self.filter_groups_box.append(maint_expander)
        self._filter_expanders.append(maint_expander)

        maint_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        maint_box.add_css_class("compact-filter-box")
        maint_expander.set_child(maint_box)

        def on_unsat_extra():
            if (
                self.filter_unsatisfied_deps or self.exclude_unsatisfied_deps
            ) and not self._cached_unsatisfied_ids:
                self.refresh_unsatisfied_ids()

        self._create_prop_row(
            maint_box,
            translate("ui.library.filter.properties.missing_dependencies"),
            lambda: (self.filter_unsatisfied_deps, self.exclude_unsatisfied_deps),
            lambda inc, exc: (
                setattr(self, "filter_unsatisfied_deps", inc),
                setattr(self, "exclude_unsatisfied_deps", exc),
            ),
            search_keywords="unsatisfied requirements",
            expander=maint_expander,
            on_change_extra=on_unsat_extra,
        )
        self._create_prop_row(
            maint_box,
            translate("ui.library.filter.properties.needs_repair"),
            lambda: (self.filter_needs_repair, self.exclude_needs_repair),
            lambda inc, exc: (
                setattr(self, "filter_needs_repair", inc),
                setattr(self, "exclude_needs_repair", exc),
            ),
            expander=maint_expander,
        )

        all_game_tags = self._available_tags
        tags_title = translate("ui.library.filter.groups.user_tags")
        tags_expander = Gtk.Expander(label=tags_title)
        was_tags_expanded = saved_expanded_states.get(
            tags_title, saved_expanded_states.get("User Tags", False)
        )
        tags_expander.set_expanded(was_tags_expanded)
        tags_expander.add_css_class("compact-filter-expander")
        self.filter_groups_box.append(tags_expander)
        self._filter_expanders.append(tags_expander)

        tags_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tags_content.add_css_class("compact-filter-box")
        tags_expander.set_child(tags_content)

        untagged_row = self._create_prop_row(
            tags_content,
            translate("ui.library.filter.properties.untagged"),
            lambda: (self.filter_untagged, self.exclude_untagged),
            lambda inc, exc: (
                setattr(self, "filter_untagged", inc),
                setattr(self, "exclude_untagged", exc),
            ),
            expander=tags_expander,
        )
        self._add_count_badge(untagged_row, "tag_properties", "untagged")

        tag_rows: list[tuple[Gtk.Widget, str]] = []
        tags_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)

        def _populate_tag_rows(*, update_counts: bool = True) -> None:
            if getattr(tags_expander, "_dmm_populated", False):
                return
            setattr(tags_expander, "_dmm_populated", True)
            self._deferred_filter_populators.pop(tags_expander, None)

            has_hidden_tags = any(
                bool(t.get("is_hidden")) or str(t.get("is_hidden")) in ("1", "True", "true")
                for t in all_game_tags
            )
            if has_hidden_tags:
                show_hidden_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                show_hidden_row.add_css_class("compact-filter-row")
                show_hidden_chk = Gtk.CheckButton()
                show_hidden_lbl = Gtk.Label(label=translate("ui.library.filter.show_hidden_tags"))
                show_hidden_lbl.set_halign(Gtk.Align.START)
                show_hidden_chk.set_child(show_hidden_lbl)
                show_hidden_chk.set_tooltip_text(
                    translate("ui.library.filter.show_hidden_tags_tooltip")
                )
                show_hidden_chk.set_active(self.show_hidden_tags)

                def _on_toggle_show_hidden(btn: Gtk.CheckButton):
                    self.show_hidden_tags = btn.get_active()
                    GLib.idle_add(lambda: (self._notify_filter_changed(), GLib.SOURCE_REMOVE)[1])

                show_hidden_chk.connect("toggled", _on_toggle_show_hidden)
                show_hidden_row.append(show_hidden_chk)
                tags_box.append(show_hidden_row)

            for tag_dict in sorted(all_game_tags, key=lambda x: str(x.get("name", "")).lower()):
                t_name = str(tag_dict["name"])
                is_hidden = bool(tag_dict.get("is_hidden")) or str(tag_dict.get("is_hidden")) in (
                    "1",
                    "True",
                    "true",
                )
                t_desc = str(tag_dict.get("description", "") or "")

                row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                row_box.add_css_class("compact-filter-row")
                check = Gtk.CheckButton()
                check_lbl = Gtk.Label(label=t_name)
                check_lbl.set_halign(Gtk.Align.START)
                check_lbl.set_ellipsize(Pango.EllipsizeMode.END)
                check_lbl.set_hexpand(True)
                if is_hidden:
                    chk_content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
                    chk_content.append(icons.create_symbolic_icon(icons.HIDE, ("dim-label",)))
                    chk_content.append(check_lbl)
                    check.set_child(chk_content)
                else:
                    check.set_child(check_lbl)

                tooltip = f"{t_name}: {t_desc}" if t_desc else t_name
                check.set_hexpand(True)
                self._bind_tristate_set_checkbox(
                    check,
                    t_name,
                    self.active_tag_filters,
                    self.excluded_tag_filters,
                    base_tooltip=tooltip,
                )
                row_box.append(check)
                self._add_count_badge(row_box, "tags", t_name)
                tags_box.append(row_box)
                tag_rows.append((row_box, t_name.lower()))
                self._filter_item_rows.append((row_box, t_name.lower(), tags_expander))

            if update_counts and all_game_tags:
                self.update_mod_count_header()

        if all_game_tags:
            tag_search = Gtk.SearchEntry()
            tag_search.set_placeholder_text(translate("ui.library.filter.search_tags_placeholder"))
            tag_search.add_css_class("compact-search-entry")
            tag_search.set_margin_bottom(2)
            self.category_search_entries["tags"] = tag_search

            def _on_tag_search_changed(entry: Gtk.SearchEntry) -> None:
                _populate_tag_rows()
                q = entry.get_text().strip().lower()
                for r_widget, tname in tag_rows:
                    r_widget.set_visible(not q or q in tname)

            tag_search.connect("search-changed", _on_tag_search_changed)
            tags_content.append(tag_search)

        tags_content.append(tags_box)

        if (
            was_tags_expanded
            or bool(self.active_tag_filters)
            or bool(self.excluded_tag_filters)
            or self.show_hidden_tags
            or not all_game_tags
        ):
            _populate_tag_rows(update_counts=False)
        else:
            self._deferred_filter_populators[tags_expander] = _populate_tag_rows

            def _on_tags_notify_expanded(exp: Gtk.Expander, _pspec: Any) -> None:
                if exp.get_expanded():
                    _populate_tag_rows()

            tags_expander.connect("notify::expanded", _on_tags_notify_expanded)

        # Categories (collapsed by default, searchable)
        add_filter_group(
            "Categories",
            cats,
            self.active_category_filters,
            self.excluded_category_filters,
            expanded=False,
            searchable=True,
        )

        # Authors (collapsed by default, searchable)
        add_filter_group(
            "Authors",
            authors,
            self.active_author_filters,
            self.excluded_author_filters,
            expanded=False,
            searchable=True,
        )

        # Tier (Core / Engine mods, Shared Utility mods)
        tier_title = translate("ui.library.filter.groups.tier")
        tier_expander = Gtk.Expander(label=tier_title)
        tier_expander.set_expanded(
            saved_expanded_states.get(tier_title, saved_expanded_states.get("Tier", False))
        )
        tier_expander.add_css_class("compact-filter-expander")
        self.filter_groups_box.append(tier_expander)
        self._filter_expanders.append(tier_expander)

        tier_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        tier_box.add_css_class("compact-filter-box")
        tier_expander.set_child(tier_box)

        self._create_prop_row(
            tier_box,
            translate("ui.library.filter.properties.core_mods"),
            lambda: (self.filter_core_mods, self.exclude_core_mods),
            lambda inc, exc: (
                setattr(self, "filter_core_mods", inc),
                setattr(self, "exclude_core_mods", exc),
            ),
            expander=tier_expander,
        )
        self._create_prop_row(
            tier_box,
            translate("ui.library.filter.properties.utility_mods"),
            lambda: (self.filter_utility_mods, self.exclude_utility_mods),
            lambda inc, exc: (
                setattr(self, "filter_utility_mods", inc),
                setattr(self, "exclude_utility_mods", exc),
            ),
            expander=tier_expander,
        )

        # Dependencies (Has dependents and on-demand dependent filters)
        dep_title = translate("ui.library.filter.groups.dependencies")
        dep_expander = Gtk.Expander(label=dep_title)
        self._dep_expander = dep_expander
        dep_expander.set_expanded(
            saved_expanded_states.get(dep_title, saved_expanded_states.get("Dependencies", False))
        )
        dep_expander.add_css_class("compact-filter-expander")
        self.filter_groups_box.append(dep_expander)
        self._filter_expanders.append(dep_expander)

        dep_content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        dep_content.add_css_class("compact-filter-box")
        dep_expander.set_child(dep_content)

        has_dependents_row = self._create_prop_row(
            dep_content,
            translate("ui.library.filter.properties.has_dependents"),
            lambda: (self.filter_has_dependents, self.exclude_has_dependents),
            lambda inc, exc: (
                setattr(self, "filter_has_dependents", inc),
                setattr(self, "exclude_has_dependents", exc),
            ),
            expander=dep_expander,
        )
        self._add_count_badge(has_dependents_row, "dependencies", "has_dependents")

        dep_search = Gtk.SearchEntry()
        dep_search.set_placeholder_text(
            translate("ui.library.filter.search_dependents_placeholder")
        )
        dep_search.add_css_class("compact-search-entry")
        self.dep_search_entry = dep_search
        dep_content.append(dep_search)

        dep_results_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        dep_content.append(dep_results_box)

        def _rebuild_dependency_results() -> None:
            while child := dep_results_box.get_first_child():
                dep_results_box.remove(child)
                if child.get_parent() is None:
                    dispose_detached_subtree(child)

            query = dep_search.get_text().strip()

            all_items: list[Any] = []
            if list_store:
                for idx in range(list_store.get_n_items()):
                    if it := list_store.get_item(idx):
                        all_items.append(it)

            items_by_id: dict[str, Any] = {
                str(it.mod_uid): it for it in all_items if getattr(it, "mod_uid", None)
            }
            for mid, cached_it in self._dependency_mod_cache.items():
                if mid not in items_by_id:
                    items_by_id[mid] = cached_it

            shown_ids: set[str] = set()

            # Always display currently active/excluded filters at the top so user can manage them
            active_or_excluded = self.active_dependency_filters | self.excluded_dependency_filters
            for mid in sorted(active_or_excluded):
                mod_obj = items_by_id.get(mid)
                title = (
                    getattr(mod_obj, "title", None)
                    or getattr(mod_obj, "name", None)
                    or f"Mod #{mid}"
                )
                shown_ids.add(mid)
                _add_dep_row(dep_results_box, mid, title)

            # If user typed a search, rank matching mods with score_search_match
            if query:
                scored_candidates: list[tuple[float, Any]] = []
                for it in all_items:
                    mid = str(getattr(it, "mod_uid", "") or "")
                    if not mid or mid in shown_ids:
                        continue
                    score = score_search_match(it, query)
                    if score > 0.0:
                        scored_candidates.append((score, it))

                scored_candidates.sort(key=lambda pair: pair[0], reverse=True)

                for _score, it in scored_candidates[:20]:
                    mid = str(it.mod_uid)
                    title = it.title or it.name or f"Mod #{mid}"
                    shown_ids.add(mid)
                    _add_dep_row(dep_results_box, mid, title)

                if not scored_candidates and not shown_ids:
                    no_res = Gtk.Label(label=translate("ui.library.filter.no_matching_mods"))
                    no_res.add_css_class("dim-label")
                    no_res.add_css_class("caption")
                    no_res.set_margin_top(4)
                    dep_results_box.append(no_res)
            elif not active_or_excluded:
                hint_lbl = Gtk.Label(label=translate("ui.library.filter.type_to_search_hint"))
                hint_lbl.add_css_class("dim-label")
                hint_lbl.add_css_class("caption")
                hint_lbl.set_margin_top(4)
                dep_results_box.append(hint_lbl)

        def _add_dep_row(container: Gtk.Box, mid: str, title: str) -> None:
            row_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            row_box.add_css_class("compact-filter-row")
            check = Gtk.CheckButton()
            check_lbl = Gtk.Label(label=title)
            check_lbl.set_halign(Gtk.Align.START)
            check_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            check_lbl.set_hexpand(True)
            check.set_child(check_lbl)
            check.set_hexpand(True)

            self._bind_tristate_set_checkbox(
                check,
                mid,
                self.active_dependency_filters,
                self.excluded_dependency_filters,
                base_tooltip=translate(
                    "ui.library.filter.filter_dependents_tooltip",
                    title=title,
                    mod_id=mid,
                ),
                on_change_extra=self._recalculate_dependent_filter_ids,
            )
            row_box.append(check)
            container.append(row_box)

        self._rebuild_dependency_results = _rebuild_dependency_results
        dep_search.connect("search-changed", lambda *_: _rebuild_dependency_results())
        _rebuild_dependency_results()

        if self._filter_key_query:
            self.on_filter_key_search_changed(self._filter_key_query)
        self.update_mod_count_header()

    def set_dependency_filter(self, mod_uid: str, item: Any = None, include: bool = True) -> None:
        """Programmatically apply a dependency filter (e.g. from Requirements Section)."""
        mid = str(mod_uid)
        if item is not None:
            self._dependency_mod_cache[mid] = item
        if include:
            self.active_dependency_filters.add(mid)
            self.excluded_dependency_filters.discard(mid)
        else:
            self.excluded_dependency_filters.add(mid)
            self.active_dependency_filters.discard(mid)

        dep_expander = getattr(self, "_dep_expander", None)
        if dep_expander is not None:
            dep_expander.set_expanded(True)
        rebuild_dep = getattr(self, "_rebuild_dependency_results", None)
        if callable(rebuild_dep):
            rebuild_dep()

        self._recalculate_dependent_filter_ids()
        if mid not in self._cached_dependents_by_uid:
            self.refresh_filter_ids()
        self._notify_filter_changed()

    def clear_dependency_filters(self) -> None:
        """Clear all active and excluded dependency filters."""
        self.active_dependency_filters.clear()
        self.excluded_dependency_filters.clear()
        self._cached_active_dependent_mod_uids.clear()
        self._cached_excluded_dependent_mod_uids.clear()
        self._dependency_mod_cache.clear()
        rebuild_dep = getattr(self, "_rebuild_dependency_results", None)
        if callable(rebuild_dep):
            rebuild_dep()
        self._notify_filter_changed()

    def _recalculate_dependent_filter_ids(self) -> None:
        """Combine the cached dependent sets with OR within the Dependencies group."""
        self._cached_active_dependent_mod_uids = set().union(
            *(
                self._cached_dependents_by_uid.get(uid, set())
                for uid in self.active_dependency_filters
            )
        )
        self._cached_excluded_dependent_mod_uids = set().union(
            *(
                self._cached_dependents_by_uid.get(uid, set())
                for uid in self.excluded_dependency_filters
            )
        )

    def reset_filters(self, _btn: Gtk.Button | None = None) -> None:
        """Reset all active advanced filters and update list view."""
        self.active_source_filters.clear()
        self.excluded_source_filters.clear()
        self.filter_has_dependents = False
        self.exclude_has_dependents = False
        self.filter_untagged = False
        self.exclude_untagged = False
        self.active_category_filters.clear()
        self.excluded_category_filters.clear()
        self.active_author_filters.clear()
        self.excluded_author_filters.clear()
        self.active_status_filters.clear()
        self.excluded_status_filters.clear()
        self.active_troubleshooting_filters.clear()
        self.excluded_troubleshooting_filters.clear()
        self.active_tag_filters.clear()
        self.excluded_tag_filters.clear()
        self.active_dependency_filters.clear()
        self.excluded_dependency_filters.clear()
        self._cached_active_dependent_mod_uids.clear()
        self._cached_excluded_dependent_mod_uids.clear()
        self._dependency_mod_cache.clear()
        self.show_hidden_tags = False
        self.filter_multiple_versions = False
        self.exclude_multiple_versions = False

        self.filter_can_be_updated = False
        self.exclude_can_be_updated = False
        self.filter_core_mods = False
        self.exclude_core_mods = False
        self.filter_utility_mods = False
        self.exclude_utility_mods = False
        self.filter_unsatisfied_deps = False
        self.exclude_unsatisfied_deps = False
        self.filter_needs_repair = False
        self.exclude_needs_repair = False

        self._filter_key_query = ""
        if self.filter_search_entry:
            self.filter_search_entry.set_text("")
        for s_entry in self.category_search_entries.values():
            s_entry.set_text("")
        if self.dep_search_entry:
            self.dep_search_entry.set_text("")
        self._on_clear_sql_query(notify=False)
        self._filter_cached_sets = None
        self.build_filter_panel_content()
        self._notify_filter_changed()

    def _get_sql_query_text(self) -> str:
        """Retrieves user query text from the multi-line text buffer or fallback entry."""
        if hasattr(self, "sql_buffer"):
            start = self.sql_buffer.get_start_iter()
            end = self.sql_buffer.get_end_iter()
            return self.sql_buffer.get_text(start, end, True).strip()
        if hasattr(self, "sql_entry"):
            return self.sql_entry.get_text().strip()
        return ""

    def _on_sql_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval in (
            Gdk.KEY_Return,
            Gdk.KEY_KP_Enter,
        ):
            self._on_execute_sql_query()
            return True
        return False

    def _create_sql_stubs_popover(self) -> Gtk.Popover:
        """Constructs an interactive popover with query templates and schema reference."""
        popover = Gtk.Popover()
        popover.set_size_request(320, 280)

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        main_box.set_margin_start(8)
        main_box.set_margin_end(8)
        main_box.set_margin_top(8)
        main_box.set_margin_bottom(8)

        # Tab Switcher
        stack = Gtk.Stack()
        stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        stack.set_vexpand(True)

        switcher = Gtk.StackSwitcher()
        switcher.set_stack(stack)
        switcher.set_halign(Gtk.Align.CENTER)
        main_box.append(switcher)

        # ── Page 1: Query Templates ──────────────────────────────────────────
        templates_scroll = Gtk.ScrolledWindow()
        templates_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        templates_scroll.set_vexpand(True)
        configure_touch_friendly_nested_scroller(templates_scroll)

        templates_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        templates_box.set_margin_top(4)
        templates_box.set_margin_bottom(4)

        templates: list[tuple[str, str, str]] = [
            (
                translate("ui.library.filter.sql_query.template_author"),
                "SELECT mod_uid FROM mod_metadata\nWHERE author LIKE '%AuthorName%'",
                "WHERE author LIKE '%AuthorName%'",
            ),
            (
                translate("ui.library.filter.sql_query.template_name"),
                "SELECT mod_uid FROM mod_metadata\nWHERE name LIKE '%Keyword%'",
                "WHERE name LIKE '%Keyword%'",
            ),
            (
                translate("ui.library.filter.sql_query.template_description"),
                "SELECT mod_uid FROM mod_metadata\nWHERE description LIKE '%Keyword%'",
                "WHERE description LIKE '%Keyword%'",
            ),
            (
                translate("ui.library.filter.sql_query.template_status"),
                "SELECT mod_uid FROM mod_profile_states\nWHERE status = 'Enabled'",
                "WHERE status = 'Enabled'",
            ),
            (
                translate("ui.library.filter.sql_query.template_disabled"),
                "SELECT mod_uid FROM mod_profile_states\nWHERE status = 'Disabled'",
                "WHERE status = 'Disabled'",
            ),
            (
                translate("ui.library.filter.sql_query.template_tag"),
                "SELECT m.mod_uid FROM mod_tags m\n"
                "JOIN user_tags t ON m.tag_id = t.tag_id\n"
                "WHERE t.name LIKE '%Tag%'",
                "JOIN user_tags ... WHERE t.name LIKE '%Tag%'",
            ),
            (
                translate("ui.library.filter.sql_query.template_large_files"),
                "SELECT DISTINCT mod_uid FROM mod_files\nWHERE size_kb > 100000",
                "WHERE size_kb > 100MB",
            ),
            (
                translate("ui.library.filter.sql_query.template_requires_mod"),
                "SELECT DISTINCT mod_uid FROM mod_requirements\n"
                "WHERE req_mod_name LIKE '%ArchiveXL%'",
                "WHERE req_mod_name LIKE '%ArchiveXL%'",
            ),
            (
                translate("ui.library.filter.sql_query.template_adult"),
                "SELECT mod_uid FROM mod_metadata\nWHERE contains_adult_content = 1",
                "WHERE contains_adult_content = 1",
            ),
        ]

        def _make_template_handler(sql: str) -> Callable[[Gtk.Button], None]:
            def _handler(_b: Gtk.Button) -> None:
                if hasattr(self, "sql_buffer"):
                    self.sql_buffer.set_text(sql)
                elif hasattr(self, "sql_entry"):
                    self.sql_entry.set_text(sql)
                popover.popdown()

            return _handler

        for title, sql_code, subtitle in templates:
            btn = Gtk.Button()
            btn.add_css_class("flat")
            btn.set_halign(Gtk.Align.FILL)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            btn_box.set_margin_start(4)
            btn_box.set_margin_end(4)
            btn_box.set_margin_top(4)
            btn_box.set_margin_bottom(4)

            t_lbl = Gtk.Label(label=title)
            t_lbl.set_halign(Gtk.Align.START)
            t_lbl.add_css_class("heading")
            btn_box.append(t_lbl)

            s_lbl = Gtk.Label(label=subtitle)
            s_lbl.set_halign(Gtk.Align.START)
            s_lbl.add_css_class("caption")
            s_lbl.add_css_class("dim-label")
            s_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            btn_box.append(s_lbl)

            btn.set_child(btn_box)
            btn.connect("clicked", _make_template_handler(sql_code))
            templates_box.append(btn)

        templates_scroll.set_child(templates_box)
        stack.add_titled(
            templates_scroll, "templates", translate("ui.library.filter.sql_query.tab_templates")
        )

        # ── Page 2: Schema Reference (Tables & Columns) ─────────────────────
        schema_scroll = Gtk.ScrolledWindow()
        schema_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        schema_scroll.set_vexpand(True)
        configure_touch_friendly_nested_scroller(schema_scroll)

        schema_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        schema_box.set_margin_top(4)
        schema_box.set_margin_bottom(4)

        hint_lbl = Gtk.Label(label=translate("ui.library.filter.sql_query.schema_hint"))
        hint_lbl.add_css_class("caption")
        hint_lbl.add_css_class("dim-label")
        hint_lbl.set_wrap(True)
        schema_box.append(hint_lbl)

        tables_data: list[tuple[str, list[str]]] = [
            (
                "mod_metadata",
                ["mod_uid", "name", "author", "version", "description", "category_id"],
            ),
            (
                "mod_profile_states",
                ["mod_uid", "file_name", "status", "profile_id"],
            ),
            (
                "mod_files",
                ["mod_uid", "file_id", "name", "version", "category_name", "size_kb"],
            ),
            (
                "downloaded_archives",
                ["mod_uid", "file_id", "file_name", "file_size", "status"],
            ),
            (
                "user_tags",
                ["tag_id", "name", "color", "description"],
            ),
            (
                "mod_tags",
                ["mod_uid", "tag_id"],
            ),
            (
                "mod_requirements",
                ["mod_uid", "req_mod_uid", "req_mod_name", "notes"],
            ),
            (
                "game_categories",
                ["category_id", "name"],
            ),
        ]

        def _insert_token(token: str) -> None:
            if hasattr(self, "sql_buffer"):
                self.sql_buffer.insert_at_cursor(token)
            elif hasattr(self, "sql_entry"):
                curr = self.sql_entry.get_text()
                pos = self.sql_entry.get_position()
                self.sql_entry.set_text(curr[:pos] + token + curr[pos:])

        for table_name, columns in tables_data:
            tbl_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            tbl_box.add_css_class("card")
            tbl_box.set_margin_bottom(2)

            t_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
            t_btn = Gtk.Button(label=table_name)
            t_btn.add_css_class("flat")
            t_btn.add_css_class("monospace")
            t_btn.connect("clicked", lambda _b, t=table_name: _insert_token(t))
            t_header.append(t_btn)
            tbl_box.append(t_header)

            cols_flow = Gtk.FlowBox()
            cols_flow.set_selection_mode(Gtk.SelectionMode.NONE)
            cols_flow.set_max_children_per_line(4)
            cols_flow.set_min_children_per_line(2)
            cols_flow.set_homogeneous(False)
            cols_flow.set_margin_start(4)
            cols_flow.set_margin_end(4)
            cols_flow.set_margin_bottom(4)

            for col in columns:
                col_btn = Gtk.Button(label=col)
                col_btn.add_css_class("flat")
                col_btn.add_css_class("caption")
                col_btn.add_css_class("monospace")
                col_btn.connect("clicked", lambda _b, c=col: _insert_token(c))
                cols_flow.append(col_btn)

            tbl_box.append(cols_flow)
            schema_box.append(tbl_box)

        schema_scroll.set_child(schema_box)
        stack.add_titled(
            schema_scroll, "schema", translate("ui.library.filter.sql_query.tab_schema")
        )

        main_box.append(stack)
        popover.set_child(main_box)
        return popover

    def _on_execute_sql_query(self, _widget: Any = None) -> None:
        query = self._get_sql_query_text()
        if not query:
            self._on_clear_sql_query()
            return

        generation = getattr(self, "_sql_query_generation", 0) + 1
        self._sql_query_generation = generation
        db_mgr = getattr(getattr(self.window, "manager", None), "db", None)

        def task() -> tuple[set[str], str | None]:
            if db_mgr is None:
                from dunamodmanager.core.config import config

                path = config.db_path
            else:
                path = db_mgr.db_path
            return execute_filter_query(path, query)

        def finished(result: tuple[set[str], str | None]) -> None:
            if not self._destroyed and generation == self._sql_query_generation:
                self._apply_sql_query_result(*result)

        run_in_background(task, finished, lambda err: finished((set(), str(err))))

    def _apply_sql_query_result(self, matched_ids: set[str], err: str | None) -> None:
        if err is not None:
            self.sql_status_lbl.set_text(
                translate("ui.library.filter.sql_query.error_prefix", error=err)
            )
            self.sql_status_lbl.remove_css_class("dim-label")
            self.sql_status_lbl.add_css_class("error")
            self.sql_status_lbl.set_visible(True)
            return

        self.sql_matched_ids = matched_ids
        self.sql_status_lbl.set_text(
            translate_plural(
                "ui.library.filter.sql_query.matched_count",
                count=len(matched_ids),
            )
        )
        self.sql_status_lbl.remove_css_class("error")
        self.sql_status_lbl.add_css_class("dim-label")
        self.sql_status_lbl.set_visible(True)
        GLib.idle_add(lambda: (self._notify_filter_changed(), GLib.SOURCE_REMOVE)[1])

    def _on_clear_sql_query(self, _widget: Any = None, notify: bool = True) -> None:
        self._sql_query_generation = getattr(self, "_sql_query_generation", 0) + 1
        self.sql_matched_ids = None
        if hasattr(self, "sql_buffer"):
            self.sql_buffer.set_text("")
        if hasattr(self, "sql_entry"):
            self.sql_entry.set_text("")
        if hasattr(self, "sql_status_lbl"):
            self.sql_status_lbl.set_text("")
            self.sql_status_lbl.set_visible(False)
        if notify:
            GLib.idle_add(lambda: (self._notify_filter_changed(), GLib.SOURCE_REMOVE)[1])

    def apply_updates_available_filter(self) -> None:
        """Apply the 'Updates available' filter (setting it to Included)."""
        self.filter_can_be_updated = True
        self.exclude_can_be_updated = False
        self._filter_cached_sets = None
        self.build_filter_panel_content()
        self._notify_filter_changed()

    def toggle_expand_all_filters(self, _btn: Gtk.Button | None = None) -> None:
        """Toggle expanding or collapsing all filter accordion groups."""
        if not self._filter_expanders:
            return
        any_expanded = any(
            exp.get_expanded() for exp in self._filter_expanders if exp.get_visible()
        )
        new_state = not any_expanded
        if new_state:
            for populator in list(self._deferred_filter_populators.values()):
                populator()
            self._deferred_filter_populators.clear()
        for exp in self._filter_expanders:
            exp.set_expanded(new_state)
        next_icon_name = icons.COLLAPSE_ALL_FILTERS if new_state else icons.EXPAND_ALL_FILTERS
        self.filter_expand_all_btn.set_child(icons.create_symbolic_icon(next_icon_name))

    def on_filter_key_search_changed(self, entry: Gtk.SearchEntry | str | None = None) -> None:
        """Filter filter key rows by search term across all populated categories."""
        if isinstance(entry, str):
            q = entry.strip().lower()
        elif entry is not None and hasattr(entry, "get_text"):
            q = entry.get_text().strip().lower()
        elif self.filter_search_entry:
            q = self.filter_search_entry.get_text().strip().lower()
        else:
            q = ""
        self._filter_key_query = q
        if q:
            for exp, populator in list(self._deferred_filter_populators.items()):
                if exp not in self._facet_searchers:
                    populator()
        for row, text, expander in self._filter_item_rows:
            if expander in self._facet_searchers:
                continue
            if not q or q in text:
                row.set_visible(True)
                if q:
                    expander.set_visible(True)
                    expander.set_expanded(True)
            else:
                row.set_visible(False)
        for search_fn in self._facet_searchers.values():
            search_fn()

    def _clear_filter_groups_widgets(self) -> None:
        """Remove dynamic filter accordion widgets and dispose detached GClosure subtrees."""
        root = self.get_root()
        if isinstance(root, Gtk.Window):
            focus = root.get_focus()
            if focus is not None and (
                focus is self.filter_groups_box or focus.is_ancestor(self.filter_groups_box)
            ):
                root.set_focus(None)
        while child := self.filter_groups_box.get_first_child():
            self.filter_groups_box.remove(child)
            if child.get_parent() is None:
                dispose_detached_subtree(child)
        self._count_badges.clear()
        self._filter_item_rows = []
        self._filter_expanders = []
        self._deferred_filter_populators = {}
        self._facet_searchers = {}
        self.category_search_entries.clear()
        self.dep_search_entry = None
        self._dep_expander = None
        self._rebuild_dependency_results = None

    def refresh_filter_ids(self) -> None:
        """Load dependency, tier, maintenance and tag metadata off the main loop."""
        if self._destroyed:
            return
        game_name = config.get_active_game_id()
        list_store = getattr(self.window, "list_store", None)
        if list_store is None:
            return
        self._metadata_generation += 1
        generation = self._metadata_generation
        if self._metadata_game_id != game_name:
            prev_game_id = self._metadata_game_id
            self._metadata_game_id = game_name
            self._cached_core_ids.clear()
            self._cached_utility_ids.clear()
            self._cached_unsatisfied_ids.clear()
            self._cached_has_dependents_ids.clear()
            self._cached_dependents_by_uid.clear()
            self._cached_active_dependent_mod_uids.clear()
            self._cached_excluded_dependent_mod_uids.clear()
            if prev_game_id is not None:
                self._dependency_mod_cache.clear()
                if self.get_root() is not None and not self.get_mapped():
                    self._clear_filter_groups_widgets()
                    self._content_dirty = True
                    self._counts_dirty = True
            self._available_tags = []
            self._filter_cached_sets = None

        local_ids = {
            str(it.mod_uid)
            for i in range(list_store.get_n_items())
            if (it := list_store.get_item(i)) and getattr(it, "mod_uid", None)
        }
        target_ids = local_ids | self.active_dependency_filters | self.excluded_dependency_filters
        window_manager = getattr(self.window, "manager", None)

        def _task():
            from contextlib import ExitStack

            with ExitStack() as stack:
                manager = window_manager
                if manager is None:
                    manager = stack.enter_context(ModManager())
                core_ids = (
                    manager.get_core_mod_uids(game_name, local_mods=local_ids)
                    if local_ids
                    else set()
                )
                util_ids = (
                    manager.get_utility_mod_uids(game_name, local_mods=local_ids)
                    if local_ids
                    else set()
                )
                unsat_ids = (
                    manager.get_unsatisfied_mod_uids(game_name, local_mods=local_ids)
                    if local_ids
                    else set()
                )
                dependents = manager.get_dependents_for_mods_batch(game_name, sorted(target_ids))
                tags = manager.get_tags(game_name)
                dependent_ids = {
                    uid: {
                        str(mod["mod_uid"])
                        for mod in dependents.get(uid, [])
                        if mod.get("mod_uid")
                        and str(mod["mod_uid"]) in local_ids
                        and str(mod["mod_uid"]) != uid
                    }
                    for uid in target_ids
                }
                return core_ids, util_ids, unsat_ids, dependent_ids, tags

        def _is_current() -> bool:
            return (
                not self._destroyed
                and generation == self._metadata_generation
                and game_name == config.get_active_game_id()
            )

        def _success(res):
            if not _is_current():
                return
            core_ids, util_ids, unsat_ids, dependents, tags = res
            self._cached_core_ids = core_ids
            self._cached_utility_ids = util_ids
            self._cached_unsatisfied_ids = unsat_ids
            self._cached_dependents_by_uid = dependents
            self._cached_has_dependents_ids = {uid for uid, ids in dependents.items() if ids}
            self._recalculate_dependent_filter_ids()
            if self._available_tags != tags:
                self._available_tags = tags
                self._filter_cached_sets = None
                self.build_filter_panel_content(refresh_metadata=False)
            if self._has_metadata_dependent_filters():
                self._notify_filter_changed()
            elif self.get_mapped():
                self.update_mod_count_header()
            else:
                self._counts_dirty = True

        def _error(error: Exception) -> None:
            if _is_current():
                logger.error("Failed to refresh library filter metadata: %s", error, exc_info=error)

        run_in_background(_task, _success, _error)

    def refresh_unsatisfied_ids(self) -> None:
        """Asynchronously recalculate unsatisfied mod IDs for active game and update filter."""
        self.refresh_filter_ids()

    def filter_mod_func(self, list_item: Any) -> bool:
        """Filter function combining text search and advanced filters."""
        return match_mod(self, list_item)
