"""Unit tests for text cell scoping badge lifecycle and recycling."""

from unittest.mock import MagicMock

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402 # type: ignore

from dunamodmanager.core.troubleshooting.constants import (  # noqa: E402
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
)
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.views.text_cells import (  # noqa: E402
    bind_text_cell,
    setup_text_cell,
    unbind_text_cell,
)


def test_text_cell_badge_lifecycle_and_recycling() -> None:
    factory = Gtk.SignalListItemFactory()
    list_item = Gtk.ListItem()
    mock_window = MagicMock()
    mock_window._bisection_scoping_game_id = None
    setup_text_cell(factory, list_item, "title", window=mock_window)

    cell_box = list_item.get_child()
    assert cell_box is not None
    label = cell_box.get_first_child()
    assert label is not None
    # Scoping badge widget is created lazily only when scoping mode needs it
    assert label.get_next_sibling() is None

    # Bind pinned mod item while NOT in scoping mode -> badge remains uncreated/hidden
    pinned_mod = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod A",
        user_tags=[{"name": TAG_ALWAYS_INCLUDE}],
    )
    list_item.get_item = MagicMock(return_value=pinned_mod)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "title", window=mock_window)

    assert label.get_next_sibling() is None

    # Enter scoping mode -> badge is created lazily and becomes visible on notify("title")
    mock_window._bisection_scoping_game_id = "testgame"
    pinned_mod.notify("title")
    badge_label = label.get_next_sibling()
    assert isinstance(badge_label, Gtk.Label)
    assert badge_label.get_visible()
    assert badge_label.get_text() == "Pinned"

    # Recycle cell for an unpinned mod item in scoping mode
    plain_mod = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod B",
        user_tags=[],
    )
    list_item.get_item = MagicMock(return_value=plain_mod)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "title", window=mock_window)

    assert not badge_label.get_visible()

    # Recycle cell back to pinned mod item in scoping mode
    list_item.get_item = MagicMock(return_value=pinned_mod)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "title", window=mock_window)

    assert badge_label.get_visible()
    assert badge_label.get_text() == "Pinned"

    # Recycle cell to excluded mod item in scoping mode
    excluded_mod = ModItem(
        mod_uid="78f2f25b-9833-5654-b6f6-50294bc54538",
        source="nexus",
        provider_mod_id="103",
        title="Mod C",
        user_tags=[{"tag_id": TAG_NEVER_INCLUDE}],
    )
    list_item.get_item = MagicMock(return_value=excluded_mod)  # type: ignore[method-assign]
    bind_text_cell(factory, list_item, "title", window=mock_window)

    assert badge_label.get_visible()
    assert badge_label.get_text() == "Excluded"

    # Exit scoping mode -> badge hides on notify("title")
    mock_window._bisection_scoping_game_id = None
    excluded_mod.notify("title")
    assert not badge_label.get_visible()

    # Unbind cell
    unbind_text_cell(factory, list_item, "title")
    assert not badge_label.get_visible()


def test_text_cell_size_request_and_shrink_bounds() -> None:
    """Verify text cell allows shrinking so it does not overflow column bounds."""
    factory = Gtk.SignalListItemFactory()
    list_item = Gtk.ListItem()
    setup_text_cell(factory, list_item, "author")

    lbl = list_item.get_child()
    assert isinstance(lbl, Gtk.Label)

    # Set long author text and ensure minimum horizontal measured width is not clamped to 80px
    lbl.set_text("yellingintothevoid")
    min_w, _, _, _ = lbl.measure(Gtk.Orientation.HORIZONTAL, 38)
    # Total minimum requisition with 6+6 margins must comfortably fit within an 80px column
    assert min_w <= 30


def test_text_cell_semantic_ellipsize_modes() -> None:
    """Verify semantic overflow modes: END for titles/prose, MIDDLE for identifiers."""
    from gi.repository import Pango  # type: ignore

    factory = Gtk.SignalListItemFactory()

    # Titles and authors use Gtk.Label with END ellipsize
    for prop in ("title", "author"):
        li = Gtk.ListItem()
        setup_text_cell(factory, li, prop)
        child = li.get_child()
        lbl = child.get_first_child() if prop == "title" else child
        assert isinstance(lbl, Gtk.Label)
        assert lbl.get_ellipsize() == Pango.EllipsizeMode.END

    # Categories uses Gtk.Inscription with ELLIPSIZE_END
    cat_li = Gtk.ListItem()
    setup_text_cell(factory, cat_li, "categories")
    cat_widget = cat_li.get_child()
    assert isinstance(cat_widget, Gtk.Inscription)
    assert cat_widget.get_text_overflow() == Gtk.InscriptionOverflow.ELLIPSIZE_END

    version_li = Gtk.ListItem()
    setup_text_cell(factory, version_li, "active_version")
    version_widget = version_li.get_child()
    assert isinstance(version_widget, Gtk.Inscription)
    assert version_widget.get_text_overflow() == Gtk.InscriptionOverflow.ELLIPSIZE_MIDDLE


