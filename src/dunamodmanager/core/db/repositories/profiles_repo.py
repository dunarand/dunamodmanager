"""Repository for mod loadout profiles and state snapshots."""

import json
import logging
import sqlite3
import time
from functools import partial
from typing import Any

from dunamodmanager.core.db.connection import ConnectionManager, after_commit
from dunamodmanager.core.events import ProfileActivated, event_bus
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain

logger = logging.getLogger(__name__)


def ensure_order_profile(conn: sqlite3.Connection, game_id: str, profile_id: str, now: int) -> None:
    """Create the parent for order or overwrite rows, preserving the active profile."""
    conn.execute(
        """
        INSERT INTO mod_profiles
            (game_id, profile_id, name, is_active, created_timestamp, updated_timestamp)
        VALUES (?, ?, ?, ? = 'default' AND NOT EXISTS (
            SELECT 1 FROM mod_profiles WHERE game_id = ? AND is_active = 1
        ), ?, ?)
        ON CONFLICT(game_id, profile_id) DO NOTHING
        """,
        (
            game_id,
            profile_id,
            "Default Profile" if profile_id == "default" else profile_id,
            profile_id,
            game_id,
            now,
            now,
        ),
    )


class ProfilesRepository:
    """Handles CRUD operations for mod profiles and profile state mappings."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def create_profile(self, game_id: str, profile_id: str, name: str) -> None:
        """Create a new mod profile."""
        domain = normalize_game_domain(game_id)
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_profiles (
                    game_id, profile_id, name, is_active, created_timestamp, updated_timestamp
                )
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(game_id, profile_id) DO UPDATE SET
                    name = excluded.name,
                    updated_timestamp = excluded.updated_timestamp
                """,
                (domain, profile_id, name, now, now),
            )

    def insert_profile(self, game_id: str, profile_id: str, name: str) -> bool:
        """Insert a brand-new profile row without overwriting an existing ID.

        Returns True when a new row was inserted and False when (game_id, profile_id)
        already exists (avoiding raising inside nested connection scopes).
        """
        domain = normalize_game_domain(game_id)
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO mod_profiles (
                    game_id, profile_id, name, is_active, created_timestamp, updated_timestamp
                )
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(game_id, profile_id) DO NOTHING
                """,
                (domain, profile_id, name, now, now),
            )
            return cur.rowcount == 1

    def get_profiles(self, game_id: str) -> list[sqlite3.Row]:
        """Get all profiles for a game."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT * FROM mod_profiles WHERE game_id = ? ORDER BY created_timestamp ASC",
                (domain,),
            )
            return cur.fetchall()

    def get_active_profile(self, game_id: str) -> sqlite3.Row | None:
        """Get the currently active profile for a game."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            return self._active_profile(conn, domain)

    @staticmethod
    def _active_profile(conn: sqlite3.Connection, domain: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM mod_profiles WHERE game_id = ? AND is_active = 1", (domain,)
        ).fetchone()

    def ensure_default_profile(self, game_id: str) -> sqlite3.Row:
        """Ensure at least one profile exists for the game and return the active/default profile.

        If no profiles exist:
        1. Creates 'default' profile.
        2. Snapshots current local_files status (if any) as the default profile state.
        3. Marks 'default' as active.
        """
        domain = normalize_game_domain(game_id)
        activated = False
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            active = self._active_profile(conn, domain)
            if active is None:
                first = conn.execute(
                    "SELECT profile_id FROM mod_profiles WHERE game_id = ? "
                    "ORDER BY created_timestamp, profile_id LIMIT 1",
                    (domain,),
                ).fetchone()
                if first:
                    profile_id = first["profile_id"]
                    conn.execute(
                        "UPDATE mod_profiles SET is_active = 1 "
                        "WHERE game_id = ? AND profile_id = ?",
                        (domain, profile_id),
                    )
                    activated = True
                else:
                    ensure_order_profile(conn, domain, "default", int(time.time()))
                active = self._active_profile(conn, domain)
                if active is None:
                    raise sqlite3.IntegrityError(f"No active profile after initializing {domain}")
            if (
                not activated
                and not conn.execute(
                    "SELECT 1 FROM mod_profile_states WHERE game_id = ? AND profile_id = ? LIMIT 1",
                    (domain, active["profile_id"]),
                ).fetchone()
            ):
                self._snapshot_local_files_into_profile(conn, domain, active["profile_id"])

        if activated:
            after_commit(
                self.conn_mgr,
                partial(
                    event_bus.publish,
                    ProfileActivated(game_id=domain, profile_id=active["profile_id"]),
                ),
            )
        return active

    def _snapshot_local_files_into_profile(
        self, conn: sqlite3.Connection, domain: str, profile_id: str
    ) -> None:
        """Snapshot current local_files status into profile states."""
        conn.execute(
            """
            INSERT INTO mod_profile_states (game_id, profile_id, mod_uid, file_name, status)
            SELECT game_id, ?, mod_uid, file_name, COALESCE(status, 'None')
            FROM local_files WHERE game_id = ? AND file_name != ''
            ON CONFLICT(game_id, profile_id, file_name) DO NOTHING
            """,
            (profile_id, domain),
        )

    def set_active_profile(self, game_id: str, profile_id: str) -> None:
        """Set a profile as active atomically, emitting ProfileActivated only after commit."""
        domain = normalize_game_domain(game_id)
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if profile_id == "default":
                conn.execute(
                    """
                    INSERT OR IGNORE INTO mod_profiles (
                        game_id, profile_id, name, is_active, created_timestamp, updated_timestamp
                    )
                    VALUES (?, 'default', 'Default Profile', 0, ?, ?)
                    """,
                    (domain, now, now),
                )
            exists_row = conn.execute(
                "SELECT 1 FROM mod_profiles WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            ).fetchone()
            if exists_row is None:
                raise ValueError(f"Profile '{profile_id}' does not exist for game '{domain}'.")
            conn.execute(
                "UPDATE mod_profiles SET is_active = 0 WHERE game_id = ?",
                (domain,),
            )
            conn.execute(
                "UPDATE mod_profiles SET is_active = 1 WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
        after_commit(
            self.conn_mgr,
            partial(event_bus.publish, ProfileActivated(game_id=domain, profile_id=profile_id)),
        )

    def restore_active_profile(self, game_id: str, profile_id: str | None) -> None:
        """Restore is_active flag quietly during rollback without emitting ProfileActivated."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "UPDATE mod_profiles SET is_active = 0 WHERE game_id = ?",
                (domain,),
            )
            if profile_id is not None:
                conn.execute(
                    "UPDATE mod_profiles SET is_active = 1 WHERE game_id = ? AND profile_id = ?",
                    (domain, profile_id),
                )

    def delete_profile(self, game_id: str, profile_id: str) -> None:
        """Delete a profile and its saved states.

        Cannot delete the default profile or the currently active profile.
        """
        domain = normalize_game_domain(game_id)
        if profile_id == "default":
            raise ValueError("Cannot delete the default profile.")

        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            active = self._active_profile(conn, domain)
            if active and active["profile_id"] == profile_id:
                raise ValueError(
                    "Cannot delete the active profile. Switch to another profile first."
                )

            conn.execute(
                "DELETE FROM mod_deploy_order WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            conn.execute(
                "DELETE FROM mod_profile_states WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            conn.execute(
                "DELETE FROM mod_overwrites WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            conn.execute(
                "DELETE FROM mod_staging_recipes WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            conn.execute(
                "DELETE FROM mod_profiles WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )

    def rename_profile(self, game_id: str, profile_id: str, new_name: str) -> None:
        """Rename an existing profile."""
        domain = normalize_game_domain(game_id)
        clean_name = new_name.strip()
        if not clean_name:
            raise ValueError("Profile name cannot be empty.")

        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT profile_id, name FROM mod_profiles WHERE game_id = ?", (domain,)
            )
            for p in existing:
                if (
                    str(p["profile_id"]) != str(profile_id)
                    and str(p["name"]).strip().lower() == clean_name.lower()
                ):
                    raise ValueError(f"A profile named '{clean_name}' already exists.")
            conn.execute(
                """
                UPDATE mod_profiles
                SET name = ?, updated_timestamp = ?
                WHERE game_id = ? AND profile_id = ?
                """,
                (clean_name, now, domain, profile_id),
            )

    def save_profile_state(
        self,
        game_id: str,
        profile_id: str,
        states: list[dict[str, Any]],
    ) -> None:
        """Save/overwrite full mod states for a profile."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_profile_states WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            rows = [
                (
                    domain,
                    profile_id,
                    str(s.get("mod_uid", "")),
                    str(s.get("file_name", "")),
                    str(s.get("status", "Downloaded")),
                )
                for s in states
                if s.get("file_name")
            ]
            if rows:
                conn.executemany(
                    """
                    INSERT INTO mod_profile_states (
                        game_id, profile_id, mod_uid, file_name, status
                    )
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(game_id, profile_id, file_name) DO UPDATE SET
                        mod_uid = excluded.mod_uid,
                        status = excluded.status
                    """,
                    rows,
                )
            now = int(time.time())
            conn.execute(
                """
                UPDATE mod_profiles
                SET updated_timestamp = ?
                WHERE game_id = ? AND profile_id = ?
                """,
                (now, domain, profile_id),
            )

    def update_single_profile_state(
        self,
        game_id: str,
        profile_id: str,
        mod_uid: str,
        file_name: str,
        status: str,
    ) -> None:
        """Update or insert a single mod state within a profile."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO mod_profile_states (game_id, profile_id, mod_uid, file_name, status)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(game_id, profile_id, file_name) DO UPDATE SET
                    mod_uid = excluded.mod_uid,
                    status = excluded.status
                """,
                (domain, profile_id, mod_uid, file_name, status),
            )

    def get_profile_states(self, game_id: str, profile_id: str) -> list[sqlite3.Row]:
        """Get mod states for a profile."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT * FROM mod_profile_states WHERE game_id = ? AND profile_id = ?",
                (domain, profile_id),
            )
            return cur.fetchall()

    def get_archive_evidence_map(self, game_id: str) -> dict[tuple[str, str], dict[str, Any]]:
        """Return completed archive evidence (file_id, file_size, md5_hash) per component."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT mod_uid, file_name, file_id, file_size, md5_hash
                FROM downloaded_archives
                WHERE game_id = ? AND COALESCE(status, 'Completed') = 'Completed'
                ORDER BY COALESCE(downloaded_timestamp, 0) DESC, file_id DESC
                """,
                (domain,),
            ).fetchall()
        evidence: dict[tuple[str, str], dict[str, Any]] = {}
        for row in rows:
            key = (str(row["mod_uid"]), str(row["file_name"]))
            if key not in evidence:
                evidence[key] = {
                    "file_id": str(row["file_id"]) if row["file_id"] is not None else "",
                    "file_size": int(row["file_size"]) if row["file_size"] is not None else None,
                    "md5_hash": str(row["md5_hash"]) if row["md5_hash"] else "",
                }
        return evidence

    def get_profile_export_snapshot(
        self,
        game_id: str,
        profile_id: str,
        *,
        include_active_fallback: bool = True,
    ) -> dict[str, Any] | None:
        """Read profile metadata, states, and related rules in one consistent read snapshot.

        Returns None when the requested profile does not exist. When exporting the
        currently active profile and include_active_fallback is True, missing
        mod_profile_states entries are reconciled from local_files without ever
        borrowing active state for inactive profiles.
        """
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            started_read_txn = False
            if not conn.in_transaction:
                conn.execute("BEGIN")
                started_read_txn = True
            try:
                profile_row = conn.execute(
                    "SELECT * FROM mod_profiles WHERE game_id = ? AND profile_id = ?",
                    (domain, profile_id),
                ).fetchone()
                if profile_row is None:
                    return None

                state_rows = conn.execute(
                    """
                    SELECT
                        ps.mod_uid,
                        ps.file_name,
                        ps.status,
                        mi.source,
                        mi.provider_mod_id,
                        (
                            SELECT da.file_id
                            FROM downloaded_archives da
                            WHERE da.game_id = ps.game_id
                                AND da.mod_uid = ps.mod_uid
                                AND da.file_name = ps.file_name
                                AND COALESCE(da.status, 'Completed') = 'Completed'
                            ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                            LIMIT 1
                        ) AS file_id,
                        (
                            SELECT da.file_size
                            FROM downloaded_archives da
                            WHERE da.game_id = ps.game_id
                                AND da.mod_uid = ps.mod_uid
                                AND da.file_name = ps.file_name
                                AND COALESCE(da.status, 'Completed') = 'Completed'
                            ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                            LIMIT 1
                        ) AS file_size,
                        (
                            SELECT da.md5_hash
                            FROM downloaded_archives da
                            WHERE da.game_id = ps.game_id
                                AND da.mod_uid = ps.mod_uid
                                AND da.file_name = ps.file_name
                                AND COALESCE(da.status, 'Completed') = 'Completed'
                            ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                            LIMIT 1
                        ) AS md5_hash
                    FROM mod_profile_states ps
                    LEFT JOIN mod_identities mi
                        ON mi.game_domain = ps.game_id AND mi.mod_uid = ps.mod_uid
                    WHERE ps.game_id = ? AND ps.profile_id = ?
                    ORDER BY ps.mod_uid, ps.file_name
                    """,
                    (domain, profile_id),
                ).fetchall()

                states: list[dict[str, Any]] = []
                explicit_files: set[str] = set()
                for r in state_rows:
                    entry: dict[str, Any] = {
                        "mod_uid": str(r["mod_uid"]),
                        "file_name": str(r["file_name"]),
                        "status": str(r["status"]),
                    }
                    if r["source"]:
                        entry["source"] = str(r["source"])
                    if r["provider_mod_id"]:
                        entry["provider_mod_id"] = str(r["provider_mod_id"])
                    if r["file_id"] is not None:
                        entry["file_id"] = str(r["file_id"])
                    if r["file_size"] is not None:
                        entry["file_size"] = int(r["file_size"])
                    if r["md5_hash"]:
                        entry["md5_hash"] = str(r["md5_hash"])
                    states.append(entry)
                    explicit_files.add(entry["file_name"])

                reconciled_from_active_count = 0
                if include_active_fallback and bool(profile_row["is_active"]):
                    local_rows = conn.execute(
                        """
                        SELECT
                            lf.mod_uid,
                            lf.file_name,
                            COALESCE(lf.status, 'Downloaded') AS status,
                            mi.source,
                            mi.provider_mod_id,
                            (
                                SELECT da.file_id
                                FROM downloaded_archives da
                                WHERE da.game_id = lf.game_id
                                    AND da.mod_uid = lf.mod_uid
                                    AND da.file_name = lf.file_name
                                    AND COALESCE(da.status, 'Completed') = 'Completed'
                                ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                                LIMIT 1
                            ) AS file_id,
                            (
                                SELECT da.file_size
                                FROM downloaded_archives da
                                WHERE da.game_id = lf.game_id
                                    AND da.mod_uid = lf.mod_uid
                                    AND da.file_name = lf.file_name
                                    AND COALESCE(da.status, 'Completed') = 'Completed'
                                ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                                LIMIT 1
                            ) AS file_size,
                            (
                                SELECT da.md5_hash
                                FROM downloaded_archives da
                                WHERE da.game_id = lf.game_id
                                    AND da.mod_uid = lf.mod_uid
                                    AND da.file_name = lf.file_name
                                    AND COALESCE(da.status, 'Completed') = 'Completed'
                                ORDER BY COALESCE(da.downloaded_timestamp, 0) DESC, da.file_id DESC
                                LIMIT 1
                            ) AS md5_hash
                        FROM local_files lf
                        LEFT JOIN mod_identities mi
                            ON mi.game_domain = lf.game_id AND mi.mod_uid = lf.mod_uid
                        WHERE lf.game_id = ? AND lf.file_name != '' AND lf.mod_uid != ''
                        ORDER BY lf.mod_uid, lf.file_name
                        """,
                        (domain,),
                    ).fetchall()
                    for r in local_rows:
                        fn = str(r["file_name"])
                        if fn in explicit_files:
                            continue
                        entry = {
                            "mod_uid": str(r["mod_uid"]),
                            "file_name": fn,
                            "status": str(r["status"]),
                        }
                        if r["source"]:
                            entry["source"] = str(r["source"])
                        if r["provider_mod_id"]:
                            entry["provider_mod_id"] = str(r["provider_mod_id"])
                        if r["file_id"] is not None:
                            entry["file_id"] = str(r["file_id"])
                        if r["file_size"] is not None:
                            entry["file_size"] = int(r["file_size"])
                        if r["md5_hash"]:
                            entry["md5_hash"] = str(r["md5_hash"])
                        states.append(entry)
                        explicit_files.add(fn)
                        reconciled_from_active_count += 1
                    if reconciled_from_active_count:
                        states.sort(key=lambda item: (item["mod_uid"], item["file_name"]))

                order_rows = conn.execute(
                    """
                    SELECT
                        o.mod_uid, o.tier, o.tier_index, o.order_index,
                        mi.source, mi.provider_mod_id
                    FROM mod_deploy_order o
                    LEFT JOIN mod_identities mi
                        ON mi.game_domain = o.game_id AND mi.mod_uid = o.mod_uid
                    WHERE o.game_id = ? AND o.profile_id = ?
                    ORDER BY o.order_index ASC, o.mod_uid ASC
                    """,
                    (domain, profile_id),
                ).fetchall()
                deploy_orders: list[dict[str, Any]] = []
                for r in order_rows:
                    order_entry: dict[str, Any] = {
                        "mod_uid": str(r["mod_uid"]),
                        "tier": str(r["tier"] or "BODY"),
                        "tier_index": int(r["tier_index"] if r["tier_index"] is not None else 0),
                        "order_index": int(r["order_index"]),
                    }
                    if r["source"]:
                        order_entry["source"] = str(r["source"])
                    if r["provider_mod_id"]:
                        order_entry["provider_mod_id"] = str(r["provider_mod_id"])
                    deploy_orders.append(order_entry)

                plugin_rows = conn.execute(
                    """
                    SELECT
                        p.plugin_name, p.load_index, p.enabled, p.mod_uid, p.tier,
                        mi.source, mi.provider_mod_id
                    FROM plugin_load_order p
                    LEFT JOIN mod_identities mi
                        ON mi.game_domain = p.game_id AND mi.mod_uid = p.mod_uid
                    WHERE p.game_id = ? AND p.profile_id = ?
                    ORDER BY p.load_index ASC, p.plugin_name ASC
                    """,
                    (domain, profile_id),
                ).fetchall()
                plugin_load_orders: list[dict[str, Any]] = []
                for r in plugin_rows:
                    plugin_entry: dict[str, Any] = {
                        "plugin_name": str(r["plugin_name"]),
                        "load_index": int(r["load_index"]),
                        "enabled": bool(int(r["enabled"])),
                        "mod_uid": str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                        "tier": str(r["tier"] or "BODY"),
                    }
                    if r["source"]:
                        plugin_entry["source"] = str(r["source"])
                    if r["provider_mod_id"]:
                        plugin_entry["provider_mod_id"] = str(r["provider_mod_id"])
                    plugin_load_orders.append(plugin_entry)

                overwrite_rows = conn.execute(
                    """
                    SELECT
                        ow.dominant_mod_uid, ow.subordinate_mod_uid,
                        ow.dominant_component, ow.subordinate_component,
                        mi_d.source AS dominant_source,
                        mi_d.provider_mod_id AS dominant_provider_mod_id,
                        mi_s.source AS subordinate_source,
                        mi_s.provider_mod_id AS subordinate_provider_mod_id
                    FROM mod_overwrites ow
                    LEFT JOIN mod_identities mi_d
                        ON mi_d.game_domain = ow.game_id AND mi_d.mod_uid = ow.dominant_mod_uid
                    LEFT JOIN mod_identities mi_s
                        ON mi_s.game_domain = ow.game_id AND mi_s.mod_uid = ow.subordinate_mod_uid
                    WHERE ow.game_id = ? AND ow.profile_id = ?
                    ORDER BY
                        ow.dominant_mod_uid ASC,
                        ow.subordinate_mod_uid ASC,
                        ow.dominant_component ASC,
                        ow.subordinate_component ASC
                    """,
                    (domain, profile_id),
                ).fetchall()
                overwrites: list[dict[str, Any]] = []
                for r in overwrite_rows:
                    ow_entry: dict[str, Any] = {
                        "dominant_mod_uid": str(r["dominant_mod_uid"]),
                        "subordinate_mod_uid": str(r["subordinate_mod_uid"]),
                        "dominant_component": str(r["dominant_component"] or ""),
                        "subordinate_component": str(r["subordinate_component"] or ""),
                    }
                    if r["dominant_source"]:
                        ow_entry["dominant_source"] = str(r["dominant_source"])
                    if r["dominant_provider_mod_id"]:
                        ow_entry["dominant_provider_mod_id"] = str(r["dominant_provider_mod_id"])
                    if r["subordinate_source"]:
                        ow_entry["subordinate_source"] = str(r["subordinate_source"])
                    if r["subordinate_provider_mod_id"]:
                        ow_entry["subordinate_provider_mod_id"] = str(
                            r["subordinate_provider_mod_id"]
                        )
                    overwrites.append(ow_entry)

                recipe_rows = conn.execute(
                    """
                    SELECT
                        rc.mod_uid, rc.variant_key, rc.recipe_type, rc.recipe_data,
                        rc.archive_hash, rc.created_at, rc.updated_at,
                        mi.source, mi.provider_mod_id
                    FROM mod_staging_recipes rc
                    LEFT JOIN mod_identities mi
                        ON mi.game_domain = rc.game_id AND mi.mod_uid = rc.mod_uid
                    WHERE rc.game_id = ? AND rc.profile_id = ?
                    ORDER BY rc.mod_uid ASC, rc.variant_key ASC
                    """,
                    (domain, profile_id),
                ).fetchall()
                recipes: list[dict[str, Any]] = []
                for r in recipe_rows:
                    raw_data = r["recipe_data"]
                    try:
                        parsed_data = json.loads(raw_data) if isinstance(raw_data, str) else {}
                    except ValueError as err:
                        logger.warning(
                            "Skipping unreadable recipe JSON for %s/%s during export: %s",
                            r["mod_uid"],
                            profile_id,
                            err,
                        )
                        continue
                    if not isinstance(parsed_data, dict):
                        continue
                    rec_entry: dict[str, Any] = {
                        "mod_uid": str(r["mod_uid"]),
                        "variant_key": str(r["variant_key"] or ""),
                        "recipe_type": str(r["recipe_type"] or "file_filter"),
                        "recipe_data": parsed_data,
                        "archive_hash": str(r["archive_hash"]) if r["archive_hash"] else None,
                        "created_at": int(r["created_at"] or 0),
                        "updated_at": int(r["updated_at"] or 0),
                    }
                    if r["source"]:
                        rec_entry["source"] = str(r["source"])
                    if r["provider_mod_id"]:
                        rec_entry["provider_mod_id"] = str(r["provider_mod_id"])
                    recipes.append(rec_entry)

                return {
                    "profile": dict(profile_row),
                    "states": states,
                    "deploy_orders": deploy_orders,
                    "plugin_load_orders": plugin_load_orders,
                    "overwrites": overwrites,
                    "recipes": recipes,
                    "reconciled_from_active_count": reconciled_from_active_count,
                }
            finally:
                if started_read_txn and conn.in_transaction:
                    conn.rollback()

    def get_active_enabled_components(self, game_id: str) -> set[tuple[str, str]]:
        """Return enabled (mod UID, archive name) pairs from the active loadout."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            profile = self._active_profile(conn, domain)
            profile_id = str(profile["profile_id"]) if profile is not None else "default"
            rows = conn.execute(
                """
                SELECT lf.mod_uid, lf.file_name FROM local_files AS lf
                LEFT JOIN mod_profile_states AS ps
                    ON ps.game_id = lf.game_id AND ps.mod_uid = lf.mod_uid
                    AND ps.file_name = lf.file_name AND ps.profile_id = ?
                WHERE lf.game_id = ? AND COALESCE(ps.status, lf.status) = ? COLLATE NOCASE
                """,
                (profile_id, domain, ModStatus.ENABLED),
            )
            return {(str(row["mod_uid"]), str(row["file_name"])) for row in rows}

    def get_all_profile_metrics(self, game_id: str) -> dict[str, dict[str, int]]:
        """Get canonical metrics for all profiles of a game in a single query pass.

        Queries mod_user_options joined with mod_profile_states grouped by profile_id.
        Returns a dictionary mapping profile_id to:
          - total_mods
          - enabled_mods
          - active_tools
          - disabled_mods
          - downloaded_mods
        """
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur_check = conn.execute(
                "SELECT COUNT(*) AS cnt FROM mod_user_options WHERE game_id = ? OR game_id = ?",
                (domain, game_id),
            )
            check_row = cur_check.fetchone()
            has_user_options = (check_row["cnt"] if check_row else 0) > 0

            if has_user_options:
                cur = conn.execute(
                    """
                    SELECT
                        mp.profile_id,
                        COUNT(muo.mod_uid) AS total_mods,
                        COUNT(CASE WHEN mps.status = 'Enabled' THEN 1 END) AS enabled_mods,
                        COUNT(CASE WHEN mps.status = 'Active Tool' THEN 1 END) AS active_tools,
                        COUNT(
                            CASE WHEN mps.status IN ('Disabled', 'Staged') THEN 1 END
                        ) AS disabled_mods,
                        COUNT(
                            CASE WHEN mps.status IS NULL OR mps.status = 'Downloaded' THEN 1 END
                        ) AS downloaded_mods
                    FROM mod_profiles mp
                    CROSS JOIN mod_user_options muo
                        ON muo.game_id = ? OR muo.game_id = ?
                    LEFT JOIN mod_profile_states mps
                        ON (mps.game_id = ? OR mps.game_id = ?)
                        AND mp.profile_id = mps.profile_id
                        AND muo.active_file_name = mps.file_name
                    WHERE mp.game_id = ? OR mp.game_id = ?
                    GROUP BY mp.profile_id
                    """,
                    (domain, game_id, domain, game_id, domain, game_id),
                )
            else:
                cur = conn.execute(
                    """
                    SELECT
                        mp.profile_id,
                        COUNT(mps.file_name) AS total_mods,
                        COUNT(CASE WHEN mps.status = 'Enabled' THEN 1 END) AS enabled_mods,
                        COUNT(CASE WHEN mps.status = 'Active Tool' THEN 1 END) AS active_tools,
                        COUNT(
                            CASE WHEN mps.status IN ('Disabled', 'Staged') THEN 1 END
                        ) AS disabled_mods,
                        COUNT(CASE WHEN mps.status = 'Downloaded' THEN 1 END) AS downloaded_mods
                    FROM mod_profiles mp
                    LEFT JOIN mod_profile_states mps
                        ON (mps.game_id = ? OR mps.game_id = ?) AND mp.profile_id = mps.profile_id
                    WHERE mp.game_id = ? OR mp.game_id = ?
                    GROUP BY mp.profile_id
                    """,
                    (domain, game_id, domain, game_id),
                )

            metrics: dict[str, dict[str, int]] = {}
            for row in cur.fetchall():
                pid = str(row["profile_id"])
                metrics[pid] = {
                    "total_mods": int(row["total_mods"] or 0),
                    "enabled_mods": int(row["enabled_mods"] or 0),
                    "active_tools": int(row["active_tools"] or 0),
                    "disabled_mods": int(row["disabled_mods"] or 0),
                    "downloaded_mods": int(row["downloaded_mods"] or 0),
                }
            return metrics

    def get_profile_metrics(self, game_id: str, profile_id: str) -> dict[str, int]:
        """Get canonical metrics for a specific profile."""
        all_metrics = self.get_all_profile_metrics(game_id)
        return all_metrics.get(
            profile_id,
            {
                "total_mods": 0,
                "enabled_mods": 0,
                "active_tools": 0,
                "disabled_mods": 0,
                "downloaded_mods": 0,
            },
        )
