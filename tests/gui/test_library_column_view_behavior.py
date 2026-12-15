"""Behavioral tests for ModColumnView sort/search invalidation, selection, and cell recycling."""

from __future__ import annotations

import weakref
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402 # type: ignore

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.views.mod_column_view import ModColumnView  # noqa: E402
from dunamodmanager.gui.views.status_cell import (  # noqa: E402
    _on_status_cell_query_tooltip,
    bind_status_cell,
    setup_status_cell,
    teardown_status_cell,
    unbind_status_cell,
)
from dunamodmanager.gui.views.text_cells import (  # noqa: E402
    _on_text_cell_query_tooltip,
    bind_text_cell,
    setup_text_cell,
    teardown_text_cell,
    unbind_text_cell,
)
from tests.async_helpers import reclaim_weakrefs  # noqa: E402
from tests.gui.identity_data import uid as fixture_uid  # noqa: E402


def _make_synthetic_items(count: int) -> list[ModItem]:
    statuses = (str(ModStatus.ENABLED), str(ModStatus.DISABLED), str(ModStatus.DOWNLOADED))
    items: list[ModItem] = []
    for i in range(count):
        st = statuses[i % 3]
        items.append(
            ModItem(
                mod_uid=fixture_uid(9000 + i),
                title=f"Synthetic Package {i:04d}",
                author=f"SyntheticAuthor_{i % 25:02d}",
                categories=f"Group {i % 5}",
                status=st,
                active_file_name=f"pkg_{i:04d}.zip",
                update_date="2026-06-01T12:00:00Z",
                files=[
                    {
                        "file_name": f"pkg_{i:04d}.zip",
                        "status": st,
                        "local_version": "1.0.0",
                        "version": "1.0.0",
                        "download_date": "2026-06-02T12:00:00Z",
                    }
                ],
            )
        )
    return items


def test_coalesced_sort_preserves_order_prefix_selection_and_editability() -> None:
    """Sorting with an unchanged leading item keeps order, prefix selection, and editability."""
    view = ModColumnView(window=MagicMock())
    try:
        items = _make_synthetic_items(240)
        view.column_view.sort_by_column(view.column_objects["Status"], Gtk.SortType.ASCENDING)
        view.populate_items(items, progressive=False)

        assert view.filter_model.get_n_items() == 240
        assert view.selection_model.get_n_items() == 240

        # Item 0 ("Synthetic Package 0000", Enabled) stays at index 0 in Status ASC & Title ASC.
        first_item = view.selection_model.get_item(0)
        assert isinstance(first_item, ModItem)
        assert first_item.title == "Synthetic Package 0000"

        view.selection_model.select_item(0, True)
        assert view.selection_model.is_selected(0)

        emitted: list[tuple[int, int, int]] = []
        view.selection_model.connect("items-changed", lambda _m, p, r, a: emitted.append((p, r, a)))

        with patch.object(config, "save_ui_state") as mock_save:
            view.column_view.sort_by_column(view.column_objects["Title"], Gtk.SortType.ASCENDING)
            # Sorting persists state via the debounced timer rather than blocking synchronously.
            mock_save.assert_not_called()

        assert emitted, "Expected selection model items-changed signal on sort"
        assert all(pos == 0 for pos, _r, _a in emitted)
        assert view.selection_model.is_selected(0)

        titles = [
            view.selection_model.get_item(i).title
            for i in range(view.selection_model.get_n_items())
        ]
        assert titles == sorted(titles)

        # Selection remains editable after coalesced sort and search/clear cycle.
        view.selection_model.select_item(5, False)
        assert view.selection_model.is_selected(0)
        assert view.selection_model.is_selected(5)

        view.set_search_query("0005")
        assert view.filter_model.get_n_items() == 1
        assert view.selection_model.get_n_items() == 1
        assert view.selection_model.get_item(0).title == "Synthetic Package 0005"
        assert view.selection_model.get_selection().get_size() == 1
        assert view.selection_model.is_selected(0)

        view.set_search_query("__nonexistent__")
        assert view.filter_model.get_n_items() == 0
        assert view.selection_model.get_n_items() == 0

        view.set_search_query("")
        assert view.filter_model.get_n_items() == 240
        assert view.selection_model.get_n_items() == 240
        view.selection_model.select_item(12, True)
        assert view.selection_model.is_selected(12)
        assert not view.selection_model.is_selected(0)
    finally:
        view._on_view_destroy()


