"""Mod lifecycle service for staging, deployment, batch processing, and deletion."""

import hashlib
import inspect
import json
import logging
import os
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

from dunamodmanager.core.archive import is_archive_file_ready, validate_archive_integrity
from dunamodmanager.core.cleanup import start_deferred_cleanup_pipeline_async
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock, is_batch_deployment_worker
from dunamodmanager.core.events import (
    DependenciesUpdated,
    ModStatusChanged,
    event_bus,
)
from dunamodmanager.core.fomod import (
    RELINK_JOURNAL_PREFIXES,
    apply_fomod_installation,
)
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models.enums import DeployOrderTier, ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.models.tool import Tool, ToolDeploymentStrategy
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.batch_mod_service import (
    BatchModService,
    BatchResult,
    sync_deployment_load_order,
)
from dunamodmanager.core.services.bethesda.models import (
    BethesdaLoadOrderState,
    LoadOrderDependencyConfirmation,
)
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.services.mod_inspector_service import ModInspectorService
from dunamodmanager.core.services.recipe_plan import build_transformation_plan
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.core.staging import (
    DeploymentCleanupPendingError,
    DeploymentOwnershipError,
    DurableLifecycleJournal,
    StagingIndex,
    _deployment_transaction,
    deployment_transaction,
    extract_mod_to_staging,
    get_mod_staging_dir,
    get_staged_file_name,
    preserve_deployment_path,
    recover_interrupted_lifecycle_journals,
)
from dunamodmanager.core.staging import (
    disable_mod as staging_disable_mod,
)
from dunamodmanager.core.staging import (
    stage_mod as staging_enable_mod,
)
from dunamodmanager.core.staging import (
    unstage_mod as staging_unstage_mod,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_json, atomic_write_text
from dunamodmanager.core.utils.fs import compute_file_md5, is_manager_metadata_path, safe_rmtree

logger = logging.getLogger(__name__)

__all__ = ["BatchResult", "ModService"]

_pending_status_events: ContextVar[list[ModStatusChanged] | None] = ContextVar(
    "pending_mod_status_events", default=None
)

_LIFECYCLE_SNAPSHOT_TABLES: tuple[str, ...] = (
    "local_files",
    "mod_user_options",
    "mod_profile_states",
    "registered_tools",
    "mod_staging_recipes",
    "mod_deploy_order",
)


class _LifecycleSnapshot:
    """Lazy per-mod database snapshot owned by the outermost lifecycle transaction."""

    def __init__(self, db: DatabaseManager, game_domain: str, mod_uid: str) -> None:
        self._db = db
        self.game_domain = game_domain
        self.mod_uid = mod_uid
        self.snapshots: dict[str, list[Any]] = {}
        self.durable_journal: DurableLifecycleJournal | None = None

    def ensure_tables(self, tables: Sequence[str]) -> None:
        missing = [table for table in tables if table not in self.snapshots]
        if not missing:
            return
        with self._db.get_connection() as conn:
            for table in missing:
                self.snapshots[table] = conn.execute(
                    f"SELECT * FROM {table} WHERE game_id = ? AND mod_uid = ?",
                    (self.game_domain, self.mod_uid),
                ).fetchall()
        if self.durable_journal is not None:
            self.durable_journal.update_db_rows(self.to_json_rows())

    def to_json_rows(self) -> dict[str, list[dict[str, Any]]]:
        serialized: dict[str, list[dict[str, Any]]] = {}
        for table, rows in self.snapshots.items():
            table_rows: list[dict[str, Any]] = []
            for row in rows:
                row_dict = dict(row)
                if all(not isinstance(v, (bytes, bytearray)) for v in row_dict.values()):
                    table_rows.append(row_dict)
            serialized[table] = table_rows
        return serialized

    def restore(self) -> None:
        if not self.snapshots:
            return
        with self._db.get_connection() as conn:
            for table, rows in self.snapshots.items():
                conn.execute(
                    f"DELETE FROM {table} WHERE game_id = ? AND mod_uid = ?",
                    (self.game_domain, self.mod_uid),
                )
                if rows:
                    columns = ", ".join(rows[0].keys())
                    placeholders = ", ".join("?" for _ in rows[0])
                    conn.executemany(
                        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
                        [tuple(row) for row in rows],
                    )


_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {ModStatus.DISABLED, ModStatus.DOWNLOADED, ModStatus.UNINSTALLED}
)
_ACTIVE_STATUSES: frozenset[str] = frozenset(
    {ModStatus.ENABLED, ModStatus.ACTIVE_TOOL, ModStatus.NEEDS_REPAIR}
)


class _UnavailableRootError(FileNotFoundError):
    """Internal signal that an active mod's staging or deployment root is unavailable."""


