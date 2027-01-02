"""Deploy order domain service for mod asset priority and symlink prefix relinking."""

import logging
import os
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.events import DeployOrderUpdated, event_bus
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.load_order_sync import sync_order_manifest_files
from dunamodmanager.core.services.relink_service import (
    DeployOrderCollisionError as DeployOrderCollisionError,
)
from dunamodmanager.core.services.relink_service import RelinkService
from dunamodmanager.core.services.relink_transaction import CompoundRelinkTxnContext
from dunamodmanager.core.staging import (
    StagingIndex,
    build_staging_index,
    get_mod_staging_dir,
)

logger = logging.getLogger(__name__)


class DeployOrderService:
    """Service handling profile-specific mod deploy orders, priority renumbering,
    and symlink prefix synchronization."""

    def __init__(self, db: DatabaseManager, manager: Any | None = None) -> None:
        self._db = db
        self._manager = manager
        self._orderable_cache: dict[tuple[str, str, str], bool] = {}
        self._orderable_files_cache: dict[tuple[str, str, str], tuple[str, ...]] = {}
        self._orderable_lock = threading.RLock()
        self._header_parser: Any | None = None
        self._relink_service = RelinkService(db, self, manager=manager)

    def clear_orderable_cache(self) -> None:
        """Clear cached orderable file lookups."""
        with self._orderable_lock:
            self._orderable_cache.clear()
            self._orderable_files_cache.clear()

    def evict_game_cache(self, game_domain: str | None = None) -> None:
        """Evict cached orderable lookups for one game, or clear all order caches."""
        with self._orderable_lock:
            if game_domain is None:
                self._orderable_cache.clear()
                self._orderable_files_cache.clear()
            else:
                for key in [k for k in self._orderable_cache if k[0] == game_domain]:
                    self._orderable_cache.pop(key, None)
                for key in [k for k in self._orderable_files_cache if k[0] == game_domain]:
                    self._orderable_files_cache.pop(key, None)
            header_parser = self._header_parser
        if header_parser is not None:
            header_parser.clear_cache()

    def _hold_game_lock(self, game_name: str):
        """Acquire the shared per-game deployment RLock across order and relink mutations."""
        return hold_deployment_lock(game_name, manager=self._manager, db=self._db)

    @property
    def relink_service(self) -> RelinkService:
        """Return the owned filesystem relink and recovery service."""
        return self._relink_service

    def recover_game_interrupted_relinks(self, game_name: str) -> int:
        """Replay any interrupted relink commit journals for a game under its deployment lock."""
        return self._relink_service.recover_game_interrupted_relinks(game_name)

    def recover_interrupted_relinks(
        self,
        staging_dirs: Iterable[Path],
        *,
        exclude_txn_paths: set[Path] | None = None,
    ) -> int:
        """Replay any leftover .dmm_relink_txn_*.json commit journals idempotently."""
        return self._relink_service.recover_interrupted_relinks(
            staging_dirs, exclude_txn_paths=exclude_txn_paths
        )

    def find_highest_base_index(
        self,
        deployment_root: Path,
        plugin: Any,
        managed_paths: set[Path] | None = None,
    ) -> int:
        """Find the highest sequential index among vanilla files in target directories."""
        return self._relink_service.find_highest_base_index(
            deployment_root, plugin, managed_paths=managed_paths
        )

    @staticmethod
    def group_orderable_stems(staging_dir: Path, plugin: Any) -> list[tuple[str, list[Path]]]:
        """Group orderable files in a staging directory by shared filename stem."""
        return RelinkService.group_orderable_stems(staging_dir, plugin)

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
        return self._relink_service.relink_mods(
            game_name,
            mod_uids,
            title_map=title_map,
            profile_id=profile_id,
            stage_dir_map=stage_dir_map,
            _txn_ctx=_txn_ctx,
        )

    def relink_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        profile_id: str | None = None,
        staging_dir: Path | None = None,
    ) -> list[Path] | dict[str, list[Path]] | bool:
        """Relinks symlinks for a single enabled mod using its current order index."""
        return self._relink_service.relink_mod(
            game_name,
            mod_uid,
            title=title,
            profile_id=profile_id,
            staging_dir=staging_dir,
        )

    def relink_all_orders(
        self,
        game_name: str,
        profile_id: str | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        *,
        plugin: BaseGamePlugin | None = None,
        _txn_ctx: CompoundRelinkTxnContext | None = None,
    ) -> dict[str, list[Path]]:
        """Relinks symlinks for all enabled mods for the game in priority order."""
        return self._relink_service.relink_all_orders(
            game_name,
            profile_id=profile_id,
            progress_callback=progress_callback,
            plugin=plugin,
            _txn_ctx=_txn_ctx,
        )

    def _run_transactional_order_mutation(
        self,
        game_name: str,
        prof_id: str,
        *,
        auto_relink: bool,
        mutate_db_fn: Callable[[], None],
        relink_fn: Callable[[CompoundRelinkTxnContext | None, dict[str, Any] | None], None],
        emit_event: bool = True,
    ) -> None:
        """Execute DB order mutation + optional relink atomically, restoring DB on any failure."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            self.recover_game_interrupted_relinks(game_name)

            prior_orders: dict[str, Any] | None = None
            repo = getattr(self._db, "deploy_order", None)
            if repo is not None and hasattr(repo, "snapshot_profile_orders"):
                snap = repo.snapshot_profile_orders(game_domain, prof_id)
                if isinstance(snap, dict):
                    prior_orders = snap

            txn_ctx: CompoundRelinkTxnContext | None = None
            if auto_relink and prior_orders is not None:
                txn_ctx = relink_transaction.create_compound_txn_context(
                    game_name,
                    game_domain,
                    {
                        "game_id": game_domain,
                        "profile_id": prof_id,
                        "deploy_orders": prior_orders,
                    },
                )

            def _rollback_db(exc: BaseException) -> bool:
                if (
                    prior_orders is not None
                    and repo is not None
                    and hasattr(repo, "restore_profile_orders")
                ):
                    try:
                        repo.restore_profile_orders(game_domain, prof_id, prior_orders)
                    except Exception as restore_err:
                        logger.error(
                            "Failed restoring mod_deploy_order for %s/%s after order error: %s",
                            game_domain,
                            prof_id,
                            restore_err,
                        )
                        exc.add_note(
                            f"Database order rollback failed for {game_domain}/{prof_id}: "
                            f"{restore_err}"
                        )
                        return True
                return False

            try:
                with relink_transaction.active_relink_txn_scope(
                    txn_ctx.txn_path if txn_ctx is not None else None
                ):
                    mutate_db_fn()
                    if auto_relink:
                        relink_fn(txn_ctx, prior_orders)
            except Exception as exc:
                db_restore_failed = _rollback_db(exc)
                if txn_ctx is not None and not txn_ctx.retain_txn_journal and not db_restore_failed:
                    try:
                        txn_ctx.remove_journal()
                    except (OSError, ValueError) as unlink_err:
                        logger.warning(
                            "Failed cleaning up rolled-back order txn journal %s: %s",
                            txn_ctx.txn_path,
                            unlink_err,
                        )
                raise

            if txn_ctx is not None and not txn_ctx.entered_executor:
                try:
                    txn_ctx.finalize_committed_journal()
                except OSError as finalize_err:
                    logger.error(
                        "Failed finalizing DB-only order txn journal %s: %s; rolling back DB",
                        txn_ctx.txn_path,
                        finalize_err,
                    )
                    _rollback_db(finalize_err)
                    raise

            if emit_event:
                event_bus.publish(DeployOrderUpdated(game_id=game_domain, profile_id=prof_id))

    @property
    def db(self) -> DatabaseManager:
        return self._db

    def get_active_profile_id(self, game_name: str) -> str:
        """Resolve currently active profile_id for a game, ensuring a profile exists in DB."""
        game_domain = get_game_domain(game_name)
        active = self._db.profiles.ensure_default_profile(game_domain)
        if active and active["profile_id"]:
            return str(active["profile_id"])
        return "default"

    def get_orderable_files(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        staging_dir: Path | None = None,
        staging_index: StagingIndex | None = None,
        *,
        use_cache: bool = False,
    ) -> list[str]:
        """Return relative paths of files matching the game's deploy order target patterns."""
        game_domain = get_game_domain(game_name)
        plugin = plugin_registry.find_plugin(game_domain)
        if not plugin or not plugin.deploy_order.enabled:
            return []

        cache_key = (game_domain, str(mod_uid), str(staging_dir) if staging_dir else title)
        if use_cache:
            with self._orderable_lock:
                cached = self._orderable_files_cache.get(cache_key)
                if cached is not None:
                    return list(cached)

        staging_dirs_to_check: list[Path] = []
        if staging_dir:
            if staging_dir.is_dir():
                staging_dirs_to_check.append(staging_dir)
        else:
            target_staging = get_mod_staging_dir(
                game_domain, str(mod_uid), title, staging_index=staging_index
            )
            if target_staging and target_staging.is_dir():
                staging_dirs_to_check.append(target_staging)
            if staging_index and str(mod_uid) in staging_index.mod_uid_dirs:
                for cand in staging_index.mod_uid_dirs[str(mod_uid)]:
                    if cand.is_dir() and cand not in staging_dirs_to_check:
                        staging_dirs_to_check.append(cand)

        if not staging_dirs_to_check:
            if use_cache:
                with self._orderable_lock:
                    self._orderable_files_cache[cache_key] = ()
                    self._orderable_cache[cache_key] = False
            return []

        orderable_files: list[str] = []
        patterns = plugin.deploy_order.target_patterns
        static_parent_dirs: set[Path] = set()
        has_wildcard_dir = False
        for p in patterns:
            norm_p = str(p).replace("\\", "/")
            if "**" in norm_p:
                has_wildcard_dir = True
                continue
            parent = Path(norm_p).parent
            if "*" not in str(parent) and "?" not in str(parent):
                static_parent_dirs.add(parent)
            else:
                has_wildcard_dir = True

        from dunamodmanager.core.services.conflict_service import ConflictService

        conflict_service = getattr(self._manager, "conflict_service", None)
        strict_manifest_loader = (
            conflict_service.get_manifest_strict
            if isinstance(conflict_service, ConflictService)
            else None
        )
        for target_staging in staging_dirs_to_check:
            # 1. Manifest fast-path
            manifest_path = target_staging / ".dmm_manifest.json"
            if os.path.lexists(manifest_path):
                try:
                    manifest = (
                        strict_manifest_loader(manifest_path)
                        if strict_manifest_loader is not None
                        else DeploymentManifest.load(manifest_path)
                    )
                    if isinstance(manifest, DeploymentManifest) and manifest.deployed_files:
                        orderable = [
                            (r.source_rel_path or r.rel_path)
                            for r in manifest.deployed_files
                            if getattr(r, "strategy", None) != "superseded"
                            and plugin.deploy_order.is_orderable_path(
                                r.source_rel_path or r.rel_path
                            )
                        ]
                        if orderable:
                            orderable_files.extend(orderable)
                            continue
                except Exception as e:
                    logger.debug(
                        "Failed checking manifest for orderable files in %s: %s", mod_uid, e
                    )

            # 2. Filesystem scan fallback
            if static_parent_dirs and not has_wildcard_dir:
                for p in static_parent_dirs:
                    parent_dir = target_staging / p
                    if parent_dir.is_dir():
                        try:
                            for entry in parent_dir.iterdir():
                                if entry.is_file() and not entry.name.startswith(".dmm_"):
                                    rel_path = entry.relative_to(target_staging)
                                    if plugin.deploy_order.is_orderable_path(rel_path):
                                        orderable_files.append(rel_path.as_posix())
                        except OSError as e:
                            logger.debug("Failed reading directory %s: %s", parent_dir, e)
            else:
                for item in target_staging.rglob("*"):
                    if item.is_file() and not item.name.startswith(".dmm_"):
                        rel_path = item.relative_to(target_staging)
                        if plugin.deploy_order.is_orderable_path(rel_path):
                            orderable_files.append(rel_path.as_posix())

        result = sorted(set(orderable_files))
        if use_cache:
            with self._orderable_lock:
                self._orderable_files_cache[cache_key] = tuple(result)
                self._orderable_cache[cache_key] = bool(result)
        return result

    def has_orderable_files(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        staging_dir: Path | None = None,
        use_cache: bool = True,
        staging_index: StagingIndex | None = None,
    ) -> bool:
        """Check if a mod contains files matching the game's deploy order target patterns."""
        game_domain = get_game_domain(game_name)
        cache_key = (game_domain, str(mod_uid), str(staging_dir) if staging_dir else title)
        with self._orderable_lock:
            if use_cache and cache_key in self._orderable_cache:
                return self._orderable_cache[cache_key]

        res = bool(
            self.get_orderable_files(
                game_domain,
                mod_uid,
                title=title,
                staging_dir=staging_dir,
                staging_index=staging_index,
                use_cache=use_cache,
            )
        )
        with self._orderable_lock:
            if use_cache:
                self._orderable_cache[cache_key] = res
        return res

    def _has_orderable_files_from_preflight(
        self,
        game_domain: str,
        mod_uid: str,
        staging_dir: Path,
        manifest: DeploymentManifest | None,
        plugin: Any,
        *,
        staging_index: StagingIndex | None = None,
    ) -> bool:
        """Check orderability using an already-loaded manifest before scanning disk."""
        cache_key = (game_domain, str(mod_uid), str(staging_dir))
        with self._orderable_lock:
            if cache_key in self._orderable_cache:
                return self._orderable_cache[cache_key]

        if manifest and manifest.deployed_files:
            for rec in manifest.deployed_files:
                if getattr(rec, "strategy", None) == "superseded":
                    continue
                if plugin.deploy_order.is_orderable_path(rec.source_rel_path or rec.rel_path):
                    with self._orderable_lock:
                        self._orderable_cache[cache_key] = True
                    return True

        return self.has_orderable_files(
            game_domain, mod_uid, staging_dir=staging_dir, staging_index=staging_index
        )

    def _get_local_mods_fallback(self, game_domain: str, profile_id: str) -> list[dict[str, Any]]:
        """Query database directly for local mod status and metadata when manager is absent."""
        if not hasattr(self._db, "conn_mgr"):
            return []
        try:
            with self._db.conn_mgr.get_connection() as conn:
                cur = conn.execute(
                    """
                    SELECT
                        lf.mod_uid,
                        COALESCE(mm.name, muo.title, lf.file_name, lf.mod_uid) AS title,
                        COALESCE(muo.active_file_name, lf.file_name) AS active_file_name,
                        lf.file_name AS file_name,
                        lf.status AS file_status,
                        mps.status AS profile_status
                    FROM local_files lf
                    LEFT JOIN mod_metadata mm
                        ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                    LEFT JOIN mod_user_options muo
                        ON lf.game_id = muo.game_id AND lf.mod_uid = muo.mod_uid
                    LEFT JOIN mod_profile_states mps
                        ON lf.game_id = mps.game_id
                        AND lf.file_name = mps.file_name
                        AND mps.profile_id = ?
                    WHERE lf.game_id = ? AND lf.mod_uid != ''
                    """,
                    (profile_id, game_domain),
                )
                rows = cur.fetchall()
        except Exception as e:
            logger.debug("Database fallback query for local mods failed: %s", e)
            return []

        grouped: dict[str, dict[str, Any]] = {}
        for row in rows:
            mid = str(row["mod_uid"])
            title = str(row["title"] or mid)
            active_file_name = str(row["active_file_name"] or row["file_name"] or "")
            file_status = row["file_status"]
            profile_status = row["profile_status"]
            effective_status = profile_status if profile_status is not None else file_status
            if not effective_status:
                effective_status = ModStatus.DOWNLOADED

            if mid not in grouped:
                grouped[mid] = {
                    "mod_uid": mid,
                    "title": title,
                    "name": title,
                    "active_file_name": active_file_name,
                    "active_status": effective_status,
                }
            else:
                if effective_status == ModStatus.ENABLED:
                    grouped[mid]["active_status"] = ModStatus.ENABLED
                    grouped[mid]["active_file_name"] = active_file_name
                if grouped[mid]["title"] == mid and title != mid:
                    grouped[mid]["title"] = title
                    grouped[mid]["name"] = title

        return list(grouped.values())

    def find_missing_staging_enabled_mods(
        self,
        game_name: str,
        profile_id: str | None = None,
        *,
        staging_index: StagingIndex | None = None,
    ) -> list[dict[str, str]]:
        """Return enabled profile mods whose staging directory is currently unavailable."""
        game_domain = get_game_domain(game_name)
        conn_mgr = getattr(self._db, "conn_mgr", None)
        if conn_mgr is None or not isinstance(getattr(conn_mgr, "db_path", None), (str, Path)):
            return []
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        st_index = staging_index if staging_index is not None else build_staging_index(game_domain)
        try:
            with conn_mgr.get_connection() as conn:
                rows = conn.execute(
                    """
                    SELECT
                        lf.mod_uid,
                        COALESCE(mm.name, muo.title, lf.file_name, lf.mod_uid) AS title,
                        lf.file_name AS file_name,
                        COALESCE(mps.status, lf.status) AS effective_status
                    FROM local_files lf
                    LEFT JOIN mod_metadata mm
                        ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                    LEFT JOIN mod_user_options muo
                        ON lf.game_id = muo.game_id AND lf.mod_uid = muo.mod_uid
                    LEFT JOIN mod_profile_states mps
                        ON lf.game_id = mps.game_id
                        AND lf.file_name = mps.file_name
                        AND mps.profile_id = ?
                    WHERE lf.game_id = ? AND lf.mod_uid != ''
                    """,
                    (prof_id, game_domain),
                ).fetchall()
        except Exception as err:
            logger.debug("Failed checking enabled mods for missing staging dirs: %s", err)
            return []

        missing: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for row in rows:
            if row["effective_status"] != ModStatus.ENABLED:
                continue
            mid = str(row["mod_uid"])
            title = str(row["title"] or mid)
            file_name = str(row["file_name"] or "")
            key = (mid, file_name)
            if key in seen:
                continue
            seen.add(key)

            found = False
            if mid in st_index.mod_uid_dirs:
                for cand in st_index.mod_uid_dirs[mid]:
                    if cand.is_dir():
                        found = True
                        break
            if not found:
                staging_dir = get_mod_staging_dir(
                    game_domain, mid, title, staging_index=st_index, file_name=file_name
                )
                if staging_dir and staging_dir.is_dir():
                    found = True
            if not found:
                missing.append({"mod_uid": mid, "title": title, "file_name": file_name})
        return missing

    def get_ordered_mods(
        self,
        game_name: str,
        profile_id: str | None = None,
        populate_missing: bool = True,
        *,
        include_disabled: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch all ordered mods for a game and profile with priority and status metadata.

        Explicitly tiered mods (HEAD, TAIL) retain their configured order and tier.
        Standard mods default to UNORDERED without database persistence or numeric prefixes.
        When requested, append disabled staged mods for manifest reconciliation.
        """
        game_domain = get_game_domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)

        plugin = plugin_registry.find_plugin(game_domain)
        if not plugin or not plugin.deploy_order.enabled:
            return []

        staging_idx = build_staging_index(game_domain)

        # Build lookup for active status / name from local mods if manager is available
        local_mods = []
        if self._manager and hasattr(self._manager, "get_local_mods"):
            try:
                local_mods = self._manager.get_local_mods(game_domain)
            except Exception as e:
                logger.debug("Failed querying local mods for deploy order: %s", e)
        if not local_mods:
            local_mods = self._get_local_mods_fallback(game_domain, prof_id)

        mod_meta_map: dict[str, dict[str, Any]] = {}
        for m in local_mods:
            mid = str(m.get("mod_uid", ""))
            mod_meta_map[mid] = m

        existing_orders_raw = self._db.deploy_order.get_ordered_mods(game_domain, prof_id)
        existing_order_map: dict[str, dict[str, Any]] = {
            str(r["mod_uid"]): dict(r) for r in existing_orders_raw
        }

        # Filter existing tiered mods for returned results without mutating database
        head_items: list[dict[str, Any]] = []
        body_items: list[dict[str, Any]] = []
        tail_items: list[dict[str, Any]] = []
        disabled_items: list[dict[str, Any]] = []
        handled_mod_uids: set[str] = set()

        is_sparse = bool(plugin and plugin.deploy_order.uses_prefix_rename)
        default_middle_tier = DeployOrderTier.UNORDERED if is_sparse else DeployOrderTier.BODY

        # 1. Add explicitly configured mods that are active and orderable
        for mid, row in existing_order_map.items():
            order_idx = int(row["order_index"])
            meta = mod_meta_map.get(mid)
            if meta is not None:
                status = meta.get("active_status") or ModStatus.DOWNLOADED
                title = meta.get("title") or meta.get("name") or mid
                if status != ModStatus.ENABLED:
                    continue
                if not self.has_orderable_files(
                    game_domain, mid, title=title, staging_index=staging_idx
                ):
                    continue
            else:
                title = mid
                status = ModStatus.ENABLED
                staging_dir = get_mod_staging_dir(
                    game_domain, mid, title, staging_index=staging_idx
                )
                if staging_dir and staging_dir.exists():
                    if not self.has_orderable_files(
                        game_domain,
                        mid,
                        title=title,
                        staging_index=staging_idx,
                    ):
                        continue
                elif local_mods:
                    # Staging dir does not exist on disk and local_mods is non-empty:
                    # mod is not in local_mods and not on disk -> skip it!
                    continue

            tier_val = str(row.get("tier") or DeployOrderTier.UNORDERED)
            tier_idx = int(row.get("tier_index") or 0)

            item = {
                "game_id": game_domain,
                "profile_id": prof_id,
                "mod_uid": mid,
                "tier": tier_val,
                "tier_index": tier_idx,
                "order_index": order_idx,
                "title": title,
                "provider_mod_id": meta.get("provider_mod_id") if meta else None,
                "source": meta.get("source") if meta else None,
                "status": status,
                "is_enabled": True,
                "orderable_files": self.get_orderable_files(
                    game_domain, mid, title=title, staging_index=staging_idx, use_cache=True
                ),
            }
            if tier_val in (DeployOrderTier.HEAD, "HEAD"):
                head_items.append(item)
            elif tier_val in (DeployOrderTier.TAIL, "TAIL"):
                tail_items.append(item)
            else:
                body_items.append(item)
            handled_mod_uids.add(mid)

        # 2. Add standard mods as UNORDERED or BODY by default (zero DB inserts!)
        if local_mods and populate_missing:
            for m in local_mods:
                mid = str(m.get("mod_uid", ""))
                if not mid or mid in handled_mod_uids:
                    continue
                status = m.get("active_status") or ModStatus.DOWNLOADED
                enabled = status == ModStatus.ENABLED
                if not enabled and not (
                    include_disabled and status in (ModStatus.DISABLED, ModStatus.STAGED)
                ):
                    continue
                title = m.get("title") or m.get("name") or mid
                if not self.has_orderable_files(
                    game_domain, mid, title=title, staging_index=staging_idx
                ):
                    continue
                if not enabled:
                    disabled_items.append({"mod_uid": mid, "title": title, "is_enabled": False})
                    continue

                body_items.append(
                    {
                        "game_id": game_domain,
                        "profile_id": prof_id,
                        "mod_uid": mid,
                        "tier": default_middle_tier,
                        "tier_index": 0,
                        "order_index": None,
                        "title": title,
                        "provider_mod_id": m.get("provider_mod_id"),
                        "source": m.get("source"),
                        "status": status,
                        "is_enabled": True,
                        "orderable_files": self.get_orderable_files(
                            game_domain, mid, title=title, staging_index=staging_idx, use_cache=True
                        ),
                    }
                )
                handled_mod_uids.add(mid)

        # For head_items: ensure tier_index is sequential 1..len(head_items) if 0
        for idx, it in enumerate(head_items, start=1):
            if not it.get("tier_index") or it["tier_index"] == 0:
                it["tier_index"] = idx

        # For tail_items: ensure tier_index is sequential 1..len(tail_items) if 0
        for idx, it in enumerate(tail_items, start=1):
            if not it.get("tier_index") or it["tier_index"] == 0:
                it["tier_index"] = idx

        # For body_items:
        if is_sparse:

            def _unordered_sort_key(it: dict[str, Any]) -> tuple[str, str]:
                files = it.get("orderable_files") or []
                min_f = min((Path(f).name for f in files), default="")
                return (
                    min_f if min_f else "\uffff",
                    str(it.get("title") or it.get("mod_uid") or ""),
                )

            body_items.sort(key=_unordered_sort_key)
            for idx, it in enumerate(body_items, start=1):
                it["tier_index"] = idx
        else:
            step = (
                plugin.deploy_order.step_size
                if (plugin and plugin.deploy_order and plugin.deploy_order.step_size > 1)
                else 10
            )
            existing_indices = [
                int(it["order_index"]) for it in body_items if it.get("order_index") is not None
            ]
            next_order = max(existing_indices) + step if existing_indices else 1000
            existing_tier_indices = [
                int(it["tier_index"]) for it in body_items if it.get("tier_index")
            ]
            next_tier_index = max(existing_tier_indices) + 1 if existing_tier_indices else 1

            for it in body_items:
                it["tier"] = DeployOrderTier.BODY
                if it.get("order_index") is None:
                    it["order_index"] = next_order
                    next_order += step
                if not it.get("tier_index") or it["tier_index"] == 0:
                    it["tier_index"] = next_tier_index
                    next_tier_index += 1

        all_ordered = head_items + body_items + tail_items

        if (
            plugin
            and plugin.deploy_order
            and getattr(plugin.deploy_order, "is_bethesda_strategy", False)
        ):
            if self._header_parser is None:
                from dunamodmanager.core.services.bethesda.header_parser import BethesdaHeaderParser

                self._header_parser = BethesdaHeaderParser()

            for it in all_ordered:
                mid = str(it.get("mod_uid", ""))
                title = str(it.get("title") or it.get("name") or mid)
                staging_dir = get_mod_staging_dir(
                    game_domain, mid, title, staging_index=staging_idx
                )
                if staging_dir and staging_dir.is_dir():
                    has_master = False
                    has_light = False
                    try:
                        for root, _dirs, files in os.walk(staging_dir):
                            for f in files:
                                ext = Path(f).suffix.lower()
                                if ext in (".esm", ".esp", ".esl"):
                                    hdr = self._header_parser.parse_header(
                                        Path(root) / f,
                                        header_format=plugin.deploy_order.bethesda_header_format,
                                    )
                                    if hdr:
                                        if hdr.is_master:
                                            has_master = True
                                        if hdr.is_light:
                                            has_light = True
                                    elif ext == ".esm":
                                        has_master = True
                                    elif ext == ".esl":
                                        has_master = True
                                        has_light = True
                    except OSError as e:
                        logger.debug("Failed checking Bethesda headers for mod %s: %s", mid, e)
                    if has_master:
                        it["has_master_plugin"] = True
                    if has_light:
                        it["has_light_plugin"] = True

        return all_ordered + disabled_items

    def get_mod_order_index(
        self,
        game_name: str,
        mod_uid: str,
        profile_id: str | None = None,
    ) -> int | None:
        """Get the deploy order index for a mod in a profile."""
        game_domain = get_game_domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        return self._db.deploy_order.get_mod_order_index(game_domain, prof_id, str(mod_uid))

    def set_mod_order(
        self,
        game_name: str,
        mod_uid: str,
        order_index: int,
        tier: str | None = None,
        title: str = "",
        profile_id: str | None = None,
        auto_relink: bool = True,
    ) -> None:
        """Set or update deploy order for a mod and optionally relink symlinks."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.find_plugin(game_domain)
            if plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename:
                assigned_tier = (tier or "").upper()
                if not assigned_tier:
                    if 1000 <= order_index < 9000:
                        assigned_tier = DeployOrderTier.BODY
                if assigned_tier in (
                    DeployOrderTier.BODY,
                    "BODY",
                    DeployOrderTier.UNORDERED,
                    "UNORDERED",
                ):
                    raise ValueError(
                        "Sparse prefix ordering does not support numeric BODY ordering; "
                        "standard mods load in author-defined filename order. "
                        "Pin mods to HEAD or TAIL to override priority."
                    )

            def _mutate_db() -> None:
                self._db.deploy_order.set_mod_order(
                    game_domain, prof_id, str(mod_uid), order_index, tier=tier
                )

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                _prior: dict[str, Any] | None,
            ) -> None:
                self.relink_mods(
                    game_name,
                    [str(mod_uid)],
                    title_map={str(mod_uid): title} if title else None,
                    profile_id=prof_id,
                    _txn_ctx=txn_ctx,
                )

            self._run_transactional_order_mutation(
                game_name,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
            )

    def reorder_mods(
        self,
        game_name: str,
        ordered_mod_uids: list[str],
        profile_id: str | None = None,
        auto_relink: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Set priorities for an ordered list of mod IDs spaced by step_size."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.get_plugin(game_name)
            step = plugin.deploy_order.step_size if plugin and plugin.deploy_order else 1
            orders = [
                (str(mod_uid), (idx + 1) * step) for idx, mod_uid in enumerate(ordered_mod_uids)
            ]

            def _mutate_db() -> None:
                self._db.deploy_order.set_batch_mod_orders(game_domain, prof_id, orders)

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                _prior: dict[str, Any] | None,
            ) -> None:
                self.relink_all_orders(
                    game_name,
                    profile_id=prof_id,
                    progress_callback=progress_callback,
                    _txn_ctx=txn_ctx,
                )

            self._run_transactional_order_mutation(
                game_name,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
            )

    def apply_deploy_orders(
        self,
        game_name: str,
        orders: Sequence[tuple[str, int] | tuple[str, str, int, int | None]],
        profile_id: str | None = None,
        auto_relink: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Apply explicit priorities, atomically relinking the active profile when requested.

        UNORDERED removes prefixes without choosing an overwrite winner. Requested
        providers sharing a destination raise DeployOrderCollisionError; the previous
        orders, manifests and deployed entries are restored on failure.
        """
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.find_plugin(game_domain)
            if plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename:
                for item in orders:
                    if len(item) == 4:
                        _, t_val, _, o_idx = item  # type: ignore[misc]
                        t_upper = str(t_val or "").upper()
                        if t_upper in (DeployOrderTier.BODY, "BODY") or (
                            t_upper
                            not in (DeployOrderTier.HEAD, DeployOrderTier.TAIL, "HEAD", "TAIL")
                            and o_idx is not None
                            and 1000 <= int(o_idx) < 9000
                        ):
                            raise ValueError(
                                "Sparse prefix ordering does not support numeric BODY ordering; "
                                "standard mods load in author-defined filename order. "
                                "Pin mods to HEAD or TAIL to override priority."
                            )
                    elif len(item) == 2:
                        _, o_idx = item  # type: ignore[misc]
                        if o_idx is not None and 1000 <= int(o_idx) < 9000:
                            raise ValueError(
                                "Sparse prefix ordering does not support numeric BODY ordering; "
                                "standard mods load in author-defined filename order. "
                                "Pin mods to HEAD or TAIL to override priority."
                            )

            def _mutate_db() -> None:
                self._db.deploy_order.set_batch_mod_orders(game_domain, prof_id, orders)

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                _prior: dict[str, Any] | None,
            ) -> None:
                self.relink_all_orders(
                    game_name,
                    profile_id=prof_id,
                    progress_callback=progress_callback,
                    _txn_ctx=txn_ctx,
                )

            self._run_transactional_order_mutation(
                game_name,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
            )

    def renumber_orders(
        self,
        game_name: str,
        profile_id: str | None = None,
        step_size: int | None = None,
        auto_relink: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> None:
        """Normalize order indices sequentially spaced by step_size."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.get_plugin(game_name)
            default_step = plugin.deploy_order.step_size if plugin and plugin.deploy_order else 1
            step = step_size if step_size is not None else default_step

            local_mods = []
            if self._manager and hasattr(self._manager, "get_local_mods"):
                try:
                    local_mods = self._manager.get_local_mods(game_domain)
                except Exception as e:
                    logger.debug("Failed querying local mods for renumbering: %s", e)
            if not local_mods:
                local_mods = self._get_local_mods_fallback(game_domain, prof_id)

            def _mutate_db() -> None:
                raw_orders = self._db.deploy_order.get_ordered_mods(game_domain, prof_id)
                if local_mods:
                    local_mids = {str(m.get("mod_uid")) for m in local_mods}
                    stale_mids = [
                        str(r["mod_uid"]) for r in raw_orders if str(r["mod_uid"]) not in local_mids
                    ]
                    if stale_mids:
                        if hasattr(self._db.deploy_order, "remove_batch_mod_orders"):
                            self._db.deploy_order.remove_batch_mod_orders(
                                game_domain, prof_id, stale_mids
                            )
                        else:
                            for mid in stale_mids:
                                self._db.deploy_order.remove_mod_order(game_domain, prof_id, mid)

                if hasattr(self._db.deploy_order, "renumber_tiered_orders"):
                    self._db.deploy_order.renumber_tiered_orders(
                        game_domain, prof_id, step_size=step
                    )
                else:
                    self._db.deploy_order.renumber_orders(game_domain, prof_id, step_size=step)

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                _prior: dict[str, Any] | None,
            ) -> None:
                self.relink_all_orders(
                    game_name,
                    profile_id=prof_id,
                    progress_callback=progress_callback,
                    _txn_ctx=txn_ctx,
                )

            self._run_transactional_order_mutation(
                game_name,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
            )

    def remove_mod_order(
        self,
        game_name: str,
        mod_uid: str,
        profile_id: str | None = None,
    ) -> None:
        """Remove a mod from the deploy order table."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            self.recover_game_interrupted_relinks(game_name)
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            self._db.deploy_order.remove_mod_order(game_domain, prof_id, str(mod_uid))
            event_bus.publish(DeployOrderUpdated(game_id=game_domain, profile_id=prof_id))

    def get_enabled_staging_dirs(
        self,
        game_domain: str,
        mod_uid: str,
        profile_id: str | None = None,
        staging_index: StagingIndex | None = None,
        mod_title: str = "",
    ) -> list[Path]:
        """Return staging directories for enabled components of a mod in the specified profile."""
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        mid_str = str(mod_uid)

        enabled_files: set[str] = set()
        all_tracked_files: set[str] = set()
        with self._db.get_connection() as conn:
            rows = conn.execute(
                "SELECT lf.file_name, COALESCE(ps.status, lf.status) AS status "
                "FROM local_files lf LEFT JOIN mod_profile_states ps "
                "ON ps.game_id = lf.game_id AND ps.mod_uid = lf.mod_uid "
                "AND ps.file_name = lf.file_name AND ps.profile_id = ? "
                "WHERE lf.game_id = ? AND lf.mod_uid = ?",
                (prof_id, game_domain, mid_str),
            )
            for row in rows:
                file_name = str(row["file_name"])
                all_tracked_files.add(file_name)
                if str(row["status"]).lower() == ModStatus.ENABLED.lower():
                    enabled_files.add(file_name)

        if not enabled_files:
            return []

        st_index = staging_index or build_staging_index(game_domain)
        candidate_dirs: list[Path] = list(st_index.mod_uid_dirs.get(mid_str, []))
        known_dirs = {d.resolve() if d.exists() else d for d in candidate_dirs}

        fallback_dir = get_mod_staging_dir(game_domain, mid_str, mod_title, staging_index=st_index)
        if fallback_dir and fallback_dir.is_dir():
            res_fb = fallback_dir.resolve()
            if res_fb not in known_dirs:
                candidate_dirs.append(fallback_dir)
                known_dirs.add(res_fb)

        staging_root = st_index.staging_root
        if staging_root and staging_root.is_dir():
            for name_cand in (mid_str, f"{mid_str}_{mod_title}", f"{mod_title}_{mid_str}"):
                if not name_cand:
                    continue
                cand_path = staging_root / name_cand
                if cand_path.is_dir():
                    res_cp = cand_path.resolve()
                    if res_cp not in known_dirs:
                        candidate_dirs.append(cand_path)
                        known_dirs.add(res_cp)

        if not candidate_dirs:
            return []

        result_dirs: list[Path] = []
        for directory in candidate_dirs:
            staged_file = st_index.staged_files.get(directory)
            if not staged_file:
                marker = directory / ".dmm_staged"
                if marker.exists():
                    try:
                        staged_file = marker.read_text(encoding="utf-8").strip()
                    except OSError:
                        staged_file = None

            if staged_file:
                if staged_file in enabled_files:
                    result_dirs.append(directory)
                elif staged_file in all_tracked_files:
                    continue
                else:
                    if any(ef in directory.name for ef in enabled_files):
                        result_dirs.append(directory)
            else:
                matched_enabled = any(ef in directory.name for ef in enabled_files)
                matched_disabled = any(
                    df in directory.name for df in (all_tracked_files - enabled_files)
                )
                if matched_enabled and not matched_disabled:
                    result_dirs.append(directory)
                elif (
                    not matched_disabled
                    and len(all_tracked_files) == 1
                    and all_tracked_files == enabled_files
                ):
                    result_dirs.append(directory)

        return sorted(result_dirs, key=lambda d: d.name)

    def _enabled_staging_dirs(
        self,
        game_domain: str,
        mod_uid: str,
        profile_id: str,
        staging_index: StagingIndex,
    ) -> list[Path]:
        return self.get_enabled_staging_dirs(
            game_domain=game_domain,
            mod_uid=mod_uid,
            profile_id=profile_id,
            staging_index=staging_index,
        )

    def _is_staged_file_enabled(
        self,
        game_domain: str,
        mod_uid: str,
        profile_id: str,
        staged_file: str | None,
    ) -> bool:
        """Check whether staged_file is enabled in profile_id (falling back to local_files)."""
        if not staged_file:
            return False
        if hasattr(self._db, "get_connection"):
            try:
                with self._db.get_connection() as conn:
                    row = conn.execute(
                        "SELECT COALESCE(ps.status, lf.status) AS status "
                        "FROM local_files lf LEFT JOIN mod_profile_states ps "
                        "ON ps.game_id = lf.game_id AND ps.mod_uid = lf.mod_uid "
                        "AND ps.file_name = lf.file_name AND ps.profile_id = ? "
                        "WHERE lf.game_id = ? AND lf.mod_uid = ? AND lf.file_name = ?",
                        (profile_id, game_domain, mod_uid, staged_file),
                    ).fetchone()
                if row is not None:
                    return str(row["status"]) == ModStatus.ENABLED
            except Exception as err:
                logger.debug("Profile-scoped file status lookup fell back: %s", err)
        return self._db.get_local_file_status(game_domain, staged_file) == ModStatus.ENABLED

    def _sync_order_files(self, plugin: BaseGamePlugin, profile_id: str) -> None:
        domain = plugin.domain_name or plugin.game_id
        sync_order_manifest_files(
            plugin,
            domain,
            self._db,
            profile_id,
            manager=self._manager,
            deploy_order_service=self,
        )

    def set_mod_tier(
        self,
        game_name: str,
        mod_uid: str,
        target_tier: str,
        profile_id: str | None = None,
        auto_relink: bool = True,
        emit_event: bool = True,
    ) -> None:
        """Move a mod into HEAD, TAIL, or UNORDERED and recalculate order indices."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.find_plugin(game_domain)
            step = (
                plugin.deploy_order.step_size
                if (plugin and plugin.deploy_order and plugin.deploy_order.step_size > 0)
                else 10
            )
            if plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename:
                if str(target_tier).upper() in (DeployOrderTier.BODY, "BODY"):
                    raise ValueError(
                        "Sparse prefix ordering does not support BODY tier; "
                        "standard mods are UNORDERED. "
                        "Pin mods to HEAD or TAIL to override priority."
                    )
            mod_uid_str = str(mod_uid)

            def _mutate_db() -> None:
                if str(target_tier) in (DeployOrderTier.UNORDERED, "UNORDERED"):
                    self._db.deploy_order.remove_mod_order(game_domain, prof_id, mod_uid_str)
                    self._db.deploy_order.renumber_tiered_orders(
                        game_domain, prof_id, step_size=step
                    )
                    return

                tier_mods = self._db.deploy_order.get_mods_by_tier(
                    game_domain, prof_id, target_tier
                )
                next_tier_index = len(tier_mods) + 1
                tier_bases: dict[str, int] = {
                    "HEAD": 100,
                    "BODY": 1000,
                    "TAIL": 9000,
                }
                base_offset = tier_bases.get(str(target_tier), 100)
                order_index = base_offset + ((next_tier_index - 1) * step)

                self._db.deploy_order.set_mod_tier(
                    game_domain,
                    prof_id,
                    mod_uid_str,
                    tier=target_tier,
                    tier_index=next_tier_index,
                    order_index=order_index,
                )
                self._db.deploy_order.renumber_tiered_orders(game_domain, prof_id, step_size=step)

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                prior_orders: dict[str, Any] | None,
            ) -> None:
                affected_uids: list[str] = [mod_uid_str]
                if prior_orders and isinstance(prior_orders.get("rows"), list):
                    prior_map = {
                        str(entry[0]): (str(entry[1]), int(entry[3]))
                        for entry in prior_orders["rows"]
                    }
                    curr_rows = self._db.deploy_order.get_ordered_mods(game_domain, prof_id)
                    curr_map = {
                        str(r["mod_uid"]): (
                            str(r["tier"] or DeployOrderTier.BODY),
                            int(r["order_index"]),
                        )
                        for r in curr_rows
                        if r["order_index"] is not None
                    }
                    for uid_cand in list(dict.fromkeys([*prior_map.keys(), *curr_map.keys()])):
                        if prior_map.get(uid_cand) != curr_map.get(uid_cand):
                            if uid_cand not in affected_uids:
                                affected_uids.append(uid_cand)
                self.relink_mods(
                    game_name,
                    affected_uids,
                    profile_id=prof_id,
                    _txn_ctx=txn_ctx,
                )

            self._run_transactional_order_mutation(
                game_name,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
                emit_event=emit_event,
            )

    def sort_body_by_conflicts(
        self,
        game_name: str,
        profile_id: str | None = None,
        auto_relink: bool = True,
    ) -> None:
        """Topologically sort BODY mods using active mod_overwrites rules and mod_requirements."""
        game_domain = get_game_domain(game_name)
        with self._hold_game_lock(game_domain):
            prof_id = profile_id or self.get_active_profile_id(game_domain)
            plugin = plugin_registry.find_plugin(game_domain)
            if plugin and plugin.deploy_order and plugin.deploy_order.uses_prefix_rename:
                raise ValueError(
                    "Sparse prefix ordering strategy does not support auto-sorting "
                    "standard/unordered mods; standard mods load in author-defined "
                    "filename order. Pin mods to HEAD or TAIL to override priority."
                )
            last_wins = True
            step_size = 10
            if plugin and plugin.deploy_order:
                last_wins = plugin.deploy_order.rule != "first_wins"
                step_size = plugin.deploy_order.step_size or 10
            if step_size <= 0:
                step_size = 10

            body_rows = self._db.deploy_order.get_mods_by_tier(
                game_domain, prof_id, DeployOrderTier.BODY
            )
            body_mod_uids = [str(r["mod_uid"]) for r in body_rows]
            body_id_set = set(body_mod_uids)

            all_ordered = self.get_ordered_mods(
                game_domain, profile_id=prof_id, populate_missing=True
            )
            for it in all_ordered:
                mid = str(it.get("mod_uid", ""))
                tier = it.get("tier")
                if (
                    mid
                    and mid not in body_id_set
                    and tier
                    in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED, "BODY", "UNORDERED")
                ):
                    body_mod_uids.append(mid)
                    body_id_set.add(mid)

            if not body_mod_uids:
                return

            overwrites = self._db.overwrites.get_mod_overwrites(game_domain, prof_id)

            adj: dict[str, set[str]] = defaultdict(set)
            in_degree: dict[str, int] = {mid: 0 for mid in body_mod_uids}

            for row in overwrites:
                dom = str(row["dominant_mod_uid"])
                sub = str(row["subordinate_mod_uid"])
                if dom in body_id_set and sub in body_id_set:
                    u, v = (sub, dom) if last_wins else (dom, sub)
                    if v not in adj[u]:
                        adj[u].add(v)
                        in_degree[v] += 1

            # Incorporate mod requirements (required parent mod must load before dependent mod)
            try:
                reqs = self._db.requirements.get_all_requirements_for_game(game_domain)
                for r in reqs:
                    if r.get("is_ignored"):
                        continue
                    dep = str(r.get("mod_uid") or "")
                    parent = str(r.get("req_mod_uid") or "")
                    if parent in body_id_set and dep in body_id_set and parent != dep:
                        u, v = parent, dep
                        if v not in adj[u]:
                            adj[u].add(v)
                            in_degree[v] += 1
            except Exception as e:
                logger.debug(
                    "Failed querying mod requirements during deploy order auto-sort: %s", e
                )

            original_pos = {mid: i for i, mid in enumerate(body_mod_uids)}
            queue = [mid for mid in body_mod_uids if in_degree[mid] == 0]
            queue.sort(key=lambda m: original_pos[m])

            sorted_mods: list[str] = []
            while queue:
                curr = queue.pop(0)
                sorted_mods.append(curr)
                for neighbor in adj.get(curr, ()):
                    in_degree[neighbor] -= 1
                    if in_degree[neighbor] == 0:
                        queue.append(neighbor)
                queue.sort(key=lambda m: original_pos[m])

            if len(sorted_mods) < len(body_mod_uids):
                remaining = [m for m in body_mod_uids if m not in sorted_mods]
                sorted_mods.extend(remaining)

            orders: list[tuple[str, str, int, int]] = []
            for idx, mid in enumerate(sorted_mods):
                tier_idx = idx + 1
                ord_idx = 1000 + (tier_idx * step_size)
                orders.append((mid, DeployOrderTier.BODY, tier_idx, ord_idx))

            def _mutate_db() -> None:
                self._db.deploy_order.set_batch_mod_orders(game_domain, prof_id, orders)

            def _relink(
                txn_ctx: CompoundRelinkTxnContext | None,
                _prior: dict[str, Any] | None,
            ) -> None:
                self.relink_all_orders(game_domain, profile_id=prof_id, _txn_ctx=txn_ctx)

            self._run_transactional_order_mutation(
                game_domain,
                prof_id,
                auto_relink=auto_relink,
                mutate_db_fn=_mutate_db,
                relink_fn=_relink,
            )

    def export_deploy_order(
        self,
        game_name: str,
        file_path: str | Path,
        profile_id: str | None = None,
    ) -> bool:
        """Export current deploy order to a plain text file."""
        game_domain = get_game_domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        items = self.get_ordered_mods(game_domain, profile_id=prof_id)

        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        lines: list[str] = [
            f"# Dunamodmanager Load Order Export: {game_domain}",
            f"# Profile: {prof_id}",
            "",
        ]

        head = [it for it in items if it.get("tier") == DeployOrderTier.HEAD]
        body = [
            it
            for it in items
            if it.get("tier") in (DeployOrderTier.BODY, DeployOrderTier.UNORDERED)
        ]
        tail = [it for it in items if it.get("tier") == DeployOrderTier.TAIL]

        if head:
            lines.append("[HEAD]")
            for it in head:
                lines.append(f"{it['mod_uid']} # {it.get('title', '')}")
            lines.append("")

        if body:
            lines.append("[BODY]")
            for it in body:
                lines.append(f"{it['mod_uid']} # {it.get('title', '')}")
            lines.append("")

        if tail:
            lines.append("[TAIL]")
            for it in tail:
                lines.append(f"{it['mod_uid']} # {it.get('title', '')}")
            lines.append("")

        from dunamodmanager.core.utils.atomic_io import atomic_write_text

        atomic_write_text(path, "\n".join(lines))
        return True

    def import_deploy_order(
        self,
        game_name: str,
        file_path: str | Path,
        profile_id: str | None = None,
    ) -> list[tuple[str, str, int, int | None]]:
        """Parse an exported load order into UUID, tier, tier index, and order tuples."""
        path = Path(file_path)
        if not path.is_file():
            raise FileNotFoundError(f"Load order file not found: {path}")

        game_domain = get_game_domain(game_name)
        prof_id = profile_id or self.get_active_profile_id(game_domain)
        existing_items = self.get_ordered_mods(game_domain, profile_id=prof_id)
        existing_by_id = {str(it["mod_uid"]): it for it in existing_items}
        existing_by_title = {str(it.get("title", "")).lower(): it for it in existing_items}

        plugin = plugin_registry.find_plugin(game_domain)
        is_sparse = True
        if plugin and plugin.deploy_order:
            is_sparse = plugin.deploy_order.uses_prefix_rename
        default_body_tier = DeployOrderTier.UNORDERED if is_sparse else DeployOrderTier.BODY
        step = (
            plugin.deploy_order.step_size
            if plugin and plugin.deploy_order and plugin.deploy_order.step_size > 1
            else 10
        )

        current_tier = default_body_tier
        parsed_entries: list[tuple[str, str]] = []

        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue

            upper = line.upper()
            if upper in ("[HEAD]", "HEAD:"):
                current_tier = DeployOrderTier.HEAD
                continue
            elif upper in ("[BODY]", "BODY:"):
                current_tier = default_body_tier
                continue
            elif upper in ("[TAIL]", "TAIL:"):
                current_tier = DeployOrderTier.TAIL
                continue
            elif upper in ("[UNORDERED]", "UNORDERED:"):
                current_tier = DeployOrderTier.UNORDERED
                continue

            if "#" in line:
                token = line.split("#", 1)[0].strip()
            elif "|" in line:
                parts = [p.strip() for p in line.split("|")]
                token = parts[0]
                if len(parts) > 1:
                    tier_part = parts[1].upper()
                    if tier_part in (
                        DeployOrderTier.HEAD,
                        DeployOrderTier.BODY,
                        DeployOrderTier.TAIL,
                        DeployOrderTier.UNORDERED,
                    ):
                        current_tier = tier_part
            else:
                token = line

            if not token:
                continue

            matched_mid = None
            if token in existing_by_id:
                matched_mid = token
            elif token.lower() in existing_by_title:
                matched_mid = str(existing_by_title[token.lower()]["mod_uid"])

            if matched_mid and matched_mid not in [e[0] for e in parsed_entries]:
                parsed_entries.append((matched_mid, current_tier))

        head_mods = [m for m, t in parsed_entries if t == DeployOrderTier.HEAD]
        tail_mods = [m for m, t in parsed_entries if t == DeployOrderTier.TAIL]
        body_mods = [
            m for m, t in parsed_entries if t not in (DeployOrderTier.HEAD, DeployOrderTier.TAIL)
        ]

        imported_ids = {m for m, _ in parsed_entries}
        for it in existing_items:
            mid = str(it["mod_uid"])
            if mid not in imported_ids:
                body_mods.append(mid)

        orders: list[tuple[str, str, int, int | None]] = []
        for idx, mid in enumerate(head_mods):
            orders.append((mid, DeployOrderTier.HEAD, idx + 1, 100 + (idx * step)))

        if is_sparse:
            for idx, mid in enumerate(body_mods):
                orders.append((mid, DeployOrderTier.UNORDERED, idx + 1, None))
        else:
            for idx, mid in enumerate(body_mods):
                orders.append((mid, DeployOrderTier.BODY, idx + 1, 1000 + (idx * step)))

        for idx, mid in enumerate(tail_mods):
            orders.append((mid, DeployOrderTier.TAIL, idx + 1, 9000 + (idx * step)))

        return orders

    def get_conflicting_order_sources(self, game_name: str) -> list[Path]:
        """Detect any external file that conflicts with DMM's deploy order strategy.

        For example, in Cyberpunk 2077, REDengine reads 'archive/pc/mod/modlist.txt'
        to determine archive load order, which overrides ASCII prefix renaming.
        """
        game_domain = get_game_domain(game_name)
        plugin = plugin_registry.find_plugin(game_domain)
        if not plugin or not plugin.deploy_order or not plugin.deploy_order.enabled:
            return []

        dep_root = plugin.deployment_root if plugin else None
        if not dep_root or not dep_root.exists():
            return []

        root_path = dep_root.resolve()
        candidates: list[str] = list(getattr(plugin.deploy_order, "conflicting_order_files", []))

        found: list[Path] = []
        for rel in candidates:
            cand = (root_path / rel).resolve()
            if cand.is_relative_to(root_path) and cand.is_file():
                found.append(cand)
        return found
