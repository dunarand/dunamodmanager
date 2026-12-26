"""Profile service for managing mod loadout profiles and state snapshots."""

import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.models.enums import ModSourceType, format_aggregate_mod_status
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.models.mod_identity import ProviderModReference, normalize_mod_uid
from dunamodmanager.core.models.recipe import StagingRecipe, recipe_content_fingerprint
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.load_order_sync import (
    sync_deployment_load_order,
    sync_order_manifest_files,
)
from dunamodmanager.core.services.profile_importers import (
    MAX_PROFILE_INPUT,
    MAX_PROFILE_ITEMS,
    NATIVE_SCHEMA_VERSION_CURRENT,
    ImportResult,
    ProfileTranslationEngine,
    is_unresolved_reference,
    resolve_structured_reference,
)
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.staging import (
    disable_mod as staging_disable_mod,
)
from dunamodmanager.core.staging import (
    get_mod_staging_dir,
)
from dunamodmanager.core.staging import (
    stage_mod as staging_stage_mod,
)
from dunamodmanager.core.utils.atomic_io import (
    atomic_write_bytes,
    atomic_write_json,
    fsync_directory,
    restore_file_backups,
    snapshot_file_backups,
)
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    exchange_paths,
    rename_without_replacing,
    safe_rmtree,
)

logger = logging.getLogger(__name__)

_PROVIDER_SOURCE_VALUES = frozenset(
    {src.value for src in ModSourceType} - {ModSourceType.OFFSITE.value}
)


class ExportConflictError(RuntimeError):
    """Raised when an export target changed concurrently before publication."""

    def __init__(self, message: str, *, recovery_path: Path | None = None) -> None:
        super().__init__(message)
        self.recovery_path = recovery_path


@dataclass(frozen=True, slots=True)
class ExportTargetRevision:
    """Observed generation metadata for an export destination path."""

    exists: bool
    inode_id: tuple[int, int] | None = None
    size: int = 0
    mtime_ns: int = 0
    sha256: str = ""
    is_symlink: bool = False

    def matches(self, other: "ExportTargetRevision") -> bool:
        if self.exists != other.exists:
            return False
        if not self.exists:
            return True
        return (
            self.inode_id == other.inode_id
            and self.size == other.size
            and self.mtime_ns == other.mtime_ns
            and self.sha256 == other.sha256
            and self.is_symlink == other.is_symlink
        )


def capture_export_target_revision(target_path: Path) -> ExportTargetRevision:
    """Capture the current revision identity of an export destination without following links."""
    try:
        st = os.lstat(target_path)
    except FileNotFoundError:
        return ExportTargetRevision(exists=False)
    is_link = stat.S_ISLNK(st.st_mode)
    if is_link or stat.S_ISDIR(st.st_mode):
        sha = ""
    else:
        sha = compute_file_sha256(target_path)
    return ExportTargetRevision(
        exists=True,
        inode_id=(st.st_dev, st.st_ino),
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        sha256=sha,
        is_symlink=is_link,
    )


def _persist_export_conflict(displaced_tmp: Path, target_path: Path) -> Path:
    """Preserve a displaced concurrent export file at a unique sibling path."""
    recovery_path = target_path.with_name(f"{target_path.name}.conflict.{uuid.uuid4().hex[:8]}")
    rename_without_replacing(displaced_tmp, recovery_path)
    fsync_directory(target_path.parent)
    return recovery_path


@dataclass
class _BethesdaFileSnapshot:
    files: list[tuple[Path, bool, bytes | None, dict[Path, bytes] | None]] = field(
        default_factory=list
    )
    timestamps: list[tuple[Path, float, float]] = field(default_factory=list)
    sync_service: Any | None = None


@dataclass
class _LoadoutSnapshot:
    domain: str
    profile_id: str
    current_pid: str
    prior_active_pid: str | None
    has_order_snapshots: bool
    current_order_snapshot: Any
    target_order_snapshot: Any
    current_profile_existed: bool
    current_profile_states_snapshot: list[dict[str, Any]] | None
    current_orders_map: dict[str, tuple[str, int]]
    target_orders_map: dict[str, tuple[str, int]]
    bethesda_file_snapshot: _BethesdaFileSnapshot | None = None


@dataclass
class _CapturedStagingSnapshot:
    mod_uid: str
    title: str
    file_name: str
    staging_dir: Path
    rollback_files_dir: Path
    outgoing_recipe_fp: str
    target_recipe_fp: str
    had_manifest: bool
    target_snapshot_files_dir: Path | None = None


@dataclass
class _LoadoutDelta:
    to_disable: list[tuple[str, str, str]] = field(default_factory=list)
    to_stage: list[tuple[str, str, str]] = field(default_factory=list)
    to_enable: list[tuple[str, str, str]] = field(default_factory=list)
    to_reorder: list[tuple[str, str, str]] = field(default_factory=list)
    to_reconcile: list[tuple[str, str, str, Path, bool]] = field(default_factory=list)
    rollback_reconcile: list[tuple[str, str, str, Path, bool]] = field(default_factory=list)
    previously_enabled: set[tuple[str, str, str]] = field(default_factory=set)
    recipe_fingerprints: dict[tuple[str, str, str], tuple[str, str]] = field(default_factory=dict)

    @property
    def total_steps(self) -> int:
        return (
            len(self.to_disable)
            + len(self.to_enable)
            + len(self.to_reorder)
            + len(self.to_stage)
            + len(self.to_reconcile)
        )


@dataclass
class _AppliedLoadoutChanges:
    disables: list[tuple[str, str, str]] = field(default_factory=list)
    stages: list[tuple[str, str, str]] = field(default_factory=list)
    stage_initiated: set[tuple[str, str, str]] = field(default_factory=set)
    enables: list[tuple[str, str, str]] = field(default_factory=list)
    reorders: list[tuple[str, str, str]] = field(default_factory=list)
    conflict_reconcile_attempted: bool = False
    sequential_relinked: bool = False
    manifest_sync_attempted: bool = False
    results: dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": 0,
            "staged": 0,
            "disabled": 0,
            "reordered": 0,
            "errors": [],
        }
    )


def _hash_snapshot_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _profile_snapshot_root(domain: str) -> Path:
    return Path(config.data_dir) / "profile_staging_snapshots" / domain


def _persistent_profile_snapshot_dir(
    domain: str, profile_id: str, mod_uid: str, file_name: str
) -> Path:
    return (
        _profile_snapshot_root(domain)
        / _hash_snapshot_key(profile_id)
        / _hash_snapshot_key(mod_uid)
        / _hash_snapshot_key(file_name)
    )


def _remove_contained_snapshot_dir(target: Path, base: Path) -> bool:
    """Safely remove a snapshot directory strictly contained inside base."""
    try:
        base_resolved = base.resolve()
        if not target.exists() or target.is_symlink():
            return False
        target_resolved = target.resolve()
        if target_resolved == base_resolved or not target_resolved.is_relative_to(base_resolved):
            logger.warning(
                "Refusing to remove snapshot directory outside root: %s (root=%s)",
                target,
                base,
            )
            return False
        safe_rmtree(target_resolved)
        return True
    except OSError as exc:
        logger.warning("Failed removing profile staging snapshot directory %s: %s", target, exc)
        return False


def _prune_empty_snapshot_parent(directory: Path, stop_at: Path) -> None:
    """Remove empty snapshot parent directories up to and including stop_at."""
    try:
        stop_resolved = stop_at.resolve()
        current = directory
        while True:
            if current.is_symlink() or not current.is_dir():
                break
            current_resolved = current.resolve()
            if not current_resolved.is_relative_to(stop_resolved):
                break
            if any(current_resolved.iterdir()):
                break
            current_resolved.rmdir()
            if current_resolved == stop_resolved:
                break
            current = current_resolved.parent
    except OSError as exc:
        logger.warning("Failed pruning empty snapshot directory %s: %s", directory, exc)


def prune_profile_staging_snapshots(
    game_name: str, profile_id: str, *, data_dir: Path | None = None
) -> None:
    """Remove persisted staging snapshots for a deleted profile."""
    domain = get_game_domain(game_name)
    if not domain or not profile_id:
        return
    snapshot_base = Path(data_dir if data_dir is not None else config.data_dir) / (
        "profile_staging_snapshots"
    )
    domain_dir = snapshot_base / domain
    profile_dir = domain_dir / _hash_snapshot_key(profile_id)
    if _remove_contained_snapshot_dir(profile_dir, snapshot_base):
        _prune_empty_snapshot_parent(domain_dir, domain_dir)


def prune_mod_staging_snapshots(
    game_name: str,
    mod_uid: str,
    *,
    file_name: str | None = None,
    data_dir: Path | None = None,
) -> None:
    """Remove persisted staging snapshots for a deleted mod or archive across profiles."""
    domain = get_game_domain(game_name)
    if not domain or not mod_uid:
        return
    snapshot_base = Path(data_dir if data_dir is not None else config.data_dir) / (
        "profile_staging_snapshots"
    )
    domain_dir = snapshot_base / domain
    if not domain_dir.is_dir() or domain_dir.is_symlink():
        return
    try:
        entries = list(domain_dir.iterdir())
    except OSError as exc:
        logger.warning("Failed listing profile staging snapshots in %s: %s", domain_dir, exc)
        return
    mod_hash = _hash_snapshot_key(str(mod_uid))
    file_hash = _hash_snapshot_key(file_name) if file_name else None
    for profile_dir in entries:
        if (
            profile_dir.is_symlink()
            or not profile_dir.is_dir()
            or profile_dir.name.startswith(".txn_")
        ):
            continue
        mod_dir = profile_dir / mod_hash
        if not mod_dir.exists() or mod_dir.is_symlink():
            continue
        if file_hash is not None:
            file_dir = mod_dir / file_hash
            if _remove_contained_snapshot_dir(file_dir, snapshot_base):
                _prune_empty_snapshot_parent(mod_dir, domain_dir)
        elif _remove_contained_snapshot_dir(mod_dir, snapshot_base):
            _prune_empty_snapshot_parent(profile_dir, domain_dir)


def prune_game_staging_snapshots(game_name: str, *, data_dir: Path | None = None) -> None:
    """Remove persisted staging snapshots for a removed game, preserving active transactions."""
    domain = get_game_domain(game_name)
    if not domain:
        return
    snapshot_base = Path(data_dir if data_dir is not None else config.data_dir) / (
        "profile_staging_snapshots"
    )
    domain_dir = snapshot_base / domain
    if not domain_dir.is_dir() or domain_dir.is_symlink():
        return
    try:
        entries = list(domain_dir.iterdir())
    except OSError as exc:
        logger.warning("Failed listing game staging snapshots in %s: %s", domain_dir, exc)
        return
    for entry in entries:
        if entry.name.startswith(".txn_"):
            continue
        _remove_contained_snapshot_dir(entry, snapshot_base)
    _prune_empty_snapshot_parent(domain_dir, domain_dir)


def _copy_tree_without_manifest(src_dir: Path, dst_dir: Path) -> None:
    shutil.copytree(
        src_dir,
        dst_dir,
        symlinks=True,
        ignore=shutil.ignore_patterns(".dmm_manifest.json", ".dmm_relink_*"),
    )


def _atomic_replace_staging_dir(
    staging_dir: Path,
    source_files_dir: Path,
    *,
    staging_root: Path,
) -> None:
    """Replace staging_dir contents atomically from source_files_dir."""
    root_resolved = staging_root.resolve()
    if staging_dir.is_symlink():
        raise ValueError(f"Staging directory '{staging_dir}' must not be a symlink")
    if not staging_dir.parent.resolve().is_relative_to(root_resolved):
        raise ValueError(f"Staging directory '{staging_dir}' escapes staging root '{staging_root}'")
    staging_dir.parent.mkdir(parents=True, exist_ok=True)
    temp_dir = staging_dir.parent / f".dmm_prof_swap_{uuid.uuid4().hex[:10]}"
    trash_dir: Path | None = None
    try:
        _copy_tree_without_manifest(source_files_dir, temp_dir)
        if staging_dir.exists():
            trash_dir = staging_dir.with_name(f"{staging_dir.name}.trash.{uuid.uuid4().hex[:8]}")
            staging_dir.rename(trash_dir)
            try:
                temp_dir.rename(staging_dir)
            except OSError:
                if trash_dir.exists() and not staging_dir.exists():
                    trash_dir.rename(staging_dir)
                raise
            safe_rmtree(trash_dir, ignore_errors=True)
        else:
            temp_dir.rename(staging_dir)
    except Exception:
        if temp_dir.exists():
            safe_rmtree(temp_dir, ignore_errors=True)
        raise


