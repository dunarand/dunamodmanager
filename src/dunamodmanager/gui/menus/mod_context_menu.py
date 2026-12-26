"""Mod item context menu for Dunamodmanager mod table."""

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.gui.menus.versions import version_menu
from dunamodmanager.gui.menus.wrapping import (
    COMPACT_MENU_CLASS,
    append_wrapping_menu_item,
    install_wrapping_menu_rows,
)
from dunamodmanager.gui.utils.mod_action_eligibility import state_actions_for_mod

logger = logging.getLogger(__name__)


def _build_state_section(
    selected_mods: list[Any],
    is_single: bool,
    item: Any,
    group_id: str,
    mod_uid_variant: GLib.Variant,
    is_viewing_inactive: bool = False,
) -> Gio.Menu:
    """Build the state actions section (stage, enable, disable, version change)."""
    state_section = Gio.Menu.new()
    available = set().union(
        *(state_actions_for_mod(mod, is_viewing_inactive) for mod in selected_mods)
    )
    labels = (
        (
            "enable",
            translate("ui.menus.mod.enable") if is_single else translate("ui.menus.mod.enable_all"),
        ),
        (
            "disable",
            translate("ui.menus.mod.disable")
            if is_single
            else translate("ui.menus.mod.disable_all"),
        ),
        (
            "stage",
            translate("ui.menus.mod.stage") if is_single else translate("ui.menus.mod.stage_all"),
        ),
        (
            "unstage",
            translate("ui.menus.mod.unstage")
            if is_single
            else translate("ui.menus.mod.unstage_all"),
        ),
    )
    for action, label in labels:
        if action not in available:
            continue
        menu_item = Gio.MenuItem.new(label, None)
        menu_item.set_action_and_target_value(f"win.{action}_mod", mod_uid_variant)
        state_section.append_item(menu_item)

    if is_single and not is_viewing_inactive:
        files = getattr(item, "files", None) or []
        if files and getattr(item, "is_offsite", False) is True:
            sources = Gio.Menu.new()
            for folder, label in (
                (False, translate("ui.navigation.header.add_mod_archive")),
                (True, translate("ui.navigation.header.add_mod_folder")),
            ):
                source = Gio.MenuItem.new(label, None)
                source.set_action_and_target_value(
                    "win.add_local_version", GLib.Variant("(sb)", (group_id, folder))
                )
                sources.append_item(source)
            state_section.append_submenu(translate("ui.menus.mod.add_version"), sources)
        if len(files) > 1:
            state_section.append_submenu(
                translate("ui.menus.mod.change_version"),
                version_menu(files, group_id, getattr(item, "active_file_name", "")),
            )
    return state_section


def _build_files_section(
    is_single: bool, item: Any, single_mod_uid_variant: GLib.Variant
) -> Gio.Menu | None:
    """Build local file exploration actions for a single mod."""
    if not is_single:
        return None

    files_section = Gio.Menu.new()

    i_dl = Gio.MenuItem.new(translate("ui.menus.mod.show_in_downloads"), "win.show_dl")
    i_dl.set_action_and_target_value("win.show_dl", single_mod_uid_variant)
    files_section.append_item(i_dl)

    status = getattr(item, "active_status", None) or ModStatus.DOWNLOADED
    if status in (
        ModStatus.STAGED,
        ModStatus.ENABLED,
        ModStatus.DISABLED,
        ModStatus.ACTIVE_TOOL,
    ):
        i_browse = Gio.MenuItem.new(translate("ui.menus.mod.browse_staged"), "win.browse_staged")
        i_browse.set_action_and_target_value("win.browse_staged", single_mod_uid_variant)
        files_section.append_item(i_browse)

    return files_section


