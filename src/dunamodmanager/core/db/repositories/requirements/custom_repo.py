"""Repository for user-defined custom requirements and unresolved external requirements."""

import logging
from typing import Any

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.requirements.queries import invalidate_requirements_cache

logger = logging.getLogger(__name__)


class CustomRequirementsRepo:
    """Manages custom user-defined mod requirements and external prerequisite discovery."""

    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr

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
        """Add a user-defined custom requirement link between two mods."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO custom_mod_requirements
                (
                    game_id, mod_uid, req_mod_uid, req_mod_name,
                    notes, url, is_optional
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game_id,
                    str(mod_uid),
                    str(req_mod_uid),
                    req_mod_name,
                    notes,
                    url,
                    1 if is_optional else 0,
                ),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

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
        """Atomically add a custom requirement link to multiple mods."""
        if not mod_uids:
            return
        with self.conn_mgr.get_connection() as conn:
            params = [
                (
                    game_id,
                    str(m_id),
                    str(req_mod_uid),
                    req_mod_name,
                    notes,
                    url,
                    1 if is_optional else 0,
                )
                for m_id in mod_uids
            ]
            conn.executemany(
                """
                INSERT OR REPLACE INTO custom_mod_requirements
                (
                    game_id, mod_uid, req_mod_uid, req_mod_name,
                    notes, url, is_optional
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                params,
            )
        invalidate_requirements_cache(self.conn_mgr, game_id)

    def remove_custom_mod_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        """Remove a user-defined custom requirement link."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM custom_mod_requirements
                WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ?
                """,
                (game_id, str(mod_uid), str(req_mod_uid)),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

    def get_custom_mod_requirements(
        self, game_id: str, mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve custom user-defined mod requirements joined with user overrides."""
        with self.conn_mgr.get_connection() as conn:
            if mod_uid:
                cur = conn.execute(
                    """
                    SELECT
                        c.game_id,
                        c.mod_uid,
                        c.req_mod_uid,
                        c.req_mod_name,
                        c.notes,
                        c.url,
                        c.is_optional,
                        COALESCE(o.is_ignored, 0) as is_ignored,
                        o.is_optional as is_optional_override,
                        o.replacement_mod_uid,
                        o.replacement_mod_name
                    FROM custom_mod_requirements c
                    LEFT JOIN mod_requirement_overrides o
                        ON c.game_id = o.game_id
                        AND c.mod_uid = o.mod_uid
                        AND c.req_mod_uid = o.req_mod_uid
                    WHERE c.game_id = ? AND c.mod_uid = ?
                      AND COALESCE(o.is_deleted, 0) = 0
                    ORDER BY c.req_mod_name ASC
                    """,
                    (game_id, str(mod_uid)),
                )
            else:
                cur = conn.execute(
                    """
                    SELECT
                        c.game_id,
                        c.mod_uid,
                        c.req_mod_uid,
                        c.req_mod_name,
                        c.notes,
                        c.url,
                        c.is_optional,
                        COALESCE(o.is_ignored, 0) as is_ignored,
                        o.is_optional as is_optional_override,
                        o.replacement_mod_uid,
                        o.replacement_mod_name
                    FROM custom_mod_requirements c
                    LEFT JOIN mod_requirement_overrides o
                        ON c.game_id = o.game_id
                        AND c.mod_uid = o.mod_uid
                        AND c.req_mod_uid = o.req_mod_uid
                    WHERE c.game_id = ?
                      AND COALESCE(o.is_deleted, 0) = 0
                    ORDER BY c.mod_uid ASC, c.req_mod_name ASC
                    """,
                    (game_id,),
                )
            return [
                {
                    "game_id": row["game_id"],
                    "mod_uid": row["mod_uid"],
                    "req_mod_uid": row["req_mod_uid"],
                    "req_mod_name": row["req_mod_name"] or "",
                    "notes": row["notes"] or "",
                    "url": row["url"] or "",
                    "is_optional": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else bool(row["is_optional"])
                    ),
                    "is_optional_override": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else None
                    ),
                    "is_ignored": bool(row["is_ignored"]),
                    "replacement_mod_uid": row["replacement_mod_uid"],
                    "replacement_mod_name": row["replacement_mod_name"] or "",
                    "is_custom": True,
                }
                for row in cur.fetchall()
            ]

    def get_all_unresolved_external_requirements(self, game_id: str) -> list[dict[str, Any]]:
        """Find effective targets lacking local files; identity stubs are not installations."""
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                """
                WITH requirements AS (
                    SELECT r.game_id, r.mod_uid,
                        COALESCE(o.replacement_mod_uid, r.req_mod_uid) AS req_mod_uid,
                        COALESCE(o.replacement_mod_name, r.req_mod_name) AS req_mod_name, r.url
                    FROM mod_requirements r
                    LEFT JOIN mod_requirement_overrides o
                        ON o.game_id = r.game_id AND o.mod_uid = r.mod_uid
                            AND o.req_mod_uid = r.req_mod_uid
                    WHERE r.game_id = ? AND COALESCE(o.is_ignored, 0) = 0
                        AND COALESCE(o.is_deleted, 0) = 0
                    UNION ALL
                    SELECT r.game_id, r.mod_uid, COALESCE(o.replacement_mod_uid, r.req_mod_uid),
                        COALESCE(o.replacement_mod_name, r.req_mod_name), r.url
                    FROM custom_mod_requirements r
                    LEFT JOIN mod_requirement_overrides o
                        ON o.game_id = r.game_id AND o.mod_uid = r.mod_uid
                            AND o.req_mod_uid = r.req_mod_uid
                    WHERE r.game_id = ? AND COALESCE(o.is_ignored, 0) = 0
                        AND COALESCE(o.is_deleted, 0) = 0
                )
                SELECT DISTINCT r.req_mod_uid, i.source, i.provider_mod_id, r.url,
                    COALESCE(NULLIF(r.req_mod_name, ''), NULLIF(m.name, ''), i.provider_mod_id, '')
                        AS resolved_name
                FROM requirements r
                JOIN mod_identities i ON i.game_domain = r.game_id AND i.mod_uid = r.req_mod_uid
                LEFT JOIN mod_metadata m ON m.game_id = r.game_id AND m.mod_uid = r.req_mod_uid
                WHERE NOT EXISTS (
                    SELECT 1 FROM local_files lf
                    WHERE lf.game_id = r.game_id AND lf.mod_uid = r.req_mod_uid
                )
                    AND NOT EXISTS (
                        SELECT 1 FROM mod_dependency_aliases a
                        JOIN local_files lf
                            ON lf.game_id = a.game_id AND lf.mod_uid = a.target_mod_uid
                        WHERE a.game_id = r.game_id AND a.source_mod_uid = r.req_mod_uid
                            AND (a.is_global = 1 OR a.scoped_mod_uid = r.mod_uid)
                    )
                ORDER BY resolved_name
                """,
                (game_id, game_id),
            ).fetchall()
        unresolved: dict[str, dict[str, Any]] = {}
        for row in rows:
            title = row["resolved_name"] or row["url"] or ""
            unresolved.setdefault(
                row["req_mod_uid"],
                {
                    "mod_uid": row["req_mod_uid"],
                    "title": title,
                    "name": title,
                    "source": row["source"],
                    "provider_mod_id": row["provider_mod_id"],
                    "url": row["url"] or "",
                },
            )
        return list(unresolved.values())
