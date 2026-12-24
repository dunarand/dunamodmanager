from __future__ import annotations

import concurrent.futures
import errno
import logging
import os
import threading
import time
import uuid
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib

from dunamodmanager.core.archive import InvalidArchiveError, RarExtractorUnavailableError
from dunamodmanager.core.fomod import (
    FOMODFileInstall,
    parse_fomod,
    read_fomod_file_states,
)
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.i18n.markup import sanitize_display_text
from dunamodmanager.core.models import ModStatus, ToolDeploymentStrategy
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.batch_mod_service import BatchResult
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.services.recipe_plan import encode_literal_exclusion
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.utils.atomic_io import atomic_write_text
from dunamodmanager.core.utils.fs import safe_rmtree
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    get_config,
    run_in_background,
)
from dunamodmanager.gui.fomod_dialog import FOMODInstallerDialog
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.async_helpers import is_window_game_current
from dunamodmanager.gui.utils.bethesda_confirmation import (
    BethesdaDependencyConfirmation,
    BethesdaDependencyConfirmationError,
)
from dunamodmanager.gui.utils.markup import make_plain_toast
from dunamodmanager.gui.utils.mod_action_eligibility import state_actions_for_mod

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)


def _describe_staging_error(error: Exception) -> str:
    if isinstance(error, RarExtractorUnavailableError):
        return translate("ui.controllers.mod_actions.lifecycle.staging_rar_extractor_missing")
    if isinstance(error, InvalidArchiveError):
        return translate("ui.controllers.mod_actions.lifecycle.staging_archive_damaged")
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return translate("ui.controllers.mod_actions.lifecycle.staging_disk_full")
    return str(error)


def _resolve_active_profile_id(manager: Any, game_name: str) -> str:
    """Resolve the active profile identifier for a game from a background worker."""
    if not hasattr(manager, "get_active_profile"):
        return ""
    active_prof = manager.get_active_profile(game_name)
    if not isinstance(active_prof, dict):
        return ""
    profile_id = active_prof.get("profile_id") or active_prof.get("id")
    return str(profile_id) if profile_id else ""


def _make_throttled_progress(
    window: MainWindow,
    game_name: str,
    task_id: str,
    cancel_token: threading.Event,
    interval: float = 0.05,
) -> Callable[[int, int, str], None]:
    last_time = 0.0

    def _on_progress(cur: int, tot: int, item_name: str) -> None:
        nonlocal last_time
        now = time.monotonic()
        if tot > 0 and cur < tot and (now - last_time) < interval:
            return
        last_time = now

        def _update() -> bool:
            if not cancel_token.is_set() and is_window_game_current(
                window, game_name, get_active_game_id()
            ):
                window.update_batch_task(task_id, cur, tot, item_name)
            return GLib.SOURCE_REMOVE

        if not cancel_token.is_set():
            GLib.idle_add(_update)

    return _on_progress


_UNSET: Any = object()


def _build_staging_recipe(
    *,
    domain: str,
    mod_uid: str,
    title: str,
    file_name: str,
    profile_id: str,
    base_recipe: StagingRecipe | None,
    recipe_type: RecipeType = RecipeType.FILE_FILTER,
    root_subfolder: Any = _UNSET,
    excluded_patterns: Any = _UNSET,
    fomod_selections: Any = _UNSET,
    fomod_flags: Any = _UNSET,
) -> StagingRecipe:
    recipe = StagingRecipe(
        game_id=domain,
        mod_uid=mod_uid,
        variant_key=StagingRecipe.make_variant_key(title, file_name),
        profile_id=profile_id,
        recipe_type=recipe_type,
        root_subfolder=(
            (base_recipe.root_subfolder if base_recipe else None)
            if root_subfolder is _UNSET
            else root_subfolder
        ),
        folder_mappings=dict(base_recipe.folder_mappings) if base_recipe else {},
        excluded_patterns=(
            (list(base_recipe.excluded_patterns) if base_recipe else [])
            if excluded_patterns is _UNSET
            else excluded_patterns
        ),
        fomod_selections=(
            (
                dict(base_recipe.fomod_selections)
                if (base_recipe and base_recipe.fomod_selections is not None)
                else None
            )
            if fomod_selections is _UNSET
            else fomod_selections
        ),
        fomod_flags=(
            (
                dict(base_recipe.fomod_flags)
                if (base_recipe and base_recipe.fomod_flags is not None)
                else {}
            )
            if fomod_flags is _UNSET
            else (fomod_flags or {})
        ),
        fomod_group_selections=(
            [dict(entry) for entry in base_recipe.fomod_group_selections]
            if (base_recipe and base_recipe.fomod_group_selections is not None)
            else None
        ),
        custom_managed_files=list(base_recipe.custom_managed_files) if base_recipe else [],
        source_archive_name=file_name or (base_recipe.source_archive_name if base_recipe else ""),
        auto_transform_id=None,
    )
    recipe.recipe_type = recipe.derive_recipe_type()
    return recipe


