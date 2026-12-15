from __future__ import annotations

import logging
import threading
from typing import Any

import gi

gi.require_version("Gtk", "4.0")
from gi.repository import GLib, Gtk

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

logger = logging.getLogger(__name__)


class DependencyActionsMixin(ControllerAccessMixin):
    """Actions for mod requirements, dependency graph, and dependent filtering."""

    def on_sync_all_requirements(self, _btn: Gtk.Button | None = None) -> None:
        """Fetch/Update requirements for all local mods with mod IDs."""
        game_name = get_active_game_id()
        if (
            not game_name
            or self.window._subscriptions_cleaned
            or self.window._requirement_sync is not None
        ):
            return
        self.window._start_spinner()
        self.show_toast(translate("ui.main_window.toasts.fetching_requirements"))

        cancel_token = threading.Event()
        self.window._requirement_sync = cancel_token

        def _is_current() -> bool:
            return (
                not self.window._subscriptions_cleaned
                and self.window._requirement_sync is cancel_token
                and get_active_game_id() == game_name
            )

        def _settle() -> bool:
            if not _is_current():
                return False
            self.window._requirement_sync = None
            self.window._stop_spinner()
            if cancel_token.is_set():
                self.window.finish_batch_task(
                    "requirements",
                    translate("ui.controllers.mod_actions.dependencies.fetch_cancelled"),
                )
                return False
            return True

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            def _update() -> bool:
                if _is_current() and not cancel_token.is_set():
                    self.window.update_batch_task("requirements", cur, tot, item_name)
                return GLib.SOURCE_REMOVE

            if not cancel_token.is_set():
                GLib.idle_add(_update)

        self.window.start_batch_task(
            "requirements",
            translate("ui.main_window.toasts.fetching_requirements_task"),
            0,
            cancel_token=cancel_token,
        )

        def _task() -> tuple[int, int, Any]:
            if cancel_token.is_set():
                return 0, 0, []
            return self.manager.fetch_all_requirements(
                game_name, progress_cb=_on_progress, cancel_token=cancel_token
            )

        def _success(res: tuple[int, int, Any]) -> None:
            if not _settle():
                return
            success_cnt, fail_cnt, _ = res
            if fail_cnt > 0:
                summary = translate(
                    "ui.main_window.toasts.task_synced_partial",
                    default=f"{success_cnt} synced, {fail_cnt} failed",
                    success=success_cnt,
                    failed=fail_cnt,
                )
                self.show_toast(
                    translate(
                        "ui.main_window.toasts.requirements_synced_partial",
                        default=f"Requirements synced: {success_cnt} updated, {fail_cnt} failed",
                        success=success_cnt,
                        failed=fail_cnt,
                    )
                )
            else:
                summary = translate(
                    "ui.main_window.toasts.task_synced_success",
                    default=f"{success_cnt} requirements synced",
                    count=success_cnt,
                )
                self.show_toast(
                    translate_plural(
                        "ui.main_window.toasts.requirements_synced_success",
                        count=success_cnt,
                    )
                )
            self.window.finish_batch_task("requirements", summary)
            self.window.filter_panel._filter_cached_sets = None
            self.window._build_filter_panel_content()
            self.window.filter.changed(Gtk.FilterChange.DIFFERENT)
            for i in range(self.window.list_store.get_n_items()):
                it = self.window.list_store.get_item(i)
                if isinstance(it, ModItem):
                    it.invalidate_requirements_cache()
            if self.window.details_pane:
                self.window.details_pane.refresh_requirements()

        def _error(err: Exception) -> None:
            if not _settle():
                return
            logger.error(
                "Failed to sync requirements for %s: %s",
                game_name,
                err,
                exc_info=True,
            )
            self.window.finish_batch_task(
                "requirements",
                translate("ui.main_window.toasts.task_sync_failed"),
            )
            self.show_toast(
                translate(
                    "ui.main_window.toasts.sync_requirements_failed",
                    default=f"Failed to sync requirements: {err}",
                    error=str(err),
                )
            )

        run_in_background(_task, _success, _error)

    def on_fetch_requirements_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        valid_items = [i for i in self._resolve_target_items(target_id) if i.mod_uid]
        if not valid_items:
            self.show_toast(translate("ui.controllers.mod_actions.dependencies.no_valid_nexus_id"))
            return

        syncable_items = [i for i in valid_items if i.is_nexus or i.is_thunderstore]
        if not syncable_items:
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.dependencies.no_nexus_mods_to_fetch",
                    default=(
                        "Selected mod(s) do not have a supported upstream requirements source."
                    ),
                )
            )
            return

        game_name = get_active_game_id()
        if (
            not self._requirements_context_current(game_name)
            or self.window._requirement_sync is not None
        ):
            return
        candidates = {str(item.mod_uid): item.title for item in syncable_items}
        manager = self.manager
        cancel_token = threading.Event()
        self.window._requirement_sync = cancel_token
        self.window._start_spinner()
        self.window.start_batch_task(
            "requirements",
            translate("ui.main_window.toasts.fetching_requirements_task"),
            0,
            cancel_token=cancel_token,
        )

        def _current() -> bool:
            return (
                self._requirements_context_current(game_name)
                and self.window._requirement_sync is cancel_token
            )

        def _progress(current: int, total: int, title: str) -> bool:
            if _current() and not cancel_token.is_set():
                if current == 1:
                    message = (
                        translate(
                            "ui.controllers.mod_actions.dependencies.fetching_single", title=title
                        )
                        if total == 1
                        else translate_plural(
                            "ui.controllers.mod_actions.dependencies.fetching_multiple", total
                        )
                    )
                    self.show_toast(message)
                self.window.update_batch_task("requirements", current, total, title)
            return GLib.SOURCE_REMOVE

        def _worker() -> tuple[list[str], list[str]]:
            if cancel_token.is_set():
                return [], []
            synced = self._get_synced_requirement_ids(game_name, list(candidates), cancel_token)
            pending = [mid for mid in candidates if mid not in synced]
            successful = []
            for index, mid in enumerate(pending, 1):
                if cancel_token.is_set():
                    break
                GLib.idle_add(_progress, index, len(pending), candidates[mid])
                try:
                    result = manager.fetch_and_store_mod_requirements(
                        game_name, mid, overwrite_overrides=False
                    )
                except Exception:
                    logger.exception("Failed to fetch requirements for mod %s", mid)
                else:
                    if isinstance(result, dict) and result.get("error"):
                        continue
                    successful.append(mid)
            return pending, successful

        def _settle() -> bool:
            if not _current():
                return False
            self.window._requirement_sync = None
            self.window._stop_spinner()
            return True

        def _success(result: tuple[list[str], list[str]]) -> None:
            if not _settle():
                return
            if cancel_token.is_set():
                key = "ui.controllers.mod_actions.dependencies.fetch_cancelled"
                message = translate(key)
                self.window.finish_batch_task("requirements", message)
                self.show_toast(message)
                return
            pending, successful = result
            if not pending:
                message = translate("ui.controllers.mod_actions.dependencies.already_recorded")
            elif len(pending) == len(successful) == 1:
                message = translate(
                    "ui.controllers.mod_actions.dependencies.fetch_success_single",
                    title=candidates[successful[0]],
                )
            else:
                message = translate(
                    "ui.controllers.mod_actions.dependencies.fetch_success_multiple",
                    success=len(successful),
                    total=len(pending),
                )
            self.window.finish_batch_task("requirements", message, len(successful) == len(pending))
            self.show_toast(message)
            self._refresh_requirement_items(syncable_items, successful, synced=True)

        def _error(err: Exception) -> None:
            if not _settle():
                return
            message = translate(
                "ui.controllers.mod_actions.dependencies.fetch_cancelled"
                if cancel_token.is_set()
                else "ui.main_window.toasts.task_sync_failed"
            )
            self.window.finish_batch_task("requirements", message, success=False)
            self.show_toast(message)

        run_in_background(_worker, _success, _error)

    def _requirements_context_current(self, game_name: str) -> bool:
        return is_window_game_current(self.window, game_name, get_active_game_id())

    def _get_synced_requirement_ids(
        self, game_name: str, mod_ids: list[str], cancel_token: threading.Event | None = None
    ) -> set[str]:
        try:
            result = self.manager.get_synced_mod_uids(game_name, mod_ids)
            if isinstance(result, (set, list, tuple)):
                return set(result)
        except Exception as err:
            logger.debug("Batch synced mod lookup failed, falling back: %s", err)
        synced_ids = set()
        for mid in mod_ids:
            if cancel_token is not None and cancel_token.is_set():
                break
            if self.manager.has_mod_requirements_synced(game_name, mid):
                synced_ids.add(mid)
        return synced_ids

    def _refresh_requirement_items(
        self, items: list[ModItem], affected_ids: list[str], *, synced: bool
    ) -> None:
        affected = set(affected_ids)
        for item in items:
            if str(item.mod_uid) in affected:
                item.invalidate_requirements_cache()
                item.has_requirements_synced = synced
        pane = self.window.details_pane
        if pane and pane.current_item and str(pane.current_item.mod_uid) in affected:
            pane.refresh_requirements()

    def on_remove_requirements_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        items = self._resolve_target_items(target_id)

        game_name = get_active_game_id()
        candidates = {str(item.mod_uid): item.title for item in items if item.mod_uid}
        if not candidates or not self._requirements_context_current(game_name):
            return

        def _removing(removable: list[str]) -> bool:
            if self._requirements_context_current(game_name):
                message = (
                    translate(
                        "ui.controllers.mod_actions.dependencies.removing_single",
                        title=candidates[removable[0]],
                    )
                    if len(removable) == 1
                    else translate_plural(
                        "ui.controllers.mod_actions.dependencies.removing_multiple",
                        len(removable),
                    )
                )
                self.show_toast(message)
            return GLib.SOURCE_REMOVE

        def _task() -> list[str]:
            synced_ids = self._get_synced_requirement_ids(game_name, list(candidates))
            removable = [mid for mid in candidates if mid in synced_ids]
            if removable:
                GLib.idle_add(_removing, removable)
                self.manager.delete_mod_requirements_batch(game_name, removable)
            return removable

        def _on_success(removed: list[str]) -> None:
            if not self._requirements_context_current(game_name):
                return
            if not removed:
                message = translate("ui.controllers.mod_actions.dependencies.no_records_found")
            elif len(removed) == 1:
                message = translate(
                    "ui.controllers.mod_actions.dependencies.remove_success_single",
                    title=candidates[removed[0]],
                )
            else:
                message = translate_plural(
                    "ui.controllers.mod_actions.dependencies.remove_success_multiple", len(removed)
                )
            self.show_toast(message)
            self._refresh_requirement_items(items, removed, synced=False)

        def _on_error(err: Exception) -> None:
            if self._requirements_context_current(game_name):
                self.show_toast(translate("ui.controllers.mod_actions.dependencies.remove_failed"))

        run_in_background(_task, _on_success, _on_error)

    def on_view_dependency_graph(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        mod_uid = str(item.mod_uid) if item and item.mod_uid else target_id
        game_name = get_active_game_id()
        from dunamodmanager.gui.dependency_graph import DependencyGraphWindow

        DependencyGraphWindow.open(
            game_name,
            self.manager,
            focus_mod_uid=mod_uid,
            parent_window=self.window,
        )

    def on_edit_dependencies_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        from dunamodmanager.gui.mod_details import ModPropertiesWindow

        ModPropertiesWindow.open(item, transient_for=self.window, default_tab="dependencies")

    def on_show_dependents_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        item = self.window._get_mod_item_by_id(target_id)
        if not item or not item.mod_uid:
            return
        self.window.set_dependents_filter(item)

    def set_dependents_filter(self, item: Any) -> None:
        """Filter mod list down to dependents of a specific mod."""
        if not item or not item.mod_uid:
            return
        if hasattr(self.window, "_show_filters_pane"):
            self.window._show_filters_pane()
        if hasattr(self.window, "filter_panel"):
            self.window.filter_panel.set_dependency_filter(
                str(item.mod_uid), item=item, include=True
            )
        mod_title = item.title or f"Mod #{item.mod_uid}"
        self.show_toast(
            translate(
                "ui.controllers.mod_actions.dependencies.filtering_dependents",
                title=mod_title,
            )
        )

    def on_clear_dependent_filter_clicked(self, _btn: Any = None) -> None:
        if hasattr(self.window, "filter_panel"):
            self.window.filter_panel.clear_dependency_filters()
        self.window.filter.changed(Gtk.FilterChange.DIFFERENT)

    def on_batch_assign_requirements(self, action: Any, param: Any) -> None:
        selected = self.window._get_selected_mods()
        if not selected:
            return
        from dunamodmanager.gui.batch_requirements_dialog import (
            BatchAssignRequirementsDialog,
        )

        g_name = get_active_game_id()

        def _on_assigned() -> None:
            if self._requirements_context_current(g_name):
                self.show_toast(
                    translate_plural(
                        "ui.controllers.mod_actions.dependencies.assigned_requirements",
                        len(selected),
                    )
                )

        dlg = BatchAssignRequirementsDialog(
            parent=self.window,
            game_name=g_name,
            target_mods=selected,
            manager=self.manager,
            on_assigned=_on_assigned,
        )
        dlg.present()

    def update_mod_ignored_state(self, mod_uid: str, ignored: bool) -> None:
        """Update in-memory update_ignored state for a mod."""
        target_id = str(mod_uid).strip()
        if not target_id or not hasattr(self.window, "selection_model"):
            return
        n = self.window.selection_model.get_n_items()
        for i in range(n):
            item = self.window.selection_model.get_item(i)
            if item and (
                str(getattr(item, "mod_uid", "") or "").strip() == target_id
                or str(getattr(item, "group_id", "") or "").strip() == target_id
            ):
                item.update_ignored = ignored
                break