def _manifest_references_deployment_root(mod_dir: Path) -> bool:
    """Return True when a staging manifest has active entries targeting deployment_root."""
    manifest_path = mod_dir / ".dmm_manifest.json"
    if not mod_dir.exists() or not os.path.lexists(manifest_path):
        return False
    if manifest_path.is_symlink() or not manifest_path.is_file():
        logger.warning(
            "Deployment manifest at %s is not a regular file; treating as active", manifest_path
        )
        return True
    try:
        from dunamodmanager.core.plugins.models import DeploymentManifest

        manifest = DeploymentManifest.from_json(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as err:
        logger.warning(
            "Could not parse deployment manifest at %s; treating as active: %s", manifest_path, err
        )
        return True
    return any(
        record.strategy != "superseded" and record.target_root == "game_root"
        for record in manifest.deployed_files
    )


def _read_manifest_file_name(mod_dir: Path) -> str:
    """Best-effort read of the archive file name stored in a deployment manifest."""
    manifest_path = mod_dir / ".dmm_manifest.json"
    if not mod_dir.exists() or manifest_path.is_symlink() or not manifest_path.is_file():
        return ""
    try:
        from dunamodmanager.core.plugins.models import DeploymentManifest

        manifest = DeploymentManifest.from_json(manifest_path.read_text(encoding="utf-8"))
        return str(manifest.file_name or "")
    except (OSError, ValueError, TypeError) as err:
        logger.debug("Could not read file_name from manifest at %s: %s", manifest_path, err)
        return ""


_active_lifecycle_snapshots: ContextVar[dict[tuple[str, str], _LifecycleSnapshot] | None] = (
    ContextVar("active_lifecycle_snapshots", default=None)
)


class ModService:
    """Service handling mod staging, enabling, disabling, batch operations, and deletion."""

    def __init__(
        self,
        db: DatabaseManager,
        manager: Any | None = None,
        get_local_mods_fn: Callable[..., list[dict[str, Any]]] | None = None,
        *,
        config_provider: Callable[[], Any] | None = None,
    ) -> None:
        self._db = db
        self._manager = manager
        self._get_local_mods_fn = get_local_mods_fn
        self._config_provider = config_provider
        self._vanilla_dirs_cache: dict[str, set[str]] = {}
        self.batch_service = BatchModService(self)
        self.inspector_service = ModInspectorService(
            self.db,
            self.manager,
            config_provider=lambda: self.config,
            staging_dir_fn=lambda g, m, t: get_mod_staging_dir(g, m, t),
        )

    @property
    def manager(self) -> Any | None:
        return self._manager

    @property
    def db(self) -> DatabaseManager:
        return self._db

    @db.setter
    def db(self, val: DatabaseManager) -> None:
        self._db = val
        if hasattr(self, "inspector_service") and self.inspector_service:
            self.inspector_service.db = val

    @property
    def config(self) -> Any:
        if self._config_provider is not None:
            return self._config_provider()
        return getattr(self._manager, "config", config)

    def calculate_mod_sizes(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        files: list[dict[str, Any]],
        active_status: str,
    ) -> tuple[int, int]:
        """Calculate total archive and staged directory sizes in bytes.

        Returns:
            (archive_size_bytes, staged_size_bytes)
        """
        return self.inspector_service.calculate_mod_sizes(
            game_name, mod_uid, title, files, active_status
        )

    def set_local_mods_provider(self, fn: Callable[..., list[dict[str, Any]]]) -> None:
        """Set or update the callable provider for local mods list."""
        self._get_local_mods_fn = fn

    def _get_local_mods(self, game_name: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Retrieve local mods from parent manager facade or custom provider."""
        from dunamodmanager.core.services.local_mods_resolver import resolve_local_mods

        return resolve_local_mods(
            self._manager,
            self._get_local_mods_fn,
            game_name,
            prefer_provider=False,
            required_owner="ModService",
            **kwargs,
        )

    def _batch_deferred_snapshot_tables(
        self, game_domain: str, *, skip_db: bool
    ) -> tuple[str, ...] | None:
        """Defer upfront DB snapshots for batch workers whose status writes are batched."""
        if skip_db and is_batch_deployment_worker(game_domain, manager=self._manager, db=self.db):
            return ()
        return None

    def snapshot_lifecycle_tables(
        self, game_domain: str, mod_uid: str, tables: Sequence[str]
    ) -> None:
        """Ensure specific tables are captured in the active lifecycle transaction before writes."""
        if not tables:
            return
        active = _active_lifecycle_snapshots.get()
        if not active:
            return
        snapshot = active.get((game_domain, str(mod_uid)))
        if snapshot is not None:
            snapshot.ensure_tables(tables)

    @contextmanager
    def lifecycle_transaction(
        self,
        game_domain: str,
        mod_uid: str,
        *,
        snapshot_tables: Sequence[str] | None = None,
    ) -> Iterator[None]:
        """Keep mod records and filesystem recovery under one deployment owner.

        Persists a durable lifecycle journal before destructive mutations so
        interrupted operations recover idempotently under the game lock.
        Committed operations whose late backup cleanup fails remain committed
        in SQLite and leave cleanup-pending journal state for retry.
        """
        tables = _LIFECYCLE_SNAPSHOT_TABLES if snapshot_tables is None else tuple(snapshot_tables)
        key = (game_domain, str(mod_uid))
        with hold_deployment_lock(game_domain, manager=self._manager, db=self.db):
            active = _active_lifecycle_snapshots.get()
            existing = active.get(key) if active is not None else None
            if existing is not None:
                existing.ensure_tables(tables)
                with deployment_transaction():
                    yield
                return

            has_outer_deployment_tx = _deployment_transaction.get() is not None
            in_batch_worker = is_batch_deployment_worker(
                game_domain, manager=self._manager, db=self.db
            )
            if not has_outer_deployment_tx and not in_batch_worker:
                recover_interrupted_lifecycle_journals(game_domain, db=self.db)
            snapshot = _LifecycleSnapshot(self.db, game_domain, str(mod_uid))
            snapshot.ensure_tables(tables)
            durable_journal = (
                DurableLifecycleJournal.create(
                    game_domain,
                    str(mod_uid),
                    "lifecycle",
                    db_path=self.db.db_path,
                    db_rows=snapshot.to_json_rows(),
                )
                if not has_outer_deployment_tx
                else None
            )
            snapshot.durable_journal = durable_journal
            updated_active = {**(active or {}), key: snapshot}
            snap_token = _active_lifecycle_snapshots.set(updated_active)

            pending = _pending_status_events.get()
            event_token = None
            if pending is None:
                pending = []
                event_token = _pending_status_events.set(pending)
            succeeded = False
            cleanup_pending = False
            pending_error: DeploymentCleanupPendingError | None = None
            try:
                with deployment_transaction(durable_journal=durable_journal):
                    yield
                succeeded = True
            except DeploymentCleanupPendingError as err:
                cleanup_pending = True
                pending_error = err
            finally:
                try:
                    if not succeeded and not cleanup_pending:
                        snapshot.restore()
                        self.db.mods.local_files.invalidate_game_cache(game_domain)
                        conflict_service = getattr(self._manager, "conflict_service", None)
                        if conflict_service:
                            conflict_service.clear_cache(clear_manifests=True)
                finally:
                    _active_lifecycle_snapshots.reset(snap_token)
                    if event_token is not None:
                        _pending_status_events.reset(event_token)
            if event_token is not None and (succeeded or cleanup_pending):
                for event in pending:
                    event_bus.publish(event)
            if pending_error is not None:
                raise pending_error

    _lifecycle_transaction = lifecycle_transaction

    @staticmethod
    def _publish_status_change(event: ModStatusChanged) -> None:
        pending = _pending_status_events.get()
        if pending is None:
            event_bus.publish(event)
        else:
            pending.append(event)

    def save_tool(self, tool: Tool) -> None:
        """Persist a validated registration and reconcile its active package atomically."""
        from dunamodmanager.core.models.enums import ToolRunnerType
        from dunamodmanager.core.plugins.models import validate_manifest_rel_path

        try:
            runner_type = (
                tool.runner_type
                if isinstance(tool.runner_type, ToolRunnerType)
                else ToolRunnerType(tool.runner_type)
            )
        except ValueError as err:
            raise ValueError(f"Invalid tool runner_type: {tool.runner_type!r}") from err
        tool.runner_type = runner_type
        if not tool.executable_path or not tool.executable_path.strip():
            raise ValueError("Tool executable_path must be a non-empty path")
        if tool.mod_uid is not None:
            validate_manifest_rel_path(tool.executable_path, "executable_path")
        elif ".." in Path(tool.executable_path.replace("\\", "/")).parts:
            raise ValueError(
                f"Tool executable_path cannot traverse parent directories: {tool.executable_path}"
            )
        if tool.working_dir and tool.working_dir != "game_dir":
            if ".." in Path(tool.working_dir.replace("\\", "/")).parts:
                raise ValueError(
                    f"Tool working_dir cannot traverse parent directories: {tool.working_dir}"
                )

        with hold_deployment_lock(tool.game_id, manager=self._manager, db=self.db):
            previous = self.db.tools.get_tool(tool.game_id, tool.tool_id)
            if previous and previous.mod_uid != tool.mod_uid:
                raise ValueError("A tool registration cannot change its source package")
            if tool.mod_uid is None:
                self.db.tools.save_tool(tool)
                return
            with self.lifecycle_transaction(tool.game_id, tool.mod_uid):
                self.db.tools.save_tool(tool)
                self._reconcile_tool_package(tool.game_id, tool.mod_uid)

    def delete_tool(self, game_domain: str, tool_id: str) -> bool:
        """Remove a registration while preserving the active package's deployment."""
        with hold_deployment_lock(game_domain, manager=self._manager, db=self.db):
            tool = self.db.tools.get_tool(game_domain, tool_id)
            if tool is None or tool.mod_uid is None:
                return self.db.tools.delete_tool(game_domain, tool_id)
            with self.lifecycle_transaction(game_domain, tool.mod_uid):
                deleted = self.db.tools.delete_tool(game_domain, tool_id)
                self._reconcile_tool_package(game_domain, tool.mod_uid)
                return deleted

    def _reconcile_tool_package(self, game_domain: str, mod_uid: str) -> None:
        with self.db.get_connection() as conn:
            packages = conn.execute(
                "SELECT file_name, status FROM local_files WHERE game_id = ? AND mod_uid = ?",
                (game_domain, mod_uid),
            ).fetchall()
            options = conn.execute(
                "SELECT title, active_file_name FROM mod_user_options "
                "WHERE game_id = ? AND mod_uid = ?",
                (game_domain, mod_uid),
            ).fetchall()
        tools = self.db.tools.get_tools_for_mod(game_domain, mod_uid)
        isolated = bool(tools) and all(
            t.deployment_strategy == ToolDeploymentStrategy.ISOLATED for t in tools
        )
        metadata = self.db.get_mod_metadata(game_domain, mod_uid)
        default_title = str(metadata["name"]) if metadata and metadata["name"] else ""
        for package in packages:
            file_name, status = package["file_name"], package["status"]
            title = next(
                (row["title"] for row in options if row["active_file_name"] == file_name),
                default_title,
            )
            mod_dir = get_mod_staging_dir(game_domain, mod_uid, title, file_name=file_name)
            if get_staged_file_name(game_domain, mod_uid, title, staging_dir=mod_dir) != file_name:
                continue
            if status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL) or isolated:
                self.enable_mod(game_domain, mod_uid, title, file_name)

    def _discover_candidate_tools(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        staging_dir: Path | None = None,
    ) -> list[Tool]:
        """Discover candidate tools, forwarding staging_dir when supported by manager."""
        if not self._manager or not hasattr(self._manager, "discover_candidate_tools_for_mod"):
            return []
        fn = self._manager.discover_candidate_tools_for_mod
        if staging_dir is not None:
            try:
                params = inspect.signature(fn).parameters
                accepts_staging_dir = "staging_dir" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
            except TypeError, ValueError:
                accepts_staging_dir = False
            if accepts_staging_dir:
                return list(fn(game_name, mod_uid, title, staging_dir=staging_dir))
        return list(fn(game_name, mod_uid, title))

    def resolve_and_apply_staging_recipe(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_dir: Path,
        profile_id: str | None = None,
        _discovered_candidates: list[list[Tool]] | None = None,
    ) -> StagingRecipe | None:
        """Resolve and apply active staging recipe (user or declarative transform)."""
        if not self._manager:
            return None

        game_domain = get_game_domain(game_name)
        active_profile_id = ""
        if profile_id is not None:
            active_profile_id = profile_id
        elif self.db and hasattr(self.db, "profiles"):
            try:
                prof = self.db.profiles.get_active_profile(game_domain)
                if prof is not None:
                    if isinstance(prof, dict):
                        active_profile_id = str(prof.get("profile_id") or prof.get("id") or "")
                    else:
                        try:
                            active_profile_id = str(prof["profile_id"])
                        except IndexError, KeyError:
                            active_profile_id = str(prof["id"])
            except Exception as e:
                logger.debug(
                    "Active profile lookup failed, falling back to global recipe: %s",
                    e,
                )

        try:
            recipe: StagingRecipe | None = None
            if hasattr(self._manager, "resolve_staging_recipe"):
                recipe = self._manager.resolve_staging_recipe(
                    game_name,
                    str(mod_uid),
                    profile_id=active_profile_id,
                    title=title,
                    file_name=file_name,
                )

            # Check if user explicitly opted out of auto-transforms
            if recipe and recipe.is_auto_transform_disabled:
                logger.debug(
                    "Auto-transforms disabled for mod %s (%s); keeping raw layout",
                    mod_uid,
                    title,
                )
                return recipe

            # Check candidate tool immunity only when auto-transform evaluation may run
            is_candidate_tool = False
            checked_candidates = False
            discovered: list[Tool] = []
            if (recipe is None or recipe.is_auto_transformed) and hasattr(
                self._manager, "discover_candidate_tools_for_mod"
            ):
                try:
                    discovered = self._discover_candidate_tools(
                        game_name, mod_uid, title, staging_dir=staging_dir
                    )
                    checked_candidates = True
                    is_candidate_tool = any(
                        tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                        for tool in discovered
                    )
                except Exception as e:
                    logger.debug("Failed checking candidate tools for mod %s: %s", mod_uid, e)

            plugin = plugin_registry.get_plugin(game_name)
            transform_service = getattr(self._manager, "archive_transform_service", None)

            # Version update or unrecognized items re-evaluation for auto-transformed recipes
            if recipe and recipe.is_auto_transformed and not is_candidate_tool:
                needs_reeval = False
                is_version_change = bool(
                    file_name
                    and recipe.source_archive_name
                    and recipe.source_archive_name != file_name
                )
                if is_version_change:
                    needs_reeval = True
                elif recipe.folder_mappings:
                    wrapper = recipe.root_subfolder or ""
                    base_eval = staging_dir / wrapper if wrapper else staging_dir
                    if not any(
                        (base_eval / src_path).exists() for src_path in recipe.folder_mappings
                    ):
                        needs_reeval = True

                if not needs_reeval and plugin and staging_dir.exists():
                    issues = plugin.check_mod_issues(staging_dir)
                    custom_allowed = set(plugin.allowed_custom_folders)
                    unrec = [
                        item
                        for item in issues.get("unrecognized_items", [])
                        if item not in custom_allowed
                    ]
                    if unrec:
                        needs_reeval = True

                if needs_reeval and transform_service and plugin:
                    logger.info(
                        "Re-evaluating archive transforms for mod %s (version_change=%s, file=%s)",
                        mod_uid,
                        is_version_change,
                        file_name,
                    )
                    new_recipe = transform_service.evaluate_transforms(
                        staging_dir,
                        plugin,
                        str(mod_uid),
                        title,
                        file_name=file_name,
                    )
                    if new_recipe:
                        if recipe.folder_mappings and new_recipe.folder_mappings:
                            new_recipe.folder_mappings = {
                                **recipe.folder_mappings,
                                **new_recipe.folder_mappings,
                            }
                        if hasattr(self._manager, "save_staging_recipe"):
                            self.snapshot_lifecycle_tables(
                                game_domain, mod_uid, ("mod_staging_recipes",)
                            )
                            self._manager.save_staging_recipe(new_recipe)
                        recipe = new_recipe
                    elif is_version_change:
                        logger.info(
                            "New version of mod %s is already canonical; pruning auto-recipe",
                            mod_uid,
                        )
                        if hasattr(self._manager, "delete_staging_recipe"):
                            self.snapshot_lifecycle_tables(
                                game_domain, mod_uid, ("mod_staging_recipes",)
                            )
                            self._manager.delete_staging_recipe(
                                game_name,
                                str(mod_uid),
                                profile_id=recipe.profile_id,
                                variant_key=recipe.variant_key,
                            )
                        recipe = None

            # First-time auto-transform evaluation if no recipe exists and not candidate tool
            elif recipe is None and not is_candidate_tool and transform_service and plugin:
                new_recipe = transform_service.evaluate_transforms(
                    staging_dir,
                    plugin,
                    str(mod_uid),
                    title,
                    file_name=file_name,
                )
                if new_recipe:
                    if hasattr(self._manager, "save_staging_recipe"):
                        self.snapshot_lifecycle_tables(
                            game_domain, mod_uid, ("mod_staging_recipes",)
                        )
                        self._manager.save_staging_recipe(new_recipe)
                    recipe = new_recipe

            # Apply effective staging recipe if one exists
            recipe_applied = False
            if recipe and recipe.recipe_type in (
                RecipeType.FILE_FILTER,
                RecipeType.HYBRID,
                RecipeType.FOMOD,
                RecipeType.FOLDER_MAP,
            ):
                if hasattr(self._manager, "apply_recipe_to_staging"):
                    tools = [
                        tool
                        for tool in self.db.tools.get_tools_for_mod(game_domain, mod_uid)
                        if tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY
                    ]
                    remapped_tools: list[Tool] = []
                    if tools:
                        plan = build_transformation_plan(
                            [
                                path.relative_to(staging_dir).as_posix()
                                for path in staging_dir.rglob("*")
                                if path.is_file()
                            ],
                            recipe,
                            staging_dir=staging_dir,
                        )
                        for tool in tools:
                            destination = plan.source_to_dest.get(tool.executable_path)
                            if (
                                destination
                                and destination != tool.executable_path
                                and destination in plan.resulting_files
                            ):
                                remapped_tools.append(replace(tool, executable_path=destination))
                    self._manager.apply_recipe_to_staging(staging_dir, recipe)
                    if remapped_tools:
                        self.snapshot_lifecycle_tables(game_domain, mod_uid, ("registered_tools",))
                        for tool in remapped_tools:
                            self.db.tools.save_tool(tool)
                    recipe_applied = True

            if _discovered_candidates is not None and checked_candidates and not recipe_applied:
                _discovered_candidates.append(discovered)

            return recipe
        except Exception as e:
            logger.error(
                "Failed resolving or applying staging recipe for mod %s: %s",
                mod_uid,
                e,
                exc_info=True,
            )
            raise

    def _has_local_file_record(self, game_domain: str, file_name: str | None) -> bool:
        """Return whether file_name currently has a local_files row in the database."""
        if not file_name:
            return False
        if not self.db or not hasattr(self.db, "get_existing_local_files"):
            return True
        existing = self.db.get_existing_local_files(game_domain, [file_name])
        if isinstance(existing, set):
            return file_name in existing
        return True

    def _update_local_file_status(
        self,
        game_domain: str,
        file_name: str,
        status: str | ModStatus,
        *,
        sync_profile_states: bool = True,
    ) -> None:
        if sync_profile_states:
            self.db.update_local_file_status(game_domain, file_name, status)
        else:
            self.db.update_local_file_status(
                game_domain, file_name, status, sync_profile_states=False
            )

    def stage_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        skip_db: bool = False,
        profile_id: str | None = None,
        staging_index: StagingIndex | None = None,
        sync_profile_states: bool = True,
    ) -> list[str]:
        game_domain = get_game_domain(game_name)
        with self.lifecycle_transaction(
            game_domain,
            mod_uid,
            snapshot_tables=self._batch_deferred_snapshot_tables(game_domain, skip_db=skip_db),
        ):
            return self._stage_mod_locked(
                game_name,
                mod_uid,
                title,
                file_name,
                skip_db=skip_db,
                profile_id=profile_id,
                staging_index=staging_index,
                sync_profile_states=sync_profile_states,
            )

    def _stage_mod_locked(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        skip_db: bool = False,
        profile_id: str | None = None,
        staging_index: StagingIndex | None = None,
        sync_profile_states: bool = True,
    ) -> list[str]:
        """
        Stages a mod archive. If another version was previously active/staged,
        it is safely disabled and unstaged first.
        Returns a list of filenames of previous versions that were replaced.
        """
        game_domain = get_game_domain(game_name)
        self._validate_archive_owner(game_domain, mod_uid, file_name or "")
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        replaced: list[str] = []

        staged_file = get_staged_file_name(
            game_domain, mod_uid, title, staging_index=staging_index, file_name=file_name
        )
        if staged_file and staged_file != file_name:
            staged_status = self.db.get_local_file_status(game_domain, staged_file)
            mod_dir = get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=staged_file
            )
            if (
                staged_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                or (mod_dir / ".dmm_manifest.json").exists()
            ) and deployment_root:
                staging_disable_mod(
                    mod_dir,
                    deployment_root,
                    plugin=plugin,
                    conflict_service=getattr(self._manager, "conflict_service", None),
                    game_id=game_domain,
                    staging_index=staging_index,
                )
            if not skip_db:
                if self._has_local_file_record(game_domain, staged_file):
                    self.snapshot_lifecycle_tables(
                        game_domain, mod_uid, ("local_files", "mod_profile_states")
                    )
                    self._update_local_file_status(
                        game_domain,
                        staged_file,
                        ModStatus.DOWNLOADED,
                        sync_profile_states=sync_profile_states,
                    )
                else:
                    logger.debug(
                        "Skipping DB status update for untracked replaced staged file %s",
                        staged_file,
                    )
            replaced.append(staged_file)
        elif not staged_file or staged_file == file_name:
            existing_mod_dir = get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
            )
            same_status = self._get_local_file_status_safe(game_domain, file_name)
            same_has_manifest = existing_mod_dir.exists() and os.path.lexists(
                existing_mod_dir / ".dmm_manifest.json"
            )
            if same_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL) or same_has_manifest:
                if not deployment_root or not deployment_root.is_dir():
                    raise _UnavailableRootError(
                        f"Deployment root is unavailable for active mod '{title}': "
                        f"{deployment_root}"
                    )
                if existing_mod_dir.exists():
                    staging_disable_mod(
                        existing_mod_dir,
                        deployment_root,
                        plugin=plugin,
                        conflict_service=getattr(self._manager, "conflict_service", None),
                        game_id=game_domain,
                        profile_id=profile_id,
                        staging_index=staging_index,
                    )

        user_opts = self.db.get_mod_user_options(game_domain, mod_uid=mod_uid)
        opt_key = f"{mod_uid}_{title}"
        prev_active = user_opts.get(opt_key, {}).get("active_file_name")
        if prev_active and prev_active != file_name and prev_active not in replaced:
            prev_dir = get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=prev_active
            )
            if prev_dir.exists() and deployment_root:
                prev_status = self.db.get_local_file_status(game_domain, prev_active)
                if (
                    prev_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    or (prev_dir / ".dmm_manifest.json").exists()
                ):
                    staging_disable_mod(
                        prev_dir,
                        deployment_root,
                        plugin=plugin,
                        conflict_service=getattr(self._manager, "conflict_service", None),
                        game_id=game_domain,
                        staging_index=staging_index,
                    )
                target_staging = get_mod_staging_dir(
                    game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
                )
                if prev_dir != target_staging:
                    staging_unstage_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name=prev_active,
                        staging_dir=prev_dir,
                        staging_index=staging_index,
                    )
            if not skip_db and self._has_local_file_record(game_domain, prev_active):
                self._update_local_file_status(
                    game_domain,
                    prev_active,
                    ModStatus.DOWNLOADED,
                    sync_profile_states=sync_profile_states,
                )
            replaced.append(prev_active)

        archive_path = self.config.get_game_download_dir(game_domain) / file_name
        logger.debug("Staging mod: %s (%s) - %s", title, mod_uid, file_name)
        extracted_dir = (
            extract_mod_to_staging(
                archive_path, game_name, mod_uid, title, staging_index=staging_index
            )
            if staging_index is not None
            else extract_mod_to_staging(archive_path, game_name, mod_uid, title)
        )
        staging_dir = (
            extracted_dir
            if isinstance(extracted_dir, Path)
            else get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
            )
        )

        # Apply active staging recipe if one exists (e.g. body refits, exclusions, or FOMOD)
        discovered_holder: list[list[Tool]] = []
        try:
            self.resolve_and_apply_staging_recipe(
                game_name,
                mod_uid,
                title,
                file_name,
                staging_dir,
                profile_id=profile_id,
                _discovered_candidates=discovered_holder,
            )
        except Exception as recipe_err:
            logger.error(
                "Staging recipe application failed for %s (%s); unstaging to fail closed: %s",
                title,
                mod_uid,
                recipe_err,
            )
            safe_rmtree(staging_dir, ignore_errors=True)
            if staging_index is not None and hasattr(staging_index, "unregister"):
                staging_index.unregister(staging_dir)
            raise
        # Discovery can add registrations, but must never reset saved user settings.
        if self._manager and hasattr(self._manager, "discover_candidate_tools_for_mod"):
            candidates = (
                discovered_holder[0]
                if discovered_holder
                else self._discover_candidate_tools(
                    game_name, mod_uid, title, staging_dir=staging_dir
                )
            )
            for candidate in candidates:
                if candidate.auto_register and not self.db.tools.get_tool(
                    game_domain, candidate.tool_id
                ):
                    self.snapshot_lifecycle_tables(game_domain, mod_uid, ("registered_tools",))
                    self.db.tools.save_tool(candidate)
        registered_tools = self.db.tools.get_tools_for_mod(game_domain, mod_uid)
        isolated = bool(registered_tools) and all(
            tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED for tool in registered_tools
        )
        target_status = ModStatus.DISABLED
        if isolated:
            for tool in registered_tools:
                ToolRunnerService().resolve_executable_path(tool, deployment_root, staging_dir)
            if deployment_root:
                staging_enable_mod(
                    staging_dir,
                    deployment_root,
                    plugin=plugin,
                    is_isolated_tool=True,
                    conflict_service=getattr(self._manager, "conflict_service", None),
                    game_id=game_domain,
                    profile_id=profile_id,
                )
                target_status = ModStatus.ACTIVE_TOOL
        if not skip_db:
            self._update_local_file_status(
                game_domain, file_name, target_status, sync_profile_states=sync_profile_states
            )
        return replaced

    def _recover_interrupted_relinks_if_needed(self, game_name: str) -> None:
        """Replay any interrupted relink journals on top-level single-mod deployment mutations."""
        if is_batch_deployment_worker(
            game_name, manager=self._manager, db=self.db
        ) or not isinstance(self.db, DatabaseManager):
            return
        if (
            self._manager
            and hasattr(self._manager, "deploy_order_service")
            and "recover_game_interrupted_relinks" in dir(type(self._manager.deploy_order_service))
        ):
            self._manager.deploy_order_service.recover_game_interrupted_relinks(game_name)
            return
        from dunamodmanager.core.services.deploy_order_service import DeployOrderService

        DeployOrderService(self.db, self._manager).recover_game_interrupted_relinks(game_name)

    def _flag_needs_repair(
        self,
        game_domain: str,
        mod_uid: str,
        file_name: str,
        *,
        skip_db: bool,
        sync_profile_states: bool,
        emit_status_event: bool = True,
    ) -> None:
        if skip_db or not file_name or not self._has_local_file_record(game_domain, file_name):
            return
        self._update_local_file_status(
            game_domain,
            file_name,
            ModStatus.NEEDS_REPAIR,
            sync_profile_states=sync_profile_states,
        )
        if emit_status_event:
            self._publish_status_change(
                ModStatusChanged(
                    game_id=game_domain,
                    mod_uid=mod_uid,
                    old_status=None,
                    new_status=ModStatus.NEEDS_REPAIR,
                )
            )

    def _get_local_file_status_safe(self, game_domain: str, file_name: str) -> str | None:
        if not file_name or not self.db:
            return None
        try:
            return self.db.get_local_file_status(game_domain, file_name)
        except Exception as err:
            logger.debug("Local file status check failed for %s: %s", file_name, err)
            return None

    def unstage_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        skip_db: bool = False,
        staging_index: StagingIndex | None = None,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        is_disabled: bool | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        """
        Unstages a mod. If the mod is enabled (has symlinks in deployment
        root), it is safely disabled first, then the staging dir is removed.
        """
        game_domain = get_game_domain(game_name)
        mod_dir: Path | None = None
        repair_file_name: str | None = None
        try:
            with self.lifecycle_transaction(
                game_domain,
                mod_uid,
                snapshot_tables=self._batch_deferred_snapshot_tables(game_domain, skip_db=skip_db),
            ):
                self._validate_archive_owner(game_domain, mod_uid, file_name or "")
                plugin = plugin_registry.get_plugin(game_name)
                deployment_root = plugin.deployment_root

                self._recover_interrupted_relinks_if_needed(game_name)

                mod_dir = get_mod_staging_dir(
                    game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
                )
                status = self._get_local_file_status_safe(game_domain, file_name)
                has_manifest = mod_dir.exists() and os.path.lexists(mod_dir / ".dmm_manifest.json")
                is_active = has_manifest or (is_disabled is not True and status in _ACTIVE_STATUSES)
                deployment_root_available = bool(deployment_root and deployment_root.is_dir())

                if is_active and not deployment_root_available:
                    repair_file_name = file_name
                    raise _UnavailableRootError(
                        f"Deployment root is unavailable for active mod '{title}': "
                        f"{deployment_root}"
                    )

                if not mod_dir.exists() and is_disabled is not True and status in _ACTIVE_STATUSES:
                    repair_file_name = file_name
                    raise _UnavailableRootError(
                        f"Staging directory is unavailable for active mod '{title}': {mod_dir}"
                    )

                if mod_dir.exists() and deployment_root and deployment_root_available:
                    # Fast-path: determine if the mod is actually deployed / enabled.
                    # If already disabled/downloaded, skip staging_disable_mod to eliminate
                    # redundant unlinking, fallback scans, and conflict cache thrashing.
                    needs_disable = True
                    if is_disabled is True and not has_manifest:
                        needs_disable = False
                    elif not has_manifest and status in _INACTIVE_STATUSES:
                        needs_disable = False

                    if needs_disable:
                        resolved_profile_id = profile_id or "default"
                        if not profile_id and self.db and hasattr(self.db, "profiles"):
                            try:
                                prof = self.db.profiles.get_active_profile(game_domain)
                                if prof is not None:
                                    if isinstance(prof, dict):
                                        resolved_profile_id = str(
                                            prof.get("profile_id") or prof.get("id") or "default"
                                        )
                                    else:
                                        try:
                                            resolved_profile_id = str(prof["profile_id"])
                                        except IndexError, KeyError:
                                            resolved_profile_id = str(prof["id"])
                            except Exception as e:
                                logger.debug(
                                    "Active profile lookup failed, falling back to default "
                                    "profile: %s",
                                    e,
                                )
                        staging_disable_mod(
                            mod_dir,
                            deployment_root,
                            plugin=plugin,
                            conflict_service=getattr(self._manager, "conflict_service", None),
                            game_id=game_domain,
                            profile_id=resolved_profile_id,
                            clear_conflict_cache=clear_conflict_cache,
                            staging_index=staging_index,
                        )

                logger.debug("Unstaging mod: %s (%s) - %s", title, mod_uid, file_name)
                if staging_index is not None:
                    staging_unstage_mod(
                        game_name,
                        mod_uid,
                        title,
                        file_name=file_name,
                        staging_dir=mod_dir,
                        staging_index=staging_index,
                    )
                else:
                    staging_unstage_mod(
                        game_name, mod_uid, title, file_name=file_name, staging_dir=mod_dir
                    )
                if not skip_db and self._has_local_file_record(game_domain, file_name):
                    self._update_local_file_status(
                        game_domain,
                        file_name,
                        ModStatus.DOWNLOADED,
                        sync_profile_states=sync_profile_states,
                    )
        except _UnavailableRootError, DeploymentOwnershipError:
            self._flag_needs_repair(
                game_domain,
                mod_uid,
                repair_file_name or file_name,
                skip_db=skip_db,
                sync_profile_states=sync_profile_states,
            )
            raise

        if not clear_conflict_cache and mod_dir is not None:
            conflict_service = getattr(self._manager, "conflict_service", None)
            if conflict_service is not None and hasattr(
                conflict_service, "retire_staging_provider"
            ):
                conflict_service.retire_staging_provider(game_domain, mod_dir)

    def enable_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_index: StagingIndex | None = None,
        skip_db: bool = False,
        tools_map: dict[str, list[Any]] | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        verified_dirs: set[Path] | None = None,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        emit_status_event: bool = True,
        sync_profile_states: bool = True,
        bethesda_state: BethesdaLoadOrderState | None = None,
    ) -> list[str]:
        """
        Enables a mod, performing all prerequisite intermediate steps:
        1. If another version was staged/enabled, disables/unstages it.
        2. If this version is not staged, extracts it to staging first.
        3. Creates symlinks in deployment root.
        4. Updates status to 'Enabled'.
        Returns a list of filenames of previous versions that were replaced.
        """
        game_domain = get_game_domain(game_name)
        with self.lifecycle_transaction(
            game_domain,
            mod_uid,
            snapshot_tables=self._batch_deferred_snapshot_tables(game_domain, skip_db=skip_db),
        ):
            return self._enable_mod_locked(
                game_name,
                mod_uid,
                title,
                file_name,
                game_domain=game_domain,
                staging_index=staging_index,
                skip_db=skip_db,
                tools_map=tools_map,
                deploy_order_map=deploy_order_map,
                verified_dirs=verified_dirs,
                profile_id=profile_id,
                clear_conflict_cache=clear_conflict_cache,
                emit_status_event=emit_status_event,
                sync_profile_states=sync_profile_states,
                bethesda_state=bethesda_state,
            )

    def _enable_mod_locked(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        *,
        game_domain: str,
        staging_index: StagingIndex | None = None,
        skip_db: bool = False,
        tools_map: dict[str, list[Any]] | None = None,
        deploy_order_map: dict[str, Any] | None = None,
        verified_dirs: set[Path] | None = None,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        emit_status_event: bool = True,
        sync_profile_states: bool = True,
        bethesda_state: BethesdaLoadOrderState | None = None,
    ) -> list[str]:
        self._validate_archive_owner(game_domain, mod_uid, file_name or "")
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        if not deployment_root:
            raise ValueError(f"No deployment root configured for {game_name}")

        self._recover_interrupted_relinks_if_needed(game_name)

        is_bethesda = plugin.deploy_order.enabled and plugin.deploy_order.is_bethesda_strategy
        in_batch = is_batch_deployment_worker(game_domain, manager=self._manager, db=self.db)
        if is_bethesda and not in_batch and bethesda_state is None:
            from dunamodmanager.core.services.bethesda.deployment import prepare_plugin_deployment

            bethesda_state = prepare_plugin_deployment(
                plugin,
                [(mod_uid, title, file_name)],
                self.db,
                self._manager,
                profile_id,
                staging_index,
            )

        replaced: list[str] = []
        staged_file = get_staged_file_name(
            game_domain, mod_uid, title, staging_index=staging_index, file_name=file_name
        )
        mod_dir = get_mod_staging_dir(
            game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
        )

        if not file_name and staged_file:
            file_name = staged_file

        if staged_file and file_name and staged_file != file_name:
            staged_status = self.db.get_local_file_status(game_domain, staged_file)
            if (
                staged_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                or (mod_dir / ".dmm_manifest.json").exists()
            ) and deployment_root:
                staging_disable_mod(
                    mod_dir,
                    deployment_root,
                    plugin=plugin,
                    conflict_service=getattr(self._manager, "conflict_service", None),
                    game_id=game_domain,
                    profile_id=profile_id,
                    clear_conflict_cache=clear_conflict_cache,
                    staging_index=staging_index,
                )
            if not skip_db and self._has_local_file_record(game_domain, staged_file):
                self._update_local_file_status(
                    game_domain,
                    staged_file,
                    ModStatus.DOWNLOADED,
                    sync_profile_states=sync_profile_states,
                )
            replaced.append(staged_file)
            staged_file = None

        user_opts = self.db.get_mod_user_options(game_domain, mod_uid=mod_uid)
        opt_key = f"{mod_uid}_{title}"
        prev_active = user_opts.get(opt_key, {}).get("active_file_name")
        if prev_active and prev_active != file_name and prev_active not in replaced:
            prev_dir = get_mod_staging_dir(
                game_name, mod_uid, title, staging_index=staging_index, file_name=prev_active
            )
            if prev_dir.exists() and deployment_root:
                prev_status = self.db.get_local_file_status(game_domain, prev_active)
                if (
                    prev_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    or (prev_dir / ".dmm_manifest.json").exists()
                ):
                    staging_disable_mod(
                        prev_dir,
                        deployment_root,
                        plugin=plugin,
                        conflict_service=getattr(self._manager, "conflict_service", None),
                        game_id=game_domain,
                        profile_id=profile_id,
                        clear_conflict_cache=clear_conflict_cache,
                        staging_index=staging_index,
                    )
                if prev_dir != mod_dir:
                    if staging_index is not None:
                        staging_unstage_mod(
                            game_name,
                            mod_uid,
                            title,
                            file_name=prev_active,
                            staging_dir=prev_dir,
                            staging_index=staging_index,
                        )
                    else:
                        staging_unstage_mod(
                            game_name, mod_uid, title, file_name=prev_active, staging_dir=prev_dir
                        )
            if not skip_db and self._has_local_file_record(game_domain, prev_active):
                self._update_local_file_status(
                    game_domain,
                    prev_active,
                    ModStatus.DOWNLOADED,
                    sync_profile_states=sync_profile_states,
                )
            replaced.append(prev_active)

        if not mod_dir.exists() or (file_name and staged_file != file_name):
            if file_name:
                archive_path = self.config.get_game_download_dir(game_domain) / file_name
                if archive_path.exists():
                    logger.info("Extracting before enabling: %s (%s)", title, file_name)
                    extracted_dir = (
                        extract_mod_to_staging(
                            archive_path, game_name, mod_uid, title, staging_index=staging_index
                        )
                        if staging_index is not None
                        else extract_mod_to_staging(archive_path, game_name, mod_uid, title)
                    )
                    if not skip_db:
                        self._update_local_file_status(
                            game_domain,
                            file_name,
                            ModStatus.DISABLED,
                            sync_profile_states=sync_profile_states,
                        )

                    # Auto-apply staging recipe if one exists (e.g. FOMOD, file exclusions)
                    staging_dir = (
                        extracted_dir
                        if isinstance(extracted_dir, Path)
                        else get_mod_staging_dir(
                            game_name,
                            mod_uid,
                            title,
                            staging_index=staging_index,
                            file_name=file_name,
                        )
                    )
                    mod_dir = staging_dir
                    try:
                        self.resolve_and_apply_staging_recipe(
                            game_name,
                            mod_uid,
                            title,
                            file_name,
                            staging_dir,
                            profile_id=profile_id,
                        )
                    except Exception as recipe_err:
                        logger.error(
                            "Staging recipe application failed during extraction for %s (%s);"
                            " failing closed: %s",
                            title,
                            mod_uid,
                            recipe_err,
                        )
                        safe_rmtree(staging_dir, ignore_errors=True)
                        if staging_index is not None and hasattr(staging_index, "unregister"):
                            staging_index.unregister(staging_dir)
                        raise
                else:
                    raise FileNotFoundError(f"Archive not found for extraction: {archive_path}")
            elif not mod_dir.exists():
                raise FileNotFoundError(f"No staged package or archive for {title} ({mod_uid})")

        # Check if mod is registered as a tool
        registered_tools = []
        if tools_map is not None:
            registered_tools = tools_map.get(str(mod_uid), [])
        else:
            registered_tools = self.db.tools.get_tools_for_mod(game_domain, mod_uid)

        is_isolated_tool = bool(registered_tools) and all(
            t.deployment_strategy == ToolDeploymentStrategy.ISOLATED for t in registered_tools
        )
        is_tool = bool(registered_tools)

        prof_id = profile_id
        if not prof_id:
            try:
                active_prof = self.db.profiles.get_active_profile(game_domain)
                if active_prof is not None:
                    if isinstance(active_prof, dict):
                        prof_id = str(
                            active_prof.get("profile_id") or active_prof.get("id") or "default"
                        )
                    else:
                        try:
                            prof_id = str(active_prof["profile_id"])
                        except IndexError, KeyError:
                            prof_id = str(active_prof["id"])
                else:
                    prof_id = "default"
            except Exception as e:
                logger.debug("Failed resolving active profile for %s: %s", mod_uid, e)
                prof_id = "default"

        order_index = None
        tier_val = DeployOrderTier.UNORDERED
        if not is_isolated_tool and plugin.deploy_order.enabled:
            if deploy_order_map is not None and str(mod_uid) in deploy_order_map:
                map_val = deploy_order_map[str(mod_uid)]
                if isinstance(map_val, tuple):
                    tier_val = str(map_val[0])
                    order_index = int(map_val[1]) if map_val[1] is not None else None
                elif isinstance(map_val, int):
                    order_index = map_val
                    if order_index < 1000:
                        tier_val = DeployOrderTier.HEAD
                    elif order_index >= 9000:
                        tier_val = DeployOrderTier.TAIL
                    else:
                        tier_val = DeployOrderTier.BODY
            else:
                try:
                    tier_info = self.db.deploy_order.get_mod_tier_info(
                        game_domain, prof_id, str(mod_uid)
                    )
                    if tier_info and tier_info.get("order_index") is not None:
                        order_index = int(tier_info["order_index"])
                        tier_val = str(tier_info.get("tier") or DeployOrderTier.BODY)
                        if deploy_order_map is not None:
                            deploy_order_map[str(mod_uid)] = (tier_val, order_index)
                    else:
                        tier_val = DeployOrderTier.UNORDERED
                        if not plugin.deploy_order.uses_prefix_rename:
                            has_orderable = any(
                                plugin.deploy_order.is_orderable_path(p.relative_to(mod_dir))
                                for p in mod_dir.rglob("*")
                                if p.is_file() and not p.name.startswith(".dmm_")
                            )
                            if has_orderable:
                                step = (
                                    plugin.deploy_order.step_size
                                    if plugin.deploy_order.step_size > 0
                                    else 10
                                )
                                body_rows = self.db.deploy_order.get_mods_by_tier(
                                    game_domain, prof_id, DeployOrderTier.BODY
                                )
                                next_idx = len(body_rows) + 1
                                order_index = 1000 + (next_idx * step)
                                tier_val = DeployOrderTier.BODY
                                self.snapshot_lifecycle_tables(
                                    game_domain, mod_uid, ("mod_deploy_order",)
                                )
                                self.db.deploy_order.set_mod_tier(
                                    game_domain,
                                    prof_id,
                                    str(mod_uid),
                                    tier=tier_val,
                                    tier_index=next_idx,
                                    order_index=order_index,
                                )
                                if deploy_order_map is not None:
                                    deploy_order_map[str(mod_uid)] = (tier_val, order_index)
                except Exception as e:
                    logger.debug("Deploy order lookup failed for %s: %s", mod_uid, e)

        target_status = ModStatus.ACTIVE_TOOL if is_tool else ModStatus.ENABLED
        if not is_isolated_tool:
            logger.debug("Enabling mod: %s (%s) - %s", title, mod_uid, file_name)
            conflict_svc = getattr(self._manager, "conflict_service", None)
            manifest_index_ctx = (
                conflict_svc.manifest_provider_index_scope()
                if conflict_svc is not None
                and hasattr(conflict_svc, "manifest_provider_index_scope")
                else nullcontext()
            )
            with manifest_index_ctx:
                staging_enable_mod(
                    mod_dir,
                    deployment_root,
                    plugin=plugin,
                    order_index=order_index,
                    tier=tier_val,
                    verified_dirs=verified_dirs,
                    game_id=game_domain,
                    profile_id=prof_id,
                    conflict_service=conflict_svc,
                    preserve_superseded=True,
                    clear_conflict_cache=clear_conflict_cache,
                )
            for tool in registered_tools:
                ToolRunnerService().resolve_executable_path(tool, deployment_root, mod_dir)
            if not skip_db and file_name:
                self._update_local_file_status(
                    game_domain, file_name, target_status, sync_profile_states=sync_profile_states
                )
                self.db.set_active_file(game_domain, mod_uid, title, file_name)
            if not in_batch and (not is_bethesda or bethesda_state is not None):
                options: dict[str, Any] = (
                    {"bethesda_state": bethesda_state} if bethesda_state is not None else {}
                )
                sync_deployment_load_order(
                    plugin, game_domain, self.db, self._manager, prof_id, **options
                )
        else:
            logger.debug("Activating isolated tool mod: %s (%s) - %s", title, mod_uid, file_name)
            for tool in registered_tools:
                ToolRunnerService().resolve_executable_path(tool, deployment_root, mod_dir)
            staging_enable_mod(
                mod_dir,
                deployment_root,
                plugin=plugin,
                is_isolated_tool=True,
                conflict_service=getattr(self._manager, "conflict_service", None),
                game_id=game_domain,
                profile_id=prof_id,
                clear_conflict_cache=clear_conflict_cache,
            )
            if not skip_db and file_name:
                self._update_local_file_status(
                    game_domain, file_name, target_status, sync_profile_states=sync_profile_states
                )
                self.db.set_active_file(game_domain, mod_uid, title, file_name)
        if emit_status_event:
            self._publish_status_change(
                ModStatusChanged(
                    game_id=game_domain,
                    mod_uid=mod_uid,
                    old_status=None,
                    new_status=target_status,
                )
            )
        return replaced

    def disable_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        staging_index: StagingIndex | None = None,
        skip_db: bool = False,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        tools_map: dict[str, list[Any]] | None = None,
        emit_status_event: bool = True,
        retire_provider: bool = False,
        sync_profile_states: bool = True,
    ) -> None:
        """
        Disables a mod by removing symlinks from the deployment root.
        Leaves mod files in staging and updates status to 'Disabled'.
        For isolated tools, unstages them back to 'Downloaded' (2-state lifecycle).
        """
        game_domain = get_game_domain(game_name)
        resolved_file_name = [file_name]
        try:
            with self.lifecycle_transaction(
                game_domain,
                mod_uid,
                snapshot_tables=self._batch_deferred_snapshot_tables(game_domain, skip_db=skip_db),
            ):
                disabled_dir = self._disable_mod_locked(
                    game_name,
                    mod_uid,
                    title,
                    file_name,
                    game_domain=game_domain,
                    staging_index=staging_index,
                    skip_db=skip_db,
                    profile_id=profile_id,
                    clear_conflict_cache=clear_conflict_cache,
                    tools_map=tools_map,
                    emit_status_event=emit_status_event,
                    sync_profile_states=sync_profile_states,
                    resolved_file_name_out=resolved_file_name,
                )
        except _UnavailableRootError, DeploymentOwnershipError:
            self._flag_needs_repair(
                game_domain,
                mod_uid,
                resolved_file_name[0] or file_name,
                skip_db=skip_db,
                sync_profile_states=sync_profile_states,
                emit_status_event=emit_status_event,
            )
            raise
        if retire_provider and disabled_dir is not None:
            conflict_service = getattr(self._manager, "conflict_service", None)
            if conflict_service is not None and hasattr(
                conflict_service, "retire_staging_provider"
            ):
                conflict_service.retire_staging_provider(game_domain, disabled_dir)

    def _disable_mod_locked(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        *,
        game_domain: str,
        staging_index: StagingIndex | None = None,
        skip_db: bool = False,
        profile_id: str | None = None,
        clear_conflict_cache: bool = True,
        tools_map: dict[str, list[Any]] | None = None,
        emit_status_event: bool = True,
        sync_profile_states: bool = True,
        resolved_file_name_out: list[str] | None = None,
    ) -> Path | None:
        self._validate_archive_owner(game_domain, mod_uid, file_name or "")
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        if not deployment_root:
            raise ValueError(f"No deployment root configured for {game_name}")

        self._recover_interrupted_relinks_if_needed(game_name)

        if not file_name:
            staged_file = get_staged_file_name(
                game_domain, mod_uid, title, staging_index=staging_index, file_name=file_name
            )
            if staged_file:
                file_name = staged_file
                if resolved_file_name_out is not None:
                    resolved_file_name_out[0] = file_name

        # Isolated tools keep their staging directory intact on disable/profile switch
        # so tool-created configs, presets, and archive-less copies are never destroyed.
        # Destructive removal is reserved for explicit unstage_mod.
        mod_dir = get_mod_staging_dir(
            game_name, mod_uid, title, staging_index=staging_index, file_name=file_name
        )
        status = self._get_local_file_status_safe(game_domain, file_name)
        has_manifest = mod_dir.exists() and os.path.lexists(mod_dir / ".dmm_manifest.json")

        # Repeat disable of a confirmed inactive record with no manifest is a no-op.
        if not has_manifest and status in _INACTIVE_STATUSES:
            logger.debug(
                "Skipping disable for confirmed inactive mod: %s (%s) - %s",
                title,
                mod_uid,
                file_name,
            )
            return mod_dir

        if (has_manifest or status in _ACTIVE_STATUSES) and not deployment_root.is_dir():
            raise _UnavailableRootError(
                f"Deployment root is unavailable for active mod '{title}': {deployment_root}"
            )

        logger.debug("Disabling mod: %s (%s) - %s", title, mod_uid, file_name)
        if mod_dir.exists():
            resolved_profile_id = profile_id or "default"
            if not profile_id:
                try:
                    prof = self.db.profiles.get_active_profile(game_domain)
                    if prof is not None:
                        if isinstance(prof, dict):
                            resolved_profile_id = str(
                                prof.get("profile_id") or prof.get("id") or "default"
                            )
                        else:
                            try:
                                resolved_profile_id = str(prof["profile_id"])
                            except IndexError, KeyError:
                                resolved_profile_id = str(prof["id"])
                except Exception as e:
                    logger.debug(
                        "Active profile lookup failed, falling back to default profile: %s",
                        e,
                    )
            staging_disable_mod(
                mod_dir,
                deployment_root,
                plugin=plugin,
                conflict_service=getattr(self._manager, "conflict_service", None),
                game_id=game_domain,
                profile_id=resolved_profile_id,
                clear_conflict_cache=clear_conflict_cache,
                staging_index=staging_index,
            )
            if not skip_db and file_name and self._has_local_file_record(game_domain, file_name):
                self._update_local_file_status(
                    game_domain,
                    file_name,
                    ModStatus.DISABLED,
                    sync_profile_states=sync_profile_states,
                )
            if not is_batch_deployment_worker(game_domain, manager=self._manager, db=self.db):
                sync_deployment_load_order(
                    plugin, game_domain, self.db, self._manager, resolved_profile_id
                )
        elif status in _ACTIVE_STATUSES or not mod_dir.parent.is_dir():
            raise _UnavailableRootError(
                f"Staging directory is unavailable for active mod '{title}': {mod_dir}"
            )
        elif not skip_db and file_name and self._has_local_file_record(game_domain, file_name):
            self._update_local_file_status(
                game_domain,
                file_name,
                ModStatus.DISABLED,
                sync_profile_states=sync_profile_states,
            )
        if emit_status_event:
            self._publish_status_change(
                ModStatusChanged(
                    game_id=game_domain,
                    mod_uid=mod_uid,
                    old_status=ModStatus.ENABLED,
                    new_status=ModStatus.DISABLED,
                )
            )
        return mod_dir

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
        return self.batch_service.stage_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            sync_profile_id=sync_profile_id,
            sync_profile_states=sync_profile_states,
        )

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
        return self.batch_service.unstage_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def enable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: StagingIndex | None = None,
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
        return self.batch_service.enable_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            staging_index=staging_index,
            batch_db_update=batch_db_update,
            profile_id=profile_id,
            deploy_order_map=deploy_order_map,
            sync_profile_states=sync_profile_states,
            **(
                {"confirm_bethesda_dependencies": confirm_bethesda_dependencies}
                if confirm_bethesda_dependencies is not None
                else {}
            ),
        )

    def disable_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        max_workers: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        staging_index: StagingIndex | None = None,
        batch_db_update: bool = True,
        profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> BatchResult:
        """Disable multiple mods concurrently using a thread pool.

        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        return self.batch_service.disable_mods_batch(
            game_name,
            items,
            max_workers=max_workers,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
            staging_index=staging_index,
            batch_db_update=batch_db_update,
            profile_id=profile_id,
            sync_profile_states=sync_profile_states,
        )

    def delete_mods_batch(
        self,
        game_name: str,
        items: list[Any],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> BatchResult:
        """
        Delete multiple mods safely in a coordinated batch.
        Returns a BatchResult (tuple of successful_items, failed_items).
        """
        return self.batch_service.delete_mods_batch(
            game_name,
            items,
            progress_callback=progress_callback,
            cancel_token=cancel_token,
        )

    def set_active_version(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        preserve_status: bool | None = None,
        enable_fn: Any = None,
        stage_fn: Any = None,
        unstage_fn: Any = None,
        previous_status: str | None = None,
        previous_file: str | None = None,
    ) -> dict[str, Any]:
        with self.lifecycle_transaction(get_game_domain(game_name), mod_uid):
            return self._set_active_version_locked(
                game_name,
                mod_uid,
                title,
                file_name,
                preserve_status=preserve_status,
                enable_fn=enable_fn,
                stage_fn=stage_fn,
                unstage_fn=unstage_fn,
                previous_status=previous_status,
                previous_file=previous_file,
            )

    def _set_active_version_locked(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        preserve_status: bool | None = None,
        enable_fn: Any = None,
        stage_fn: Any = None,
        unstage_fn: Any = None,
        previous_status: str | None = None,
        previous_file: str | None = None,
    ) -> dict[str, Any]:
        """
        Sets the active file version for a mod.
        If preserve_status is True (or enabled in config), and the mod was
        previously Staged, Enabled, or Disabled, the new version is preserved accordingly.
        """
        game_domain = get_game_domain(game_name)
        source = self._validate_archive_owner(game_domain, mod_uid, file_name or "")
        unstage_on_change = self.config.unstage_previous_version_on_change
        is_preserve = (
            preserve_status
            if preserve_status is not None
            else self.config.preserve_status_on_version_change
        )

        _enable = enable_fn if enable_fn is not None else self.enable_mod
        _stage = stage_fn if stage_fn is not None else self.stage_mod
        _unstage = unstage_fn if unstage_fn is not None else self.unstage_mod

        prev_staged_file = get_staged_file_name(game_domain, mod_uid, title)
        user_opts = self.db.get_mod_user_options(game_domain, mod_uid=mod_uid)
        opt_key = f"{mod_uid}_{title}"
        prev_active_file = (
            previous_file or user_opts.get(opt_key, {}).get("active_file_name") or prev_staged_file
        )

        # Determine previous status using explicit param, disk ground truth, or database
        if previous_status is not None:
            prev_status = previous_status
            if " " in prev_status and ModStatus.ACTIVE_TOOL not in prev_status:
                for part in prev_status.split():
                    clean_part = part.capitalize()
                    if clean_part in (
                        ModStatus.ENABLED,
                        ModStatus.DOWNLOADED,
                        ModStatus.DISABLED,
                        ModStatus.STAGED,
                    ):
                        prev_status = clean_part
                        break
        else:
            mod_dir = get_mod_staging_dir(game_name, mod_uid, title)
            if (mod_dir / ".dmm_manifest.json").exists():
                prev_status = (
                    ModStatus.ACTIVE_TOOL
                    if self.db.tools.get_tools_for_mod(game_domain, mod_uid)
                    else ModStatus.ENABLED
                )
            elif (mod_dir / ".dmm_staged").exists() or (
                mod_dir.exists() and any(mod_dir.iterdir())
            ):
                if prev_active_file and prev_active_file != file_name:
                    db_st = self.db.get_local_file_status(game_domain, prev_active_file)
                    prev_status = (
                        db_st
                        if db_st
                        in (
                            ModStatus.ENABLED,
                            ModStatus.ACTIVE_TOOL,
                            ModStatus.DISABLED,
                            ModStatus.STAGED,
                        )
                        else ModStatus.DISABLED
                    )
                else:
                    prev_status = ModStatus.DISABLED
            elif prev_active_file:
                prev_status = self.db.get_local_file_status(game_domain, prev_active_file)
            else:
                prev_status = ModStatus.DOWNLOADED

        # Normalize prev_status to canonical ModStatus
        if ModStatus.ACTIVE_TOOL in str(prev_status):
            prev_status = ModStatus.ACTIVE_TOOL
        elif ModStatus.ENABLED in str(prev_status):
            prev_status = ModStatus.ENABLED
        elif ModStatus.DISABLED in str(prev_status) or ModStatus.STAGED in str(prev_status):
            prev_status = ModStatus.DISABLED
        else:
            prev_status = ModStatus.DOWNLOADED

        if prev_active_file == file_name:
            return {
                "active_file": file_name,
                "status": prev_status,
                "previous_file": prev_active_file,
                "previous_status": prev_status,
                "replaced_files": [],
            }

        if source == ModSourceType.OFFSITE:
            selected = user_opts.get(opt_key, {}).get("active_file_name")
            if previous_file and selected and previous_file != selected:
                raise ValueError("The selected local version changed")
            if prev_active_file:
                self._validate_archive_owner(game_domain, mod_uid, prev_active_file)
            self._check_local_version(game_domain, mod_uid, file_name)

        new_status = self.db.get_local_file_status(game_domain, file_name) or ModStatus.DOWNLOADED
        replaced: list[str] = []
        preserved_user_files: list[str] = []
        user_files_backup_dir: Path | None = None

        if prev_active_file and prev_active_file != file_name:
            will_replace_staging = (
                is_preserve
                and prev_status
                in (
                    ModStatus.ENABLED,
                    ModStatus.ACTIVE_TOOL,
                    ModStatus.DISABLED,
                    ModStatus.STAGED,
                )
            ) or (unstage_on_change and bool(prev_staged_file) and prev_staged_file != file_name)
            if will_replace_staging:
                user_files_backup_dir, preserved_user_files = self._preserve_version_user_files(
                    game_name,
                    game_domain,
                    mod_uid,
                    title,
                    prev_active_file,
                )
            if is_preserve and prev_status in (
                ModStatus.ENABLED,
                ModStatus.ACTIVE_TOOL,
                ModStatus.DISABLED,
                ModStatus.STAGED,
            ):
                replaced.append(prev_active_file)
                if prev_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
                    _enable(game_name, mod_uid, title, file_name)
                    new_status = (
                        ModStatus.ACTIVE_TOOL
                        if self.db.tools.get_tools_for_mod(game_domain, mod_uid)
                        else ModStatus.ENABLED
                    )
                elif prev_status in (ModStatus.DISABLED, ModStatus.STAGED):
                    _stage(game_name, mod_uid, title, file_name)
                    staged_dir = get_mod_staging_dir(
                        game_domain, mod_uid, title, file_name=file_name
                    )
                    manifest_file = staged_dir / ".dmm_manifest.json"
                    registered_for_mod = self.db.tools.get_tools_for_mod(game_domain, mod_uid)
                    if (
                        registered_for_mod
                        and all(
                            t.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                            for t in registered_for_mod
                        )
                        and manifest_file.is_file()
                    ):
                        manifest_file.unlink(missing_ok=True)
                    self.db.update_local_file_status(game_domain, file_name, ModStatus.DISABLED)
                    new_status = ModStatus.DISABLED
                    self._publish_status_change(
                        ModStatusChanged(
                            game_id=game_name,
                            mod_uid=mod_uid,
                            old_status=prev_status,
                            new_status=ModStatus.DISABLED,
                        )
                    )
                if self._has_local_file_record(game_domain, prev_active_file):
                    self.db.update_local_file_status(
                        game_domain, prev_active_file, ModStatus.DOWNLOADED
                    )
            elif unstage_on_change and prev_staged_file and prev_staged_file != file_name:
                replaced.append(prev_active_file)
                _unstage(game_name, mod_uid, title, prev_staged_file)
                if self._has_local_file_record(game_domain, prev_active_file):
                    self.db.update_local_file_status(
                        game_domain, prev_active_file, ModStatus.DOWNLOADED
                    )

        self.db.set_active_file(game_domain, mod_uid, title, file_name)

        result: dict[str, Any] = {
            "active_file": file_name,
            "status": new_status,
            "previous_file": prev_active_file,
            "previous_status": (
                ModStatus.DOWNLOADED
                if (is_preserve and prev_active_file and prev_active_file != file_name)
                else prev_status
            ),
            "replaced_files": replaced,
        }
        if preserved_user_files and user_files_backup_dir is not None:
            result["preserved_user_files"] = preserved_user_files
            result["user_files_backup_dir"] = str(user_files_backup_dir)
        target_backup = self.get_version_user_files_backup(game_name, mod_uid, file_name)
        if target_backup is not None:
            result["recoverable_user_files"] = target_backup["files"]
            result["recoverable_user_files_dir"] = target_backup["backup_dir"]
        return result

    def _version_user_files_backup_dir(
        self, game_domain: str, mod_uid: str, file_name: str
    ) -> Path:
        data_dir = Path(self.config.data_dir)
        uid_hash = hashlib.sha256(str(mod_uid).encode("utf-8")).hexdigest()[:16]
        file_hash = hashlib.sha256(file_name.encode("utf-8")).hexdigest()[:16]
        return data_dir / "version_user_files" / game_domain / uid_hash / file_hash

    def _preserve_version_user_files(
        self,
        game_name: str,
        game_domain: str,
        mod_uid: str,
        title: str,
        outgoing_file: str,
    ) -> tuple[Path | None, list[str]]:
        """Back up user additions and edits from an outgoing staged version."""
        from dunamodmanager.core import archive
        from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

        prev_dir = get_mod_staging_dir(game_name, mod_uid, title, file_name=outgoing_file)
        if not prev_dir.is_dir():
            return None, []
        prev_archive = self.config.get_game_download_dir(game_domain) / outgoing_file
        if not prev_archive.is_file():
            logger.debug(
                "Skipping version user-file preservation for %s (%s): outgoing archive missing",
                mod_uid,
                outgoing_file,
            )
            return None, []

        recipe_service = StagingRecipeService(self.db, self._manager)
        archive_members = archive.get_archive_file_list(prev_archive)
        if not archive_members:
            logger.debug(
                "Skipping version user-file preservation for %s (%s): archive listing empty",
                mod_uid,
                outgoing_file,
            )
            return None, []

        outgoing_recipe = None
        if hasattr(self.db, "recipes") and hasattr(self.db.recipes, "resolve_active_recipe"):
            profile_id = ""
            if hasattr(self.db, "profiles"):
                try:
                    active_prof = self.db.profiles.get_active_profile(game_domain)
                    if active_prof:
                        profile_id = str(active_prof["profile_id"])
                except Exception as err:
                    logger.debug("Failed resolving active profile for version backup: %s", err)
            outgoing_recipe = self.db.recipes.resolve_active_recipe(
                game_domain,
                str(mod_uid),
                profile_id=profile_id,
                title=title,
                file_name=outgoing_file,
            )

        unmanaged = recipe_service.scan_unmanaged_files(
            prev_dir,
            archive_members,
            recipe=outgoing_recipe,
            archive_path=prev_archive,
        )
        if not unmanaged:
            return None, []

        backup_dir = self._version_user_files_backup_dir(game_domain, mod_uid, outgoing_file)
        backup_dir.parent.mkdir(parents=True, exist_ok=True)
        temp_backup = Path(tempfile.mkdtemp(prefix=".dmm_vbackup.", dir=backup_dir.parent))
        try:
            expected_rels = sorted(p.relative_to(prev_dir).as_posix() for p in unmanaged)
            files_root = temp_backup / "files"
            backed_up = recipe_service.backup_unmanaged_files(
                prev_dir, unmanaged, files_root, allow_hardlink=False
            )
            backed_up_rels = sorted(src.relative_to(prev_dir).as_posix() for src, _ in backed_up)
            if backed_up_rels != expected_rels:
                missing = sorted(set(expected_rels) - set(backed_up_rels))
                raise RuntimeError(
                    "Incomplete version user-file backup before switching versions: "
                    f"{', '.join(missing)}"
                )
            atomic_write_json(
                temp_backup / "meta.json",
                {
                    "game_domain": game_domain,
                    "mod_uid": str(mod_uid),
                    "file_name": outgoing_file,
                    "files": expected_rels,
                },
            )
            journal = _deployment_transaction.get()
            moved = (
                journal.preserve_replace_dir(backup_dir, root=backup_dir.parent)
                if journal is not None
                else False
            )
            if not moved and backup_dir.exists():
                safe_rmtree(backup_dir)
            temp_backup.rename(backup_dir)
            return backup_dir, expected_rels
        finally:
            if temp_backup.exists():
                safe_rmtree(temp_backup, ignore_errors=True)

    def get_version_user_files_backup(
        self, game_name: str, mod_uid: str, file_name: str
    ) -> dict[str, Any] | None:
        """Return metadata for a saved version-specific user-file backup, if present."""
        game_domain = get_game_domain(game_name)
        backup_dir = self._version_user_files_backup_dir(game_domain, mod_uid, file_name)
        meta_path = backup_dir / "meta.json"
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            logger.debug("Failed reading version backup metadata %s: %s", meta_path, err)
            return None
        files = meta.get("files")
        if (
            meta.get("game_domain") != game_domain
            or str(meta.get("mod_uid")) != str(mod_uid)
            or meta.get("file_name") != file_name
            or not isinstance(files, list)
        ):
            return None
        valid_files: list[str] = []
        for entry in files:
            if not isinstance(entry, str) or not entry:
                continue
            parts = entry.replace("\\", "/").split("/")
            if ".." in parts or entry.startswith(("/", "\\")) or is_manager_metadata_path(entry):
                continue
            valid_files.append(entry)
        if not valid_files:
            return None
        return {
            "backup_dir": str(backup_dir),
            "files_dir": str(backup_dir / "files"),
            "file_name": file_name,
            "files": valid_files,
        }

    def restore_version_user_files(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        file_name: str,
        *,
        source_file_name: str | None = None,
        selected_files: Sequence[str] | None = None,
    ) -> list[Path]:
        """Explicitly restore saved user additions and edits into a staged version."""
        from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

        backup_source = source_file_name or file_name
        backup = self.get_version_user_files_backup(game_name, mod_uid, backup_source)
        if backup is None:
            return []
        target_dir = get_mod_staging_dir(game_name, mod_uid, title, file_name=file_name)
        if not target_dir.is_dir():
            raise FileNotFoundError(f"Target staging directory does not exist: {target_dir}")
        files_dir = Path(backup["files_dir"])
        allowed = set(backup["files"])
        chosen = (
            [f for f in selected_files if f in allowed]
            if selected_files is not None
            else list(backup["files"])
        )
        sources = [files_dir / rel for rel in chosen if (files_dir / rel).is_file()]
        if not sources:
            return []
        recipe_service = StagingRecipeService(self.db, self._manager)
        pairs = recipe_service.backup_unmanaged_files(
            files_dir, sources, target_dir, allow_hardlink=False
        )
        return [dest for _, dest in pairs]

    def get_unrecognized_items(self, game_name: str, mod_uid: str, title: str) -> list[str]:
        """
        Returns a list of top-level folder and file names in the mod's staged
        directory that do not match recognized game directories, accepted
        plugin patterns, or allowed custom paths, or are archive files (.zip,
        .7z, .rar) requiring manual extraction.
        """
        return self.inspector_service.get_unrecognized_items(game_name, mod_uid, title)

    def get_mod_issues(self, game_name: str, mod_uid: str, title: str) -> dict[str, Any]:
        """
        Analyzes a staged mod directory for packaging and structural issues:
        - is_fomod: bool
        - nested_archives: list[str]
        - unrecognized_items: list[str]
        - has_deployable_files: bool
        """
        return self.inspector_service.get_mod_issues(game_name, mod_uid, title)

    def validate_mod_structure(self, game_name: str, mod_uid: str, title: str) -> bool:
        """
        Validates if the mod's top-level directories and files match the
        vanilla game's structure or user-allowed folders/files.
        """
        return self.inspector_service.validate_mod_structure(game_name, mod_uid, title)

    def scan_game(self, game_name: str, path: Path | str | None = None) -> int:
        """Scan and cache vanilla game directory entries. Returns count of cached items."""
        return self.inspector_service.scan_game(game_name, path)

    def allow_custom_folders(self, game_name: str, folders: list[str]) -> None:
        """Records custom folders or files as allowed for a game in its plugin."""
        self.inspector_service.allow_custom_folders(game_name, folders)

    def _check_local_version(self, game_domain: str, mod_uid: str, file_name: str) -> None:
        """Check the target before unstaging anything, even on a selection-only switch."""
        path = self.config.get_game_download_dir(game_domain) / file_name
        if (
            not self._has_local_file_record(game_domain, file_name)
            or path.is_symlink()
            or not is_archive_file_ready(path)
        ):
            raise ValueError("Local version is unavailable")
        records = self.db.mods.get_archive_records_by_name(game_domain, file_name)
        hashes = {
            row["md5_hash"] for row in records if row["mod_uid"] == mod_uid and row["md5_hash"]
        }
        if hashes:
            if compute_file_md5(path) not in hashes:
                raise ValueError("Local archive contents changed")
        else:
            # A user may have cleared the download history.
            validate_archive_integrity(path, expected_filename=file_name, require_payload=True)

    def _validate_archive_owner(
        self, game_domain: str, mod_uid: str, file_name: str
    ) -> ModSourceType:
        from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

        identity = ProviderIdentityService(self.db).require(game_domain, mod_uid)
        if file_name:
            if Path(file_name).name != file_name or "\\" in file_name:
                raise ValueError("Archive filename must be a single path segment")
            owner = self._get_registered_archive(game_domain, file_name)
            if owner and owner["mod_uid"] != mod_uid:
                raise ValueError("Archive belongs to another mod")
        return identity.source

    def _get_registered_archive(self, game_domain: str, file_name: str) -> dict[str, Any] | None:
        from dunamodmanager.core.archive_publication import registered_archive_owners

        with self.db.get_connection() as conn:
            owners = registered_archive_owners(conn, game_domain, file_name)
        if len(owners) > 1:
            raise ValueError("Archive has ambiguous mod ownership")
        return {"mod_uid": owners.pop()} if owners else None

    def _is_isolated_tool_mod(self, game_domain: str, mod_uid: str) -> bool:
        tools = self.db.tools.get_tools_for_mod(game_domain, mod_uid)
        return bool(tools) and all(
            t.deployment_strategy == ToolDeploymentStrategy.ISOLATED for t in tools
        )

    def _target_requires_deployment_root(
        self,
        game_domain: str,
        mod_uid: str | None,
        mod_dir: Path,
        statuses: Sequence[str | None],
    ) -> bool:
        if _manifest_references_deployment_root(mod_dir):
            return True
        if mod_uid and self._is_isolated_tool_mod(game_domain, normalize_mod_uid(mod_uid)):
            return False
        return any(s in _ACTIVE_STATUSES for s in statuses if s)

    def delete_local_file(
        self,
        game_name: str,
        file_name: str,
        mod_uid: str | None = None,
        title: str | None = None,
    ) -> None:
        """
        Safely deletes a single downloaded archive file by executing all
        prerequisite intermediate teardown steps:
        1. If this file is staged/enabled, removes symlinks and staging dir.
        2. Deletes the physical archive file from downloads.
        3. Cleans up DB records for this file.
        4. If other versions remain, updates active_file_name to one of them.
        """
        game_domain = get_game_domain(game_name)
        repair_targets: list[tuple[str, str]] = []
        try:
            with self._deletion_transaction(game_name) as conflicts:
                mod_uid = self._delete_file_locked(
                    game_name,
                    game_domain,
                    file_name,
                    mod_uid,
                    title,
                    conflicts,
                    repair_targets_out=repair_targets,
                )
        except _UnavailableRootError:
            for r_uid, r_file in repair_targets:
                self._flag_needs_repair(
                    game_domain,
                    r_uid,
                    r_file,
                    skip_db=False,
                    sync_profile_states=True,
                )
            raise
        if mod_uid:
            from dunamodmanager.core.services.profile_service import prune_mod_staging_snapshots

            prune_mod_staging_snapshots(
                game_domain, normalize_mod_uid(mod_uid), file_name=file_name
            )
        start_deferred_cleanup_pipeline_async(self.db, delay_seconds=0.0, full_sweep=False)
        if mod_uid:
            self._publish_deletion(game_domain, mod_uid)

    @contextmanager
    def _deletion_transaction(
        self, game_name: str, conflict_service: ConflictService | None = None
    ) -> Iterator[ConflictService]:
        with hold_deployment_lock(game_name, manager=self._manager, db=self.db):
            self._recover_interrupted_relinks_if_needed(game_name)
            conflicts = conflict_service or getattr(self._manager, "conflict_service", None)
            with (
                nullcontext(conflicts)
                if conflicts is not None
                else closing(ConflictService(self.db)) as service
            ):
                committed = False
                try:
                    with deployment_transaction(), self.db.get_connection():
                        yield service
                    committed = True
                finally:
                    if not committed:
                        service.clear_cache(clear_manifests=True)
                        self.db.mods.local_files.invalidate_game_cache(get_game_domain(game_name))

    @staticmethod
    def _unlink_archive(path: Path, root: Path) -> None:
        if path.parent != root or path.name in ("", ".", ".."):
            raise ValueError(f"Invalid archive path: {path}")
        if path.exists() or path.is_symlink():
            preserve_deployment_path(path, root, unlink_only=True)
            path.unlink()

    def _delete_file_locked(
        self,
        game_name: str,
        game_domain: str,
        file_name: str,
        mod_uid: str | None,
        title: str | None,
        conflicts: ConflictService,
        *,
        repair_targets_out: list[tuple[str, str]] | None = None,
    ) -> str | None:
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        deployment_root_available = bool(deployment_root and deployment_root.is_dir())

        if mod_uid:
            self._validate_archive_owner(game_domain, mod_uid, file_name)
        elif Path(file_name).name != file_name:
            raise ValueError("Archive filename must be a single path segment")
        logger.info(f"Deleting local file: {file_name}")

        if not mod_uid or not title:
            info = self._get_registered_archive(game_domain, file_name)
            if info:
                mod_uid = mod_uid or info.get("mod_uid")
                if not title and mod_uid:
                    meta = self.db.get_mod_metadata(game_domain, str(mod_uid))
                    title = dict(meta).get("name") if meta else None
                    if not title:
                        opts = self.db.get_mod_user_options(game_domain, mod_uid=str(mod_uid))
                        matched_opt = next(
                            (o for o in opts.values() if o.get("active_file_name") == file_name),
                            next(iter(opts.values()), None),
                        )
                        if matched_opt:
                            title = matched_opt.get("title")

        if mod_uid:
            staged_title = title or ""
            staged_file = get_staged_file_name(
                game_domain, mod_uid, staged_title, file_name=file_name
            )
            if staged_file == file_name:
                mod_dir = get_mod_staging_dir(game_name, mod_uid, staged_title, file_name=file_name)
                has_manifest = mod_dir.exists() and os.path.lexists(mod_dir / ".dmm_manifest.json")
                file_status = self._get_local_file_status_safe(game_domain, file_name)
                if not deployment_root_available and self._target_requires_deployment_root(
                    game_domain, mod_uid, mod_dir, [file_status]
                ):
                    if repair_targets_out is not None:
                        repair_targets_out.append((normalize_mod_uid(mod_uid), file_name))
                    raise _UnavailableRootError(
                        f"Deployment root is unavailable for active file '{file_name}': "
                        f"{deployment_root}"
                    )
                if mod_dir.exists() and deployment_root and deployment_root_available:
                    if has_manifest or file_status not in _INACTIVE_STATUSES:
                        staging_disable_mod(
                            mod_dir,
                            deployment_root,
                            plugin=plugin,
                            conflict_service=conflicts,
                            game_id=game_domain,
                        )
                staging_unstage_mod(
                    game_name, mod_uid, staged_title, file_name=file_name, staging_dir=mod_dir
                )

        dl_dir = self.config.get_game_download_dir(game_domain)
        file_path = dl_dir / file_name
        self._unlink_archive(file_path, dl_dir)

        self.db.delete_local_file(game_domain, file_name)
        self.db.delete_downloaded_archive_by_name(game_domain, file_name, mod_uid=mod_uid)
        with self.db.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_profile_states WHERE game_id = ? AND file_name = ?",
                (game_domain, file_name),
            )

        self.db.enqueue_cleanup(
            game_id=game_domain,
            item_type="file_deletion",
            payload={
                "archive_paths": [str(file_path)],
                "file_name": file_name,
                "paths_removed": True,
            },
            mod_uid=normalize_mod_uid(mod_uid) if mod_uid else None,
        )

        if mod_uid and title:
            target_mod_uid = normalize_mod_uid(mod_uid)
            group_id = f"{mod_uid}_{title}"
            opts = self.db.get_mod_user_options(game_domain, mod_uid=target_mod_uid)
            current_active = opts.get(group_id, {}).get("active_file_name")
            local_mods = self._get_local_mods(game_name, mod_uids=[target_mod_uid])
            matching_group = next(
                (
                    m
                    for m in local_mods
                    if str(m.get("mod_uid")) == str(target_mod_uid) and m.get("title") == title
                ),
                None,
            )
            remaining_group_files: list[str] = []
            if matching_group:
                remaining_group_files = [
                    f["file_name"]
                    for f in matching_group.get("files", [])
                    if f.get("file_name") and f["file_name"] != file_name
                ]
            elif dl_dir.exists():
                for p in dl_dir.iterdir():
                    if p.is_file() and p.name != file_name:
                        p_info = self._get_registered_archive(game_domain, p.name)
                        if p_info and str(p_info.get("mod_uid")) == str(target_mod_uid):
                            remaining_group_files.append(p.name)

            if remaining_group_files:
                if current_active == file_name or not current_active:
                    self.db.set_active_file(
                        game_domain,
                        target_mod_uid,
                        title,
                        remaining_group_files[0],
                    )
            else:
                self.db.delete_mod_user_option(game_domain, target_mod_uid, title)
                any_remaining_mod = any(
                    str(m.get("mod_uid")) == str(target_mod_uid) for m in local_mods
                )
                if not any_remaining_mod and not remaining_group_files:
                    self.db.delete_mod(game_domain, target_mod_uid)
        elif mod_uid:
            target_mod_uid = normalize_mod_uid(mod_uid)
            local_mods = self._get_local_mods(game_name, mod_uids=[target_mod_uid])
            any_remaining_mod = any(
                str(m.get("mod_uid")) == str(target_mod_uid) for m in local_mods
            )
            if not any_remaining_mod:
                self.db.delete_mod(game_domain, target_mod_uid)

        return mod_uid

    @staticmethod
    def _publish_deletion(game_domain: str, mod_uid: str) -> None:
        eff_id = normalize_mod_uid(mod_uid)
        event_bus.publish(
            ModStatusChanged(
                game_id=game_domain, mod_uid=eff_id, old_status=None, new_status=ModStatus.DELETED
            )
        )
        event_bus.publish(DependenciesUpdated(game_id=game_domain, mod_uid=eff_id))

    def delete_other_versions(
        self,
        game_name: str,
        mod_uid: str,
        title: str,
        keep_file_name: str,
    ) -> list[str]:
        """
        Safely deletes all downloaded archive files for a confirmed mod variant
        except the specified keep_file_name in a single transaction.
        Returns the list of deleted file names.
        """
        game_domain = get_game_domain(game_name)
        target_mod_uid = normalize_mod_uid(mod_uid)
        deleted: list[str] = []
        with self._deletion_transaction(game_name) as conflicts:
            self._validate_archive_owner(game_domain, target_mod_uid, keep_file_name)
            if (
                not keep_file_name
                or Path(keep_file_name).name != keep_file_name
                or keep_file_name in (".", "..")
                or "\\" in keep_file_name
                or "\x00" in keep_file_name
            ):
                raise ValueError("Selected archive filename must be a single path segment")

            dl_dir = self.config.get_game_download_dir(game_domain)
            keep_path = dl_dir / keep_file_name
            if keep_path.parent != dl_dir or not keep_path.resolve().is_relative_to(
                dl_dir.resolve()
            ):
                raise ValueError("Selected archive path is outside the downloads directory")
            fd = os.open(keep_path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("Selected archive is not a regular file")
            finally:
                os.close(fd)

            local_mods = self._get_local_mods(game_name, mod_uids=[target_mod_uid])
            matching_groups = [
                m
                for m in local_mods
                if str(m.get("mod_uid")) == str(target_mod_uid)
                and m.get("title") == title
                and any(f.get("file_name") == keep_file_name for f in m.get("files", []))
            ]
            if len(matching_groups) != 1:
                raise ValueError(
                    "Selected version could not be confirmed for this mod variant; "
                    "refresh and retry"
                )

            targets = list(
                dict.fromkeys(
                    fname
                    for f in matching_groups[0].get("files", [])
                    if (fname := f.get("file_name")) and fname != keep_file_name
                )
            )
            for fname in targets:
                self._validate_archive_owner(game_domain, target_mod_uid, fname)
            for fname in targets:
                self._delete_file_locked(
                    game_name, game_domain, fname, target_mod_uid, title, conflicts
                )
                deleted.append(fname)

        if deleted:
            from dunamodmanager.core.services.profile_service import prune_mod_staging_snapshots

            for fname in deleted:
                prune_mod_staging_snapshots(game_domain, target_mod_uid, file_name=fname)
            start_deferred_cleanup_pipeline_async(self.db, delay_seconds=0.0, full_sweep=False)
            self._publish_deletion(game_domain, target_mod_uid)
        return deleted

    def delete_local_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str | None = None,
        emit_events: bool = True,
        trigger_cleanup: bool = True,
        *,
        conflict_service: ConflictService | None = None,
        staging_index: StagingIndex | None = None,
    ) -> None:
        """
        Safely deletes an entire mod (or specific mod variant if title is
        given) by executing all prerequisite teardown steps:
        1. If mod is enabled, removes all symlinks from deployment root.
        2. Removes staging directory.
        3. Deletes all archive files for this mod from downloads directory.
        4. Removes all DB records associated with this mod.
        """
        game_domain = get_game_domain(game_name)
        repair_targets: list[tuple[str, str]] = []
        try:
            with self._deletion_transaction(game_name, conflict_service) as conflicts:
                is_last_variant, deleted_file_names = self._delete_mod_locked(
                    game_name,
                    game_domain,
                    mod_uid,
                    title,
                    conflicts,
                    repair_targets_out=repair_targets,
                    staging_index=staging_index,
                )
        except _UnavailableRootError:
            for r_uid, r_file in repair_targets:
                self._flag_needs_repair(
                    game_domain,
                    r_uid,
                    r_file,
                    skip_db=False,
                    sync_profile_states=True,
                    emit_status_event=emit_events,
                )
            raise
        from dunamodmanager.core.services.profile_service import prune_mod_staging_snapshots

        target_mod_uid = normalize_mod_uid(mod_uid)
        if is_last_variant:
            prune_mod_staging_snapshots(game_domain, target_mod_uid)
        else:
            for fname in deleted_file_names:
                prune_mod_staging_snapshots(game_domain, target_mod_uid, file_name=fname)
        if trigger_cleanup:
            start_deferred_cleanup_pipeline_async(self.db, delay_seconds=2.0, full_sweep=False)
        if emit_events:
            self._publish_deletion(game_domain, mod_uid)

    def _delete_mod_locked(
        self,
        game_name: str,
        game_domain: str,
        mod_uid: str,
        title: str | None,
        conflict_service: ConflictService,
        *,
        repair_targets_out: list[tuple[str, str]] | None = None,
        staging_index: StagingIndex | None = None,
    ) -> tuple[bool, list[str]]:
        self._validate_archive_owner(game_domain, mod_uid, "")
        plugin = plugin_registry.get_plugin(game_name)
        deployment_root = plugin.deployment_root
        deployment_root_available = bool(deployment_root and deployment_root.is_dir())
        target_mod_uid = normalize_mod_uid(mod_uid)
        with conflict_service.track_provider_changes(game_domain, target_mod_uid):
            if staging_index is not None:
                local_mods = self._get_local_mods(
                    game_name, mod_uids=[target_mod_uid], staging_index=staging_index
                )
            else:
                local_mods = self._get_local_mods(game_name, mod_uids=[target_mod_uid])

        if title:
            matching_mods = [
                m
                for m in local_mods
                if str(m.get("mod_uid")) == str(target_mod_uid) and m.get("title") == title
            ]
        else:
            matching_mods = [m for m in local_mods if str(m.get("mod_uid")) == str(target_mod_uid)]

        if not deployment_root_available:
            for mod_item in matching_mods:
                m_title = mod_item.get("title", title or "Unknown Mod")
                active_file = mod_item.get("active_file_name")
                mod_dir = get_mod_staging_dir(
                    game_name, target_mod_uid, m_title, file_name=active_file
                )
                item_statuses = [
                    str(f.get("status")) for f in mod_item.get("files", []) if f.get("status")
                ]
                active_status = (
                    self._get_local_file_status_safe(game_domain, active_file)
                    if active_file
                    else None
                )
                if self._target_requires_deployment_root(
                    game_domain, target_mod_uid, mod_dir, [active_status, *item_statuses]
                ):
                    if repair_targets_out is not None:
                        recorded = False
                        for f in mod_item.get("files", []):
                            fname = f.get("file_name")
                            if fname and f.get("status") in _ACTIVE_STATUSES:
                                repair_targets_out.append((target_mod_uid, str(fname)))
                                recorded = True
                        if not recorded:
                            fallback_file = active_file or _read_manifest_file_name(mod_dir)
                            if fallback_file:
                                repair_targets_out.append((target_mod_uid, str(fallback_file)))
                    raise _UnavailableRootError(
                        f"Deployment root is unavailable for active mod '{m_title}': "
                        f"{deployment_root}"
                    )
            if title and not matching_mods:
                mod_dir = get_mod_staging_dir(game_name, target_mod_uid, title)
                if mod_dir.exists() and self._target_requires_deployment_root(
                    game_domain, target_mod_uid, mod_dir, ()
                ):
                    if repair_targets_out is not None:
                        fallback_file = _read_manifest_file_name(mod_dir)
                        if fallback_file:
                            repair_targets_out.append((target_mod_uid, fallback_file))
                    raise _UnavailableRootError(
                        f"Deployment root is unavailable for active mod '{title}': "
                        f"{deployment_root}"
                    )
            if not title:
                staging_root = self.config.get_game_staging_dir(game_name)
                if staging_root.exists():
                    for p in list(staging_root.iterdir()):
                        if (
                            p.is_dir()
                            and (
                                p.name.endswith(f"_{target_mod_uid}")
                                or p.name.startswith(f"{target_mod_uid}_")
                            )
                            and self._target_requires_deployment_root(
                                game_domain, target_mod_uid, p, ()
                            )
                        ):
                            if repair_targets_out is not None:
                                fallback_file = _read_manifest_file_name(p)
                                if fallback_file:
                                    repair_targets_out.append((target_mod_uid, fallback_file))
                            raise _UnavailableRootError(
                                f"Deployment root is unavailable for active mod "
                                f"'{target_mod_uid}': {deployment_root}"
                            )

        staging_dirs_to_clean: list[str] = []
        archives_to_clean: list[str] = []

        for mod_item in matching_mods:
            m_title = mod_item.get("title", title or "Unknown Mod")
            logger.info(f"Deleting local mod: {m_title} ({mod_uid})")
            active_file = mod_item.get("active_file_name")
            mod_dir = get_mod_staging_dir(game_name, target_mod_uid, m_title, file_name=active_file)
            if mod_dir.exists() and deployment_root and deployment_root.exists():
                has_manifest = os.path.lexists(mod_dir / ".dmm_manifest.json")
                item_statuses = [
                    str(f.get("status")) for f in mod_item.get("files", []) if f.get("status")
                ]
                active_status = (
                    self._get_local_file_status_safe(game_domain, active_file)
                    if active_file
                    else None
                )
                confirmed_inactive = (
                    not has_manifest
                    and active_status not in _ACTIVE_STATUSES
                    and (
                        (active_status in _INACTIVE_STATUSES)
                        or (
                            bool(item_statuses)
                            and all(s in _INACTIVE_STATUSES for s in item_statuses)
                        )
                    )
                )
                if not confirmed_inactive:
                    staging_disable_mod(
                        mod_dir,
                        deployment_root,
                        plugin=plugin,
                        conflict_service=conflict_service,
                        game_id=game_domain,
                        clear_conflict_cache=False,
                    )
            if mod_dir.exists():
                staging_unstage_mod(
                    game_name,
                    target_mod_uid,
                    m_title,
                    staging_dir=mod_dir,
                    staging_index=staging_index,
                )
                staging_dirs_to_clean.append(str(mod_dir))
            conflict_service.retire_staging_provider(game_domain, mod_dir)
            self.db.delete_mod_user_option(game_domain, target_mod_uid, m_title)

        if title and not matching_mods:
            mod_dir = get_mod_staging_dir(game_name, target_mod_uid, title)
            if mod_dir.exists() and deployment_root and deployment_root.exists():
                staging_disable_mod(
                    mod_dir,
                    deployment_root,
                    plugin=plugin,
                    conflict_service=conflict_service,
                    game_id=game_domain,
                    clear_conflict_cache=False,
                )
            if mod_dir.exists():
                staging_unstage_mod(
                    game_name,
                    target_mod_uid,
                    title,
                    staging_dir=mod_dir,
                    staging_index=staging_index,
                )
                staging_dirs_to_clean.append(str(mod_dir))
            conflict_service.retire_staging_provider(game_domain, mod_dir)
            self.db.delete_mod_user_option(game_domain, target_mod_uid, title)

        dl_dir = self.config.get_game_download_dir(game_domain)
        deleted_file_names: list[str] = []
        if matching_mods:
            for mod_item in matching_mods:
                for f in mod_item.get("files", []):
                    fname = f.get("file_name")
                    if fname:
                        file_path = dl_dir / fname
                        self._validate_archive_owner(game_domain, target_mod_uid, fname)
                        self._unlink_archive(file_path, dl_dir)
                        archives_to_clean.append(str(file_path))
                        self.db.delete_local_file(game_domain, fname)
                        self.db.delete_downloaded_archive_by_name(
                            game_domain, fname, mod_uid=target_mod_uid
                        )
                        deleted_file_names.append(fname)
        elif not title and dl_dir.exists():
            for p in dl_dir.iterdir():
                if p.is_file():
                    p_info = self._get_registered_archive(game_domain, p.name)
                    if p_info and str(p_info.get("mod_uid")) == str(target_mod_uid):
                        self._unlink_archive(p, dl_dir)
                        archives_to_clean.append(str(p))
                        self.db.delete_local_file(game_domain, p.name)
                        self.db.delete_downloaded_archive_by_name(
                            game_domain, p.name, mod_uid=target_mod_uid
                        )
                        deleted_file_names.append(p.name)

        if deleted_file_names:
            with self.db.get_connection() as conn:
                placeholders = ",".join("?" for _ in deleted_file_names)
                conn.execute(
                    f"DELETE FROM mod_profile_states WHERE game_id = ? "
                    f"AND file_name IN ({placeholders})",
                    [game_domain, *deleted_file_names],
                )

        is_last_variant = False
        if not title:
            is_last_variant = True
        else:
            with self.db.get_connection() as conn:
                cur = conn.execute(
                    """
                    SELECT (
                        (SELECT COUNT(*) FROM local_files WHERE game_id = ? AND mod_uid = ?) +
                        (SELECT COUNT(*) FROM downloaded_archives WHERE game_id = ? AND mod_uid = ?)
                    )
                    """,
                    (game_domain, target_mod_uid, game_domain, target_mod_uid),
                )
                row = cur.fetchone()
                remaining_count = row[0] if row else 0

            if remaining_count == 0:
                is_last_variant = True

        if is_last_variant:
            if staging_index is not None:
                staging_iter = [
                    p
                    for p in list(staging_index.all_dirs)
                    if (
                        p.name.endswith(f"_{target_mod_uid}")
                        or p.name.startswith(f"{target_mod_uid}_")
                    )
                    and p.exists()
                ]
            else:
                staging_root = self.config.get_game_staging_dir(game_name)
                staging_iter = list(staging_root.iterdir()) if staging_root.exists() else []
            for p in staging_iter:
                if p.is_dir() and (
                    p.name.endswith(f"_{target_mod_uid}") or p.name.startswith(f"{target_mod_uid}_")
                ):
                    if not deployment_root_available and self._target_requires_deployment_root(
                        game_domain, target_mod_uid, p, ()
                    ):
                        if repair_targets_out is not None:
                            fallback_file = _read_manifest_file_name(p)
                            if fallback_file:
                                repair_targets_out.append((target_mod_uid, fallback_file))
                        raise _UnavailableRootError(
                            f"Deployment root is unavailable for active mod "
                            f"'{target_mod_uid}': {deployment_root}"
                        )
                    if deployment_root and deployment_root_available:
                        staging_disable_mod(
                            p,
                            deployment_root,
                            plugin=plugin,
                            conflict_service=conflict_service,
                            game_id=game_domain,
                            clear_conflict_cache=False,
                        )
                    staging_unstage_mod(
                        game_name,
                        target_mod_uid,
                        p.name,
                        staging_dir=p,
                        staging_index=staging_index,
                    )
                    staging_dirs_to_clean.append(str(p))
                    conflict_service.retire_staging_provider(game_domain, p)
            self.db.delete_mod(game_domain, target_mod_uid)

        self.db.enqueue_cleanup(
            game_id=game_domain,
            item_type="mod_deletion",
            payload={
                "paths_removed": True,
                "staging_dirs": staging_dirs_to_clean,
                "archive_paths": archives_to_clean,
                "image_cache": is_last_variant,
                "purge_subsidiary": is_last_variant,
            },
            mod_uid=target_mod_uid if is_last_variant else None,
        )

        return is_last_variant, deleted_file_names

    @staticmethod
    def apply_fomod_installation_transaction(
        manager: Any,
        game_name: str,
        mod_uid: str,
        title: str,
        active_file_name: str,
        staging_dir: Path,
        selected_installs: Sequence[Any],
        *,
        temp_staging: Path | None = None,
        saved_recipe: StagingRecipe | None = None,
        fomod_selections: dict[str, list[str]] | None = None,
        fomod_flags: dict[str, str] | None = None,
        fomod_group_selections: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Apply a FOMOD installation, optionally swap temp staging, save recipe, and enable."""
        import shutil

        from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

        domain = get_game_domain(game_name)
        db = getattr(manager, "db", None)
        mod_service = getattr(manager, "mod_service", None)
        transaction = (
            mod_service.lifecycle_transaction(domain, str(mod_uid))
            if isinstance(mod_service, ModService)
            else deployment_transaction()
        )
        recipe_service = StagingRecipeService(db, manager) if db is not None else None
        user_files_dir: Path | None = None
        preserved_user_rels: set[Path] = set()
        try:
            with hold_deployment_lock(domain, manager=manager, db=db), transaction:
                # Installation can replace staging files already linked into Data/.
                # Capture the published state before those links see the new payload.
                plugin = plugin_registry.get_plugin(game_name)
                bethesda_state = None
                if plugin.deploy_order.enabled and plugin.deploy_order.is_bethesda_strategy:
                    from dunamodmanager.core.services.bethesda.plugins_txt_service import (
                        PluginsTxtSyncService,
                    )

                    bethesda_state = PluginsTxtSyncService(
                        db, deploy_order_service=getattr(manager, "deploy_order_service", None)
                    ).capture_deployment_state(plugin, frozenset({str(mod_uid)}))

                target_dir = temp_staging if temp_staging is not None else staging_dir
                if temp_staging is not None:
                    # Ensure verified archive identity on the prepared tree before swapping.
                    if (
                        active_file_name
                        and Path(active_file_name).name == active_file_name
                        and "\\" not in active_file_name
                        and active_file_name not in (".", "..")
                    ):
                        atomic_write_text(temp_staging / ".dmm_staged", active_file_name)

                    if staging_dir.is_dir():
                        # Carry forward deployment manifest and relink journals so enable_mod
                        # cleanly reconciles and removes obsolete deployed files.
                        for item in staging_dir.iterdir():
                            if item.name == ".dmm_manifest.json" or (
                                item.name.startswith(RELINK_JOURNAL_PREFIXES)
                                and item.suffix == ".json"
                            ):
                                if item.is_symlink() or not item.is_file():
                                    raise ValueError(
                                        f"Staging metadata must be a regular file: {item}"
                                    )
                                shutil.copy2(item, temp_staging / item.name)

                        if recipe_service is not None:
                            archive_members = [
                                path.as_posix()
                                for path in recipe_service._staged_paths(temp_staging)
                            ]
                            unmanaged = recipe_service.scan_unmanaged_files(
                                staging_dir,
                                archive_members,
                                recipe=saved_recipe,
                                pristine_dir=temp_staging,
                            )
                            if unmanaged:
                                user_files_dir = Path(
                                    tempfile.mkdtemp(
                                        prefix=".dmm_fomod_user.", dir=staging_dir.parent
                                    )
                                )
                                backup_dir = user_files_dir / "files"
                                expected_rels = {
                                    src_file.relative_to(staging_dir) for src_file in unmanaged
                                }
                                backed_up = recipe_service.backup_unmanaged_files(
                                    staging_dir, unmanaged, backup_dir, allow_hardlink=True
                                )
                                backed_up_rels = {
                                    src_file.relative_to(staging_dir) for src_file, _ in backed_up
                                }
                                missing_backup = sorted(
                                    p.as_posix() for p in expected_rels - backed_up_rels
                                )
                                if missing_backup:
                                    raise RuntimeError(
                                        "Incomplete backup of user files before FOMOD rerun: "
                                        f"{', '.join(missing_backup)}"
                                    )
                                preserved_user_rels = expected_rels

                apply_fomod_installation(
                    target_dir,
                    list(selected_installs),
                    game_id=domain,
                    manager=manager,
                    db=db,
                    use_transaction=(temp_staging is None),
                )
                if recipe_service is not None:
                    recipe_service.normalize_fomod_output(
                        target_dir,
                        domain,
                        mod_uid,
                        title,
                        active_file_name,
                        use_transaction=(temp_staging is None),
                    )

                if (
                    recipe_service is not None
                    and user_files_dir is not None
                    and preserved_user_rels
                ):
                    backup_dir = user_files_dir / "files"
                    restored = recipe_service.restore_unmanaged_files(
                        backup_dir, target_dir, allow_hardlink=True
                    )
                    restored_rels = {dest_file.relative_to(target_dir) for dest_file in restored}
                    missing_restore = sorted(
                        p.as_posix() for p in preserved_user_rels - restored_rels
                    )
                    if missing_restore:
                        raise RuntimeError(
                            "Incomplete restore of user files after FOMOD rerun: "
                            f"{', '.join(missing_restore)}"
                        )
                    missing_output = sorted(
                        p.as_posix() for p in preserved_user_rels if not (target_dir / p).is_file()
                    )
                    if missing_output:
                        raise RuntimeError(
                            "FOMOD rerun output is missing preserved user files: "
                            f"{', '.join(missing_output)}"
                        )

                if temp_staging is not None:
                    # Publish temp_staging into staging_dir under the enclosing transaction
                    # so downstream recipe/enable failures restore the original staging tree.
                    with deployment_transaction() as publish_tx:
                        moved = publish_tx.preserve_replace_dir(
                            staging_dir, root=staging_dir.parent
                        )
                        if not moved and staging_dir.exists():
                            safe_rmtree(staging_dir)
                        temp_staging.rename(staging_dir)

                recipe: StagingRecipe | None = None
                if fomod_selections is not None or fomod_group_selections is not None:
                    recipe = StagingRecipe(
                        game_id=domain,
                        mod_uid=str(mod_uid),
                        variant_key=StagingRecipe.make_variant_key(title, active_file_name),
                        profile_id=(
                            saved_recipe.profile_id
                            if (saved_recipe and saved_recipe.is_profile_specific)
                            else ""
                        ),
                        recipe_type=RecipeType.FOMOD,
                        fomod_selections=(
                            dict(fomod_selections) if fomod_selections is not None else {}
                        ),
                        fomod_flags=fomod_flags or {},
                        fomod_group_selections=(
                            [dict(entry) for entry in fomod_group_selections]
                            if fomod_group_selections is not None
                            else None
                        ),
                        root_subfolder=(saved_recipe.root_subfolder if saved_recipe else None),
                        folder_mappings=(
                            dict(saved_recipe.folder_mappings) if saved_recipe else {}
                        ),
                        excluded_patterns=(
                            list(saved_recipe.excluded_patterns) if saved_recipe else []
                        ),
                        custom_managed_files=(
                            list(saved_recipe.custom_managed_files) if saved_recipe else []
                        ),
                        source_archive_name=(
                            active_file_name
                            or (saved_recipe.source_archive_name if saved_recipe else "")
                        ),
                        auto_transform_id=None,
                    )
                    recipe.recipe_type = recipe.derive_recipe_type()

                enable_options: dict[str, Any] = {}
                if bethesda_state is not None:
                    enable_options["bethesda_state"] = bethesda_state
                if recipe is not None and isinstance(mod_service, ModService):
                    # Under a real lifecycle transaction, mod_staging_recipes is snapshotted
                    # for rollback; persist the pending recipe before enable_mod so every
                    # downstream step sees the new choice and any failure rolls back both.
                    manager.save_staging_recipe(recipe)
                    replaced = manager.enable_mod(
                        game_name, mod_uid, title, active_file_name, **enable_options
                    )
                else:
                    replaced = manager.enable_mod(
                        game_name, mod_uid, title, active_file_name, **enable_options
                    )
                    if recipe is not None:
                        manager.save_staging_recipe(recipe)
                return replaced
        finally:
            if user_files_dir is not None:
                safe_rmtree(user_files_dir, ignore_errors=True)
            if temp_staging is not None and temp_staging.exists():
                safe_rmtree(temp_staging, ignore_errors=True)
