"""Troubleshooting, crash analysis, and automated diagnostics subsystem with lazy exports."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.troubleshooting.bisector import (
        BisectorEngine,
        BisectorStage,
        BisectorStepInfo,
    )
    from dunamodmanager.core.troubleshooting.conflict import (
        ConflictHandoffPackage,
        build_conflict_handoff_package,
    )
    from dunamodmanager.core.troubleshooting.constants import (
        TAG_ALWAYS_INCLUDE,
        TAG_NEVER_INCLUDE,
        TAG_SAVE_PREREQ,
        TROUBLESHOOTING_INTERNAL_TAGS,
        TS_FILTER_EXCLUDED,
        TS_FILTER_MAPPING,
        TS_FILTER_PINNED,
        TS_FILTER_SAVE_PREREQ,
    )
    from dunamodmanager.core.troubleshooting.context import (
        LinuxEnvironmentService,
        ModQueryService,
        TroubleshootingContext,
    )
    from dunamodmanager.core.troubleshooting.engine import TroubleshootingEngine
    from dunamodmanager.core.troubleshooting.hooks import TroubleshootingHookLoader
    from dunamodmanager.core.troubleshooting.models import (
        ConditionPredicate,
        PreflightCheck,
        QuestionOption,
        ResolutionAction,
        ResolutionActionType,
        StepResult,
        TroubleshootConfig,
        TroubleshootNodeType,
        TroubleshootSeverity,
        TroubleshootStep,
    )
    from dunamodmanager.core.troubleshooting.session import (
        ModSnapshot,
        ModSnapshotEntry,
        RestoreResult,
        TroubleshootingSessionManager,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "BisectorEngine": ("dunamodmanager.core.troubleshooting.bisector", "BisectorEngine"),
    "BisectorStage": ("dunamodmanager.core.troubleshooting.bisector", "BisectorStage"),
    "BisectorStepInfo": ("dunamodmanager.core.troubleshooting.bisector", "BisectorStepInfo"),
    "ConflictHandoffPackage": (
        "dunamodmanager.core.troubleshooting.conflict",
        "ConflictHandoffPackage",
    ),
    "build_conflict_handoff_package": (
        "dunamodmanager.core.troubleshooting.conflict",
        "build_conflict_handoff_package",
    ),
    "TAG_ALWAYS_INCLUDE": ("dunamodmanager.core.troubleshooting.constants", "TAG_ALWAYS_INCLUDE"),
    "TAG_NEVER_INCLUDE": ("dunamodmanager.core.troubleshooting.constants", "TAG_NEVER_INCLUDE"),
    "TAG_SAVE_PREREQ": ("dunamodmanager.core.troubleshooting.constants", "TAG_SAVE_PREREQ"),
    "TROUBLESHOOTING_INTERNAL_TAGS": (
        "dunamodmanager.core.troubleshooting.constants",
        "TROUBLESHOOTING_INTERNAL_TAGS",
    ),
    "TS_FILTER_EXCLUDED": ("dunamodmanager.core.troubleshooting.constants", "TS_FILTER_EXCLUDED"),
    "TS_FILTER_MAPPING": ("dunamodmanager.core.troubleshooting.constants", "TS_FILTER_MAPPING"),
    "TS_FILTER_PINNED": ("dunamodmanager.core.troubleshooting.constants", "TS_FILTER_PINNED"),
    "TS_FILTER_SAVE_PREREQ": (
        "dunamodmanager.core.troubleshooting.constants",
        "TS_FILTER_SAVE_PREREQ",
    ),
    "LinuxEnvironmentService": (
        "dunamodmanager.core.troubleshooting.context",
        "LinuxEnvironmentService",
    ),
    "ModQueryService": ("dunamodmanager.core.troubleshooting.context", "ModQueryService"),
    "TroubleshootingContext": (
        "dunamodmanager.core.troubleshooting.context",
        "TroubleshootingContext",
    ),
    "TroubleshootingEngine": (
        "dunamodmanager.core.troubleshooting.engine",
        "TroubleshootingEngine",
    ),
    "TroubleshootingHookLoader": (
        "dunamodmanager.core.troubleshooting.hooks",
        "TroubleshootingHookLoader",
    ),
    "ConditionPredicate": ("dunamodmanager.core.troubleshooting.models", "ConditionPredicate"),
    "PreflightCheck": ("dunamodmanager.core.troubleshooting.models", "PreflightCheck"),
    "QuestionOption": ("dunamodmanager.core.troubleshooting.models", "QuestionOption"),
    "ResolutionAction": ("dunamodmanager.core.troubleshooting.models", "ResolutionAction"),
    "ResolutionActionType": (
        "dunamodmanager.core.troubleshooting.models",
        "ResolutionActionType",
    ),
    "StepResult": ("dunamodmanager.core.troubleshooting.models", "StepResult"),
    "TroubleshootConfig": ("dunamodmanager.core.troubleshooting.models", "TroubleshootConfig"),
    "TroubleshootNodeType": (
        "dunamodmanager.core.troubleshooting.models",
        "TroubleshootNodeType",
    ),
    "TroubleshootSeverity": (
        "dunamodmanager.core.troubleshooting.models",
        "TroubleshootSeverity",
    ),
    "TroubleshootStep": ("dunamodmanager.core.troubleshooting.models", "TroubleshootStep"),
    "ModSnapshot": ("dunamodmanager.core.troubleshooting.session", "ModSnapshot"),
    "ModSnapshotEntry": ("dunamodmanager.core.troubleshooting.session", "ModSnapshotEntry"),
    "RestoreResult": ("dunamodmanager.core.troubleshooting.session", "RestoreResult"),
    "TroubleshootingSessionManager": (
        "dunamodmanager.core.troubleshooting.session",
        "TroubleshootingSessionManager",
    ),
}

__all__ = [
    "BisectorEngine",
    "BisectorStage",
    "BisectorStepInfo",
    "ConflictHandoffPackage",
    "build_conflict_handoff_package",
    "ConditionPredicate",
    "LinuxEnvironmentService",
    "ModQueryService",
    "ModSnapshot",
    "ModSnapshotEntry",
    "PreflightCheck",
    "QuestionOption",
    "ResolutionAction",
    "ResolutionActionType",
    "RestoreResult",
    "StepResult",
    "TAG_ALWAYS_INCLUDE",
    "TAG_NEVER_INCLUDE",
    "TAG_SAVE_PREREQ",
    "TROUBLESHOOTING_INTERNAL_TAGS",
    "TS_FILTER_EXCLUDED",
    "TS_FILTER_MAPPING",
    "TS_FILTER_PINNED",
    "TS_FILTER_SAVE_PREREQ",
    "TroubleshootConfig",
    "TroubleshootNodeType",
    "TroubleshootSeverity",
    "TroubleshootStep",
    "TroubleshootingContext",
    "TroubleshootingEngine",
    "TroubleshootingHookLoader",
    "TroubleshootingSessionManager",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
