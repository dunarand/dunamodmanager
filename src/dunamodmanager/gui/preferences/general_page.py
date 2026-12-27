"""General preferences page builder and event handlers."""

import logging
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.constants.network import NEXUS_OAUTH_CLIENT_ID
from dunamodmanager.core.i18n import translate, translate_markup
from dunamodmanager.core.steam import find_steam_libraries
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import (
    make_plain_action_row,
    make_plain_preferences_group,
    make_plain_toast,
)

from .persistence_feedback import save_settings_with_feedback

logger = logging.getLogger(__name__)


def _save_settings_with_feedback(win: Any) -> bool:
    """Persist settings and show a retryable toast when saving fails or is blocked."""
    return save_settings_with_feedback(win)


def _make_weak_ref(obj: Any) -> Callable[[], Any]:
    if obj is None:
        return lambda: None
    try:
        return weakref.ref(obj)
    except TypeError:
        return lambda: obj


def build_general_page(win: Any) -> None:
    """Builds the General preferences page."""
    general_page = win.general_page

    # Nexus Mods API
    api_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.nexus_api.title"),
        description=translate("ui.preferences.general.nexus_api.description"),
    )
    general_page.add(api_group)

    # Nexus Account Status Card
    win.account_row = Adw.ActionRow(
        title=translate("ui.preferences.general.nexus_api.account_title"),
        subtitle=translate("ui.preferences.general.nexus_api.account_subtitle_disconnected"),
    )

    win.get_api_key_btn = Gtk.Button(
        label=translate("ui.preferences.general.nexus_api.get_api_key")
    )
    win.get_api_key_btn.set_valign(Gtk.Align.CENTER)
    win.get_api_key_btn.set_tooltip_text(
        translate("ui.preferences.general.nexus_api.get_api_key_tooltip")
    )
    win.get_api_key_btn.connect("clicked", lambda b: on_get_api_key(win, b))
    win.account_row.add_suffix(win.get_api_key_btn)

    win.oauth_btn = Gtk.Button(label=translate("ui.preferences.general.nexus_api.login_nexus"))
    win.oauth_btn.set_valign(Gtk.Align.CENTER)
    win.oauth_btn.set_tooltip_text(
        translate("ui.preferences.general.nexus_api.login_nexus_tooltip")
    )
    win.oauth_btn.connect("clicked", lambda b: on_oauth_login(win, b))
    win.account_row.add_suffix(win.oauth_btn)

    win.refresh_account_btn = icons.create_symbolic_button(
        icons.REFRESH,
        tooltip_text=translate("ui.preferences.general.nexus_api.refresh_tooltip"),
    )
    win.refresh_account_btn.set_valign(Gtk.Align.CENTER)
    win.refresh_account_btn.connect("clicked", lambda b: refresh_account_card(win))
    win.account_row.add_suffix(win.refresh_account_btn)

    win.disconnect_account_btn = icons.create_symbolic_button(
        icons.DISCONNECT_ACCOUNT,
        css_classes=["destructive-action"],
        tooltip_text=translate("ui.preferences.general.nexus_api.disconnect_tooltip"),
    )
    win.disconnect_account_btn.set_valign(Gtk.Align.CENTER)
    win.disconnect_account_btn.connect("clicked", lambda b: on_disconnect_account(win, b))
    win.account_row.add_suffix(win.disconnect_account_btn)

    api_group.add(win.account_row)

    win._api_key_user_edited = False
    win._github_token_user_edited = False
    win._suppress_api_key_change = False
    win._suppress_github_token_change = False
    win._pending_api_key_save = None
    win._pending_github_token_save = None

    win.api_row = Adw.PasswordEntryRow(title=translate("ui.preferences.general.nexus_api.api_key"))
    win.api_row.connect("notify::text", win.on_api_key_changed)
    api_group.add(win.api_row)

    win.check_limits_row = make_plain_action_row(
        title=translate("ui.preferences.general.nexus_api.api_limits_title"),
        subtitle=translate("ui.preferences.general.nexus_api.api_limits_subtitle"),
    )
    win.check_limits_btn = Gtk.Button(
        label=translate("ui.preferences.general.nexus_api.check_limits")
    )
    win.check_limits_btn.set_valign(Gtk.Align.CENTER)
    win.check_limits_btn.connect("clicked", win.on_check_api_limits)
    win.check_limits_row.add_suffix(win.check_limits_btn)
    api_group.add(win.check_limits_row)

    win.refresh_account_card = lambda: refresh_account_card(win)

    def _deferred_refresh() -> bool:
        win._account_refresh_idle_id = None
        if not getattr(win, "_closed", False):
            refresh_account_card(win)
        return GLib.SOURCE_REMOVE

    win._account_refresh_idle_id = GLib.idle_add(_deferred_refresh)

    win.adult_tag_switch = Adw.SwitchRow(
        title=translate("ui.preferences.general.nexus_api.auto_tag_adult_title"),
        subtitle=translate("ui.preferences.general.nexus_api.auto_tag_adult_subtitle"),
    )
    win.adult_tag_switch.set_active(getattr(config, "auto_tag_adult_content", True))

    def _on_adult_tag_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.auto_tag_adult_content = switch.get_active()
        _save_settings_with_feedback(win)

    win.adult_tag_switch.connect("notify::active", _on_adult_tag_changed)
    api_group.add(win.adult_tag_switch)

    # GitHub API
    github_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.github_api.title"),
        description=translate("ui.preferences.general.github_api.description"),
    )
    general_page.add(github_group)

    win.github_token_row = Adw.PasswordEntryRow(
        title=translate("ui.preferences.general.github_api.pat_title")
    )

    win.get_github_token_btn = Gtk.Button(
        label=translate("ui.preferences.general.github_api.get_token_btn")
    )
    win.get_github_token_btn.set_valign(Gtk.Align.CENTER)
    win.get_github_token_btn.set_tooltip_text(
        translate("ui.preferences.general.github_api.get_token_tooltip")
    )
    win.get_github_token_btn.connect(
        "clicked", lambda _b: open_url("https://github.com/settings/personal-access-tokens/new")
    )
    win.github_token_row.add_suffix(win.get_github_token_btn)
    win.github_token_row.connect("notify::text", win.on_github_token_changed)
    github_group.add(win.github_token_row)

    # Load saved API credentials off the main thread to avoid blocking D-Bus keyring calls
    manager = win.manager

    def _load_saved_credentials() -> tuple[str | None, str | None]:
        api_key = manager.get_api_key()
        gh_token = manager.get_github_token() if hasattr(manager, "get_github_token") else None
        return api_key, gh_token

    def _on_saved_credentials_loaded(creds: tuple[str | None, str | None]) -> None:
        if getattr(win, "_closed", False):
            return
        existing_key, existing_gh_token = creds
        if isinstance(existing_key, str) and existing_key and not win._api_key_user_edited:
            win._suppress_api_key_change = True
            try:
                win.api_row.set_text(existing_key)
            finally:
                win._suppress_api_key_change = False
        if (
            isinstance(existing_gh_token, str)
            and existing_gh_token
            and not win._github_token_user_edited
        ):
            win._suppress_github_token_change = True
            try:
                win.github_token_row.set_text(existing_gh_token)
            finally:
                win._suppress_github_token_change = False

    run_in_background(
        _load_saved_credentials,
        _on_saved_credentials_loaded,
        lambda err: logger.debug("Failed loading saved credentials from keyring: %s", err),
    )

    # Interface & Startup
    startup_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.interface.title"),
        description=translate("ui.preferences.general.interface.description"),
    )
    general_page.add(startup_group)

    win.startup_view_combo = Adw.ComboRow(
        title=translate("ui.preferences.general.interface.startup_view_title"),
        subtitle=translate("ui.preferences.general.interface.startup_view_subtitle"),
    )
    startup_model = Gtk.StringList.new(
        [
            translate("ui.preferences.general.interface.startup_active_game"),
            translate("ui.preferences.general.interface.startup_game_switcher"),
        ]
    )
    win.startup_view_combo.set_model(startup_model)
    if getattr(config, "startup_page", "last_game") == "game_switcher":
        win.startup_view_combo.set_selected(1)
    else:
        win.startup_view_combo.set_selected(0)

    def _on_startup_view_changed(combo: Adw.ComboRow, _pspec: Any) -> None:
        idx = combo.get_selected()
        if idx == 1:
            config.startup_page = "game_switcher"
        else:
            config.startup_page = "last_game"
        _save_settings_with_feedback(win)

    win.startup_view_combo.connect("notify::selected", _on_startup_view_changed)
    startup_group.add(win.startup_view_combo)

    app_updates_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.app_updates.title"),
    )
    general_page.add(app_updates_group)
    win.auto_check_app_updates_switch = Adw.SwitchRow(
        title=translate("ui.preferences.general.app_updates.automatic_title"),
        subtitle=translate("ui.preferences.general.app_updates.automatic_subtitle"),
    )
    win.auto_check_app_updates_switch.set_active(config.auto_check_app_updates)

    def _on_app_updates_changed(switch: Adw.SwitchRow, _pspec: Any) -> None:
        config.auto_check_app_updates = switch.get_active()
        _save_settings_with_feedback(win)
        parent = win.get_transient_for()
        if (
            config.auto_check_app_updates
            and parent is not None
            and hasattr(parent, "update_checker")
        ):
            parent.update_checker.check_for_dmm_updates_async(manual=False)

    win.auto_check_app_updates_switch.connect("notify::active", _on_app_updates_changed)
    app_updates_group.add(win.auto_check_app_updates_switch)

    # Directories
    dir_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.directories.title"),
        description=translate("ui.preferences.general.directories.description"),
    )
    general_page.add(dir_group)

    # Downloads root
    win.dl_row = make_plain_action_row(
        title=translate("ui.preferences.general.directories.downloads_title"),
        subtitle=str(config.downloaded_mods_root),
    )
    dl_btn = icons.create_symbolic_button(
        icons.OPEN_FOLDER,
        tooltip_text=translate("ui.preferences.general.directories.select_button"),
    )
    dl_btn.set_valign(Gtk.Align.CENTER)
    dl_btn.connect("clicked", win.on_select_dl_dir)
    win.dl_row.add_suffix(dl_btn)
    dir_group.add(win.dl_row)

    # Staging root
    win.st_row = make_plain_action_row(
        title=translate("ui.preferences.general.directories.staging_title"),
        subtitle=str(config.staging_root),
    )
    st_btn = icons.create_symbolic_button(
        icons.OPEN_FOLDER,
        tooltip_text=translate("ui.preferences.general.directories.select_button"),
    )
    st_btn.set_valign(Gtk.Align.CENTER)
    st_btn.connect("clicked", win.on_select_st_dir)
    win.st_row.add_suffix(st_btn)
    dir_group.add(win.st_row)

    # Steam Libraries
    win.steam_libs_group = make_plain_preferences_group(
        title=translate("ui.preferences.general.steam_libraries.title"),
        description=translate("ui.preferences.general.steam_libraries.description"),
    )
    general_page.add(win.steam_libs_group)
    win._rebuild_steam_libs_rows()


