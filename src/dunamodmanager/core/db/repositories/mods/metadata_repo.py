"""Repository for mod metadata, files, update chains, and categories."""

import logging
import sqlite3
import threading
from collections.abc import Callable, Sequence
from typing import Any

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
from dunamodmanager.core.models.mod_identity import normalize_game_domain, normalize_mod_uid

logger = logging.getLogger(__name__)

ModPurgeListener = Callable[[object, str, list[str]], None]
_purge_listeners_lock = threading.RLock()
_purge_listeners: list[ModPurgeListener] = []


def register_mod_purge_listener(listener: ModPurgeListener) -> None:
    """Register a post-commit listener invoked when mod records are purged."""
    with _purge_listeners_lock:
        if listener not in _purge_listeners:
            _purge_listeners.append(listener)


def unregister_mod_purge_listener(listener: ModPurgeListener) -> None:
    """Remove a previously registered mod purge listener."""
    with _purge_listeners_lock:
        if listener in _purge_listeners:
            _purge_listeners.remove(listener)


def _dispatch_mod_purge_listeners(db_path: object, game_id: str, mod_uids: list[str]) -> None:
    with _purge_listeners_lock:
        listeners = list(_purge_listeners)
    for listener in listeners:
        try:
            listener(db_path, game_id, list(mod_uids))
        except Exception:
            logger.exception("Mod purge listener %r failed for game=%s", listener, game_id)


_MOD_RECORD_TABLES = (
    "mod_metadata",
    "mod_files",
    "mod_file_updates",
    "mod_user_options",
    "local_files",
    "downloaded_archives",
    "mod_ignored_repairs",
    "mod_requirements",
    "mod_dlc_requirements",
    "mod_requirements_sync",
    "mod_requirement_overrides",
    "custom_mod_requirements",
    "mod_framework_overrides",
    "mod_ignored_updates",
    "mod_profile_states",
    "mod_tags",
    "mod_activity_feed",
    "mod_deploy_order",
    "registered_tools",
    "mod_staging_recipes",
    "plugin_load_order",
)


def purge_mod_records(
    conn: sqlite3.Connection, game_id: str, mod_uids: list[str]
) -> dict[str, int]:
    """Delete library-owned state in the caller's transaction.

    Retain permanent identities and incoming dependency/alias references, so a
    missing installation stays unresolved and a reimport reuses the same UUID.
    Deferred cleanup items intentionally outlive the records they describe.
    """
    mod_uids = list(dict.fromkeys(normalize_mod_uid(uid) for uid in mod_uids))
    counts: dict[str, int] = dict.fromkeys(
        (*_MOD_RECORD_TABLES, "mod_dependency_aliases", "mod_overwrites"), 0
    )
    for start in range(0, len(mod_uids), 500):
        chunk = mod_uids[start : start + 500]
        placeholders = ",".join("?" for _ in chunk)
        params = [game_id, *chunk]
        for table in _MOD_RECORD_TABLES:
            cursor = conn.execute(
                f"DELETE FROM {table} WHERE game_id = ? AND mod_uid IN ({placeholders})", params
            )
            counts[table] += cursor.rowcount
        cursor = conn.execute(
            f"DELETE FROM mod_dependency_aliases WHERE game_id = ? "
            f"AND scoped_mod_uid IN ({placeholders})",
            params,
        )
        counts["mod_dependency_aliases"] += cursor.rowcount
        cursor = conn.execute(
            f"DELETE FROM mod_overwrites WHERE game_id = ? "
            f"AND (dominant_mod_uid IN ({placeholders}) "
            f"OR subordinate_mod_uid IN ({placeholders}))",
            [game_id, *chunk, *chunk],
        )
        counts["mod_overwrites"] += cursor.rowcount
    return counts


def purge_mod_records_for_connection(
    connection_mgr: ConnectionManager, game_id: str, mod_uids: list[str]
) -> dict[str, int]:
    """Purge library-owned mod records and coordinate post-commit cache invalidation."""
    if not mod_uids:
        return dict.fromkeys((*_MOD_RECORD_TABLES, "mod_dependency_aliases", "mod_overwrites"), 0)
    with connection_mgr.get_connection() as conn:
        counts = purge_mod_records(conn, game_id, mod_uids)
    LocalFilesRepo.invalidate_for_connection(connection_mgr, game_id)
    RequirementsRepository.invalidate_cache(connection_mgr, game_id, publish_event=False)
    db_path = getattr(connection_mgr, "db_path", None)
    if db_path is not None:
        from functools import partial

        from dunamodmanager.core.db.connection import after_commit

        after_commit(
            connection_mgr,
            partial(_dispatch_mod_purge_listeners, db_path, game_id, list(mod_uids)),
        )
    return counts


