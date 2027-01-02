from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.events import ActivityFeedUpdated, event_bus
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.base import (
    BaseController,
    get_active_game_id,
    get_config,
    run_in_background,
)
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.utils.desktop import open_url
from dunamodmanager.gui.utils.markup import make_plain_toast

if TYPE_CHECKING:
    from dunamodmanager.core.services.mod_metadata_sync import ModCheckStatus
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)


class UpdateCheckController(BaseController):
    """Controller extracting update checking, scheduled background timer,

    and in-place update state updates.
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)
        self._scheduled_update_source_id: int | None = None
        self._update_task_token: threading.Event | None = None
        self._requirements_cancelled = threading.Event()
        self._dmm_update_check_in_flight = False
        self._dmm_update_dialog: Any = None

    def _is_window_closed(self) -> bool:
        return getattr(self.window, "_subscriptions_cleaned", False) is True

    def _is_active_game(self, game_name: str) -> bool:
        cfg = get_config()
        cfg_active = getattr(cfg, "active_game_id", None)
        if isinstance(cfg_active, str) and cfg_active:
            return cfg_active == game_name
        active_id = get_active_game_id()
        if isinstance(active_id, str) and active_id:
            return active_id == game_name
        win_active = getattr(self.window, "current_game", None)
        if isinstance(win_active, str) and win_active:
            return win_active == game_name
        return True

    def cleanup(self) -> None:
        """Cancel the scheduled timer and outstanding update work."""
        if self._update_task_token is not None:
            self._update_task_token.set()
            self._update_task_token = None
        self._requirements_cancelled.set()
        self._dmm_update_dialog = None
        if self._scheduled_update_source_id is not None:
            try:
                GLib.source_remove(self._scheduled_update_source_id)
            except Exception as e:
                logger.debug("Failed to remove scheduled update timer: %s", e)
            self._scheduled_update_source_id = None

    def _setup_scheduled_updates(self) -> None:
        """Start or reconfigure the recurring background update check timer."""
        if self._is_window_closed():
            return
        config = get_config()
        if self._scheduled_update_source_id is not None:
            GLib.source_remove(self._scheduled_update_source_id)
            self._scheduled_update_source_id = None

        if getattr(config, "smart_update_scheduled_enabled", False) is True:
            raw_interval = getattr(config, "smart_update_schedule_interval_hours", 24)
            try:
                interval_hours = max(1, int(raw_interval))
            except (TypeError, ValueError) as e:
                logger.debug(
                    "Invalid smart_update_schedule_interval_hours (%r), fallback to 24h: %s",
                    raw_interval,
                    e,
                )
                interval_hours = 24
            interval_seconds = interval_hours * 3600

            now = time.time()
            last_check = getattr(config, "last_update_check_timestamp", 0.0)
            if last_check > 0:
                elapsed = now - last_check
                if elapsed >= interval_seconds:
                    initial_delay = 30  # Due now; execute shortly after startup
                else:
                    initial_delay = max(5, int(interval_seconds - elapsed))
            else:
                initial_delay = interval_seconds

            def _on_recurring_timer() -> bool:
                if self._is_window_closed():
                    self._scheduled_update_source_id = None
                    return False
                logger.info(f"Scheduled update check timer fired (interval: {interval_hours}h)")
                self.window.check_for_updates_async(is_scheduled=True)
                return True

            def _on_initial_timer() -> bool:
                if self._is_window_closed():
                    self._scheduled_update_source_id = None
                    return False
                logger.info("Initial scheduled update check timer fired")
                self.window.check_for_updates_async(is_scheduled=True)
                self._scheduled_update_source_id = GLib.timeout_add_seconds(
                    interval_seconds, _on_recurring_timer
                )
                return False

            self._scheduled_update_source_id = GLib.timeout_add_seconds(
                initial_delay, _on_initial_timer
            )
            logger.debug(
                f"Scheduled update check active (interval: {interval_hours}h, "
                f"initial in {initial_delay}s)"
            )

    def _start_update_task(
        self, title: str, total: int = 0, *, is_scheduled: bool = False
    ) -> threading.Event:
        previous_token = self._update_task_token
        if previous_token is not None:
            previous_token.set()
        cancel_token = threading.Event()
        self._update_task_token = cancel_token
        if not is_scheduled:
            self.show_toast(title)
        self.window.start_batch_task("updates", title, total, cancel_token=cancel_token)
        return cancel_token

    def _can_finish_update(self, cancel_token: threading.Event) -> bool:
        if self._is_window_closed() or self._update_task_token is not cancel_token:
            return False
        if cancel_token.is_set():
            self._finish_update_task(
                cancel_token, translate("ui.controllers.update_checker.update_cancelled")
            )
            return False
        return True

    def _finish_update_task(
        self, cancel_token: threading.Event, summary: str | None = None
    ) -> None:
        if self._update_task_token is not cancel_token:
            return
        self._update_task_token = None
        if summary is None:
            self.window.remove_batch_task("updates")
        else:
            self.window.finish_batch_task("updates", summary)

    def check_for_updates_async(
        self,
        is_scheduled: bool = False,
        is_manual_button: bool = False,
    ) -> None:
        """Perform update check for the active game."""
        if self._is_window_closed():
            return
        config = get_config()
        title = translate("ui.controllers.update_checker.checking_updates")
        game_name = get_active_game_id()
        cancel_token = self._start_update_task(title, is_scheduled=is_scheduled)

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            def _apply_progress() -> bool:
                if (
                    self._is_window_closed()
                    or self._update_task_token is not cancel_token
                    or cancel_token.is_set()
                    or not self._is_active_game(game_name)
                ):
                    return GLib.SOURCE_REMOVE
                self.window.update_batch_task("updates", cur, tot, item_name)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply_progress)

        def _task():
            result = self._run_update_check(game_name, cancel_token, _on_progress)
            outcomes = result[0] if isinstance(result, tuple) and result else {}
            from dunamodmanager.core.services.mod_metadata_sync import ModCheckStatus

            all_failed = bool(outcomes) and all(
                status == ModCheckStatus.FAILED for status in outcomes.values()
            )
            if not cancel_token.is_set() and not all_failed:
                config.last_update_check_timestamp = time.time()
                config.save_settings()
            return result

        def _on_check_updates_success(result) -> None:
            if not self._can_finish_update(cancel_token):
                return
            if not self._is_active_game(game_name):
                self._finish_update_task(cancel_token)
                return
            outcomes, mods, critical_activities, unread_activities = result
            outdated_count = self._finish_update_check(
                outcomes, mods, cancel_token, is_scheduled=is_scheduled
            )
            self._notify_update_activities(game_name, critical_activities, unread_activities)

            def _on_mods_loaded() -> None:
                if self._is_window_closed() or not self._is_active_game(game_name):
                    return
                # Auto-apply "Updates available" filter if enabled and triggered by
                # middle island button
                if (
                    is_manual_button
                    and outdated_count > 0
                    and getattr(config, "auto_filter_updates_on_check", False)
                ):
                    if hasattr(self.window, "filter_panel"):
                        self.window.filter_panel.apply_updates_available_filter()

            self.window.load_mods_from_db(immediate=True, on_loaded=_on_mods_loaded)

        def _on_check_updates_error(err: Exception) -> None:
            if not self._can_finish_update(cancel_token):
                return
            if not self._is_active_game(game_name):
                self._finish_update_task(cancel_token)
                return
            self._finish_update_task(
                cancel_token, translate("ui.controllers.update_checker.update_failed")
            )
            self.window.on_fetch_error(err, game_name)

        run_in_background(
            task=_task,
            on_success=_on_check_updates_success,
            on_error=_on_check_updates_error,
            heavy=True,
        )

    def _show_activity_alert_dialog(self, activities: list[dict[str, Any]]) -> None:
        """Prompt a notification dialog informing the user of critical mod activity changes."""
        lines: list[str] = []
        for act in activities[:5]:
            title = act.get("mod_title", translate("ui.downloads.row.unknown_mod"))
            cat = act.get("category_name", "")
            fname = act.get("file_name") or act.get("name") or ""
            if cat == "FILE_DEMOTED":
                lines.append(
                    translate(
                        "ui.controllers.update_checker.activity_dialog.demoted",
                        title=title,
                        file=fname,
                    )
                )
            elif cat == "NEW_MAIN_BRANCH":
                lines.append(
                    translate(
                        "ui.controllers.update_checker.activity_dialog.new_branch",
                        title=title,
                        file=fname,
                    )
                )
            elif cat == "MOD_DELETED":
                lines.append(
                    translate(
                        "ui.controllers.update_checker.activity_dialog.deleted",
                        title=title,
                        file=fname,
                    )
                )
            else:
                lines.append(
                    translate(
                        "ui.controllers.update_checker.activity_dialog.changed",
                        title=title,
                        file=fname,
                    )
                )

        if len(activities) > 5:
            lines.append(
                translate_plural(
                    "ui.controllers.update_checker.activity_dialog.more_activities",
                    len(activities) - 5,
                )
            )

        intro = translate("ui.controllers.update_checker.activity_dialog.body_intro")
        question = translate("ui.controllers.update_checker.activity_dialog.body_question")
        body = f"{intro}\n\n" + "\n".join(lines) + f"\n\n{question}"

        dialog = Adw.MessageDialog(
            transient_for=self.window,
            heading=translate("ui.controllers.update_checker.activity_dialog.heading"),
            body=body,
        )
        dialog.add_response(
            "dismiss",
            translate("ui.controllers.update_checker.activity_dialog.dismiss_btn"),
        )
        dialog.add_response(
            "view",
            translate("ui.controllers.update_checker.activity_dialog.view_btn"),
        )
        dialog.set_response_appearance("view", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("view")
        dialog.set_close_response("dismiss")

        def _on_response(_dlg: Adw.MessageDialog, response: str) -> None:
            if response == "view":
                if hasattr(self.window, "navigation"):
                    target_filter: str | None = None
                    if any(
                        a.get("category_name") == "NEW_MAIN_BRANCH" or a.get("category_id") == 10
                        for a in activities
                    ):
                        target_filter = "NEW_MAIN_BRANCH"
                    elif any(
                        a.get("category_name") == "FILE_DEMOTED" or a.get("category_id") == 9
                        for a in activities
                    ):
                        target_filter = "FILE_DEMOTED"
                    elif any(a.get("category_name") == "MOD_DELETED" for a in activities):
                        target_filter = "MOD_DELETED"
                    self.window.navigation.switch_to_activity_feed(filter_category=target_filter)

        dialog.connect("response", _on_response)
        dialog.present()

    def on_check_updates_clicked(self, _btn: Any = None) -> None:
        self.window.check_for_updates_async(is_scheduled=False, is_manual_button=True)

    def on_check_game_updates_target(self, action: Any, param: Any) -> None:
        """Perform update check for the specific targeted game."""
        if self._is_window_closed():
            return
        game_name = param.get_string() if param else get_active_game_id()
        if not game_name:
            return

        title = translate("ui.controllers.update_checker.checking_updates_for_game", game=game_name)
        cancel_token = self._start_update_task(title)

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            def _apply_progress() -> bool:
                if (
                    self._is_window_closed()
                    or self._update_task_token is not cancel_token
                    or cancel_token.is_set()
                ):
                    return GLib.SOURCE_REMOVE
                self.window.update_batch_task("updates", cur, tot, item_name)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply_progress)

        def _task():
            return self._run_update_check(game_name, cancel_token, _on_progress)

        def _on_check_updates_success(result) -> None:
            if not self._can_finish_update(cancel_token):
                return
            if self._is_active_game(game_name):
                self.window.load_mods_from_db(immediate=True)
            outcomes, mods, critical_activities, unread_activities = result
            self._finish_update_check(outcomes, mods, cancel_token, target_game=game_name)
            self._notify_update_activities(game_name, critical_activities, unread_activities)

        def _on_check_updates_error(err: Exception) -> None:
            if not self._can_finish_update(cancel_token):
                return
            self._finish_update_task(
                cancel_token, translate("ui.controllers.update_checker.update_failed")
            )
            logger.error(f"Update check failed for {game_name}: {err}")
            self.show_toast(
                translate(
                    "ui.controllers.update_checker.check_failed_for_game",
                    game=game_name,
                    error=str(err),
                )
            )

        run_in_background(
            task=_task,
            on_success=_on_check_updates_success,
            on_error=_on_check_updates_error,
            heavy=True,
        )

    def on_check_update_mod(self, action: Any, param: Any) -> None:
        if self._is_window_closed():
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

        provider_mod_uids = [str(i.mod_uid) for i in valid_items if not i.is_offsite]
        if not provider_mod_uids:
            self.show_toast(translate("ui.controllers.update_checker.no_nexus_mods_to_check"))
            return

        mod_uids = [str(i.mod_uid) for i in valid_items]

        total_mods = len(mod_uids)
        title = translate_plural(
            "ui.controllers.update_checker.checking_updates_for_mods", total_mods
        )
        game_name = get_active_game_id()
        cancel_token = self._start_update_task(title, total_mods)

        def _on_progress(cur: int, tot: int, item_name: str) -> None:
            def _apply_progress() -> bool:
                if (
                    self._is_window_closed()
                    or self._update_task_token is not cancel_token
                    or cancel_token.is_set()
                    or not self._is_active_game(game_name)
                ):
                    return GLib.SOURCE_REMOVE
                self.window.update_batch_task("updates", cur, tot, item_name)
                return GLib.SOURCE_REMOVE

            GLib.idle_add(_apply_progress)

        def _on_single_check_success(result) -> None:
            if not self._can_finish_update(cancel_token):
                return
            if not self._is_active_game(game_name):
                self._finish_update_task(cancel_token)
                return
            outcomes, updated_mods, critical_activities, unread_activities = result
            self._apply_mods_snapshot(game_name, provider_mod_uids, updated_mods)
            self._finish_update_check(outcomes, updated_mods, cancel_token)
            self._notify_update_activities(game_name, critical_activities, unread_activities)

        def _on_single_check_error(err: Exception) -> None:
            if not self._can_finish_update(cancel_token):
                return
            if not self._is_active_game(game_name):
                self._finish_update_task(cancel_token)
                return
            self._finish_update_task(
                cancel_token, translate("ui.controllers.update_checker.update_failed")
            )
            self.window.on_fetch_error(err, game_name)

        def task():
            return self._run_update_check(game_name, cancel_token, _on_progress, mod_uids)

        run_in_background(
            task=task,
            on_success=_on_single_check_success,
            on_error=_on_single_check_error,
            heavy=True,
        )

    def _finish_update_check(
        self,
        outcomes: dict[str, ModCheckStatus],
        mods: list[dict],
        cancel_token: threading.Event,
        *,
        is_scheduled: bool = False,
        target_game: str | None = None,
    ) -> int:
        from dunamodmanager.core.services.mod_metadata_sync import ModCheckStatus

        counts = Counter(outcomes.values())
        checked = counts[ModCheckStatus.CHECKED]
        skipped = counts[ModCheckStatus.SKIPPED]
        failed = counts[ModCheckStatus.FAILED]
        unavailable = counts[ModCheckStatus.UNAVAILABLE]
        if skipped or failed or unavailable:
            outdated_count = sum(
                1
                for mod in mods
                if mod.get("is_outdated")
                and outcomes.get(str(mod.get("mod_uid"))) == ModCheckStatus.CHECKED
            )
            summary = translate(
                "ui.controllers.update_checker.partial_summary",
                checked=checked,
                skipped=skipped,
                unavailable=unavailable,
                failed=failed,
            )
            if outdated_count:
                summary = translate(
                    "ui.controllers.update_checker.partial_with_updates",
                    summary=summary,
                    updates=translate_plural(
                        "ui.controllers.update_checker.updates_available_summary", outdated_count
                    ),
                )
            if target_game:
                toast = translate(
                    "ui.controllers.update_checker.partial_game", game=target_game, summary=summary
                )
            elif is_scheduled:
                toast = translate(
                    "ui.controllers.update_checker.partial_scheduled", summary=summary
                )
            else:
                toast = translate("ui.controllers.update_checker.partial_manual", summary=summary)
        else:
            outdated_count = sum(1 for mod in mods if mod.get("is_outdated"))
            if outdated_count:
                summary = translate_plural(
                    "ui.controllers.update_checker.updates_available_summary", outdated_count
                )
                if target_game:
                    toast = translate_plural(
                        "ui.controllers.update_checker.completed_game_updates_available",
                        outdated_count,
                        game=target_game,
                    )
                elif is_scheduled:
                    toast = translate_plural(
                        "ui.controllers.update_checker.scheduled_updates_available", outdated_count
                    )
                else:
                    toast = translate_plural(
                        "ui.controllers.update_checker.completed_updates_available", outdated_count
                    )
            else:
                summary = translate("ui.controllers.update_checker.all_mods_up_to_date")
                if target_game:
                    toast = translate(
                        "ui.controllers.update_checker.completed_game_no_updates", game=target_game
                    )
                elif is_scheduled:
                    toast = translate("ui.controllers.update_checker.scheduled_no_updates")
                else:
                    toast = translate("ui.controllers.update_checker.completed_no_updates")

        self.show_toast(toast)
        self._finish_update_task(cancel_token, summary)
        return outdated_count

    def _notify_update_activities(
        self, game_name: str, activities: list[dict], unread_count: int
    ) -> None:
        if activities and self._is_active_game(game_name):
            try:
                self._show_activity_alert_dialog(activities)
            except Exception:
                logger.exception("Failed to display update activity notifications")
        event_bus.publish(
            ActivityFeedUpdated(game_id=get_game_domain(game_name), unread_count=unread_count)
        )

    def _run_update_check(
        self,
        game_name: str,
        cancel_token: threading.Event,
        progress_callback: Callable[[int, int, str], None],
        mod_uids: list[str] | None = None,
    ) -> tuple[dict[str, ModCheckStatus], list[dict], list[dict], int]:
        """Run provider checks and collect the resulting library and activity on the worker."""
        from dunamodmanager.core.api import NexusAPIClient, nexus_client

        if cancel_token.is_set():
            return {}, [], [], 0
        known_activity_keys = self.manager.get_known_activity_keys(game_name)
        manager_client = getattr(self.manager, "nexus_client", None)
        shared_client = manager_client if isinstance(manager_client, NexusAPIClient) else None
        parse_fn = globals().get("parse_and_fetch_mods")
        if parse_fn is None:
            from dunamodmanager.core.services.mod_metadata_sync import (
                parse_and_fetch_mods as parse_fn,
            )

        outcomes = parse_fn(
            game_name,
            force_fetch=True,
            mod_uids=mod_uids,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            nexus_client=shared_client,
        )
        if cancel_token.is_set():
            return outcomes, [], [], 0
        (shared_client or nexus_client).log_api_limits()
        mods = (
            self.manager.get_local_mods(game_name, mod_uids=mod_uids)
            if mod_uids is not None
            else self.manager.get_local_mods(game_name)
        )
        activities: list[dict] = []
        unread = 0
        try:
            target_uids = set(mod_uids) if mod_uids is not None else None
            activities = [
                a
                for a in self.manager.get_activity_feed(game_name)
                if (target_uids is None or str(a.get("mod_uid")) in target_uids)
                and (str(a.get("mod_uid")), str(a.get("file_id"))) not in known_activity_keys
                and (
                    a.get("category_name") in ("FILE_DEMOTED", "NEW_MAIN_BRANCH", "MOD_DELETED")
                    or a.get("category_id") in (9, 10)
                )
            ]
            unread = self.manager.get_activity_unread_count(game_name)
        except Exception:
            logger.exception("Failed collecting activity notifications after update check")
        return outcomes, mods, activities, unread

    def _apply_mods_snapshot(
        self, game_name: str, mod_uids: list[str], updated_mods: list[dict]
    ) -> None:
        config = get_config()
        manager = self.manager
        updated_group_map = {f"{m['mod_uid']}_{m['title']}": m for m in updated_mods}
        updated_mod_uid_map = {str(m["mod_uid"]): m for m in updated_mods}

        target_mod_uids = {str(m_id) for m_id in mod_uids}
        matched_items: list[Any] = []
        if hasattr(self.window, "selection_model"):
            n = self.window.selection_model.get_n_items()
            for i in range(n):
                candidate = self.window.selection_model.get_item(i)
                if candidate is not None and (
                    str(getattr(candidate, "mod_uid", "") or "") in target_mod_uids
                    or str(getattr(candidate, "group_id", "") or "") in target_mod_uids
                ):
                    matched_items.append(candidate)
        if not matched_items:
            for m_id in mod_uids:
                item = self.window._get_mod_item_by_id(m_id)
                if item is not None:
                    matched_items.append(item)

        for item in matched_items:
            if item.group_id in updated_group_map:
                item.update_from_dict(updated_group_map[item.group_id])
            elif str(item.mod_uid) in updated_mod_uid_map:
                item.update_from_dict(updated_mod_uid_map[str(item.mod_uid)])

        # Re-evaluate sorting in case active status or version changed
        sorter = self.window.column_view.get_sorter()
        if sorter:
            sorter.changed(Gtk.SorterChange.DIFFERENT)

        # Refresh details pane if single mod was selected
        selected = self.window._get_selected_mods()
        if len(selected) == 1 and (
            selected[0].group_id in updated_group_map
            or str(selected[0].mod_uid) in updated_mod_uid_map
        ):
            if hasattr(self.window.details_pane, "update_metadata"):
                self.window.details_pane.update_metadata(selected[0])
            else:
                self.window.details_pane.bind_item(selected[0], force_rebuild=True)

        if getattr(config, "refetch_requirements_on_update", False) is True:
            targets = tuple(mod_uids)

            def _refetch_requirements() -> None:
                for mid in targets:
                    if self._requirements_cancelled.is_set():
                        return
                    if mid:
                        try:
                            manager.fetch_and_store_mod_requirements(game_name, mid)
                        except Exception as e:
                            logger.debug("Refetch requirements on update failed for %s: %s", mid, e)

            run_in_background(_refetch_requirements, heavy=True)

    def on_update_mod(self, action: Any, param: Any) -> None:
        mod_uid = param.get_string()
        if mod_uid == "BATCH":
            items = self.window._get_selected_mods()
        else:
            item = self.window._get_mod_item_by_id(mod_uid)
            items = [item] if item else []

        valid_items = [i for i in items if i and i.is_outdated and i.update_file_id]
        if not valid_items:
            self.show_toast(translate("ui.controllers.update_checker.no_updates_available"))
            return

        if len(valid_items) > 1:
            dialog = Adw.MessageDialog(
                transient_for=self.window,
                heading=translate_plural(
                    "ui.controllers.update_checker.open_tabs_dialog.heading", len(valid_items)
                ),
                body=translate_plural(
                    "ui.controllers.update_checker.open_tabs_dialog.body", len(valid_items)
                ),
            )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            dialog.add_response(
                "continue",
                translate("ui.controllers.update_checker.open_tabs_dialog.continue_btn"),
            )
            dialog.set_response_appearance("continue", Adw.ResponseAppearance.SUGGESTED)

            def on_response(dlg, response):
                if response == "continue":
                    self.window._open_update_urls(valid_items)

            dialog.connect("response", on_response)
            dialog.present()
        else:
            self.window._open_update_urls(valid_items)

    def _open_update_urls(self, items: list[ModItem]) -> None:
        game_name = getattr(self.window, "current_game", None) or get_active_game_id()
        mod_uids = list(dict.fromkeys(item.mod_uid for item in items if item.mod_uid))

        def _task() -> dict[str, dict[str, Any]]:
            domain = get_game_domain(game_name)
            return {
                mod_uid: {
                    "url": self.manager.get_mod_browser_url(game_name, mod_uid) or "",
                    "files": [
                        dict(row) for row in self.manager.db.get_mod_files_all(domain, mod_uid)
                    ],
                }
                for mod_uid in mod_uids
            }

        def _success(provider_data: dict[str, dict[str, Any]]) -> None:
            if self._is_window_closed():
                return
            active_game = getattr(self.window, "current_game", None) or get_active_game_id()
            if active_game == game_name and self._is_active_game(game_name):
                self._open_update_urls_resolved(items, game_name, provider_data)

        run_in_background(
            _task,
            _success,
            lambda err: logger.warning("Failed resolving update addresses: %s", err),
        )

    def _open_update_urls_resolved(
        self, items: list[ModItem], game_name: str, provider_data: dict[str, dict[str, Any]]
    ) -> None:
        cfg = get_config()
        game_domain = get_game_domain(game_name) if game_name else ""

        for item in items:
            mid = str(getattr(item, "mod_uid", "") or "")
            is_gh = bool(getattr(item, "is_github", False)) or item.is_github
            if is_gh:
                custom_url = str(provider_data.get(mid, {}).get("url") or "")
                open_gh_browser = bool(getattr(cfg, "open_github_updates_in_browser", True))
                if open_gh_browser or not custom_url:
                    base_url = custom_url.rstrip("/")
                    target_tag = ""
                    latest_ver = str(
                        getattr(item, "latest_version", "")
                        or getattr(item, "active_upstream_version", "")
                        or ""
                    ).strip()
                    if getattr(item, "update_file_id", "") and game_domain:
                        try:
                            m_files = provider_data.get(mid, {}).get("files", [])
                            for mf in m_files:
                                mf_dict = dict(mf)
                                if str(mf_dict.get("file_id")) == str(item.update_file_id):
                                    target_tag = str(mf_dict.get("tag_name") or "").strip()
                                    if not latest_ver:
                                        latest_ver = str(mf_dict.get("version") or "").strip()
                                    break
                        except Exception as e:
                            logger.debug("Failed resolving update file version: %s", e)

                    if not target_tag:
                        if latest_ver.startswith(("v", "V")):
                            target_tag = latest_ver
                        elif latest_ver:
                            target_tag = f"v{latest_ver}"

                    if base_url and target_tag:
                        open_url(f"{base_url}/releases/tag/{target_tag}")
                    elif base_url and latest_ver:
                        open_url(f"{base_url}/releases/tag/{latest_ver}")
                    elif base_url:
                        open_url(f"{base_url}/releases")
                else:
                    asset_id = str(getattr(item, "update_file_id", "") or "") or None
                    mod_title = str(getattr(item, "title", "") or mid)

                    def _gh_dl_task(
                        g_name: str = game_name,
                        c_url: str = custom_url,
                        a_id: str | None = asset_id,
                        m_title: str = mod_title,
                    ) -> Any:
                        return self.manager.download_github_release_asset(
                            g_name, c_url, asset_id=a_id, custom_name=m_title
                        )

                    def _gh_dl_ok(
                        _res: Any,
                        m_title: str = mod_title,
                    ) -> None:
                        if self._is_window_closed() or not self._is_active_game(game_name):
                            return
                        self.show_toast(
                            translate(
                                "ui.controllers.update_checker.github_download_queued",
                                name=m_title,
                            )
                        )
                        if cfg.focus_downloads_on_start:
                            self.window.switch_to_downloads()

                    def _gh_dl_err(err: Exception, c_url: str = custom_url) -> None:
                        logger.warning("GitHub background update download failed: %s", err)
                        if self._is_window_closed():
                            return
                        self.show_toast(
                            translate(
                                "ui.dialogs.add_github_mod.download_failed_toast",
                                error=str(err),
                            )
                        )
                        if c_url:
                            open_url(f"{c_url.rstrip('/')}/releases")

                    run_in_background(_gh_dl_task, _gh_dl_ok, _gh_dl_err)
                continue

            is_ts = bool(getattr(item, "is_thunderstore", False)) or item.is_thunderstore
            if is_ts:
                custom_url = str(provider_data.get(mid, {}).get("url") or "")
                open_ts_browser = bool(getattr(cfg, "open_thunderstore_updates_in_browser", False))
                if open_ts_browser or not custom_url:
                    if custom_url:
                        open_url(custom_url)
                else:
                    mod_title = str(getattr(item, "title", "") or mid)
                    latest_ver = (
                        str(
                            getattr(item, "latest_version", "")
                            or getattr(item, "active_upstream_version", "")
                            or ""
                        ).strip()
                        or None
                    )

                    def _ts_dl_task(
                        g_name: str = game_name,
                        c_url: str = custom_url,
                        ver: str | None = latest_ver,
                        m_title: str = mod_title,
                    ) -> Any:
                        return self.manager.download_thunderstore_package(
                            g_name, c_url, version=ver, custom_name=m_title
                        )

                    def _ts_dl_ok(
                        _res: Any,
                        m_title: str = mod_title,
                    ) -> None:
                        if self._is_window_closed() or not self._is_active_game(game_name):
                            return
                        self.show_toast(
                            translate(
                                "ui.controllers.update_checker.thunderstore_download_queued",
                                name=m_title,
                            )
                        )
                        if cfg.focus_downloads_on_start:
                            self.window.switch_to_downloads()

                    def _ts_dl_err(err: Exception, c_url: str = custom_url) -> None:
                        logger.warning("Thunderstore background update download failed: %s", err)
                        if self._is_window_closed():
                            return
                        self.show_toast(
                            translate(
                                "ui.dialogs.add_thunderstore_mod.download_failed_toast",
                                error=str(err),
                            )
                        )
                        if c_url:
                            open_url(c_url)

                    run_in_background(_ts_dl_task, _ts_dl_ok, _ts_dl_err)
                continue

            # Provider addresses come from the registry snapshot, never the UUID.
            if not item.is_nexus:
                continue
            origin = str(provider_data.get(mid, {}).get("url") or "")
            if not origin:
                continue
            browser_url = f"{origin}?tab=files&file_id={item.update_file_id}&nmm=1"
            open_nx_browser = bool(getattr(cfg, "open_nexus_updates_in_browser", True))
            if open_nx_browser:
                open_url(browser_url)
            else:
                fid = str(getattr(item, "update_file_id", "") or "")
                mod_title = str(getattr(item, "title", "") or mid)

                def _nx_dl_task(
                    dom: str = game_domain,
                    m_id: str = mid,
                    f_id: str = fid,
                ) -> Any:
                    return self.manager.download_mod(dom, m_id, file_id=f_id)

                def _nx_dl_ok(
                    res: Any,
                    b_url: str = browser_url,
                    m_title: str = mod_title,
                ) -> None:
                    if self._is_window_closed() or not self._is_active_game(game_name):
                        return
                    if res is None:
                        self.show_toast(
                            translate("ui.controllers.update_checker.nexus_premium_fallback_toast")
                        )
                        open_url(b_url)
                    else:
                        self.show_toast(
                            translate(
                                "ui.controllers.update_checker.nexus_download_queued",
                                name=m_title,
                            )
                        )
                        if cfg.focus_downloads_on_start:
                            self.window.switch_to_downloads()

                def _nx_dl_err(err: Exception, b_url: str = browser_url) -> None:
                    logger.debug("Nexus background download fallback to browser: %s", err)
                    if self._is_window_closed():
                        return
                    self.show_toast(
                        translate("ui.controllers.update_checker.nexus_premium_fallback_toast")
                    )
                    open_url(b_url)

                run_in_background(_nx_dl_task, _nx_dl_ok, _nx_dl_err)

    def open_update_urls(self, items: list[ModItem]) -> None:
        self._open_update_urls(items)

    def on_toggle_ignore_updates_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        game_name = get_active_game_id()
        manager = self.manager

        if target_id == "BATCH":
            selected_mods = self.window._get_selected_mods()
            if not selected_mods:
                return
            any_unignored = any(not getattr(m, "update_ignored", False) for m in selected_mods)
            new_ignored = any_unignored

            def _task():
                for m in selected_mods:
                    if getattr(m, "mod_uid", None):
                        manager.set_mod_update_ignored(
                            game_name, str(m.mod_uid), ignored=new_ignored
                        )

            def _success(_res):
                if self._is_window_closed() or not self._is_active_game(game_name):
                    return
                for m in selected_mods:
                    m.update_ignored = new_ignored
                key = (
                    "ui.controllers.update_checker.ignored_updates_mods"
                    if new_ignored
                    else "ui.controllers.update_checker.restored_updates_mods"
                )
                self.show_toast(translate_plural(key, len(selected_mods)))
                self.window.filter.changed(Gtk.FilterChange.DIFFERENT)

            def _error(err):
                if self._is_window_closed() or not self._is_active_game(game_name):
                    return
                self.show_toast(
                    translate("ui.controllers.update_checker.toggle_ignored_failed", error=str(err))
                )

            run_in_background(_task, _success, _error)
            return

        item = self.window._get_mod_item_by_id(target_id)
        if not item:
            return
        mod_uid = str(item.mod_uid) if item.mod_uid else target_id
        mod_name = item.title

        def _single_task() -> bool:
            return manager.toggle_mod_update_ignored(game_name, mod_uid)

        def _single_success(new_val: bool) -> None:
            if self._is_window_closed() or not self._is_active_game(game_name):
                return
            updated_any = False
            if hasattr(self.window, "selection_model"):
                n = self.window.selection_model.get_n_items()
                for i in range(n):
                    candidate = self.window.selection_model.get_item(i)
                    if (
                        candidate is not None
                        and str(getattr(candidate, "mod_uid", "") or "") == mod_uid
                    ):
                        candidate.update_ignored = new_val
                        updated_any = True
            if not updated_any:
                item.update_ignored = new_val
            key = (
                "ui.controllers.update_checker.ignored_updates_single"
                if new_val
                else "ui.controllers.update_checker.restored_updates_single"
            )
            self.show_toast(translate(key, name=mod_name))
            self.window.filter.changed(Gtk.FilterChange.DIFFERENT)

        def _single_error(err: Exception) -> None:
            if self._is_window_closed() or not self._is_active_game(game_name):
                return
            self.show_toast(
                translate("ui.controllers.update_checker.toggle_ignored_failed", error=str(err))
            )

        run_in_background(_single_task, _single_success, _single_error)

    def check_for_dmm_updates_async(self, manual: bool = False) -> None:
        """Checks upstream GitHub for Duna Mod Manager application updates."""
        if self._is_window_closed() or (not manual and not get_config().auto_check_app_updates):
            return
        if self._dmm_update_check_in_flight:
            return
        existing_dialog = self._dmm_update_dialog
        if existing_dialog is not None and not getattr(existing_dialog, "_closed", True):
            if manual:
                existing_dialog.present()
            return

        from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo, DmmUpdateService
        from dunamodmanager.gui.dmm_update_dialog import DmmUpdateDialog

        self._dmm_update_check_in_flight = True

        def _present_dialog(release: DmmReleaseInfo) -> None:
            current = self._dmm_update_dialog
            if current is not None and not getattr(current, "_closed", True):
                current.present()
                return
            dialog = DmmUpdateDialog(self.window, release, manager=self.manager)
            self._dmm_update_dialog = dialog
            connect = getattr(dialog, "connect", None)
            if callable(connect):

                def _clear_dialog(_widget: Any) -> None:
                    if self._dmm_update_dialog is dialog:
                        self._dmm_update_dialog = None

                connect("destroy", _clear_dialog)
            dialog.present()

        def worker() -> DmmReleaseInfo | None:
            return self.manager.check_for_dmm_updates(force=manual)

        def on_success(release: DmmReleaseInfo | None) -> None:
            self._dmm_update_check_in_flight = False
            if self._is_window_closed() or (not manual and not get_config().auto_check_app_updates):
                return
            if release and release.is_newer:
                if manual or release.is_simulated:
                    _present_dialog(release)
                    return

                toast = make_plain_toast(
                    translate(
                        "ui.dmm_update.toast_update_available",
                        default="Duna Mod Manager v{version} is available.",
                        version=release.version,
                    )
                )
                toast.set_button_label(
                    translate("ui.dmm_update.btn_view_release")
                    if DmmUpdateService.is_appimage()
                    else translate("ui.dmm_update.btn_update_now", default="Update")
                )
                toast.connect("button-clicked", lambda _t: _present_dialog(release))
                self.window.toast_overlay.add_toast(toast)
            elif manual:
                if release is None:
                    self.show_toast(
                        translate(
                            "ui.dmm_update.toast_check_failed",
                            default="Update check failed: {error}",
                            error=translate("cli.update.check_failed"),
                        )
                    )
                    return
                from dunamodmanager.core.constants.app import APP_VERSION

                curr_ver = getattr(self.manager.dmm_update_service, "current_version", APP_VERSION)
                toast = make_plain_toast(
                    translate(
                        "ui.dmm_update.toast_up_to_date",
                        default="Duna Mod Manager is up to date (v{version}).",
                        version=curr_ver,
                    )
                )
                self.window.toast_overlay.add_toast(toast)

        def on_error(err: Exception) -> None:
            self._dmm_update_check_in_flight = False
            logger.debug("Failed to check for DMM application updates: %s", err)
            if self._is_window_closed():
                return
            if manual:
                self.show_toast(
                    translate(
                        "ui.dmm_update.toast_check_failed",
                        default="Update check failed: {error}",
                        error=str(err),
                    )
                )

        run_in_background(task=worker, on_success=on_success, on_error=on_error)


def __getattr__(name: str) -> Any:
    if name in ("ModCheckStatus", "parse_and_fetch_mods"):
        from dunamodmanager.core.services import mod_metadata_sync

        return getattr(mod_metadata_sync, name)
    if name == "APP_VERSION":
        from dunamodmanager.core.constants.app import APP_VERSION

        return APP_VERSION
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
