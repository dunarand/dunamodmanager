"""Repository for user tags and mod tag associations."""

import logging
import sqlite3
import uuid
from typing import Any

from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


class TagsRepository:
    """Handles CRUD operations for custom user tags and mod-to-tag relationships."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def create_tag(
        self,
        game_id: str,
        name: str,
        color: str = "#3584e4",
        description: str = "",
        is_hidden: bool | int = False,
        is_system: bool | int = False,
        is_internal: bool | int = False,
    ) -> str:
        """Create a user tag and return its ID."""
        cleaned_name = name.strip()
        if not cleaned_name:
            raise ValueError("Tag name must not be empty or whitespace")
        tag_id = str(uuid.uuid4())[:8]
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO user_tags (
                    game_id, tag_id, name, color, description, is_hidden, is_system, is_internal
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game_id,
                    tag_id,
                    cleaned_name,
                    color,
                    description.strip(),
                    1 if is_hidden else 0,
                    1 if is_system else 0,
                    1 if is_internal else 0,
                ),
            )
        logger.info(
            "Created tag '%s' (id=%s) for game '%s' (color=%s, hidden=%s, system=%s, internal=%s)",
            cleaned_name,
            tag_id,
            game_id,
            color,
            bool(is_hidden),
            bool(is_system),
            bool(is_internal),
        )
        return tag_id

    def ensure_internal_tag(
        self,
        game_id: str,
        tag_id: str,
        name: str,
        color: str = "#3584e4",
        description: str = "",
    ) -> None:
        """Ensure an internal troubleshooting tag exists and is marked as internal and system."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO user_tags (
                    game_id, tag_id, name, color, description, is_hidden, is_system, is_internal
                )
                VALUES (?, ?, ?, ?, ?, 0, 1, 1)
                ON CONFLICT(game_id, tag_id) DO UPDATE SET
                    name = excluded.name,
                    color = excluded.color,
                    description = excluded.description,
                    is_system = 1,
                    is_internal = 1
                """,
                (game_id, tag_id, name.strip(), color, description.strip()),
            )
        logger.info(
            "Ensured internal tag '%s' (id=%s) for game '%s'", name.strip(), tag_id, game_id
        )

    def ensure_troubleshooting_tags(self, game_id: str) -> None:
        """Ensure standardized troubleshooting tags exist in user_tags for a game."""
        from dunamodmanager.core.troubleshooting.constants import TROUBLESHOOTING_INTERNAL_TAGS

        for tag in TROUBLESHOOTING_INTERNAL_TAGS:
            self.ensure_internal_tag(
                game_id=game_id,
                tag_id=tag["tag_id"],
                name=tag["name"],
                color=tag["color"],
                description=tag.get("description", ""),
            )

    def ensure_system_tag(
        self,
        game_id: str,
        tag_id: str,
        name: str,
        color: str = "#e01b24",
        description: str = "",
    ) -> None:
        """Ensure a system tag exists and is marked as system."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO user_tags (
                    game_id, tag_id, name, color, description, is_hidden, is_system
                )
                VALUES (?, ?, ?, ?, ?, 0, 1)
                ON CONFLICT(game_id, tag_id) DO UPDATE SET
                    name = excluded.name,
                    is_system = 1
                """,
                (game_id, tag_id, name.strip(), color, description.strip()),
            )
        logger.info("Ensured system tag '%s' (id=%s) for game '%s'", name.strip(), tag_id, game_id)

    def update_tag(
        self,
        game_id: str,
        tag_id: str,
        name: str | None = None,
        color: str | None = None,
        description: str | None = None,
        is_hidden: bool | int | None = None,
    ) -> None:
        """Update properties of an existing tag."""
        updates: list[str] = []
        params: list[Any] = []
        if name is not None:
            cleaned_name = name.strip()
            if not cleaned_name:
                raise ValueError("Tag name must not be empty or whitespace")
            updates.append("name = ?")
            params.append(cleaned_name)
        if color is not None:
            updates.append("color = ?")
            params.append(color.strip())
        if description is not None:
            updates.append("description = ?")
            params.append(description.strip())
        if is_hidden is not None:
            updates.append("is_hidden = ?")
            params.append(1 if is_hidden else 0)

        if not updates:
            return

        params.extend([game_id, tag_id])
        query = f"UPDATE user_tags SET {', '.join(updates)} WHERE game_id = ? AND tag_id = ?"
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "SELECT is_system FROM user_tags WHERE game_id = ? AND tag_id = ?",
                (game_id, tag_id),
            )
            row = cur.fetchone()
            if row and row["is_system"] and name is not None:
                raise ValueError(f"Cannot rename system tag '{tag_id}'")
            conn.execute(query, params)
        logger.info(
            "Updated tag id=%s for game '%s': %s",
            tag_id,
            game_id,
            ", ".join(updates),
        )

    def get_tags(self, game_id: str, include_internal: bool = False) -> list[sqlite3.Row]:
        """Get tags defined for a game (excluding internal troubleshooter tags by default)."""
        query = (
            "SELECT * FROM user_tags WHERE game_id = ? ORDER BY is_system DESC, name ASC"
            if include_internal
            else (
                "SELECT * FROM user_tags WHERE game_id = ? AND is_internal = 0 "
                "ORDER BY is_system DESC, name ASC"
            )
        )
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(query, (game_id,))
            return cur.fetchall()

    def delete_tag(self, game_id: str, tag_id: str) -> None:
        """Delete a tag and its assignments (preventing deletion of system or internal tags)."""
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "SELECT is_system, is_internal FROM user_tags WHERE game_id = ? AND tag_id = ?",
                (game_id, tag_id),
            )
            row = cur.fetchone()
            if row and (row["is_system"] or row["is_internal"]):
                raise ValueError(f"Cannot delete system tag '{tag_id}'")

            conn.execute(
                "DELETE FROM mod_tags WHERE game_id = ? AND tag_id = ?",
                (game_id, tag_id),
            )
            conn.execute(
                "DELETE FROM user_tags WHERE game_id = ? AND tag_id = ?",
                (game_id, tag_id),
            )
        logger.info("Deleted tag id=%s and its assignments for game '%s'", tag_id, game_id)

    def add_mod_tag(self, game_id: str, mod_uid: str, tag_id: str) -> None:
        """Assign a tag to a mod."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO mod_tags (game_id, mod_uid, tag_id)
                VALUES (?, ?, ?)
                """,
                (game_id, str(mod_uid), str(tag_id)),
            )
        logger.info("Assigned tag id=%s to mod_uid=%s for game '%s'", tag_id, mod_uid, game_id)

    def add_mod_tags_batch(self, game_id: str, mod_uids: list[str], tag_id: str) -> None:
        """Assign a tag to multiple mods in a single atomic transaction."""
        if not mod_uids:
            return
        params = [(game_id, str(m_id), str(tag_id)) for m_id in mod_uids]
        with self.conn_mgr.get_connection() as conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO mod_tags (game_id, mod_uid, tag_id)
                VALUES (?, ?, ?)
                """,
                params,
            )
        logger.info(
            "Batch assigned tag id=%s to %d mods for game '%s': %s",
            tag_id,
            len(mod_uids),
            game_id,
            mod_uids,
        )

    def remove_mod_tag(self, game_id: str, mod_uid: str, tag_id: str) -> None:
        """Remove a tag assignment from a mod."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_tags WHERE game_id = ? AND mod_uid = ? AND tag_id = ?",
                (game_id, str(mod_uid), str(tag_id)),
            )
        logger.info("Removed tag id=%s from mod_uid=%s for game '%s'", tag_id, mod_uid, game_id)

    def remove_mod_tags_batch(self, game_id: str, mod_uids: list[str], tag_id: str) -> None:
        """Remove a tag assignment from multiple mods in a single atomic transaction."""
        if not mod_uids:
            return
        params = [(game_id, str(m_id), str(tag_id)) for m_id in mod_uids]
        with self.conn_mgr.get_connection() as conn:
            conn.executemany(
                "DELETE FROM mod_tags WHERE game_id = ? AND mod_uid = ? AND tag_id = ?",
                params,
            )
        logger.info(
            "Batch removed tag id=%s from %d mods for game '%s': %s",
            tag_id,
            len(mod_uids),
            game_id,
            mod_uids,
        )

    def get_tags_for_mod(
        self, game_id: str, mod_uid: str, include_internal: bool = False
    ) -> list[sqlite3.Row]:
        """Get all tags assigned to a specific mod."""
        internal_clause = "" if include_internal else "AND t.is_internal = 0"
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                f"""
                SELECT t.* FROM user_tags t
                JOIN mod_tags mt ON t.game_id = mt.game_id AND t.tag_id = mt.tag_id
                WHERE mt.game_id = ? AND mt.mod_uid = ? {internal_clause}
                ORDER BY t.name ASC
                """,
                (game_id, str(mod_uid)),
            )
            return cur.fetchall()

    def get_all_mod_tags_for_game(
        self, game_id: str, include_internal: bool = False
    ) -> dict[str, list[dict[str, Any]]]:
        """Get mapping of mod_uid -> list of tags for an entire game."""
        internal_clause = "" if include_internal else "AND t.is_internal = 0"
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                f"""
                SELECT mt.mod_uid, t.tag_id, t.name, t.color, t.description,
                       t.is_hidden, t.is_system, t.is_internal
                FROM mod_tags mt
                JOIN user_tags t ON mt.game_id = t.game_id AND mt.tag_id = t.tag_id
                WHERE mt.game_id = ? {internal_clause}
                """,
                (game_id,),
            )
            result: dict[str, list[dict[str, Any]]] = {}
            for row in cur.fetchall():
                mod_uid = str(row["mod_uid"])
                if mod_uid not in result:
                    result[mod_uid] = []
                result[mod_uid].append(
                    {
                        "tag_id": str(row["tag_id"]),
                        "name": str(row["name"]),
                        "color": str(row["color"]),
                        "description": str(row["description"] or ""),
                        "is_hidden": bool(row["is_hidden"] if "is_hidden" in row.keys() else 0),
                        "is_system": bool(row["is_system"] if "is_system" in row.keys() else 0),
                        "is_internal": bool(
                            row["is_internal"] if "is_internal" in row.keys() else 0
                        ),
                    }
                )
            return result