def on_get_api_key(win: Any, _btn: Gtk.Button) -> None:
    """Open Nexus Mods API settings page in browser."""
    open_url("https://www.nexusmods.com/users/myaccount?tab=api")


def on_oauth_login(win: Any, btn: Gtk.Button) -> None:
    """Initiate browser OAuth PKCE login flow or display placeholder notice."""
    if not NEXUS_OAUTH_CLIENT_ID:
        win.add_toast(
            Adw.Toast.new(translate("ui.preferences.general.nexus_api.oauth_placeholder"))
        )
        return

    btn.set_sensitive(False)
    manager = win.manager

    def _task() -> dict[str, Any]:
        return manager.login_oauth(open_url)

    def _success(_tokens: dict[str, Any]) -> None:
        if getattr(win, "_closed", False):
            return
        btn.set_sensitive(True)
        win.add_toast(Adw.Toast.new(translate("ui.preferences.general.nexus_api.oauth_success")))
        refresh_account_card(win)

    def _error(err: Exception) -> None:
        if getattr(win, "_closed", False):
            return
        btn.set_sensitive(True)
        logger.error("OAuth login failed: %s", err)
        win.add_toast(
            make_plain_toast(
                translate(
                    "ui.preferences.general.nexus_api.oauth_error",
                    default=f"OAuth login failed: {err}",
                    error=str(err),
                )
            )
        )

    run_in_background(_task, _success, _error)