class LifecycleActionsMixin(ControllerAccessMixin):
    """Actions for mod lifecycle (enable, disable, stage, unstage, FOMOD, dependencies)."""

    _bethesda_confirmations: set[BethesdaDependencyConfirmation]

    _collision_debounce_source_id: int = 0

    def _lifecycle_context_current(self, game_name: str) -> bool:
        return is_window_game_current(self.window, game_name, get_active_game_id())

    def _live_deployment_context_current(self, game_name: str) -> bool:
        return (
            self._lifecycle_context_current(game_name)
            and getattr(self.window, "is_viewing_inactive_profile", False) is not True
        )

    def _resolve_lifecycle_items(self, target_id: str, action_name: str) -> list[ModItem]:
        valid_items = [i for i in self._resolve_target_items(target_id) if i.active_file_name]
        if target_id == "BATCH":
            inactive = bool(getattr(self.window, "is_viewing_inactive_profile", False))
            valid_items = [
                i for i in valid_items if action_name in state_actions_for_mod(i, inactive)
            ]
        return valid_items

    def _apply_draft_status(self, valid_items: list[ModItem], status: ModStatus) -> None:
        draft_session = getattr(self.window, "profile_draft_session", None)
        for it in valid_items:
            if draft_session:
                draft_session.set_status(it.active_file_name or "", status, mod_uid=str(it.mod_uid))
            it.active_status = status
            it.status = status
            self.window._refresh_item_inplace(it, new_status=status)
        if hasattr(self.window, "update_profile_viewing_banner_dirty"):
            self.window.update_profile_viewing_banner_dirty()

    def on_enable_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = self._resolve_lifecycle_items(mod_uid, "enable")
        if not valid_items:
            return

        # Invalidate cached issues for all items being enabled so fresh disk state is evaluated
        for it in valid_items:
            try:
                it.cached_issues = None
            except Exception as e:
                logger.debug("Failed resetting cached_issues on item: %s", e)

        game_name = get_active_game_id()
        if getattr(self.window, "is_viewing_inactive_profile", False):
            self._do_enable_items(game_name, valid_items)
            return

        manager = self.manager

        unstaged = [i for i in valid_items if i.active_status == ModStatus.DOWNLOADED]
        if unstaged:
            stage_cancel = threading.Event()
            total_unstaged = len(unstaged)
            self.window.start_batch_task(
                "staging",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_title"),
                total_unstaged,
                cancel_token=stage_cancel,
                game_scoped=True,
            )

            _on_stage_progress = _make_throttled_progress(
                self.window, game_name, "staging", stage_cancel
            )

            def _stage_task():
                return manager.stage_mods_batch(
                    game_name,
                    unstaged,
                    progress_callback=_on_stage_progress,
                    cancel_token=stage_cancel,
                )

            def _stage_success(res):
                if not self._lifecycle_context_current(game_name):
                    return
                successful, failed = res
                if stage_cancel.is_set():
                    self.window.finish_batch_task(
                        "staging",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.staging_cancelled"
                        ),
                    )
                else:
                    self.window.finish_batch_task(
                        "staging",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.staging_progress",
                            count=len(successful),
                            total=total_unstaged,
                        ),
                    )
                if hasattr(self.window, "_refresh_items_batch"):
                    self.window._refresh_items_batch(
                        successful, new_status=ModStatus.STAGED, replaced_files_map=res.replaced
                    )
                else:
                    for it in successful:
                        rep = res.replaced.get(it.mod_uid)
                        st = (
                            ModStatus.ACTIVE_TOOL
                            if getattr(it, "is_isolated_tool", False)
                            else ModStatus.STAGED
                        )
                        self.window._refresh_item_inplace(it, new_status=st, replaced_files=rep)

                if failed:
                    self._show_staging_failures(failed)
                failed_items = [f[0] for f in failed]
                staged_valid = [i for i in valid_items if i not in failed_items]
                if staged_valid and not stage_cancel.is_set():
                    self.window._check_structure_and_enable(
                        game_name, staged_valid, force_refresh=True
                    )

            def _stage_error(err):
                if not self._lifecycle_context_current(game_name):
                    return
                self.window.finish_batch_task(
                    "staging",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_failed"),
                )
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.failed_stage",
                        error=_describe_staging_error(err),
                    )
                )

            run_in_background(_stage_task, _stage_success, _stage_error, heavy=True)
            return

        self.window._check_structure_and_enable(game_name, valid_items, force_refresh=True)

    def _show_staging_failures(self, failed: list[tuple[ModItem, Exception]]) -> None:
        details = [
            translate(
                "ui.controllers.mod_actions.lifecycle.failed_stage_item",
                name=item.title,
                file=item.active_file_name,
                error=_describe_staging_error(error),
            )
            for item, error in failed
        ]
        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_failed"),
            sanitize_display_text("\n\n".join(details)),
        )
        dialog.set_body_use_markup(False)
        dialog.add_response("close", translate("ui.common.close"))
        dialog.set_default_response("close")
        dialog.present(self.window)

    def _register_detected_tool(
        self,
        game_name: str,
        first_item: ModItem,
        tools: list[Any],
        safe_items: list[ModItem] | None = None,
        open_tools_view: bool = False,
    ) -> None:
        manager = self.manager
        game_domain = get_game_domain(game_name)
        file_name = first_item.active_file_name
        tools_list = list(tools)

        def _task() -> None:
            for cand in tools_list:
                manager.save_tool(cand)
            db = getattr(manager, "db", getattr(manager, "_db", None))
            if db and file_name:
                existing = (
                    db.get_existing_local_files(game_domain, [file_name])
                    if hasattr(db, "get_existing_local_files")
                    else None
                )
                if not isinstance(existing, set) or file_name in existing:
                    db.update_local_file_status(game_domain, file_name, ModStatus.ACTIVE_TOOL)

        def _success(_res: None) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            first_item.update_file_status(file_name, ModStatus.ACTIVE_TOOL)
            first_item.status = ModStatus.ACTIVE_TOOL
            first_item._is_tool = True
            if any(
                getattr(c, "deployment_strategy", None) == ToolDeploymentStrategy.ISOLATED
                for c in tools_list
            ):
                first_item._is_isolated_tool = True
                first_item._tool_strategy = "isolated"
            if hasattr(self.window, "reload_mod_item"):
                self.window.reload_mod_item(first_item.mod_uid)
            if open_tools_view and hasattr(self.window, "_on_open_modding_tools"):
                self.window._on_open_modding_tools()
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.registered_tool"
                    if open_tools_view
                    else "ui.controllers.mod_actions.lifecycle.auto_registered_tool",
                    name=tools_list[0].name,
                )
            )
            if safe_items and hasattr(self.window, "_check_structure_and_enable"):
                self.window._check_structure_and_enable(game_name, safe_items)

        def _error(err: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(
                "Failed registering detected tool for %s: %s",
                first_item.title,
                err,
                exc_info=True,
            )
            self.show_toast(
                translate("ui.controllers.mod_actions.lifecycle.failed_enable", error=err)
            )

        run_in_background(_task, _success, _error)

    def _handle_no_deployable_mods(
        self,
        game_name: str,
        valid_items: list[ModItem],
        no_deployable_mods: list[tuple[ModItem, list[str]]],
    ) -> None:
        manager = self.manager
        mod_names = ", ".join(f"'{item.title}'" for item, _ in no_deployable_mods)
        no_deploy_items_set = {it for it, _ in no_deployable_mods}
        safe_items = [it for it in valid_items if it not in no_deploy_items_set]

        def _present_dialog(candidate_tools: list[Any]) -> None:
            auto_tools = [c for c in candidate_tools if getattr(c, "auto_register", False)]
            if auto_tools:
                first_item = no_deployable_mods[0][0]
                self._register_detected_tool(
                    game_name, first_item, auto_tools, safe_items=safe_items, open_tools_view=False
                )
                return

            if candidate_tools:
                tool_names = ", ".join(f"'{c.name}'" for c in candidate_tools)
                dialog = Adw.AlertDialog.new(
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.tool_detected_heading"),
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.tool_detected_body",
                        title=no_deployable_mods[0][0].title,
                        tools=tool_names,
                    ),
                )
            else:
                dialog = Adw.AlertDialog.new(
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.no_deploy_heading"),
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.no_deploy_body",
                        mods=mod_names,
                    ),
                )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            if safe_items:
                dialog.add_response(
                    "skip",
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.buttons.skip_enable_safe"
                    ),
                )
                dialog.set_response_appearance("skip", Adw.ResponseAppearance.SUGGESTED)
            if candidate_tools:
                dialog.add_response(
                    "register_tool",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.register_tool"),
                )
                dialog.set_response_appearance("register_tool", Adw.ResponseAppearance.SUGGESTED)
            if len(no_deployable_mods) == 1:
                dialog.add_response(
                    "edit_recipe",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.edit_recipe"),
                )
                dialog.add_response(
                    "unstage",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.unstage_mod"),
                )
                dialog.set_response_appearance("unstage", Adw.ResponseAppearance.DESTRUCTIVE)
                dialog.add_response(
                    "open",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.open_staged"),
                )
                if not candidate_tools:
                    dialog.set_response_appearance("edit_recipe", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def on_no_deploy_response(dlg, response):
                if not self._lifecycle_context_current(game_name):
                    return
                if response == "skip":
                    self.window._check_structure_and_enable(game_name, safe_items)
                elif response == "register_tool" and candidate_tools:
                    first_item = no_deployable_mods[0][0]
                    self._register_detected_tool(
                        game_name,
                        first_item,
                        candidate_tools,
                        open_tools_view=True,
                    )
                elif response == "edit_recipe":
                    first_item = no_deployable_mods[0][0]
                    self._open_recipe_editor_and_resume(game_name, valid_items, first_item)
                elif response == "unstage":
                    self.window._unstage_items(game_name, [it for it, _ in no_deployable_mods])
                elif response == "open":
                    first_item = no_deployable_mods[0][0]
                    try:
                        first_item.cached_issues = None
                    except Exception as e:
                        logger.debug("Failed resetting cached_issues on item: %s", e)
                    mod_uid_variant = GLib.Variant.new_string(first_item.group_id)
                    self.window.on_browse_staged(None, mod_uid_variant)

            dialog.connect("response", on_no_deploy_response)
            dialog.present(self.window)

        if len(no_deployable_mods) != 1:
            _present_dialog([])
            return

        first_item = no_deployable_mods[0][0]
        first_uid = first_item.mod_uid
        first_title = first_item.title

        def _discover_task() -> list[Any]:
            return list(manager.discover_candidate_tools_for_mod(game_name, first_uid, first_title))

        def _discover_done(candidate_tools: list[Any]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            _present_dialog(candidate_tools)

        def _discover_error(err: Exception) -> None:
            logger.debug("Failed discovering candidate tools: %s", err)
            if not self._lifecycle_context_current(game_name):
                return
            _present_dialog([])

        run_in_background(_discover_task, _discover_done, _discover_error)

    def _open_recipe_editor_and_resume(
        self, game_name: str, valid_items: list[ModItem], target_item: ModItem
    ) -> None:
        """Open RecipeEditorDialog for a mod and resume the enablement pipeline on apply."""
        from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog

        def _on_recipe_applied(_recipe: StagingRecipe, deploy: bool = True) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if deploy:
                self._check_structure_and_enable(game_name, valid_items)

        dialog = RecipeEditorDialog(
            parent=self.window,
            manager=self.manager,
            game_name=game_name,
            mod_item=target_item,
            on_applied_callback=_on_recipe_applied,
        )
        dialog.present()

    def _show_post_batch_review_dialog(
        self,
        game_name: str,
        successful: list[ModItem],
        failed: list[tuple[ModItem, Any]],
        non_deployable: list[tuple[ModItem, list[str]]],
    ) -> None:
        """Display an aggregated post-batch review summary dialog for broken or
        non-deployable mods.
        """
        issues_lines: list[str] = []
        no_deploy_key = "ui.controllers.mod_actions.lifecycle.dialogs.no_deploy_heading"
        no_deploy_str = translate(no_deploy_key)
        for it, _ in non_deployable:
            issues_lines.append(f"• '{it.title}': {no_deploy_str}")
        for it, err in failed:
            title = getattr(it, "title", str(it))
            issues_lines.append(f"• '{title}': {err}")

        issues_text = "\n".join(issues_lines)
        heading_text = translate(
            "ui.controllers.mod_actions.lifecycle.dialogs.batch_summary_heading"
        )
        dialog = Adw.AlertDialog.new(
            heading_text,
            translate(
                "ui.controllers.mod_actions.lifecycle.dialogs.batch_summary_body",
                success_count=len(successful),
                issues=issues_text,
            ),
        )
        dialog.add_response("close", translate("ui.common.close"))
        dialog.set_default_response("close")
        dialog.set_close_response("close")

        if non_deployable:
            dialog.add_response(
                "unstage",
                translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.buttons.unstage_non_deployable"
                ),
            )
            dialog.set_response_appearance("unstage", Adw.ResponseAppearance.DESTRUCTIVE)
            if len(non_deployable) == 1:
                dialog.add_response(
                    "edit_recipe",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.edit_recipe"),
                )
                dialog.add_response(
                    "open",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.open_staged"),
                )

        def on_summary_response(dlg: Any, response: str) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if response == "unstage" and non_deployable:
                self.window._unstage_items(game_name, [it for it, _ in non_deployable])
            elif response == "edit_recipe" and non_deployable:
                first_item = non_deployable[0][0]
                self._open_recipe_editor_and_resume(game_name, [first_item], first_item)
            elif response == "open" and non_deployable:
                first_item = non_deployable[0][0]
                mod_uid_variant = GLib.Variant.new_string(first_item.group_id)
                self.window.on_browse_staged(None, mod_uid_variant)

        dialog.connect("response", on_summary_response)
        dialog.present(self.window)

    def schedule_collision_check(self, game_name: str, delay_ms: int = 300) -> None:
        """Schedule an asynchronous debounced collision check."""
        if getattr(self, "_collision_debounce_source_id", 0) != 0:
            try:
                GLib.source_remove(self._collision_debounce_source_id)
            except Exception as e:
                logger.debug("Failed to remove collision debounce source: %s", e)
            self._collision_debounce_source_id = 0

        self._collision_debounce_source_id = GLib.timeout_add(
            delay_ms, self._start_async_collision_check, game_name
        )

    def _start_async_collision_check(self, game_name: str) -> bool:
        """Perform automated collision scan in background worker and update UI asynchronously."""
        self._collision_debounce_source_id = 0
        self._collision_check_generation = getattr(self, "_collision_check_generation", 0) + 1
        scan_gen = self._collision_check_generation
        manager = self.manager
        conflict_service = getattr(manager, "conflict_service", None)
        db = getattr(manager, "db", None) if not conflict_service else None
        if not conflict_service and db is None:
            return False

        def _task():
            if conflict_service is not None:
                return conflict_service.scan_for_collisions(game_name)
            from dunamodmanager.core.services.conflict_service import ConflictService

            ephemeral_service = ConflictService(db, manager=manager)
            try:
                return ephemeral_service.scan_for_collisions(game_name)
            finally:
                ephemeral_service.close()

        def _success(report):
            if (
                getattr(self.window, "_subscriptions_cleaned", False) is True
                or getattr(self, "_collision_check_generation", 0) != scan_gen
            ):
                return
            active_gid = get_active_game_id()
            if active_gid and get_game_domain(active_gid) != get_game_domain(game_name):
                return

            pane = getattr(self.window, "deployment_health_pane", None)
            scan_rep = getattr(pane, "_current_scan_report", None)
            repairs_count = (
                scan_rep.mods_needing_repair_count
                if scan_rep
                else (len(report.checksum_mismatches) + len(report.missing_links))
            )
            unresolved = report.unresolved_conflicts_count + repairs_count
            if hasattr(self.window, "update_conflict_badge"):
                self.window.update_conflict_badge(unresolved)

            colliding_mods = report.unresolved_mods_map

            list_store = getattr(self.window, "list_store", None)
            if list_store is not None:
                for i in range(list_store.get_n_items()):
                    it = list_store.get_item(i)
                    if it is None:
                        continue
                    mid_str = str(getattr(it, "mod_uid", ""))
                    if mid_str in colliding_mods:
                        paths = colliding_mods[mid_str]
                        it.conflict_tooltip = translate_plural(
                            "ui.controllers.mod_actions.lifecycle.collision_tooltip",
                            len(paths),
                            paths=", ".join(paths[:3]),
                        )
                        it.has_conflict = True
                    else:
                        it.conflict_tooltip = ""
                        it.has_conflict = False

        def _error(err):
            logger.debug("Automated background collision check failed: %s", err)

        run_in_background(_task, _success, _error, heavy=True)
        return False

    def _handle_variant_archive_mods(
        self,
        game_name: str,
        valid_items: list[ModItem],
        variant_archive_mods: list[tuple[ModItem, list[str]]],
    ) -> None:
        mod_names = ", ".join(f"'{item.title}'" for item, _ in variant_archive_mods)
        variant_items_set = {it for it, _ in variant_archive_mods}
        safe_items = [it for it in valid_items if it not in variant_items_set]
        all_archives = sorted(list({a for _, archives in variant_archive_mods for a in archives}))
        item_str = ", ".join(f"'{a}'" for a in all_archives)

        dialog = Adw.AlertDialog.new(
            translate("ui.controllers.mod_actions.lifecycle.dialogs.multiple_variants_heading"),
            translate(
                "ui.controllers.mod_actions.lifecycle.dialogs.multiple_variants_body",
                mods=mod_names,
                archives=item_str,
            ),
        )
        dialog.add_response("cancel", translate("ui.common.cancel"))
        if safe_items:
            dialog.add_response(
                "skip",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.skip_enable_safe"),
            )
            dialog.set_response_appearance("skip", Adw.ResponseAppearance.SUGGESTED)
        if len(variant_archive_mods) == 1:
            dialog.add_response(
                "select_variant",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.select_variant"),
            )
            dialog.set_response_appearance("select_variant", Adw.ResponseAppearance.SUGGESTED)
            dialog.add_response(
                "unstage",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.unstage_mod"),
            )
            dialog.add_response(
                "open",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.open_staged"),
            )
            dialog.set_response_appearance("unstage", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.add_response(
            "continue",
            translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.enable_anyways"),
        )
        if not safe_items and len(variant_archive_mods) != 1:
            dialog.set_response_appearance("continue", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def on_variant_response(dlg, response):
            if not self._lifecycle_context_current(game_name):
                return
            if response == "select_variant":
                first_item, archives = variant_archive_mods[0]
                self.open_variant_selector(
                    game_name,
                    first_item,
                    archives,
                    on_applied=lambda: self.window._do_enable_items(game_name, valid_items),
                    on_cancelled=lambda: (
                        self.window._check_structure_and_enable(game_name, safe_items)
                        if safe_items
                        else None
                    ),
                )
            elif response == "skip":
                self.window._check_structure_and_enable(game_name, safe_items)
            elif response == "continue":
                self.window._do_enable_items(game_name, valid_items)
            elif response == "unstage":
                self.window._unstage_items(game_name, [it for it, _ in variant_archive_mods])
            elif response == "open":
                first_item = variant_archive_mods[0][0]
                try:
                    first_item.cached_issues = None
                except Exception as e:
                    logger.debug("Failed resetting cached_issues on item: %s", e)
                mod_uid_variant = GLib.Variant.new_string(first_item.group_id)
                self.window.on_browse_staged(None, mod_uid_variant)

        dialog.connect("response", on_variant_response)
        dialog.present(self.window)

    def _handle_unrecognized_mods(
        self,
        game_name: str,
        valid_items: list[ModItem],
        unrecognized_mods: list[tuple[ModItem, list[str]]],
    ) -> None:
        manager = self.manager
        all_unrec_items = sorted(list({f for _, unrec in unrecognized_mods for f in unrec}))
        item_str = ", ".join(f"'{f}'" for f in all_unrec_items)
        mod_names = ", ".join(f"'{item.title}'" for item, _ in unrecognized_mods)
        unrec_items_set = {it for it, _ in unrecognized_mods}
        safe_items = [it for it in valid_items if it not in unrec_items_set]

        def _present_dialog(candidate_tools: list[Any]) -> None:
            auto_tools = [c for c in candidate_tools if getattr(c, "auto_register", False)]
            if auto_tools:
                first_item = unrecognized_mods[0][0]
                self._register_detected_tool(
                    game_name, first_item, auto_tools, safe_items=safe_items, open_tools_view=False
                )
                return

            dialog = Adw.AlertDialog.new(
                translate("ui.controllers.mod_actions.lifecycle.dialogs.unrecognized_heading"),
                translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.unrecognized_body",
                    mods=mod_names,
                    items=item_str,
                ),
            )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            if safe_items:
                dialog.add_response(
                    "skip",
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.buttons.skip_enable_safe"
                    ),
                )
                dialog.set_response_appearance("skip", Adw.ResponseAppearance.SUGGESTED)
            if candidate_tools:
                dialog.add_response(
                    "register_tool",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.register_tool"),
                )
                dialog.set_response_appearance("register_tool", Adw.ResponseAppearance.SUGGESTED)
            if len(unrecognized_mods) == 1:
                dialog.add_response(
                    "edit_recipe",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.edit_recipe"),
                )
                dialog.add_response(
                    "unstage",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.unstage_mod"),
                )
                dialog.add_response(
                    "open",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.open_staged"),
                )
                dialog.set_response_appearance("unstage", Adw.ResponseAppearance.DESTRUCTIVE)
            dialog.add_response(
                "continue",
                translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.continue_anyways"),
            )
            if not safe_items and not candidate_tools:
                dialog.set_response_appearance("continue", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("cancel")
            dialog.set_close_response("cancel")

            def on_unrec_response(dlg, response):
                if not self._lifecycle_context_current(game_name):
                    return
                if response == "skip":
                    self.window._check_structure_and_enable(game_name, safe_items)
                elif response == "register_tool" and candidate_tools:
                    first_item = unrecognized_mods[0][0]
                    self._register_detected_tool(
                        game_name,
                        first_item,
                        candidate_tools,
                        open_tools_view=True,
                    )
                elif response == "edit_recipe":
                    first_item = unrecognized_mods[0][0]
                    self._open_recipe_editor_and_resume(game_name, valid_items, first_item)
                elif response == "continue":

                    def _allow_task() -> None:
                        manager.allow_custom_folders(game_name, all_unrec_items)

                    def _allow_done(_res: None) -> None:
                        if not self._lifecycle_context_current(game_name):
                            return
                        self.window._do_enable_items(game_name, valid_items)

                    def _allow_error(err: Exception) -> None:
                        if not self._lifecycle_context_current(game_name):
                            return
                        logger.error(
                            "Failed saving allowed custom folders for %s: %s",
                            game_name,
                            err,
                            exc_info=True,
                        )
                        self.show_toast(
                            translate(
                                "ui.controllers.mod_actions.lifecycle.failed_enable", error=err
                            )
                        )

                    run_in_background(_allow_task, _allow_done, _allow_error)
                elif response == "unstage":
                    self.window._unstage_items(game_name, [it for it, _ in unrecognized_mods])
                elif response == "open":
                    first_item = unrecognized_mods[0][0]
                    try:
                        first_item.cached_issues = None
                    except Exception as e:
                        logger.debug("Failed resetting cached_issues on item: %s", e)
                    mod_uid_variant = GLib.Variant.new_string(first_item.group_id)
                    self.window.on_browse_staged(None, mod_uid_variant)

            dialog.connect("response", on_unrec_response)
            dialog.present(self.window)

        if len(unrecognized_mods) != 1:
            _present_dialog([])
            return

        first_item = unrecognized_mods[0][0]
        first_uid = first_item.mod_uid
        first_title = first_item.title

        def _discover_task() -> list[Any]:
            return list(manager.discover_candidate_tools_for_mod(game_name, first_uid, first_title))

        def _discover_done(candidate_tools: list[Any]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            _present_dialog(candidate_tools)

        def _discover_error(err: Exception) -> None:
            logger.debug("Failed discovering candidate tools: %s", err)
            if not self._lifecycle_context_current(game_name):
                return
            _present_dialog([])

        run_in_background(_discover_task, _discover_done, _discover_error)

    def _evaluate_structure_and_proceed(
        self,
        game_name: str,
        valid_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
    ) -> None:
        fomod_mods: list[ModItem] = []
        variant_archive_mods: list[tuple[ModItem, list[str]]] = []
        no_deployable_mods: list[tuple[ModItem, list[str]]] = []
        unrecognized_mods: list[tuple[ModItem, list[str]]] = []

        for item in valid_items:
            cached = getattr(item, "cached_issues", None)
            issues = cached if isinstance(cached, dict) else {}
            if issues.get("is_fomod"):
                fomod_mods.append(item)
            elif issues.get("nested_archives"):
                variant_archive_mods.append((item, issues["nested_archives"]))
            elif not issues.get("has_deployable_files", True):
                no_deployable_mods.append((item, issues.get("unrecognized_items", [])))
            elif issues.get("unrecognized_items"):
                unrecognized_mods.append((item, issues["unrecognized_items"]))

        if fomod_mods:
            safe_items = [it for it in valid_items if it not in fomod_mods]
            if pending_no_deployable:
                self.window._process_fomod_queue(
                    game_name,
                    fomod_mods,
                    safe_items,
                    pending_no_deployable=pending_no_deployable,
                )
            else:
                self.window._process_fomod_queue(game_name, fomod_mods, safe_items)
            return

        if no_deployable_mods:
            no_deploy_items_set = {it for it, _ in no_deployable_mods}
            safe_items = [it for it in valid_items if it not in no_deploy_items_set]
            if safe_items and len(valid_items) > 1:
                # Resilient Batch Enable: Stage safe mods first, deferring non-deployable review
                combined_pending = list(pending_no_deployable or []) + no_deployable_mods
                self._evaluate_structure_and_proceed(
                    game_name, safe_items, pending_no_deployable=combined_pending
                )
                return
            self._handle_no_deployable_mods(game_name, valid_items, no_deployable_mods)
            return

        if variant_archive_mods:
            self._handle_variant_archive_mods(game_name, valid_items, variant_archive_mods)
            return

        if unrecognized_mods:
            self._handle_unrecognized_mods(game_name, valid_items, unrecognized_mods)
            return

        if pending_no_deployable:
            self.window._do_enable_items(
                game_name, valid_items, pending_no_deployable=pending_no_deployable
            )
        else:
            self.window._do_enable_items(game_name, valid_items)

    def _check_structure_and_enable(
        self,
        game_name: str,
        valid_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
        force_refresh: bool = False,
    ) -> None:
        if force_refresh:
            for it in valid_items:
                try:
                    it.cached_issues = None
                except Exception as e:
                    logger.debug("Failed resetting cached_issues on item: %s", e)

        missing_items = [
            it for it in valid_items if not isinstance(getattr(it, "cached_issues", None), dict)
        ]
        if not missing_items:
            self._evaluate_structure_and_proceed(
                game_name, valid_items, pending_no_deployable=pending_no_deployable
            )
            return

        manager = self.manager

        def _task() -> list[tuple[ModItem, dict[str, Any]]]:
            results: list[tuple[ModItem, dict[str, Any]]] = []
            if len(missing_items) > 1:
                workers = min(8, (os.cpu_count() or 4))
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:

                    def _fetch(it: ModItem) -> tuple[ModItem, dict[str, Any]]:
                        try:
                            res = manager.get_mod_issues(game_name, it.mod_uid, it.title)
                            return it, res if isinstance(res, dict) else {}
                        except Exception as e:
                            logger.debug("Failed getting mod issues for %s: %s", it.mod_uid, e)
                            return it, {}

                    for it, iss in executor.map(_fetch, missing_items):
                        results.append((it, iss))
            else:
                it = missing_items[0]
                try:
                    res = manager.get_mod_issues(game_name, it.mod_uid, it.title)
                    results.append((it, res if isinstance(res, dict) else {}))
                except Exception as e:
                    logger.debug("Failed getting mod issues for %s: %s", it.mod_uid, e)
                    results.append((it, {}))
            return results

        def _success(results: list[tuple[ModItem, dict[str, Any]]]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            for it, iss in results:
                try:
                    it.cached_issues = iss
                except Exception as e:
                    logger.debug("Failed setting cached_issues on item: %s", e)
            self._evaluate_structure_and_proceed(
                game_name, valid_items, pending_no_deployable=pending_no_deployable
            )

        def _error(err: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            logger.error("Failed inspecting mod structure: %s", err, exc_info=True)
            self.show_toast(
                translate("ui.controllers.mod_actions.lifecycle.failed_enable", error=err)
            )

        run_in_background(_task, _success, _error, heavy=True)

    def _unstage_items(self, game_name: str, items: list[ModItem]) -> None:
        manager = self.manager
        cancel_token = threading.Event()
        total_mods = len(items)
        self.window.start_batch_task(
            "unstaging",
            translate("ui.controllers.mod_actions.lifecycle.batch_task.unstaging_title"),
            total_mods,
            cancel_token=cancel_token,
            game_scoped=True,
        )

        _on_progress = _make_throttled_progress(self.window, game_name, "unstaging", cancel_token)

        def _unstage_task():
            return manager.unstage_mods_batch(
                game_name,
                items,
                progress_callback=_on_progress,
                cancel_token=cancel_token,
            )

        def _unstage_success(res):
            if not self._lifecycle_context_current(game_name):
                return
            successful, _ = res
            if cancel_token.is_set():
                self.window.finish_batch_task(
                    "unstaging",
                    translate(
                        "ui.controllers.mod_actions.lifecycle.batch_task.unstaging_cancelled"
                    ),
                )
            else:
                self.window.finish_batch_task(
                    "unstaging",
                    translate(
                        "ui.controllers.mod_actions.lifecycle.batch_task.unstaging_progress",
                        count=len(successful),
                        total=total_mods,
                    ),
                )
            self.window._refresh_items_batch(successful, new_status=ModStatus.DOWNLOADED)
            self.schedule_collision_check(game_name)
            self.show_toast(
                translate_plural(
                    "ui.controllers.mod_actions.lifecycle.unstaged_count",
                    len(successful),
                )
            )

        def _unstage_error(err):
            if not self._lifecycle_context_current(game_name):
                return
            self.window.finish_batch_task(
                "unstaging",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.unstaging_failed"),
            )
            self.show_toast(
                translate("ui.controllers.mod_actions.lifecycle.failed_unstage", error=err)
            )

        run_in_background(_unstage_task, _unstage_success, _unstage_error, heavy=True)

    def _process_fomod_queue(
        self,
        game_name: str,
        fomod_queue: list[ModItem],
        remaining_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
    ) -> None:
        if not fomod_queue:
            if remaining_items:
                self.window._check_structure_and_enable(
                    game_name, remaining_items, pending_no_deployable=pending_no_deployable
                )
            elif pending_no_deployable:
                self._show_post_batch_review_dialog(game_name, [], [], pending_no_deployable)
            return

        current_item = fomod_queue[0]
        rest_fomod_queue = fomod_queue[1:]

        manager = self.manager

        def advance(items: list[ModItem]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self.window._process_fomod_queue(
                game_name,
                rest_fomod_queue,
                items,
                pending_no_deployable=pending_no_deployable,
            )

        def prepare():
            staging_dir = get_mod_staging_dir(
                game_name,
                current_item.mod_uid,
                current_item.title,
                file_name=current_item.active_file_name,
            )
            fomod_config = parse_fomod(staging_dir)
            if fomod_config is None:
                return None
            active_profile_id = _resolve_active_profile_id(manager, game_name)
            saved_recipe = manager.resolve_staging_recipe(
                game_name,
                current_item.mod_uid,
                profile_id=active_profile_id,
                title=current_item.title,
                file_name=current_item.active_file_name,
            )
            return (
                staging_dir,
                fomod_config,
                saved_recipe,
                read_fomod_file_states(fomod_config, game_name),
            )

        def on_install(
            staging_dir: Path,
            saved_recipe: StagingRecipe | None,
            selected_installs: list[FOMODFileInstall],
            fomod_selections: dict[str, list[str]] | None = None,
            fomod_flags: dict[str, str] | None = None,
            *,
            fomod_group_selections: list[dict[str, Any]] | None = None,
        ) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self._begin_busy()

            def _apply_task():
                return ModService.apply_fomod_installation_transaction(
                    manager,
                    game_name,
                    str(current_item.mod_uid),
                    current_item.title,
                    current_item.active_file_name,
                    staging_dir,
                    selected_installs,
                    saved_recipe=saved_recipe,
                    fomod_selections=fomod_selections,
                    fomod_flags=fomod_flags,
                    fomod_group_selections=fomod_group_selections,
                )

            def _apply_success(replaced):
                self._end_busy()
                if not self._lifecycle_context_current(game_name):
                    return
                self.window._refresh_item_inplace(
                    current_item,
                    new_status=ModStatus.ENABLED,
                    replaced_files=replaced,
                )
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.fomod_installed",
                        title=current_item.title,
                    )
                )
                self.schedule_collision_check(game_name)
                advance(remaining_items)

            def _apply_error(err):
                self._end_busy()
                if not self._lifecycle_context_current(game_name):
                    return
                install_failed(err)

            run_in_background(_apply_task, _apply_success, _apply_error, heavy=True)

        def on_cancel() -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_cancelled",
                    title=current_item.title,
                )
            )
            advance(remaining_items)

        def install_failed(err: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_failed",
                    title=current_item.title,
                    error=err,
                )
            )
            advance(remaining_items)

        def show_wizard(prepared) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if prepared is None:
                advance(remaining_items + [current_item])
                return
            staging_dir, fomod_config, saved_recipe, file_states = prepared
            dialog = FOMODInstallerDialog(
                parent=self.window,
                fomod_config=fomod_config,
                staging_dir=staging_dir,
                on_install_callback=partial(on_install, staging_dir, saved_recipe),
                on_cancel_callback=on_cancel,
                saved_recipe=saved_recipe,
                file_states=file_states,
            )
            dialog.present()

        run_in_background(prepare, show_wizard, install_failed, heavy=True)

    def rerun_fomod_installer(self, game_name: str, item: ModItem) -> None:
        """Re-run FOMOD installer for an installed mod, pre-populating existing choices."""
        manager = self.manager
        from dunamodmanager.core.archive import extract_archive

        temp_suffix = uuid.uuid4().hex[:8]

        self._begin_busy()

        def _extract_task():
            domain = get_game_domain(game_name)
            download_dir = get_config().get_game_download_dir(domain)
            archive_path = download_dir / item.active_file_name if item.active_file_name else None
            if archive_path is None or not archive_path.is_file():
                return None
            staging_dir = get_mod_staging_dir(
                game_name, item.mod_uid, item.title, file_name=item.active_file_name
            )
            active_profile_id = _resolve_active_profile_id(manager, game_name)
            saved_recipe = manager.resolve_staging_recipe(
                game_name,
                item.mod_uid,
                profile_id=active_profile_id,
                title=item.title,
                file_name=item.active_file_name,
            )
            temp_staging = staging_dir.parent / f"{staging_dir.name}.rerun_tmp.{temp_suffix}"
            temp_staging.mkdir(parents=True)
            try:
                extract_archive(archive_path, temp_staging)
                atomic_write_text(temp_staging / ".dmm_staged", archive_path.name)
                fomod_config = parse_fomod(temp_staging)
                if not fomod_config:
                    raise ValueError(
                        translate("ui.controllers.mod_actions.lifecycle.fomod_no_config")
                    )
                file_states = read_fomod_file_states(fomod_config, game_name)
            except Exception:
                safe_rmtree(temp_staging, ignore_errors=True)
                raise
            return domain, staging_dir, temp_staging, saved_recipe, fomod_config, file_states

        def _extract_success(prepared):
            self._end_busy()
            if not self._lifecycle_context_current(game_name):
                if prepared is not None:
                    run_in_background(
                        safe_rmtree, None, None, prepared[2], ignore_errors=True, heavy=True
                    )
                return
            if prepared is None:
                self.show_toast(
                    translate("ui.controllers.mod_actions.lifecycle.archive_missing_reconfigure")
                )
                return
            domain, staging_dir, temp_staging, saved_recipe, fomod_config, file_states = prepared

            def cleanup_temp():
                safe_rmtree(temp_staging, ignore_errors=True)

            def on_reinstall(
                selected_installs: list[FOMODFileInstall],
                fomod_selections: dict[str, list[str]] | None = None,
                fomod_flags: dict[str, str] | None = None,
                *,
                fomod_group_selections: list[dict[str, Any]] | None = None,
            ) -> None:
                if not self._lifecycle_context_current(game_name):
                    run_in_background(cleanup_temp, heavy=True)
                    return
                self._begin_busy()

                def _apply_task():
                    return ModService.apply_fomod_installation_transaction(
                        manager,
                        game_name,
                        str(item.mod_uid),
                        item.title,
                        item.active_file_name,
                        staging_dir,
                        selected_installs,
                        temp_staging=temp_staging,
                        saved_recipe=saved_recipe,
                        fomod_selections=fomod_selections,
                        fomod_flags=fomod_flags,
                        fomod_group_selections=fomod_group_selections,
                    )

                def _apply_success(replaced):
                    self._end_busy()
                    if not self._lifecycle_context_current(game_name):
                        return
                    self.window._refresh_item_inplace(
                        item,
                        new_status=ModStatus.ENABLED,
                        replaced_files=replaced,
                    )
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.fomod_installed",
                            title=item.title,
                        )
                    )
                    self.schedule_collision_check(game_name)

                def _apply_error(err):
                    self._end_busy()
                    run_in_background(cleanup_temp, heavy=True)
                    if not self._lifecycle_context_current(game_name):
                        return
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.fomod_failed",
                            title=item.title,
                            error=err,
                        )
                    )

                run_in_background(_apply_task, _apply_success, _apply_error, heavy=True)

            def on_cancel():
                run_in_background(cleanup_temp, heavy=True)
                if not self._lifecycle_context_current(game_name):
                    return
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.fomod_cancelled",
                        title=item.title,
                    )
                )

            dialog = FOMODInstallerDialog(
                parent=self.window,
                fomod_config=fomod_config,
                staging_dir=temp_staging,
                on_install_callback=on_reinstall,
                on_cancel_callback=on_cancel,
                saved_recipe=saved_recipe,
                file_states=file_states,
            )
            dialog.present()

        def _extract_error(err):
            self._end_busy()
            if not self._lifecycle_context_current(game_name):
                return
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_failed",
                    title=item.title,
                    error=err,
                )
            )

        run_in_background(_extract_task, _extract_success, _extract_error, heavy=True)

    def open_variant_selector(
        self,
        game_name: str,
        item: ModItem,
        variants: list[str] | None = None,
        on_applied: Callable[[], None] | None = None,
        on_cancelled: Callable[[], None] | None = None,
    ) -> None:
        """Open the interactive VariantSelectorDialog for a mod."""
        from dunamodmanager.gui.variant_dialog import VariantSelectorDialog

        def prepare():
            choices = variants
            if not choices:
                staging_dir = get_mod_staging_dir(
                    game_name, item.mod_uid, item.title, file_name=item.active_file_name
                )
                choices = self.manager.detect_variant_folders(staging_dir, game_id=game_name)
            if not choices:
                return None

            active_prof = self.manager.get_active_profile(game_name) or {}
            active_prof_id = str(active_prof.get("profile_id") or active_prof.get("id") or "")
            recipe = self.manager.resolve_staging_recipe(
                game_name,
                item.mod_uid,
                profile_id=active_prof_id,
                title=item.title,
                file_name=item.active_file_name,
            )
            return choices, active_prof.get("name") or "", recipe

        def on_apply(chosen_variant: str, profile_scoped: bool) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self.apply_variant_selection(
                game_name,
                item,
                chosen_variant,
                profile_specific=profile_scoped,
                on_finished=on_applied,
                on_failed=on_cancelled,
            )

        def show_variant(prepared) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if prepared is None:
                self.show_toast(translate("ui.mod_details.configuration.default_config"))
                if on_cancelled:
                    on_cancelled()
                return
            choices, prof_name, recipe = prepared
            dialog = VariantSelectorDialog(
                parent=self.window,
                mod_item=item,
                variants=choices,
                current_variant=recipe.root_subfolder if recipe else None,
                on_apply_callback=on_apply,
                on_cancel_callback=on_cancelled,
                is_profile_specific=bool(recipe and recipe.profile_id),
                active_profile_name=prof_name,
            )
            dialog.present()

        def prepare_failed(err: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_failed", title=item.title, error=err
                )
            )
            if on_cancelled:
                on_cancelled()

        run_in_background(prepare, show_variant, prepare_failed)

    def apply_variant_selection(
        self,
        game_name: str,
        item: ModItem,
        selected_variant: str,
        profile_specific: bool = False,
        on_finished: Callable[[], None] | None = None,
        on_failed: Callable[[], None] | None = None,
    ) -> None:
        """Apply a variant selection recipe and safely re-extract/re-deploy staging."""
        manager = self.manager
        item_uid = str(item.mod_uid)
        item_title = getattr(item, "title", "")
        act_file = getattr(item, "active_file_name", "")

        def _task():
            domain = get_game_domain(game_name)
            download_dir = get_config().get_game_download_dir(domain)
            archive_path = download_dir / act_file if act_file else None

            if archive_path is None or not archive_path.is_file():
                return None

            active_prof_id = (
                _resolve_active_profile_id(manager, game_name) if profile_specific else ""
            )

            existing_recipe = (
                manager.resolve_staging_recipe(
                    domain,
                    item_uid,
                    profile_id=active_prof_id,
                    title=item_title,
                    file_name=act_file,
                )
                if hasattr(manager, "resolve_staging_recipe")
                else None
            )

            recipe = _build_staging_recipe(
                domain=domain,
                mod_uid=item_uid,
                title=item_title,
                file_name=act_file,
                profile_id=active_prof_id,
                base_recipe=existing_recipe,
                root_subfolder=selected_variant,
            )

            staging_dir = get_mod_staging_dir(game_name, item_uid, item_title, file_name=act_file)
            return manager.apply_and_save_recipe(
                recipe,
                staging_dir,
                archive_path,
                title=item_title,
                file_name=act_file,
                deploy=False,
            )

        def _success(result):
            if not self._lifecycle_context_current(game_name):
                return
            if result is None:
                self.show_toast(
                    translate("ui.controllers.mod_actions.lifecycle.archive_missing_reconfigure")
                )
                if on_failed:
                    on_failed()
                return
            item.cached_staged_entries = None
            item.cached_staged_size = None
            try:
                item.cached_issues = None
            except Exception as e:
                logger.debug("Failed resetting cached_issues on item: %s", e)
            fallback_status = (
                ModStatus.ENABLED if item.active_status == ModStatus.ENABLED else ModStatus.STAGED
            )
            new_status = result.status or fallback_status
            if hasattr(self.window, "_refresh_item_inplace"):
                self.window._refresh_item_inplace(
                    item,
                    new_status=new_status,
                    replaced_files=result.replaced_files,
                )
            self.show_toast(
                translate(
                    "ui.mod_details.configuration.variant_applied",
                    variant=selected_variant,
                    title=item_title,
                )
            )
            if on_finished:
                on_finished()

        def _error(err):
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(
                "Failed applying variant %s to %s: %s",
                selected_variant,
                item_title,
                err,
                exc_info=True,
            )
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_failed",
                    title=item_title,
                    error=err,
                )
            )
            if on_failed:
                on_failed()

        run_in_background(_task, _success, _error, heavy=True)

    def apply_file_filter_selection(
        self,
        game_name: str,
        item: ModItem,
        excluded_patterns: list[str],
        profile_specific: bool = False,
        on_finished: Callable[[], None] | None = None,
        on_error: Callable[[], None] | None = None,
    ) -> None:
        """Apply file exclusion patterns and safely re-extract/re-deploy staging."""
        manager = self.manager
        item_uid = str(item.mod_uid)
        item_title = getattr(item, "title", "")
        act_file = getattr(item, "active_file_name", "")
        patterns = [
            encode_literal_exclusion(p)
            for p in excluded_patterns
            if p and p.replace("\\", "/").strip("/")
        ]

        def _task():
            domain = get_game_domain(game_name)
            download_dir = get_config().get_game_download_dir(domain)
            archive_path = download_dir / act_file if act_file else None

            if archive_path is None or not archive_path.is_file():
                return None

            active_prof_id = (
                _resolve_active_profile_id(manager, game_name) if profile_specific else ""
            )

            existing_recipe = (
                manager.resolve_staging_recipe(
                    domain,
                    item_uid,
                    profile_id=active_prof_id,
                    title=item_title,
                    file_name=act_file,
                )
                if hasattr(manager, "resolve_staging_recipe")
                else None
            )

            recipe = _build_staging_recipe(
                domain=domain,
                mod_uid=item_uid,
                title=item_title,
                file_name=act_file,
                profile_id=active_prof_id,
                base_recipe=existing_recipe,
                excluded_patterns=patterns,
            )

            staging_dir = get_mod_staging_dir(game_name, item_uid, item_title, file_name=act_file)
            return manager.apply_and_save_recipe(
                recipe,
                staging_dir,
                archive_path,
                title=item_title,
                file_name=act_file,
                deploy=False,
            )

        def _success(result):
            if not self._lifecycle_context_current(game_name):
                return
            if result is None:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.archive_missing_reconfigure",
                        title=item_title,
                    )
                )
                if on_error:
                    on_error()
                return
            item.cached_staged_entries = None
            item.cached_staged_size = None
            try:
                item.cached_issues = None
            except Exception as e:
                logger.debug("Failed resetting cached_issues on item: %s", e)
            fallback_status = (
                ModStatus.ENABLED if item.active_status == ModStatus.ENABLED else ModStatus.STAGED
            )
            new_status = result.status or fallback_status
            if hasattr(self.window, "_refresh_item_inplace"):
                self.window._refresh_item_inplace(
                    item,
                    new_status=new_status,
                    replaced_files=result.replaced_files,
                )
            self.show_toast(
                translate(
                    "ui.mod_details.configuration.files_applied",
                    title=item_title,
                )
            )
            if on_finished:
                on_finished()

        def _error(err):
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(
                "Failed applying file exclusions to %s: %s", item_title, err, exc_info=True
            )
            self.show_toast(
                translate(
                    "ui.mod_details.configuration.file_filter_failed",
                    title=item_title,
                    error=err,
                )
            )
            if on_error:
                on_error()

        run_in_background(_task, _success, _error, heavy=True)

    def toggle_recipe_profile_scope(
        self,
        game_name: str,
        item: ModItem,
        is_profile_specific: bool,
        on_finished: Callable[[], None] | None = None,
    ) -> None:
        """Switch active recipe between profile-specific and global default (Option B)."""
        manager = self.manager
        domain = get_game_domain(game_name)
        item_uid = str(item.mod_uid)
        item_title = getattr(item, "title", "")
        act_file = getattr(item, "active_file_name", "")

        def _task() -> bool:
            active_prof_id = _resolve_active_profile_id(manager, game_name)
            recipe = manager.resolve_staging_recipe(
                domain,
                item_uid,
                profile_id=active_prof_id,
                title=item_title,
                file_name=act_file,
            )
            if not recipe:
                return False

            if is_profile_specific:
                updated_recipe = replace(recipe, profile_id=active_prof_id)
                manager.save_staging_recipe(updated_recipe)
            else:
                old_profile_id = recipe.profile_id
                old_variant_key = recipe.variant_key
                updated_recipe = replace(recipe, profile_id="")
                if old_profile_id:
                    with manager.staging_recipe_service.db.recipes.connection_mgr.get_connection():
                        manager.delete_staging_recipe(
                            domain,
                            item_uid,
                            profile_id=old_profile_id,
                            variant_key=old_variant_key,
                        )
                        manager.save_staging_recipe(updated_recipe)
                else:
                    manager.save_staging_recipe(updated_recipe)
            return True

        def _success(changed: bool) -> None:
            if not self._lifecycle_context_current(game_name) or not changed:
                return
            self.show_toast(translate("ui.mod_details.configuration.profile_scope_changed"))
            if on_finished:
                on_finished()

        def _error(err: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(
                "Failed toggling recipe profile scope for %s: %s",
                item_title,
                err,
                exc_info=True,
            )
            self.show_toast(
                translate(
                    "ui.mod_details.configuration.profile_scope_failed",
                    title=item_title,
                    error=err,
                )
            )

        run_in_background(_task, _success, _error)

    def reset_mod_configuration(
        self,
        game_name: str,
        item: ModItem,
        on_finished: Callable[[], None] | None = None,
        *,
        scope: str = "all",
    ) -> None:
        """Reset mod recipe and re-extract pristine archive contents.

        When ``scope`` is ``"profile_only"``, only the active profile's override is
        removed and staging rebuilds from the global default recipe if present.
        """
        manager = self.manager
        item_uid = str(item.mod_uid)
        item_title = getattr(item, "title", "")
        act_file = getattr(item, "active_file_name", "")

        def _task():
            domain = get_game_domain(game_name)
            download_dir = get_config().get_game_download_dir(domain)
            archive_path = download_dir / act_file if act_file else None
            if archive_path is None or not archive_path.is_file():
                return None

            staging_dir = get_mod_staging_dir(game_name, item_uid, item_title, file_name=act_file)
            if scope == "profile_only":
                return manager.staging_recipe_service.reset_mod_configuration(
                    game_name,
                    item_uid,
                    staging_dir,
                    archive_path,
                    title=item_title,
                    file_name=act_file,
                    scope="profile_only",
                )
            return manager.reset_mod_configuration(
                game_name,
                item_uid,
                staging_dir,
                archive_path,
                title=item_title,
                file_name=act_file,
            )

        def _success(result):
            if not self._lifecycle_context_current(game_name):
                return
            if result is None:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.archive_missing_reconfigure",
                        title=item_title,
                    )
                )
                return
            item.cached_staged_entries = None
            item.cached_staged_size = None
            fallback_status = (
                ModStatus.ENABLED if item.active_status == ModStatus.ENABLED else ModStatus.STAGED
            )
            new_status = result.status or fallback_status
            if hasattr(self.window, "_refresh_item_inplace"):
                self.window._refresh_item_inplace(
                    item,
                    new_status=new_status,
                    replaced_files=result.replaced_files,
                )
            self.show_toast(
                translate(
                    "ui.mod_details.configuration.reset_success",
                    title=item_title,
                )
            )
            if on_finished:
                on_finished()

        def _error(err):
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(
                "Failed resetting configuration for %s: %s", item_title, err, exc_info=True
            )
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.lifecycle.fomod_failed",
                    title=item_title,
                    error=err,
                )
            )

        run_in_background(_task, _success, _error, heavy=True)

    def _check_dependencies_and_proceed(
        self,
        game_name: str,
        valid_items: list[ModItem],
        on_proceed: Any,
    ) -> None:
        config = get_config()
        policy = config.dependency_check_on_deploy.lower()
        if policy == "off":
            on_proceed()
            return

        def _dep_task() -> list[dict[str, Any]]:
            manager = self.manager
            issues: list[dict[str, Any]] = []
            local_mods = manager.get_local_mods(game_name)
            valid_ids_set = {str(v.mod_uid) for v in valid_items if getattr(v, "mod_uid", None)}

            all_statuses = None
            if hasattr(manager, "get_dependency_statuses_batch"):
                try:
                    res = manager.get_dependency_statuses_batch(
                        game_name, list(valid_ids_set), local_mods=local_mods
                    )
                    if isinstance(res, dict):
                        all_statuses = res
                except Exception as e:
                    logger.debug("Failed calling get_dependency_statuses_batch: %s", e)

            for it in valid_items:
                if all_statuses is not None:
                    statuses = all_statuses.get(str(it.mod_uid), [])
                else:
                    statuses = manager.get_dependency_status(
                        game_name, it.mod_uid, local_mods=local_mods
                    )
                for st in statuses:
                    if st["status"] == "missing":
                        issues.append(
                            {
                                "mod_uid": it.mod_uid,
                                "mod_title": it.title,
                                "req_mod_uid": st["req_mod_uid"],
                                "req_mod_name": st["req_mod_name"],
                                "notes": st["notes"],
                                "issue_type": "missing",
                            }
                        )
                    elif st["status"] in ("disabled", "staged", "downloaded", "installed_disabled"):
                        if (
                            str(st.get("effective_req_uid") or st["req_mod_uid"])
                            not in valid_ids_set
                        ):
                            issues.append(
                                {
                                    "mod_uid": it.mod_uid,
                                    "mod_title": it.title,
                                    "req_mod_uid": st.get("effective_req_uid") or st["req_mod_uid"],
                                    "req_mod_name": st["req_mod_name"],
                                    "notes": st["notes"],
                                    "issue_type": "disabled",
                                }
                            )
            return issues

        def _dep_success(issues: list[dict[str, Any]]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if not issues:
                on_proceed()
                return

            lines = []
            for iss in issues[:5]:
                req_uid = iss.get("req_mod_uid")
                disp_id = iss.get("provider_mod_id") or req_uid
                req_name = iss.get("req_mod_name") or f"Mod #{disp_id}"
                parent_name = iss.get("mod_title")
                itype = iss.get("issue_type")
                if itype == "disabled":
                    lines.append(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.dialogs.dep_disabled",
                            parent=parent_name,
                            req=req_name,
                        )
                    )
                else:
                    lines.append(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.dialogs.dep_missing",
                            parent=parent_name,
                            req=req_name,
                        )
                    )

            if len(issues) > 5:
                more_count = len(issues) - 5
                lines.append(
                    translate_plural(
                        "ui.controllers.mod_actions.lifecycle.dialogs.more_issues",
                        more_count,
                    )
                )

            issues_summary = "\n".join(lines)

            if policy == "strict":
                dialog = Adw.AlertDialog.new(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.missing_deps_strict_heading"
                    ),
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.missing_deps_strict_body",
                        issues=issues_summary,
                    ),
                )
                dialog.add_response("cancel", translate("ui.common.close"))
                dialog.set_default_response("cancel")
                dialog.set_close_response("cancel")
                dialog.present(self.window)
            else:
                dialog = Adw.AlertDialog.new(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.missing_deps_warn_heading"
                    ),
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.missing_deps_warn_body",
                        issues=issues_summary,
                    ),
                )
                dialog.add_response("cancel", translate("ui.common.cancel"))
                dialog.add_response(
                    "proceed",
                    translate("ui.controllers.mod_actions.lifecycle.dialogs.buttons.deploy_anyway"),
                )
                dialog.set_response_appearance("proceed", Adw.ResponseAppearance.DESTRUCTIVE)
                dialog.set_default_response("cancel")
                dialog.set_close_response("cancel")

                def _on_response(_d: Any, response: str) -> None:
                    if not self._lifecycle_context_current(game_name):
                        return
                    if response == "proceed":
                        on_proceed()

                dialog.connect("response", _on_response)
                dialog.present(self.window)

        def _dep_error(err: Exception):
            if not self._lifecycle_context_current(game_name):
                return
            logger.error(f"Failed to check dependencies: {err}")
            on_proceed()

        run_in_background(_dep_task, _dep_success, _dep_error, heavy=True)

    def _do_enable_items(
        self,
        game_name: str,
        valid_items: list[ModItem],
        pending_no_deployable: list[tuple[ModItem, list[str]]] | None = None,
    ) -> None:
        if getattr(self.window, "is_viewing_inactive_profile", False):
            self._apply_draft_status(valid_items, ModStatus.ENABLED)
            return

        cancel_token = threading.Event()
        confirmation: BethesdaDependencyConfirmation | None = None

        def _release_confirmation() -> None:
            if confirmation is not None:
                confirmation.dispose()
                self._bethesda_confirmations.discard(confirmation)

        def _cancel_enable() -> None:
            _release_confirmation()
            if self._lifecycle_context_current(game_name):
                self.window.finish_batch_task(
                    "enabling",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.enabling_cancelled"),
                )

        def _proceed():
            nonlocal confirmation
            if not self._live_deployment_context_current(game_name) or cancel_token.is_set():
                _cancel_enable()
                return
            total_mods = len(valid_items)
            order = plugin_registry.get_plugin(game_name).deploy_order
            if confirmation is None and order.enabled and order.is_bethesda_strategy:
                confirmation = BethesdaDependencyConfirmation(
                    self.window,
                    lambda: self._lifecycle_context_current(game_name),
                    cancel_token,
                    get_config().dependency_check_on_deploy.lower(),
                )
                if not hasattr(self, "_bethesda_confirmations"):
                    self._bethesda_confirmations = set()
                self._bethesda_confirmations.add(confirmation)

            self.window.start_batch_task(
                "enabling",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.enabling_title"),
                total_mods,
                cancel_token=cancel_token,
                game_scoped=True,
            )

            _on_progress = _make_throttled_progress(
                self.window, game_name, "enabling", cancel_token
            )

            def _task():
                manager = self.manager
                try:
                    if confirmation is not None:
                        return manager.enable_mods_batch(
                            game_name,
                            valid_items,
                            progress_callback=_on_progress,
                            cancel_token=cancel_token,
                            batch_db_update=True,
                            confirm_bethesda_dependencies=confirmation.confirm,
                        )
                    return manager.enable_mods_batch(
                        game_name,
                        valid_items,
                        progress_callback=_on_progress,
                        cancel_token=cancel_token,
                        batch_db_update=True,
                    )
                except BethesdaDependencyConfirmationError as warning:
                    if confirmation is None:
                        raise
                    return warning
                except concurrent.futures.CancelledError:
                    if confirmation is None:
                        raise
                    cancel_token.set()
                    return BatchResult()

            def _success(res):
                if isinstance(res, BethesdaDependencyConfirmationError):
                    if confirmation is not None and self._lifecycle_context_current(game_name):
                        confirmation.present(res.report, _proceed, _cancel_enable)
                    else:
                        _release_confirmation()
                    return
                _release_confirmation()
                if not self._lifecycle_context_current(game_name):
                    return
                successful, failed = res
                if cancel_token.is_set():
                    self.window.finish_batch_task(
                        "enabling",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.enabling_cancelled"
                        ),
                    )
                else:
                    self.window.finish_batch_task(
                        "enabling",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.enabling_progress",
                            count=len(successful),
                            total=total_mods,
                        ),
                    )
                if (
                    confirmation is not None
                    and cancel_token.is_set()
                    and not successful
                    and not failed
                ):
                    return
                replaced_count = sum(len(v) for v in res.replaced.values())
                self.window._refresh_items_batch(
                    successful, new_status=ModStatus.ENABLED, replaced_files_map=res.replaced
                )

                if pending_no_deployable or failed:
                    self._show_post_batch_review_dialog(
                        game_name,
                        successful,
                        failed,
                        pending_no_deployable or [],
                    )
                elif replaced_count > 0:
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.enabled_with_replaced",
                            count=len(successful),
                            replaced=replaced_count,
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.lifecycle.enabled_count",
                            len(successful),
                        )
                    )
                self.schedule_collision_check(game_name)
                if successful:
                    self._check_proton_overrides_after_enable(game_name)

            def _error(err):
                _release_confirmation()
                if not self._lifecycle_context_current(game_name):
                    return
                self.window.finish_batch_task(
                    "enabling",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.enabling_failed"),
                )
                self.show_toast(
                    translate("ui.controllers.mod_actions.lifecycle.failed_enable", error=err)
                )

            run_in_background(_task, _success, _error, heavy=True)

        self.window._check_dependencies_and_proceed(game_name, valid_items, _proceed)

    def _check_proton_overrides_after_enable(self, game_name: str) -> None:
        """Run a non-blocking post-deployment check for missing Proton DLL overrides."""
        if hasattr(self.window, "_refresh_framework_onboarding"):
            self.window._refresh_framework_onboarding(game_name)

        from dunamodmanager.core.models.enums import OverrideStatus
        from dunamodmanager.core.services.proton.environment import (
            OverrideEvaluationResult,
            ProtonEnvironmentService,
        )

        service = ProtonEnvironmentService()

        def _task() -> list[OverrideEvaluationResult]:
            plugin = plugin_registry.find_plugin(game_name)
            if plugin is None:
                return []
            evals = service.evaluate_game_overrides(plugin)
            return [ev for ev in evals if ev.status == OverrideStatus.MISSING]

        def _on_success(missing: list[OverrideEvaluationResult]) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            if not missing:
                return
            self._prompt_missing_proton_override(game_name, missing[0], service)

        def _on_error(exc: Exception) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            logger.debug("Post-enable Proton override check failed: %s", exc)

        run_in_background(_task, _on_success, _on_error, heavy=True)

    def _prompt_missing_proton_override(
        self,
        game_name: str,
        evaluation: Any,
        proton_service: Any = None,
    ) -> None:
        """Show an actionable toast when an enabled proxy DLL lacks a Proton override."""
        from dunamodmanager.gui.dialogs.override_detail_dialog import OverrideDetailDialog

        title_msg = translate(
            "ui.proton_overrides.post_deploy_toast_title",
            name=evaluation.rule.name,
            dll=evaluation.rule.target_dll,
        )
        toast = make_plain_toast(title_msg)
        toast.set_button_label(translate("ui.proton_overrides.post_deploy_toast_action"))

        def _on_configure(_t: Adw.Toast) -> None:
            if not self._lifecycle_context_current(game_name):
                return
            dialog = OverrideDetailDialog(
                parent=self.window,
                game_id=game_name,
                evaluation=evaluation,
                proton_service=proton_service,
                on_changed=lambda: (
                    self.window._refresh_framework_onboarding(game_name)
                    if hasattr(self.window, "_refresh_framework_onboarding")
                    else None
                ),
                show_ignore_button=True,
            )
            dialog.present()

        toast.connect("button-clicked", _on_configure)
        if hasattr(self.window, "toast_overlay"):
            self.window.toast_overlay.add_toast(toast)
        else:
            self.show_toast(title_msg)

    def on_disable_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = self._resolve_lifecycle_items(mod_uid, "disable")
        if not valid_items:
            return

        game_name = get_active_game_id()

        if getattr(self.window, "is_viewing_inactive_profile", False):
            self._apply_draft_status(valid_items, ModStatus.DISABLED)
            return

        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        if not deployment_root:
            self.show_toast(
                translate("ui.controllers.mod_actions.lifecycle.no_deployment_root", game=game_name)
            )
            return

        mod_uids = [it.mod_uid for it in valid_items if it.mod_uid]
        file_names = {it.active_file_name for it in valid_items if it.active_file_name}

        def _do_execute_disable():
            if not self._live_deployment_context_current(game_name):
                return
            cancel_token = threading.Event()
            total_mods = len(valid_items)
            self.window.start_batch_task(
                "disabling",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.disabling_title"),
                total_mods,
                cancel_token=cancel_token,
                game_scoped=True,
            )

            _on_progress = _make_throttled_progress(
                self.window, game_name, "disabling", cancel_token
            )

            def _task():
                manager = self.manager
                return manager.disable_mods_batch(
                    game_name,
                    valid_items,
                    progress_callback=_on_progress,
                    cancel_token=cancel_token,
                    batch_db_update=True,
                )

            def _success(res):
                if not self._lifecycle_context_current(game_name):
                    return
                successful, failed = res
                if cancel_token.is_set():
                    self.window.finish_batch_task(
                        "disabling",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.disabling_cancelled"
                        ),
                    )
                else:
                    self.window.finish_batch_task(
                        "disabling",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.disabling_progress",
                            count=len(successful),
                            total=total_mods,
                        ),
                    )
                if failed:
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.disabled_with_failures",
                            success=len(successful),
                            failed=len(failed),
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.lifecycle.disabled_count",
                            len(successful),
                        )
                    )
                self.window._refresh_items_batch(successful, new_status=ModStatus.DISABLED)
                self.schedule_collision_check(game_name)

            def _error(err):
                if not self._lifecycle_context_current(game_name):
                    return
                self.window.finish_batch_task(
                    "disabling",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.disabling_failed"),
                )
                self.show_toast(
                    translate("ui.controllers.mod_actions.lifecycle.failed_disable", error=err)
                )

            run_in_background(_task, _success, _error, heavy=True)

        self.window._confirm_active_dependents_impact(
            game_name, mod_uids, "disable", _do_execute_disable, target_file_names=file_names
        )

    def on_stage_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = self._resolve_lifecycle_items(mod_uid, "stage")
        if not valid_items:
            return

        game_name = get_active_game_id()
        if getattr(self.window, "is_viewing_inactive_profile", False):
            self._apply_draft_status(valid_items, ModStatus.DISABLED)
            return

        manager = self.manager

        cancel_token = threading.Event()
        total_mods = len(valid_items)
        self.window.start_batch_task(
            "staging",
            translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_title"),
            total_mods,
            cancel_token=cancel_token,
            game_scoped=True,
        )

        _on_progress = _make_throttled_progress(self.window, game_name, "staging", cancel_token)

        def _task():
            return manager.stage_mods_batch(
                game_name,
                valid_items,
                progress_callback=_on_progress,
                cancel_token=cancel_token,
            )

        def _success(res):
            if not self._lifecycle_context_current(game_name):
                return
            successful, failed = res
            if cancel_token.is_set():
                self.window.finish_batch_task(
                    "staging",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_cancelled"),
                )
            else:
                self.window.finish_batch_task(
                    "staging",
                    translate(
                        "ui.controllers.mod_actions.lifecycle.batch_task.staging_progress",
                        count=len(successful),
                        total=total_mods,
                    ),
                )
            replaced_count = sum(len(v) for v in res.replaced.values())
            self.window._refresh_items_batch(
                successful, new_status=ModStatus.DISABLED, replaced_files_map=res.replaced
            )

            if failed:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.staged_with_failures",
                        success=len(successful),
                        failed=len(failed),
                    )
                )
            elif replaced_count > 0:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.staged_with_replaced",
                        count=len(successful),
                        replaced=replaced_count,
                    )
                )
            else:
                self.show_toast(
                    translate_plural(
                        "ui.controllers.mod_actions.lifecycle.staged_count",
                        len(successful),
                    )
                )

        def _error(err):
            if not self._lifecycle_context_current(game_name):
                return
            self.window.finish_batch_task(
                "staging",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.staging_failed"),
            )
            self.show_toast(
                translate("ui.controllers.mod_actions.lifecycle.failed_stage", error=err)
            )

        run_in_background(_task, _success, _error, heavy=True)

    def on_unstage_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        valid_items = self._resolve_lifecycle_items(mod_uid, "unstage")
        if not valid_items:
            return

        game_name = get_active_game_id()
        if getattr(self.window, "is_viewing_inactive_profile", False):
            self._apply_draft_status(valid_items, ModStatus.DOWNLOADED)
            return

        mod_uids = [it.mod_uid for it in valid_items if it.mod_uid]
        file_names = {it.active_file_name for it in valid_items if it.active_file_name}

        def _do_execute_unstage():
            if not self._live_deployment_context_current(game_name):
                return
            cancel_token = threading.Event()
            total_mods = len(valid_items)
            self.window.start_batch_task(
                "unstaging",
                translate("ui.controllers.mod_actions.lifecycle.batch_task.unstaging_title"),
                total_mods,
                cancel_token=cancel_token,
                game_scoped=True,
            )

            _on_progress = _make_throttled_progress(
                self.window, game_name, "unstaging", cancel_token
            )

            def _task():
                manager = self.manager
                return manager.unstage_mods_batch(
                    game_name,
                    valid_items,
                    progress_callback=_on_progress,
                    cancel_token=cancel_token,
                )

            def _success(res):
                if not self._lifecycle_context_current(game_name):
                    return
                successful, failed = res
                if cancel_token.is_set():
                    self.window.finish_batch_task(
                        "unstaging",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.unstaging_cancelled"
                        ),
                    )
                else:
                    self.window.finish_batch_task(
                        "unstaging",
                        translate(
                            "ui.controllers.mod_actions.lifecycle.batch_task.unstaging_progress",
                            count=len(successful),
                            total=total_mods,
                        ),
                    )
                if failed:
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.lifecycle.unstaged_with_failures",
                            success=len(successful),
                            failed=len(failed),
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.lifecycle.unstaged_count",
                            len(successful),
                        )
                    )
                self.window._refresh_items_batch(successful, new_status=ModStatus.DOWNLOADED)
                self.schedule_collision_check(game_name)

            def _error(err):
                if not self._lifecycle_context_current(game_name):
                    return
                self.window.finish_batch_task(
                    "unstaging",
                    translate("ui.controllers.mod_actions.lifecycle.batch_task.unstaging_failed"),
                )
                self.show_toast(
                    translate("ui.controllers.mod_actions.lifecycle.failed_unstage", error=err)
                )

            run_in_background(_task, _success, _error, heavy=True)

        self.window._confirm_active_dependents_impact(
            game_name, mod_uids, "unstage", _do_execute_unstage, target_file_names=file_names
        )

    def _calculate_mod_sizes(self, item: ModItem) -> tuple[int, int]:
        """Returns (archive_size_bytes, staged_size_bytes)."""
        game_name = get_active_game_id()
        return self.manager.mod_service.calculate_mod_sizes(
            game_name=game_name,
            mod_uid=item.mod_uid,
            title=item.title,
            files=item.files,
            active_status=item.active_status,
        )

    def _confirm_active_dependents_impact(
        self,
        game_name: str,
        target_mod_uids: list[str],
        action_verb: str,
        on_confirmed: Callable[[], None],
        target_file_names: set[str] | list[str] | None = None,
    ) -> None:
        """Prompt user if target mods are required by other currently active mods."""
        valid_ids: list[str] = [str(mid) for mid in target_mod_uids if mid]
        if not valid_ids:
            on_confirmed()
            return

        def _task():
            if target_file_names is not None:
                active_dependents = self.manager.get_deactivation_impact(
                    game_name, target_file_names, valid_ids
                )
            else:
                active_dependents = self.manager.get_active_dependents_for_mods(
                    game_name, valid_ids
                )
            display_ids: dict[str, str] = {}
            identities = (
                self.manager.db.identities
                if hasattr(self.manager, "db") and hasattr(self.manager.db, "identities")
                else None
            )
            if active_dependents and identities is not None:
                for target_id in active_dependents:
                    target_ident = identities.get(target_id)
                    if target_ident and target_ident.provider_mod_id:
                        display_ids[target_id] = str(target_ident.provider_mod_id)
            return active_dependents, display_ids

        def _on_done(result):
            if not self._lifecycle_context_current(game_name):
                return
            active_dependents, display_ids = result
            if not active_dependents:
                on_confirmed()
                return

            lines = []
            for target_id, deps in active_dependents.items():
                dep_names = ", ".join(
                    str(
                        d.get("name")
                        or (
                            f"Mod #{d.get('provider_mod_id')}"
                            if d.get("provider_mod_id")
                            else f"Mod #{d.get('mod_uid')}"
                        )
                    )
                    for d in deps[:3]
                )
                if len(deps) > 3:
                    more_count = len(deps) - 3
                    dep_names += translate_plural(
                        "ui.controllers.mod_actions.lifecycle.dialogs.more_dependents",
                        more_count,
                    )

                target_disp = display_ids.get(target_id, target_id)
                lines.append(
                    translate(
                        "ui.controllers.mod_actions.lifecycle.dialogs.mod_required_by",
                        id=target_disp,
                        dependents=dep_names,
                    )
                )

            detail_text = "\n".join(lines)
            body = translate(
                "ui.controllers.mod_actions.lifecycle.dialogs.active_dependents_body",
                action=action_verb,
                details=detail_text,
            )

            alert = Adw.AlertDialog.new(
                translate("ui.controllers.mod_actions.lifecycle.dialogs.active_dependents_heading"),
                body,
            )
            alert.add_response("cancel", translate("ui.common.cancel"))
            alert.add_response(
                "proceed",
                translate(
                    "ui.controllers.mod_actions.lifecycle.dialogs.action_anyway_btn",
                    action=action_verb.capitalize(),
                ),
            )
            alert.set_response_appearance("proceed", Adw.ResponseAppearance.DESTRUCTIVE)
            alert.set_default_response("cancel")
            alert.set_close_response("cancel")

            def _on_response(_dlg: Any, response: str) -> None:
                if not self._lifecycle_context_current(game_name):
                    return
                if response == "proceed":
                    on_confirmed()

            alert.connect("response", _on_response)
            alert.present(self.window)

        def _on_error(err):
            if not self._lifecycle_context_current(game_name):
                return
            logger.error("Failed checking active dependents impact: %s", err)
            on_confirmed()

        run_in_background(_task, _on_done, _on_error, heavy=True)
