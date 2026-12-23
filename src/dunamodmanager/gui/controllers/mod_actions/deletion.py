from __future__ import annotations

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

logger = logging.getLogger(__name__)


class DeletionActionsMixin(ControllerAccessMixin):
    """Actions for mod and file deletion workflows."""

    def on_delete_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = self._resolve_target_items(mod_uid)
        if not valid_items:
            return

        game_name = get_active_game_id()

        body = translate_plural(
            "ui.controllers.mod_actions.deletion.confirm_delete_body", len(valid_items)
        )
        if len(valid_items) == 1:
            body = f"{valid_items[0].title}\n\n{body}"
        if getattr(self.window, "is_viewing_inactive_profile", False):
            affects = translate("ui.controllers.mod_actions.deletion.archive_affects_all_profiles")
            body = f"{body}\n\n{affects}"

        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.deletion.confirm_delete_heading"),
            body,
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.common.delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(dlg, response):
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            if response == "delete":
                mod_uids = [it.mod_uid for it in valid_items if it.mod_uid]
                file_names: set[str] = set()
                for it in valid_items:
                    if getattr(it, "active_file_name", None):
                        file_names.add(it.active_file_name)
                    for f in getattr(it, "files", []) or []:
                        if isinstance(f, dict) and f.get("file_name"):
                            file_names.add(f["file_name"])

                def _do_execute_delete():
                    if not is_window_game_current(self.window, game_name, get_active_game_id()):
                        return
                    self._begin_busy()
                    self.window.selection_model.unselect_all()
                    self.window.details_pane.bind_item(None)
                    if hasattr(self.window, "col_scroll"):
                        self.window.col_scroll.grab_focus()

                    def _task():
                        manager = self.manager
                        return manager.delete_mods_batch(game_name, valid_items)

                    def _success(result):
                        self._end_busy()
                        if not is_window_game_current(self.window, game_name, get_active_game_id()):
                            return
                        self.window.load_mods_from_db(immediate=True)
                        if result.successful:
                            self.show_toast(
                                translate_plural(
                                    "ui.controllers.mod_actions.deletion.deleted_count",
                                    len(result.successful),
                                )
                            )
                        if result.failed:
                            err_msg = ", ".join(
                                f"{getattr(it, 'title', str(it))}: {err}"
                                for it, err in result.failed
                            )
                            self.show_toast(
                                translate(
                                    "ui.controllers.mod_actions.deletion.failed_delete",
                                    error=err_msg,
                                )
                            )

                    def _error(err):
                        self._end_busy()
                        if not is_window_game_current(self.window, game_name, get_active_game_id()):
                            return
                        self.show_toast(
                            translate(
                                "ui.controllers.mod_actions.deletion.failed_delete",
                                error=str(err),
                            )
                        )

                    run_in_background(_task, _success, _error)

                self.window._confirm_active_dependents_impact(
                    game_name, mod_uids, "delete", _do_execute_delete, target_file_names=file_names
                )

        dialog.connect("response", on_response)
        dialog.present(self.window)

    def on_delete_file(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = [i for i in self._resolve_target_items(mod_uid) if i.active_file_name]
        if not valid_items:
            return

        game_name = get_active_game_id()

        body = translate_plural(
            "ui.controllers.mod_actions.deletion.confirm_delete_file_body", len(valid_items)
        )
        if len(valid_items) == 1:
            target = valid_items[0]
            body = f"{target.title} ({target.active_file_name})\n\n{body}"
        if getattr(self.window, "is_viewing_inactive_profile", False):
            affects = translate("ui.controllers.mod_actions.deletion.archive_affects_all_profiles")
            body = f"{body}\n\n{affects}"

        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.deletion.confirm_delete_file_heading"),
            body,
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response("delete", translate("ui.common.delete"))
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(dlg, response):
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            if response == "delete":
                mod_uids = [it.mod_uid for it in valid_items if it.mod_uid]
                file_names = {it.active_file_name for it in valid_items if it.active_file_name}

                def _do_execute_delete_file():
                    if not is_window_game_current(self.window, game_name, get_active_game_id()):
                        return
                    self._begin_busy()
                    self.window.selection_model.unselect_all()
                    self.window.details_pane.bind_item(None)
                    if hasattr(self.window, "col_scroll"):
                        self.window.col_scroll.grab_focus()

                    def _task():
                        manager = self.manager
                        for it in valid_items:
                            manager.delete_local_file(
                                game_name,
                                it.active_file_name,
                                it.mod_uid,
                                it.title,
                            )

                    def _success(_):
                        self._end_busy()
                        if not is_window_game_current(self.window, game_name, get_active_game_id()):
                            return
                        self.window.load_mods_from_db(immediate=True)
                        self.show_toast(
                            translate_plural(
                                "ui.controllers.mod_actions.deletion.deleted_file_count",
                                len(valid_items),
                            )
                        )

                    def _error(err):
                        self._end_busy()
                        if not is_window_game_current(self.window, game_name, get_active_game_id()):
                            return
                        self.show_toast(
                            translate(
                                "ui.controllers.mod_actions.deletion.failed_delete_files",
                                error=str(err),
                            )
                        )

                    run_in_background(_task, _success, _error)

                self.window._confirm_active_dependents_impact(
                    game_name,
                    mod_uids,
                    "delete",
                    _do_execute_delete_file,
                    target_file_names=file_names,
                )

        dialog.connect("response", on_response)
        dialog.present(self.window)

    def on_delete_other_versions(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = [
            i
            for i in self._resolve_target_items(mod_uid)
            if len(i.files) > 1 and i.active_file_name
        ]
        if not valid_items:
            self.show_toast(translate("ui.controllers.mod_actions.deletion.no_other_versions"))
            return

        game_name = get_active_game_id()

        body = translate_plural(
            "ui.controllers.mod_actions.deletion.confirm_delete_other_versions_body",
            len(valid_items),
        )
        if len(valid_items) == 1:
            body = f"{valid_items[0].title}\n\n{body}"
        if getattr(self.window, "is_viewing_inactive_profile", False):
            affects = translate("ui.controllers.mod_actions.deletion.archive_affects_all_profiles")
            body = f"{body}\n\n{affects}"

        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.deletion.confirm_delete_other_versions_heading"),
            body,
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        dialog.add_response(
            "delete",
            translate("ui.controllers.mod_actions.deletion.delete_other_versions_btn"),
        )
        dialog.set_response_appearance("delete", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_response(dlg, response):
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            if response == "delete":
                self._begin_busy()
                self.window.selection_model.unselect_all()
                self.window.details_pane.bind_item(None)
                if hasattr(self.window, "col_scroll"):
                    self.window.col_scroll.grab_focus()

                def _task():
                    manager = self.manager
                    total_deleted = 0
                    for it in valid_items:
                        deleted = manager.delete_other_versions(
                            game_name,
                            it.mod_uid,
                            it.title,
                            it.active_file_name,
                        )
                        total_deleted += len(deleted)
                    return total_deleted

                def _success(count):
                    self._end_busy()
                    if not is_window_game_current(self.window, game_name, get_active_game_id()):
                        return
                    self.window.load_mods_from_db(immediate=True)
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.deletion.deleted_other_versions_count",
                            count,
                        )
                    )

                def _error(err):
                    self._end_busy()
                    if not is_window_game_current(self.window, game_name, get_active_game_id()):
                        return
                    self.window.load_mods_from_db(immediate=True)
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.deletion.failed_delete_other_versions",
                            error=str(err),
                        )
                    )

                run_in_background(_task, _success, _error)

        dialog.connect("response", on_response)
        dialog.present(self.window)