def on_disconnect_account(win: Any, _btn: Gtk.Button) -> None:
    """Confirm, then disconnect and clear Nexus Mods credentials off the main thread."""
    dialog = Adw.AlertDialog.new(
        translate("ui.preferences.general.nexus_api.disconnect_confirm_heading"),
        translate("ui.preferences.general.nexus_api.disconnect_confirm_body"),
    )
    dialog.set_body_use_markup(False)
    dialog.add_response("cancel", translate("ui.common.cancel"))
    dialog.add_response(
        "disconnect",
        translate("ui.preferences.general.nexus_api.disconnect_confirm_action"),
    )
    dialog.set_response_appearance("disconnect", Adw.ResponseAppearance.DESTRUCTIVE)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")

    def _on_response(_dlg: Any, response: str) -> None:
        if response != "disconnect":
            return
        debounce_id = getattr(win, "_api_key_debounce_id", 0)
        if debounce_id:
            GLib.source_remove(debounce_id)
            win._api_key_debounce_id = 0
        win._pending_api_key_save = None
        win._api_key_user_edited = True
        manager = win.manager
        win.disconnect_account_btn.set_sensitive(False)

        def _task() -> None:
            manager.delete_api_key()
            manager.clear_oauth_tokens()

        def _on_done(_res: None) -> None:
            if getattr(win, "_closed", False):
                return
            win.disconnect_account_btn.set_sensitive(True)
            win._suppress_api_key_change = True
            try:
                win.api_row.set_text("")
            finally:
                win._suppress_api_key_change = False
            refresh_account_card(win)
            win.add_toast(
                make_plain_toast(translate("ui.preferences.general.nexus_api.credentials_removed"))
            )

        def _on_error(err: Exception) -> None:
            logger.error("Failed disconnecting Nexus account: %s", err)
            if getattr(win, "_closed", False):
                return
            win.disconnect_account_btn.set_sensitive(True)
            win.add_toast(
                make_plain_toast(
                    translate(
                        "ui.preferences.general.nexus_api.disconnect_failed",
                        error=str(err),
                    )
                )
            )

        run_in_background(_task, _on_done, _on_error)

    dialog.connect("response", _on_response)
    dialog.present(win)


