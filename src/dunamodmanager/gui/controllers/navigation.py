from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from gi.repository import GLib, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.controllers.base import (
    BaseController,
    get_active_game_id,
    get_config,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.scroll_restore import ScrollRestorer

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)


def _is_target_game_available(raw_game_id: str, plugin: Any, game_changed: bool) -> bool:
    """Verify a navigation target is configured without blocking the GTK main loop."""
    if not raw_game_id.strip():
        return False
    if plugin is not None:
        return getattr(plugin, "deployment_root", None) is not None
    return not game_changed


def _scroll_and_center_row(
    column_view: Any,
    row_index: int,
    total_items: int,
    *,
    restorer: ScrollRestorer | None = None,
) -> None:
    """Scroll to row_index with focus and select flags, and center the row in viewport."""
    if not hasattr(column_view, "scroll_to"):
        return

    try:
        column_view.scroll_to(
            row_index,
            None,
            Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT,
            None,
        )
    except Exception as e:
        logger.warning(f"Could not scroll to item: {e}")
        return

    vadj = None
    if hasattr(column_view, "get_vadjustment"):
        vadj = column_view.get_vadjustment()
    if not vadj:
        parent = getattr(column_view, "get_parent", lambda: None)()
        if parent and hasattr(parent, "get_vadjustment"):
            vadj = parent.get_vadjustment()

    if not vadj:
        return

    def _compute_centered(adj: Any) -> tuple[float, bool] | None:
        upper = adj.get_upper()
        page_size = adj.get_page_size()
        if (
            total_items > 0
            and isinstance(page_size, (int, float))
            and isinstance(upper, (int, float))
            and page_size > 0
            and upper > page_size
        ):
            row_height = upper / total_items
            target_y = row_index * row_height
            centered_val = max(
                0.0,
                min(upper - page_size, target_y + (row_height / 2.0) - (page_size / 2.0)),
            )
            return centered_val, True
        return None

    immediate = _compute_centered(vadj)
    if immediate is not None:
        try:
            vadj.set_value(immediate[0])
        except Exception as err:
            logger.debug("Failed to center mod row in viewport: %s", err)

    active_restorer = restorer if restorer is not None else ScrollRestorer()
    active_restorer.restore(
        vadj,
        mapped=bool(getattr(column_view, "get_mapped", lambda: True)()),
        target_fn=_compute_centered,
    )


