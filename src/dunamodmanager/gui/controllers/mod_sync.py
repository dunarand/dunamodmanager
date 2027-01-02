from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, GObject, Gtk

from dunamodmanager.core.events import ModListUpdated, event_bus
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.gui.controllers.base import (
    BaseController,
    get_config,
    run_in_background,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import DebounceTimer
from dunamodmanager.gui.utils.scroll_restore import ScrollRestorer

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)

_TEXT_SORT_FIELDS: dict[str, str] = {
    "Title": "title",
    "Author": "author",
    "Categories": "categories",
    "Updated": "update_date",
}


def _find_active_file(mod_dict: dict[str, Any]) -> dict[str, Any] | None:
    active_file = mod_dict.get("active_file_name", "")
    for file_entry in mod_dict.get("files") or ():
        if isinstance(file_entry, dict) and file_entry.get("file_name") == active_file:
            return file_entry
    return None


def _sort_key_for_mod_dict(mod_dict: Any, sort_col: str) -> Any:
    if not isinstance(mod_dict, dict):
        return (2, "") if sort_col == "Status" else ""

    if sort_col == "Status":
        matched = _find_active_file(mod_dict)
        active_status = matched.get("status", "Unknown") if matched else "Unknown"
        if mod_dict.get("needs_repair"):
            order = -1
        elif active_status == ModStatus.ENABLED:
            order = 0
        elif active_status == ModStatus.DISABLED:
            order = 1
        else:
            order = 2
        title_key = GLib.utf8_collate_key(str(mod_dict.get("title") or "").lower(), -1)
        return (order, title_key)

    if sort_col in ("Version", "Downloaded"):
        matched = _find_active_file(mod_dict)
        field = "local_version" if sort_col == "Version" else "download_date"
        raw_val = matched.get(field, "") if matched else ""
        return GLib.utf8_collate_key(str(raw_val or ""), -1)

    field = _TEXT_SORT_FIELDS.get(sort_col, "title")
    return GLib.utf8_collate_key(str(mod_dict.get(field) or ""), -1)


def _sort_mods_for_column(mods: list[dict], sort_col: str, sort_dir: int) -> list[dict]:
    """Pre-sort raw mod records off-main to match Gtk.ColumnView's active sorter."""
    if len(mods) <= 1:
        return mods
    reverse = sort_dir == int(Gtk.SortType.DESCENDING)
    mods.sort(key=lambda m: _sort_key_for_mod_dict(m, sort_col), reverse=reverse)
    return mods