def test_text_cell_lazy_query_tooltip_and_presanitized_fields() -> None:
    """Bind leaves tooltips lazy via query-tooltip while ModItem pre-sanitizes text."""
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Raw\x00Title",
        author="Raw\x00Author",
        categories="Raw\x00Category",
        update_date="2026-06-01T12:00:00Z",
        active_file_name="pkg_v1.zip",
        files=[
            {
                "file_name": "pkg_v1.zip",
                "local_version": "1.0.0",
                "version": "2.0.0",
                "status": "Downloaded",
                "is_outdated": True,
                "download_date": "2026-06-02T12:00:00Z",
            }
        ],
    )
    assert item.title == "Raw\x00Title"
    assert item._sanitized_title == "Raw\ufffdTitle"
    assert item._sanitized_author == "Raw\ufffdAuthor"
    assert item._sanitized_categories == "Raw\ufffdCategory"

    item.title = "Plain Title"
    assert item._sanitized_title == "Plain Title"
    item.update_from_dict({"title": "Next\x00Title", "author": "Updated\x00Author"})
    assert item._sanitized_title == "Next\ufffdTitle"
    assert item._sanitized_author == "Updated\ufffdAuthor"

    from dunamodmanager.gui.views.text_cells import (
        _on_text_cell_query_tooltip,
        teardown_text_cell,
    )

    for prop, expected_tip in (
        ("title", "Next\ufffdTitle"),
        ("author", "Updated\ufffdAuthor"),
        ("categories", "Raw\ufffdCategory"),
        ("active_version", "1.0.0 → 2.0.0"),
        ("update_date", f"{item.formatted_update_date}\n{item.update_date}"),
        ("active_download_date", f"{item.formatted_download_date}\n{item.active_download_date}"),
    ):
        factory = Gtk.SignalListItemFactory()
        li = Gtk.ListItem()
        setup_text_cell(factory, li, prop)
        li.get_item = MagicMock(return_value=item)  # type: ignore[method-assign]
        bind_text_cell(factory, li, prop)

        child = li.get_child()
        lbl = getattr(child, "_lbl", child)
        assert isinstance(lbl, Gtk.Widget)
        # Tooltip is not eagerly attached on bind
        assert lbl.get_tooltip_text() is None
        assert lbl.get_has_tooltip() is True

        tooltip = MagicMock()
        assert _on_text_cell_query_tooltip(lbl, 10, 10, False, tooltip) is True
        tooltip.set_text.assert_called_once_with(expected_tip)

        unbind_text_cell(factory, li, prop)
        teardown_text_cell(factory, li, prop)
        assert _on_text_cell_query_tooltip(lbl, 10, 10, False, MagicMock()) is False

    # Unavailable mod shows localized unavailable tooltip lazily
    item.is_unavailable = True
    title_factory = Gtk.SignalListItemFactory()
    li = Gtk.ListItem()
    setup_text_cell(title_factory, li, "title")
    li.get_item = MagicMock(return_value=item)  # type: ignore[method-assign]
    bind_text_cell(title_factory, li, "title")
    lbl = getattr(li.get_child(), "_lbl", None)
    assert isinstance(lbl, Gtk.Label)
    tooltip = MagicMock()
    assert _on_text_cell_query_tooltip(lbl, 0, 0, False, tooltip) is True
    assert "Next\ufffdTitle" in tooltip.set_text.call_args[0][0]


def test_mod_column_view_destroy_releases_recycled_cells() -> None:
    """Mount and remove a library row, then verify its recycled cells are released."""
    import weakref

    from dunamodmanager.gui.views.mod_column_view import ModColumnView
    from tests.async_helpers import find_widgets, reclaim_weakrefs, wait_until

    window = Gtk.Window()
    view = ModColumnView()
    window.set_child(view)
    title = "Recycled test row"
    view.populate_items([ModItem(title=title)], progressive=False)

    def has_bound_row(column_view: ModColumnView) -> bool:
        return any(label.get_text() == title for label in find_widgets(column_view, Gtk.Label))

    factories = dict(view._cell_factories)
    status_factory = factories["status"]
    title_factory = factories["title"]

    def cells_recycled() -> bool:
        return bool(status_factory._status_cell_pool and title_factory._text_cell_pool)

    try:
        window.present()
        wait_until(lambda column_view=view: has_bound_row(column_view))
        view.clear_items()
        wait_until(cells_recycled)
        assert not has_bound_row(view)
        cell_refs = (
            weakref.ref(status_factory._status_cell_pool[0]),
            weakref.ref(title_factory._text_cell_pool[0]),
        )
        view.emit("destroy")
    finally:
        window.set_child(None)
        window.destroy()

    del view
    reclaim_weakrefs(*cell_refs)
    assert all(ref() is None for ref in cell_refs)
