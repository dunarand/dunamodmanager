"""Repository for local mod files tracking, active versions, and installed summaries."""

import logging
import threading
from collections.abc import Iterable
from functools import partial
from typing import Any
from weakref import WeakSet

from dunamodmanager.core.cache.memory_cache import MemoryCache
from dunamodmanager.core.db.connection import (
    ConnectionManager,
    ConnectionSource,
    after_commit,
    connection_cache_scope,
)
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain

logger = logging.getLogger(__name__)


class LocalFilesRepo:
    """Handles CRUD operations for local files, user options, and mod installation summaries."""

    _instances: WeakSet["LocalFilesRepo"] = WeakSet()
    _instances_lock = threading.Lock()

    def __init__(
        self, connection_mgr: ConnectionManager, memory_cache: MemoryCache | None = None
    ) -> None:
        self.conn_mgr = connection_mgr
        self.memory_cache = (
            memory_cache
            if memory_cache is not None
            else MemoryCache(max_items=500, default_ttl_sec=60.0)
        )

        with self._instances_lock:
            self._instances.add(self)

    @classmethod
    def _clear_scope_cache(
        cls, connection_mgr: ConnectionSource, game_id: str | None = None
    ) -> None:
        scope = connection_cache_scope(connection_mgr)
        with cls._instances_lock:
            caches = [
                repo.memory_cache
                for repo in cls._instances
                if connection_cache_scope(repo.conn_mgr) == scope
            ]
        if game_id is None:
            for cache in caches:
                cache.clear()
            return
        keys = {k for k in (game_id, normalize_game_domain(game_id)) if k}
        for cache in caches:
            for key in keys:
                cache.delete(f"mod_summaries:{key}")
                cache.delete(f"loadout_metrics:{key}")

    @classmethod
    def invalidate_for_connection(
        cls, connection_mgr: ConnectionSource, game_id: str | None = None
    ) -> None:
        """Evict cached summaries and metrics for a database scope after commit."""
        after_commit(connection_mgr, partial(cls._clear_scope_cache, connection_mgr, game_id))

    @classmethod
    def clear_cached_loadouts(cls, connection_mgr: ConnectionSource) -> None:
        """Evict all cached summaries and metrics for a database scope after commit."""
        cls.invalidate_for_connection(connection_mgr)

    def invalidate_game_cache(self, game_id: str) -> None:
        """Invalidate scoped memory cache entries for both raw game_id and canonical domain."""
        self.invalidate_for_connection(self.conn_mgr, game_id)

    def save_local_file(
        self,
        game_id: str,
        mod_uid: str,
        file_name: str,
        status: str | ModStatus = ModStatus.DOWNLOADED,
    ) -> None:
        """Register a file without overwriting its existing status or parent identity."""
        self.save_local_files_batch([(game_id, mod_uid, file_name, str(status))])

    def save_local_files_batch(self, records: list[tuple[str, str, str, str]]) -> None:
        """Register files atomically; reject collisions with a different parent UUID."""
        if not records:
            return
        with self.conn_mgr.get_connection() as conn:
            for game_id, mod_uid, file_name, status in records:
                conn.execute(
                    "INSERT INTO local_files (game_id, mod_uid, file_name, status) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(game_id, file_name) DO NOTHING",
                    (game_id, mod_uid, file_name, status),
                )
                row = conn.execute(
                    "SELECT mod_uid FROM local_files WHERE game_id = ? AND file_name = ?",
                    (game_id, file_name),
                ).fetchone()
                if row is None or row["mod_uid"] != mod_uid:
                    raise ValueError("Local filename already belongs to a different mod")
        for game_id in {record[0] for record in records}:
            self.invalidate_game_cache(game_id)

    def preserve_previous_selection(self, game_id: str, mod_uid: str, added_file: str) -> None:
        """Pin the original archive when adding a second file before the first scan."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "INSERT INTO mod_user_options (game_id, mod_uid, title, active_file_name) "
                "SELECT l.game_id, l.mod_uid, m.name, MIN(l.file_name) FROM local_files l "
                "JOIN mod_metadata m ON m.mod_uid = l.mod_uid AND m.game_id = l.game_id "
                "WHERE l.game_id = ? AND l.mod_uid = ? AND l.file_name != ? AND m.name IS NOT NULL "
                "GROUP BY l.game_id, l.mod_uid, m.name HAVING COUNT(*) = 1 "
                "ON CONFLICT(game_id, mod_uid, title) DO NOTHING",
                (game_id, mod_uid, added_file),
            )
        self.invalidate_game_cache(game_id)

    def set_local_version(self, game_id: str, mod_uid: str, file_name: str, version: str) -> None:
        """Label an owned file independently of resettable download history."""
        if not version.strip():
            raise ValueError("A local version is required")
        with self.conn_mgr.get_connection() as conn:
            updated = conn.execute(
                "UPDATE local_files SET local_version = ? "
                "WHERE game_id = ? AND mod_uid = ? AND file_name = ?",
                (version.strip(), game_id, mod_uid, file_name),
            )
            if updated.rowcount != 1:
                raise ValueError("Local file no longer belongs to this mod")
        self.invalidate_game_cache(game_id)

    def update_local_file_status(
        self,
        game_id: str,
        file_name: str,
        status: str | ModStatus,
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        """Update a known file; never invent an empty or upstream parent identifier."""
        self.update_local_files_status_batch(
            game_id, [(file_name, status)], sync_profile_id, sync_profile_states
        )

    def update_local_files_status_batch(
        self,
        game_id: str,
        updates: list[tuple[str, str | ModStatus]],
        sync_profile_id: str | None = None,
        sync_profile_states: bool = True,
    ) -> None:
        """Update files/profile state atomically, failing on unknown or ambiguous owners."""
        if not updates:
            return
        with self.conn_mgr.get_connection() as conn:
            active_pid = sync_profile_id
            if sync_profile_states and active_pid is None:
                profile = conn.execute(
                    "SELECT profile_id FROM mod_profiles WHERE game_id = ? AND is_active = 1",
                    (game_id,),
                ).fetchone()
                active_pid = profile["profile_id"] if profile else None
            for file_name, status in updates:
                existing = conn.execute(
                    "SELECT mod_uid FROM local_files WHERE game_id = ? AND file_name = ?",
                    (game_id, file_name),
                ).fetchone()
                if existing:
                    mod_uid = existing["mod_uid"]
                else:
                    owners = conn.execute(
                        "SELECT mod_uid FROM mod_user_options "
                        "WHERE game_id = ? AND active_file_name = ? "
                        "UNION SELECT mod_uid FROM downloaded_archives "
                        "WHERE game_id = ? AND file_name = ? "
                        "AND COALESCE(status, 'Completed') = 'Completed'",
                        (game_id, file_name, game_id, file_name),
                    ).fetchall()
                    if not owners:
                        raise KeyError(file_name)
                    if len(owners) != 1:
                        raise ValueError("Archive filename has multiple mod owners")
                    mod_uid = owners[0]["mod_uid"]
                conn.execute(
                    "INSERT INTO local_files (game_id, mod_uid, file_name, status) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(game_id, file_name) DO UPDATE SET status = excluded.status",
                    (game_id, mod_uid, file_name, str(status)),
                )
                if sync_profile_states and active_pid:
                    conn.execute(
                        "INSERT INTO mod_profile_states "
                        "(game_id, profile_id, mod_uid, file_name, status) VALUES (?, ?, ?, ?, ?) "
                        "ON CONFLICT(game_id, profile_id, file_name) DO UPDATE SET "
                        "status = excluded.status, mod_uid = excluded.mod_uid",
                        (game_id, active_pid, mod_uid, file_name, str(status)),
                    )
        self.invalidate_game_cache(game_id)

    def get_local_file_status(self, game_id: str, file_name: str) -> str:
        """Get the status of a local file."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT status FROM local_files WHERE game_id = ? AND file_name = ?",
                (game_id, file_name),
            )
            row = cur.fetchone()
            return row["status"] if row else ModStatus.DOWNLOADED

    def get_existing_local_files(self, game_id: str, file_names: Iterable[str]) -> set[str]:
        """Return the subset of file_names that currently have a row in local_files."""
        unique_names = sorted({name for name in file_names if name})
        if not unique_names:
            return set()
        found: set[str] = set()
        chunk_size = 500
        with self.conn_mgr.get_connection() as conn:
            for i in range(0, len(unique_names), chunk_size):
                chunk = unique_names[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT file_name FROM local_files "
                    f"WHERE game_id = ? AND file_name IN ({placeholders})",
                    [game_id, *chunk],
                ).fetchall()
                found.update(str(row["file_name"]) for row in rows)
        return found

    def delete_local_files_batch(self, game_id: str, file_names: list[str]) -> None:
        """Delete multiple local file records in a single atomic transaction."""
        if not file_names:
            return
        chunk_size = 500
        with self.conn_mgr.get_connection() as conn:
            for i in range(0, len(file_names), chunk_size):
                chunk = file_names[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM local_files WHERE game_id = ? AND file_name IN ({placeholders})",
                    [game_id, *chunk],
                )
        self.invalidate_game_cache(game_id)

    def delete_local_file(self, game_id: str, file_name: str) -> None:
        """Delete a local file record."""
        self.delete_local_files_batch(game_id, [file_name])

    def delete_local_file_by_name(self, game_id: str, file_name: str) -> None:
        """Delete a local file record by filename."""
        self.delete_local_file(game_id, file_name)

    def count_local_files_for_mod(self, game_id: str, mod_uid: str) -> int:
        """Count the number of distinct local files associated with a mod."""
        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(
                "SELECT COUNT(*) FROM local_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, str(mod_uid)),
            )
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def get_installed_mod_summaries(self, game_id: str) -> list[dict[str, Any]]:
        """Get local mod IDs, titles, and active statuses from database in a single query."""
        domain = normalize_game_domain(game_id)
        cache_key = f"mod_summaries:{domain}"
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                cached = self.memory_cache.get(cache_key)
                if cached is not None:
                    return cached
            cur = conn.execute(
                """
                SELECT
                    lf.mod_uid,
                    CASE
                        WHEN SUM(CASE WHEN lf.status = 'Active Tool' THEN 1 ELSE 0 END) > 0
                            THEN 'Active Tool'
                        WHEN SUM(CASE WHEN lf.status = 'Enabled' THEN 1 ELSE 0 END) > 0
                            THEN 'Enabled'
                        WHEN SUM(
                            CASE WHEN lf.status IN ('Disabled', 'Staged') THEN 1 ELSE 0 END
                        ) > 0
                            THEN 'Disabled'
                        ELSE 'Downloaded'
                    END AS status,
                    COALESCE(MAX(mm.name), MAX(muo.title), '') AS title,
                    COALESCE(MAX(gc.name), '') AS category_name,
                    MAX(mi.provider_mod_id) AS provider_mod_id,
                    MAX(mi.source) AS source
                FROM local_files lf
                LEFT JOIN mod_metadata mm
                    ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                LEFT JOIN mod_identities mi
                    ON lf.game_id = mi.game_domain AND lf.mod_uid = mi.mod_uid
                LEFT JOIN mod_user_options muo
                    ON lf.game_id = muo.game_id AND lf.mod_uid = muo.mod_uid
                LEFT JOIN game_categories gc
                    ON mm.game_id = gc.game_id AND mm.category_id = gc.category_id
                WHERE lf.game_id = ? AND lf.mod_uid != ''
                GROUP BY lf.mod_uid
                """,
                (domain,),
            )
            res = [dict(r) for r in cur.fetchall()]

            if not conn.in_transaction:
                self.memory_cache.set(cache_key, res)
            return res

    def get_local_file_candidates(self, game_id: str) -> list[dict[str, Any]]:
        """Return component-level local file rows enriched with metadata and provider identity."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    lf.mod_uid,
                    lf.file_name,
                    lf.status,
                    COALESCE(mm.name, muo.title, '') AS title,
                    COALESCE(gc.name, '') AS category_name,
                    mi.provider_mod_id AS provider_mod_id,
                    mi.source AS source,
                    (
                        SELECT da.file_id
                        FROM downloaded_archives da
                        WHERE da.game_id = lf.game_id
                            AND da.mod_uid = lf.mod_uid
                            AND da.file_name = lf.file_name
                            AND COALESCE(da.status, 'Completed') = 'Completed'
                        LIMIT 1
                    ) AS file_id
                FROM local_files lf
                LEFT JOIN mod_metadata mm
                    ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                LEFT JOIN mod_identities mi
                    ON lf.game_id = mi.game_domain AND lf.mod_uid = mi.mod_uid
                LEFT JOIN mod_user_options muo
                    ON lf.game_id = muo.game_id AND lf.mod_uid = muo.mod_uid
                    AND lf.file_name = muo.active_file_name
                LEFT JOIN game_categories gc
                    ON mm.game_id = gc.game_id AND mm.category_id = gc.category_id
                WHERE lf.game_id = ? AND lf.mod_uid != ''
                ORDER BY lf.mod_uid, lf.file_name
                """,
                (domain,),
            )
            return [dict(r) for r in cur.fetchall()]

    def get_game_loadout_metrics(self, game_id: str) -> dict[str, int]:
        """Get canonical loadout and file counts for a game loadout.

        Queries mod_user_options joined with local_files by active_file_name.
        Returns a dictionary with keys:
          - total_mods
          - enabled_mods
          - disabled_mods
          - active_tools
          - downloaded_mods
          - total_files
          - total_nexus_mods
        """
        domain = normalize_game_domain(game_id)
        cache_key = f"loadout_metrics:{domain}"
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                cached = self.memory_cache.get(cache_key)
                if cached is not None:
                    return cached
            cur_files = conn.execute(
                "SELECT COUNT(*) AS total_files FROM local_files WHERE game_id = ?",
                (domain,),
            )
            files_row = cur_files.fetchone()
            total_files = int(files_row["total_files"] if files_row else 0)

            cur = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_mods,
                    COUNT(DISTINCT muo.mod_uid) AS total_nexus_mods,
                    COUNT(CASE WHEN lf.status = 'Enabled' THEN 1 END) AS enabled_mods,
                    COUNT(CASE WHEN lf.status = 'Active Tool' THEN 1 END) AS active_tools,
                    COUNT(
                        CASE WHEN lf.status IN ('Disabled', 'Staged') THEN 1 END
                    ) AS disabled_mods,
                    COUNT(
                        CASE WHEN lf.status IS NULL OR lf.status = 'Downloaded' THEN 1 END
                    ) AS downloaded_mods
                FROM mod_user_options muo
                LEFT JOIN local_files lf
                    ON muo.game_id = lf.game_id AND muo.active_file_name = lf.file_name
                WHERE muo.game_id = ?
                """,
                (domain,),
            )
            row = cur.fetchone()
            total_mods = int(row["total_mods"] if row else 0)

            if total_mods == 0 and total_files > 0:
                cur_fallback = conn.execute(
                    """
                    SELECT
                        COUNT(DISTINCT mod_uid) AS total_mods,
                        COUNT(DISTINCT mod_uid) AS total_nexus_mods,
                        COUNT(
                            DISTINCT CASE WHEN status = 'Enabled' THEN mod_uid END
                        ) AS enabled_mods,
                        COUNT(
                            DISTINCT CASE WHEN status = 'Active Tool' THEN mod_uid END
                        ) AS active_tools,
                        COUNT(
                            DISTINCT CASE WHEN status IN ('Disabled', 'Staged') THEN mod_uid END
                        ) AS disabled_mods,
                        COUNT(
                            DISTINCT CASE WHEN status = 'Downloaded' THEN mod_uid END
                        ) AS downloaded_mods
                    FROM local_files
                    WHERE game_id = ?
                    """,
                    (domain,),
                )
                fb_row = cur_fallback.fetchone()
                if fb_row:
                    res = {
                        "total_mods": int(fb_row["total_mods"] or 0),
                        "total_nexus_mods": int(fb_row["total_nexus_mods"] or 0),
                        "enabled_mods": int(fb_row["enabled_mods"] or 0),
                        "active_tools": int(fb_row["active_tools"] or 0),
                        "disabled_mods": int(fb_row["disabled_mods"] or 0),
                        "downloaded_mods": int(fb_row["downloaded_mods"] or 0),
                        "total_files": total_files,
                    }
                    if not conn.in_transaction:
                        self.memory_cache.set(cache_key, res)
                    return res

            res = {
                "total_mods": total_mods,
                "total_nexus_mods": int(row["total_nexus_mods"] if row else 0),
                "enabled_mods": int(row["enabled_mods"] if row else 0),
                "active_tools": int(row["active_tools"] if row else 0),
                "disabled_mods": int(row["disabled_mods"] if row else 0),
                "downloaded_mods": int(row["downloaded_mods"] if row else 0),
                "total_files": total_files,
            }
            if not conn.in_transaction:
                self.memory_cache.set(cache_key, res)
            return res

    def get_mod_user_options(
        self, game_id: str, mod_uid: str | None = None
    ) -> dict[str, dict[str, Any]]:
        """Get all user options for a game, keyed by f'{mod_uid}_{title}'."""
        options: dict[str, dict[str, Any]] = {}
        query = "SELECT mod_uid, title, active_file_name FROM mod_user_options WHERE game_id = ?"
        params = [game_id]
        if mod_uid is not None:
            query += " AND mod_uid = ?"
            params.append(mod_uid)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(query, params)
            for row in cur.fetchall():
                key = f"{row['mod_uid']}_{row['title']}"
                options[key] = {
                    "mod_uid": row["mod_uid"],
                    "title": row["title"],
                    "active_file_name": row["active_file_name"],
                    "tags": None,
                }
        return options

    def set_active_file(
        self, game_id: str, mod_uid: str, title: str, active_file_name: str
    ) -> None:
        """Set the active file version for a mod."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM mod_user_options
                WHERE game_id = ? AND mod_uid = ? AND active_file_name = ? AND title != ?
                """,
                (game_id, mod_uid, active_file_name, title),
            )
            conn.execute(
                """
                INSERT INTO mod_user_options (
                    game_id, mod_uid, title, active_file_name
                )
                VALUES (?, ?, ?, ?)
                ON CONFLICT(game_id, mod_uid, title) DO UPDATE SET
                    active_file_name=excluded.active_file_name
                """,
                (game_id, mod_uid, title, active_file_name),
            )
        self.invalidate_game_cache(game_id)

    def delete_mod_user_option(self, game_id: str, mod_uid: str, title: str) -> None:
        """Delete user options for a specific mod title/variant."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_user_options WHERE game_id = ? AND mod_uid = ? AND title = ?",
                (game_id, mod_uid, title),
            )
        self.invalidate_game_cache(game_id)
