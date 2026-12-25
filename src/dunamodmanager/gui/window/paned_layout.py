from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from gi.repository import GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.constants import MOD_DETAILS_MIN_WIDTH

logger = logging.getLogger(__name__)


class MainWindowLayoutMixin:
    """Paned splitter sizing, debounce timers, and preview toggle."""

    def _set_compact_details(self: Any, compact: bool) -> None:
        """Use the content slot for one pane at a time on constrained windows."""
        self._compact_details = compact
        self._positioning_sidebar = True
        try:
            self.main_paned.set_position(260 if compact else self._saved_sidebar_width)
        finally:
            self._positioning_sidebar = False
        self._sync_compact_details()
        if not compact:
            self._schedule_restore_details_position()

    def _sync_compact_details(self: Any) -> None:
        if not hasattr(self, "details_paned"):
            return
        compact_open = bool(getattr(self, "_compact_details", False) and not self._pane_collapsed)
        child = self.details_paned.get_start_child()
        if child is not None:
            child.set_visible(not compact_open)
        close_btn = getattr(self, "right_header_close_btn", None)
        if close_btn is not None:
            close_btn.set_visible(compact_open)

    def _cleanup_sources(self: Any) -> None:
        """Cancel all pending paned layout GLib timeout and idle sources."""
        if self._selection_idle_id != 0:
            try:
                GLib.source_remove(self._selection_idle_id)
            except Exception as e:
                logger.debug("Failed to remove selection idle source: %s", e)
            self._selection_idle_id = 0
        if self._scroll_to_mod_source_id != 0:
            try:
                GLib.source_remove(self._scroll_to_mod_source_id)
            except Exception as e:
                logger.debug("Failed to remove scroll-to-mod source: %s", e)
            self._scroll_to_mod_source_id = 0
        if getattr(self, "_deps_updated_timeout_id", 0) != 0:
            try:
                GLib.source_remove(self._deps_updated_timeout_id)
            except Exception as e:
                logger.debug("Failed to remove deps-updated timeout source: %s", e)
            self._deps_updated_timeout_id = 0
        if getattr(self, "_resize_settled_timer_id", 0) != 0:
            try:
                GLib.source_remove(self._resize_settled_timer_id)
            except Exception as e:
                logger.debug("Failed to remove resize settled timer: %s", e)
            self._resize_settled_timer_id = 0
        if getattr(self, "_programmatic_pos_reset_source_id", 0) != 0:
            try:
                GLib.source_remove(self._programmatic_pos_reset_source_id)
            except Exception as e:
                logger.debug("Failed to remove programmatic positioning timer: %s", e)
            self._programmatic_pos_reset_source_id = 0
        if getattr(self, "_restore_details_idle_id", 0) != 0:
            try:
                GLib.source_remove(self._restore_details_idle_id)
            except Exception as e:
                logger.debug("Failed to remove restore details idle source: %s", e)
            self._restore_details_idle_id = 0
        if getattr(self, "_clear_header_state_idle_id", 0) != 0:
            try:
                GLib.source_remove(self._clear_header_state_idle_id)
            except Exception as e:
                logger.debug("Failed to remove header state clear idle source: %s", e)
            self._clear_header_state_idle_id = 0
        map_handler_id = getattr(self, "_details_paned_map_handler_id", 0)
        if map_handler_id != 0:
            paned = getattr(self, "details_paned", None)
            if paned is not None and paned.handler_is_connected(map_handler_id):
                paned.disconnect(map_handler_id)
            self._details_paned_map_handler_id = 0
        self._pending_details_restore = False

    def _schedule_resize_settled_timer(self: Any) -> None:
        self._is_window_resizing = True
        if getattr(self, "_resize_settled_timer_id", 0) != 0:
            GLib.source_remove(self._resize_settled_timer_id)
            self._resize_settled_timer_id = 0

        def _on_settled() -> bool:
            self._resize_settled_timer_id = 0
            self._is_window_resizing = False
            if hasattr(self, "details_paned"):
                self._last_stable_paned_width = self.details_paned.get_width()
                self._restore_details_position()
                config.save_ui_state()
            return False

        self._resize_settled_timer_id = GLib.timeout_add(150, _on_settled)

    def _is_right_pane_visible(self: Any) -> bool:
        container = getattr(self, "right_pane_container", None)
        if container is not None:
            return bool(container.get_visible())
        side_scroll = getattr(self, "side_scroll", None)
        if side_scroll is not None:
            return bool(side_scroll.get_visible())
        return not getattr(self, "_pane_collapsed", False)

    def _on_main_paned_position_changed(self: Any, paned: Gtk.Paned, _param: object) -> None:
        if getattr(self, "_compact_details", False) or getattr(self, "_positioning_sidebar", False):
            return
        pos = paned.get_position()
        if pos >= 260:
            self._saved_sidebar_width = pos
            config.ui_state["sidebar_width"] = pos

    def _ensure_details_paned_map_handler(self: Any) -> None:
        if getattr(self, "_details_paned_map_handler_id", 0) != 0:
            return
        paned = getattr(self, "details_paned", None)
        if paned is None or not hasattr(paned, "connect"):
            return

        def _on_details_paned_mapped(_widget: Gtk.Widget) -> None:
            if getattr(self, "_pending_details_restore", False):
                self._schedule_restore_details_position()

        self._details_paned_map_handler_id = paned.connect("map", _on_details_paned_mapped)

    def _on_details_paned_position_changed(self: Any, paned: Gtk.Paned, _param: object) -> None:
        if getattr(self, "_compact_details", False):
            return
        if getattr(self, "_is_programmatic_pane_positioning", False):
            return
        if self._pane_collapsed or not self._is_right_pane_visible():
            return
        total_w = paned.get_width()
        if total_w <= 0:
            return
        if getattr(self, "_pending_details_restore", False):
            self._restore_details_position()
            return
        # Preserve the preferred width during window resizes.
        last_total_w = getattr(self, "_last_stable_paned_width", None)
        if last_total_w is None or abs(total_w - last_total_w) > 2:
            self._last_stable_paned_width = total_w
            self._schedule_resize_settled_timer()
            return

        if getattr(self, "_is_window_resizing", False):
            return

        preview_w = max(MOD_DETAILS_MIN_WIDTH, total_w - paned.get_position())
        self._saved_preview_width = preview_w
        config.ui_state["details_pane_width"] = preview_w

    def _schedule_programmatic_position_reset(self: Any) -> None:
        prev_id = getattr(self, "_programmatic_pos_reset_source_id", 0)
        if prev_id != 0:
            try:
                GLib.source_remove(prev_id)
            except Exception as e:
                logger.debug("Failed removing previous programmatic positioning timer: %s", e)
            self._programmatic_pos_reset_source_id = 0
        self._programmatic_pos_reset_source_id = GLib.timeout_add(
            120, self._reset_programmatic_positioning
        )

    def _schedule_restore_details_position(self: Any) -> None:
        prev_id = getattr(self, "_restore_details_idle_id", 0)
        if prev_id != 0:
            try:
                GLib.source_remove(prev_id)
            except Exception as e:
                logger.debug("Failed removing previous restore details idle source: %s", e)
            self._restore_details_idle_id = 0
        self._restore_details_idle_id = GLib.idle_add(self._on_restore_details_idle)

    def _on_restore_details_idle(self: Any) -> bool:
        self._restore_details_idle_id = 0
        self._restore_details_position()
        return False

    def _reset_programmatic_positioning(self: Any) -> bool:
        self._programmatic_pos_reset_source_id = 0
        self._is_programmatic_pane_positioning = False
        return False

    def _restore_details_position(self: Any, *_args: object) -> bool:
        if (
            not hasattr(self, "details_paned")
            or self._pane_collapsed
            or not self._is_right_pane_visible()
        ):
            self._pending_details_restore = False
            self._is_programmatic_pane_positioning = False
            return False
        if getattr(self, "_compact_details", False):
            self._pending_details_restore = False
            self._is_programmatic_pane_positioning = False
            return False
        total_w = self.details_paned.get_width()
        saved_w = getattr(self, "_saved_preview_width", 350)
        target_w = max(MOD_DETAILS_MIN_WIDTH, saved_w)
        if total_w > 0:
            self._pending_details_restore = False
            max_allowed = max(MOD_DETAILS_MIN_WIDTH, total_w - 360)
            target_w = min(target_w, max_allowed)
            if total_w > target_w:
                self._is_programmatic_pane_positioning = True
                try:
                    self.details_paned.set_position(total_w - target_w)
                finally:
                    self._schedule_programmatic_position_reset()
            else:
                self._is_programmatic_pane_positioning = False
        else:
            # Paned is unmapped or not yet allocated; clear the programmatic latch so user
            # drags are never permanently blocked and retry once details_paned allocates.
            self._is_programmatic_pane_positioning = False
            self._pending_details_restore = True
            self._ensure_details_paned_map_handler()
        return False

    def _sync_right_pane_buttons(self: Any) -> None:
        self._sync_compact_details()
        visible = not self._pane_collapsed
        view = self.right_stack.get_visible_child_name() if visible else None
        self._syncing_buttons = True
        try:
            self.preview_toggle_btn.set_active(view == "details")
            self.filter_toggle_btn.set_active(view == "filters")
            self.sidebar_toggle_btn.set_active(visible)
        finally:
            self._syncing_buttons = False
        self.sidebar_toggle_icon.set_from_icon_name(
            icons.CLOSE_PREVIEW if visible else icons.OPEN_PREVIEW
        )
        tooltip = translate(
            "ui.navigation.header.collapse_pane_tooltip"
            if visible
            else "ui.navigation.header.expand_pane_tooltip"
        )
        self.sidebar_toggle_btn.set_tooltip_text(tooltip)
        self.sidebar_toggle_btn.update_property([Gtk.AccessibleProperty.LABEL], [tooltip])
        self.update_filter_button_state()

    def _show_details_pane(self: Any) -> None:
        """Switch right pane to Details and expand if collapsed."""
        self._is_programmatic_pane_positioning = True
        self._schedule_resize_settled_timer()
        if hasattr(self, "side_scroll"):
            self.side_scroll.set_visible(True)
        if hasattr(self, "right_stack"):
            self.right_stack.set_visible_child_name("details")
        if hasattr(self, "right_pane_container"):
            self.right_pane_container.set_visible(True)
        self._pane_collapsed = False
        config.ui_state["preview_pane_visible"] = True
        config.save_ui_state()
        if hasattr(self, "right_header_title"):
            self.right_header_title.set_label(translate("ui.mod_details.tabs.info"))
        if hasattr(self, "filter_panel") and hasattr(self.filter_panel, "filter_actions_box"):
            self.filter_panel.filter_actions_box.set_visible(False)
        if hasattr(self, "list_header"):
            if hasattr(self.list_header, "set_show_end_title_buttons"):
                self.list_header.set_show_end_title_buttons(False)
            elif hasattr(self.list_header, "set_show_title_buttons"):
                self.list_header.set_show_title_buttons(False)

        self._sync_right_pane_buttons()
        self._restore_details_position()
        self._schedule_restore_details_position()

        if hasattr(self, "details_pane"):
            selected = self._get_selected_mods()
            if len(selected) == 1:
                self.details_pane.bind_item(selected[0], force_rebuild=True)
            elif len(selected) > 1:
                self.details_pane.bind_item(
                    None,
                    count=len(selected),
                    selected_mods=selected,
                    force_rebuild=True,
                )

    def _show_filters_pane(self: Any) -> None:
        """Switch right pane to Filters and expand if collapsed."""
        if (
            hasattr(self, "right_stack")
            and self.right_stack.get_visible_child_name() == "details"
            and not getattr(self, "_pane_collapsed", False)
        ):
            self._details_open_prior_to_filters = True
        elif getattr(self, "_pane_collapsed", False):
            self._details_open_prior_to_filters = False

        self._is_programmatic_pane_positioning = True
        self._schedule_resize_settled_timer()
        if hasattr(self, "right_stack"):
            self.right_stack.set_visible_child_name("filters")
        if hasattr(self, "right_pane_container"):
            self.right_pane_container.set_visible(True)
        self._pane_collapsed = False
        config.ui_state["preview_pane_visible"] = True
        if hasattr(self, "right_header_title"):
            self.right_header_title.set_label(translate("ui.library.filter.filters_header"))
        if hasattr(self, "filter_panel") and hasattr(self.filter_panel, "filter_actions_box"):
            self.filter_panel.filter_actions_box.set_visible(True)
        if hasattr(self, "list_header"):
            if hasattr(self.list_header, "set_show_end_title_buttons"):
                self.list_header.set_show_end_title_buttons(False)
            elif hasattr(self.list_header, "set_show_title_buttons"):
                self.list_header.set_show_title_buttons(False)

        self._sync_right_pane_buttons()
        self._restore_details_position()
        self._schedule_restore_details_position()

    def close_filters_pane(self: Any) -> None:
        """Close filters pane: restore details if open prior, otherwise collapse."""
        if getattr(self, "_details_open_prior_to_filters", True):
            self._show_details_pane()
        else:
            self._collapse_right_pane()

    def _collapse_right_pane(self: Any) -> None:
        """Collapse the entire right pane."""
        self._is_programmatic_pane_positioning = True
        if hasattr(self, "right_pane_container"):
            self.right_pane_container.set_visible(False)
        self._pane_collapsed = True
        config.ui_state["preview_pane_visible"] = False
        config.save_ui_state()
        if hasattr(self, "list_header"):
            if hasattr(self.list_header, "set_show_end_title_buttons"):
                self.list_header.set_show_end_title_buttons(True)
            elif hasattr(self.list_header, "set_show_title_buttons"):
                self.list_header.set_show_title_buttons(True)
        self._sync_right_pane_buttons()
        self._reset_mod_table_overshoot()
        self._clear_header_transient_states()
        self._schedule_header_state_clear()
        self._schedule_programmatic_position_reset()

    def _reset_mod_table_overshoot(self: Any) -> None:
        """Cancel stale horizontal deceleration and clamp offset after collapsing the right pane."""
        col_scroll = getattr(self, "col_scroll", None)
        if col_scroll is None:
            return
        if hasattr(col_scroll, "get_kinetic_scrolling") and hasattr(
            col_scroll, "set_kinetic_scrolling"
        ):
            if col_scroll.get_kinetic_scrolling():
                col_scroll.set_kinetic_scrolling(False)
                col_scroll.set_kinetic_scrolling(True)
        if hasattr(col_scroll, "get_hadjustment"):
            hadj = col_scroll.get_hadjustment()
            if hadj is not None:
                lower = float(hadj.get_lower())
                max_val = max(lower, float(hadj.get_upper()) - float(hadj.get_page_size()))
                val = float(hadj.get_value())
                clamped = max(lower, min(val, max_val))
                if clamped != val:
                    hadj.set_value(clamped)

    def _schedule_header_state_clear(self: Any) -> None:
        prev_id = getattr(self, "_clear_header_state_idle_id", 0)
        if prev_id != 0:
            try:
                GLib.source_remove(prev_id)
            except Exception as e:
                logger.debug("Failed removing header state clear idle source: %s", e)
            self._clear_header_state_idle_id = 0

        def _run() -> bool:
            self._clear_header_state_idle_id = 0
            self._clear_header_transient_states()
            return False

        self._clear_header_state_idle_id = GLib.idle_add(_run)

    def _clear_header_transient_states(self: Any) -> None:
        """Clear stuck focus/prelight flags left when header buttons shift on collapse."""
        if hasattr(self, "get_focus") and hasattr(self, "set_focus"):
            focus = self.get_focus()
            list_header = getattr(self, "list_header", None)
            if focus is not None and list_header is not None:
                if focus is list_header or focus.is_ancestor(list_header):
                    self.set_focus(None)
        for attr in ("list_header", "right_header"):
            header = getattr(self, attr, None)
            if header is None:
                continue
            stack: list[Gtk.Widget] = [header]
            while stack:
                widget = stack.pop()
                if isinstance(widget, Gtk.Button):
                    widget.unset_state_flags(
                        Gtk.StateFlags.PRELIGHT
                        | Gtk.StateFlags.ACTIVE
                        | Gtk.StateFlags.FOCUS_VISIBLE
                        | Gtk.StateFlags.FOCUSED
                    )
                child = widget.get_first_child()
                while child is not None:
                    stack.append(child)
                    child = child.get_next_sibling()

    def _on_sidebar_toggled(self: Any, btn: Gtk.ToggleButton) -> None:
        if self._syncing_buttons:
            return
        if not btn.get_active():
            self._collapse_right_pane()
        elif self.right_stack.get_visible_child_name() == "filters":
            self._show_filters_pane()
        else:
            self._show_details_pane()

    def _on_pane_view_toggled(
        self: Any, btn: Gtk.ToggleButton, show_view: Callable[[], None]
    ) -> None:
        if btn.get_active() and not self._syncing_buttons:
            show_view()