class NavigationController(BaseController):
    """Encapsulates view navigation and mod selection routing for MainWindow."""

    def __init__(self, window: Any) -> None:
        super().__init__(window)
        self._center_scroll_restorer = ScrollRestorer()

    def cleanup(self) -> None:
        """Cancel any pending scroll centering sources."""
        self._center_scroll_restorer.cancel()

    def switch_to_mods(self) -> None:
        """Show the active game's mod list or its empty page."""
        win = self.window
        active_game_id = get_config().active_game_id
        if not active_game_id:
            return
        i = 0
        while True:
            row = win.nav_list.get_row_at_index(i)
            if row is None:
                break
            if getattr(row, "game_id", None) == active_game_id:
                win.nav_list.select_row(row)
                break
            i += 1
        has_mods = win.list_store.get_n_items() > 0
        is_load_pending = getattr(getattr(win, "mod_sync", None), "is_load_pending", False) is True
        win.stack.set_visible_child_name("list" if has_mods or is_load_pending else "empty")

    def switch_to_downloads(self) -> None:
        """Switch the main view to the Downloads pane."""
        self.window.nav_list.select_row(self.window.library_pane.management_section.downloads_row)
        self.window.stack.set_visible_child_name("downloads")
        if hasattr(self.window, "downloads_pane") and self.window.downloads_pane:
            self.window.downloads_pane.ensure_polling()

    def switch_to_logs(self) -> None:
        """Switch the main view to the Logs pane."""
        i = 0
        while True:
            row = self.window.nav_list.get_row_at_index(i)
            if row is None:
                break
            if getattr(row, "target_id", None) == "logs":
                self.window.nav_list.select_row(row)
                break
            i += 1

    def switch_to_activity_feed(self, filter_category: str | None = None) -> None:
        """Switch the main view to the Activity Feed pane."""
        pane = getattr(self.window, "activity_pane", None)
        gen_before = getattr(pane, "_feed_generation", None) if pane is not None else None
        i = 0
        while True:
            row = self.window.nav_list.get_row_at_index(i)
            if row is None:
                break
            if getattr(row, "target_id", None) == "activity":
                self.window.nav_list.select_row(row)
                break
            i += 1
        if hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("activity")
        if pane is not None:
            if filter_category:
                pane.set_filter_category(filter_category)
            else:
                gen_after = getattr(pane, "_feed_generation", None)
                already_reloaded = (
                    isinstance(gen_before, int)
                    and isinstance(gen_after, int)
                    and gen_after != gen_before
                )
                if not already_reloaded:
                    pane.reload_feed()

    def switch_to_troubleshoot(self) -> None:
        """Switch the main view to the Troubleshooting pane."""
        if hasattr(self.window, "_on_open_troubleshooting"):
            self.window._on_open_troubleshooting()
        elif hasattr(self.window, "stack") and self.window.stack:
            self.window.stack.set_visible_child_name("troubleshoot")

    def switch_to_mods_list(self, game_id: str, mod_uid: str | None = None) -> None:
        """Switch to a specific game's mod list and highlight a mod."""
        win = self.window
        if getattr(win, "_subscriptions_cleaned", False) is True:
            return
        if win._scroll_to_mod_source_id != 0:
            GLib.source_remove(win._scroll_to_mod_source_id)
            win._scroll_to_mod_source_id = 0

        game_domain = get_game_domain(str(game_id))
        mod_uid_str = str(mod_uid) if mod_uid is not None else ""

        plugin = plugin_registry.find_plugin(str(game_id))
        target_game_id = plugin.game_id if plugin else str(game_id)
        target_domain = plugin.domain_name if plugin else game_domain

        cur_game = get_active_game_id()
        cur_plugin = plugin_registry.find_plugin(cur_game)
        cur_game_id = cur_plugin.game_id if cur_plugin else cur_game
        cur_domain = cur_plugin.domain_name if cur_plugin else get_game_domain(cur_game)

        game_changed = (
            target_game_id.lower() != cur_game_id.lower()
            and target_domain.lower() != cur_domain.lower()
        )

        if not _is_target_game_available(str(game_id), plugin, game_changed):
            self.show_toast(translate("ui.controllers.navigation.mod_not_available"))
            return

        def _load_pending() -> bool:
            return getattr(getattr(win, "mod_sync", None), "is_load_pending", False) is True

        wait_for_load = game_changed
        # The loaded model is authoritative for the current game. Switching games
        # already starts an asynchronous library load, so navigation needs no DB I/O.
        if not game_changed and mod_uid_str:
            found_in_store = False
            for idx in range(win.list_store.get_n_items()):
                it = win.list_store.get_item(idx)
                if isinstance(it, ModItem):
                    it_mid = str(getattr(it, "mod_uid", "") or "")
                    it_gid = str(getattr(it, "group_id", "") or "")
                    active_fn = getattr(it, "active_file_name", None) or ""
                    if (
                        it_mid == mod_uid_str
                        or it_gid == mod_uid_str
                        or active_fn == mod_uid_str
                        or it.title.casefold() == mod_uid_str.casefold()
                    ):
                        found_in_store = True
                        break
            if not found_in_store:
                if not _load_pending():
                    self.show_toast(translate("ui.controllers.navigation.mod_not_available"))
                    return
                wait_for_load = True

        if game_changed:
            if hasattr(win, "on_game_selected"):
                win.on_game_selected(target_game_id)

        win.mod_sync.clear_search()

        # Check if active filters would hide the target mod and reset if needed
        has_active_adv = win.has_active_filters
        if has_active_adv:
            win.filter_panel.reset_filters()
            self.show_toast(translate("ui.controllers.navigation.cleared_filters"))

        matched_row = None
        child = win.nav_list.get_first_child()
        while child:
            if getattr(child, "_is_game_row", False):
                gid = getattr(child, "game_id", None)
                if gid:
                    if (
                        gid.lower() == target_game_id.lower()
                        or gid.lower() == str(game_id).lower()
                        or get_game_domain(gid).lower() == target_domain.lower()
                    ):
                        matched_row = child
                        break
            child = child.get_next_sibling()

        if (
            isinstance(matched_row, Gtk.ListBoxRow)
            and win.nav_list.get_selected_row() != matched_row
        ):
            win.nav_list.select_row(matched_row)

        win.stack.set_visible_child_name("list")

        if not mod_uid_str:
            return

        def _try_focus_item() -> bool:
            if wait_for_load and _load_pending():
                return False
            n = win.selection_model.get_n_items()
            for i in range(n):
                item = win.selection_model.get_item(i)
                if isinstance(item, ModItem):
                    item_mod_uid = str(getattr(item, "mod_uid", "") or "")
                    item_group_id = str(getattr(item, "group_id", "") or "")
                    active_fn = getattr(item, "active_file_name", None) or ""
                    if (
                        item_mod_uid == mod_uid_str
                        or item_group_id == mod_uid_str
                        or active_fn == mod_uid_str
                        or item.title.casefold() == mod_uid_str.casefold()
                    ):
                        if hasattr(win, "mod_sync") and hasattr(
                            win.mod_sync, "cancel_scroll_restore"
                        ):
                            win.mod_sync.cancel_scroll_restore()
                        win.selection_model.select_item(i, unselect_rest=True)
                        win.details_pane.bind_item(item)
                        win.column_view.grab_focus()
                        _scroll_and_center_row(
                            win.column_view, i, n, restorer=self._center_scroll_restorer
                        )
                        return True

            return False

        # Attempt immediate 0ms selection
        if _try_focus_item():
            return

        # Poll at 16ms intervals; do not burn through the post-load budget while
        # progressive loading is still running on slower hardware.
        pending_budget = [600]

        def _poll_scroll_to_mod(attempts_left: int = 120) -> bool:
            win._scroll_to_mod_source_id = 0
            if (
                getattr(win, "_subscriptions_cleaned", False) is True
                or get_game_domain(get_active_game_id()).lower() != target_domain.lower()
            ):
                return GLib.SOURCE_REMOVE
            if wait_for_load and _load_pending():
                if pending_budget[0] > 0:
                    pending_budget[0] -= 1
                    win._scroll_to_mod_source_id = GLib.timeout_add(
                        16, _poll_scroll_to_mod, attempts_left
                    )
                    return GLib.SOURCE_REMOVE
            if _try_focus_item():
                return GLib.SOURCE_REMOVE

            if attempts_left > 0:
                win._scroll_to_mod_source_id = GLib.timeout_add(
                    16, _poll_scroll_to_mod, attempts_left - 1
                )
            else:
                self.show_toast(translate("ui.controllers.navigation.mod_not_available"))
            return GLib.SOURCE_REMOVE

        win._scroll_to_mod_source_id = GLib.timeout_add(16, _poll_scroll_to_mod, 120)

    def _ensure_list_view_active(self) -> None:
        """Ensure the main window view stack and sidebar row are focused on the mod list."""
        win = self.window
        if hasattr(win, "stack") and win.stack.get_visible_child_name() != "list":
            win.stack.set_visible_child_name("list")

        if hasattr(win, "nav_list") and win.nav_list:
            from dunamodmanager.core.config import config

            active_gid = config.active_game_id
            child = win.nav_list.get_first_child()
            matched_row = None
            while child:
                if getattr(child, "_is_game_row", False):
                    gid = getattr(child, "game_id", None)
                    if gid and (
                        gid.lower() == str(active_gid).lower()
                        or get_game_domain(gid).lower() == str(active_gid).lower()
                    ):
                        matched_row = child
                        break
                child = child.get_next_sibling()
            if (
                isinstance(matched_row, Gtk.ListBoxRow)
                and win.nav_list.get_selected_row() != matched_row
            ):
                win.nav_list.select_row(matched_row)

    def select_mod_by_id(self, mod_uid: str) -> bool:
        """Find, select, and scroll to a mod in the main mod list by its mod_uid or group_id."""
        win = self.window
        target_id = str(mod_uid).strip()
        if not target_id or not hasattr(win, "selection_model") or not hasattr(win, "column_view"):
            return False

        # First attempt: search within current filtered view
        n = win.selection_model.get_n_items()
        for i in range(n):
            item = win.selection_model.get_item(i)
            if not item:
                continue
            item_mid = str(getattr(item, "mod_uid", "") or "").strip()
            item_gid = str(getattr(item, "group_id", "") or "").strip()
            if item_mid == target_id or item_gid == target_id:
                self._ensure_list_view_active()
                if hasattr(win, "mod_sync") and hasattr(win.mod_sync, "cancel_scroll_restore"):
                    win.mod_sync.cancel_scroll_restore()
                win.selection_model.select_item(i, unselect_rest=True)
                _scroll_and_center_row(win.column_view, i, n, restorer=self._center_scroll_restorer)
                return True

        # Second attempt: check if mod exists in library store but is hidden by active filter/search
        backing_store = getattr(win, "list_store", None) or getattr(win, "mod_store", None)
        found_in_store = False
        if backing_store:
            for j in range(backing_store.get_n_items()):
                m = backing_store.get_item(j)
                if m and (
                    str(getattr(m, "mod_uid", "") or "").strip() == target_id
                    or str(getattr(m, "group_id", "") or "").strip() == target_id
                ):
                    found_in_store = True
                    break

        if found_in_store:
            # Dynamically clear active search query and reset filters to reveal target mod
            win.mod_sync.clear_search()
            if hasattr(win, "_on_clear_dependent_filter_clicked"):
                win._on_clear_dependent_filter_clicked()
            if hasattr(win, "_on_reset_filters_clicked"):
                win._on_reset_filters_clicked()

            # Retry selection in refreshed model
            n = win.selection_model.get_n_items()
            for i in range(n):
                item = win.selection_model.get_item(i)
                if not item:
                    continue
                item_mid = str(getattr(item, "mod_uid", "") or "").strip()
                item_gid = str(getattr(item, "group_id", "") or "").strip()
                if item_mid == target_id or item_gid == target_id:
                    self._ensure_list_view_active()
                    if hasattr(win, "mod_sync") and hasattr(win.mod_sync, "cancel_scroll_restore"):
                        win.mod_sync.cancel_scroll_restore()
                    win.selection_model.select_item(i, unselect_rest=True)
                    _scroll_and_center_row(
                        win.column_view, i, n, restorer=self._center_scroll_restorer
                    )
                    return True

        return False
