from __future__ import annotations

import logging
import weakref
from typing import Any

from gi.repository import GLib, Gtk

from dunamodmanager.core.events import ActivityFeedUpdated, GameSelected, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.library_pane.tools_section import _make_section_header_row
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)


def _make_nav_item(icon_name: str, label: str, target_id: str | None = None) -> Gtk.ListBoxRow:
    row = Gtk.ListBoxRow()
    if target_id:
        row.target_id = target_id  # type: ignore[attr-defined]
    else:
        row.set_sensitive(False)
    row.set_cursor_from_name("pointer")
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    box.set_margin_top(5)
    box.set_margin_bottom(5)
    box.set_margin_start(12)
    box.set_margin_end(12)
    icon = icons.create_symbolic_icon(icon_name, ["accent"])
    lbl = Gtk.Label(label=label)
    lbl.set_halign(Gtk.Align.START)
    box.append(icon)
    box.append(lbl)
    row.set_child(box)
    return row


def _make_nav_item_with_badge(
    icon_name: str, label: str, target_id: str | None = None
) -> tuple[Gtk.ListBoxRow, Gtk.Label]:
    row = Gtk.ListBoxRow()
    if target_id:
        row.target_id = target_id  # type: ignore[attr-defined]
    else:
        row.set_sensitive(False)
    row.set_cursor_from_name("pointer")
    box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
    box.set_margin_top(5)
    box.set_margin_bottom(5)
    box.set_margin_start(12)
    box.set_margin_end(12)
    icon = icons.create_symbolic_icon(icon_name, ["accent"])
    lbl = Gtk.Label(label=label)
    lbl.set_halign(Gtk.Align.START)
    lbl.set_hexpand(True)
    box.append(icon)
    box.append(lbl)

    badge = Gtk.Label()
    badge.add_css_class("numeric")
    badge.add_css_class("caption")
    badge.add_css_class("status-pill")
    badge.set_visible(False)
    box.append(badge)

    row.set_child(box)
    return row, badge


class ManagementSection:
    """Manages navigation rows for Activity Feed, Downloads, and Logs in the library sidebar."""

    def __init__(self, window: Any) -> None:
        self.window = window
        self._destroyed = False
        self._badge_generation = 0
        self.header_row = _make_section_header_row(
            translate("ui.navigation.sidebar.management_header")
        )
        self.activity_row, self.activity_badge = _make_nav_item_with_badge(
            icons.ACTIVITY_FEED,
            translate("ui.navigation.sidebar.management.activity_feed"),
            target_id="activity",
        )
        self.downloads_row = _make_nav_item(
            icons.DOWNLOADS,
            translate("ui.navigation.sidebar.management.downloads"),
            target_id="downloads",
        )
        self.logs_row = _make_nav_item(
            icons.APP_LOGS,
            translate("ui.navigation.sidebar.management.logs"),
            target_id="logs",
        )

        self._unsubscribers = [
            event_bus.subscribe(
                ActivityFeedUpdated,
                self._on_activity_feed_updated,
                dispatch_to_ui=True,
            ),
            event_bus.subscribe(
                GameSelected,
                lambda _e: self._refresh_badge(),
                dispatch_to_ui=True,
            ),
        ]
        if hasattr(self.window, "connect"):
            section_ref = weakref.ref(self)

            def _on_window_destroy(*_args: Any) -> None:
                section = section_ref()
                if section is not None:
                    section.cleanup()

            self.window.connect("destroy", _on_window_destroy)

        def initial_refresh() -> bool:
            self._refresh_badge()
            return GLib.SOURCE_REMOVE

        GLib.idle_add(initial_refresh)

    def _on_activity_feed_updated(self, event: ActivityFeedUpdated) -> None:
        if self._destroyed:
            return
        self._badge_generation += 1
        from dunamodmanager.core.config import config
        from dunamodmanager.core.parser import get_game_domain

        active_domain = get_game_domain(config.get_active_game_id())
        event_domain = get_game_domain(event.game_id) if event.game_id else active_domain
        if active_domain == event_domain:
            self.set_unread_count(event.unread_count)

    def cleanup(self) -> None:
        """Unsubscribe from event bus notifications."""
        self._destroyed = True
        self._badge_generation += 1
        for unsub in self._unsubscribers:
            try:
                unsub()
            except Exception as e:
                logger.debug("Failed unsubscribing observer during cleanup: %s", e)
        self._unsubscribers.clear()

    def attach_to_list(self, nav_list: Gtk.ListBox) -> None:
        nav_list.append(self.header_row)
        nav_list.append(self.activity_row)
        nav_list.append(self.downloads_row)
        nav_list.append(self.logs_row)
        self._refresh_badge()

    def set_unread_count(self, count: int) -> None:
        try:
            num = int(count)
        except (ValueError, TypeError) as e:
            logger.debug("Failed coercing unread count (%r) to int: %s", count, e)
            num = 0
        if num > 0:
            self.activity_badge.set_label(str(num))
            self.activity_badge.set_visible(True)
        else:
            self.activity_badge.set_visible(False)

    def _refresh_badge(self) -> None:
        if self._destroyed or not hasattr(self.window, "manager"):
            return
        from dunamodmanager.core.config import config

        self._badge_generation += 1
        generation = self._badge_generation
        active_game = config.get_active_game_id()
        if not active_game:
            self.set_unread_count(0)
            return

        def done(count: int) -> None:
            if not self._destroyed and generation == self._badge_generation:
                self.set_unread_count(count)

        run_in_background(lambda: self.window.manager.get_activity_unread_count(active_game), done)
