"""Repository for managing upstream mod file activity notifications."""

from __future__ import annotations

import logging
import sqlite3
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from dunamodmanager.core.models.mod_identity import normalize_game_domain
from dunamodmanager.core.utils.strings import clean_title_for_grouping

if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


class ActivityFeedRepository:
    """Handles CRUD operations for upstream mod activity notifications."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def record_activities(self, activities: list[dict[str, Any]]) -> int:
        """Insert activity records once per parent UUID and provider file ID.

        Returns:
            The number of newly inserted activity records.
        """
        if not activities:
            return 0

        inserted_count = 0
        with self.conn_mgr.get_connection() as conn:
            for act in activities:
                domain = normalize_game_domain(act.get("game_id", ""))
                cur = conn.execute(
                    """
                    INSERT INTO mod_activity_feed (
                        activity_uid, file_id, mod_uid, game_id, mod_title, file_name,
                        version, category_name, category_id, file_size,
                        description, uploaded_timestamp, is_dismissed
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(mod_uid, file_id) DO NOTHING
                    """,
                    (
                        str(uuid4()),
                        str(act["file_id"]),
                        str(act["mod_uid"]),
                        domain,
                        act.get("mod_title", "Unknown Mod"),
                        act.get("file_name", ""),
                        act.get("version", ""),
                        act.get("category_name", ""),
                        act.get("category_id", 0),
                        act.get("file_size", 0),
                        act.get("description", ""),
                        act.get("uploaded_timestamp", 0),
                    ),
                )
                if cur.rowcount > 0:
                    inserted_count += 1

        return inserted_count

    def get_active_feed(self, game_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Retrieve un-dismissed activity items ordered by upload timestamp descending."""
        if limit is None:
            from dunamodmanager.core.config import config

            effective_limit: int = int(getattr(config, "activity_feed_history_limit", 500))
        else:
            effective_limit = limit

        domain = normalize_game_domain(game_id)
        query = """
            SELECT activity_uid, file_id, mod_uid, game_id, mod_title, file_name,
                   version, category_name, category_id, file_size,
                   description, uploaded_timestamp, created_at, is_dismissed
            FROM mod_activity_feed
            WHERE game_id = ? AND is_dismissed = 0
            ORDER BY uploaded_timestamp DESC, created_at DESC
        """
        seen_keys: set[tuple[str, str]] = set()
        deduped: list[dict[str, Any]] = []

        with self.conn_mgr.get_connection() as conn:
            cursor = conn.execute(query, (domain,))
            try:
                for row in cursor:
                    item = dict(row)
                    m_id = str(item.get("mod_uid") or "")
                    clean = clean_title_for_grouping(item.get("file_name"))
                    fid = str(item.get("file_id") or "")
                    raw_fid = fid.removeprefix("demoted_").removeprefix("archived_")
                    group_key = (m_id, clean) if clean else (m_id, raw_fid)

                    if group_key not in seen_keys:
                        seen_keys.add(group_key)
                        deduped.append(item)
                        if (
                            effective_limit is not None
                            and effective_limit > 0
                            and len(deduped) >= effective_limit
                        ):
                            break
            finally:
                cursor.close()

        return deduped

    def get_unread_count(self, game_id: str) -> int:
        """Count active (un-dismissed) activities matching active feed capacity."""
        return len(self.get_active_feed(game_id, limit=None))

    def get_known_activity_keys(self, game_id: str) -> set[tuple[str, str]]:
        """Return parent UUID/file ID pairs in this game's history."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT mod_uid, file_id FROM mod_activity_feed
                WHERE game_id = ?
                """,
                (domain,),
            )
            rows = cur.fetchall()
            return {(str(r[0]), str(r[1])) for r in rows}

    def _prune_dismissed_with_conn(
        self, conn: sqlite3.Connection, domain: str, max_retained: int | None = None
    ) -> int:
        if max_retained is None:
            from dunamodmanager.core.config import config

            effective_max = max(0, int(getattr(config, "activity_feed_history_limit", 500)))
        else:
            effective_max = max(0, max_retained)
        cur = conn.execute(
            """
            DELETE FROM mod_activity_feed
            WHERE game_id = ?
              AND is_dismissed = 1
              AND activity_uid NOT IN (
                  SELECT activity_uid FROM mod_activity_feed
                  WHERE game_id = ? AND is_dismissed = 1
                  ORDER BY uploaded_timestamp DESC, created_at DESC, rowid DESC
                  LIMIT ?
              )
            """,
            (domain, domain, effective_max),
        )
        return max(0, cur.rowcount)

    def prune_dismissed_activities(self, game_id: str, max_retained: int | None = None) -> int:
        """Delete oldest dismissed activity rows for a game beyond the retention limit."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            return self._prune_dismissed_with_conn(conn, domain, max_retained=max_retained)

    def dismiss_activity(self, activity_uid: str) -> bool:
        """Mark an activity item as dismissed so it does not reappear."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "UPDATE mod_activity_feed SET is_dismissed = 1 WHERE activity_uid = ?",
                (activity_uid,),
            )
            if cur.rowcount > 0:
                row = conn.execute(
                    "SELECT game_id FROM mod_activity_feed WHERE activity_uid = ?",
                    (activity_uid,),
                ).fetchone()
                if row and row[0]:
                    self._prune_dismissed_with_conn(conn, str(row[0]))
                return True
            return False

    def dismiss_activities(self, activity_uids: list[str] | set[str]) -> int:
        """Mark multiple activity items as dismissed in batch."""
        fids = list(activity_uids)
        if not fids:
            return 0
        with self.conn_mgr.get_connection() as conn:
            placeholders = ",".join("?" for _ in fids)
            cur = conn.execute(
                "UPDATE mod_activity_feed SET is_dismissed = 1 "
                f"WHERE activity_uid IN ({placeholders})",
                fids,
            )
            dismissed = cur.rowcount
            if dismissed > 0:
                game_rows = conn.execute(
                    "SELECT DISTINCT game_id FROM mod_activity_feed "
                    f"WHERE activity_uid IN ({placeholders})",
                    fids,
                ).fetchall()
                for row in game_rows:
                    if row[0]:
                        self._prune_dismissed_with_conn(conn, str(row[0]))
            return dismissed

    def dismiss_all_activities(self, game_id: str) -> int:
        """Mark all active activity items for a game as dismissed."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                UPDATE mod_activity_feed
                SET is_dismissed = 1
                WHERE game_id = ? AND is_dismissed = 0
                """,
                (domain,),
            )
            dismissed = cur.rowcount
            if dismissed > 0:
                self._prune_dismissed_with_conn(conn, domain)
            return dismissed

    def delete_activities(self, activity_uids: list[str] | set[str]) -> int:
        """Permanently delete specified activity items from the database."""
        fids = list(activity_uids)
        if not fids:
            return 0
        with self.conn_mgr.get_connection() as conn:
            placeholders = ",".join("?" for _ in fids)
            cur = conn.execute(
                f"DELETE FROM mod_activity_feed WHERE activity_uid IN ({placeholders})",
                fids,
            )
            return cur.rowcount
