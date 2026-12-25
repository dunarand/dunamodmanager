"""Unit tests for ModColumnView population, progressive loading, and search querying."""

from __future__ import annotations

from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # type: ignore  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.styles import apply_app_css  # noqa: E402
from dunamodmanager.gui.views.mod_column_view import ModColumnView  # noqa: E402
from tests.async_helpers import find_widgets, wait_until  # noqa: E402
from tests.gui.identity_data import uid as fixture_uid  # noqa: E402


def _pump_progressive_load(view: ModColumnView, max_ticks: int = 200) -> None:
    """Deterministically drain GLib idle ticks until progressive population completes."""
    ctx = GLib.MainContext.default()
    ticks = 0
    while (view._populate_idle_source_id != 0 or ctx.pending()) and ticks < max_ticks:
        ctx.iteration(False)
        ticks += 1
    assert view._populate_idle_source_id == 0


def _create_synthetic_mod_items(count: int) -> list[ModItem]:
    """Helper to generate synthetic ModItem instances."""
    items = []
    for i in range(count):
        item = ModItem(
            mod_uid=fixture_uid(1000 + i),
            title=f"Synthetic Mod {i}",
            author=f"Author {i}",
            categories="General",
            status=str(ModStatus.DOWNLOADED),
            active_file_name=f"mod_{i}.zip",
            files=[
                {
                    "file_name": f"mod_{i}.zip",
                    "status": str(ModStatus.DOWNLOADED),
                    "version": "1.0.0",
                }
            ],
        )
        items.append(item)
    return items


def test_localized_column_titles_preserve_sort_and_order_across_rebuild(monkeypatch) -> None:
    def translated(key, **_values):
        return f"Localized {key.rsplit('.', 1)[-1]}"

    monkeypatch.setattr("dunamodmanager.gui.views.mod_column_view.translate", translated)
    config.ui_state["columns_order"] = ["Localized author", "Localized title"]
    config.ui_state["sort_column"] = "Localized author"
    view = ModColumnView()
    try:
        assert config.ui_state["columns_order"][:2] == ["Author", "Title"]
        assert config.ui_state["sort_column"] == "Author"
        view.column_view.sort_by_column(view.column_objects["Title"], Gtk.SortType.DESCENDING)
        assert config.ui_state["sort_column"] == "Title"
        assert config.ui_state["sort_direction"] == int(Gtk.SortType.DESCENDING)
        cols = view.column_view
        author = view.column_objects["Author"]
        cols.remove_column(author)
        cols.insert_column(2, author)
        assert config.ui_state["columns_order"][:3] == ["Title", "Status", "Author"]
    finally:
        view._on_view_destroy()

    restored = ModColumnView()
    try:
        assert restored.column_view.get_columns().get_item(2) == restored.column_objects["Author"]
        sorter = restored.column_view.get_sorter()
        assert sorter.get_primary_sort_column() == restored.column_objects["Title"]
        assert sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
    finally:
        restored._on_view_destroy()


def test_date_columns_switch_formats_and_stay_visible_at_minimum_width(monkeypatch) -> None:
    now = 1_700_000_000
    monkeypatch.setattr("dunamodmanager.core.utils.formatting.time.time", lambda: now)
    apply_app_css()
    view = ModColumnView()
    columns = [view.column_objects[name] for name in ("Updated", "Downloaded")]
    for column in columns:
        column.set_fixed_width(180)

    item = ModItem(
        title="Test Mod",
        update_date=str(now - 3 * 86400),
        active_file_name="test.zip",
        files=[{"file_name": "test.zip", "download_date": str(now - 20 * 3600)}],
    )
    view.populate_items([item], progressive=False)
    window = Gtk.Window(child=view, default_width=1000, default_height=240)

    def date_cells() -> list[Gtk.Inscription]:
        return [
            cell
            for cell in find_widgets(view, Gtk.Inscription)
            if cell.has_css_class("relative-date") and cell.get_mapped()
        ]

    def displayed_dates() -> list[str]:
        return [cell.get_text() for cell in date_cells()]

    def compact_dates_fit() -> bool:
        cells = date_cells()
        if [cell.get_text() for cell in cells] != ["3d", "20h"]:
            return False
        for cell, column in zip(cells, columns, strict=True):
            layout = cell.create_pango_layout(cell.get_text())
            layout.set_attributes(cell.get_attributes())
            if not layout.get_pixel_size()[0] <= cell.get_width() <= column.get_fixed_width():
                return False
        return True

    try:
        Gtk.Widget.set_visible(window, True)
        wait_until(lambda: displayed_dates() == ["3 days ago", "20 hours ago"])

        for column in columns:
            column.set_fixed_width(0)
            assert column.get_visible()
        wait_until(compact_dates_fit)
        assert config.ui_state["column_widths_v5"]["Downloaded"] == 30

        item.update_from_dict({"update_date": "invalid timestamp"})
        assert displayed_dates() == ["—", "20h"]
        item.update_from_dict({"update_date": ""})
        assert displayed_dates() == ["", "20h"]

        columns[1].set_fixed_width(180)
        wait_until(lambda: displayed_dates() == ["", "20 hours ago"])

        replacement = ModItem(title="Replacement Mod", update_date=str(now - 5 * 86400))
        view.populate_items([replacement], progressive=False)
        wait_until(lambda: displayed_dates() == ["5d", ""])
        item.update_from_dict({"update_date": str(now - 2 * 86400)})
        columns[0].set_fixed_width(180)
        wait_until(lambda: displayed_dates() == ["5 days ago", ""])
    finally:
        window.destroy()
        view._on_view_destroy()


