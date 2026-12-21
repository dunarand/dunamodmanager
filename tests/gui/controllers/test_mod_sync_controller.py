"""Unit tests for ModSyncController."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
from gi.repository import GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.events import ModListUpdated, event_bus  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.core.models.profile_draft import ProfileDraftSession  # noqa: E402
from dunamodmanager.gui.controllers.mod_sync import ModSyncController  # noqa: E402
from dunamodmanager.gui.library_pane.filter_panel import FilterPanel  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.views.mod_column_view import ModColumnView  # noqa: E402
from tests.gui.identity_data import uid as fixture_uid  # noqa: E402


def _pump_sync_idle(
    controller: ModSyncController, view: ModColumnView, max_ticks: int = 200
) -> None:
    """Deterministically drain GLib idle ticks for progressive load and deferred finish."""
    ctx = GLib.MainContext.default()
    ticks = 0
    while (
        view._populate_idle_source_id != 0
        or getattr(controller, "_finish_idle_source_id", 0) != 0
        or (hasattr(controller, "_scroll_restorer") and controller._scroll_restorer.is_active)
        or ctx.pending()
    ) and ticks < max_ticks:
        ctx.iteration(False)
        ticks += 1
    assert view._populate_idle_source_id == 0
    assert getattr(controller, "_finish_idle_source_id", 0) == 0


def _synthetic_mod_dicts(count: int, seed_offset: int = 3000) -> list[dict]:
    return [
        {
            "mod_uid": fixture_uid(seed_offset + i),
            "title": f"Synthetic Mod {i}",
            "categories": "General",
            "author": f"Author {i}",
            "user_tags": [],
            "files": [{"file_name": f"mod_{i}.zip", "status": "Downloaded"}],
        }
        for i in range(count)
    ]


def _create_mock_mod_item(mod_uid: str, name: str) -> ModItem:
    return ModItem(
        mod_uid=mod_uid,
        title=name,
        categories="General",
        author="Author",
        user_tags=[],
        files=[{"file_name": f"{name}.zip", "status": "Downloaded"}],
    )


def _create_mock_window(items: list[ModItem] | None = None) -> MagicMock:
    from tests.gui.controllers.helpers import create_mock_window

    return create_mock_window(active_game="Test Game", items=items or [])


def test_mod_sync_cleanup_cancels_sources() -> None:
    win = _create_mock_window()
    controller = ModSyncController(win)

    # Simulate active source IDs
    controller._load_debounce_source_id = 101
    controller._progressive_load_source_id = 102

    with patch("dunamodmanager.gui.controllers.mod_sync.GLib.source_remove") as mock_remove:
        controller.cleanup()
        assert mock_remove.call_count == 2
        mock_remove.assert_any_call(101)
        mock_remove.assert_any_call(102)

    assert controller._load_debounce_source_id == 0
    assert controller._progressive_load_source_id == 0


def test_loading_without_a_game_clears_old_mods_without_scanning() -> None:
    """Fresh/reset state completes loading as an empty library without an invalid domain."""
    win = _create_mock_window([_create_mock_mod_item("101", "Previous Mod")])
    win._get_selected_mods.return_value = []
    win.mod_column_view = None
    win._selection_idle_id = 0
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"
    win.manager.get_local_mods.side_effect = ValueError("empty domain")
    controller = ModSyncController(win)
    completed = MagicMock()

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", side_effect=dispatch),
        patch("dunamodmanager.gui.controllers.mod_sync.GLib.idle_add"),
    ):
        get_config.return_value.get_active_game_id.return_value = ""
        get_config.return_value.active_game_id = ""
        try:
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            win.manager.get_local_mods.assert_not_called()
            assert win.list_store.get_n_items() == 0
            assert controller.get_mod_item_by_id("101") is None
            assert not controller.is_load_pending
            win.begin_busy.assert_not_called()
            win.stack.set_visible_child_name.assert_called_with("empty")
            win.show_toast.assert_not_called()
            completed.assert_called_once_with()
        finally:
            controller.cleanup()


def test_mod_sync_rebuild_indices_and_lookup() -> None:
    item1 = _create_mock_mod_item("101", "Mod One")
    item2 = _create_mock_mod_item("102", "Mod Two")
    win = _create_mock_window([item1, item2])
    controller = ModSyncController(win)

    controller._rebuild_mod_indices()

    # Lookup by mod_uid
    assert controller.get_mod_item_by_id("101") is item1
    assert controller.get_mod_item_by_id("102") is item2
    assert controller.get_mod_item_by_id("999") is None

    # Lookup by group_id
    assert item1.group_id == "101_Mod One"
    assert controller._get_mod_item_by_id("101_Mod One") is item1
    assert controller._get_mod_item_by_id("102_Mod Two") is item2


def _attach_filter_panel(win, monkeypatch) -> FilterPanel:
    win._search_query = ""
    panel = FilterPanel(win)
    monkeypatch.setattr(panel, "get_mapped", lambda: True)
    win.filter_panel = panel
    win.filter = Gtk.CustomFilter.new(panel.filter_mod_func)
    win.filter_model = Gtk.FilterListModel.new(win.list_store, win.filter)
    win._build_filter_panel_content.side_effect = lambda: panel.build_filter_panel_content(
        refresh_metadata=False
    )
    panel.build_filter_panel_content(refresh_metadata=False)
    panel.filter_untagged = True
    panel._notify_filter_changed()
    return panel


def test_mod_sync_update_tags_in_place(monkeypatch) -> None:
    item = _create_mock_mod_item("101", "Test Framework")
    win = _create_mock_window([item])
    controller = ModSyncController(win)
    controller._rebuild_mod_indices()

    panel = _attach_filter_panel(win, monkeypatch)
    assert win.filter_model.get_n_items() == 1
    assert panel._count_badges["tag_properties", "untagged"].get_text() == "1"
    new_tags = [{"tag_id": "essential", "name": "Essential", "color": "#00ff00"}]
    controller.update_mod_tags_in_place("101", new_tags)

    assert item.user_tags == new_tags
    assert "essential" in item.search_index
    assert win.filter_model.get_n_items() == 0
    assert panel._count_badges["tag_properties", "untagged"].get_text() == "0"


def test_mod_sync_update_multiple_mod_tags_in_place(monkeypatch) -> None:
    item1 = _create_mock_mod_item("101", "Mod One")
    item2 = _create_mock_mod_item("102", "Mod Two")
    win = _create_mock_window([item1, item2])
    controller = ModSyncController(win)
    controller._rebuild_mod_indices()

    panel = _attach_filter_panel(win, monkeypatch)
    assert win.filter_model.get_n_items() == 2
    changes = []
    win.filter.connect("changed", lambda _filter, change: changes.append(change))
    tags1 = [{"tag_id": "core", "name": "Core", "color": "#ff0000"}]
    tags2 = [{"tag_id": "visual", "name": "Visual", "color": "#0000ff"}]

    controller.update_multiple_mod_tags_in_place({"101": tags1, "102": tags2})

    assert item1.user_tags == tags1
    assert item2.user_tags == tags2
    # Filter changed must only be signaled once for the batch
    assert len(changes) == 1
    assert win.filter_model.get_n_items() == 0
    assert panel._count_badges["tag_properties", "untagged"].get_text() == "0"


def test_mod_sync_progressive_full_reload_defers_items_and_completes_once(monkeypatch) -> None:
    """Full reload streams items lazily across idle ticks and emits completion exact-once."""
    win = _create_mock_window()
    view = ModColumnView(window=win)
    win.mod_column_view = view
    win.list_store = view.list_store
    win.selection_model = view.selection_model
    win.col_selection = view.selection_model
    win._selection_idle_id = 0
    win.has_active_filters = False
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"

    raw_mods = _synthetic_mod_dicts(65, seed_offset=4100)
    win.manager.get_local_mods.return_value = raw_mods
    controller = ModSyncController(win)
    completed = MagicMock()
    events_received: list[ModListUpdated] = []
    unsub = event_bus.subscribe(ModListUpdated, events_received.append)

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", side_effect=dispatch),
    ):
        get_config.return_value.get_active_game_id.return_value = "Test Game"
        get_config.return_value.active_game_id = "Test Game"
        try:
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            # Only initial batch mounted synchronously; completion deferred until chunks finish
            assert view.list_store.get_n_items() == 16
            assert completed.call_count == 0
            assert len(events_received) == 0

            _pump_sync_idle(controller, view)

            assert view.list_store.get_n_items() == 65
            assert completed.call_count == 1
            assert len(events_received) == 1
            assert events_received[0].game_id == "Test Game"
            win._build_filter_panel_content.assert_called_once_with()
            win.filter.changed.assert_not_called()
            assert controller.get_mod_item_by_id(raw_mods[-1]["mod_uid"]) is not None
        finally:
            unsub()
            controller.cleanup()


def test_full_reload_refreshes_details_for_preserved_multi_selection(test_plugin) -> None:
    win = _create_mock_window()
    win.current_game = test_plugin.game_id
    view = ModColumnView(window=win)
    win.mod_column_view = view
    win.list_store = view.list_store
    win.selection_model = view.selection_model
    win.col_selection = view.selection_model
    win._selection_idle_id = 0
    win.has_active_filters = False
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"

    original = _synthetic_mod_dicts(3)
    old_items = [ModItem(**mod) for mod in original]
    view.populate_items(old_items, progressive=False)
    view.selection_model.select_range(0, 2, True)
    win._get_selected_mods.return_value = old_items[:2]
    win.manager.get_local_mods.return_value = [
        {**mod, "author": "Updated Author"} for mod in original
    ]
    controller = ModSyncController(win)
    try:
        with patch(
            "dunamodmanager.gui.controllers.mod_sync.run_in_background",
            side_effect=lambda task, ok, _error: ok(task()),
        ):
            controller.load_mods_from_db(immediate=True)
            _pump_sync_idle(controller, view)

        selection = view.selection_model.get_selection()
        assert selection.get_size() == 2
        selected = [view.selection_model.get_item(selection.get_nth(i)) for i in range(2)]
        assert [item.group_id for item in selected] == [item.group_id for item in old_items[:2]]
        assert all(item.author == "Updated Author" for item in selected)
        win.details_pane.bind_item.assert_called_with(None, count=2, selected_mods=selected)
    finally:
        controller.cleanup()
        view._on_view_destroy()


def test_mod_sync_full_reload_reapplies_filter_when_filters_active() -> None:
    """When facet filters are active, full reload re-notifies filter change upon completion."""
    win = _create_mock_window()
    view = ModColumnView(window=win)
    win.mod_column_view = view
    win.list_store = view.list_store
    win.selection_model = view.selection_model
    win.col_selection = view.selection_model
    win._selection_idle_id = 0
    win.has_active_filters = True
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"

    win.manager.get_local_mods.return_value = _synthetic_mod_dicts(32, seed_offset=4200)
    controller = ModSyncController(win)
    completed = MagicMock()

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", side_effect=dispatch),
    ):
        get_config.return_value.get_active_game_id.return_value = "Test Game"
        get_config.return_value.active_game_id = "Test Game"
        try:
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            _pump_sync_idle(controller, view)

            assert view.list_store.get_n_items() == 32
            assert completed.call_count == 1
            win.filter.changed.assert_called_once_with(Gtk.FilterChange.DIFFERENT)
        finally:
            controller.cleanup()


def test_mod_sync_invalidate_pending_loads_cancels_inflight_and_deferred_finish() -> None:
    """Invalidating pending loads drops stale worker results and deferred finish ticks."""
    win = _create_mock_window()
    view = ModColumnView(window=win)
    win.mod_column_view = view
    win.list_store = view.list_store
    win.selection_model = view.selection_model
    win.col_selection = view.selection_model
    win._selection_idle_id = 0
    win.has_active_filters = False
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"

    captured_jobs: list[tuple] = []
    win.manager.get_local_mods.return_value = _synthetic_mod_dicts(40, seed_offset=4300)
    controller = ModSyncController(win)
    completed = MagicMock()
    events_received: list[ModListUpdated] = []
    unsub = event_bus.subscribe(ModListUpdated, events_received.append)

    def capture(task, on_success, on_error):
        captured_jobs.append((task, on_success, on_error))

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", side_effect=capture),
    ):
        get_config.return_value.get_active_game_id.return_value = "Game A"
        get_config.return_value.active_game_id = "Game A"
        try:
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            assert len(captured_jobs) == 1
            task, on_success, _on_error = captured_jobs[0]
            mods_payload = task()

            # Invalidate before worker callback runs on main thread
            controller.invalidate_pending_loads()
            on_success(mods_payload)
            _pump_sync_idle(controller, view)

            assert view.list_store.get_n_items() == 0
            assert completed.call_count == 0
            assert len(events_received) == 0

            # Start another load, stream chunks, then invalidate before deferred finish runs
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            assert len(captured_jobs) == 2
            task2, on_success2, _ = captured_jobs[1]
            on_success2(task2())
            ctx = GLib.MainContext.default()
            ticks = 0
            while view._populate_idle_source_id != 0 and ticks < 100:
                ctx.iteration(False)
                ticks += 1
            assert getattr(controller, "_finish_idle_source_id", 0) != 0

            controller.invalidate_pending_loads()
            assert getattr(controller, "_finish_idle_source_id", 0) == 0
            _pump_sync_idle(controller, view)

            assert completed.call_count == 0
            assert len(events_received) == 0
        finally:
            unsub()
            controller.cleanup()


def test_mod_sync_load_error_and_teardown_guards() -> None:
    """Worker errors clear pending loads and skip mutations once subscriptions are cleaned."""
    win = _create_mock_window()
    win._selection_idle_id = 0
    win.mod_column_view = None
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"
    win.manager.get_local_mods.side_effect = RuntimeError("db read failed")
    controller = ModSyncController(win)
    completed = MagicMock()

    def dispatch_error(task, on_success, on_error):
        try:
            on_success(task())
        except Exception as exc:
            on_error(exc)

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch(
            "dunamodmanager.gui.controllers.mod_sync.run_in_background",
            side_effect=dispatch_error,
        ),
        patch("dunamodmanager.gui.controllers.mod_sync.GLib.idle_add"),
    ):
        get_config.return_value.get_active_game_id.return_value = "Test Game"
        get_config.return_value.active_game_id = "Test Game"
        try:
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            assert not controller.is_load_pending
            win.begin_busy.assert_not_called()
            win.end_busy.assert_not_called()
            win.show_toast.assert_called_once()
            win.stack.set_visible_child_name.assert_called_with("empty")
            completed.assert_not_called()

            win._subscriptions_cleaned = True
            controller.load_mods_from_db(immediate=True)
            win.manager.get_local_mods.assert_called_once()
        finally:
            controller.cleanup()


@pytest.mark.parametrize(
    "sort_col",
    ["Status", "Title", "Author", "Categories", "Version", "Updated", "Downloaded"],
)
@pytest.mark.parametrize("sort_dir", [Gtk.SortType.ASCENDING, Gtk.SortType.DESCENDING])
def test_mod_sync_presort_keeps_sort_model_tail_monotonic(
    sort_col: str, sort_dir: Gtk.SortType
) -> None:
    """Off-main pre-sorting prevents progressive chunks from invalidating visible sorted rows."""
    win = _create_mock_window()
    view = ModColumnView(window=win)
    view.column_view.sort_by_column(view.column_objects[sort_col], sort_dir)
    win.mod_column_view = view
    win.list_store = view.list_store
    win.selection_model = view.selection_model
    win.col_selection = view.selection_model
    win._selection_idle_id = 0
    win.has_active_filters = False
    win.profile_draft_session = None
    win.stack.get_visible_child_name.return_value = "list"

    statuses = ["Enabled", "Disabled", "Downloaded"]
    raw_mods = [
        {
            "mod_uid": fixture_uid(6000 + i),
            "title": f"Unsorted {(i * 37) % 53:02d} {'alpha' if i % 2 == 0 else 'Beta'} {i}",
            "categories": f"Cat {(i * 11) % 7}",
            "author": f"Dev {(i * 19) % 13}",
            "update_date": f"2026-0{(i % 9) + 1}-{(i % 28) + 1:02d}",
            "active_file_name": f"pkg_{i}.zip",
            "needs_repair": i % 17 == 0,
            "user_tags": [],
            "files": [
                {
                    "file_name": f"pkg_{i}.zip",
                    "status": statuses[i % len(statuses)],
                    "local_version": f"{(i * 3) % 9}.{i % 5}.0",
                    "download_date": f"2026-0{(i % 9) + 1}-{(27 - (i % 27)):02d}",
                }
            ],
        }
        for i in range(60)
    ]
    win.manager.get_local_mods.return_value = raw_mods
    controller = ModSyncController(win)

    sort_changes: list[tuple[int, int, int]] = []
    view.sort_model.connect(
        "items-changed", lambda _m, pos, rem, add: sort_changes.append((pos, rem, add))
    )

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch("dunamodmanager.gui.controllers.mod_sync.run_in_background", side_effect=dispatch),
    ):
        get_config.return_value.get_active_game_id.return_value = "Test Game"
        get_config.return_value.active_game_id = "Test Game"
        get_config.return_value.ui_state = {
            "sort_column": sort_col,
            "sort_direction": int(sort_dir),
        }
        try:
            controller.load_mods_from_db(immediate=True)
            _pump_sync_idle(controller, view)

            assert view.list_store.get_n_items() == 60
            assert len(sort_changes) >= 2
            assert sort_changes[0] == (0, 0, 16)
            for pos, rem, add in sort_changes[1:]:
                assert pos >= 16
                assert rem == 0
                assert add > 0
        finally:
            controller.cleanup()


pytestmark = pytest.mark.usefixtures("test_plugin")


def test_stale_load_error_does_not_discard_current_completion():
    win = _create_mock_window()
    win._subscriptions_cleaned = False
    win.profile_draft_session = None
    win.mod_column_view = None
    win._selection_idle_id = 0
    win.stack.get_visible_child_name.return_value = "list"
    controller = ModSyncController(win)
    jobs = []
    completed = MagicMock()
    with (
        patch("dunamodmanager.gui.controllers.mod_sync.get_config") as get_config,
        patch(
            "dunamodmanager.gui.controllers.mod_sync.run_in_background",
            side_effect=lambda task, success, error: jobs.append((task, success, error)),
        ),
    ):
        get_config.return_value.get_active_game_id.return_value = "test_game"
        get_config.return_value.active_game_id = "test_game"
        try:
            controller.load_mods_from_db(immediate=True)
            controller.load_mods_from_db(immediate=True, on_loaded=completed)
            jobs[0][2](PermissionError("old load denied"))
            jobs[1][1]([])
            completed.assert_called_once_with()
            win.show_toast.assert_not_called()
        finally:
            controller.cleanup()


def test_mod_sync_cleanup_cancels_search_debounce_timer() -> None:
    """ModSyncController.cleanup cancels pending search debounce timers."""
    win = _create_mock_window()
    controller = ModSyncController(win)
    entry = Gtk.SearchEntry()
    entry.set_text("alpha")

    controller.on_search_changed(entry)
    assert controller._search_debounce_timer._source_id is not None

    controller.cleanup()
    assert controller._search_debounce_timer._source_id is None


@pytest.mark.parametrize("change", [None, "profile", "draft"])
def test_reload_mod_item_projects_preview_and_discards_stale_results(monkeypatch, change) -> None:
    from dunamodmanager.gui.controllers import mod_sync

    file_name = "mod.zip"
    mod_uid = fixture_uid(5)
    win = _create_mock_window()
    win.mod_column_view = None
    win.col_scroll.get_vadjustment.return_value = None
    win._selection_idle_id = 0
    win.manager.get_local_mods.return_value = [
        {
            "mod_uid": mod_uid,
            "title": "Preview Mod",
            "active_file_name": file_name,
            "files": [{"file_name": file_name, "status": ModStatus.DISABLED}],
        }
    ]
    config = MagicMock(active_game_id="test_game", get_active_game_id=lambda: "test_game")
    monkeypatch.setattr(mod_sync, "get_config", lambda: config)
    controller = ModSyncController(win)
    with monkeypatch.context() as initial_load:
        initial_load.setattr(
            mod_sync, "run_in_background", lambda task, on_success, on_error: on_success(task())
        )
        controller.load_mods_from_db(immediate=True)
    item = controller.get_mod_item_by_id(mod_uid)
    assert item is not None

    win.viewed_profile_id = "preview_profile"
    win.profile_draft_session = ProfileDraftSession(
        "test_game", win.viewed_profile_id, "Preview", {file_name: ModStatus.DISABLED}
    )
    win.profile_draft_session.set_status(file_name, ModStatus.ENABLED)
    dispatch = MagicMock()
    monkeypatch.setattr(mod_sync, "run_in_background", dispatch)

    def get_local_mods(game_name, *, mod_uids, profile_id, draft_states):
        assert game_name == "test_game"
        assert mod_uids == [mod_uid]
        assert profile_id == "preview_profile"
        assert draft_states == {file_name: ModStatus.ENABLED}
        return [
            {
                "mod_uid": mod_uid,
                "title": "Preview Mod",
                "files": [{"file_name": file_name, "status": draft_states[file_name]}],
            }
        ]

    win.manager.get_local_mods.reset_mock()
    win.manager.get_local_mods.side_effect = get_local_mods
    controller.reload_mod_item(mod_uid)
    win.manager.get_local_mods.assert_not_called()
    task, success, _ = dispatch.call_args.args
    if change == "profile":
        win.viewed_profile_id = "other_profile"
    elif change == "draft":
        win.profile_draft_session.set_status(file_name, ModStatus.DISABLED)
    success(task())

    assert win.list_store.get_item(0) is item
    assert item.active_status == (ModStatus.DISABLED if change else ModStatus.ENABLED)
    if change:
        win._refresh_item_inplace.assert_not_called()
    else:
        win._refresh_item_inplace.assert_called_once_with(item)


def test_search_filter_delta_uses_the_last_query_applied_to_the_model() -> None:
    win = _create_mock_window()
    win.mod_column_view = None
    controller = ModSyncController(win)
    search = Gtk.SearchEntry()
    win.search_entry = search
    with patch.object(controller._search_debounce_timer, "start") as debounce:
        search.set_text("alpha")
        controller.on_search_changed(search)
        callback, *args = debounce.call_args.args
        callback(*args)

        # Both edits arrive before the debounce expires. "beta" is stricter than
        # the pending empty query, but has no containment relation to "alpha".
        search.set_text("")
        controller.on_search_changed(search)
        search.set_text("beta")
        controller.on_search_changed(search)
        callback, *args = debounce.call_args.args
        callback(*args)

        controller.clear_search()

    assert [call.args[0] for call in win.filter.changed.call_args_list] == [
        Gtk.FilterChange.MORE_STRICT,
        Gtk.FilterChange.DIFFERENT,
        Gtk.FilterChange.LESS_STRICT,
    ]
    assert not search.get_text()
    assert win.filter_panel.update_mod_count_header.call_count == 3


def test_clear_search_keeps_rows_visible_across_pending_and_applied_edits() -> None:
    from dunamodmanager.gui.library_pane.filter_matcher import match_mod

    win = _create_mock_window()
    win._search_query = ""
    win.filter_panel.has_active_filters = False
    win.filter_mod_func = lambda item: match_mod(win.filter_panel, item)
    win.filter_panel.window = win
    search = Gtk.SearchEntry()
    win.search_entry = search
    view = ModColumnView(window=win)
    win.mod_column_view = view
    win.filter = view.filter
    controller = ModSyncController(win)
    search.connect("changed", controller.on_search_changed)
    # A real filter evaluation can happen while a search edit is pending.
    try:
        with patch.object(controller._search_debounce_timer, "start") as start:
            search.set_text("alpha")
            view.list_store.append(_create_mock_mod_item("101", "Beta"))
            win.filter.changed(Gtk.FilterChange.DIFFERENT)
            controller.clear_search()
            assert search.get_text() == ""
            assert view.filter_model.get_n_items() == 1

            search.set_text("alpha")
            apply, query = start.call_args.args
            apply(query)
            win.filter.changed(Gtk.FilterChange.DIFFERENT)
            assert view.filter_model.get_n_items() == 0
            controller.clear_search()
            assert view.filter_model.get_n_items() == 1
            assert win.filter_panel.update_mod_count_header.call_count == 2
    finally:
        controller.cleanup()
        view._on_view_destroy()


@pytest.mark.parametrize("state", ["no_window", "no_entry", "closed"])
def test_clear_search_does_not_touch_unavailable_widgets(state: str) -> None:
    win = _create_mock_window()
    win.search_entry = None if state == "no_entry" else MagicMock()
    win._subscriptions_cleaned = state == "closed"
    controller = ModSyncController(None if state == "no_window" else win)

    controller.clear_search()

    if win.search_entry is not None:
        win.search_entry.get_text.assert_not_called()
    win.filter.changed.assert_not_called()


def test_main_window_search_entry_uses_single_debounce_on_changed() -> None:
    """MainWindow search entry connects to changed for a single 150 ms debounce."""
    from dunamodmanager.gui.main_window import MainWindow

    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            win.search_entry.set_text("beta")
            # The model keeps its current query while the changed signal starts the timer.
            assert win._search_query == ""
            assert win.mod_sync._search_debounce_timer._source_id is not None
        finally:
            win._on_close_request(win)
            win.destroy()
            assert win.mod_sync._search_debounce_timer._source_id is None
