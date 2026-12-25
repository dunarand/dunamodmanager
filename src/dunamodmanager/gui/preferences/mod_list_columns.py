"""Mod-list column visibility and order controls."""

import logging
from typing import Any

from gi.repository import Gdk, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.markup import make_plain_action_row, make_plain_preferences_group

from .persistence_feedback import save_ui_state_with_feedback

logger = logging.getLogger(__name__)


def build_columns_group(win: Any) -> None:
    """Add the column controls to Appearance."""
    win.col_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.columns.title"),
        description=translate("ui.preferences.general.columns.description"),
    )
    win.appearance_page.add(win.col_group)

    win._column_meta = {
        "Status": ("status", "Mod deployment status", False),
        "Title": ("title", "Mod primary display name", False),
        "Version": (
            "active_version",
            "Active version and update status",
            True,
        ),
        "Author": ("author", "Mod creator name", True),
        "Categories": ("categories", "Mod category tags", True),
        "Updated": ("update_date", "Last updated timestamp", True),
        "Downloaded": (
            "active_download_date",
            "File download timestamp",
            True,
        ),
    }
    win._default_col_order = [
        "Status",
        "Title",
        "Version",
        "Author",
        "Categories",
        "Updated",
        "Downloaded",
    ]
    win._col_rows = []
    win.col_switches = {}
    win._rebuild_columns_list()