@pytest.mark.parametrize("trigger", ["Menu", "<Shift>F10", "long-press"])
def test_table_context_menu_targets_the_focused_or_touched_mod(monkeypatch, trigger) -> None:
    view = ModColumnView()
    item = _create_synthetic_mod_items(1)[0]
    view.populate_items([item], progressive=False)
    window = Gtk.Window(child=view, default_width=800, default_height=400)
    opened = []

    def context_menu(**options):
        opened.append(options)
        model = Gio.Menu()
        model.append("Test action", "win.test")
        popover = Gtk.PopoverMenu.new_from_model(model)
        popover.set_parent(options["parent_widget"])
        return popover

    monkeypatch.setattr("dunamodmanager.gui.menus.build_mod_context_menu", context_menu)
    try:
        Gtk.Widget.set_visible(window, True)
        table = view.column_view
        wait_until(
            lambda: any(button.get_width() > 0 for button in find_widgets(table, Adw.SplitButton))
        )
        button = find_widgets(table, Adw.SplitButton)[0]
        controllers = list(table.observe_controllers())
        if trigger == "long-press":
            gesture = next(c for c in controllers if isinstance(c, Gtk.GestureLongPress))
            # Long-pressing an interactive control inside the row is intentionally denied.
            found_btn, btn_bounds = button.compute_bounds(table)
            assert found_btn
            gesture.emit(
                "pressed",
                btn_bounds.get_x() + btn_bounds.get_width() / 2,
                btn_bounds.get_y() + btn_bounds.get_height() / 2,
            )
            assert opened == []

            # Long-pressing the row's non-interactive title label opens the context menu.
            title_label = next(
                lbl for lbl in find_widgets(table, Gtk.Label) if lbl.get_text() == item.title
            )
            found, bounds = title_label.compute_bounds(table)
            assert found
            gesture.emit(
                "pressed",
                bounds.get_x() + bounds.get_width() / 2,
                bounds.get_y() + bounds.get_height() / 2,
            )
        else:
            assert button.grab_focus()
            shortcuts = (
                entry
                for controller in controllers
                if isinstance(controller, Gtk.ShortcutController)
                for entry in controller
            )
            shortcut = next(s for s in shortcuts if s.get_trigger().to_string() == trigger)
            assert shortcut.get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, table)
        assert len(opened) == 1
        assert opened[0]["active_item"] is item
        assert opened[0]["selected_mods"] == [item]
        assert view.selection_model.is_selected(0)
    finally:
        view._on_view_destroy()
        window.destroy()


def test_mod_column_view_populate_immediate() -> None:
    """Test non-progressive item population mounts all items synchronously."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    items = _create_synthetic_mod_items(30)
    finished_called = False

    def _on_finished() -> None:
        nonlocal finished_called
        finished_called = True

    view.populate_items(items, progressive=False, on_finished=_on_finished)

    assert view.list_store.get_n_items() == 30
    assert finished_called is True


def test_mod_column_view_populates_large_model_progressively() -> None:
    """Large batches stream incrementally via GLib idle ticks while preserving all items."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    items = _create_synthetic_mod_items(120)
    chunks_received: list[int] = []
    finished_calls = 0
    changes: list[tuple[int, int, int]] = []
    view.list_store.connect("items-changed", lambda _store, *change: changes.append(change))

    def _on_chunk(chunk: list[ModItem]) -> None:
        chunks_received.append(len(chunk))

    def _on_finished() -> None:
        nonlocal finished_calls
        finished_calls += 1

    view.populate_items(
        items,
        progressive=True,
        initial_count=16,
        chunk_size=24,
        on_chunk_added=_on_chunk,
        on_finished=_on_finished,
    )

    assert view.list_store.get_n_items() == 16
    assert finished_calls == 0
    assert chunks_received == [16]
    assert changes == [(0, 0, 16)]

    _pump_progressive_load(view)

    assert finished_calls == 1
    assert view.list_store.get_n_items() == 120
    assert len(chunks_received) > 1
    assert sum(chunks_received) == 120
    assert all(removed == 0 for _pos, removed, _added in changes[1:])
    mounted_uids = [
        view.list_store.get_item(i).mod_uid for i in range(view.list_store.get_n_items())
    ]
    assert mounted_uids == [item.mod_uid for item in items]


