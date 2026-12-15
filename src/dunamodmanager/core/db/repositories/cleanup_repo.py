"""Repository for managing deferred cleanup queue items and cascading deletions."""

import json
import logging
from typing import Any

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.mods.metadata_repo import (
    purge_mod_records,
    purge_mod_records_for_connection,
)
from dunamodmanager.core.models.mod_identity import normalize_game_domain, normalize_mod_uid

logger = logging.getLogger(__name__)

__all__ = ["CleanupRepository", "purge_mod_records", "purge_mod_records_for_connection"]


class CleanupRepository:
    """Handles CRUD operations for the persistent background cleanup queue."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def enqueue_cleanup(
        self,
        game_id: str,
        item_type: str,
        payload: dict[str, Any],
        mod_uid: str | None = None,
    ) -> int:
        """Enqueue a cleanup task into the deferred cleanup queue."""
        game_id = normalize_game_domain(game_id)
        mod_uid = normalize_mod_uid(mod_uid) if mod_uid is not None else None
        payload_json = json.dumps(payload)
        with self.conn_mgr.get_connection() as conn:
            if mod_uid is not None:
                identity = conn.execute(
                    "SELECT game_domain FROM mod_identities WHERE mod_uid = ?", (mod_uid,)
                ).fetchone()
                if identity is not None and identity["game_domain"] != game_id:
                    raise ValueError("Cleanup mod UUID belongs to a different game")
            cur = conn.execute(
                """
                INSERT INTO cleanup_queue (game_id, mod_uid, item_type, payload, status)
                VALUES (?, ?, ?, ?, 'pending')
                """,
                (game_id, mod_uid, item_type, payload_json),
            )
            item_id = cur.lastrowid or 0
        logger.debug(
            "Enqueued cleanup task %d for game '%s' (type=%s, mod_uid=%s)",
            item_id,
            game_id,
            item_type,
            mod_uid,
        )
        return item_id

    def recover_interrupted_cleanups(self) -> None:
        """Requeue incomplete claims while the caller exclusively owns queue processing."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "UPDATE cleanup_queue SET status = 'pending', error_message = NULL "
                "WHERE status = 'processing'"
            )

    def get_pending_cleanups(self, limit: int = 100) -> list[dict[str, Any]]:
        """Retrieve pending cleanup items ordered by arrival."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, game_id, mod_uid, item_type, payload, status, created_at, error_message
                FROM cleanup_queue
                WHERE status = 'pending'
                ORDER BY id ASC
                LIMIT ?
                """,
                (limit,),
            )
            rows = cur.fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            try:
                parsed_payload = json.loads(r["payload"])
                if not isinstance(parsed_payload, dict):
                    raise ValueError("Cleanup payload must be an object")
            except (ValueError, TypeError) as e:
                logger.warning("Invalid cleanup payload for id %d: %s", r["id"], e)
                self.mark_cleanup_status(r["id"], "failed", str(e))
                continue

            results.append(
                {
                    "id": r["id"],
                    "game_id": r["game_id"],
                    "mod_uid": r["mod_uid"],
                    "item_type": r["item_type"],
                    "payload": parsed_payload,
                    "status": r["status"],
                    "created_at": r["created_at"],
                    "error_message": r["error_message"],
                }
            )
        return results

    def get_cleanup_item(self, item_id: int) -> dict[str, Any] | None:
        """Fetch a single cleanup item by ID."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, game_id, mod_uid, item_type, payload, status, created_at, error_message
                FROM cleanup_queue
                WHERE id = ?
                """,
                (item_id,),
            )
            r = cur.fetchone()
        if not r:
            return None
        try:
            parsed_payload = json.loads(r["payload"])
        except Exception as e:
            logger.debug("Failed to parse cleanup queue payload for item %s: %s", item_id, e)
            parsed_payload = {}
        return {
            "id": r["id"],
            "game_id": r["game_id"],
            "mod_uid": r["mod_uid"],
            "item_type": r["item_type"],
            "payload": parsed_payload,
            "status": r["status"],
            "created_at": r["created_at"],
            "error_msg": r["error_message"],
            "error_message": r["error_message"],
        }

    def mark_cleanup_status(
        self,
        item_id: int,
        status: str,
        error_message: str | None = None,
        error_msg: str | None = None,
    ) -> None:
        """Update processing status or error message for a queue item."""
        effective_error = error_message if error_message is not None else error_msg
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                UPDATE cleanup_queue
                SET status = ?, error_message = ?
                WHERE id = ?
                """,
                (status, effective_error, item_id),
            )

    def delete_cleanup_item(self, item_id: int) -> None:
        """Remove a successfully processed cleanup item from the queue."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute("DELETE FROM cleanup_queue WHERE id = ?", (item_id,))

    def delete_cleanup_items_batch(self, item_ids: list[int]) -> None:
        """Batch remove processed cleanup items from the queue."""
        if not item_ids:
            return
        with self.conn_mgr.get_connection() as conn:
            conn.executemany("DELETE FROM cleanup_queue WHERE id = ?", [(i,) for i in item_ids])

    def delete_all_mod_subsidiary_records(self, game_id: str, mod_uid: str) -> dict[str, int]:
        """Purge owned records, preserving identity and incoming dependencies."""
        counts = purge_mod_records_for_connection(self.conn_mgr, game_id, [mod_uid])
        logger.debug("Purged records for game=%s mod_uid=%s: %s", game_id, mod_uid, counts)
        return counts
