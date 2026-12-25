from __future__ import annotations

import logging
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk  # type: ignore

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.menus.wrapping import (
    append_wrapping_menu_item,
    set_wrapping_menu_model,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.mod_display import MOD_STATUS_CSS_CLASSES, MOD_STATUS_ICONS

logger = logging.getLogger(__name__)

ALIGN_CENTER = Gtk.Align.CENTER
ORIENTATION_HORIZONTAL = Gtk.Orientation.HORIZONTAL
_MAX_STATUS_CELL_POOL: int = 256
_UNBOUND_POOL_POSITION: int = 1_000_000
_A11Y_LABEL_PROPS = [Gtk.AccessibleProperty.LABEL]
_STATUS_LABEL_KEYS: dict[str, str] = {
    ModStatus.DOWNLOADED: "ui.modding_tools.availability.downloaded",
    ModStatus.STAGED: "ui.modding_tools.availability.staged",
    ModStatus.ENABLED: "ui.dependency_graph.legend_enabled",
    ModStatus.DISABLED: "ui.dependency_graph.legend_disabled",
}


def _status_pool_sort_key(widget: Gtk.Widget) -> int:
    pos = getattr(widget, "_last_position", _UNBOUND_POOL_POSITION)
    return pos if isinstance(pos, int) and pos >= 0 else _UNBOUND_POOL_POSITION


def get_next_status(status: str, is_tool: bool = False, is_isolated: bool = False) -> str:
    """Return the next status in the state machine."""
    if is_tool and is_isolated:
        if status in (ModStatus.ACTIVE_TOOL, ModStatus.ENABLED, ModStatus.STAGED):
            return ModStatus.DOWNLOADED
        return ModStatus.ACTIVE_TOOL

    if is_tool:
        machine: dict[str, str] = {
            ModStatus.DOWNLOADED: ModStatus.DISABLED,
            ModStatus.DISABLED: ModStatus.ACTIVE_TOOL,
            ModStatus.STAGED: ModStatus.ACTIVE_TOOL,
            ModStatus.ACTIVE_TOOL: ModStatus.DISABLED,
            ModStatus.ENABLED: ModStatus.DISABLED,
        }
        return machine.get(status, ModStatus.DISABLED)

    machine: dict[str, str] = {
        ModStatus.DOWNLOADED: ModStatus.DISABLED,
        ModStatus.DISABLED: ModStatus.ENABLED,
        ModStatus.STAGED: ModStatus.ENABLED,
        ModStatus.ENABLED: ModStatus.DISABLED,
        ModStatus.ACTIVE_TOOL: ModStatus.DISABLED,
    }
    return machine.get(
        status, ModStatus.DISABLED if status == ModStatus.DOWNLOADED else ModStatus.ENABLED
    )


def apply_status_css(
    btn: Gtk.Widget, status: str, needs_repair: bool = False, has_conflict: bool = False
) -> None:
    """Apply the correct CSS class to a status button."""
    target_cls = (
        "mod-status-warning"
        if (needs_repair or has_conflict)
        else MOD_STATUS_CSS_CLASSES.get(status, "mod-status-downloaded")
    )
    prev_cls = getattr(btn, "_active_status_class", None)
    if prev_cls == target_cls:
        return

    if prev_cls:
        btn.remove_css_class(prev_cls)
    else:
        for cls in (
            "mod-status-downloaded",
            "mod-status-staged",
            "mod-status-enabled",
            "mod-status-active-tool",
            "mod-status-disabled",
            "mod-status-warning",
            "suggested-action",
        ):
            btn.remove_css_class(cls)

    btn.add_css_class(target_cls)
    btn._active_status_class = target_cls


def build_status_menu(
    item: ModItem,
    status: str,
    *,
    is_viewing_inactive: bool = False,
) -> Gio.Menu:
    """Construct or reuse the Gio.Menu for status actions."""
    is_tool = getattr(item, "is_tool", False) or status == ModStatus.ACTIVE_TOOL
    is_isolated = getattr(item, "is_isolated_tool", False)
    menu_key = (
        status,
        item.active_file_name,
        len(item.files),
        item.needs_repair,
        is_tool,
        is_isolated,
        is_viewing_inactive,
    )
    if getattr(item, "_status_menu_key", None) == menu_key:
        return item._status_menu

    mod_uid_variant = GLib.Variant.new_string(item.group_id)
    menu = Gio.Menu.new()

    status_section = Gio.Menu.new()
    if item.needs_repair:
        i_repair = Gio.MenuItem.new(translate("ui.library.status.repair"), "win.repair_mod")
        i_repair.set_action_and_target_value("win.repair_mod", mod_uid_variant)
        status_section.append_item(i_repair)

        i_ignore = Gio.MenuItem.new(translate("ui.library.status.ignore"), "win.ignore_repair_mod")
        i_ignore.set_action_and_target_value("win.ignore_repair_mod", mod_uid_variant)
        status_section.append_item(i_ignore)

        i_disable = Gio.MenuItem.new(translate("ui.library.status.disable"), "win.disable_mod")
        i_disable.set_action_and_target_value("win.disable_mod", mod_uid_variant)
        status_section.append_item(i_disable)

        i_unstage = Gio.MenuItem.new(translate("ui.library.status.unstage"), "win.unstage_mod")
        i_unstage.set_action_and_target_value("win.unstage_mod", mod_uid_variant)
        status_section.append_item(i_unstage)
    elif is_tool and is_isolated:
        # Isolated tool: 2 states (Downloaded <-> Enabled/Active)
        if status == ModStatus.DOWNLOADED:
            i = Gio.MenuItem.new(translate("ui.library.status.activate_tool"), "win.stage_mod")
            i.set_action_and_target_value("win.stage_mod", mod_uid_variant)
            status_section.append_item(i)
        else:
            i = Gio.MenuItem.new(translate("ui.library.status.disable"), "win.disable_mod")
            i.set_action_and_target_value("win.disable_mod", mod_uid_variant)
            status_section.append_item(i)
            i_unstage = Gio.MenuItem.new(translate("ui.library.status.unstage"), "win.unstage_mod")
            i_unstage.set_action_and_target_value("win.unstage_mod", mod_uid_variant)
            status_section.append_item(i_unstage)
    else:
        # Standard mod or game directory tool (3 states)
        # Staging options
        if status == ModStatus.DOWNLOADED:
            i = Gio.MenuItem.new(translate("ui.library.status.stage"), "win.stage_mod")
            i.set_action_and_target_value("win.stage_mod", mod_uid_variant)
            status_section.append_item(i)
        else:
            # If Staged, Enabled, Disabled, or Active Tool, it can be Unstaged
            i = Gio.MenuItem.new(translate("ui.library.status.unstage"), "win.unstage_mod")
            i.set_action_and_target_value("win.unstage_mod", mod_uid_variant)
            status_section.append_item(i)

        # Enable/Disable options
        if status in (ModStatus.DOWNLOADED, ModStatus.STAGED, ModStatus.DISABLED):
            label = (
                translate("ui.library.status.activate_tool")
                if is_tool
                else translate("ui.library.status.enable")
            )
            i = Gio.MenuItem.new(label, "win.enable_mod")
            i.set_action_and_target_value("win.enable_mod", mod_uid_variant)
            status_section.append_item(i)
        if status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
            i = Gio.MenuItem.new(translate("ui.library.status.disable"), "win.disable_mod")
            i.set_action_and_target_value("win.disable_mod", mod_uid_variant)
            status_section.append_item(i)

    if status_section.get_n_items() > 0:
        menu.append_section(None, status_section)

    if getattr(item, "has_conflict", False):
        conflict_section = Gio.Menu.new()
        i_conf = Gio.MenuItem.new(
            translate("ui.library.status.resolve_conflict"), "win.open_deployment_health"
        )
        i_conf.set_action_and_target_value("win.open_deployment_health", mod_uid_variant)
        conflict_section.append_item(i_conf)
        menu.append_section(None, conflict_section)

    other_section = Gio.Menu.new()
    # Multi-file version picker in dropdown (disabled when viewing an inactive profile)
    if len(item.files) > 1 and not is_viewing_inactive:
        version_menu = Gio.Menu.new()
        for f in item.files:
            f_name = f.get("file_name")
            f_version = f.get("local_version", "Unknown")
            f_status = f.get("status", "Unknown")
            ver_label = f"{f_version} ({f_status})"
            if f_name == item.active_file_name:
                ver_label = "✓ " + ver_label
            variant = GLib.Variant.new_tuple(
                GLib.Variant.new_string(item.group_id),
                GLib.Variant.new_string(f_name),
            )
            append_wrapping_menu_item(version_menu, ver_label, "win.set_active_version", variant)
        other_section.append_submenu(translate("ui.library.status.change_version"), version_menu)

    if other_section.get_n_items() > 0:
        menu.append_section(None, other_section)

    item._status_menu = menu
    item._status_menu_key = menu_key
    return menu


def build_status_menu_for_btn(
    split_btn: Adw.SplitButton | Gtk.MenuButton,
    item: ModItem,
    status: str,
    window: Any = None,
) -> None:
    """Construct or reuse the Gio.Menu for status actions and install it on split_btn."""
    is_viewing_inactive = bool(window and getattr(window, "is_viewing_inactive_profile", False))
    set_wrapping_menu_model(
        split_btn,
        build_status_menu(item, status, is_viewing_inactive=is_viewing_inactive),
    )


_build_status_menu_for_btn = build_status_menu_for_btn


def create_status_popup(
    menu_btn: Gtk.MenuButton,
    list_item: Gtk.ListItem | None = None,
    window: Any = None,
) -> None:
    """Lazy popup constructor callback for the status split button menu."""
    li = list_item
    win = window
    if li is None or win is None:
        p = menu_btn.get_parent()
        while p:
            if li is None:
                li = getattr(p, "_list_item", None)
            if win is None:
                win = getattr(p, "_window", None)
            if li is not None and win is not None:
                break
            p = p.get_parent()
    if not li:
        return
    item = li.get_item()
    if not isinstance(item, ModItem):
        return
    status = item.active_status or ModStatus.DOWNLOADED
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

    mod_view = menu_btn.get_ancestor(ModColumnView)
    if isinstance(mod_view, ModColumnView):
        mod_view.open_status_menu(menu_btn, item, status)
        return
    build_status_menu_for_btn(menu_btn, item, status, window=win)


_create_status_popup = create_status_popup


def on_status_primary_clicked(
    split_btn: Adw.SplitButton,
    item: ModItem,
    window: Any = None,
) -> None:
    """Advance the status state machine when primary button is clicked."""
    win = window
    if win is None:
        root = split_btn.get_root()
        if root:
            win = root

    if getattr(item, "has_conflict", False):
        if win and hasattr(win, "open_deployment_health"):
            win.open_deployment_health(mod_uid=item.mod_uid)
            return

    if item.needs_repair:
        if win and hasattr(win, "on_repair_mod"):
            win.on_repair_mod(None, GLib.Variant.new_string(item.group_id))
        return

    if win and getattr(win, "is_viewing_inactive_profile", False):
        if hasattr(win, "toggle_draft_mod_status"):
            win.toggle_draft_mod_status(item)
            return

    status = (
        item.active_status
        if item.active_status not in ("Unknown", "", None)
        else (item.status or ModStatus.DOWNLOADED)
    )
    mod_uid_variant = GLib.Variant.new_string(item.group_id)

    if status == ModStatus.DOWNLOADED:
        action_name = "win.stage_mod"
    else:
        is_tool = getattr(item, "is_tool", False) or status == ModStatus.ACTIVE_TOOL
        is_isolated = getattr(item, "is_isolated_tool", False)
        next_status = get_next_status(status, is_tool=is_tool, is_isolated=is_isolated)
        action_map: dict[str, str] = {
            ModStatus.ENABLED: "win.enable_mod",
            ModStatus.ACTIVE_TOOL: "win.enable_mod",
            ModStatus.DISABLED: "win.disable_mod",
            ModStatus.DOWNLOADED: "win.unstage_mod",
        }
        action_name = action_map.get(next_status)

    if action_name and win and hasattr(win, "lookup_action"):
        action = win.lookup_action(action_name.removeprefix("win."))
        if action:
            action.activate(mod_uid_variant)


_on_status_primary_clicked = on_status_primary_clicked


def on_status_split_button_clicked(
    split_btn: Adw.SplitButton,
    list_item: Gtk.ListItem | None = None,
    window: Any = None,
) -> None:
    li = list_item
    if li is None:
        p = split_btn.get_parent()
        while p:
            li = getattr(p, "_list_item", None)
            if li:
                break
            p = p.get_parent()
    if not li:
        return
    item = li.get_item()
    if isinstance(item, ModItem):
        on_status_primary_clicked(split_btn, item, window=window)


_on_status_split_button_clicked = on_status_split_button_clicked


def _on_split_btn_clicked(split_btn: Adw.SplitButton) -> None:
    """Module-level clicked handler reading window reference from the recycled widget."""
    win = getattr(split_btn, "_window", None)
    if win is None:
        parent = split_btn.get_parent()
        if parent is not None:
            win = getattr(parent, "_window", None)
    on_status_split_button_clicked(split_btn, window=win)


def _on_status_popup_create(menu_btn: Gtk.MenuButton, _user_data: Any = None) -> None:
    """Module-level popup callback avoiding per-cell closure allocations."""
    create_status_popup(menu_btn)


def _create_status_icon(icon_name: str) -> Gtk.Image:
    """Keep the image footprint fixed when status changes."""
    icon = icons.create_symbolic_icon(icon_name)
    icon.set_pixel_size(16)
    return icon


def _get_status_tooltip_text(item: Any) -> str:
    """Resolve status cell tooltip text lazily for the bound item."""
    has_conflict = getattr(item, "_has_conflict", getattr(item, "has_conflict", False))
    needs_repair = getattr(item, "_needs_repair", getattr(item, "needs_repair", False))
    if has_conflict:
        return (
            getattr(item, "_conflict_tooltip", None)
            or getattr(item, "conflict_tooltip", "")
            or translate(
                "ui.library.status.conflict_detected_tooltip",
                competing_mod=translate("ui.common.another_mod", default="another mod"),
            )
        )
    if needs_repair:
        return translate("ui.library.status.needs_repair_tooltip")
    status = (
        getattr(item, "_active_status", None)
        or getattr(item, "active_status", "")
        or ModStatus.DOWNLOADED
    )
    if status in _STATUS_LABEL_KEYS:
        return translate(_STATUS_LABEL_KEYS[status])
    return str(status)


def _on_status_cell_query_tooltip(
    split_btn: Adw.SplitButton,
    _x: int,
    _y: int,
    _keyboard_mode: bool,
    tooltip: Gtk.Tooltip,
) -> bool:
    """Populate status cell tooltip lazily on hover for the currently bound item."""
    parent = split_btn.get_parent()
    list_item = getattr(parent, "_list_item", None) if parent is not None else None
    if list_item is None:
        return False
    item = list_item.get_item()
    if item is None:
        return False
    tip = _get_status_tooltip_text(item)
    if not tip:
        return False
    tooltip.set_text(tip)
    return True


def _build_status_cell_widget(window: Any = None) -> Gtk.Box:
    """Construct a reusable wrapper box containing an Adw.SplitButton."""
    wrapper = Gtk.Box(orientation=ORIENTATION_HORIZONTAL)
    wrapper.add_css_class("status-cell-box")
    wrapper.set_valign(ALIGN_CENTER)
    wrapper.set_halign(ALIGN_CENTER)
    wrapper.set_size_request(80, 38)

    split_btn = Adw.SplitButton()
    split_btn.set_valign(ALIGN_CENTER)
    icon_widget = _create_status_icon(icons.DOWNLOADED)
    split_btn.set_child(icon_widget)
    split_btn.add_css_class("mod-status-downloaded")
    split_btn._active_status_class = "mod-status-downloaded"  # type: ignore[attr-defined]
    split_btn._cur_status = ModStatus.DOWNLOADED  # type: ignore[attr-defined]
    split_btn._cur_repair = False  # type: ignore[attr-defined]
    split_btn._cur_conflict = False  # type: ignore[attr-defined]
    split_btn._has_eager_tooltip = False  # type: ignore[attr-defined]
    split_btn._current_tip = None  # type: ignore[attr-defined]
    split_btn.set_has_tooltip(True)
    split_btn.connect("query-tooltip", _on_status_cell_query_tooltip)
    split_btn.update_property(
        _A11Y_LABEL_PROPS, [translate("ui.modding_tools.availability.downloaded")]
    )
    if window is not None:
        wrapper._window = window  # type: ignore[attr-defined]
        split_btn._window = window  # type: ignore[attr-defined]

    split_btn.connect("clicked", _on_split_btn_clicked)

    # Attach lazy popup creator to the internal MenuButton of Adw.SplitButton
    c = split_btn.get_first_child()
    while c:
        if isinstance(c, Gtk.MenuButton):
            c.set_create_popup_func(_on_status_popup_create, None)
            break
        c = c.get_next_sibling()

    wrapper.append(split_btn)
    return wrapper


def teardown_status_cell(factory: Any, list_item: Gtk.ListItem) -> None:
    """Recycle status cell widget into freelist pool on item teardown."""
    child = list_item.get_child()
    if child:
        child._list_item = None  # type: ignore[attr-defined]
        child._window = None  # type: ignore[attr-defined]
        split_btn = child.get_first_child()
        if split_btn is not None:
            split_btn._window = None  # type: ignore[attr-defined]
        root = child.get_root()
        if isinstance(root, Gtk.Window):
            focus = root.get_focus()
            if focus is not None and (focus is child or focus.is_ancestor(child)):
                root.set_focus(None)
        list_item.set_child(None)
        pool = getattr(factory, "_status_cell_pool", None)
        if pool is not None and len(pool) < _MAX_STATUS_CELL_POOL:
            pool.append(child)
            factory._status_pool_dirty = True


def setup_status_cell(
    factory: Any,
    list_item: Gtk.ListItem,
    window: Any = None,
) -> None:
    """Create a fixed-width wrapper with an Adw.SplitButton."""
    pool = getattr(factory, "_status_cell_pool", None)
    if pool is None:
        pool = []
        factory._status_cell_pool = pool
    if pool:
        if getattr(factory, "_status_pool_dirty", False):
            if len(pool) > 1:
                pool.sort(key=_status_pool_sort_key, reverse=True)
            factory._status_pool_dirty = False
        wrapper = pool.pop()
        if window is not None:
            wrapper._window = window  # type: ignore[attr-defined]
            split_btn = wrapper.get_first_child()
            if split_btn is not None:
                split_btn._window = window  # type: ignore[attr-defined]
    else:
        wrapper = _build_status_cell_widget(window=window)

    wrapper._list_item = list_item  # type: ignore[attr-defined]
    list_item.set_child(wrapper)


def _update_status_cell(split_btn: Adw.SplitButton, item: Any) -> None:
    """Update status icon, accessibility label, tooltip state, and CSS class."""
    status = (
        getattr(item, "_active_status", None)
        or getattr(item, "active_status", "")
        or ModStatus.DOWNLOADED
    )
    has_conflict = bool(getattr(item, "_has_conflict", getattr(item, "has_conflict", False)))
    needs_repair = bool(getattr(item, "_needs_repair", getattr(item, "needs_repair", False)))
    prev_status = getattr(split_btn, "_cur_status", None)
    state_same = (
        prev_status is not None
        and prev_status == status
        and getattr(split_btn, "_cur_repair", False) == needs_repair
        and getattr(split_btn, "_cur_conflict", False) == has_conflict
    )

    if state_same and not has_conflict:
        return

    if has_conflict:
        icon_name = icons.CLASH
    elif needs_repair:
        icon_name = icons.NEEDS_REPAIR
    else:
        icon_name = MOD_STATUS_ICONS.get(status, icons.STAGED)

    btn_child = split_btn.get_child()
    if isinstance(btn_child, Gtk.Image):
        if btn_child.get_icon_name() != icon_name:
            btn_child.set_from_icon_name(icon_name)
    else:
        icon_widget = _create_status_icon(icon_name)
        split_btn.set_child(icon_widget)

    if has_conflict:
        tooltip = _get_status_tooltip_text(item)
        if getattr(split_btn, "_current_tip", None) != tooltip:
            split_btn.set_tooltip_text(tooltip)
            split_btn.update_property(_A11Y_LABEL_PROPS, [tooltip])
            split_btn._current_tip = tooltip  # type: ignore[attr-defined]
        split_btn._has_eager_tooltip = True  # type: ignore[attr-defined]
    elif getattr(split_btn, "_has_eager_tooltip", False):
        split_btn.set_tooltip_text(None)
        split_btn.set_has_tooltip(True)
        split_btn._has_eager_tooltip = False  # type: ignore[attr-defined]
        split_btn._current_tip = None  # type: ignore[attr-defined]

    if not state_same:
        apply_status_css(split_btn, status, needs_repair, has_conflict)
        split_btn._cur_status = status  # type: ignore[attr-defined]
        split_btn._cur_repair = needs_repair  # type: ignore[attr-defined]
        split_btn._cur_conflict = has_conflict  # type: ignore[attr-defined]
        if not has_conflict:
            split_btn.update_property(_A11Y_LABEL_PROPS, [_get_status_tooltip_text(item)])


def _on_item_status_notify(item: Any, _pspec: Any, list_item: Gtk.ListItem) -> None:
    """Module-level notify handler avoiding per-bind closure allocations."""
    if list_item.get_item() is not item:
        return
    wrapper = list_item.get_child()
    if not wrapper:
        return
    split_btn = wrapper.get_first_child()
    if isinstance(split_btn, Adw.SplitButton):
        _update_status_cell(split_btn, item)


def bind_status_cell(
    factory: Any,
    list_item: Gtk.ListItem,
    window: Any = None,
) -> None:
    """Bind ModItem data and signals to status cell button."""
    wrapper = list_item.get_child()
    item = list_item.get_item()

    if not item or not wrapper:
        return

    wrapper._list_item = list_item  # type: ignore[attr-defined]
    wrapper._last_position = list_item.get_position()  # type: ignore[attr-defined]

    split_btn = wrapper.get_first_child()
    if not split_btn or not isinstance(split_btn, Adw.SplitButton):
        return

    if window is not None:
        wrapper._window = window  # type: ignore[attr-defined]
        split_btn._window = window  # type: ignore[attr-defined]

    _update_status_cell(split_btn, item)

    bound_item = getattr(list_item, "_bound_status_item", None)
    if bound_item is item:
        return
    if bound_item is not None:
        unbind_status_cell(factory, list_item)

    handler_id = item.connect("notify::active-status", _on_item_status_notify, list_item)
    list_item._status_handler_id = handler_id
    list_item._bound_status_item = item


def unbind_status_cell(factory: Any, list_item: Gtk.ListItem) -> None:
    """Disconnect ModItem signals from status cell."""
    handler_id = getattr(list_item, "_status_handler_id", None)
    bound_item = getattr(list_item, "_bound_status_item", None)
    if bound_item and handler_id:
        try:
            if not hasattr(bound_item, "handler_is_connected") or bound_item.handler_is_connected(
                handler_id
            ):
                bound_item.disconnect(handler_id)
        except Exception as e:
            logger.debug("Failed to disconnect status cell signals: %s", e)
    list_item._status_handler_id = None
    list_item._bound_status_item = None
