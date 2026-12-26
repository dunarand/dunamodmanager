"""Dynamic loader and safe runner for community game troubleshooting hooks."""

from __future__ import annotations

import importlib.util
import logging
import re
import threading
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, Callable

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.i18n.owners import MessageSource, game_owner
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext, hook_messages
from dunamodmanager.core.troubleshooting.models import (
    ResolutionAction,
    ResolutionActionType,
    StepResult,
    TroubleshootSeverity,
)

logger = logging.getLogger(__name__)

SHARED_WORKFLOW_DIR = "_workflows"


def _is_path_segment(value: str) -> bool:
    return (
        bool(value)
        and value not in (".", "..")
        and not any(char in value for char in ("/", "\\", "\x00"))
        and not PureWindowsPath(value).drive
    )


def troubleshooting_plugin_ids(game_id: str) -> list[str]:
    from dunamodmanager.core.parser import get_game_domain

    if not _is_path_segment(game_id):
        return []
    aliases = (game_id, get_game_domain(game_id), game_id.lower().replace(" ", ""))
    return list(dict.fromkeys(cid for cid in aliases if _is_path_segment(cid)))


def find_troubleshooting_file(
    base_dir: Path, plugin_ids: list[str], filenames: tuple[str, ...]
) -> Path | None:
    for cid in plugin_ids:
        for filename in filenames:
            candidate = base_dir / cid / filename
            try:
                resolved = candidate.resolve()
                if resolved.is_relative_to(base_dir.resolve()) and resolved.is_file():
                    return resolved
            except (OSError, RuntimeError) as exc:
                logger.debug("Could not resolve troubleshooting file %s: %s", candidate, exc)
    return None


def find_shared_workflow(bundled_dir: Path, name: object) -> Path | None:
    """Resolve a named workflow confined to the bundled workflow directory."""
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
        return None
    shared_dir = bundled_dir / SHARED_WORKFLOW_DIR
    path = find_troubleshooting_file(shared_dir, [name], ("troubleshoot.yaml",))
    if path is not None and path.is_relative_to(bundled_dir.resolve()):
        return path
    return None


