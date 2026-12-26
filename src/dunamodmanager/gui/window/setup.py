from __future__ import annotations

from pathlib import Path
from typing import Any

from gi.repository import Gdk, Gio, GLib

from dunamodmanager.core.config import config


def create_scaled_cover_texture(
    cover_path: Path | str, max_w: int = 380, max_h: int = 170
) -> Gdk.Texture | None:
    """Create a paintable Gdk.Texture normalized and scaled to 16:9 for high-DPI display."""
    from dunamodmanager.gui.cache.texture_cache import texture_cache

    return texture_cache.load_scaled_sync(cover_path, max_w, max_h)


def register_window_actions(window: Any) -> None:
    """Create and attach all Gio.SimpleAction instances to the window."""
    pref_action = Gio.SimpleAction.new("preferences", None)
    pref_action.connect("activate", window.on_preferences_action)
    window.add_action(pref_action)

    dmm_update_action = Gio.SimpleAction.new("check_dmm_updates", None)
    dmm_update_action.connect("activate", window.on_check_dmm_updates)
    window.add_action(dmm_update_action)

    wiki_action = Gio.SimpleAction.new("open_wiki_docs", None)
    wiki_action.connect("activate", window.on_open_wiki_docs)
    window.add_action(wiki_action)

    help_action = Gio.SimpleAction.new("help_shortcuts", None)
    help_action.connect("activate", window.on_help_action)
    window.add_action(help_action)

    lang_action = Gio.SimpleAction.new_stateful(
        "change_language",
        GLib.VariantType.new("s"),
        GLib.Variant.new_string(getattr(config, "locale", "en-US")),
    )
    lang_action.connect("change-state", window.on_change_language)
    window.add_action(lang_action)

    profiles_action = Gio.SimpleAction.new("manage_profiles", None)
    profiles_action.connect("activate", window._on_open_profiles_dialog)
    window.add_action(profiles_action)
    game_profiles_action = Gio.SimpleAction.new("manage_game_profiles", GLib.VariantType.new("s"))
    game_profiles_action.connect("activate", window._on_open_profiles_dialog)
    window.add_action(game_profiles_action)

    missing_deps_action = Gio.SimpleAction.new("missing_deps_analyzer", None)
    missing_deps_action.connect("activate", window._on_open_missing_deps_dialog)
    window.add_action(missing_deps_action)

    add_archive_action = Gio.SimpleAction.new("add_mod_archive", None)
    add_archive_action.connect("activate", window.on_add_mod_archive)
    window.add_action(add_archive_action)

    add_folder_action = Gio.SimpleAction.new("add_mod_folder", None)
    add_folder_action.connect("activate", window.on_add_mod_folder)
    window.add_action(add_folder_action)

    add_github_action = Gio.SimpleAction.new("add_mod_github", None)
    add_github_action.connect("activate", window.on_add_mod_github)
    window.add_action(add_github_action)

    add_thunderstore_action = Gio.SimpleAction.new("add_mod_thunderstore", None)
    add_thunderstore_action.connect("activate", window.on_add_mod_thunderstore)
    window.add_action(add_thunderstore_action)

    refresh_action = Gio.SimpleAction.new("refresh_modlist", None)
    refresh_action.connect("activate", lambda *_: window.on_refresh_clicked(None))
    window.add_action(refresh_action)

    check_updates_action = Gio.SimpleAction.new("check_updates", None)
    check_updates_action.connect("activate", lambda *_: window.on_check_updates_clicked(None))
    window.add_action(check_updates_action)

    sync_reqs_action = Gio.SimpleAction.new("sync_all_requirements", None)
    sync_reqs_action.connect("activate", lambda *_: window._on_sync_all_requirements_clicked(None))
    window.add_action(sync_reqs_action)

    # Actions for mod grid
    actions = [
        "browse_staged",
        "show_dl",
        "delete_mod",
        "delete_file",
        "delete_other_versions",
        "open_mod_page",
        "open_author_page",
        "open_category_page",
        "open_deployment_health",
        "stage_mod",
        "unstage_mod",
        "enable_mod",
        "disable_mod",
        "scan_game",
        "check_update_mod",
        "update_mod",
        "launch_game_target",
        "browse_game_dir",
        "browse_game_staging",
        "browse_game_downloads",
        "open_game_logs",
        "scan_game_target",
        "verify_game_target",
        "check_game_updates_target",
        "game_preferences_target",
        "delete_game_profile_target",
        "open_game_nexus",
        "open_game_thunderstore",
        "check_integrity_mod",
        "repair_mod",
        "ignore_repair_mod",
        "view_dependency_graph",
        "edit_dependencies_mod",
        "open_properties_mod",
        "fetch_requirements_mod",
        "remove_requirements_mod",
        "manage_tags_mod",
        "batch_add_tags_mod",
        "batch_remove_tags_mod",
        "toggle_ignore_updates_mod",
        "show_dependents_mod",
        "batch_assign_requirements",
        "endorse_mod",
        "abstain_mod",
        "track_mod",
        "untrack_mod",
    ]
    for action_name in actions:
        action = Gio.SimpleAction.new(action_name, GLib.VariantType.new("s"))
        action.connect("activate", getattr(window, f"on_{action_name}"))
        window.add_action(action)

    action = Gio.SimpleAction.new("add_local_version", GLib.VariantType.new("(sb)"))
    action.connect("activate", window.on_add_local_version)
    window.add_action(action)

    action = Gio.SimpleAction.new("set_active_version", GLib.VariantType.new("(ss)"))
    action.connect("activate", window.on_set_active_version)
    window.add_action(action)

    action = Gio.SimpleAction.new("select_launch_target", GLib.VariantType.new("(ss)"))
    action.connect("activate", window.on_select_launch_target)
    window.add_action(action)

    action = Gio.SimpleAction.new("launch_game_with_target", GLib.VariantType.new("(ss)"))
    action.connect("activate", window.on_launch_game_with_target)
    window.add_action(action)
