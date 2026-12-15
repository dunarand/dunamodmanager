from __future__ import annotations

import logging
from typing import Any

from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.gui.controllers.base import (
    ControllerAccessMixin,
    get_active_game_id,
    run_in_background,
)
from dunamodmanager.gui.utils.async_helpers import is_window_game_current

logger = logging.getLogger(__name__)


class NexusActionsMixin(ControllerAccessMixin):
    """Actions for Nexus Mods social interactions (endorse, track, abstain)."""

    def _run_nexus_action_batch(
        self,
        target_id: str,
        action_name: str,
        action_verb_present: str,
        action_verb_past: str,
        *,
        action_label: str | None = None,
    ) -> None:
        valid_items = [i for i in self._resolve_target_items(target_id) if i.mod_uid and i.is_nexus]
        if not valid_items:
            self.show_toast(translate("ui.controllers.mod_actions.nexus.no_valid_id"))
            return

        display_action = action_label if action_label is not None else action_name
        game_name = get_active_game_id()
        if len(valid_items) == 1:
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.nexus.action_single",
                    verb=action_verb_present,
                    title=valid_items[0].title,
                )
            )
        else:
            self.show_toast(
                translate_plural(
                    "ui.controllers.mod_actions.nexus.action_multiple",
                    len(valid_items),
                    verb=action_verb_present,
                )
            )

        mod_uids = [str(it.mod_uid) for it in valid_items]

        def _task() -> tuple[int, int, str | None]:
            return self.manager.batch_nexus_action(
                game_name=game_name,
                mod_uids=mod_uids,
                action_type=action_name,
            )

        def _on_success(result: tuple[int, int, str | None]) -> None:
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            success_count, fail_count, last_err = result
            if fail_count == 0:
                if len(valid_items) == 1:
                    self.show_toast(
                        translate(
                            "ui.controllers.mod_actions.nexus.action_success_single",
                            verb=action_verb_past,
                            title=valid_items[0].title,
                        )
                    )
                else:
                    self.show_toast(
                        translate_plural(
                            "ui.controllers.mod_actions.nexus.action_success_multiple",
                            success_count,
                            verb=action_verb_past,
                        )
                    )
            elif success_count == 0:
                err_msg = f": {last_err}" if last_err else ""
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.nexus.action_failed",
                        action=display_action,
                        error=err_msg,
                    )
                )
            else:
                self.show_toast(
                    translate(
                        "ui.controllers.mod_actions.nexus.action_partial",
                        verb=action_verb_past.capitalize(),
                        success=success_count,
                        failed=fail_count,
                    )
                )

        def _on_error(err: Exception) -> None:
            if not is_window_game_current(self.window, game_name, get_active_game_id()):
                return
            logger.error(
                "Failed to execute Nexus batch action '%s': %s", action_name, err, exc_info=True
            )
            self.show_toast(
                translate(
                    "ui.controllers.mod_actions.nexus.action_failed",
                    action=display_action,
                    error="",
                )
            )

        run_in_background(_task, _on_success, _on_error)

    def on_endorse_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        self._run_nexus_action_batch(
            target_id=target_id,
            action_name="endorse",
            action_label=translate(
                "ui.controllers.mod_actions.nexus.verbs.endorse.name", default="endorse"
            ),
            action_verb_present=translate(
                "ui.controllers.mod_actions.nexus.verbs.endorse.present", default="Endorsing"
            ),
            action_verb_past=translate(
                "ui.controllers.mod_actions.nexus.verbs.endorse.past", default="endorsed"
            ),
        )

    def on_abstain_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        self._run_nexus_action_batch(
            target_id=target_id,
            action_name="abstain",
            action_label=translate(
                "ui.controllers.mod_actions.nexus.verbs.abstain.name", default="abstain"
            ),
            action_verb_present=translate(
                "ui.controllers.mod_actions.nexus.verbs.abstain.present",
                default="Abstaining from endorsing",
            ),
            action_verb_past=translate(
                "ui.controllers.mod_actions.nexus.verbs.abstain.past",
                default="abstained from endorsing",
            ),
        )

    def on_track_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        self._run_nexus_action_batch(
            target_id=target_id,
            action_name="track",
            action_label=translate(
                "ui.controllers.mod_actions.nexus.verbs.track.name", default="track"
            ),
            action_verb_present=translate(
                "ui.controllers.mod_actions.nexus.verbs.track.present", default="Tracking"
            ),
            action_verb_past=translate(
                "ui.controllers.mod_actions.nexus.verbs.track.past", default="tracked"
            ),
        )

    def on_untrack_mod(self, action: Any, param: Any) -> None:
        target_id = param.get_string()
        self._run_nexus_action_batch(
            target_id=target_id,
            action_name="untrack",
            action_label=translate(
                "ui.controllers.mod_actions.nexus.verbs.untrack.name", default="untrack"
            ),
            action_verb_present=translate(
                "ui.controllers.mod_actions.nexus.verbs.untrack.present", default="Untracking"
            ),
            action_verb_past=translate(
                "ui.controllers.mod_actions.nexus.verbs.untrack.past", default="untracked"
            ),
        )