def test_version_inscription_clears_markup_attributes_on_recycle() -> None:
    """Recycling a version cell from outdated markup to plain text clears Pango attributes."""
    factory = Gtk.SignalListItemFactory()
    list_item = Gtk.ListItem()
    setup_text_cell(factory, list_item, "active_version")

    widget = list_item.get_child()
    assert isinstance(widget, Gtk.Inscription)

    outdated_item = ModItem(
        mod_uid=fixture_uid(9501),
        title="Outdated Package",
        active_file_name="old.zip",
        files=[
            {
                "file_name": "old.zip",
                "local_version": "1.0.0",
                "version": "2.0.0",
                "status": str(ModStatus.ENABLED),
                "is_outdated": True,
            },
            {
                "file_name": "alt.zip",
                "local_version": "0.9.0",
                "version": "2.0.0",
                "status": str(ModStatus.DOWNLOADED),
                "is_outdated": True,
            },
        ],
    )
    plain_item = ModItem(
        mod_uid=fixture_uid(9502),
        title="Plain Package",
        active_file_name="plain.zip",
        files=[
            {
                "file_name": "plain.zip",
                "local_version": "3.1.4",
                "version": "3.1.4",
                "status": str(ModStatus.ENABLED),
                "is_outdated": False,
            }
        ],
    )

    list_item.get_item = MagicMock(return_value=outdated_item)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "active_version")
    assert widget.get_attributes() is not None
    assert "1.0.0" in (widget.get_text() or "")

    list_item.get_item = MagicMock(return_value=plain_item)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "active_version")
    assert widget.get_attributes() is None
    assert widget.get_text() == "3.1.4"

    tooltip = MagicMock()
    assert _on_text_cell_query_tooltip(widget, 0, 0, False, tooltip) is True
    tooltip.set_text.assert_called_once_with("3.1.4")

    # Repeated unbind and teardown remain safe and suppress stale tooltips.
    unbind_text_cell(factory, list_item, "active_version")
    unbind_text_cell(factory, list_item, "active_version")
    teardown_text_cell(factory, list_item, "active_version")
    assert _on_text_cell_query_tooltip(widget, 0, 0, False, MagicMock()) is False