def rebuild_columns_list(win: Any) -> None:
    """Rebuilds the drag-and-drop rows and check buttons for Mod List columns."""
    if hasattr(win, "_col_rows"):
        for r in win._col_rows:
            win.col_group.remove(r)
    win._col_rows = []
    win.col_switches = {}

    vis_map = config.ui_state.get("visible_columns", {})
    saved_order = list(config.ui_state.get("columns_order", win._default_col_order))
    for c in win._default_col_order:
        if c not in saved_order:
            saved_order.append(c)

    valid_cols = [c for c in saved_order if c in win._column_meta]
    total_cols = len(valid_cols)

    for idx, col_title in enumerate(valid_cols):
        prop, desc, can_hide = win._column_meta[col_title]
        title_trans = translate(f"ui.preferences.general.columns.{prop}_name")
        desc_trans = translate(f"ui.preferences.general.columns.{prop}_desc")
        row = make_plain_action_row(title=title_trans, subtitle=desc_trans)
        row.add_css_class("column-drag-row")

        # Left-aligned drag handle
        drag_handle = icons.create_symbolic_icon(icons.DRAG_TO_REORDER)
        drag_handle.set_valign(Gtk.Align.CENTER)
        drag_handle.add_css_class("dim-label")
        drag_handle.set_tooltip_text(
            translate("ui.preferences.general.columns.drag_tooltip", column=title_trans)
        )
        row.add_prefix(drag_handle)

        # Drag source on handle with live solid widget paintable snapshot
        drag_source = Gtk.DragSource.new()
        drag_source.set_actions(Gdk.DragAction.MOVE)

        def _on_drag_prepare(source, x, y, s_idx=idx, r=row):
            try:
                r.set_opacity(1.0)
                paintable = Gtk.WidgetPaintable.new(r)
                source.set_icon(paintable, int(x), int(y))
            except Exception as e:
                logger.debug("Failed to set drag icon paintable: %s", e)
            return Gdk.ContentProvider.new_for_value(str(s_idx))

        def _on_drag_begin(_source, drag, r=row):
            r.set_opacity(1.0)
            try:
                icon_widget = Gtk.DragIcon.get_for_drag(drag)
                if icon_widget:
                    icon_widget.set_opacity(1.0)
                    icon_widget.add_css_class("column-drag-row")
            except Exception as e:
                logger.debug("Failed to style drag icon: %s", e)

        def _on_drag_end(_source, _drag, _delete, r=row):
            r.set_opacity(1.0)

        drag_source.connect("prepare", _on_drag_prepare)
        drag_source.connect("drag-begin", _on_drag_begin)
        drag_source.connect("drag-end", _on_drag_end)
        drag_handle.add_controller(drag_source)

        # Drop target on row with solid hover feedback
        drop_target = Gtk.DropTarget.new(
            str,
            Gdk.DragAction.MOVE,
        )

        def _on_drag_enter(_target, _x, _y, r=row):
            r.add_css_class("column-drop-highlight")
            return Gdk.DragAction.MOVE

        def _on_drag_leave(_target, r=row):
            r.remove_css_class("column-drop-highlight")

        def _on_drop(_target, value, _x, _y, d_idx=idx, r=row):
            r.remove_css_class("column-drop-highlight")
            if value is not None:
                try:
                    src_idx = int(value)
                    if src_idx != d_idx:
                        win._reorder_column_drag(src_idx, d_idx)
                        return True
                except (ValueError, TypeError) as e:
                    logger.debug("Invalid drop value: %s (%s)", value, e)
            return False

        drop_target.connect("enter", _on_drag_enter)
        drop_target.connect("leave", _on_drag_leave)
        drop_target.connect("drop", _on_drop)
        row.add_controller(drop_target)

        # Keyboard-accessible Move Up / Move Down buttons
        order_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        order_box.set_valign(Gtk.Align.CENTER)
        order_box.add_css_class("linked")

        up_label = translate("ui.preferences.general.columns.move_up_tooltip", column=title_trans)
        up_btn = icons.create_symbolic_button(icons.MOVE_ROW_UP, tooltip_text=up_label)
        up_btn.set_valign(Gtk.Align.CENTER)
        up_btn.update_property([Gtk.AccessibleProperty.LABEL], [up_label])
        up_btn.set_sensitive(idx > 0)
        up_btn.connect("clicked", lambda _b, i=idx: win._move_column(i, -1))
        order_box.append(up_btn)

        down_label = translate(
            "ui.preferences.general.columns.move_down_tooltip", column=title_trans
        )
        down_btn = icons.create_symbolic_button(icons.MOVE_ROW_DOWN, tooltip_text=down_label)
        down_btn.set_valign(Gtk.Align.CENTER)
        down_btn.update_property([Gtk.AccessibleProperty.LABEL], [down_label])
        down_btn.set_sensitive(idx < total_cols - 1)
        down_btn.connect("clicked", lambda _b, i=idx: win._move_column(i, 1))
        order_box.append(down_btn)
        row.add_suffix(order_box)

        # Visibility native checkbox toggle
        if can_hide:
            chk = Gtk.CheckButton()
            chk.set_valign(Gtk.Align.CENTER)
            chk.set_active(vis_map.get(prop, True))
            toggle_tip = translate(
                "ui.preferences.general.columns.toggle_tooltip", column=title_trans
            )
            chk.set_tooltip_text(toggle_tip)
            chk.update_property([Gtk.AccessibleProperty.LABEL], [toggle_tip])

            def _on_col_toggled(btn, p=prop):
                if "visible_columns" not in config.ui_state:
                    config.ui_state["visible_columns"] = {}
                config.ui_state["visible_columns"][p] = btn.get_active()
                save_ui_state_with_feedback(win)
                parent = win.get_transient_for()
                if parent and hasattr(parent, "set_column_visibility"):
                    parent.set_column_visibility(p, btn.get_active())

            chk.connect("toggled", _on_col_toggled)
            row.add_suffix(chk)
            win.col_switches[prop] = chk
        else:
            chk = Gtk.CheckButton()
            chk.set_valign(Gtk.Align.CENTER)
            chk.set_active(True)
            chk.set_sensitive(False)
            req_tip = translate(
                "ui.preferences.general.columns.required_tooltip", column=title_trans
            )
            chk.set_tooltip_text(req_tip)
            chk.update_property([Gtk.AccessibleProperty.LABEL], [req_tip])
            row.add_suffix(chk)
            win.col_switches[prop] = chk

        win.col_group.add(row)
        win._col_rows.append(row)


def reorder_column_drag(win: Any, src_idx: int, dest_idx: int) -> None:
    """Reorder columns after drag-and-drop and update live view."""
    saved_order = list(config.ui_state.get("columns_order", win._default_col_order))
    for c in win._default_col_order:
        if c not in saved_order:
            saved_order.append(c)

    if 0 <= src_idx < len(saved_order) and 0 <= dest_idx < len(saved_order):
        col = saved_order.pop(src_idx)
        saved_order.insert(dest_idx, col)
        config.ui_state["columns_order"] = saved_order
        save_ui_state_with_feedback(win)
        win._rebuild_columns_list()
        parent = win.get_transient_for()
        if parent and hasattr(parent, "reorder_columns"):
            parent.reorder_columns(saved_order)
