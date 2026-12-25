"""Repository for managing mod deploy order and asset priorities."""

import logging
import sqlite3
import time
from collections.abc import Mapping, Sequence
from typing import Any

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.profiles_repo import ensure_order_profile
from dunamodmanager.core.models.enums import DeployOrderTier

logger = logging.getLogger(__name__)


class DeployOrderRepository:
    """Handles CRUD operations and renumbering for profile-specific mod deploy orders."""

    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr

    def get_ordered_mods(self, game_id: str, profile_id: str) -> list[sqlite3.Row]:
        """Fetch all mod deploy order records for a profile, sorted by order_index ASC."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT game_id, profile_id, mod_uid, tier, tier_index, order_index
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY order_index ASC
                """,
                (game_id, profile_id),
            )
            return cur.fetchall()

    def get_mods_by_tier(self, game_id: str, profile_id: str, tier: str) -> list[sqlite3.Row]:
        """Fetch all mod deploy order records for a profile within a tier.

        Sorted by tier_index ASC.
        """
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT game_id, profile_id, mod_uid, tier, tier_index, order_index
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ? AND tier = ?
                ORDER BY tier_index ASC, order_index ASC
                """,
                (game_id, profile_id, tier),
            )
            return cur.fetchall()

    def get_mod_tier_info(
        self, game_id: str, profile_id: str, mod_uid: str
    ) -> dict[str, Any] | None:
        """Get tier and index metadata for a specific mod in a profile."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT tier, tier_index, order_index
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                """,
                (game_id, profile_id, mod_uid),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "tier": str(row["tier"]),
                "tier_index": int(row["tier_index"]),
                "order_index": int(row["order_index"]),
            }

    def get_mod_order_index(self, game_id: str, profile_id: str, mod_uid: str) -> int | None:
        """Get the deploy order index for a specific mod in a profile."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT order_index
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                """,
                (game_id, profile_id, mod_uid),
            )
            row = cur.fetchone()
            return int(row["order_index"]) if row is not None else None

    def set_mod_order(
        self,
        game_id: str,
        profile_id: str,
        mod_uid: str,
        order_index: int,
        tier: str | None = None,
        tier_index: int = 0,
    ) -> None:
        """Set or update the deploy order index and tier for a mod in a profile."""
        if tier is None:
            if order_index < 1000:
                tier = DeployOrderTier.HEAD
            elif order_index >= 9000:
                tier = DeployOrderTier.TAIL
            else:
                tier = DeployOrderTier.BODY
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            ensure_order_profile(conn, game_id, profile_id, now)
            conn.execute(
                """
                INSERT INTO mod_deploy_order (
                    game_id, profile_id, mod_uid, tier, tier_index, order_index
                )
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, profile_id, mod_uid) DO UPDATE SET
                    tier = excluded.tier,
                    tier_index = excluded.tier_index,
                    order_index = excluded.order_index
                """,
                (game_id, profile_id, mod_uid, tier, tier_index, order_index),
            )

    def set_mod_tier(
        self,
        game_id: str,
        profile_id: str,
        mod_uid: str,
        tier: str,
        tier_index: int = 0,
        order_index: int | None = None,
    ) -> None:
        """Update the tier and tier_index for a mod in a profile."""
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            ensure_order_profile(conn, game_id, profile_id, now)
            if order_index is not None:
                conn.execute(
                    """
                    INSERT INTO mod_deploy_order (
                        game_id, profile_id, mod_uid, tier, tier_index, order_index
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(game_id, profile_id, mod_uid) DO UPDATE SET
                        tier = excluded.tier,
                        tier_index = excluded.tier_index,
                        order_index = excluded.order_index
                    """,
                    (game_id, profile_id, mod_uid, tier, tier_index, order_index),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO mod_deploy_order (
                        game_id, profile_id, mod_uid, tier, tier_index, order_index
                    )
                    VALUES (?, ?, ?, ?, ?, 1000)
                    ON CONFLICT(game_id, profile_id, mod_uid) DO UPDATE SET
                        tier = excluded.tier,
                        tier_index = excluded.tier_index
                    """,
                    (game_id, profile_id, mod_uid, tier, tier_index),
                )

    def set_batch_mod_orders(
        self,
        game_id: str,
        profile_id: str,
        orders: Sequence[tuple[str, int] | tuple[str, str, int, int | None]],
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Set or update deploy order indexes for multiple mods in a single atomic transaction.

        Args:
            game_id: Identifier of the game.
            profile_id: Identifier of the mod profile.
            orders: Parent UUIDs with either an order index or tier/index/order values.
            conn: Optional existing SQLite connection for multi-statement transaction grouping.
        """
        if not orders:
            return

        to_delete: list[str] = []
        to_upsert: list[tuple[str, str, str, str, int, int]] = []
        for item in orders:
            if len(item) == 4:
                mid, tier, t_idx, ord_idx = item  # type: ignore[misc]
                tier_str = str(tier)
                if tier_str in (DeployOrderTier.UNORDERED, "UNORDERED") or ord_idx is None:
                    to_delete.append(str(mid))
                else:
                    to_upsert.append(
                        (game_id, profile_id, str(mid), tier_str, int(t_idx), int(ord_idx))
                    )
            else:
                mid, ord_idx = item  # type: ignore[misc]
                if ord_idx is None:
                    to_delete.append(str(mid))
                else:
                    ord_int = int(ord_idx)
                    derived_tier = "BODY"
                    if ord_int < 1000:
                        derived_tier = "HEAD"
                    elif ord_int >= 9000:
                        derived_tier = "TAIL"
                    to_upsert.append(
                        (game_id, profile_id, str(mid), derived_tier, ord_int, ord_int)
                    )

        now = int(time.time())

        def _execute(c: sqlite3.Connection) -> None:
            ensure_order_profile(c, game_id, profile_id, now)
            if to_delete:
                c.executemany(
                    """
                    DELETE FROM mod_deploy_order
                    WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                    """,
                    [(game_id, profile_id, mid) for mid in to_delete],
                )
            if to_upsert:
                c.executemany(
                    """
                    INSERT INTO mod_deploy_order (
                        game_id, profile_id, mod_uid, tier, tier_index, order_index
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(game_id, profile_id, mod_uid) DO UPDATE SET
                        tier = excluded.tier,
                        tier_index = excluded.tier_index,
                        order_index = excluded.order_index
                    """,
                    to_upsert,
                )

        if conn is not None:
            _execute(conn)
        else:
            with self.conn_mgr.get_connection() as c:
                _execute(c)

    def renumber_orders(
        self,
        game_id: str,
        profile_id: str,
        step_size: int = 10,
        tiered: bool = False,
    ) -> None:
        """Renumber all mod deploy orders sequentially spaced by step_size.

        Preserves existing relative ordering while normalizing gaps and fixing conflicts.
        If tiered is True, normalizes within HEAD (100+), BODY (1000+), and TAIL (9000+).
        """
        if step_size <= 0:
            step_size = 10

        if tiered:
            self.renumber_tiered_orders(game_id, profile_id, step_size=step_size)
            return

        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT mod_uid, tier
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY order_index ASC
                """,
                (game_id, profile_id),
            )
            rows = cur.fetchall()
            if not rows:
                return

            updates = [
                ((idx + 1) * step_size, idx + 1, game_id, profile_id, str(row["mod_uid"]))
                for idx, row in enumerate(rows)
            ]
            conn.executemany(
                """
                UPDATE mod_deploy_order
                SET order_index = ?, tier_index = ?
                WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                """,
                updates,
            )

    def renumber_tiered_orders(
        self,
        game_id: str,
        profile_id: str,
        step_size: int = 10,
    ) -> None:
        """Renumber deploy orders respecting HEAD, BODY, and TAIL boundary offsets."""
        if step_size <= 0:
            step_size = 10

        tier_bases = {
            DeployOrderTier.HEAD: 100,
            DeployOrderTier.BODY: 1000,
            DeployOrderTier.TAIL: 9000,
        }

        with self.conn_mgr.get_connection() as conn:
            for tier_name, base_offset in tier_bases.items():
                cur = conn.execute(
                    """
                    SELECT mod_uid
                    FROM mod_deploy_order
                    WHERE game_id = ? AND profile_id = ? AND tier = ?
                    ORDER BY tier_index ASC, order_index ASC
                    """,
                    (game_id, profile_id, tier_name),
                )
                rows = cur.fetchall()
                if not rows:
                    continue

                updates = [
                    (
                        base_offset + (idx * step_size),
                        idx + 1,
                        game_id,
                        profile_id,
                        str(row["mod_uid"]),
                    )
                    for idx, row in enumerate(rows)
                ]
                conn.executemany(
                    """
                    UPDATE mod_deploy_order
                    SET order_index = ?, tier_index = ?
                    WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                    """,
                    updates,
                )

    def remove_batch_mod_orders(
        self,
        game_id: str,
        profile_id: str,
        mod_uids: Sequence[str],
    ) -> None:
        """Remove deploy orders for multiple mods in a single atomic transaction."""
        if not mod_uids:
            return
        with self.conn_mgr.get_connection() as conn:
            conn.executemany(
                """
                DELETE FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                """,
                [(game_id, profile_id, str(mid)) for mid in mod_uids],
            )

    def remove_mod_order(self, game_id: str, profile_id: str, mod_uid: str) -> None:
        """Remove a mod from the deploy order table for a profile."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ? AND mod_uid = ?
                """,
                (game_id, profile_id, mod_uid),
            )

    def get_plugin_load_orders(self, game_id: str, profile_id: str) -> list[sqlite3.Row]:
        """Fetch all plugin load order records for a profile, sorted by load_index ASC."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT game_id, profile_id, plugin_name, load_index, enabled, mod_uid, tier
                FROM plugin_load_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY load_index ASC
                """,
                (game_id, profile_id),
            )
            return cur.fetchall()

    def get_plugin_order_map(self, game_id: str, profile_id: str) -> dict[str, int]:
        """Return a mapping of plugin_name (lowercase) to load_index for a profile."""
        rows = self.get_plugin_load_orders(game_id, profile_id)
        return {str(r["plugin_name"]).lower(): int(r["load_index"]) for r in rows}

    def set_plugin_load_orders(
        self,
        game_id: str,
        profile_id: str,
        entries: Sequence[tuple[str, int, int, str | None, str]],
        replace: bool = False,
        conn: sqlite3.Connection | None = None,
    ) -> None:
        """Bulk replace or upsert plugin load orders for a profile.

        entries tuple format: (plugin_name, load_index, enabled, mod_uid, tier)
        """
        if not entries and not replace:
            return
        now = int(time.time())

        def _execute(c: sqlite3.Connection) -> None:
            ensure_order_profile(c, game_id, profile_id, now)
            if replace:
                c.execute(
                    "DELETE FROM plugin_load_order WHERE game_id = ? AND profile_id = ?",
                    (game_id, profile_id),
                )
            if entries:
                c.executemany(
                    """
                    INSERT INTO plugin_load_order (
                        game_id, profile_id, plugin_name, load_index, enabled, mod_uid, tier
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(game_id, profile_id, plugin_name) DO UPDATE SET
                        load_index = excluded.load_index,
                        enabled = excluded.enabled,
                        mod_uid = excluded.mod_uid,
                        tier = excluded.tier
                    """,
                    [
                        (game_id, profile_id, name, idx, en, mid, tier)
                        for name, idx, en, mid, tier in entries
                    ],
                )

        if conn is not None:
            _execute(conn)
        else:
            with self.conn_mgr.get_connection() as c:
                _execute(c)

    def persist_imported_plugin_orders(
        self,
        game_id: str,
        profile_id: str,
        entries: Sequence[tuple[str, int, int, str | None, str]],
        batch_orders: Sequence[tuple[str, str, int, int]] | None = None,
        replace: bool = True,
    ) -> None:
        """Atomically persist imported plugin load orders and parent mod orders.

        All operations execute within a single transaction.
        """
        with self.conn_mgr.get_connection() as conn:
            self.set_plugin_load_orders(game_id, profile_id, entries, replace=replace, conn=conn)
            if batch_orders:
                self.set_batch_mod_orders(game_id, profile_id, batch_orders, conn=conn)

    def snapshot_plugin_load_orders(self, game_id: str, profile_id: str) -> dict[str, Any]:
        """Capture exact plugin_load_order rows for rollback."""
        with self.conn_mgr.get_connection() as conn:
            rows = conn.execute(
                """
                SELECT plugin_name, load_index, enabled, mod_uid, tier
                FROM plugin_load_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY load_index ASC, plugin_name ASC
                """,
                (game_id, profile_id),
            ).fetchall()
        return {
            "rows": [
                (
                    str(r["plugin_name"]),
                    int(r["load_index"]),
                    int(r["enabled"]),
                    str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                    str(r["tier"] or "BODY"),
                )
                for r in rows
            ]
        }

    def restore_plugin_load_orders(
        self,
        game_id: str,
        profile_id: str,
        snapshot: Mapping[str, Any],
    ) -> None:
        """Atomically restore plugin_load_order rows from snapshot."""
        raw_rows = snapshot.get("rows") or []
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM plugin_load_order WHERE game_id = ? AND profile_id = ?",
                (game_id, profile_id),
            )
            if raw_rows:
                ensure_order_profile(conn, game_id, profile_id, now)
                conn.executemany(
                    """
                    INSERT INTO plugin_load_order (
                        game_id, profile_id, plugin_name, load_index, enabled, mod_uid, tier
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            game_id,
                            profile_id,
                            str(entry[0]),
                            int(entry[1]),
                            int(entry[2]),
                            str(entry[3]) if entry[3] is not None else None,
                            str(entry[4]),
                        )
                        for entry in raw_rows
                    ],
                )

    def delete_plugin_load_orders(
        self,
        game_id: str,
        profile_id: str,
        plugin_names: Sequence[str],
    ) -> int:
        """Delete specific plugin_load_order rows for intentional removal."""
        if not plugin_names:
            return 0
        with self.conn_mgr.get_connection() as conn:
            cur = conn.executemany(
                """
                DELETE FROM plugin_load_order
                WHERE game_id = ? AND profile_id = ? AND LOWER(plugin_name) = LOWER(?)
                """,
                [(game_id, profile_id, name) for name in plugin_names],
            )
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    def snapshot_profile_orders(self, game_id: str, profile_id: str) -> dict[str, Any]:
        """Capture exact profile existence, mod_deploy_order, and plugin_load_order rows."""
        with self.conn_mgr.get_connection() as conn:
            prof_row = conn.execute(
                "SELECT 1 FROM mod_profiles WHERE game_id = ? AND profile_id = ?",
                (game_id, profile_id),
            ).fetchone()
            rows = conn.execute(
                """
                SELECT mod_uid, tier, tier_index, order_index
                FROM mod_deploy_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY order_index ASC, mod_uid ASC
                """,
                (game_id, profile_id),
            ).fetchall()
            plugin_rows = conn.execute(
                """
                SELECT plugin_name, load_index, enabled, mod_uid, tier
                FROM plugin_load_order
                WHERE game_id = ? AND profile_id = ?
                ORDER BY load_index ASC, plugin_name ASC
                """,
                (game_id, profile_id),
            ).fetchall()
        return {
            "profile_existed": prof_row is not None,
            "rows": [
                [
                    str(r["mod_uid"]),
                    str(r["tier"] or DeployOrderTier.BODY),
                    int(r["tier_index"] or 0),
                    int(r["order_index"]),
                ]
                for r in rows
            ],
            "plugin_rows": [
                [
                    str(r["plugin_name"]),
                    int(r["load_index"]),
                    int(r["enabled"]),
                    str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                    str(r["tier"] or DeployOrderTier.BODY),
                ]
                for r in plugin_rows
            ],
        }

    def restore_profile_orders(
        self,
        game_id: str,
        profile_id: str,
        snapshot: Mapping[str, Any],
    ) -> None:
        """Atomically restore mod_deploy_order, plugin_load_order, and profile state."""
        raw_rows = snapshot.get("rows") or []
        has_plugin_snapshot = "plugin_rows" in snapshot
        raw_plugin_rows = snapshot.get("plugin_rows") or []
        profile_existed = bool(snapshot.get("profile_existed", True))
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_deploy_order WHERE game_id = ? AND profile_id = ?",
                (game_id, profile_id),
            )
            if has_plugin_snapshot:
                conn.execute(
                    "DELETE FROM plugin_load_order WHERE game_id = ? AND profile_id = ?",
                    (game_id, profile_id),
                )
            if raw_rows or (has_plugin_snapshot and raw_plugin_rows):
                ensure_order_profile(conn, game_id, profile_id, now)
            if raw_rows:
                conn.executemany(
                    """
                    INSERT INTO mod_deploy_order (
                        game_id, profile_id, mod_uid, tier, tier_index, order_index
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            game_id,
                            profile_id,
                            str(entry[0]),
                            str(entry[1]),
                            int(entry[2]),
                            int(entry[3]),
                        )
                        for entry in raw_rows
                    ],
                )
            if has_plugin_snapshot and raw_plugin_rows:
                conn.executemany(
                    """
                    INSERT INTO plugin_load_order (
                        game_id, profile_id, plugin_name, load_index, enabled, mod_uid, tier
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            game_id,
                            profile_id,
                            str(entry[0]),
                            int(entry[1]),
                            int(entry[2]),
                            str(entry[3]) if entry[3] is not None else None,
                            str(entry[4]),
                        )
                        for entry in raw_plugin_rows
                    ],
                )
            if (
                not raw_rows
                and not (has_plugin_snapshot and raw_plugin_rows)
                and not profile_existed
            ):
                conn.execute(
                    """
                    DELETE FROM mod_profiles
                    WHERE game_id = ? AND profile_id = ?
                      AND NOT EXISTS (
                          SELECT 1 FROM mod_profile_states
                          WHERE game_id = ? AND profile_id = ?
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM mod_overwrites
                          WHERE game_id = ? AND profile_id = ?
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM mod_staging_recipes
                          WHERE game_id = ? AND profile_id = ?
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM plugin_load_order
                          WHERE game_id = ? AND profile_id = ?
                      )
                    """,
                    (
                        game_id,
                        profile_id,
                        game_id,
                        profile_id,
                        game_id,
                        profile_id,
                        game_id,
                        profile_id,
                        game_id,
                        profile_id,
                    ),
                )
