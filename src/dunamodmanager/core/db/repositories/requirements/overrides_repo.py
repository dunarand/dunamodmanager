"""Repository for requirement overrides, framework tier flags, and dependency aliases."""

import logging
from typing import Any

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.requirements.queries import invalidate_requirements_cache
from dunamodmanager.core.models.enums import ModTier

logger = logging.getLogger(__name__)


class OverridesRepo:
    """Manages overrides, framework status overrides, and dependency aliases."""

    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr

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
        """Set user override flags (ignored/optional/replacement)."""
        opt_val = 1 if is_optional is True else (0 if is_optional is False else None)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_requirement_overrides
                (
                    game_id, mod_uid, req_mod_uid, is_ignored, is_optional,
                    is_optional_override, replacement_mod_uid, replacement_mod_name
                )
                VALUES (?, ?, ?, ?, COALESCE(?, 0), ?, ?, ?)
                ON CONFLICT(game_id, mod_uid, req_mod_uid) DO UPDATE SET
                    is_ignored = excluded.is_ignored,
                    is_optional = CASE
                        WHEN ? IS NOT NULL THEN ?
                        ELSE mod_requirement_overrides.is_optional
                    END,
                    is_optional_override = CASE
                        WHEN ? IS NOT NULL THEN ?
                        ELSE mod_requirement_overrides.is_optional_override
                    END,
                    replacement_mod_uid = excluded.replacement_mod_uid,
                    replacement_mod_name = excluded.replacement_mod_name
                """,
                (
                    game_id,
                    str(mod_uid),
                    str(req_mod_uid),
                    1 if is_ignored else 0,
                    opt_val,
                    opt_val,
                    str(replacement_mod_uid) if replacement_mod_uid else None,
                    replacement_mod_name,
                    opt_val,
                    opt_val,
                    opt_val,
                    opt_val,
                ),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

    def delete_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        """Permanently delete a requirement link for a mod."""
        m_id = str(mod_uid)
        r_id = str(req_mod_uid)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM custom_mod_requirements
                WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ?
                """,
                (game_id, m_id, r_id),
            )
            cur = conn.execute(
                """
                SELECT 1 FROM mod_requirements
                WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ?
                """,
                (game_id, m_id, r_id),
            )
            if cur.fetchone():
                conn.execute(
                    """
                    INSERT OR REPLACE INTO mod_requirement_overrides
                    (game_id, mod_uid, req_mod_uid, is_deleted)
                    VALUES (?, ?, ?, 1)
                    """,
                    (game_id, m_id, r_id),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM mod_requirement_overrides
                    WHERE game_id = ? AND mod_uid = ? AND req_mod_uid = ? AND is_deleted = 0
                    """,
                    (game_id, m_id, r_id),
                )
        invalidate_requirements_cache(self.conn_mgr, game_id, m_id)

    def get_requirement_overrides(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all requirement overrides for a mod."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT mod_uid, req_mod_uid, is_ignored, is_optional_override
                FROM mod_requirement_overrides
                WHERE game_id = ? AND mod_uid = ?
                """,
                (game_id, str(mod_uid)),
            )
            return [
                {
                    "mod_uid": row["mod_uid"],
                    "req_mod_uid": row["req_mod_uid"],
                    "is_ignored": bool(row["is_ignored"]),
                    "is_optional": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else False
                    ),
                    "is_optional_override": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else None
                    ),
                }
                for row in cur.fetchall()
            ]

    def get_all_requirement_overrides_for_game(
        self, game_id: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Get all requirement overrides as a map: (mod_uid, req_id) -> data."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    mod_uid, req_mod_uid, is_ignored, is_optional_override,
                    replacement_mod_uid, replacement_mod_name
                FROM mod_requirement_overrides
                WHERE game_id = ?
                """,
                (game_id,),
            )
            return {
                (str(row["mod_uid"]), str(row["req_mod_uid"])): {
                    "is_ignored": bool(row["is_ignored"]),
                    "is_optional": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else False
                    ),
                    "is_optional_override": (
                        bool(row["is_optional_override"])
                        if row["is_optional_override"] is not None
                        else None
                    ),
                    "replacement_mod_uid": row["replacement_mod_uid"],
                    "replacement_mod_name": row["replacement_mod_name"] or "",
                }
                for row in cur.fetchall()
            }

    def clear_mod_requirement_overrides(self, game_id: str, mod_uid: str) -> None:
        """Clear requirement overrides for a specific mod while preserving custom requirements."""
        m_id = str(mod_uid)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_requirement_overrides WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id)

    def set_framework_override(self, game_id: str, mod_uid: str, tier: bool | int | str) -> None:
        """Explicitly override a mod's Core / Utility tier status.

        Values: 2=Core, 1=Utility, 0=Standard.
        """
        val = 0
        if isinstance(tier, str):
            low = tier.lower().strip()
            if low in (ModTier.ENGINE, "core", "2"):
                val = 2
            elif low in (ModTier.UTILITY, "framework", "1"):
                val = 1
            else:
                val = 0
        elif isinstance(tier, bool):
            val = 1 if tier else 0
        elif isinstance(tier, int):
            val = tier

        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO mod_framework_overrides
                (game_id, mod_uid, is_framework)
                VALUES (?, ?, ?)
                """,
                (game_id, str(mod_uid), val),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

    def get_framework_overrides(self, game_id: str) -> dict[str, int]:
        """Retrieve explicit tier overrides for a game (mod_uid->int)."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT mod_uid, is_framework
                FROM mod_framework_overrides
                WHERE game_id = ?
                """,
                (game_id,),
            )
            return {str(row["mod_uid"]): int(row["is_framework"]) for row in cur.fetchall()}

    def remove_framework_override(self, game_id: str, mod_uid: str) -> None:
        """Remove a manual framework override."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM mod_framework_overrides
                WHERE game_id = ? AND mod_uid = ?
                """,
                (game_id, str(mod_uid)),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

    def set_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        target_mod_uid: str,
        target_mod_name: str = "",
        is_global: bool = True,
        scoped_mod_uid: str | None = None,
        notes: str = "",
    ) -> None:
        """Set a dependency alias (source mod satisfied by target mod)."""
        src_id = str(source_mod_uid)
        tgt_id = str(target_mod_uid)
        glob_flag = 1 if is_global else 0
        scope_id = scoped_mod_uid if not is_global else None
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM mod_dependency_aliases
                WHERE game_id = ? AND source_mod_uid = ?
                  AND is_global = ? AND scoped_mod_uid IS ?
                """,
                (game_id, src_id, glob_flag, scope_id),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO mod_dependency_aliases
                (
                    game_id, source_mod_uid, target_mod_uid, target_mod_name,
                    is_global, scoped_mod_uid, notes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    game_id,
                    src_id,
                    tgt_id,
                    target_mod_name,
                    glob_flag,
                    scope_id,
                    notes,
                ),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id)

    def get_dependency_aliases(
        self, game_id: str, scoped_mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve global and/or mod-scoped dependency aliases."""
        with self.conn_mgr.get_connection() as conn:
            if scoped_mod_uid:
                cur = conn.execute(
                    """
                    SELECT
                        a.game_id, a.source_mod_uid, a.target_mod_uid,
                        a.target_mod_name, a.is_global, a.scoped_mod_uid, a.notes,
                        m.name AS source_mod_name,
                        si.provider_mod_id AS source_provider_mod_id,
                        ti.provider_mod_id AS target_provider_mod_id
                    FROM mod_dependency_aliases a
                    LEFT JOIN mod_metadata m
                        ON m.game_id = a.game_id AND m.mod_uid = a.source_mod_uid
                    LEFT JOIN mod_identities si
                        ON si.game_domain = a.game_id AND si.mod_uid = a.source_mod_uid
                    LEFT JOIN mod_identities ti
                        ON ti.game_domain = a.game_id AND ti.mod_uid = a.target_mod_uid
                    WHERE a.game_id = ? AND (a.is_global = 1 OR a.scoped_mod_uid IS ?)
                    ORDER BY a.is_global DESC, a.source_mod_uid ASC
                    """,
                    (game_id, str(scoped_mod_uid)),
                )
            else:
                cur = conn.execute(
                    """
                    SELECT
                        a.game_id, a.source_mod_uid, a.target_mod_uid,
                        a.target_mod_name, a.is_global, a.scoped_mod_uid, a.notes,
                        m.name AS source_mod_name,
                        si.provider_mod_id AS source_provider_mod_id,
                        ti.provider_mod_id AS target_provider_mod_id
                    FROM mod_dependency_aliases a
                    LEFT JOIN mod_metadata m
                        ON m.game_id = a.game_id AND m.mod_uid = a.source_mod_uid
                    LEFT JOIN mod_identities si
                        ON si.game_domain = a.game_id AND si.mod_uid = a.source_mod_uid
                    LEFT JOIN mod_identities ti
                        ON ti.game_domain = a.game_id AND ti.mod_uid = a.target_mod_uid
                    WHERE a.game_id = ?
                    ORDER BY a.is_global DESC, a.source_mod_uid ASC
                    """,
                    (game_id,),
                )
            return [
                {
                    "game_id": row["game_id"],
                    "source_mod_uid": row["source_mod_uid"],
                    "source_mod_name": row["source_mod_name"] or "",
                    "source_provider_mod_id": row["source_provider_mod_id"],
                    "target_mod_uid": row["target_mod_uid"],
                    "target_mod_name": row["target_mod_name"] or "",
                    "target_provider_mod_id": row["target_provider_mod_id"],
                    "is_global": bool(row["is_global"]),
                    "scoped_mod_uid": row["scoped_mod_uid"],
                    "notes": row["notes"] or "",
                }
                for row in cur.fetchall()
            ]

    def remove_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        is_global: bool = True,
        scoped_mod_uid: str | None = None,
        target_mod_uid: str | None = None,
    ) -> None:
        """Remove a dependency alias mapping."""
        with self.conn_mgr.get_connection() as conn:
            if target_mod_uid:
                conn.execute(
                    """
                    DELETE FROM mod_dependency_aliases
                    WHERE game_id = ? AND source_mod_uid = ? AND target_mod_uid = ?
                      AND is_global = ? AND scoped_mod_uid IS ?
                    """,
                    (
                        game_id,
                        str(source_mod_uid),
                        str(target_mod_uid),
                        1 if is_global else 0,
                        scoped_mod_uid if not is_global else None,
                    ),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM mod_dependency_aliases
                    WHERE game_id = ? AND source_mod_uid = ?
                      AND is_global = ? AND scoped_mod_uid IS ?
                    """,
                    (
                        game_id,
                        str(source_mod_uid),
                        1 if is_global else 0,
                        scoped_mod_uid if not is_global else None,
                    ),
                )
            conn.execute(
                """
                UPDATE mod_requirement_overrides
                SET replacement_mod_uid = NULL, replacement_mod_name = NULL
                WHERE game_id = ? AND req_mod_uid = ?
                  AND (game_id, req_mod_uid) NOT IN (
                      SELECT game_id, source_mod_uid FROM mod_dependency_aliases
                  )
                """,
                (game_id, str(source_mod_uid)),
            )
            conn.execute(
                """
                DELETE FROM mod_requirement_overrides
                WHERE game_id = ? AND is_ignored = 0
                  AND is_optional_override IS NULL AND is_deleted = 0
                  AND replacement_mod_uid IS NULL
                """,
                (game_id,),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id)

    def get_aliases_for_target(self, game_id: str, target_mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all alias records where target_mod_uid acts as the replacement."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    a.game_id, a.source_mod_uid, a.target_mod_uid,
                    a.target_mod_name, a.is_global, a.scoped_mod_uid, a.notes,
                    si.provider_mod_id AS source_provider_mod_id,
                    sci.provider_mod_id AS scoped_provider_mod_id,
                    ti.provider_mod_id AS target_provider_mod_id
                FROM mod_dependency_aliases a
                LEFT JOIN mod_identities si
                    ON si.game_domain = a.game_id AND si.mod_uid = a.source_mod_uid
                LEFT JOIN mod_identities sci
                    ON sci.game_domain = a.game_id AND sci.mod_uid = a.scoped_mod_uid
                LEFT JOIN mod_identities ti
                    ON ti.game_domain = a.game_id AND ti.mod_uid = a.target_mod_uid
                WHERE a.game_id = ? AND a.target_mod_uid = ?
                ORDER BY a.is_global DESC, a.source_mod_uid ASC
                """,
                (game_id, str(target_mod_uid)),
            )
            return [
                {
                    "game_id": row["game_id"],
                    "source_mod_uid": row["source_mod_uid"],
                    "source_provider_mod_id": row["source_provider_mod_id"],
                    "target_mod_uid": row["target_mod_uid"],
                    "target_mod_name": row["target_mod_name"] or "",
                    "target_provider_mod_id": row["target_provider_mod_id"],
                    "is_global": bool(row["is_global"]),
                    "scoped_mod_uid": row["scoped_mod_uid"],
                    "scoped_provider_mod_id": row["scoped_provider_mod_id"],
                    "notes": row["notes"] or "",
                }
                for row in cur.fetchall()
            ]