def refresh_account_card(win: Any) -> None:
    """Updates the Nexus account status row and usage limits without blocking the main loop."""
    if getattr(win, "_closed", False):
        return
    manager = win.manager
    gen = getattr(win, "_account_refresh_gen", 0) + 1
    win._account_refresh_gen = gen
    win.refresh_account_btn.set_sensitive(False)

    def _task() -> tuple[str, Any]:
        key = manager.get_api_key()
        tokens = manager.get_oauth_tokens()
        has_creds = bool(key or (tokens and tokens.get("access_token")))
        if not has_creds:
            return ("disconnected", None)
        try:
            info = manager.validate_user()
            return ("connected", info)
        except Exception as err:
            logger.debug("Failed validating Nexus account: %s", err)
            return ("saved", err)

    def _success(result: tuple[str, Any]) -> None:
        if getattr(win, "_closed", False) or gen != getattr(win, "_account_refresh_gen", 0):
            return
        state, payload = result
        win.refresh_account_btn.set_sensitive(True)

        if state == "disconnected":
            win.account_row.set_title(translate("ui.preferences.general.nexus_api.account_title"))
            win.account_row.set_subtitle(
                translate("ui.preferences.general.nexus_api.account_subtitle_disconnected")
            )
            win.get_api_key_btn.set_visible(True)
            win.oauth_btn.set_visible(True)
            win.refresh_account_btn.set_visible(False)
            win.disconnect_account_btn.set_visible(False)
            win.check_limits_row.set_subtitle(
                translate("ui.preferences.general.nexus_api.account_subtitle_disconnected")
            )
            return

        win.get_api_key_btn.set_visible(False)
        win.oauth_btn.set_visible(False)
        win.refresh_account_btn.set_visible(True)
        win.disconnect_account_btn.set_visible(True)

        if state == "saved":
            logger.debug("Failed refreshing Nexus account: %s", payload)
            win.account_row.set_title(translate("ui.preferences.general.nexus_api.account_title"))
            win.account_row.set_subtitle(
                translate("ui.preferences.general.nexus_api.status_credentials_saved")
            )
            return

        info: dict[str, Any] = payload
        name = str(info.get("name") or "Unknown")
        is_premium = info.get("is_premium", False)
        is_supporter = info.get("is_supporter", False)
        membership = "Premium" if is_premium else ("Supporter" if is_supporter else "Free")
        user_id = str(info.get("user_id") or "")

        win.account_row.set_title(
            translate_markup("ui.preferences.general.nexus_api.status_connected", username=name)
        )
        subtitle_parts = [
            translate_markup("ui.preferences.general.nexus_api.status_plan", membership=membership)
        ]
        if user_id:
            subtitle_parts.append(
                translate_markup("ui.preferences.general.nexus_api.status_user_id", user_id=user_id)
            )
        win.account_row.set_subtitle(" | ".join(subtitle_parts))

        daily = info.get("daily_remaining", "Unknown")
        daily_max = info.get("daily_limit")
        hourly = info.get("hourly_remaining", "Unknown")
        hourly_max = info.get("hourly_limit")
        daily_str = f"{daily} / {daily_max}" if daily_max else str(daily)
        hourly_str = f"{hourly} / {hourly_max}" if hourly_max else str(hourly)
        win.check_limits_row.set_subtitle(
            translate(
                "ui.preferences.general.nexus_api.status_limits", daily=daily_str, hourly=hourly_str
            )
        )

    def _error(err: Exception) -> None:
        if getattr(win, "_closed", False) or gen != getattr(win, "_account_refresh_gen", 0):
            return
        win.refresh_account_btn.set_sensitive(True)
        logger.debug("Failed checking Nexus account credentials: %s", err)
        win.account_row.set_title(translate("ui.preferences.general.nexus_api.account_title"))
        win.account_row.set_subtitle(
            translate("ui.preferences.general.nexus_api.status_credentials_saved")
        )

    run_in_background(_task, _success, _error)


def on_api_key_changed(win: Any, entry: Adw.PasswordEntryRow, pspec: Any) -> None:
    """Handle API key changes and save securely in background with debouncing."""
    if getattr(win, "_suppress_api_key_change", False):
        return
    win._api_key_user_edited = True
    debounce_id = getattr(win, "_api_key_debounce_id", None)
    if debounce_id:
        GLib.source_remove(debounce_id)
        win._api_key_debounce_id = None

    text = entry.get_text().strip()
    win._pending_api_key_save = text

    def _debounce_save() -> bool:
        win._api_key_debounce_id = None
        pending = getattr(win, "_pending_api_key_save", None)
        win._pending_api_key_save = None
        if pending is None:
            return GLib.SOURCE_REMOVE
        manager = win.manager

        def _on_done(_res: Any) -> None:
            if not getattr(win, "_closed", False):
                refresh_account_card(win)

        if pending:

            def _on_save_error(err: Exception) -> None:
                logger.error("Failed to save Nexus Mods API key: %s", err)
                if not getattr(win, "_closed", False) and hasattr(win, "add_toast"):
                    win.add_toast(
                        make_plain_toast(
                            translate(
                                "ui.preferences.general.nexus_api.api_key_save_failed",
                                error=str(err),
                            ),
                            timeout=6,
                        )
                    )

            run_in_background(lambda: manager.save_api_key(pending), _on_done, _on_save_error)
        else:

            def _on_delete_error(err: Exception) -> None:
                logger.error("Failed to remove Nexus Mods API key: %s", err)
                if not getattr(win, "_closed", False) and hasattr(win, "add_toast"):
                    win.add_toast(
                        make_plain_toast(
                            translate(
                                "ui.preferences.general.nexus_api.api_key_delete_failed",
                                error=str(err),
                            ),
                            timeout=6,
                        )
                    )

            run_in_background(manager.delete_api_key, _on_done, _on_delete_error)
        return GLib.SOURCE_REMOVE

    win._api_key_debounce_id = GLib.timeout_add(350, _debounce_save)