def resolve_latest_update_chain_file_id(
    rows: Sequence[sqlite3.Row | dict[str, Any]], file_id: str
) -> str | None:
    """Follow update chain edges to find the latest file_id replacing file_id."""
    if not rows:
        return None
    adj: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        old_id = str(row["old_file_id"])
        new_id = str(row["new_file_id"])
        ts = row["uploaded_timestamp"] or 0
        adj.setdefault(old_id, []).append({"new_id": new_id, "timestamp": ts})

    start_id = str(file_id)
    if start_id not in adj:
        return None

    curr = start_id
    visited = {curr}
    while curr in adj:
        candidates = [c for c in adj[curr] if c["new_id"] not in visited]
        if not candidates:
            break
        candidates.sort(key=lambda x: x["timestamp"], reverse=True)
        next_id = candidates[0]["new_id"]
        visited.add(next_id)
        curr = next_id

    return curr if curr != start_id else None


class ModMetadataRepo:
    """Handles CRUD operations for mod metadata, files, update chains, and categories."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    @staticmethod
    def _save_provenance(
        conn: sqlite3.Connection, game_id: str, mod_uid: str, data: dict[str, Any]
    ) -> None:
        has_placeholder = "metadata_placeholder" in data
        has_status = "upstream_status" in data
        if not has_placeholder and not has_status:
            return
        if has_placeholder:
            placeholder = data["metadata_placeholder"]
            if type(placeholder) is not bool:
                raise ValueError("Metadata placeholder provenance must be a boolean")
            conn.execute(
                "INSERT INTO mod_metadata_provenance (game_id, mod_uid, placeholder) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(game_id, mod_uid) DO UPDATE SET placeholder=excluded.placeholder",
                (game_id, mod_uid, int(placeholder)),
            )
        if has_status:
            raw_status = data["upstream_status"]
            status_val = str(raw_status).strip() if raw_status else None
            conn.execute(
                "INSERT INTO mod_metadata_provenance (game_id, mod_uid, upstream_status) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(game_id, mod_uid) DO UPDATE SET "
                "upstream_status=excluded.upstream_status",
                (game_id, mod_uid, status_val),
            )

    def get_metadata_provenance(self, game_id: str, mod_uid: str) -> tuple[bool, bool]:
        """Return whether metadata is provisional and whether adulthood was explicitly edited."""
        with self.conn_mgr.get_connection() as conn:
            row = conn.execute(
                "SELECT placeholder, adult_override FROM mod_metadata_provenance "
                "WHERE game_id=? AND mod_uid=?",
                (game_id, mod_uid),
            ).fetchone()
        return (bool(row[0]), bool(row[1])) if row is not None else (False, False)

    def get_upstream_status(self, game_id: str, mod_uid: str) -> str | None:
        """Return the last recorded upstream availability status, if any."""
        with self.conn_mgr.get_connection() as conn:
            row = conn.execute(
                "SELECT upstream_status FROM mod_metadata_provenance WHERE game_id=? AND mod_uid=?",
                (game_id, mod_uid),
            ).fetchone()
        return str(row[0]) if row is not None and row[0] else None

    def get_upstream_status_map(self, game_id: str) -> dict[str, str]:
        """Return a mapping of mod_uid -> upstream_status for unavailable mods in a game."""
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                "SELECT mod_uid, upstream_status FROM mod_metadata_provenance "
                "WHERE game_id=? AND upstream_status IS NOT NULL AND upstream_status != ''",
                (game_id,),
            ).fetchall()
        return {str(row[0]): str(row[1]) for row in rows}

    def save_mod_metadata(self, game_id: str, mod_uid: str, data: dict[str, Any]) -> None:
        """Save or update mod metadata in the database."""
        contains_adult = (
            (1 if data["contains_adult_content"] else 0)
            if "contains_adult_content" in data and data["contains_adult_content"] is not None
            else None
        )
        has_custom_url = 1 if "custom_url" in data else 0
        custom_url_val = data.get("custom_url")
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_metadata (
                    game_id, mod_uid, name, version, author,
                    description,
                    picture_url, category_id, updated_timestamp,
                    contains_adult_content, custom_url
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?)
                ON CONFLICT(mod_uid) DO UPDATE SET
                    game_id=excluded.game_id,
                    name=excluded.name,
                    version=excluded.version,
                    author=excluded.author,
                    description=excluded.description,
                    picture_url=excluded.picture_url,
                    category_id=excluded.category_id,
                    updated_timestamp=excluded.updated_timestamp,
                    contains_adult_content=COALESCE(?, mod_metadata.contains_adult_content),
                    custom_url=CASE WHEN ? THEN ? ELSE mod_metadata.custom_url END
                """,
                (
                    game_id,
                    mod_uid,
                    data.get("name"),
                    data.get("version"),
                    data.get("author"),
                    data.get("description"),
                    data.get("picture_url"),
                    data.get("category_id"),
                    data.get("updated_timestamp"),
                    contains_adult,
                    custom_url_val,
                    contains_adult,
                    has_custom_url,
                    custom_url_val,
                ),
            )
            self._save_provenance(conn, game_id, mod_uid, data)

    def save_mod_metadata_batch(
        self,
        records: list[tuple[str, str, dict[str, Any]]],
    ) -> None:
        """Save or update multiple mod metadata records in a single transaction."""
        if not records:
            return
        params = []
        for game_id, mod_uid, data in records:
            contains_adult = (
                (1 if data["contains_adult_content"] else 0)
                if "contains_adult_content" in data and data["contains_adult_content"] is not None
                else None
            )
            has_custom_url = 1 if "custom_url" in data else 0
            custom_url_val = data.get("custom_url")
            params.append(
                (
                    game_id,
                    mod_uid,
                    data.get("name"),
                    data.get("version"),
                    data.get("author"),
                    data.get("description"),
                    data.get("picture_url"),
                    data.get("category_id"),
                    data.get("updated_timestamp"),
                    contains_adult,
                    custom_url_val,
                    contains_adult,
                    has_custom_url,
                    custom_url_val,
                )
            )
        with self.conn_mgr.get_connection() as conn:
            conn.executemany(
                """
                INSERT INTO mod_metadata (
                    game_id, mod_uid, name, version, author,
                    description,
                    picture_url, category_id, updated_timestamp,
                    contains_adult_content, custom_url
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, 0), ?)
                ON CONFLICT(mod_uid) DO UPDATE SET
                    game_id=excluded.game_id,
                    name=excluded.name,
                    version=excluded.version,
                    author=excluded.author,
                    description=excluded.description,
                    picture_url=excluded.picture_url,
                    category_id=excluded.category_id,
                    updated_timestamp=excluded.updated_timestamp,
                    contains_adult_content=COALESCE(?, mod_metadata.contains_adult_content),
                    custom_url=CASE WHEN ? THEN ? ELSE mod_metadata.custom_url END
                """,
                params,
            )
            for game_id, mod_uid, data in records:
                self._save_provenance(conn, game_id, mod_uid, data)

    def delete_mods_batch(self, game_id: str, mod_uids: list[str]) -> None:
        """Remove owned library records atomically, retaining stable identity stubs."""
        purge_mod_records_for_connection(self.conn_mgr, game_id, mod_uids)

    def delete_mod(self, game_id: str, mod_uid: str) -> None:
        """Delete a mod and all its associated dependency, tag, and update records."""
        self.delete_mods_batch(game_id, [mod_uid])

    def get_mod_metadata(self, game_id: str, mod_uid: str) -> sqlite3.Row | None:
        """Retrieve mod metadata from the database."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT m.*, i.source, i.provider_mod_id FROM mod_metadata m "
                "JOIN mod_identities i ON i.mod_uid = m.mod_uid "
                "WHERE m.game_id = ? AND m.mod_uid = ?",
                (game_id, mod_uid),
            )
            return cur.fetchone()

    def set_mod_adult_status(self, game_id: str, mod_uid: str, is_adult: bool) -> None:
        """Set the adult content flag for a mod in mod_metadata."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_metadata (
                    game_id, mod_uid, contains_adult_content
                )
                VALUES (?, ?, ?)
                ON CONFLICT(mod_uid) DO UPDATE SET
                    game_id=excluded.game_id,
                    contains_adult_content = excluded.contains_adult_content
                """,
                (game_id, str(mod_uid), 1 if is_adult else 0),
            )
            conn.execute(
                "INSERT INTO mod_metadata_provenance (game_id, mod_uid, adult_override) "
                "VALUES (?, ?, 1) ON CONFLICT(game_id, mod_uid) DO UPDATE SET adult_override=1",
                (game_id, str(mod_uid)),
            )

    def is_mod_adult(self, game_id: str, mod_uid: str) -> bool:
        """Check whether a mod is flagged as adult content."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT contains_adult_content FROM mod_metadata WHERE game_id = ? AND mod_uid = ?",
                (game_id, str(mod_uid)),
            )
            row = cur.fetchone()
            return (
                bool(row["contains_adult_content"])
                if row and "contains_adult_content" in row.keys()
                else False
            )

    def get_game_categories(self, game_id: str) -> list[tuple[int, str]]:
        """Retrieve all category id and name pairs for a game."""
        domain = normalize_game_domain(game_id) or game_id
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT category_id, name FROM game_categories WHERE game_id = ? ORDER BY name ASC",
                (domain,),
            )
            return [(int(r["category_id"]), str(r["name"])) for r in cur.fetchall()]

    def save_mod_files(
        self,
        game_id: str,
        mod_uid: str,
        files_data: list[dict[str, Any]],
        file_updates: list[dict[str, Any]] | None = None,
    ) -> None:
        """Save mod files and their update links into the database."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, mod_uid),
            )
            for f in files_data:
                cat_id = f.get("category_id")
                cat_name = f.get("category_name")
                if cat_id is None and cat_name:
                    mapping = {
                        "MAIN": 1,
                        "UPDATE": 2,
                        "OPTIONAL": 3,
                        "OLD_VERSION": 4,
                        "ARCHIVED": 4,
                        "MISCELLANEOUS": 5,
                        "DELETED": 6,
                    }
                    cat_id = mapping.get(str(cat_name).upper())

                conn.execute(
                    """
                    INSERT INTO mod_files (
                        game_id, mod_uid, file_id, name, version,
                        category_id, category_name, size_kb,
                        uploaded_timestamp, original_category, tag_name
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        game_id,
                        mod_uid,
                        str(f.get("file_id")),
                        f.get("name"),
                        f.get("version"),
                        cat_id,
                        cat_name,
                        f.get("size_kb"),
                        f.get("uploaded_timestamp"),
                        f.get("original_category"),
                        f.get("tag_name"),
                    ),
                )
            if file_updates is not None:
                conn.execute(
                    "DELETE FROM mod_file_updates WHERE game_id = ? AND mod_uid = ?",
                    (game_id, mod_uid),
                )
                for u in file_updates:
                    old_fid = str(u.get("old_file_id"))
                    new_fid = str(u.get("new_file_id"))
                    if not old_fid or not new_fid or old_fid == new_fid:
                        continue
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO mod_file_updates (
                            game_id, mod_uid, old_file_id, new_file_id,
                            old_file_name, new_file_name, uploaded_timestamp
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            game_id,
                            mod_uid,
                            old_fid,
                            new_fid,
                            u.get("old_file_name"),
                            u.get("new_file_name"),
                            u.get("uploaded_timestamp"),
                        ),
                    )

            max_file_ts = max((f.get("uploaded_timestamp") or 0 for f in files_data), default=0)
            if max_file_ts > 0:
                conn.execute(
                    """
                    UPDATE mod_metadata
                    SET updated_timestamp = MAX(COALESCE(updated_timestamp, 0), ?)
                    WHERE game_id = ? AND mod_uid = ?
                    """,
                    (max_file_ts, game_id, mod_uid),
                )

    def get_mod_files_all(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        """Get all files for a mod."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT * FROM mod_files WHERE game_id = ? AND mod_uid = ?",
                (game_id, mod_uid),
            )
            return cur.fetchall()

    def get_mod_file_updates(self, game_id: str, mod_uid: str) -> list[sqlite3.Row]:
        """Get all file update links for a mod."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT * FROM mod_file_updates WHERE game_id = ? AND mod_uid = ?",
                (game_id, mod_uid),
            )
            return cur.fetchall()

    def get_latest_file_in_update_chain(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        """Follow update chain to find latest file_id replacing the given file_id."""
        updates = self.get_mod_file_updates(game_id, mod_uid)
        return resolve_latest_update_chain_file_id(updates, file_id)

    def save_categories(self, game_id: str, categories: list[dict[str, Any]]) -> None:
        """Save game categories."""
        domain = normalize_game_domain(game_id) or game_id
        with self.conn_mgr.get_connection() as conn:
            for cat in categories:
                conn.execute(
                    """
                    INSERT INTO game_categories (game_id, category_id, name)
                    VALUES (?, ?, ?)
                    ON CONFLICT(game_id, category_id) DO UPDATE SET
                        name=excluded.name
                    """,
                    (domain, cat.get("category_id"), cat.get("name")),
                )

    def get_category_name(self, game_id: str, category_id: int) -> str | None:
        """Get category name by ID."""
        domain = normalize_game_domain(game_id) or game_id
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT name FROM game_categories WHERE game_id = ? AND category_id = ?",
                (domain, category_id),
            )
            row = cur.fetchone()
            return row["name"] if row else None

    def get_known_games(self) -> list[str]:
        """Returns a list of distinct game IDs that have mods."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT game_id FROM mod_metadata UNION SELECT game_id FROM local_files "
                "UNION SELECT game_id FROM downloaded_archives"
            )
            return [row["game_id"] for row in cur.fetchall()]

    def get_all_mods(self, game_id: str) -> list[sqlite3.Row]:
        """Retrieve all mod metadata for a specific game."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT m.*, i.source, i.provider_mod_id FROM mod_metadata m "
                "JOIN mod_identities i ON i.mod_uid = m.mod_uid WHERE m.game_id = ?",
                (game_id,),
            )
            return cur.fetchall()