def _build_maintenance_section(
    selected_mods: list[Any],
    is_single: bool,
    item: Any,
    mod_uid_variant: GLib.Variant,
) -> Gio.Menu:
    """Build integrity, repair, and update preference actions."""
    maint_section = Gio.Menu.new()
    i_integrity = Gio.MenuItem.new(
        translate("ui.menus.mod.check_integrity"), "win.check_integrity_mod"
    )
    i_integrity.set_action_and_target_value("win.check_integrity_mod", mod_uid_variant)
    maint_section.append_item(i_integrity)

    if is_single:
        is_ign = bool(getattr(item, "update_ignored", False))
        ign_upd_label = (
            translate("ui.menus.mod.unignore_updates")
            if is_ign
            else translate("ui.menus.mod.ignore_updates_for_mod")
        )
        i_ign_upd = Gio.MenuItem.new(ign_upd_label, "win.toggle_ignore_updates_mod")
        i_ign_upd.set_action_and_target_value("win.toggle_ignore_updates_mod", mod_uid_variant)
        maint_section.append_item(i_ign_upd)
    else:
        any_unign = any(not getattr(m, "update_ignored", False) for m in selected_mods)
        ign_upd_label = (
            translate("ui.menus.mod.ignore_updates")
            if any_unign
            else translate("ui.menus.mod.unignore_updates")
        )
        i_ign_upd = Gio.MenuItem.new(ign_upd_label, "win.toggle_ignore_updates_mod")
        i_ign_upd.set_action_and_target_value("win.toggle_ignore_updates_mod", mod_uid_variant)
        maint_section.append_item(i_ign_upd)

    any_needs_rep = any(getattr(m, "needs_repair", False) for m in selected_mods)
    if any_needs_rep:
        rep_label = (
            translate("ui.menus.mod.repair_mod")
            if is_single
            else translate("ui.menus.mod.repair_mods")
        )
        i_rep = Gio.MenuItem.new(rep_label, "win.repair_mod")
        i_rep.set_action_and_target_value("win.repair_mod", mod_uid_variant)
        maint_section.append_item(i_rep)

        ign_label = (
            translate("ui.menus.mod.ignore_repair")
            if is_single
            else translate("ui.menus.mod.ignore_repairs")
        )
        i_ign = Gio.MenuItem.new(ign_label, "win.ignore_repair_mod")
        i_ign.set_action_and_target_value("win.ignore_repair_mod", mod_uid_variant)
        maint_section.append_item(i_ign)

    return maint_section


def _build_update_section(
    selected_mods: list[Any], is_single: bool, mod_uid_variant: GLib.Variant
) -> Gio.Menu:
    update_section = Gio.Menu.new()
    any_outdated = any(
        getattr(m, "is_outdated", False) and getattr(m, "update_file_id", None)
        for m in selected_mods
    )
    if any_outdated:
        upd_label = (
            translate("ui.menus.mod.update_mod")
            if is_single
            else translate("ui.menus.mod.update_mods")
        )
        i_update_mod = Gio.MenuItem.new(upd_label, "win.update_mod")
        i_update_mod.set_action_and_target_value("win.update_mod", mod_uid_variant)
        update_section.append_item(i_update_mod)

    if any(not getattr(m, "is_offsite", False) for m in selected_mods):
        i_update = Gio.MenuItem.new(
            translate("ui.menus.mod.check_for_updates"), "win.check_update_mod"
        )
        i_update.set_action_and_target_value("win.check_update_mod", mod_uid_variant)
        update_section.append_item(i_update)
    return update_section


