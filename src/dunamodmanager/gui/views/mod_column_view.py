from __future__ import annotations

import logging
import time
import weakref
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from gi.repository import Gdk, Gio, GLib, GObject, Graphene, Gtk  # type: ignore

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.paned_touch import has_active_modal_dialog, is_interactive_target

logger = logging.getLogger(__name__)

COLUMN_I18N_KEYS: dict[str, str] = {
    "Status": "ui.library.columns.status",
    "Title": "ui.library.columns.title",
    "Version": "ui.library.columns.version",
    "Author": "ui.library.columns.author",
    "Categories": "ui.library.columns.categories",
    "Updated": "ui.library.columns.updated",
    "Downloaded": "ui.library.columns.downloaded",
}

_MIN_RESIZABLE_COLUMN_WIDTH = 30

COLUMN_CONFIG: dict[str, dict[str, Any]] = {
    "Status": {"min": 80, "default": 80, "prop": "status"},
    "Title": {"min": 200, "default": 320, "prop": "title"},
    "Version": {"min": _MIN_RESIZABLE_COLUMN_WIDTH, "default": 75, "prop": "active_version"},
    "Author": {"min": _MIN_RESIZABLE_COLUMN_WIDTH, "default": 90, "prop": "author"},
    "Categories": {"min": _MIN_RESIZABLE_COLUMN_WIDTH, "default": 85, "prop": "categories"},
    "Updated": {"min": _MIN_RESIZABLE_COLUMN_WIDTH, "default": 75, "prop": "update_date"},
    "Downloaded": {
        "min": _MIN_RESIZABLE_COLUMN_WIDTH,
        "default": 75,
        "prop": "active_download_date",
    },
}

MOD_ROW_HEIGHT: int = 38
_COALESCE_REORDER_MIN_ITEMS: int = 64
_COALESCE_REORDER_MAX_PREFIX: int = 220