class ProfileService:
    """Service handling profile creation, switching, exporting, and state snapshots."""

    def __init__(self, db: DatabaseManager, manager: Any | None = None) -> None:
        self.db = db
        self._manager = manager

    def get_profiles(self, game_name: str) -> list[dict[str, Any]]:
        """Get all profiles defined for a game."""
        rows = self.db.profiles.get_profiles(get_game_domain(game_name))
        return [dict(r) for r in rows]

    def get_all_profile_metrics(self, game_name: str) -> dict[str, dict[str, int]]:
        """Get canonical metrics for all profiles of a game."""
        return self.db.profiles.get_all_profile_metrics(get_game_domain(game_name))

    def get_profile_metrics(self, game_name: str, profile_id: str) -> dict[str, int]:
        """Get canonical metrics for a specific profile."""
        return self.db.profiles.get_profile_metrics(get_game_domain(game_name), profile_id)

    def get_profile_states(self, game_name: str, profile_id: str) -> dict[str, Any]:
        """Get dictionary mapping file_name to saved state."""
        rows = self.db.profiles.get_profile_states(get_game_domain(game_name), profile_id)
        return {r["file_name"]: dict(r) for r in rows if "file_name" in r.keys()}

    def get_active_profile(self, game_name: str) -> dict[str, Any] | None:
        """Get the currently active profile for a game."""
        row = self.db.profiles.get_active_profile(get_game_domain(game_name))
        return dict(row) if row else None

    def create_profile(self, game_name: str, profile_id: str, name: str) -> None:
        """Create a new profile."""
        self.db.profiles.create_profile(get_game_domain(game_name), profile_id, name)

    def activate_profile(self, game_name: str, profile_id: str) -> None:
        """Activate a profile and broadcast event (via repository)."""
        self.db.profiles.set_active_profile(get_game_domain(game_name), profile_id)

    def rename_profile(self, game_name: str, profile_id: str, new_name: str) -> None:
        """Rename an existing profile."""
        self.db.profiles.rename_profile(get_game_domain(game_name), profile_id, new_name)

    def delete_profile(self, game_name: str, profile_id: str) -> None:
        """Delete a profile and prune its persisted staging snapshots."""
        self.db.profiles.delete_profile(get_game_domain(game_name), profile_id)
        prune_profile_staging_snapshots(game_name, profile_id)

    def update_profile_mod_state(
        self,
        game_name: str,
        profile_id: str,
        mod_uid: str,
        file_name: str,
        status: str,
    ) -> None:
        """Update or insert a single mod state mapping in a profile."""
        self.db.profiles.update_single_profile_state(
            get_game_domain(game_name), profile_id, mod_uid, file_name, status
        )

    def save_current_loadout_to_profile(
        self, game_name: str, profile_id: str, local_mods: list[dict[str, Any]]
    ) -> None:
        """Capture the current enabled/staged status of all local mods into a profile."""
        states = []
        for mod in local_mods:
            mod_uid = str(mod.get("mod_uid", ""))
            active_file = str(mod.get("active_file_name") or mod.get("file_name", ""))
            status = str(mod.get("active_status") or mod.get("status") or "Downloaded")
            if active_file:
                states.append(
                    {
                        "mod_uid": mod_uid,
                        "file_name": active_file,
                        "status": status,
                    }
                )
        self.db.profiles.save_profile_state(get_game_domain(game_name), profile_id, states)

    def _generate_profile_id(self) -> str:
        """Generate a short candidate profile identifier."""
        return str(uuid.uuid4())[:8]

    def _create_profile_with_unique_id(self, domain: str, name: str) -> str:
        """Insert a brand-new profile row, retrying on primary-key prefix collision."""
        for _ in range(32):
            candidate_id = self._generate_profile_id()
            if self.db.profiles.insert_profile(domain, candidate_id, name):
                return candidate_id
            logger.debug(
                "Profile ID collision for '%s' in game '%s'; retrying", candidate_id, domain
            )
        raise RuntimeError(f"Failed to allocate a unique profile ID for game '{domain}'.")

    def duplicate_profile(self, game_name: str, profile_id: str, new_name: str) -> str:
        """Duplicate an existing profile with a new name and return the new profile_id."""
        domain = get_game_domain(game_name)
        with self.db.get_connection():
            new_profile_id = self._create_profile_with_unique_id(domain, new_name.strip())

            raw_states = self.db.profiles.get_profile_states(domain, profile_id)
            states = [
                {
                    "mod_uid": str(r["mod_uid"]),
                    "file_name": str(r["file_name"]),
                    "status": str(r["status"]),
                }
                for r in raw_states
            ]
            if states:
                self.db.profiles.save_profile_state(domain, new_profile_id, states)

            raw_orders = self.db.deploy_order.get_ordered_mods(domain, profile_id)
            if raw_orders:
                orders = [
                    (
                        str(r["mod_uid"]),
                        str(r["tier"]) if "tier" in r.keys() and r["tier"] else "BODY",
                        int(r["tier_index"])
                        if "tier_index" in r.keys() and r["tier_index"] is not None
                        else 0,
                        int(r["order_index"]),
                    )
                    for r in raw_orders
                ]
                self.db.deploy_order.set_batch_mod_orders(domain, new_profile_id, orders)

            if hasattr(self.db.deploy_order, "get_plugin_load_orders") and hasattr(
                self.db.deploy_order, "set_plugin_load_orders"
            ):
                raw_plugin_orders = self.db.deploy_order.get_plugin_load_orders(domain, profile_id)
                if raw_plugin_orders:
                    plugin_entries = [
                        (
                            str(r["plugin_name"]),
                            int(r["load_index"]),
                            int(r["enabled"]),
                            str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                            str(r["tier"]) if r["tier"] else "BODY",
                        )
                        for r in raw_plugin_orders
                    ]
                    self.db.deploy_order.set_plugin_load_orders(
                        domain, new_profile_id, plugin_entries
                    )

            # Clone profile-scoped staging recipes
            if hasattr(self.db, "recipes"):
                game_recipes = self.db.recipes.list_recipes_for_game(domain)
                for recipe in game_recipes:
                    if recipe.profile_id == profile_id:
                        cloned_recipe = replace(recipe, profile_id=new_profile_id)
                        self.db.recipes.save_recipe(cloned_recipe)

            # Clone profile-scoped overwrites
            if hasattr(self.db, "overwrites"):
                raw_overwrites = self.db.overwrites.get_mod_overwrites(domain, profile_id)
                for rule in raw_overwrites:
                    self.db.overwrites.set_mod_overwrite(
                        domain,
                        new_profile_id,
                        str(rule["dominant_mod_uid"]),
                        str(rule["subordinate_mod_uid"]),
                        dominant_component=str(rule["dominant_component"]),
                        subordinate_component=str(rule["subordinate_component"]),
                    )

        logger.info(f"Duplicated profile '{profile_id}' to '{new_profile_id}' ({new_name})")
        return new_profile_id

    def _encode_export_payload(self, payload: dict[str, Any]) -> bytes:
        """Encode export payload within importer size bounds before touching the target file."""
        states = payload.get("states")
        if isinstance(states, list) and len(states) > MAX_PROFILE_ITEMS:
            raise ValueError(
                f"Profile contains too many items ({len(states)} > {MAX_PROFILE_ITEMS})"
            )
        for section in ("deploy_orders", "plugin_load_orders", "overwrites", "recipes"):
            rows = payload.get(section)
            if isinstance(rows, list) and len(rows) > MAX_PROFILE_ITEMS:
                raise ValueError(
                    f"Profile section '{section}' contains too many items "
                    f"({len(rows)} > {MAX_PROFILE_ITEMS})"
                )
        encoded = json.dumps(payload, indent=2).encode("utf-8")
        if len(encoded) > MAX_PROFILE_INPUT:
            compact = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            if len(compact) > MAX_PROFILE_INPUT:
                raise ValueError(
                    f"Profile export exceeds maximum importable size "
                    f"({len(compact)} > {MAX_PROFILE_INPUT} bytes)"
                )
            return compact
        return encoded

    def export_profile(
        self,
        game_name: str,
        profile_id: str,
        file_path: str | Any,
        *,
        expected_revision: ExportTargetRevision | None = None,
        overwrite: bool | None = None,
    ) -> ExportTargetRevision:
        """Export a profile snapshot to a versioned JSON file with revision-bound publication."""
        domain = get_game_domain(game_name)
        snapshot = self.db.profiles.get_profile_export_snapshot(
            domain, profile_id, include_active_fallback=True
        )
        if snapshot is None:
            raise ValueError(f"Profile '{profile_id}' does not exist for game '{domain}'.")

        profile_row = snapshot["profile"]
        profile_name = str(profile_row["name"])
        states = snapshot["states"]
        reconciled_count = int(snapshot.get("reconciled_from_active_count") or 0)

        payload: dict[str, Any] = {
            "schema_version": NATIVE_SCHEMA_VERSION_CURRENT,
            "game_id": domain,
            "game_domain": domain,
            "profile_id": str(profile_row["profile_id"]),
            "profile_name": profile_name,
            "exported_timestamp": int(time.time()),
            "states": states,
            "deploy_orders": snapshot["deploy_orders"],
            "plugin_load_orders": snapshot["plugin_load_orders"],
            "overwrites": snapshot["overwrites"],
            "recipes": snapshot["recipes"],
        }
        if reconciled_count > 0:
            payload["reconciled_from_active_count"] = reconciled_count

        encoded_bytes = self._encode_export_payload(payload)
        published_sha256 = hashlib.sha256(encoded_bytes).hexdigest()

        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        current_rev = capture_export_target_revision(path)
        if expected_revision is not None:
            if not expected_revision.matches(current_rev):
                raise ExportConflictError(
                    f"Export destination '{path}' changed before write could begin"
                )
            baseline_rev = expected_revision
        else:
            if overwrite is False and current_rev.exists:
                raise ExportConflictError(
                    f"Export destination '{path}' already exists; refusing to overwrite"
                )
            baseline_rev = current_rev

        fd, tmp_file_str = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.tmp.",
            suffix=".tmp",
        )
        tmp_file = Path(tmp_file_str)
        fd_owned = True
        try:
            try:
                stream = os.fdopen(fd, "wb")
                fd_owned = False
                with stream:
                    stream.write(encoded_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                if fd_owned:
                    os.close(fd)

            tmp_stat = os.lstat(tmp_file)
            new_target_id = (tmp_stat.st_dev, tmp_stat.st_ino)
            if baseline_rev.exists:
                exchange_paths(tmp_file, path)
                displaced_stat = os.lstat(tmp_file)
                displaced_is_link = stat.S_ISLNK(displaced_stat.st_mode)
                displaced_sha = "" if displaced_is_link else compute_file_sha256(tmp_file)
                displaced_rev = ExportTargetRevision(
                    exists=True,
                    inode_id=(displaced_stat.st_dev, displaced_stat.st_ino),
                    size=displaced_stat.st_size,
                    mtime_ns=displaced_stat.st_mtime_ns,
                    sha256=displaced_sha,
                    is_symlink=displaced_is_link,
                )
                if not baseline_rev.matches(displaced_rev):
                    recovery_path: Path | None = None
                    try:
                        live_rev = capture_export_target_revision(path)
                    except OSError as check_err:
                        logger.warning(
                            "Could not verify live export target '%s' during conflict handling: %s",
                            path,
                            check_err,
                        )
                        live_rev = ExportTargetRevision(exists=False)
                    if (
                        live_rev.exists
                        and not live_rev.is_symlink
                        and live_rev.inode_id == new_target_id
                        and live_rev.sha256 == published_sha256
                    ):
                        exchange_paths(tmp_file, path)
                        try:
                            swapped_back_sha = compute_file_sha256(tmp_file)
                        except OSError as verify_err:
                            logger.warning(
                                "Failed verifying swapped-back export temp '%s': %s",
                                tmp_file,
                                verify_err,
                            )
                            swapped_back_sha = ""
                        if swapped_back_sha != published_sha256:
                            recovery_path = _persist_export_conflict(tmp_file, path)
                    else:
                        recovery_path = _persist_export_conflict(tmp_file, path)

                    if recovery_path is not None:
                        raise ExportConflictError(
                            f"Concurrent external edit detected on '{path}'; "
                            f"displaced content preserved at '{recovery_path}'",
                            recovery_path=recovery_path,
                        )
                    raise ExportConflictError(
                        f"Concurrent external edit detected on '{path}'; "
                        f"external file was restored untouched"
                    )
                tmp_file.unlink(missing_ok=True)
            else:
                try:
                    rename_without_replacing(tmp_file, path)
                except FileExistsError as exist_err:
                    raise ExportConflictError(
                        f"Concurrent file creation detected at '{path}'; "
                        f"existing file was left untouched"
                    ) from exist_err

            fsync_directory(path.parent)
        finally:
            if tmp_file.exists() or tmp_file.is_symlink():
                try:
                    tmp_file.unlink(missing_ok=True)
                except OSError as cleanup_err:
                    logger.debug("Failed cleaning up temp export '%s': %s", tmp_file, cleanup_err)

        published_rev = capture_export_target_revision(path)
        logger.info("Exported profile '%s' (%d mods) to %s", profile_name, len(states), path)
        return published_rev

    def _get_archive_evidence_map(self, domain: str) -> dict[tuple[str, str], dict[str, Any]]:
        if hasattr(self.db, "profiles") and hasattr(self.db.profiles, "get_archive_evidence_map"):
            raw = self.db.profiles.get_archive_evidence_map(domain)
            if isinstance(raw, dict):
                return raw
        return {}

    def _load_import_candidates(
        self, game_name: str, local_mods: list[dict[str, Any]] | None
    ) -> list[dict[str, Any]]:
        if local_mods is None:
            if hasattr(self.db, "mods") and hasattr(self.db.mods, "get_local_file_candidates"):
                raw_candidates = self.db.mods.get_local_file_candidates(game_name)
            else:
                raw_candidates = self.db.mods.get_installed_mod_summaries(game_name)
            candidates = [dict(mod) for mod in raw_candidates]
        else:
            candidates = [
                {
                    **mod,
                    "files": [dict(f) for f in mod["files"]]
                    if isinstance(mod.get("files"), list)
                    else mod.get("files"),
                }
                for mod in local_mods
            ]
        self._enrich_import_candidates(game_name, candidates)
        return candidates

    def _enrich_import_candidates(self, game_name: str, local_mods: list[dict[str, Any]]) -> None:
        identity_svc = ProviderIdentityService(self.db)
        evidence_map = self._get_archive_evidence_map(game_name)
        for mod in local_mods:
            mod_uid = str(mod.get("mod_uid") or "")
            if mod_uid and (not mod.get("source") or mod.get("provider_mod_id") is None):
                identity = identity_svc.require(game_name, mod_uid)
                mod["source"] = identity.source.value
                mod["provider_mod_id"] = identity.provider_mod_id
            files = mod.get("files")
            if isinstance(files, list) and files:
                for f_entry in files:
                    fn = str(f_entry.get("file_name") or "")
                    ev = evidence_map.get((mod_uid, fn))
                    if ev:
                        if not f_entry.get("file_id") and ev.get("file_id"):
                            f_entry["file_id"] = ev["file_id"]
                        if f_entry.get("file_size") is None and ev.get("file_size") is not None:
                            f_entry["file_size"] = ev["file_size"]
                        if not f_entry.get("md5_hash") and ev.get("md5_hash"):
                            f_entry["md5_hash"] = ev["md5_hash"]
            else:
                fn = str(mod.get("file_name") or "")
                ev = evidence_map.get((mod_uid, fn))
                if ev:
                    if not mod.get("file_id") and ev.get("file_id"):
                        mod["file_id"] = ev["file_id"]
                    if mod.get("file_size") is None and ev.get("file_size") is not None:
                        mod["file_size"] = ev["file_size"]
                    if not mod.get("md5_hash") and ev.get("md5_hash"):
                        mod["md5_hash"] = ev["md5_hash"]

    def _resolve_imported_states(
        self,
        game_name: str,
        states: list[dict[str, Any]],
        *,
        source_format: str = "",
        local_candidates: list[dict[str, Any]] | None = None,
    ) -> dict[str, str]:
        identity_svc = ProviderIdentityService(self.db)
        local_file_owners: dict[str, str] = {}
        for mod in local_candidates or ():
            owner_uid = str(mod.get("mod_uid") or "")
            files = mod.get("files")
            if isinstance(files, list) and files:
                for f_entry in files:
                    fn = str(f_entry.get("file_name") or "")
                    if fn and owner_uid:
                        local_file_owners[fn] = owner_uid
            else:
                fn = str(mod.get("file_name") or "")
                if fn and owner_uid:
                    local_file_owners[fn] = owner_uid

        id_map: dict[str, str] = {}
        for state in states:
            orig_uid = str(state.pop("_original_mod_uid", None) or "")
            requested_fn = str(state.pop("requested_file_name", None) or "")
            was_ambiguous = bool(state.pop("ambiguous", False))
            mod_uid = str(state.get("mod_uid") or "")
            source = str(state.get("source") or "").strip().lower()
            provider_mod_id = str(state.get("provider_mod_id") or "").strip()

            verified_local_uid = False
            if mod_uid:
                try:
                    identity_svc.require(game_name, mod_uid)
                    verified_local_uid = True
                except KeyError, LookupError, ValueError:
                    state["mod_uid"] = None

            if not verified_local_uid:
                if provider_mod_id and source in _PROVIDER_SOURCE_VALUES:
                    state["mod_uid"] = self.db.identities.get_or_create(
                        ProviderModReference(game_name, ModSourceType(source), provider_mod_id)
                    ).mod_uid
                else:
                    state["mod_uid"] = self.db.identities.get_or_create_offsite_reference(
                        game_name, json.dumps(["profile_item", state.get("source"), state["name"]])
                    ).mod_uid
            elif (
                source_format == "dmm"
                and is_unresolved_reference(str(state.get("file_name") or ""))
                and orig_uid
                and orig_uid == mod_uid
                and not was_ambiguous
                and requested_fn
                and local_file_owners.get(requested_fn) in (None, mod_uid)
            ):
                # Preserve exact local filename for same-database native exports
                # where the owner identity already exists locally and no other mod owns it.
                state["file_name"] = requested_fn

            resolved_uid = str(state["mod_uid"])
            if orig_uid:
                id_map[orig_uid] = resolved_uid
        return id_map

    def _resolve_relationship_mod_uid(
        self,
        domain: str,
        *,
        mod_uid: str,
        source: str,
        provider_mod_id: str,
        id_map: dict[str, str],
        identity_svc: ProviderIdentityService,
    ) -> str | None:
        if mod_uid and mod_uid in id_map:
            return id_map[mod_uid]
        if mod_uid:
            try:
                identity_svc.require(domain, mod_uid)
                return mod_uid
            except KeyError, LookupError, ValueError:
                logger.debug(
                    "Relationship mod_uid '%s' not found locally in '%s'; trying provider ref",
                    mod_uid,
                    domain,
                )
        if provider_mod_id and source in _PROVIDER_SOURCE_VALUES:
            return self.db.identities.get_or_create(
                ProviderModReference(domain, ModSourceType(source), provider_mod_id)
            ).mod_uid
        return None

    def _persist_imported_relationships(
        self,
        domain: str,
        profile_id: str,
        result: ImportResult,
        id_map: dict[str, str],
    ) -> None:
        """Persist imported deploy orders, plugin load orders, overwrites, and recipes."""
        identity_svc = ProviderIdentityService(self.db)

        if result.deploy_orders and hasattr(self.db, "deploy_order"):
            dedup_orders: dict[str, tuple[str, str, int, int]] = {}
            for row in result.deploy_orders:
                resolved = self._resolve_relationship_mod_uid(
                    domain,
                    mod_uid=str(row.get("mod_uid") or ""),
                    source=str(row.get("source") or ""),
                    provider_mod_id=str(row.get("provider_mod_id") or ""),
                    id_map=id_map,
                    identity_svc=identity_svc,
                )
                if resolved is None:
                    result.warnings.append(
                        f"Skipped deploy order entry for unresolved mod "
                        f"'{row.get('mod_uid') or row.get('provider_mod_id')}'"
                    )
                    continue
                dedup_orders[resolved] = (
                    resolved,
                    str(row.get("tier") or "BODY"),
                    int(row.get("tier_index") or 0),
                    int(row["order_index"]),
                )
            if dedup_orders:
                self.db.deploy_order.set_batch_mod_orders(
                    domain, profile_id, list(dedup_orders.values())
                )

        if (
            result.plugin_load_orders
            and hasattr(self.db, "deploy_order")
            and hasattr(self.db.deploy_order, "set_plugin_load_orders")
        ):
            plugin_entries: list[tuple[str, int, int, str | None, str]] = []
            for row in result.plugin_load_orders:
                raw_uid = str(row.get("mod_uid") or "")
                raw_pid = str(row.get("provider_mod_id") or "")
                resolved_opt: str | None = None
                if raw_uid or raw_pid:
                    resolved_opt = self._resolve_relationship_mod_uid(
                        domain,
                        mod_uid=raw_uid,
                        source=str(row.get("source") or ""),
                        provider_mod_id=raw_pid,
                        id_map=id_map,
                        identity_svc=identity_svc,
                    )
                    if resolved_opt is None:
                        result.warnings.append(
                            f"Plugin load order entry '{row['plugin_name']}' imported without "
                            f"local owner reference"
                        )
                plugin_entries.append(
                    (
                        str(row["plugin_name"]),
                        int(row["load_index"]),
                        1 if row.get("enabled", True) else 0,
                        resolved_opt,
                        str(row.get("tier") or "BODY"),
                    )
                )
            if plugin_entries:
                self.db.deploy_order.set_plugin_load_orders(domain, profile_id, plugin_entries)

        if result.overwrites and hasattr(self.db, "overwrites"):
            for row in result.overwrites:
                dom_uid = self._resolve_relationship_mod_uid(
                    domain,
                    mod_uid=str(row.get("dominant_mod_uid") or ""),
                    source=str(row.get("dominant_source") or ""),
                    provider_mod_id=str(row.get("dominant_provider_mod_id") or ""),
                    id_map=id_map,
                    identity_svc=identity_svc,
                )
                sub_uid = self._resolve_relationship_mod_uid(
                    domain,
                    mod_uid=str(row.get("subordinate_mod_uid") or ""),
                    source=str(row.get("subordinate_source") or ""),
                    provider_mod_id=str(row.get("subordinate_provider_mod_id") or ""),
                    id_map=id_map,
                    identity_svc=identity_svc,
                )
                if dom_uid is None or sub_uid is None:
                    result.warnings.append(
                        "Skipped overwrite rule referencing an unresolved local identity"
                    )
                    continue
                self.db.overwrites.set_mod_overwrite(
                    domain,
                    profile_id,
                    dom_uid,
                    sub_uid,
                    dominant_component=str(row.get("dominant_component") or ""),
                    subordinate_component=str(row.get("subordinate_component") or ""),
                )

        if result.recipes and hasattr(self.db, "recipes"):
            for row in result.recipes:
                resolved = self._resolve_relationship_mod_uid(
                    domain,
                    mod_uid=str(row.get("mod_uid") or ""),
                    source=str(row.get("source") or ""),
                    provider_mod_id=str(row.get("provider_mod_id") or ""),
                    id_map=id_map,
                    identity_svc=identity_svc,
                )
                if resolved is None:
                    result.warnings.append(
                        f"Skipped staging recipe for unresolved mod "
                        f"'{row.get('mod_uid') or row.get('provider_mod_id')}'"
                    )
                    continue
                payload = dict(row.get("recipe_data") or {})
                payload["game_id"] = domain
                payload["mod_uid"] = resolved
                payload["profile_id"] = profile_id
                payload["variant_key"] = str(row.get("variant_key") or "")
                payload["recipe_type"] = str(row.get("recipe_type") or "file_filter")
                if row.get("archive_hash") is not None:
                    payload["archive_hash"] = row["archive_hash"]
                if row.get("created_at"):
                    payload["created_at"] = int(row["created_at"])
                if row.get("updated_at"):
                    payload["updated_at"] = int(row["updated_at"])
                recipe = StagingRecipe.from_dict(payload)
                self.db.recipes.save_recipe(recipe)

    def _allocate_unique_profile_name(self, game_name: str, base_name: str) -> str:
        existing_names = {p["name"] for p in self.get_profiles(game_name)}
        final_name = base_name
        counter = 1
        while final_name in existing_names:
            final_name = f"{base_name} ({counter})"
            counter += 1
        return final_name

    def import_profile(self, game_name: str, file_path: str | Any) -> str:
        """Import a profile from a JSON, MO2, or archive file and return the imported profile_id."""
        new_profile_id, _ = self.import_profile_detailed(game_name, file_path)
        return new_profile_id

    def import_profile_detailed(
        self,
        game_name: str,
        file_path: str | Any,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> tuple[str, Any]:
        """Import a profile from any supported format and return (profile_id, ImportResult)."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Profile file not found: {path}")

        game_name = get_game_domain(game_name)
        with self.db.get_connection():
            candidates = self._load_import_candidates(game_name, local_mods)
            result = ProfileTranslationEngine.detect_and_parse(path, game_name, candidates)
            id_map = self._resolve_imported_states(
                game_name,
                result.states,
                source_format=result.source_format,
                local_candidates=candidates,
            )

            final_name = self._allocate_unique_profile_name(game_name, result.profile_name)
            result.profile_name = final_name

            new_profile_id = self._create_profile_with_unique_id(game_name, final_name)

            if result.states:
                self.db.profiles.save_profile_state(game_name, new_profile_id, result.states)

            self._persist_imported_relationships(game_name, new_profile_id, result, id_map)

        logger.info(
            "Imported profile '%s' (%s) [%s] with %d states (%d matched, %d missing) from %s",
            final_name,
            new_profile_id,
            result.source_format,
            len(result.states),
            result.matched_count,
            len(result.unmatched_mods),
            path,
        )
        return new_profile_id, result

    def import_profile_from_text(
        self,
        game_name: str,
        text: str,
        profile_name: str | None = None,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> tuple[str, Any]:
        """Import a profile from raw text (MO2 modlist, URL list, or JSON)."""
        game_name = get_game_domain(game_name)
        with self.db.get_connection():
            candidates = self._load_import_candidates(game_name, local_mods)
            result = ProfileTranslationEngine.detect_and_parse(
                text, game_name, candidates, profile_name=profile_name
            )
            id_map = self._resolve_imported_states(
                game_name,
                result.states,
                source_format=result.source_format,
                local_candidates=candidates,
            )

            final_name = self._allocate_unique_profile_name(game_name, result.profile_name)
            result.profile_name = final_name

            new_profile_id = self._create_profile_with_unique_id(game_name, final_name)

            if result.states:
                self.db.profiles.save_profile_state(game_name, new_profile_id, result.states)

            self._persist_imported_relationships(game_name, new_profile_id, result, id_map)

        logger.info(
            "Imported profile '%s' (%s) [%s] from text with %d states (%d matched, %d missing)",
            final_name,
            new_profile_id,
            result.source_format,
            len(result.states),
            result.matched_count,
            len(result.unmatched_mods),
        )
        return new_profile_id, result

    def _enrich_local_component_candidates(
        self, domain: str, local_mods: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Flatten local mods into component rows enriched with identity and archive evidence."""
        evidence_map = self._get_archive_evidence_map(domain)
        identities_repo = getattr(self.db, "identities", None)
        identity_cache: dict[str, tuple[str, str]] = {}

        def _get_identity_pair(uid: str) -> tuple[str, str]:
            if uid in identity_cache:
                return identity_cache[uid]
            pair = ("", "")
            if uid and identities_repo is not None and hasattr(identities_repo, "get"):
                ident = identities_repo.get(uid)
                if ident is not None and hasattr(ident, "source"):
                    pair = (
                        ident.source.value if hasattr(ident.source, "value") else str(ident.source),
                        str(getattr(ident, "provider_mod_id", "") or ""),
                    )
            identity_cache[uid] = pair
            return pair

        flattened: list[dict[str, Any]] = []
        for mod in local_mods:
            mod_uid = str(mod.get("mod_uid") or "")
            source = mod.get("source")
            provider_mod_id = mod.get("provider_mod_id")
            if mod_uid and (not source or provider_mod_id is None):
                src_val, pid_val = _get_identity_pair(mod_uid)
                if not source:
                    source = src_val
                if provider_mod_id is None:
                    provider_mod_id = pid_val
            files = mod.get("files") or [mod]
            for f_entry in files:
                fn = str(f_entry.get("file_name") or mod.get("active_file_name") or "")
                if not fn or not mod_uid:
                    continue
                ev = evidence_map.get((mod_uid, fn), {})
                flattened.append(
                    {
                        **mod,
                        **f_entry,
                        "mod_uid": mod_uid,
                        "file_name": fn,
                        "source": source or "",
                        "provider_mod_id": provider_mod_id or "",
                        "file_id": f_entry.get("file_id") or ev.get("file_id") or "",
                        "file_size": (
                            f_entry.get("file_size")
                            if f_entry.get("file_size") is not None
                            else ev.get("file_size")
                        ),
                        "md5_hash": f_entry.get("md5_hash") or ev.get("md5_hash") or "",
                    }
                )
        return flattened

    def _index_profile_states(
        self,
        domain: str,
        profile_id: str,
        local_mods: list[dict[str, Any]],
        *,
        raw_states: list[Any] | None = None,
    ) -> tuple[dict[tuple[str, str], dict[str, Any]], int]:
        """Index profile states by exact (mod_uid, file_name) and re-resolve structured refs."""
        if raw_states is None:
            rows = self.db.profiles.get_profile_states(domain, profile_id)
            state_dicts = [dict(r) for r in rows]
        else:
            state_dicts = [dict(r) for r in raw_states]

        by_component: dict[tuple[str, str], dict[str, Any]] = {}
        unresolved_rows: list[dict[str, Any]] = []
        for row in state_dicts:
            fn = str(row.get("file_name") or "")
            uid = str(row.get("mod_uid") or "")
            if is_unresolved_reference(fn):
                unresolved_rows.append(row)
                continue
            if uid and fn:
                try:
                    uid = normalize_mod_uid(uid)
                except ValueError:
                    uid = str(row.get("mod_uid") or "")
                by_component[(uid, fn)] = row

        unresolved_count = 0
        if unresolved_rows:
            candidates = self._enrich_local_component_candidates(domain, local_mods)
            for row in unresolved_rows:
                matched = resolve_structured_reference(row, candidates, domain)
                if matched is not None:
                    comp_key = (str(matched["mod_uid"]), str(matched["file_name"]))
                    if comp_key not in by_component:
                        by_component[comp_key] = {
                            **row,
                            "mod_uid": comp_key[0],
                            "file_name": comp_key[1],
                        }
                else:
                    unresolved_count += 1

        return by_component, unresolved_count

    @staticmethod
    def _profile_version(active: str, statuses: dict[str, str]) -> str:
        """Use the same archive for profile previews and loadout changes."""
        enabled = (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
        if statuses.get(active) in enabled:
            return active
        staged = active
        for name, status in statuses.items():
            if not name or name == active:
                continue
            if status in enabled:
                return name
            if staged == active and status in (ModStatus.DISABLED, ModStatus.STAGED):
                staged = name
        return staged

    def project_profile_mods(
        self,
        game_name: str,
        profile_id: str,
        mods: list[dict[str, Any]],
        *,
        draft_states: dict[Any, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Project saved profile states onto scanned local mods matching (mod_uid, file_name)."""
        domain = get_game_domain(game_name)
        state_by_component, _ = self._index_profile_states(domain, profile_id, mods)

        projected: list[dict[str, Any]] = []
        for mod in mods:
            mod_copy = dict(mod)
            mod_uid = str(mod_copy.get("mod_uid") or "")
            raw_files = mod_copy.get("files", [])
            files = [dict(f_entry) for f_entry in raw_files]
            for f_entry in files:
                fn = str(f_entry.get("file_name") or "")
                if draft_states and (mod_uid, fn) in draft_states:
                    f_entry["status"] = draft_states[(mod_uid, fn)]
                elif draft_states and fn in draft_states:
                    f_entry["status"] = draft_states[fn]
                else:
                    st = state_by_component.get((mod_uid, fn))
                    f_entry["status"] = (
                        st.get("status", ModStatus.DOWNLOADED) if st else ModStatus.DOWNLOADED
                    )
            mod_copy["files"] = files

            active_fn = str(mod_copy.get("active_file_name") or "")
            if mod_copy.get("source") == ModSourceType.OFFSITE and len(files) > 1:
                selected = self._profile_version(
                    active_fn, {f["file_name"]: f["status"] for f in files}
                )
                if selected != active_fn:
                    active_fn = selected
                    chosen = next(f for f in files if f["file_name"] == selected)
                    mod_copy["active_file_name"] = selected
                    mod_copy["local_version"] = chosen.get("local_version", "")
                    mod_copy["version"] = chosen.get("version", "")
                    for f in files:
                        f["active_file_name"] = selected
            if draft_states and (mod_uid, active_fn) in draft_states:
                mod_copy["active_status"] = draft_states[(mod_uid, active_fn)]
            elif draft_states and active_fn in draft_states:
                mod_copy["active_status"] = draft_states[active_fn]
            else:
                active_st = state_by_component.get((mod_uid, active_fn))
                mod_copy["active_status"] = (
                    active_st.get("status", ModStatus.DOWNLOADED)
                    if active_st
                    else ModStatus.DOWNLOADED
                )

            mod_copy["status"] = format_aggregate_mod_status(files)
            projected.append(mod_copy)

        return projected

    def preview_profile_switch(
        self,
        game_name: str,
        profile_id: str,
        local_mods: list[dict[str, Any]] | None = None,
        *,
        mod_manager: Any | None = None,
    ) -> dict[str, Any]:
        """Preview pending profile switch changes using the same delta solver as activation."""
        domain = get_game_domain(game_name)
        mgr = mod_manager or self._manager
        if local_mods is None:
            if mgr is None:
                raise ValueError("local_mods or manager is required to preview profile switch")
            resolved_local_mods: list[dict[str, Any]] = list(mgr.get_local_mods(domain))
        else:
            resolved_local_mods = local_mods

        active_prof = self.get_active_profile(domain)
        current_pid = (
            str(active_prof.get("profile_id") or active_prof.get("id"))
            if active_prof
            else "default"
        )
        plugin = plugin_registry.find_plugin(domain)
        deploy_svc = getattr(mgr, "deploy_order_service", None) if mgr is not None else None
        if deploy_svc is None:
            deploy_svc = DeployOrderService(self.db, mgr)
        current_orders_map = self._load_profile_order_map(
            domain, game_name, current_pid, plugin, deploy_svc
        )
        target_orders_map = self._load_profile_order_map(
            domain, game_name, profile_id, plugin, deploy_svc
        )
        raw_states = self.db.profiles.get_profile_states(domain, profile_id)
        state_by_component, unresolved_count = self._index_profile_states(
            domain, profile_id, resolved_local_mods, raw_states=raw_states
        )
        delta = self._compute_loadout_delta(
            domain,
            profile_id,
            current_pid,
            {},
            resolved_local_mods,
            plugin,
            deploy_svc,
            current_orders_map,
            target_orders_map,
            state_by_component=state_by_component,
        )
        active_file_by_mod = {
            str(g.get("mod_uid") or ""): str(g.get("active_file_name") or "")
            for g in resolved_local_mods
        }
        version_changes: list[tuple[str, str, str, str]] = []
        for mod_uid, title, target_file in delta.to_enable:
            prev_file = active_file_by_mod.get(mod_uid, "")
            if prev_file and target_file and prev_file != target_file:
                version_changes.append((mod_uid, title, prev_file, target_file))

        return {
            "enable_count": len(delta.to_enable),
            "disable_count": len(delta.to_disable),
            "stage_count": len(delta.to_stage),
            "reorder_count": len(delta.to_reorder),
            "to_enable": list(delta.to_enable),
            "to_disable": list(delta.to_disable),
            "version_changes": version_changes,
            "unresolved_count": unresolved_count,
        }

    def apply_profile_loadout(
        self,
        game_name: str,
        profile_id: str,
        mod_manager: Any,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Applies a saved profile loadout to disk using differential deployment.

        Computes delta between current deployment and target profile states,
        avoiding redundant unlinking/relinking of unmodified mods and preserving
        extraction caches in staging/ without destructive unstaging.
        """
        domain = get_game_domain(game_name)
        mgr = getattr(self, "_manager", None) or mod_manager
        with hold_deployment_lock(domain, manager=mgr, db=self.db):
            return self._apply_profile_loadout_locked(
                game_name,
                profile_id,
                mod_manager,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

    def _load_profile_order_map(
        self,
        domain: str,
        game_name: str,
        profile_id: str,
        plugin: Any,
        deploy_svc: Any,
    ) -> dict[str, tuple[str, int]]:
        """Fetch (tier, order_index) mappings for a profile, populating missing entries."""
        rows = (
            self.db.deploy_order.get_ordered_mods(domain, profile_id)
            if hasattr(self.db, "deploy_order")
            else []
        )
        if not rows and hasattr(self.db, "deploy_order") and domain != game_name:
            rows = self.db.deploy_order.get_ordered_mods(game_name, profile_id)

        orders_map = {
            str(r["mod_uid"]): (
                str(r["tier"]) if "tier" in r.keys() and r["tier"] else "BODY",
                int(r["order_index"]),
            )
            for r in rows
        }
        if (
            not orders_map
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
        ):
            try:
                items = deploy_svc.get_ordered_mods(
                    domain, profile_id=profile_id, populate_missing=True
                )
                for it in items:
                    if it.get("order_index") is not None:
                        orders_map[str(it["mod_uid"])] = (
                            str(it.get("tier") or "BODY"),
                            int(it["order_index"]),
                        )
            except Exception as err:
                logger.debug("Failed resolving ordered mods for profile '%s': %s", profile_id, err)
        return orders_map

    def _capture_bethesda_file_snapshot(
        self, plugin: Any, deploy_svc: Any | None = None
    ) -> _BethesdaFileSnapshot | None:
        if not (
            plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and getattr(plugin.deploy_order, "is_bethesda_strategy", False)
        ):
            return None
        from dunamodmanager.core.services.bethesda.plugins_txt_service import (
            _REVISION_SIDECAR_FILENAME,
            PluginsTxtSyncService,
        )

        sync_svc = PluginsTxtSyncService(self.db, deploy_order_service=deploy_svc)
        snap = _BethesdaFileSnapshot(sync_service=sync_svc)
        candidate_paths: list[tuple[Path, bool]] = []
        txt_path = sync_svc.get_plugins_txt_path(plugin)
        lo_path = sync_svc.get_loadorder_txt_path(plugin)
        if txt_path is not None:
            candidate_paths.append((txt_path, True))
        if lo_path is not None:
            candidate_paths.append((lo_path, True))
        jdir = (
            txt_path.parent
            if txt_path is not None
            else (lo_path.parent if lo_path is not None else None)
        )
        if jdir is not None:
            candidate_paths.append((jdir / _REVISION_SIDECAR_FILENAME, False))

        seen: set[Path] = set()
        for path, capture_backups in candidate_paths:
            if path in seen:
                continue
            seen.add(path)
            if path.is_file():
                try:
                    raw = path.read_bytes()
                    backups = snapshot_file_backups(path) if capture_backups else None
                except OSError as err:
                    logger.warning(
                        "Failed snapshotting Bethesda list file %s before profile switch: %s",
                        path,
                        err,
                    )
                    raise
                snap.files.append((path, True, raw, backups))
            else:
                snap.files.append((path, False, None, None))

        if getattr(plugin.deploy_order, "sync_file_timestamps", False):
            data_dir = sync_svc.get_data_dir(plugin)
            if data_dir.is_dir():
                try:
                    for entry in data_dir.iterdir():
                        if entry.suffix.lower() not in (".esm", ".esp", ".esl"):
                            continue
                        if entry.is_file() or entry.is_symlink():
                            st = entry.stat()
                            snap.timestamps.append((entry, st.st_atime, st.st_mtime))
                except OSError as err:
                    logger.warning(
                        "Failed snapshotting legacy plugin timestamps in %s: %s",
                        data_dir,
                        err,
                    )
                    raise
        return snap

    def _restore_and_verify_bethesda_snapshot(
        self,
        snapshot: _LoadoutSnapshot,
        rollback_errors: list[str],
    ) -> None:
        b_snap = snapshot.bethesda_file_snapshot
        if b_snap is None:
            return
        for path, existed, content, backups in b_snap.files:
            try:
                if existed and content is not None:
                    atomic_write_bytes(path, content)
                else:
                    path.unlink(missing_ok=True)
                    fsync_directory(path.parent)
                if backups is not None:
                    restore_file_backups(path, backups)
            except OSError as err:
                rollback_errors.append(f"Bethesda file restore failed for '{path}': {err}")
                logger.error("Failed restoring Bethesda file %s during rollback: %s", path, err)

        for ts_path, orig_atime, orig_mtime in b_snap.timestamps:
            if not (ts_path.is_file() or ts_path.is_symlink()):
                continue
            try:
                os.utime(ts_path, (orig_atime, orig_mtime))
            except OSError as err:
                rollback_errors.append(f"Legacy timestamp restore failed for '{ts_path}': {err}")
                logger.error("Failed restoring timestamp for %s during rollback: %s", ts_path, err)

        # Verify restored files match exact pre-switch state
        for path, existed, content, _backups in b_snap.files:
            try:
                if existed:
                    if not path.is_file() or path.read_bytes() != content:
                        rollback_errors.append(f"Restored file verification failed for '{path}'")
                elif path.exists() or path.is_symlink():
                    rollback_errors.append(
                        f"Expected absent file still present after rollback: '{path}'"
                    )
            except OSError as err:
                rollback_errors.append(f"File verification error for '{path}': {err}")

        # Verify restored legacy timestamps
        for ts_path, _orig_atime, orig_mtime in b_snap.timestamps:
            if not (ts_path.is_file() or ts_path.is_symlink()):
                continue
            try:
                actual_mtime = ts_path.stat().st_mtime
                if abs(actual_mtime - orig_mtime) > 0.01:
                    rollback_errors.append(f"Restored timestamp mismatch for '{ts_path}'")
            except OSError as err:
                rollback_errors.append(f"Timestamp verification error for '{ts_path}': {err}")

        # Verify both source and target plugin_load_order rows match captured snapshots
        if snapshot.has_order_snapshots and hasattr(self.db.deploy_order, "get_plugin_load_orders"):
            for prof_id, order_snap in (
                (snapshot.current_pid, snapshot.current_order_snapshot),
                (snapshot.profile_id, snapshot.target_order_snapshot),
            ):
                if order_snap is None or "plugin_rows" not in order_snap:
                    continue
                try:
                    expected = sorted(
                        (
                            str(r[0]).casefold(),
                            int(r[1]),
                            int(r[2]),
                            str(r[3]) if r[3] is not None else None,
                            str(r[4]),
                        )
                        for r in order_snap["plugin_rows"]
                    )
                    actual = sorted(
                        (
                            str(r["plugin_name"]).casefold(),
                            int(r["load_index"]),
                            int(r["enabled"]),
                            str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                            str(r["tier"] or "BODY"),
                        )
                        for r in self.db.deploy_order.get_plugin_load_orders(
                            snapshot.domain, prof_id
                        )
                    )
                    if actual != expected:
                        rollback_errors.append(
                            f"Restored plugin_load_order mismatch for profile '{prof_id}'"
                        )
                except Exception as err:
                    logger.error("plugin_load_order verification error for '%s': %s", prof_id, err)
                    rollback_errors.append(
                        f"plugin_load_order verification error for '{prof_id}': {err}"
                    )

        # Verify active profile pointer matches pre-switch state
        if snapshot.prior_active_pid is not None and hasattr(self.db, "profiles"):
            try:
                active = self.db.profiles.get_active_profile(snapshot.domain)
                active_pid = (
                    str(active["profile_id"])
                    if active is not None and "profile_id" in active.keys()
                    else None
                )
                if active_pid != str(snapshot.prior_active_pid):
                    rollback_errors.append(
                        f"Active profile mismatch after rollback (expected "
                        f"'{snapshot.prior_active_pid}', got '{active_pid}')"
                    )
            except Exception as err:
                logger.error("Active profile verification error for '%s': %s", snapshot.domain, err)
                rollback_errors.append(f"Active profile verification error: {err}")

    def _capture_loadout_snapshot(
        self,
        domain: str,
        game_name: str,
        profile_id: str,
        plugin: Any,
        deploy_svc: Any,
    ) -> _LoadoutSnapshot:
        """Capture pre-switch DB state and order maps for execution and rollback."""
        active_prof = self.get_active_profile(domain)
        prior_active_pid: str | None = (
            str(active_prof.get("profile_id") or active_prof.get("id")) if active_prof else None
        )
        current_pid = prior_active_pid or "default"

        has_order_snapshots = hasattr(self.db, "deploy_order") and hasattr(
            self.db.deploy_order, "snapshot_profile_orders"
        )
        current_order_snapshot = (
            self.db.deploy_order.snapshot_profile_orders(domain, current_pid)
            if has_order_snapshots
            else None
        )
        target_order_snapshot = (
            self.db.deploy_order.snapshot_profile_orders(domain, profile_id)
            if has_order_snapshots and str(profile_id) != current_pid
            else None
        )

        current_profile_existed = False
        current_profile_states_snapshot: list[dict[str, Any]] | None = None
        if hasattr(self.db, "profiles") and hasattr(self.db.profiles, "get_profile_states"):
            existing_profs = self.db.profiles.get_profiles(domain)
            if isinstance(existing_profs, list):
                current_profile_existed = any(
                    str(p["profile_id"]) == current_pid for p in existing_profs
                )
                if current_profile_existed:
                    raw_states = self.db.profiles.get_profile_states(domain, current_pid)
                    if isinstance(raw_states, list):
                        current_profile_states_snapshot = [
                            {
                                "mod_uid": str(r["mod_uid"]),
                                "file_name": str(r["file_name"]),
                                "status": str(r["status"]),
                            }
                            for r in raw_states
                        ]

        target_orders_map = self._load_profile_order_map(
            domain, game_name, profile_id, plugin, deploy_svc
        )
        current_orders_map = self._load_profile_order_map(
            domain, game_name, current_pid, plugin, deploy_svc
        )
        bethesda_file_snapshot = self._capture_bethesda_file_snapshot(plugin, deploy_svc)

        return _LoadoutSnapshot(
            domain=domain,
            profile_id=profile_id,
            current_pid=current_pid,
            prior_active_pid=prior_active_pid,
            has_order_snapshots=has_order_snapshots,
            current_order_snapshot=current_order_snapshot,
            target_order_snapshot=target_order_snapshot,
            current_profile_existed=current_profile_existed,
            current_profile_states_snapshot=current_profile_states_snapshot,
            current_orders_map=current_orders_map,
            target_orders_map=target_orders_map,
            bethesda_file_snapshot=bethesda_file_snapshot,
        )

    def _compute_loadout_delta(
        self,
        domain: str,
        profile_id: str,
        current_pid: str,
        profile_states: dict[str, Any],
        local_mods: list[dict[str, Any]],
        plugin: Any,
        deploy_svc: Any,
        current_orders_map: dict[str, tuple[str, int]],
        target_orders_map: dict[str, tuple[str, int]],
        *,
        state_by_component: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> _LoadoutDelta:
        """Compute differential disable, stage, enable, and reorder lists."""
        if state_by_component is None:
            state_by_component, _ = self._index_profile_states(
                domain,
                profile_id,
                local_mods,
                raw_states=list(profile_states.values()) if profile_states else None,
            )
        delta = _LoadoutDelta()
        recipes_by_mod: dict[str, list[StagingRecipe]] = {}
        for recipe in self.db.recipes.list_recipes_for_game(domain):
            recipes_by_mod.setdefault(recipe.mod_uid, []).append(recipe)

        def _get_effective_recipe(
            pid: str, mid: str, m_title: str, m_file: str
        ) -> StagingRecipe | None:
            return self.db.recipes.resolve_from_candidates(
                recipes_by_mod.get(mid, ()), profile_id=pid, title=m_title, file_name=m_file
            )

        def _mod_is_orderable(mid: str, mod_title: str) -> bool:
            if hasattr(deploy_svc, "has_orderable_files"):
                st_dir = get_mod_staging_dir(domain, str(mid), mod_title)
                if st_dir and st_dir.is_dir():
                    return bool(
                        deploy_svc.has_orderable_files(
                            domain, str(mid), title=mod_title, staging_dir=st_dir
                        )
                    )
            return True

        for group in local_mods:
            mod_uid = str(group.get("mod_uid", ""))
            title = str(group.get("title", ""))
            active_file = str(group.get("active_file_name") or "")
            names = [active_file]
            names.extend(str(f.get("file_name") or "") for f in group.get("files", []))
            statuses = {
                name: state_by_component.get((mod_uid, name), {}).get(
                    "status", ModStatus.DOWNLOADED
                )
                for name in names
            }
            target_file = self._profile_version(active_file, statuses)
            target_status = statuses[target_file]

            current_status = str(group.get("active_status") or ModStatus.DOWNLOADED)
            current_active = current_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            target_active = target_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            version_changed = bool(target_file and target_file != active_file)
            if current_active:
                delta.previously_enabled.add((mod_uid, title, active_file))

            rec_curr = _get_effective_recipe(current_pid, mod_uid, title, active_file)
            rec_target = _get_effective_recipe(profile_id, mod_uid, title, target_file)
            fp_curr = str(recipe_content_fingerprint(rec_curr))
            fp_target = str(recipe_content_fingerprint(rec_target))
            recipe_changed = fp_curr != fp_target
            if target_file:
                delta.recipe_fingerprints[(mod_uid, title, target_file)] = (fp_curr, fp_target)

            if target_active and not current_active:
                if recipe_changed:
                    delta.to_stage.append((mod_uid, title, target_file))
                delta.to_enable.append((mod_uid, title, target_file))
            elif current_active and not target_active:
                delta.to_disable.append((mod_uid, title, active_file))
                if target_status in (ModStatus.DISABLED, ModStatus.STAGED) and (
                    recipe_changed or version_changed
                ):
                    delta.to_stage.append((mod_uid, title, target_file))
            elif current_active and target_active:
                if version_changed:
                    delta.to_disable.append((mod_uid, title, active_file))
                    delta.to_enable.append((mod_uid, title, target_file))
                elif recipe_changed:
                    delta.to_stage.append((mod_uid, title, target_file))
                    delta.to_enable.append((mod_uid, title, target_file))
                elif (
                    plugin and getattr(plugin, "deploy_order", None) and plugin.deploy_order.enabled
                ):
                    if current_orders_map.get(str(mod_uid)) != target_orders_map.get(str(mod_uid)):
                        if not _mod_is_orderable(mod_uid, title):
                            continue
                        if plugin.deploy_order.uses_prefix_rename and not getattr(
                            plugin.deploy_order, "is_sequential_strategy", False
                        ):
                            old_order = current_orders_map.get(str(mod_uid))
                            new_order = target_orders_map.get(str(mod_uid))
                            old_t = old_order[0] if old_order else None
                            old_i = old_order[1] if old_order else None
                            new_t = new_order[0] if new_order else None
                            new_i = new_order[1] if new_order else None
                            old_pfx = (
                                plugin.deploy_order.format_tier_prefix(old_t, old_i)
                                if old_i is not None
                                else ""
                            )
                            new_pfx = (
                                plugin.deploy_order.format_tier_prefix(new_t, new_i)
                                if new_i is not None
                                else ""
                            )
                            if old_pfx != new_pfx:
                                delta.to_reorder.append((mod_uid, title, target_file))
                        else:
                            delta.to_reorder.append((mod_uid, title, target_file))
            elif (
                target_status in (ModStatus.DISABLED, ModStatus.STAGED)
                and current_status == ModStatus.DOWNLOADED
            ):
                delta.to_stage.append((mod_uid, title, target_file))
            elif target_status in (ModStatus.DISABLED, ModStatus.STAGED) and (
                recipe_changed or version_changed
            ):
                delta.to_stage.append((mod_uid, title, target_file))

        self._compute_physical_winner_reconciliations(
            domain=domain,
            profile_id=profile_id,
            current_pid=current_pid,
            local_mods=local_mods,
            profile_states=profile_states,
            plugin=plugin,
            delta=delta,
            state_by_component=state_by_component,
        )

        return delta

    def _compute_physical_winner_reconciliations(
        self,
        *,
        domain: str,
        profile_id: str,
        current_pid: str,
        local_mods: list[dict[str, Any]],
        profile_states: dict[str, Any],
        plugin: Any,
        delta: _LoadoutDelta,
        state_by_component: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> None:
        """Identify active mods whose effective physical overwrite winner changes on switch."""
        if (
            str(profile_id) == str(current_pid)
            or not hasattr(self.db, "overwrites")
            or not plugin
            or not getattr(plugin, "deployment_root", None)
            or not plugin.deployment_root.is_dir()
        ):
            return

        def _norm_rules(rows: Any) -> set[tuple[str, str, str, str]]:
            return {
                (
                    str(r["dominant_mod_uid"]),
                    str(r["subordinate_mod_uid"]),
                    str(r["dominant_component"] or ""),
                    str(r["subordinate_component"] or ""),
                )
                for r in rows
            }

        source_rows = self.db.overwrites.get_mod_overwrites(domain, current_pid)
        target_rows = self.db.overwrites.get_mod_overwrites(domain, profile_id)
        if _norm_rules(source_rows) == _norm_rules(target_rows):
            return

        skip_triples = set(delta.to_disable) | set(delta.to_stage) | set(delta.to_enable)
        stay_enabled: list[tuple[str, str, str, Path]] = []
        for group in local_mods:
            mod_uid = str(group.get("mod_uid", ""))
            title = str(group.get("title", ""))
            active_file = str(group.get("active_file_name") or "")
            triple = (mod_uid, title, active_file)
            if triple in skip_triples:
                continue
            current_status = str(group.get("active_status") or ModStatus.DOWNLOADED)
            state_entry = (
                state_by_component.get((mod_uid, active_file))
                if state_by_component is not None
                else profile_states.get(active_file)
            )
            target_status = (
                state_entry.get("status", ModStatus.DOWNLOADED)
                if state_entry
                else ModStatus.DOWNLOADED
            )
            if current_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL) and target_status in (
                ModStatus.ENABLED,
                ModStatus.ACTIVE_TOOL,
            ):
                s_dir = get_mod_staging_dir(domain, mod_uid, title, file_name=active_file)
                if s_dir.exists() and s_dir.is_dir() and not s_dir.is_symlink():
                    stay_enabled.append((mod_uid, title, active_file, s_dir))

        if len(stay_enabled) < 2:
            return

        path_providers: dict[tuple[str, str], list[tuple[ModComponent, str, str, str, Path]]] = {}
        all_components: list[ModComponent] = []
        for mod_uid, title, active_file, s_dir in stay_enabled:
            manifest_path = s_dir / ".dmm_manifest.json"
            if not os.path.lexists(manifest_path):
                continue
            manifest = DeploymentManifest.load(manifest_path)
            if manifest is None:
                continue
            comp = ModComponent(mod_uid, s_dir.name)
            all_components.append(comp)
            for rec in manifest.deployed_files:
                t_root = getattr(rec, "target_root", None) or "game_root"
                rel_fold = PurePosixPath(rec.rel_path).as_posix().casefold()
                path_providers.setdefault((t_root, rel_fold), []).append(
                    (comp, mod_uid, title, active_file, s_dir)
                )

        contested = {k: v for k, v in path_providers.items() if len({p[4] for p in v}) >= 2}
        if not contested:
            return

        source_graph = self.db.overwrites.snapshot(domain, current_pid, all_components)
        target_graph = self.db.overwrites.snapshot(domain, profile_id, all_components)

        def _pick_winner(graph: Any, providers: list[tuple[ModComponent, str, str, str, Path]]):
            uid_list = list(dict.fromkeys(p[1] for p in providers))
            comp_list = list(dict.fromkeys(p[0].key for p in providers))
            winner = graph.resolve_winner(uid_list)
            if not winner and len(comp_list) > 1:
                winner = graph.resolve_winner(comp_list)
            return winner

        target_changed_dirs: dict[Path, tuple[str, str, str, Path]] = {}
        target_winners: set[Path] = set()
        source_winners: set[Path] = set()
        for providers in contested.values():
            src_w = _pick_winner(source_graph, providers)
            tgt_w = _pick_winner(target_graph, providers)
            if src_w == tgt_w:
                continue
            for comp, mod_uid, title, active_file, s_dir in providers:
                target_changed_dirs[s_dir] = (mod_uid, title, active_file, s_dir)
                if tgt_w in (mod_uid, comp.key):
                    target_winners.add(s_dir)
                if src_w in (mod_uid, comp.key):
                    source_winners.add(s_dir)

        if not target_changed_dirs:
            return

        subordinates = [
            (*entry, True)
            for s_dir, entry in target_changed_dirs.items()
            if s_dir not in target_winners
        ]
        winners = [
            (*entry, False)
            for s_dir, entry in target_changed_dirs.items()
            if s_dir in target_winners
        ]
        delta.to_reconcile.extend(winners + subordinates)

        rb_subordinates = [
            (*entry, True)
            for s_dir, entry in target_changed_dirs.items()
            if s_dir not in source_winners
        ]
        rb_winners = [
            (*entry, False)
            for s_dir, entry in target_changed_dirs.items()
            if s_dir in source_winners
        ]
        delta.rollback_reconcile.extend(rb_winners + rb_subordinates)

    def _capture_restage_snapshots(
        self,
        domain: str,
        current_pid: str,
        profile_id: str,
        delta: _LoadoutDelta,
        txn_snapshot_dir: Path,
    ) -> dict[tuple[str, str, str], _CapturedStagingSnapshot]:
        """Snapshot outgoing staged trees so edits survive rollback and switching."""
        captured: dict[tuple[str, str, str], _CapturedStagingSnapshot] = {}
        if not delta.to_stage:
            return captured
        staging_root = config.get_game_staging_dir(domain)
        staging_root_resolved = staging_root.resolve()
        for triple in delta.to_stage:
            mod_uid, title, target_file = triple
            if not target_file:
                continue
            staging_dir = get_mod_staging_dir(domain, mod_uid, title, file_name=target_file)
            if not staging_dir.exists() or not staging_dir.is_dir() or staging_dir.is_symlink():
                continue
            if not staging_dir.resolve().is_relative_to(staging_root_resolved):
                continue
            marker = staging_dir / ".dmm_staged"
            if marker.is_file():
                try:
                    staged_name = marker.read_text(encoding="utf-8").strip()
                except OSError as err:
                    logger.debug("Failed reading .dmm_staged for %s: %s", staging_dir, err)
                    staged_name = target_file
                if staged_name and staged_name != target_file:
                    continue
            fp_curr, fp_target = delta.recipe_fingerprints.get(triple, ("", ""))
            snap_key = f"{_hash_snapshot_key(mod_uid)}_{_hash_snapshot_key(target_file)}"
            rb_dir = txn_snapshot_dir / snap_key / "files"
            rb_dir.parent.mkdir(parents=True, exist_ok=True)
            _copy_tree_without_manifest(staging_dir, rb_dir)

            target_snap_files: Path | None = None
            if str(profile_id) != str(current_pid):
                saved_dir = _persistent_profile_snapshot_dir(
                    domain, profile_id, mod_uid, target_file
                )
                meta_path = saved_dir / "meta.json"
                files_dir = saved_dir / "files"
                if meta_path.is_file() and files_dir.is_dir() and not files_dir.is_symlink():
                    try:
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError) as err:
                        logger.debug(
                            "Ignoring unreadable profile staging snapshot %s: %s",
                            meta_path,
                            err,
                        )
                        meta = None
                    if (
                        isinstance(meta, dict)
                        and meta.get("recipe_fingerprint") == fp_target
                        and meta.get("file_name") == target_file
                    ):
                        target_snap_files = files_dir

            captured[triple] = _CapturedStagingSnapshot(
                mod_uid=mod_uid,
                title=title,
                file_name=target_file,
                staging_dir=staging_dir,
                rollback_files_dir=rb_dir,
                outgoing_recipe_fp=fp_curr,
                target_recipe_fp=fp_target,
                had_manifest=os.path.lexists(staging_dir / ".dmm_manifest.json"),
                target_snapshot_files_dir=target_snap_files,
            )
        return captured

    def _persist_outgoing_snapshots(
        self,
        domain: str,
        current_pid: str,
        profile_id: str,
        captured: dict[tuple[str, str, str], _CapturedStagingSnapshot],
    ) -> None:
        """Persist captured outgoing staged trees under the source profile after commit."""
        if str(profile_id) == str(current_pid) or not captured:
            return
        for snap in captured.values():
            dest_dir = _persistent_profile_snapshot_dir(
                domain, current_pid, snap.mod_uid, snap.file_name
            )
            dest_dir.parent.mkdir(parents=True, exist_ok=True)
            temp_dir = dest_dir.parent / f".tmp_{uuid.uuid4().hex[:10]}"
            trash_dir: Path | None = None
            try:
                files_dst = temp_dir / "files"
                _copy_tree_without_manifest(snap.rollback_files_dir, files_dst)
                atomic_write_json(
                    temp_dir / "meta.json",
                    {
                        "profile_id": current_pid,
                        "mod_uid": snap.mod_uid,
                        "file_name": snap.file_name,
                        "recipe_fingerprint": snap.outgoing_recipe_fp,
                        "saved_at": time.time(),
                    },
                    indent=2,
                )
                if dest_dir.exists():
                    trash_dir = dest_dir.with_name(f"{dest_dir.name}.trash.{uuid.uuid4().hex[:8]}")
                    dest_dir.rename(trash_dir)
                    try:
                        temp_dir.rename(dest_dir)
                    except OSError:
                        if trash_dir.exists() and not dest_dir.exists():
                            trash_dir.rename(dest_dir)
                        raise
                    safe_rmtree(trash_dir, ignore_errors=True)
                else:
                    temp_dir.rename(dest_dir)
            except Exception as err:
                logger.warning(
                    "Failed persisting profile staging snapshot for %s (%s/%s): %s",
                    snap.mod_uid,
                    domain,
                    current_pid,
                    err,
                )
                if temp_dir.exists():
                    safe_rmtree(temp_dir, ignore_errors=True)

    def _sync_post_switch_load_order(
        self,
        plugin: Any,
        domain: str,
        profile_id: str,
        mgr: Any,
        deploy_svc: Any,
        applied: _AppliedLoadoutChanges,
        bethesda_sync_service: Any | None = None,
    ) -> None:
        """Publish sequential, Bethesda, or manifest load order after applying delta."""
        if not (plugin and getattr(plugin, "deploy_order", None) and plugin.deploy_order.enabled):
            return
        if getattr(plugin.deploy_order, "is_sequential_strategy", False):
            if not applied.sequential_relinked:
                sync_deployment_load_order(
                    plugin,
                    domain,
                    self.db,
                    mgr,
                    profile_id,
                    deploy_order_service=deploy_svc,
                )
                applied.sequential_relinked = True
        elif getattr(plugin.deploy_order, "is_bethesda_strategy", False) or getattr(
            plugin.deploy_order, "is_manifest_strategy", False
        ):
            applied.manifest_sync_attempted = True
            sync_order_manifest_files(
                plugin,
                domain,
                self.db,
                profile_id,
                manager=mgr,
                deploy_order_service=deploy_svc,
                bethesda_sync_service=bethesda_sync_service,
            )

    def _apply_loadout_delta(
        self,
        game_name: str,
        domain: str,
        profile_id: str,
        mod_manager: Any,
        mgr: Any,
        plugin: Any,
        deploy_svc: Any,
        snapshot: _LoadoutSnapshot,
        delta: _LoadoutDelta,
        applied: _AppliedLoadoutChanges,
        restage_snapshots: dict[tuple[str, str, str], _CapturedStagingSnapshot],
        use_batch: bool,
        use_batch_relink: bool,
        progress_callback: Callable[[int, int, str], None] | None,
        cancel_token: threading.Event | None,
    ) -> None:
        """Execute differential disable, stage, enable, reorder, and post-switch sync."""
        total_steps = delta.total_steps
        current_step = 0

        def _step_progress(_completed: int, _sub_total: int, title: str) -> None:
            nonlocal current_step
            current_step += 1
            if progress_callback:
                try:
                    progress_callback(min(current_step, total_steps), total_steps, title)
                except Exception as pe:
                    logger.debug("Progress callback error in apply_profile_loadout: %s", pe)

        if cancel_token and cancel_token.is_set():
            raise RuntimeError("Profile deployment cancelled by user")

        if total_steps > 0:
            # 1. Disables
            if delta.to_disable:
                if use_batch:
                    batch_res = mod_manager.disable_mods_batch(
                        game_name,
                        delta.to_disable,
                        profile_id=snapshot.current_pid,
                        sync_profile_states=False,
                        progress_callback=_step_progress,
                        cancel_token=cancel_token,
                    )
                    for item in batch_res.successful:
                        triple = BatchModService.extract_mod_triple(item)
                        applied.disables.append(triple)
                        applied.results["disabled"] += 1
                    if batch_res.failed:
                        raise RuntimeError(
                            f"Failed to disable mods during profile switch: {batch_res.failed}"
                        )
                else:
                    for mod_uid, title, active_file in delta.to_disable:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        mod_manager.disable_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            sync_profile_states=False,
                        )
                        applied.disables.append((mod_uid, title, active_file))
                        applied.results["disabled"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 2. Stages (Disable outgoing recipe cleanly, restore saved snapshot or extract)
            if delta.to_stage:
                staging_root = config.get_game_staging_dir(domain)
                deployment_root = getattr(plugin, "deployment_root", None) if plugin else None
                conflict_svc = getattr(mgr, "conflict_service", None)
                to_restore_snap: list[tuple[tuple[str, str, str], _CapturedStagingSnapshot]] = []
                to_extract_fresh: list[tuple[str, str, str]] = []
                for triple in delta.to_stage:
                    snap = restage_snapshots.get(triple)
                    if snap is not None and snap.target_snapshot_files_dir is not None:
                        to_restore_snap.append((triple, snap))
                    else:
                        to_extract_fresh.append(triple)

                for triple, snap in to_restore_snap:
                    if cancel_token and cancel_token.is_set():
                        raise RuntimeError("Profile deployment cancelled by user")
                    applied.stage_initiated.add(triple)
                    if (
                        snap.staging_dir.exists()
                        and os.path.lexists(snap.staging_dir / ".dmm_manifest.json")
                        and deployment_root
                        and deployment_root.is_dir()
                    ):
                        staging_disable_mod(
                            snap.staging_dir,
                            deployment_root,
                            plugin=plugin,
                            conflict_service=conflict_svc,
                            game_id=domain,
                            profile_id=snapshot.current_pid,
                        )
                    target_files_dir = snap.target_snapshot_files_dir
                    if target_files_dir is None:
                        raise RuntimeError(
                            f"Missing target profile staging snapshot for '{snap.file_name}'"
                        )
                    _atomic_replace_staging_dir(
                        snap.staging_dir,
                        target_files_dir,
                        staging_root=staging_root,
                    )
                    if triple not in delta.to_enable and hasattr(
                        self.db, "update_local_file_status"
                    ):
                        self.db.update_local_file_status(
                            domain,
                            snap.file_name,
                            ModStatus.DISABLED,
                            sync_profile_states=False,
                        )
                    applied.stages.append(triple)
                    applied.results["staged"] += 1
                    _step_progress(1, 1, snap.title)

                if to_extract_fresh:
                    for triple in to_extract_fresh:
                        applied.stage_initiated.add(triple)
                        snap = restage_snapshots.get(triple)
                        if (
                            snap is not None
                            and snap.staging_dir.exists()
                            and os.path.lexists(snap.staging_dir / ".dmm_manifest.json")
                            and deployment_root
                            and deployment_root.is_dir()
                        ):
                            staging_disable_mod(
                                snap.staging_dir,
                                deployment_root,
                                plugin=plugin,
                                conflict_service=conflict_svc,
                                game_id=domain,
                                profile_id=snapshot.current_pid,
                            )
                    if use_batch and hasattr(mod_manager, "stage_mods_batch"):
                        batch_res = mod_manager.stage_mods_batch(
                            game_name,
                            to_extract_fresh,
                            sync_profile_id=profile_id,
                            sync_profile_states=False,
                            progress_callback=_step_progress,
                            cancel_token=cancel_token,
                        )
                        for item in batch_res.successful:
                            triple = BatchModService.extract_mod_triple(item)
                            applied.stages.append(triple)
                        applied.results["staged"] += len(batch_res.successful)
                        if batch_res.failed:
                            raise RuntimeError(
                                f"Failed to stage mods during profile switch: {batch_res.failed}"
                            )
                    else:
                        for mod_uid, title, active_file in to_extract_fresh:
                            if cancel_token and cancel_token.is_set():
                                raise RuntimeError("Profile deployment cancelled by user")
                            mod_manager.stage_mod(
                                game_name,
                                mod_uid,
                                title,
                                active_file,
                                profile_id=profile_id,
                                sync_profile_states=False,
                            )
                            applied.stages.append((mod_uid, title, active_file))
                            applied.results["staged"] += 1
                            _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 3. Enables (Deploy with target profile's prefix and deploy order)
            if delta.to_enable:
                if use_batch:
                    batch_res = mod_manager.enable_mods_batch(
                        game_name,
                        delta.to_enable,
                        profile_id=profile_id,
                        deploy_order_map=snapshot.target_orders_map,
                        sync_profile_states=False,
                        progress_callback=_step_progress,
                        cancel_token=cancel_token,
                    )
                    for item in batch_res.successful:
                        triple = BatchModService.extract_mod_triple(item)
                        applied.enables.append(triple)
                        applied.results["enabled"] += 1
                    if batch_res.failed:
                        raise RuntimeError(
                            f"Failed to enable mods during profile switch: {batch_res.failed}"
                        )
                else:
                    for mod_uid, title, active_file in delta.to_enable:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        mod_manager.enable_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=profile_id,
                            deploy_order_map=snapshot.target_orders_map,
                            sync_profile_states=False,
                        )
                        applied.enables.append((mod_uid, title, active_file))
                        applied.results["enabled"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 4. Reorders (Surgical relinking of orderable files)
            if delta.to_reorder:
                if cancel_token and cancel_token.is_set():
                    raise RuntimeError("Profile deployment cancelled by user")
                if (
                    plugin
                    and getattr(plugin, "deploy_order", None)
                    and plugin.deploy_order.enabled
                    and getattr(plugin.deploy_order, "is_sequential_strategy", False)
                ):
                    deploy_svc.relink_all_orders(game_name, profile_id=profile_id)
                    applied.sequential_relinked = True
                    for mod_uid, title, active_file in delta.to_reorder:
                        applied.reorders.append((mod_uid, title, active_file))
                        applied.results["reordered"] += 1
                        _step_progress(1, 1, title)
                elif (
                    plugin
                    and getattr(plugin, "deploy_order", None)
                    and plugin.deploy_order.enabled
                    and plugin.deploy_order.uses_prefix_rename
                ):
                    if use_batch_relink:
                        title_map = {str(m[0]): str(m[1]) for m in delta.to_reorder}
                        deploy_svc.relink_mods(
                            game_name,
                            [str(m[0]) for m in delta.to_reorder],
                            title_map=title_map,
                            profile_id=profile_id,
                        )
                        for mod_uid, title, active_file in delta.to_reorder:
                            applied.reorders.append((mod_uid, title, active_file))
                            applied.results["reordered"] += 1
                            _step_progress(1, 1, title)
                    else:
                        for mod_uid, title, active_file in delta.to_reorder:
                            if cancel_token and cancel_token.is_set():
                                raise RuntimeError("Profile deployment cancelled by user")
                            deploy_svc.relink_mod(game_name, str(mod_uid), profile_id=profile_id)
                            applied.reorders.append((mod_uid, title, active_file))
                            applied.results["reordered"] += 1
                            _step_progress(1, 1, title)
                else:
                    # For bethesda and manifest strategies, orders are synced post-switch.
                    for mod_uid, title, active_file in delta.to_reorder:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        applied.reorders.append((mod_uid, title, active_file))
                        applied.results["reordered"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 5. Physical conflict winner reconciliation for shared paths
            if delta.to_reconcile:
                deployment_root = getattr(plugin, "deployment_root", None) if plugin else None
                conflict_svc = getattr(mgr, "conflict_service", None)
                if deployment_root and deployment_root.is_dir():
                    applied.conflict_reconcile_attempted = True
                    for mod_uid, title, _active_file, s_dir, preserve_sup in delta.to_reconcile:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        order_info = (
                            self.db.deploy_order.get_mod_tier_info(domain, profile_id, mod_uid)
                            if hasattr(self.db, "deploy_order")
                            and plugin
                            and getattr(plugin, "deploy_order", None)
                            and plugin.deploy_order.enabled
                            else None
                        )
                        staging_stage_mod(
                            s_dir,
                            deployment_root,
                            plugin=plugin,
                            order_index=order_info.get("order_index") if order_info else None,
                            tier=order_info.get("tier") if order_info else None,
                            conflict_service=conflict_svc,
                            game_id=domain,
                            profile_id=profile_id,
                            preserve_superseded=preserve_sup,
                            clear_conflict_cache=False,
                        )
                        applied.results["reordered"] += 1
                        _step_progress(1, 1, title)
                    if conflict_svc is not None and hasattr(conflict_svc, "clear_cache"):
                        conflict_svc.clear_cache(clear_manifests=False)

        self._sync_post_switch_load_order(
            plugin,
            domain,
            profile_id,
            mgr,
            deploy_svc,
            applied,
            bethesda_sync_service=(
                snapshot.bethesda_file_snapshot.sync_service
                if snapshot.bethesda_file_snapshot is not None
                else None
            ),
        )
        self.activate_profile(domain, profile_id)

    def _restore_loadout_db_snapshots(
        self, snapshot: _LoadoutSnapshot, rollback_errors: list[str]
    ) -> None:
        """Restore pre-switch DB order maps, profile state rows, and active profile pointer."""
        if snapshot.has_order_snapshots:
            if snapshot.target_order_snapshot is not None:
                try:
                    self.db.deploy_order.restore_profile_orders(
                        snapshot.domain, snapshot.profile_id, snapshot.target_order_snapshot
                    )
                except Exception as restore_err:
                    rollback_errors.append(f"Database restore failed: {restore_err}")
                    logger.error(
                        "Failed restoring target profile '%s' deploy orders: %s",
                        snapshot.profile_id,
                        restore_err,
                    )
            if snapshot.current_order_snapshot is not None:
                try:
                    self.db.deploy_order.restore_profile_orders(
                        snapshot.domain, snapshot.current_pid, snapshot.current_order_snapshot
                    )
                except Exception as restore_err:
                    rollback_errors.append(f"Database restore failed: {restore_err}")
                    logger.error(
                        "Failed restoring current profile '%s' deploy orders: %s",
                        snapshot.current_pid,
                        restore_err,
                    )
        if (
            snapshot.current_profile_existed
            and snapshot.current_profile_states_snapshot is not None
            and hasattr(self.db, "profiles")
            and hasattr(self.db.profiles, "save_profile_state")
        ):
            try:
                self.db.profiles.save_profile_state(
                    snapshot.domain, snapshot.current_pid, snapshot.current_profile_states_snapshot
                )
            except Exception as restore_err:
                rollback_errors.append(f"Database restore failed: {restore_err}")
                logger.error(
                    "Failed restoring current profile '%s' saved states: %s",
                    snapshot.current_pid,
                    restore_err,
                )
        if hasattr(self.db, "profiles") and hasattr(self.db.profiles, "restore_active_profile"):
            try:
                self.db.profiles.restore_active_profile(snapshot.domain, snapshot.prior_active_pid)
            except Exception as restore_err:
                rollback_errors.append(f"Database restore failed: {restore_err}")
                logger.error(
                    "Failed restoring active profile '%s': %s",
                    snapshot.prior_active_pid,
                    restore_err,
                )

    def _rollback_loadout_delta(
        self,
        game_name: str,
        domain: str,
        profile_id: str,
        mod_manager: Any,
        mgr: Any,
        plugin: Any,
        deploy_svc: Any,
        snapshot: _LoadoutSnapshot,
        delta: _LoadoutDelta,
        applied: _AppliedLoadoutChanges,
        restage_snapshots: dict[tuple[str, str, str], _CapturedStagingSnapshot],
        use_batch_relink: bool,
        exc: Exception,
    ) -> RuntimeError:
        """Revert partially applied profile switch operations and return the error to raise."""
        logger.error(
            "Error during differential profile switch to '%s': %s. Rolling back...",
            profile_id,
            exc,
        )
        rollback_errors: list[str] = []
        current_pid = snapshot.current_pid
        current_orders_map = snapshot.current_orders_map
        deployment_root = getattr(plugin, "deployment_root", None) if plugin else None
        conflict_svc = getattr(mgr, "conflict_service", None)
        staging_root = config.get_game_staging_dir(domain)

        self._restore_loadout_db_snapshots(snapshot, rollback_errors)

        restored_from_snapshot: set[tuple[str, str, str]] = set()
        for triple in applied.stage_initiated:
            snap = restage_snapshots.get(triple)
            if snap is None:
                continue
            mod_uid, title, active_file = triple
            try:
                if (
                    snap.staging_dir.exists()
                    and os.path.lexists(snap.staging_dir / ".dmm_manifest.json")
                    and deployment_root
                    and deployment_root.is_dir()
                ):
                    staging_disable_mod(
                        snap.staging_dir,
                        deployment_root,
                        plugin=plugin,
                        conflict_service=conflict_svc,
                        game_id=domain,
                        profile_id=profile_id,
                    )
                _atomic_replace_staging_dir(
                    snap.staging_dir,
                    snap.rollback_files_dir,
                    staging_root=staging_root,
                )
                restored_from_snapshot.add(triple)
                if triple in delta.previously_enabled:
                    mod_manager.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        active_file,
                        profile_id=current_pid,
                        deploy_order_map=current_orders_map,
                    )
                elif hasattr(self.db, "update_local_file_status"):
                    self.db.update_local_file_status(
                        domain,
                        active_file,
                        ModStatus.DISABLED,
                        sync_profile_states=False,
                    )
            except Exception as re:
                rollback_errors.append(f"Rollback snapshot restore failed for {mod_uid}: {re}")
                logger.error(
                    "Rollback staging snapshot restore failed for %s (retained at %s): %s",
                    mod_uid,
                    snap.rollback_files_dir,
                    re,
                )

        for mod_uid, title, active_file in applied.enables:
            triple = (mod_uid, title, active_file)
            if triple in restored_from_snapshot:
                continue
            try:
                if triple in delta.previously_enabled:
                    try:
                        mod_manager.stage_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=current_pid,
                        )
                    except Exception as re:
                        rollback_errors.append(f"Rollback operation failed: {re}")
                        logger.error("Rollback restage failed for %s: %s", mod_uid, re)
                    mod_manager.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        active_file,
                        profile_id=current_pid,
                        deploy_order_map=current_orders_map,
                    )
                else:
                    mod_manager.disable_mod(game_name, mod_uid, title, active_file)
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback enable/disable failed for %s: %s", mod_uid, re)

        applied_enable_triples = {m[:3] for m in applied.enables}
        applied_disable_triples = {m[:3] for m in applied.disables}
        for mod_uid, title, active_file in applied.stages:
            triple = (mod_uid, title, active_file)
            if triple in restored_from_snapshot or triple in applied_enable_triples:
                continue
            try:
                mod_manager.stage_mod(
                    game_name,
                    mod_uid,
                    title,
                    active_file,
                    profile_id=current_pid,
                )
                if triple in delta.previously_enabled and triple not in applied_disable_triples:
                    mod_manager.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        active_file,
                        profile_id=current_pid,
                        deploy_order_map=current_orders_map,
                    )
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback stage revert failed for %s: %s", mod_uid, re)

        if (
            applied.reorders
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and plugin.deploy_order.uses_prefix_rename
            and not getattr(plugin.deploy_order, "is_sequential_strategy", False)
        ):
            if use_batch_relink:
                try:
                    rollback_titles = {str(m[0]): str(m[1]) for m in applied.reorders}
                    deploy_svc.relink_mods(
                        game_name,
                        [str(m[0]) for m in applied.reorders],
                        title_map=rollback_titles,
                        profile_id=current_pid,
                    )
                except Exception as re:
                    rollback_errors.append(f"Rollback operation failed: {re}")
                    logger.error("Rollback batch reorder relink failed: %s", re)
            else:
                for mod_uid, _title, _active_file in applied.reorders:
                    try:
                        deploy_svc.relink_mod(game_name, str(mod_uid), profile_id=current_pid)
                    except Exception as re:
                        rollback_errors.append(f"Rollback operation failed: {re}")
                        logger.error("Rollback reorder relink failed for %s: %s", mod_uid, re)

        for mod_uid, title, active_file in applied.disables:
            try:
                mod_manager.enable_mod(
                    game_name,
                    mod_uid,
                    title,
                    active_file,
                    profile_id=current_pid,
                    deploy_order_map=current_orders_map,
                )
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback re-enable failed for %s: %s", mod_uid, re)

        if applied.conflict_reconcile_attempted and deployment_root and deployment_root.is_dir():
            for mod_uid, _title, _active_file, s_dir, preserve_sup in delta.rollback_reconcile:
                try:
                    order_info = (
                        self.db.deploy_order.get_mod_tier_info(domain, current_pid, mod_uid)
                        if hasattr(self.db, "deploy_order")
                        and plugin
                        and getattr(plugin, "deploy_order", None)
                        and plugin.deploy_order.enabled
                        else None
                    )
                    staging_stage_mod(
                        s_dir,
                        deployment_root,
                        plugin=plugin,
                        order_index=order_info.get("order_index") if order_info else None,
                        tier=order_info.get("tier") if order_info else None,
                        conflict_service=conflict_svc,
                        game_id=domain,
                        profile_id=current_pid,
                        preserve_superseded=preserve_sup,
                        clear_conflict_cache=False,
                    )
                except Exception as re:
                    rollback_errors.append(f"Conflict winner rollback failed for {mod_uid}: {re}")
                    logger.error("Rollback conflict winner restore failed for %s: %s", mod_uid, re)
            if conflict_svc is not None and hasattr(conflict_svc, "clear_cache"):
                conflict_svc.clear_cache(clear_manifests=True)

        self._restore_loadout_db_snapshots(snapshot, rollback_errors)

        if (
            (applied.enables or applied.disables or applied.reorders or applied.sequential_relinked)
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and getattr(plugin.deploy_order, "is_sequential_strategy", False)
        ):
            try:
                deploy_svc.relink_all_orders(game_name, profile_id=current_pid)
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback sequential relink failed: %s", re)

        if snapshot.bethesda_file_snapshot is not None:
            self._restore_and_verify_bethesda_snapshot(snapshot, rollback_errors)
        elif applied.manifest_sync_attempted and plugin and plugin.deploy_order:
            try:
                sync_order_manifest_files(
                    plugin,
                    domain,
                    self.db,
                    current_pid,
                    manager=mgr,
                    deploy_order_service=deploy_svc,
                )
            except Exception as restore_err:
                rollback_errors.append(f"Load-order file restore failed: {restore_err}")
                logger.error("Rollback load-order sync failed: %s", restore_err)

        if rollback_errors:
            detail = "; ".join(rollback_errors)
            return RuntimeError(
                f"Failed switching to profile '{profile_id}': {exc}. "
                f"Rollback incomplete; restore the previous loadout manually: {detail}"
            )
        return RuntimeError(
            f"Failed switching to profile '{profile_id}': {exc}. Rollback completed."
        )

    def _apply_profile_loadout_locked(
        self,
        game_name: str,
        profile_id: str,
        mod_manager: Any,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any]:
        domain = get_game_domain(game_name)
        if str(profile_id) != "default" and hasattr(self.db, "profiles"):
            existing_profiles = self.db.profiles.get_profiles(domain)
            if isinstance(existing_profiles, list) and not any(
                str(p["profile_id"]) == str(profile_id) for p in existing_profiles
            ):
                raise ValueError(f"Profile '{profile_id}' does not exist for game '{domain}'.")

        mgr = getattr(self, "_manager", None) or mod_manager
        deploy_svc = getattr(mod_manager, "deploy_order_service", None) or DeployOrderService(
            self.db, mgr
        )
        if "recover_game_interrupted_relinks" in dir(type(deploy_svc)):
            deploy_svc.recover_game_interrupted_relinks(game_name)

        plugin = plugin_registry.find_plugin(domain)
        snapshot = self._capture_loadout_snapshot(domain, game_name, profile_id, plugin, deploy_svc)
        raw_states = self.db.profiles.get_profile_states(domain, profile_id)
        local_mods = mod_manager.get_local_mods(domain)
        state_by_component, _ = self._index_profile_states(
            domain, profile_id, local_mods, raw_states=raw_states
        )
        delta = self._compute_loadout_delta(
            domain,
            profile_id,
            snapshot.current_pid,
            {},
            local_mods,
            plugin,
            deploy_svc,
            snapshot.current_orders_map,
            snapshot.target_orders_map,
            state_by_component=state_by_component,
        )

        applied = _AppliedLoadoutChanges()
        use_batch = "enable_mods_batch" in dir(type(mod_manager)) and "disable_mods_batch" in dir(
            type(mod_manager)
        )
        use_batch_relink = "relink_mods" in dir(type(deploy_svc))

        txn_snapshot_dir = _profile_snapshot_root(domain) / f".txn_{uuid.uuid4().hex[:12]}"
        restage_snapshots: dict[tuple[str, str, str], _CapturedStagingSnapshot] = {}
        retain_txn_snapshots = False
        try:
            restage_snapshots = self._capture_restage_snapshots(
                domain,
                snapshot.current_pid,
                profile_id,
                delta,
                txn_snapshot_dir,
            )
            self._apply_loadout_delta(
                game_name,
                domain,
                profile_id,
                mod_manager,
                mgr,
                plugin,
                deploy_svc,
                snapshot,
                delta,
                applied,
                restage_snapshots,
                use_batch,
                use_batch_relink,
                progress_callback,
                cancel_token,
            )
            self._persist_outgoing_snapshots(
                domain,
                snapshot.current_pid,
                profile_id,
                restage_snapshots,
            )
        except Exception as exc:
            rollback_err = self._rollback_loadout_delta(
                game_name,
                domain,
                profile_id,
                mod_manager,
                mgr,
                plugin,
                deploy_svc,
                snapshot,
                delta,
                applied,
                restage_snapshots,
                use_batch_relink,
                exc,
            )
            if "Rollback incomplete" in str(rollback_err) and txn_snapshot_dir.exists():
                retain_txn_snapshots = True
            raise rollback_err from exc
        finally:
            if not retain_txn_snapshots and txn_snapshot_dir.exists():
                safe_rmtree(txn_snapshot_dir, ignore_errors=True)

        return applied.results
