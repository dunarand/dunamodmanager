"""Troubleshooting state machine engine and decision tree runner."""

from __future__ import annotations

import logging
import os
import re
import threading
from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable

import yaml

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.i18n.owners import MessageSource, game_owner
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.plugin_fields import overlay_workflow_messages
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from dunamodmanager.core.troubleshooting.context import TroubleshootingContext
from dunamodmanager.core.troubleshooting.hooks import (
    TroubleshootingHookLoader,
    find_shared_workflow,
    find_troubleshooting_file,
    troubleshooting_plugin_ids,
)
from dunamodmanager.core.troubleshooting.models import (
    VALID_PREFLIGHT_TOOLS,
    ConditionPredicate,
    PreflightCheck,
    ResolutionAction,
    ResolutionActionType,
    StepResult,
    TroubleshootConfig,
    TroubleshootNodeType,
    TroubleshootStep,
)
from dunamodmanager.core.troubleshooting.session import ModSnapshot
from dunamodmanager.core.utils.dict_overlay import deep_merge

logger = logging.getLogger(__name__)

_RECOGNIZED_OPERATORS: frozenset[str] = frozenset(
    {
        "truthy",
        "eq",
        "==",
        "ne",
        "!=",
        "gt",
        ">",
        "lt",
        "<",
        "gte",
        "ge",
        ">=",
        "lte",
        "le",
        "<=",
        "in",
        "contains",
    }
)


def _normalize_crash_signature(name: str) -> str:
    return re.sub(r"[\W_]+", "_", name.lower()).strip("_")


