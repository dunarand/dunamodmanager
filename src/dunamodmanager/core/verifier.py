"""
Game Scan & Deployment Verification Engine.

Verifies whether deployed files in the game directory match their manifests
and can safely repair broken or missing files.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    is_manager_metadata_path,
    is_same_device,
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

    @property
    def has_issues(self) -> bool:
        return len(self.issues_by_mod) > 0

    @property
    def mods_needing_repair_count(self) -> int:
        return len(self.issues_by_mod)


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
        )
    if not dest_path.is_symlink():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="broken_symlink",
            detail=f"Expected symlink at {rel_path}, found file.",
            rel_path=str(rel_path),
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
            )
        if src_path.exists() and resolved != src_path.resolve():
            is_identical = True
            if not is_mutable_file(rel_path):
                exp_hash = expected_sha or (
                    compute_file_sha256(src_path) if src_path.is_file() else None
                )
                act_hash = compute_file_sha256(resolved) if resolved.is_file() else None
                is_identical = bool(exp_hash and act_hash and exp_hash == act_hash)
            if not is_identical:
                return ModVerificationIssue(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    issue_type="overwritten_symlink",
                    detail=f"Symlink at {rel_path} points to: {resolved}",
                    rel_path=str(rel_path),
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
        )
    return None


def _verify_copy_integrity(
    dest_path: Path,
    rel_path: str,
    mod_uid: str,
    title: str,
    file_name: str,
    expected_sha: str | None = None,
) -> ModVerificationIssue | None:
    if not dest_path.exists():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Copied file missing at {rel_path}",
            rel_path=str(rel_path),
        )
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
    if not dest_path.exists():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Hardlinked file missing at {rel_path}",
            rel_path=str(rel_path),
        )
    if dest_path.is_symlink():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="invalid_link",
            detail=f"Expected hardlink at {rel_path}, found symbolic link instead",
            rel_path=str(rel_path),
        )
    if not src_path.exists():
        return ModVerificationIssue(
            mod_uid=mod_uid,
            title=title,
            file_name=file_name,
            issue_type="missing_file",
            detail=f"Source staging file missing at {rel_path}",
            rel_path=str(rel_path),
        )

    try:
        dest_stat = dest_path.stat()
        src_stat = src_path.stat()
        if dest_stat.st_ino != src_stat.st_ino or dest_stat.st_dev != src_stat.st_dev:
            is_identical = False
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
            issue = _verify_copy_integrity(target, str(dest_rel), mod_uid, title, file_name)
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
    if manifest_path.exists():
        try:
            manifest = DeploymentManifest.load(manifest_path)
        except Exception as e:
            logger.warning("Could not load manifest for mod %s (%s): %s", mod_uid, title, e)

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

        return _verify_from_staging_scan(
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


def _verify_game_locked(
    manager: ModManager,
    game_name: str,
    skip_ignored: bool,
    progress_callback: Callable[[int, int, str], None] | None,
    cancel_token: threading.Event | None,
) -> GameScanReport:
    from dunamodmanager.core.parser import get_game_domain

    game_domain = get_game_domain(game_name)
    local_mods = manager.get_local_mods(game_name)
    ignored_mod_uids = manager.db.get_ignored_repairs(game_domain)
    ignored_repairs_map = manager.db.get_ignored_repairs_map(game_domain)
    if not isinstance(ignored_repairs_map, dict):
        ignored_repairs_map = {}

    report = GameScanReport(
        game_name=game_name,
        ignored_mod_uids=ignored_mod_uids,
    )

    # Collect enabled mods to know the total count beforehand
    enabled_mods: list[dict] = []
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

        if progress_callback:
            try:
                progress_callback(checked_count, total_enabled, title)
            except Exception as pe:
                logger.debug("Progress callback error: %s", pe)

        key = (
            f"{group_id}_{file_name}"
            if file_name
            and (
                mod_uid in report.mod_titles
                or any(
                    str(m.get("mod_uid")) == mod_uid and m.get("active_file_name") != file_name
                    for m in enabled_mods
                )
            )
            else (
                group_id
                if (mod_uid in report.mod_titles and report.mod_titles[mod_uid] != title)
                else mod_uid
            )
        )

        report.total_enabled += 1
        report.mod_titles[key] = title
        report.mod_files[key] = file_name

        ignored_paths = ignored_repairs_map.get(mod_uid, set()) | ignored_repairs_map.get(
            group_id, set()
        )
        if skip_ignored and (
            "*" in ignored_paths or mod_uid in ignored_mod_uids or group_id in ignored_mod_uids
        ):
            continue

        cs = getattr(manager, "conflict_service", None)
        kwargs: dict[str, Any] = {"db": manager.db}
        if cs is not None:
            kwargs["conflict_service"] = cs

        issues = verify_mod_integrity(
            game_name,
            mod_uid,
            title,
            file_name,
            **kwargs,
        )
        if skip_ignored and ignored_paths:
            issues = [iss for iss in issues if iss.rel_path not in ignored_paths]

        if issues:
            report.issues_by_mod[key] = issues
        else:
            report.healthy_count += 1

    logger.info(
        f"Deployment verification complete for {game_name}: "
        f"{report.healthy_count}/{report.total_enabled} healthy, "
        f"{report.mods_needing_repair_count} mod(s) needing repair."
    )
    return report


def repair_mod_deployment(
    game_name: str,
    mod_uid: str,
    title: str,
    file_name: str,
    conflict_service: Any | None = None,
) -> bool:
    """
    Repairs deployment for a single mod by re-staging files.
    Preserves files deployed by dominant mods to prevent repair thrashing.
    """
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.parser import get_game_domain
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService
    from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService
    from dunamodmanager.core.staging import (
        deployment_transaction,
        extract_mod_to_staging,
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
            if not staging_dir.exists() or not any(
                path.is_file() and not is_manager_metadata_path(path.relative_to(staging_dir))
                for path in staging_dir.rglob("*")
            ):
                if not file_name or Path(file_name).name != file_name or "\\" in file_name:
                    raise ValueError("Expected an archive filename")
                archive_path = config.get_game_download_dir(game_domain) / file_name
                staging_dir = extract_mod_to_staging(archive_path, game_name, mod_uid, title)
                recipes = StagingRecipeService(db)
                recipe = recipes.resolve_recipe(game_domain, mod_uid, profile_id, title, file_name)
                if recipe and not recipe.is_auto_transform_disabled:
                    recipes.apply_recipe_to_staging(staging_dir, recipe)
                if not any(
                    path.is_file() and not is_manager_metadata_path(path.relative_to(staging_dir))
                    for path in staging_dir.rglob("*")
                ):
                    raise ValueError("Archive recovery produced no deployable files")

            order_index = None
            tier = None
            order = plugin.deploy_order
            if order.enabled and (order.uses_prefix_rename or order.is_sequential_strategy):
                info = db.deploy_order.get_mod_tier_info(game_domain, profile_id, mod_uid)
                if info is not None:
                    tier = info["tier"]
                    order_index = info["order_index"]
            scope = (
                conflict_service.repair_scope(game_domain, profile_id, mod_uid, staging_dir.name)
                if isinstance(conflict_service, ConflictService)
                else nullcontext(None)
            )
            with scope as ancestry:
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
            with db.get_connection():
                target_status = ModStatus.ENABLED
                if hasattr(db, "tools") and hasattr(db.tools, "get_tools_for_mod"):
                    tools = db.tools.get_tools_for_mod(game_domain, mod_uid)
                    if isinstance(tools, (list, tuple, set)) and tools:
                        target_status = ModStatus.ACTIVE_TOOL
                if file_name:
                    existing = (
                        db.get_existing_local_files(game_domain, [file_name])
                        if hasattr(db, "get_existing_local_files")
                        else None
                    )
                    if not isinstance(existing, set) or file_name in existing:
                        db.update_local_file_status(game_domain, file_name, target_status)
                db.set_mod_repair_ignored(game_domain, mod_uid, False)
                if order.enabled and order.is_sequential_strategy:
                    order_service.relink_all_orders(game_domain, profile_id=profile_id)
        return True
    except Exception:
        logger.exception("Failed to repair deployment for mod %s (%s)", mod_uid, title)
        return False
