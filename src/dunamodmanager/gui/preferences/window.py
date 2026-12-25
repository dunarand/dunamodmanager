"""Main Preferences window coordinating all modular preference pages."""

import logging
from typing import Any

from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.appearance import AppearanceController
from dunamodmanager.gui.utils.async_helpers import run_in_background
from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
from dunamodmanager.gui.utils.markup import make_plain_toast

from . import behavior_page, general_page, logging_page, mod_list_columns, reset_page
from .appearance_page import AppearancePage

logger = logging.getLogger(__name__)


class PreferencesWindow(Adw.Window):
    """Preferences window for dunamodmanager."""

    _instance: Any = None

    @classmethod
    def open(
        cls,
        transient_for: Gtk.Window | None = None,
        manager: Any = None,
        **kwargs: Any,
    ) -> Any:
        """Open or focus the singleton PreferencesWindow instance."""
        if cls._instance is not None:
            inst = cls._instance
            if transient_for:
                inst.set_transient_for(transient_for)
            inst.present()
            return inst

        win = cls(transient_for=transient_for, manager=manager, **kwargs)
        win.present()
        return win

    def __init__(
        self,
        manager: Any = None,
        *,
        appearance: AppearanceController | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._owns_manager = manager is None
        self._appearance_controller = appearance
        self._owns_appearance = appearance is None
        self._appearance_controls: AppearancePage | None = None
        self._closed = False
        self._persistence_action_in_flight = False
        self._unsub_persistence: Any = None
        if manager is not None:
            self.manager = manager
        else:
            from dunamodmanager.core.manager import ModManager

            self.manager = ModManager()

        PreferencesWindow._instance = self
        self.connect("close-request", self._on_preferences_close)
        self.connect("destroy", self._on_preferences_close)
        self.set_title(translate("ui.preferences.title"))
        self.set_default_size(700, 620)
        self.set_size_request(520, 400)
        bind_escape_to_close(self)

        self._toast_overlay = Adw.ToastOverlay()
        self._toolbar_view = Adw.ToolbarView()
        self._view_stack = Adw.ViewStack()
        self._header_bar = Adw.HeaderBar()
        self._view_switcher = Adw.ViewSwitcher(
            stack=self._view_stack,
            policy=Adw.ViewSwitcherPolicy.NARROW,
        )
        self._header_bar.set_title_widget(self._view_switcher)
        self._toolbar_view.add_top_bar(self._header_bar)
        self._persistence_banner = Adw.Banner(revealed=False)
        self._persistence_banner.connect("button-clicked", self._on_persistence_banner_clicked)
        self._toolbar_view.add_top_bar(self._persistence_banner)
        self._toolbar_view.set_content(self._view_stack)
        self._toast_overlay.set_child(self._toolbar_view)
        self.set_content(self._toast_overlay)

        # ── 1. General Page ───────────────────────────────────────────────────
        self.general_page = Adw.PreferencesPage(
            title=translate("ui.preferences.tabs.general"),
            icon_name=icons.SETTINGS,
        )
        self.add(self.general_page)

        self.appearance_page = Adw.PreferencesPage(
            title=translate("ui.preferences.tabs.appearance"),
            icon_name=icons.CHART_THEME,
        )
        self.add(self.appearance_page)

        # ── 2. Behavior Page (Lazy) ───────────────────────────────────────────
        self.behavior_page = Adw.PreferencesPage(
            title=translate("ui.preferences.tabs.behavior"),
            icon_name=icons.PREFERENCES_BEHAVIOR,
        )
        self.add(self.behavior_page)

        # ── 3. Logging Page (Lazy) ────────────────────────────────────────────
        self.logging_page = Adw.PreferencesPage(
            title=translate("ui.preferences.tabs.logging"),
            icon_name=icons.APP_LOGS,
        )
        self.add(self.logging_page)

        # ── 4. Reset Page (Lazy) ──────────────────────────────────────────────
        self.reset_page = Adw.PreferencesPage(
            title=translate("ui.preferences.tabs.reset"),
            icon_name=icons.RESTORE_DEFAULTS,
        )
        self.add(self.reset_page)

        self._behavior_built = False
        self._logging_built = False
        self._reset_built = False

        self._build_general_page()
        self._view_stack.connect("notify::visible-child", self._on_visible_page_changed)
        self._unsub_persistence = config.add_persistence_listener(
            self._on_persistence_state_changed
        )
        self._refresh_persistence_banner()

    def add(self, page: Adw.PreferencesPage) -> None:
        """Add a preferences page to the view stack."""
        self._view_stack.add_titled_with_icon(
            page,
            page.get_name() or page.get_title() or str(id(page)),
            page.get_title() or "",
            page.get_icon_name() or "",
        )

    def get_visible_page(self) -> Gtk.Widget | None:
        """Return the currently visible preferences page."""
        return self._view_stack.get_visible_child()

    def add_toast(self, toast: Adw.Toast) -> None:
        """Display a toast in the window's toast overlay."""
        self._toast_overlay.add_toast(toast)

    def _on_persistence_state_changed(self) -> None:
        GLib.idle_add(self._refresh_persistence_banner)

    def _refresh_persistence_banner(self) -> bool:
        if self._closed:
            return GLib.SOURCE_REMOVE
        if config.settings_load_failed or config.state.load_failed:
            self._persistence_banner.set_title(
                translate("ui.preferences.persistence.load_failed_banner")
            )
            self._persistence_banner.set_button_label(
                translate("ui.preferences.persistence.reload_button")
            )
            self._persistence_banner.set_revealed(True)
        elif config.get_persistence_errors():
            self._persistence_banner.set_title(
                translate("ui.preferences.persistence.save_failed_banner")
            )
            self._persistence_banner.set_button_label(translate("ui.common.retry"))
            self._persistence_banner.set_revealed(True)
        else:
            self._persistence_banner.set_revealed(False)
        return GLib.SOURCE_REMOVE

    def _on_persistence_banner_clicked(self, _banner: Adw.Banner) -> None:
        if self._closed or self._persistence_action_in_flight:
            return
        self._persistence_action_in_flight = True
        is_reload = config.settings_load_failed or config.state.load_failed

        def _task() -> bool:
            if is_reload:
                return config.reload_after_persistence_error()
            return config.retry_failed_saves()

        def _on_done(ok: bool) -> None:
            self._persistence_action_in_flight = False
            if self._closed:
                return
            self._refresh_persistence_banner()
            if is_reload:
                key = (
                    "ui.preferences.persistence.reload_succeeded_toast"
                    if ok
                    else "ui.preferences.persistence.reload_failed_toast"
                )
                self.add_toast(make_plain_toast(translate(key)))
            elif not ok:
                self.add_toast(
                    make_plain_toast(translate("ui.preferences.persistence.retry_failed_toast"))
                )

        def _on_error(err: Exception) -> None:
            self._persistence_action_in_flight = False
            logger.error("Preferences persistence recovery action failed: %s", err, exc_info=True)
            if self._closed:
                return
            self._refresh_persistence_banner()
            key = (
                "ui.preferences.persistence.reload_failed_toast"
                if is_reload
                else "ui.preferences.persistence.retry_failed_toast"
            )
            self.add_toast(make_plain_toast(translate(key)))

        run_in_background(_task, _on_done, _on_error)

    def _on_visible_page_changed(self, _win: Any, _pspec: Any) -> None:
        """Constructs preference pages on demand when their tab becomes active."""
        curr = self.get_visible_page()
        if curr == self.appearance_page and self._appearance_controls is None:
            if self._appearance_controller is None:
                self._appearance_controller = AppearanceController(config)
            self._appearance_controls = AppearancePage(self, self._appearance_controller)
            mod_list_columns.build_columns_group(self)
        elif curr == self.behavior_page and not self._behavior_built:
            self._build_behavior_page()
        elif curr == self.logging_page and not self._logging_built:
            self._build_logging_page()
        elif curr == self.reset_page and not self._reset_built:
            self._build_reset_page()

    def destroy(self) -> None:
        self._on_preferences_close(self)
        super().destroy()

    def _on_preferences_close(self, _win: Any) -> bool:
        if self._closed:
            return False
        self._closed = True
        if self._unsub_persistence is not None:
            self._unsub_persistence()
            self._unsub_persistence = None
        if self._appearance_controls is not None:
            self._appearance_controls.close()
        if self._owns_appearance and self._appearance_controller is not None:
            self._appearance_controller.close()
        deferred_close = general_page.cleanup_and_flush_general_page(
            self, close_manager_after=self._owns_manager
        )
        if PreferencesWindow._instance is self:
            PreferencesWindow._instance = None
        if self._owns_manager and not deferred_close:
            self.manager.close()
        return False

    # ── Page Builders ─────────────────────────────────────────────────────────

    def _build_general_page(self) -> None:
        """Builds the General preferences page."""
        general_page.build_general_page(self)

    build_general_page = _build_general_page

    def _build_behavior_page(self) -> None:
        """Builds the Behavior preferences page lazily."""
        behavior_page.build_behavior_page(self)

    build_behavior_page = _build_behavior_page

    def _build_logging_page(self) -> None:
        """Builds the Logging preferences page lazily."""
        logging_page.build_logging_page(self)

    build_logging_page = _build_logging_page

    def _build_reset_page(self) -> None:
        """Builds the Reset preferences page lazily."""
        reset_page.build_reset_page(self)

    build_reset_page = _build_reset_page

    # ── General Page Methods ──────────────────────────────────────────────────

    def on_api_key_changed(self, entry: Adw.PasswordEntryRow, pspec: Any) -> None:
        general_page.on_api_key_changed(self, entry, pspec)

    def on_github_token_changed(self, entry: Adw.PasswordEntryRow, pspec: Any) -> None:
        general_page.on_github_token_changed(self, entry, pspec)

    def on_check_api_limits(self, btn: Gtk.Button) -> None:
        general_page.on_check_api_limits(self, btn)

    def on_select_dl_dir(self, btn: Gtk.Button) -> None:
        general_page.on_select_dl_dir(self, btn)

    def on_dl_dir_selected(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,  # type: ignore
    ) -> None:
        general_page.on_dl_dir_selected(self, dialog, result)

    def on_select_st_dir(self, btn: Gtk.Button) -> None:
        general_page.on_select_st_dir(self, btn)

    def on_st_dir_selected(
        self,
        dialog: Gtk.FileDialog,
        result: Gio.AsyncResult,  # type: ignore
    ) -> None:
        general_page.on_st_dir_selected(self, dialog, result)

    def _rebuild_steam_libs_rows(self) -> None:
        general_page.rebuild_steam_libs_rows(self)

    def _rebuild_columns_list(self) -> None:
        mod_list_columns.rebuild_columns_list(self)

    def _move_column(self, idx: int, direction: int) -> None:
        mod_list_columns.reorder_column_drag(self, idx, idx + direction)

    def _reorder_column_drag(self, src_idx: int, dest_idx: int) -> None:
        mod_list_columns.reorder_column_drag(self, src_idx, dest_idx)

    # ── Behavior Page Methods ─────────────────────────────────────────────────

    def on_focus_downloads_changed(self, switch: Any, param: Any) -> None:
        behavior_page.on_focus_downloads_changed(self, switch, param)

    def on_smart_update_switch_changed(self, switch: Adw.SwitchRow, param: object) -> None:
        behavior_page.on_smart_update_switch_changed(self, switch, param)

    def on_smart_update_value_changed(self, spin: Gtk.SpinButton) -> None:
        behavior_page.on_smart_update_value_changed(self, spin)

    def on_smart_update_unit_changed(self, dropdown: Gtk.DropDown, param: object) -> None:
        behavior_page.on_smart_update_unit_changed(self, dropdown, param)

    def _update_scheduled_interval_subtitle(self) -> None:
        behavior_page.update_scheduled_interval_subtitle(self)

    def on_smart_scheduled_switch_changed(self, switch: Adw.SwitchRow, param: object) -> None:
        behavior_page.on_smart_scheduled_switch_changed(self, switch, param)

    def on_smart_interval_value_changed(self, spin: Gtk.SpinButton) -> None:
        behavior_page.on_smart_interval_value_changed(self, spin)

    def on_smart_skip_older_switch_changed(self, switch: Adw.SwitchRow, param: object) -> None:
        behavior_page.on_smart_skip_older_switch_changed(self, switch, param)

    def on_smart_skip_unstaged_switch_changed(self, switch: Adw.SwitchRow, param: object) -> None:
        behavior_page.on_smart_skip_unstaged_switch_changed(self, switch, param)

    def on_fetch_missing_requirements(self, btn: Gtk.Button) -> None:
        behavior_page.on_fetch_missing_requirements(self, btn)

    def on_fetch_all_requirements(self, btn: Gtk.Button) -> None:
        behavior_page.on_fetch_all_requirements(self, btn)

    def _rebuild_keyword_rows(self) -> None:
        behavior_page.rebuild_keyword_rows(self)

    def _update_keyword_subtitle(self) -> None:
        behavior_page.update_keyword_subtitle(self)

    def _notify_graph_and_main_windows(self) -> None:
        behavior_page.notify_graph_and_main_windows(self)

    def _on_edit_keyword_dialog(self, old_pat: str) -> None:
        behavior_page.on_edit_keyword_dialog(self, old_pat)

    def _on_manage_ignored_updates_clicked(self, btn: Gtk.Button) -> None:
        behavior_page.on_manage_ignored_updates_clicked(self, btn)

    # ── Logging Page Methods ──────────────────────────────────────────────────

    def on_debug_memory_changed(self, switch: Adw.SwitchRow, param: object) -> None:
        logging_page.on_debug_memory_changed(self, switch, param)

    def on_clear_logs(self, btn: Gtk.Button) -> None:
        logging_page.on_clear_logs(self, btn)

    def on_log_retention_changed(self, combo: Adw.ComboRow, param: object) -> None:
        logging_page.on_log_retention_changed(self, combo, param)

    # ── Reset Page Methods ────────────────────────────────────────────────────

    def _confirm_two_step_action(
        self,
        first_heading: str,
        first_body: str,
        first_action_label: str,
        second_heading: str,
        second_body: str,
        second_action_label: str,
        on_confirmed: Any,
    ) -> None:
        reset_page.confirm_two_step_action(
            self,
            first_heading,
            first_body,
            first_action_label,
            second_heading,
            second_body,
            second_action_label,
            on_confirmed,
        )

    def on_reset_mods_db(self, btn: Gtk.Button) -> None:
        reset_page.on_reset_mods_db(self, btn)

    def on_reset_dependency_db(self, btn: Gtk.Button) -> None:
        reset_page.on_reset_dependency_db(self, btn)

    def on_reset_download_history(self, btn: Gtk.Button) -> None:
        reset_page.on_reset_download_history(self, btn)