def _build_tags_menu(
    selected_mods: list[Any], is_single: bool, mod_uid_variant: GLib.Variant
) -> Gio.Menu:
    tags_menu = Gio.Menu.new()
    if is_single:
        i_tags = Gio.MenuItem.new(translate("ui.menus.mod.manage_tags"), "win.manage_tags_mod")
        i_tags.set_action_and_target_value("win.manage_tags_mod", mod_uid_variant)
        tags_menu.append_item(i_tags)
    else:
        i_add_tags = Gio.MenuItem.new(translate("ui.menus.mod.add_tags"), "win.batch_add_tags_mod")
        i_add_tags.set_action_and_target_value("win.batch_add_tags_mod", mod_uid_variant)
        tags_menu.append_item(i_add_tags)

        union_tags: set[str] = set()
        for m in selected_mods:
            for t in getattr(m, "user_tags", None) or []:
                if isinstance(t, dict) and "name" in t:
                    union_tags.add(str(t["name"]))
                elif isinstance(t, str):
                    union_tags.add(t)

        if union_tags:
            for tag in sorted(union_tags):
                append_wrapping_menu_item(
                    tags_menu,
                    translate("ui.menus.mod.remove_tag", tag=tag),
                    "win.batch_remove_tags_mod",
                    GLib.Variant.new_string(tag),
                )

    return tags_menu


def _build_dependencies_section(
    selected_mods: list[Any],
    is_single: bool,
    item: Any,
    mod_uid_variant: GLib.Variant,
    single_mod_uid_variant: GLib.Variant,
) -> Gio.Menu:
    """Build the dependencies and requirements section."""
    dep_section = Gio.Menu.new()
    if is_single:
        i_edit_dep = Gio.MenuItem.new(
            translate("ui.menus.mod.manage_requirements"), "win.edit_dependencies_mod"
        )
        i_edit_dep.set_action_and_target_value("win.edit_dependencies_mod", single_mod_uid_variant)
        dep_section.append_item(i_edit_dep)

        i_graph = Gio.MenuItem.new(
            translate("ui.menus.mod.view_in_dependency_graph"), "win.view_dependency_graph"
        )
        i_graph.set_action_and_target_value("win.view_dependency_graph", single_mod_uid_variant)
        dep_section.append_item(i_graph)

        i_show_deps = Gio.MenuItem.new(
            translate("ui.menus.mod.show_dependents"), "win.show_dependents_mod"
        )
        i_show_deps.set_action_and_target_value("win.show_dependents_mod", single_mod_uid_variant)
        dep_section.append_item(i_show_deps)

        has_synced = getattr(item, "has_requirements_synced", None)
        if has_synced is None:
            if getattr(item, "cached_requirements", None) is not None:
                has_synced = bool(item.cached_requirements[0] or item.cached_requirements[1])
            else:
                has_synced = False

        if not has_synced and (
            getattr(item, "is_nexus", False) or getattr(item, "is_thunderstore", False)
        ):
            i_fetch_req = Gio.MenuItem.new(
                translate("ui.menus.mod.fetch_requirements"), "win.fetch_requirements_mod"
            )
            i_fetch_req.set_action_and_target_value(
                "win.fetch_requirements_mod", single_mod_uid_variant
            )
            dep_section.append_item(i_fetch_req)
        elif has_synced:
            i_remove_req = Gio.MenuItem.new(
                translate("ui.menus.mod.remove_requirements_records"), "win.remove_requirements_mod"
            )
            i_remove_req.set_action_and_target_value(
                "win.remove_requirements_mod", single_mod_uid_variant
            )
            dep_section.append_item(i_remove_req)
    else:
        i_batch_assign = Gio.MenuItem.new(
            translate("ui.menus.mod.assign_requirements"), "win.batch_assign_requirements"
        )
        i_batch_assign.set_action_and_target_value("win.batch_assign_requirements", mod_uid_variant)
        dep_section.append_item(i_batch_assign)

        # Unknown cached state remains available; handlers resolve eligibility before execution.
        i_fetch_req = Gio.MenuItem.new(
            translate("ui.menus.mod.fetch_requirements"),
            "win.fetch_requirements_mod",
        )
        i_fetch_req.set_action_and_target_value("win.fetch_requirements_mod", mod_uid_variant)
        if any(
            (getattr(mod, "is_nexus", False) or getattr(mod, "is_thunderstore", False))
            and getattr(mod, "has_requirements_synced", None) is not True
            for mod in selected_mods
        ):
            dep_section.append_item(i_fetch_req)

        i_remove_req = Gio.MenuItem.new(
            translate("ui.menus.mod.remove_requirements_records"),
            "win.remove_requirements_mod",
        )
        i_remove_req.set_action_and_target_value("win.remove_requirements_mod", mod_uid_variant)
        if any(getattr(mod, "has_requirements_synced", None) is not False for mod in selected_mods):
            dep_section.append_item(i_remove_req)

    return dep_section


