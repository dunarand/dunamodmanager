"""Centralized semantic text overflow, ellipsization, and tooltip policy for GTK 4 / Libadwaita."""

from __future__ import annotations

from enum import StrEnum
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk, Pango  # type: ignore

from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.markup import safe_markup_escape, sanitize_display_text

ELLIPSIZE_END = Pango.EllipsizeMode.END
ELLIPSIZE_MIDDLE = Pango.EllipsizeMode.MIDDLE
WRAP_WORD_CHAR = Pango.WrapMode.WORD_CHAR
ALIGN_CENTER = Gtk.Align.CENTER

DEFAULT_COMBO_CLOSED_MAX_CHARS: int = 28
DEFAULT_COMBO_LIST_MAX_CHARS: int = 56
DEFAULT_COMBO_LIST_LINES: int = 2


class TextKind(StrEnum):
    """Semantic classification of displayed text governing truncation direction."""

    TITLE = "title"
    IDENTIFIER = "identifier"


def get_ellipsize_mode(kind: TextKind | str) -> Pango.EllipsizeMode:
    """Return the Pango ellipsize mode corresponding to the semantic text kind.

    - TITLE (mod titles, author names, prose): truncates at the end (ELLIPSIZE_END).
    - IDENTIFIER (filenames, release assets, paths, versions): truncates in the middle
      (ELLIPSIZE_MIDDLE) so differentiating suffixes (platform, arch, extension) remain visible.
    """
    if kind == TextKind.IDENTIFIER:
        return ELLIPSIZE_MIDDLE
    return ELLIPSIZE_END


def _extract_item_text(item: Any) -> str:
    """Extract display string from a GObject list model item (StringObject, EnumListItem, etc.)."""
    if item is None:
        return ""
    if hasattr(item, "get_string"):
        return str(item.get_string() or "")
    if hasattr(item, "get_name"):
        return str(item.get_name() or "")
    return str(item)


def configure_label_overflow(
    label: Gtk.Label,
    text: str | None = None,
    *,
    kind: TextKind = TextKind.TITLE,
    lines: int = 1,
    hexpand: bool | None = None,
    max_width_chars: int | None = None,
    tooltip: str | None = None,
) -> Gtk.Label:
    """Configure Pango ellipsization, line clamping, expansion, and tooltip on a Gtk.Label."""
    clean_text = sanitize_display_text(text) if text is not None else None
    if clean_text is not None:
        label.set_text(clean_text)

    label.set_ellipsize(get_ellipsize_mode(kind))

    if lines > 1:
        label.set_wrap(True)
        label.set_wrap_mode(WRAP_WORD_CHAR)
        label.set_lines(lines)
    else:
        label.set_wrap(False)
        label.set_lines(1)

    if max_width_chars is not None:
        label.set_max_width_chars(max_width_chars)
    else:
        label.set_max_width_chars(-1)

    if hexpand is not None:
        label.set_hexpand(hexpand)

    resolved_tip = (
        sanitize_display_text(tooltip)
        if tooltip is not None
        else (clean_text if clean_text is not None else label.get_text())
    )
    label.set_tooltip_text(resolved_tip if resolved_tip else None)
    return label


class _WrappingMenuLabel(Gtk.Label):
    """Wrapping label that keeps horizontal sizing independent of vertical height."""

    def do_get_request_mode(self) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation: OrientationValue, for_size: int) -> tuple[int, int, int, int]:
        if orientation == Gtk.Orientation.HORIZONTAL:
            minimum, natural, _, _ = Gtk.Label.do_measure(self, orientation, -1)
            return minimum, natural, -1, -1
        return Gtk.Label.do_measure(self, orientation, for_size)


def create_wrapping_menu_label(text: str) -> Gtk.Label:
    """Let the menu allocate the width and give the label enough height for the full text."""
    return _WrappingMenuLabel(
        label=sanitize_display_text(text),
        xalign=0.0,
        wrap=True,
        wrap_mode=WRAP_WORD_CHAR,
        max_width_chars=0,
    )