def test_status_cell_lazy_tooltip_conflict_recycle_and_disconnect_safety() -> None:
    """Status cells resolve normal tooltips lazily and clear conflict tooltips when recycled."""
    factory = Gtk.SignalListItemFactory()
    list_item = Gtk.ListItem()
    setup_status_cell(factory, list_item)

    wrapper = list_item.get_child()
    assert wrapper is not None
    split_btn = wrapper.get_first_child()
    assert isinstance(split_btn, Adw.SplitButton)
    assert split_btn.get_tooltip_text() is None
    assert split_btn.get_has_tooltip() is True

    enabled_item = ModItem(
        mod_uid=fixture_uid(9601),
        title="Enabled Package",
        status=str(ModStatus.ENABLED),
        active_file_name="en.zip",
        files=[{"file_name": "en.zip", "status": str(ModStatus.ENABLED), "local_version": "1.0"}],
    )
    conflict_item = ModItem(
        mod_uid=fixture_uid(9602),
        title="Conflicting Package",
        status=str(ModStatus.ENABLED),
        active_file_name="cf.zip",
        files=[{"file_name": "cf.zip", "status": str(ModStatus.ENABLED), "local_version": "1.0"}],
    )
    conflict_item.has_conflict = True
    conflict_item.conflict_tooltip = "Collision with Synthetic Peer"

    list_item.get_item = MagicMock(return_value=enabled_item)  # type: ignore[method-assign]
    bind_status_cell(factory, list_item)
    assert split_btn.has_css_class("mod-status-enabled")
    assert split_btn.get_tooltip_text() is None
    tip = MagicMock()
    assert _on_status_cell_query_tooltip(split_btn, 0, 0, False, tip) is True
    tip.set_text.assert_called_once_with(str(ModStatus.ENABLED))

    # Recycle to conflict item -> warning class and conflict tooltip
    list_item.get_item = MagicMock(return_value=conflict_item)  # type: ignore[method-assign]
    bind_status_cell(factory, list_item)
    assert split_btn.has_css_class("mod-status-warning")
    assert split_btn.get_tooltip_text() == "Collision with Synthetic Peer"

    other_conflict = _make_synthetic_items(1)[0]
    other_conflict.has_conflict = True
    other_conflict.conflict_tooltip = "Collision with another package"
    list_item.get_item = MagicMock(return_value=other_conflict)  # type: ignore[method-assign]
    with patch.object(split_btn, "update_property", wraps=split_btn.update_property) as update:
        bind_status_cell(factory, list_item)
        assert split_btn.get_tooltip_text() == other_conflict.conflict_tooltip
        update.assert_called_once_with(
            [Gtk.AccessibleProperty.LABEL], [other_conflict.conflict_tooltip]
        )

    # Recycle back to normal item -> clears eager conflict tooltip and restores lazy hover tooltip
    list_item.get_item = MagicMock(return_value=enabled_item)  # type: ignore[method-assign]
    bind_status_cell(factory, list_item)
    assert split_btn.has_css_class("mod-status-enabled")
    assert split_btn.get_tooltip_text() is None
    assert split_btn.get_has_tooltip() is True
    tip2 = MagicMock()
    assert _on_status_cell_query_tooltip(split_btn, 0, 0, False, tip2) is True
    tip2.set_text.assert_called_once_with(str(ModStatus.ENABLED))

    # Repeated unbind and teardown are safe and suppress stale hover tooltips
    unbind_status_cell(factory, list_item)
    unbind_status_cell(factory, list_item)
    teardown_status_cell(factory, list_item)
    assert _on_status_cell_query_tooltip(split_btn, 0, 0, False, MagicMock()) is False


def test_mod_column_view_destroy_disconnects_display_model_and_reclaims_items() -> None:
    """Destroying ModColumnView disconnects its display proxy and allows item reclamation."""
    view = ModColumnView(window=None)
    items = _make_synthetic_items(30)
    first_ref = weakref.ref(items[0])
    view.populate_items(items, progressive=False)
    del items

    display_model = view._display_model
    assert display_model is not None
    assert display_model._handler_id != 0

    view.clear_items()
    view._on_view_destroy()
    assert display_model._handler_id == 0
    assert view._display_model is None

    ctx = GLib.MainContext.default()
    while ctx.pending():
        ctx.iteration(False)
    reclaim_weakrefs(first_ref)
    assert first_ref() is None


def test_position_ordered_pool_reuses_matching_cells_and_updates_changed_metadata() -> None:
    """Scrambled teardown order is normalized on setup while changed metadata still refreshes."""
    factory = Gtk.SignalListItemFactory()
    items = _make_synthetic_items(4)
    list_items: list[Gtk.ListItem] = []
    widgets_by_pos: dict[int, Gtk.Widget] = {}

    for pos, item in enumerate(items):
        li = Gtk.ListItem()
        li.get_item = MagicMock(return_value=item)  # type: ignore[method-assign]
        li.get_position = MagicMock(return_value=pos)  # type: ignore[method-assign]
        setup_text_cell(factory, li, "title")
        bind_text_cell(factory, li, "title")
        child = li.get_child()
        assert child is not None
        widgets_by_pos[pos] = child
        list_items.append(li)

    # Tear down in scrambled order (matching GTK hash-table teardown)
    for pos in (2, 0, 3, 1):
        unbind_text_cell(factory, list_items[pos], "title")
        teardown_text_cell(factory, list_items[pos], "title")

    # Sequential setup pops widgets back in ascending position order
    rebound_items: list[Gtk.ListItem] = []
    for pos in range(4):
        li = Gtk.ListItem()
        setup_text_cell(factory, li, "title")
        assert li.get_child() is widgets_by_pos[pos]

        # Even when reusing the same widget, updated pre-sanitized metadata is reflected
        items[pos].update_from_dict({"title": f"Updated\x00Title {pos}"})
        li.get_item = MagicMock(return_value=items[pos])  # type: ignore[method-assign]
        li.get_position = MagicMock(return_value=pos)  # type: ignore[method-assign]
        bind_text_cell(factory, li, "title")
        lbl = getattr(li.get_child(), "_lbl", None)
        assert isinstance(lbl, Gtk.Label)
        assert lbl.get_text() == f"Updated\ufffdTitle {pos}"
        rebound_items.append(li)

    for li in rebound_items:
        unbind_text_cell(factory, li, "title")
        teardown_text_cell(factory, li, "title")