def test_mod_column_view_progressive_lazy_item_factory() -> None:
    """Deferred item_factory constructs only the initial batch synchronously."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)
    raw_records = [
        {
            "mod_uid": fixture_uid(2000 + i),
            "title": f"Lazy Mod {i}",
            "author": f"Author {i}",
            "categories": "General",
            "status": str(ModStatus.DOWNLOADED),
            "active_file_name": f"lazy_{i}.zip",
            "files": [
                {
                    "file_name": f"lazy_{i}.zip",
                    "status": str(ModStatus.DOWNLOADED),
                    "version": "1.0.0",
                }
            ],
        }
        for i in range(80)
    ]
    constructed_uids: list[str] = []
    finished_calls = 0

    def _factory(record: dict[str, object]) -> ModItem:
        constructed_uids.append(str(record["mod_uid"]))
        return ModItem(**record)

    def _on_finished() -> None:
        nonlocal finished_calls
        finished_calls += 1

    view.populate_items(
        raw_records,
        progressive=True,
        initial_count=16,
        chunk_size=24,
        item_factory=_factory,
        on_finished=_on_finished,
    )

    assert len(constructed_uids) == 16
    assert view.list_store.get_n_items() == 16
    assert finished_calls == 0

    _pump_progressive_load(view)

    assert finished_calls == 1
    assert len(constructed_uids) == 80
    assert view.list_store.get_n_items() == 80
    assert [view.list_store.get_item(i).mod_uid for i in range(view.list_store.get_n_items())] == [
        record["mod_uid"] for record in raw_records
    ]


def test_mod_column_view_clear_items_cancels_progressive_chunks_and_selection() -> None:
    """Clearing mid-stream cancels pending chunks, clears selection, and suppresses completion."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    items = _create_synthetic_mod_items(200)
    finished_calls = 0

    def _on_finished() -> None:
        nonlocal finished_calls
        finished_calls += 1

    view.populate_items(
        items,
        progressive=True,
        initial_count=16,
        chunk_size=24,
        on_finished=_on_finished,
    )

    assert view.list_store.get_n_items() == 16
    assert finished_calls == 0
    assert view._populate_idle_source_id != 0
    view.selection_model.select_item(0, True)

    # Clear immediately mid-stream
    view.clear_items()
    assert view.list_store.get_n_items() == 0
    assert view._populate_idle_source_id == 0

    # Pump loop to verify cancelled generation never emits late items or completion callback
    from tests.async_helpers import wait_until

    drained = []
    GLib.idle_add(lambda: drained.append(True) and GLib.SOURCE_REMOVE)
    wait_until(lambda: bool(drained))

    assert view.list_store.get_n_items() == 0
    assert finished_calls == 0
    assert view.selection_model.get_selection().is_empty()


def test_mod_column_view_superseding_populate_cancels_previous_stream() -> None:
    """Starting a new population mid-stream cancels the superseded batch cleanly."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    batch_a = _create_synthetic_mod_items(100)
    batch_b = _create_synthetic_mod_items(45)
    for idx, item in enumerate(batch_b):
        item.mod_uid = fixture_uid(5000 + idx)

    counts = {"a": 0, "b": 0}

    view.populate_items(
        batch_a,
        progressive=True,
        initial_count=10,
        chunk_size=15,
        on_finished=lambda: counts.__setitem__("a", counts["a"] + 1),
    )
    view.populate_items(
        batch_b,
        progressive=True,
        initial_count=10,
        chunk_size=15,
        on_finished=lambda: counts.__setitem__("b", counts["b"] + 1),
    )

    assert view.list_store.get_n_items() == 0
    _pump_progressive_load(view)

    assert counts == {"a": 0, "b": 1}
    assert view.list_store.get_n_items() == 45
    assert [view.list_store.get_item(i).mod_uid for i in range(view.list_store.get_n_items())] == [
        item.mod_uid for item in batch_b
    ]


def test_mod_column_view_destroy_cancels_progressive_load() -> None:
    """Destroying the widget mid-stream cancels idle callbacks and ignores subsequent loads."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)
    host = Gtk.Window()
    host.set_child(view)

    items = _create_synthetic_mod_items(100)
    finished_calls = 0

    def _on_finished() -> None:
        nonlocal finished_calls
        finished_calls += 1

    view.populate_items(
        items,
        progressive=True,
        initial_count=12,
        chunk_size=16,
        on_finished=_on_finished,
    )
    assert view.list_store.get_n_items() == 12
    assert view._populate_idle_source_id != 0

    host.destroy()
    view.run_dispose()

    assert getattr(view, "_is_destroyed", False) is True
    assert view._populate_idle_source_id == 0

    from tests.async_helpers import wait_until

    drained = []
    GLib.idle_add(lambda: drained.append(True) and GLib.SOURCE_REMOVE)
    wait_until(lambda: bool(drained))

    assert finished_calls == 0
    assert view.list_store.get_n_items() == 12

    view.populate_items(items[:10], progressive=False, on_finished=_on_finished)
    assert finished_calls == 0


