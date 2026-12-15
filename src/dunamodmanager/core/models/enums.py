"""Domain state and classification enumerations."""

from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any


class ModSourceType(StrEnum):
    """Canonical upstream or local origin for a mod."""

    NEXUS = "nexus"
    THUNDERSTORE = "thunderstore"
    GITHUB = "github"
    OFFSITE = "offsite"


class ModStatus(StrEnum):
    """Canonical mod lifecycle statuses."""

    ENABLED = "Enabled"
    DISABLED = "Disabled"
    STAGED = "Staged"
    DOWNLOADED = "Downloaded"
    ACTIVE_TOOL = "Active Tool"
    UNINSTALLED = "Uninstalled"
    INSTALLED = "Installed"
    NEEDS_REPAIR = "Needs Repair"
    CORRUPTED = "Corrupted"
    DELETED = "Deleted"


def format_aggregate_mod_status(files: Sequence[Mapping[str, Any]]) -> str:
    """Compute canonical aggregate status label for a mod group's local files."""
    active_tools = sum(1 for f in files if f.get("status") == ModStatus.ACTIVE_TOOL)
    if active_tools:
        return (
            f"{active_tools} {ModStatus.ACTIVE_TOOL}"
            if active_tools > 1
            else str(ModStatus.ACTIVE_TOOL)
        )
    enabled = sum(1 for f in files if f.get("status") == ModStatus.ENABLED)
    if enabled:
        return f"{enabled} {ModStatus.ENABLED}"
    disabled = sum(1 for f in files if f.get("status") in (ModStatus.DISABLED, ModStatus.STAGED))
    if disabled:
        return f"{disabled} {ModStatus.DISABLED}"
    return f"{len(files)} {ModStatus.DOWNLOADED}"


class DownloadStatus(StrEnum):
    """Canonical lifecycle statuses for download queue jobs."""

    QUEUED = "Queued"
    DOWNLOADING = "Downloading"
    PAUSED = "Paused"
    COMPLETED = "Completed"
    CANCELLED = "Cancelled"
    ERROR = "Error"


class ModTier(StrEnum):
    """Framework and mod dependency tiers."""

    ENGINE = "engine"
    UTILITY = "utility"
    STANDARD = "standard"
    OVERRIDE = "override"


class DeployOrderTier(StrEnum):
    """User-facing deploy order placement tiers."""

    HEAD = "HEAD"
    BODY = "BODY"
    TAIL = "TAIL"
    UNORDERED = "UNORDERED"


class ToolRunnerType(StrEnum):
    """Execution runner for modding tools."""

    PROTON = "proton"
    NATIVE = "native"
    CUSTOM = "custom"


class LaunchRunnerType(StrEnum):
    """Execution runner type for game launch targets."""

    STEAM = "steam"
    PROTON = "proton"
    NATIVE = "native"
    DIRECT = "direct"


class ToolDeploymentStrategy(StrEnum):
    """Deployment strategy for tool files."""

    ISOLATED = "isolated"
    GAME_DIRECTORY = "game_directory"


class ToolSourceType(StrEnum):
    """Source classification for modding tools."""

    MOD_BACKED = "mod_backed"
    STANDALONE = "standalone"


class OverrideStatus(StrEnum):
    """Evaluation status for a Proton DLL override requirement."""

    SATISFIED_PREFIX = "satisfied_prefix"
    SATISFIED_STEAM = "satisfied_steam"
    SATISFIED_BOTH = "satisfied_both"
    MISSING = "missing"
    IGNORED = "ignored"
    NOT_APPLICABLE = "not_applicable"


class ProtonPrefixState(StrEnum):
    """Initialization and lock state of a game's Proton prefix."""

    READY = "ready"
    UNINITIALIZED = "uninitialized"
    BUSY = "busy"
    NOT_APPLICABLE = "not_applicable"


def is_mod_dict_enabled(mod: dict[str, Any] | None) -> bool:
    """
    Determine whether a mod dictionary (from scanner, database, or UI) is enabled or active.
    Handles raw boolean flags, active_status enums, file list statuses,
    and formatted aggregate status strings (e.g. '1 Enabled').
    """
    if not mod:
        return False
    if "is_enabled" in mod and mod["is_enabled"] is not None:
        return bool(mod["is_enabled"])
    act_st = mod.get("active_status")
    if act_st is not None:
        act_lower = str(act_st).strip().lower()
        if act_lower in (ModStatus.ENABLED.value.lower(), ModStatus.ACTIVE_TOOL.value.lower()):
            return True
        if act_lower in (ModStatus.DISABLED.value.lower(), ModStatus.DOWNLOADED.value.lower()):
            return False
    if mod.get("files"):
        if any(f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL) for f in mod["files"]):
            return True
        if any(f.get("status") in (ModStatus.DISABLED, ModStatus.STAGED) for f in mod["files"]):
            return False
    st_raw = str(mod.get("status") or "").strip().lower()
    if (
        st_raw in (ModStatus.ENABLED.value.lower(), ModStatus.ACTIVE_TOOL.value.lower())
        or st_raw.endswith("enabled")
        or st_raw.endswith("active tool")
    ):
        return True
    return False


def get_mod_active_file_name(mod: dict[str, Any] | None) -> str:
    """
    Extract the active or enabled archive file name from a mod dictionary.
    Prefers explicit active_file_name, falls back to enabled file in files list,
    file_name, or the first available file.
    """
    if not mod:
        return ""
    fn = str(mod.get("active_file_name") or "")
    if fn:
        return fn
    files = mod.get("files") or []
    for f in files:
        if f.get("status") == ModStatus.ENABLED and f.get("file_name"):
            return str(f["file_name"])
    fn = str(mod.get("file_name") or "")
    if fn:
        return fn
    if files and files[0].get("file_name"):
        return str(files[0]["file_name"])
    return ""