def on_github_token_changed(win: Any, entry: Adw.PasswordEntryRow, _pspec: Any) -> None:
    """Handle GitHub PAT changes and save securely in background with debouncing."""
    if getattr(win, "_suppress_github_token_change", False):
        return
    win._github_token_user_edited = True
    debounce_id = getattr(win, "_github_token_debounce_id", None)
    if debounce_id is not None:
        GLib.source_remove(debounce_id)
        win._github_token_debounce_id = None

    text = entry.get_text().strip()
    win._pending_github_token_save = text

    def _debounce_save() -> bool:
        win._github_token_debounce_id = None
        pending = getattr(win, "_pending_github_token_save", None)
        win._pending_github_token_save = None
        if pending is None:
            return GLib.SOURCE_REMOVE
        manager = win.manager
        if pending:

            def _on_gh_save_error(err: Exception) -> None:
                logger.error("Failed to save GitHub token: %s", err)
                if not getattr(win, "_closed", False) and hasattr(win, "add_toast"):
                    win.add_toast(
                        make_plain_toast(
                            translate(
                                "ui.preferences.general.github_api.token_save_failed",
                                error=str(err),
                            ),
                            timeout=6,
                        )
                    )

            run_in_background(lambda: manager.set_github_token(pending), None, _on_gh_save_error)
        else:

            def _on_gh_delete_error(err: Exception) -> None:
                logger.error("Failed to remove GitHub token: %s", err)
                if not getattr(win, "_closed", False) and hasattr(win, "add_toast"):
                    win.add_toast(
                        make_plain_toast(
                            translate(
                                "ui.preferences.general.github_api.token_delete_failed",
                                error=str(err),
                            ),
                            timeout=6,
                        )
                    )

            run_in_background(manager.delete_github_token, None, _on_gh_delete_error)
        return GLib.SOURCE_REMOVE

    win._github_token_debounce_id = GLib.timeout_add(350, _debounce_save)


def cleanup_and_flush_general_page(win: Any, *, close_manager_after: bool = False) -> bool:
    """Cancel pending GLib timers and flush any debounced credential writes on window close.

    When ``close_manager_after`` is True and pending writes are queued, closes
    ``win.manager`` once those writes complete and returns True so the caller
    defers closing the manager.
    """
    idle_id = getattr(win, "_account_refresh_idle_id", None)
    if idle_id is not None:
        GLib.source_remove(idle_id)
        win._account_refresh_idle_id = None

    pending_ops: list[Callable[[], Any]] = []
    manager = win.manager

    api_timer = getattr(win, "_api_key_debounce_id", None)
    if api_timer:
        GLib.source_remove(api_timer)
        win._api_key_debounce_id = None
    pending_api = getattr(win, "_pending_api_key_save", None)
    win._pending_api_key_save = None
    if pending_api is not None:
        if pending_api:
            pending_ops.append(lambda val=pending_api: manager.save_api_key(val))
        else:
            pending_ops.append(manager.delete_api_key)

    gh_timer = getattr(win, "_github_token_debounce_id", None)
    if gh_timer is not None:
        GLib.source_remove(gh_timer)
        win._github_token_debounce_id = None
    pending_gh = getattr(win, "_pending_github_token_save", None)
    win._pending_github_token_save = None
    if pending_gh is not None:
        if pending_gh:
            pending_ops.append(lambda val=pending_gh: manager.set_github_token(val))
        else:
            pending_ops.append(manager.delete_github_token)

    if not pending_ops:
        return False

    parent_ref = _make_weak_ref(
        win.get_transient_for() if hasattr(win, "get_transient_for") else None
    )

    def _flush_all() -> None:
        try:
            for op in pending_ops:
                op()
        finally:
            if close_manager_after and manager is not None:
                manager.close()

    def _on_flush_error(err: Exception) -> None:
        logger.error("Failed to flush pending credential changes on Preferences close: %s", err)
        parent = parent_ref()
        if parent is None or getattr(parent, "_closed", False):
            return
        message = translate(
            "ui.preferences.general.credentials_flush_failed",
            error=str(err),
        )
        if hasattr(parent, "add_toast"):
            parent.add_toast(make_plain_toast(message, timeout=6))
        elif hasattr(parent, "show_toast"):
            parent.show_toast(message)

    run_in_background(_flush_all, None, _on_flush_error)
    return close_manager_after


