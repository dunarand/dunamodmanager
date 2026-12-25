"""Repository for mod update tracking and ignored update versions."""

import time

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.models.mod_identity import normalize_game_domain


class UpdatesRepository:
    """Handles CRUD operations for ignoring mod updates and update tracking."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def set_mod_update_ignored(
        self,
        game_id: str,
        mod_uid: str,
        ignored_version: str = "",
        ignored: bool = True,
    ) -> None:
        """Mark or unmark a mod update as ignored."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            if ignored:
                now = int(time.time())
                conn.execute(
                    """
                    INSERT INTO mod_ignored_updates (
                        game_id, mod_uid, ignored_version, ignored_timestamp
                    )
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(game_id, mod_uid) DO UPDATE SET
                        ignored_version = excluded.ignored_version,
                        ignored_timestamp = excluded.ignored_timestamp
                    """,
                    (domain, str(mod_uid), ignored_version, now),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM mod_ignored_updates
                    WHERE game_id = ? AND mod_uid = ?
                    """,
                    (domain, str(mod_uid)),
                )

    def is_mod_update_ignored(
        self, game_id: str, mod_uid: str, candidate_version: str | None = None
    ) -> bool:
        """Check if updates are ignored for a mod (optionally checking a specific version)."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT ignored_version FROM mod_ignored_updates
                WHERE game_id = ? AND mod_uid = ?
                """,
                (domain, str(mod_uid)),
            )
            row = cur.fetchone()
            if not row:
                return False
            ignored_ver = row["ignored_version"]
            if not ignored_ver:  # All updates ignored
                return True
            if candidate_version and ignored_ver.strip() == candidate_version.strip():
                return True
            return False

    def get_all_ignored_updates(self, game_id: str) -> dict[str, str]:
        """Return a mapping of mod_uid -> ignored_version for a game."""
        domain = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT mod_uid, ignored_version FROM mod_ignored_updates
                WHERE game_id = ?
                """,
                (domain,),
            )
            return {
                str(row["mod_uid"]): str(row["ignored_version"] or "") for row in cur.fetchall()
            }