def test_mod_column_view_preserves_filters_search_and_sort_progressively() -> None:
    """Custom filtering, substring search, and sorting stay consistent across chunks."""
    mock_win = MagicMock()
    mock_win.filter_mod_func = lambda item: item.categories == "Core"
    view = ModColumnView(window=mock_win)

    title_expr = Gtk.PropertyExpression.new(ModItem, None, "title")
    sorter = Gtk.StringSorter.new(title_expr)
    view.sort_model.set_sorter(sorter)

    items = _create_synthetic_mod_items(60)
    for i, item in enumerate(items):
        item.categories = "Core" if i % 3 == 0 else "Visual"
        item.title = f"Mod {59 - i:02d}"
        item.search_index = item.title.lower()

    view.populate_items(items, progressive=True, initial_count=10, chunk_size=15)
    _pump_progressive_load(view)

    assert view.list_store.get_n_items() == 60
    assert view.filter_model.get_n_items() == 20

    filtered_titles = [
        view.filter_model.get_item(i).title for i in range(view.filter_model.get_n_items())
    ]
    assert filtered_titles == sorted(filtered_titles)

    view.set_search_query("mod 5")
    searched_titles = [
        view.filter_model.get_item(i).title for i in range(view.filter_model.get_n_items())
    ]
    assert len(searched_titles) > 0
    assert all("mod 5" in t.lower() for t in searched_titles)

    view.set_search_query("")
    assert view.filter_model.get_n_items() == 20


def test_mod_column_view_search_query_deduplication() -> None:
    """Test set_search_query deduplicates identical queries without redundant filter calls."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    view.set_search_query("test")
    assert view._current_search_query == "test"
    assert view.search_filter.get_search() == "test"

    # Redundant query with whitespace or identical string
    view.set_search_query("  TEST  ")
    assert view._current_search_query == "test"

    # Clearing search query
    view.set_search_query("")
    assert view._current_search_query == ""
    assert view.search_filter.get_search() is None


def test_mod_column_view_replaces_existing_large_batch_progressively() -> None:
    """Replacing a large populated list drains old tail items in bounded chunks before mounting."""
    mock_win = MagicMock()
    view = ModColumnView(window=mock_win)

    old_items = _create_synthetic_mod_items(260)
    view.populate_items(old_items, progressive=False)
    assert view.list_store.get_n_items() == 260

    new_items = _create_synthetic_mod_items(90)
    for idx, item in enumerate(new_items):
        item.mod_uid = fixture_uid(7000 + idx)

    changes: list[tuple[int, int, int]] = []
    view.list_store.connect("items-changed", lambda _s, *c: changes.append(c))
    finished_calls = 0

    def _on_finished() -> None:
        nonlocal finished_calls
        finished_calls += 1

    view.populate_items(
        new_items,
        progressive=True,
        initial_count=16,
        chunk_size=24,
        on_finished=_on_finished,
    )

    # First synchronous trim drops only the offscreen tail >220 before idle chunks drain the rest.
    assert view.list_store.get_n_items() == 220
    assert changes == [(220, 40, 0)]
    assert finished_calls == 0

    _pump_progressive_load(view)

    assert finished_calls == 1
    assert view.list_store.get_n_items() == 90
    assert all(rem <= 80 for _pos, rem, _add in changes[1:])
    assert [view.list_store.get_item(i).mod_uid for i in range(90)] == [
        item.mod_uid for item in new_items
    ]

    # Also verify progressive tail-drain to empty (0 new items) and mid-clear cancellation
    empty_finished = 0
    cancelled_cb = 0

    def _mark_empty() -> None:
        nonlocal empty_finished
        empty_finished += 1

    def _mark_cancelled() -> None:
        nonlocal cancelled_cb
        cancelled_cb += 1

    view.populate_items(old_items, progressive=False)
    view.populate_items([], progressive=True, initial_count=16, on_finished=_mark_cancelled)
    view.clear_items()
    _pump_progressive_load(view)
    assert cancelled_cb == 0
    assert view.list_store.get_n_items() == 0

    view.populate_items(old_items[:120], progressive=False)
    view.populate_items([], progressive=True, initial_count=16, on_finished=_mark_empty)
    assert view.list_store.get_n_items() == 40
    _pump_progressive_load(view)
    assert empty_finished == 1
    assert view.list_store.get_n_items() == 0
