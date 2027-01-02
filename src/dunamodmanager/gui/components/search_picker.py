"""Reusable suggestive search and picker component for GTK 4 / libadwaita."""

from collections.abc import Callable
from itertools import accumulate
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GObject, Gtk

from dunamodmanager.core.i18n import translate as t
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.utils.search import score_search_match
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.gtk_types import OrientationValue
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import safe_markup_escape
from dunamodmanager.gui.utils.mod_display import (
    EXTERNAL_OR_MISSING_STATUS,
    MOD_STATUS_CSS_CLASSES,
    MOD_STATUS_ICONS,
    mod_source_label,
    mod_status_label,
)
from dunamodmanager.gui.utils.scroll_touch import configure_touch_friendly_nested_scroller
from dunamodmanager.gui.utils.text_overflow import configure_action_row_overflow

_DEFAULT_VISIBLE_RESULTS = 5


class SearchPicker(Adw.PreferencesGroup):
    """A mod search row with a preferences group title and description."""

    def __init__(
        self,
        title: str | None = None,
        description: str | None = None,
        items: list[dict[str, Any]] | None = None,
        on_item_selected: Callable[[dict[str, Any]], None] | None = None,
        placeholder_text: str | None = None,
        max_results: int = 15,
        show_status: bool = True,
        **kwargs: Any,
    ) -> None:
        resolved_title = title if title is not None else t("ui.common.search_picker.default_title")
        resolved_desc = (
            description if description is not None else t("ui.common.search_picker.default_desc")
        )
        super().__init__(
            title=safe_markup_escape(resolved_title) if resolved_title else "",
            description=safe_markup_escape(resolved_desc) if resolved_desc else "",
            **kwargs,
        )
        self._row = SearchPickerRow(
            placeholder_text=placeholder_text,
            items=items,
            on_item_selected=on_item_selected,
            max_results=max_results,
            show_status=show_status,
        )
        self.search_entry = self._row.search_entry
        self.scrolled = self._row.scrolled
        self.suggestions_list = self._row.suggestions_list
        self.add(self._row)

    def set_items(self, items: list[dict[str, Any]]) -> None:
        self._row.set_items(items)

    def get_selected_item(self) -> dict[str, Any] | None:
        return self._row.get_selected_item()

    def clear(self) -> None:
        self._row.clear()

    def set_text(self, text: str) -> None:
        self._row.set_text(text)


