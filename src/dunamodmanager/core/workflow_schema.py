"""Troubleshooting schema shared by runtime and offline validation."""

from __future__ import annotations

import logging
import re
from enum import StrEnum
from pathlib import Path

logger = logging.getLogger(__name__)
SHARED_WORKFLOW_DIR = "_workflows"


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
