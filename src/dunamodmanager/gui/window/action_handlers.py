from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from gi.repository import Gio, GLib, Gtk

from dunamodmanager.gui.help_window import HelpWindow
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.preferences import PreferencesWindow
from dunamodmanager.gui.utils.markup import make_plain_toast

if TYPE_CHECKING:
    from dunamodmanager.core.events import DownloadCompleted, ModVersionSwitched


class MainWindowActionsMixin:
    """Action dispatch wrappers delegating from MainWindow to specialized controllers."""

    def _on_download_completed(self, ev: DownloadCompleted) -> None:
        self.mod_actions._on_download_completed(ev)

    def _on_mod_version_switched(self, ev: ModVersionSwitched) -> None:
        self.mod_actions._on_mod_version_switched(ev)

    def on_add_local_version(self, action: Any, param: Any) -> None:
        self.mod_actions.on_add_local_version(action, param)

    def on_add_mod_archive(self, action: Any = None, param: Any = None) -> None:
        self.mod_actions.on_add_mod_archive(action, param)

    def on_add_mod_folder(self, action: Any = None, param: Any = None) -> None:
        self.mod_actions.on_add_mod_folder(action, param)

    def on_add_mod_github(self, action: Any = None, param: Any = None) -> Any:
        return self.mod_actions.on_add_mod_github(action, param)

    def on_add_mod_thunderstore(self, action: Any = None, param: Any = None) -> Any:
        return self.mod_actions.on_add_mod_thunderstore(action, param)

    def check_for_updates_async(
        self,
        is_scheduled: bool = False,
        is_manual_button: bool = False,
    ) -> None:
        self.update_checker.check_for_updates_async(
            is_scheduled=is_scheduled,
            is_manual_button=is_manual_button,
        )

    def on_check_updates_clicked(self, _btn: Any = None) -> None:
        self.update_checker.on_check_updates_clicked(_btn)

    def on_launch_game_clicked(self, _btn: Any = None) -> None:
        self.game_launcher.on_launch_game_clicked(_btn)

    def on_play_clicked(self, _btn: Any = None) -> None:
        self.on_launch_game_clicked(_btn)

    def on_launch_game_target(self, action, param) -> None:
        self.game_launcher.on_launch_game_target(action, param)

    def on_select_launch_target(self, action, param) -> None:
        self.game_launcher.on_select_launch_target(action, param)

    def on_launch_game_with_target(self, action, param) -> None:
        self.game_launcher.on_launch_game_with_target(action, param)

    def on_browse_game_dir(self, action, param) -> None:
        self.game_launcher.on_browse_game_dir(action, param)

    def on_browse_game_staging(self, action, param) -> None:
        self.game_launcher.on_browse_game_staging(action, param)

    def on_browse_game_downloads(self, action, param) -> None:
        self.game_launcher.on_browse_game_downloads(action, param)

    def on_open_game_logs(self, action, param) -> None:
        self.game_launcher.on_open_game_logs(action, param)

    def on_verify_clicked(self, _btn: Any = None) -> None:
        self.game_launcher.on_verify_clicked(_btn)

    def on_check_game_updates_target(self, action, param) -> None:
        self.update_checker.on_check_game_updates_target(action, param)

    def on_scan_game_target(self, action, param) -> None:
        self.game_launcher.on_scan_game_target(action, param)

    def on_verify_game_target(self, action, param) -> None:
        self.game_launcher.on_verify_game_target(action, param)

    def _on_repair_dialog_finished(
        self, game_name: str, repair_ids: list[str], ignore_ids: list[str]
    ) -> None:
        self.game_launcher._on_repair_dialog_finished(game_name, repair_ids, ignore_ids)

    def on_check_integrity_mod(self, action, param) -> None:
        self.game_launcher.on_check_integrity_mod(action, param)

    def on_repair_mod(self, action, param) -> None:
        self.game_launcher.on_repair_mod(action, param)

    def on_ignore_repair_mod(self, action, param) -> None:
        self.game_launcher.on_ignore_repair_mod(action, param)

    def on_game_preferences_target(self, action, param) -> None:
        self.game_launcher.on_game_preferences_target(action, param)

    def on_delete_game_profile_target(self, _action: Gio.SimpleAction, param: GLib.Variant) -> None:
        if not self._subscriptions_cleaned:
            self.game_switcher_pane.confirm_delete_game_profile(param.get_string())

    def on_open_game_nexus(self, action, param) -> None:
        self.game_launcher.on_open_game_nexus(action, param)

    def on_open_game_thunderstore(self, action, param) -> None:
        self.game_launcher.on_open_game_thunderstore(action, param)

    def on_check_update_mod(self, action, param) -> None:
        self.update_checker.on_check_update_mod(action, param)

    def on_update_mod(self, action, param) -> None:
        self.update_checker.on_update_mod(action, param)

    def _open_update_urls(self, items: list[ModItem]) -> None:
        self.update_checker.open_update_urls(items)

    def on_browse_staged(self, action, param) -> None:
        self.mod_actions.on_browse_staged(action, param)

    def on_show_dl(self, action, param) -> None:
        self.mod_actions.on_show_dl(action, param)

    def on_open_mod_page(self, action, param) -> None:
        self.mod_actions.on_open_mod_page(action, param)

    def on_open_author_page(self, action, param) -> None:
        self.mod_actions.on_open_author_page(action, param)

    def on_open_category_page(self, action, param) -> None:
        self.mod_actions.on_open_category_page(action, param)

    def on_open_deployment_health(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string() if param else None
        if hasattr(self, "open_deployment_health"):
            self.open_deployment_health(mod_uid=mod_uid)

    def on_view_dependency_graph(self, action: Any, param: Any) -> None:
        self.mod_actions.on_view_dependency_graph(action, param)

    def on_edit_dependencies_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_edit_dependencies_mod(action, param)

    def on_open_properties_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_open_properties_mod(action, param)

    def on_show_dependents_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_show_dependents_mod(action, param)

    def set_dependents_filter(self, item: Any) -> None:
        self.mod_actions.set_dependents_filter(item)

    def _on_clear_dependent_filter_clicked(self, _btn: Any = None) -> None:
        self.mod_actions.on_clear_dependent_filter_clicked(_btn)

    def on_batch_assign_requirements(self, action: Any, param: Any) -> None:
        self.mod_actions.on_batch_assign_requirements(action, param)

    def update_mod_tags_in_place(self, mod_uid: str, tags: list[dict[str, Any]]) -> None:
        self.mod_sync.update_mod_tags_in_place(mod_uid, tags)

    def update_multiple_mod_tags_in_place(
        self, mod_tags_map: dict[str, list[dict[str, Any]]]
    ) -> None:
        self.mod_sync.update_multiple_mod_tags_in_place(mod_tags_map)

    def on_manage_tags_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_manage_tags_mod(action, param)

    def on_batch_add_tags_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_batch_add_tags_mod(action, param)

    def on_batch_remove_tags_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_batch_remove_tags_mod(action, param)

    def on_toggle_ignore_updates_mod(self, action: Any, param: Any) -> None:
        self.update_checker.on_toggle_ignore_updates_mod(action, param)

    def on_fetch_requirements_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_fetch_requirements_mod(action, param)

    def on_remove_requirements_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_remove_requirements_mod(action, param)

    def on_endorse_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_endorse_mod(action, param)

    def on_abstain_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_abstain_mod(action, param)

    def on_track_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_track_mod(action, param)

    def on_untrack_mod(self, action: Any, param: Any) -> None:
        self.mod_actions.on_untrack_mod(action, param)

    def _calculate_mod_sizes(self, item: ModItem) -> tuple[int, int]:
        return self.mod_actions._calculate_mod_sizes(item)

    def _confirm_active_dependents_impact(
        self,
        game_name: str,
        target_mod_uids: list[str],
        action_verb: str,
        on_confirmed: Callable[[], None],
        target_file_names: set[str] | list[str] | None = None,
    ) -> None:
        self.mod_actions._confirm_active_dependents_impact(
            game_name,
            target_mod_uids,
            action_verb,
            on_confirmed,
            target_file_names=target_file_names,
        )

    def on_delete_mod(self, action, param) -> None:
        self.mod_actions.on_delete_mod(action, param)

    def on_delete_file(self, action, param) -> None:
        self.mod_actions.on_delete_file(action, param)

    def on_delete_other_versions(self, action, param) -> None:
        self.mod_actions.on_delete_other_versions(action, param)

    def on_scan_game(self, action, param) -> None:
        self.game_launcher.on_scan_game(action, param)

    def get_mod_item_by_id(self, mod_uid: str):
        return self.mod_sync.get_mod_item_by_id(mod_uid)

    def on_stage_mod(self, action, param) -> None:
        self.mod_actions.on_stage_mod(action, param)

    def on_unstage_mod(self, action, param) -> None:
        self.mod_actions.on_unstage_mod(action, param)

    def on_enable_mod(self, action, param) -> None:
        self.mod_actions.on_enable_mod(action, param)

    def _check_structure_and_enable(
        self,
        game_name: str,
        valid_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
        force_refresh: bool = False,
    ) -> None:
        if pending_no_deployable:
            self.mod_actions._check_structure_and_enable(
                game_name,
                valid_items,
                pending_no_deployable=pending_no_deployable,
                force_refresh=force_refresh,
            )
        else:
            self.mod_actions._check_structure_and_enable(
                game_name, valid_items, force_refresh=force_refresh
            )

    def _unstage_items(self, game_name: str, items: list[ModItem]) -> None:
        self.mod_actions._unstage_items(game_name, items)

    def _show_post_batch_review_dialog(
        self,
        game_name: str,
        successful: list[ModItem],
        failed: list[tuple[ModItem, Any]],
        non_deployable: list[tuple[ModItem, list[str]]],
    ) -> None:
        self.mod_actions._show_post_batch_review_dialog(
            game_name, successful, failed, non_deployable
        )

    def _process_fomod_queue(
        self,
        game_name: str,
        fomod_queue: list[ModItem],
        remaining_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
    ) -> None:
        if pending_no_deployable:
            self.mod_actions._process_fomod_queue(
                game_name,
                fomod_queue,
                remaining_items,
                pending_no_deployable=pending_no_deployable,
            )
        else:
            self.mod_actions._process_fomod_queue(game_name, fomod_queue, remaining_items)

    def _check_dependencies_and_proceed(
        self,
        game_name: str,
        valid_items: list[ModItem],
        on_proceed: Any,
    ) -> None:
        self.mod_actions._check_dependencies_and_proceed(game_name, valid_items, on_proceed)

    def _do_enable_items(
        self,
        game_name: str,
        valid_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
    ) -> None:
        if pending_no_deployable:
            self.mod_actions._do_enable_items(
                game_name, valid_items, pending_no_deployable=pending_no_deployable
            )
        else:
            self.mod_actions._do_enable_items(game_name, valid_items)

    def on_disable_mod(self, action, param) -> None:
        self.mod_actions.on_disable_mod(action, param)

    def on_preferences_action(self, action: Gio.SimpleAction | None, param) -> None:
        self._open_preferences()

    def _open_game_config(self, game_name: str | None = None) -> None:
        if self._subscriptions_cleaned:
            return
        param = GLib.Variant.new_string(game_name) if game_name else None
        self.game_launcher.on_game_preferences_target(None, param)

    def _open_preferences(self) -> None:
        if self._subscriptions_cleaned:
            return
        transient_for = self if isinstance(self, Gtk.Window) else None
        pref_win = PreferencesWindow.open(
            transient_for=transient_for, manager=self.manager, appearance=self.appearance
        )
        if pref_win:
            if self._preferences_close_handler and self._preferences_close_handler[0] is pref_win:
                return
            self._disconnect_preferences_close_handler()

            def _on_close(_window: Gtk.Window) -> bool:
                self._disconnect_preferences_close_handler()
                self._setup_scheduled_updates()
                return False

            self._preferences_close_handler = (
                pref_win,
                pref_win.connect("close-request", _on_close),
            )

    def _disconnect_preferences_close_handler(self) -> None:
        handler = self._preferences_close_handler
        if handler is not None:
            self._preferences_close_handler = None
            window, handler_id = handler
            if window.handler_is_connected(handler_id):
                window.disconnect(handler_id)

    def on_check_dmm_updates(
        self, action: Gio.SimpleAction | None = None, param: Any = None
    ) -> None:
        """Triggers a manual check for Duna Mod Manager application updates."""
        if hasattr(self, "update_checker"):
            self.update_checker.check_for_dmm_updates_async(manual=True)

    def on_open_wiki_docs(self, action: Gio.SimpleAction | None = None, param: Any = None) -> None:
        """Opens in-app wiki documentation reader."""
        from dunamodmanager.gui.wiki_help_window import WikiHelpWindow

        transient_for = self if isinstance(self, Gtk.Window) else None
        WikiHelpWindow.open(transient_for=transient_for)

    def on_help_action(self, action: Gio.SimpleAction | None, param) -> None:
        transient_for = self if isinstance(self, Gtk.Window) else None
        HelpWindow.open(transient_for=transient_for)

    _language_generation = 0

    def on_change_language(self, action: Gio.SimpleAction, new_state: Any) -> None:
        loc = new_state.get_string() if hasattr(new_state, "get_string") else str(new_state)
        from dunamodmanager.core.config import config
        from dunamodmanager.core.i18n import (
            _default_manager,
            get_locale_display_name,
            set_locale,
            translate,
        )
        from dunamodmanager.gui.utils.async_helpers import run_in_background
        from dunamodmanager.gui.wiki_help_window import WikiHelpWindow

        self._language_generation += 1
        generation = self._language_generation

        def failed(_error: Exception) -> None:
            if generation == self._language_generation:
                self.toast_overlay.add_toast(
                    make_plain_toast(translate("ui.preferences.general.save_failed_toast"))
                )

        def saved(ok: bool) -> None:
            if generation != self._language_generation:
                return
            if not ok:
                failed(OSError("Could not persist language"))
                return
            msg = translate("ui.toasts.language_changed", lang=get_locale_display_name(loc))
            self.toast_overlay.add_toast(make_plain_toast(msg))

        def publish(_result: None) -> None:
            if generation != self._language_generation:
                return
            set_locale(loc)
            action.set_state(new_state)
            run_in_background(config.prepare_locale_save(loc), saved, failed)
            from dunamodmanager.gui.window.pane_lifecycle import get_mounted_pane

            modding_tools = get_mounted_pane(self, "modding_tools", "_modding_tools_pane")
            if modding_tools is not None:
                modding_tools.refresh_language()
            troubleshoot = get_mounted_pane(self, "troubleshoot", "troubleshoot_pane")
            if troubleshoot is not None:
                troubleshoot.refresh_language()
            if WikiHelpWindow._instance is not None:
                WikiHelpWindow._instance.refresh_language()
            if HelpWindow._instance is not None:
                HelpWindow._instance.refresh_language()

        def load_failed(_error: Exception) -> None:
            if generation == self._language_generation:
                self.toast_overlay.add_toast(
                    make_plain_toast(translate("ui.toasts.language_load_failed"))
                )

        run_in_background(lambda: _default_manager.prepare_switch(loc), publish, load_failed)
