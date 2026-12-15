"""Shared test doubles for GUI controller test suites."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gio  # type: ignore # noqa: E402

from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


def create_mock_window(
    *,
    selected_mods: list[Any] | None = None,
    mod_item: Any = None,
    active_game: str = "test_game",
    items: list[ModItem] | None = None,
    nav_list: bool = False,
    nexus_action_result: tuple[int, int, Any] | None = None,
    confirm_dependents_passthrough: bool = False,
    immediate_load_mods: bool = False,
) -> MagicMock:
    """Create a configurable mock MainWindow for controller unit tests."""
    win = MagicMock()
    win.current_game = active_game
    win._get_selected_mods.return_value = selected_mods or []
    win.get_mod_item_by_id.return_value = mod_item
    win._get_mod_item_by_id.return_value = mod_item

    win.spinner = MagicMock()
    win.begin_busy.side_effect = win.spinner.start
    win.end_busy.side_effect = win.spinner.stop
    win.selection_model = MagicMock()
    win.details_pane = MagicMock()
    win.col_scroll = MagicMock()
    win.column_view = MagicMock()
    win.filter = MagicMock()
    win.manager = MagicMock()
    win.show_toast = MagicMock()
    win.navigation = MagicMock()
    win.filter_panel = MagicMock()
    win.stack = MagicMock()
    win.start_batch_task = MagicMock()
    win.update_batch_task = MagicMock()
    win.finish_batch_task = MagicMock()
    win.on_fetch_error = MagicMock()
    win._open_update_urls = MagicMock()
    win.check_for_updates_async = MagicMock()
    win.on_version_changed = MagicMock()
    win._refresh_item_inplace = MagicMock()
    win.reload_mod_item = MagicMock()

    if immediate_load_mods:

        def _mock_load_mods(*_args: Any, on_loaded: Any = None, **_kwargs: Any) -> None:
            if on_loaded:
                on_loaded()

        win.load_mods_from_db = MagicMock(side_effect=_mock_load_mods)
    else:
        win.load_mods_from_db = MagicMock()

    if confirm_dependents_passthrough:
        win._confirm_active_dependents_impact.side_effect = (
            lambda game_name, mod_uids, action, callback, *args, **kwargs: callback()
        )

    if nexus_action_result is not None:
        win.manager.batch_nexus_action.return_value = nexus_action_result

    if items is not None:
        store = Gio.ListStore.new(ModItem)
        items_by_id: dict[str, ModItem] = {}
        for it in items:
            store.append(it)
            if getattr(it, "mod_uid", None):
                items_by_id[str(it.mod_uid)] = it
            if getattr(it, "group_id", None):
                items_by_id[str(it.group_id)] = it
        win.list_store = store
        win.viewed_profile_id = None
        win.profile_draft_session = None
        win.details_pane.current_item = None
        win._get_mod_item_by_id.side_effect = lambda mid: items_by_id.get(str(mid))
        win.col_selection = MagicMock()
        win.col_selection.get_selection.return_value = MagicMock(get_size=lambda: 0)
        win.col_scroll.get_vadjustment.return_value = MagicMock(get_value=lambda: 0.0)

    if nav_list:
        win.nav_list = MagicMock()
        win.nav_list.get_first_child.return_value = None
        win.nav_list.get_row_at_index.return_value = None
        win.nav_list.get_selected_row.return_value = None

    return win


class DummyLifecycleController(LifecycleActionsMixin):
    """Minimal LifecycleActionsMixin harness for recipe and FOMOD tests."""

    def __init__(self, manager: Any, window: Any) -> None:
        self.manager = manager
        self.window = window
        self.toasts: list[str] = []

    def show_toast(self, message: str) -> None:
        self.toasts.append(message)