def on_check_api_limits(win: Any, btn: Gtk.Button) -> None:
    """Fetch and prompt remaining API usage limits."""
    btn.set_sensitive(False)

    def _task():
        manager = win.manager
        return manager.check_api_limits()

    def _success(limits: dict):
        if getattr(win, "_closed", False):
            return
        btn.set_sensitive(True)
        daily = limits.get("daily_remaining", "Unknown")
        daily_max = limits.get("daily_limit")
        hourly = limits.get("hourly_remaining", "Unknown")
        hourly_max = limits.get("hourly_limit")
        user = limits.get("name", "Unknown")
        is_premium = limits.get("is_premium", False)
        membership = "Premium" if is_premium else "Basic / Free"

        daily_str = f"{daily} / {daily_max}" if daily_max else str(daily)
        hourly_str = f"{hourly} / {hourly_max}" if hourly_max else str(hourly)

        win.check_limits_row.set_subtitle(
            translate(
                "ui.preferences.general.nexus_api.status_limits", daily=daily_str, hourly=hourly_str
            )
        )

        body_lines = [
            translate(
                "ui.preferences.general.nexus_api.limits_dialog_user",
                user=user,
                membership=membership,
            ),
            translate("ui.preferences.general.nexus_api.limits_dialog_daily", daily=daily_str),
            translate("ui.preferences.general.nexus_api.limits_dialog_hourly", hourly=hourly_str),
        ]
        body_text = "\n".join(body_lines)

        if hasattr(Adw, "AlertDialog"):
            dialog = Adw.AlertDialog.new(
                translate("ui.preferences.general.nexus_api.limits_dialog_title"),
                body_text,
            )
            dialog.add_response("ok", translate("ui.common.ok"))
            dialog.present(win)
        else:
            dialog = Adw.MessageDialog(
                heading=translate("ui.preferences.general.nexus_api.limits_dialog_title"),
                body=body_text,
            )
            dialog.set_transient_for(win)
            dialog.add_response("ok", translate("ui.common.ok"))
            dialog.present()

    def _error(err: Exception):
        if getattr(win, "_closed", False):
            return
        btn.set_sensitive(True)
        err_msg = str(err)
        toast = make_plain_toast(
            translate("ui.preferences.general.nexus_api.limits_dialog_error", error=err_msg)
        )
        win.add_toast(toast)

    run_in_background(_task, _success, _error)


def on_select_dl_dir(win: Any, btn: Gtk.Button) -> None:
    """Launch the folder selection dialog for downloads."""
    dialog = Gtk.FileDialog(
        title=translate("ui.preferences.general.directories.select_downloads_dialog")
    )
    dialog.select_folder(win, None, win.on_dl_dir_selected)


def _has_active_deployments_for_global_roots(
    win: Any,
    *,
    checking_downloads: bool,
    checking_staging: bool,
    db: Any = None,
) -> bool:
    """Return True if changing a global storage root would disturb active mods or downloads."""
    from dunamodmanager.core.downloader import downloader
    from dunamodmanager.core.models.enums import DownloadStatus, ModStatus
    from dunamodmanager.core.plugins.models import has_active_deployments
    from dunamodmanager.core.plugins.registry import plugin_registry

    if checking_downloads:
        active_dl_statuses = {
            DownloadStatus.QUEUED,
            DownloadStatus.DOWNLOADING,
            DownloadStatus.PAUSED,
        }
        for job in downloader.get_jobs():
            if job.status in active_dl_statuses and not getattr(job, "cancelled", False):
                return True

    if win is not None and db is None:
        manager = getattr(win, "manager", None)
        db = getattr(manager, "db", None)
    global_staging_resolved = config.staging_root.resolve(strict=False)

    for plugin in plugin_registry.get_all_plugins():
        domain = plugin.domain_name
        uses_global_staging = (
            plugin.staging_root is None
            or Path(plugin.staging_root).resolve(strict=False) == global_staging_resolved
        )
        if checking_staging and not uses_global_staging and not checking_downloads:
            continue
        if db is not None and hasattr(db, "get_local_file_candidates"):
            try:
                files = db.get_local_file_candidates(domain)
                if isinstance(files, list) and any(
                    isinstance(f, dict)
                    and f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    for f in files
                ):
                    return True
            except Exception as err:
                logger.warning("Could not query active mods for %s: %s", domain, err)
                return True
        if plugin.deployment_root is not None:
            try:
                game_staging = config.get_game_staging_dir(domain, create=False)
                if has_active_deployments(game_staging, plugin.deployment_root):
                    return True
            except Exception as err:
                logger.warning("Could not inspect staging manifests for %s: %s", domain, err)
                return True
    return False


