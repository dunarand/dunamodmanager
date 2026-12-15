from __future__ import annotations

import logging
from typing import Any

from gi.repository import Gtk, Pango  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.troubleshooting.constants import (
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.gui.models import ModItem

logger = logging.getLogger(__name__)

MOD_ROW_HEIGHT: int = 38
ALIGN_START = Gtk.Align.START
ALIGN_CENTER = Gtk.Align.CENTER
ELLIPSIZE_END = Pango.EllipsizeMode.END
ORIENTATION_HORIZONTAL = Gtk.Orientation.HORIZONTAL

_PROP_TO_INSCRIPTION_OVERFLOW: dict[str, Gtk.InscriptionOverflow] = {
    "categories": Gtk.InscriptionOverflow.ELLIPSIZE_END,
    "active_version": Gtk.InscriptionOverflow.ELLIPSIZE_MIDDLE,
    "update_date": Gtk.InscriptionOverflow.ELLIPSIZE_END,
    "active_download_date": Gtk.InscriptionOverflow.ELLIPSIZE_END,
}

DATE_COLUMN_PROPERTIES = {
    "update_date": ("update_date_text", "notify::formatted-update-date"),
    "active_download_date": ("download_date_text", "notify::formatted-download-date"),
}

_MAX_TEXT_CELL_POOL: int = 256
_UNBOUND_POOL_POSITION: int = 1_000_000
_CELL_INSET = 6


class DateColumnCells:
    """Select text for the bound date cells on column-width or value changes."""

    def __init__(self, width: int) -> None:
        self._width = width
        self._formats: dict[Gtk.Inscription, tuple[str, str]] = {}

    def set_formats(self, cell: Gtk.Inscription, full: str, compact: str) -> None:
        if full or compact:
            self._formats[cell] = full, compact
        else:
            self.unbind(cell)
        self._update(cell, full, compact, {})

    def unbind(self, cell: Gtk.Inscription) -> None:
        self._formats.pop(cell, None)

    def clear(self) -> None:
        self._formats.clear()

    def resize(self, width: int) -> None:
        self._width = width
        measurements: dict[str, int] = {}
        for cell, (full, compact) in self._formats.items():
            self._update(cell, full, compact, measurements)

    def _update(
        self, cell: Gtk.Inscription, full: str, compact: str, measurements: dict[str, int]
    ) -> None:
        text, inset, scale = full, _CELL_INSET, 1.0
        if full or compact:
            full_width = self._text_width(cell, full, measurements)
            if full_width + 2 * _CELL_INSET > self._width:
                text = compact
                compact_width = self._text_width(cell, text, measurements)
                inset = min(_CELL_INSET, max(0, (self._width - compact_width) // 2))
                if compact_width > self._width:
                    scale = self._width / compact_width

        presentation = (text, inset, scale, full)
        if getattr(cell, "_date_presentation", None) == presentation:
            return
        cell._date_presentation = presentation
        cell.set_margin_start(inset)
        cell.set_margin_end(inset)
        attributes = None
        if scale < 1.0:
            attributes = Pango.AttrList()
            attributes.insert(Pango.attr_scale_new(scale))
        cell.set_attributes(attributes)
        cell.set_text(text)
        cell.update_property([Gtk.AccessibleProperty.LABEL], [full])

    @staticmethod
    def _text_width(cell: Gtk.Inscription, text: str, measurements: dict[str, int]) -> int:
        if text not in measurements:
            measurements[text] = cell.create_pango_layout(text).get_pixel_size()[0]
        return measurements[text]


_TEXT_WIDGET_TYPES = (Gtk.Label, Gtk.Inscription)
_TEXT_NOTIFY_SIGNALS = {
    "title": "notify::title",
    "active_version": "notify::version-markup",
    **{prop: signal for prop, (_, signal) in DATE_COLUMN_PROPERTIES.items()},
}


def _pool_sort_key(widget: Gtk.Widget) -> int:
    pos = getattr(widget, "_last_position", _UNBOUND_POOL_POSITION)
    return pos if isinstance(pos, int) and pos >= 0 else _UNBOUND_POOL_POSITION


_SANITIZED_ATTRS: dict[str, str] = {
    "title": "_sanitized_title",
    "author": "_sanitized_author",
    "categories": "_sanitized_categories",
}

_RAW_ATTRS: dict[str, str] = {
    "title": "_title",
    "author": "_author",
    "categories": "_categories",
}


def _get_sanitized_value(item: Any, prop: str) -> str:
    """Read pre-sanitized string from ModItem or fall back to sanitizing raw value."""
    sanitized_attr = _SANITIZED_ATTRS.get(prop)
    if sanitized_attr is not None:
        val = getattr(item, sanitized_attr, None)
        if isinstance(val, str):
            return val
    raw_attr = _RAW_ATTRS.get(prop)
    raw = getattr(item, raw_attr, None) if raw_attr is not None else getattr(item, f"_{prop}", None)
    if raw is None:
        raw = getattr(item, prop, "")
    return sanitize_display_text(raw)


def _get_cell_tooltip_text(item: Any, prop: str) -> str:
    """Resolve full tooltip text lazily on hover for the given cell item and property."""
    if prop == "active_version":
        tip = getattr(item, "_version_tooltip", None)
        if not isinstance(tip, str):
            tip = getattr(item, "version_tooltip", "")
        return tip if isinstance(tip, str) else str(tip or "")
    if prop in DATE_COLUMN_PROPERTIES:
        attr, _signal = DATE_COLUMN_PROPERTIES[prop]
        full, _compact = getattr(item, attr)
        raw = sanitize_display_text(getattr(item, prop))
        return f"{full}\n{raw}" if full and raw and full != raw else full or raw
    if prop == "title":
        val = _get_sanitized_value(item, "title")
        if getattr(item, "_is_unavailable", getattr(item, "is_unavailable", False)):
            return translate("ui.library.cell.unavailable_tooltip", name=val)
        return val
    return _get_sanitized_value(item, prop)


def _on_text_cell_query_tooltip(
    lbl: Gtk.Widget,
    _x: int,
    _y: int,
    _keyboard_mode: bool,
    tooltip: Gtk.Tooltip,
) -> bool:
    """Populate cell tooltip lazily on hover instead of eagerly during every row bind."""
    list_item = getattr(lbl, "_list_item", None)
    if list_item is None:
        return False
    item = list_item.get_item()
    if item is None:
        return False
    prop = getattr(lbl, "_cell_prop", "")
    if not prop:
        return False
    tip = _get_cell_tooltip_text(item, prop)
    if not tip:
        return False
    tooltip.set_text(tip)
    return True


def _ensure_scoping_badge_label(cell_box: Gtk.Box) -> Gtk.Label:
    """Lazily construct and attach the bisection scoping badge label on first use."""
    badge_lbl = getattr(cell_box, "_badge_label", None)
    if isinstance(badge_lbl, Gtk.Label):
        return badge_lbl
    badge_lbl = Gtk.Label()
    badge_lbl.set_halign(ALIGN_START)
    badge_lbl.set_valign(ALIGN_CENTER)
    badge_lbl.set_margin_end(6)
    badge_lbl.set_visible(False)
    badge_lbl.add_css_class("scoping-badge")
    cell_box.append(badge_lbl)
    cell_box._badge_label = badge_lbl  # type: ignore[attr-defined]
    return badge_lbl


def _build_text_cell_widget(prop: str, window: Any = None) -> Gtk.Widget:
    """Construct a reusable cell widget hierarchy for a text column."""
    if prop in _PROP_TO_INSCRIPTION_OVERFLOW:
        insc = Gtk.Inscription()
        insc.set_xalign(0.0)
        insc.set_yalign(0.5)
        if prop in DATE_COLUMN_PROPERTIES:
            insc.add_css_class("relative-date")
        else:
            insc.set_min_chars(1)
        insc.set_nat_chars(1)
        insc.set_text_overflow(_PROP_TO_INSCRIPTION_OVERFLOW[prop])
        insc.set_margin_start(6)
        insc.set_margin_end(6)
        insc.set_hexpand(True)
        insc.set_size_request(-1, MOD_ROW_HEIGHT)
        insc.set_has_tooltip(True)
        insc._cell_prop = prop  # type: ignore[attr-defined]
        insc.connect("query-tooltip", _on_text_cell_query_tooltip)
        if window is not None:
            insc._window = window  # type: ignore[attr-defined]
        return insc

    lbl = Gtk.Label()
    lbl.set_halign(Gtk.Align.FILL)
    lbl.set_xalign(0.0)
    lbl.set_valign(ALIGN_CENTER)
    lbl.set_ellipsize(ELLIPSIZE_END)
    lbl.set_margin_start(6)
    lbl.set_margin_end(6)
    lbl.set_hexpand(True)
    lbl.set_width_chars(1)
    lbl.set_has_tooltip(True)
    lbl._cell_prop = prop  # type: ignore[attr-defined]
    lbl.connect("query-tooltip", _on_text_cell_query_tooltip)

    if prop == "title":
        cell_box = Gtk.Box(orientation=ORIENTATION_HORIZONTAL)
        cell_box.set_hexpand(True)
        cell_box.set_valign(ALIGN_CENTER)
        if window is not None:
            cell_box._window = window  # type: ignore[attr-defined]
        cell_box.set_size_request(-1, MOD_ROW_HEIGHT)
        cell_box.append(lbl)
        cell_box._lbl = lbl  # type: ignore[attr-defined]
        cell_box._badge_label = None  # type: ignore[attr-defined]
        cell_box._current_badge_class = None  # type: ignore[attr-defined]
        cell_box._badge_visible = False  # type: ignore[attr-defined]
        return cell_box

    lbl.set_size_request(-1, MOD_ROW_HEIGHT)
    if window is not None:
        lbl._window = window  # type: ignore[attr-defined]
    return lbl


def teardown_text_cell(factory: Any, list_item: Gtk.ListItem, prop: str = "") -> None:
    """Recycle cell widget into freelist pool on item teardown."""
    child = list_item.get_child()
    if child:
        child._list_item = None  # type: ignore[attr-defined]
        child._window = None  # type: ignore[attr-defined]
        lbl = getattr(child, "_lbl", None)
        if lbl is not None:
            lbl._list_item = None  # type: ignore[attr-defined]
        list_item.set_child(None)
        pool = getattr(factory, "_text_cell_pool", None)
        if pool is not None and len(pool) < _MAX_TEXT_CELL_POOL:
            pool.append(child)
            factory._text_pool_dirty = True


def setup_text_cell(
    factory: Any,
    list_item: Gtk.ListItem,
    prop: str,
    window: Any = None,
) -> None:
    """Create cell box/label and lazy tooltip handler for text columns."""
    pool = getattr(factory, "_text_cell_pool", None)
    if pool is None:
        pool = []
        factory._text_cell_pool = pool
    if pool:
        if getattr(factory, "_text_pool_dirty", False):
            if len(pool) > 1:
                pool.sort(key=_pool_sort_key, reverse=True)
            factory._text_pool_dirty = False
        widget = pool.pop()
    else:
        widget = _build_text_cell_widget(prop, window=window)

    widget._list_item = list_item  # type: ignore[attr-defined]
    if date_column := getattr(factory, "_date_column", None):
        widget._date_column = date_column
    if window is not None:
        widget._window = window  # type: ignore[attr-defined]
    lbl = getattr(widget, "_lbl", None)
    if lbl is not None:
        lbl._list_item = list_item  # type: ignore[attr-defined]
    list_item.set_child(widget)


def _update_text_cell(
    label: Gtk.Label | Gtk.Inscription,
    child: Gtk.Widget,
    item: Any,
    prop: str,
    window: Any = None,
    badge_label: Gtk.Label | None = None,
) -> None:
    if prop in DATE_COLUMN_PROPERTIES:
        attr, _signal = DATE_COLUMN_PROPERTIES[prop]
        full, compact = getattr(item, attr)
        date_column = getattr(label, "_date_column", None)
        if date_column is None:
            label.set_text(full)
        else:
            date_column.set_formats(label, full, compact)
    elif prop == "active_version":
        if getattr(item, "_version_is_plain", False) is True:
            plain_ver = getattr(item, "_plain_version_text", None)
            if isinstance(plain_ver, str):
                had_markup = getattr(label, "_current_markup", None) is not None
                if getattr(label, "_current_text", None) != plain_ver or had_markup:
                    if had_markup and isinstance(label, Gtk.Inscription):
                        label.set_attributes(None)
                    label.set_text(plain_ver)
                    label._current_text = plain_ver  # type: ignore[attr-defined]
                    label._current_markup = None  # type: ignore[attr-defined]
                return
        markup = getattr(item, "_version_markup", None)
        if not isinstance(markup, str):
            markup = getattr(item, "version_markup", "")
        if getattr(label, "_current_markup", None) != markup:
            label.set_markup(markup)
            label._current_markup = markup  # type: ignore[attr-defined]
            label._current_text = None  # type: ignore[attr-defined]
    elif prop == "title":
        val = _get_sanitized_value(item, "title")
        if getattr(label, "_current_text", None) != val:
            label.set_text(val)
            label._current_text = val  # type: ignore[attr-defined]

        cur_win = window or getattr(child, "_window", None) or child.get_root()
        is_scoping = bool(cur_win and getattr(cur_win, "_bisection_scoping_game_id", None))
        if is_scoping:
            tags = getattr(item, "user_tags", []) or []
            tag_keys = {str(t.get("tag_id", "")) for t in tags if isinstance(t, dict)} | {
                str(t.get("name", "")) for t in tags if isinstance(t, dict)
            }
            new_class = None
            badge_text = ""
            badge_tip = ""
            if TAG_ALWAYS_INCLUDE in tag_keys:
                new_class = "badge-always-include"
                badge_text = translate("ui.library.cell.pinned_badge")
                badge_tip = translate("ui.library.cell.pinned_tooltip")
            elif TAG_NEVER_INCLUDE in tag_keys:
                new_class = "badge-never-include"
                badge_text = translate("ui.library.cell.excluded_badge")
                badge_tip = translate("ui.library.cell.excluded_tooltip")
            elif TAG_SAVE_PREREQ in tag_keys:
                new_class = "badge-save-prereq"
                badge_text = translate("ui.library.cell.prereq_badge")
                badge_tip = translate("ui.library.cell.prereq_tooltip")

            if new_class is not None:
                if badge_label is None and isinstance(child, Gtk.Box):
                    badge_label = _ensure_scoping_badge_label(child)
                if badge_label is not None:
                    badge_label.set_text(badge_text)
                    badge_label.set_tooltip_text(badge_tip)
                    cur_class = getattr(child, "_current_badge_class", None)
                    if cur_class != new_class:
                        if cur_class:
                            badge_label.remove_css_class(cur_class)
                        badge_label.add_css_class(new_class)
                        child._current_badge_class = new_class  # type: ignore[attr-defined]
                    if not getattr(child, "_badge_visible", False):
                        badge_label.set_visible(True)
                        child._badge_visible = True  # type: ignore[attr-defined]
            elif badge_label is not None:
                cur_class = getattr(child, "_current_badge_class", None)
                if cur_class:
                    badge_label.remove_css_class(cur_class)
                    child._current_badge_class = None  # type: ignore[attr-defined]
                if getattr(child, "_badge_visible", False):
                    badge_label.set_visible(False)
                    child._badge_visible = False  # type: ignore[attr-defined]
        elif badge_label is not None:
            cur_class = getattr(child, "_current_badge_class", None)
            if cur_class:
                badge_label.remove_css_class(cur_class)
                child._current_badge_class = None  # type: ignore[attr-defined]
            if getattr(child, "_badge_visible", False):
                badge_label.set_visible(False)
                child._badge_visible = False  # type: ignore[attr-defined]
    else:
        val_str = _get_sanitized_value(item, prop)
        if getattr(label, "_current_text", None) != val_str:
            label.set_text(val_str)
            label._current_text = val_str  # type: ignore[attr-defined]


def _on_item_text_notify(
    item: Any,
    _pspec: Any,
    list_item: Gtk.ListItem,
    prop: str,
) -> None:
    """Module-level notify handler avoiding per-bind lambda allocations."""
    if list_item.get_item() is not item:
        return
    child = list_item.get_child()
    if child is None:
        return
    if prop == "title":
        label = getattr(child, "_lbl", None)
        badge_label = getattr(child, "_badge_label", None)
    else:
        label = child
        badge_label = None
    if label is not None and isinstance(label, _TEXT_WIDGET_TYPES):
        _update_text_cell(label, child, item, prop, getattr(child, "_window", None), badge_label)


def bind_text_cell(
    factory: Any,
    list_item: Gtk.ListItem,
    prop: str,
    window: Any = None,
) -> None:
    """Bind ModItem property updates to the cell label."""
    child = list_item.get_child()
    item = list_item.get_item()

    if not item or not child:
        return

    if prop == "title":
        label = getattr(child, "_lbl", None)
        badge_label = getattr(child, "_badge_label", None)
    else:
        label = child
        badge_label = None

    if not label or not isinstance(label, _TEXT_WIDGET_TYPES):
        return

    child._list_item = list_item  # type: ignore[attr-defined]
    child._last_position = list_item.get_position()  # type: ignore[attr-defined]
    if label is not child:
        label._list_item = list_item  # type: ignore[attr-defined]

    if window is not None and getattr(child, "_window", None) is None:
        child._window = window  # type: ignore[attr-defined]

    if signal := _TEXT_NOTIFY_SIGNALS.get(prop):
        bound_item = getattr(list_item, "_bound_text_item", None)
        if bound_item is not item:
            if bound_item is not None:
                unbind_text_cell(factory, list_item, prop)
            list_item._text_handler_id = item.connect(
                signal,
                _on_item_text_notify,
                list_item,
                prop,
            )
            list_item._bound_text_item = item
    else:
        list_item._bound_text_item = item

    _update_text_cell(label, child, item, prop, window, badge_label)


def unbind_text_cell(factory: Any, list_item: Gtk.ListItem, prop: str = "") -> None:
    """Disconnect ModItem signals from text cell."""
    handler_id = getattr(list_item, "_text_handler_id", None)
    bound_item = getattr(list_item, "_bound_text_item", None)
    if handler_id and bound_item:
        try:
            if not hasattr(bound_item, "handler_is_connected") or bound_item.handler_is_connected(
                handler_id
            ):
                bound_item.disconnect(handler_id)
        except Exception as e:
            logger.debug("Failed to disconnect text cell signal: %s", e)
    cell_box = list_item.get_child()
    if cell_box:
        if date_column := getattr(cell_box, "_date_column", None):
            date_column.unbind(cell_box)
        cur_badge = getattr(cell_box, "_current_badge_class", None)
        if cur_badge:
            badge_lbl = getattr(cell_box, "_badge_label", None)
            if badge_lbl:
                badge_lbl.set_visible(False)
                badge_lbl.remove_css_class(cur_badge)
            cell_box._current_badge_class = None  # type: ignore[attr-defined]
            cell_box._badge_visible = False  # type: ignore[attr-defined]
    list_item._text_handler_id = None
    list_item._bound_text_item = None


def refresh_item_inplace(
    window_or_item: Any,
    item_or_none: ModItem | None = None,
    new_file_name: str | None = None,
    new_status: str | None = None,
    replaced_files: list[str] | None = None,
    *,
    window: Any = None,
) -> None:
    """In-place update for ModItem properties without full UI reload."""
    if isinstance(window_or_item, ModItem):
        item = window_or_item
        win = window
    else:
        win = window_or_item
        item = item_or_none

    if not item:
        return

    if new_file_name:
        item.active_file_name = new_file_name
    if replaced_files:
        for f in item.files:
            if f.get("file_name") in replaced_files:
                f["status"] = ModStatus.DOWNLOADED
    if new_status:
        effective_status = new_status
        if getattr(item, "is_isolated_tool", False):
            if new_status in (ModStatus.DISABLED, ModStatus.DOWNLOADED):
                effective_status = ModStatus.DOWNLOADED
            else:
                effective_status = ModStatus.ACTIVE_TOOL
        elif new_status == ModStatus.ENABLED and getattr(item, "is_tool", False):
            effective_status = ModStatus.ACTIVE_TOOL

        target_file = item.active_file_name
        if target_file:
            item.update_file_status(target_file, effective_status)
        else:
            for f in item.files:
                f["status"] = effective_status
            item._recalculate_cached_fields()
            item.invalidate_staging_cache()
            item.invalidate_file_tree_cache()
    else:
        item._recalculate_cached_fields()
        item.invalidate_staging_cache()
        item.invalidate_file_tree_cache()

    if hasattr(item, "_status_menu_key"):
        item._status_menu_key = None

    item.notify("active-status")
    item.notify("active-version")

    if win is not None:
        sorter = None
        if hasattr(win, "column_view") and win.column_view:
            sorter = win.column_view.get_sorter()
        elif hasattr(win, "get_sorter"):
            sorter = win.get_sorter()
        if sorter:
            sorter.changed(Gtk.SorterChange.DIFFERENT)

        panel = getattr(win, "filter_panel", None)
        dependents = getattr(panel, "_cached_dependents_by_uid", None)
        lookup = getattr(win, "_get_mod_item_by_id", None)
        list_store = getattr(win, "list_store", None)
        if dependents is not None and callable(lookup):
            item.invalidate_requirements_cache()
            for uid in dependents.get(str(item.mod_uid), ()):
                dependent = lookup(uid)
                if dependent is not None:
                    dependent.invalidate_requirements_cache()
        elif list_store:
            for it in list_store:
                cached = it.cached_requirements
                if it is item or (
                    cached is not None
                    and any(
                        str(req.get("replacement_mod_uid") or req.get("req_mod_uid") or "")
                        == str(item.mod_uid)
                        for req in cached[0]
                    )
                ):
                    it.invalidate_requirements_cache()

        get_selected_mods = getattr(win, "_get_selected_mods", None)
        selected_res = get_selected_mods() if callable(get_selected_mods) else []
        selected = selected_res if isinstance(selected_res, (list, tuple)) else []
        details_pane = getattr(win, "details_pane", None)
        if details_pane:
            if len(selected) == 1 and selected[0] == item:
                if details_pane.current_item is item:
                    details_pane.update_status_and_sizes(item)
                    details_pane.refresh_requirements()
                else:
                    details_pane.bind_item(item)
            elif getattr(details_pane, "current_item", None):
                details_pane.update_status_and_sizes(details_pane.current_item)
                details_pane.refresh_requirements()


def refresh_items_batch(
    window: Any,
    items: list[ModItem],
    new_status: str | None = None,
    replaced_files_map: dict[str, list[str]] | None = None,
) -> None:
    """Batch in-place update for multiple ModItem properties with single sort and single UI sync."""
    if not items:
        return

    for item in items:
        if not item:
            continue
        try:
            item.freeze_notify()
        except Exception as e:
            logger.debug("Failed freeze_notify on item: %s", e)
        try:
            if replaced_files_map:
                rep = replaced_files_map.get(str(item.mod_uid)) or replaced_files_map.get(
                    item.group_id
                )
                if rep:
                    for f in item.files:
                        if f.get("file_name") in rep:
                            f["status"] = ModStatus.DOWNLOADED
            if new_status:
                effective_status = new_status
                if getattr(item, "is_isolated_tool", False):
                    if new_status in (ModStatus.DISABLED, ModStatus.DOWNLOADED):
                        effective_status = ModStatus.DOWNLOADED
                    else:
                        effective_status = ModStatus.ACTIVE_TOOL
                elif new_status == ModStatus.ENABLED and getattr(item, "is_tool", False):
                    effective_status = ModStatus.ACTIVE_TOOL
                target_file = item.active_file_name
                if target_file:
                    item.update_file_status(target_file, effective_status)
                else:
                    for f in item.files:
                        f["status"] = effective_status
                    item._recalculate_cached_fields()
                    if effective_status == ModStatus.DOWNLOADED:
                        item.invalidate_staging_cache()
                        item.invalidate_file_tree_cache()
            else:
                item._recalculate_cached_fields()
                item.invalidate_staging_cache()
                item.invalidate_file_tree_cache()

            if hasattr(item, "_status_menu_key"):
                item._status_menu_key = None

            item.notify("active-status")
            item.notify("active-version")
        finally:
            try:
                item.thaw_notify()
            except Exception as e:
                logger.debug("Failed thaw_notify on item: %s", e)

    if window is not None:
        sorter = None
        if hasattr(window, "column_view") and window.column_view:
            sorter = window.column_view.get_sorter()
        elif hasattr(window, "get_sorter"):
            sorter = window.get_sorter()
        if sorter:
            sorter.changed(Gtk.SorterChange.DIFFERENT)

        for it in items:
            if hasattr(it, "invalidate_requirements_cache"):
                it.invalidate_requirements_cache()

        details_pane = getattr(window, "details_pane", None)
        if details_pane:
            get_selected_mods = getattr(window, "_get_selected_mods", None)
            selected_res = get_selected_mods() if callable(get_selected_mods) else []
            selected: list[Any] = (
                selected_res
                if isinstance(selected_res, list)
                else list(selected_res)
                if isinstance(selected_res, (tuple, set))
                else []
            )
            if len(selected) == 1:
                if details_pane.current_item is selected[0]:
                    details_pane.update_status_and_sizes(selected[0])
                    details_pane.refresh_requirements()
                else:
                    details_pane.bind_item(selected[0])
            elif len(selected) > 1:
                details_pane.bind_item(
                    None, count=len(selected), selected_mods=selected, force_rebuild=True
                )
            elif getattr(details_pane, "current_item", None):
                details_pane.update_status_and_sizes(details_pane.current_item)
                details_pane.refresh_requirements()