def test_search_shrink_to_few_results_preserves_order_and_selection_on_clear() -> None:
    view = ModColumnView(window=MagicMock())
    try:
        items = _make_synthetic_items(240)
        matches = [items[0], items[120]]
        for item in matches:
            item.author = "Shared Search Author"
        view.column_view.sort_by_column(view.column_objects["Title"], Gtk.SortType.ASCENDING)
        view.populate_items(items, progressive=False)

        selection = view.selection_model
        assert list(selection) == items
        selection.select_item(0, True)
        selection.select_item(1, False)
        observed_sizes: list[int] = []
        selection.connect(
            "items-changed", lambda model, *_: observed_sizes.append(model.get_n_items())
        )

        view.set_search_query("Shared Search Author")

        assert observed_sizes == [2]
        assert list(selection) == matches
        assert selection.get_selection().get_size() == 1
        assert selection.is_selected(0)

        view.set_search_query("")

        assert list(selection) == items
        assert selection.get_selection().get_size() == 1
        assert selection.is_selected(0)
    finally:
        view._on_view_destroy()


@pytest.mark.parametrize("select_within_replacement", [False, True])
def test_filter_shrink_to_large_subset_keeps_rows_and_selection_on_clear(
    select_within_replacement: bool,
) -> None:
    items = _make_synthetic_items(240)
    matches = [*items[:238:2], items[-1]]
    matching_uids = {item.mod_uid for item in matches}
    filter_active = False
    win = MagicMock()
    win.filter_mod_func = lambda item: not filter_active or item.mod_uid in matching_uids

    view = ModColumnView(window=win)
    try:
        view.column_view.sort_by_column(view.column_objects["Title"], Gtk.SortType.ASCENDING)
        view.populate_items(items, progressive=False)

        selection = view.selection_model
        assert list(selection) == items
        selection.select_item(0, True)
        selection.select_item(239, False)
        if select_within_replacement:
            selection.select_item(1, False)
            selection.select_item(120, False)
        observed_items: list[list[ModItem]] = []
        selection.connect("items-changed", lambda model, *_: observed_items.append(list(model)))

        filter_active = True
        view.filter.changed(Gtk.FilterChange.MORE_STRICT)

        if select_within_replacement:
            assert observed_items == [matches]
        else:
            intermediate, complete = observed_items
            assert 1 < len(intermediate) < len(matches)
            assert intermediate == [*matches[: len(intermediate) - 1], matches[-1]]
            assert complete == matches
        assert list(selection) == matches
        expected_selection = (
            [items[0], items[120], items[-1]]
            if select_within_replacement
            else [items[0], items[-1]]
        )
        assert [
            item for i, item in enumerate(selection) if selection.is_selected(i)
        ] == expected_selection

        filter_active = False
        view.filter.changed(Gtk.FilterChange.LESS_STRICT)

        assert list(selection) == items
        assert [
            item for i, item in enumerate(selection) if selection.is_selected(i)
        ] == expected_selection
    finally:
        view._on_view_destroy()
