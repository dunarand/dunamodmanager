"""Repository for downloaded archives, download history, file hashes, and statistics."""

import sqlite3
import time

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.models.enums import DownloadStatus


class DownloadHistoryRepo:
    """Handles CRUD operations and statistics for downloaded archive records and history."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def delete_downloaded_archive_by_name(
        self,
        game_id: str,
        file_name: str,
        mod_uid: str | None = None,
        file_id: str | None = None,
    ) -> None:
        """Delete a downloaded archive record by filename, optionally scoped by mod/file ID."""
        clauses = ["game_id = ?", "file_name = ?"]
        params: list[str] = [game_id, file_name]
        if mod_uid is not None:
            clauses.append("mod_uid = ?")
            params.append(mod_uid)
        if file_id is not None:
            clauses.append("file_id = ?")
            params.append(file_id)
        where_sql = " AND ".join(clauses)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                f"DELETE FROM downloaded_archives WHERE {where_sql}",
                params,
            )

    def update_archive_status_by_name(
        self,
        game_id: str,
        file_name: str,
        status: str,
        *,
        mod_uid: str | None = None,
        file_id: str | None = None,
    ) -> int:
        """Update status on downloaded_archives rows matching game and filename."""
        clauses = ["game_id = ?", "file_name = ?"]
        params: list[str] = [status, game_id, file_name]
        if mod_uid is not None:
            clauses.append("mod_uid = ?")
            params.append(mod_uid)
        if file_id is not None:
            clauses.append("file_id = ?")
            params.append(file_id)
        where_sql = " AND ".join(clauses)
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                f"UPDATE downloaded_archives SET status = ? WHERE {where_sql}",
                params,
            )
            return int(cur.rowcount or 0)

    def get_archive_records_by_name(self, game_id: str, file_name: str) -> list[sqlite3.Row]:
        """Return downloaded_archives records matching game and filename."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT game_id, mod_uid, file_id, file_name, file_size, md5_hash, "
                "COALESCE(status, 'Completed') AS status "
                "FROM downloaded_archives "
                "WHERE game_id = ? AND file_name = ?",
                (game_id, file_name),
            )
            return cur.fetchall()

    def find_archive_records_by_digest(
        self, game_id: str, file_size: int, md5_hash: str
    ) -> list[sqlite3.Row]:
        """Return downloaded_archives records matching exact game, size, and MD5 digest."""
        normalized_md5 = md5_hash.strip().lower()
        if file_size <= 0 or not normalized_md5:
            return []
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT game_id, mod_uid, file_id, file_name, file_size, md5_hash, "
                "COALESCE(status, 'Completed') AS status "
                "FROM downloaded_archives "
                "WHERE game_id = ? AND file_size = ? AND LOWER(md5_hash) = ?",
                (game_id, file_size, normalized_md5),
            )
            return cur.fetchall()

    def save_downloaded_archive(
        self,
        game_id: str,
        mod_uid: str,
        file_id: str,
        file_name: str,
        file_size: int,
        md5_hash: str,
        status: str = DownloadStatus.COMPLETED,
    ) -> None:
        """Save a record of a downloaded archive."""
        now = int(time.time())
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO downloaded_archives (
                    game_id, mod_uid, file_id, file_name,
                    file_size, md5_hash, downloaded_timestamp, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(game_id, mod_uid, file_id) DO UPDATE SET
                    file_name=excluded.file_name,
                    file_size=excluded.file_size,
                    md5_hash=excluded.md5_hash,
                    downloaded_timestamp=excluded.downloaded_timestamp,
                    status=excluded.status
                WHERE excluded.status = 'Completed'
                    OR COALESCE(downloaded_archives.status, 'Completed') != 'Completed'
                """,
                (
                    game_id,
                    mod_uid,
                    file_id,
                    file_name,
                    file_size,
                    md5_hash,
                    now,
                    status,
                ),
            )

    def get_download_history(self, limit: int | None = None) -> list[sqlite3.Row]:
        """Fetch history of downloaded archives joined with mod metadata."""
        query = """
            SELECT
                da.game_id,
                da.mod_uid,
                da.file_id,
                da.file_name,
                da.file_size,
                da.downloaded_timestamp,
                COALESCE(da.status, 'Completed') as status,
                mm.name as title
            FROM downloaded_archives da
            JOIN mod_identities i ON i.mod_uid = da.mod_uid
            LEFT JOIN mod_metadata mm
                ON da.game_id = mm.game_id AND da.mod_uid = mm.mod_uid
            WHERE i.source != 'offsite'
            ORDER BY da.downloaded_timestamp DESC
        """
        if limit is not None:
            query += f" LIMIT {int(limit)}"

        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(query)
            return cur.fetchall()

    def get_download_history_stats(self) -> tuple[int, int]:
        """Return total count and total size (bytes) of downloaded archives."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(da.file_size), 0) "
                "FROM downloaded_archives da JOIN mod_identities i ON i.mod_uid = da.mod_uid "
                "WHERE i.source != 'offsite'"
            )
            row = cur.fetchone()
            if row:
                return int(row[0]), int(row[1])
            return 0, 0

    def delete_downloaded_archive_by_id(self, game_id: str, mod_uid: str, file_id: str) -> None:
        """Remove a downloaded archive from history by ID."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM downloaded_archives WHERE game_id = ? AND mod_uid = ? AND file_id = ?",
                (game_id, mod_uid, file_id),
            )

    def reset_download_history(self, game_id: str | None = None) -> None:
        """Clear history while retaining checksums for local library files."""
        # Offsite imports are excluded from both history and its statistics.
        query = """
            DELETE FROM downloaded_archives AS a WHERE NOT EXISTS (
                SELECT 1 FROM local_files l
                JOIN mod_identities i ON i.mod_uid = l.mod_uid
                WHERE l.game_id = a.game_id AND l.file_name = a.file_name
                  AND l.mod_uid = a.mod_uid AND i.source = 'offsite'
            )
        """
        with self.conn_mgr.get_connection() as conn:
            if game_id:
                conn.execute(query + " AND a.game_id = ?", (game_id,))
            else:
                conn.execute(query)
        self.conn_mgr.vacuum()

    def clear_all_download_history(self) -> None:
        """Clear all records from download history."""
        self.reset_download_history()

    def get_downloaded_archive_filename(
        self, game_id: str, mod_uid: str, file_id: str
    ) -> str | None:
        """Get filename of a downloaded archive if it exists in the DB."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT file_name FROM downloaded_archives "
                "WHERE game_id = ? AND mod_uid = ? AND file_id = ? "
                "AND COALESCE(status, 'Completed') = 'Completed'",
                (game_id, mod_uid, file_id),
            )
            row = cur.fetchone()
            return row["file_name"] if row else None

    def get_file_id_by_filename(self, game_id: str, mod_uid: str, file_name: str) -> str | None:
        """Get file_id of a downloaded archive by its filename."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT a.file_id FROM downloaded_archives a
                WHERE a.game_id = ? AND a.mod_uid = ? AND a.file_name = ?
                  AND COALESCE(a.status, 'Completed') = 'Completed'
                  AND NOT EXISTS (
                      SELECT 1 FROM local_files l
                      WHERE l.game_id = a.game_id AND l.file_name = a.file_name
                        AND l.mod_uid != a.mod_uid
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM downloaded_archives other
                      WHERE other.game_id = a.game_id AND other.file_name = a.file_name
                        AND other.mod_uid != a.mod_uid
                        AND COALESCE(other.status, 'Completed') = 'Completed'
                  )
                """,
                (game_id, mod_uid, file_name),
            )
            row = cur.fetchone()
            return row["file_id"] if row else None

    def is_archive_downloaded(self, game_id: str, mod_uid: str, file_id: str) -> bool:
        """Check if a specific Nexus Mods file is already downloaded."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT 1 FROM downloaded_archives "
                "WHERE game_id = ? AND mod_uid = ? AND file_id = ? "
                "AND COALESCE(status, 'Completed') = 'Completed'",
                (game_id, mod_uid, file_id),
            )
            return cur.fetchone() is not None
