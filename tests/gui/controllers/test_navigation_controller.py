"""Unit tests for NavigationController."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gio, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.gui.controllers.navigation import NavigationController  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402


def _create_mock_nav_row(game_id=None, target_id=None):
    row = MagicMock()
    if game_id is not None:
        row.game_id = game_id
    if target_id is not None:
        row.target_id = target_id
    return row


def _create_mock_window():
    from tests.gui.controllers.helpers import create_mock_window

    return create_mock_window(nav_list=True)


def test_navigation_switch_to_views() -> None:
    win = _create_mock_window()
    win.list_store.get_n_items.return_value = 1
    controller = NavigationController(win)

    row_mods = _create_mock_nav_row(game_id="Test Game")
    row_dl = MagicMock()
    win.library_pane.management_section.downloads_row = row_dl
    win.downloads_pane = MagicMock()

    row_logs = _create_mock_nav_row(target_id="logs")
    row_feed = _create_mock_nav_row(target_id="activity")

    rows = [row_mods, row_logs, row_feed]
    win.nav_list.get_row_at_index.side_effect = lambda i: rows[i] if i < len(rows) else None

    with patch("dunamodmanager.gui.controllers.navigation.get_config") as mock_cfg:
        mock_cfg.return_value = MagicMock(active_game_id="Test Game")
        controller.switch_to_mods()
        win.nav_list.select_row.assert_called_with(row_mods)

    controller.switch_to_downloads()
    win.nav_list.select_row.assert_called_with(row_dl)
    win.stack.set_visible_child_name.assert_called_with("downloads")
    win.downloads_pane.ensure_polling.assert_called_once()

    controller.switch_to_logs()
    win.nav_list.select_row.assert_called_with(row_logs)

    win.activity_pane = MagicMock()
    controller.switch_to_activity_feed()
    win.nav_list.select_row.assert_called_with(row_feed)
    win.stack.set_visible_child_name.assert_called_with("activity")
    win.activity_pane.reload_feed.assert_called_once()

    controller.switch_to_activity_feed(filter_category="NEW_MAIN_BRANCH")
    win.activity_pane.set_filter_category.assert_called_with("NEW_MAIN_BRANCH")
    win.nav_list.select_row.assert_called_with(row_feed)

    win._on_open_troubleshooting = MagicMock()
    controller.switch_to_troubleshoot()
    win._on_open_troubleshooting.assert_called_once()


def test_navigation_select_mod_by_id_found() -> None:
    win = _create_mock_window()
    controller = NavigationController(win)

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        name="Mod One",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        name="Mod Two",
    )

    selection_model = MagicMock()
    selection_model.get_n_items.return_value = 2
    selection_model.get_item.side_effect = lambda i: [item1, item2][i] if i < 2 else None
    win.selection_model = selection_model

    # Select existing mod 102
    result = controller.select_mod_by_id("7de77ab8-a9ad-530a-a2d0-6818cd9293c6")
    assert result is True
    selection_model.select_item.assert_called_with(1, unselect_rest=True)
    win.column_view.scroll_to.assert_called_once_with(
        1,
        None,
        Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT,
        None,
    )


def test_navigation_scroll_and_center_row() -> None:
    """Verify that _scroll_and_center_row centers the row using vadjustment."""
    from dunamodmanager.gui.controllers.navigation import _scroll_and_center_row

    column_view = MagicMock()
    vadj = MagicMock()
    vadj.get_upper.return_value = 1000.0
    vadj.get_page_size.return_value = 200.0
    column_view.get_vadjustment.return_value = vadj

    # 10 items total, upper 1000 -> row_height = 100
    # target row index 5 -> target_y = 500
    # centered_val = 500 + 50 - 100 = 450
    _scroll_and_center_row(column_view, 5, 10)

    column_view.scroll_to.assert_called_once_with(
        5,
        None,
        Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT,
        None,
    )
    vadj.set_value.assert_called_with(450.0)


def test_navigation_select_mod_by_id_not_found() -> None:
    win = _create_mock_window()
    controller = NavigationController(win)

    selection_model = MagicMock()
    selection_model.get_n_items.return_value = 0
    win.selection_model = selection_model
    win.list_store = Gio.ListStore.new(ModItem)

    result = controller.select_mod_by_id("999")
    assert result is False


def test_switch_to_mod_waits_for_pending_initial_load(monkeypatch) -> None:
    from dunamodmanager.gui.controllers import navigation

    win = _create_mock_window()
    win._scroll_to_mod_source_id = 0
    win._search_query = ""
    win.search_entry.get_text.return_value = ""
    win.has_active_filters = False
    win.mod_sync.is_load_pending = True
    win.list_store = Gio.ListStore.new(ModItem)
    win.selection_model = Gtk.MultiSelection.new(win.list_store)
    monkeypatch.setattr(navigation, "get_active_game_id", lambda: "test_game")
    timeout = MagicMock(return_value=1)
    monkeypatch.setattr(GLib, "timeout_add", timeout)
    item = ModItem(mod_uid="test_mod", title="Test Mod")

    NavigationController(win).switch_to_mods_list("test_game", item.mod_uid)
    win.show_toast.assert_not_called()
    _, callback, attempts = timeout.call_args.args
    win.list_store.append(item)
    win.mod_sync.is_load_pending = False
    assert callback(attempts) == GLib.SOURCE_REMOVE
    assert win.selection_model.is_selected(0)
    win.details_pane.bind_item.assert_called_once_with(item)


def test_switch_to_activity_feed_does_not_double_reload_when_map_triggers_reload() -> None:
    """Verify switch_to_activity_feed avoids a duplicate reload_feed when mapping reloads."""
    win = _create_mock_window()
    controller = NavigationController(win)

    reload_calls = 0

    class FakeActivityPane:
        def __init__(self) -> None:
            self._feed_generation = 0
            self._dirty = True

        def on_map(self) -> None:
            if self._dirty:
                self._dirty = False
                self.reload_feed()

        def reload_feed(self) -> None:
            nonlocal reload_calls
            reload_calls += 1
            self._feed_generation += 1

    pane = FakeActivityPane()
    win.activity_pane = pane
    win.stack.set_visible_child_name.side_effect = lambda name: (
        pane.on_map() if name == "activity" else None
    )

    # First switch: mapping the dirty pane reloads once; navigation must not reload a second time.
    controller.switch_to_activity_feed()
    assert reload_calls == 1

    # Second switch when clean: no map reload happens, so navigation triggers a single reload.
    controller.switch_to_activity_feed()
    assert reload_calls == 2


def test_main_window_cleanup_sources_cancels_collision_debounce_timer() -> None:
    """Verify MainWindow._cleanup_sources cancels mod_actions collision timers."""
    from types import SimpleNamespace

    from gi.repository import GLib

    from dunamodmanager.gui.controllers.mod_actions import ModActionsController
    from dunamodmanager.gui.main_window import MainWindow

    class DummyWindow(MainWindow):
        def __init__(self) -> None:
            self._window_idle_sources: list[int] = []
            self._requirement_sync = None
            self._game_batch_tasks: dict[str, object] = {}
            self._disconnect_preferences_close_handler = MagicMock()
            self._finish_refresh = MagicMock()
            self.mod_sync = MagicMock()
            self.update_checker = MagicMock()
            self.mod_actions = ModActionsController(self)  # type: ignore[arg-type]
            self._selection_debounce_timer = SimpleNamespace(source_id=0)
            self._scroll_to_mod_source_id = 0
            self._deps_updated_timeout_id = 0
            self._resize_settled_timer_id = 0

    win = DummyWindow()
    win.mod_actions._collision_debounce_source_id = GLib.timeout_add(60000, lambda: False)
    assert win.mod_actions._collision_debounce_source_id != 0

    win._cleanup_sources()
    assert win.mod_actions._collision_debounce_source_id == 0


def test_switch_to_mods_transitions_stack_before_sidebar_row_exists() -> None:
    """switch_to_mods still opens list/empty when the active game row is not yet in nav_list."""
    win = _create_mock_window()
    win.list_store.get_n_items.return_value = 0
    win.mod_sync.is_load_pending = True
    controller = NavigationController(win)

    with patch("dunamodmanager.gui.controllers.navigation.get_config") as mock_cfg:
        mock_cfg.return_value = MagicMock(active_game_id="new_game")
        controller.switch_to_mods()
        win.nav_list.select_row.assert_not_called()
        win.stack.set_visible_child_name.assert_called_once_with("list")

        win.stack.set_visible_child_name.reset_mock()
        win.mod_sync.is_load_pending = False
        controller.switch_to_mods()
        win.stack.set_visible_child_name.assert_called_once_with("empty")


def test_switch_to_mod_preserves_attempts_while_load_is_pending_and_cancels_scroll_restore(
    monkeypatch,
) -> None:
    """Slow progressive loads do not exhaust post-load retries and focus cancels scroll restore."""
    from dunamodmanager.gui.controllers import navigation

    win = _create_mock_window()
    win._scroll_to_mod_source_id = 0
    win._search_query = ""
    win.search_entry.get_text.return_value = ""
    win.has_active_filters = False
    win.mod_sync.is_load_pending = True
    win.list_store = Gio.ListStore.new(ModItem)
    win.selection_model = Gtk.MultiSelection.new(win.list_store)
    monkeypatch.setattr(navigation, "get_active_game_id", lambda: "test_game")
    scheduled: list[tuple[object, int]] = []
    monkeypatch.setattr(
        GLib,
        "timeout_add",
        lambda _delay, fn, attempts: scheduled.append((fn, attempts)) or len(scheduled),
    )
    item = ModItem(mod_uid="slow_mod", title="Slow Mod")

    NavigationController(win).switch_to_mods_list("test_game", item.mod_uid)
    assert len(scheduled) == 1
    cb, attempts = scheduled[-1]
    assert attempts == 120

    # While load is still pending, polling does not decrement post-load attempts.
    assert callable(cb)
    assert cb(attempts) == GLib.SOURCE_REMOVE
    assert scheduled[-1][1] == 120

    # Once load finishes, focusing cancels mod_sync's scroll restore so it cannot clobber focus.
    win.list_store.append(item)
    win.mod_sync.is_load_pending = False
    assert scheduled[-1][0](scheduled[-1][1]) == GLib.SOURCE_REMOVE
    win.mod_sync.cancel_scroll_restore.assert_called_once()
    assert win.selection_model.is_selected(0)


pytestmark = pytest.mark.usefixtures("test_plugin")