class ModSyncController(BaseController):
    """Controller extracting DB mod loading, chunked loading, O(1) indices rebuild,

    search caching, single-item reloads, and in-place tag updates.
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._load_debounce_source_id: int = 0
        self._progressive_load_source_id: int = 0
        self._finish_idle_source_id: int = 0
        self._scroll_restorer = ScrollRestorer()
        self._load_request_id: int = 0
        self._mod_reload_seq: int = 0
        self._loading = False
        self._mod_index_by_group: dict[str, ModItem] = {}
        self._mod_index_by_id: dict[str, ModItem] = {}
        self._title_handlers: dict[ModItem, int] = {}
        self._search_debounce_timer = DebounceTimer(150)
        self._search_query: str = ""
        self._on_loaded_callbacks: list[Callable[[], None]] = []
        self._pending_mod_reloads: dict[
            tuple[str, str],
            list[Any],
        ] = {}

    def cancel_scroll_restore(self) -> None:
        """Cancel any pending vertical scroll restoration (e.g. when navigation takes focus)."""
        self._scroll_restorer.cancel()

    @property
    def is_load_pending(self) -> bool:
        """Whether a library load is queued or still populating the model."""
        return self._loading or self._load_debounce_source_id != 0

    def cleanup(self) -> None:
        """Cancel pending debounce and progressive load sources."""
        self.invalidate_pending_loads()
        self._clear_mod_indices()
        if hasattr(self, "_search_debounce_timer") and self._search_debounce_timer:
            self._search_debounce_timer.cancel()
        self._pending_mod_reloads.clear()

    def load_mods_from_db(
        self, immediate: bool = False, on_loaded: Callable[[], None] | None = None
    ) -> None:
        """Load mods from database. If immediate is True, bypasses the 300ms
        debounce timer and queries immediately.
        """
        if getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        if on_loaded:
            self._on_loaded_callbacks.append(on_loaded)

        if self._load_debounce_source_id != 0:
            GLib.source_remove(self._load_debounce_source_id)
            self._load_debounce_source_id = 0

        if immediate:
            self._do_load_mods_from_db()
        else:
            self._load_debounce_source_id = GLib.timeout_add(300, self._do_load_mods_from_db)

    def _do_load_mods_from_db(self) -> bool:
        self._load_debounce_source_id = 0
        if getattr(self.window, "_subscriptions_cleaned", False) is True:
            return GLib.SOURCE_REMOVE
        if self._progressive_load_source_id != 0:
            GLib.source_remove(self._progressive_load_source_id)
            self._progressive_load_source_id = 0
        self._load_request_id += 1
        current_request_id = self._load_request_id

        config = get_config()
        game_name = config.get_active_game_id()

        # Record currently selected group IDs before clearing
        selected_group_ids = [item.group_id for item in self.window._get_selected_mods() if item]
        v_adj = (
            self.window.col_scroll.get_vadjustment() if hasattr(self.window, "col_scroll") else None
        )
        saved_scroll_pos = v_adj.get_value() if v_adj else 0.0

        self._loading = True

        viewed_pid = getattr(self.window, "viewed_profile_id", None)
        draft_session = getattr(self.window, "profile_draft_session", None)
        draft_states = draft_session.draft_states.copy() if draft_session is not None else None
        raw_ui_state = getattr(config, "ui_state", None)
        if isinstance(raw_ui_state, dict):
            raw_col = raw_ui_state.get("sort_column", "Status")
            sort_col = raw_col if isinstance(raw_col, str) else "Status"
            raw_dir = raw_ui_state.get("sort_direction", int(Gtk.SortType.ASCENDING))
            sort_dir = (
                raw_dir
                if isinstance(raw_dir, int) and not isinstance(raw_dir, bool)
                else int(Gtk.SortType.ASCENDING)
            )
        else:
            sort_col = "Status"
            sort_dir = int(Gtk.SortType.ASCENDING)

        scan_incomplete_count = 0

        def _task():
            nonlocal scan_incomplete_count
            if not game_name:
                return []
            manager = self.manager
            mods = manager.get_local_mods(
                game_name, profile_id=viewed_pid, draft_states=draft_states
            )
            scanner = getattr(manager, "local_mod_scanner", None)
            if scanner is not None and bool(getattr(scanner, "last_scan_incomplete", False)):
                issues = getattr(scanner, "last_scan_issues", None) or ()
                scan_incomplete_count = max(1, len(issues))
            if isinstance(mods, list):
                return _sort_mods_for_column(mods, sort_col, sort_dir)
            return mods

        def _success(mods: list[dict]):
            if (
                not self.window
                or getattr(self.window, "_subscriptions_cleaned", False) is True
                or current_request_id != self._load_request_id
            ):
                return
            if (
                game_name != config.active_game_id
                or getattr(self.window, "viewed_profile_id", None) != viewed_pid
                or getattr(self.window, "profile_draft_session", None) is not draft_session
            ):
                self._loading = False
                return
            if draft_session is not None and draft_session.draft_states != draft_states:
                self.load_mods_from_db(immediate=True)
                return
            if scan_incomplete_count > 0:
                self.show_toast(
                    translate_plural(
                        "ui.controllers.mod_sync.incomplete_scan_toast",
                        scan_incomplete_count,
                    )
                )

            # Clear focus if on column view to prevent GTK 4 jumping focus to row 0
            focus = self.window.get_focus()
            if (
                focus
                and hasattr(self.window, "column_view")
                and (focus == self.window.column_view or focus.is_ancestor(self.window.column_view))
            ):
                if hasattr(self.window, "col_scroll"):
                    self.window.col_scroll.grab_focus()

            # Always unselect all before modifying list_store
            self.window.selection_model.unselect_all()

            # Smart in-place sync for list_store to prevent GObject churn
            current_n = self.window.list_store.get_n_items()
            is_full_reload = False

            if current_n > 0:
                current_items = [self.window.list_store.get_item(i) for i in range(current_n)]
                existing_map = {
                    item.group_id: item for item in current_items if isinstance(item, ModItem)
                }
                new_group_ids = {f"{m.get('mod_uid')}_{m.get('title')}" for m in mods}

                if new_group_ids.isdisjoint(existing_map.keys()):
                    is_full_reload = True
                else:
                    # Update existing items and collect new additions
                    added_dicts = []
                    for mod_dict in mods:
                        gid = f"{mod_dict.get('mod_uid')}_{mod_dict.get('title')}"
                        if gid in existing_map:
                            existing_map[gid].update_from_dict(mod_dict)
                        else:
                            added_dicts.append(mod_dict)

                    # Remove items that no longer exist (reverse order)
                    for i in range(current_n - 1, -1, -1):
                        item = self.window.list_store.get_item(i)
                        if isinstance(item, ModItem) and item.group_id not in new_group_ids:
                            self.window.list_store.remove(i)

                    # Append newly added items
                    for mod_dict in added_dicts:
                        self.window.list_store.append(ModItem(**mod_dict))

                    self._finish_load_batch(
                        current_request_id, game_name, selected_group_ids, saved_scroll_pos
                    )
                    return
            else:
                is_full_reload = True

            if is_full_reload:
                current_page = self.window.stack.get_visible_child_name()
                if current_page in ("empty", "list") and mods:
                    self.window.stack.set_visible_child_name("list")

                def _on_chunk_added(chunk: list[ModItem]) -> None:
                    if not self.window:
                        return
                    for it in chunk:
                        self._index_mod_item(it)

                def _on_finished() -> None:
                    self._progressive_load_source_id = 0
                    self._finish_load_batch(
                        current_request_id,
                        game_name,
                        selected_group_ids,
                        saved_scroll_pos,
                        indices_rebuilt=True,
                        split_finish=len(mods) > 16,
                        is_full_reload=True,
                    )

                if hasattr(self.window, "mod_column_view") and hasattr(
                    self.window.mod_column_view, "populate_items"
                ):
                    self._clear_mod_indices()
                    self.window.mod_column_view.populate_items(
                        mods,
                        progressive=True,
                        initial_count=16,
                        chunk_size=24,
                        on_chunk_added=_on_chunk_added,
                        on_finished=_on_finished,
                        item_factory=lambda mod_dict: ModItem(**mod_dict),
                    )
                elif len(mods) > 50:
                    first_items = [ModItem(**mod_dict) for mod_dict in mods[:50]]
                    self.window.list_store.splice(0, current_n, first_items)
                    self._rebuild_mod_indices()

                    self._start_progressive_chunks(
                        mods[50:],
                        current_request_id,
                        game_name,
                        selected_group_ids,
                        saved_scroll_pos,
                    )
                else:
                    all_items = [ModItem(**mod_dict) for mod_dict in mods]
                    self.window.list_store.splice(0, current_n, all_items)
                    self._finish_load_batch(
                        current_request_id,
                        game_name,
                        selected_group_ids,
                        saved_scroll_pos,
                        is_full_reload=True,
                    )

        def _error(err: Exception):
            if (
                not self.window
                or getattr(self.window, "_subscriptions_cleaned", False) is True
                or current_request_id != self._load_request_id
                or game_name != config.active_game_id
            ):
                return
            self._on_loaded_callbacks.clear()
            self._loading = False
            self.show_toast(translate("ui.controllers.mod_sync.failed_load_mods", error=str(err)))
            has_existing_items = (
                hasattr(self.window, "list_store") and self.window.list_store.get_n_items() > 0
            )
            current_page = self.window.stack.get_visible_child_name()
            if current_page in ("empty", "list") and not has_existing_items:
                self.window._update_empty_status_page(game_name)
                self.window.stack.set_visible_child_name("empty")

        run_in_background(_task, _success, _error)
        return False

    def _start_progressive_chunks(
        self,
        remaining_dicts: list[dict],
        request_id: int,
        game_name: str,
        selected_group_ids: list[str],
        saved_scroll_pos: float,
    ) -> None:
        config = get_config()
        chunk_size = 150
        index = 0
        total = len(remaining_dicts)

        def _chunk_tick() -> bool:
            nonlocal index
            if request_id != self._load_request_id or game_name != config.active_game_id:
                self._progressive_load_source_id = 0
                return False

            end_idx = min(index + chunk_size, total)
            chunk = [ModItem(**m) for m in remaining_dicts[index:end_idx]]
            if chunk:
                curr_len = self.window.list_store.get_n_items()
                self.window.list_store.splice(curr_len, 0, chunk)
                for it in chunk:
                    self._index_mod_item(it)

            index = end_idx
            if index < total:
                return True

            self._progressive_load_source_id = 0
            self._finish_load_batch(
                request_id, game_name, selected_group_ids, saved_scroll_pos, indices_rebuilt=True
            )
            return False

        if self._progressive_load_source_id != 0:
            GLib.source_remove(self._progressive_load_source_id)
        self._progressive_load_source_id = GLib.idle_add(_chunk_tick, priority=GLib.PRIORITY_LOW)

    def _remove_glib_source(self, attr: str) -> None:
        """Cancel and reset an integer GLib source ID attribute if active."""
        source_id = getattr(self, attr, 0)
        if isinstance(source_id, int) and not isinstance(source_id, bool) and source_id > 0:
            try:
                GLib.source_remove(source_id)
            except Exception as e:
                logger.debug("Failed removing source %s (%s): %s", attr, source_id, e)
        setattr(self, attr, 0)

    def _cancel_load_sources(self) -> None:
        """Cancel pending load debounce, progressive chunk, finish, and scroll sources."""
        for attr in (
            "_load_debounce_source_id",
            "_progressive_load_source_id",
            "_finish_idle_source_id",
        ):
            self._remove_glib_source(attr)
        self._scroll_restorer.cancel()

    def invalidate_pending_loads(self) -> None:
        """Invalidate in-flight DB workers and cancel pending progressive or finish work."""
        self._load_request_id += 1
        self._on_loaded_callbacks.clear()
        self._cancel_load_sources()
        self._loading = False
        if (
            self.window
            and hasattr(self.window, "mod_column_view")
            and hasattr(self.window.mod_column_view, "_cancel_progressive_load")
        ):
            self.window.mod_column_view._cancel_progressive_load()

    def _finish_load_batch(
        self,
        request_id: int,
        game_name: str,
        selected_group_ids: list[str],
        saved_scroll_pos: float,
        *,
        indices_rebuilt: bool = False,
        split_finish: bool = False,
        is_full_reload: bool = False,
    ) -> None:
        if not self.window or getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        config = get_config()
        if request_id != self._load_request_id or game_name != config.active_game_id:
            return

        if not indices_rebuilt:
            self._rebuild_mod_indices()

        current_page = self.window.stack.get_visible_child_name()
        if current_page in ("empty", "list"):
            if self.window.list_store.get_n_items() > 0:
                self.window.stack.set_visible_child_name("list")
            else:
                self.window._update_empty_status_page(game_name)
                self.window.stack.set_visible_child_name("empty")

        from dunamodmanager.gui.window.pane_lifecycle import get_mounted_pane

        downloads = get_mounted_pane(self.window, "downloads", "downloads_pane")
        if downloads is not None:
            downloads.ensure_polling()

        def _finalize_ui_and_emit() -> bool:
            self._finish_idle_source_id = 0
            if not self.window or getattr(self.window, "_subscriptions_cleaned", False) is True:
                return False
            if request_id != self._load_request_id or game_name != get_config().active_game_id:
                return False

            def _has_active_filters() -> bool:
                val = getattr(self.window, "has_active_filters", False)
                return bool(val() if callable(val) else val)

            had_filters_before = _has_active_filters()
            self.window._build_filter_panel_content()
            has_filters_after = _has_active_filters()

            # Re-evaluate active filters or in-place updates; full reloads already evaluate
            # newly spliced items when no facet filter state was active or altered.
            if (
                (not is_full_reload or had_filters_before or has_filters_after)
                and hasattr(self.window, "filter")
                and self.window.filter
            ):
                self.window.filter.changed(Gtk.FilterChange.DIFFERENT)

            # Restore selection if possible
            selected_mods = []
            if selected_group_ids:
                selected_ids = set(selected_group_ids)
                selection = Gtk.Bitset.new_empty()
                n = self.window.selection_model.get_n_items()
                for i in range(n):
                    item = self.window.selection_model.get_item(i)
                    if isinstance(item, ModItem) and item.group_id in selected_ids:
                        selection.add(i)
                        selected_mods.append(item)
                self.window.selection_model.set_selection(selection, Gtk.Bitset.new_range(0, n))

            # Cancel any pending debounced selection updates from selection-changed signals
            if self.window._selection_idle_id != 0:
                GLib.source_remove(self.window._selection_idle_id)
                self.window._selection_idle_id = 0

            if len(selected_mods) > 1:
                self.window.details_pane.bind_item(
                    None, count=len(selected_mods), selected_mods=selected_mods
                )
            elif selected_mods:
                first_selected_item = selected_mods[0]
                if self.window.details_pane.current_item is not first_selected_item:
                    self.window.details_pane.bind_item(first_selected_item)
            else:
                self.window.selection_model.unselect_all()
                self.window.details_pane.bind_item(None)

            if hasattr(self.window, "filter_panel") and self.window.filter_panel:
                self.window.filter_panel.update_mod_count_header()

            # Restore scroll after filter/selection updates and track incremental ColumnView layout.
            if hasattr(self.window, "col_scroll") and self.window.col_scroll is not None:
                col_scroll = self.window.col_scroll
                is_mapped = bool(getattr(col_scroll, "get_mapped", lambda: True)())
                self._scroll_restorer.restore(
                    col_scroll,
                    saved_scroll_pos,
                    mapped=is_mapped,
                    guard=lambda: (
                        bool(self.window)
                        and getattr(self.window, "_subscriptions_cleaned", False) is not True
                        and request_id == self._load_request_id
                        and game_name == get_config().active_game_id
                    ),
                )

            # Dispatch pending completion callbacks
            self._loading = False
            callbacks = list(self._on_loaded_callbacks)
            self._on_loaded_callbacks.clear()
            for cb in callbacks:
                try:
                    cb()
                except Exception as e:
                    logger.error("Error in mod_sync on_loaded callback: %s", e)

            event_bus.publish(ModListUpdated(game_id=game_name))
            return False

        if split_finish:
            self._remove_glib_source("_finish_idle_source_id")
            self._finish_idle_source_id = GLib.idle_add(
                _finalize_ui_and_emit, priority=GLib.PRIORITY_DEFAULT_IDLE
            )
        else:
            _finalize_ui_and_emit()

    def _clear_mod_indices(self) -> None:
        for item, handler in self._title_handlers.items():
            if GObject.signal_handler_is_connected(item, handler):
                item.disconnect(handler)
        self._title_handlers.clear()
        self._mod_index_by_group.clear()
        self._mod_index_by_id.clear()

    def _index_mod_item(self, item: ModItem) -> None:
        prior_handler = self._title_handlers.pop(item, None)
        if prior_handler is not None and GObject.signal_handler_is_connected(item, prior_handler):
            item.disconnect(prior_handler)
        group_id = item.group_id
        if group_id:
            self._mod_index_by_group[group_id] = item
        if item.mod_uid:
            self._mod_index_by_id[str(item.mod_uid)] = item

        def _on_title_changed(changed_item: ModItem, _spec: GObject.ParamSpec) -> None:
            nonlocal group_id
            new_group_id = changed_item.group_id
            if new_group_id == group_id:
                return
            if self._mod_index_by_group.get(group_id) is changed_item:
                del self._mod_index_by_group[group_id]
            group_id = new_group_id
            if group_id:
                self._mod_index_by_group[group_id] = changed_item

        self._title_handlers[item] = item.connect("notify::title", _on_title_changed)

    def _rebuild_mod_indices(self) -> None:
        self._clear_mod_indices()
        n = self.window.list_store.get_n_items()
        for i in range(n):
            item = self.window.list_store.get_item(i)
            if isinstance(item, ModItem):
                self._index_mod_item(item)

    def _get_mod_item_by_id(self, target_id: str) -> ModItem | None:
        if not target_id:
            return None
        target_str = str(target_id)
        if target_str in self._mod_index_by_group:
            return self._mod_index_by_group[target_str]
        return self._mod_index_by_id.get(target_str)

    def get_mod_item_by_id(self, mod_uid: str) -> ModItem | None:
        return self._get_mod_item_by_id(mod_uid)

    def reload_mod_item(self, mod_uid: str) -> None:
        """Efficiently reloads a single mod from the database and updates its

        UI representation in-place without a full library scan or spinner.
        """
        if not mod_uid or getattr(self.window, "_subscriptions_cleaned", False) is True:
            return

        config = get_config()
        game_name = config.get_active_game_id()
        target_mod_uid = str(mod_uid)
        viewed_pid = self.window.viewed_profile_id
        draft_session = self.window.profile_draft_session
        draft_states = draft_session.draft_states.copy() if draft_session is not None else None

        reload_key = (game_name, target_mod_uid)
        request = (self._load_request_id, viewed_pid, draft_session, draft_states)
        existing_entry = self._pending_mod_reloads.get(reload_key)
        if existing_entry is not None and existing_entry[0] == request:
            # Coalesce rapid follow-up reloads while in flight, then chain one fresh read on settle.
            existing_entry[2] = True
            return
        self._mod_reload_seq += 1
        entry: list[Any] = [request, self._mod_reload_seq, False]
        self._pending_mod_reloads[reload_key] = entry

        def _settle() -> tuple[bool, bool]:
            if self._pending_mod_reloads.get(reload_key) is not entry:
                return False, False
            del self._pending_mod_reloads[reload_key]
            return True, bool(entry[2])

        def _task():
            manager = self.manager
            return manager.get_local_mods(
                game_name,
                mod_uids=[target_mod_uid],
                profile_id=viewed_pid,
                draft_states=draft_states,
            )

        def _success(mods: list[dict]):
            settled, needs_rerun = _settle()
            if (
                not settled
                or getattr(self.window, "_subscriptions_cleaned", False) is True
                or game_name != config.get_active_game_id()
                or request[0] != self._load_request_id
                or self.window.viewed_profile_id != viewed_pid
                or self.window.profile_draft_session is not draft_session
                or (draft_session is not None and draft_session.draft_states != draft_states)
            ):
                if (
                    settled
                    and needs_rerun
                    and getattr(self.window, "_subscriptions_cleaned", False) is not True
                    and game_name == config.get_active_game_id()
                ):
                    self.reload_mod_item(target_mod_uid)
                return
            if not mods:
                if needs_rerun:
                    self.reload_mod_item(target_mod_uid)
                return

            rebuilt_indices = False
            for mod_dict in mods:
                group_id = (
                    mod_dict.get("group_id") or f"{mod_dict.get('mod_uid')}_{mod_dict.get('title')}"
                )
                existing_item = self._mod_index_by_group.get(group_id) or self._get_mod_item_by_id(
                    group_id
                )
                if not existing_item and len(mods) == 1:
                    existing_item = self._get_mod_item_by_id(target_mod_uid)

                if existing_item:
                    existing_item.update_from_dict(mod_dict)
                    self.window._refresh_item_inplace(existing_item)
                else:
                    new_item = ModItem(**mod_dict)
                    self.window.list_store.append(new_item)
                    rebuilt_indices = True

            if rebuilt_indices:
                self._rebuild_mod_indices()
                current_page = (
                    self.window.stack.get_visible_child_name()
                    if hasattr(self.window, "stack")
                    else None
                )
                if (
                    current_page in ("empty", "list")
                    and hasattr(self.window, "list_store")
                    and self.window.list_store.get_n_items() > 0
                ):
                    self.window.stack.set_visible_child_name("list")

                event_bus.publish(ModListUpdated(game_id=game_name))

            # Source and dependency metadata may change without adding a library row.
            if hasattr(self.window, "_build_filter_panel_content"):
                self.window._build_filter_panel_content()
            if hasattr(self.window, "filter") and self.window.filter:
                self.window.filter.changed(Gtk.FilterChange.DIFFERENT)

            if hasattr(self.window, "details_pane") and self.window.details_pane:
                cur = getattr(self.window.details_pane, "current_item", None)
                if cur and str(getattr(cur, "mod_uid", "")) == target_mod_uid:
                    if hasattr(self.window.details_pane, "bind_item"):
                        self.window.details_pane.bind_item(cur)

            if needs_rerun:
                self.reload_mod_item(target_mod_uid)

        def _error(err: Exception) -> None:
            settled, needs_rerun = _settle()
            if settled:
                logger.error("Failed to reload mod item %s: %s", target_mod_uid, err, exc_info=True)
                if (
                    needs_rerun
                    and getattr(self.window, "_subscriptions_cleaned", False) is not True
                    and game_name == config.get_active_game_id()
                ):
                    self.reload_mod_item(target_mod_uid)

        run_in_background(_task, _success, _error)

    def update_mod_tags_in_place(self, mod_uid: str, tags: list[dict[str, Any]]) -> None:
        """Update ModItem user_tags and search index in-place without full list reload."""
        item = self.window._get_mod_item_by_id(mod_uid)
        if item:
            item.update_from_dict({"user_tags": tags})
        if self.window.details_pane.current_item and (
            str(getattr(self.window.details_pane.current_item, "mod_uid", "")) == mod_uid
            or str(getattr(self.window.details_pane.current_item, "group_id", "")) == mod_uid
        ):
            self.window.details_pane.update_tags(tags)
        if hasattr(self.window, "filter_panel"):
            self.window.filter_panel._filter_cached_sets = None
        elif hasattr(self.window, "_filter_cached_sets"):
            setattr(self.window, "_filter_cached_sets", None)
        self.window._build_filter_panel_content()
        self.window.filter_panel._notify_filter_changed()
        from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

        if DependencyGraphWindow._instance:
            DependencyGraphWindow._instance.refresh_graph(preserve_camera=True)

    def update_multiple_mod_tags_in_place(
        self, mod_tags_map: dict[str, list[dict[str, Any]]]
    ) -> None:
        """Update multiple ModItems in-place with a single filter rebuild pass."""
        updated_mods_count = 0
        target_keys = set(mod_tags_map.keys())

        # Update all matching ModItems in the list store
        for i in range(self.window.list_store.get_n_items()):
            item = self.window.list_store.get_item(i)
            if isinstance(item, ModItem):
                m_id = str(item.mod_uid) if getattr(item, "mod_uid", None) else ""
                g_id = str(item.group_id) if getattr(item, "group_id", None) else ""
                matched_key = (
                    m_id if m_id in target_keys else (g_id if g_id in target_keys else None)
                )
                if matched_key is not None:
                    tags = mod_tags_map[matched_key]
                    item.update_from_dict({"user_tags": tags})
                    updated_mods_count += 1

        # Also update details pane if current item matches any updated mod
        if self.window.details_pane.current_item:
            cur_mid = str(getattr(self.window.details_pane.current_item, "mod_uid", "") or "")
            cur_gid = str(getattr(self.window.details_pane.current_item, "group_id", "") or "")
            if cur_mid in mod_tags_map:
                self.window.details_pane.update_tags(mod_tags_map[cur_mid])
            elif cur_gid in mod_tags_map:
                self.window.details_pane.update_tags(mod_tags_map[cur_gid])

        logger.info(
            "update_multiple_mod_tags_in_place: updated %d ModItem rows in-place "
            "for %d target IDs: %s",
            updated_mods_count,
            len(mod_tags_map),
            list(mod_tags_map.keys()),
        )
        if hasattr(self.window, "filter_panel"):
            self.window.filter_panel._filter_cached_sets = None
        elif hasattr(self.window, "_filter_cached_sets"):
            setattr(self.window, "_filter_cached_sets", None)
        self.window._build_filter_panel_content()
        self.window.filter_panel._notify_filter_changed()
        from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

        if DependencyGraphWindow._instance:
            DependencyGraphWindow._instance.refresh_graph(preserve_camera=True)

    def on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        if not self.window or getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        self._search_debounce_timer.start(self._apply_search, entry.get_text().lower().strip())

    def clear_search(self) -> None:
        """Clear the entry and apply the empty query before navigation selects a row."""
        if not self.window or getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        entry = getattr(self.window, "search_entry", None)
        if entry is None:
            return
        if entry.get_text():
            entry.set_text("")
        # Clearing the entry emits changed synchronously and can queue another update.
        self._search_debounce_timer.cancel()
        self._apply_search("")

    def _apply_search(self, new_query: str) -> None:
        if not self.window or getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        old_query = self._search_query
        if old_query == new_query:
            return
        self._search_query = new_query
        self.window._search_query = new_query
        if hasattr(self.window, "mod_column_view") and hasattr(
            self.window.mod_column_view, "set_search_query"
        ):
            self.window.mod_column_view.set_search_query(new_query)
        if hasattr(self.window, "filter") and self.window.filter is not None:
            if new_query.startswith(old_query):
                change_type = Gtk.FilterChange.MORE_STRICT
            elif old_query.startswith(new_query):
                change_type = Gtk.FilterChange.LESS_STRICT
            else:
                change_type = Gtk.FilterChange.DIFFERENT
            self.window.filter.changed(change_type)
        if hasattr(self.window, "filter_panel") and self.window.filter_panel is not None:
            self.window.filter_panel.update_mod_count_header()