def _check_library_root_change(
    *,
    db: Any,
    downloaded_mods_root: Path | None = None,
    staging_root: Path | None = None,
) -> str | None:
    """Validate a proposed global library root change without touching UI widgets.

    Returns a localized rejection message if the change must be blocked, else None.
    """
    from dunamodmanager.core.config import validate_library_roots
    from dunamodmanager.core.plugins.registry import plugin_registry

    current_dl = config.downloaded_mods_root
    current_st = config.staging_root
    new_dl = downloaded_mods_root if downloaded_mods_root is not None else current_dl
    new_st = staging_root if staging_root is not None else current_st
    try:
        validate_library_roots(
            new_dl,
            new_st,
            config_dir=config.config_dir,
            data_dir=config.data_dir,
            plugins=plugin_registry.get_all_plugins(),
        )
    except ValueError as err:
        logger.warning("Rejected invalid library root selection: %s", err)
        return str(err)

    dl_changed = downloaded_mods_root is not None and (
        downloaded_mods_root.resolve(strict=False) != current_dl.resolve(strict=False)
    )
    st_changed = staging_root is not None and (
        staging_root.resolve(strict=False) != current_st.resolve(strict=False)
    )
    if (dl_changed or st_changed) and _has_active_deployments_for_global_roots(
        None, checking_downloads=dl_changed, checking_staging=st_changed, db=db
    ):
        key = (
            "ui.preferences.general.directories.cannot_change_downloads_active_mods"
            if dl_changed
            else "ui.preferences.general.directories.cannot_change_staging_active_mods"
        )
        msg = translate(key)
        logger.warning("Rejected global library root change: %s", msg)
        return msg
    return None


def _validate_and_apply_library_root(
    win: Any,
    *,
    downloaded_mods_root: Path | None = None,
    staging_root: Path | None = None,
) -> bool:
    manager = getattr(win, "manager", None)
    db = getattr(manager, "db", None)
    rejection = _check_library_root_change(
        db=db,
        downloaded_mods_root=downloaded_mods_root,
        staging_root=staging_root,
    )
    if rejection is not None:
        if hasattr(win, "add_toast"):
            win.add_toast(make_plain_toast(rejection, timeout=6))
        return False
    return True


def _apply_library_root_selection(
    win: Any,
    path: Path,
    *,
    is_downloads: bool,
) -> None:
    """Validate a selected global library root off the main loop and apply it on callback."""
    from dunamodmanager.core.events import LibraryRootsChanged, event_bus

    manager = getattr(win, "manager", None)
    db = getattr(manager, "db", None)
    dl_arg = path if is_downloads else None
    st_arg = None if is_downloads else path
    rejection_key = (
        "ui.preferences.general.directories.cannot_change_downloads_active_mods"
        if is_downloads
        else "ui.preferences.general.directories.cannot_change_staging_active_mods"
    )

    def _task() -> str | None:
        return _check_library_root_change(
            db=db,
            downloaded_mods_root=dl_arg,
            staging_root=st_arg,
        )

    def _on_success(rejection: str | None) -> None:
        if getattr(win, "_closed", False):
            return
        if rejection is not None:
            if hasattr(win, "add_toast"):
                win.add_toast(make_plain_toast(rejection, timeout=6))
            return
        if is_downloads:
            previous = config.downloaded_mods_root
            config.downloaded_mods_root = path
            if _save_settings_with_feedback(win):
                win.dl_row.set_subtitle(str(path))
                event_bus.publish(LibraryRootsChanged())
            else:
                config.downloaded_mods_root = previous
        else:
            previous = config.staging_root
            config.staging_root = path
            if _save_settings_with_feedback(win):
                win.st_row.set_subtitle(str(path))
                event_bus.publish(LibraryRootsChanged())
            else:
                config.staging_root = previous

    def _on_error(err: Exception) -> None:
        logger.warning("Failed to validate global library root change: %s", err)
        if getattr(win, "_closed", False):
            return
        if hasattr(win, "add_toast"):
            win.add_toast(make_plain_toast(translate(rejection_key), timeout=6))

    run_in_background(_task, _on_success, _on_error)


def on_dl_dir_selected(
    win: Any,
    dialog: Gtk.FileDialog,
    result: Gio.AsyncResult,  # type: ignore
) -> None:
    """Handle the result of the downloads folder selection."""
    try:
        folder = dialog.select_folder_finish(result)
        if folder and (folder_path := folder.get_path()):
            _apply_library_root_selection(win, Path(folder_path), is_downloads=True)
    except GLib.Error as e:
        logger.debug("Folder selection dialog cancelled or error: %s", e)


def on_select_st_dir(win: Any, btn: Gtk.Button) -> None:
    """Launch the folder selection dialog for staging."""
    dialog = Gtk.FileDialog(
        title=translate("ui.preferences.general.directories.select_staging_dialog")
    )
    dialog.select_folder(win, None, win.on_st_dir_selected)


def on_st_dir_selected(
    win: Any,
    dialog: Gtk.FileDialog,
    result: Gio.AsyncResult,  # type: ignore
) -> None:
    """Handle the result of the staging folder selection."""
    try:
        folder = dialog.select_folder_finish(result)
        if folder and (folder_path := folder.get_path()):
            _apply_library_root_selection(win, Path(folder_path), is_downloads=False)
    except GLib.Error as e:
        logger.debug("Staging folder selection dialog cancelled or error: %s", e)


