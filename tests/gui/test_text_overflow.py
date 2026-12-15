"""Behavioral unit tests for centralized GUI text overflow and truncation utilities."""

from __future__ import annotations

from gi.repository import Adw, Gtk, Pango  # type: ignore

from dunamodmanager.gui.utils.text_overflow import (
    TextKind,
    _bind_combo_item,
    _setup_combo_item,
    configure_action_row_overflow,
    configure_combo_row_overflow,
    configure_label_overflow,
    create_combo_factories,
    get_ellipsize_mode,
)


def test_get_ellipsize_mode_by_semantic_kind() -> None:
    """Verify TITLE maps to END truncation while IDENTIFIER maps to MIDDLE truncation."""
    assert get_ellipsize_mode(TextKind.TITLE) == Pango.EllipsizeMode.END
    assert get_ellipsize_mode(TextKind.IDENTIFIER) == Pango.EllipsizeMode.MIDDLE


def test_configure_label_overflow_single_and_multiline() -> None:
    """Verify configure_label_overflow sets ellipsization, wrapping, and tooltip synchronization."""
    lbl = Gtk.Label()
    asset_name = "ModFramework_linux_x64_5.4.23.2.zip"

    configure_label_overflow(
        lbl,
        asset_name,
        kind=TextKind.IDENTIFIER,
        lines=1,
        hexpand=True,
    )
    assert lbl.get_text() == asset_name
    assert lbl.get_ellipsize() == Pango.EllipsizeMode.MIDDLE
    assert lbl.get_wrap() is False
    assert lbl.get_lines() == 1
    assert lbl.get_max_width_chars() == -1
    assert lbl.get_hexpand() is True
    assert lbl.get_tooltip_text() == asset_name

    # Reconfigure as 2-line wrapped popover label with explicit custom tooltip
    configure_label_overflow(
        lbl,
        "Extended Mod Title With Multiple Words",
        kind=TextKind.TITLE,
        lines=2,
        max_width_chars=48,
        tooltip="Custom Full Tooltip",
    )
    assert lbl.get_ellipsize() == Pango.EllipsizeMode.END
    assert lbl.get_wrap() is True
    assert lbl.get_wrap_mode() == Pango.WrapMode.WORD_CHAR
    assert lbl.get_lines() == 2
    assert lbl.get_max_width_chars() == 48
    assert lbl.get_tooltip_text() == "Custom Full Tooltip"

    # Empty string clears tooltip cleanly
    configure_label_overflow(lbl, "", kind=TextKind.TITLE)
    assert lbl.get_tooltip_text() is None


def test_create_combo_factories_and_item_binding() -> None:
    """Verify closed factory is single-line while list_factory wraps across 2 lines."""
    closed_factory, list_factory = create_combo_factories(
        TextKind.IDENTIFIER,
        closed_max_chars=26,
        list_max_chars=54,
        list_lines=2,
    )

    class _DummyListItem:
        def __init__(self, item: object) -> None:
            self._child: Gtk.Widget | None = None
            self._item = item

        def set_child(self, child: Gtk.Widget | None) -> None:
            self._child = child

        def get_child(self) -> Gtk.Widget | None:
            return self._child

        def get_item(self) -> object:
            return self._item

    str_obj = Gtk.StringObject.new("Archive_v2.1.0_linux_x64.tar.gz")
    closed_item = _DummyListItem(str_obj)
    _setup_combo_item(closed_factory, closed_item)  # type: ignore[arg-type]
    _bind_combo_item(closed_factory, closed_item)  # type: ignore[arg-type]

    closed_lbl = closed_item.get_child()
    assert isinstance(closed_lbl, Gtk.Label)
    assert closed_lbl.get_ellipsize() == Pango.EllipsizeMode.MIDDLE
    assert closed_lbl.get_wrap() is False
    assert closed_lbl.get_lines() == 1
    assert closed_lbl.get_max_width_chars() == 26
    assert closed_lbl.get_text() == "Archive_v2.1.0_linux_x64.tar.gz"
    assert closed_lbl.get_tooltip_text() == "Archive_v2.1.0_linux_x64.tar.gz"

    list_item = _DummyListItem(str_obj)
    _setup_combo_item(list_factory, list_item)  # type: ignore[arg-type]
    _bind_combo_item(list_factory, list_item)  # type: ignore[arg-type]

    list_lbl = list_item.get_child()
    assert isinstance(list_lbl, Gtk.Label)
    assert list_lbl.get_ellipsize() == Pango.EllipsizeMode.MIDDLE
    assert list_lbl.get_wrap() is True
    assert list_lbl.get_lines() == 2
    assert list_lbl.get_max_width_chars() == 54
    assert list_lbl.get_tooltip_text() == "Archive_v2.1.0_linux_x64.tar.gz"

    # Null/empty item handling
    empty_item = _DummyListItem(None)
    _setup_combo_item(list_factory, empty_item)  # type: ignore[arg-type]
    _bind_combo_item(list_factory, empty_item)  # type: ignore[arg-type]
    empty_lbl = empty_item.get_child()
    assert isinstance(empty_lbl, Gtk.Label)
    assert empty_lbl.get_text() == ""
    assert empty_lbl.get_tooltip_text() is None


def test_configure_combo_row_overflow_syncs_selected_tooltip() -> None:
    """Verify Adw.ComboRow updates its tooltip automatically when model or selection changes."""
    combo = Adw.ComboRow()
    configure_combo_row_overflow(combo, kind=TextKind.IDENTIFIER)
    assert combo.get_factory() is not None
    assert combo.get_list_factory() is not None
    assert combo.get_tooltip_text() is None

    options = [
        "BinaryPkg_linux_x64_1.0.0.zip",
        "BinaryPkg_win_x64_1.0.0.zip",
    ]
    combo.set_model(Gtk.StringList.new(options))
    combo.set_selected(0)
    assert combo.get_tooltip_text() == "BinaryPkg_linux_x64_1.0.0.zip"

    combo.set_selected(1)
    assert combo.get_tooltip_text() == "BinaryPkg_win_x64_1.0.0.zip"

    # Empty model clears tooltip without error
    combo.set_model(Gtk.StringList.new([]))
    assert combo.get_tooltip_text() is None


def test_configure_action_row_overflow_escapes_markup_and_sets_tooltip() -> None:
    """Verify ActionRow line clamping, Pango entity escaping, and automatic tooltip composition."""
    row = Adw.ActionRow()
    configure_action_row_overflow(
        row,
        title="Textures & Shaders <4K>",
        subtitle="ID: mod_101",
        title_lines=1,
        subtitle_lines=1,
    )
    assert row.get_title_lines() == 1
    assert row.get_subtitle_lines() == 1
    assert row.get_title() == "Textures &amp; Shaders &lt;4K&gt;"
    assert row.get_subtitle() == "ID: mod_101"
    assert row.get_tooltip_text() == "Textures & Shaders <4K>\nID: mod_101"
