"""Game row context menu for Dunamodmanager sidebar."""

import logging
from typing import Any

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.menus.wrapping import (
    COMPACT_MENU_CLASS,
    append_wrapping_menu_item,
    install_wrapping_menu_rows,
)

logger = logging.getLogger(__name__)


def build_game_context_menu(
    window: Any,
    game_id: str,
    coords: tuple[float, float] | None = None,
    parent_widget: Any | None = None,
    *,
    relative_to: Any | None = None,
    favorite_item: Gio.MenuItem | None = None,
    popover: Gtk.PopoverMenu | None = None,
) -> Gtk.PopoverMenu:
    """Build the actions popover shared by game rows and cards.

    A supplied popover remains parented when closed; its owner releases it on teardown.
    """
    menu = Gio.Menu.new()
    gid_variant = GLib.Variant.new_string(game_id)

    # 1. Primary Game Actions Section (Play & Maintenance)
    actions_sec = Gio.Menu.new()
    i_launch = Gio.MenuItem.new(translate("ui.menus.game.launch_game"), "win.launch_game_target")
    i_launch.set_action_and_target_value("win.launch_game_target", gid_variant)
    actions_sec.append_item(i_launch)

    from dunamodmanager.core.plugins.registry import plugin_registry

    plugin = plugin_registry.find_plugin(game_id)
    targets = plugin.get_effective_launch_targets() if plugin else []
    launch_with_menu = Gio.Menu.new()
    if plugin and len(targets) > 1:
        for target in targets:
            append_wrapping_menu_item(
                launch_with_menu,
                target.name,
                "win.launch_game_with_target",
                GLib.Variant("(ss)", (plugin.domain_name or plugin.game_id, target.id)),
            )
    launch_with_index = actions_sec.get_n_items()
    actions_sec.append_submenu(translate("ui.menus.game.launch_with"), launch_with_menu)

    i_update = Gio.MenuItem.new(
        translate("ui.menus.game.check_updates"), "win.check_game_updates_target"
    )
    i_update.set_action_and_target_value("win.check_game_updates_target", gid_variant)
    actions_sec.append_item(i_update)

    i_verify = Gio.MenuItem.new(
        translate("ui.menus.game.verify_deployment"), "win.verify_game_target"
    )
    i_verify.set_action_and_target_value("win.verify_game_target", gid_variant)
    actions_sec.append_item(i_verify)
    menu.append_section(None, actions_sec)

    # 2. Configuration & Profiles Section
    config_sec = Gio.Menu.new()
    i_profiles = Gio.MenuItem.new(translate("ui.menus.game.mod_profiles"), None)
    i_profiles.set_action_and_target_value("win.manage_game_profiles", gid_variant)
    config_sec.append_item(i_profiles)

    i_pref = Gio.MenuItem.new(
        translate("ui.menus.game.game_preferences"), "win.game_preferences_target"
    )
    i_pref.set_action_and_target_value("win.game_preferences_target", gid_variant)
    config_sec.append_item(i_pref)
    if favorite_item is not None:
        config_sec.append_item(favorite_item)

    menu.append_section(None, config_sec)

    # 3. File System Directories Submenu
    dirs_menu = Gio.Menu.new()
    i_browse_game = Gio.MenuItem.new(translate("ui.menus.game.game_dir"), "win.browse_game_dir")
    i_browse_game.set_action_and_target_value("win.browse_game_dir", gid_variant)
    dirs_menu.append_item(i_browse_game)

    i_browse_staging = Gio.MenuItem.new(
        translate("ui.menus.game.staging_dir"), "win.browse_game_staging"
    )
    i_browse_staging.set_action_and_target_value("win.browse_game_staging", gid_variant)
    dirs_menu.append_item(i_browse_staging)

    i_browse_dl = Gio.MenuItem.new(
        translate("ui.menus.game.downloads_dir"), "win.browse_game_downloads"
    )
    i_browse_dl.set_action_and_target_value("win.browse_game_downloads", gid_variant)
    dirs_menu.append_item(i_browse_dl)

    # 4. Diagnostics & External Links Section
    diag_sec = Gio.Menu.new()
    diag_sec.append_submenu(translate("ui.menus.game.open_directories"), dirs_menu)

    i_logs = Gio.MenuItem.new(translate("ui.menus.game.open_game_logs"), "win.open_game_logs")
    i_logs.set_action_and_target_value("win.open_game_logs", gid_variant)
    diag_sec.append_item(i_logs)

    if plugin is not None:
        nexus_domain = plugin.nexus_domain
        thunderstore_community = plugin.thunderstore_community
    else:
        from dunamodmanager.core.game_domain import get_game_domain

        nexus_domain = get_game_domain(game_id) or None
        thunderstore_community = None

    if nexus_domain:
        i_nexus = Gio.MenuItem.new(translate("ui.menus.game.open_on_nexus"), "win.open_game_nexus")
        i_nexus.set_action_and_target_value("win.open_game_nexus", gid_variant)
        diag_sec.append_item(i_nexus)

    if thunderstore_community:
        i_ts = Gio.MenuItem.new(
            translate("ui.menus.game.open_on_thunderstore"), "win.open_game_thunderstore"
        )
        i_ts.set_action_and_target_value("win.open_game_thunderstore", gid_variant)
        diag_sec.append_item(i_ts)
    menu.append_section(None, diag_sec)

    removal_sec = Gio.Menu.new()
    i_delete = Gio.MenuItem.new(translate("ui.game_config.menu.delete_profile"), None)
    i_delete.set_action_and_target_value("win.delete_game_profile_target", gid_variant)
    removal_sec.append_item(i_delete)
    menu.append_section(None, removal_sec)

    owner_managed = popover is not None
    if popover is None:
        popover = Gtk.PopoverMenu.new_from_model(menu)
    else:
        popover.set_menu_model(menu)
    popover.set_has_arrow(False)
    popover.add_css_class(COMPACT_MENU_CLASS)

    if coords:
        rect = Gdk.Rectangle()
        rect.x = int(coords[0])
        rect.y = int(coords[1])
        rect.width = 1
        rect.height = 1
        popover.set_pointing_to(rect)
    elif owner_managed:
        popover.set_pointing_to(None)

    target_parent = parent_widget if parent_widget is not None else relative_to

    if not owner_managed:
        unparent_source_id = [0]
        parent_destroy_hid = [0]

        def _disconnect_parent_destroy() -> None:
            if target_parent is not None and parent_destroy_hid[0]:
                hid = parent_destroy_hid[0]
                parent_destroy_hid[0] = 0
                if target_parent.handler_is_connected(hid):
                    target_parent.disconnect(hid)

        def _cancel_unparent() -> None:
            if unparent_source_id[0]:
                sid = unparent_source_id[0]
                unparent_source_id[0] = 0
                try:
                    GLib.source_remove(sid)
                except Exception as e:
                    logger.debug("Failed removing popover unparent idle source: %s", e)

        def _do_unparent(p: Gtk.PopoverMenu) -> bool:
            unparent_source_id[0] = 0
            _disconnect_parent_destroy()
            try:
                if p.get_parent():
                    p.unparent()
            except Exception as e:
                logger.debug("Failed unparenting popover: %s", e)
            return False

        def _on_closed(p: Gtk.PopoverMenu) -> None:
            _cancel_unparent()
            if p.get_parent():
                unparent_source_id[0] = GLib.idle_add(_do_unparent, p)
            else:
                _disconnect_parent_destroy()

        def _on_popover_destroy(_p: Gtk.PopoverMenu) -> None:
            _cancel_unparent()
            _disconnect_parent_destroy()

        popover.connect("closed", _on_closed)
        popover.connect("destroy", _on_popover_destroy)

        if target_parent is not None:
            popover.set_parent(target_parent)
            parent_destroy_hid[0] = target_parent.connect(
                "destroy",
                lambda _w: (
                    _cancel_unparent(),
                    popover.unparent() if popover.get_parent() else None,
                ),
            )
    elif target_parent is not None and popover.get_parent() is None:
        popover.set_parent(target_parent)

    content = popover.get_child()
    if content is not None:
        content.set_size_request(-1, -1)

    if launch_with_menu.get_n_items():
        install_wrapping_menu_rows(popover)
    else:
        # Include the translated submenu title in the width even for single-target games.
        width = content.measure(Gtk.Orientation.HORIZONTAL, -1)[1] if content else 0
        actions_sec.remove(launch_with_index)
        if content and width > content.measure(Gtk.Orientation.HORIZONTAL, -1)[1]:
            content.set_size_request(width, -1)

    return popover