def _build_links_menu(
    selected_mods: list[Any],
    is_single: bool,
    item: Any,
    mod_uid_variant: GLib.Variant,
    single_mod_uid_variant: GLib.Variant,
) -> Gio.Menu:
    """Build provider links and community actions."""
    bottom_section = Gio.Menu.new()
    is_offsite = bool(getattr(item, "is_offsite", False))
    is_github = bool(getattr(item, "is_github", False))
    is_thunderstore = bool(getattr(item, "is_thunderstore", False))
    has_nexus = any(bool(getattr(mod, "is_nexus", False)) for mod in selected_mods)

    if is_single and is_github:
        i_gh_page = Gio.MenuItem.new(translate("ui.menus.mod.open_on_github"), "win.open_mod_page")
        i_gh_page.set_action_and_target_value("win.open_mod_page", single_mod_uid_variant)
        bottom_section.append_item(i_gh_page)
    elif is_single and is_thunderstore:
        i_ts_page = Gio.MenuItem.new(
            translate("ui.menus.mod.open_on_thunderstore"), "win.open_mod_page"
        )
        i_ts_page.set_action_and_target_value("win.open_mod_page", single_mod_uid_variant)
        bottom_section.append_item(i_ts_page)

        i_ts_author = Gio.MenuItem.new(
            translate("ui.menus.mod.author_on_thunderstore"), "win.open_author_page"
        )
        i_ts_author.set_action_and_target_value("win.open_author_page", single_mod_uid_variant)
        bottom_section.append_item(i_ts_author)
    elif is_single and is_offsite:
        url = (getattr(item, "url", None) or "").strip()
        if url:
            i_mod_page = Gio.MenuItem.new(
                translate("ui.menus.mod.open_mod_page"), "win.open_mod_page"
            )
            i_mod_page.set_action_and_target_value("win.open_mod_page", single_mod_uid_variant)
            bottom_section.append_item(i_mod_page)
    elif has_nexus:
        nexus_menu = Gio.Menu.new()
        if is_single:
            i_nexus = Gio.MenuItem.new(translate("ui.menus.mod.open_on_nexus"), "win.open_mod_page")
            i_nexus.set_action_and_target_value("win.open_mod_page", single_mod_uid_variant)
            nexus_menu.append_item(i_nexus)

            i_author = Gio.MenuItem.new(
                translate("ui.menus.mod.author_page"), "win.open_author_page"
            )
            i_author.set_action_and_target_value("win.open_author_page", single_mod_uid_variant)
            nexus_menu.append_item(i_author)

            i_cat = Gio.MenuItem.new(
                translate("ui.menus.mod.category_page"), "win.open_category_page"
            )
            i_cat.set_action_and_target_value("win.open_category_page", single_mod_uid_variant)
            nexus_menu.append_item(i_cat)

        i_endorse = Gio.MenuItem.new(translate("ui.menus.mod.endorse_on_nexus"), "win.endorse_mod")
        i_endorse.set_action_and_target_value("win.endorse_mod", mod_uid_variant)
        nexus_menu.append_item(i_endorse)

        i_abstain = Gio.MenuItem.new(
            translate("ui.menus.mod.abstain_endorsement"), "win.abstain_mod"
        )
        i_abstain.set_action_and_target_value("win.abstain_mod", mod_uid_variant)
        nexus_menu.append_item(i_abstain)

        i_track = Gio.MenuItem.new(translate("ui.menus.mod.track_on_nexus"), "win.track_mod")
        i_track.set_action_and_target_value("win.track_mod", mod_uid_variant)
        nexus_menu.append_item(i_track)

        i_untrack = Gio.MenuItem.new(translate("ui.menus.mod.untrack_mod"), "win.untrack_mod")
        i_untrack.set_action_and_target_value("win.untrack_mod", mod_uid_variant)
        nexus_menu.append_item(i_untrack)

        bottom_section.append_section(translate("ui.menus.mod.nexus_mods"), nexus_menu)

    return bottom_section


