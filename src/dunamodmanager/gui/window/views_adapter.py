from __future__ import annotations

from typing import Any

from gi.repository import Adw, Gio, Graphene, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.gui.menus import build_mod_context_menu
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.views import (
    ModColumnView,
    bind_status_cell,
    bind_text_cell,
    refresh_item_inplace,
    refresh_items_batch,
    setup_status_cell,
    setup_text_cell,
    unbind_status_cell,
    unbind_text_cell,
)


class MainWindowViewsMixin:
    """ColumnView wiring, sorting, cell factories, right-click menu, and status split-buttons."""

    def setup_column_view(self: Any) -> None:
        """Initialize and configure ModColumnView and wire window attributes."""
        if not hasattr(self, "mod_column_view") or self.mod_column_view is None:
            self.mod_column_view = ModColumnView(window=self)
        else:
            self.mod_column_view.setup_column_view(self)

        self.column_view = self.mod_column_view.column_view
        self.list_store = self.mod_column_view.list_store
        self.filter = self.mod_column_view.filter
        self.filter_model = self.mod_column_view.filter_model
        self.sort_model = self.mod_column_view.sort_model
        self.selection_model = self.mod_column_view.selection_model
        self._column_objects = self.mod_column_view.column_objects
        self.col_scroll = self.mod_column_view.col_scroll

    def _on_columns_reordered(
        self: Any, list_model: Any, position: int, removed: int, added: int
    ) -> None:
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view._on_columns_reordered(list_model, position, removed, added)

    def _on_sort_changed(self: Any, sorter: Any, change: Any) -> None:
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view._on_sort_changed(sorter, change)

    def reorder_columns(self: Any, new_order: list[str]) -> None:
        """Reorder columns in the column view based on given column names."""
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view.reorder_columns(new_order)

    def add_text_column(self: Any, title: str, prop: str) -> None:
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view.add_text_column(title, prop)
            self._column_objects[title] = self.mod_column_view.column_objects[title]

    def setup_text_cell(self: Any, factory: Any, list_item: Gtk.ListItem, prop: str) -> None:
        setup_text_cell(factory, list_item, prop, window=self)

    def _on_col_scroll_clicked(self: Any, gesture: Any, n_press: int, x: float, y: float) -> None:
        """Unselect all items when clicking empty space in the mod table."""
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view._on_col_scroll_clicked(gesture, n_press, x, y)

    def on_text_cell_right_clicked(
        self: Any,
        gesture: Any,
        n_press: int,
        x: float,
        y: float,
        list_item: Gtk.ListItem,
    ) -> None:
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view.on_right_click(list_item, coords=(x, y))
            return

        item = list_item.get_item()
        if not item:
            return

        selected_mods = self._get_selected_mods()
        if item not in selected_mods:
            pos = list_item.get_position()
            self.selection_model.select_item(pos, unselect_rest=True)
            selected_mods = [item]

        game_name = config.get_active_game_id()
        cell_widget = list_item.get_child()
        parent_w = getattr(self, "mod_column_view", None)
        parent_widget = (
            parent_w
            if isinstance(parent_w, Gtk.Widget)
            else (self if isinstance(self, Gtk.Widget) else cell_widget)
        )
        if parent_widget is None or not parent_widget.get_mapped():
            return
        translated_coords: tuple[float, float] = (x, y)
        if isinstance(cell_widget, Gtk.Widget) and cell_widget is not parent_widget:
            ok, point = cell_widget.compute_point(parent_widget, Graphene.Point().init(x, y))
            if ok:
                translated_coords = (point.x, point.y)
        fallback_popover = getattr(self, "_fallback_mod_popover", None)
        if fallback_popover is None:
            fallback_popover = Gtk.PopoverMenu.new_from_model_full(
                Gio.Menu.new(), Gtk.PopoverMenuFlags.NESTED
            )
            self._fallback_mod_popover = fallback_popover
        popover = build_mod_context_menu(
            window=self,
            selected_mods=selected_mods,
            active_item=item,
            game_name=game_name,
            coords=translated_coords,
            parent_widget=parent_widget,
            popover=fallback_popover,
        )
        popover.popup()

    def bind_text_cell(self: Any, factory: Any, list_item: Gtk.ListItem, prop: str) -> None:
        bind_text_cell(factory, list_item, prop)

    def unbind_text_cell(self: Any, factory: Any, list_item: Gtk.ListItem, prop: str = "") -> None:
        unbind_text_cell(factory, list_item, prop)

    def _refresh_item_inplace(
        self: Any,
        item: ModItem,
        new_file_name: str | None = None,
        new_status: str | None = None,
        replaced_files: list[str] | None = None,
    ) -> None:
        refresh_item_inplace(
            self,
            item,
            new_file_name=new_file_name,
            new_status=new_status,
            replaced_files=replaced_files,
        )
        self.filter_panel._notify_filter_changed()

    def _refresh_items_batch(
        self: Any,
        items: list[ModItem],
        new_status: str | None = None,
        replaced_files_map: dict[str, list[str]] | None = None,
    ) -> None:
        refresh_items_batch(
            self,
            items,
            new_status=new_status,
            replaced_files_map=replaced_files_map,
        )
        self.filter_panel._notify_filter_changed()

    # ── Status column & cell helpers ──────────────────────────────────────
    def add_status_column(self: Any) -> None:
        """Single status column with fixed width, non-resizable."""
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view.add_status_column()
            self._column_objects["Status"] = self.mod_column_view.column_objects["Status"]

    def setup_status_cell(self: Any, factory: Any, list_item: Gtk.ListItem) -> None:
        """Create a fixed-width wrapper with an Adw.SplitButton."""
        setup_status_cell(factory, list_item, window=self)

    def _create_status_popup(self: Any, menu_btn: Gtk.MenuButton, list_item: Gtk.ListItem) -> None:
        from dunamodmanager.gui.views.status_cell import create_status_popup

        create_status_popup(menu_btn, list_item, window=self)

    def _on_status_split_button_clicked(
        self: Any, split_btn: Adw.SplitButton, list_item: Gtk.ListItem
    ) -> None:
        from dunamodmanager.gui.views.status_cell import on_status_split_button_clicked

        on_status_split_button_clicked(split_btn, list_item, window=self)

    def _build_status_menu_for_btn(
        self: Any,
        split_btn: Adw.SplitButton | Gtk.MenuButton,
        item: ModItem,
        status: str,
    ) -> None:
        from dunamodmanager.gui.views.status_cell import build_status_menu_for_btn

        build_status_menu_for_btn(split_btn, item, status, window=self)

    def bind_status_cell(self: Any, factory: Any, list_item: Gtk.ListItem) -> None:
        bind_status_cell(factory, list_item, window=self)

    def unbind_status_cell(self: Any, factory: Any, list_item: Gtk.ListItem) -> None:
        unbind_status_cell(factory, list_item)

    def _on_status_primary_clicked(self: Any, split_btn: Adw.SplitButton, item: ModItem) -> None:
        from dunamodmanager.gui.views.status_cell import on_status_primary_clicked

        on_status_primary_clicked(split_btn, item, window=self)

    def set_column_visibility(self: Any, prop: str, visible: bool) -> None:
        """Sets the visibility of a column by property name or title."""
        if hasattr(self, "mod_column_view") and self.mod_column_view:
            self.mod_column_view.set_column_visibility(prop, visible)
