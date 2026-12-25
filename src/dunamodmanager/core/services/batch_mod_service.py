"""Batch mod operations service for concurrent staging, unstaging, enabling, and disabling."""

import concurrent.futures
import logging
import os
import threading
from collections.abc import Callable, Iterable
from contextlib import ExitStack, closing, nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from functools import partial
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any

from dunamodmanager.core.cleanup import start_deferred_cleanup_pipeline_async
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import (
    batch_deployment_worker_scope,
    hold_deployment_lock,
)
from dunamodmanager.core.events import DependenciesUpdated, ModStatusChanged, event_bus
from dunamodmanager.core.models.enums import DeployOrderTier, ModStatus, ToolDeploymentStrategy
from dunamodmanager.core.models.mod_component import ModComponent
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.bethesda.models import LoadOrderDependencyConfirmation
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.services.load_order_sync import (
    sync_deployment_load_order as sync_deployment_load_order,
)
from dunamodmanager.core.staging import (
    StagingIndex,
    build_staging_index,
    deployment_transaction,
    get_deployed_rel_path,
    get_mod_staging_dir,
    get_sequential_stem_indices,
)
from dunamodmanager.core.utils.timing import bind_timing_context

logger = logging.getLogger(__name__)


def _filter_existing_local_files(
    db: Any, game_domain: str, file_names: Iterable[str]
) -> set[str] | None:
    """Return existing local_files rows when db supports lookup, or None for test mocks."""
    names = [fn for fn in file_names if fn]
    if not names or not db or not hasattr(db, "get_existing_local_files"):
        return None
    existing = db.get_existing_local_files(game_domain, names)
    return existing if isinstance(existing, set) else None


@dataclass(frozen=True)
class BatchResult:
    """Result of a batch operation containing successful and failed items.

    Supports 2-item sequence unpacking (successful, failed) and named attribute access.
    """

    successful: list[Any] = field(default_factory=list)
    failed: list[tuple[Any, Exception]] = field(default_factory=list)
    replaced: dict[str, list[str]] = field(default_factory=dict)

    def __iter__(self):
        yield self.successful
        yield self.failed

    def __getitem__(self, index: int) -> Any:
        if index == 0:
            return self.successful
        if index == 1:
            return self.failed
        if index == 2:
            return self.replaced
        raise IndexError("BatchResult index out of range")

    def __len__(self) -> int:
        return 2