def _build_delete_section(
    selected_mods: list[Any], is_single: bool, item: Any, mod_uid_variant: GLib.Variant
) -> Gio.Menu:
    bottom_section = Gio.Menu.new()
    files = getattr(item, "files", None) or []
    delete_title = translate("ui.menus.mod.delete")
    if is_single:
        if len(files) > 1:
            del_menu = Gio.Menu.new()
            i_del_curr = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_current_version"), "win.delete_file"
            )
            i_del_curr.set_action_and_target_value("win.delete_file", mod_uid_variant)
            del_menu.append_item(i_del_curr)

            i_del_other = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_other_versions"), "win.delete_other_versions"
            )
            i_del_other.set_action_and_target_value("win.delete_other_versions", mod_uid_variant)
            del_menu.append_item(i_del_other)

            i_del_all = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_all_versions"), "win.delete_mod"
            )
            i_del_all.set_action_and_target_value("win.delete_mod", mod_uid_variant)
            del_menu.append_item(i_del_all)
            bottom_section.append_submenu(delete_title, del_menu)
        else:
            i_del = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_mod_archives"), "win.delete_mod"
            )
            i_del.set_action_and_target_value("win.delete_mod", mod_uid_variant)
            bottom_section.append_item(i_del)
    else:
        any_multiversion = any(len(getattr(m, "files", None) or []) > 1 for m in selected_mods)
        if any_multiversion:
            del_menu = Gio.Menu.new()
            i_del_other = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_non_active_versions"), "win.delete_other_versions"
            )
            i_del_other.set_action_and_target_value("win.delete_other_versions", mod_uid_variant)
            del_menu.append_item(i_del_other)

            i_del_all = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_selected"), "win.delete_mod"
            )
            i_del_all.set_action_and_target_value("win.delete_mod", mod_uid_variant)
            del_menu.append_item(i_del_all)
            bottom_section.append_submenu(delete_title, del_menu)
        else:
            i_del_all = Gio.MenuItem.new(
                translate("ui.menus.mod.delete_selected"), "win.delete_mod"
            )
            i_del_all.set_action_and_target_value("win.delete_mod", mod_uid_variant)
            bottom_section.append_item(i_del_all)

    return bottom_section


