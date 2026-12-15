from __future__ import annotations

import logging
import threading
from typing import Any, Callable

from gi.repository import Gtk  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.library_pane.batch_progress import BatchProgressWidget
from dunamodmanager.gui.library_pane.games_section import GamesSection
from dunamodmanager.gui.library_pane.management_section import ManagementSection
from dunamodmanager.gui.library_pane.tools_section import ToolsSection

logger = logging.getLogger(__name__)


class LibraryPane(Gtk.Box):
    """
    Composite library sidebar widget.
    Hosts Games Section, Tools Section, Management Section, and Batch Progress.
    """

    def __init__(self, window: Any, **kwargs: Any) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.window = window
        self.set_size_request(260, -1)
        self.set_vexpand(True)
        self.set_hexpand(True)

        nav_header = Gtk.Label(label=translate("ui.navigation.sidebar.library_header"))
        nav_header.add_css_class("heading")
        nav_header.set_margin_top(10)
        nav_header.set_margin_bottom(6)
        nav_header.set_margin_start(12)
        nav_header.set_margin_end(12)
        nav_header.set_halign(Gtk.Align.START)
        self.append(nav_header)

        # ScrolledWindow for Games & navigation items to accommodate libraries
        self.nav_scroll = Gtk.ScrolledWindow()
        self.nav_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.nav_scroll.set_propagate_natural_width(False)
        self.nav_scroll.set_min_content_width(240)
        self.nav_scroll.set_vexpand(True)
        self.append(self.nav_scroll)

        # Navigation list (games + tools + management)
        self.nav_list = Gtk.ListBox()
        self.nav_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.nav_list.add_css_class("navigation-sidebar")
        self._nav_selected_handler = self.nav_list.connect(
            "row-selected", self._on_nav_row_selected
        )
        self.nav_list.connect("row-activated", self._on_nav_row_activated)
        self.nav_scroll.set_child(self.nav_list)

        # 1. Game Tools Section
        self.tools_section = ToolsSection(window=self.window)
        self.tools_section.attach_to_list(self.nav_list)

        # 2. Management Section
        self.management_section = ManagementSection(window=self.window)
        self.management_section.attach_to_list(self.nav_list)

        # 3. Games Section (populates and manages top game rows)
        self.games_section = GamesSection(
            window=self.window, nav_list=self.nav_list, tools_section=self.tools_section
        )

        # 4. Batch Operation Progress Widget
        self.batch_progress = BatchProgressWidget(window=self.window)
        self.append(self.batch_progress)

    def _on_nav_row_activated(self, list_box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        """Open the active game's library or run a sidebar action."""
        if row is None:
            return
        if getattr(row, "_is_game_row", False):
            self.window.switch_to_mods()
        elif getattr(row, "_is_action_row", False):
            cb = getattr(row, "_action_cb", None)
            if cb:
                cb()
        elif getattr(row, "target_id", None) == "game_switcher":
            if hasattr(self.window, "game_switcher_pane") and self.window.game_switcher_pane:
                self.window.game_switcher_pane.show_grid()

    def _on_nav_row_selected(self, list_box: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        """Switch active game when a game row is selected."""
        if row is None or getattr(row, "_is_action_row", False):
            return

        target_id = getattr(row, "target_id", None)
        if target_id:
            cb = getattr(row, "_action_cb", None)
            if cb:
                cb()
            elif hasattr(self.window, "stack") and self.window.stack:
                if (
                    target_id == "game_switcher"
                    and self.window.stack.get_visible_child_name() == target_id
                ):
                    return
                self.window.stack.set_visible_child_name(target_id)
                if target_id == "game_switcher" and hasattr(self.window, "game_switcher_pane"):
                    self.window.game_switcher_pane.show_grid()
            return

        if getattr(row, "_is_game_row", False):
            game_id = getattr(row, "game_id", None)
            if game_id and hasattr(self.window, "on_game_selected"):
                self.window.on_game_selected(game_id)

    def sync_selection_to_view(self, view_name: str | None) -> None:
        """Reflect the visible page without running a navigation action again."""
        matched_row = None
        row = self.nav_list.get_first_child()
        while row is not None:
            if (view_name is not None and getattr(row, "target_id", None) == view_name) or (
                view_name in ("list", "empty") and getattr(row, "_is_game_row", False)
            ):
                if isinstance(row, Gtk.ListBoxRow) and row.get_selectable():
                    matched_row = row
                    break
            row = row.get_next_sibling()

        if self.nav_list.get_selected_row() != matched_row:
            with self.nav_list.handler_block(self._nav_selected_handler):
                self.nav_list.select_row(matched_row)

    # Convenience forwarding methods
    def start_batch_progress(
        self,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> None:
        self.batch_progress.start_progress(
            title, total, on_cancel=on_cancel, cancel_token=cancel_token
        )

    def update_batch_progress(self, current: int, total: int, item_name: str = "") -> None:
        self.batch_progress.update_progress(current, total, item_name)

    def finish_batch_progress(self, summary: str = "Complete") -> None:
        self.batch_progress.finish_progress(summary)

    def start_batch_task(
        self,
        task_id: str,
        title: str,
        total: int = 0,
        on_cancel: Callable[[], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> None:
        self.batch_progress.start_task(
            task_id, title, total, on_cancel=on_cancel, cancel_token=cancel_token
        )

    def update_batch_task(
        self, task_id: str, current: int, total: int, item_name: str = ""
    ) -> None:
        self.batch_progress.update_task(task_id, current, total, item_name)

    def finish_batch_task(
        self, task_id: str, summary: str = "Complete", success: bool = True
    ) -> None:
        self.batch_progress.finish_task(task_id, summary)

    def remove_batch_task(self, task_id: str) -> None:
        self.batch_progress.remove_task(task_id)

    def refresh_game_list(self) -> None:
        self.games_section.refresh_game_list()