class BatchModService:
    """Service handling concurrent batch operations for mods (stage, unstage, enable, disable)."""

    def __init__(
        self,
        mod_service: Any | None = None,
        manager: Any | None = None,
    ) -> None:
        self._mod_service = mod_service
        self._manager = manager

    def _recover_interrupted_relinks(self, game_name: str, db: Any) -> None:
        """Replay any interrupted relink journals before batch deployment mutations."""
        if not isinstance(db, DatabaseManager):
            return
        mgr = self.manager or getattr(self._mod_service, "_manager", None)
        if (
            mgr
            and hasattr(mgr, "deploy_order_service")
            and "recover_game_interrupted_relinks" in dir(type(mgr.deploy_order_service))
        ):
            mgr.deploy_order_service.recover_game_interrupted_relinks(game_name)
            return
        from dunamodmanager.core.services.deploy_order_service import DeployOrderService

        DeployOrderService(db, mgr).recover_game_interrupted_relinks(game_name)

    @property
    def manager(self) -> Any | None:
        if self._manager is not None:
            return self._manager
        if self._mod_service is not None:
            return getattr(self._mod_service, "_manager", None)
        return None

    @staticmethod
    def extract_mod_triple(item: Any) -> tuple[str, str, str]:
        """Extract (mod_uid, title, file_name) from tuple, dict, or object."""
        if isinstance(item, tuple):
            mod_uid = str(item[0]) if len(item) >= 1 else ""
            title = str(item[1]) if len(item) >= 2 else ""
            file_name = str(item[2]) if len(item) >= 3 else ""
            return mod_uid, title, file_name
        if isinstance(item, dict):
            return (
                str(item["mod_uid"]),
                str(item["title"]),
                str(item.get("active_file_name") or item.get("file_name", "")),
            )
        return (
            str(getattr(item, "mod_uid")),
            str(getattr(item, "title")),
            str(getattr(item, "active_file_name", getattr(item, "file_name", ""))),
        )

    def stage_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        """Stage multiple mods concurrently using a thread pool.

        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        if not items:
            return BatchResult([], [])

        game_domain = get_game_domain(game_name)
        db = (
            getattr(self.manager, "db", None)
            or (getattr(self._mod_service, "db", None) if self._mod_service else None)
            or (getattr(self._mod_service, "_db", None) if self._mod_service else None)
        )
        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        with hold_deployment_lock(game_domain, manager=mgr_ref, db=db):
            return self._stage_mods_batch_locked(
                game_name,
                items,
                game_domain=game_domain,
                db=db,
                max_workers=max_workers,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
                sync_profile_id=sync_profile_id,
                sync_profile_states=sync_profile_states,
            )

    def _stage_mods_batch_locked(
        self,
        game_name: str,
        items: list[Any],
        *,
        game_domain: str,
        db: Any,
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        self._recover_interrupted_relinks(game_name, db)
        workers = max_workers or min(8, (os.cpu_count() or 4))
        replaced_map: dict[str, list[str]] = {}
        staging_index = build_staging_index(game_name)

        def _worker(item: Any) -> list[str]:
            mod_uid, title, file_name = self.extract_mod_triple(item)
            mgr = self.manager
            if mgr and hasattr(mgr, "stage_mod"):
                return mgr.stage_mod(
                    game_name,
                    mod_uid,
                    title,
                    file_name,
                    skip_db=True,
                    profile_id=sync_profile_id,
                    staging_index=staging_index,
                )
            if self._mod_service and hasattr(self._mod_service, "stage_mod"):
                return self._mod_service.stage_mod(
                    game_name,
                    mod_uid,
                    title,
                    file_name,
                    skip_db=True,
                    profile_id=sync_profile_id,
                    staging_index=staging_index,
                )
            raise RuntimeError("No mod_service or manager available for stage_mod")

        # Keep distinct mods parallel while serializing duplicate mod_uids.
        groups: list[list[Any]] = []
        for item in items:
            item_uid = self.extract_mod_triple(item)[0]
            placed = False
            for group in groups:
                if all(self.extract_mod_triple(existing)[0] != item_uid for existing in group):
                    group.append(item)
                    placed = True
                    break
            if not placed:
                groups.append([item])

        with ExitStack() as pending:
            completed, failed = self._run_deployment_groups(
                groups,
                _worker,
                game=game_domain,
                db=db,
                workers=workers,
                cancel_token=cancel_token,
                progress_callback=progress_callback,
                pending=pending,
                snapshot_db=False,
            )
            successful = [item for item, _ in completed]
            for item, rep in completed:
                if rep:
                    mod_uid = self.extract_mod_triple(item)[0]
                    replaced_map.setdefault(mod_uid, []).extend(rep)

            # Workers have settled with their lifecycle transactions still open.
            # If the batch status write fails, every completed worker unwinds.
            if successful and db:
                with (
                    deployment_transaction(),
                    db.get_connection() if isinstance(db, DatabaseManager) else nullcontext(),
                ):
                    tools_map: dict[str, list[Any]] | None = None
                    if hasattr(db, "tools") and hasattr(db.tools, "list_tools"):
                        try:
                            listed_tools = db.tools.list_tools(game_domain)
                            if isinstance(listed_tools, (list, tuple, set)):
                                tools_map = {}
                                for tool in listed_tools:
                                    if getattr(tool, "mod_uid", None):
                                        tools_map.setdefault(str(tool.mod_uid), []).append(tool)
                        except Exception as e:
                            logger.debug("Failed prefetching tools after batch stage: %s", e)

                    updates: list[tuple[str, str | ModStatus]] = []
                    staged_names: set[str] = set()
                    replaced_candidates: list[str] = []
                    for item in successful:
                        mod_uid, _, file_name = self.extract_mod_triple(item)
                        if file_name:
                            registrations = (
                                tools_map.get(str(mod_uid), [])
                                if tools_map is not None
                                else list(db.tools.get_tools_for_mod(game_domain, mod_uid))
                            )
                            isolated = bool(registrations) and all(
                                tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                                for tool in registrations
                            )
                            status = ModStatus.ACTIVE_TOOL if isolated else ModStatus.DISABLED
                            updates.append((file_name, status))
                            staged_names.add(file_name)
                        for rep_fn in replaced_map.get(mod_uid, ()):
                            if rep_fn and rep_fn not in staged_names:
                                replaced_candidates.append(rep_fn)
                    if replaced_candidates:
                        existing_replaced = _filter_existing_local_files(
                            db, game_domain, replaced_candidates
                        )
                        seen_replaced: set[str] = set()
                        for rep_fn in replaced_candidates:
                            if rep_fn in seen_replaced:
                                continue
                            if existing_replaced is None or rep_fn in existing_replaced:
                                updates.append((rep_fn, ModStatus.DOWNLOADED))
                                seen_replaced.add(rep_fn)
                    if updates:
                        if hasattr(db, "update_local_files_status_batch"):
                            if sync_profile_id is not None or not sync_profile_states:
                                db.update_local_files_status_batch(
                                    game_domain,
                                    updates,
                                    sync_profile_id=sync_profile_id,
                                    sync_profile_states=sync_profile_states,
                                )
                            else:
                                db.update_local_files_status_batch(game_domain, updates)
                        elif hasattr(db, "update_local_file_status"):
                            for fn, st in updates:
                                if sync_profile_id is not None or not sync_profile_states:
                                    db.update_local_file_status(
                                        game_domain,
                                        fn,
                                        st,
                                        sync_profile_id=sync_profile_id,
                                        sync_profile_states=sync_profile_states,
                                    )
                                else:
                                    db.update_local_file_status(game_domain, fn, st)

        logger.info(
            "Batch staged %d mod(s) for %s%s",
            len(successful),
            game_name,
            f", {len(failed)} failed" if failed else "",
        )
        return BatchResult(successful, failed, replaced_map)

    def unstage_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        """
        Unstage multiple mods concurrently using a thread pool.
        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        if not items:
            return BatchResult([], [])

        game_domain = get_game_domain(game_name)
        db = (
            getattr(self.manager, "db", None)
            or (getattr(self._mod_service, "db", None) if self._mod_service else None)
            or (getattr(self._mod_service, "_db", None) if self._mod_service else None)
        )
        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        with hold_deployment_lock(game_domain, manager=mgr_ref, db=db):
            return self._unstage_mods_batch_locked(
                game_name,
                items,
                game_domain=game_domain,
                db=db,
                max_workers=max_workers,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

    def _unstage_mods_batch_locked(
        self,
        game_name: str,
        items: list[Any],
        *,
        game_domain: str,
        db: Any,
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        self._recover_interrupted_relinks(game_name, db)

        workers = max_workers or min(8, (os.cpu_count() or 4))
        completed: set[concurrent.futures.Future] = set()
        failed: list[tuple[Any, Exception]] = []
        staging_index = build_staging_index(game_name)

        active_profile_id = "default"
        if db and hasattr(db, "profiles"):
            try:
                prof = db.profiles.get_active_profile(game_domain)
                if prof:
                    active_profile_id = str(prof["profile_id"])
            except Exception as e:
                logger.debug(
                    "Failed resolving active profile for %s, falling back to default: %s",
                    game_name,
                    e,
                )

        def _worker(item: Any) -> None:
            if cancel_token and cancel_token.is_set():
                raise concurrent.futures.CancelledError()
            with batch_deployment_worker_scope(game_domain, manager=self.manager, db=db):
                mod_uid, title, file_name = self.extract_mod_triple(item)
                is_disabled = None
                if hasattr(item, "is_disabled") and callable(item.is_disabled):
                    try:
                        is_disabled = item.is_disabled()
                    except Exception as e:
                        logger.debug("Failed calling item.is_disabled(): %s", e)
                elif isinstance(item, dict):
                    st = item.get("status") or item.get("active_status")
                    if st:
                        is_disabled = str(st).lower() in ("disabled", "downloaded")

                target_fn = None
                mgr = self.manager
                if mgr and hasattr(mgr, "unstage_mod"):
                    target_fn = mgr.unstage_mod
                elif self._mod_service and hasattr(self._mod_service, "unstage_mod"):
                    target_fn = self._mod_service.unstage_mod
                else:
                    raise RuntimeError("No mod_service or manager available for unstage_mod")

                target_fn(
                    game_name,
                    mod_uid,
                    title,
                    file_name,
                    skip_db=True,
                    staging_index=staging_index,
                    profile_id=active_profile_id,
                    clear_conflict_cache=False,
                    is_disabled=is_disabled,
                )

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_item = {
                executor.submit(bind_timing_context(_worker), item): item for item in items
            }
            for future in concurrent.futures.as_completed(future_to_item):
                if future.cancelled():
                    continue
                item = future_to_item[future]
                _, title, _ = self.extract_mod_triple(item)
                try:
                    future.result()
                    completed.add(future)
                except concurrent.futures.CancelledError:
                    continue
                except Exception as e:
                    logger.error("Failed to unstage mod %s: %s", item, e, exc_info=True)
                    failed.append((item, e))

                if progress_callback:
                    try:
                        progress_callback(len(completed) + len(failed), len(items), title)
                    except Exception as pe:
                        logger.debug("Progress callback error: %s", pe)

                if cancel_token and cancel_token.is_set():
                    logger.info("Batch unstaging cancelled by user")
                    for f in future_to_item:
                        f.cancel()

        successful = [item for future, item in future_to_item.items() if future in completed]

        conflict_service = getattr(self.manager, "conflict_service", None)
        if conflict_service and hasattr(conflict_service, "clear_cache"):
            conflict_service.clear_cache()

        if successful:
            updates: list[tuple[str, str | ModStatus]] = []
            for item in successful:
                _, _, file_name = self.extract_mod_triple(item)
                if file_name:
                    updates.append((file_name, ModStatus.DOWNLOADED))
            if updates and db:
                existing = _filter_existing_local_files(db, game_domain, [fn for fn, _ in updates])
                if existing is not None:
                    updates = [(fn, st) for fn, st in updates if fn in existing]
            if updates and db:
                if hasattr(db, "update_local_files_status_batch"):
                    db.update_local_files_status_batch(game_domain, updates)
                elif hasattr(db, "update_local_file_status"):
                    for fn, st in updates:
                        db.update_local_file_status(game_domain, fn, st)

        logger.info(
            "Batch unstaged %d mod(s) for %s%s",
            len(successful),
            game_name,
            f", {len(failed)} failed" if failed else "",
        )
        return BatchResult(successful, failed)

    def _enable_groups(
        self,
        game: str,
        items: list[Any],
        index: Any | None,
        plugin: BaseGamePlugin,
        db: Any,
        profile_id: str,
        deploy_order_map: dict[str, Any] | None,
    ) -> list[list[Any]]:
        """Schedule independent destinations together, with barriers for unknown layouts."""
        if (
            len(items) <= 1
            or not isinstance(plugin, BaseGamePlugin)
            or not isinstance(index, StagingIndex)
        ):
            return [[item] for item in items]

        roots = {"game_root": plugin.deployment_root, **plugin.resolve_target_roots()}
        runtime_targets = plugin.get_runtime_target_ids()
        components: list[ModComponent] = []
        footprints: list[set[Path] | None] = []
        priorities: list[tuple[int, int]] = []
        for item in items:
            uid, title, filename = self.extract_mod_triple(item)
            mapped_order = (deploy_order_map or {}).get(uid)
            tier = str(DeployOrderTier.UNORDERED)
            order_index = None
            if isinstance(mapped_order, tuple):
                tier = str(mapped_order[0])
                order_index = int(mapped_order[1]) if mapped_order[1] is not None else None
            elif isinstance(mapped_order, int):
                order_index = mapped_order
                tier = str(
                    DeployOrderTier.HEAD
                    if order_index < 1000
                    else DeployOrderTier.TAIL
                    if order_index >= 9000
                    else DeployOrderTier.BODY
                )
            tier_rank = {"HEAD": 0, "BODY": 1, "UNORDERED": 1, "TAIL": 2}.get(tier, 1)
            priorities.append((tier_rank, order_index if order_index is not None else 1000))
            directory = get_mod_staging_dir(
                game, uid, title, staging_index=index, file_name=filename
            )
            components.append(ModComponent(uid, directory.name))
            marker = index.staged_files.get(directory)
            if (
                not marker
                or (filename and marker != filename)
                or len(index.mod_uid_dirs.get(uid, ())) > 1
            ):
                footprints.append(None)
                continue
            manifest_path = directory / ".dmm_manifest.json"
            manifest = DeploymentManifest.load(manifest_path)
            if manifest is None and (
                manifest_path.exists()
                or (
                    db
                    and db.get_local_file_status(game, marker)
                    in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                )
            ):
                footprints.append(None)
                continue
            destinations = (
                [(r.target_root or "game_root", Path(r.rel_path)) for r in manifest.deployed_files]
                if manifest
                else []
            )
            stems = get_sequential_stem_indices(directory, plugin, order_index)
            resolved_parents_cache: dict[tuple[str, Path], Path] = {}
            for path in directory.rglob("*"):
                if path.name.startswith(".dmm_") or not path.is_file():
                    continue
                rel = path.relative_to(directory)
                if (
                    not plugin.deploy_order.uses_prefix_rename
                    and plugin.deploy_order.is_sequential_strategy
                    and plugin.deploy_order.is_orderable_path(rel)
                    and order_index is None
                ):
                    # An unassigned worker can choose a destination while deploying.
                    break
                rule = plugin.get_deployment_rule(rel)
                deployed_rel = get_deployed_rel_path(rel, plugin, order_index, tier, stems)
                root_id = rule.target_root if rule else "game_root"
                destinations.append((runtime_targets.get(root_id, root_id), deployed_rel))
            else:
                destination_paths: set[Path] = set()
                for root_id, rel in destinations:
                    root = roots.get(root_id)
                    if root is None:
                        break
                    cache_key = (root_id, rel.parent)
                    resolved_parent = resolved_parents_cache.get(cache_key)
                    if resolved_parent is None:
                        resolved_parent = (root / rel.parent).resolve()
                        resolved_parents_cache[cache_key] = resolved_parent
                    destination = resolved_parent / rel.name
                    destination_paths.add(Path(str(destination).casefold()))
                else:
                    footprints.append(destination_paths)
                    continue
            footprints.append(None)

        positions = list(range(len(items)))
        if plugin.deploy_order.enabled:
            positions.sort(
                key=lambda i: priorities[i], reverse=plugin.deploy_order.rule == "first_wins"
            )
        if isinstance(db, DatabaseManager):
            rules = db.overwrites.get_mod_overwrites(game, profile_id)
            if rules:
                graph = TopologicalSorter[str]()
                for i in positions:
                    graph.add(components[i].key)
                # Overwrite edges point from the winner to its prerequisites.
                for dominant, subordinates in db.overwrites.build_graph(rules, components).items():
                    graph.add(dominant, *subordinates)
                graph.prepare()
                preference = {components[i].key: rank for rank, i in enumerate(positions)}
                ready: set[str] = set()
                ranks: dict[str, int] = {}
                while graph.is_active():
                    ready.update(graph.get_ready())
                    key = min(ready, key=lambda key: preference.get(key, -1))
                    ready.remove(key)
                    ranks[key] = len(ranks)
                    graph.done(key)
                positions.sort(key=lambda i: ranks[components[i].key])

        groups: list[list[Any]] = []
        group: list[Any] = []
        files: set[Path] = set()
        parents: set[Path] = set()
        owners: set[str] = set()
        for i in positions:
            paths = footprints[i]
            ancestors = {parent for path in paths or () for parent in path.parents}
            uid = components[i].mod_uid
            if (
                paths is None
                or uid in owners
                or files.intersection(paths)
                or parents.intersection(paths)
                or files.intersection(ancestors)
            ):
                if group:
                    groups.append(group)
                    group = []
                    files.clear()
                    parents.clear()
                    owners.clear()
            if paths is None:
                groups.append([items[i]])
                continue
            group.append(items[i])
            files.update(paths)
            parents.update(ancestors)
            owners.add(uid)
        if group:
            groups.append(group)
        return groups

    def _run_deployment_groups(
        self,
        groups: list[list[Any]],
        worker: Callable[[Any], list[str] | None],
        *,
        game: str,
        db: Any,
        workers: int,
        cancel_token: threading.Event | None,
        progress_callback: Callable[[int, int, str], None] | None,
        pending: ExitStack,
        snapshot_db: bool = True,
    ) -> tuple[list[tuple[Any, list[str]]], list[tuple[Any, Exception]]]:
        """Keep successful journals open until the caller commits status and load order."""
        service = self._mod_service or getattr(self.manager, "mod_service", None)
        completed: list[tuple[Any, list[str]]] = []
        failed: list[tuple[Any, Exception]] = []
        total = sum(map(len, groups))

        def prepare(item: Any):
            if cancel_token and cancel_token.is_set():
                raise concurrent.futures.CancelledError()
            uid, _, _ = self.extract_mod_triple(item)
            context = copy_context()

            def run():
                with (
                    batch_deployment_worker_scope(game, manager=self.manager, db=db),
                    ExitStack() as scope,
                ):
                    transaction = (
                        service.lifecycle_transaction(
                            game,
                            uid,
                            snapshot_tables=None if snapshot_db else (),
                        )
                        if isinstance(db, DatabaseManager) and service is not None
                        else deployment_transaction()
                    )
                    scope.enter_context(transaction)
                    result = worker(item)
                    return result or [], scope.pop_all()

            result, scope = context.run(run)
            # ContextVar tokens belong to this specific worker context. The caller
            # unwinds completed journals in reverse order after the pool settles.
            return result, partial(context.run, scope.__exit__)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            for group in groups:
                if cancel_token and cancel_token.is_set():
                    break
                futures = {
                    executor.submit(bind_timing_context(prepare), item): item for item in group
                }
                group_results: dict[concurrent.futures.Future, list[str]] = {}
                for future in concurrent.futures.as_completed(futures):
                    if future.cancelled():
                        continue
                    item = futures[future]
                    try:
                        replaced, finish = future.result()
                    except concurrent.futures.CancelledError:
                        continue
                    except Exception as exc:
                        logger.exception("Batch deployment failed for %s", item)
                        failed.append((item, exc))
                    else:
                        pending.push(finish)
                        group_results[future] = replaced
                    if progress_callback:
                        try:
                            progress_callback(
                                len(completed) + len(group_results) + len(failed),
                                total,
                                self.extract_mod_triple(item)[1],
                            )
                        except Exception as exc:
                            logger.debug("Progress callback error: %s", exc)
                    if cancel_token and cancel_token.is_set():
                        for remaining in futures:
                            remaining.cancel()
                completed.extend(
                    (item, group_results[future])
                    for future, item in futures.items()
                    if future in group_results
                )
        return completed, failed

    def enable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        sync_profile_states: bool = True,
        confirm_bethesda_dependencies: LoadOrderDependencyConfirmation | None = None,
    ) -> BatchResult:
        """Enable multiple mods concurrently using a thread pool.

        Executes intermediate staging steps safely if unstaged.
        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        if not items:
            return BatchResult([], [])

        game_domain = get_game_domain(game_name)
        db = (
            getattr(self.manager, "db", None)
            or (getattr(self._mod_service, "db", None) if self._mod_service else None)
            or (getattr(self._mod_service, "_db", None) if self._mod_service else None)
        )
        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        pending_events: list[ModStatusChanged] = []
        with hold_deployment_lock(game_domain, manager=mgr_ref, db=db):
            result = self._enable_mods_batch_locked(
                game_name,
                items,
                game_domain=game_domain,
                db=db,
                max_workers=max_workers,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
                staging_index=staging_index,
                batch_db_update=batch_db_update,
                profile_id=profile_id,
                deploy_order_map=deploy_order_map,
                sync_profile_states=sync_profile_states,
                pending_events=pending_events,
                confirm_bethesda_dependencies=confirm_bethesda_dependencies,
            )
        for status_event in pending_events:
            event_bus.publish(status_event)
        return result

    def _enable_mods_batch_locked(
        self,
        game_name: str,
        items: list[Any],
        *,
        game_domain: str,
        db: Any,
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        sync_profile_states: bool = True,
        confirm_bethesda_dependencies: LoadOrderDependencyConfirmation | None = None,
        pending_events: list[ModStatusChanged] | None = None,
    ) -> BatchResult:
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        if not deployment_root:
            raise ValueError(f"No deployment root configured for {game_name}")

        self._recover_interrupted_relinks(game_name, db)

        workers = max_workers or min(8, (os.cpu_count() or 4))
        successful: list[Any] = []
        failed: list[tuple[Any, Exception]] = []
        replaced_map: dict[str, list[str]] = {}
        # Only share verified_dirs when single-threaded; concurrent workers keep
        # transaction-local verified_dirs so a sibling rollback cannot remove a cached dir.
        verified_dirs: set[Path] | None = set() if (workers <= 1 or len(items) <= 1) else None
        staging_index = staging_index or build_staging_index(game_name)

        tools_map: dict[str, list[Any]] = {}
        if db and hasattr(db, "tools"):
            try:
                for t in db.tools.list_tools(game_domain):
                    if t.mod_uid:
                        tools_map.setdefault(str(t.mod_uid), []).append(t)
            except Exception as e:
                logger.debug("Failed querying tools in enable_mods_batch: %s", e)

        active_profile_id = profile_id
        if active_profile_id is None and isinstance(db, DatabaseManager):
            active = db.profiles.get_active_profile(game_domain)
            active_profile_id = str(active["profile_id"]) if active else "default"

        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        bethesda_state = None
        is_bethesda = plugin.deploy_order.enabled and plugin.deploy_order.is_bethesda_strategy
        if is_bethesda and sync_profile_states:
            from dunamodmanager.core.services.bethesda.deployment import prepare_plugin_deployment

            bethesda_state = prepare_plugin_deployment(
                plugin,
                [self.extract_mod_triple(item) for item in items],
                db,
                mgr_ref,
                active_profile_id,
                staging_index,
            )

        tier_assignments: dict[str, tuple[str, int, int]] = {}
        if deploy_order_map is None:
            if (
                plugin.deploy_order.enabled
                and db
                and hasattr(db, "deploy_order")
                and hasattr(db, "profiles")
            ):
                try:
                    prof_id = active_profile_id
                    if not prof_id:
                        active_prof = db.profiles.get_active_profile(game_domain)
                        prof_id = str(active_prof["profile_id"]) if active_prof else "default"
                    orders = db.deploy_order.get_ordered_mods(game_domain, prof_id)
                    deploy_order_map = {
                        str(r["mod_uid"]): (
                            str(r["tier"]) if "tier" in r.keys() and r["tier"] else "BODY",
                            int(r["order_index"]),
                        )
                        for r in orders
                    }
                    if not plugin.deploy_order.uses_prefix_rename:
                        step = (
                            plugin.deploy_order.step_size
                            if plugin.deploy_order.step_size > 0
                            else 10
                        )
                        body_mods = [
                            int(v[1])
                            for v in deploy_order_map.values()
                            if v[0] == DeployOrderTier.BODY and v[1] is not None
                        ]
                        next_idx = len(body_mods) + 1
                        for item in items:
                            mid, title, filename = self.extract_mod_triple(item)
                            if mid not in deploy_order_map:
                                staging_dir = get_mod_staging_dir(
                                    game_domain,
                                    mid,
                                    title,
                                    staging_index=staging_index,
                                    file_name=filename,
                                )
                                if staging_dir and staging_dir.exists():
                                    has_orderable = any(
                                        plugin.deploy_order.is_orderable_path(
                                            p.relative_to(staging_dir)
                                        )
                                        for p in staging_dir.rglob("*")
                                        if p.is_file() and not p.name.startswith(".dmm_")
                                    )
                                    if has_orderable:
                                        ord_idx = 1000 + (next_idx * step)
                                        deploy_order_map[mid] = (DeployOrderTier.BODY, ord_idx)
                                        tier_assignments[mid] = (prof_id, next_idx, ord_idx)
                                        next_idx += 1
                except Exception as e:
                    logger.debug("Failed prefetching deploy orders in enable_mods_batch: %s", e)

        def _worker(item: Any) -> list[str]:
            with batch_deployment_worker_scope(game_domain, manager=self.manager, db=db):
                mod_uid, title, file_name = self.extract_mod_triple(item)
                if mod_uid in tier_assignments:
                    service = self._mod_service or getattr(self.manager, "mod_service", None)
                    if service is not None and hasattr(service, "snapshot_lifecycle_tables"):
                        service.snapshot_lifecycle_tables(
                            game_domain, mod_uid, ("mod_deploy_order",)
                        )
                    tier_profile, tier_index, order_index = tier_assignments[mod_uid]
                    db.deploy_order.set_mod_tier(
                        game_domain,
                        tier_profile,
                        mod_uid,
                        tier=DeployOrderTier.BODY,
                        tier_index=tier_index,
                        order_index=order_index,
                    )
                mgr = self.manager
                if mgr and hasattr(mgr, "enable_mod"):
                    return mgr.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name,
                        staging_index=staging_index,
                        skip_db=batch_db_update,
                        tools_map=tools_map,
                        deploy_order_map=deploy_order_map,
                        verified_dirs=verified_dirs,
                        profile_id=active_profile_id,
                        clear_conflict_cache=False,
                        emit_status_event=False,
                    )
                if self._mod_service and hasattr(self._mod_service, "enable_mod"):
                    return self._mod_service.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name,
                        staging_index=staging_index,
                        skip_db=batch_db_update,
                        tools_map=tools_map,
                        deploy_order_map=deploy_order_map,
                        verified_dirs=verified_dirs,
                        profile_id=active_profile_id,
                        clear_conflict_cache=False,
                        emit_status_event=False,
                    )
                raise RuntimeError("No mod_service or manager available for enable_mod")

        groups = self._enable_groups(
            game_domain,
            items,
            staging_index,
            plugin,
            db,
            active_profile_id or "default",
            deploy_order_map,
        )
        conflict_service = getattr(mgr_ref, "conflict_service", None)
        manifest_index_ctx = (
            conflict_service.manifest_provider_index_scope()
            if conflict_service is not None
            and hasattr(conflict_service, "manifest_provider_index_scope")
            else nullcontext()
        )
        failed: list[tuple[Any, Exception]] = []
        batch_failed = False
        try:
            with manifest_index_ctx, ExitStack() as pending:
                completed, failed = self._run_deployment_groups(
                    groups,
                    _worker,
                    game=game_domain,
                    db=db,
                    workers=workers,
                    cancel_token=cancel_token,
                    progress_callback=progress_callback,
                    pending=pending,
                    snapshot_db=not batch_db_update,
                )
                successful = [item for item, _ in completed]
                for item, replaced in completed:
                    if replaced:
                        replaced_map.setdefault(self.extract_mod_triple(item)[0], []).extend(
                            replaced
                        )
                # Workers have settled. Status and synchronization failures now
                # unwind every completed mutation in reverse deployment order.
                with (
                    deployment_transaction(),
                    db.get_connection() if isinstance(db, DatabaseManager) else nullcontext(),
                ):
                    if batch_db_update and successful and db:
                        all_replaced = [
                            rep_fn for _, replaced in completed for rep_fn in replaced if rep_fn
                        ]
                        existing_replaced = (
                            _filter_existing_local_files(db, game_domain, all_replaced)
                            if all_replaced
                            else None
                        )
                        updates: list[tuple[str, Any]] = []
                        active_file_updates: list[tuple[str, str, str]] = []
                        for item, replaced in completed:
                            uid, title, filename = self.extract_mod_triple(item)
                            if filename:
                                status = (
                                    ModStatus.ACTIVE_TOOL if uid in tools_map else ModStatus.ENABLED
                                )
                                updates.append((filename, status))
                                active_file_updates.append((uid, title, filename))
                            for rep_fn in replaced:
                                if rep_fn and (
                                    existing_replaced is None or rep_fn in existing_replaced
                                ):
                                    updates.append((rep_fn, ModStatus.DOWNLOADED))
                        if updates and hasattr(db, "update_local_files_status_batch"):
                            if profile_id is not None or not sync_profile_states:
                                db.update_local_files_status_batch(
                                    game_domain,
                                    updates,
                                    sync_profile_id=profile_id,
                                    sync_profile_states=sync_profile_states,
                                )
                            else:
                                db.update_local_files_status_batch(game_domain, updates)
                        if hasattr(db, "set_active_file"):
                            for uid, title, filename in active_file_updates:
                                db.set_active_file(game_domain, uid, title, filename)
                    if (
                        successful
                        and sync_profile_states
                        and db
                        and (not is_bethesda or bethesda_state is not None)
                    ):
                        sync_options: dict[str, Any] = {}
                        if bethesda_state is not None:
                            sync_options["bethesda_state"] = replace(
                                bethesda_state,
                                activating_mod_uids=frozenset(
                                    self.extract_mod_triple(item)[0] for item in successful
                                ),
                            )
                        if confirm_bethesda_dependencies is not None:
                            sync_options["confirm_bethesda_dependencies"] = (
                                confirm_bethesda_dependencies
                            )
                        sync_deployment_load_order(
                            plugin,
                            game_domain,
                            db,
                            mgr_ref,
                            profile_id,
                            **sync_options,
                        )
        except Exception:
            batch_failed = True
            raise
        finally:
            if conflict_service and hasattr(conflict_service, "clear_cache"):
                conflict_service.clear_cache(clear_manifests=batch_failed or bool(failed))

        if successful:
            distinct_statuses: list[ModStatus] = []
            for item in successful:
                mod_uid, _, _ = self.extract_mod_triple(item)
                st = ModStatus.ACTIVE_TOOL if str(mod_uid) in tools_map else ModStatus.ENABLED
                if st not in distinct_statuses:
                    distinct_statuses.append(st)
            single_uid = self.extract_mod_triple(successful[0])[0] if len(successful) == 1 else ""
            for st in distinct_statuses:
                evt = ModStatusChanged(
                    game_id=game_domain,
                    mod_uid=single_uid,
                    old_status=None,
                    new_status=st,
                )
                if pending_events is not None:
                    pending_events.append(evt)
                else:
                    event_bus.publish(evt)

        logger.info(
            "Batch enabled %d mod(s) for %s%s",
            len(successful),
            game_name,
            f", {len(failed)} failed" if failed else "",
        )
        return BatchResult(successful, failed, replaced_map)

    def disable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        """Disable multiple mods concurrently using a thread pool.

        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        if not items:
            return BatchResult([], [])

        game_domain = get_game_domain(game_name)
        db = (
            getattr(self.manager, "db", None)
            or (getattr(self._mod_service, "db", None) if self._mod_service else None)
            or (getattr(self._mod_service, "_db", None) if self._mod_service else None)
        )
        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        pending_events: list[ModStatusChanged] = []
        with hold_deployment_lock(game_domain, manager=mgr_ref, db=db):
            result = self._disable_mods_batch_locked(
                game_name,
                items,
                game_domain=game_domain,
                db=db,
                max_workers=max_workers,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
                staging_index=staging_index,
                batch_db_update=batch_db_update,
                profile_id=profile_id,
                sync_profile_states=sync_profile_states,
                pending_events=pending_events,
            )
        for status_event in pending_events:
            event_bus.publish(status_event)
        return result

    def _partition_disable_items(
        self,
        game_name: str,
        items: list[Any],
        staging_index: Any,
        conflict_service: Any,
        profile_id: str,
    ) -> tuple[list[Any], list[Any]]:
        """Split batch disable items into path-disjoint (parallel) and colliding (sequential).

        Colliding or unindexed/legacy mods run sequentially so providers retire cleanly
        without concurrent destination races or stale fallback resurrection.
        """
        if len(items) <= 1 or not isinstance(staging_index, StagingIndex):
            return list(items), []

        item_paths: list[set[tuple[str, ...]]] = []
        item_has_superseded: list[bool] = []
        path_counts: dict[tuple[str, ...], int] = {}
        has_legacy = False
        use_cached_manifest = isinstance(conflict_service, ConflictService)

        for item in items:
            mod_uid, title, file_name = self.extract_mod_triple(item)
            mod_dir = get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
            )
            if not mod_dir.exists():
                item_paths.append(set())
                item_has_superseded.append(False)
                continue
            manifest_path = mod_dir / ".dmm_manifest.json"
            manifest = (
                conflict_service.get_manifest(manifest_path)
                if use_cached_manifest
                else DeploymentManifest.load(manifest_path)
            )
            if manifest is None:
                has_legacy = True
                break
            paths: set[tuple[str, ...]] = {("mod", mod_uid), ("manifest", str(mod_dir))}
            has_sup = False
            for rec in manifest.deployed_files:
                root_id = getattr(rec, "target_root", None) or "game_root"
                paths.add(("deployed", root_id, rec.rel_path.casefold()))
                if rec.source_rel_path:
                    paths.add(("deployed", root_id, rec.source_rel_path.casefold()))
                if rec.strategy == "superseded":
                    has_sup = True
                elif use_cached_manifest:
                    # Restoring a provider can update its manifest even when two
                    # workers undeploy different files in the game directory.
                    providers = conflict_service.get_active_providers_for_path(
                        game_name,
                        rec.rel_path,
                        exclude_mod_uid=mod_uid,
                        exclude_source_folder=mod_dir.name,
                        profile_id=profile_id,
                        staging_index=staging_index,
                        target_root=root_id,
                    )
                    paths.update(("manifest", str(p["staging_dir"])) for p in providers)
            item_paths.append(paths)
            item_has_superseded.append(has_sup)
            for key in paths:
                path_counts[key] = path_counts.get(key, 0) + 1

        if has_legacy:
            return [], list(items)

        parallel_items: list[Any] = []
        sequential_superseded: list[Any] = []
        sequential_active: list[Any] = []
        for item, paths, has_sup in zip(items, item_paths, item_has_superseded, strict=True):
            if any(path_counts[key] > 1 for key in paths):
                if has_sup:
                    sequential_superseded.append(item)
                else:
                    sequential_active.append(item)
            else:
                parallel_items.append(item)
        return parallel_items, sequential_superseded + sequential_active

    def _disable_mods_batch_locked(
        self,
        game_name: str,
        items: list[Any],
        *,
        game_domain: str,
        db: Any,
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: Any | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        sync_profile_states: bool = True,
        pending_events: list[ModStatusChanged] | None = None,
    ) -> BatchResult:
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        if not deployment_root:
            raise ValueError(f"No deployment root configured for {game_name}")

        self._recover_interrupted_relinks(game_name, db)

        workers = max_workers or min(8, (os.cpu_count() or 4))
        successful: list[Any] = []
        failed: list[tuple[Any, Exception]] = []
        staging_index = staging_index or build_staging_index(game_name)

        tools_map: dict[str, list[Any]] = {}
        if db and hasattr(db, "tools"):
            try:
                for t in db.tools.list_tools(game_domain):
                    if t.mod_uid:
                        tools_map.setdefault(str(t.mod_uid), []).append(t)
            except Exception as e:
                logger.debug("Failed querying tools in disable_mods_batch: %s", e)

        active_profile_id = profile_id or "default"
        if not profile_id and db and hasattr(db, "profiles"):
            try:
                prof = db.profiles.get_active_profile(game_domain)
                if prof:
                    active_profile_id = str(prof["profile_id"])
            except Exception as e:
                logger.debug(
                    "Failed resolving active profile for %s, falling back to default: %s",
                    game_name,
                    e,
                )

        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)
        conflict_service = getattr(mgr_ref, "conflict_service", None)
        parallel_items, sequential_items = self._partition_disable_items(
            game_name, items, staging_index, conflict_service, active_profile_id
        )

        def _worker(item: Any) -> None:
            with batch_deployment_worker_scope(game_domain, manager=self.manager, db=db):
                mod_uid, title, file_name = self.extract_mod_triple(item)
                mgr = self.manager
                if mgr and hasattr(mgr, "disable_mod"):
                    mgr.disable_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name,
                        staging_index=staging_index,
                        skip_db=batch_db_update,
                        profile_id=active_profile_id,
                        clear_conflict_cache=False,
                        tools_map=tools_map,
                        emit_status_event=False,
                        retire_provider=True,
                    )
                    return
                if self._mod_service and hasattr(self._mod_service, "disable_mod"):
                    self._mod_service.disable_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name,
                        staging_index=staging_index,
                        skip_db=batch_db_update,
                        profile_id=active_profile_id,
                        clear_conflict_cache=False,
                        tools_map=tools_map,
                        emit_status_event=False,
                        retire_provider=True,
                    )
                    return
                raise RuntimeError("No mod_service or manager available for disable_mod")

        retirement_ctx = (
            conflict_service.provider_retirement_scope(game_domain)
            if isinstance(conflict_service, ConflictService)
            else nullcontext()
        )
        manifest_index_ctx = (
            conflict_service.manifest_provider_index_scope()
            if conflict_service is not None
            and hasattr(conflict_service, "manifest_provider_index_scope")
            else nullcontext()
        )
        try:
            with retirement_ctx, manifest_index_ctx, ExitStack() as pending:
                groups = ([parallel_items] if parallel_items else []) + [
                    [item] for item in sequential_items
                ]
                completed, failed = self._run_deployment_groups(
                    groups,
                    _worker,
                    game=game_domain,
                    db=db,
                    workers=workers,
                    cancel_token=cancel_token,
                    progress_callback=progress_callback,
                    pending=pending,
                    snapshot_db=not batch_db_update,
                )
                successful = [item for item, _ in completed]
                with (
                    deployment_transaction(),
                    db.get_connection() if isinstance(db, DatabaseManager) else nullcontext(),
                ):
                    if batch_db_update and successful and db:
                        updates: list[tuple[str, str | ModStatus]] = []
                        for item in successful:
                            uid, _, filename = self.extract_mod_triple(item)
                            if not filename:
                                continue
                            updates.append((filename, ModStatus.DISABLED))
                        existing = _filter_existing_local_files(
                            db, game_domain, [fn for fn, _ in updates]
                        )
                        if existing is not None:
                            updates = [(fn, st) for fn, st in updates if fn in existing]
                        if updates and hasattr(db, "update_local_files_status_batch"):
                            if profile_id is not None or not sync_profile_states:
                                db.update_local_files_status_batch(
                                    game_domain,
                                    updates,
                                    sync_profile_id=profile_id,
                                    sync_profile_states=sync_profile_states,
                                )
                            else:
                                db.update_local_files_status_batch(game_domain, updates)
                    if successful and sync_profile_states and db:
                        sync_deployment_load_order(plugin, game_domain, db, mgr_ref, profile_id)
        finally:
            if conflict_service and hasattr(conflict_service, "clear_cache"):
                conflict_service.clear_cache(clear_manifests=True)

        if successful:
            single_uid = self.extract_mod_triple(successful[0])[0] if len(successful) == 1 else ""
            evt = ModStatusChanged(
                game_id=game_domain,
                mod_uid=single_uid,
                old_status=ModStatus.ENABLED,
                new_status=ModStatus.DISABLED,
            )
            if pending_events is not None:
                pending_events.append(evt)
            else:
                event_bus.publish(evt)

        logger.info(
            "Batch disabled %d mod(s) for %s%s",
            len(successful),
            game_name,
            f", {len(failed)} failed" if failed else "",
        )
        return BatchResult(successful, failed)

    def delete_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        """
        Safely delete multiple mods in a single coordinated batch:
        - Executes prerequisite teardown (disabling symlinks, unstaging, unlinking archives)
        - Cleans database records per mod
        - Defers cleanup sweep with delay_seconds=2.0 once at the end
        - Emits coalesced domain events (DependenciesUpdated and ModStatusChanged)
        """
        if not items:
            return BatchResult([], [])

        successful: list[Any] = []
        failed: list[tuple[Any, Exception]] = []
        total = len(items)
        game_domain = get_game_domain(game_name)

        db = (
            (getattr(self._mod_service, "_db", None) or getattr(self._mod_service, "db", None))
            if self._mod_service
            else getattr(self.manager, "db", None)
        )
        mgr_ref = self.manager or getattr(self._mod_service, "_manager", None)

        with (
            hold_deployment_lock(game_domain, manager=mgr_ref, db=db),
            closing(ConflictService(db)) as conflict_service,
        ):
            self._recover_interrupted_relinks(game_name, db)
            staging_index: StagingIndex | None = build_staging_index(game_name) if items else None
            with batch_deployment_worker_scope(game_domain, manager=mgr_ref, db=db):
                for i, item in enumerate(items, 1):
                    if cancel_token and cancel_token.is_set():
                        logger.info("Batch deletion cancelled by user at item %d of %d", i, total)
                        break

                    mod_uid, title, _ = self.extract_mod_triple(item)
                    if progress_callback:
                        progress_callback(i, total, title or mod_uid)

                    try:
                        if self._mod_service:
                            self._mod_service.delete_local_mod(
                                game_name,
                                mod_uid,
                                title=title if title else None,
                                emit_events=False,
                                trigger_cleanup=False,
                                conflict_service=conflict_service,
                                staging_index=staging_index,
                            )
                        successful.append(item)
                    except Exception as e:
                        staging_index = None
                        conflict_service.clear_cache(clear_manifests=True)
                        logger.error(
                            "Failed deleting mod %s (%s): %s", title, mod_uid, e, exc_info=True
                        )
                        failed.append((item, e))

        if successful:
            if db:
                start_deferred_cleanup_pipeline_async(db, delay_seconds=2.0, full_sweep=False)

            # Publish single coalesced dependencies update event
            event_bus.publish(DependenciesUpdated(game_id=game_domain))

            # Publish status changed events for successfully deleted mods
            for item in successful:
                mod_uid, title, _ = self.extract_mod_triple(item)
                target_mod_uid = normalize_mod_uid(mod_uid)
                event_bus.publish(
                    ModStatusChanged(
                        game_id=game_domain,
                        mod_uid=target_mod_uid,
                        old_status=None,
                        new_status=ModStatus.DELETED,
                    )
                )

        logger.info(
            "Batch deleted %d mod(s) for %s%s",
            len(successful),
            game_name,
            f", {len(failed)} failed" if failed else "",
        )
        return BatchResult(successful, failed)