def build_mod_context_menu(
    window: Any,
    selected_mods: list[Any],
    active_item: Any,
    game_name: str,
    coords: tuple[float, float],
    parent_widget: Any | None = None,
    popover: Gtk.PopoverMenu | None = None,
) -> Gtk.PopoverMenu:
    """Build and return the right-click context popover menu for mod items.

    A supplied popover remains parented when closed; its owner releases it on teardown.
    Rebuild its model on each opening so action targets reflect the current selection.
    """
    if not selected_mods:
        if active_item is not None:
            selected_mods = [active_item]
        else:
            if popover is not None:
                popover.set_menu_model(Gio.Menu.new())
                if parent_widget is not None and popover.get_parent() is None:
                    popover.set_parent(parent_widget)
                return popover
            return Gtk.PopoverMenu.new_from_model_full(Gio.Menu.new(), Gtk.PopoverMenuFlags.NESTED)

    menu = Gio.Menu.new()
    is_single = len(selected_mods) == 1
    item = active_item if (is_single and active_item is not None) else selected_mods[0]
    group_id = str(getattr(item, "group_id", "") or getattr(item, "mod_uid", "") or "")
    mod_uid_variant = GLib.Variant.new_string(group_id if is_single else "BATCH")
    single_mod_uid_variant = GLib.Variant.new_string(group_id)

    is_viewing_inactive = getattr(window, "is_viewing_inactive_profile", False)
    menu.append_section(
        None,
        _build_state_section(
            selected_mods,
            is_single,
            item,
            group_id,
            mod_uid_variant,
            is_viewing_inactive=is_viewing_inactive,
        ),
    )

    updates = _build_update_section(selected_mods, is_single, mod_uid_variant)
    if updates.get_n_items():
        menu.append_section(None, updates)

    secondary = Gio.Menu.new()
    if is_single:
        properties = Gio.MenuItem.new(translate("ui.menus.mod.properties"), None)
        properties.set_action_and_target_value("win.open_properties_mod", single_mod_uid_variant)
        secondary.append_item(properties)
        files = _build_files_section(is_single, item, single_mod_uid_variant)
        if files is not None and files.get_n_items():
            secondary.append_submenu(translate("ui.menus.mod.files"), files)

    secondary.append_submenu(
        translate("ui.menus.mod.tags"),
        _build_tags_menu(selected_mods, is_single, mod_uid_variant),
    )
    secondary.append_submenu(
        translate("ui.menus.mod.dependencies"),
        _build_dependencies_section(
            selected_mods, is_single, item, mod_uid_variant, single_mod_uid_variant
        ),
    )
    secondary.append_submenu(
        translate("ui.menus.mod.maintenance"),
        _build_maintenance_section(selected_mods, is_single, item, mod_uid_variant),
    )
    links = _build_links_menu(
        selected_mods, is_single, item, mod_uid_variant, single_mod_uid_variant
    )
    if links.get_n_items():
        secondary.append_submenu(translate("ui.menus.mod.links_community"), links)
    menu.append_section(None, secondary)
    menu.append_section(
        None, _build_delete_section(selected_mods, is_single, item, mod_uid_variant)
    )

    owner_managed = popover is not None
    if popover is None:
        popover = Gtk.PopoverMenu.new_from_model_full(menu, Gtk.PopoverMenuFlags.NESTED)
        # Side placement lets GTK use the full vertical space around the click.
        popover.set_position(Gtk.PositionType.RIGHT)
    else:
        # Set position before replacing the model so GTK 4.14 does not emit
        # notify::position into a torn-down section box.
        if popover.get_position() != Gtk.PositionType.RIGHT:
            popover.set_position(Gtk.PositionType.RIGHT)
        popover.set_menu_model(menu)
    popover.remove_css_class(COMPACT_MENU_CLASS)
    install_wrapping_menu_rows(popover)
    popover.set_has_arrow(False)
    selection_label = (
        translate("ui.menus.mod.mod_actions")
        if is_single
        else translate("ui.menus.mod.selected_count", count=len(selected_mods))
    )
    popover.update_property([Gtk.AccessibleProperty.LABEL], [selection_label])

    if coords:
        rect = Gdk.Rectangle()
        rect.x = int(coords[0])
        rect.y = int(coords[1])
        rect.width = 1
        rect.height = 1
        popover.set_pointing_to(rect)

    def _on_closed(p: Gtk.PopoverMenu) -> None:
        def _do_unparent() -> bool:
            try:
                if p.get_parent():
                    p.unparent()
            except Exception as e:
                logger.debug("Failed unparenting popover: %s", e)
            return False

        GLib.idle_add(_do_unparent)

    if not owner_managed:
        popover.connect("closed", _on_closed)

    if parent_widget is not None and popover.get_parent() is None:
        popover.set_parent(parent_widget)

    return popover