class TroubleshootingEngine:
    """State machine runner executing decision nodes and evaluating diagnostics."""

    def __init__(
        self,
        hook_loader: TroubleshootingHookLoader | None = None,
        user_dir: Path | None = None,
        bundled_dir: Path | None = None,
    ) -> None:
        self.user_dir = user_dir or (config.config_dir / "plugins")
        self.bundled_dir = bundled_dir or (
            Path(__file__).parent.parent.parent / "configs" / "plugins"
        )
        self._definitions: dict[Path, tuple[int, int, dict[str, Any]]] = {}
        self._definitions_lock = threading.RLock()
        self.hook_loader = hook_loader or TroubleshootingHookLoader(
            user_dir=self.user_dir,
            bundled_dir=self.bundled_dir,
        )

    def load_config(self, game_id: str) -> TroubleshootConfig:
        """
        Load troubleshooting configuration for game_id.
        Merges user overrides on top of the bundled game or shared workflow.
        Falls back to generic/troubleshoot.yaml when no bundled game workflow can be loaded.
        Supports both troubleshoot.yaml and troubleshooting.yaml naming.
        """
        candidates = troubleshooting_plugin_ids(game_id)
        yaml_filenames = ("troubleshoot.yaml", "troubleshooting.yaml")
        bundled_game_yaml = find_troubleshooting_file(self.bundled_dir, candidates, yaml_filenames)
        generic_yaml = find_troubleshooting_file(self.bundled_dir, ["generic"], yaml_filenames)
        user_yaml = find_troubleshooting_file(self.user_dir, candidates, yaml_filenames)

        base_data: dict[str, Any] = {}
        for path in (bundled_game_yaml, generic_yaml):
            if path is None:
                continue
            try:
                base_data = self._read_bundled_config(path)
            except (OSError, UnicodeError, ValueError, yaml.YAMLError) as exc:
                logger.warning("Failed loading bundled troubleshooting file %s: %s", path, exc)
            if base_data:
                break

        if user_yaml:
            try:
                user_data = self._definition(user_yaml)
                owner = game_owner((bundled_game_yaml or user_yaml).parent.name)
                MessageSource(self.bundled_dir, owner).bind_workflow(user_data)
                base_data = deep_merge(base_data, user_data)
            except Exception as e:
                logger.warning("Failed loading user troubleshoot.yaml for %s: %s", game_id, e)

        if not base_data:
            base_data = {
                "schema_version": 1,
                "game_id": game_id,
                "entry_point": "select_symptom",
                "steps": {},
            }

        return TroubleshootConfig.from_dict(base_data)

    def load_override(self, game_id: str) -> dict[str, Any]:
        """Return a detached sparse source for editing without workflow expansion."""
        path = find_troubleshooting_file(
            self.user_dir,
            troubleshooting_plugin_ids(game_id),
            ("troubleshoot.yaml", "troubleshooting.yaml"),
        )
        return self._definition(path) if path else {}

    def _definition(self, path: Path) -> dict[str, Any]:
        stat = path.stat()
        signature = (stat.st_mtime_ns, stat.st_size)
        with self._definitions_lock:
            cached = self._definitions.get(path)
            if cached and cached[:2] == signature:
                return deepcopy(cached[2])
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=loader)
        if not isinstance(data, dict):
            raise ValueError("Expected a troubleshooting configuration mapping")
        with self._definitions_lock:
            self._definitions[path] = (*signature, deepcopy(data))
        return data

    def _read_bundled_config(self, path: Path) -> dict[str, Any]:
        data = self._definition(path)
        if "workflow" not in data:
            MessageSource(self.bundled_dir, game_owner(path.parent.name)).bind_workflow(data)
            return data

        shared_path = find_shared_workflow(self.bundled_dir, data["workflow"])
        if shared_path is None:
            raise ValueError(f"Unknown shared workflow: {data['workflow']!r}")
        shared = self._definition(shared_path)
        if "workflow" in shared:
            raise ValueError(f"Expected a complete troubleshooting workflow in {shared_path}")
        steps = shared.get("steps")
        entry = shared.get("entry_point")
        if not isinstance(steps, dict) or not isinstance(entry, str) or entry not in steps:
            raise ValueError(f"Shared workflow has no valid entry point in {shared_path}")
        MessageSource(self.bundled_dir, f"workflow:{shared_path.parent.name}").bind_workflow(shared)
        del data["workflow"]
        MessageSource(self.bundled_dir, game_owner(path.parent.name)).bind_workflow(data)
        return {**overlay_workflow_messages(shared, data), "game_id": path.parent.name}

    def run_preflight_check(
        self,
        check: PreflightCheck,
        context: TroubleshootingContext,
    ) -> dict[str, Any]:
        """Execute a single preflight diagnostic check."""
        tool_name = check.tool
        logger.debug("Executing preflight check: %s (%s)", check.id, tool_name)

        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_troubleshoot:
            synthetic_map = dev_harness.get_synthetic_troubleshoot_findings()
            normalized_tool = tool_name
            if tool_name in ("gamelogs_parser", "parse_game_logs"):
                normalized_tool = "gamelogs_parser"
            elif tool_name in ("check_dependencies", "analyze_dependencies"):
                normalized_tool = "check_dependencies"
            elif tool_name in ("check_conflicts", "scan_conflicts"):
                normalized_tool = "check_conflicts"

            if normalized_tool in synthetic_map:
                res = dict(synthetic_map[normalized_tool])
                res["id"] = check.id
                res["label"] = check.label
                res["tool"] = tool_name
                return res

        res: dict[str, Any]
        if tool_name not in VALID_PREFLIGHT_TOOLS:
            res = {
                "status": "error",
                "message": translate(
                    "ui.troubleshooting.messages.preflight_unavailable",
                    tool_name=tool_name,
                ),
                "findings": [
                    translate(
                        "ui.troubleshooting.messages.unrecognized_preflight_tool",
                        tool_name=tool_name,
                    )
                ],
            }
        elif tool_name == "verify_deployments":
            res = self._tool_verify_deployments(context, check.params)
        elif tool_name in ("check_dependencies", "analyze_dependencies"):
            res = self._tool_check_dependencies(context, check.params)
        elif tool_name in ("check_conflicts", "scan_conflicts"):
            res = self._tool_check_conflicts(context, check.params)
        elif tool_name in ("gamelogs_parser", "parse_game_logs"):
            res = self._tool_parse_game_logs(context, check.params)
        elif tool_name in ("check_archive_invalidation", "archive_invalidation"):
            res = self._tool_check_archive_invalidation(context, check.params)
        else:
            res = {
                "status": "error",
                "message": translate(
                    "ui.troubleshooting.messages.preflight_unavailable",
                    tool_name=tool_name,
                ),
                "findings": [
                    translate(
                        "ui.troubleshooting.messages.unrecognized_preflight_tool",
                        tool_name=tool_name,
                    )
                ],
            }

        res["id"] = check.id
        res["label"] = check.label
        res["tool"] = tool_name
        return res

    def run_all_preflights(
        self,
        config_obj: TroubleshootConfig,
        context: TroubleshootingContext,
        progress_cb: Callable[[int, int, str], None] | None = None,
    ) -> list[dict[str, Any]]:
        """Run all configured preflight checks and return their findings."""
        results: list[dict[str, Any]] = []
        total = len(config_obj.preflight_checks)
        for idx, check in enumerate(config_obj.preflight_checks):
            if progress_cb:
                progress_cb(idx, total, check.label)
            res = self.run_preflight_check(check, context)
            results.append(res)
        if progress_cb and total > 0:
            progress_cb(
                total, total, translate("ui.troubleshooting.messages.preflight_checks_complete")
            )
        return results

    def execute_step(
        self,
        config_obj: TroubleshootConfig,
        step_id: str,
        context: TroubleshootingContext,
        user_input: Any | None = None,
        *,
        defer_bisection_snapshot: bool = False,
    ) -> StepResult:
        """Evaluate a step in the state machine and compute next transition or resolution."""
        step = config_obj.steps.get(step_id)
        if not step:
            logger.error("Troubleshooting step '%s' not found in config", step_id)
            return StepResult.error(
                translate("ui.troubleshooting.messages.step_not_found", step_id=step_id),
                step_id=step_id,
            )

        # Ensure snapshot is captured if explicitly configured on step
        if (
            step.capture_snapshot
            and context.session
            and context.manager
            and not (defer_bisection_snapshot and step.type == TroubleshootNodeType.BISECTOR)
        ):
            if getattr(context.session, "snapshot", None) is None:
                if hasattr(context.session, "capture_session_snapshot"):
                    context.session.capture_session_snapshot(context.manager)
                else:
                    context.session.snapshot = context.session.capture_snapshot(
                        context.game_id, context.manager
                    )

        node_type = step.type

        if node_type == TroubleshootNodeType.QUESTION:
            return self._execute_question_step(step, context, user_input)

        if node_type == TroubleshootNodeType.ACTION:
            return self._execute_action_step(step, context)

        if node_type == TroubleshootNodeType.SNAPSHOT:
            return self._execute_snapshot_step(step, context)

        if node_type == TroubleshootNodeType.BRANCH:
            return self._execute_branch_step(step, context)

        if node_type == TroubleshootNodeType.CUSTOM_PYTHON:
            return self._execute_custom_python_step(step, context)

        if node_type == TroubleshootNodeType.BISECTOR:
            return StepResult(
                step_id=step_id,
                next_step_id=step.on_complete,
                data={
                    "type": "bisector",
                    "mode": step.mode,
                    "initial_conflict_check": step.initial_conflict_check,
                    "exclude_tiers": step.exclude_tiers,
                    "preserve_dependencies": step.preserve_dependencies,
                    "on_complete": step.on_complete,
                    "depends_on": step.depends_on,
                    "path_patterns": step.path_patterns,
                    "filter_rules": step.filter_rules,
                },
            )

        if node_type == TroubleshootNodeType.RESOLUTION:
            return self.render_resolution(step, context)

        return StepResult.next_step(step.next or "", step_id=step_id)

    def get_resolution_hook(
        self, context: TroubleshootingContext
    ) -> Callable[[str, str, str, str], list[ResolutionAction]]:
        """Return a resolution hook function wired to the given troubleshooting context."""

        def _resolution_hook(
            game_id: str, mod_a: str, mod_b: str, title_a: str
        ) -> list[ResolutionAction]:
            mod = self.hook_loader.load_module(game_id, "troubleshoot_hooks")
            if mod and hasattr(mod, "resolve_mod_conflict"):
                fn = getattr(mod, "resolve_mod_conflict")
                if callable(fn):
                    title_b = mod_b
                    mgr = context.manager
                    if mgr is not None and hasattr(mgr, "get_mod_title"):
                        try:
                            title_b = mgr.get_mod_title(game_id, mod_b) or mod_b
                        except Exception as exc:
                            logger.debug("Failed looking up mod title for %s: %s", mod_b, exc)
                    with self.hook_loader.translation_scope(mod, game_id):
                        res = fn(context, mod_a, mod_b, title_a, title_b)
                    if isinstance(res, list):
                        return [r for r in res if isinstance(r, ResolutionAction)]
            return []

        return _resolution_hook

    def create_bisector(
        self,
        context: TroubleshootingContext,
        mode: str = "culprit",
        initial_conflict_check: bool = True,
        exclude_tiers: list[str] | None = None,
        filter_rules: dict[str, Any] | None = None,
        depends_on: list[str] | None = None,
        path_patterns: list[str] | None = None,
    ) -> BisectorEngine:
        """Instantiate a BisectorEngine configured with the current troubleshooting context."""
        resolution_hook_fn = self.get_resolution_hook(context)

        return BisectorEngine(
            manager=context.manager,
            dependency_service=context.dependencies,
            mode=mode,
            initial_conflict_check=initial_conflict_check,
            resolution_hook_fn=resolution_hook_fn,
            filter_rules=filter_rules,
            depends_on=depends_on,
            path_patterns=path_patterns,
            exclude_tiers=exclude_tiers,
        )

    def _execute_question_step(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
        user_input: Any | None,
    ) -> StepResult:
        """Handle question node: solicit choice or branch to selected option."""
        if user_input is not None:
            input_str = str(user_input)
            for opt in step.options:
                if opt.id == input_str:
                    if opt.set_state:
                        for k, v in opt.set_state.items():
                            context.set_state(k, v)
                    return StepResult.next_step(opt.next, step_id=step.id)

        return StepResult(
            step_id=step.id,
            data={
                "type": TroubleshootNodeType.QUESTION.value,
                "title": step.title,
                "description": step.description,
                "options": [opt.to_dict() for opt in step.options],
            },
        )

    def _execute_action_step(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
    ) -> StepResult:
        """Execute automated DMM tool and proceed to next step."""
        tool_name = step.tool or ""
        params = step.params
        findings: list[str] = []

        if tool_name == "parse_game_logs":
            res = self._tool_parse_game_logs(context, params)
            findings = res.get("findings", [])
        elif tool_name == "verify_deployments":
            res = self._tool_verify_deployments(context, params)
            findings = res.get("findings", [])
        elif tool_name in ("check_dependencies", "analyze_dependencies"):
            res = self._tool_check_dependencies(context, params)
            findings = res.get("findings", [])
        elif tool_name in ("check_conflicts", "scan_conflicts"):
            res = self._tool_check_conflicts(context, params)
            findings = res.get("findings", [])
        elif tool_name in ("capture_snapshot", "create_snapshot", "snapshot", "init_snapshot"):
            if context.session and context.manager:
                if getattr(context.session, "snapshot", None) is None:
                    if hasattr(context.session, "capture_session_snapshot"):
                        snap = context.session.capture_session_snapshot(context.manager)
                    else:
                        snap = context.session.capture_snapshot(context.game_id, context.manager)
                        context.session.snapshot = snap
                    if snap:
                        findings = [
                            translate(
                                "ui.troubleshooting.messages.snapshot_finding",
                                count=len(snap.mods),
                            )
                        ]
                else:
                    findings = [
                        translate("ui.troubleshooting.messages.session_snapshot_already_active")
                    ]

        next_step = step.next or step.default_next or ""
        return StepResult.next_step(next_step, step_id=step.id, findings=findings)

    def _execute_snapshot_step(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
    ) -> StepResult:
        """Capture session snapshot and proceed to next step."""
        findings: list[str] = []
        if context.session and context.manager:
            if getattr(context.session, "snapshot", None) is None:
                if hasattr(context.session, "capture_session_snapshot"):
                    snap = context.session.capture_session_snapshot(context.manager)
                else:
                    snap = context.session.capture_snapshot(context.game_id, context.manager)
                    context.session.snapshot = snap
                if snap:
                    findings.append(
                        translate(
                            "ui.troubleshooting.messages.snapshot_finding",
                            count=len(snap.mods),
                        )
                    )
            else:
                findings.append(
                    translate("ui.troubleshooting.messages.session_snapshot_already_active")
                )
        next_step = step.next or step.default_next or ""
        return StepResult.next_step(next_step, step_id=step.id, findings=findings)

    def _execute_branch_step(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
    ) -> StepResult:
        """Evaluate predicates sequentially and transition to first match."""
        for cond in step.conditions:
            if self._evaluate_condition(cond, context):
                logger.debug("Branch condition '%s' matched -> %s", cond.check, cond.next)
                return StepResult.next_step(cond.next, step_id=step.id)

        fallback = step.default_next or ""
        logger.debug("No branch conditions matched, using default_next: %s", fallback)
        return StepResult.next_step(fallback, step_id=step.id)

    def _execute_custom_python_step(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
    ) -> StepResult:
        """Delegate step to dynamic Python hook in troubleshoot_hooks.py."""
        fn_name = step.function or ""
        mod_name = step.module or "troubleshoot_hooks"
        res = self.hook_loader.call_hook(
            game_id=context.game_id,
            function_name=fn_name,
            context=context,
            module_name=mod_name,
            fallback_next=step.fallback_next,
        )
        res.step_id = step.id
        return res

    def render_resolution(
        self,
        step: TroubleshootStep,
        context: TroubleshootingContext,
    ) -> StepResult:
        """Compile final diagnosis and resolve interpolated variables in actions and header."""
        subs: dict[str, str] = {}
        for k, v in context.state.items():
            if isinstance(v, (str, int, float, bool)):
                subs[f"$context.{k}"] = str(v)
                subs[f"{{{k}}}"] = str(v)

        # Look up faulting/culprit mod details
        faulting_mod_uid = context.get_state("faulting_mod_uid") or context.get_state(
            "culprit_mod_uid"
        )
        faulting_mod_name = context.get_state("faulting_mod_name")
        faulting_file = context.get_state("faulting_file")
        faulting_details = context.get_state("faulting_details")

        if faulting_mod_uid and not faulting_mod_name:
            m = context.mods.get_mod(str(faulting_mod_uid))
            if m:
                faulting_mod_name = str(m.get("name") or m.get("title") or faulting_mod_uid)
            else:
                faulting_mod_name = str(faulting_mod_uid)
            context.set_state("faulting_mod_name", faulting_mod_name)

        if faulting_mod_name:
            subs["{mod_name}"] = str(faulting_mod_name)
            subs["{faulting_mod_name}"] = str(faulting_mod_name)
        if faulting_mod_uid:
            subs["{mod_uid}"] = str(faulting_mod_uid)
            subs["{faulting_mod_uid}"] = str(faulting_mod_uid)
            subs["{target}"] = str(faulting_mod_uid)
        if faulting_file:
            subs["{faulting_file}"] = str(faulting_file)

        def _interpolate(text: str, custom_subs: dict[str, str] | None = None) -> str:
            if not text:
                return ""
            active_subs = custom_subs or subs
            for placeholder, val in active_subs.items():
                if placeholder in text:
                    text = text.replace(placeholder, val)
            return text

        title = _interpolate(
            step.title or translate("ui.troubleshooting.messages.issue_resolution")
        )
        description = _interpolate(step.description or "")

        # Fallback formatting for generic headers when faulting_mod_name is available
        if faulting_mod_name:
            if not step.title:
                title = translate(
                    "ui.troubleshooting.messages.faulting_mod_detected",
                    faulting_mod_name=faulting_mod_name,
                )
            if not step.description:
                details_suffix = (
                    translate(
                        "ui.troubleshooting.messages.crashing_file", faulting_file=faulting_file
                    )
                    if faulting_file
                    else ""
                )
                description = translate(
                    "ui.troubleshooting.messages.faulting_mod_details",
                    faulting_mod_name=faulting_mod_name,
                    faulting_mod_uid=faulting_mod_uid,
                    details_suffix=details_suffix,
                )

        interpolated_actions: list[ResolutionAction] = []
        for action in step.actions:
            target = action.target
            if target and target.startswith("$context."):
                var_key = target[len("$context.") :]
                resolved = context.get_state(var_key)
                target = str(resolved) if resolved is not None else None

            action_subs = dict(subs)
            if target:
                action_subs["{target}"] = str(target)
                if not faulting_mod_name and (
                    action.action_type
                    in (ResolutionActionType.DISABLE_MOD, ResolutionActionType.REINSTALL_MOD)
                    or "{mod_name}" in action.label
                    or "{mod_name}" in action.description
                ):
                    m = context.mods.get_mod(str(target))
                    if m:
                        t_name = str(m.get("name") or m.get("title") or target)
                        action_subs["{mod_name}"] = t_name

            label = _interpolate(action.label, action_subs)
            action_desc = _interpolate(action.description, action_subs)

            # Fallback formatting for generic action labels when a mod is targeted
            mod_for_action = faulting_mod_name or action_subs.get("{mod_name}") or target
            act_type = action.action_type
            if mod_for_action:
                if act_type == ResolutionActionType.DISABLE_MOD:
                    if not label:
                        label = translate(
                            "ui.troubleshooting.messages.disable_culprit_mod",
                            mod_for_action=mod_for_action,
                        )
                    if not action_desc and target:
                        action_desc = translate(
                            "ui.troubleshooting.messages.disable_to_prevent_game_crashes",
                            mod_for_action=mod_for_action,
                            target=target,
                        )
                elif act_type == ResolutionActionType.REINSTALL_MOD:
                    if not label:
                        label = translate(
                            "ui.troubleshooting.messages.reinstall_target",
                            mod_for_action=mod_for_action,
                        )
                    if not action_desc and target:
                        action_desc = translate(
                            "ui.troubleshooting.messages.reinstall_description",
                            mod_for_action=mod_for_action,
                        )

            interpolated_actions.append(
                ResolutionAction(
                    type=action.type,
                    label=label,
                    description=action_desc,
                    target=target,
                    url=action.url,
                    enabled=action.enabled,
                    payload=dict(action.payload),
                )
            )

        res_data: dict[str, Any] = {
            "faulting_mod_uid": faulting_mod_uid,
            "faulting_mod_name": faulting_mod_name,
            "faulting_file": faulting_file,
            "faulting_details": faulting_details,
        }

        return StepResult.resolution(
            title=title,
            severity=step.severity,
            description=description,
            actions=interpolated_actions,
            step_id=step.id,
            data=res_data,
        )

    def _evaluate_condition(
        self,
        cond: ConditionPredicate,
        context: TroubleshootingContext,
    ) -> bool:
        """Evaluate a single predicate check against context state."""
        check = cond.check

        if check == "has_crash_signature":
            sig = _normalize_crash_signature(str(context.get_state("crash_signature") or ""))
            if not sig:
                return False
            if cond.signature:
                return sig == _normalize_crash_signature(cond.signature)
            return True

        if check == "has_faulting_mod":
            culprit = context.get_state("faulting_mod_uid")
            culprits = context.get_state("faulting_mods")
            return bool(culprit or culprits)

        if check in ("has_conflicts", "has_collisions"):
            cnt = context.get_state("unresolved_conflicts_count")
            if cnt is not None:
                return int(cnt) > 0
            collisions = context.get_state("unresolved_collisions")
            return bool(collisions)

        key = cond.key
        if not key:
            return False

        val = context.get_state(key)
        target = cond.value

        raw_op: str | None = cond.operator or cond.check
        if not raw_op:
            return False
        op = raw_op.strip().lower()
        if op not in _RECOGNIZED_OPERATORS:
            logger.warning(
                "Unsupported branch condition operator: %r (check: %r)",
                cond.operator,
                cond.check,
            )
            return False

        if op == "truthy":
            return bool(val)
        if op in ("eq", "=="):
            return val == target
        if op in ("ne", "!="):
            return val != target
        if op in ("in",):
            try:
                return target is not None and val in target
            except TypeError:
                return False
        if op in ("contains",):
            try:
                return val is not None and target in val
            except TypeError:
                return False
        if op in ("gt", ">"):
            try:
                return val is not None and target is not None and val > target
            except TypeError:
                return False
        if op in ("lt", "<"):
            try:
                return val is not None and target is not None and val < target
            except TypeError:
                return False
        if op in ("gte", "ge", ">="):
            try:
                return val is not None and target is not None and val >= target
            except TypeError:
                return False
        if op in ("lte", "le", "<="):
            try:
                return val is not None and target is not None and val <= target
            except TypeError:
                return False

        return False

    def _tool_parse_game_logs(
        self,
        context: TroubleshootingContext,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute log parsing diagnostic tool and populate context state."""
        findings: list[str] = []
        for key in (
            "crash_signature",
            "faulting_mods",
            "faulting_mod_uid",
            "faulting_mod_name",
            "faulting_file",
            "faulting_details",
        ):
            context.state.pop(key, None)
        try:
            report = context.logs.analyze_session(
                game_name=context.game_id,
                force_refresh=params.get("force_refresh") is True,
            )
            critical_count = getattr(report, "critical_count", 0)
            error_count = getattr(report, "error_count", 0)
            warning_count = getattr(report, "warning_count", 0)

            if report.crash_signature:
                sig_name = report.crash_signature.pattern_name
                context.set_state("crash_signature", _normalize_crash_signature(sig_name))
                findings.append(
                    translate(
                        "ui.troubleshooting.messages.crash_signature_detected", sig_name=sig_name
                    )
                )

            if report.suspect_mods:
                suspect_ids = [m.mod_uid for m in report.suspect_mods if hasattr(m, "mod_uid")]
                context.set_state("faulting_mods", suspect_ids)
                if suspect_ids:
                    first_suspect = report.suspect_mods[0]
                    mod_uid = suspect_ids[0]
                    mod_name = getattr(first_suspect, "mod_name", "") or mod_uid
                    if mod_name == mod_uid:
                        local_mod = context.mods.get_mod(mod_uid)
                        if local_mod:
                            mod_name = str(
                                local_mod.get("name") or local_mod.get("title") or mod_uid
                            )
                    context.set_state("faulting_mod_uid", mod_uid)
                    context.set_state("faulting_mod_name", mod_name)
                    faulting_file = getattr(first_suspect, "faulting_file", "")
                    context.set_state("faulting_file", faulting_file)
                    details = getattr(first_suspect, "details", "")
                    context.set_state("faulting_details", details)
                    findings.append(
                        translate(
                            "ui.troubleshooting.messages.suspect_mod_correlated",
                            mod_name=mod_name,
                            mod_uid=mod_uid,
                        )
                    )

            if (
                critical_count > 0
                or error_count > 0
                or report.crash_signature
                or report.suspect_mods
            ):
                status = "error"
            elif warning_count > 0:
                status = "warning"
            else:
                status = "pass"

            msg = translate(
                "ui.troubleshooting.messages.log_summary",
                critical_count=critical_count,
                error_count=error_count,
                warning_count=warning_count,
            )
            return {
                "id": "gamelogs_parser",
                "label": translate("ui.troubleshooting.messages.parse_latest_game_logs"),
                "tool": "gamelogs_parser",
                "status": status,
                "message": msg,
                "critical_count": critical_count,
                "error_count": error_count,
                "warning_count": warning_count,
                "findings": findings,
            }
        except Exception as e:
            logger.warning("Log parsing tool encountered error: %s", e)
            return {
                "id": "gamelogs_parser",
                "label": translate("ui.troubleshooting.messages.parse_latest_game_logs"),
                "tool": "gamelogs_parser",
                "status": "warning",
                "message": translate(
                    "ui.troubleshooting.messages.log_analysis_could_not_complete", error=e
                ),
                "critical_count": 0,
                "error_count": 0,
                "warning_count": 0,
                "findings": [],
            }

    def _tool_verify_deployments(
        self,
        context: TroubleshootingContext,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Verify deployed file symlinks and report broken or missing links."""
        findings: list[str] = []
        primary_error: str | None = None

        if context.manager and hasattr(context.manager, "verify_game_deployment"):
            try:
                report = context.manager.verify_game_deployment(context.game_id)
                broken_count = 0
                for mod_key, issues in getattr(report, "issues_by_mod", {}).items():
                    mod_title = getattr(report, "mod_titles", {}).get(mod_key, mod_key)
                    for issue in issues:
                        broken_count += 1
                        detail = getattr(issue, "detail", str(issue))
                        findings.append(f"[{mod_title}] {detail}")
                        if broken_count >= 10:
                            findings.append(
                                translate(
                                    "ui.troubleshooting.messages.more_deployment_issues_truncated"
                                )
                            )
                            break
                    if broken_count >= 10:
                        break

                status = "error" if broken_count > 0 else "pass"
                msg = (
                    translate(
                        "ui.troubleshooting.messages.deployment_issues",
                        broken_count=broken_count,
                    )
                    if broken_count > 0
                    else translate("ui.troubleshooting.messages.deployment_intact")
                )
                return {
                    "id": "verify_deployments",
                    "label": translate(
                        "ui.troubleshooting.messages.verify_staged_file_deployment_integrity"
                    ),
                    "status": status,
                    "message": msg,
                    "findings": findings,
                    "tool": "verify_deployments",
                }
            except Exception as e:
                logger.warning("Deployment verification via manager failed: %s", e)
                primary_error = str(e)
                findings.append(
                    translate(
                        "ui.troubleshooting.messages.deployment_verification_service_error", error=e
                    )
                )

        dep_root = context.deployment_root
        if not dep_root or not dep_root.is_dir():
            status = "error" if primary_error else "warning"
            msg = (
                translate(
                    "ui.troubleshooting.messages.deployment_verification_failed",
                    primary_error=primary_error,
                )
                if primary_error
                else translate("ui.troubleshooting.messages.deployment_root_unavailable")
            )
            return {
                "id": "verify_deployments",
                "label": translate(
                    "ui.troubleshooting.messages.verify_staged_file_deployment_integrity"
                ),
                "tool": "verify_deployments",
                "status": status,
                "message": msg,
                "findings": findings
                + (
                    [translate("ui.troubleshooting.messages.deployment_root_missing")]
                    if not dep_root or not dep_root.is_dir()
                    else []
                ),
            }

        broken_links = 0
        fallback_read_error: str | None = None
        try:
            for root_dir, dirs, files in os.walk(dep_root, followlinks=False):
                for entry_name in files + dirs:
                    full_p = Path(root_dir) / entry_name
                    try:
                        if full_p.is_symlink() and not full_p.exists():
                            broken_links += 1
                            try:
                                rel_path = str(full_p.relative_to(dep_root))
                            except ValueError:
                                rel_path = full_p.name
                            findings.append(
                                translate(
                                    "ui.troubleshooting.messages.broken_symlink", rel_path=rel_path
                                )
                            )
                            if broken_links >= 10:
                                findings.append(
                                    translate(
                                        "ui.troubleshooting.messages.more_broken_symlinks_truncated"
                                    )
                                )
                                break
                    except Exception as link_err:
                        logger.debug("Failed checking link %s: %s", full_p, link_err)
                if broken_links >= 10:
                    break
        except Exception as e:
            logger.warning("Deployment verification fallback error: %s", e)
            fallback_read_error = str(e)
            findings.append(translate("ui.troubleshooting.messages.directory_read_error", error=e))

        if primary_error:
            status = "error"
            msg = translate(
                "ui.troubleshooting.messages.deployment_broken_links",
                primary_error=primary_error,
                broken_links=broken_links,
            )
        elif fallback_read_error:
            status = "error"
            msg = translate(
                "ui.troubleshooting.messages.deployment_read_error",
                fallback_read_error=fallback_read_error,
            )
        elif broken_links > 0:
            status = "error"
            msg = translate(
                "ui.troubleshooting.messages.broken_links",
                broken_links=broken_links,
            )
        else:
            status = "pass"
            msg = translate("ui.troubleshooting.messages.deployment_intact")

        return {
            "id": "verify_deployments",
            "label": translate(
                "ui.troubleshooting.messages.verify_staged_file_deployment_integrity"
            ),
            "status": status,
            "message": msg,
            "findings": findings,
            "tool": "verify_deployments",
        }

    def _tool_check_dependencies(
        self,
        context: TroubleshootingContext,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Check for missing dependencies or requirements across active mods."""
        findings: list[str] = []
        if not context.dependencies:
            return {
                "id": "check_dependencies",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_missing_mod_prerequisites"
                ),
                "tool": "check_dependencies",
                "status": "warning",
                "message": translate(
                    "ui.troubleshooting.messages.dependency_service_not_configured_or_unavailable"
                ),
                "findings": [
                    translate("ui.troubleshooting.messages.dependency_service_unavailable")
                ],
            }

        try:
            res_data = context.dependencies.find_missing_dependencies(context.game_id)
            missing_items = res_data.get("items", []) if isinstance(res_data, dict) else []
            hard_missing = [
                m for m in missing_items if isinstance(m, dict) and not m.get("is_optional")
            ]

            for item in hard_missing:
                req_name = item.get(
                    "req_mod_name", translate("ui.troubleshooting.messages.unknown_mod")
                )
                req_by = item.get("required_by", [])
                by_str = ", ".join(
                    str(p.get("title", p.get("mod_uid", ""))) for p in req_by if isinstance(p, dict)
                )
                findings.append(
                    translate(
                        "ui.troubleshooting.messages.required_mod_is_missing_needed_by",
                        req_name=req_name,
                        by_str=by_str,
                    )
                )

            status = "error" if hard_missing else "pass"
            msg = (
                translate(
                    "ui.troubleshooting.messages.missing_prerequisites",
                    count=len(hard_missing),
                )
                if hard_missing
                else translate("ui.troubleshooting.messages.dependencies_satisfied")
            )
            return {
                "id": "check_dependencies",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_missing_mod_prerequisites"
                ),
                "tool": "check_dependencies",
                "status": status,
                "message": msg,
                "findings": findings,
            }
        except Exception as e:
            logger.warning("Dependency check error: %s", e)
            return {
                "id": "check_dependencies",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_missing_mod_prerequisites"
                ),
                "tool": "check_dependencies",
                "status": "warning",
                "message": translate(
                    "ui.troubleshooting.messages.dependency_verification_could_not_complete",
                    error=e,
                ),
                "findings": [],
            }

    def _tool_check_conflicts(
        self,
        context: TroubleshootingContext,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Scan for unresolved file collisions and variant conflicts across active mods."""
        findings: list[str] = []
        conflict_service = getattr(context.manager, "conflict_service", None)
        db = getattr(context.manager, "db", None)
        if conflict_service is None and db is None:
            return {
                "id": "check_conflicts",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_mod_file_collisions_conflicts"
                ),
                "tool": "check_conflicts",
                "status": "warning",
                "message": translate("ui.troubleshooting.messages.conflict_service_not_available"),
                "findings": [translate("ui.troubleshooting.messages.conflict_service_unavailable")],
            }

        try:
            from dunamodmanager.core.services.conflict_service import ConflictService

            profile_id = "default"
            if db is not None and hasattr(db, "profiles"):
                try:
                    prof = db.profiles.get_active_profile(context.game_id)
                    if prof:
                        profile_id = str(prof["profile_id"])
                except Exception as e:
                    logger.debug("Failed querying active profile, falling back to default: %s", e)

            service_scope = (
                closing(ConflictService(db))
                if conflict_service is None
                else nullcontext(conflict_service)
            )
            with service_scope as service:
                report = service.scan_for_collisions(context.game_id, profile_id)
            findings = report.get_unresolved_findings()
            total_conflicts = report.unresolved_conflicts_count
            status = "error" if total_conflicts > 0 else "pass"
            msg = (
                translate(
                    "ui.troubleshooting.messages.unresolved_conflicts",
                    total_conflicts=total_conflicts,
                )
                if total_conflicts > 0
                else translate("ui.troubleshooting.messages.no_conflicts")
            )

            context.set_state("unresolved_conflicts_count", total_conflicts)
            context.set_state(
                "unresolved_collisions",
                [c.rel_path for c in report.unresolved_collisions],
            )
            all_conflicting_ids: set[str] = set()
            for c in report.unresolved_collisions:
                all_conflicting_ids.update(
                    ModComponent.from_key(key).mod_uid for key in c.competing_selectors
                )
            context.set_state("conflicting_mod_uids", sorted(list(all_conflicting_ids)))

            return {
                "id": "check_conflicts",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_mod_file_collisions_conflicts"
                ),
                "tool": "check_conflicts",
                "status": status,
                "message": msg,
                "findings": findings,
            }
        except Exception as e:
            logger.warning("Conflict preflight check error: %s", e)
            return {
                "id": "check_conflicts",
                "label": translate(
                    "ui.troubleshooting.messages.check_for_mod_file_collisions_conflicts"
                ),
                "tool": "check_conflicts",
                "status": "warning",
                "message": translate(
                    "ui.troubleshooting.messages.conflict_scan_could_not_complete", error=e
                ),
                "findings": [],
            }

    def _tool_check_archive_invalidation(
        self,
        context: TroubleshootingContext,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Check whether Archive Invalidation is enabled in game INI (Bethesda engines)."""
        from dunamodmanager.core.plugins import plugin_registry

        plugin = plugin_registry.find_plugin(context.game_id)
        if not plugin or not getattr(plugin.deploy_order, "is_bethesda_strategy", False):
            return {
                "id": "check_archive_invalidation",
                "label": translate(
                    "ui.troubleshooting.messages.check_archive_invalidation_configuration"
                ),
                "tool": "check_archive_invalidation",
                "status": "pass",
                "message": translate("ui.troubleshooting.messages.archive_invalidation_unused"),
                "findings": [],
            }

        from dunamodmanager.core.plugins.paths import find_proton_prefix

        prefix = find_proton_prefix(plugin)
        if not prefix or not prefix.is_dir():
            return {
                "id": "check_archive_invalidation",
                "label": translate(
                    "ui.troubleshooting.messages.check_archive_invalidation_configuration"
                ),
                "tool": "check_archive_invalidation",
                "status": "pass",
                "message": translate("ui.troubleshooting.messages.prefix_not_initialized"),
                "findings": [],
            }

        my_games_dirs: list[Path] = []
        for root, dirs, _ in os.walk(prefix / "drive_c"):
            for d in dirs:
                if d.lower() == "my games":
                    my_games_dirs.append(Path(root) / d)

        ini_candidates: list[Path] = []
        for mg in my_games_dirs:
            if not mg.is_dir():
                continue
            for sub in mg.iterdir():
                if sub.is_dir():
                    for f in sub.glob("*.ini"):
                        ini_candidates.append(f)

        invalidated = False
        checked_files: list[str] = []
        for ini_path in ini_candidates:
            checked_files.append(ini_path.name)
            try:
                content = ini_path.read_text(encoding="utf-8", errors="replace")
                lines = content.splitlines()
                in_archive_section = False
                for line in lines:
                    line_s = line.strip()
                    if line_s.startswith("[") and line_s.endswith("]"):
                        in_archive_section = line_s.lower() == "[archive]"
                    elif in_archive_section and "binvalidateolderfiles" in line_s.lower():
                        parts = line_s.split("=", 1)
                        if len(parts) == 2 and parts[1].strip() == "1":
                            invalidated = True
                            break
            except OSError as e:
                logger.debug("Failed reading ini %s: %s", ini_path, e)

        if not ini_candidates:
            return {
                "id": "check_archive_invalidation",
                "label": translate(
                    "ui.troubleshooting.messages.check_archive_invalidation_configuration"
                ),
                "tool": "check_archive_invalidation",
                "status": "pass",
                "message": translate("ui.troubleshooting.messages.missing_ini_files"),
                "findings": [],
            }

        if invalidated:
            return {
                "id": "check_archive_invalidation",
                "label": translate(
                    "ui.troubleshooting.messages.check_archive_invalidation_configuration"
                ),
                "tool": "check_archive_invalidation",
                "status": "pass",
                "message": translate("ui.troubleshooting.messages.archive_invalidation_enabled"),
                "findings": [],
            }

        return {
            "id": "check_archive_invalidation",
            "label": translate(
                "ui.troubleshooting.messages.check_archive_invalidation_configuration"
            ),
            "tool": "check_archive_invalidation",
            "status": "warning",
            "message": (translate("ui.troubleshooting.messages.archive_invalidation_missing")),
            "findings": [
                translate(
                    "ui.troubleshooting.messages.checked_ini_files",
                    value=", ".join(checked_files[:5]),
                )
            ],
        }

    def execute_resolution_action(
        self,
        action: ResolutionAction,
        context: TroubleshootingContext,
    ) -> dict[str, Any]:
        """Execute a user-confirmed resolution action."""
        act_type = action.action_type
        target = action.target

        # Enforce disabled action flags at execution boundary
        if not action.enabled or bool(action.payload.get("disabled", False)):
            logger.warning(
                "Blocked execution of disabled action %s (%s)", action.label, action.type
            )
            return {
                "success": False,
                "error": (
                    translate(
                        "ui.troubleshooting.messages.action_disabled",
                        value=action.label or action.type,
                    )
                ),
            }

        if act_type == ResolutionActionType.NAVIGATE_VIEW:
            if not isinstance(target, str) or not target.strip():
                return {
                    "success": False,
                    "error": translate("ui.troubleshooting.messages.missing_destination"),
                }
            return {"success": True, "navigate_to": target}

        # Mandatory baseline snapshot capture prior to user modlist-altering actions
        if act_type in (
            ResolutionActionType.DISABLE_MOD,
            ResolutionActionType.REINSTALL_MOD,
            ResolutionActionType.UPDATE_MOD,
        ):
            try:
                context.ensure_snapshot()
            except Exception as error:
                logger.exception("Failed capturing a snapshot for %s", act_type)
                return {"success": False, "error": str(error)}
            snapshot = getattr(context.session, "snapshot", None)
            if not isinstance(snapshot, ModSnapshot) or not snapshot.can_restore_game(
                context.game_id
            ):
                logger.error(
                    "Blocked destructive action %s: "
                    "valid baseline snapshot required but unavailable",
                    act_type,
                )
                return {
                    "success": False,
                    "error": translate("ui.troubleshooting.messages.missing_baseline"),
                }

        if act_type == ResolutionActionType.DISABLE_MOD and target and context.manager:
            try:
                mod = context.mods.get_mod(target)
                title = mod.get("title", target) if mod else target
                file_name = mod.get("active_file_name") or mod.get("file_name", "") if mod else ""
                context.manager.disable_mod(context.game_id, target, title, file_name)
                return {
                    "success": True,
                    "message": translate(
                        "ui.troubleshooting.messages.disabled_mod", title=title, target=target
                    ),
                }
            except Exception as e:
                logger.error("Failed executing disable_mod action for %s: %s", target, e)
                return {"success": False, "error": str(e)}

        if act_type == ResolutionActionType.RESTORE_SNAPSHOT:
            snapshot = getattr(context.session, "snapshot", None)
            if (
                context.session is None
                or context.manager is None
                or not isinstance(snapshot, ModSnapshot)
                or snapshot.game_id != context.game_id
            ):
                return {
                    "success": False,
                    "error": translate("ui.troubleshooting.messages.snapshot_unavailable"),
                }
            try:
                res = context.session.restore_snapshot(context.manager)
                return {
                    "success": res.error_count == 0,
                    "message": (
                        translate(
                            "ui.troubleshooting.messages.restored_snapshot_mods_updated_errors",
                            restored_count=res.restored_count,
                            error_count=res.error_count,
                        )
                    ),
                }
            except Exception as e:
                logger.error("Failed restoring snapshot: %s", e)
                return {"success": False, "error": str(e)}

        if (
            act_type == ResolutionActionType.CAPTURE_SNAPSHOT
            and context.session
            and context.manager
        ):
            try:
                if hasattr(context.session, "capture_session_snapshot"):
                    snap = context.session.capture_session_snapshot(context.manager)
                else:
                    snap = context.session.capture_snapshot(context.game_id, context.manager)
                    if snap is not None:
                        context.session.snapshot = snap
                if snap is None:
                    return {
                        "success": False,
                        "action": "capture_snapshot",
                        "error": translate(
                            "ui.troubleshooting.messages.failed_capturing_mod_snapshot"
                        ),
                    }
                mod_count = len(snap.mods)
                return {
                    "success": True,
                    "action": "capture_snapshot",
                    "message": translate(
                        "ui.troubleshooting.messages.snapshot_captured",
                        mod_count=mod_count,
                    ),
                }
            except Exception as e:
                logger.error("Failed capturing snapshot: %s", e)
                return {"success": False, "error": str(e)}

        if act_type == ResolutionActionType.OPEN_URL and action.url:
            return {
                "success": True,
                "action": "open_url",
                "url": action.url,
                "message": translate(
                    "ui.troubleshooting.messages.url_marked_to_open", url=action.url
                ),
            }

        if act_type == ResolutionActionType.PARSE_LOGS:
            return self._tool_parse_game_logs(context, params=action.payload)

        if act_type == ResolutionActionType.LAUNCH_TOOL and context.manager:
            tool_id = str(action.target or action.payload.get("tool_id", ""))
            try:
                tool = context.manager.resolve_registered_tool(context.game_id, tool_id)
                if tool is None:
                    return {
                        "success": False,
                        "unregistered_tool": True,
                        "tool_id": tool_id,
                        "error": translate(
                            "ui.troubleshooting.toasts.tool_not_registered", tool_id=tool_id
                        ),
                    }
                proc = context.manager.launch_tool(context.game_id, tool.tool_id)
                return {
                    "success": True,
                    "action": "launch_tool",
                    "tool_id": tool.tool_id,
                    "tool_name": tool.name,
                    "pid": proc.pid,
                    "message": translate(
                        "ui.troubleshooting.messages.launched_tool_pid",
                        tool_id=tool.tool_id,
                        pid=proc.pid,
                    ),
                }
            except Exception as e:
                logger.error("Failed executing launch_tool action for %s: %s", tool_id, e)
                return {"success": False, "error": str(e)}

        if act_type == ResolutionActionType.REINSTALL_MOD and target and context.manager:
            if hasattr(context.manager, "reinstall_mod"):
                try:
                    import inspect

                    sig = inspect.signature(context.manager.reinstall_mod)
                    if len(sig.parameters) >= 2:
                        context.manager.reinstall_mod(context.game_id, target)
                    else:
                        context.manager.reinstall_mod(target)
                    mod = context.mods.get_mod(target)
                    title = mod.get("title", target) if mod else target
                    return {
                        "success": True,
                        "action": "reinstall_mod",
                        "message": translate(
                            "ui.troubleshooting.messages.cleanly_reinstalled_mod",
                            title=title,
                            target=target,
                        ),
                    }
                except Exception as e:
                    logger.error("Failed executing reinstall_mod action for %s: %s", target, e)
                    return {"success": False, "error": str(e)}
            else:
                return {
                    "success": False,
                    "error": (
                        translate(
                            "ui.troubleshooting.messages.reinstall_unsupported",
                            target=target,
                        )
                    ),
                }

        if act_type == ResolutionActionType.UPDATE_MOD and target and context.manager:
            if hasattr(context.manager, "update_mod"):
                try:
                    import inspect

                    sig = inspect.signature(context.manager.update_mod)
                    if len(sig.parameters) >= 2:
                        context.manager.update_mod(context.game_id, target)
                    else:
                        context.manager.update_mod(target)
                    mod = context.mods.get_mod(target)
                    title = mod.get("title", target) if mod else target
                    return {
                        "success": True,
                        "action": "update_mod",
                        "message": translate(
                            "ui.troubleshooting.messages.updated_mod", title=title, target=target
                        ),
                    }
                except Exception as e:
                    logger.error("Failed executing update_mod action for %s: %s", target, e)
                    return {"success": False, "error": str(e)}
            else:
                return {
                    "success": False,
                    "error": (
                        translate(
                            "ui.troubleshooting.messages.update_unsupported",
                            target=target,
                        )
                    ),
                }

        logger.error("Unrecognized or unsupported resolution action type: %s", act_type)
        return {
            "success": False,
            "error": translate(
                "ui.troubleshooting.messages.unsupported_or_unrecognized_resolution_action_type",
                act_type=act_type,
            ),
        }
