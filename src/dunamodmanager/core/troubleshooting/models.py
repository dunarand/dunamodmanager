"""Domain models and schema definitions for the troubleshooting system."""

from __future__ import annotations

import logging
from copy import deepcopy
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from dunamodmanager.core.i18n import translate, translate_config_text
from dunamodmanager.core.i18n.owners import Message

logger = logging.getLogger(__name__)


class TroubleshootNodeType(StrEnum):
    """Types of nodes in a troubleshooting decision tree."""

    QUESTION = "question"
    ACTION = "action"
    BRANCH = "branch"
    BISECTOR = "bisector"
    CUSTOM_PYTHON = "custom_python"
    RESOLUTION = "resolution"
    SNAPSHOT = "snapshot"


class TroubleshootSeverity(StrEnum):
    """Severity levels for diagnoses and resolutions."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"

    @classmethod
    def from_str(cls, val: str | None) -> TroubleshootSeverity:
        """Parse string to TroubleshootSeverity case-insensitively, defaulting to INFO."""
        if not val:
            return cls.INFO
        normalized = str(val).strip().lower()
        for member in cls:
            if member.value == normalized:
                return member
        return cls.INFO


class ResolutionActionType(StrEnum):
    """Action types for resolving diagnosed issues."""

    DISABLE_MOD = "disable_mod"
    REINSTALL_MOD = "reinstall_mod"
    UPDATE_MOD = "update_mod"
    OPEN_URL = "open_url"
    RESTORE_SNAPSHOT = "restore_snapshot"
    CAPTURE_SNAPSHOT = "capture_snapshot"
    NAVIGATE_VIEW = "navigate_view"
    PARSE_LOGS = "parse_logs"
    LAUNCH_TOOL = "launch_tool"
    CUSTOM = "custom"


@dataclass
class _DisplayFields:
    """Keep references alongside display values for lossless configuration edits."""

    _references: dict[str, tuple[str, str | Message, str]] = field(
        default_factory=dict, init=False, compare=False, repr=False
    )

    def _localize(self, raw: dict[str, Any], **fields: str) -> None:
        for attr, source_key in fields.items():
            value = raw.get(source_key)
            if isinstance(value, Message) or (isinstance(value, str) and value.startswith("i18n:")):
                text = translate_config_text(value)
                setattr(self, attr, text)
                self._references[attr] = (source_key, value, text)

    def refresh_text(self) -> None:
        for attr, (source_key, reference, previous) in self._references.items():
            if getattr(self, attr) == previous:
                self._localize({source_key: reference}, **{attr: source_key})

    def _serialize(self, result: dict[str, Any]) -> dict[str, Any]:
        for attr, (source_key, ref, text) in self._references.items():
            if getattr(self, attr) == text:
                result.pop(attr, None)
                result[source_key] = ref.reference if isinstance(ref, Message) else ref
        return result


@dataclass
class ResolutionAction(_DisplayFields):
    """An executable action presented on a resolution card."""

    type: str | ResolutionActionType
    label: str = ""
    description: str = ""
    target: str | None = None
    url: str | None = None
    enabled: bool = True
    payload: dict[str, Any] = field(default_factory=dict)

    @property
    def action_type(self) -> ResolutionActionType:
        """Normalized ResolutionActionType."""
        if isinstance(self.type, ResolutionActionType):
            return self.type
        try:
            return ResolutionActionType(str(self.type).strip().lower())
        except ValueError as e:
            logger.debug(
                "Unrecognized resolution action type %r, falling back to CUSTOM: %s", self.type, e
            )
            return ResolutionActionType.CUSTOM

    @classmethod
    def disable_mod(cls, mod_uid: str, label: str = "") -> ResolutionAction:
        """Factory for mod disable action."""
        return cls(
            type=ResolutionActionType.DISABLE_MOD,
            label=label or translate("ui.troubleshooting.messages.disable_mod"),
            target=str(mod_uid),
        )

    @classmethod
    def reinstall_mod(cls, mod_uid: str, label: str = "") -> ResolutionAction:
        """Factory for mod reinstall action."""
        return cls(
            type=ResolutionActionType.REINSTALL_MOD,
            label=label or translate("ui.troubleshooting.messages.reinstall_mod"),
            target=str(mod_uid),
        )

    @classmethod
    def open_url(cls, url: str, label: str = "") -> ResolutionAction:
        """Factory for URL opening action."""
        return cls(
            type=ResolutionActionType.OPEN_URL,
            label=label or translate("ui.troubleshooting.messages.open_web_page"),
            url=url,
            target=url,
        )

    @classmethod
    def restore_snapshot(cls, label: str = "") -> ResolutionAction:
        """Factory for snapshot restoration action."""
        return cls(
            type=ResolutionActionType.RESTORE_SNAPSHOT,
            label=label or translate("ui.troubleshooting.messages.restore_initial_mod_loadout"),
            target="session",
        )

    @classmethod
    def capture_snapshot(cls, label: str = "") -> ResolutionAction:
        """Factory for snapshot capture action."""
        return cls(
            type=ResolutionActionType.CAPTURE_SNAPSHOT,
            label=label or translate("ui.troubleshooting.messages.capture_initial_mod_loadout"),
            target="session",
        )

    @classmethod
    def parse_logs(
        cls,
        label: str = "",
        description: str = "",
    ) -> ResolutionAction:
        """Factory for game log parser opening action."""
        return cls(
            type=ResolutionActionType.PARSE_LOGS,
            label=label or translate("ui.troubleshooting.messages.open_game_logs"),
            description=description
            or translate("ui.troubleshooting.messages.inspect_latest_game_logs_for_crash"),
            target="gamelogs_parser",
        )

    @classmethod
    def launch_tool(
        cls,
        tool_id: str,
        label: str = "",
        description: str = "",
        fallback_url: str | None = None,
        fallback_name: str | None = None,
    ) -> ResolutionAction:
        """Factory for launching a registered or suggested modding tool."""
        return cls(
            type=ResolutionActionType.LAUNCH_TOOL,
            label=label or translate("ui.troubleshooting.messages.launch_tool"),
            description=description,
            target=tool_id,
            url=fallback_url,
            payload={"tool_id": tool_id, "fallback_name": fallback_name or tool_id},
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize action to dictionary."""
        d: dict[str, Any] = {
            "type": str(self.type),
            "label": self.label,
            "enabled": self.enabled,
        }
        if self.description:
            d["description"] = self.description
        if self.target is not None:
            d["target"] = self.target
        if self.url is not None:
            d["url"] = self.url
        if self.payload:
            d["payload"] = self.payload
        return self._serialize(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ResolutionAction:
        """Deserialize action from dictionary."""
        label = d.get("label") or d.get("title") or ""
        result = cls(
            type=d.get("type", ResolutionActionType.CUSTOM),
            label=label,
            description=d.get("description", ""),
            target=d.get("target"),
            url=d.get("url"),
            enabled=d.get("enabled", True),
            payload=d.get("payload", {}),
        )
        result._localize(d, label="label" if d.get("label") else "title", description="description")
        return result


@dataclass
class QuestionOption(_DisplayFields):
    """An option available in a QUESTION node."""

    id: str
    label: str
    icon: str = "dialog-information-symbolic"
    description: str = ""
    next: str = ""
    set_state: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize question option to dictionary."""
        d: dict[str, Any] = {
            "id": self.id,
            "label": self.label,
            "icon": self.icon,
            "next": self.next,
        }
        if self.description:
            d["description"] = self.description
        if self.set_state:
            d["set_state"] = self.set_state
        return self._serialize(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> QuestionOption:
        """Deserialize question option from dictionary."""
        label = d.get("label") or d.get("text") or ""
        result = cls(
            id=str(d.get("id", "")),
            label=label,
            icon=d.get("icon", "dialog-information-symbolic"),
            description=d.get("description", ""),
            next=str(d.get("next", "")),
            set_state=d.get("set_state", {}),
        )
        result._localize(d, label="label" if d.get("label") else "text", description="description")
        return result


@dataclass
class ConditionPredicate:
    """A predicate checked in a BRANCH node."""

    check: str
    next: str
    signature: str | None = None
    key: str | None = None
    value: Any = None
    operator: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize condition predicate to dictionary."""
        d: dict[str, Any] = {"check": self.check, "next": self.next}
        if self.signature is not None:
            d["signature"] = self.signature
        if self.key is not None:
            d["key"] = self.key
        if self.value is not None:
            d["value"] = self.value
        if self.operator is not None:
            d["operator"] = self.operator
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ConditionPredicate:
        """Deserialize condition predicate from dictionary."""
        return cls(
            check=str(d.get("check", "")),
            next=str(d.get("next", "")),
            signature=d.get("signature"),
            key=d.get("key"),
            value=d.get("value"),
            operator=d.get("operator"),
        )


VALID_PREFLIGHT_TOOLS: frozenset[str] = frozenset(
    {
        "verify_deployments",
        "check_dependencies",
        "analyze_dependencies",
        "check_conflicts",
        "scan_conflicts",
        "gamelogs_parser",
        "parse_game_logs",
        "check_archive_invalidation",
        "archive_invalidation",
    }
)


@dataclass
class PreflightCheck(_DisplayFields):
    """A baseline check offered before deep troubleshooting."""

    id: str
    tool: str
    label: str
    description: str = ""
    params: dict[str, Any] = field(default_factory=dict)

    def _default_description(self) -> str:
        tool = self.tool.lower()
        if "deploy" in tool or "staging" in tool:
            return translate("ui.troubleshooting.messages.deployment_description")
        if "depend" in tool or "prereq" in tool:
            return translate("ui.troubleshooting.messages.dependencies_description")
        if "log" in tool or "parser" in tool:
            return translate("ui.troubleshooting.messages.logs_description")
        return ""

    _implicit_description: str | None = field(default=None, init=False, repr=False, compare=False)

    def refresh_text(self) -> None:
        super().refresh_text()
        if self.description == self._implicit_description:
            self.description = self._implicit_description = self._default_description()

    def to_dict(self) -> dict[str, Any]:
        """Serialize preflight check to dictionary."""
        d: dict[str, Any] = {
            "id": self.id,
            "tool": self.tool,
            "label": self.label,
        }
        if self.description and self.description != self._implicit_description:
            d["description"] = self.description
        if self.params:
            d["params"] = self.params
        return self._serialize(d)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> PreflightCheck:
        """Deserialize preflight check from dictionary."""
        tool = str(d.get("tool", ""))
        if tool and tool not in VALID_PREFLIGHT_TOOLS:
            logger.warning("Unrecognized preflight tool %r in configuration", tool)
        desc = d.get("description", "")
        result = cls(
            id=str(d.get("id", "")),
            tool=tool,
            label=d.get("label", ""),
            description=desc,
            params=d.get("params", {}),
        )
        if not desc:
            result.description = result._implicit_description = result._default_description()
        result._localize(d, label="label", description="description")
        return result


@dataclass
class TroubleshootStep(_DisplayFields):
    """A single step or node in the troubleshooting state machine."""

    id: str
    type: TroubleshootNodeType
    title: str = ""
    description: str = ""
    options: list[QuestionOption] = field(default_factory=list)
    tool: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    next: str | None = None
    conditions: list[ConditionPredicate] = field(default_factory=list)
    default_next: str | None = None
    exclude_tiers: list[str] = field(default_factory=list)
    preserve_dependencies: bool = True
    on_complete: str | None = None
    mode: str = "culprit"
    initial_conflict_check: bool = True
    depends_on: list[str] = field(default_factory=list)
    path_patterns: list[str] = field(default_factory=list)
    filter_rules: dict[str, Any] = field(default_factory=dict)
    module: str | None = None
    function: str | None = None
    fallback_next: str | None = None
    severity: TroubleshootSeverity = TroubleshootSeverity.INFO
    actions: list[ResolutionAction] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    capture_snapshot: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize step to dictionary."""
        d: dict[str, Any] = {
            "type": self.type.value,
            "title": self.title,
            "description": self.description,
        }
        if self.options:
            d["options"] = [opt.to_dict() for opt in self.options]
        if self.tool:
            d["tool"] = self.tool
        if self.params:
            d["params"] = self.params
        if self.next:
            d["next"] = self.next
        if self.conditions:
            d["conditions"] = [c.to_dict() for c in self.conditions]
        if self.default_next:
            d["default_next"] = self.default_next
        if self.exclude_tiers:
            d["exclude_tiers"] = self.exclude_tiers
        if not self.preserve_dependencies:
            d["preserve_dependencies"] = self.preserve_dependencies
        if self.mode != "culprit":
            d["mode"] = self.mode
        if not self.initial_conflict_check:
            d["initial_conflict_check"] = self.initial_conflict_check
        if self.depends_on:
            d["depends_on"] = self.depends_on
        if self.path_patterns:
            d["path_patterns"] = self.path_patterns
        if self.filter_rules:
            d["filter_rules"] = self.filter_rules
        if self.on_complete:
            d["on_complete"] = self.on_complete
        if self.module:
            d["module"] = self.module
        if self.function:
            d["function"] = self.function
        if self.fallback_next:
            d["fallback_next"] = self.fallback_next
        if self.severity != TroubleshootSeverity.INFO:
            d["severity"] = self.severity.value
        if self.actions:
            d["actions"] = [a.to_dict() for a in self.actions]
        if self.metadata:
            d["metadata"] = self.metadata
        if self.capture_snapshot:
            d["capture_snapshot"] = self.capture_snapshot
        return self._serialize(d)

    @classmethod
    def from_dict(cls, step_id: str, d: dict[str, Any]) -> TroubleshootStep:
        """Deserialize step from dictionary."""
        node_type_str = str(d.get("type", TroubleshootNodeType.QUESTION.value)).lower()
        try:
            node_type = TroubleshootNodeType(node_type_str)
        except ValueError as e:
            logger.debug(
                "Unrecognized troubleshoot node type %r, falling back to QUESTION: %s",
                node_type_str,
                e,
            )
            node_type = TroubleshootNodeType.QUESTION

        options = [QuestionOption.from_dict(opt) for opt in d.get("options", [])]
        conditions = [ConditionPredicate.from_dict(c) for c in d.get("conditions", [])]
        actions = [ResolutionAction.from_dict(a) for a in d.get("actions", [])]
        severity = TroubleshootSeverity.from_str(d.get("severity"))
        capture_snapshot = bool(d.get("capture_snapshot", False) or d.get("snapshot", False))

        raw_filter_rules = d.get("filter_rules") or d.get("filters")
        filter_rules = dict(raw_filter_rules) if isinstance(raw_filter_rules, dict) else {}

        raw_depends_on = d.get("depends_on") or filter_rules.get("depends_on") or []
        if isinstance(raw_depends_on, (str, int)):
            raw_depends_on = [raw_depends_on]
        depends_on = [str(x) for x in raw_depends_on if str(x).strip()]

        raw_path_patterns = d.get("path_patterns") or filter_rules.get("path_patterns") or []
        if isinstance(raw_path_patterns, str):
            raw_path_patterns = [raw_path_patterns]
        path_patterns = [str(x) for x in raw_path_patterns if str(x).strip()]

        if depends_on and "depends_on" not in filter_rules:
            filter_rules["depends_on"] = depends_on
        if path_patterns and "path_patterns" not in filter_rules:
            filter_rules["path_patterns"] = path_patterns

        result = cls(
            id=step_id,
            type=node_type,
            title=d.get("title", ""),
            description=d.get("description", ""),
            options=options,
            tool=d.get("tool"),
            params=d.get("params", {}),
            next=d.get("next"),
            conditions=conditions,
            default_next=d.get("default_next"),
            exclude_tiers=d.get("exclude_tiers", []),
            preserve_dependencies=bool(d.get("preserve_dependencies", True)),
            on_complete=d.get("on_complete"),
            mode=str(d.get("mode", "culprit")),
            initial_conflict_check=bool(d.get("initial_conflict_check", True)),
            depends_on=depends_on,
            path_patterns=path_patterns,
            filter_rules=filter_rules,
            module=d.get("module"),
            function=d.get("function"),
            fallback_next=d.get("fallback_next"),
            severity=severity,
            actions=actions,
            metadata=d.get("metadata", {}),
            capture_snapshot=capture_snapshot,
        )
        result._localize(d, title="title", description="description")
        return result


@dataclass
class TroubleshootConfig:
    """Complete troubleshooting state machine configuration for a game."""

    schema_version: int = 1
    game_id: str = ""
    entry_point: str = "select_symptom"
    preflight_checks: list[PreflightCheck] = field(default_factory=list)
    steps: dict[str, TroubleshootStep] = field(default_factory=dict)

    def localized(self) -> TroubleshootConfig:
        """Rebuild only the display text, preserving the session's original graph."""
        result = deepcopy(self)
        for check in result.preflight_checks:
            check.refresh_text()
        for step in result.steps.values():
            step.refresh_text()
            for child in (*step.options, *step.actions):
                child.refresh_text()
        return result

    def to_dict(self) -> dict[str, Any]:
        """Serialize configuration to dictionary."""
        return {
            "schema_version": self.schema_version,
            "game_id": self.game_id,
            "entry_point": self.entry_point,
            "preflight_checks": [c.to_dict() for c in self.preflight_checks],
            "steps": {k: v.to_dict() for k, v in self.steps.items()},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TroubleshootConfig:
        """Deserialize configuration from dictionary."""
        preflights = [PreflightCheck.from_dict(c) for c in d.get("preflight_checks", [])]
        steps_dict: dict[str, TroubleshootStep] = {}
        raw_steps = d.get("steps", {})
        if isinstance(raw_steps, dict):
            for k, v in raw_steps.items():
                if isinstance(v, dict):
                    steps_dict[str(k)] = TroubleshootStep.from_dict(str(k), v)

        return cls(
            schema_version=int(d.get("schema_version", 1)),
            game_id=str(d.get("game_id", "")),
            entry_point=str(d.get("entry_point", "select_symptom")),
            preflight_checks=preflights,
            steps=steps_dict,
        )


@dataclass
class StepResult:
    """Execution output of an engine step or custom hook."""

    step_id: str = ""
    next_step_id: str | None = None
    is_resolution: bool = False
    findings: list[str] = field(default_factory=list)
    error_message: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    notice: dict[str, Any] | None = None
    resolution_title: str | None = None
    resolution_severity: TroubleshootSeverity = TroubleshootSeverity.INFO
    resolution_description: str | None = None
    resolution_actions: list[ResolutionAction] = field(default_factory=list)

    @classmethod
    def next_step(
        cls,
        next_step_id: str,
        step_id: str = "",
        findings: list[str] | None = None,
        data: dict[str, Any] | None = None,
        notice: dict[str, Any] | None = None,
    ) -> StepResult:
        """Construct a transition to another step."""
        return cls(
            step_id=step_id,
            next_step_id=next_step_id,
            findings=findings or [],
            data=data or {},
            notice=notice,
        )

    @classmethod
    def checkpoint(
        cls,
        next_step_id: str,
        title: str,
        message: str,
        severity: str | TroubleshootSeverity = TroubleshootSeverity.INFO,
        findings: list[str] | None = None,
        step_id: str = "",
        data: dict[str, Any] | None = None,
    ) -> StepResult:
        """Construct an informative checkpoint transition before advancing."""
        sev = (
            severity
            if isinstance(severity, TroubleshootSeverity)
            else TroubleshootSeverity.from_str(severity)
        )
        notice = {
            "title": title,
            "message": message,
            "severity": sev.value,
        }
        return cls(
            step_id=step_id,
            next_step_id=next_step_id,
            findings=findings or [],
            data=data or {},
            notice=notice,
        )

    @classmethod
    def resolution(
        cls,
        title: str,
        severity: str | TroubleshootSeverity = TroubleshootSeverity.INFO,
        description: str = "",
        actions: list[ResolutionAction] | None = None,
        step_id: str = "",
        findings: list[str] | None = None,
        data: dict[str, Any] | None = None,
    ) -> StepResult:
        """Construct a resolution terminal result."""
        sev = (
            severity
            if isinstance(severity, TroubleshootSeverity)
            else TroubleshootSeverity.from_str(severity)
        )
        return cls(
            step_id=step_id,
            is_resolution=True,
            resolution_title=title,
            resolution_severity=sev,
            resolution_description=description,
            resolution_actions=actions or [],
            findings=findings or [],
            data=data or {},
        )

    @classmethod
    def error(
        cls,
        message: str,
        fallback_next: str | None = None,
        step_id: str = "",
    ) -> StepResult:
        """Construct an error result with fallback next step."""
        return cls(
            step_id=step_id,
            next_step_id=fallback_next,
            error_message=message,
        )
