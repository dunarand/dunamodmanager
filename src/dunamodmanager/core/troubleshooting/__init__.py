"""Troubleshooting, crash analysis, and automated diagnostics subsystem."""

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
