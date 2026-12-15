from __future__ import annotations

import logging
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

logger = logging.getLogger(__name__)


class TagsActionsMixin(ControllerAccessMixin):
    """Actions for managing and batch-modifying mod tags."""

    def _tags_context_current(self, game_name: str) -> bool:
        return is_window_game_current(self.window, game_name, get_active_game_id())

    def on_manage_tags_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        mod_uid = str(item.mod_uid) if item.mod_uid else target_id
        mod_name = item.title
        game_name = get_active_game_id()
        from dunamodmanager.gui.tags_dialog import TagsDialog

        def _on_tags_updated_cb():
            if not self._tags_context_current(game_name):
                return

            def _load():
                return self.manager.get_tags_for_mod(game_name, mod_uid)

            def _update(tags):
                if self._tags_context_current(game_name):
                    self.window.update_mod_tags_in_place(mod_uid, tags)

            run_in_background(_load, _update)

        TagsDialog.open(
            game_name=game_name,
            manager=self.manager,
            mod_uid=mod_uid,
            mod_title=mod_name,
            parent_window=self.window,
            on_tags_updated=_on_tags_updated_cb,
        )

    def on_batch_add_tags_mod(self, action: Any, param: Any) -> None:
        selected_mods = self.window._get_selected_mods()
        if not selected_mods:
            return
        mod_uids = [str(m.mod_uid) for m in selected_mods if getattr(m, "mod_uid", None)]
        if not mod_uids:
            return
        logger.info("Opening TagsDialog for batch tagging on %d mods: %s", len(mod_uids), mod_uids)
        game_name = get_active_game_id()
        from dunamodmanager.gui.tags_dialog import TagsDialog

        def _on_tags_updated_cb():
            if not self._tags_context_current(game_name):
                return

            def _load():
                all_tags_map = self.manager.get_all_mod_tags(game_name, include_internal=True)
                return {m_id: all_tags_map.get(m_id, []) for m_id in mod_uids}

            def _update(tags):
                if self._tags_context_current(game_name):
                    self.window.update_multiple_mod_tags_in_place(tags)

            run_in_background(_load, _update)

        TagsDialog.open(
            game_name=game_name,
            manager=self.manager,
            mod_uids=mod_uids,
            parent_window=self.window,
            on_tags_updated=_on_tags_updated_cb,
        )

    def on_batch_remove_tags_mod(self, action: Any, param: Any) -> None:
        tag_name = param.get_string()
        selected_mods = self.window._get_selected_mods()
        if not selected_mods:
            return
        game_name = get_active_game_id()
        mod_uids = [str(m.mod_uid) for m in selected_mods if getattr(m, "mod_uid", None)]
        if not mod_uids or not self._tags_context_current(game_name):
            return

        def _task():
            all_tags = self.manager.get_tags(game_name)
            matching_tag = next((t for t in all_tags if str(t.get("name")) == tag_name), None)
            if not matching_tag:
                return None
            self.manager.remove_mod_tags_batch(game_name, mod_uids, str(matching_tag["tag_id"]))
            all_tags_map = self.manager.get_all_mod_tags(game_name, include_internal=True)
            return {m_id: all_tags_map.get(m_id, []) for m_id in mod_uids}

        def _success(target_map):
            if target_map is None or not self._tags_context_current(game_name):
                return
            self.window.update_multiple_mod_tags_in_place(target_map)
            self.show_toast(
                translate_plural(
                    "ui.controllers.mod_actions.tags.removed_tag_from_mods",
                    len(mod_uids),
                    tag=tag_name,
                )
            )

        def _error(err):
            if not self._tags_context_current(game_name):
                return
            logger.error("Failed to batch remove tag '%s': %s", tag_name, err)
            self.show_toast(
                translate("ui.controllers.mod_actions.tags.remove_failed", error=str(err))
            )

        run_in_background(_task, _success, _error)