class TroubleshootingHookLoader:
    """Discovers, loads, and safely invokes Python troubleshooting hooks."""

    def __init__(self, user_dir: Path | None = None, bundled_dir: Path | None = None) -> None:
        self.user_dir = user_dir or (config.config_dir / "plugins")
        self.bundled_dir = bundled_dir or (
            Path(__file__).parent.parent.parent / "configs" / "plugins"
        )
        self._loaded_modules: dict[str, types.ModuleType] = {}
        self._modules_lock = threading.RLock()

    def locate_hook_script(
        self, game_id: str, module_name: str = "troubleshoot_hooks"
    ) -> Path | None:
        """Find hook script by searching user plugin dir first, then bundled package dir."""
        if not _is_path_segment(module_name):
            return None
        plugin_ids = troubleshooting_plugin_ids(game_id)
        for base_dir in (self.user_dir, self.bundled_dir):
            candidate = find_troubleshooting_file(base_dir, plugin_ids, (f"{module_name}.py",))
            if candidate is not None:
                return candidate
        return None

    def load_module(
        self, game_id: str, module_name: str = "troubleshoot_hooks"
    ) -> types.ModuleType | None:
        """Load or retrieve cached hook module."""
        script_path = self.locate_hook_script(game_id, module_name)
        if not script_path:
            return None

        cache_key = f"{script_path.resolve()}:{module_name}"
        with self._modules_lock:
            cached = self._loaded_modules.get(cache_key)
            if cached is not None:
                return cached

            clean_id = re.sub(r"[^a-zA-Z0-9_]", "_", game_id)
            module_full_name = f"dmm_hooks_{clean_id}_{module_name}"
            try:
                spec = importlib.util.spec_from_file_location(module_full_name, script_path)
                if not spec or not spec.loader:
                    logger.warning("Could not create spec for hook script: %s", script_path)
                    return None
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                self._loaded_modules[cache_key] = mod
                return mod
            except Exception as e:
                logger.exception(
                    "Failed loading troubleshooting hook script %s: %s", script_path, e
                )
                return None

    @contextmanager
    def translation_scope(self, module: types.ModuleType, game_id: str) -> Iterator[None]:
        path = getattr(module, "__file__", None)
        name = Path(path).parent.name if isinstance(path, str) else game_id
        token = hook_messages.set(MessageSource(self.bundled_dir, game_owner(name)))
        try:
            yield
        finally:
            hook_messages.reset(token)

    def call_hook(
        self,
        game_id: str,
        function_name: str,
        context: TroubleshootingContext,
        module_name: str = "troubleshoot_hooks",
        fallback_next: str | None = None,
    ) -> StepResult:
        """Safely invoke hook function, catching exceptions and normalizing output."""
        mod = self.load_module(game_id, module_name)
        if not mod:
            logger.warning(
                "Troubleshooting hook script '%s' not found for game '%s'",
                module_name,
                game_id,
            )
            return StepResult.error(
                translate(
                    "ui.troubleshooting.messages.hook_module_not_found", module_name=module_name
                ),
                fallback_next=fallback_next,
            )

        fn: Callable[[TroubleshootingContext], Any] | None = getattr(mod, function_name, None)
        if not fn or not callable(fn):
            logger.warning(
                "Hook function '%s' not found in '%s' for game '%s'",
                function_name,
                module_name,
                game_id,
            )
            return StepResult.error(
                translate(
                    "ui.troubleshooting.messages.hook_function_not_found",
                    function_name=function_name,
                ),
                fallback_next=fallback_next,
            )

        try:
            with self.translation_scope(mod, game_id):
                result = fn(context)
            if isinstance(result, StepResult):
                if result.is_resolution and result.resolution_actions:
                    fixed_actions: list[ResolutionAction] = []
                    for act in result.resolution_actions:
                        if isinstance(act, ResolutionAction):
                            fixed_actions.append(act)
                        elif isinstance(act, dict):
                            act_type = act.get("type", "custom")
                            label = act.get("label") or str(act_type).replace("_", " ").title()
                            fixed_actions.append(
                                ResolutionAction(
                                    type=act_type,
                                    label=label,
                                    description=str(act.get("description", "")),
                                    target=act.get("target"),
                                    url=act.get("url"),
                                    enabled=bool(act.get("enabled", True)),
                                    payload=dict(act.get("payload", {}))
                                    if isinstance(act.get("payload"), dict)
                                    else {},
                                )
                            )
                    result.resolution_actions = fixed_actions
                return result
            if isinstance(result, str):
                return StepResult.next_step(result)
            if isinstance(result, dict):
                if result.get("is_resolution"):
                    raw_title = result.get(
                        "title", translate("ui.troubleshooting.messages.diagnosis_complete")
                    )
                    if raw_title is not None and not isinstance(raw_title, str):
                        return StepResult.error(
                            translate(
                                "ui.troubleshooting.messages.invalid_hook_resolution_title_type",
                                type_name=type(raw_title).__name__,
                            ),
                            fallback_next=fallback_next,
                        )
                    title = str(
                        raw_title or translate("ui.troubleshooting.messages.diagnosis_complete")
                    )

                    raw_desc = result.get("description", "")
                    if raw_desc is not None and not isinstance(raw_desc, str):
                        return StepResult.error(
                            translate(
                                "ui.troubleshooting.messages.invalid_hook_resolution_description_type",
                                type_name=type(raw_desc).__name__,
                            ),
                            fallback_next=fallback_next,
                        )
                    description = str(raw_desc or "")

                    raw_sev = result.get("severity", "info")
                    if isinstance(raw_sev, TroubleshootSeverity):
                        severity = raw_sev
                    elif isinstance(raw_sev, str):
                        norm_sev = raw_sev.strip().lower()
                        valid_sevs = {s.value for s in TroubleshootSeverity}
                        if norm_sev in valid_sevs:
                            severity = TroubleshootSeverity.from_str(norm_sev)
                        else:
                            return StepResult.error(
                                translate(
                                    "ui.troubleshooting.messages.invalid_hook_resolution_severity_value",
                                    raw_sev=repr(raw_sev),
                                ),
                                fallback_next=fallback_next,
                            )
                    elif raw_sev is None:
                        severity = TroubleshootSeverity.INFO
                    else:
                        return StepResult.error(
                            translate(
                                "ui.troubleshooting.messages.invalid_hook_resolution_severity_type",
                                type_name=type(raw_sev).__name__,
                            ),
                            fallback_next=fallback_next,
                        )

                    raw_actions = result.get("actions", [])
                    if not isinstance(raw_actions, list):
                        return StepResult.error(
                            translate(
                                "ui.troubleshooting.messages.invalid_hook_resolution_actions_type",
                                type_name=type(raw_actions).__name__,
                            ),
                            fallback_next=fallback_next,
                        )

                    normalized_actions: list[ResolutionAction] = []
                    for idx, act in enumerate(raw_actions):
                        if isinstance(act, ResolutionAction):
                            normalized_actions.append(act)
                        elif isinstance(act, dict):
                            act_type = act.get("type")
                            if not act_type or not isinstance(
                                act_type, (str, ResolutionActionType)
                            ):
                                return StepResult.error(
                                    translate(
                                        "ui.troubleshooting.messages.invalid_action_type",
                                        idx=idx,
                                    ),
                                    fallback_next=fallback_next,
                                )
                            label = act.get("label")
                            if not label:
                                act_type_enum = ResolutionAction(type=act_type).action_type
                                default_labels = {
                                    ResolutionActionType.DISABLE_MOD: translate(
                                        "ui.troubleshooting.messages.disable_mod"
                                    ),
                                    ResolutionActionType.REINSTALL_MOD: translate(
                                        "ui.troubleshooting.messages.reinstall_mod"
                                    ),
                                    ResolutionActionType.UPDATE_MOD: translate(
                                        "ui.troubleshooting.messages.update_mod"
                                    ),
                                    ResolutionActionType.OPEN_URL: translate(
                                        "ui.troubleshooting.messages.open_web_page"
                                    ),
                                    ResolutionActionType.RESTORE_SNAPSHOT: (
                                        translate(
                                            "ui.troubleshooting.messages.restore_initial_mod_loadout"
                                        )
                                    ),
                                    ResolutionActionType.CAPTURE_SNAPSHOT: (
                                        translate(
                                            "ui.troubleshooting.messages.capture_initial_mod_loadout"
                                        )
                                    ),
                                    ResolutionActionType.PARSE_LOGS: translate(
                                        "ui.troubleshooting.messages.open_game_logs"
                                    ),
                                    ResolutionActionType.LAUNCH_TOOL: translate(
                                        "ui.troubleshooting.messages.launch_tool"
                                    ),
                                }
                                label = default_labels.get(
                                    act_type_enum,
                                    str(act_type).replace("_", " ").title(),
                                )
                            normalized_actions.append(
                                ResolutionAction(
                                    type=act_type,
                                    label=str(label),
                                    description=str(act.get("description", "")),
                                    target=act.get("target"),
                                    url=act.get("url"),
                                    enabled=bool(act.get("enabled", True)),
                                    payload=dict(act.get("payload", {}))
                                    if isinstance(act.get("payload"), dict)
                                    else {},
                                )
                            )
                        else:
                            return StepResult.error(
                                translate(
                                    "ui.troubleshooting.messages.invalid_action_item",
                                    idx=idx,
                                    type_name=type(act).__name__,
                                ),
                                fallback_next=fallback_next,
                            )

                    return StepResult.resolution(
                        title=title,
                        severity=severity,
                        description=description,
                        actions=normalized_actions,
                        findings=result.get("findings") or [],
                        data=result.get("data") or {},
                    )
                next_step_id = result.get("next_step") or fallback_next or ""
                return StepResult.next_step(next_step_id, data=result)
            return StepResult.next_step(fallback_next or "")
        except Exception as e:
            logger.exception("Error executing troubleshooting hook '%s': %s", function_name, e)
            return StepResult.error(
                translate("ui.troubleshooting.messages.hook_execution_error", error=e),
                fallback_next=fallback_next,
            )
