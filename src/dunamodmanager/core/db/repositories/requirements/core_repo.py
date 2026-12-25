"""Core repository for Nexus and DLC mod requirements CRUD operations."""

import logging
import time
from typing import Any

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.requirements.queries import invalidate_requirements_cache
from dunamodmanager.core.models.mod_identity import normalize_mod_uid

logger = logging.getLogger(__name__)


class CoreRequirementsRepo:
    """Manages CRUD for Nexus and DLC requirements and sync timestamps."""

    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr

    def save_mod_requirements(
        self,
        game_id: str,
        mod_uid: str,
        requirements: list[dict[str, Any]],
        dlc_reqs: list[dict[str, Any]] | None = None,
        *,
        clear_overrides: bool = False,
    ) -> None:
        """Save requirements for a mod, replacing previous records."""
        with self.conn_mgr.get_connection() as conn:
            if clear_overrides:
                conn.execute(
                    "DELETE FROM mod_requirement_overrides WHERE game_id = ? AND mod_uid = ?",
                    (game_id, mod_uid),
                )
            conn.execute(
                "DELETE FROM mod_requirements WHERE game_id = ? AND mod_uid = ?",
                (game_id, str(mod_uid)),
            )
            conn.execute(
                "DELETE FROM mod_dlc_requirements WHERE game_id = ? AND mod_uid = ?",
                (game_id, str(mod_uid)),
            )

            deduped_reqs: dict[str, tuple[str, str, str, str, str, str, int]] = {}
            for r in requirements:
                req_m_id = normalize_mod_uid(r["req_mod_uid"])
                r_name = str(r.get("req_mod_name") or r.get("mod_name") or "")
                notes = str(r.get("notes") or "")
                url = str(r.get("url") or "").strip()
                is_ext = bool(r.get("is_external"))

                if req_m_id and req_m_id in deduped_reqs:
                    prev = deduped_reqs[req_m_id]
                    merged_name = prev[3] or r_name
                    prev_notes = prev[4]
                    if notes and notes not in prev_notes:
                        merged_notes = f"{prev_notes} • {notes}" if prev_notes else notes
                    else:
                        merged_notes = prev_notes
                    merged_url = prev[5] or url
                    deduped_reqs[req_m_id] = (
                        game_id,
                        str(mod_uid),
                        req_m_id,
                        merged_name,
                        merged_notes,
                        merged_url,
                        prev[6],
                    )
                else:
                    key = req_m_id
                    deduped_reqs[key] = (
                        game_id,
                        str(mod_uid),
                        req_m_id,
                        r_name,
                        notes,
                        url,
                        1 if is_ext else 0,
                    )

            req_rows = list(deduped_reqs.values())
            if req_rows:
                conn.executemany(
                    """
                    INSERT OR REPLACE INTO mod_requirements
                    (
                        game_id, mod_uid, req_mod_uid, req_mod_name,
                        notes, url, is_external
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    req_rows,
                )

            if dlc_reqs:
                dlc_rows = [
                    (
                        game_id,
                        str(mod_uid),
                        str(d.get("dlc_id", "")),
                        d.get("dlc_name", ""),
                        d.get("notes", ""),
                    )
                    for d in dlc_reqs
                    if d.get("dlc_id") or d.get("dlc_name")
                ]
                if dlc_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO mod_dlc_requirements
                        (game_id, mod_uid, dlc_id, dlc_name, notes)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        dlc_rows,
                    )

            conn.execute(
                """
                INSERT OR REPLACE INTO mod_requirements_sync
                (game_id, mod_uid, synced_timestamp)
                VALUES (?, ?, ?)
                """,
                (game_id, str(mod_uid), int(time.time())),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, str(mod_uid))

    def has_mod_requirements_synced(self, game_id: str, mod_uid: str) -> bool:
        """Check if requirements for a mod have been synced from Nexus."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT 1 FROM mod_requirements_sync
                WHERE game_id = ? AND mod_uid = ?
                """,
                (game_id, str(mod_uid)),
            )
            return cur.fetchone() is not None

    def get_synced_mod_uids(self, game_id: str, mod_uids: list[str] | None = None) -> set[str]:
        """Get set of mod IDs whose requirements have been synced from Nexus."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT mod_uid FROM mod_requirements_sync WHERE game_id = ?",
                (game_id,),
            )
            synced = {str(row["mod_uid"]) for row in cur.fetchall()}
            if mod_uids is not None:
                target_set = {str(mid) for mid in mod_uids}
                return synced.intersection(target_set)
            return synced

    def get_mod_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve requirements for a mod combined with user overrides."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT
                    r.game_id,
                    r.mod_uid,
                    r.req_mod_uid,
                    r.req_mod_name,
                    r.notes,
                    r.url,
                    r.is_external,
                    COALESCE(o.is_ignored, 0) as is_ignored,
                    o.is_optional_override as is_optional_override,
                    o.replacement_mod_uid,
                    o.replacement_mod_name,
                    i.provider_mod_id as provider_mod_id
                FROM mod_requirements r
                LEFT JOIN mod_requirement_overrides o
                    ON r.game_id = o.game_id
                    AND r.mod_uid = o.mod_uid
                    AND r.req_mod_uid = o.req_mod_uid
                LEFT JOIN mod_identities i
                    ON r.game_id = i.game_domain
                    AND r.req_mod_uid = i.mod_uid
                WHERE r.game_id = ?
                    AND r.mod_uid = ?
                    AND COALESCE(o.is_deleted, 0) = 0
                ORDER BY r.is_external ASC, r.req_mod_name ASC
                """,
                (game_id, str(mod_uid)),
            )
            results = []
            for row in cur.fetchall():
                url = row["url"] or ""
                req_mod_uid = row["req_mod_uid"]
                is_external = bool(row["is_external"])
                results.append(
                    {
                        "game_id": row["game_id"],
                        "mod_uid": row["mod_uid"],
                        "req_mod_uid": req_mod_uid,
                        "provider_mod_id": row["provider_mod_id"],
                        "req_mod_name": row["req_mod_name"] or "",
                        "notes": row["notes"] or "",
                        "url": url,
                        "is_external": is_external,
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
                )
            return results

    def get_mod_dlc_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve DLC requirements for a mod."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT game_id, mod_uid, dlc_id, dlc_name, notes
                FROM mod_dlc_requirements
                WHERE game_id = ? AND mod_uid = ?
                ORDER BY dlc_name ASC
                """,
                (game_id, str(mod_uid)),
            )
            return [
                {
                    "game_id": row["game_id"],
                    "mod_uid": row["mod_uid"],
                    "dlc_id": row["dlc_id"],
                    "dlc_name": row["dlc_name"] or "",
                    "notes": row["notes"] or "",
                }
                for row in cur.fetchall()
            ]

    def delete_mod_requirements(self, game_id: str, mod_uid: str) -> None:
        """Permanently delete all requirement records and overrides for a mod."""
        m_id = str(mod_uid)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_requirements WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
            conn.execute(
                "DELETE FROM mod_dlc_requirements WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
            conn.execute(
                "DELETE FROM mod_requirements_sync WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
            conn.execute(
                "DELETE FROM custom_mod_requirements WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
            conn.execute(
                "DELETE FROM mod_requirement_overrides WHERE game_id = ? AND mod_uid = ?",
                (game_id, m_id),
            )
        invalidate_requirements_cache(self.conn_mgr, game_id, m_id)

    def delete_mod_requirements_batch(self, game_id: str, mod_uids: list[str]) -> None:
        """Permanently delete all requirement records for a batch of mods."""
        if not mod_uids:
            return
        m_ids = [str(mid) for mid in mod_uids]
        ph = ",".join("?" for _ in m_ids)
        params = [game_id] + m_ids
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                f"DELETE FROM mod_requirements WHERE game_id = ? AND mod_uid IN ({ph})",
                params,
            )
            conn.execute(
                f"DELETE FROM mod_dlc_requirements WHERE game_id = ? AND mod_uid IN ({ph})",
                params,
            )
            conn.execute(
                f"DELETE FROM mod_requirements_sync WHERE game_id = ? AND mod_uid IN ({ph})",
                params,
            )
            conn.execute(
                f"DELETE FROM custom_mod_requirements WHERE game_id = ? AND mod_uid IN ({ph})",
                params,
            )
            conn.execute(
                f"DELETE FROM mod_requirement_overrides WHERE game_id = ? AND mod_uid IN ({ph})",
                params,
            )
        invalidate_requirements_cache(self.conn_mgr, game_id)

    def reset_dependency_db(self, game_id: str | None = None) -> None:
        """Reset all tables related to dependencies and requirements."""
        tables = [
            "mod_requirements",
            "mod_dlc_requirements",
            "mod_requirements_sync",
            "mod_requirement_overrides",
            "mod_dependency_aliases",
            "custom_mod_requirements",
            "mod_framework_overrides",
        ]
        with self.conn_mgr.get_connection() as conn:
            for table in tables:
                if game_id:
                    conn.execute(
                        f"DELETE FROM {table} WHERE game_id = ?",
                        (game_id,),
                    )
                else:
                    conn.execute(f"DELETE FROM {table}")
        self.conn_mgr.vacuum()
        invalidate_requirements_cache(
            self.conn_mgr,
            game_id if game_id else None,
            publish_event=bool(game_id),
        )