class SearchPickerDialog(Adw.Window):
    """Modal dialog allowing search and selection from a list of items."""

    def __init__(
        self,
        parent: Gtk.Window | None = None,
        title: str | None = None,
        items: list[dict[str, Any]] | None = None,
        on_selected: Callable[[dict[str, Any]], None] | None = None,
        placeholder_text: str | None = None,
        mods: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if parent is not None:
            self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title(title or t("ui.common.select_item", default="Select Item"))
        self.set_default_size(480, 520)
        self.set_size_request(400, 380)
        bind_escape_to_close(self, on_close=self._on_escape)

        self.on_selected = on_selected
        self.selected_item: dict[str, Any] | None = None

        main_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.set_content(main_box)

        # Standard header
        header = Adw.HeaderBar()
        header.set_show_end_title_buttons(True)
        main_box.append(header)

        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        main_box.append(page)

        def _on_item_picked(item: dict[str, Any]) -> None:
            self.selected_item = item
            self.btn_select.set_sensitive(True)

        resolved_items = items if items is not None else (mods or [])
        self.picker = SearchPicker(
            title="",
            description="",
            items=resolved_items,
            on_item_selected=_on_item_picked,
            placeholder_text=placeholder_text
            or t("ui.navigation.header.search_placeholder", default="Type to search..."),
        )
        self.picker.search_entry.connect("stop-search", lambda _entry: self._on_escape())
        page.add(self.picker)

        # Bottom Action Bar
        action_bar = Gtk.ActionBar()
        btn_cancel = Gtk.Button(label=t("ui.common.cancel", default="Cancel"))
        btn_cancel.connect("clicked", lambda _: self.close())

        self.btn_select = Gtk.Button(label=t("ui.common.select", default="Select"))
        self.btn_select.add_css_class("suggested-action")
        self.btn_select.set_sensitive(False)
        self.btn_select.connect("clicked", self._on_select_clicked)

        action_bar.pack_end(self.btn_select)
        action_bar.pack_end(btn_cancel)
        main_box.append(action_bar)

    def present(self, parent: Gtk.Widget | None = None) -> None:
        if parent is not None and not self.get_transient_for():
            win = parent if isinstance(parent, Gtk.Window) else parent.get_root()
            if isinstance(win, Gtk.Window):
                self.set_transient_for(win)
        super().present()

    def _on_escape(self) -> None:
        """Clear active search text on first Escape press, or close when empty."""
        if self.picker.search_entry.get_text():
            self.picker.clear()
            self.selected_item = None
            self.btn_select.set_sensitive(False)
            return
        self.close()

    def _on_select_clicked(self, _button: Gtk.Button) -> None:
        if self.selected_item and self.on_selected:
            self.on_selected(self.selected_item)
        self.close()


class _ResultsLayout(Gtk.LayoutManager):
    """Measure and allocate a scroll viewport in whole rows."""

    def __init__(self, results: Gtk.ListBox) -> None:
        super().__init__()
        self._results = results
        self._row_limit = _DEFAULT_VISIBLE_RESULTS

    def set_row_limit(self, count: int) -> None:
        self._row_limit = max(1, count)
        self.layout_changed()

    def _row_boundaries(self, width: int) -> list[int]:
        vertical = Gtk.Orientation.VERTICAL
        heights = []
        row = self._results.get_row_at_index(0)
        while row is not None:
            heights.append(row.measure(vertical, width).natural)
            row = self._results.get_row_at_index(len(heights))
        if not heights:
            return [0]
        # Include the list's own CSS insets as well as the individual rows.
        insets = self._results.measure(vertical, width).natural - sum(heights)
        return list(accumulate(heights[: self._row_limit], initial=insets))[1:]

    def do_get_request_mode(self, widget: Gtk.Widget) -> Gtk.SizeRequestMode:
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(
        self, widget: Gtk.Widget, orientation: OrientationValue, for_size: int
    ) -> tuple[int, int, int, int]:
        child = widget.get_first_child()
        if child is None or not child.should_layout():
            return 0, 0, -1, -1
        if orientation == Gtk.Orientation.VERTICAL:
            height = self._row_boundaries(for_size)[-1]
            # A scrolling preferences page can allocate only the minimum to its rows.
            return height, height, -1, -1
        size = child.measure(orientation, for_size)
        return size.minimum, size.natural, size.minimum_baseline, size.natural_baseline

    def do_allocate(self, widget: Gtk.Widget, width: int, height: int, baseline: int) -> None:
        child = widget.get_first_child()
        if child is not None and child.should_layout():
            boundaries = self._row_boundaries(width)
            fitted = max((end for end in boundaries if end <= height), default=boundaries[0])
            child.allocate(width, fitted, -1)


class SearchPickerRow(Adw.PreferencesRow):
    """An inline search row with embedded expandable suggestion list."""

    def __init__(
        self,
        placeholder_text: str | None = None,
        items: list[dict[str, Any]] | None = None,
        on_item_selected: Callable[[dict[str, Any]], None] | None = None,
        max_results: int = 15,
        show_status: bool = True,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.set_activatable(False)
        self.items: list[dict[str, Any]] = items or []
        self.on_item_selected = on_item_selected
        self.max_results = max_results
        self._show_status = show_status
        self._setting_text = False
        self._display_text: str | None = None
        self._selected_item: dict[str, Any] | None = None
        self._signal_connections: list[tuple[Any, int]] = []
        self._visible_binding: GObject.Binding | None = None

        container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        container.set_margin_top(4)
        container.set_margin_bottom(4)
        container.set_margin_start(4)
        container.set_margin_end(4)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            placeholder_text
            if placeholder_text is not None
            else t("ui.common.search_picker.default_placeholder")
        )
        self.search_entry.set_hexpand(True)
        self._signal_connections.append(
            (
                self.search_entry,
                self.search_entry.connect("search-changed", self._on_search_changed),
            )
        )
        container.append(self.search_entry)

        self.scrolled = Gtk.ScrolledWindow()
        self.scrolled.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scrolled.set_visible(False)
        configure_touch_friendly_nested_scroller(self.scrolled)

        self.suggestions_list = Gtk.ListBox()
        self.suggestions_list.add_css_class("boxed-list")
        self._signal_connections.append(
            (
                self.suggestions_list,
                self.suggestions_list.connect("row-activated", self._on_row_activated),
            )
        )
        self.scrolled.set_child(self.suggestions_list)

        viewport = Adw.Bin(child=self.scrolled)
        self._results_layout = _ResultsLayout(self.suggestions_list)
        viewport.set_layout_manager(self._results_layout)
        self._visible_binding = self.scrolled.bind_property(
            "visible", viewport, "visible", GObject.BindingFlags.SYNC_CREATE
        )
        self._results_viewport = viewport
        viewport.set_margin_top(4)
        container.append(viewport)

        keys = Gtk.EventControllerKey()
        self._signal_connections.append(
            (keys, keys.connect("key-pressed", self._on_search_key_pressed))
        )
        self._keys_controller: Gtk.EventControllerKey | None = keys
        self.search_entry.add_controller(keys)

        self.set_child(container)

    def cleanup(self) -> None:
        """Disconnect signal handlers, bindings, and layout references for teardown."""
        for owner, handler_id in self._signal_connections:
            if handler_id and owner.handler_is_connected(handler_id):
                owner.disconnect(handler_id)
        self._signal_connections.clear()
        if self._keys_controller is not None:
            self.search_entry.remove_controller(self._keys_controller)
            self._keys_controller.run_dispose()
            self._keys_controller = None
        if self._visible_binding is not None:
            self._visible_binding.unbind()
            self._visible_binding = None
        self._results_viewport.set_layout_manager(None)
        self._results_layout._results = None  # type: ignore[assignment]
        self._clear_suggestions()
        self.on_item_selected = None
        self.items = []
        self._selected_item = None

    def set_items(self, items: list[dict[str, Any]]) -> None:
        self.items = items

    def set_visible_result_limit(self, count: int = _DEFAULT_VISIBLE_RESULTS) -> None:
        """Change the viewport's row limit for the space available."""
        self._results_layout.set_row_limit(count)

    def get_selected_item(self) -> dict[str, Any] | None:
        return self._selected_item

    def clear(self) -> None:
        self._selected_item = None
        self.set_text("")

    def set_text(self, text: str) -> None:
        # GTK can report an intermediate empty value before its delayed search signal.
        self._setting_text = True
        self._display_text = text
        try:
            self.search_entry.set_text(text)
        finally:
            self._setting_text = False
        self._clear_suggestions()
        self.scrolled.set_visible(False)

    def _clear_suggestions(self) -> None:
        while child := self.suggestions_list.get_first_child():
            self.suggestions_list.remove(child)

    def _on_search_changed(self, entry: Gtk.SearchEntry) -> None:
        text = entry.get_text()
        if self._setting_text or text == self._display_text:
            return
        self._display_text = None
        query = text.strip()
        self._clear_suggestions()

        if not query:
            self.scrolled.set_visible(False)
            return

        scored_matches: list[tuple[float, dict[str, Any]]] = []
        for m in self.items:
            sc = score_search_match(m, query)
            if sc > 0.0:
                scored_matches.append((sc, m))

        if not scored_matches:
            self.scrolled.set_visible(False)
            return

        scored_matches.sort(
            key=lambda item: (
                -item[0],
                str(item[1].get("title") or item[1].get("name") or "").lower(),
            )
        )
        matches = [m for _, m in scored_matches[: self.max_results]]

        titles = [str(m.get("title") or m.get("name") or t("ui.common.unknown")) for m in matches]
        sources_by_title: dict[str, set[str]] = {}
        for title, match in zip(titles, matches, strict=True):
            sources_by_title.setdefault(title.casefold(), set()).add(str(match.get("source") or ""))

        for title, m in zip(titles, matches, strict=True):
            subtitle = (
                mod_source_label(str(m.get("source") or ""))
                if len(sources_by_title[title.casefold()]) > 1
                else None
            )

            row = Adw.ActionRow()
            configure_action_row_overflow(
                row,
                title=title,
                subtitle=subtitle,
                title_lines=1,
                subtitle_lines=1,
                use_markup=False,
            )
            row.set_activatable(True)

            if self._show_status:
                status = str(m.get("active_status") or m.get("status") or ModStatus.INSTALLED)
                self._add_status_icon(row, status)

            setattr(row, "_item_payload", m)
            self.suggestions_list.append(row)

        self.scrolled.get_vadjustment().set_value(0)
        self.scrolled.set_visible(bool(matches))
        self._results_viewport.queue_resize()

    @staticmethod
    def _add_status_icon(row: Adw.ActionRow, status: str) -> None:
        icon_name = (
            icons.MISSING_DEPENDENCY
            if status == EXTERNAL_OR_MISSING_STATUS
            else MOD_STATUS_ICONS.get(status, icons.STAGED)
        )
        status_icon = icons.create_symbolic_icon(
            icon_name,
            ["picker-status", MOD_STATUS_CSS_CLASSES.get(status, "mod-status-downloaded")],
        )
        status_icon.set_pixel_size(16)
        status_icon.set_valign(Gtk.Align.CENTER)
        status_text = t("ui.common.status_tooltip", status=mod_status_label(status))
        status_icon.set_tooltip_text(status_text)
        description = "\n".join(filter(None, (row.get_subtitle(), status_text)))
        row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [description])
        row.add_prefix(status_icon)

    def _on_search_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        if keyval != Gdk.KEY_Down or state & Gtk.accelerator_get_default_mod_mask():
            return False
        row = self.suggestions_list.get_row_at_index(0)
        return self.scrolled.get_visible() and row is not None and row.grab_focus()

    def _on_row_activated(self, _box: Gtk.ListBox, row: Any) -> None:
        if hasattr(row, "_item_payload"):
            item = getattr(row, "_item_payload")
            self._selected_item = item
            title = str(item.get("title") or item.get("name") or "")
            self.search_entry.grab_focus()
            self.set_text(title)
            if self.on_item_selected:
                self.on_item_selected(item)