def _setup_combo_item(factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
    """Module-level setup callback for Adw.ComboRow / Gtk.DropDown item factories."""
    kind: TextKind = getattr(factory, "_text_kind", TextKind.TITLE)
    max_chars: int | None = getattr(factory, "_max_chars", None)
    lines: int = getattr(factory, "_lines", 1)

    lbl = Gtk.Label(xalign=0.0)
    lbl.set_valign(ALIGN_CENTER)
    configure_label_overflow(
        lbl,
        kind=kind,
        lines=lines,
        max_width_chars=max_chars,
    )
    list_item.set_child(lbl)


def _bind_combo_item(_factory: Gtk.SignalListItemFactory, list_item: Gtk.ListItem) -> None:
    """Module-level bind callback for Adw.ComboRow / Gtk.DropDown item factories."""
    lbl = list_item.get_child()
    item = list_item.get_item()
    if isinstance(lbl, Gtk.Label):
        text = sanitize_display_text(_extract_item_text(item))
        lbl.set_text(text)
        lbl.set_tooltip_text(text if text else None)


def create_combo_factories(
    kind: TextKind = TextKind.TITLE,
    *,
    closed_max_chars: int = DEFAULT_COMBO_CLOSED_MAX_CHARS,
    list_max_chars: int = DEFAULT_COMBO_LIST_MAX_CHARS,
    list_lines: int = DEFAULT_COMBO_LIST_LINES,
) -> tuple[Gtk.SignalListItemFactory, Gtk.SignalListItemFactory]:
    """Create decoupled (closed_factory, popover_list_factory) for Adw.ComboRow or Gtk.DropDown.

    - closed_factory: compact single-line label for the inline row button.
    - popover_list_factory: multi-line wrapping label for the opened selection popover.
    """
    closed_factory = Gtk.SignalListItemFactory()
    closed_factory._text_kind = kind  # type: ignore[attr-defined]
    closed_factory._max_chars = closed_max_chars  # type: ignore[attr-defined]
    closed_factory._lines = 1  # type: ignore[attr-defined]
    closed_factory.connect("setup", _setup_combo_item)
    closed_factory.connect("bind", _bind_combo_item)

    list_factory = Gtk.SignalListItemFactory()
    list_factory._text_kind = kind  # type: ignore[attr-defined]
    list_factory._max_chars = list_max_chars  # type: ignore[attr-defined]
    list_factory._lines = max(1, list_lines)  # type: ignore[attr-defined]
    list_factory.connect("setup", _setup_combo_item)
    list_factory.connect("bind", _bind_combo_item)

    return closed_factory, list_factory


def _sync_combo_row_tooltip(combo_row: Adw.ComboRow, _pspec: Any = None) -> None:
    """Synchronize the closed Adw.ComboRow tooltip with its currently selected item text."""
    selected_item = combo_row.get_selected_item()
    if selected_item is None:
        model = combo_row.get_model()
        idx = int(combo_row.get_selected())
        if model is not None and 0 <= idx < model.get_n_items():
            selected_item = model.get_item(idx)
    text = sanitize_display_text(_extract_item_text(selected_item))
    combo_row.set_tooltip_text(text if text else None)


def configure_combo_row_overflow(
    combo_row: Adw.ComboRow,
    *,
    kind: TextKind = TextKind.TITLE,
    closed_max_chars: int = DEFAULT_COMBO_CLOSED_MAX_CHARS,
    list_max_chars: int = DEFAULT_COMBO_LIST_MAX_CHARS,
    list_lines: int = DEFAULT_COMBO_LIST_LINES,
) -> Adw.ComboRow:
    """Configure an Adw.ComboRow with semantic ellipsization, 2-line popover items, and tooltips."""
    closed_factory, list_factory = create_combo_factories(
        kind,
        closed_max_chars=closed_max_chars,
        list_max_chars=list_max_chars,
        list_lines=list_lines,
    )
    combo_row.set_factory(closed_factory)
    combo_row.set_list_factory(list_factory)

    if not getattr(combo_row, "_overflow_tooltip_connected", False):
        combo_row._overflow_tooltip_connected = True  # type: ignore[attr-defined]
        combo_row.connect("notify::selected", _sync_combo_row_tooltip)
        combo_row.connect("notify::selected-item", _sync_combo_row_tooltip)
        combo_row.connect("notify::model", _sync_combo_row_tooltip)

    _sync_combo_row_tooltip(combo_row)
    return combo_row


def configure_action_row_overflow(
    row: Adw.ActionRow,
    *,
    title: str | None = None,
    subtitle: str | None = None,
    title_lines: int = 1,
    subtitle_lines: int = 1,
    tooltip: str | None = None,
    escape_markup: bool = True,
    use_markup: bool | None = None,
) -> Adw.ActionRow:
    """Configure line clamping, markup escaping, and automatic full-text tooltip on an ActionRow."""
    if use_markup is not None:
        row.set_use_markup(use_markup)
        if not use_markup:
            escape_markup = False

    row.set_title_lines(title_lines)
    if hasattr(row, "set_subtitle_lines"):
        row.set_subtitle_lines(subtitle_lines)

    if title is not None:
        row.set_title(safe_markup_escape(title) if escape_markup else sanitize_display_text(title))
    if subtitle is not None and hasattr(row, "set_subtitle"):
        row.set_subtitle(
            safe_markup_escape(subtitle) if escape_markup else sanitize_display_text(subtitle)
        )

    if tooltip is not None:
        clean_tip = sanitize_display_text(tooltip)
        row.set_tooltip_text(clean_tip if clean_tip else None)
    else:
        raw_title = sanitize_display_text(title if title is not None else (row.get_title() or ""))
        raw_sub = sanitize_display_text(
            subtitle
            if subtitle is not None
            else (row.get_subtitle() if hasattr(row, "get_subtitle") else "")
        )
        if raw_title and raw_sub:
            row.set_tooltip_text(f"{raw_title}\n{raw_sub}")
        elif raw_title:
            row.set_tooltip_text(raw_title)
        elif raw_sub:
            row.set_tooltip_text(raw_sub)
        else:
            row.set_tooltip_text(None)

    return row
