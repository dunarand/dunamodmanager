from __future__ import annotations

import dataclasses
import logging
import threading
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.gui.controllers.base import (
    BaseController,
    get_active_game_id,
    get_config,
    run_in_background,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.desktop import open_url, reveal_in_file_manager

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)


class GameLauncher(BaseController):
    """Controller extracting game launching, prefix env preparation, dir openers,

    deployment verification, and integrity scanning.
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._launch_cancel: threading.Event | None = None
        self._closed = False
        self._game_checks: dict[str, threading.Event] = {}

    def close(self) -> None:
        """Detach launch workers and suppress callbacks after window teardown."""
        self._closed = True
        if self._launch_cancel is not None:
            self._launch_cancel.set()
        for token in self._game_checks.values():
            token.set()
        self._game_checks.clear()
        self.manager.launcher_service.close()

    def cancel_game_checks(self) -> None:
        """Clear progress when the active game changes."""
        if not self._game_checks:
            return
        for task_id, token in self._game_checks.items():
            token.set()
            self.window.remove_batch_task(task_id)
        self._game_checks.clear()

    def _is_current(self, game_name: str) -> bool:
        return not self._closed and get_active_game_id() == game_name

    def _start_game_check(self, task_id: str) -> threading.Event:
        previous = self._game_checks.get(task_id)
        if previous is not None:
            previous.set()
        token = threading.Event()
        self._game_checks[task_id] = token
        return token

    def _settle_game_check(
        self,
        game_name: str,
        task_id: str,
        token: threading.Event,
        *,
        allowed_active_games: set[str] | None = None,
    ) -> bool:
        if self._closed or self._game_checks.get(task_id) is not token:
            return False
        if allowed_active_games is None:
            if not self._is_current(game_name):
                return False
        elif get_active_game_id() not in allowed_active_games:
            return False
        del self._game_checks[task_id]
        return True

    def _report_check_progress(
        self,
        game_name: str,
        task_id: str,
        token: threading.Event,
        current: int,
        total: int,
        item_name: str,
        *,
        allowed_active_games: set[str] | None = None,
    ) -> None:
        def _update() -> bool:
            active_ok = (
                self._is_current(game_name)
                if allowed_active_games is None
                else (not self._closed and get_active_game_id() in allowed_active_games)
            )
            if active_ok and self._game_checks.get(task_id) is token and not token.is_set():
                self.window.update_batch_task(task_id, current, total, item_name)
            return GLib.SOURCE_REMOVE

        if not token.is_set():
            GLib.idle_add(_update)

    def launch_game(self, game_id: str | None = None, target_id: str | None = None) -> None:
        """Launches the specified game or currently active game executable with UI feedback."""
        if self._closed:
            return
        active_game = get_active_game_id()
        target_game = game_id or active_game or get_config().active_game_id
        if not target_game:
            self.show_toast(translate("ui.controllers.game_launcher.no_game_selected"))
            return
        self._launch_generation = getattr(self, "_launch_generation", 0) + 1
        launch_gen = self._launch_generation

        def _launch() -> None:
            if target_id is None:
                self._do_launch_game(target_game)
            else:
                self._do_launch_game(target_game, target_id=target_id)

        # Vanilla launches do not use proxy overrides.
        plugin = plugin_registry.find_plugin(target_game) if target_id != "vanilla" else None
        if plugin is None:
            _launch()
            return

        from dunamodmanager.core.models.enums import OverrideStatus
        from dunamodmanager.core.services.proton.environment import (
            OverrideEvaluationResult,
            ProtonEnvironmentService,
        )

        service = ProtonEnvironmentService()

        def _check() -> tuple[list[str], list[OverrideEvaluationResult]]:
            if service.detect_installed_binary_platform(plugin) == "linux":
                return service.evaluate_native_mod_compatibility(plugin), []
            if not plugin.proxy_overrides:
                return [], []
            return [], [
                ev
                for ev in service.evaluate_game_overrides(plugin)
                if ev.status == OverrideStatus.MISSING
            ]

        def _success(result: tuple[list[str], list[OverrideEvaluationResult]]) -> None:
            if (
                not self._is_current(active_game)
                or getattr(self, "_launch_generation", 0) != launch_gen
            ):
                return
            unmanaged, missing = result
            if unmanaged:
                self._prompt_unmanaged_dlls_before_launch(
                    target_game, unmanaged, target_id=target_id
                )
            elif missing:
                self._prompt_missing_overrides_before_launch(
                    target_game, missing, service, target_id=target_id
                )
            else:
                _launch()

        def _error(err: Exception) -> None:
            if (
                self._is_current(active_game)
                and getattr(self, "_launch_generation", 0) == launch_gen
            ):
                logger.debug("Failed checking pre-launch compatibility: %s", err)
                _launch()

        run_in_background(_check, _success, _error)

    def _prompt_missing_overrides_before_launch(
        self,
        target_game: str,
        missing: list[Any],
        service: Any,
        target_id: str | None = None,
    ) -> None:
        """Prompt user with an actionable warning when launching a game with
        missing Proton DLL overrides.
        """
        heading = translate("ui.controllers.game_launcher.missing_overrides_heading")
        details = ", ".join(f"{ev.rule.name} ({ev.rule.target_dll})" for ev in missing)
        body = translate(
            "ui.controllers.game_launcher.missing_overrides_body",
            details=details,
        )
        cancel_label = translate("ui.common.cancel")
        review_label = translate("ui.controllers.game_launcher.review_overrides")
        proceed_label = translate("ui.controllers.game_launcher.launch_anyway")

        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", cancel_label)
        dialog.add_response("review", review_label)
        dialog.add_response("proceed", proceed_label)
        dialog.set_response_appearance("proceed", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        active_game = get_active_game_id()

        def _on_response(_d: Any, response: str) -> None:
            if not self._is_current(active_game):
                return
            if response == "proceed":
                if target_id is not None:
                    self._do_launch_game(target_game, target_id=target_id)
                else:
                    self._do_launch_game(target_game)
            elif response == "review":
                self._open_override_detail_dialog(target_game, missing[0], service)

        dialog.connect("response", _on_response)
        dialog.present(self.window)

    def _prompt_unmanaged_dlls_before_launch(
        self,
        target_game: str,
        unmanaged: list[str],
        target_id: str | None = None,
    ) -> None:
        """Prompt user with an actionable warning when launching a native Linux game
        with unmanaged Windows PE DLLs."""
        heading = translate("ui.controllers.game_launcher.unmanaged_dlls_heading")
        details = ", ".join(unmanaged)
        body = translate(
            "ui.controllers.game_launcher.unmanaged_dlls_body",
            details=details,
        )
        cancel_label = translate("ui.common.cancel")
        proceed_label = translate("ui.controllers.game_launcher.launch_anyway")

        dialog = Adw.AlertDialog.new(heading, body)
        dialog.add_response("cancel", cancel_label)
        dialog.add_response("proceed", proceed_label)
        dialog.set_response_appearance("proceed", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        active_game = get_active_game_id()

        def _on_response(_d: Any, response: str) -> None:
            if not self._is_current(active_game):
                return
            if response == "proceed":
                if target_id is not None:
                    self._do_launch_game(target_game, target_id=target_id)
                else:
                    self._do_launch_game(target_game)

        dialog.connect("response", _on_response)
        dialog.present(self.window)

    def _open_override_detail_dialog(self, target_game: str, evaluation: Any, service: Any) -> None:
        from dunamodmanager.gui.dialogs.override_detail_dialog import OverrideDetailDialog

        if self._closed:
            return
        active_game = get_active_game_id()

        def _on_changed() -> None:
            if self._is_current(active_game) and target_game == active_game:
                self.window._refresh_framework_onboarding(target_game)

        dialog = OverrideDetailDialog(
            parent=self.window,
            game_id=target_game,
            evaluation=evaluation,
            proton_service=service,
            on_changed=_on_changed,
            show_ignore_button=True,
        )
        dialog.present()

    def _do_launch_game(self, target_game: str, target_id: str | None = None) -> None:
        if self._closed:
            return
        cancel_event = threading.Event()
        self._launch_cancel = cancel_event
        active_game = get_active_game_id()

        def current() -> bool:
            return (
                not self._closed
                and self._launch_cancel is cancel_event
                and not cancel_event.is_set()
                and get_active_game_id() == active_game
            )

        def _task():
            manager = self.manager
            if target_id is not None:
                return manager.launch_game(
                    target_game, target_id=target_id, cancel_event=cancel_event
                )
            return manager.launch_game(target_game, cancel_event=cancel_event)

        def _success(res):
            if not current():
                return
            if res and getattr(res, "used_fallback", False):
                self.show_toast(
                    translate(
                        "ui.controllers.game_launcher.fallback_to_vanilla",
                        game=target_game,
                    )
                )
            elif res and getattr(res, "steam_offline_warning", False):
                self.show_toast(translate("ui.controllers.game_launcher.steam_offline_advisory"))

            target_name = (
                res.target.name
                if res and getattr(res, "target", None) and hasattr(res.target, "name")
                else target_game
            )
            self.show_toast(
                translate(
                    "ui.controllers.game_launcher.launching_target",
                    game=target_game,
                    target=target_name,
                )
            )

        def _error(err: Exception):
            if not current():
                return
            err_msg = str(err)
            logger.error(f"Failed to launch {target_game}: {err_msg}")
            heading = translate("ui.controllers.game_launcher.cannot_launch_heading")
            ok_label = translate("ui.common.ok")
            dialog = Adw.AlertDialog.new(heading, err_msg)
            dialog.add_response("ok", ok_label)
            dialog.set_default_response("ok")
            dialog.set_close_response("ok")
            dialog.present(self.window)

        run_in_background(_task, _success, _error)

    def on_launch_game_clicked(self, _btn: Gtk.Button | None = None) -> None:
        """Launches the currently selected game executable."""
        self.launch_game()

    def on_launch_game_target(self, action: Any, param: Any) -> None:
        """Launch specific game targeted from context menu."""
        game_name = param.get_string() if param else None
        self.launch_game(game_name)

    def on_select_launch_target(self, action: Any, param: GLib.Variant) -> None:
        """Selects the active launch target for a game."""
        if self._closed:
            return
        game_id, target_id = param.unpack()
        plugin = plugin_registry.find_plugin(game_id)
        if not plugin:
            return
        previous_target = plugin.active_launch_target
        plugin.active_launch_target = target_id
        plugin_snapshot = (
            dataclasses.replace(plugin, active_launch_target=target_id)
            if dataclasses.is_dataclass(plugin) and not isinstance(plugin, type)
            else plugin
        )
        target = next((t for t in plugin.get_effective_launch_targets() if t.id == target_id), None)
        target_name = target.name if target else target_id

        def _task() -> None:
            plugin_registry.save_plugin(plugin_snapshot)

        def _success(_res: None) -> None:
            if self._closed or plugin.active_launch_target != target_id:
                return
            if hasattr(self.window, "_rebuild_launch_target_menu"):
                self.window._rebuild_launch_target_menu(game_id)
            self.show_toast(
                translate("ui.controllers.game_launcher.target_selected", target=target_name)
            )

        def _error(err: Exception) -> None:
            if plugin.active_launch_target == target_id:
                plugin.active_launch_target = previous_target
            logger.error(
                "Failed saving launch target '%s' for %s: %s",
                target_id,
                game_id,
                err,
                exc_info=True,
            )
            if not self._closed and hasattr(self.window, "_rebuild_launch_target_menu"):
                self.window._rebuild_launch_target_menu(game_id)

        run_in_background(_task, _success, _error)

    def on_launch_game_with_target(self, action: Any, param: GLib.Variant) -> None:
        """Launches the specified game directly with the provided target id."""
        game_id, target_id = param.unpack()
        self.launch_game(game_id=game_id, target_id=target_id)

    def on_browse_game_dir(self, action: Any, param: Any) -> None:
        """Open game deployment directory in file manager."""
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        plugin = plugin_registry.get_plugin(game_name)
        if plugin.deployment_root and plugin.deployment_root.exists():
            reveal_in_file_manager(plugin.deployment_root)
        else:
            self.show_toast(
                translate("ui.controllers.game_launcher.no_deployment_root", game=game_name)
            )

    def on_browse_game_staging(self, action: Any, param: Any) -> None:
        """Open game staging directory in file manager."""
        config = get_config()
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        staging_dir = config.get_game_staging_dir(game_name)
        if staging_dir.exists():
            reveal_in_file_manager(staging_dir)
        else:
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
                reveal_in_file_manager(staging_dir)
            except Exception as e:
                logger.error(f"Failed to open staging directory for {game_name}: {e}")
                self.show_toast(
                    translate("ui.controllers.game_launcher.staging_folder_missing", game=game_name)
                )

    def on_browse_game_downloads(self, action: Any, param: Any) -> None:
        """Open game downloads directory in file manager."""
        config = get_config()
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        game_domain = get_game_domain(game_name)
        dl_dir = config.get_game_download_dir(game_domain)
        if dl_dir.exists():
            reveal_in_file_manager(dl_dir)
        else:
            self.show_toast(
                translate("ui.controllers.game_launcher.downloads_folder_missing", game=game_name)
            )

    def on_open_game_logs(self, action: Any, param: Any) -> None:
        """Open the Game Logs dialog for the specified or active game."""
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        from dunamodmanager.gui.game_logs_dialog import GameLogsWindow

        plugin = plugin_registry.get_plugin(game_name)
        dialog = GameLogsWindow(plugin=plugin)
        dialog.set_transient_for(self.window)
        dialog.present()

    def on_open_game_nexus(self, action: Any, param: Any) -> None:
        """Open game page on Nexus Mods."""
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        plugin = plugin_registry.find_plugin(game_name)
        if plugin is not None:
            url = plugin.get_storefront_url("nexus")
            if url:
                open_url(url)
            return
        game_domain = get_game_domain(game_name)
        if game_domain:
            open_url(f"https://www.nexusmods.com/{game_domain}")

    def on_open_game_thunderstore(self, action: Any, param: Any) -> None:
        """Open game community page on Thunderstore."""
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        plugin = plugin_registry.find_plugin(game_name)
        if plugin is None:
            return
        url = plugin.get_storefront_url("thunderstore")
        if url:
            open_url(url)

    def on_game_preferences_target(self, action: Any, param: Any) -> None:
        """Open the dedicated full-page Game Configuration view for the target game."""
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return
        return_to: str | None = None
        if hasattr(self.window, "stack") and self.window.stack:
            current_view = self.window.stack.get_visible_child_name()
            if current_view and current_view != "game_switcher":
                return_to = current_view
            self.window.stack.set_visible_child_name("game_switcher")
        if hasattr(self.window, "game_switcher_pane") and self.window.game_switcher_pane:
            self.window.game_switcher_pane.open_game_config(
                game_name,
                return_to_view=return_to,
            )

    def on_verify_clicked(self, _btn: Any = None) -> None:
        """Trigger deployment verification for the active game."""
        if self.window.stack.get_visible_child_name() in ("downloads", "logs"):
            self.window.stack.set_visible_child_name("list")
        game_name = get_active_game_id()
        logger.info(f"Verify button clicked for active game '{game_name}'")
        self.window.on_verify_game_target(None, GLib.Variant.new_string(game_name))

    def on_verify_game_target(self, action: Any, param: Any) -> None:
        """Scan and verify deployment integrity for a game."""
        if self._closed:
            return
        active_game = get_active_game_id()
        game_name = param.get_string() if param else active_game
        if not game_name:
            return
        allowed_active_games = {active_game, game_name}

        self.show_toast(
            translate("ui.controllers.game_launcher.verifying_deployment", game=game_name)
        )

        cancel_token = self._start_game_check("verification")

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            self._report_check_progress(
                game_name,
                "verification",
                cancel_token,
                cur,
                tot,
                item_name,
                allowed_active_games=allowed_active_games,
            )

        self.window.start_batch_task(
            "verification",
            translate("ui.controllers.game_launcher.batch_task.verification_title"),
            0,
            cancel_token=cancel_token,
        )

        def _task():
            manager = self.manager
            return manager.verify_game_deployment(
                game_name,
                skip_ignored=True,
                progress_callback=_on_progress,
                cancel_token=cancel_token,
            )

        def _success(report):
            if not self._settle_game_check(
                game_name,
                "verification",
                cancel_token,
                allowed_active_games=allowed_active_games,
            ):
                return
            if cancel_token.is_set():
                self.window.finish_batch_task(
                    "verification",
                    translate("ui.controllers.game_launcher.batch_task.verification_cancelled"),
                )
                return
            is_active_game = self._is_current(game_name)
            if is_active_game:
                issues_map = report.issues_by_mod
                mod_uids_map = getattr(report, "mod_uids", {}) or {}
                issue_uids = {str(k) for k in issues_map} | {
                    str(mod_uids_map[k]) for k in issues_map if k in mod_uids_map
                }
                affected_items = []
                for i in range(self.window.list_store.get_n_items()):
                    item = self.window.list_store.get_item(i)
                    if isinstance(item, ModItem):
                        needs_rep = str(item.mod_uid) in issue_uids or item.group_id in issue_uids
                        if item.needs_repair != needs_rep:
                            item.needs_repair = needs_rep
                            affected_items.append(item)
                if hasattr(self.window, "_refresh_items_batch"):
                    self.window._refresh_items_batch(affected_items)
                else:
                    for item in affected_items:
                        self.window._refresh_item_inplace(item)

            healthy = report.healthy_count
            total = report.total_enabled
            self.window.finish_batch_task(
                "verification",
                translate(
                    "ui.controllers.game_launcher.batch_task.verification_summary",
                    healthy=healthy,
                    total=total,
                ),
            )

            if report.has_issues:
                if is_active_game:
                    if hasattr(self.window, "stack") and self.window.stack:
                        self.window.stack.set_visible_child_name("deployment_health")
                    if hasattr(self.window, "deployment_health_pane"):
                        health_pane = self.window.deployment_health_pane
                        if getattr(health_pane, "current_game", None) != game_name and hasattr(
                            health_pane, "on_game_changed"
                        ):
                            health_pane.on_game_changed(game_name)
                        health_pane.run_scan(preloaded_scan_report=report)
            else:
                skipped = getattr(report, "skipped_count", 0) or 0
                degraded = getattr(report, "degraded_keys", None)
                if skipped > 0 or bool(degraded):
                    self.show_toast(
                        translate(
                            "ui.controllers.game_launcher.batch_task.verification_summary",
                            healthy=healthy,
                            total=total,
                        )
                    )
                else:
                    self.show_toast(
                        translate(
                            "ui.controllers.game_launcher.deployment_verified_intact",
                            game=game_name,
                        )
                    )

        def _error(err: Exception):
            if not self._settle_game_check(
                game_name,
                "verification",
                cancel_token,
                allowed_active_games=allowed_active_games,
            ):
                return
            self.window.finish_batch_task(
                "verification",
                translate("ui.controllers.game_launcher.batch_task.verification_failed"),
            )
            self.show_toast(
                translate("ui.controllers.game_launcher.verification_failed", error=str(err))
            )

        run_in_background(_task, _success, _error)

    def on_scan_game_target(self, action: Any, param: Any) -> None:
        """Alias to on_verify_game_target."""
        if self._closed:
            return
        self.window.on_verify_game_target(action, param)

    def on_scan_game(self, action: Any, param: Any) -> None:
        game_name = get_active_game_id()
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root

        if not self._is_current(game_name):
            return
        if not deployment_root:
            self.show_toast(
                translate("ui.controllers.game_launcher.invalid_deployment_root", game=game_name)
            )
            return

        def _task():
            if not deployment_root.exists():
                return None
            return self.manager.scan_game(game_name, deployment_root)

        def _success(count):
            if self._closed:
                return
            self._end_busy()
            if not self._is_current(game_name):
                return
            if count is None:
                self.show_toast(
                    translate(
                        "ui.controllers.game_launcher.invalid_deployment_root", game=game_name
                    )
                )
                return
            self.show_toast(
                translate_plural("ui.controllers.game_launcher.scanned_entries_cached", count)
            )

        def _error(err):
            if self._closed:
                return
            self._end_busy()
            if not self._is_current(game_name):
                return
            self.show_toast(translate("ui.controllers.game_launcher.scan_failed", error=str(err)))

        self._begin_busy()
        run_in_background(_task, _success, _error)

    def _on_repair_dialog_finished(
        self, game_name: str, repair_ids: list[str], ignore_ids: list[str]
    ) -> None:
        if not self._is_current(game_name):
            return
        manager = self.manager
        if ignore_ids:

            def _ignore() -> None:
                manager.ignore_mods_repair_batch(game_name, ignore_ids, ignored=True)

            def _on_ignored(_: None) -> None:
                if not self._is_current(game_name):
                    return
                self.show_toast(
                    translate_plural(
                        "ui.controllers.game_launcher.ignored_repairs"
                        if repair_ids
                        else "ui.controllers.game_launcher.marked_ignored_repairs",
                        len(ignore_ids),
                    )
                )
                affected_items = []
                for i in range(self.window.list_store.get_n_items()):
                    item = self.window.list_store.get_item(i)
                    if isinstance(item, ModItem) and (
                        str(item.mod_uid) in ignore_ids or item.group_id in ignore_ids
                    ):
                        item.needs_repair = False
                        affected_items.append(item)
                if hasattr(self.window, "_refresh_items_batch"):
                    self.window._refresh_items_batch(affected_items)
                else:
                    for item in affected_items:
                        self.window._refresh_item_inplace(item)
                if repair_ids:
                    self._on_repair_dialog_finished(game_name, repair_ids, [])

            def _on_ignore_error(err: Exception) -> None:
                if self._is_current(game_name):
                    self.show_toast(
                        translate("ui.controllers.game_launcher.repair_failed", error=str(err))
                    )

            run_in_background(_ignore, _on_ignored, _on_ignore_error)
            return

        if repair_ids:
            self.show_toast(
                translate_plural("ui.controllers.game_launcher.repairing_mods", len(repair_ids))
            )

            cancel_token = self._start_game_check("repair")
            total_repairs = len(repair_ids)
            self.window.start_batch_task(
                "repair",
                translate("ui.controllers.game_launcher.batch_task.repair_title"),
                total_repairs,
                cancel_token=cancel_token,
            )

            def _on_progress(cur: int, tot: int, item_name: str) -> None:
                self._report_check_progress(game_name, "repair", cancel_token, cur, tot, item_name)

            def _task():
                return manager.repair_mods_batch(
                    game_name,
                    repair_ids,
                    progress_callback=_on_progress,
                    cancel_token=cancel_token,
                )

            def _success(repaired: list[str]):
                if not self._settle_game_check(game_name, "repair", cancel_token):
                    return
                if cancel_token.is_set():
                    self.window.finish_batch_task(
                        "repair",
                        translate("ui.controllers.game_launcher.batch_task.repair_cancelled"),
                    )
                else:
                    self.window.finish_batch_task(
                        "repair",
                        translate(
                            "ui.controllers.game_launcher.batch_task.repair_summary",
                            count=len(repaired),
                            total=total_repairs,
                        ),
                    )
                self.show_toast(
                    translate_plural("ui.controllers.game_launcher.repaired_success", len(repaired))
                )
                affected_items = []
                for i in range(self.window.list_store.get_n_items()):
                    item = self.window.list_store.get_item(i)
                    if isinstance(item, ModItem) and (
                        str(item.mod_uid) in repaired or item.group_id in repaired
                    ):
                        item.needs_repair = False
                        affected_items.append(item)
                if hasattr(self.window, "_refresh_items_batch"):
                    self.window._refresh_items_batch(affected_items)
                else:
                    for item in affected_items:
                        self.window._refresh_item_inplace(item)

            def _error(err: Exception):
                if not self._settle_game_check(game_name, "repair", cancel_token):
                    return
                self.window.finish_batch_task(
                    "repair",
                    translate("ui.controllers.game_launcher.batch_task.repair_failed"),
                )
                self.show_toast(
                    translate("ui.controllers.game_launcher.repair_failed", error=str(err))
                )

            run_in_background(_task, _success, _error)

    def on_check_integrity_mod(self, action: Any, param: Any) -> None:
        if self._closed:
            return
        mod_uid = param.get_string()
        if mod_uid == "BATCH":
            items = self.window._get_selected_mods()
        else:
            item = self.window._get_mod_item_by_id(mod_uid)
            items = [item] if item else []

        valid_items = [i for i in items if i]
        if not valid_items:
            return

        game_name = get_active_game_id()
        mod_uids = [str(i.mod_uid) for i in valid_items]
        self.show_toast(
            translate_plural("ui.controllers.game_launcher.checking_integrity", len(mod_uids))
        )

        cancel_token = self._start_game_check("verification")
        total_mods = len(mod_uids)
        self.window.start_batch_task(
            "verification",
            translate("ui.controllers.game_launcher.batch_task.integrity_title"),
            total_mods,
            cancel_token=cancel_token,
        )

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            self._report_check_progress(
                game_name, "verification", cancel_token, cur, tot, item_name
            )

        def _task():
            manager = self.manager
            return manager.verify_mods_integrity(
                game_name,
                mod_uids,
                progress_callback=_on_progress,
                cancel_token=cancel_token,
            )

        def _success(report):
            if not self._settle_game_check(game_name, "verification", cancel_token):
                return
            if cancel_token.is_set():
                self.window.finish_batch_task(
                    "verification",
                    translate("ui.controllers.game_launcher.batch_task.integrity_cancelled"),
                )
                return
            issues_map = report.issues_by_mod
            mod_uids_map = getattr(report, "mod_uids", {}) or {}
            issue_uids = {str(k) for k in issues_map} | {
                str(mod_uids_map[k]) for k in issues_map if k in mod_uids_map
            }
            for item in valid_items:
                item.needs_repair = str(item.mod_uid) in issue_uids or item.group_id in issue_uids

            self.window.finish_batch_task(
                "verification",
                translate(
                    "ui.controllers.game_launcher.batch_task.integrity_summary",
                    healthy=report.healthy_count,
                    total=report.total_enabled,
                ),
            )

            if report.has_issues:
                if hasattr(self.window, "stack") and self.window.stack:
                    self.window.stack.set_visible_child_name("deployment_health")
                if hasattr(self.window, "deployment_health_pane"):
                    health_pane = self.window.deployment_health_pane
                    if getattr(health_pane, "current_game", None) != game_name and hasattr(
                        health_pane, "on_game_changed"
                    ):
                        health_pane.on_game_changed(game_name)
                    health_pane.run_scan(preloaded_scan_report=report)
            else:
                skipped = getattr(report, "skipped_count", 0) or 0
                degraded = getattr(report, "degraded_keys", None)
                if skipped > 0 or bool(degraded):
                    self.show_toast(
                        translate(
                            "ui.controllers.game_launcher.batch_task.integrity_summary",
                            healthy=report.healthy_count,
                            total=report.total_enabled,
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.game_launcher.integrity_verified_intact", len(mod_uids)
                        )
                    )

        def _error(err: Exception):
            if not self._settle_game_check(game_name, "verification", cancel_token):
                return
            self.window.finish_batch_task(
                "verification",
                translate("ui.controllers.game_launcher.batch_task.integrity_failed"),
            )
            self.show_toast(
                translate("ui.controllers.game_launcher.integrity_check_failed", error=str(err))
            )

        run_in_background(_task, _success, _error)

    def on_repair_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        if mod_uid == "BATCH":
            items = self.window._get_selected_mods()
        else:
            item = self.window._get_mod_item_by_id(mod_uid)
            items = [item] if item else []

        valid_items = [i for i in items if i]
        if mod_uid == "BATCH":
            valid_items = [i for i in valid_items if i.needs_repair]
        if not valid_items:
            return

        game_name = get_active_game_id()
        repair_ids = [str(i.mod_uid) for i in valid_items]
        self.window._on_repair_dialog_finished(game_name, repair_ids, [])

    def on_ignore_repair_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        if mod_uid == "BATCH":
            items = self.window._get_selected_mods()
        else:
            item = self.window._get_mod_item_by_id(mod_uid)
            items = [item] if item else []

        valid_items = [i for i in items if i]
        if mod_uid == "BATCH":
            valid_items = [i for i in valid_items if i.needs_repair]
        if not valid_items:
            return

        game_name = get_active_game_id()
        ignore_ids = [str(i.mod_uid) for i in valid_items]
        self.window._on_repair_dialog_finished(game_name, [], ignore_ids)
