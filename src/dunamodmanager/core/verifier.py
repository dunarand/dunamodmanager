"""
Game Scan & Deployment Verification Engine.

Verifies whether deployed files in the game directory match their manifests
and can safely repair broken or missing files.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentManifestError,
    DeploymentRecord,
)
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    is_manager_metadata_path,
    is_same_device,
    safe_rmtree,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.manager import ModManager

logger = logging.getLogger(__name__)

MUTABLE_FILE_REGEX = re.compile(
    r"(?i)"
    r"(?:"
    r".*\.(?:json|ini|cfg|conf|config|toml|yaml|yml|log|tmp|temp|cache|bak|"
    r"old|dat|db|sqlite|sqlite3|session|save)$"
    r"|.*/(?:logs?|temp|tmp|cache|settings|configs?|preferences|saves?|"
    r"sessions)/.*"
    r"|.*(?:config|settings|preferences|options|history).*\.(?:txt|xml)$"
    r")"
)


def is_mutable_file(rel_path: str | Path) -> bool:
    """
    Returns True if the file path matches known mutable file patterns
    (configs, logs, caches, temp files) that frequently change at runtime.
    """
    path_str = Path(rel_path).as_posix()
    return bool(MUTABLE_FILE_REGEX.search(path_str))


SUPPORTED_MANIFEST_STRATEGIES: frozenset[str] = frozenset(
    {"copy", "hardlink", "symlink", "superseded"}
)
_REPAIRABLE_ISSUE_TYPES: frozenset[str] = frozenset(
    {
        "missing_file",
        "missing_symlink",
        "broken_symlink",
        "overwritten_symlink",
        "invalid_link",
        "checksum_mismatch",
    }
)


@dataclass
class ModVerificationIssue:
    """Represents a specific issue found during mod verification."""

    mod_uid: str
    title: str
    file_name: str
    issue_type: str  # 'missing_symlink', 'broken_symlink', etc.
    detail: str
    rel_path: str = ""
    target_root: str = "game_root"
    observed_state: str | None = None


@dataclass
class GameScanReport:
    """Summary of a game directory deployment verification scan."""

    game_name: str
    total_enabled: int = 0
    healthy_count: int = 0
    issues_by_mod: dict[str, list[ModVerificationIssue]] = field(default_factory=dict)
    ignored_mod_uids: set[str] = field(default_factory=set)
    mod_titles: dict[str, str] = field(default_factory=dict)
    mod_files: dict[str, str] = field(default_factory=dict)
    mod_uids: dict[str, str] = field(default_factory=dict)
    skipped_mod_uids: set[str] = field(default_factory=set)
    skipped_count: int = 0
    degraded_keys: set[str] = field(default_factory=set)
    profile_id: str | None = None

    @property
    def has_issues(self) -> bool:
        return len(self.issues_by_mod) > 0

    @property
    def mods_needing_repair_count(self) -> int:
        return len(self.issues_by_mod)

    @property
    def is_cleanly_verified(self) -> bool:
        return not self.has_issues and self.skipped_count == 0 and not self.degraded_keys

    def get_report_target(self, key: str) -> tuple[str, str]:
        """Return (mod_uid, file_name) for a report key."""
        return (self.mod_uids.get(key, key), self.mod_files.get(key, ""))


def _verify_symlink_integrity(
    dest_path: Path,
    src_path: Path,
    rel_path: str,
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    expected_sha: str | None = None,
    staging_root: Path | None = None,
) -> ModVerificationIssue | None:
    if not dest_path.exists(follow_symlinks=False):
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_symlink",
            detail=f"Symlink missing at {rel_path}",
            rel_path=str(rel_path),
            observed_state="missing",
        )
    if not dest_path.is_symlink():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="broken_symlink",
            detail=f"Expected symlink at {rel_path}, found file.",
            rel_path=str(rel_path),
            observed_state="non_symlink",
        )
    try:
        resolved = dest_path.resolve(strict=True)
        if not resolved.exists():
            return ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="broken_symlink",
                detail=f"Dangling symlink at {rel_path} -> {resolved}",
                rel_path=str(rel_path),
                observed_state=f"dangling:{resolved}",
            )
        valid_staging_roots: set[Path] = set()
        if staging_root is not None:
            valid_staging_roots.add(staging_root.resolve())
        else:
            from dunamodmanager.core.config import config
            from dunamodmanager.core.staging import _get_staging_roots_to_check

            canonical = config.get_game_staging_dir(game_name, create=False)
            valid_staging_roots.add(canonical.resolve())
            base_root = config.staging_root.resolve()
            for root in _get_staging_roots_to_check(game_name, canonical):
                alias = root.resolve()
                if alias.is_relative_to(base_root) and alias != base_root:
                    valid_staging_roots.add(alias)

        if not any(resolved.is_relative_to(root) for root in valid_staging_roots):
            return ModVerificationIssue(
                mod_uid,
                title,
                file_name,
                "overwritten_symlink",
                f"Symlink at {rel_path} points outside staging: {resolved}",
                str(rel_path),
                observed_state=f"symlink:{resolved}",
            )
        expected_resolved = src_path.resolve(strict=False)
        if resolved != expected_resolved:
            # Target ownership must match regardless of content mutability or source presence.
            return ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="overwritten_symlink",
                detail=f"Symlink at {rel_path} points to: {resolved}",
                rel_path=str(rel_path),
                observed_state=f"symlink:{resolved}",
            )
    except Exception as e:
        logger.debug("Could not resolve symlink at '%s': %s", rel_path, e)
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="broken_symlink",
            detail=f"Could not resolve symlink at {rel_path}: {e}",
            rel_path=str(rel_path),
            observed_state="broken",
        )
    return None


def _verify_copy_integrity(
    dest_path: Path,
    rel_path: str,
    mod_uid: str,
    title: str,
    file_name: str,
    expected_sha: str | None = None,
    src_path: Path | None = None,
) -> ModVerificationIssue | None:
    try:
        dest_st = os.lstat(dest_path)
    except FileNotFoundError:
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Copied file missing at {rel_path}",
            rel_path=str(rel_path),
            observed_state="missing",
        )
    except OSError as e:
        logger.debug("Cannot inspect copied file '%s': %s", rel_path, e)
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="stat_error",
            detail=f"Cannot inspect copied file at {rel_path}: {e}",
            rel_path=str(rel_path),
            observed_state="unreadable",
        )
    if stat.S_ISLNK(dest_st.st_mode):
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="invalid_file_type",
            detail=f"Expected independent copy at {rel_path}, found symbolic link",
            rel_path=str(rel_path),
            observed_state="symlink",
        )
    if not stat.S_ISREG(dest_st.st_mode):
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="invalid_file_type",
            detail=f"Expected independent regular file at {rel_path}",
            rel_path=str(rel_path),
            observed_state="non_regular",
        )
    if src_path is not None:
        try:
            src_st = os.lstat(src_path)
            if (dest_st.st_dev, dest_st.st_ino) == (src_st.st_dev, src_st.st_ino):
                return ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="invalid_file_type",
                    detail=f"Expected independent copy at {rel_path}, found link to staged file",
                    rel_path=str(rel_path),
                    observed_state="shared_inode",
                )
        except OSError as e:
            logger.debug("Could not stat staged copy source '%s': %s", src_path, e)
    if expected_sha and not is_mutable_file(rel_path):
        try:
            curr_sha = compute_file_sha256(dest_path)
            if curr_sha != expected_sha:
                return ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="checksum_mismatch",
                    detail=f"Checksum mismatch for {rel_path}",
                    rel_path=str(rel_path),
                    observed_state=f"sha256:{curr_sha}",
                )
        except Exception as e:
            logger.debug("Checksum computation error for '%s': %s", rel_path, e)
            return ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="checksum_error",
                detail=f"Checksum error for {rel_path}: {e}",
                rel_path=str(rel_path),
                observed_state="unreadable",
            )
    return None


def _verify_hardlink_integrity(
    dest_path: Path,
    src_path: Path,
    rel_path: str,
    mod_uid: str,
    title: str,
    file_name: str,
    expected_sha: str | None = None,
) -> ModVerificationIssue | None:
    """Verifies that a deployed hardlink exists and shares the same inode as the staged file."""
    try:
        dest_stat = os.lstat(dest_path)
    except FileNotFoundError:
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Hardlinked file missing at {rel_path}",
            rel_path=str(rel_path),
            observed_state="missing",
        )
    except OSError as e:
        logger.debug("Failed checking hardlink stat for '%s': %s", dest_path, e)
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="stat_error",
            detail=f"Cannot inspect hardlink at {rel_path}: {e}",
            rel_path=str(rel_path),
            observed_state="unreadable",
        )
    if stat.S_ISLNK(dest_stat.st_mode):
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="invalid_link",
            detail=f"Expected hardlink at {rel_path}, found symbolic link instead",
            rel_path=str(rel_path),
            observed_state="symlink",
        )
    if not stat.S_ISREG(dest_stat.st_mode):
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="invalid_file_type",
            detail=f"Expected regular hardlinked file at {rel_path}",
            rel_path=str(rel_path),
            observed_state="non_regular",
        )
    if not src_path.exists():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Source staging file missing at {rel_path}",
            rel_path=str(rel_path),
            observed_state="missing_source",
        )

    try:
        src_stat = src_path.stat()
        if dest_stat.st_ino != src_stat.st_ino or dest_stat.st_dev != src_stat.st_dev:
            is_identical = False
            act_hash: str | None = None
            if dest_stat.st_size == src_stat.st_size:
                exp_hash = expected_sha or (
                    compute_file_sha256(src_path) if src_path.is_file() else None
                )
                act_hash = compute_file_sha256(dest_path) if dest_path.is_file() else None
                is_identical = bool(exp_hash and act_hash and exp_hash == act_hash)

            if not is_identical:
                return ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="invalid_link",
                    detail=f"Hardlink at {rel_path} does not point to staged inode",
                    rel_path=str(rel_path),
                    observed_state=f"sha256:{act_hash}" if act_hash else "wrong_inode",
                )
    except OSError as e:
        logger.debug("Failed checking hardlink stat for '%s': %s", dest_path, e)
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="stat_error",
            detail=f"Cannot inspect hardlink at {rel_path}: {e}",
            rel_path=str(rel_path),
            observed_state="unreadable",
        )

    return None


def _verify_from_staging_scan(
    plugin: Any,
    deployment_root: Path,
    staging_dir: Path,
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    order_index: int | None = None,
    tier: str | None = None,
    conflict_service: Any | None = None,
    game_domain: str | None = None,
    profile_id: str | None = None,
) -> list[ModVerificationIssue]:
    from dunamodmanager.core.plugins.strategies import (
        CopyStrategy,
        HardlinkStrategy,
        IgnoreStrategy,
        SymlinkStrategy,
    )
    from dunamodmanager.core.staging import get_deployed_rel_path, get_sequential_stem_indices

    staged_files = [
        p
        for p in staging_dir.rglob("*")
        if p.is_file() and not is_manager_metadata_path(p.relative_to(staging_dir))
    ]
    if not staged_files:
        return [
            ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="empty_staging",
                detail="Staging directory contains no deployable files.",
            )
        ]

    target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    if plugin and hasattr(plugin, "resolve_target_roots"):
        try:
            roots = plugin.resolve_target_roots(deployment_root=deployment_root)
            if isinstance(roots, dict):
                target_roots.update(roots)
        except Exception as e:
            logger.debug("Failed resolving target roots in _verify_from_staging_scan: %s", e)

    runtime_targets = (
        plugin.get_runtime_target_ids(deployment_root) if isinstance(plugin, BaseGamePlugin) else {}
    )
    deploy_order = getattr(plugin, "deploy_order", None)
    sequential_stem_indices = (
        get_sequential_stem_indices(staging_dir, plugin, order_index)
        if (
            order_index is not None
            and deploy_order is not None
            and getattr(deploy_order, "enabled", False)
            and not getattr(deploy_order, "uses_prefix_rename", False)
            and getattr(deploy_order, "is_sequential_strategy", False)
        )
        else {}
    )
    can_hardlink_cache: dict[str, bool] = {}

    def can_hardlink_to(target_dir: Path) -> bool:
        key = str(target_dir)
        if key not in can_hardlink_cache:
            can_hardlink_cache[key] = is_same_device(staging_dir, target_dir)
        return can_hardlink_cache[key]

    issues: list[ModVerificationIssue] = []
    for s_file in staged_files:
        rel = s_file.relative_to(staging_dir)
        rule = (
            plugin.get_deployment_rule(rel)
            if (plugin and hasattr(plugin, "get_deployment_rule"))
            else None
        )
        target_root_id = (
            rule.target_root
            if rule and isinstance(getattr(rule, "target_root", None), str)
            else "game_root"
        )
        target_root_id = runtime_targets.get(target_root_id, target_root_id)
        if target_root_id not in target_roots:
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="unresolved_target_root",
                    detail=f"Cannot resolve deployment target '{target_root_id}' for {rel}",
                    rel_path=str(rel),
                    target_root=target_root_id,
                )
            )
            continue
        eff_target_dir = target_roots[target_root_id]

        strategy = plugin.get_deployment_strategy(rel, can_hardlink=can_hardlink_to(eff_target_dir))
        if isinstance(strategy, IgnoreStrategy):
            continue

        dest_rel = get_deployed_rel_path(rel, plugin, order_index, tier, sequential_stem_indices)

        target = eff_target_dir / dest_rel
        issue: ModVerificationIssue | None = None
        if isinstance(strategy, SymlinkStrategy):
            issue = _verify_symlink_integrity(
                target,
                s_file,
                str(dest_rel),
                game_name,
                mod_uid,
                title,
                file_name,
            )
        elif isinstance(strategy, CopyStrategy):
            expected_sha: str | None = None
            if not is_mutable_file(rel):
                try:
                    expected_sha = compute_file_sha256(s_file)
                except OSError as e:
                    logger.debug("Could not hash staged source '%s': %s", s_file, e)
                    issues.append(
                        ModVerificationIssue(
                            mod_uid=mod_uid,
                            title=title,
                            file_name=file_name,
                            issue_type="checksum_error",
                            detail=f"Cannot read staged file for {rel}: {e}",
                            rel_path=str(dest_rel),
                            target_root=target_root_id,
                            observed_state="unreadable_source",
                        )
                    )
                    continue
            issue = _verify_copy_integrity(
                target,
                str(dest_rel),
                mod_uid,
                title,
                file_name,
                expected_sha=expected_sha,
                src_path=s_file,
            )
        elif isinstance(strategy, HardlinkStrategy):
            issue = _verify_hardlink_integrity(
                target, s_file, str(dest_rel), mod_uid, title, file_name
            )

        if issue:
            issue.target_root = target_root_id
            if conflict_service and game_domain and profile_id:
                if conflict_service.is_path_superseded(
                    game_domain=game_domain,
                    profile_id=profile_id,
                    mod_uid=mod_uid,
                    rel_path=str(rel),
                    actual_deployed_path=target,
                    source_folder=staging_dir.name,
                ):
                    logger.debug(
                        "Skipping staging issue for %s: superseded by active dominant mod",
                        rel,
                    )
                    continue
            issues.append(issue)
    return issues


def _verify_from_manifest(
    manifest: DeploymentManifest,
    deployment_root: Path,
    staging_dir: Path,
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    conflict_service: Any | None = None,
    game_domain: str | None = None,
    profile_id: str | None = None,
    plugin: Any | None = None,
) -> list[ModVerificationIssue]:
    issues: list[ModVerificationIssue] = []
    manifest_updated = False

    if plugin is None and (game_name or game_domain):
        try:
            from dunamodmanager.core.plugins.registry import plugin_registry

            plugin = plugin_registry.find_plugin(game_domain or game_name)
        except Exception as err:
            logger.debug("Plugin lookup failed in _verify_from_manifest: %s", err)
            plugin = None

    resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    if plugin is not None and hasattr(plugin, "resolve_target_roots"):
        try:
            roots = plugin.resolve_target_roots(deployment_root=deployment_root)
            if isinstance(roots, dict):
                resolved_target_roots.update(roots)
        except Exception as e:
            logger.debug("Failed resolving target roots in verifier: %s", e)

    mismatch = manifest.deployment_root_mismatch(deployment_root)
    if mismatch is not None:
        recorded_root, current_root = mismatch
        return [
            ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="deployment_root_mismatch",
                detail=(
                    f"Mod was deployed to '{recorded_root}', "
                    f"but active deployment root is '{current_root}'"
                ),
            )
        ]

    from dunamodmanager.core.plugins.strategies import (
        CopyStrategy,
        HardlinkStrategy,
        IgnoreStrategy,
        SymlinkStrategy,
    )

    runtime_targets = (
        plugin.get_runtime_target_ids(deployment_root) if isinstance(plugin, BaseGamePlugin) else {}
    )
    can_hardlink_cache: dict[str, bool] = {}

    def _can_hardlink_to(target_dir: Path) -> bool:
        key = str(target_dir)
        if key not in can_hardlink_cache:
            can_hardlink_cache[key] = is_same_device(staging_dir, target_dir)
        return can_hardlink_cache[key]

    def _strategy_name(strategy_obj: Any) -> str:
        if isinstance(strategy_obj, IgnoreStrategy):
            return "ignore"
        if isinstance(strategy_obj, CopyStrategy):
            return "copy"
        if isinstance(strategy_obj, HardlinkStrategy):
            return "hardlink"
        if isinstance(strategy_obj, SymlinkStrategy):
            return "symlink"
        return "symlink"

    for record in manifest.deployed_files:
        target_root_id = getattr(record, "target_root", None) or "game_root"
        if record.strategy not in SUPPORTED_MANIFEST_STRATEGIES:
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="unsupported_strategy",
                    detail=(
                        f"Unsupported deployment strategy '{record.strategy}' for {record.rel_path}"
                    ),
                    rel_path=record.rel_path,
                    target_root=target_root_id,
                )
            )
            continue
        if target_root_id not in resolved_target_roots:
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="unresolved_target_root",
                    detail=(
                        f"Cannot resolve deployment target '{target_root_id}' for {record.rel_path}"
                    ),
                    rel_path=record.rel_path,
                    target_root=target_root_id,
                )
            )
            continue
        target_root_dir = resolved_target_roots[target_root_id]
        if (
            record.physical_root
            and Path(record.physical_root).resolve() != target_root_dir.resolve()
        ):
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="deployment_root_mismatch",
                    detail=(
                        f"Target '{target_root_id}' for {record.rel_path} was deployed to "
                        f"'{record.physical_root}' but now resolves to '{target_root_dir}'"
                    ),
                    rel_path=record.rel_path,
                    target_root=target_root_id,
                )
            )
            continue
        dest_path = target_root_dir / record.rel_path
        src_path = staging_dir / (record.source_rel_path or record.rel_path)

        if isinstance(plugin, BaseGamePlugin) and record.strategy != "superseded":
            src_rel = Path(record.source_rel_path or record.rel_path)
            rule = plugin.get_deployment_rule(src_rel)
            expected_target = (
                rule.target_root
                if rule and isinstance(getattr(rule, "target_root", None), str)
                else "game_root"
            )
            expected_target = runtime_targets.get(expected_target, expected_target)
            expected_target_dir = resolved_target_roots.get(expected_target, target_root_dir)
            expected_strategy = _strategy_name(
                plugin.get_deployment_strategy(
                    src_rel, can_hardlink=_can_hardlink_to(expected_target_dir)
                )
            )
            if expected_strategy == "ignore":
                issues.append(
                    ModVerificationIssue(
                        mod_uid=mod_uid,
                        title=title,
                        file_name=file_name,
                        issue_type="rule_drift",
                        detail=f"{record.rel_path} is now ignored by current deployment rules",
                        rel_path=record.rel_path,
                        target_root=target_root_id,
                    )
                )
            elif expected_target != target_root_id:
                issues.append(
                    ModVerificationIssue(
                        mod_uid=mod_uid,
                        title=title,
                        file_name=file_name,
                        issue_type="rule_drift",
                        detail=(
                            f"{record.rel_path} target root changed from "
                            f"'{target_root_id}' to '{expected_target}'"
                        ),
                        rel_path=record.rel_path,
                        target_root=target_root_id,
                    )
                )
            elif expected_strategy != record.strategy:
                issues.append(
                    ModVerificationIssue(
                        mod_uid=mod_uid,
                        title=title,
                        file_name=file_name,
                        issue_type="rule_drift",
                        detail=(
                            f"{record.rel_path} strategy changed from "
                            f"'{record.strategy}' to '{expected_strategy}'"
                        ),
                        rel_path=record.rel_path,
                        target_root=target_root_id,
                    )
                )

        if record.strategy == "superseded":
            # For superseded files, verify that an active dominant mod actually covers this path.
            if conflict_service and game_domain and profile_id:
                if conflict_service.is_path_superseded(
                    game_domain=game_domain,
                    profile_id=profile_id,
                    mod_uid=mod_uid,
                    rel_path=record.rel_path,
                    actual_deployed_path=dest_path,
                    source_folder=staging_dir.name,
                ):
                    continue
            # If not covered by an active dominant mod (e.g. dominant mod disabled or removed),
            # flag as a missing/overwritten file so repair can restore it.
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="missing_file",
                    detail=(
                        f"Superseded file no longer provided by dominant mod at {record.rel_path}"
                    ),
                    rel_path=record.rel_path,
                    target_root=target_root_id,
                )
            )
            continue

        issue: ModVerificationIssue | None = None
        if record.strategy == "symlink":
            issue = _verify_symlink_integrity(
                dest_path,
                src_path,
                record.rel_path,
                game_name,
                mod_uid,
                title,
                file_name,
                expected_sha=record.sha256,
            )
        elif record.strategy == "copy":
            issue = _verify_copy_integrity(
                dest_path,
                record.rel_path,
                mod_uid,
                title,
                file_name,
                expected_sha=record.sha256,
                src_path=src_path,
            )
        elif record.strategy == "hardlink":
            issue = _verify_hardlink_integrity(
                dest_path,
                src_path,
                record.rel_path,
                mod_uid,
                title,
                file_name,
                expected_sha=record.sha256,
            )

        if issue:
            issue.target_root = target_root_id
            if conflict_service and game_domain and profile_id:
                dom_winner: str | None = None
                try:
                    if hasattr(conflict_service, "get_path_superseded_by"):
                        dom_winner = conflict_service.get_path_superseded_by(
                            game_domain=game_domain,
                            profile_id=profile_id,
                            mod_uid=mod_uid,
                            rel_path=record.rel_path,
                            actual_deployed_path=dest_path,
                            source_folder=staging_dir.name,
                        )
                    elif conflict_service.is_path_superseded(
                        game_domain=game_domain,
                        profile_id=profile_id,
                        mod_uid=mod_uid,
                        rel_path=record.rel_path,
                        actual_deployed_path=dest_path,
                        source_folder=staging_dir.name,
                    ):
                        dom_winner = ""
                except Exception as err:
                    logger.warning(
                        "Conflict lookup failed while verifying %s for %s: %s",
                        record.rel_path,
                        mod_uid,
                        err,
                    )
                    dom_winner = None

                if dom_winner is not None:
                    logger.debug(
                        "Skipping manifest issue for %s: superseded by active dominant mod %s",
                        record.rel_path,
                        dom_winner or "dominant",
                    )
                    # Self-heal manifest record so subsequent scans are instant O(1)
                    record.strategy = "superseded"
                    record.overridden_by = dom_winner or None
                    manifest_updated = True
                    continue
            issues.append(issue)

    # Reconcile deployable staged files against manifest records to detect incomplete manifests.
    covered_sources = {
        Path(record.source_rel_path or record.rel_path).as_posix().casefold()
        for record in manifest.deployed_files
    }
    if staging_dir.is_dir():
        for s_file in staging_dir.rglob("*"):
            if not s_file.is_file():
                continue
            rel = s_file.relative_to(staging_dir)
            if is_manager_metadata_path(rel):
                continue
            rel_posix = rel.as_posix()
            if rel_posix.casefold() in covered_sources:
                continue
            target_root_id = "game_root"
            if plugin is not None and hasattr(plugin, "get_deployment_rule"):
                rule = plugin.get_deployment_rule(rel)
                if rule and isinstance(getattr(rule, "target_root", None), str):
                    target_root_id = runtime_targets.get(rule.target_root, rule.target_root)
            eff_target_dir = resolved_target_roots.get(target_root_id, deployment_root.resolve())
            if plugin is not None and hasattr(plugin, "get_deployment_strategy"):
                strategy = plugin.get_deployment_strategy(
                    rel, can_hardlink=_can_hardlink_to(eff_target_dir)
                )
                if isinstance(strategy, IgnoreStrategy):
                    continue
            else:
                strategy = None
            issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="manifest_incomplete",
                    detail=f"Staged file {rel_posix} is missing from deployment manifest",
                    rel_path=rel_posix,
                    target_root=target_root_id,
                )
            )
            dest_path = eff_target_dir / rel
            if isinstance(strategy, CopyStrategy):
                exp_sha: str | None = None
                if not is_mutable_file(rel):
                    try:
                        exp_sha = compute_file_sha256(s_file)
                    except OSError as e:
                        logger.debug("Could not hash uncovered staged source '%s': %s", s_file, e)
                extra_issue = _verify_copy_integrity(
                    dest_path,
                    rel_posix,
                    mod_uid,
                    title,
                    file_name,
                    expected_sha=exp_sha,
                    src_path=s_file,
                )
                if extra_issue:
                    extra_issue.target_root = target_root_id
                    issues.append(extra_issue)

    if manifest_updated:
        manifest_path = staging_dir / ".dmm_manifest.json"
        try:
            manifest.save(manifest_path)
            if conflict_service and hasattr(conflict_service, "cache_manifest"):
                conflict_service.cache_manifest(manifest_path, manifest)
        except Exception as e:
            logger.debug("Failed saving self-healed manifest at %s: %s", manifest_path, e)

    return issues


def verify_mod_integrity(
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    db: DatabaseManager | None = None,
    conflict_service: Any | None = None,
    profile_id: str | None = None,
) -> list[ModVerificationIssue]:
    """
    Verifies that all files of an Enabled mod are properly deployed.

    Returns a list of detected issues (empty list if healthy).
    """
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db import DatabaseManager

    with ExitStack() as resources:
        db_inst = db or getattr(conflict_service, "db", None)
        if db_inst is None:
            db_inst = resources.enter_context(closing(DatabaseManager(config.db_path)))
        resources.enter_context(hold_deployment_lock(game_name, db=db_inst))
        if conflict_service is None:
            conflict_service = resources.enter_context(closing(ConflictService(db_inst)))
        return _verify_mod_locked(
            game_name, mod_uid, title, file_name, db_inst, conflict_service, profile_id
        )


def _verify_mod_locked(
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    db_inst: DatabaseManager,
    conflict_service: Any | None,
    profile_id: str | None,
    *,
    degraded_out: list[str] | None = None,
) -> list[ModVerificationIssue]:
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.staging import get_mod_staging_dir

    plugin = plugin_registry.get_plugin(game_name)
    deployment_root = plugin.deployment_root

    if not deployment_root or not deployment_root.exists():
        return [
            ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="missing_deployment_root",
                detail=f"Deployment root not configured or does not exist for {game_name}.",
            )
        ]

    staging_dir = get_mod_staging_dir(game_name, mod_uid, title, file_name=file_name)
    if not staging_dir.exists():
        return [
            ModVerificationIssue(
                mod_uid=mod_uid,
                title=title,
                file_name=file_name,
                issue_type="missing_staging",
                detail=f"Staging directory missing: {staging_dir}",
            )
        ]

    game_domain = get_game_domain(game_name)
    prof_id = profile_id
    if prof_id is None:
        try:
            active_prof = db_inst.profiles.get_active_profile(game_domain)
            prof_id = str(active_prof["profile_id"]) if active_prof else "default"
        except Exception as e:
            logger.debug("Failed querying active profile for verification: %s", e)
            prof_id = "default"

    manifest_path = staging_dir / ".dmm_manifest.json"
    manifest: DeploymentManifest | None = None
    manifest_issues: list[ModVerificationIssue] = []
    if os.path.lexists(manifest_path):
        try:
            manifest = DeploymentManifest.load_strict(manifest_path)
        except DeploymentManifestError as e:
            logger.warning("Could not load manifest for mod %s (%s): %s", mod_uid, title, e)
            manifest_issues.append(
                ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="manifest_unreadable",
                    detail=f"Deployment manifest could not be read: {e}",
                )
            )
            if degraded_out is not None:
                degraded_out.append("manifest_unreadable")
    elif degraded_out is not None:
        degraded_out.append("manifest_missing")

    if not manifest or not manifest.deployed_files:
        order_idx = None
        tier = None
        if (
            getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and (
                getattr(plugin.deploy_order, "uses_prefix_rename", False)
                or getattr(plugin.deploy_order, "is_sequential_strategy", False)
            )
        ):
            try:
                if hasattr(db_inst.deploy_order, "get_mod_tier_info"):
                    tier_info = db_inst.deploy_order.get_mod_tier_info(
                        game_domain, prof_id, str(mod_uid)
                    )
                    if isinstance(tier_info, (dict, Mapping, sqlite3.Row)):
                        order_idx = (
                            int(tier_info["order_index"])
                            if tier_info["order_index"] is not None
                            else None
                        )
                        tier = str(tier_info.get("tier", ""))
                    elif tier_info is None:
                        order_idx = None
                    elif hasattr(db_inst.deploy_order, "get_mod_order_index"):
                        idx_val = db_inst.deploy_order.get_mod_order_index(
                            game_domain, prof_id, str(mod_uid)
                        )
                        order_idx = int(idx_val) if idx_val is not None else None
                else:
                    order_idx = db_inst.deploy_order.get_mod_order_index(
                        game_domain, prof_id, str(mod_uid)
                    )
            except Exception as e:
                logger.debug("Failed querying order_index/tier for fallback verification: %s", e)

        scan_issues = _verify_from_staging_scan(
            plugin,
            deployment_root,
            staging_dir,
            game_name,
            mod_uid,
            title,
            file_name,
            order_index=order_idx,
            tier=tier,
            conflict_service=conflict_service,
            game_domain=game_domain,
            profile_id=prof_id,
        )
        return [*manifest_issues, *scan_issues]

    return _verify_from_manifest(
        manifest,
        deployment_root,
        staging_dir,
        game_name,
        mod_uid,
        title,
        file_name,
        conflict_service=conflict_service,
        game_domain=game_domain,
        profile_id=prof_id,
        plugin=plugin,
    )


def verify_game_deployment(
    game_name: str,
    skip_ignored: bool = True,
    progress_callback: Callable[[int, int, str], None] | None = None,
    cancel_token: threading.Event | None = None,
    *,
    manager: ModManager | None = None,
) -> GameScanReport:
    """
    Scans all Enabled mods and verifies deployment integrity.
    """
    with ExitStack() as resources:
        if manager is None:
            from dunamodmanager.core.manager import ModManager

            manager = ModManager()
            close = getattr(manager, "close", None)
            if callable(close):
                resources.callback(close)
            else:
                resources.callback(manager.db.close)
                resources.callback(manager.thunderstore_service.close)
                resources.callback(manager.conflict_service.close)
                resources.callback(manager.launcher_service.close)
                resources.callback(manager.tool_runner_service.close)

        resources.enter_context(hold_deployment_lock(game_name, manager=manager, db=manager.db))
        manager.deploy_order_service.recover_game_interrupted_relinks(game_name)
        return _verify_game_locked(
            manager, game_name, skip_ignored, progress_callback, cancel_token
        )


def _load_persisted_enabled_obligations(db: Any, game_domain: str) -> list[dict[str, Any]] | None:
    """Load persisted Enabled mod/component rows from SQLite without mutating status.

    Returns None when db does not expose a real SQLite connection (e.g. unit-test doubles).
    """
    if not hasattr(db, "get_connection"):
        return None
    try:
        with db.get_connection() as conn:
            if not isinstance(conn, sqlite3.Connection):
                return None
            rows = conn.execute(
                """
                SELECT
                    lf.mod_uid,
                    lf.file_name,
                    lf.status,
                    COALESCE(
                        NULLIF(muo.title, ''),
                        NULLIF(mm.name, ''),
                        lf.file_name,
                        lf.mod_uid
                    ) AS title
                FROM local_files lf
                LEFT JOIN mod_metadata mm
                    ON mm.game_id = lf.game_id AND mm.mod_uid = lf.mod_uid
                LEFT JOIN mod_user_options muo
                    ON muo.game_id = lf.game_id
                   AND muo.mod_uid = lf.mod_uid
                   AND muo.active_file_name = lf.file_name
                WHERE lf.game_id = ? AND lf.status IN (?, ?)
                ORDER BY lf.mod_uid, lf.file_name
                """,
                (game_domain, str(ModStatus.ENABLED), str(ModStatus.NEEDS_REPAIR)),
            ).fetchall()
    except Exception as exc:
        logger.debug("Could not query persisted enabled obligations for %s: %s", game_domain, exc)
        return None
    return [
        {
            "mod_uid": str(row["mod_uid"]),
            "title": str(row["title"] or row["file_name"] or row["mod_uid"]),
            "active_file_name": str(row["file_name"] or ""),
            "active_status": str(row["status"] or ModStatus.ENABLED),
            "files": [
                {
                    "file_name": str(row["file_name"] or ""),
                    "status": str(row["status"] or ModStatus.ENABLED),
                }
            ],
        }
        for row in rows
    ]


def _make_component_report_key(
    mod_uid: str,
    title: str,
    file_name: str,
    entries: list[dict[str, Any]],
    existing_titles: Mapping[str, str],
) -> str:
    """Build a unique report key for a mod or multi-component archive."""
    group_id = f"{mod_uid}_{title}"
    has_multiple = bool(
        file_name
        and (
            mod_uid in existing_titles
            or any(
                str(entry.get("mod_uid")) == mod_uid and entry.get("active_file_name") != file_name
                for entry in entries
            )
        )
    )
    if has_multiple:
        return f"{group_id}_{file_name}"
    if mod_uid in existing_titles and existing_titles[mod_uid] != title:
        return group_id
    return mod_uid


def _verify_game_locked(
    manager: ModManager,
    game_name: str,
    skip_ignored: bool,
    progress_callback: Callable[[int, int, str], None] | None,
    cancel_token: threading.Event | None,
) -> GameScanReport:
    from dunamodmanager.core.parser import get_game_domain

    game_domain = get_game_domain(game_name)
    ignored_mod_uids = manager.db.get_ignored_repairs(game_domain)
    ignored_repairs_map = manager.db.get_ignored_repairs_map(game_domain)
    if not isinstance(ignored_repairs_map, dict):
        ignored_repairs_map = {}

    active_profile_id: str | None = None
    try:
        active_prof = manager.db.profiles.get_active_profile(game_domain)
        if isinstance(active_prof, (dict, Mapping, sqlite3.Row)):
            prof_val = active_prof["profile_id"] if "profile_id" in active_prof.keys() else None
            if prof_val:
                active_profile_id = str(prof_val)
    except Exception as exc:
        logger.debug("Could not query active profile for %s scan report: %s", game_domain, exc)

    report = GameScanReport(
        game_name=game_name,
        ignored_mod_uids=ignored_mod_uids,
        profile_id=active_profile_id,
    )

    # Start from persisted SQLite deployment obligations so missing archives/staging
    # are always examined and verification never downgrades recorded intent.
    persisted_enabled = _load_persisted_enabled_obligations(manager.db, game_domain)
    enabled_mods: list[dict[str, Any]] = []
    if persisted_enabled is not None:
        enabled_mods = persisted_enabled
    else:
        local_mods = manager.get_local_mods(game_name)
        for mod in local_mods:
            files = mod.get("files", [])
            if files:
                found_any = False
                for f in files:
                    if f.get("status") == ModStatus.ENABLED:
                        fn = f.get("file_name", "")
                        pkg_mod = dict(mod)
                        pkg_mod["active_file_name"] = fn
                        enabled_mods.append(pkg_mod)
                        found_any = True
                if not found_any and mod.get("active_status") == ModStatus.ENABLED:
                    enabled_mods.append(mod)
            else:
                if mod.get("active_status") == ModStatus.ENABLED:
                    enabled_mods.append(mod)

    total_enabled = len(enabled_mods)
    logger.info(f"Scanning deployment integrity for {game_name} ({total_enabled} enabled mods)...")
    if progress_callback:
        try:
            progress_callback(0, total_enabled, f"Verifying {total_enabled} mods...")
        except Exception as pe:
            logger.debug("Progress callback error: %s", pe)

    checked_count = 0
    for mod in enabled_mods:
        if cancel_token and cancel_token.is_set():
            logger.info("verify_game_deployment cancelled by user")
            break

        checked_count += 1
        file_name = mod.get("active_file_name", "")
        mod_uid = str(mod.get("mod_uid", ""))
        title = mod.get("title", "Unknown")
        group_id = f"{mod_uid}_{title}"
        comp_ignore_key = f"{mod_uid}::{file_name}" if file_name else mod_uid

        if progress_callback:
            try:
                progress_callback(checked_count, total_enabled, title)
            except Exception as pe:
                logger.debug("Progress callback error: %s", pe)

        key = _make_component_report_key(mod_uid, title, file_name, enabled_mods, report.mod_titles)

        report.total_enabled += 1
        report.mod_titles[key] = title
        report.mod_files[key] = file_name
        report.mod_uids[key] = mod_uid

        ignored_paths = (
            set(ignored_repairs_map.get(comp_ignore_key, set()))
            | set(ignored_repairs_map.get(mod_uid, set()))
            | set(ignored_repairs_map.get(group_id, set()))
        )
        # Only a wildcard '*' ignore suppresses an entire item; path-specific ignores
        # must leave unrelated failures visible.
        if skip_ignored and "*" in ignored_paths:
            report.skipped_mod_uids.add(key)
            report.skipped_count += 1
            continue

        cs = getattr(manager, "conflict_service", None)
        degraded_reasons: list[str] = []
        kwargs: dict[str, Any] = {"db": manager.db}
        if cs is not None:
            kwargs["conflict_service"] = cs

        if persisted_enabled is not None:
            issues = _verify_mod_locked(
                game_name,
                mod_uid,
                title,
                file_name,
                manager.db,
                cs,
                active_profile_id,
                degraded_out=degraded_reasons,
            )
        else:
            issues = verify_mod_integrity(
                game_name,
                mod_uid,
                title,
                file_name,
                **kwargs,
            )
        if degraded_reasons:
            report.degraded_keys.add(key)
        if skip_ignored and ignored_paths:
            issues = [iss for iss in issues if iss.rel_path not in ignored_paths]

        if issues:
            report.issues_by_mod[key] = issues
        else:
            report.healthy_count += 1

    logger.info(
        f"Deployment verification complete for {game_name}: "
        f"{report.healthy_count}/{report.total_enabled} healthy, "
        f"{report.mods_needing_repair_count} mod(s) needing repair, "
        f"{report.skipped_count} skipped."
    )
    return report


def _compute_file_md5(path: Path) -> str:
    hasher = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _verify_archive_identity(db: Any, game_domain: str, file_name: str, archive_path: Path) -> None:
    """Verify an archive matches any size/MD5 recorded in downloaded_archives."""
    if not hasattr(db, "get_connection"):
        return
    with db.get_connection() as conn:
        if not isinstance(conn, sqlite3.Connection):
            return
        rows = conn.execute(
            """
            SELECT file_size, md5_hash
            FROM downloaded_archives
            WHERE game_id = ? AND file_name = ?
            """,
            (game_domain, file_name),
        ).fetchall()
    if not rows:
        return
    actual_size = archive_path.stat().st_size
    actual_md5: str | None = None
    for row in rows:
        expected_size = row["file_size"]
        if (
            expected_size is not None
            and int(expected_size) > 0
            and actual_size != int(expected_size)
        ):
            raise ValueError(
                f"Archive size mismatch for {file_name}: "
                f"expected {expected_size}, got {actual_size}"
            )
        expected_md5 = str(row["md5_hash"] or "").strip().lower()
        if expected_md5:
            if actual_md5 is None:
                actual_md5 = _compute_file_md5(archive_path).lower()
            if actual_md5 != expected_md5:
                raise ValueError(f"Archive checksum mismatch for {file_name}")


def _read_current_file_state(
    db: Any, game_domain: str, profile_id: str, file_name: str
) -> tuple[str | None, str | None]:
    """Return (local_files.status, mod_profile_states.status) or (None, None) when unavailable."""
    if not file_name or not hasattr(db, "get_connection"):
        return None, None
    with db.get_connection() as conn:
        if not isinstance(conn, sqlite3.Connection):
            return None, None
        local_row = conn.execute(
            "SELECT status FROM local_files WHERE game_id = ? AND file_name = ?",
            (game_domain, file_name),
        ).fetchone()
        prof_row = conn.execute(
            """
            SELECT status FROM mod_profile_states
            WHERE game_id = ? AND profile_id = ? AND file_name = ?
            """,
            (game_domain, profile_id, file_name),
        ).fetchone()
    return (
        str(local_row["status"]) if local_row and local_row["status"] is not None else None,
        str(prof_row["status"]) if prof_row and prof_row["status"] is not None else None,
    )


def _matches_observed_state(
    dest_path: Path, issue: ModVerificationIssue, expected_strategy: str
) -> bool:
    """Confirm destination state still matches scan-time observation before replacing."""
    observed = issue.observed_state
    if issue.issue_type in ("missing_file", "missing_symlink"):
        return not os.path.lexists(dest_path)
    if not observed:
        return True
    try:
        dest_st = os.lstat(dest_path)
    except FileNotFoundError:
        return observed == "missing"
    except OSError as exc:
        logger.debug("Recheck stat failed for '%s': %s", dest_path, exc)
        return False
    if observed.startswith("sha256:"):
        expected_obs_sha = observed.split(":", 1)[1]
        if not stat.S_ISREG(dest_st.st_mode):
            return False
        try:
            return compute_file_sha256(dest_path) == expected_obs_sha
        except OSError as exc:
            logger.debug("Recheck checksum failed for '%s': %s", dest_path, exc)
            return False
    if observed.startswith("symlink:"):
        if not stat.S_ISLNK(dest_st.st_mode):
            return False
        try:
            return f"symlink:{dest_path.resolve(strict=True)}" == observed
        except OSError as exc:
            logger.debug("Recheck symlink target failed for '%s': %s", dest_path, exc)
            return False
    if observed.startswith("dangling:"):
        if not stat.S_ISLNK(dest_st.st_mode):
            return False
        try:
            dest_path.resolve(strict=True)
            return False
        except OSError:
            return True
    if observed == "non_symlink":
        return not stat.S_ISLNK(dest_st.st_mode)
    if observed == "symlink":
        return stat.S_ISLNK(dest_st.st_mode)
    if observed == "wrong_inode":
        return stat.S_ISREG(dest_st.st_mode)
    if expected_strategy == "symlink" and observed == "broken":
        return stat.S_ISLNK(dest_st.st_mode) or not os.path.lexists(dest_path)
    return False


def _recover_verified_sources(
    *,
    db: Any,
    game_domain: str,
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    profile_id: str,
    staging_dir: Path,
    old_manifest: DeploymentManifest | None,
    missing_records: list[DeploymentRecord],
) -> None:
    """Reconstruct missing sources from a verified archive without shrinking prior inventory."""
    from dunamodmanager.core.archive import extract_archive
    from dunamodmanager.core.config import config
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
    from dunamodmanager.core.staging import preserve_deployment_path

    if not file_name or Path(file_name).name != file_name or "\\" in file_name or "/" in file_name:
        raise ValueError("Expected an archive filename")
    archive_path = config.get_game_download_dir(game_domain, create=False) / file_name
    if not archive_path.is_file():
        raise FileNotFoundError(f"Repair archive is missing: {archive_path}")

    _verify_archive_identity(db, game_domain, file_name, archive_path)

    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = Path(tempfile.mkdtemp(prefix=".dmm_repair_", dir=staging_dir.parent))
    try:
        extract_archive(archive_path, temp_dir)
        recipes = StagingRecipeService(db)
        recipe = recipes.resolve_recipe(game_domain, mod_uid, profile_id, title, file_name)
        if recipe and not recipe.is_auto_transform_disabled:
            recipes.apply_recipe_to_staging(temp_dir, recipe, use_transaction=False)

        extracted_files = {
            p.relative_to(temp_dir).as_posix().casefold(): p
            for p in temp_dir.rglob("*")
            if p.is_file() and not is_manager_metadata_path(p.relative_to(temp_dir))
        }
        if not extracted_files:
            raise ValueError("Archive recovery produced no deployable files")

        if old_manifest is not None and old_manifest.deployed_files:
            expected_sources = {
                Path(r.source_rel_path or r.rel_path).as_posix().casefold()
                for r in old_manifest.deployed_files
            }
            for rec in old_manifest.deployed_files:
                if rec.strategy == "superseded":
                    continue
                src_rel_key = Path(rec.source_rel_path or rec.rel_path).as_posix().casefold()
                recovered = extracted_files.get(src_rel_key)
                if recovered is None:
                    missing_rel = rec.source_rel_path or rec.rel_path
                    raise ValueError(
                        f"Archive {file_name} is missing expected file '{missing_rel}'"
                    )
                if rec.sha256 and compute_file_sha256(recovered) != rec.sha256:
                    changed_rel = rec.source_rel_path or rec.rel_path
                    raise ValueError(f"Archive {file_name} content mismatch for '{changed_rel}'")
            unexpected = set(extracted_files.keys()) - expected_sources
            if unexpected:
                raise ValueError(
                    f"Archive {file_name} contains unexpected files not in prior manifest"
                )

            preserve_deployment_path(staging_dir, staging_dir.parent)
            staging_dir.mkdir(parents=True, exist_ok=True)
            marker = staging_dir / ".dmm_staged"
            if not marker.exists():
                marker.write_text(file_name, encoding="utf-8")
            staging_resolved = staging_dir.resolve()
            for rec in missing_records:
                src_rel = Path(rec.source_rel_path or rec.rel_path)
                src_file = extracted_files[src_rel.as_posix().casefold()]
                dest_file = (staging_dir / src_rel).resolve()
                if not dest_file.is_relative_to(staging_resolved):
                    raise ValueError(f"Recovered source escapes staging directory: {src_rel}")
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_file, dest_file)
        else:
            preserve_deployment_path(staging_dir, staging_dir.parent)
            if staging_dir.exists():
                safe_rmtree(staging_dir)
            temp_dir.rename(staging_dir)
            (staging_dir / ".dmm_staged").write_text(file_name, encoding="utf-8")
    finally:
        if temp_dir.exists():
            safe_rmtree(temp_dir)


def _repair_from_manifest(
    *,
    db: Any,
    plugin: Any,
    deployment_root: Path,
    staging_dir: Path,
    old_manifest: DeploymentManifest,
    game_name: str,
    game_domain: str,
    mod_uid: str,
    title: str,
    file_name: str,
    profile_id: str,
    conflict_service: Any,
    ancestry: Any,
    issues: list[ModVerificationIssue],
) -> tuple[bool, list[str]]:
    """Repair only confirmed damaged files while preserving unrelated/edited files and inventory."""
    from dunamodmanager.core.plugins.strategies import (
        CopyStrategy,
        HardlinkStrategy,
        SymlinkStrategy,
    )
    from dunamodmanager.core.staging import preserve_deployment_path

    resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    if plugin is not None and hasattr(plugin, "resolve_target_roots"):
        roots = plugin.resolve_target_roots(deployment_root=deployment_root)
        if isinstance(roots, dict):
            resolved_target_roots.update(roots)

    issues_by_key: dict[tuple[str, str], list[ModVerificationIssue]] = {}
    unresolved = False
    for issue in issues:
        if issue.issue_type not in _REPAIRABLE_ISSUE_TYPES:
            logger.warning(
                "Preserving unresolved issue '%s' at '%s' for mod %s",
                issue.issue_type,
                issue.rel_path,
                mod_uid,
            )
            unresolved = True
            continue
        issues_by_key.setdefault((issue.target_root or "game_root", issue.rel_path), []).append(
            issue
        )

    if not issues_by_key:
        return (not unresolved), []

    records_by_key = {
        (rec.target_root or "game_root", rec.rel_path): rec for rec in old_manifest.deployed_files
    }
    repaired_paths: list[str] = []
    manifest_changed = False
    staging_resolved = staging_dir.resolve()
    strategy_map = {
        "copy": CopyStrategy(),
        "hardlink": HardlinkStrategy(),
        "symlink": SymlinkStrategy(),
    }

    for key, path_issues in issues_by_key.items():
        record = records_by_key.get(key)
        if record is None:
            unresolved = True
            continue
        target_root_id = record.target_root or "game_root"
        target_root_dir = resolved_target_roots.get(target_root_id)
        if target_root_dir is None:
            unresolved = True
            continue

        # Resolve conflict precedence: when destination is missing, resolve intended
        # ownership independently of file presence so a loser never overwrites a winner.
        # Any lookup exception propagates and aborts repair.
        dest_path = target_root_dir / record.rel_path
        dom_winner: str | None = None
        if conflict_service is not None and hasattr(conflict_service, "get_path_superseded_by"):
            actual_dest = dest_path if os.path.lexists(dest_path) else None
            dom_winner = conflict_service.get_path_superseded_by(
                game_domain=game_domain,
                profile_id=profile_id,
                mod_uid=mod_uid,
                rel_path=record.rel_path,
                actual_deployed_path=actual_dest,
                source_folder=staging_dir.name,
                overwrite_ancestry=ancestry,
            )
        if dom_winner is not None:
            if record.strategy != "superseded" or record.overridden_by != (dom_winner or None):
                record.strategy = "superseded"
                record.overridden_by = dom_winner or None
                manifest_changed = True
            logger.debug(
                "Skipping repair of %s for %s: superseded by dominant winner %s",
                record.rel_path,
                mod_uid,
                dom_winner,
            )
            repaired_paths.append(record.rel_path)
            continue

        reclaiming_superseded = record.strategy == "superseded"
        if reclaiming_superseded:
            if plugin is None:
                unresolved = True
                continue
            can_hardlink = is_same_device(staging_dir, target_root_dir)
            resolved_strat = plugin.get_deployment_strategy(
                Path(record.source_rel_path or record.rel_path), can_hardlink=can_hardlink
            )
            from dunamodmanager.core.plugins.strategies import HardlinkStrategy as _HardlinkStrategy

            if isinstance(resolved_strat, CopyStrategy):
                effective_strategy_name = "copy"
            elif isinstance(resolved_strat, _HardlinkStrategy):
                effective_strategy_name = "hardlink"
            else:
                effective_strategy_name = "symlink"
        elif record.strategy not in strategy_map:
            unresolved = True
            continue
        else:
            effective_strategy_name = record.strategy

        src_path = staging_dir / (record.source_rel_path or record.rel_path)
        if not src_path.resolve().is_relative_to(staging_resolved) or not src_path.is_file():
            unresolved = True
            continue
        if record.sha256 and compute_file_sha256(src_path) != record.sha256:
            unresolved = True
            continue

        # Recheck scan-time observation immediately before replacing the destination.
        if not reclaiming_superseded and not all(
            _matches_observed_state(dest_path, iss, effective_strategy_name) for iss in path_issues
        ):
            logger.warning(
                "Destination '%s' changed since verification scan; preserving file",
                dest_path,
            )
            unresolved = True
            continue

        strategy = strategy_map[effective_strategy_name]
        dest_root_resolved = target_root_dir.resolve()
        preserve_deployment_path(dest_path, target_root_dir, unlink_only=True)
        try:
            strategy.deploy(
                src_path,
                dest_path,
                target_root_dir,
                deployment_root_resolved=dest_root_resolved,
                source_verified=True,
            )
        except OSError as err:
            if (
                isinstance(strategy, HardlinkStrategy)
                and err.errno in (18, 1, 95)
                and plugin is not None
            ):
                fallback = plugin.get_deployment_strategy(
                    Path(record.source_rel_path or record.rel_path), can_hardlink=False
                )
                fallback.deploy(
                    src_path,
                    dest_path,
                    target_root_dir,
                    deployment_root_resolved=dest_root_resolved,
                    source_verified=True,
                )
                record.strategy = "copy" if isinstance(fallback, CopyStrategy) else "symlink"
                record.overridden_by = None
                manifest_changed = True
            else:
                raise
        else:
            if reclaiming_superseded:
                record.strategy = effective_strategy_name
                record.overridden_by = None
                manifest_changed = True
        repaired_paths.append(record.rel_path)

    if manifest_changed:
        manifest_path = staging_dir / ".dmm_manifest.json"
        old_manifest.save(manifest_path)
        if conflict_service is not None and hasattr(conflict_service, "cache_manifest"):
            try:
                conflict_service.cache_manifest(manifest_path, old_manifest)
            except Exception as err:
                logger.debug("Optional manifest caching failed for %s: %s", manifest_path, err)

    return (not unresolved), repaired_paths


def repair_mod_deployment(
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    conflict_service: Any | None = None,
    *,
    issues: list[ModVerificationIssue] | None = None,
    expected_profile_id: str | None = None,
    require_enabled: bool = False,
) -> bool:
    """
    Repairs deployment for a single mod by restoring only confirmed damaged files
    from verified sources while preserving unrelated edits, conflict winners, and inventory.
    """
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService
    from dunamodmanager.core.staging import (
        deployment_transaction,
        get_mod_staging_dir,
        stage_mod,
    )

    game_domain = get_game_domain(game_name)
    try:
        with ExitStack() as resources:
            if isinstance(conflict_service, ConflictService):
                db = conflict_service.db
            else:
                db = resources.enter_context(closing(DatabaseManager(config.db_path)))
            resources.enter_context(hold_deployment_lock(game_domain, db=db))
            order_service = DeployOrderService(db)
            order_service.recover_game_interrupted_relinks(game_name)
            plugin = plugin_registry.get_plugin(game_name)
            deployment_root = plugin.deployment_root
            if not deployment_root or not deployment_root.is_dir():
                raise ValueError(f"Invalid deployment root for {game_name}")

            profile = db.profiles.get_active_profile(game_domain)
            profile_id = str(profile["profile_id"]) if profile else "default"
            if expected_profile_id is not None and profile_id != expected_profile_id:
                logger.warning(
                    "Refusing stale repair for %s (%s): active profile changed from %s to %s",
                    mod_uid,
                    file_name,
                    expected_profile_id,
                    profile_id,
                )
                return False

            local_status, profile_status = _read_current_file_state(
                db, game_domain, profile_id, file_name
            )
            allowed_enabled = {
                str(ModStatus.ENABLED),
                str(ModStatus.ACTIVE_TOOL),
                str(ModStatus.NEEDS_REPAIR),
            }
            if require_enabled:
                if local_status not in allowed_enabled or (
                    profile_status is not None and profile_status not in allowed_enabled
                ):
                    logger.warning(
                        "Refusing stale repair for %s (%s): status is local=%s profile=%s",
                        mod_uid,
                        file_name,
                        local_status,
                        profile_status,
                    )
                    return False
            elif local_status == str(ModStatus.DISABLED) or profile_status == str(
                ModStatus.DISABLED
            ):
                logger.warning("Refusing stale repair for disabled mod %s (%s)", mod_uid, file_name)
                return False

            if conflict_service is None:
                conflict_service = resources.enter_context(closing(ConflictService(db=db)))
            resources.enter_context(deployment_transaction())

            staging_dir = get_mod_staging_dir(game_name, mod_uid, title, file_name=file_name)
            marker = staging_dir / ".dmm_staged"
            if (
                marker.is_file()
                and file_name
                and marker.read_text(encoding="utf-8").strip() != file_name
            ):
                raise ValueError(f"Staging directory belongs to a different archive: {staging_dir}")

            manifest_path = staging_dir / ".dmm_manifest.json"
            old_manifest: DeploymentManifest | None = None
            if os.path.lexists(manifest_path):
                old_manifest = DeploymentManifest.load_strict(manifest_path)

            missing_records: list[DeploymentRecord] = []
            if old_manifest is not None and old_manifest.deployed_files:
                staging_resolved = staging_dir.resolve()
                for rec in old_manifest.deployed_files:
                    if rec.strategy == "superseded":
                        continue
                    src_rel = rec.source_rel_path or rec.rel_path
                    src_path = staging_dir / src_rel
                    if not src_path.is_file():
                        missing_records.append(rec)
                        continue
                    if not src_path.resolve().is_relative_to(staging_resolved):
                        raise ValueError(f"Staged source escapes staging directory: {src_rel}")
                    if rec.sha256 and compute_file_sha256(src_path) != rec.sha256:
                        raise ValueError(
                            f"Staged source drifted from recorded baseline for '{src_rel}'"
                        )

            needs_archive_recovery = (
                not staging_dir.exists()
                or bool(missing_records)
                or not any(
                    path.is_file() and not is_manager_metadata_path(path.relative_to(staging_dir))
                    for path in staging_dir.rglob("*")
                )
            )
            if needs_archive_recovery:
                _recover_verified_sources(
                    db=db,
                    game_domain=game_domain,
                    game_name=game_name,
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    profile_id=profile_id,
                    staging_dir=staging_dir,
                    old_manifest=old_manifest,
                    missing_records=missing_records,
                )

            scope = (
                conflict_service.repair_scope(game_domain, profile_id, mod_uid, staging_dir.name)
                if isinstance(conflict_service, ConflictService)
                else nullcontext(None)
            )
            with scope as ancestry:
                if old_manifest is not None and old_manifest.deployed_files:
                    effective_issues = (
                        list(issues)
                        if issues is not None
                        else _verify_from_manifest(
                            old_manifest,
                            deployment_root,
                            staging_dir,
                            game_name,
                            mod_uid,
                            title,
                            file_name,
                            conflict_service=None,
                            game_domain=game_domain,
                            profile_id=profile_id,
                            plugin=plugin,
                        )
                    )
                    repaired_ok, repaired_paths = _repair_from_manifest(
                        db=db,
                        plugin=plugin,
                        deployment_root=deployment_root,
                        staging_dir=staging_dir,
                        old_manifest=old_manifest,
                        game_name=game_name,
                        game_domain=game_domain,
                        mod_uid=mod_uid,
                        title=title,
                        file_name=file_name,
                        profile_id=profile_id,
                        conflict_service=conflict_service,
                        ancestry=ancestry,
                        issues=effective_issues,
                    )
                    if not repaired_ok:
                        return False
                else:
                    repaired_paths = []
                    order_index = None
                    tier = None
                    order = plugin.deploy_order
                    if order.enabled and (order.uses_prefix_rename or order.is_sequential_strategy):
                        info = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mod_uid)
                        if info is not None:
                            tier = info["tier"]
                            order_index = info["order_index"]
                    stage_mod(
                        staging_dir,
                        deployment_root,
                        plugin=plugin,
                        order_index=order_index,
                        tier=tier,
                        conflict_service=conflict_service,
                        game_id=game_domain,
                        profile_id=profile_id,
                        preserve_superseded=True,
                        overwrite_ancestry=ancestry,
                    )

            order = plugin.deploy_order
            with db.get_connection():
                target_status = ModStatus.ENABLED
                if hasattr(db, "tools") and hasattr(db.tools, "get_tools_for_mod"):
                    tools = db.tools.get_tools_for_mod(game_domain, mod_uid)
                    if isinstance(tools, (list, tuple, set)) and tools:
                        target_status = ModStatus.ACTIVE_TOOL
                if file_name and local_status in (
                    None,
                    str(ModStatus.ENABLED),
                    str(ModStatus.ACTIVE_TOOL),
                    str(ModStatus.NEEDS_REPAIR),
                ):
                    existing = (
                        db.get_existing_local_files(game_domain, [file_name])
                        if hasattr(db, "get_existing_local_files")
                        else None
                    )
                    if not isinstance(existing, set) or file_name in existing:
                        db.update_local_file_status(game_domain, file_name, target_status)
                if repaired_paths:
                    for rel_path in repaired_paths:
                        db.set_mod_repair_ignored(game_domain, mod_uid, False, rel_path=rel_path)
                else:
                    db.set_mod_repair_ignored(game_domain, mod_uid, False)
                if order.enabled and order.is_sequential_strategy:
                    order_service.relink_all_orders(game_domain, profile_id=profile_id)
        return True
    except Exception:
        logger.exception("Failed to repair deployment for mod %s (%s)", mod_uid, title)
        return False
