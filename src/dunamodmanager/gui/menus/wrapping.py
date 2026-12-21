"""Wrapping rows for dynamic labels in GTK menu models."""

import logging
from collections.abc import Iterator

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.gui.utils.text_overflow import create_wrapping_menu_label

logger = logging.getLogger(__name__)

COMPACT_MENU_CLASS = "compact-action-menu"
_WRAPPING_SLOT_PREFIX = "wrapping:"


def append_wrapping_menu_item(
    menu: Gio.Menu, label: str, action: str, target: GLib.Variant
) -> None:
    """Append a plain action with a custom slot for its wrapping label."""
    item = Gio.MenuItem.new(label, None)
    item.set_action_and_target_value(action, target)
    slot = f"{_WRAPPING_SLOT_PREFIX}{action}:{menu.get_n_items()}"
    item.set_attribute_value("custom", GLib.Variant.new_string(slot))
    menu.append_item(item)


def _menu_sections(model: Gio.MenuModel, *, sliding: bool) -> Iterator[Gio.MenuModel]:
    yield model
    for index in range(model.get_n_items()):
        section = model.get_item_link(index, "section")
        if section is not None:
            yield from _menu_sections(section, sliding=sliding)
        if sliding:
            submenu = model.get_item_link(index, "submenu")
            if submenu is not None:
                yield from _menu_sections(submenu, sliding=True)


def _nested_menus(widget: Gtk.Widget) -> Iterator[Gtk.PopoverMenu]:
    child = widget.get_first_child()
    while child is not None:
        if isinstance(child, Gtk.PopoverMenu):
            yield child
        else:
            yield from _nested_menus(child)
        child = child.get_next_sibling()


def _dismiss_menu(button: Gtk.Button) -> None:
    menu = None
    parent = button.get_parent()
    while parent is not None:
        if isinstance(parent, Gtk.PopoverMenu):
            menu = parent
        parent = parent.get_parent()
    if menu is not None:
        menu.popdown()


def install_wrapping_menu_rows(popover: Gtk.PopoverMenu) -> None:
    """Fill the custom slots in a newly generated popover."""
    model = popover.get_menu_model()
    if model is None:
        return

    nested = bool(popover.get_flags() & Gtk.PopoverMenuFlags.NESTED)
    has_wrapping_rows = False
    for section in _menu_sections(model, sliding=not nested):
        for index in range(section.get_n_items()):
            custom = section.get_item_attribute_value(index, "custom", None)
            if custom is None or not custom.get_string().startswith(_WRAPPING_SLOT_PREFIX):
                continue

            label = section.get_item_attribute_value(index, "label", None)
            action = section.get_item_attribute_value(index, "action", None)
            target = section.get_item_attribute_value(index, "target", None)
            if label is None or action is None or target is None:
                logger.error("Incomplete wrapping menu item %s", custom.get_string())
                continue

            text = create_wrapping_menu_label(label.get_string())
            button = Gtk.Button(
                child=text, has_frame=False, accessible_role=Gtk.AccessibleRole.MENU_ITEM
            )
            button.add_css_class("wrapping-menu-row")
            button.update_property([Gtk.AccessibleProperty.LABEL], [text.get_text()])
            button.set_action_target_value(target)
            button.set_action_name(action.get_string())
            button.connect_after("clicked", _dismiss_menu)
            if popover.add_child(button, custom.get_string()):
                has_wrapping_rows = True
            else:
                logger.error("Missing wrapping menu slot %s", custom.get_string())

    if has_wrapping_rows:
        popover.add_css_class(COMPACT_MENU_CLASS)
        content = popover.get_child()
        if isinstance(content, Gtk.ScrolledWindow):
            # GTK measures wrapping rows at the popup width when horizontal scrolling is off.
            _, vertical_policy = content.get_policy()
            content.set_policy(Gtk.PolicyType.NEVER, vertical_policy)

    if nested:
        # GTK gives each cascading submenu its own popover and custom slots.
        for submenu_popover in _nested_menus(popover):
            install_wrapping_menu_rows(submenu_popover)


def sync_menu_model(target: Gio.Menu, source: Gio.MenuModel) -> None:
    """Replace target's contents in place so owning popovers keep their native surface."""
    target.remove_all()
    for index in range(source.get_n_items()):
        target.append_item(Gio.MenuItem.new_from_model(source, index))


def update_button_menu_model(button: Adw.SplitButton | Gtk.MenuButton, menu: Gio.MenuModel) -> None:
    """Update a menu/split button's menu without destroying its existing popover surface."""
    current = button.get_menu_model()
    if current is menu:
        return
    if isinstance(current, Gio.Menu):
        sync_menu_model(current, menu)
        return
    persistent = Gio.Menu.new()
    sync_menu_model(persistent, menu)
    button.set_menu_model(persistent)


def set_wrapping_menu_model(button: Adw.SplitButton | Gtk.MenuButton, menu: Gio.MenuModel) -> None:
    """Install or update a button's model in place and initialize wrapping action rows."""
    if (
        menu is getattr(button, "_wrapping_menu_source", None)
        and button.get_menu_model() is not None
    ):
        return
    popover = button.get_popover()
    existing_model = button.get_menu_model()
    detached_model: Gio.Menu | None = None
    if (
        isinstance(popover, Gtk.PopoverMenu)
        and isinstance(existing_model, Gio.Menu)
        and existing_model is not menu
        and popover.get_menu_model() is existing_model
    ):
        # Detach the section stack before mutating the shared Gio.Menu so GTK 4.14
        # frees previous custom slot entries without duplicate-ID warnings while
        # keeping the popover parented and preserving its native surface.
        popover.set_menu_model(None)
        detached_model = existing_model
    update_button_menu_model(button, menu)
    button._wrapping_menu_source = menu  # type: ignore[attr-defined]
    popover = button.get_popover()
    if isinstance(popover, Gtk.PopoverMenu):
        if detached_model is not None:
            popover.set_menu_model(detached_model)
        popover.remove_css_class(COMPACT_MENU_CLASS)
        install_wrapping_menu_rows(popover)
