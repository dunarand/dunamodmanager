from __future__ import annotations

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons


class LogPaginationBar(Gtk.Box):
    """Horizontal pagination controls with numeric page entry and range summary."""

    def __init__(
        self,
        on_page_changed: Callable[[int], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=6, **kwargs)
        self.on_page_changed = on_page_changed
        self._current_page = 1
        self._total_pages = 1
        self._updating = False

        self.set_halign(Gtk.Align.CENTER)
        self.set_margin_top(4)
        self.set_margin_bottom(4)

        # << First Page
        first_label = translate("ui.common.pagination.first_page")
        self.btn_first = icons.create_symbolic_button(
            icons.FIRST_PAGE,
            tooltip_text=first_label,
            accessible_label=first_label,
        )
        self.btn_first.connect("clicked", lambda *_: self._set_page(1))
        self.append(self.btn_first)

        # < Prev Page
        prev_label = translate("ui.common.pagination.previous_page")
        self.btn_prev = icons.create_symbolic_button(
            icons.CHEVRON_LEFT,
            tooltip_text=prev_label,
            accessible_label=prev_label,
        )
        self.btn_prev.connect("clicked", lambda *_: self._set_page(self._current_page - 1))
        self.append(self.btn_prev)

        # Page Label
        page_label = translate("ui.common.pagination.page")
        lbl_page = Gtk.Label(label=page_label)
        lbl_page.add_css_class("dim-label")
        self.append(lbl_page)

        # Direct page number entry without +/- spin buttons (compact)
        self.entry_page = Gtk.Entry()
        self.entry_page.add_css_class("pagination-entry")
        self.entry_page.set_valign(Gtk.Align.CENTER)
        self.entry_page.set_width_chars(3)
        self.entry_page.set_max_width_chars(4)
        self.entry_page.set_alignment(0.5)
        self.entry_page.set_text("1")
        self.entry_page.update_property([Gtk.AccessibleProperty.LABEL], [page_label])
        self.entry_page.update_relation(
            [Gtk.AccessibleRelation.LABELLED_BY],
            [Gtk.AccessibleList.new_from_list([lbl_page])],
        )
        self.entry_page.connect("activate", self._on_entry_activate)
        self.entry_page.connect("notify::has-focus", self._on_entry_focus_out)
        self.append(self.entry_page)

        # of {total}
        self.lbl_total = Gtk.Label(label=translate("ui.common.pagination.of_pages", total=1))
        self.lbl_total.add_css_class("dim-label")
        self.append(self.lbl_total)

        # > Next Page
        next_label = translate("ui.common.pagination.next_page")
        self.btn_next = icons.create_symbolic_button(
            icons.CHEVRON_RIGHT,
            tooltip_text=next_label,
            accessible_label=next_label,
        )
        self.btn_next.connect("clicked", lambda *_: self._set_page(self._current_page + 1))
        self.append(self.btn_next)

        # >> Last Page
        last_label = translate("ui.common.pagination.last_page")
        self.btn_last = icons.create_symbolic_button(
            icons.LAST_PAGE,
            tooltip_text=last_label,
            accessible_label=last_label,
        )
        self.btn_last.connect("clicked", lambda *_: self._set_page(self._total_pages))
        self.append(self.btn_last)

        # Range summary label
        self.lbl_summary = Gtk.Label(label="")
        self.lbl_summary.add_css_class("dim-label")
        self.lbl_summary.add_css_class("caption")
        self.lbl_summary.set_margin_start(12)
        self.append(self.lbl_summary)

    def _set_page(self, page: int) -> None:
        page = max(1, min(page, self._total_pages))
        if page != self._current_page:
            self._current_page = page
            self._updating = True
            self.entry_page.set_text(str(page))
            self._updating = False
            self.btn_first.set_sensitive(page > 1)
            self.btn_prev.set_sensitive(page > 1)
            self.btn_next.set_sensitive(page < self._total_pages)
            self.btn_last.set_sensitive(page < self._total_pages)
            self.on_page_changed(page)

    def _on_entry_activate(self, _entry: Gtk.Entry) -> None:
        if self._updating:
            return
        text = self.entry_page.get_text().strip()
        if text.isdigit():
            val = int(text)
            self._set_page(val)
        else:
            self.entry_page.set_text(str(self._current_page))

    def _on_entry_focus_out(self, _entry: Gtk.Entry, _param: Any) -> None:
        if not self.entry_page.has_focus():
            self._on_entry_activate(self.entry_page)

    def update_pagination(
        self,
        current_page: int,
        total_pages: int,
        total_entries: int,
        page_size: int = 100,
    ) -> None:
        """Updates pagination state, page entry, and range caption."""
        self._current_page = current_page
        self._total_pages = max(1, total_pages)
        self._updating = True
        self.entry_page.set_text(str(self._current_page))
        self.lbl_total.set_text(translate("ui.common.pagination.of_pages", total=self._total_pages))
        self._updating = False

        self.btn_first.set_sensitive(self._current_page > 1)
        self.btn_prev.set_sensitive(self._current_page > 1)
        self.btn_next.set_sensitive(self._current_page < self._total_pages)
        self.btn_last.set_sensitive(self._current_page < self._total_pages)

        if total_entries > 0:
            start_idx = (self._current_page - 1) * page_size + 1
            end_idx = min(self._current_page * page_size, total_entries)
            self.lbl_summary.set_text(
                translate(
                    "ui.common.pagination.entries_summary",
                    start=start_idx,
                    end=end_idx,
                    total=f"{total_entries:,}",
                )
            )
        else:
            self.lbl_summary.set_text("")
