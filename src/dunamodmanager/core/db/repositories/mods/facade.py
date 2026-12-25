"""Composite facade coordinating mods submodules."""

import sqlite3
from collections.abc import Iterable
from typing import Any

from dunamodmanager.core.cache.memory_cache import MemoryCache
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.mods.download_history_repo import DownloadHistoryRepo
from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.db.repositories.mods.maintenance_repo import ModMaintenanceRepo
from dunamodmanager.core.db.repositories.mods.metadata_repo import ModMetadataRepo
from dunamodmanager.core.models.enums import ModStatus


class ModsRepository:
    """Handles CRUD operations for mod files, metadata, categories, and download history."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr
        self.memory_cache = MemoryCache(max_items=500, default_ttl_sec=60.0)
        self.metadata = ModMetadataRepo(connection_mgr)
        self.local_files = LocalFilesRepo(connection_mgr, self.memory_cache)
        self.download_history = DownloadHistoryRepo(connection_mgr)
        self.maintenance = ModMaintenanceRepo(connection_mgr)

    # Local Files Operations
    def save_local_file(
        self,
        game_id: str,
        mod_uid: str,
        file_name: str,
        status: str = "Downloaded",
    ) -> None:
        """Save a local file record."""
        self.local_files.save_local_file(game_id, mod_uid, file_name, status)

    def save_local_files_batch(
        self,
        records: list[tuple[str, str, str, str]],
    ) -> None:
        """Save multiple local file records in a single transaction."""
        self.local_files.save_local_files_batch(records)

    def update_local_file_status(
        self,
        game_id: str,
        file_name: str,
        status: str,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        """Update the status of a local file."""
        self.local_files.update_local_file_status(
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
        """Update the status of multiple local files in a single atomic transaction."""
        self.local_files.update_local_files_status_batch(
            game_id,
            updates,
            sync_profile_id=sync_profile_id,
            sync_profile_states=sync_profile_states,
        )

    def get_local_file_status(self, game_id: str, file_name: str) -> str:
        """Get the status of a local file."""
        return self.local_files.get_local_file_status(game_id, file_name)

    def get_existing_local_files(self, game_id: str, file_names: Iterable[str]) -> set[str]:
        """Return the subset of file_names that currently have a row in local_files."""
        return self.local_files.get_existing_local_files(game_id, file_names)

    def delete_local_file(self, game_id: str, file_name: str) -> None:
        """Delete a local file record."""
        self.local_files.delete_local_file(game_id, file_name)

    def delete_local_files_batch(self, game_id: str, file_names: list[str]) -> None:
        """Delete multiple local file records in an atomic transaction."""
        self.local_files.delete_local_files_batch(game_id, file_names)

    def delete_local_file_by_name(self, game_id: str, file_name: str) -> None:
        """Delete a local file record by filename."""
        self.local_files.delete_local_file_by_name(game_id, file_name)

    def count_local_files_for_mod(self, game_id: str, mod_uid: str) -> int:
        """Count the number of distinct local files associated with a mod."""
        return self.local_files.count_local_files_for_mod(game_id, mod_uid)

    def get_installed_mod_summaries(self, game_id: str) -> list[dict[str, Any]]:
        """Get local mod IDs, titles, and active statuses from database in a single query."""
        return self.local_files.get_installed_mod_summaries(game_id)

    def get_local_file_candidates(self, game_id: str) -> list[dict[str, Any]]:
        """Return component-level local file rows enriched with metadata and provider identity."""
        return self.local_files.get_local_file_candidates(game_id)

    def get_game_loadout_metrics(self, game_id: str) -> dict[str, int]:
        """Get canonical loadout and file counts for a game loadout."""
        return self.local_files.get_game_loadout_metrics(game_id)

    def get_mod_user_options(
        self, game_id: str, mod_uid: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Get all user options for a game, keyed by f'{mod_uid}_{title}'."""
        return self.local_files.get_mod_user_options(game_id, mod_uid)

    def set_active_file(
        self, game_id: str, mod_uid: str, title: str, active_file_name: str
    ) -> None:
        """Set the active file version for a mod."""
        self.local_files.set_active_file(game_id, mod_uid, title, active_file_name)

    def delete_mod_user_option(self, game_id: str, mod_uid: str, title: str) -> None:
        """Delete user options for a specific mod title/variant."""
        self.local_files.delete_mod_user_option(game_id, mod_uid, title)

    # Download History Operations
    def delete_downloaded_archive_by_name(
        self,
        game_id: str,
        file_name: str,
        mod_uid: str | None = None,
        file_id: str | None = None,
    ) -> None:
        """Delete a downloaded archive record by its filename, optionally scoped by identity."""
        self.download_history.delete_downloaded_archive_by_name(
            game_id, file_name, mod_uid=mod_uid, file_id=file_id
        )

    def update_archive_status_by_name(
        self,
        game_id: str,
        file_name: str,
        status: str,
        *,
        mod_uid: str | None = None,
        file_id: str | None = None,
    ) -> int:
        """Update status on downloaded_archives rows matching game and filename."""
        return self.download_history.update_archive_status_by_name(
            game_id, file_name, status, mod_uid=mod_uid, file_id=file_id
        )

    def get_archive_records_by_name(self, game_id: str, file_name: str) -> list[sqlite3.Row]:
        """Return downloaded_archives records matching game and filename."""
        return self.download_history.get_archive_records_by_name(game_id, file_name)

    def find_archive_records_by_digest(
        self, game_id: str, file_size: int, md5_hash: str
    ) -> list[sqlite3.Row]:
        """Return downloaded_archives records matching exact game, size, and MD5 digest."""
        return self.download_history.find_archive_records_by_digest(game_id, file_size, md5_hash)

    def save_downloaded_archive(
        self,
        game_id: str,
        mod_uid: str,
        file_id: str,
        file_name: str,
        file_size: int,
        md5_hash: str,
        status: str = "Completed",
    ) -> None:
        """Save a record of a downloaded archive."""
        self.download_history.save_downloaded_archive(
            game_id,
            mod_uid,
            file_id,
            file_name,
            file_size,
            md5_hash,
            status,
        )

    def get_download_history(self, limit: int | None = None) -> list[sqlite3.Row]:
        """Fetch history of downloaded archives joined with mod metadata."""
        return self.download_history.get_download_history(limit)

    def get_download_history_stats(self) -> tuple[int, int]:
        """Return total count and total size (bytes) of downloaded archives."""
        return self.download_history.get_download_history_stats()

    def delete_downloaded_archive_by_id(self, game_id: str, mod_uid: str, file_id: str) -> None:
        """Remove a downloaded archive from history by ID."""
        self.download_history.delete_downloaded_archive_by_id(game_id, mod_uid, file_id)

    def reset_download_history(self, game_id: str | None = None) -> None:
        """Reset download history records."""
        self.download_history.reset_download_history(game_id)

    def clear_all_download_history(self) -> None:
        """Clear all records from download history."""
        self.download_history.clear_all_download_history()

    def get_downloaded_archive_filename(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        """Get filename of a downloaded archive if it exists in the DB."""
        return self.download_history.get_downloaded_archive_filename(game_id, mod_uid, file_id)

    def get_file_id_by_filename(self, game_id: str, mod_uid: str, file_name: str) -> str | None:
        """Get file_id of a downloaded archive by its filename."""
        return self.download_history.get_file_id_by_filename(game_id, mod_uid, file_name)

    def is_archive_downloaded(self, game_id: str, mod_uid: str, file_id: str) -> bool:
        """Check if a specific Nexus Mods file is already downloaded."""
        return self.download_history.is_archive_downloaded(game_id, mod_uid, file_id)

    # Mod Metadata & Files Operations
    def save_mod_metadata(self, game_id: str, mod_uid: str, data: dict[str, Any]) -> None:
        """Save or update mod metadata in the database."""
        self.metadata.save_mod_metadata(game_id, mod_uid, data)

    def save_mod_metadata_batch(self, records: list[tuple[str, str, dict[str, Any]]]) -> None:
        """Save or update multiple mod metadata records in a single transaction."""
        self.metadata.save_mod_metadata_batch(records)

    def get_game_categories(self, game_id: str) -> list[tuple[int, str]]:
        """Retrieve all category id and name pairs for a game."""
        return self.metadata.get_game_categories(game_id)

    def delete_mod(self, game_id: str, mod_uid: str) -> None:
        """Delete a mod and all its associated dependency, tag, and update records."""
        self.metadata.delete_mod(game_id, mod_uid)

    def delete_mods_batch(self, game_id: str, mod_uids: list[str]) -> None:
        """Delete multiple mods and all their associated records in an atomic transaction."""
        self.metadata.delete_mods_batch(game_id, mod_uids)

    def get_mod_metadata(self, game_id: str, mod_uid: str) -> sqlite3.Row | None:
        """Retrieve mod metadata from the database."""
        return self.metadata.get_mod_metadata(game_id, mod_uid)

    def get_mod_title(self, game_id: str, mod_uid: str) -> str | None:
        """Get mod title/name from metadata or installed summaries, or return None."""
        meta = self.get_mod_metadata(game_id, mod_uid)
        if meta and meta["name"]:
            return str(meta["name"])
        for s in self.get_installed_mod_summaries(game_id):
            if str(s.get("mod_uid")) == str(mod_uid):
                name = s.get("name") or s.get("title")
                if name:
                    return str(name)
        return None

    def set_mod_adult_status(self, game_id: str, mod_uid: str, is_adult: bool) -> None:
        """Set the adult content flag for a mod in mod_metadata."""
        self.metadata.set_mod_adult_status(game_id, mod_uid, is_adult)

    def is_mod_adult(self, game_id: str, mod_uid: str) -> bool:
        """Check whether a mod is flagged as adult content."""
        return self.metadata.is_mod_adult(game_id, mod_uid)

    def save_mod_files(
        self,
        game_id: str,
        mod_uid: str,
        files_data: list[dict[str, Any]],
        file_updates: list[dict[str, Any]] | None = None,
    ) -> None:
        """Save mod files and their update links into the database."""
        self.metadata.save_mod_files(game_id, mod_uid, files_data, file_updates)

    def get_mod_files_all(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        """Get all files for a mod."""
        return self.metadata.get_mod_files_all(game_id, mod_uid)

    def get_mod_file_updates(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        """Get all file update links for a mod."""
        return self.metadata.get_mod_file_updates(game_id, mod_uid)

    def get_latest_file_in_update_chain(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        """Follow update chain to find latest file_id replacing the given file_id."""
        return self.metadata.get_latest_file_in_update_chain(game_id, mod_uid, file_id)

    def save_categories(self, game_id: str, categories: list[dict[str, Any]]) -> None:
        """Save game categories."""
        self.metadata.save_categories(game_id, categories)

    def get_category_name(self, game_id: str, category_id: int) -> str | None:
        """Get category name by ID."""
        return self.metadata.get_category_name(game_id, category_id)

    def get_known_games(self) -> list[str]:
        """Returns a list of distinct game IDs that have mods."""
        return self.metadata.get_known_games()

    def get_all_mods(self, game_id: str) -> list[sqlite3.Row]:
        """Retrieve all mod metadata for a specific game."""
        return self.metadata.get_all_mods(game_id)

    # Maintenance Operations
    def cleanup_orphaned_records(self) -> dict[str, int]:
        """Clean up orphaned records from the database."""
        return self.maintenance.cleanup_orphaned_records()

    def set_mod_repair_ignored(
        self, game_id: str, mod_uid: str, ignored: bool = True, rel_path: str | None = "*"
    ) -> None:
        """Mark or unmark a mod repair as ignored for a game."""
        self.maintenance.set_mod_repair_ignored(game_id, mod_uid, ignored, rel_path=rel_path)

    def is_mod_repair_ignored(self, game_id: str, mod_uid: str, rel_path: str = "*") -> bool:
        """Check if repair is ignored for a mod."""
        return self.maintenance.is_mod_repair_ignored(game_id, mod_uid, rel_path=rel_path)

    def get_ignored_repairs(self, game_id: str) -> set[str]:
        """Get set of all ignored mod_uids for a game."""
        return self.maintenance.get_ignored_repairs(game_id)

    def get_ignored_repairs_map(self, game_id: str) -> dict[str, set[str]]:
        """Get mapping of mod_uid -> set of ignored file paths for a game."""
        return self.maintenance.get_ignored_repairs_map(game_id)

    def delete_mod_repair_ignored(self, game_id: str, mod_uid: str) -> None:
        """Remove a mod from the ignored repairs table."""
        self.maintenance.delete_mod_repair_ignored(game_id, mod_uid)

    def reset_mods_db(self, game_id: str | None = None) -> None:
        """Clear unused mod cache and category names."""
        self.maintenance.reset_mods_db(game_id)

    def reset_entire_db(self, game_id: str | None = None) -> None:
        """Reset all application database tables for a specific game or globally."""
        self.maintenance.reset_entire_db(game_id)
