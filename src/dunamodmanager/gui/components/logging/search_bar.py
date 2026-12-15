"""Debounced search entry widget with match counter for logging views."""

from collections.abc import Callable
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from dunamodmanager.core.i18n import translate, translate_plural


class LogSearchBar(Gtk.Box):
    """Horizontal search bar with debounced input and match counter label."""

    def __init__(
        self,
        placeholder: str | None = None,
        debounce_ms: int = 150,
        on_search_changed: Callable[[str], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=8, **kwargs)
        self.add_css_class("log-search-bar")

        self.on_search_changed_cb = on_search_changed
        self._debounce_ms = debounce_ms
        self._debounce_source_id: int = 0

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text(
            placeholder
            if placeholder is not None
            else translate("ui.common.logging_bar.search_placeholder")
        )
        self.search_entry.set_hexpand(True)
        self.search_entry.connect("search-changed", self._on_entry_search_changed)
        self.append(self.search_entry)

        self.match_label = Gtk.Label(label="")
        self.match_label.add_css_class("dim-label")
        self.match_label.add_css_class("caption")
        self.match_label.set_visible(False)
        self.append(self.match_label)

        self.connect("destroy", LogSearchBar._on_destroy)

    def _on_destroy(self) -> None:
        self.cleanup()

    def _on_entry_search_changed(self, entry: Gtk.SearchEntry) -> None:
        """Schedules debounced callback execution."""
        if self._debounce_source_id != 0:
            GLib.source_remove(self._debounce_source_id)
            self._debounce_source_id = 0

        text = entry.get_text().strip()
        if not text:
            self.match_label.set_visible(False)

        def _do_callback() -> bool:
            self._debounce_source_id = 0
            if self.on_search_changed_cb:
                self.on_search_changed_cb(text)
            return GLib.SOURCE_REMOVE

        self._debounce_source_id = GLib.timeout_add(self._debounce_ms, _do_callback)

    def get_text(self) -> str:
        """Returns the current search text."""
        return self.search_entry.get_text().strip()

    def set_text(self, text: str) -> None:
        """Programmatically sets the search entry text."""
        self.search_entry.set_text(text)

    def set_match_count(self, count: int | None) -> None:
        """Updates or hides the match count label."""
        if count is None or not self.get_text():
            self.match_label.set_visible(False)
            return

        label_str = translate_plural("ui.common.logging_bar.matches", count)
        self.match_label.set_text(label_str)
        self.match_label.set_visible(True)

    def cleanup(self) -> None:
        """Cleans up pending GLib timers to prevent memory leaks."""
        if self._debounce_source_id != 0:
            GLib.source_remove(self._debounce_source_id)
            self._debounce_source_id = 0
