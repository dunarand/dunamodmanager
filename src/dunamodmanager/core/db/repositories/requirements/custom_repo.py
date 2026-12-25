"""Repository for user-defined custom requirements and unresolved external requirements."""

import json
import logging
import sqlite3
from typing import Any
from uuid import UUID, uuid4

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.requirements.queries import invalidate_requirements_cache

logger = logging.getLogger(__name__)


def _resolve_target_mod_uid(
    conn: sqlite3.Connection, game_id: str, mod_uid: str, req_mod_uid: str
) -> str:
    """Resolve an existing identity UUID or allocate an offsite reference for external IDs."""
    raw_target = str(req_mod_uid).strip()
    try:
        UUID(raw_target)
        return raw_target
    except ValueError:
        logger.debug("Allocating offsite reference for external requirement ID %r", raw_target)
    row = conn.execute(
        "SELECT 1 FROM mod_identities WHERE game_domain = ? AND mod_uid = ?",
        (game_id, raw_target),
    ).fetchone()
    if row is not None:
        return raw_target
    reference_key = json.dumps(["label", str(mod_uid), raw_target], separators=(",", ":"))
    existing_ref = conn.execute(
        "SELECT i.mod_uid FROM mod_reference_bindings r "
        "JOIN mod_identities i ON i.mod_uid = r.mod_uid "
        "WHERE r.game_domain = ? AND r.reference_key = ? AND i.source = 'offsite'",
        (game_id, reference_key),
    ).fetchone()
    if existing_ref is not None:
        return str(existing_ref[0])
    new_uid = str(uuid4())
    conn.execute(
        "INSERT INTO mod_identities (mod_uid, game_domain, source) VALUES (?, ?, 'offsite')",
        (new_uid, game_id),
    )
    conn.execute(
        "INSERT OR REPLACE INTO mod_reference_bindings (game_domain, reference_key, mod_uid) "
        "VALUES (?, ?, ?)",
        (game_id, reference_key, new_uid),
    )
    return new_uid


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
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            resolved_req_uid = _resolve_target_mod_uid(conn, game_id, str(mod_uid), req_mod_uid)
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
                    resolved_req_uid,
                    req_mod_name,
                    notes,
                    url,
                    1 if is_optional else 0,
                ),
            )
            conn.execute(
                """
                UPDATE mod_requirement_overrides
                SET is_deleted = 0
                WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ? AND is_deleted = 1
                """,
                (game_id, str(mod_uid), resolved_req_uid),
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
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            params = []
            undelete_params = []
            for m_id in mod_uids:
                resolved_req_uid = _resolve_target_mod_uid(conn, game_id, str(m_id), req_mod_uid)
                params.append(
                    (
                        game_id,
                        str(m_id),
                        resolved_req_uid,
                        req_mod_name,
                        notes,
                        url,
                        1 if is_optional else 0,
                    )
                )
                undelete_params.append((game_id, str(m_id), resolved_req_uid))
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
            conn.executemany(
                """
                UPDATE mod_requirement_overrides
                SET is_deleted = 0
                WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ? AND is_deleted = 1
                """,
                undelete_params,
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
                        o.is_optional_override as is_optional_override,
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
                        o.is_optional_override as is_optional_override,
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