def rebuild_steam_libs_rows(win: Any) -> None:
    """Rebuilds the list of Steam library rows in the General page asynchronously."""
    if not hasattr(win, "steam_libs_group"):
        return

    if not hasattr(win, "_steam_lib_rows"):
        win._steam_lib_rows = []

    if not hasattr(win, "_add_steam_lib_row"):
        add_lib_row = make_plain_action_row(
            title=translate("ui.preferences.general.steam_libraries.add_library_title"),
            subtitle=translate("ui.preferences.general.steam_libraries.add_library_subtitle"),
        )
        add_lib_btn = Gtk.Button(
            label=translate("ui.preferences.general.steam_libraries.add_library_button")
        )
        add_lib_btn.set_size_request(100, -1)
        add_lib_btn.set_valign(Gtk.Align.CENTER)

        def _on_add_lib_finish(
            file_dlg: Gtk.FileDialog,
            result: Gio.AsyncResult,
        ) -> None:
            try:
                folder = file_dlg.select_folder_finish(result)
                if folder:
                    folder_path = folder.get_path()
                    if folder_path and folder_path not in config.custom_steam_libraries:
                        config.custom_steam_libraries.append(folder_path)
                        _save_settings_with_feedback(win)
                        win._rebuild_steam_libs_rows()
            except Exception as e:
                logger.debug("Add custom steam library error: %s", e)

        def _on_add_lib_clicked(_b: Gtk.Button) -> None:
            file_dlg = Gtk.FileDialog(
                title=translate("ui.preferences.general.steam_libraries.select_library_dialog")
            )
            file_dlg.select_folder(win, None, _on_add_lib_finish)

        add_lib_btn.connect("clicked", _on_add_lib_clicked)
        add_lib_row.add_suffix(add_lib_btn)
        win._add_steam_lib_row = add_lib_row
        win.steam_libs_group.add(add_lib_row)

    if not hasattr(win, "_rescan_steam_lib_row"):
        rescan_row = make_plain_action_row(
            title=translate("ui.preferences.general.steam_libraries.rescan_title"),
            subtitle=translate("ui.preferences.general.steam_libraries.rescan_subtitle"),
        )
        rescan_btn = icons.create_symbolic_button(
            icons.REFRESH,
            tooltip_text=translate("ui.preferences.general.steam_libraries.rescan_button"),
        )
        rescan_btn.set_valign(Gtk.Align.CENTER)

        def _on_rescan_clicked(_b: Gtk.Button) -> None:
            if config.ignored_steam_libraries:
                config.ignored_steam_libraries.clear()
                _save_settings_with_feedback(win)
            win._rebuild_steam_libs_rows()

        rescan_btn.connect("clicked", _on_rescan_clicked)
        rescan_row.add_suffix(rescan_btn)
        win._rescan_steam_lib_row = rescan_row
        win.steam_libs_group.add(rescan_row)

    scan_gen = getattr(win, "_steam_scan_gen", 0) + 1
    win._steam_scan_gen = scan_gen

    def _task() -> list[Path]:
        try:
            return find_steam_libraries(include_ignored=False)
        except Exception as e:
            logger.debug("Async steam library scan error: %s", e)
            return []

    def _apply(libs: list[Path]) -> None:
        if getattr(win, "_closed", False) or scan_gen != getattr(win, "_steam_scan_gen", 0):
            return
        # Remove only dynamic library rows
        for r in win._steam_lib_rows:
            try:
                win.steam_libs_group.remove(r)
            except Exception as e:
                logger.debug("Failed to remove steam lib row: %s", e)
        win._steam_lib_rows.clear()

        # Add new library rows
        for lib in libs:
            lib_str = str(lib)
            is_custom = lib_str in getattr(config, "custom_steam_libraries", [])
            badge = (
                translate("ui.preferences.general.steam_libraries.custom_badge")
                if is_custom
                else translate("ui.preferences.general.steam_libraries.system_badge")
            )
            row = make_plain_action_row(
                title=lib.name,
                subtitle=f"{lib_str} ({badge})",
            )
            remove_btn = icons.create_symbolic_button(
                icons.DELETE,
                css_classes=("destructive-action",),
                tooltip_text=translate("ui.preferences.general.steam_libraries.remove_button"),
            )
            remove_btn.set_valign(Gtk.Align.CENTER)

            def _on_remove(_btn: Gtk.Button, path_val=lib_str, custom=is_custom) -> None:
                if custom:
                    if path_val in config.custom_steam_libraries:
                        config.custom_steam_libraries.remove(path_val)
                else:
                    if path_val not in config.ignored_steam_libraries:
                        config.ignored_steam_libraries.append(path_val)
                _save_settings_with_feedback(win)
                win._rebuild_steam_libs_rows()

            remove_btn.connect("clicked", _on_remove)
            row.add_suffix(remove_btn)
            win.steam_libs_group.add(row)
            win._steam_lib_rows.append(row)

        # Keep action rows at the end by moving them if needed
        if hasattr(win, "_add_steam_lib_row"):
            try:
                win.steam_libs_group.remove(win._add_steam_lib_row)
            except Exception as e:
                logger.debug("Failed to reposition add_steam_lib_row: %s", e)
            win.steam_libs_group.add(win._add_steam_lib_row)
        if hasattr(win, "_rescan_steam_lib_row"):
            try:
                win.steam_libs_group.remove(win._rescan_steam_lib_row)
            except Exception as e:
                logger.debug("Failed to reposition rescan_steam_lib_row: %s", e)
            win.steam_libs_group.add(win._rescan_steam_lib_row)

    run_in_background(_task, _apply, None)
