from __future__ import annotations

from typing import TYPE_CHECKING, Any

from gi.repository import Gdk, GLib, Gtk

from dunamodmanager.core.models import ModStatus
from dunamodmanager.gui.controllers.base import BaseController

if TYPE_CHECKING:
    pass


class KeybindsController(BaseController):
    """Encapsulates keyboard shortcut handling and routing for MainWindow."""

    @staticmethod
    def _target_variant(selected: list[Any]) -> GLib.Variant:
        """Return the single mod group_id variant or 'BATCH' for multi-selection."""
        return GLib.Variant.new_string(selected[0].group_id if len(selected) == 1 else "BATCH")

    @staticmethod
    def _is_item_enabled(item: Any) -> bool:
        """Return True if the mod item's effective status is currently enabled."""
        status = item.active_status if item.active_status != "Unknown" else item.status
        return status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)

    @staticmethod
    def _is_within_widget(widget: Any, container: Any) -> bool:
        """Return True if widget is container or a descendant of container."""
        current = widget
        while current is not None:
            if current is container:
                return True
            get_parent = getattr(current, "get_parent", None)
            current = get_parent() if callable(get_parent) else None
        return False

    def _is_modlist_view(self) -> bool:
        """Return True when MainWindow is displaying the mod list (or has no stack)."""
        stack = getattr(self.window, "stack", None)
        if not stack:
            return True
        return stack.get_visible_child_name() == "list"

    def _get_active_search_entry(self) -> Any | None:
        """Return the search entry belonging to the currently visible stack view."""
        stack = getattr(self.window, "stack", None)
        if stack is not None:
            visible_name = stack.get_visible_child_name()
            if visible_name != "list":
                visible_child = stack.get_visible_child()
                if visible_child is None:
                    return None
                entry = getattr(visible_child, "search_entry", None)
                if entry is not None:
                    return entry
                search_bar = getattr(visible_child, "search_bar", None)
                if search_bar is not None:
                    return getattr(search_bar, "search_entry", None)
                return None
        return getattr(self.window, "search_entry", None)

    def on_key_pressed(
        self,
        controller: Gtk.EventControllerKey,
        keyval: int,
        keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        """Handles top-level window keyboard shortcuts."""
        ctrl = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift = bool(state & Gdk.ModifierType.SHIFT_MASK)
        alt = bool(state & Gdk.ModifierType.ALT_MASK)

        focus_widget = self.window.get_focus()
        is_typing = (
            isinstance(focus_widget, Gtk.Widget) and focus_widget.__gtype__.is_a(Gtk.Editable)
        ) or isinstance(focus_widget, Gtk.TextView)
        is_modlist_view = self._is_modlist_view()
        active_search_entry = self._get_active_search_entry()
        in_active_search = active_search_entry is not None and self._is_within_widget(
            focus_widget, active_search_entry
        )

        # 1. Escape: route to the active view's search entry before returning to the Mod Library
        if keyval == Gdk.KEY_Escape and not (ctrl or shift or alt):
            if is_typing and not in_active_search:
                return False
            if active_search_entry is not None and active_search_entry.get_text():
                active_search_entry.set_text("")
                if is_modlist_view and hasattr(self.window, "column_view"):
                    self.window.column_view.grab_focus()
                return True
            if not is_modlist_view:
                stack = getattr(self.window, "stack", None)
                visible_child = stack.get_visible_child() if stack is not None else None
                handle_escape = getattr(visible_child, "handle_escape", None)
                if callable(handle_escape):
                    return bool(handle_escape())
                return False
            if hasattr(self.window, "selection_model"):
                self.window.selection_model.unselect_all()
                self.window.details_pane.bind_item(None)
                return True
            return False

        # 2. Ctrl + F: focus the active view's search entry when available
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            if is_typing and not in_active_search:
                return False
            if active_search_entry is not None:
                active_search_entry.grab_focus()
                if hasattr(active_search_entry, "select_region"):
                    active_search_entry.select_region(0, -1)
                return True
            return False

        # Never intercept modified view/mod/global shortcuts while typing in text inputs
        if is_typing:
            return False

        # Ctrl + Shift + F: toggle filters column on the mod list
        if ctrl and shift and not alt and keyval in (Gdk.KEY_f, Gdk.KEY_F):
            if not is_modlist_view:
                return False
            if self.window.filter_toggle_btn.get_active():
                self.window.close_filters_pane()
            else:
                self.window._show_filters_pane()
            return True

        # 3. Ctrl + ,: open preferences
        if ctrl and not shift and not alt and keyval == Gdk.KEY_comma:
            self.window.on_preferences_action(None, None)
            return True

        # 4. View Switching:
        # Ctrl + 1 or Ctrl + M: Switch to Mods List
        if (
            ctrl
            and not shift
            and not alt
            and (keyval in (Gdk.KEY_1, Gdk.KEY_KP_1) or keyval in (Gdk.KEY_m, Gdk.KEY_M))
        ):
            self.window.switch_to_mods()
            return True

        # Ctrl + 2 or Ctrl + D: Switch to Downloads
        if (
            ctrl
            and not shift
            and not alt
            and (keyval in (Gdk.KEY_2, Gdk.KEY_KP_2) or keyval in (Gdk.KEY_d, Gdk.KEY_D))
        ):
            self.window.switch_to_downloads()
            return True

        # Ctrl + 3 or Ctrl + L: Switch to Logs
        if (
            ctrl
            and not shift
            and not alt
            and (keyval in (Gdk.KEY_3, Gdk.KEY_KP_3) or keyval in (Gdk.KEY_l, Gdk.KEY_L))
        ):
            self.window.switch_to_logs()
            return True

        # 5. Global Actions:
        # Ctrl + R or F5: Refresh
        if (ctrl and not shift and not alt and keyval in (Gdk.KEY_r, Gdk.KEY_R)) or (
            not ctrl and not shift and not alt and keyval == Gdk.KEY_F5
        ):
            self.window.on_refresh_clicked(None)
            return True

        # Ctrl + U: Check for Updates
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_u, Gdk.KEY_U):
            self.window.on_check_updates_clicked(None)
            return True

        # Ctrl + Shift + V: Verify Deployment
        if ctrl and shift and not alt and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            self.window.on_verify_clicked(None)
            return True

        # Ctrl + G: Launch Game
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_g, Gdk.KEY_G):
            self.window.on_launch_game_clicked(None)
            return True

        # F9 or Ctrl + P: Toggle Preview Pane
        if (not ctrl and not shift and not alt and keyval == Gdk.KEY_F9) or (
            ctrl and not shift and not alt and keyval in (Gdk.KEY_p, Gdk.KEY_P)
        ):
            if self.window.preview_toggle_btn.get_active():
                self.window._collapse_right_pane()
            else:
                self.window._show_details_pane()
            return True

        # F1 or Ctrl + ?: Open Help & Shortcuts
        if (not ctrl and not shift and not alt and keyval == Gdk.KEY_F1) or (
            ctrl and not alt and keyval in (Gdk.KEY_question, Gdk.KEY_slash, Gdk.KEY_F1)
        ):
            self.window.on_help_action(None, None)
            return True

        # 6. Mod Actions (Operating on selected mod):
        # Strictly scope mod actions to when MainWindow is viewing the modlist
        if not is_modlist_view:
            return False

        # Ctrl + B: Browse staging files
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_b, Gdk.KEY_B):
            selected = self._get_selected_mods()
            if selected:
                for item in selected:
                    self.window.on_browse_staged(None, GLib.Variant.new_string(item.group_id))
                return True

        # Ctrl + X: Open on Nexus
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_x, Gdk.KEY_X):
            selected = self._get_selected_mods()
            if selected:
                for item in selected:
                    self.window.on_open_mod_page(None, GLib.Variant.new_string(item.group_id))
                return True

        # Ctrl + S: Stage mod(s)
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            selected = self._get_selected_mods()
            if selected:
                self.window.on_stage_mod(None, self._target_variant(selected))
                return True

        # Ctrl + I: Open Mod Properties
        if ctrl and not shift and not alt and keyval in (Gdk.KEY_i, Gdk.KEY_I):
            selected = self._get_selected_mods()
            if selected:
                item = selected[0]
                from dunamodmanager.gui.mod_details import ModPropertiesWindow

                ModPropertiesWindow.open(item, transient_for=self.window, default_tab="description")
                return True

        # Single key actions when NOT typing in an entry:
        if not (ctrl or shift or alt):
            if keyval in (Gdk.KEY_space, Gdk.KEY_KP_Space):
                selected = self._get_selected_mods()
                if selected:
                    target = self._target_variant(selected)
                    if all(self._is_item_enabled(item) for item in selected):
                        self.window.on_disable_mod(None, target)
                    else:
                        self.window.on_enable_mod(None, target)
                    return True

            if keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
                selected = self._get_selected_mods()
                if selected:
                    self.window.on_delete_mod(None, self._target_variant(selected))
                    return True

        return False
