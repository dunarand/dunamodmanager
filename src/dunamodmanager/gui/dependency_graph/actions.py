import logging
from collections.abc import Callable
from typing import Any, TypeVar

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModTier
from dunamodmanager.gui.dependency_graph.dialogs.confirmations import (
    confirm_toggle_tier,
)
from dunamodmanager.gui.utils.async_helpers import run_in_background

logger = logging.getLogger(__name__)
T = TypeVar("T")


class GraphActionsHandler:
    """Handles user interactions and actions triggered from the dependency graph."""

    def __init__(self, window: Any) -> None:
        self.window: Any = window
        self._properties_window: Any = None
        self._properties_handlers: tuple[int, ...] = ()

    def _game_context(self) -> tuple[Any, str, str]:
        if self.window is None:
            return None, "", ""
        return self.window.manager, self.window.game_name, self.window.game_domain

    def _is_current(self, context: tuple[Any, str, str]) -> bool:
        return (
            self.window is not None and not self.window._closed and self._game_context() == context
        )

    def _run_for_game(
        self,
        context: tuple[Any, str, str],
        task: Callable[[], T],
        on_success: Callable[[T], None],
    ) -> None:
        if not self._is_current(context):
            return

        def _on_success(result: T) -> None:
            if self._is_current(context):
                on_success(result)

        def _on_error(error: Exception) -> None:
            if self._is_current(context):
                self.window.show_toast(
                    translate("ui.troubleshooting.toasts.action_failed", error=str(error))
                )

        run_in_background(task, _on_success, _on_error)

    def cleanup(self) -> None:
        win = self._properties_window
        handlers = self._properties_handlers
        self._properties_window = None
        self._properties_handlers = ()
        if win is not None:
            for handler in handlers:
                if win.handler_is_connected(handler):
                    win.disconnect(handler)

    def close(self) -> None:
        """Detach properties signals and release the owning window reference on close."""
        self.cleanup()
        self.window = None

    def _on_properties_closed(self, _win: Any) -> bool:
        self.cleanup()
        if self.window is not None and not self.window._closed:
            self.window._refresh_graph(preserve_camera=True)
        return False

    def _on_properties_destroyed(self, _win: Any) -> None:
        self.cleanup()

    def _toast_and_refresh(self, message: str, focus_mod_uid: str | None = None) -> None:
        self.window.show_toast(message)
        self.window._refresh_graph(focus_mod_uid=focus_mod_uid, preserve_camera=True)

    def connect_two_nodes(self, source: dict[str, Any], target: dict[str, Any]) -> None:
        self.connect_nodes([source], target)

    def connect_nodes(self, sources: list[dict[str, Any]], target: dict[str, Any]) -> None:
        """Prompt user to add requirement link or alias between source node(s) and target node."""
        if self.window._closed or not sources or not target:
            return

        context = self._game_context()
        manager, game_name, _ = context
        tgt_id = str(target.get("id", ""))
        tgt_name = target.get("name", f"Mod #{tgt_id}")

        if len(sources) == 1:
            src = sources[0]
            src_id = str(src.get("id", ""))
            src_name = src.get("name", f"Mod #{src_id}")

            dialog = Adw.MessageDialog(
                transient_for=self.window,
                heading=translate("ui.dependency_graph.actions.connect_dialog.heading"),
                body=translate(
                    "ui.dependency_graph.actions.connect_dialog.body",
                    src=src_name,
                    tgt=tgt_name,
                ),
            )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            dialog.add_response(
                "req_src_tgt",
                translate(
                    "ui.dependency_graph.actions.connect_dialog.req_src_tgt",
                    src=src_name,
                    tgt=tgt_name,
                ),
            )
            dialog.add_response(
                "req_tgt_src",
                translate(
                    "ui.dependency_graph.actions.connect_dialog.req_tgt_src",
                    src=src_name,
                    tgt=tgt_name,
                ),
            )
            dialog.add_response(
                "alias",
                translate(
                    "ui.dependency_graph.actions.connect_dialog.alias",
                    src=src_name,
                    tgt=tgt_name,
                ),
            )
            dialog.set_response_appearance("req_src_tgt", Adw.ResponseAppearance.SUGGESTED)

            def _on_response(_d: Any, response: str) -> None:
                if response == "req_src_tgt":
                    self._run_for_game(
                        context,
                        lambda: manager.add_custom_mod_requirement(
                            game_name, src_id, tgt_id, req_mod_name=tgt_name
                        ),
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.connect_dialog.toast_req_added",
                                src=src_name,
                                tgt=tgt_name,
                            )
                        ),
                    )
                elif response == "req_tgt_src":
                    self._run_for_game(
                        context,
                        lambda: manager.add_custom_mod_requirement(
                            game_name, tgt_id, src_id, req_mod_name=src_name
                        ),
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.connect_dialog.toast_req_added",
                                src=tgt_name,
                                tgt=src_name,
                            )
                        ),
                    )
                elif response == "alias":
                    self._run_for_game(
                        context,
                        lambda: manager.set_dependency_alias(
                            game_name,
                            source_mod_uid=src_id,
                            target_mod_uid=tgt_id,
                            target_mod_name=tgt_name,
                            is_global=True,
                        ),
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.connect_dialog.toast_alias_added",
                                src=src_name,
                                tgt=tgt_name,
                            )
                        ),
                    )

            dialog.connect("response", _on_response)
            dialog.present()
        else:
            n = len(sources)
            dialog = Adw.MessageDialog(
                transient_for=self.window,
                heading=translate(
                    "ui.dependency_graph.actions.batch_connect_dialog.heading",
                    count=n,
                ),
                body=translate(
                    "ui.dependency_graph.actions.batch_connect_dialog.body",
                    count=n,
                    tgt=tgt_name,
                ),
            )
            dialog.add_response("cancel", translate("ui.common.cancel"))
            dialog.add_response(
                "req_srcs_tgt",
                translate(
                    "ui.dependency_graph.actions.batch_connect_dialog.req_srcs_tgt",
                    tgt=tgt_name,
                ),
            )
            dialog.add_response(
                "req_tgt_srcs",
                translate(
                    "ui.dependency_graph.actions.batch_connect_dialog.req_tgt_srcs",
                    tgt=tgt_name,
                ),
            )
            dialog.add_response(
                "alias",
                translate(
                    "ui.dependency_graph.actions.batch_connect_dialog.alias",
                    tgt=tgt_name,
                ),
            )
            dialog.set_response_appearance("req_srcs_tgt", Adw.ResponseAppearance.SUGGESTED)

            def _on_batch_response(_d: Any, response: str) -> None:
                if response == "req_srcs_tgt":

                    def _task_srcs_tgt() -> None:
                        for src in sources:
                            s_id = str(src.get("id", ""))
                            manager.add_custom_mod_requirement(
                                game_name, s_id, tgt_id, req_mod_name=tgt_name
                            )

                    self._run_for_game(
                        context,
                        _task_srcs_tgt,
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.batch_connect_dialog.toast_reqs_added",
                                count=n,
                                tgt=tgt_name,
                            )
                        ),
                    )
                elif response == "req_tgt_srcs":

                    def _task_tgt_srcs() -> None:
                        for src in sources:
                            s_id = str(src.get("id", ""))
                            s_name = src.get("name", f"Mod #{s_id}")
                            manager.add_custom_mod_requirement(
                                game_name, tgt_id, s_id, req_mod_name=s_name
                            )

                    self._run_for_game(
                        context,
                        _task_tgt_srcs,
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.batch_connect_dialog.toast_tgt_reqs_added",
                                count=n,
                                tgt=tgt_name,
                            )
                        ),
                    )
                elif response == "alias":

                    def _task_alias() -> None:
                        for src in sources:
                            s_id = str(src.get("id", ""))
                            manager.set_dependency_alias(
                                game_name,
                                source_mod_uid=s_id,
                                target_mod_uid=tgt_id,
                                target_mod_name=tgt_name,
                                is_global=True,
                            )

                    self._run_for_game(
                        context,
                        _task_alias,
                        lambda _res: self._toast_and_refresh(
                            translate(
                                "ui.dependency_graph.actions.batch_connect_dialog.toast_aliases_added",
                                count=n,
                                tgt=tgt_name,
                            )
                        ),
                    )

            dialog.connect("response", _on_batch_response)
            dialog.present()

    def toggle_isolated_view(self, mod_uid: str, mod_name: str) -> None:
        """Toggle isolated view for the selected mod."""
        if self.window._closed:
            return
        new_state = not self.window.graph_view.is_isolated_view
        logger.info(
            "GraphActionsHandler.toggle_isolated_view: new_state=%s, mod_uid=%s, mod_name=%s",
            new_state,
            mod_uid,
            mod_name,
        )
        self.window.graph_view.set_isolated_view(new_state, mod_uid)

    def toggle_ignore(
        self,
        mod_uid: str,
        mod_name: str,
        current_is_ign: bool | None = None,
    ) -> None:
        """Toggle ignore status for this mod across all requirements."""
        context = self._game_context()
        manager, game_name, game_domain = context

        def _task() -> bool:
            if current_is_ign is None:
                all_reqs = manager.db.get_all_requirements_for_game(game_domain)
                matching_reqs = [
                    r
                    for r in all_reqs
                    if str(r.get("req_mod_uid")) == str(mod_uid)
                    or str(r.get("mod_uid")) == str(mod_uid)
                ]
                any_ignored = any(r.get("is_ignored") for r in matching_reqs)
            else:
                any_ignored = bool(current_is_ign)

            new_ignored = not any_ignored
            manager.set_ignored_dependency_for_all(game_name, mod_uid, new_ignored)
            return new_ignored

        def _on_success(new_ignored: bool) -> None:
            msg = (
                translate("ui.dependency_graph.actions.toasts.added_to_ignore", name=mod_name)
                if new_ignored
                else translate(
                    "ui.dependency_graph.actions.toasts.removed_from_ignore", name=mod_name
                )
            )
            self.window.show_toast(msg)
            self.window._refresh_graph(focus_mod_uid=mod_uid, preserve_camera=True)

        self._run_for_game(context, _task, _on_success)

    def toggle_optional(
        self,
        mod_uid: str,
        mod_name: str,
        current_is_opt: bool | None = None,
    ) -> None:
        """Toggle optional status for this mod across all requirements."""
        context = self._game_context()
        manager, game_name, game_domain = context

        def _task() -> bool:
            if current_is_opt is None:
                all_reqs = manager.db.get_all_requirements_for_game(game_domain)
                matching_reqs = [
                    r
                    for r in all_reqs
                    if str(r.get("req_mod_uid")) == str(mod_uid)
                    or str(r.get("mod_uid")) == str(mod_uid)
                ]
                any_opt = any(
                    r.get("is_optional_override")
                    or manager.is_notes_matching_optional(str(r.get("notes") or ""))
                    or bool(r.get("is_optional"))
                    for r in matching_reqs
                )
            else:
                any_opt = bool(current_is_opt)

            new_opt = not any_opt
            manager.set_optional_dependency_for_all(game_name, mod_uid, new_opt)
            return new_opt

        def _on_success(new_opt: bool) -> None:
            msg = (
                translate("ui.dependency_graph.actions.toasts.marked_optional", name=mod_name)
                if new_opt
                else translate(
                    "ui.dependency_graph.actions.toasts.unmarked_optional", name=mod_name
                )
            )
            self.window.show_toast(msg)
            self.window._refresh_graph(focus_mod_uid=mod_uid, preserve_camera=True)

        self._run_for_game(context, _task, _on_success)

    def toggle_core(self, mod_uid: str, mod_name: str) -> None:
        """Toggle Core / Engine status for a mod with user confirmation."""
        context = self._game_context()
        manager, game_name, _ = context

        def _check_state() -> bool:
            fw_overrides = manager.get_framework_overrides(game_name)
            if mod_uid in fw_overrides:
                cur_tier = (
                    ModTier.ENGINE
                    if fw_overrides[mod_uid] == 2
                    else (ModTier.UTILITY if fw_overrides[mod_uid] == 1 else ModTier.STANDARD)
                )
            else:
                core_ids = manager.get_core_mod_uids(game_name)
                cur_tier = ModTier.ENGINE if mod_uid in core_ids else ModTier.STANDARD
            return cur_tier != ModTier.ENGINE

        def _on_state_loaded(new_state: bool) -> None:
            def _do_toggle() -> None:
                new_val = 2 if new_state else 0
                self._run_for_game(
                    context,
                    lambda: manager.set_framework_override(game_name, mod_uid, new_val),
                    lambda _res: self._toast_and_refresh(
                        translate(
                            "ui.dependency_graph.actions.toasts.marked_as",
                            name=mod_name,
                            status=(
                                translate("ui.dependency_graph.actions.toasts.status_core_engine")
                                if new_state
                                else translate("ui.dependency_graph.actions.toasts.status_regular")
                            ),
                        ),
                        focus_mod_uid=mod_uid,
                    ),
                )

            confirm_toggle_tier(
                parent=self.window,
                mod_name=mod_name,
                tier=ModTier.ENGINE,
                enable=new_state,
                on_confirmed=_do_toggle,
            )

        self._run_for_game(context, _check_state, _on_state_loaded)

    def toggle_utility(self, mod_uid: str, mod_name: str) -> None:
        """Toggle Shared Utility status for a mod with user confirmation."""
        context = self._game_context()
        manager, game_name, _ = context

        def _check_state() -> bool:
            fw_overrides = manager.get_framework_overrides(game_name)
            if mod_uid in fw_overrides:
                cur_tier = (
                    ModTier.UTILITY
                    if fw_overrides[mod_uid] == 1
                    else (ModTier.ENGINE if fw_overrides[mod_uid] == 2 else ModTier.STANDARD)
                )
            else:
                util_ids = manager.get_utility_mod_uids(game_name)
                cur_tier = ModTier.UTILITY if mod_uid in util_ids else ModTier.STANDARD
            return cur_tier != ModTier.UTILITY

        def _on_state_loaded(new_state: bool) -> None:
            def _do_toggle() -> None:
                new_val = 1 if new_state else 0
                self._run_for_game(
                    context,
                    lambda: manager.set_framework_override(game_name, mod_uid, new_val),
                    lambda _res: self._toast_and_refresh(
                        translate(
                            "ui.dependency_graph.actions.toasts.marked_as",
                            name=mod_name,
                            status=(
                                translate(
                                    "ui.dependency_graph.actions.toasts.status_shared_utility"
                                )
                                if new_state
                                else translate("ui.dependency_graph.actions.toasts.status_regular")
                            ),
                        ),
                        focus_mod_uid=mod_uid,
                    ),
                )

            confirm_toggle_tier(
                parent=self.window,
                mod_name=mod_name,
                tier=ModTier.UTILITY,
                enable=new_state,
                on_confirmed=_do_toggle,
            )

        self._run_for_game(context, _check_state, _on_state_loaded)

    def edit_dependency_dialog(self, mod_uid: str, mod_name: str) -> None:
        """Open ModPropertiesWindow dependencies tab to edit / replace dependency options."""
        if self.window._closed:
            return

        from dunamodmanager.gui.mod_details import ModPropertiesWindow
        from dunamodmanager.gui.models import ModItem

        item = None
        target_win = self.window.parent_window
        if target_win and hasattr(target_win, "get_mod_item_by_id"):
            item = target_win.get_mod_item_by_id(mod_uid)
        if not item:
            item = ModItem(mod_uid=mod_uid, title=mod_name)

        win = ModPropertiesWindow.open(
            item=item,
            transient_for=self.window,
            default_tab="dependencies",
        )
        if self._properties_window is not win:
            self.cleanup()
            self._properties_window = win
            self._properties_handlers = (
                win.connect_after("close-request", self._on_properties_closed),
                win.connect("destroy", self._on_properties_destroyed),
            )

    def add_dependencies_dialog(self, mod_uid: str, mod_name: str) -> None:
        """Open ModPropertiesWindow dependencies tab to add dependencies for this mod."""
        self.edit_dependency_dialog(mod_uid, mod_name)

    def focus_dmm(self, mod_uid: str, mod_name: str) -> None:
        if self.window._closed:
            return
        target_win = self.window.parent_window
        if not target_win:
            app = Gio.Application.get_default()
            if app:
                for w in app.get_windows():
                    if hasattr(w, "switch_to_mods_list"):
                        target_win = w
                        break

        if target_win:
            target_win.present()
            if hasattr(target_win, "switch_to_mods_list"):
                target_win.switch_to_mods_list(self.window.game_name, mod_uid)
            elif hasattr(target_win, "search_entry"):
                target_win.search_entry.set_text(mod_name)
            self.window.show_toast(
                translate("ui.dependency_graph.actions.toasts.focused_dmm", name=mod_name)
            )
        else:
            # Fallback to IPC if running in a separate process
            try:
                from dunamodmanager.cli import forward_to_remote_app

                res = forward_to_remote_app(f"focus:{mod_uid}")
                if res is not None:
                    self.window.show_toast(
                        translate("ui.dependency_graph.actions.toasts.focused_dmm", name=mod_name)
                    )
                else:
                    self.window.show_toast(
                        translate("ui.dependency_graph.actions.toasts.window_not_found")
                    )
            except Exception as e:
                logger.warning(f"Failed to IPC focus: {e}")
                self.window.show_toast(
                    translate("ui.dependency_graph.actions.toasts.window_not_found")
                )
