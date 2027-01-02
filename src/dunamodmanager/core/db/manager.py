"""Unified DatabaseManager facade aggregating domain repositories."""

import logging
import sqlite3
import threading
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Sequence

from dunamodmanager.core.db.connection import (
    ConnectionManager,
    check_database_recovery_sidecars,
)
from dunamodmanager.core.db.repositories.activity_feed_repo import ActivityFeedRepository
from dunamodmanager.core.db.repositories.cleanup_repo import CleanupRepository
from dunamodmanager.core.db.repositories.deploy_order_repo import DeployOrderRepository
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.db.repositories.mods import ModsRepository
from dunamodmanager.core.db.repositories.overwrite_repo import (
    OverwriteRepository,
)
from dunamodmanager.core.db.repositories.profiles_repo import ProfilesRepository
from dunamodmanager.core.db.repositories.recipes_repo import StagingRecipeRepository
from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
from dunamodmanager.core.db.repositories.tags_repo import TagsRepository
from dunamodmanager.core.db.repositories.tools_repo import ToolsRepository
from dunamodmanager.core.db.repositories.updates_repo import UpdatesRepository
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.models.enums import DownloadStatus, ModStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.models.recipe import StagingRecipe

logger = logging.getLogger(__name__)


class DatabaseManager:
    """Manages SQLite database connections, schema initialization, and domain repositories."""

    _initialized_paths: dict[Path, tuple[int, int]] = {}
    _initialization_lock = threading.Lock()
    _deployment_locks: dict[tuple[Path, str], threading.RLock] = {}
    _deployment_locks_mutex = threading.Lock()

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._resolved_path = db_path.resolve()
        self.conn_mgr = ConnectionManager(self._resolved_path)

        # Repositories
        self.identities = ModIdentitiesRepository(self.conn_mgr)
        self.mods = ModsRepository(self.conn_mgr)
        self.requirements = RequirementsRepository(self.conn_mgr)
        self.profiles = ProfilesRepository(self.conn_mgr)
        self.tags = TagsRepository(self.conn_mgr)
        self.updates = UpdatesRepository(self.conn_mgr)
        self.cleanup = CleanupRepository(self.conn_mgr)
        self.activity_feed = ActivityFeedRepository(self.conn_mgr)
        self.tools = ToolsRepository(self.conn_mgr)
        self.deploy_order = DeployOrderRepository(self.conn_mgr)
        self.overwrites = OverwriteRepository(self.conn_mgr)
        self.recipes = StagingRecipeRepository(self.conn_mgr)
        with self._initialization_lock:
            check_database_recovery_sidecars(self._resolved_path)
            try:
                stat = self._resolved_path.stat()
            except FileNotFoundError:
                self._initialized_paths.pop(self._resolved_path, None)
                with self.conn_mgr.get_connection():
                    stat = self._resolved_path.stat()
            self._file_identity = (stat.st_dev, stat.st_ino)
            if self._initialized_paths.get(self._resolved_path) != self._file_identity:
                self._initialized_paths.pop(self._resolved_path, None)
                try:
                    self._init_db()
                    current = self._resolved_path.stat()
                    if self._file_identity != (current.st_dev, current.st_ino):
                        raise OSError(
                            f"Database replaced during initialization: {self._resolved_path}"
                        )
                except Exception, KeyboardInterrupt, SystemExit:
                    self.conn_mgr.close_all()
                    raise
                self._initialized_paths[self._resolved_path] = self._file_identity

    def get_deployment_lock(self, game_domain: str) -> threading.RLock:
        """Return a reentrant per-game deployment lock shared across services on this database."""
        key = (self._resolved_path, normalize_game_domain(game_domain))
        with self._deployment_locks_mutex:
            lock = self._deployment_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._deployment_locks[key] = lock
            return lock

    @contextmanager
    def get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager for SQLite connections with transaction safety."""
        with self.conn_mgr.get_connection() as conn:
            yield conn

    def _init_db(self) -> None:
        """Initialize the baseline database schema and performance indexes."""
        init_schema(self.conn_mgr)

    def evict_game_caches(self, game_id: str | None = None) -> None:
        """Evict repository query caches for a game (or all games) and shrink SQLite caches."""
        from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
        from dunamodmanager.core.db.repositories.requirements.queries import (
            RequirementsQueryService,
        )
        from dunamodmanager.core.game_domain import get_game_domain

        resolved_scope: str | None = None
        if game_id:
            candidate = get_game_domain(game_id) or game_id
            try:
                resolved_scope = normalize_game_domain(candidate)
            except ValueError:
                logger.debug("Falling back to full DB cache eviction for non-domain %r", game_id)
                resolved_scope = None

        LocalFilesRepo._clear_scope_cache(self.conn_mgr, resolved_scope)
        RequirementsQueryService._clear_scope_cache(self.conn_mgr, resolved_scope)
        self.conn_mgr.shrink_memory(close_idle=True)

    def close(self) -> None:
        """Release cached connections after database workers have stopped."""
        self.conn_mgr.close_all()
        self.requirements.clear_cache()
        with self._initialization_lock:
            if self._initialized_paths.get(self._resolved_path) == self._file_identity:
                del self._initialized_paths[self._resolved_path]

    # -------------------------------------------------------------------------
    # Mod & Local Files Operations (Delegated to ModsRepository)
    # -------------------------------------------------------------------------

    def save_local_file(
        self,
        game_id: str,
        mod_uid: str,
        file_name: str,
        status: str = "Downloaded",
    ) -> None:
        self.mods.save_local_file(game_id, mod_uid, file_name, status)

    def save_local_files_batch(self, records: list[tuple[str, str, str, str]]) -> None:
        self.mods.save_local_files_batch(records)

    def update_local_file_status(
        self,
        game_id: str,
        file_name: str,
        status: str,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        self.mods.update_local_file_status(
            game_id,
            file_name,
            status,
            sync_profile_id=sync_profile_id,
            sync_profile_states=sync_profile_states,
        )

    def update_local_files_status_batch(
        self,
        game_id: str,
        updates: list[tuple[str, str | ModStatus]],
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        self.mods.update_local_files_status_batch(
            game_id,
            updates,
            sync_profile_id=sync_profile_id,
            sync_profile_states=sync_profile_states,
        )

    def get_local_file_status(self, game_id: str, file_name: str) -> str:
        return self.mods.get_local_file_status(game_id, file_name)

    def get_existing_local_files(self, game_id: str, file_names: Iterable[str]) -> set[str]:
        return self.mods.get_existing_local_files(game_id, file_names)

    def delete_local_file(self, game_id: str, file_name: str) -> None:
        self.mods.delete_local_file(game_id, file_name)

    def delete_local_files_batch(self, game_id: str, file_names: list[str]) -> None:
        self.mods.delete_local_files_batch(game_id, file_names)

    def count_local_files_for_mod(self, game_id: str, mod_uid: str) -> int:
        """Count the number of distinct local files associated with a mod."""
        return self.mods.count_local_files_for_mod(game_id, mod_uid)

    def get_installed_mod_summaries(self, game_id: str) -> list[dict[str, Any]]:
        return self.mods.get_installed_mod_summaries(game_id)

    def get_local_file_candidates(self, game_id: str) -> list[dict[str, Any]]:
        return self.mods.get_local_file_candidates(game_id)

    def get_game_loadout_metrics(self, game_id: str) -> dict[str, int]:
        return self.mods.get_game_loadout_metrics(game_id)

    def delete_downloaded_archive_by_name(
        self,
        game_id: str,
        file_name: str,
        mod_uid: str | None = None,
        file_id: str | None = None,
    ) -> None:
        self.mods.delete_downloaded_archive_by_name(
            game_id, file_name, mod_uid=mod_uid, file_id=file_id
        )

    def save_downloaded_archive(
        self,
        game_id: str,
        mod_uid: str,
        file_id: str,
        file_name: str,
        file_size: int,
        md5_hash: str,
        status: str = DownloadStatus.COMPLETED,
    ) -> None:
        self.mods.save_downloaded_archive(
            game_id, mod_uid, file_id, file_name, file_size, md5_hash, status
        )

    def get_download_history(self, limit: int | None = None) -> list[sqlite3.Row]:
        return self.mods.get_download_history(limit)

    def get_download_history_stats(self) -> tuple[int, int]:
        return self.mods.get_download_history_stats()

    def delete_downloaded_archive_by_id(self, game_id: str, mod_uid: str, file_id: str) -> None:
        self.mods.delete_downloaded_archive_by_id(game_id, mod_uid, file_id)

    def reset_download_history(self, game_id: str | None = None) -> None:
        self.mods.reset_download_history(game_id)

    def clear_all_download_history(self) -> None:
        self.mods.clear_all_download_history()

    def get_downloaded_archive_filename(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        return self.mods.get_downloaded_archive_filename(game_id, mod_uid, file_id)

    def get_file_id_by_filename(self, game_id: str, mod_uid: str, file_name: str) -> str | None:
        return self.mods.get_file_id_by_filename(game_id, mod_uid, file_name)

    def is_archive_downloaded(self, game_id: str, mod_uid: str, file_id: str) -> bool:
        return self.mods.is_archive_downloaded(game_id, mod_uid, file_id)

    def save_mod_metadata(self, game_id: str, mod_uid: str, data: dict[str, Any]) -> None:
        self.mods.save_mod_metadata(game_id, mod_uid, data)

    def save_mod_metadata_batch(self, records: list[tuple[str, str, dict[str, Any]]]) -> None:
        self.mods.save_mod_metadata_batch(records)

    def get_game_categories(self, game_id: str) -> list[tuple[int, str]]:
        return self.mods.get_game_categories(game_id)

    def delete_mod(self, game_id: str, mod_uid: str) -> None:
        self.mods.delete_mod(game_id, mod_uid)

    def delete_mods_batch(self, game_id: str, mod_uids: list[str]) -> None:
        self.mods.delete_mods_batch(game_id, mod_uids)

    def get_mod_metadata(self, game_id: str, mod_uid: str) -> sqlite3.Row | None:
        return self.mods.get_mod_metadata(game_id, mod_uid)

    def get_mod_title(self, game_id: str, mod_uid: str) -> str | None:
        return self.mods.get_mod_title(game_id, mod_uid)

    def set_mod_adult_status(self, game_id: str, mod_uid: str, is_adult: bool) -> None:
        self.mods.set_mod_adult_status(game_id, str(mod_uid), is_adult)

    def is_mod_adult(self, game_id: str, mod_uid: str) -> bool:
        return self.mods.is_mod_adult(game_id, str(mod_uid))

    def save_mod_files(
        self,
        game_id: str,
        mod_uid: str,
        files_data: list[dict[str, Any]],
        file_updates: list[dict[str, Any]] | None = None,
    ) -> None:
        self.mods.save_mod_files(game_id, mod_uid, files_data, file_updates)

    def get_mod_files_all(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        return self.mods.get_mod_files_all(game_id, mod_uid)

    def get_mod_file_updates(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        return self.mods.get_mod_file_updates(game_id, mod_uid)

    def get_latest_file_in_update_chain(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        return self.mods.get_latest_file_in_update_chain(game_id, mod_uid, file_id)

    def save_categories(self, game_id: str, categories: list[dict[str, Any]]) -> None:
        self.mods.save_categories(game_id, categories)

    def get_category_name(self, game_id: str, category_id: int) -> str | None:
        return self.mods.get_category_name(game_id, category_id)

    def get_known_games(self) -> list[str]:
        return self.mods.get_known_games()

    def get_all_mods(self, game_id: str) -> list[sqlite3.Row]:
        return self.mods.get_all_mods(game_id)

    def get_mod_user_options(
        self, game_id: str, mod_uid: str | None = None
    ) -> dict[str, dict[str, Any]]:
        return self.mods.get_mod_user_options(game_id, mod_uid)

    def set_active_file(
        self, game_id: str, mod_uid: str, title: str, active_file_name: str
    ) -> None:
        self.mods.set_active_file(game_id, mod_uid, title, active_file_name)

    def delete_mod_user_option(self, game_id: str, mod_uid: str, title: str) -> None:
        self.mods.delete_mod_user_option(game_id, mod_uid, title)

    def cleanup_orphaned_records(self) -> dict[str, int]:
        return self.mods.cleanup_orphaned_records()

    def set_mod_repair_ignored(
        self, game_id: str, mod_uid: str, ignored: bool = True, rel_path: str = "*"
    ) -> None:
        self.mods.set_mod_repair_ignored(game_id, mod_uid, ignored, rel_path=rel_path)

    def is_mod_repair_ignored(self, game_id: str, mod_uid: str, rel_path: str = "*") -> bool:
        return self.mods.is_mod_repair_ignored(game_id, mod_uid, rel_path=rel_path)

    def get_ignored_repairs_map(self, game_id: str) -> dict[str, set[str]]:
        return self.mods.get_ignored_repairs_map(game_id)

    def get_ignored_repairs(self, game_id: str) -> set[str]:
        return self.mods.get_ignored_repairs(game_id)

    def delete_mod_repair_ignored(self, game_id: str, mod_uid: str) -> None:
        self.mods.delete_mod_repair_ignored(game_id, mod_uid)

    def reset_mods_db(self, game_id: str | None = None) -> None:
        self.mods.reset_mods_db(game_id)

    # -------------------------------------------------------------------------
    # Requirements & Dependencies Operations (Delegated to RequirementsRepository)
    # -------------------------------------------------------------------------

    def save_mod_requirements(
        self,
        game_id: str,
        mod_uid: str,
        requirements: list[dict[str, Any]],
        dlc_reqs: list[dict[str, Any]] | None = None,
        *,
        clear_overrides: bool = False,
    ) -> None:
        self.requirements.save_mod_requirements(
            game_id, mod_uid, requirements, dlc_reqs, clear_overrides=clear_overrides
        )

    def has_mod_requirements_synced(self, game_id: str, mod_uid: str) -> bool:
        return self.requirements.has_mod_requirements_synced(game_id, mod_uid)

    def get_synced_mod_uids(self, game_id: str, mod_uids: list[str] | None = None) -> set[str]:
        return self.requirements.get_synced_mod_uids(game_id, mod_uids)

    def get_mod_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        return self.requirements.get_mod_requirements(game_id, mod_uid)

    def get_mod_dlc_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        return self.requirements.get_mod_dlc_requirements(game_id, mod_uid)

    def set_requirement_override(
        self,
        game_id: str,
        mod_uid: str,
        req_mod_uid: str,
        is_ignored: bool = False,
        is_optional: bool | None = None,
        replacement_mod_uid: str | None = None,
        replacement_mod_name: str | None = None,
    ) -> None:
        self.requirements.set_requirement_override(
            game_id,
            mod_uid,
            req_mod_uid,
            is_ignored,
            is_optional,
            replacement_mod_uid,
            replacement_mod_name,
        )

    def delete_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        self.requirements.delete_requirement(game_id, mod_uid, req_mod_uid)

    def set_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        target_mod_uid: str,
        target_mod_name: str = "",
        is_global: bool = True,
        scoped_mod_uid: str = "",
        notes: str = "",
    ) -> None:
        self.requirements.set_dependency_alias(
            game_id,
            source_mod_uid,
            target_mod_uid,
            target_mod_name,
            is_global,
            scoped_mod_uid,
            notes,
        )

    def get_dependency_aliases(
        self, game_id: str, scoped_mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        return self.requirements.get_dependency_aliases(game_id, scoped_mod_uid)

    def remove_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        is_global: bool = True,
        scoped_mod_uid: str = "",
        target_mod_uid: str | None = None,
    ) -> None:
        self.requirements.remove_dependency_alias(
            game_id, source_mod_uid, is_global, scoped_mod_uid, target_mod_uid
        )

    def get_aliases_for_target(self, game_id: str, target_mod_uid: str) -> list[dict[str, Any]]:
        return self.requirements.get_aliases_for_target(game_id, target_mod_uid)

    def add_custom_mod_requirement(
        self,
        game_id: str,
        mod_uid: str,
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        self.requirements.add_custom_mod_requirement(
            game_id, mod_uid, req_mod_uid, req_mod_name, notes, url, is_optional
        )

    def add_custom_mod_requirements_batch(
        self,
        game_id: str,
        mod_uids: list[str],
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        self.requirements.add_custom_mod_requirements_batch(
            game_id, mod_uids, req_mod_uid, req_mod_name, notes, url, is_optional
        )

    def get_all_unresolved_external_requirements(self, game_id: str) -> list[dict[str, Any]]:
        return self.requirements.get_all_unresolved_external_requirements(game_id)

    def remove_custom_mod_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        self.requirements.remove_custom_mod_requirement(game_id, mod_uid, req_mod_uid)

    def get_custom_mod_requirements(
        self, game_id: str, mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        return self.requirements.get_custom_mod_requirements(game_id, mod_uid)

    def set_framework_override(self, game_id: str, mod_uid: str, tier: bool | int | str) -> None:
        self.requirements.set_framework_override(game_id, mod_uid, tier)

    def get_framework_overrides(self, game_id: str) -> dict[str, int]:
        return self.requirements.get_framework_overrides(game_id)

    def remove_framework_override(self, game_id: str, mod_uid: str) -> None:
        self.requirements.remove_framework_override(game_id, mod_uid)

    def get_requirement_overrides(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        return self.requirements.get_requirement_overrides(game_id, mod_uid)

    def get_dependents_for_mod(self, game_id: str, req_mod_uid: str) -> list[dict[str, Any]]:
        return self.requirements.get_dependents_for_mod(game_id, req_mod_uid)

    def get_dependents_for_mods_batch(
        self, game_id: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        return self.requirements.get_dependents_for_mods_batch(game_id, req_mod_uids)

    def clear_mod_requirement_overrides(self, game_id: str, mod_uid: str) -> None:
        self.requirements.clear_mod_requirement_overrides(game_id, mod_uid)

    def delete_mod_requirements(self, game_id: str, mod_uid: str) -> None:
        self.requirements.delete_mod_requirements(game_id, mod_uid)

    def delete_mod_requirements_batch(self, game_id: str, mod_uids: list[str]) -> None:
        self.requirements.delete_mod_requirements_batch(game_id, mod_uids)

    def get_all_requirements_for_game(self, game_id: str) -> list[dict[str, Any]]:

        return self.requirements.get_all_requirements_for_game(game_id)

    def get_all_requirement_overrides_for_game(
        self, game_id: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        return self.requirements.get_all_requirement_overrides_for_game(game_id)

    def reset_dependency_db(self, game_id: str | None = None) -> None:
        self.requirements.reset_dependency_db(game_id)

    def reset_entire_db(self, game_id: str | None = None) -> None:
        self.mods.reset_entire_db(game_id)
        self.requirements.reset_dependency_db(game_id)

    def prune_game(self, game_id: str) -> None:
        """Permanently delete all records for a single game."""
        game_id = normalize_game_domain(game_id)
        self.mods.maintenance.delete_game_records(game_id)

    def mark_deployed_mods_disabled(self, game_id: str) -> None:
        """Downgrade deployed mod statuses to Disabled for a game."""
        self.mods.maintenance.mark_deployed_mods_disabled(game_id)

    def cleanup_zombie_records(self, game_id: str) -> dict[str, int]:
        return self.requirements.cleanup_zombie_records(game_id)

    # -------------------------------------------------------------------------
    # Tags Operations (Delegated to TagsRepository)
    # -------------------------------------------------------------------------

    def create_tag(
        self,
        game_id: str,
        name: str,
        color: str = "#3584e4",
        description: str = "",
        is_hidden: bool | int = False,
        is_system: bool | int = False,
    ) -> str:
        return self.tags.create_tag(game_id, name, color, description, is_hidden, is_system)

    def ensure_system_tag(
        self,
        game_id: str,
        tag_id: str,
        name: str,
        color: str = "#e01b24",
        description: str = "",
    ) -> None:
        self.tags.ensure_system_tag(game_id, tag_id, name, color, description)

    def update_tag(
        self,
        game_id: str,
        tag_id: str,
        name: str | None = None,
        color: str | None = None,
        description: str | None = None,
        is_hidden: bool | int | None = None,
    ) -> None:
        self.tags.update_tag(game_id, tag_id, name, color, description, is_hidden)

    def delete_tag(self, game_id: str, tag_id: str) -> None:
        self.tags.delete_tag(game_id, tag_id)

    def get_tags(self, game_id: str, include_internal: bool = False) -> list[sqlite3.Row]:
        return self.tags.get_tags(game_id, include_internal=include_internal)

    def ensure_troubleshooting_tags(self, game_id: str) -> None:
        self.tags.ensure_troubleshooting_tags(game_id)

    def add_mod_tag(self, game_id: str, mod_uid: str, tag_id: str) -> None:
        self.tags.add_mod_tag(game_id, str(mod_uid), tag_id)

    def add_mod_tags_batch(self, game_id: str, mod_uids: list[str], tag_id: str) -> None:
        self.tags.add_mod_tags_batch(game_id, mod_uids, tag_id)

    def remove_mod_tag(self, game_id: str, mod_uid: str, tag_id: str) -> None:
        self.tags.remove_mod_tag(game_id, str(mod_uid), tag_id)

    def remove_mod_tags_batch(self, game_id: str, mod_uids: list[str], tag_id: str) -> None:
        self.tags.remove_mod_tags_batch(game_id, mod_uids, tag_id)

    def get_tags_for_mod(
        self, game_id: str, mod_uid: str, include_internal: bool = False
    ) -> list[sqlite3.Row]:
        return self.tags.get_tags_for_mod(game_id, str(mod_uid), include_internal=include_internal)

    def get_all_mod_tags_for_game(
        self, game_id: str, include_internal: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        return self.tags.get_all_mod_tags_for_game(game_id, include_internal=include_internal)

    # -------------------------------------------------------------------------
    # Cleanup & Garbage Collection Operations (Delegated to CleanupRepository)
    # -------------------------------------------------------------------------

    def enqueue_cleanup(
        self,
        game_id: str,
        item_type: str,
        payload: dict[str, Any],
        mod_uid: str | None = None,
    ) -> int:
        return self.cleanup.enqueue_cleanup(game_id, item_type, payload, mod_uid)

    def get_pending_cleanups(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.cleanup.get_pending_cleanups(limit)

    def get_cleanup_item(self, item_id: int) -> dict[str, Any] | None:
        return self.cleanup.get_cleanup_item(item_id)

    def mark_cleanup_status(
        self,
        item_id: int,
        status: str,
        error_message: str | None = None,
        error_msg: str | None = None,
    ) -> None:
        self.cleanup.mark_cleanup_status(
            item_id, status, error_message=error_message, error_msg=error_msg
        )

    def delete_cleanup_item(self, item_id: int) -> None:
        self.cleanup.delete_cleanup_item(item_id)

    def delete_cleanup_items_batch(self, item_ids: list[int]) -> None:
        self.cleanup.delete_cleanup_items_batch(item_ids)

    def delete_all_mod_subsidiary_records(self, game_id: str, mod_uid: str) -> dict[str, int]:
        return self.cleanup.delete_all_mod_subsidiary_records(game_id, mod_uid)

    # -------------------------------------------------------------------------
    # Activity Feed Operations (Delegated to ActivityFeedRepository)
    # -------------------------------------------------------------------------

    def record_activities(self, activities: list[dict[str, Any]]) -> int:
        return self.activity_feed.record_activities(activities)

    def get_activity_feed(self, game_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        return self.activity_feed.get_active_feed(game_id, limit)

    def get_activity_unread_count(self, game_id: str) -> int:
        return self.activity_feed.get_unread_count(game_id)

    def get_known_activity_keys(self, game_id: str) -> set[tuple[str, str]]:
        return self.activity_feed.get_known_activity_keys(game_id)

    def dismiss_activity(self, activity_uid: str) -> bool:
        return self.activity_feed.dismiss_activity(activity_uid)

    def dismiss_activities(self, activity_uids: list[str] | set[str]) -> int:
        return self.activity_feed.dismiss_activities(activity_uids)

    def dismiss_all_activities(self, game_id: str) -> int:
        return self.activity_feed.dismiss_all_activities(game_id)

    def delete_activities(self, activity_uids: list[str] | set[str]) -> int:
        return self.activity_feed.delete_activities(activity_uids)

    # Overwrite rules (Conflict Resolution)
    def set_mod_overwrite(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
    ) -> None:
        self.overwrites.set_mod_overwrite(
            game_id, profile_id, dominant_mod_uid, subordinate_mod_uid
        )

    def remove_mod_overwrite(
        self,
        game_id: str,
        profile_id: str,
        dominant_mod_uid: str,
        subordinate_mod_uid: str,
    ) -> bool:
        return self.overwrites.remove_mod_overwrite(
            game_id, profile_id, dominant_mod_uid, subordinate_mod_uid
        )

    def get_mod_overwrites(
        self,
        game_id: str,
        profile_id: str,
    ) -> list[sqlite3.Row]:
        return self.overwrites.get_mod_overwrites(game_id, profile_id)

    # ---------------------------------------------------------
    # Staging Recipes Repository Facades
    # ---------------------------------------------------------

    def save_staging_recipe(self, recipe: StagingRecipe) -> None:
        """Persist or update a staging recipe."""
        self.recipes.save_recipe(recipe)

    def get_staging_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> StagingRecipe | None:
        """Fetch an exact parent/profile/variant staging recipe."""
        return self.recipes.get_recipe(game_id, mod_uid, profile_id, variant_key)

    def resolve_staging_recipe(
        self,
        game_id: str,
        mod_uid: str,
        profile_id: str = "",
        title: str = "",
        file_name: str = "",
    ) -> StagingRecipe | None:
        """Resolve effective staging recipe, checking profile-specific override first."""
        return self.recipes.resolve_active_recipe(
            game_id, str(mod_uid), profile_id=profile_id, title=title, file_name=file_name
        )

    def delete_staging_recipe(
        self, game_id: str, mod_uid: str, profile_id: str = "", variant_key: str = ""
    ) -> bool:
        """Delete an exact staging recipe."""
        return self.recipes.delete_recipe(game_id, mod_uid, profile_id, variant_key)

    def delete_all_mod_staging_recipes(self, game_id: str, mod_uid: str) -> int:
        """Delete all staging recipes (global + profile overrides) for a mod."""
        return self.recipes.delete_all_mod_recipes(game_id, str(mod_uid))

    def get_dominant_mod(
        self,
        game_id: str,
        profile_id: str,
        mod_a: str | Sequence[str],
        mod_b: str | None = None,
    ) -> str | None:
        return self.overwrites.get_dominant_mod(game_id, profile_id, mod_a, mod_b)