class _CoalescingListModel(GObject.Object, Gio.ListModel):
    """Shape large filter and sort notifications so GTK can reuse realized cells."""

    def __init__(self, inner: Gio.ListModel) -> None:
        super().__init__()
        self._inner: Gio.ListModel = inner
        self._handler_id: int = inner.connect("items-changed", self._on_inner_changed)
        self._selection_model_ref: weakref.ref[Gtk.MultiSelection] | None = None
        self._hidden_range: tuple[int, int] | None = None

    def set_selection_model(self, selection_model: Gtk.MultiSelection | None) -> None:
        self._selection_model_ref = (
            weakref.ref(selection_model) if selection_model is not None else None
        )

    def cleanup(self) -> None:
        handler_id = getattr(self, "_handler_id", 0)
        inner = getattr(self, "_inner", None)
        if handler_id and inner is not None:
            try:
                if inner.handler_is_connected(handler_id):
                    inner.disconnect(handler_id)
            except Exception as e:
                logger.debug("Failed disconnecting coalescing model handler %s: %s", handler_id, e)
        self._handler_id = 0
        self._selection_model_ref = None
        self._hidden_range = None

    def _collect_preserved_selection(
        self,
        sel_model: Gtk.MultiSelection | None,
        position: int,
        removed: int,
        added: int,
        n_old: int,
    ) -> list[int]:
        if sel_model is None:
            return []
        sel = sel_model.get_selection()
        if sel.is_empty():
            return []
        preserved: list[int] = []
        min_sel = sel.get_minimum()
        max_sel = sel.get_maximum()
        if min_sel < position:
            for idx in range(min_sel, min(position, max_sel + 1)):
                if sel_model.is_selected(idx):
                    preserved.append(idx)
        tail_start = position + removed
        if max_sel >= tail_start and tail_start < n_old:
            shift = added - removed
            for idx in range(max(tail_start, min_sel), min(n_old, max_sel + 1)):
                if sel_model.is_selected(idx):
                    preserved.append(idx + shift)
        return preserved

    @staticmethod
    def _restore_selection(sel_model: Gtk.MultiSelection | None, indices: list[int]) -> None:
        if not indices or sel_model is None:
            return
        restore = Gtk.Bitset.new_empty()
        for idx in indices:
            restore.add(idx)
        sel_model.set_selection(restore, restore)

    def _replace_then_insert(
        self, position: int, removed: int, added: int, first_added: int
    ) -> None:
        insert_at = position + first_added
        remaining = added - first_added
        self._hidden_range = (insert_at, remaining)
        try:
            self.items_changed(position, removed, first_added)
        finally:
            self._hidden_range = None
        self.items_changed(insert_at, 0, remaining)

    def _on_inner_changed(
        self,
        _model: Gio.ListModel,
        position: int,
        removed: int,
        added: int,
    ) -> None:
        if removed > 0 and added > 0 and max(removed, added) >= _COALESCE_REORDER_MIN_ITEMS:
            sel_model = (
                self._selection_model_ref() if self._selection_model_ref is not None else None
            )
            if 0 < position < _COALESCE_REORDER_MAX_PREFIX and removed == added:
                # Normalizing the unchanged prefix lets GTK reuse realized rows on sorts.
                replaced = position + removed
                preserved = self._collect_preserved_selection(
                    sel_model, position, removed, added, replaced
                )
                self.items_changed(0, replaced, replaced)
                self._restore_selection(sel_model, preserved)
                return
            if removed > added:
                n_new = self._inner.get_n_items()
                if sel_model is not None and sel_model.get_selection().get_size_in_range(
                    position, position + removed - 1
                ):
                    # GTK can carry selection by item identity through a single replacement.
                    self.items_changed(position, removed, added)
                    return
                if n_new < _COALESCE_REORDER_MIN_ITEMS:
                    # Return cells to the ordered pools before binding the few remaining rows.
                    n_old = n_new + removed - added
                    preserved = self._collect_preserved_selection(
                        sel_model, position, removed, added, n_old
                    )
                    self._replace_then_insert(0, n_old, n_new, 0)
                    self._restore_selection(sel_model, preserved)
                    return
                if added >= _COALESCE_REORDER_MIN_ITEMS and removed > n_new:
                    # Keep the leading matches realized and release discarded rows before
                    # binding the rest.
                    self._replace_then_insert(position, removed, added, added // 2)
                    return
        self.items_changed(position, removed, added)

    def do_get_item_type(self) -> Any:
        return self._inner.get_item_type()

    def do_get_n_items(self) -> int:
        hidden_range = self._hidden_range
        return self._inner.get_n_items() - (hidden_range[1] if hidden_range is not None else 0)

    def do_get_item(self, position: int) -> GObject.Object | None:
        hidden_range = self._hidden_range
        if hidden_range is not None and position >= hidden_range[0]:
            position += hidden_range[1]
        return self._inner.get_item(position)


class ModColumnView(Gtk.Box):
    """Composite container managing the mod table Gtk.ColumnView, data models, and columns."""

    column_objects: dict[str, Gtk.ColumnViewColumn]
    _column_objects: dict[str, Gtk.ColumnViewColumn]
    column_view: Gtk.ColumnView
    list_store: Gio.ListStore
    filter: Gtk.CustomFilter
    filter_model: Gtk.FilterListModel
    sort_model: Gtk.SortListModel
    selection_model: Gtk.MultiSelection
    _resize_spacer: Gtk.ColumnViewColumn
    col_scroll: Gtk.ScrolledWindow
    _active_mod_popover: Gtk.PopoverMenu | None = None
    _mod_popover_map_hid: int = 0
    _mod_popover_adj: Gtk.Adjustment | None = None
    _mod_popover_adj_hid: int = 0
    _mod_popover_resize_idle_id: int = 0
    _mod_popover_synced_upper: float = -1.0
    _status_popover: Gtk.PopoverMenu | None = None
    _status_popover_closed_hid: int = 0
    _status_popover_anchor_ref: weakref.ref[Gtk.MenuButton] | None = None
    _save_ui_state_timer_id: int = 0
    _populate_generation_id: int = 0
    _populate_idle_source_id: int = 0
    _current_search_query: str = ""

    def __init__(self, window: Any = None, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.window = window

        self._active_mod_popover = None
        self._mod_popover_map_hid = 0
        self._mod_popover_adj = None
        self._mod_popover_adj_hid = 0
        self._mod_popover_resize_idle_id = 0
        self._mod_popover_synced_upper = -1.0
        self._status_popover = None
        self._status_popover_closed_hid = 0
        self._status_popover_anchor_ref = None
        self._save_ui_state_timer_id = 0
        self._ensure_lifecycle_hooks()
        self._populate_generation_id = 0
        self._populate_idle_source_id = 0
        self._current_search_query = ""
        self._cell_factories: list[tuple[str, Gtk.SignalListItemFactory]] = []
        self._factory_signal_handlers: list[tuple[Gtk.SignalListItemFactory, int]] = []
        self.column_objects = {}
        self._column_objects = self.column_objects

        self.setup_column_view(window)

    def _schedule_save_ui_state(self) -> None:
        """Debounce saving UI state to disk during interactive column width dragging."""
        if getattr(self, "_save_ui_state_timer_id", 0) != 0:
            try:
                GLib.source_remove(self._save_ui_state_timer_id)
            except Exception as e:
                logger.debug("Failed to remove save_ui_state timer: %s", e)
            self._save_ui_state_timer_id = 0

        def _do_save() -> bool:
            self._save_ui_state_timer_id = 0
            config.save_ui_state()
            return False

        self._save_ui_state_timer_id = GLib.timeout_add(300, _do_save)

    def setup_column_view(self, window: Any = None) -> None:
        """Initialize models, factories, columns, and scrolled window container."""
        self._cancel_progressive_load()
        self._dismiss_context_menu()
        if window is not None:
            self.window = window

        if hasattr(self, "col_scroll") and self.col_scroll and self.col_scroll.get_parent() == self:
            self.remove(self.col_scroll)

        self._disconnect_factory_handlers()
        self._clear_cell_pools()
        self._cell_factories.clear()
        self.column_objects.clear()
        old_display = getattr(self, "_display_model", None)
        if old_display is not None:
            old_display.cleanup()
            self._display_model = None
        self.list_store = Gio.ListStore.new(ModItem)

        # Filter model
        # 1. Native C StringFilter for text search
        search_expr = Gtk.PropertyExpression.new(ModItem, None, "search_index")
        self.search_filter = Gtk.StringFilter.new(search_expr)
        self.search_filter.set_match_mode(Gtk.StringFilterMatchMode.SUBSTRING)
        self.search_filter.set_ignore_case(False)

        # 2. Facet filter (CustomFilter)
        filter_func = getattr(self.window, "filter_mod_func", None) if self.window else None
        self.filter = Gtk.CustomFilter.new(filter_func if filter_func else None)

        # 3. Composite EveryFilter combining native string filter and facet filters
        self.every_filter = Gtk.EveryFilter.new()
        self.every_filter.append(self.search_filter)
        self.every_filter.append(self.filter)

        # Wire up models:
        # list_store -> sort_model -> filter_model -> _display_model -> selection_model
        # Having sort_model wrap list_store ensures that sorting is performed once on
        # the underlying data or on explicit column header reordering, completely avoiding
        # expensive re-sorting of items on every search keystroke or filter toggle.
        self.sort_model = Gtk.SortListModel.new(self.list_store, None)
        self.filter_model = Gtk.FilterListModel.new(self.sort_model, self.every_filter)
        self._display_model: _CoalescingListModel | None = _CoalescingListModel(self.filter_model)

        # Selection model
        self.selection_model = Gtk.MultiSelection.new(self._display_model)
        self._display_model.set_selection_model(self.selection_model)
        if self.window and hasattr(self.window, "on_selection_changed"):
            self.selection_model.connect("selection-changed", self.window.on_selection_changed)

        self.column_view = Gtk.ColumnView.new(self.selection_model)
        if self.window and hasattr(self.window, "on_row_activated"):
            self.column_view.connect("activate", self.window.on_row_activated)
        self.column_view.add_css_class("data-table")
        self.column_view.set_show_row_separators(True)
        self.column_view.set_show_column_separators(False)
        self.column_view.set_reorderable(True)

        # 1. Create all columns
        self.add_status_column()
        self.add_text_column("Title", "title")
        self.add_text_column("Version", "active_version")
        self.add_text_column("Author", "author")
        self.add_text_column("Categories", "categories")
        self.add_text_column("Updated", "update_date")
        self.add_text_column("Downloaded", "active_download_date")

        # 2. Append in saved order
        default_order = list(COLUMN_I18N_KEYS)
        # Recover titles saved by older versions in the current locale.
        legacy_ids = {translate(COLUMN_I18N_KEYS[col_id]): col_id for col_id in default_order}

        def canonical_id(value: str) -> str:
            return value if value in self.column_objects else legacy_ids.get(value, value)

        stored_order = config.ui_state.get("columns_order", default_order)
        saved_ids = [canonical_id(value) for value in stored_order]
        saved_order = [
            col_id
            for col_id in dict.fromkeys(saved_ids + default_order)
            if col_id in self.column_objects
        ]
        if "columns_order" in config.ui_state and saved_order != stored_order:
            config.ui_state["columns_order"] = saved_order
            self._schedule_save_ui_state()

        for col_name in saved_order:
            self.column_view.append_column(self.column_objects[col_name])

        # GTK only lets a column start a resize when another column follows it in
        # the model. A hidden column keeps the last resize handle without drawing a cell.
        self._resize_spacer = Gtk.ColumnViewColumn(visible=False)
        self.column_view.append_column(self._resize_spacer)

        # Wire up native sorting
        sorter = self.column_view.get_sorter()
        self.sort_model.set_sorter(sorter)

        if sorter:
            sorter.connect("changed", self._on_sort_changed)
            stored_sort_col = config.ui_state.get("sort_column", "Status")
            saved_sort_col = canonical_id(stored_sort_col)
            if saved_sort_col not in self.column_objects:
                saved_sort_col = "Status"
            if saved_sort_col != stored_sort_col:
                config.ui_state["sort_column"] = saved_sort_col
                self._schedule_save_ui_state()
            saved_sort_dir = config.ui_state.get("sort_direction", int(Gtk.SortType.ASCENDING))
            if saved_sort_col in self.column_objects:
                col = self.column_objects[saved_sort_col]
                if (
                    col
                    and col.get_sorter() is not None
                    and hasattr(self.column_view, "sort_by_column")
                ):
                    try:
                        if saved_sort_dir is not None:
                            sort_type = Gtk.SortType(saved_sort_dir)
                        else:
                            sort_type = Gtk.SortType.ASCENDING
                        self.column_view.sort_by_column(col, sort_type)
                    except Exception as e:
                        logger.debug("Failed to restore column sort order: %s", e)

        self.column_view.get_columns().connect("items-changed", self._on_columns_reordered)

        # Scrolled window
        self.col_scroll = Gtk.ScrolledWindow()
        self.col_scroll.add_css_class("mod-table-scroll")
        self.col_scroll.set_child(self.column_view)
        self.col_scroll.set_hexpand(True)
        self.col_scroll.set_vexpand(True)
        self.col_scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        # Right-click context menu gesture on column view (unified table-level hit testing)
        right_click_gesture = Gtk.GestureClick.new()
        right_click_gesture.set_button(3)
        right_click_gesture.connect("pressed", self._on_column_view_right_click)
        self.column_view.add_controller(right_click_gesture)

        long_press = Gtk.GestureLongPress(touch_only=True)
        long_press.connect("begin", self._on_column_view_long_press_begin)
        long_press.connect("pressed", self._on_column_view_long_press)
        self.column_view.add_controller(long_press)
        self._long_press_gesture = long_press

        context_shortcuts = Gtk.ShortcutController(scope=Gtk.ShortcutScope.MANAGED)
        for trigger in ("Menu", "<Shift>F10"):
            context_shortcuts.add_shortcut(
                Gtk.Shortcut.new(
                    Gtk.ShortcutTrigger.parse_string(trigger),
                    Gtk.CallbackAction.new(self._on_context_shortcut),
                )
            )
        self.column_view.add_controller(context_shortcuts)

        key_capture = Gtk.EventControllerKey.new()
        key_capture.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_capture.connect("key-pressed", self._on_column_view_key_pressed)
        self.column_view.add_controller(key_capture)

        bg_click_gesture = Gtk.GestureClick.new()
        bg_click_gesture.set_button(1)
        bg_click_gesture.connect("pressed", self._on_col_scroll_clicked)
        self.col_scroll.add_controller(bg_click_gesture)

        file_list_type = getattr(Gdk, "FileList", None)
        if file_list_type and hasattr(Gtk, "DropTarget"):
            drop_target = Gtk.DropTarget.new(file_list_type, Gdk.DragAction.COPY)
            drop_target.connect("enter", self._on_drag_enter)
            drop_target.connect("leave", self._on_drag_leave)
            drop_target.connect("drop", self._on_drag_drop)
            self.col_scroll.add_controller(drop_target)

        self.append(self.col_scroll)

    def _ensure_lifecycle_hooks(self) -> None:
        """Register destruction cleanup once so pending timers never fire after teardown."""
        if getattr(self, "_lifecycle_hooks_connected", False):
            return
        self._lifecycle_hooks_connected = True
        self._is_destroyed = False
        self.connect("destroy", self._on_view_destroy)

    def _disconnect_factory_handlers(self) -> None:
        """Disconnect signal handlers on cell factories to release bound window references."""
        for factory, handler_id in getattr(self, "_factory_signal_handlers", ()):
            try:
                if factory.handler_is_connected(handler_id):
                    factory.disconnect(handler_id)
            except Exception as e:
                logger.debug("Failed disconnecting cell factory handler %s: %s", handler_id, e)
        if hasattr(self, "_factory_signal_handlers"):
            self._factory_signal_handlers.clear()

    def _clear_cell_pools(self) -> None:
        """Release cell widgets and clear window back-references to avoid teardown leaks."""
        for _prop, factory in getattr(self, "_cell_factories", ()):
            if date_column := getattr(factory, "_date_column", None):
                date_column.clear()
            for pool_attr in ("_status_cell_pool", "_text_cell_pool"):
                pool = getattr(factory, pool_attr, None)
                if isinstance(pool, list):
                    for widget in pool:
                        widget._list_item = None
                        widget._window = None
                        split_btn = (
                            widget.get_first_child() if hasattr(widget, "get_first_child") else None
                        )
                        if split_btn is not None and hasattr(split_btn, "_window"):
                            split_btn._window = None
                    pool.clear()

    def _on_view_destroy(self, _widget: Any = None) -> None:
        """Cancel all pending timers and mark the view destroyed."""
        self._is_destroyed = True
        self._cancel_progressive_load()
        self._dismiss_context_menu()
        if self._mod_popover_adj is not None:
            if self._mod_popover_adj_hid and self._mod_popover_adj.handler_is_connected(
                self._mod_popover_adj_hid
            ):
                self._mod_popover_adj.disconnect(self._mod_popover_adj_hid)
            self._mod_popover_adj_hid = 0
            self._mod_popover_adj = None
        if self._active_mod_popover is not None:
            if self._mod_popover_map_hid and self._active_mod_popover.handler_is_connected(
                self._mod_popover_map_hid
            ):
                self._active_mod_popover.disconnect(self._mod_popover_map_hid)
            self._mod_popover_map_hid = 0
            if self._active_mod_popover.get_parent() is not None:
                self._active_mod_popover.unparent()
            self._active_mod_popover = None
        if self._status_popover is not None:
            if self._status_popover_closed_hid and self._status_popover.handler_is_connected(
                self._status_popover_closed_hid
            ):
                self._status_popover.disconnect(self._status_popover_closed_hid)
            self._status_popover_closed_hid = 0
            if self._status_popover.get_parent() is not None:
                self._status_popover.unparent()
            self._status_popover = None
        self._status_popover_anchor_ref = None
        display_model = getattr(self, "_display_model", None)
        if display_model is not None:
            display_model.cleanup()
            self._display_model = None
        self._disconnect_factory_handlers()
        self._clear_cell_pools()
        self._cell_factories.clear()
        timer_id = getattr(self, "_save_ui_state_timer_id", 0)
        if timer_id != 0:
            try:
                GLib.source_remove(timer_id)
            except Exception as e:
                logger.debug("Failed to remove save_ui_state timer on destroy: %s", e)
            self._save_ui_state_timer_id = 0

    def _cancel_progressive_load(self) -> None:
        """Cancel any running progressive chunk load."""
        self._populate_generation_id = getattr(self, "_populate_generation_id", 0) + 1
        if getattr(self, "_populate_idle_source_id", 0) != 0:
            try:
                GLib.source_remove(self._populate_idle_source_id)
            except Exception as e:
                logger.debug("Failed to remove populate_idle timer: %s", e)
            self._populate_idle_source_id = 0

    def clear_items(self) -> None:
        """Clear all items from list store and cancel pending progressive loads."""
        self._ensure_lifecycle_hooks()
        self._dismiss_context_menu()
        self._cancel_progressive_load()
        if hasattr(self, "selection_model") and self.selection_model:
            self.selection_model.unselect_all()
        if hasattr(self, "list_store") and self.list_store:
            n = self.list_store.get_n_items()
            if n > 0:
                self.list_store.splice(0, n, [])

    def populate_items(
        self,
        items: Sequence[Any],
        progressive: bool = True,
        initial_count: int = 12,
        chunk_size: int = 18,
        on_chunk_added: Callable[[list[ModItem]], None] | None = None,
        on_finished: Callable[[], None] | None = None,
        item_factory: Callable[[Any], ModItem] | None = None,
    ) -> None:
        """Populate the model synchronously or in bounded progressive main-loop chunks."""
        self._ensure_lifecycle_hooks()
        self._cancel_progressive_load()
        if getattr(self, "_is_destroyed", False):
            return
        if hasattr(self, "selection_model") and self.selection_model:
            self.selection_model.unselect_all()

        generation = self._populate_generation_id
        total = len(items)

        def _materialize(raw_slice: Sequence[Any]) -> list[ModItem]:
            if item_factory is not None:
                return [item_factory(raw_item) for raw_item in raw_slice]
            return list(raw_slice)

        def _aborted() -> bool:
            return generation != self._populate_generation_id or getattr(
                self, "_is_destroyed", False
            )

        effective_initial = max(1, initial_count)
        current_n = self.list_store.get_n_items()
        if not progressive or (current_n <= 80 and total <= effective_initial):
            batch = _materialize(items)
            self.list_store.splice(0, current_n, batch)
            if _aborted():
                return
            if on_chunk_added and batch:
                on_chunk_added(batch)
            if _aborted():
                return
            if on_finished:
                on_finished()
            return

        if current_n > 80:
            # Drop offscreen tail past GTK's cached row pool first, then drain
            # remaining pooled items in bounded chunks before mounting new rows.
            if current_n > 220:
                self.list_store.splice(220, current_n - 220, [])
            else:
                cut = min(80, current_n)
                self.list_store.splice(current_n - cut, cut, [])
            if _aborted():
                return
            first_end = 0
            clearing = self.list_store.get_n_items() > 0
        elif current_n > 0:
            self.list_store.splice(0, current_n, [])
            if _aborted():
                return
            first_end = 0
            clearing = False
        else:
            first_end = min(effective_initial, total)
            first_batch = _materialize(items[:first_end])
            self.list_store.splice(0, 0, first_batch)
            if _aborted():
                return
            if on_chunk_added and first_batch:
                on_chunk_added(first_batch)
            if _aborted():
                return
            clearing = False

        # Keep each idle chunk small enough to avoid blocking main-loop frames (~16ms budget)
        # while ramping up once GTK's visible/cached row pool has warmed.
        state = {
            "offset": first_end,
            "batch_size": effective_initial if first_end == 0 else max(1, chunk_size),
            "after_initial": first_end == 0,
            "clearing": clearing,
        }

        def _chunk_tick() -> bool:
            if _aborted():
                self._populate_idle_source_id = 0
                return False

            if state["clearing"]:
                rem_n = self.list_store.get_n_items()
                if rem_n > 0:
                    cut = min(64, rem_n)
                    self.list_store.splice(rem_n - cut, cut, [])
                    if _aborted():
                        self._populate_idle_source_id = 0
                        return False
                if self.list_store.get_n_items() > 0:
                    return True
                state["clearing"] = False
                if total == 0:
                    self._populate_idle_source_id = 0
                    if on_finished:
                        on_finished()
                    return False
                return True

            t0 = time.perf_counter()
            start = state["offset"]
            end = min(start + state["batch_size"], total)
            batch = _materialize(items[start:end])
            self.list_store.splice(self.list_store.get_n_items(), 0, batch)

            if _aborted():
                self._populate_idle_source_id = 0
                return False
            if on_chunk_added and batch:
                on_chunk_added(batch)
            if _aborted():
                self._populate_idle_source_id = 0
                return False

            state["offset"] = end
            if end >= total:
                self._populate_idle_source_id = 0
                if on_finished:
                    on_finished()
                return False

            if state["after_initial"]:
                state["after_initial"] = False
                state["batch_size"] = max(1, chunk_size)
                return True

            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            max_cap = max(96, chunk_size) if end >= 220 else max(32, chunk_size)
            if elapsed_ms > 20.0:
                state["batch_size"] = max(8, state["batch_size"] // 2)
            elif elapsed_ms > 13.0:
                state["batch_size"] = max(12, int(state["batch_size"] * 0.8))
            elif elapsed_ms < 6.0:
                state["batch_size"] = min(
                    max_cap, max(state["batch_size"] + 4, int(state["batch_size"] * 1.5))
                )
            return True

        self._populate_idle_source_id = GLib.idle_add(
            _chunk_tick, priority=GLib.PRIORITY_DEFAULT_IDLE
        )

    def set_search_query(self, query: str) -> None:
        """Update native C string filter query without re-evaluating facet filters."""
        q = query.strip().lower() if query else ""
        if q == getattr(self, "_current_search_query", None):
            return
        self._current_search_query = q
        self.search_filter.set_search(q if q else None)

    def _on_drag_enter(self, _target: Any, _x: float, _y: float) -> Gdk.DragAction:
        self.add_css_class("mod-drop-highlight")
        return Gdk.DragAction.COPY

    def _on_drag_leave(self, _target: Any) -> None:
        self.remove_css_class("mod-drop-highlight")

    def _on_drag_drop(self, _target: Any, value: Any, _x: float, _y: float) -> bool:
        self.remove_css_class("mod-drop-highlight")
        if not value:
            return False
        files_getter = getattr(value, "get_files", None)
        if callable(files_getter):
            res = files_getter()
            gfiles = res if isinstance(res, (list, tuple)) else []
        elif isinstance(value, (list, tuple)):
            gfiles = value
        else:
            return False

        paths: list[Path] = []
        for f in gfiles:
            p = f.get_path() if hasattr(f, "get_path") else str(f)
            if p:
                paths.append(Path(p))

        if paths and self.window and hasattr(self.window, "mod_actions"):
            self.window.mod_actions.ingest_paths_in_background(paths)
            return True
        return False

    def _on_columns_reordered(
        self, list_model: Any, position: int, removed: int, added: int
    ) -> None:
        new_order = []
        for i in range(list_model.get_n_items()):
            col = list_model.get_item(i)
            col_id = getattr(col, "_col_id", None)
            if col_id:
                new_order.append(col_id)
        config.ui_state["columns_order"] = new_order
        config.save_ui_state()

    def _on_sort_changed(self, sorter: Any, change: Any) -> None:
        col = sorter.get_primary_sort_column()
        if col:
            config.ui_state["sort_column"] = col._col_id
            config.ui_state["sort_direction"] = int(sorter.get_primary_sort_order())
            self._schedule_save_ui_state()

    def add_text_column(self, title: str, prop: str) -> None:
        """Create and configure a text-based column with sorting and resize handling."""
        from dunamodmanager.gui.views.text_cells import (
            DATE_COLUMN_PROPERTIES,
            DateColumnCells,
            bind_text_cell,
            setup_text_cell,
            teardown_text_cell,
            unbind_text_cell,
        )

        col_cfg = COLUMN_CONFIG.get(title, {"min": _MIN_RESIZABLE_COLUMN_WIDTH, "default": 75})
        min_w = col_cfg["min"]
        default_w = col_cfg["default"]
        saved_widths = config.ui_state.get("column_widths_v5", {})
        width = max(min_w, saved_widths.get(title, default_w))
        date_cells = DateColumnCells(width) if prop in DATE_COLUMN_PROPERTIES else None

        factory = Gtk.SignalListItemFactory()
        if date_cells is not None:
            factory._date_column = date_cells
        self._factory_signal_handlers.extend(
            [
                (factory, factory.connect("setup", setup_text_cell, prop, self.window)),
                (factory, factory.connect("bind", bind_text_cell, prop, self.window)),
                (factory, factory.connect("unbind", unbind_text_cell, prop)),
                (factory, factory.connect("teardown", teardown_text_cell, prop)),
            ]
        )
        self._cell_factories.append((prop, factory))

        display_title = translate(COLUMN_I18N_KEYS[title]) if title in COLUMN_I18N_KEYS else title
        col = Gtk.ColumnViewColumn.new(display_title, factory)
        col._col_id = title
        col.set_resizable(True)
        col.set_expand(False)

        col.set_fixed_width(width)

        def _on_width_changed(c: Gtk.ColumnViewColumn, _param: Any) -> None:
            if not c.get_visible():
                return

            width = c.get_fixed_width()
            if width == -1:
                # GTK uses -1 to reset a column on double-click.
                c.set_fixed_width(default_w)
                return
            if width < min_w:
                c.set_fixed_width(min_w)
                return

            if date_cells is not None:
                date_cells.resize(width)
            widths = config.ui_state.setdefault("column_widths_v5", {})
            if widths.get(title) == width:
                return
            widths[title] = width
            self._schedule_save_ui_state()

        col.connect("notify::fixed-width", _on_width_changed)

        if title == "Title":
            is_visible = True
        else:
            is_visible = config.ui_state.get("visible_columns", {}).get(prop, True)
        col.set_visible(is_visible)

        self.column_objects[title] = col
        sorter = Gtk.StringSorter.new(Gtk.PropertyExpression.new(ModItem, None, prop))
        col.set_sorter(sorter)

    def add_status_column(self) -> None:
        """Single status column with fixed width, non-resizable."""
        from dunamodmanager.gui.views.status_cell import (
            bind_status_cell,
            setup_status_cell,
            teardown_status_cell,
            unbind_status_cell,
        )

        factory = Gtk.SignalListItemFactory()
        self._factory_signal_handlers.extend(
            [
                (factory, factory.connect("setup", setup_status_cell, self.window)),
                (factory, factory.connect("bind", bind_status_cell, self.window)),
                (factory, factory.connect("unbind", unbind_status_cell)),
                (factory, factory.connect("teardown", teardown_status_cell)),
            ]
        )
        self._cell_factories.append(("status", factory))
        display_title = translate("ui.library.columns.status")
        col = Gtk.ColumnViewColumn.new(display_title, factory)
        col._col_id = "Status"
        col.set_resizable(False)
        col.set_expand(False)
        col.set_fixed_width(COLUMN_CONFIG["Status"]["min"])

        multi_sorter = Gtk.MultiSorter.new()
        multi_sorter.append(
            Gtk.NumericSorter.new(Gtk.PropertyExpression.new(ModItem, None, "status_sort_order"))
        )
        title_sorter = Gtk.StringSorter.new(Gtk.PropertyExpression.new(ModItem, None, "title"))
        title_sorter.set_ignore_case(True)
        multi_sorter.append(title_sorter)
        col.set_sorter(multi_sorter)

        self.column_objects["Status"] = col

    def reorder_columns(self, new_order: list[str]) -> None:
        """Reorder columns in the column view based on given column names."""
        if not self.column_view:
            return
        cols_model = self.column_view.get_columns()
        existing_cols = [cols_model.get_item(i) for i in range(cols_model.get_n_items())]
        for c in existing_cols:
            if isinstance(c, Gtk.ColumnViewColumn):
                self.column_view.remove_column(c)

        new_order = [col_id for col_id in dict.fromkeys(new_order) if col_id in self.column_objects]
        for col_name in new_order:
            self.column_view.append_column(self.column_objects[col_name])

        self.column_view.append_column(self._resize_spacer)

        config.ui_state["columns_order"] = new_order
        config.save_ui_state()

    def set_column_visibility(self, identifier: str, visible: bool) -> None:
        """Sets the visibility of a column by title or property name."""
        target_title = None
        target_cfg = None

        if identifier in COLUMN_CONFIG:
            target_title = identifier
            target_cfg = COLUMN_CONFIG[identifier]
        else:
            for title, cfg in COLUMN_CONFIG.items():
                if cfg.get("prop") == identifier:
                    target_title = title
                    target_cfg = cfg
                    break

        if target_title and target_cfg:
            col = self.column_objects.get(target_title)
            if col:
                prop = target_cfg.get("prop", target_title)
                if "visible_columns" not in config.ui_state:
                    config.ui_state["visible_columns"] = {}
                config.ui_state["visible_columns"][prop] = visible
                config.save_ui_state()
                if visible:
                    col_min_w = target_cfg["min"]
                    col_def_w = target_cfg["default"]
                    saved_widths = config.ui_state.get("column_widths_v5", {})
                    target_w = max(col_min_w, saved_widths.get(target_title, col_def_w))
                    col.set_fixed_width(target_w)
                    col.set_visible(True)
                else:
                    col.set_visible(False)

    def _on_col_scroll_clicked(
        self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float
    ) -> None:
        """Unselect all items when clicking empty space in the mod table."""
        if not self.col_scroll or not self.selection_model:
            return

        # Do not unselect if modifier keys (Ctrl, Shift, Alt) are held
        state = gesture.get_current_event_state()
        if state & (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK
        ):
            return

        picked = self.col_scroll.pick(x, y, Gtk.PickFlags.DEFAULT)
        if picked is not None and picked not in (
            self.col_scroll,
            self.column_view,
        ):
            if not isinstance(picked, Gtk.Viewport):
                return

        self._dismiss_context_menu()
        self.selection_model.unselect_all()
        if self.window and hasattr(self.window, "details_pane") and self.window.details_pane:
            self.window.details_pane.bind_item(None)

    def _cancel_mod_popover_resize_idle(self) -> None:
        source_id = getattr(self, "_mod_popover_resize_idle_id", 0)
        if source_id:
            GLib.source_remove(source_id)
            self._mod_popover_resize_idle_id = 0

    def _schedule_mod_popover_resize(self, popover: Gtk.PopoverMenu, upper: float) -> None:
        if upper <= 0 or upper == getattr(self, "_mod_popover_synced_upper", -1.0):
            return
        self._cancel_mod_popover_resize_idle()

        def _sync_size() -> bool:
            self._mod_popover_resize_idle_id = 0
            if (
                not getattr(self, "_is_destroyed", False)
                and popover.get_visible()
                and popover.get_mapped()
            ):
                adj = getattr(self, "_mod_popover_adj", None)
                if adj is not None and adj.get_upper() > adj.get_page_size():
                    self._mod_popover_synced_upper = adj.get_upper()
                    popover.queue_resize()
                    popover.present()
            return GLib.SOURCE_REMOVE

        self._mod_popover_resize_idle_id = GLib.idle_add(_sync_size)

    def _on_mod_popover_adj_changed(self, adjustment: Gtk.Adjustment) -> None:
        popover = self._active_mod_popover
        if (
            popover is None
            or getattr(self, "_is_destroyed", False)
            or not popover.get_visible()
            or not popover.get_mapped()
        ):
            return
        if adjustment.get_upper() > adjustment.get_page_size():
            self._schedule_mod_popover_resize(popover, adjustment.get_upper())

    def _on_mod_popover_mapped(self, popover: Gtk.PopoverMenu) -> None:
        """Re-present a reused popover only when its content exceeds the allocated height."""
        self._mod_popover_synced_upper = -1.0
        self._cancel_mod_popover_resize_idle()
        adj = getattr(self, "_mod_popover_adj", None)
        if adj is not None and adj.get_upper() > adj.get_page_size():
            self._schedule_mod_popover_resize(popover, adj.get_upper())

    def _dismiss_context_menu(self) -> None:
        """Hide retained table popovers while preserving their native surfaces for reuse."""
        self._mod_popover_synced_upper = -1.0
        self._cancel_mod_popover_resize_idle()
        for attr in ("_active_mod_popover", "_status_popover"):
            active_pop = getattr(self, attr, None)
            if active_pop is not None:
                try:
                    active_pop.popdown()
                except Exception as e:
                    logger.debug("Failed dismissing retained table popover (%s): %s", attr, e)

    def _on_status_popover_closed(self, _popover: Gtk.PopoverMenu) -> None:
        anchor_ref = self._status_popover_anchor_ref
        self._status_popover_anchor_ref = None
        anchor = anchor_ref() if anchor_ref is not None else None
        if anchor is not None:
            anchor.set_active(False)

    def open_status_menu(
        self,
        menu_btn: Gtk.MenuButton,
        item: ModItem,
        status: str,
    ) -> Gtk.PopoverMenu | None:
        """Present the view-owned status popover so row recycling preserves its native surface."""
        if getattr(self, "_is_destroyed", False) or not self.get_mapped():
            menu_btn.set_active(False)
            return None

        from dunamodmanager.gui.menus.wrapping import (
            COMPACT_MENU_CLASS,
            install_wrapping_menu_rows,
        )
        from dunamodmanager.gui.views.status_cell import build_status_menu

        self._ensure_lifecycle_hooks()
        if self._status_popover is None:
            popover = Gtk.PopoverMenu.new_from_model(Gio.Menu.new())
            popover.set_has_arrow(True)
            popover.set_position(Gtk.PositionType.BOTTOM)
            popover.set_parent(self)
            self._status_popover_closed_hid = popover.connect(
                "closed", self._on_status_popover_closed
            )
            self._status_popover = popover
        else:
            popover = self._status_popover
            if popover.get_parent() is None:
                popover.set_parent(self)

        prev_ref = self._status_popover_anchor_ref
        prev_btn = prev_ref() if prev_ref is not None else None
        if prev_btn is not None and prev_btn is not menu_btn:
            prev_btn.set_active(False)

        menu = build_status_menu(item, status)
        if popover.get_menu_model() is not menu:
            popover.set_menu_model(menu)
            popover.remove_css_class(COMPACT_MENU_CLASS)
            install_wrapping_menu_rows(popover)

        anchor: Gtk.Widget = menu_btn.get_parent() or menu_btn
        ok, point = anchor.compute_point(self, Graphene.Point().init(0.0, 0.0))
        if ok:
            rect = Gdk.Rectangle()
            rect.x = int(point.x)
            rect.y = int(point.y)
            rect.width = max(1, anchor.get_width())
            rect.height = max(1, anchor.get_height())
            popover.set_pointing_to(rect)
        else:
            popover.set_pointing_to(None)

        self._status_popover_anchor_ref = weakref.ref(menu_btn)
        popover.popup()
        return popover

    def _resolve_list_item(self, widget: Gtk.Widget | None) -> Gtk.ListItem | None:
        """Resolve the enclosing Gtk.ListItem from an arbitrarily picked child widget."""
        curr = widget
        while curr is not None and curr != self.column_view:
            li = getattr(curr, "_list_item", None)
            if li is not None and isinstance(li, Gtk.ListItem):
                return li
            child = getattr(curr, "get_first_child", lambda: None)()
            if child is not None:
                child_li = getattr(child, "_list_item", None)
                if child_li is not None and isinstance(child_li, Gtk.ListItem):
                    return child_li
                grandchild = getattr(child, "get_first_child", lambda: None)()
                if grandchild is not None:
                    gc_li = getattr(grandchild, "_list_item", None)
                    if gc_li is not None and isinstance(gc_li, Gtk.ListItem):
                        return gc_li
            curr = curr.get_parent()
        return None

    def _on_column_view_right_click(
        self, gesture: Gtk.GestureClick, n_press: int, x: float, y: float
    ) -> None:
        self._open_context_menu_at(x, y)

    def _on_column_view_long_press_begin(
        self, gesture: Gtk.GestureLongPress, sequence: Gdk.EventSequence | None
    ) -> None:
        if has_active_modal_dialog(self.column_view):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        ok, x, y = gesture.get_point(sequence)
        if ok and is_interactive_target(self.column_view, x, y):
            gesture.set_state(Gtk.EventSequenceState.DENIED)

    def _on_column_view_long_press(self, gesture: Gtk.GestureLongPress, x: float, y: float) -> None:
        if has_active_modal_dialog(self.column_view) or is_interactive_target(
            self.column_view, x, y
        ):
            gesture.set_state(Gtk.EventSequenceState.DENIED)
            return
        if self._open_context_menu_at(x, y):
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _open_context_menu_at(self, x: float, y: float) -> bool:
        picked = self.column_view.pick(x, y, Gtk.PickFlags.DEFAULT)
        list_item = self._resolve_list_item(picked)
        if not list_item:
            self._dismiss_context_menu()
            return False
        self.on_right_click(list_item, coords=(x, y))
        return True

    def _on_context_shortcut(self, _widget: Gtk.Widget, _args: GLib.Variant | None) -> bool:
        root = self.column_view.get_root()
        focus = root.get_focus() if root else None
        if focus is None or not focus.is_ancestor(self.column_view):
            return False
        list_item = self._resolve_list_item(focus)
        child = list_item.get_child() if list_item is not None else None
        if list_item is None or child is None:
            return False
        anchor = Graphene.Point().init(child.get_width() / 2, child.get_height() / 2)
        success, point = child.compute_point(self.column_view, anchor)
        if not success:
            return False
        self.on_right_click(list_item, coords=(point.x, point.y))
        return True

    def _on_column_view_key_pressed(
        self,
        controller: Gtk.EventControllerKey,
        keyval: int,
        keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        """Intercept Space before GtkColumnView's built-in row-selection handler."""
        if keyval not in (Gdk.KEY_space, Gdk.KEY_KP_Space):
            return False
        if state & (
            Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK | Gdk.ModifierType.ALT_MASK
        ):
            return False
        root = self.column_view.get_root()
        focus = root.get_focus() if root and hasattr(root, "get_focus") else None
        if (isinstance(focus, Gtk.Widget) and focus.__gtype__.is_a(Gtk.Editable)) or isinstance(
            focus,
            (
                Gtk.TextView,
                Gtk.Button,
                Gtk.Switch,
                Gtk.CheckButton,
                Gtk.MenuButton,
            ),
        ):
            return False
        if self.window and hasattr(self.window, "_on_key_pressed"):
            return bool(self.window._on_key_pressed(controller, keyval, keycode, state))
        return False

    def on_right_click(
        self,
        list_item: Gtk.ListItem,
        coords: tuple[float, float] | None = None,
    ) -> None:
        """Present mod context menu for list_item with coordinate precision."""
        item = list_item.get_item()
        if not item or not isinstance(item, ModItem):
            return

        self._dismiss_context_menu()
        selected_mods = (
            self.window.get_selected_mods()
            if self.window and hasattr(self.window, "get_selected_mods")
            else []
        )
        if item not in selected_mods:
            pos = list_item.get_position()
            self.selection_model.select_item(pos, unselect_rest=True)
            selected_mods = [item]

        from dunamodmanager.gui.menus import build_mod_context_menu

        x, y = coords or (0.0, 0.0)
        transformed, point = self.column_view.compute_point(self, Graphene.Point().init(x, y))
        if not transformed:
            logger.debug("Could not translate mod context menu position to its container")
            return

        if getattr(self, "_is_destroyed", False) or not self.get_mapped():
            return

        game_name = config.get_active_game_id()
        self._ensure_lifecycle_hooks()
        if self._active_mod_popover is None:
            self._active_mod_popover = Gtk.PopoverMenu.new_from_model_full(
                Gio.Menu.new(), Gtk.PopoverMenuFlags.NESTED
            )
            self._mod_popover_map_hid = self._active_mod_popover.connect(
                "map", self._on_mod_popover_mapped
            )
            scroller = self._active_mod_popover.get_child()
            if isinstance(scroller, Gtk.ScrolledWindow):
                self._mod_popover_adj = scroller.get_vadjustment()
                self._mod_popover_adj_hid = self._mod_popover_adj.connect(
                    "changed", self._on_mod_popover_adj_changed
                )
        popover = build_mod_context_menu(
            window=self.window,
            selected_mods=selected_mods,
            active_item=item,
            game_name=game_name,
            coords=(point.x, point.y),
            # Gtk.ColumnView does not allocate attached popovers as their content settles.
            # Our Gtk.Box layout manager keeps the native popup sized to the full menu.
            parent_widget=self,
            popover=self._active_mod_popover,
        )
        popover.popup()
