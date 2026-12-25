"""Filesystem relink planner, executor, and recovery service for mod load orders."""

import errno
import io
import logging
import os
import stat
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    validate_manifest_rel_path,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.relink_transaction import CompoundRelinkTxnContext
from dunamodmanager.core.staging import (
    StagingIndex,
    build_staging_index,
    get_staged_file_name,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.fs import compute_file_sha256, is_same_device
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name
from dunamodmanager.core.utils.timing import timed

if TYPE_CHECKING:
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

logger = logging.getLogger(__name__)

_OwnershipIndex = dict[Path, list[tuple[Path, DeploymentManifest, DeploymentRecord]]]
_LstatSnapshot = tuple[int, int, int, int, int]


@dataclass(slots=True)
class _OwnershipLookup:
    entries: _OwnershipIndex | None = None


_COPY_IDENTITY_CHUNK_SIZE = 256 * 1024
_same_dir_copy_prep_ctx: ContextVar[
    dict[Path, tuple["_ValidatedRelinkItem", _LstatSnapshot, set[Path]]] | None
] = ContextVar("same_dir_copy_prep_ctx", default=None)


class DeployOrderCollisionError(FileExistsError):
    """Requested orderable providers would occupy the same deployment path.

    Unordering removes a filename prefix; it does not select an overwrite winner.
    Callers can keep editing and assign distinct HEAD/TAIL positions before retrying.
    """

    def __init__(self, destination: Path, competing_mod_uids: Sequence[str]) -> None:
        self.destination = destination
        self.competing_mod_uids = tuple(dict.fromkeys(competing_mod_uids))
        super().__init__(
            f"Relink destination collision at '{destination}' between competing providers. "
            "Assign distinct HEAD or TAIL positions before applying the order."
        )


@dataclass(slots=True)
class _ValidatedManifestRecord:
    """Preflight-validated immutable source and prior-destination data for a manifest record."""

    record: DeploymentRecord
    src_rel: Path
    src_file: Path
    source_exists: bool
    target_root_id: str
    target_root_dir: Path
    target_root_resolved: Path
    old_rel_str: str
    old_path: Path
    is_orderable: bool


@dataclass(slots=True)
class _ValidatedManifestPreflight:
    """Validated manifest parsing and record preflight bundle for one locked operation."""

    staging_dir: Path
    staging_dir_resolved: Path
    manifest: DeploymentManifest
    manifest_path: Path
    prior_manifest_existed: bool
    records: list[_ValidatedManifestRecord]


@dataclass(slots=True)
class _ValidatedRelinkItem:
    """Validated per-file relink operation produced by preflight checks."""

    mod_uid: str
    staging_dir: Path
    record: DeploymentRecord
    strategy: str
    target_root_id: str
    target_root_dir: Path
    target_root_resolved: Path
    src_rel: Path
    src_file: Path
    source_exists: bool
    old_rel_str: str
    new_rel_str: str
    old_path: Path
    new_path: Path
    old_existed: bool
    old_owned_by_self: bool
    new_existed: bool
    new_vacated_by_plan: bool
    expected_sha256: str | None = None
    deploy_new: bool = True
    is_orderable: bool = True
    effective_strategy: str | None = None
    old_key: Path | None = None
    new_key: Path | None = None
    old_lstat: _LstatSnapshot | None = None
    new_lstat: _LstatSnapshot | None = None


@dataclass(slots=True)
class _ValidatedModRelinkPlan:
    """Validated relink plan for a single staged mod component."""

    mod_uid: str
    order_index: int | None
    staging_dir: Path
    tier: str | None
    manifest: DeploymentManifest
    manifest_path: Path
    items: list[_ValidatedRelinkItem]
    prior_manifest_existed: bool = True
    is_fallback: bool = False
    staging_dir_resolved: Path | None = None


class RelinkService:
    """Plans, validates, executes, and recovers filesystem relinks for ordered mods."""

    def __init__(
        self,
        db: DatabaseManager,
        order_service: "DeployOrderService",
        manager: Any | None = None,
    ) -> None:
        self._explicit_db = db
        self._order_service = order_service
        self._explicit_manager = manager

    @property
    def _db(self) -> DatabaseManager:
        return getattr(self._order_service, "_db", self._explicit_db)

    @property
    def _manager(self) -> Any | None:
        if hasattr(self._order_service, "_manager"):
            return self._order_service._manager
        return self._explicit_manager

    def _hold_game_lock(self, game_name: str):
        """Acquire the shared per-game deployment RLock across relink and recovery mutations."""
        return hold_deployment_lock(game_name, manager=self._manager, db=self._db)

    def recover_game_interrupted_relinks(self, game_name: str) -> int:
        """Replay any interrupted relink commit journals for a game under its deployment lock."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            candidate_keys: list[str] = [game_domain, game_name]
            plugin = plugin_registry.find_plugin(game_name) or plugin_registry.find_plugin(
                game_domain
            )
            if plugin is not None:
                if getattr(plugin, "domain_name", None):
                    candidate_keys.append(str(plugin.domain_name))
                if getattr(plugin, "game_id", None):
                    candidate_keys.append(str(plugin.game_id))

            roots: list[Path] = []
            seen_resolved_roots: set[Path] = set()
            for key in dict.fromkeys(k for k in candidate_keys if k):
                try:
                    root = config.get_game_staging_dir(key)
                except Exception as err:
                    logger.debug("Failed resolving game staging dir for %s: %s", key, err)
                    continue
                if not root.exists() or not root.is_dir() or root.is_symlink():
                    continue
                try:
                    root_resolved = root.resolve()
                except OSError:
                    root_resolved = root
                if root_resolved not in seen_resolved_roots:
                    seen_resolved_roots.add(root_resolved)
                    roots.append(root_resolved)

            staging_dirs: list[Path] = []
            for root in roots:
                try:
                    with os.scandir(root) as it:
                        for entry in it:
                            if entry.is_dir(follow_symlinks=False):
                                staging_dirs.append(root / entry.name)
                except OSError as err:
                    logger.error(
                        "Failed listing staging root %s during recovery for game '%s': %s",
                        root,
                        game_domain,
                        err,
                    )
                    raise relink_transaction.InterruptedRecoveryError(
                        f"Interrupted relink recovery failed for game '{game_domain}': "
                        f"unreadable staging root '{root}': {err}"
                    ) from err

            if not staging_dirs:
                return 0
            return self.recover_interrupted_relinks(
                staging_dirs, game_id=game_domain, scan_siblings=False
            )

    def find_highest_base_index(
        self,
        deployment_root: Path,
        plugin: Any,
        managed_paths: set[Path] | None = None,
    ) -> int:
        """Find the highest sequential index among vanilla files in target directories.

        Returns the highest vanilla index detected, or default_start_index - 1 if
        none are detected or auto-detection is disabled.
        """
        import re

        from dunamodmanager.core.config import config

        managed_resolved: set[Path] = set()
        if managed_paths:
            for p in managed_paths:
                try:
                    managed_resolved.add(p.resolve())
                except OSError as e:
                    logger.debug("Failed resolving managed path %s: %s", p, e)
                managed_resolved.add(p)

        staging_root_str = str(getattr(config, "staging_root", "") or "").lower()

        if isinstance(plugin, str):
            seq_regex = re.compile(plugin)
            default_idx = 0
            max_index = -1
            target_dirs = {deployment_root}
        else:
            deploy_order = getattr(plugin, "deploy_order", None)
            if not deploy_order:
                return -1
            default_idx = getattr(deploy_order, "default_start_index", 0)
            auto_detect = getattr(deploy_order, "auto_detect_base_index", True)
            if not auto_detect:
                return default_idx - 1

            target_patterns = getattr(deploy_order, "target_patterns", [])
            if not target_patterns:
                return default_idx - 1

            seq_regex = deploy_order.get_sequence_regex()
            max_index = default_idx - 1

            resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
            if hasattr(plugin, "resolve_target_roots"):
                try:
                    roots = plugin.resolve_target_roots(deployment_root=deployment_root)
                    if isinstance(roots, dict):
                        resolved_target_roots.update(roots)
                except Exception as e:
                    logger.debug("Failed resolving target roots during base index scan: %s", e)

            target_dirs: set[Path] = set()
            for pat in target_patterns:
                pat_parent = Path(pat).parent
                for root_path in resolved_target_roots.values():
                    candidate_dir = (
                        root_path if pat_parent.as_posix() in (".", "") else root_path / pat_parent
                    )
                    if candidate_dir.exists() and candidate_dir.is_dir():
                        target_dirs.add(candidate_dir)

            if not target_dirs:
                target_dirs.add(deployment_root)

        for target_dir in target_dirs:
            if not target_dir.exists():
                continue
            try:
                for entry in target_dir.iterdir():
                    if managed_resolved:
                        try:
                            if entry in managed_resolved or entry.resolve() in managed_resolved:
                                continue
                        except OSError as e:
                            logger.debug("Failed checking managed path for %s: %s", entry, e)
                            if entry in managed_resolved:
                                continue

                    if entry.is_symlink():
                        try:
                            resolved_link = entry.resolve()
                            target_str = str(resolved_link).lower()
                            if (
                                "staging" in target_str
                                or ".dmm" in target_str
                                or (staging_root_str and staging_root_str in target_str)
                            ):
                                continue
                        except OSError as e:
                            logger.debug(
                                "Failed resolving symlink %s during base index scan: %s", entry, e
                            )
                            continue
                    if entry.is_file():
                        m = seq_regex.match(entry.name)
                        if m:
                            try:
                                idx = int(m.group("index"))
                                if idx > max_index:
                                    max_index = idx
                            except (ValueError, IndexError) as e:
                                logger.debug(
                                    "Failed parsing index from entry name %s: %s", entry.name, e
                                )
            except OSError as err:
                logger.debug("Error scanning vanilla directory %s: %s", target_dir, err)

        return max_index

    @staticmethod
    def group_orderable_stems(staging_dir: Path, plugin: Any) -> list[tuple[str, list[Path]]]:
        """Group orderable files within a mod by (parent_dir, stem).

        Returns a deterministically sorted list of (stem_key, [file_paths...]).
        Files within each group are sorted by path.
        """
        if not hasattr(plugin, "deploy_order") or not plugin.deploy_order.enabled:
            return []

        stems: dict[tuple[str, str], list[Path]] = defaultdict(list)
        prefix_len = len(str(staging_dir)) + 1
        staging_resolved = staging_dir.resolve()

        for root, dirs, files in os.walk(str(staging_dir)):
            for d in dirs:
                dir_path = Path(root, d)
                if dir_path.is_symlink() or not dir_path.resolve().is_relative_to(staging_resolved):
                    raise ValueError(
                        f"Source directory '{dir_path}' in staging directory '{staging_dir}' "
                        "must not be a symlink or escape staging"
                    )
            rel_dir = root[prefix_len:]
            for f in files:
                if f.startswith(".dmm_"):
                    continue
                rel_path = Path(rel_dir, f) if rel_dir else Path(f)
                if plugin.deploy_order.is_orderable_path(rel_path):
                    file_path = Path(root, f)
                    if file_path.is_symlink() or not file_path.resolve().is_relative_to(
                        staging_resolved
                    ):
                        raise ValueError(
                            f"Source file '{file_path}' in staging directory '{staging_dir}' "
                            "must not be a symlink or escape staging"
                        )
                    stem_key = (rel_path.parent.as_posix(), rel_path.stem)
                    stems[stem_key].append(rel_path)

        sorted_keys = sorted(stems.keys(), key=lambda k: (k[0], k[1]))
        result: list[tuple[str, list[Path]]] = []
        for key in sorted_keys:
            label = f"{key[0]}/{key[1]}" if key[0] and key[0] != "." else key[1]
            files = sorted(stems[key], key=lambda p: (p.suffix, p.as_posix()))
            result.append((label, files))
        return result

    def _deploy_single_file(self, src_file: Path, dest_path: Path, strategy: str) -> str:
        """Deploy a single verified regular file using symlink, hardlink, or copy strategy.

        Returns the effective strategy name ('symlink', 'hardlink', or 'copy').
        """
        try:
            src_stat = os.lstat(src_file)
        except FileNotFoundError:
            raise FileNotFoundError(f"Missing staged source file '{src_file}'") from None
        if not stat.S_ISREG(src_stat.st_mode):
            raise ValueError(
                f"Source file '{src_file}' must be a regular file, not a symlink or directory"
            )

        eff_root = dest_path.parent
        eff_root_resolved = eff_root.resolve()
        strat_name = (strategy or "symlink").lower()
        is_script = src_file.name.endswith(".sh")
        if is_script:
            SymlinkStrategy._ensure_executable_if_script(src_file, src_file)

        if strat_name == "hardlink":
            try:
                HardlinkStrategy().deploy(
                    src_file,
                    dest_path,
                    eff_root,
                    deployment_root_resolved=eff_root_resolved,
                    source_verified=True,
                )
                return "hardlink"
            except OSError as e:
                if e.errno not in relink_transaction.HARDLINK_FALLBACK_ERRNOS:
                    raise
                logger.debug(
                    "Failed creating hardlink %s -> %s, falling back to copy: %s",
                    dest_path,
                    src_file,
                    e,
                )
                CopyStrategy().deploy(
                    src_file,
                    dest_path,
                    eff_root,
                    deployment_root_resolved=eff_root_resolved,
                    source_verified=True,
                )
                if is_script:
                    try:
                        cur_mode = os.stat(dest_path).st_mode
                        if not (cur_mode & 0o100):
                            os.chmod(dest_path, cur_mode | 0o755)
                    except OSError as chmod_err:
                        logger.debug(
                            "Failed setting executable permissions on copied script %s: %s",
                            dest_path,
                            chmod_err,
                        )
                return "copy"
        if strat_name == "copy":
            active_same_dir = _same_dir_copy_prep_ctx.get()
            if active_same_dir is not None:
                candidate = active_same_dir.get(dest_path)
                if candidate is not None:
                    item, old_st, linked_paths = candidate
                    linked = self._try_same_dir_copy_relink(
                        item, old_st=old_st, prep_path=dest_path
                    )
                    if linked is not None:
                        linked_paths.add(dest_path)
                        return linked
            CopyStrategy().deploy(
                src_file,
                dest_path,
                eff_root,
                deployment_root_resolved=eff_root_resolved,
                source_verified=True,
            )
            if is_script:
                try:
                    cur_mode = os.stat(dest_path).st_mode
                    if not (cur_mode & 0o100):
                        os.chmod(dest_path, cur_mode | 0o755)
                except OSError as chmod_err:
                    logger.debug(
                        "Failed setting executable permissions on copied script %s: %s",
                        dest_path,
                        chmod_err,
                    )
            return "copy"
        if strat_name == "symlink":
            SymlinkStrategy().deploy(
                src_file,
                dest_path,
                eff_root,
                deployment_root_resolved=eff_root_resolved,
                source_verified=True,
            )
            return "symlink"
        raise ValueError(f"Unsupported deployment strategy '{strategy}'")

    @staticmethod
    def _lstat_snapshot(path: Path) -> _LstatSnapshot | None:
        """Capture non-following lstat identity fields without hardlink nlink/ctime noise."""
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return None
        return (st.st_mode, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)

    @staticmethod
    def _ensure_contained_parent_dirs(
        dest_parent: Path,
        target_root_dir: Path,
        target_root_resolved: Path,
        created_dirs: list[Path],
        *,
        verified_live_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] | None = None,
    ) -> Path:
        """Verify ancestors and create missing destination subdirectories safely."""
        return relink_transaction.verify_contained_parent_chain(
            dest_parent,
            target_root_dir,
            target_root_resolved,
            kind="Destination",
            root_label="target root",
            allow_missing=True,
            created_dirs=created_dirs,
            verified_live_cache=verified_live_cache,
        )

    def recover_interrupted_relinks(
        self,
        staging_dirs: Iterable[Path],
        *,
        exclude_txn_paths: set[Path] | None = None,
        game_id: str | None = None,
        scan_siblings: bool = True,
    ) -> int:
        """Replay leftover relink journals and refresh orderable caches."""
        conflict_svc = getattr(self._manager, "conflict_service", None)
        recovered_count = relink_transaction.replay_interrupted_relink_journals(
            staging_dirs,
            db=self._db,
            conflict_service=conflict_svc,
            exclude_txn_paths=exclude_txn_paths,
            game_id=game_id,
            scan_siblings=scan_siblings,
        )
        if recovered_count:
            self._order_service.clear_orderable_cache()
        return recovered_count

    @staticmethod
    def _resolve_target_roots_map(deployment_root: Path, plugin: Any) -> dict[str, Path]:
        """Resolve declared target roots from plugin without falling back on missing roots."""
        if not deployment_root.exists() or not deployment_root.is_dir():
            raise RuntimeError(
                f"Deployment root '{deployment_root}' does not exist or is not a directory"
            )
        resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
        if hasattr(plugin, "resolve_target_roots"):
            try:
                roots = plugin.resolve_target_roots(deployment_root=deployment_root)
                if isinstance(roots, dict):
                    for root_id, root_path in roots.items():
                        if root_path is not None:
                            resolved_target_roots[str(root_id)] = Path(root_path)
            except Exception as e:
                logger.debug("Failed resolving target roots in relink preflight: %s", e)
        return resolved_target_roots

    @staticmethod
    def _require_valid_target_root(
        target_root_id: str | None,
        resolved_target_roots: dict[str, Path],
        context_rel: str,
        *,
        verified_target_roots: dict[str, tuple[str, Path, Path]] | None = None,
    ) -> tuple[str, Path, Path]:
        """Validate that a referenced target root is resolved and exists as a directory."""
        root_id = (target_root_id or "game_root").strip() or "game_root"
        if verified_target_roots is not None:
            cached = verified_target_roots.get(root_id)
            if cached is not None:
                return cached
        if root_id not in resolved_target_roots:
            raise RuntimeError(
                f"Deployment target root '{root_id}' could not be resolved for "
                f"'{context_rel}'; refusing to deploy to game root"
            )
        root_dir = resolved_target_roots[root_id]
        if not root_dir.exists() or not root_dir.is_dir():
            raise RuntimeError(
                f"Deployment target root '{root_id}' ('{root_dir}') is unavailable or "
                f"not a directory for '{context_rel}'"
            )
        result = (root_id, root_dir, root_dir.resolve())
        if verified_target_roots is not None:
            verified_target_roots[root_id] = result
        return result

    @classmethod
    def _validate_fallback_plugin_roots(
        cls,
        plugin: Any,
        resolved_target_roots: dict[str, Path],
    ) -> None:
        """Validate target roots declared on plugin deployment rules before fallback staging."""
        runtime_targets = (
            plugin.get_runtime_target_ids(resolved_target_roots["game_root"])
            if isinstance(plugin, BaseGamePlugin)
            else {}
        )
        for rule in getattr(plugin, "deployment_rules", []) or []:
            rule_root = getattr(rule, "target_root", None) or "game_root"
            rule_root = runtime_targets.get(rule_root, rule_root)
            if rule_root != "game_root":
                cls._require_valid_target_root(
                    rule_root,
                    resolved_target_roots,
                    getattr(rule, "pattern", "*"),
                )

    @staticmethod
    def _validate_source_within_staging(
        staging_dir: Path,
        staging_dir_resolved: Path,
        src_rel_str: str,
        *,
        verified_parents: set[tuple[Path, Path, Path]] | None = None,
    ) -> tuple[Path, Path, bool]:
        """Validate relative source path and ensure no parent or leaf symlink escapes staging."""
        clean_src_rel = validate_manifest_rel_path(src_rel_str, "source_rel_path")
        src_rel = Path(clean_src_rel)
        rel_parent = src_rel.parent
        parent_key = (staging_dir, staging_dir_resolved, rel_parent)
        if verified_parents is None or parent_key not in verified_parents:
            curr = staging_dir
            deepest_existing = staging_dir
            missing_seen = False
            for part in rel_parent.parts:
                curr = curr / part
                try:
                    st = os.lstat(curr)
                except FileNotFoundError:
                    missing_seen = True
                    continue
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(
                        f"Source parent '{curr}' in staging directory '{staging_dir}' "
                        "must not be a symlink"
                    )
                if not stat.S_ISDIR(st.st_mode):
                    raise ValueError(
                        f"Source parent '{curr}' in staging directory '{staging_dir}' "
                        "is not a directory"
                    )
                if not missing_seen:
                    deepest_existing = curr
            if not deepest_existing.resolve().is_relative_to(staging_dir_resolved):
                raise ValueError(
                    f"Source parent '{staging_dir / rel_parent}' escapes staging directory "
                    f"'{staging_dir}'"
                )
            if verified_parents is not None:
                verified_parents.add(parent_key)

        src_file = staging_dir / src_rel
        try:
            src_st = os.lstat(src_file)
        except FileNotFoundError:
            src_st = None
        except NotADirectoryError:
            raise ValueError(
                f"Source parent '{src_file.parent}' in staging directory '{staging_dir}' "
                "is not a directory"
            ) from None
        if src_st is not None:
            if stat.S_ISLNK(src_st.st_mode):
                raise ValueError(f"Source file '{src_file}' must not be a symlink")
            if not stat.S_ISREG(src_st.st_mode):
                raise ValueError(f"Source path '{src_file}' is not a regular file")
            source_exists = True
        else:
            source_exists = False
        return src_rel, src_file, source_exists

    @staticmethod
    def _validate_dest_within_target_root(
        target_root_dir: Path,
        target_root_resolved: Path,
        rel_str: str,
        field_name: str = "rel_path",
        *,
        verified_parents: set[tuple[Path, Path, Path]] | None = None,
    ) -> tuple[str, Path]:
        """Validate relative destination path and ensure no parent symlink escapes target root."""
        clean_rel = validate_manifest_rel_path(rel_str, field_name)
        rel_path = Path(clean_rel)
        rel_parent = rel_path.parent
        parent_key = (target_root_dir, target_root_resolved, rel_parent)
        if verified_parents is None or parent_key not in verified_parents:
            curr = target_root_dir
            deepest_existing = target_root_dir
            missing_seen = False
            for part in rel_parent.parts:
                curr = curr / part
                try:
                    st = os.lstat(curr)
                except FileNotFoundError:
                    missing_seen = True
                    continue
                if stat.S_ISLNK(st.st_mode):
                    raise ValueError(
                        f"Destination parent '{curr}' under target root '{target_root_dir}' "
                        "must not be a symlink"
                    )
                if not stat.S_ISDIR(st.st_mode):
                    raise ValueError(
                        f"Destination parent '{curr}' under target root '{target_root_dir}' "
                        "is not a directory"
                    )
                if not missing_seen:
                    deepest_existing = curr
            # Resolve the deepest existing ancestor once; all parent links were rejected above.
            if not deepest_existing.resolve().is_relative_to(target_root_resolved):
                raise ValueError(
                    f"Destination '{target_root_dir / rel_path}' escapes target root "
                    f"'{target_root_dir}'"
                )
            if verified_parents is not None:
                verified_parents.add(parent_key)

        dest_path = target_root_dir / rel_path
        try:
            dest_st = os.lstat(dest_path)
        except FileNotFoundError:
            dest_st = None
        except NotADirectoryError:
            raise ValueError(
                f"Destination parent '{dest_path.parent}' under target root '{target_root_dir}' "
                "is not a directory"
            ) from None
        if dest_st is not None and stat.S_ISDIR(dest_st.st_mode):
            raise IsADirectoryError(f"Destination '{dest_path}' is an existing directory")
        return clean_rel, dest_path

    @staticmethod
    def _is_path_owned_by_record(
        dest_path: Path,
        src_file: Path,
        record: DeploymentRecord,
    ) -> tuple[bool, str | None]:
        """Verify whether dest_path on disk is owned by (src_file, record)."""
        if not (dest_path.is_symlink() or dest_path.exists()):
            return False, None

        strategy = (getattr(record, "strategy", "symlink") or "symlink").lower()
        if strategy == "superseded":
            return False, None

        if strategy == "symlink":
            if not dest_path.is_symlink() or src_file.is_symlink():
                return False, None
            try:
                return dest_path.resolve() == src_file.resolve(), None
            except OSError as e:
                logger.debug("Failed resolving symlink %s: %s", dest_path, e)
                return False, None

        if strategy == "hardlink":
            if (
                dest_path.is_symlink()
                or not dest_path.is_file()
                or src_file.is_symlink()
                or not src_file.is_file()
            ):
                return False, None
            try:
                return os.path.samefile(dest_path, src_file), None
            except OSError as e:
                logger.debug("Failed checking samefile for %s and %s: %s", dest_path, src_file, e)
                return False, None

        if strategy == "copy":
            if dest_path.is_symlink() or not dest_path.is_file():
                return False, None
            expected_sha = getattr(record, "sha256", None)
            if not expected_sha:
                if src_file.is_file() and not src_file.is_symlink():
                    try:
                        if dest_path.stat().st_size != src_file.stat().st_size:
                            return False, None
                        expected_sha = compute_file_sha256(src_file)
                    except OSError as e:
                        logger.debug("Failed hashing source file %s: %s", src_file, e)
                        return False, None
                else:
                    return False, None
            try:
                actual_sha = compute_file_sha256(dest_path)
            except OSError as e:
                logger.debug("Failed hashing destination file %s: %s", dest_path, e)
                return False, expected_sha
            return actual_sha == expected_sha, expected_sha

        raise ValueError(f"Unsupported deployment strategy '{strategy}'")

    @staticmethod
    def _is_legacy_path_owned_by_source(
        dest_path: Path,
        src_file: Path,
        expected_strategy: str,
    ) -> tuple[bool, str | None]:
        """Verify whether dest_path on disk belongs to an unindexed legacy staged source."""
        if not (dest_path.is_symlink() or dest_path.exists()):
            return False, None
        if src_file.is_symlink() or not src_file.is_file():
            return False, None

        if dest_path.is_symlink():
            try:
                return dest_path.resolve() == src_file.resolve(), None
            except OSError as e:
                logger.debug("Failed resolving legacy symlink %s: %s", dest_path, e)
                return False, None

        if dest_path.is_file():
            try:
                if os.path.samefile(dest_path, src_file):
                    return True, None
            except OSError as e:
                logger.debug("Failed checking legacy samefile %s: %s", dest_path, e)

            if expected_strategy in ("copy", "hardlink"):
                try:
                    src_sha = compute_file_sha256(src_file)
                    dest_sha = compute_file_sha256(dest_path)
                    return dest_sha == src_sha, src_sha
                except OSError as e:
                    logger.debug("Failed hashing legacy file %s: %s", dest_path, e)
                    return False, None

        return False, None

    @staticmethod
    def _resolve_active_strategy_name(
        plugin: Any,
        src_rel: Path,
        staging_dir: Path,
        target_root_dir: Path,
    ) -> str | None:
        """Resolve strategy name ('symlink', 'hardlink', 'copy'), or None if ignored."""
        if hasattr(plugin, "get_deployment_strategy"):
            strat_obj = plugin.get_deployment_strategy(
                src_rel,
                can_hardlink=is_same_device(staging_dir, target_root_dir),
            )
            if isinstance(strat_obj, IgnoreStrategy):
                return None
            if isinstance(strat_obj, CopyStrategy):
                return "copy"
            if isinstance(strat_obj, HardlinkStrategy):
                return "hardlink"
        return "symlink"

    def _discover_sibling_manifests(
        self,
        staging_dirs: Sequence[Path],
        staging_index: StagingIndex | None = None,
        *,
        preloaded_manifests: Mapping[Path, tuple[Path, DeploymentManifest | None]] | None = None,
    ) -> dict[Path, DeploymentManifest]:
        """Collect manifests of sibling staged mods for competing-provider ownership checks."""
        candidate_dirs: set[Path] = set()
        scanned_parents: set[Path] = set()
        if staging_index and getattr(staging_index, "all_dirs", None):
            candidate_dirs.update(staging_index.all_dirs)
        for sdir in staging_dirs:
            candidate_dirs.add(sdir)
            parent = sdir.parent
            if (
                parent not in scanned_parents
                and parent.exists()
                and parent.is_dir()
                and not parent.is_symlink()
            ):
                try:
                    for entry in parent.iterdir():
                        if entry.is_dir() and not entry.is_symlink():
                            candidate_dirs.add(entry)
                    scanned_parents.add(parent)
                except OSError as e:
                    logger.debug("Failed scanning sibling staging dirs in %s: %s", parent, e)

        manifests: dict[Path, DeploymentManifest] = {}
        for cdir in candidate_dirs:
            if preloaded_manifests and cdir in preloaded_manifests:
                cdir_resolved, loaded = preloaded_manifests[cdir]
                if loaded and loaded.deployed_files:
                    manifests[cdir_resolved] = loaded
                continue
            m_path = cdir / ".dmm_manifest.json"
            if not m_path.exists() or m_path.is_symlink():
                continue
            try:
                loaded = DeploymentManifest.load(m_path)
                if loaded and loaded.deployed_files:
                    manifests[cdir.resolve()] = loaded
            except Exception as e:
                logger.debug("Skipping invalid sibling manifest at %s: %s", m_path, e)
        return manifests

    def _index_manifest_destinations(
        self,
        sibling_manifests: dict[Path, DeploymentManifest],
        resolved_target_roots: dict[str, Path],
        *,
        resolved_parents: dict[Path, Path] | None = None,
    ) -> _OwnershipIndex:
        """Index the read-only preflight snapshot; never cache ownership across mutations."""
        index: _OwnershipIndex = {}
        for staging_dir, manifest in sibling_manifests.items():
            for record in manifest.deployed_files:
                root = resolved_target_roots.get(record.target_root or "game_root")
                if root is not None:
                    key = relink_transaction.lexical_path_key(
                        root / record.rel_path, resolved_parents=resolved_parents
                    )
                    index.setdefault(key, []).append((staging_dir, manifest, record))
        return index

    def _find_competing_mod_owner(
        self,
        path: Path,
        current_staging_dir: Path,
        sibling_manifests: dict[Path, DeploymentManifest],
        resolved_target_roots: dict[str, Path],
        *,
        ownership_index: _OwnershipLookup | None = None,
        resolved_parents: dict[Path, Path] | None = None,
        current_staging_resolved: Path | None = None,
    ) -> tuple[bool, Path | None, DeploymentManifest | None]:
        """Look up candidate owners, then verify current filesystem ownership."""
        if ownership_index is None:
            ownership_index = _OwnershipLookup()
        if ownership_index.entries is None:
            ownership_index.entries = self._index_manifest_destinations(
                sibling_manifests, resolved_target_roots, resolved_parents=resolved_parents
            )
        target_key = relink_transaction.lexical_path_key(path, resolved_parents=resolved_parents)
        curr_resolved = (
            current_staging_resolved
            if current_staging_resolved is not None
            else current_staging_dir.resolve()
        )
        for other_sdir, other_manifest, other_rec in ownership_index.entries.get(target_key, ()):
            if other_sdir == curr_resolved:
                continue
            other_src_rel = other_rec.source_rel_path or other_rec.rel_path
            other_src_file = other_sdir / other_src_rel
            if other_src_file.is_symlink():
                continue
            owned, _ = self._is_path_owned_by_record(path, other_src_file, other_rec)
            if owned:
                return True, other_sdir, other_manifest
        return False, None, None

    def _find_legacy_deployed_orderable_path(
        self,
        src_rel: Path,
        src_file: Path,
        current_staging_dir: Path,
        target_root_dir: Path,
        target_root_resolved: Path,
        sibling_manifests: dict[Path, DeploymentManifest] | None,
        resolved_target_roots: dict[str, Path],
        claimed_old_paths: set[Path] | None = None,
        ownership_index: _OwnershipLookup | None = None,
        resolved_parents: dict[Path, Path] | None = None,
        verified_dest_parents: set[tuple[Path, Path, Path]] | None = None,
    ) -> tuple[str, Path] | None:
        """Locate an existing symlink or hardlink in target_root_dir/src_rel.parent for src_file."""
        if ownership_index is None:
            ownership_index = _OwnershipLookup()
        parent_dir = target_root_dir / src_rel.parent
        try:
            if not parent_dir.exists() or not parent_dir.is_dir():
                return None
            if not parent_dir.resolve().is_relative_to(target_root_resolved):
                return None
            src_resolved = src_file.resolve()
            entries = sorted(parent_dir.iterdir(), key=lambda p: p.name)
        except OSError as err:
            logger.debug("Failed reading parent dir %s for legacy link scan: %s", parent_dir, err)
            return None

        curr_resolved = current_staging_dir.resolve()
        for entry in entries:
            if entry.name.startswith(".dmm_"):
                continue
            if entry.suffix.lower() != src_rel.suffix.lower():
                continue
            entry_key = relink_transaction.lexical_path_key(
                entry, resolved_parents=resolved_parents
            )
            if claimed_old_paths is not None and entry_key in claimed_old_paths:
                continue
            try:
                matched = False
                if entry.is_symlink():
                    matched = entry.resolve() == src_resolved
                elif entry.is_file():
                    matched = os.path.samefile(entry, src_file)
                if not matched:
                    continue
                if sibling_manifests:
                    comp_owned, _, _ = self._find_competing_mod_owner(
                        entry,
                        current_staging_dir,
                        sibling_manifests,
                        resolved_target_roots,
                        ownership_index=ownership_index,
                        resolved_parents=resolved_parents,
                        current_staging_resolved=curr_resolved,
                    )
                    if comp_owned:
                        continue
                rel_cand = (src_rel.parent / entry.name).as_posix()
                return self._validate_dest_within_target_root(
                    target_root_dir,
                    target_root_resolved,
                    rel_cand,
                    "legacy_old_rel",
                    verified_parents=verified_dest_parents,
                )
            except (OSError, ValueError) as err:
                logger.debug("Skipping candidate %s during legacy link scan: %s", entry, err)
                continue
        return None

    def _build_fallback_mod_plan(
        self,
        mod_uid: str,
        order_idx: int | None,
        sdir: Path,
        tier_val: str | None,
        dest_spec: str | dict[str, Path],
        resolved_target_roots: dict[str, Path],
        plugin: Any,
        owned_vacated_paths: set[Path],
        planned_destinations: dict[Path, tuple[str, Path]],
        planned_non_orderable_items: dict[Path, _ValidatedRelinkItem],
        *,
        runtime_targets: dict[str, str],
        sibling_manifests: dict[Path, DeploymentManifest] | None = None,
        claimed_old_paths: set[Path] | None = None,
        conflict_service: Any | None = None,
        game_domain: str | None = None,
        profile_id: str | None = None,
        preserve_superseded: bool = False,
        ownership_index: _OwnershipLookup | None = None,
        resolved_parents: dict[Path, Path] | None = None,
        verified_source_parents: set[tuple[Path, Path, Path]] | None = None,
        verified_dest_parents: set[tuple[Path, Path, Path]] | None = None,
        verified_target_roots: dict[str, tuple[str, Path, Path]] | None = None,
    ) -> _ValidatedModRelinkPlan:
        """Build a preflight-validated relink/deployment plan for an unindexed fallback mod."""
        if ownership_index is None:
            ownership_index = _OwnershipLookup()
        sdir_resolved = relink_transaction.validate_staging_dir(sdir)
        manifest_path = sdir / ".dmm_manifest.json"
        prior_existed = os.path.lexists(manifest_path)

        marker_path = sdir / ".dmm_staged"
        try:
            file_name = marker_path.read_text(encoding="utf-8").strip() or sdir.name
        except OSError as e:
            logger.debug("Failed reading .dmm_staged in %s: %s", sdir, e)
            file_name = sdir.name

        eff_mod_uid = extract_mod_uid_from_staging_dir_name(sdir.name) or mod_uid
        manifest = DeploymentManifest(mod_uid=eff_mod_uid, file_name=file_name, deployed_files=[])
        items: list[_ValidatedRelinkItem] = []

        prefix_len = len(str(sdir)) + 1
        staged_entries: list[tuple[Path, Path]] = []
        for root, dirs, files in os.walk(str(sdir)):
            dirs.sort()
            files.sort()
            for d in dirs:
                dir_path = Path(root, d)
                if dir_path.is_symlink() or not dir_path.resolve().is_relative_to(sdir_resolved):
                    raise ValueError(
                        f"Source directory '{dir_path}' in staging directory '{sdir}' "
                        "must not be a symlink or escape staging"
                    )
            rel_dir = root[prefix_len:]
            for f in files:
                if f.startswith(".dmm_"):
                    continue
                raw_rel = (Path(rel_dir, f) if rel_dir else Path(f)).as_posix()
                src_rel, src_file, source_exists = self._validate_source_within_staging(
                    sdir,
                    sdir_resolved,
                    raw_rel,
                    verified_parents=verified_source_parents,
                )
                if not source_exists:
                    raise FileNotFoundError(
                        f"Missing staged source file '{src_file}' for mod '{eff_mod_uid}'"
                    )
                staged_entries.append((src_rel, src_file))

        for src_rel, src_file in staged_entries:
            rule = (
                plugin.get_deployment_rule(src_rel)
                if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "get_deployment_rule")
                else None
            )
            raw_root_id = (
                rule.target_root
                if rule and isinstance(getattr(rule, "target_root", None), str)
                else "game_root"
            )
            target_root_id, target_root_dir, target_root_resolved = self._require_valid_target_root(
                runtime_targets.get(raw_root_id, raw_root_id),
                resolved_target_roots,
                src_rel.as_posix(),
                verified_target_roots=verified_target_roots,
            )

            strategy = self._resolve_active_strategy_name(plugin, src_rel, sdir, target_root_dir)
            if strategy is None:
                continue

            old_rel_str, old_path = self._validate_dest_within_target_root(
                target_root_dir,
                target_root_resolved,
                src_rel.as_posix(),
                "rel_path",
                verified_parents=verified_dest_parents,
            )
            is_orderable = bool(
                plugin.deploy_order.enabled and plugin.deploy_order.is_orderable_path(src_rel)
            )
            if is_orderable:
                if isinstance(dest_spec, dict):
                    expected_dest_rel = dest_spec.get(src_rel.as_posix(), src_rel)
                else:
                    expected_name = f"{dest_spec}{src_rel.name}" if dest_spec else src_rel.name
                    expected_dest_rel = src_rel.parent / expected_name
            else:
                expected_dest_rel = src_rel

            expected_rel_posix = expected_dest_rel.as_posix()
            if expected_rel_posix == old_rel_str:
                new_rel_str, new_path = old_rel_str, old_path
            else:
                new_rel_str, new_path = self._validate_dest_within_target_root(
                    target_root_dir,
                    target_root_resolved,
                    expected_rel_posix,
                    "expected_dest_rel",
                    verified_parents=verified_dest_parents,
                )

            old_lstat = self._lstat_snapshot(old_path)
            old_existed = old_lstat is not None
            old_owned_by_self, src_sha = self._is_legacy_path_owned_by_source(
                old_path, src_file, strategy
            )
            if old_owned_by_self and sibling_manifests:
                comp_owned, _, _ = self._find_competing_mod_owner(
                    old_path,
                    sdir,
                    sibling_manifests,
                    resolved_target_roots,
                    ownership_index=ownership_index,
                    resolved_parents=resolved_parents,
                    current_staging_resolved=sdir_resolved,
                )
                if comp_owned:
                    old_owned_by_self = False
            if not old_owned_by_self and is_orderable:
                found_legacy = self._find_legacy_deployed_orderable_path(
                    src_rel,
                    src_file,
                    sdir,
                    target_root_dir,
                    target_root_resolved,
                    sibling_manifests,
                    resolved_target_roots,
                    claimed_old_paths=claimed_old_paths,
                    ownership_index=ownership_index,
                    resolved_parents=resolved_parents,
                    verified_dest_parents=verified_dest_parents,
                )
                if found_legacy is not None:
                    old_rel_str, old_path = found_legacy
                    old_lstat = self._lstat_snapshot(old_path)
                    old_existed = old_lstat is not None
                    old_owned_by_self = True
            old_key: Path | None = None
            if old_existed and old_owned_by_self:
                old_key = relink_transaction.lexical_path_key(
                    old_path, resolved_parents=resolved_parents
                )
                if claimed_old_paths is not None:
                    claimed_old_paths.add(old_key)
                if old_rel_str != new_rel_str:
                    owned_vacated_paths.add(old_key)

            dest_key = relink_transaction.lexical_path_key(
                new_path, resolved_parents=resolved_parents
            )
            new_lstat = old_lstat if old_rel_str == new_rel_str else self._lstat_snapshot(new_path)
            new_existed = new_lstat is not None

            if preserve_superseded and conflict_service and game_domain:
                dom_winner: str | None = None
                try:
                    active_prof = profile_id or conflict_service.get_active_profile_id(game_domain)
                    if hasattr(conflict_service, "get_path_superseded_by"):
                        dom_winner = conflict_service.get_path_superseded_by(
                            game_domain=game_domain,
                            profile_id=active_prof,
                            mod_uid=eff_mod_uid,
                            rel_path=src_rel.as_posix(),
                            actual_deployed_path=new_path,
                            source_folder=sdir.name,
                        )
                    elif conflict_service.is_path_superseded(
                        game_domain=game_domain,
                        profile_id=active_prof,
                        mod_uid=eff_mod_uid,
                        rel_path=src_rel.as_posix(),
                        actual_deployed_path=new_path,
                        source_folder=sdir.name,
                    ):
                        dom_winner = ""
                except Exception as e:
                    logger.debug("Failed checking supersede status in fallback relink: %s", e)

                if dom_winner is not None:
                    sup_sha = src_sha or compute_file_sha256(src_file)
                    sup_rec = DeploymentRecord(
                        rel_path=new_rel_str,
                        strategy="superseded",
                        source_rel_path=src_rel.as_posix(),
                        sha256=sup_sha,
                        overridden_by=dom_winner or None,
                        target_root=target_root_id,
                    )
                    manifest.deployed_files.append(sup_rec)
                    if old_existed and old_owned_by_self and old_rel_str != new_rel_str:
                        items.append(
                            _ValidatedRelinkItem(
                                mod_uid=mod_uid,
                                staging_dir=sdir,
                                record=sup_rec,
                                strategy="superseded",
                                target_root_id=target_root_id,
                                target_root_dir=target_root_dir,
                                target_root_resolved=target_root_resolved,
                                src_rel=src_rel,
                                src_file=src_file,
                                source_exists=True,
                                old_rel_str=old_rel_str,
                                new_rel_str=new_rel_str,
                                old_path=old_path,
                                new_path=new_path,
                                old_existed=old_existed,
                                old_owned_by_self=True,
                                new_existed=new_existed,
                                new_vacated_by_plan=False,
                                expected_sha256=sup_sha,
                                deploy_new=False,
                                is_orderable=is_orderable,
                                old_key=old_key,
                                new_key=dest_key,
                                old_lstat=old_lstat,
                                new_lstat=new_lstat,
                            )
                        )
                    continue

            if is_orderable:
                if dest_key in planned_destinations and planned_destinations[dest_key] != (
                    mod_uid,
                    src_file,
                ):
                    raise DeployOrderCollisionError(
                        new_path, (planned_destinations[dest_key][0], mod_uid)
                    )
                planned_destinations[dest_key] = (mod_uid, src_file)
            elif dest_key in planned_non_orderable_items:
                planned_non_orderable_items[dest_key].deploy_new = False

            expected_sha = (
                (src_sha or compute_file_sha256(src_file)) if strategy == "copy" else None
            )
            rec = DeploymentRecord(
                rel_path=new_rel_str,
                strategy=strategy,
                source_rel_path=src_rel.as_posix(),
                sha256=expected_sha,
                target_root=target_root_id,
            )
            manifest.deployed_files.append(rec)
            item = _ValidatedRelinkItem(
                mod_uid=mod_uid,
                staging_dir=sdir,
                record=rec,
                strategy=strategy,
                target_root_id=target_root_id,
                target_root_dir=target_root_dir,
                target_root_resolved=target_root_resolved,
                src_rel=src_rel,
                src_file=src_file,
                source_exists=True,
                old_rel_str=old_rel_str,
                new_rel_str=new_rel_str,
                old_path=old_path,
                new_path=new_path,
                old_existed=old_existed,
                old_owned_by_self=old_owned_by_self,
                new_existed=new_existed,
                new_vacated_by_plan=False,
                expected_sha256=expected_sha,
                deploy_new=True,
                is_orderable=is_orderable,
                old_key=old_key,
                new_key=dest_key,
                old_lstat=old_lstat,
                new_lstat=new_lstat,
            )
            if not is_orderable:
                planned_non_orderable_items[dest_key] = item
            items.append(item)

        return _ValidatedModRelinkPlan(
            mod_uid=mod_uid,
            order_index=order_idx,
            staging_dir=sdir,
            tier=tier_val,
            manifest=manifest,
            manifest_path=manifest_path,
            items=items,
            prior_manifest_existed=prior_existed,
            is_fallback=True,
            staging_dir_resolved=sdir_resolved,
        )

    def _preflight_validate_manifest_records(
        self,
        sdir: Path,
        manifest: DeploymentManifest,
        resolved_target_roots: dict[str, Path],
        plugin: Any,
        *,
        sdir_resolved: Path | None = None,
        prior_manifest_existed: bool | None = None,
        verified_source_parents: set[tuple[Path, Path, Path]] | None = None,
        verified_dest_parents: set[tuple[Path, Path, Path]] | None = None,
        verified_target_roots: dict[str, tuple[str, Path, Path]] | None = None,
    ) -> _ValidatedManifestPreflight:
        """Validate staging dir, manifest records (including non-orderable), and target roots."""
        resolved_sdir = (
            sdir_resolved
            if sdir_resolved is not None
            else relink_transaction.validate_staging_dir(sdir)
        )
        manifest_path = sdir / ".dmm_manifest.json"
        existed = (
            prior_manifest_existed
            if prior_manifest_existed is not None
            else os.path.lexists(manifest_path)
        )
        validated_records: list[_ValidatedManifestRecord] = []
        for rec in manifest.deployed_files:
            src_rel_str = rec.source_rel_path or rec.rel_path
            src_rel, src_file, source_exists = self._validate_source_within_staging(
                sdir,
                resolved_sdir,
                src_rel_str,
                verified_parents=verified_source_parents,
            )
            target_root_id, target_root_dir, target_root_resolved = self._require_valid_target_root(
                getattr(rec, "target_root", None) or "game_root",
                resolved_target_roots,
                src_rel.as_posix(),
                verified_target_roots=verified_target_roots,
            )
            old_rel_str, old_path = self._validate_dest_within_target_root(
                target_root_dir,
                target_root_resolved,
                rec.rel_path,
                "rel_path",
                verified_parents=verified_dest_parents,
            )
            validated_records.append(
                _ValidatedManifestRecord(
                    record=rec,
                    src_rel=src_rel,
                    src_file=src_file,
                    source_exists=source_exists,
                    target_root_id=target_root_id,
                    target_root_dir=target_root_dir,
                    target_root_resolved=target_root_resolved,
                    old_rel_str=old_rel_str,
                    old_path=old_path,
                    is_orderable=bool(plugin.deploy_order.is_orderable_path(src_rel)),
                )
            )
        return _ValidatedManifestPreflight(
            staging_dir=sdir,
            staging_dir_resolved=resolved_sdir,
            manifest=manifest,
            manifest_path=manifest_path,
            prior_manifest_existed=existed,
            records=validated_records,
        )

    @timed("fs")
    def _build_and_validate_relink_plan(
        self,
        candidates: Sequence[
            tuple[
                str,
                int | None,
                Path,
                str | None,
                DeploymentManifest | None,
                str | dict[str, Path],
            ]
        ],
        resolved_target_roots: dict[str, Path],
        plugin: Any,
        sibling_manifests: dict[Path, DeploymentManifest],
        *,
        fallback_candidates: Sequence[
            tuple[str, int | None, Path, str | None, str | dict[str, Path]]
        ] = (),
        conflict_service: Any | None = None,
        game_domain: str | None = None,
        profile_id: str | None = None,
        preserve_superseded: bool = False,
        prevalidated_manifests: Mapping[Path, _ValidatedManifestPreflight] | None = None,
        verified_source_parents: set[tuple[Path, Path, Path]] | None = None,
        verified_dest_parents: set[tuple[Path, Path, Path]] | None = None,
        resolved_parents: dict[Path, Path] | None = None,
        verified_target_roots: dict[str, tuple[str, Path, Path]] | None = None,
        ownership_index: _OwnershipLookup | None = None,
    ) -> list[_ValidatedModRelinkPlan]:
        """Preflight all candidate relinks before any filesystem or database mutation."""
        if verified_source_parents is None:
            verified_source_parents = set()
        if verified_dest_parents is None:
            verified_dest_parents = set()
        if resolved_parents is None:
            resolved_parents = {}
        if verified_target_roots is None:
            verified_target_roots = {}
        if ownership_index is None:
            ownership_index = _OwnershipLookup()
        mod_plans: list[_ValidatedModRelinkPlan] = []
        owned_vacated_paths: set[Path] = set()
        claimed_old_paths: set[Path] = set()
        planned_destinations: dict[Path, tuple[str, Path]] = {}
        planned_non_orderable_items: dict[Path, _ValidatedRelinkItem] = {}
        runtime_targets = (
            plugin.get_runtime_target_ids(resolved_target_roots["game_root"])
            if isinstance(plugin, BaseGamePlugin)
            else {}
        )

        for mod_uid, order_idx, sdir, tier_val, manifest, dest_spec in candidates:
            if manifest is None or not manifest.deployed_files:
                mod_plans.append(
                    self._build_fallback_mod_plan(
                        mod_uid,
                        order_idx,
                        sdir,
                        tier_val,
                        dest_spec,
                        resolved_target_roots,
                        plugin,
                        owned_vacated_paths,
                        planned_destinations,
                        planned_non_orderable_items,
                        runtime_targets=runtime_targets,
                        sibling_manifests=sibling_manifests,
                        claimed_old_paths=claimed_old_paths,
                        conflict_service=conflict_service,
                        game_domain=game_domain,
                        profile_id=profile_id,
                        preserve_superseded=preserve_superseded,
                        ownership_index=ownership_index,
                        resolved_parents=resolved_parents,
                        verified_source_parents=verified_source_parents,
                        verified_dest_parents=verified_dest_parents,
                        verified_target_roots=verified_target_roots,
                    )
                )
                continue

            preflight = prevalidated_manifests.get(sdir) if prevalidated_manifests else None
            if preflight is None or preflight.manifest is not manifest:
                preflight = self._preflight_validate_manifest_records(
                    sdir,
                    manifest,
                    resolved_target_roots,
                    plugin,
                    verified_source_parents=verified_source_parents,
                    verified_dest_parents=verified_dest_parents,
                    verified_target_roots=verified_target_roots,
                )

            sdir_resolved = preflight.staging_dir_resolved
            manifest_path = preflight.manifest_path
            prior_existed = preflight.prior_manifest_existed
            items: list[_ValidatedRelinkItem] = []
            seen_orderable_src_rels: set[str] = set()

            for v_rec in preflight.records:
                if not v_rec.is_orderable:
                    continue
                r = v_rec.record
                src_rel = v_rec.src_rel
                src_file = v_rec.src_file
                source_exists = v_rec.source_exists
                target_root_id = v_rec.target_root_id
                target_root_dir = v_rec.target_root_dir
                target_root_resolved = v_rec.target_root_resolved
                old_rel_str = v_rec.old_rel_str
                old_path = v_rec.old_path

                seen_orderable_src_rels.add(src_rel.as_posix())

                if not source_exists:
                    raise FileNotFoundError(
                        f"Missing staged source file '{src_file}' for mod '{manifest.mod_uid}'"
                    )

                if isinstance(dest_spec, dict):
                    expected_dest_rel = dest_spec.get(src_rel.as_posix())
                    if expected_dest_rel is None:
                        continue
                else:
                    expected_name = f"{dest_spec}{src_rel.name}" if dest_spec else src_rel.name
                    expected_dest_rel = src_rel.parent / expected_name

                expected_rel_posix = expected_dest_rel.as_posix()
                if expected_rel_posix == old_rel_str:
                    new_rel_str, new_path = old_rel_str, old_path
                else:
                    new_rel_str, new_path = self._validate_dest_within_target_root(
                        target_root_dir,
                        target_root_resolved,
                        expected_rel_posix,
                        "expected_dest_rel",
                        verified_parents=verified_dest_parents,
                    )

                raw_strategy = (getattr(r, "strategy", "symlink") or "symlink").lower()
                if raw_strategy == "superseded":
                    if old_rel_str == new_rel_str:
                        continue
                    resolved_strat = self._resolve_active_strategy_name(
                        plugin, src_rel, sdir, target_root_dir
                    )
                    if resolved_strat is None:
                        continue
                    strategy = resolved_strat
                elif raw_strategy in ("symlink", "hardlink", "copy"):
                    strategy = raw_strategy
                else:
                    raise ValueError(f"Unsupported deployment strategy '{raw_strategy}'")

                dest_key = relink_transaction.lexical_path_key(
                    new_path, resolved_parents=resolved_parents
                )
                if dest_key in planned_destinations and planned_destinations[dest_key] != (
                    mod_uid,
                    src_file,
                ):
                    raise DeployOrderCollisionError(
                        new_path, (planned_destinations[dest_key][0], mod_uid)
                    )
                planned_destinations[dest_key] = (mod_uid, src_file)

                if old_rel_str == new_rel_str:
                    claimed_old_paths.add(
                        relink_transaction.lexical_path_key(
                            old_path, resolved_parents=resolved_parents
                        )
                    )
                    continue

                old_lstat = self._lstat_snapshot(old_path)
                old_existed = old_lstat is not None
                old_owned_by_self, expected_sha = self._is_path_owned_by_record(
                    old_path, src_file, r
                )
                old_key: Path | None = None
                if old_existed:
                    if old_owned_by_self:
                        old_key = relink_transaction.lexical_path_key(
                            old_path, resolved_parents=resolved_parents
                        )
                        claimed_old_paths.add(old_key)
                        owned_vacated_paths.add(old_key)
                    else:
                        competing_owned, _, _ = self._find_competing_mod_owner(
                            old_path,
                            sdir,
                            sibling_manifests,
                            resolved_target_roots,
                            ownership_index=ownership_index,
                            resolved_parents=resolved_parents,
                            current_staging_resolved=sdir_resolved,
                        )
                        if not competing_owned:
                            raise FileExistsError(
                                f"Refusing to remove or replace '{old_path}': existing entry is "
                                f"not owned by mod '{manifest.mod_uid}' or was modified externally"
                            )

                if strategy == "copy" and expected_sha is None and source_exists:
                    expected_sha = compute_file_sha256(src_file)

                new_lstat = self._lstat_snapshot(new_path)
                new_existed = new_lstat is not None
                items.append(
                    _ValidatedRelinkItem(
                        mod_uid=mod_uid,
                        staging_dir=sdir,
                        record=r,
                        strategy=strategy,
                        target_root_id=target_root_id,
                        target_root_dir=target_root_dir,
                        target_root_resolved=target_root_resolved,
                        src_rel=src_rel,
                        src_file=src_file,
                        source_exists=source_exists,
                        old_rel_str=old_rel_str,
                        new_rel_str=new_rel_str,
                        old_path=old_path,
                        new_path=new_path,
                        old_existed=old_existed,
                        old_owned_by_self=old_owned_by_self,
                        new_existed=new_existed,
                        new_vacated_by_plan=False,
                        expected_sha256=expected_sha,
                        old_key=old_key,
                        new_key=dest_key,
                        old_lstat=old_lstat,
                        new_lstat=new_lstat,
                    )
                )

            if isinstance(dest_spec, dict):
                for src_rel_posix, expected_dest_rel in dest_spec.items():
                    if src_rel_posix in seen_orderable_src_rels:
                        continue
                    src_rel, src_file, source_exists = self._validate_source_within_staging(
                        sdir,
                        sdir_resolved,
                        src_rel_posix,
                        verified_parents=verified_source_parents,
                    )
                    if not source_exists:
                        raise FileNotFoundError(
                            f"Missing staged source file '{src_file}' for mod '{manifest.mod_uid}'"
                        )
                    rule = (
                        plugin.get_deployment_rule(src_rel)
                        if isinstance(plugin, BaseGamePlugin)
                        and hasattr(plugin, "get_deployment_rule")
                        else None
                    )
                    raw_root_id = (
                        rule.target_root
                        if rule and isinstance(getattr(rule, "target_root", None), str)
                        else "game_root"
                    )
                    target_root_id, target_root_dir, target_root_resolved = (
                        self._require_valid_target_root(
                            runtime_targets.get(raw_root_id, raw_root_id),
                            resolved_target_roots,
                            src_rel.as_posix(),
                            verified_target_roots=verified_target_roots,
                        )
                    )
                    strategy_opt = self._resolve_active_strategy_name(
                        plugin, src_rel, sdir, target_root_dir
                    )
                    if strategy_opt is None:
                        continue
                    strategy = strategy_opt
                    old_rel_str, old_path = self._validate_dest_within_target_root(
                        target_root_dir,
                        target_root_resolved,
                        src_rel.as_posix(),
                        "rel_path",
                        verified_parents=verified_dest_parents,
                    )
                    expected_rel_posix = expected_dest_rel.as_posix()
                    if expected_rel_posix == old_rel_str:
                        new_rel_str, new_path = old_rel_str, old_path
                    else:
                        new_rel_str, new_path = self._validate_dest_within_target_root(
                            target_root_dir,
                            target_root_resolved,
                            expected_rel_posix,
                            "expected_dest_rel",
                            verified_parents=verified_dest_parents,
                        )
                    dest_key = relink_transaction.lexical_path_key(
                        new_path, resolved_parents=resolved_parents
                    )
                    if dest_key in planned_destinations and planned_destinations[dest_key] != (
                        mod_uid,
                        src_file,
                    ):
                        raise DeployOrderCollisionError(
                            new_path, (planned_destinations[dest_key][0], mod_uid)
                        )
                    planned_destinations[dest_key] = (mod_uid, src_file)

                    old_lstat = self._lstat_snapshot(old_path)
                    old_existed = old_lstat is not None
                    old_owned_by_self, src_sha = self._is_legacy_path_owned_by_source(
                        old_path, src_file, strategy
                    )
                    if old_owned_by_self and sibling_manifests:
                        comp_owned, _, _ = self._find_competing_mod_owner(
                            old_path,
                            sdir,
                            sibling_manifests,
                            resolved_target_roots,
                            ownership_index=ownership_index,
                            resolved_parents=resolved_parents,
                            current_staging_resolved=sdir_resolved,
                        )
                        if comp_owned:
                            old_owned_by_self = False
                    if not old_owned_by_self:
                        found_legacy = self._find_legacy_deployed_orderable_path(
                            src_rel,
                            src_file,
                            sdir,
                            target_root_dir,
                            target_root_resolved,
                            sibling_manifests,
                            resolved_target_roots,
                            claimed_old_paths=claimed_old_paths,
                            ownership_index=ownership_index,
                            resolved_parents=resolved_parents,
                            verified_dest_parents=verified_dest_parents,
                        )
                        if found_legacy is not None:
                            old_rel_str, old_path = found_legacy
                            old_lstat = self._lstat_snapshot(old_path)
                            old_existed = old_lstat is not None
                            old_owned_by_self = True
                    old_key = None
                    if old_existed and old_owned_by_self:
                        old_key = relink_transaction.lexical_path_key(
                            old_path, resolved_parents=resolved_parents
                        )
                        claimed_old_paths.add(old_key)
                        if old_rel_str != new_rel_str:
                            owned_vacated_paths.add(old_key)

                    expected_sha = (
                        (src_sha or compute_file_sha256(src_file)) if strategy == "copy" else None
                    )
                    new_rec = DeploymentRecord(
                        rel_path=new_rel_str,
                        strategy=strategy,
                        source_rel_path=src_rel.as_posix(),
                        sha256=expected_sha,
                        target_root=target_root_id,
                    )
                    new_lstat = (
                        old_lstat if old_rel_str == new_rel_str else self._lstat_snapshot(new_path)
                    )
                    items.append(
                        _ValidatedRelinkItem(
                            mod_uid=mod_uid,
                            staging_dir=sdir,
                            record=new_rec,
                            strategy=strategy,
                            target_root_id=target_root_id,
                            target_root_dir=target_root_dir,
                            target_root_resolved=target_root_resolved,
                            src_rel=src_rel,
                            src_file=src_file,
                            source_exists=True,
                            old_rel_str=old_rel_str,
                            new_rel_str=new_rel_str,
                            old_path=old_path,
                            new_path=new_path,
                            old_existed=old_existed,
                            old_owned_by_self=old_owned_by_self,
                            new_existed=new_lstat is not None,
                            new_vacated_by_plan=False,
                            expected_sha256=expected_sha,
                            deploy_new=True,
                            is_orderable=True,
                            old_key=old_key,
                            new_key=dest_key,
                            old_lstat=old_lstat,
                            new_lstat=new_lstat,
                        )
                    )

            mod_plans.append(
                _ValidatedModRelinkPlan(
                    mod_uid=mod_uid,
                    order_index=order_idx,
                    staging_dir=sdir,
                    tier=tier_val,
                    manifest=manifest,
                    manifest_path=manifest_path,
                    items=items,
                    prior_manifest_existed=prior_existed,
                    is_fallback=False,
                    staging_dir_resolved=sdir_resolved,
                )
            )

        for f_uid, f_oidx, f_sdir, f_tier, f_dest_spec in fallback_candidates:
            mod_plans.append(
                self._build_fallback_mod_plan(
                    f_uid,
                    f_oidx,
                    f_sdir,
                    f_tier,
                    f_dest_spec,
                    resolved_target_roots,
                    plugin,
                    owned_vacated_paths,
                    planned_destinations,
                    planned_non_orderable_items,
                    runtime_targets=runtime_targets,
                    sibling_manifests=sibling_manifests,
                    claimed_old_paths=claimed_old_paths,
                    conflict_service=conflict_service,
                    game_domain=game_domain,
                    profile_id=profile_id,
                    preserve_superseded=preserve_superseded,
                    ownership_index=ownership_index,
                    resolved_parents=resolved_parents,
                    verified_source_parents=verified_source_parents,
                    verified_dest_parents=verified_dest_parents,
                    verified_target_roots=verified_target_roots,
                )
            )

        for plan in mod_plans:
            for item in plan.items:
                if not item.deploy_new or not item.new_existed:
                    continue
                new_key = (
                    item.new_key
                    if item.new_key is not None
                    else relink_transaction.lexical_path_key(
                        item.new_path, resolved_parents=resolved_parents
                    )
                )
                if new_key in owned_vacated_paths:
                    item.new_vacated_by_plan = True
                    continue
                if plan.is_fallback:
                    already_self, _ = self._is_legacy_path_owned_by_source(
                        item.new_path, item.src_file, item.strategy
                    )
                    if already_self:
                        continue
                    if not item.is_orderable:
                        comp_owned, _, _ = self._find_competing_mod_owner(
                            item.new_path,
                            plan.staging_dir,
                            sibling_manifests,
                            resolved_target_roots,
                            ownership_index=ownership_index,
                            resolved_parents=resolved_parents,
                        )
                        if comp_owned:
                            continue
                else:
                    already_self, _ = self._is_path_owned_by_record(
                        item.new_path, item.src_file, item.record
                    )
                    if already_self:
                        continue
                raise FileExistsError(
                    f"Refusing to overwrite existing destination '{item.new_path}': "
                    "path is owned by another provider or unmanaged file"
                )

        return mod_plans

    @staticmethod
    def _open_nofollow_readonly(path: Path) -> io.BufferedReader:
        """Open path read-only without following symlinks or blocking on FIFOs."""
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_NONBLOCK", 0)
        )
        fd = os.open(path, flags)
        fd_owned = True
        try:
            fh = os.fdopen(fd, "rb")
            fd_owned = False
            return fh
        finally:
            if fd_owned:
                os.close(fd)

    @staticmethod
    def _try_same_dir_copy_relink(
        item: _ValidatedRelinkItem,
        *,
        old_st: _LstatSnapshot,
        prep_path: Path,
    ) -> str | None:
        """Prepare a verified same-directory copy prefix rename via O(1) hardlink.

        Verifies live regular-file identity, inode separation from staging, and exact
        byte-for-byte equality between the verified deployed copy and the staged source
        before linking. Returns 'copy' when prep_path is linked directly to the unchanged
        deployed copy in the same directory (zero payload bytes copied), or None if the
        caller must fall back to copying current bytes from staging.
        """
        if not stat.S_ISREG(old_st[0]) or item.expected_sha256 is None:
            return None

        try:
            src_fh = RelinkService._open_nofollow_readonly(item.src_file)
        except FileNotFoundError:
            raise FileNotFoundError(f"Missing staged source file '{item.src_file}'") from None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EISDIR):
                raise ValueError(
                    f"Source file '{item.src_file}' must be a regular file, not a symlink or "
                    "directory"
                ) from None
            raise

        with src_fh:
            src_st = os.fstat(src_fh.fileno())
            if not stat.S_ISREG(src_st.st_mode):
                raise ValueError(
                    f"Source file '{item.src_file}' must be a regular file, not a symlink or "
                    "directory"
                )
            # Never link copy-strategy outputs directly to the staging source inode.
            if (old_st[1], old_st[2]) == (src_st.st_dev, src_st.st_ino):
                return None
            # Scripts needing exec bit use fresh copy so backups stay untouched.
            if item.src_file.name.endswith(".sh") and not (old_st[0] & 0o100):
                return None
            if old_st[3] != src_st.st_size:
                return None

            try:
                old_fh = RelinkService._open_nofollow_readonly(item.old_path)
            except FileNotFoundError:
                return None
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.EISDIR):
                    return None
                raise

            with old_fh:
                live_old_st = os.fstat(old_fh.fileno())
                if not stat.S_ISREG(live_old_st.st_mode):
                    return None
                if (live_old_st.st_dev, live_old_st.st_ino) != (old_st[1], old_st[2]):
                    return None
                if (live_old_st.st_dev, live_old_st.st_ino) == (src_st.st_dev, src_st.st_ino):
                    return None
                if item.src_file.name.endswith(".sh") and not (live_old_st.st_mode & 0o100):
                    return None
                if live_old_st.st_size != src_st.st_size:
                    return None

                while True:
                    old_chunk = old_fh.read(_COPY_IDENTITY_CHUNK_SIZE)
                    src_chunk = src_fh.read(_COPY_IDENTITY_CHUNK_SIZE)
                    if old_chunk is None or src_chunk is None or old_chunk != src_chunk:
                        return None
                    if old_chunk == b"":
                        break

                prep_path.unlink(missing_ok=True)
                try:
                    os.link(item.old_path, prep_path)
                except OSError as exc:
                    prep_path.unlink(missing_ok=True)
                    if exc.errno in relink_transaction.HARDLINK_FALLBACK_ERRNOS:
                        logger.debug(
                            "Same-directory link failed for copy relink %s -> %s, "
                            "falling back to copy: %s",
                            item.old_path,
                            prep_path,
                            exc,
                        )
                        return None
                    raise

                try:
                    prep_st = os.lstat(prep_path)
                except OSError:
                    prep_path.unlink(missing_ok=True)
                    return None
                if not stat.S_ISREG(prep_st.st_mode) or (prep_st.st_dev, prep_st.st_ino) != (
                    live_old_st.st_dev,
                    live_old_st.st_ino,
                ):
                    prep_path.unlink(missing_ok=True)
                    return None
                return "copy"

    @timed("fs")
    def _execute_validated_relink_plans(
        self,
        mod_plans: Sequence[_ValidatedModRelinkPlan],
        *,
        conflict_service: Any | None = None,
        mod_completed_callback: Callable[[_ValidatedModRelinkPlan, list[Path]], None] | None = None,
        commit_hook: Callable[[], None] | None = None,
        _txn_ctx: CompoundRelinkTxnContext | None = None,
    ) -> dict[Path, list[Path]]:
        """Execute preflight-validated surgical and fallback relinks with rollback recovery.

        Phase 1 prepares all replacement entries and sibling backups before mutating any live
        deployed entry or manifest. Phase 2 atomically swaps/places destinations and removes
        vacated old entries. Phase 3 commits updated manifests, runs any database commit_hook,
        and clears the commit journal. Any exception restores all prior deployed files,
        in-memory records, and manifests; if restoration itself fails, sibling .dmm_bak files
        and a .dmm_relink_recovery_*.json ledger are retained on disk.
        """
        if _txn_ctx is not None:
            _txn_ctx.entered_executor = True

        touched_by_staging_dir: dict[Path, list[Path]] = {}
        active_plans = [p for p in mod_plans if p.items or p.is_fallback]
        if not active_plans:
            if commit_hook is not None:
                commit_hook()
            if _txn_ctx is not None:
                _txn_ctx.finalize_committed_journal()
            for plan in mod_plans:
                touched_by_staging_dir[plan.staging_dir] = []
                if mod_completed_callback is not None:
                    mod_completed_callback(plan, [])
            return touched_by_staging_dir

        if _txn_ctx is not None:
            op_id = _txn_ctx.op_id
            txn_path = _txn_ctx.txn_path
            primary_staging_dir = txn_path.parent
            primary_sdir_expected = _txn_ctx.anchor_dir_resolved
        else:
            op_id = uuid.uuid4().hex[:12]
            primary_staging_dir = active_plans[0].staging_dir
            txn_path = primary_staging_dir / f"{relink_transaction.RELINK_TXN_PREFIX}{op_id}.json"
            primary_sdir_expected = active_plans[0].staging_dir_resolved

        # Snapshot in-memory manifests and records before any mutation
        prior_manifest_lists: dict[int, tuple[DeploymentManifest, list[DeploymentRecord]]] = {}
        prior_record_snapshots: list[
            tuple[DeploymentRecord, str, str, str | None, str | None, str | None, str]
        ] = []
        for plan in active_plans:
            if not plan.is_fallback:
                prior_manifest_lists[id(plan.manifest)] = (
                    plan.manifest,
                    list(plan.manifest.deployed_files),
                )
                for rec in plan.manifest.deployed_files:
                    prior_record_snapshots.append(
                        (
                            rec,
                            rec.rel_path,
                            rec.strategy,
                            rec.source_rel_path,
                            rec.sha256,
                            rec.overridden_by,
                            rec.target_root,
                        )
                    )

        created_dirs: list[Path] = []
        created_dirs_info: list[tuple[Path, Path, Path]] = []
        prepared_by_item: dict[int, tuple[_ValidatedRelinkItem, Path]] = {}
        backups_by_key: dict[Path, tuple[Path, Path, Path, Path]] = {}
        backup_evidence_by_key: dict[Path, tuple[dict[str, Any], dict[str, Any]]] = {}
        published_evidence_by_key: dict[Path, list[dict[str, Any]]] = {}
        new_only_by_key: dict[Path, tuple[Path, Path, Path]] = {}
        new_only_evidence_by_key: dict[Path, dict[str, Any]] = {}
        manifest_backups: dict[Path, tuple[_ValidatedModRelinkPlan, Path | None]] = {}
        manifest_evidence_by_dir: dict[Path, tuple[dict[str, Any], dict[str, Any]]] = {}
        plan_staging_resolved: dict[Path, Path] = {}

        placed_new_keys: set[Path] = set()
        unlinked_old_keys: set[Path] = set()
        touched_manifest_dirs: set[Path] = set()
        txn_written = bool(_txn_ctx is not None and os.path.lexists(txn_path))
        live_mutated = False
        temp_counter = 0

        try:
            phase1_live_root_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}
            live_old_keys: dict[int, Path] = {}
            live_new_keys: dict[int, Path] = {}
            phase1_old_lstats: dict[int, _LstatSnapshot | None] = {}
            phase1_new_lstats: dict[int, _LstatSnapshot | None] = {}
            target_roots_seen: dict[tuple[Path, Path], None] = {}
            plan_has_copy_overwrite = any(
                item.strategy == "copy" and item.deploy_new and item.new_existed
                for p in active_plans
                for item in p.items
            )

            # Phase 1: Prepare parent directories, sibling backups, and replacement files
            for plan in active_plans:
                if (
                    not plan.staging_dir.exists()
                    or not plan.staging_dir.is_dir()
                    or plan.staging_dir.is_symlink()
                ):
                    raise ValueError(
                        f"Staging directory '{plan.staging_dir}' is invalid or a symlink"
                    )
                if plan.manifest_path.is_symlink():
                    raise ValueError(
                        f"Deployment manifest '{plan.manifest_path}' must not be a symlink"
                    )
                sdir_resolved = plan_staging_resolved.get(plan.staging_dir)
                if sdir_resolved is None:
                    sdir_resolved = plan.staging_dir.resolve()
                    if (
                        plan.staging_dir_resolved is not None
                        and sdir_resolved != plan.staging_dir_resolved
                    ):
                        raise ValueError(
                            f"Staging directory '{plan.staging_dir}' changed externally "
                            "before commit"
                        )
                    plan_staging_resolved[plan.staging_dir] = sdir_resolved

                for item in plan.items:
                    target_roots_seen.setdefault(
                        (item.target_root_dir, item.target_root_resolved), None
                    )
                    old_parent_resolved: Path | None = None
                    old_st: _LstatSnapshot | None = None
                    if item.old_owned_by_self and item.old_existed:
                        old_parent_resolved = relink_transaction.verify_contained_parent_chain(
                            item.old_path.parent,
                            item.target_root_dir,
                            item.target_root_resolved,
                            kind="Destination",
                            root_label="target root",
                            allow_missing=True,
                            verified_live_cache=phase1_live_root_cache,
                        )
                        old_key = old_parent_resolved / item.old_path.name
                        live_old_keys[id(item)] = old_key
                        old_st = self._lstat_snapshot(item.old_path)
                        phase1_old_lstats[id(item)] = old_st
                        if old_st is not None:
                            if stat.S_ISDIR(old_st[0]):
                                raise IsADirectoryError(
                                    f"Cannot back up non-file entry '{item.old_path}'"
                                )
                            if item.old_lstat is not None and old_st != item.old_lstat:
                                if plan.is_fallback:
                                    check_strat = (
                                        "copy" if item.strategy == "superseded" else item.strategy
                                    )
                                    still_owned, refreshed_sha = (
                                        self._is_legacy_path_owned_by_source(
                                            item.old_path, item.src_file, check_strat
                                        )
                                    )
                                else:
                                    still_owned, refreshed_sha = self._is_path_owned_by_record(
                                        item.old_path, item.src_file, item.record
                                    )
                                if not still_owned:
                                    raise FileExistsError(
                                        f"Refusing to remove or replace '{item.old_path}': "
                                        "entry changed externally before commit"
                                    )
                                if refreshed_sha is not None:
                                    item.expected_sha256 = refreshed_sha
                            if old_key not in backups_by_key:
                                bak_path = relink_transaction.relink_sibling_temp_path(
                                    item.old_path, op_id, temp_counter, ".dmm_bak"
                                )
                                temp_counter += 1
                                use_independent = (
                                    item.strategy == "copy" and plan_has_copy_overwrite
                                )
                                with relink_transaction.independent_entry_backup_scope(
                                    use_independent
                                ):
                                    backup_evidence_by_key[old_key] = (
                                        relink_transaction.create_entry_backup_with_evidence(
                                            item.old_path, bak_path
                                        )
                                    )
                                backups_by_key[old_key] = (
                                    item.target_root_dir,
                                    item.target_root_resolved,
                                    item.old_path,
                                    bak_path,
                                )

                    if not item.deploy_new:
                        continue

                    before_created_len = len(created_dirs)
                    try:
                        new_parent_resolved = self._ensure_contained_parent_dirs(
                            item.new_path.parent,
                            item.target_root_dir,
                            item.target_root_resolved,
                            created_dirs,
                            verified_live_cache=phase1_live_root_cache,
                        )
                    finally:
                        for new_dir in created_dirs[before_created_len:]:
                            created_dirs_info.append(
                                (item.target_root_dir, item.target_root_resolved, new_dir)
                            )

                    new_key = new_parent_resolved / item.new_path.name
                    live_new_keys[id(item)] = new_key
                    new_st = self._lstat_snapshot(item.new_path)
                    phase1_new_lstats[id(item)] = new_st
                    if new_st is not None and not item.new_existed:
                        raise FileExistsError(
                            "Refusing to overwrite unexpected concurrent destination "
                            f"'{item.new_path}'"
                        )
                    if new_st is not None:
                        if stat.S_ISDIR(new_st[0]):
                            raise IsADirectoryError(
                                f"Destination '{item.new_path}' is an existing directory"
                            )
                        if item.new_lstat is not None and new_st != item.new_lstat:
                            if plan.is_fallback:
                                still_self, _ = self._is_legacy_path_owned_by_source(
                                    item.new_path, item.src_file, item.strategy
                                )
                            else:
                                still_self, _ = self._is_path_owned_by_record(
                                    item.new_path, item.src_file, item.record
                                )
                            if not still_self:
                                raise FileExistsError(
                                    f"Refusing to overwrite externally modified destination "
                                    f"'{item.new_path}'"
                                )
                        if new_key not in backups_by_key:
                            bak_path = relink_transaction.relink_sibling_temp_path(
                                item.new_path, op_id, temp_counter, ".dmm_bak"
                            )
                            temp_counter += 1
                            with relink_transaction.independent_entry_backup_scope(
                                item.strategy == "copy"
                            ):
                                backup_evidence_by_key[new_key] = (
                                    relink_transaction.create_entry_backup_with_evidence(
                                        item.new_path, bak_path
                                    )
                                )
                            backups_by_key[new_key] = (
                                item.target_root_dir,
                                item.target_root_resolved,
                                item.new_path,
                                bak_path,
                            )
                    else:
                        new_only_by_key[new_key] = (
                            item.target_root_dir,
                            item.target_root_resolved,
                            item.new_path,
                        )

                    relink_transaction.verify_contained_parent_chain(
                        item.src_file.parent,
                        plan.staging_dir,
                        sdir_resolved,
                        kind="Source",
                        root_label="staging directory",
                        allow_missing=False,
                        verified_live_cache=phase1_live_root_cache,
                    )

                    prep_path = relink_transaction.relink_sibling_temp_path(
                        item.new_path, op_id, temp_counter, ".dmm_new"
                    )
                    temp_counter += 1
                    prepared_by_item[id(item)] = (item, prep_path)
                    same_dir_linked: set[Path] = set()
                    can_reuse_copy = (
                        item.strategy == "copy"
                        and item.old_owned_by_self
                        and item.old_existed
                        and old_st is not None
                        and old_parent_resolved is not None
                        and old_parent_resolved == new_parent_resolved
                    )
                    prep_token = None
                    if can_reuse_copy and old_st is not None:
                        prep_token = _same_dir_copy_prep_ctx.set(
                            {prep_path: (item, old_st, same_dir_linked)}
                        )
                    try:
                        eff_strat = (
                            self._deploy_single_file(item.src_file, prep_path, item.strategy)
                            or item.strategy
                        )
                    finally:
                        if prep_token is not None:
                            _same_dir_copy_prep_ctx.reset(prep_token)
                    item.effective_strategy = eff_strat
                    if eff_strat == "copy" and (
                        item.expected_sha256 is None or prep_path not in same_dir_linked
                    ):
                        item.expected_sha256 = compute_file_sha256(prep_path)
                    if eff_strat == "symlink":
                        prep_st = os.lstat(prep_path)
                        prep_ev = relink_transaction._evidence_from_stat_and_hash(
                            prep_st, link_target=os.fspath(item.src_file)
                        )
                    elif eff_strat == "copy" and item.expected_sha256 is not None:
                        prep_st = os.lstat(prep_path)
                        if stat.S_ISREG(prep_st.st_mode):
                            prep_ev = relink_transaction._evidence_from_stat_and_hash(
                                prep_st, sha256=item.expected_sha256
                            )
                        else:
                            prep_ev = relink_transaction.capture_entry_evidence(prep_path)
                    else:
                        prep_ev = relink_transaction.capture_entry_evidence(prep_path)
                    if new_key in new_only_by_key:
                        new_only_evidence_by_key[new_key] = prep_ev
                    elif new_key in backups_by_key:
                        published_evidence_by_key.setdefault(new_key, []).append(prep_ev)

                if (
                    plan.staging_dir.is_symlink()
                    or not plan.staging_dir.is_dir()
                    or plan.staging_dir.resolve() != sdir_resolved
                ):
                    raise ValueError(
                        f"Staging directory '{plan.staging_dir}' is invalid or changed"
                    )
                if plan.manifest_path.is_symlink():
                    raise ValueError(
                        f"Deployment manifest '{plan.manifest_path}' must not be a symlink"
                    )
                if plan.prior_manifest_existed and os.path.lexists(plan.manifest_path):
                    m_bak = plan.staging_dir / f".dmm_relink_{op_id}_manifest.dmm_bak"
                    manifest_evidence_by_dir[plan.staging_dir] = (
                        relink_transaction.create_entry_backup_with_evidence(
                            plan.manifest_path, m_bak
                        )
                    )
                    manifest_backups[plan.staging_dir] = (plan, m_bak)
                else:
                    manifest_backups[plan.staging_dir] = (plan, None)

            planned_new_keys = set(live_new_keys.values())
            for item_id, old_key in live_old_keys.items():
                if old_key in backups_by_key and old_key not in planned_new_keys:
                    pub_list = published_evidence_by_key.setdefault(old_key, [])
                    if not any(ev.get("kind") == "missing" for ev in pub_list):
                        pub_list.append({"kind": "missing"})

            entry_backup_records: list[dict[str, Any]] = []
            for entry_key, (_rd, _rr, orig, bak) in backups_by_key.items():
                record: dict[str, Any] = {
                    "target_path": str(orig),
                    "backup_path": str(bak),
                }
                if entry_key in backup_evidence_by_key:
                    orig_ev, bak_ev = backup_evidence_by_key[entry_key]
                    record["original_evidence"] = orig_ev
                    record["backup_evidence"] = bak_ev
                if entry_key in published_evidence_by_key:
                    record["published_evidence"] = published_evidence_by_key[entry_key]
                entry_backup_records.append(record)

            new_only_records: list[dict[str, Any]] = []
            for entry_key, (_rd, _rr, np) in new_only_by_key.items():
                new_rec: dict[str, Any] = {"target_path": str(np)}
                if entry_key in new_only_evidence_by_key:
                    new_rec["published_evidence"] = new_only_evidence_by_key[entry_key]
                new_only_records.append(new_rec)

            manifest_backup_records: list[dict[str, Any]] = []
            for p, mbak in manifest_backups.values():
                m_rec: dict[str, Any] = {
                    "staging_dir": str(p.staging_dir),
                    "staging_dir_resolved": str(plan_staging_resolved[p.staging_dir]),
                    "manifest_path": str(p.manifest_path),
                    "backup_path": str(mbak) if mbak is not None else None,
                    "prior_existed": p.prior_manifest_existed,
                }
                if p.staging_dir in manifest_evidence_by_dir:
                    m_orig_ev, m_bak_ev = manifest_evidence_by_dir[p.staging_dir]
                    m_rec["original_evidence"] = m_orig_ev
                    m_rec["backup_evidence"] = m_bak_ev
                manifest_backup_records.append(m_rec)

            txn_payload = relink_transaction.build_relink_journal_payload(
                op_id=op_id,
                staging_dirs=[p.staging_dir for p in active_plans],
                target_roots=list(target_roots_seen),
                temp_files=[prep for _it, prep in prepared_by_item.values()],
                entry_backups=entry_backup_records,
                new_only_targets=new_only_records,
                manifest_backups=manifest_backup_records,
                created_dirs=created_dirs,
                db_rollback=_txn_ctx.db_rollback
                if _txn_ctx is not None and _txn_ctx.db_rollback
                else None,
                version=2,
            )
            primary_sdir_expected = (
                primary_sdir_expected or plan_staging_resolved[primary_staging_dir]
            )
            relink_transaction.verify_journal_parent(txn_path, primary_sdir_expected)
            atomic_write_json(txn_path, txn_payload, indent=None)
            txn_written = True

            # Phase 2a: Atomically place all prepared destination entries
            phase2_live_root_cache: dict[tuple[Path, str], tuple[tuple[int, ...], Path]] = {}
            touched_per_plan: dict[Path, list[Path]] = {p.staging_dir: [] for p in mod_plans}
            for plan in active_plans:
                for item in plan.items:
                    if not item.deploy_new:
                        continue
                    relink_transaction.verify_contained_parent_chain(
                        item.new_path.parent,
                        item.target_root_dir,
                        item.target_root_resolved,
                        kind="Destination",
                        root_label="target root",
                        allow_missing=False,
                        verified_live_cache=phase2_live_root_cache,
                    )
                    expected_new_st = phase1_new_lstats.get(id(item))
                    live_new_st = self._lstat_snapshot(item.new_path)
                    if expected_new_st is None:
                        if live_new_st is not None:
                            raise FileExistsError(
                                "Refusing to overwrite unexpected concurrent destination "
                                f"'{item.new_path}'"
                            )
                    elif live_new_st != expected_new_st:
                        raise FileExistsError(
                            "Refusing to overwrite externally modified destination "
                            f"'{item.new_path}'"
                        )
                    _it, prep_path = prepared_by_item[id(item)]
                    live_mutated = True
                    relink_transaction.replace_entry_handling_same_inode(prep_path, item.new_path)
                    placed_key = live_new_keys.get(id(item))
                    if placed_key is None:
                        placed_key = relink_transaction.lexical_path_key(item.new_path)
                    placed_new_keys.add(placed_key)
                    touched_per_plan[plan.staging_dir].append(item.new_path)

            # Phase 2b: Unlink vacated old entries that were not overwritten by a new placement
            unlinked_seen: set[Path] = set()
            for plan in active_plans:
                for item in plan.items:
                    if not (item.old_owned_by_self and item.old_existed):
                        continue
                    old_key = live_old_keys.get(id(item))
                    if old_key is None:
                        old_key = relink_transaction.lexical_path_key(item.old_path)
                    if old_key in placed_new_keys or old_key in unlinked_seen:
                        continue
                    unlinked_seen.add(old_key)
                    relink_transaction.verify_contained_parent_chain(
                        item.old_path.parent,
                        item.target_root_dir,
                        item.target_root_resolved,
                        kind="Destination",
                        root_label="target root",
                        allow_missing=True,
                        verified_live_cache=phase2_live_root_cache,
                    )
                    expected_old_st = phase1_old_lstats.get(id(item))
                    live_old_st = self._lstat_snapshot(item.old_path)
                    if live_old_st is not None:
                        if expected_old_st is None or live_old_st != expected_old_st:
                            raise FileExistsError(
                                f"Refusing to remove or replace '{item.old_path}': "
                                "entry changed externally before commit"
                            )
                        live_mutated = True
                        item.old_path.unlink()
                        unlinked_old_keys.add(old_key)

            # Phase 3: Update manifest records and persist manifests
            for plan in active_plans:
                if (
                    plan.staging_dir.is_symlink()
                    or not plan.staging_dir.is_dir()
                    or plan.staging_dir.resolve() != plan_staging_resolved[plan.staging_dir]
                ):
                    raise ValueError(
                        f"Staging directory '{plan.staging_dir}' is invalid or a symlink"
                    )
                if plan.manifest_path.is_symlink():
                    raise ValueError(
                        f"Deployment manifest '{plan.manifest_path}' must not be a symlink"
                    )
                seen_record_ids = {id(rec) for rec in plan.manifest.deployed_files}
                for item in plan.items:
                    if not item.deploy_new:
                        continue
                    eff_strat = item.effective_strategy or item.strategy
                    item.record.rel_path = item.new_rel_str
                    item.record.strategy = eff_strat
                    item.record.overridden_by = None
                    if eff_strat == "copy":
                        item.record.sha256 = item.expected_sha256 or compute_file_sha256(
                            item.new_path
                        )
                    else:
                        item.record.sha256 = None
                    if (
                        id(item.record) not in seen_record_ids
                        and item.record not in plan.manifest.deployed_files
                    ):
                        plan.manifest.deployed_files.append(item.record)
                        seen_record_ids.add(id(item.record))
                live_mutated = True
                touched_manifest_dirs.add(plan.staging_dir)
                plan.manifest.save(plan.manifest_path)

            if commit_hook is not None:
                commit_hook()

            relink_transaction.verify_journal_parent(txn_path, primary_sdir_expected)
            txn_path.unlink(missing_ok=True)
            txn_written = False

        except Exception as exc:
            logger.error(
                "Relink operation %s failed, rolling back filesystem state: %s", op_id, exc
            )
            for rec, r_rel, r_strat, r_src, r_sha, r_over, r_root in prior_record_snapshots:
                rec.rel_path = r_rel
                rec.strategy = r_strat
                rec.source_rel_path = r_src
                rec.sha256 = r_sha
                rec.overridden_by = r_over
                rec.target_root = r_root
            for _mid_key, (m_obj, orig_list) in prior_manifest_lists.items():
                m_obj.deployed_files[:] = orig_list
            for plan in active_plans:
                if plan.is_fallback:
                    plan.manifest.deployed_files.clear()

            outcome = relink_transaction.rollback_filesystem_transaction(
                op_id=op_id,
                original_error=exc,
                primary_staging_dir=primary_staging_dir,
                primary_staging_expected=primary_sdir_expected
                or plan_staging_resolved.get(primary_staging_dir),
                txn_path=txn_path,
                txn_written=txn_written,
                temp_entries=[
                    relink_transaction.RollbackTempEntry(
                        parent_dir=rb_item.new_path.parent,
                        root_dir=rb_item.target_root_dir,
                        root_resolved=rb_item.target_root_resolved,
                        temp_path=prep_path,
                    )
                    for rb_item, prep_path in prepared_by_item.values()
                ],
                new_only_entries=[
                    relink_transaction.RollbackTargetEntry(root_dir, root_resolved, new_path)
                    for new_key, (root_dir, root_resolved, new_path) in new_only_by_key.items()
                    if new_key in placed_new_keys
                ],
                backup_entries=[
                    relink_transaction.RollbackBackupEntry(
                        root_dir=root_dir,
                        root_resolved=root_resolved,
                        target_path=orig_path,
                        backup_path=bak_path,
                        was_mutated=(
                            entry_key in placed_new_keys or entry_key in unlinked_old_keys
                        ),
                        original_evidence=backup_evidence_by_key.get(entry_key, (None, None))[0],
                        backup_evidence=backup_evidence_by_key.get(entry_key, (None, None))[1],
                    )
                    for entry_key, (
                        root_dir,
                        root_resolved,
                        orig_path,
                        bak_path,
                    ) in backups_by_key.items()
                ],
                manifest_entries=[
                    relink_transaction.RollbackManifestEntry(
                        staging_dir=plan.staging_dir,
                        staging_dir_resolved=(
                            plan_staging_resolved.get(plan.staging_dir) or plan.staging_dir_resolved
                        ),
                        manifest_path=plan.manifest_path,
                        backup_path=m_bak,
                        prior_existed=plan.prior_manifest_existed,
                        was_touched=sdir in touched_manifest_dirs,
                    )
                    for sdir, (plan, m_bak) in manifest_backups.items()
                ],
                created_dirs=[
                    relink_transaction.RollbackTargetEntry(root_dir, root_resolved, created_dir)
                    for root_dir, root_resolved, created_dir in created_dirs_info
                ],
                live_mutated=live_mutated,
                db_rollback=(
                    _txn_ctx.db_rollback if _txn_ctx is not None and _txn_ctx.db_rollback else None
                ),
                narrow_db_rollback_on_clean_fs=True,
                staging_dirs_for_narrow=[p.staging_dir for p in active_plans],
            )
            if outcome.retain_txn_journal and _txn_ctx is not None:
                _txn_ctx.retain_txn_journal = True
            if outcome.restoration_errors:
                ledger_ref = outcome.ledger_path or txn_path
                logger.error(
                    "Relink rollback for %s failed to restore all entries (%s); "
                    "recovery material retained at %s",
                    op_id,
                    "; ".join(outcome.restoration_errors),
                    ledger_ref,
                )
                exc.add_note(
                    f"Relink rollback failed; recovery material retained at '{ledger_ref}'. "
                    f"Restoration errors: {'; '.join(outcome.restoration_errors)}"
                )

            raise

        # Phase 4: Post-commit cleanup of sibling backups, empty vacated parents, and caches
        relink_transaction.cleanup_committed_backups(
            entry_backups=[
                (root_dir, root_resolved, bak_path)
                for root_dir, root_resolved, _orig_path, bak_path in backups_by_key.values()
            ],
            manifest_backups=[
                (plan.staging_dir, plan_staging_resolved.get(plan.staging_dir), m_bak)
                for plan, m_bak in manifest_backups.values()
            ],
            verify_containment=True,
        )

        sym_cleaner = SymlinkStrategy()
        vacated_parents: set[tuple[Path, Path, Path]] = set()
        for plan in active_plans:
            for item in plan.items:
                if item.old_owned_by_self and item.old_existed:
                    if item.old_path.parent != item.new_path.parent:
                        vacated_parents.add(
                            (
                                item.old_path.parent,
                                item.target_root_dir,
                                item.target_root_resolved,
                            )
                        )
        for old_parent, root_dir, root_resolved in vacated_parents:
            sym_cleaner.cleanup_empty_parents(old_parent, root_dir, root_resolved=root_resolved)

        if conflict_service is not None and hasattr(conflict_service, "cache_manifest"):
            for plan in active_plans:
                try:
                    conflict_service.cache_manifest(plan.manifest_path, plan.manifest)
                except Exception as cache_err:
                    logger.debug(
                        "Optional manifest caching failed for %s: %s",
                        plan.manifest_path,
                        cache_err,
                    )

        for plan in mod_plans:
            touched_paths = touched_per_plan.get(plan.staging_dir, [])
            touched_by_staging_dir[plan.staging_dir] = touched_paths
            if mod_completed_callback is not None:
                mod_completed_callback(plan, touched_paths)

        return touched_by_staging_dir

    def relink_orderable_files(
        self,
        staging_dir: Path,
        deployment_root: Path,
        plugin: Any,
        new_prefix: str,
        manifest: DeploymentManifest | None = None,
    ) -> list[Path]:
        """Relink orderable files using an explicit prefix without reading profile orders.

        Use the supplied manifest as the source of deployment records, or load it
        from staging. Commit the updated records to .dmm_manifest.json with the
        deployed entries.
        """
        lock_key = (
            getattr(plugin, "domain_name", None)
            or getattr(plugin, "game_id", None)
            or staging_dir.parent.name
        )
        with self._hold_game_lock(str(lock_key)):
            relink_transaction.validate_staging_dir(staging_dir)
            self.recover_interrupted_relinks([staging_dir])
            manifest_path = staging_dir / ".dmm_manifest.json"
            if manifest is None and os.path.lexists(manifest_path):
                manifest = DeploymentManifest.load(manifest_path)

            if not manifest or not manifest.deployed_files:
                return []

            resolved_target_roots = self._resolve_target_roots_map(deployment_root, plugin)
            sibling_manifests = self._discover_sibling_manifests([staging_dir])
            sibling_manifests[staging_dir.resolve()] = manifest

            plans = self._build_and_validate_relink_plan(
                [(manifest.mod_uid, None, staging_dir, None, manifest, new_prefix)],
                resolved_target_roots,
                plugin,
                sibling_manifests,
            )
            touched_map = self._execute_validated_relink_plans(plans)
            return touched_map.get(staging_dir, [])

    def _expand_single_mod_swap_candidates(
        self,
        game_domain: str,
        profile_id: str,
        plugin: Any,
        initial_candidates: Sequence[
            tuple[str, int | None, Path, str | None, DeploymentManifest, str]
        ],
        resolved_target_roots: dict[str, Path],
        sibling_manifests: dict[Path, DeploymentManifest],
    ) -> list[tuple[str, int | None, Path, str | None, DeploymentManifest, str]]:
        """Include enabled swap partners vacating destinations claimed by initial_candidates."""
        ownership_index = _OwnershipLookup()
        candidates = list(initial_candidates)
        seen_dirs: set[Path] = {cand[2].resolve() for cand in candidates}
        idx = 0
        while idx < len(candidates):
            _uid, _oidx, sdir, _tier, manifest, prefix = candidates[idx]
            idx += 1
            for r in manifest.deployed_files:
                src_rel_str = r.source_rel_path or r.rel_path
                try:
                    clean_src = validate_manifest_rel_path(src_rel_str, "source_rel_path")
                except ValueError:
                    continue
                src_rel = Path(clean_src)
                if not plugin.deploy_order.is_orderable_path(src_rel):
                    continue
                expected_name = f"{prefix}{src_rel.name}" if prefix else src_rel.name
                expected_dest_rel = src_rel.parent / expected_name
                if r.rel_path == expected_dest_rel.as_posix():
                    continue
                target_root_id = getattr(r, "target_root", None) or "game_root"
                if target_root_id not in resolved_target_roots:
                    continue
                target_root_dir = resolved_target_roots[target_root_id]
                new_path = target_root_dir / expected_dest_rel
                if not (new_path.is_symlink() or new_path.exists()):
                    continue

                comp_owned, other_sdir, other_manifest = self._find_competing_mod_owner(
                    new_path,
                    sdir,
                    sibling_manifests,
                    resolved_target_roots,
                    ownership_index=ownership_index,
                )
                if not comp_owned or other_sdir is None or other_manifest is None:
                    continue
                if other_sdir in seen_dirs:
                    continue

                other_uid = str(other_manifest.mod_uid)
                other_file = get_staged_file_name(
                    game_domain, other_uid, "", staging_dir=other_sdir
                )
                other_status = (
                    self._db.get_local_file_status(game_domain, other_file) if other_file else None
                )
                if other_status != ModStatus.ENABLED:
                    continue

                other_tier_info = self._db.deploy_order.get_mod_tier_info(
                    game_domain, profile_id, other_uid
                )
                if other_tier_info and other_tier_info.get("order_index") is not None:
                    other_oidx: int | None = int(other_tier_info["order_index"])
                    other_tier: str | None = str(
                        other_tier_info.get("tier") or DeployOrderTier.BODY
                    )
                else:
                    other_oidx = None
                    other_tier = DeployOrderTier.UNORDERED

                other_prefix = (
                    plugin.deploy_order.format_tier_prefix(other_tier, other_oidx)
                    if other_oidx is not None
                    else ""
                )
                # Only include other_sdir if its current DB order moves it away from new_path
                vacates_new_path = False
                for other_rec in other_manifest.deployed_files:
                    o_src_rel = Path(other_rec.source_rel_path or other_rec.rel_path)
                    if not plugin.deploy_order.is_orderable_path(o_src_rel):
                        continue
                    o_expected_name = (
                        f"{other_prefix}{o_src_rel.name}" if other_prefix else o_src_rel.name
                    )
                    o_expected_rel = (o_src_rel.parent / o_expected_name).as_posix()
                    if other_rec.rel_path != o_expected_rel:
                        vacates_new_path = True
                        break

                if vacates_new_path:
                    seen_dirs.add(other_sdir)
                    candidates.append(
                        (
                            other_uid,
                            other_oidx,
                            other_sdir,
                            other_tier,
                            other_manifest,
                            other_prefix,
                        )
                    )

        return candidates

    def relink_mods(
        self,
        game_name: str,
        mod_uids: Sequence[str],
        *,
        title_map: Mapping[str, str] | None = None,
        profile_id: str | None = None,
        stage_dir_map: Mapping[str, Path | None] | None = None,
        _txn_ctx: CompoundRelinkTxnContext | None = None,
    ) -> dict[str, list[Path]] | bool:
        """Relink one or more enabled mods atomically in a single recoverable plan."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain), ExitStack() as resources:
            prof_id = profile_id or self._order_service.get_active_profile_id(game_domain)
            plugin = plugin_registry.get_plugin(game_name)
            deployment_root = plugin.deployment_root
            unique_uids = list(dict.fromkeys(str(u) for u in mod_uids if str(u)))
            if (
                not deployment_root
                or not deployment_root.exists()
                or not plugin.deploy_order.enabled
                or not unique_uids
            ):
                return {}

            if getattr(plugin.deploy_order, "is_sequential_strategy", False):
                return self.relink_all_orders(
                    game_name,
                    profile_id=prof_id,
                    plugin=plugin,
                    _txn_ctx=_txn_ctx,
                )

            if (
                plugin.deploy_order.is_manifest_strategy
                and not plugin.deploy_order.uses_prefix_rename
            ):
                self._order_service._sync_order_files(plugin, prof_id)
                return True

            staging_idx: StagingIndex | None = None
            dirs_by_uid: dict[str, list[Path]] = {}
            all_target_dirs: list[Path] = []
            seen_target_resolved: set[Path] = set()

            for mod_uid_str in unique_uids:
                mod_title = (title_map or {}).get(mod_uid_str, "")
                explicit_dir = stage_dir_map.get(mod_uid_str) if stage_dir_map else None
                if explicit_dir is not None:
                    if not explicit_dir.exists():
                        dirs_by_uid[mod_uid_str] = []
                        continue
                    staged_file = get_staged_file_name(
                        game_domain, mod_uid_str, mod_title, staging_dir=explicit_dir
                    )
                    if not self._order_service._is_staged_file_enabled(
                        game_domain, mod_uid_str, prof_id, staged_file
                    ):
                        dirs_by_uid[mod_uid_str] = []
                        continue
                    uid_dirs = [explicit_dir]
                else:
                    if staging_idx is None:
                        staging_idx = build_staging_index(game_domain)
                    uid_dirs = self._order_service._enabled_staging_dirs(
                        game_domain, mod_uid_str, prof_id, staging_idx
                    )
                dirs_by_uid[mod_uid_str] = uid_dirs
                for t_dir in uid_dirs:
                    resolved_dir = relink_transaction.validate_staging_dir(t_dir)
                    if resolved_dir not in seen_target_resolved:
                        seen_target_resolved.add(resolved_dir)
                        all_target_dirs.append(t_dir)

            if not all_target_dirs:
                return {uid: [] for uid in unique_uids}

            excluded_txns = {_txn_ctx.txn_path} if _txn_ctx is not None else None
            self.recover_interrupted_relinks(
                all_target_dirs, exclude_txn_paths=excluded_txns, game_id=game_domain
            )

            resolved_target_roots = self._resolve_target_roots_map(deployment_root, plugin)
            preloaded_target_manifests: dict[Path, tuple[Path, DeploymentManifest | None]] = {}
            for t_dir in all_target_dirs:
                m_path = t_dir / ".dmm_manifest.json"
                loaded_m = DeploymentManifest.load(m_path) if os.path.lexists(m_path) else None
                preloaded_target_manifests[t_dir] = (t_dir.resolve(), loaded_m)

            sibling_manifests = self._discover_sibling_manifests(
                all_target_dirs,
                staging_index=staging_idx,
                preloaded_manifests=preloaded_target_manifests,
            )

            initial_surgical: list[
                tuple[str, int | None, Path, str | None, DeploymentManifest, str]
            ] = []
            fallback_candidates: list[
                tuple[str, int | None, Path, str | None, str | dict[str, Path]]
            ] = []

            for mod_uid_str in unique_uids:
                uid_dirs = dirs_by_uid.get(mod_uid_str) or []
                if not uid_dirs:
                    continue
                tier_info = self._db.deploy_order.get_mod_tier_info(
                    game_domain, prof_id, mod_uid_str
                )
                if tier_info and tier_info.get("order_index") is not None:
                    order_idx: int | None = int(tier_info["order_index"])
                    tier: str | None = str(tier_info.get("tier") or DeployOrderTier.BODY)
                else:
                    order_idx = None
                    tier = DeployOrderTier.UNORDERED

                new_prefix = (
                    plugin.deploy_order.format_tier_prefix(tier, order_idx)
                    if order_idx is not None
                    else ""
                )
                for t_dir in uid_dirs:
                    t_dir_resolved, manifest = preloaded_target_manifests[t_dir]
                    if manifest and manifest.deployed_files:
                        sibling_manifests[t_dir_resolved] = manifest
                        initial_surgical.append(
                            (mod_uid_str, order_idx, t_dir, tier, manifest, new_prefix)
                        )
                    else:
                        fallback_candidates.append(
                            (mod_uid_str, order_idx, t_dir, tier, new_prefix)
                        )

            surgical_candidates = (
                self._expand_single_mod_swap_candidates(
                    game_domain,
                    prof_id,
                    plugin,
                    initial_surgical,
                    resolved_target_roots,
                    sibling_manifests,
                )
                if initial_surgical
                else []
            )

            conflict_svc = None
            if fallback_candidates:
                self._validate_fallback_plugin_roots(plugin, resolved_target_roots)
                if self._manager and hasattr(self._manager, "conflict_service"):
                    conflict_svc = self._manager.conflict_service
                else:
                    try:
                        from dunamodmanager.core.services.conflict_service import ConflictService

                        conflict_svc = resources.enter_context(closing(ConflictService(self._db)))
                    except Exception as e:
                        logger.debug("Failed initializing ConflictService: %s", e)

            plans = self._build_and_validate_relink_plan(
                surgical_candidates,
                resolved_target_roots,
                plugin,
                sibling_manifests,
                fallback_candidates=fallback_candidates,
                conflict_service=conflict_svc,
                game_domain=game_domain,
                profile_id=prof_id,
                preserve_superseded=bool(fallback_candidates),
            )
            touched_map = self._execute_validated_relink_plans(
                plans,
                conflict_service=conflict_svc,
                _txn_ctx=_txn_ctx,
                commit_hook=lambda: self._order_service._sync_order_files(plugin, prof_id),
            )

            touched_by_uid: dict[str, list[Path]] = {}
            for mod_uid_str in unique_uids:
                uid_touched: list[Path] = []
                for t_dir in dirs_by_uid.get(mod_uid_str, []):
                    uid_touched.extend(touched_map.get(t_dir, []))
                touched_by_uid[mod_uid_str] = uid_touched

            return touched_by_uid

    def relink_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        profile_id: str | None = None,
        staging_dir: Path | None = None,
    ) -> list[Path] | dict[str, list[Path]] | bool:
        """Relinks symlinks for a single enabled mod using its current order index.

        Files in staged/ and downloads/ are never modified or renamed.
        """
        mod_uid_str = str(mod_uid)
        plugin = plugin_registry.get_plugin(game_name)
        res = self.relink_mods(
            game_name,
            [mod_uid_str],
            title_map={mod_uid_str: title} if title else None,
            profile_id=profile_id,
            stage_dir_map={mod_uid_str: staging_dir} if staging_dir is not None else None,
        )
        if isinstance(res, bool):
            return res
        if getattr(plugin.deploy_order, "is_sequential_strategy", False):
            return res
        return res.get(mod_uid_str, [])

    def relink_all_orders(
        self,
        game_name: str,
        profile_id: str | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        *,
        plugin: BaseGamePlugin | None = None,
        _txn_ctx: CompoundRelinkTxnContext | None = None,
    ) -> dict[str, list[Path]]:
        """Relinks symlinks for all enabled mods for the game in priority order.

        Uses a recoverable prepare-commit-cleanup transaction across both manifest-backed
        and unindexed fallback mods to prevent filename collisions and restore prior state
        on any failure. Only mods in explicitly ordered tiers (HEAD, TAIL, BODY) receive prefixes.
        """
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain), ExitStack() as resources:
            prof_id = profile_id or self._order_service.get_active_profile_id(game_domain)
            plugin = plugin or plugin_registry.get_plugin(game_name)
            deployment_root = plugin.deployment_root
            if (
                not deployment_root
                or not deployment_root.exists()
                or not plugin.deploy_order.enabled
            ):
                return {}

            staging_idx = build_staging_index(game_domain)
            excluded_txns = {_txn_ctx.txn_path} if _txn_ctx is not None else None
            self.recover_interrupted_relinks(staging_idx.all_dirs, exclude_txn_paths=excluded_txns)

            is_linear = not bool(plugin and plugin.deploy_order.uses_prefix_rename)
            ordered = list(self._db.deploy_order.get_ordered_mods(game_domain, prof_id))
            to_persist: list[tuple[str, str, int, int]] = []
            if is_linear:
                ordered_items = self._order_service.get_ordered_mods(
                    game_domain, profile_id=prof_id, populate_missing=True
                )
                raw_mids = {str(r["mod_uid"]) for r in ordered}
                missing_items = [it for it in ordered_items if str(it["mod_uid"]) not in raw_mids]
                if missing_items:
                    to_persist = [
                        (
                            str(it["mod_uid"]),
                            str(it.get("tier") or DeployOrderTier.BODY),
                            int(it.get("tier_index") or 1),
                            int(it["order_index"]) if it.get("order_index") is not None else 1000,
                        )
                        for it in missing_items
                    ]
                ordered = [
                    {
                        "mod_uid": str(it["mod_uid"]),
                        "tier": str(it.get("tier") or DeployOrderTier.BODY),
                        "tier_index": int(it.get("tier_index") or 1),
                        "order_index": (
                            int(it["order_index"]) if it.get("order_index") is not None else 1000
                        ),
                    }
                    for it in ordered_items
                ]

            results: dict[str, list[Path]] = {}

            conflict_svc = None
            if self._manager and hasattr(self._manager, "conflict_service"):
                conflict_svc = self._manager.conflict_service
            else:
                try:
                    from dunamodmanager.core.services.conflict_service import ConflictService

                    conflict_svc = resources.enter_context(closing(ConflictService(self._db)))
                except Exception as e:
                    logger.debug("Failed initializing ConflictService: %s", e)

            # A parent's order is shared by all its enabled staged components.
            validated_staging_dirs: dict[Path, Path] = {}
            preloaded_manifests: dict[Path, tuple[Path, DeploymentManifest | None]] = {}
            enabled_mods: list[tuple[str, int | None, Path, str | None]] = []
            ordered_active_mids: set[str] = set()
            for row in ordered:
                mid = str(row["mod_uid"])
                if row["order_index"] is None:
                    continue
                tier_val = str(row["tier"] or DeployOrderTier.UNORDERED)
                if tier_val not in (
                    DeployOrderTier.HEAD,
                    DeployOrderTier.TAIL,
                    DeployOrderTier.BODY,
                ):
                    continue
                ordered_active_mids.add(mid)
                for directory in self._order_service._enabled_staging_dirs(
                    game_domain, mid, prof_id, staging_idx
                ):
                    if directory not in validated_staging_dirs:
                        validated_staging_dirs[directory] = relink_transaction.validate_staging_dir(
                            directory
                        )
                    if directory not in preloaded_manifests:
                        m_path = directory / ".dmm_manifest.json"
                        loaded_dir_manifest = (
                            DeploymentManifest.load(m_path) if os.path.lexists(m_path) else None
                        )
                        preloaded_manifests[directory] = (
                            validated_staging_dirs[directory],
                            loaded_dir_manifest,
                        )
                    else:
                        loaded_dir_manifest = preloaded_manifests[directory][1]
                    if self._order_service._has_orderable_files_from_preflight(
                        game_domain,
                        mid,
                        directory,
                        loaded_dir_manifest,
                        plugin,
                        staging_index=staging_idx,
                    ):
                        enabled_mods.append((mid, int(row["order_index"]), directory, tier_val))

            # For prefix-rename games, include enabled UNORDERED manifest-backed mods that still
            # carry a deployed prefix so unpinning/profile switching strips prefixes atomically.
            if plugin.deploy_order.uses_prefix_rename:
                for mid in sorted(staging_idx.mod_uid_dirs.keys()):
                    if mid in ordered_active_mids:
                        continue
                    for directory in self._order_service._enabled_staging_dirs(
                        game_domain, mid, prof_id, staging_idx
                    ):
                        if directory not in validated_staging_dirs:
                            validated_staging_dirs[directory] = (
                                relink_transaction.validate_staging_dir(directory)
                            )
                        if directory not in preloaded_manifests:
                            m_path = directory / ".dmm_manifest.json"
                            manifest_cand = (
                                DeploymentManifest.load(m_path) if os.path.lexists(m_path) else None
                            )
                            preloaded_manifests[directory] = (
                                validated_staging_dirs[directory],
                                manifest_cand,
                            )
                        else:
                            manifest_cand = preloaded_manifests[directory][1]
                        if not manifest_cand or not manifest_cand.deployed_files:
                            continue
                        needs_prefix_strip = False
                        for rec in manifest_cand.deployed_files:
                            src_rel_raw = rec.source_rel_path or rec.rel_path
                            clean_src = validate_manifest_rel_path(src_rel_raw, "source_rel_path")
                            src_rel_path = Path(clean_src)
                            if (
                                plugin.deploy_order.is_orderable_path(src_rel_path)
                                and rec.rel_path != src_rel_path.as_posix()
                            ):
                                needs_prefix_strip = True
                                break
                        if needs_prefix_strip:
                            enabled_mods.append((mid, None, directory, DeployOrderTier.UNORDERED))

            resolved_target_roots = self._resolve_target_roots_map(deployment_root, plugin)
            sibling_manifests = self._discover_sibling_manifests(
                [m[2] for m in enabled_mods],
                staging_index=staging_idx,
                preloaded_manifests=preloaded_manifests,
            )

            # Reuse operation-scoped preflight records & parent validation caches under lock.
            verified_source_parents: set[tuple[Path, Path, Path]] = set()
            verified_dest_parents: set[tuple[Path, Path, Path]] = set()
            verified_target_roots: dict[str, tuple[str, Path, Path]] = {}
            preflight_resolved_parents: dict[Path, Path] = {}
            prevalidated_manifests: dict[Path, _ValidatedManifestPreflight] = {}
            loaded_manifests: dict[Path, DeploymentManifest | None] = {}
            fallback_mods: list[tuple[str, int | None, Path, str | None]] = []
            for m_info in enabled_mods:
                _mid, _order_idx, sdir, _tier_val = m_info
                sdir_resolved = validated_staging_dirs.get(sdir)
                if sdir_resolved is None:
                    sdir_resolved = relink_transaction.validate_staging_dir(sdir)
                    validated_staging_dirs[sdir] = sdir_resolved
                preloaded = preloaded_manifests.get(sdir)
                if preloaded is not None:
                    manifest = preloaded[1]
                    prior_existed = manifest is not None or os.path.lexists(
                        sdir / ".dmm_manifest.json"
                    )
                else:
                    m_path = sdir / ".dmm_manifest.json"
                    prior_existed = os.path.lexists(m_path)
                    manifest = DeploymentManifest.load(m_path) if prior_existed else None
                if not manifest or not manifest.deployed_files:
                    loaded_manifests[sdir] = None
                    fallback_mods.append(m_info)
                    continue
                preflight = self._preflight_validate_manifest_records(
                    sdir,
                    manifest,
                    resolved_target_roots,
                    plugin,
                    sdir_resolved=sdir_resolved,
                    prior_manifest_existed=prior_existed,
                    verified_source_parents=verified_source_parents,
                    verified_dest_parents=verified_dest_parents,
                    verified_target_roots=verified_target_roots,
                )
                prevalidated_manifests[sdir] = preflight
                loaded_manifests[sdir] = manifest
                sibling_manifests[sdir_resolved] = manifest

            if fallback_mods:
                self._validate_fallback_plugin_roots(plugin, resolved_target_roots)

            ownership_index = _OwnershipLookup()
            is_sequential = getattr(plugin.deploy_order, "is_sequential_strategy", False)
            managed_dest_paths: set[Path] = set()
            if is_sequential:
                for s_entry, m in sibling_manifests.items():
                    for rec in m.deployed_files:
                        t_id = getattr(rec, "target_root", None) or "game_root"
                        if t_id not in resolved_target_roots:
                            continue
                        eff_r = resolved_target_roots[t_id]
                        cand_dest = eff_r / rec.dest_rel_path
                        cand_src = s_entry / (rec.source_rel_path or rec.rel_path)
                        if self._is_path_owned_by_record(cand_dest, cand_src, rec)[0]:
                            managed_dest_paths.add(cand_dest)
                claimed_legacy_scan: set[Path] = set()
                for _f_mid, _f_oidx, f_sdir, _f_tier in fallback_mods:
                    f_sdir_resolved = validated_staging_dirs.get(f_sdir)
                    if f_sdir_resolved is None:
                        f_sdir_resolved = relink_transaction.validate_staging_dir(f_sdir)
                    for _label, group_files in self.group_orderable_stems(f_sdir, plugin):
                        for src_rel in group_files:
                            src_rel, src_file, source_exists = self._validate_source_within_staging(
                                f_sdir,
                                f_sdir_resolved,
                                src_rel.as_posix(),
                                verified_parents=verified_source_parents,
                            )
                            if not source_exists:
                                continue
                            rule = (
                                plugin.get_deployment_rule(src_rel)
                                if isinstance(plugin, BaseGamePlugin)
                                and hasattr(plugin, "get_deployment_rule")
                                else None
                            )
                            raw_root_id = (
                                rule.target_root
                                if rule and isinstance(getattr(rule, "target_root", None), str)
                                else "game_root"
                            )
                            if raw_root_id not in resolved_target_roots:
                                continue
                            _, t_dir, t_resolved = self._require_valid_target_root(
                                raw_root_id,
                                resolved_target_roots,
                                src_rel.as_posix(),
                                verified_target_roots=verified_target_roots,
                            )
                            strat = (
                                self._resolve_active_strategy_name(plugin, src_rel, f_sdir, t_dir)
                                or "symlink"
                            )
                            author_dest = t_dir / src_rel
                            if self._is_legacy_path_owned_by_source(author_dest, src_file, strat)[
                                0
                            ]:
                                managed_dest_paths.add(author_dest)
                                claimed_legacy_scan.add(
                                    relink_transaction.lexical_path_key(
                                        author_dest, resolved_parents=preflight_resolved_parents
                                    )
                                )
                                continue
                            found_legacy = self._find_legacy_deployed_orderable_path(
                                src_rel,
                                src_file,
                                f_sdir,
                                t_dir,
                                t_resolved,
                                sibling_manifests,
                                resolved_target_roots,
                                claimed_old_paths=claimed_legacy_scan,
                                ownership_index=ownership_index,
                                resolved_parents=preflight_resolved_parents,
                                verified_dest_parents=verified_dest_parents,
                            )
                            if found_legacy is not None:
                                _, legacy_dest = found_legacy
                                managed_dest_paths.add(legacy_dest)
                                claimed_legacy_scan.add(
                                    relink_transaction.lexical_path_key(
                                        legacy_dest, resolved_parents=preflight_resolved_parents
                                    )
                                )

            starting_index = (
                self.find_highest_base_index(
                    deployment_root, plugin, managed_paths=managed_dest_paths
                )
                + 1
                if is_sequential
                else 0
            )
            curr_seq_index = starting_index

            # Allocate contiguous per-stem destinations in requested component order
            # before separating manifest-backed surgical plans from legacy fallback plans.
            relink_candidates: list[
                tuple[
                    str,
                    int | None,
                    Path,
                    str | None,
                    DeploymentManifest | None,
                    str | dict[str, Path],
                ]
            ] = []

            for m_info in enabled_mods:
                mid, order_idx, sdir, tier_val = m_info
                manifest = loaded_manifests.get(sdir)
                if is_sequential:
                    stem_groups = self.group_orderable_stems(sdir, plugin)
                    expected_dest_map: dict[str, Path] = {}
                    for _label, group_files in stem_groups:
                        for src_rel in group_files:
                            seq_name = plugin.deploy_order.format_sequential_name(
                                curr_seq_index, extension=src_rel.suffix
                            )
                            expected_dest_map[src_rel.as_posix()] = src_rel.parent / seq_name
                        curr_seq_index += 1
                    dest_spec: str | dict[str, Path] = expected_dest_map
                else:
                    dest_spec = (
                        plugin.deploy_order.format_tier_prefix(tier_val, order_idx)
                        if order_idx is not None
                        else ""
                    )
                relink_candidates.append((mid, order_idx, sdir, tier_val, manifest, dest_spec))

            validated_plans = self._build_and_validate_relink_plan(
                relink_candidates,
                resolved_target_roots,
                plugin,
                sibling_manifests,
                conflict_service=conflict_svc,
                game_domain=game_domain,
                profile_id=prof_id,
                preserve_superseded=False,
                prevalidated_manifests=prevalidated_manifests,
                verified_source_parents=verified_source_parents,
                verified_dest_parents=verified_dest_parents,
                resolved_parents=preflight_resolved_parents,
                verified_target_roots=verified_target_roots,
                ownership_index=ownership_index,
            )

            total = len(enabled_mods)
            completed_count = 0

            def _on_mod_completed(plan: _ValidatedModRelinkPlan, _touched: list[Path]) -> None:
                nonlocal completed_count
                results.setdefault(plan.mod_uid, []).extend(
                    [
                        resolved_target_roots[getattr(r, "target_root", None) or "game_root"]
                        / r.rel_path
                        for r in plan.manifest.deployed_files
                        if r.strategy != "superseded"
                    ]
                )
                completed_count += 1
                if progress_callback:
                    try:
                        progress_callback(completed_count, total, plan.mod_uid)
                    except Exception as pe:
                        logger.debug("Progress callback failed: %s", pe)

            local_txn_ctx = _txn_ctx
            local_prior_orders: dict[str, Any] | None = None
            order_repo = getattr(self._db, "deploy_order", None)
            if (
                to_persist
                and local_txn_ctx is None
                and order_repo is not None
                and hasattr(order_repo, "snapshot_profile_orders")
            ):
                snap = order_repo.snapshot_profile_orders(game_domain, prof_id)
                if isinstance(snap, dict):
                    local_prior_orders = snap
                    local_txn_ctx = relink_transaction.create_compound_txn_context(
                        game_name,
                        game_domain,
                        {
                            "game_id": game_domain,
                            "profile_id": prof_id,
                            "deploy_orders": local_prior_orders,
                        },
                        preferred_dirs=[p.staging_dir for p in validated_plans],
                    )

            def _commit_order_changes() -> None:
                if to_persist:
                    self._db.deploy_order.set_batch_mod_orders(game_domain, prof_id, to_persist)
                self._order_service._sync_order_files(plugin, prof_id)

            try:
                self._execute_validated_relink_plans(
                    validated_plans,
                    conflict_service=conflict_svc,
                    mod_completed_callback=_on_mod_completed,
                    commit_hook=_commit_order_changes,
                    _txn_ctx=local_txn_ctx,
                )
            except Exception as exc:
                db_rb_failed = False
                if (
                    _txn_ctx is None
                    and local_prior_orders is not None
                    and order_repo is not None
                    and hasattr(order_repo, "restore_profile_orders")
                ):
                    try:
                        order_repo.restore_profile_orders(game_domain, prof_id, local_prior_orders)
                    except Exception as rb_err:
                        db_rb_failed = True
                        logger.error(
                            "Failed restoring mod_deploy_order in relink_all_orders rollback: %s",
                            rb_err,
                        )
                        exc.add_note(
                            f"Database order rollback failed for {game_domain}/{prof_id}: {rb_err}"
                        )
                if (
                    _txn_ctx is None
                    and local_txn_ctx is not None
                    and not local_txn_ctx.retain_txn_journal
                    and not db_rb_failed
                ):
                    try:
                        local_txn_ctx.remove_journal()
                    except (OSError, ValueError) as unlink_err:
                        logger.warning(
                            "Failed cleaning up rolled-back relink_all_orders txn journal %s: %s",
                            local_txn_ctx.txn_path,
                            unlink_err,
                        )
                raise

            if conflict_svc and hasattr(conflict_svc, "clear_cache"):
                conflict_svc.clear_cache(clear_manifests=False)

            return results
