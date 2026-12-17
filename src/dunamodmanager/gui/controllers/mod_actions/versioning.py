from __future__ import annotations

import logging
from typing import Any

from dunamodmanager.core.events import ModVersionSwitched
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

logger = logging.getLogger(__name__)


class VersionActionsMixin(ControllerAccessMixin):
    """Actions for mod version switching and event synchronization."""

    def on_set_active_version(self, action: Any, param: Any) -> None:
        mod_uid = param.get_child_value(0).get_string()
        file_name = param.get_child_value(1).get_string()
        item = self.window.get_mod_item_by_id(mod_uid)
        if item:
            if file_name and item.active_file_name == file_name:
                return
            self.window.on_version_changed(item, file_name)

    def on_version_changed(self, item: ModItem, new_file_name: str) -> None:
        """Handle when the user selects a new version from the dropdown."""
        if not new_file_name or item.active_file_name == new_file_name:
            return

        game_name = get_active_game_id()
        manager = self.manager
        prev_status = getattr(item, "active_status", None) or getattr(item, "status", "")
        prev_file = item.active_file_name
        mod_uid, title = item.mod_uid, item.title
        version_gens = getattr(self, "_version_switch_gens", None)
        if version_gens is None:
            version_gens = {}
            self._version_switch_gens = version_gens
        switch_key = (game_name, str(mod_uid))
        switch_gen = version_gens.get(switch_key, 0) + 1
        version_gens[switch_key] = switch_gen

        def _task():
            return manager.set_active_version(
                game_name,
                mod_uid,
                title,
                new_file_name,
                previous_status=prev_status,
                previous_file=prev_file,
            )

        def _success(res):
            self._end_busy()
            if (
                not is_window_game_current(self.window, game_name, get_active_game_id())
                or version_gens.get(switch_key) != switch_gen
            ):
                return
            if isinstance(res, dict):
                prev_f = res.get("previous_file")
                if prev_f and prev_f != new_file_name:
                    prev_st = res.get("previous_status")
                    if not prev_st or prev_st == ModStatus.ENABLED:
                        prev_st = ModStatus.DOWNLOADED
                    item.update_file_status(prev_f, prev_st)
                new_f = res.get("active_file")
                new_st = res.get("status", ModStatus.DOWNLOADED)
                if new_f:
                    item.update_file_status(new_f, new_st)
                self.window._refresh_item_inplace(
                    item,
                    new_file_name=new_file_name,
                    new_status=new_st,
                    replaced_files=res.get("replaced_files"),
                )
            else:
                self.window._refresh_item_inplace(item, new_file_name=new_file_name)

        def _error(err):
            self._end_busy()
            if (
                not is_window_game_current(self.window, game_name, get_active_game_id())
                or version_gens.get(switch_key) != switch_gen
            ):
                return
            self.show_toast(
                translate("ui.controllers.mod_actions.versioning.change_failed", error=str(err))
            )

        self._begin_busy()
        run_in_background(_task, _success, _error)

    def _on_mod_version_switched(self, ev: ModVersionSwitched) -> None:
        """Handle auto-switched mod version event."""
        if getattr(self.window, "_subscriptions_cleaned", False) is True:
            return
        if ev.success:
            if getattr(ev, "recipe_drift", False):
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.versioning.auto_switched_drift",
                        title=ev.title,
                        file=ev.new_file_name,
                        reason=getattr(ev, "drift_reason", "")
                        or translate("ui.controllers.mod_actions.versioning.default_drift_reason"),
                    )
                )
            else:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.versioning.auto_switched",
                        title=ev.title,
                        file=ev.new_file_name,
                        status=ev.status,
                    )
                )
            if not is_window_game_current(
                self.window, get_game_domain(ev.game_id), get_game_domain(get_active_game_id())
            ):
                return
            item = self.window._get_mod_item_by_id(ev.mod_uid)
            if item:
                self.window.reload_mod_item(ev.mod_uid)
            else:
                self.window.load_mods_from_db()
            pane = getattr(self.window, "details_pane", None)
            if pane and pane.current_item and str(pane.current_item.mod_uid) == str(ev.mod_uid):
                pane.bind_item(pane.current_item)
        else:
            if ev.reason:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.versioning.update_notice",
                        title=ev.title,
                        reason=ev.reason,
                    )
                )
