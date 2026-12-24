"""Repository for database maintenance, cleanup of orphaned records, and repair ignore flags."""

import logging
import stat
from collections import defaultdict
from collections.abc import Iterable

from dunamodmanager.core.config import config
from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_game_domain

logger = logging.getLogger(__name__)

_ACTIVE_INSTALLATION_STATUSES: frozenset[str] = frozenset(
    {
        str(ModStatus.ENABLED),
        str(ModStatus.ACTIVE_TOOL),
        str(ModStatus.STAGED),
        str(ModStatus.DISABLED),
        str(ModStatus.NEEDS_REPAIR),
        str(ModStatus.INSTALLED),
    }
)


def _staged_archive_names(game_id: str) -> tuple[set[str], bool]:
    """Return archive filenames evidenced by staging markers or manifests for a game.

    The boolean indicates whether staging could not be reliably inspected and
    callers should conservatively keep records.
    """
    import json

    evidenced: set[str] = set()
    try:
        staging_dir = config.get_game_staging_dir(game_id, create=False)
    except OSError as exc:
        logger.debug("Skipping staging evidence check for %s: %s", game_id, exc)
        return evidenced, True

    try:
        dir_stat = staging_dir.stat()
    except FileNotFoundError:
        return evidenced, False
    except OSError as exc:
        logger.debug("Skipping unavailable staging directory for %s: %s", game_id, exc)
        return evidenced, True

    if not stat.S_ISDIR(dir_stat.st_mode):
        return evidenced, True

    try:
        children = list(staging_dir.iterdir())
    except OSError as exc:
        logger.debug("Failed listing staging directory for %s: %s", game_id, exc)
        return evidenced, True

    for child in children:
        try:
            child_stat = child.lstat()
        except OSError:
            continue
        if not stat.S_ISDIR(child_stat.st_mode):
            continue
        marker = child / ".dmm_staged"
        try:
            if stat.S_ISREG(marker.lstat().st_mode):
                name = marker.read_text(encoding="utf-8").strip()
                if name:
                    evidenced.add(name)
        except OSError as err:
            logger.debug("Skipping unreadable staging marker '%s': %s", marker, err)
        manifest_path = child / ".dmm_manifest.json"
        try:
            if stat.S_ISREG(manifest_path.lstat().st_mode):
                raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    file_name = raw.get("file_name")
                    if isinstance(file_name, str) and file_name.strip():
                        evidenced.add(file_name.strip())
        except OSError, ValueError, TypeError:
            # Unreadable or corrupt manifest should not cause live records to be dropped.
            return evidenced, True

    return evidenced, False


class ModMaintenanceRepo:
    """Handles maintenance operations such as orphan cleanup, ignored repairs, and DB resets."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.conn_mgr = connection_mgr

    def cleanup_orphaned_records(self) -> dict[str, int]:
        """Clean up orphaned records from the database."""
        deleted_counts: dict[str, int] = {}
        with self.conn_mgr.get_connection() as conn:
            revision = conn.execute("PRAGMA data_version").fetchone()[0]
            local_rows = conn.execute(
                "SELECT game_id, file_name, status FROM local_files"
            ).fetchall()
            download_rows = conn.execute(
                "SELECT game_id, file_name FROM downloaded_archives"
            ).fetchall()
        # Filesystem probes may be slow on removable storage. Complete them before
        # taking SQLite's single-writer lock for the cleanup transaction.
        tracked: dict[str, set[str]] = defaultdict(set)
        protected_by_status: set[tuple[str, str]] = set()
        for row in local_rows:
            tracked[row["game_id"]].add(row["file_name"])
            if str(row["status"]) in _ACTIVE_INSTALLATION_STATUSES:
                protected_by_status.add((row["game_id"], row["file_name"]))
        for row in download_rows:
            tracked[row["game_id"]].add(row["file_name"])
        missing: set[tuple[str, str]] = set()
        probed_root_ids: dict[str, tuple[int, int]] = {}
        # Use the running configuration's roots without creating fallback directories.
        for game_id, names in tracked.items():
            try:
                root = config.get_game_download_dir(game_id, create=False)
                before = root.stat()
                if next(root.iterdir(), None) is None:
                    continue
                absent = set()
                for name in names:
                    try:
                        (root / name).stat()
                    except FileNotFoundError:
                        absent.add((game_id, name))
                # A disconnected mount can expose a populated underlying directory.
                # Require at least one tracked archive to identify the game library.
                if len(absent) == len(names):
                    continue
                after = root.stat()
                if (before.st_dev, before.st_ino, before.st_mtime_ns) == (
                    after.st_dev,
                    after.st_ino,
                    after.st_mtime_ns,
                ):
                    candidates = {pair for pair in absent if pair not in protected_by_status}
                    if candidates:
                        evidenced_names, staging_uncertain = _staged_archive_names(game_id)
                        if staging_uncertain:
                            continue
                        candidates = {pair for pair in candidates if pair[1] not in evidenced_names}
                    if candidates:
                        probed_root_ids[game_id] = (after.st_dev, after.st_ino)
                    missing.update(candidates)
            except OSError as exc:
                logger.debug("Skipping unavailable download directory for %s: %s", game_id, exc)
        stale_local = [
            (row["game_id"], row["file_name"])
            for row in local_rows
            if (row["game_id"], row["file_name"]) in missing
        ]
        stale_dl = [
            (row["game_id"], row["file_name"])
            for row in download_rows
            if (row["game_id"], row["file_name"]) in missing
        ]
        with self.conn_mgr.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            if conn.execute("PRAGMA data_version").fetchone()[0] != revision:
                # A download/ingest may have repaired these paths during the probes.
                # Keep its new records and let the next cleanup take a fresh snapshot.
                stale_local = []
                stale_dl = []
            elif stale_local or stale_dl:
                # Reconfirm absence and root identity right before deletion so a restored
                # archive or concurrently activated installation keeps all of its records.
                confirmed_absent: set[tuple[str, str]] = set()
                candidate_pairs = set(stale_local) | set(stale_dl)
                for game_id, file_name in candidate_pairs:
                    expected_root_id = probed_root_ids.get(game_id)
                    if expected_root_id is None:
                        continue
                    try:
                        root = config.get_game_download_dir(game_id, create=False)
                        root_st = root.stat()
                        if (root_st.st_dev, root_st.st_ino) != expected_root_id:
                            continue
                        (root / file_name).stat()
                    except FileNotFoundError:
                        confirmed_absent.add((game_id, file_name))
                    except OSError as exc:
                        logger.debug(
                            "Deferring cleanup for %s/%s due to probe error: %s",
                            game_id,
                            file_name,
                            exc,
                        )
                active_protected: set[tuple[str, str]] = set()
                for game_id, file_name in confirmed_absent:
                    row = conn.execute(
                        "SELECT status FROM local_files WHERE game_id = ? AND file_name = ?",
                        (game_id, file_name),
                    ).fetchone()
                    if row is not None and str(row["status"]) in _ACTIVE_INSTALLATION_STATUSES:
                        active_protected.add((game_id, file_name))
                final_missing = confirmed_absent - active_protected
                stale_local = [pair for pair in stale_local if pair in final_missing]
                stale_dl = [pair for pair in stale_dl if pair in final_missing]
            # 1. Orphaned mod_files
            cur = conn.execute(
                """
                DELETE FROM mod_files
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                )
                """
            )
            deleted_counts["mod_files"] = cur.rowcount

            # 2. Orphaned mod_file_updates
            cur = conn.execute(
                """
                DELETE FROM mod_file_updates
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                )
                """
            )
            deleted_counts["mod_file_updates"] = cur.rowcount

            # 3. Stale local_files missing from disk
            if stale_local:
                conn.executemany(
                    "DELETE FROM local_files WHERE game_id = ? AND file_name = ?",
                    stale_local,
                )
            deleted_counts["local_files"] = len(stale_local)

            # 4. Stale downloaded_archives missing from disk
            if stale_dl:
                conn.executemany(
                    "DELETE FROM downloaded_archives WHERE game_id = ? AND file_name = ?",
                    stale_dl,
                )
            deleted_counts["downloaded_archives"] = len(stale_dl)

            # 4b. Prune orphaned mod-backed registered_tools when no local/download files remain
            cur = conn.execute(
                """
                DELETE FROM registered_tools
                WHERE mod_uid IS NOT NULL
                  AND (game_id, mod_uid) NOT IN (
                      SELECT game_id, mod_uid FROM local_files
                      UNION
                      SELECT game_id, mod_uid FROM downloaded_archives
                  )
                """
            )
            deleted_counts["registered_tools"] = cur.rowcount

            # 5. Orphaned mod_user_options & redundant title variants
            cur = conn.execute(
                """
                DELETE FROM mod_user_options
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                )
                """
            )
            muo_deleted = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_user_options
                WHERE active_file_name IS NOT NULL
                  AND (game_id, mod_uid, active_file_name) NOT IN (
                      SELECT game_id, mod_uid, file_name FROM local_files
                      UNION
                      SELECT game_id, mod_uid, file_name FROM downloaded_archives
                  )
                """
            )
            muo_deleted += cur.rowcount

            # Consolidate duplicate active-file option rows while always preserving
            # a valid sole active-file selection regardless of title prefix.
            cur = conn.execute(
                """
                DELETE FROM mod_user_options
                WHERE active_file_name IS NOT NULL
                  AND rowid NOT IN (
                    SELECT rowid FROM (
                        SELECT
                            muo.rowid,
                            ROW_NUMBER() OVER (
                                PARTITION BY muo.game_id, muo.mod_uid, muo.active_file_name
                                ORDER BY
                                    CASE
                                        WHEN mm.name IS NOT NULL
                                             AND muo.title = mm.name THEN 1
                                        WHEN mm.name IS NOT NULL
                                             AND muo.title LIKE mm.name || ' · %' THEN 2
                                        WHEN mm.name IS NOT NULL
                                             AND (
                                                 muo.title LIKE mm.name || ' %'
                                                 OR muo.title LIKE mm.name || ' - %'
                                             ) THEN 3
                                        WHEN mm.name IS NOT NULL
                                             AND INSTR(muo.title, mm.name) > 0 THEN 4
                                        WHEN muo.title NOT LIKE 'Simulated Mod%'
                                             AND muo.title NOT LIKE '%.zip'
                                             AND muo.title NOT LIKE '%.7z'
                                             AND muo.title NOT LIKE '%.rar' THEN 5
                                        WHEN muo.title LIKE '%.zip'
                                          OR muo.title LIKE '%.7z'
                                          OR muo.title LIKE '%.rar' THEN 90
                                        WHEN muo.title LIKE 'Simulated Mod%' THEN 99
                                        ELSE 10
                                    END ASC,
                                    muo.rowid DESC
                            ) as rn
                        FROM mod_user_options muo
                        LEFT JOIN mod_metadata mm
                          ON mm.game_id = muo.game_id AND mm.mod_uid = muo.mod_uid
                        WHERE muo.active_file_name IS NOT NULL
                    )
                    WHERE rn = 1
                )
                """
            )
            muo_deleted += cur.rowcount
            deleted_counts["mod_user_options"] = muo_deleted

            # 6. Orphaned dependency records
            cur = conn.execute(
                """
                DELETE FROM mod_requirements
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_requirements"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_dlc_requirements
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_dlc_requirements"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_requirements_sync
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_requirements_sync"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM custom_mod_requirements
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["custom_mod_requirements"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_requirement_overrides
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_requirement_overrides"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_tags
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_tags"] = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_ignored_updates
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_domain, mod_uid FROM mod_identities
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            deleted_counts["mod_ignored_updates"] = cur.rowcount

            # 7. Orphaned or false-positive mod_activity_feed records
            cur = conn.execute(
                """
                DELETE FROM mod_activity_feed
                WHERE (
                    category_id IN (4, 6, 7)
                    OR UPPER(category_name) IN ('OLD_VERSION', 'ARCHIVED', 'DELETED')
                )
                AND UPPER(category_name) NOT IN ('FILE_ARCHIVED', 'FILE_DEMOTED', 'NEW_MAIN_BRANCH')
                AND category_id NOT IN (8, 9, 10)
                """
            )
            feed_deleted = cur.rowcount

            cur = conn.execute(
                """
                DELETE FROM mod_activity_feed
                WHERE (game_id, mod_uid) NOT IN (
                    SELECT game_id, mod_uid FROM local_files
                    UNION
                    SELECT game_id, mod_uid FROM downloaded_archives
                )
                """
            )
            feed_deleted += cur.rowcount

            # 8. Stale or aged dismissed mod_activity_feed records
            cur = conn.execute(
                """
                DELETE FROM mod_activity_feed
                WHERE is_dismissed = 1
                  AND (
                      created_at < datetime('now', '-30 days')
                      OR (
                          file_id LIKE 'archived_%'
                          AND (mod_uid, SUBSTR(file_id, 10)) NOT IN (
                              SELECT mod_uid, file_id FROM downloaded_archives
                          )
                      )
                      OR (
                          file_id LIKE 'demoted_%'
                          AND (mod_uid, SUBSTR(file_id, 9)) NOT IN (
                              SELECT mod_uid, file_id FROM downloaded_archives
                          )
                      )
                  )
                """
            )
            feed_deleted += cur.rowcount
            deleted_counts["mod_activity_feed"] = feed_deleted

        total_deleted = sum(deleted_counts.values())
        if total_deleted > 0:
            LocalFilesRepo.clear_cached_loadouts(self.conn_mgr)
            if any(
                deleted_counts.get(table, 0) > 0
                for table in (
                    "mod_requirements",
                    "mod_dlc_requirements",
                    "mod_requirements_sync",
                    "custom_mod_requirements",
                    "mod_requirement_overrides",
                )
            ):
                RequirementsRepository.invalidate_cache(self.conn_mgr, None, publish_event=False)
            logger.info(
                "Startup cleanup removed %d orphaned/stale records: %s",
                total_deleted,
                deleted_counts,
            )
            # Reuse freed pages during ordinary operation; a full database rewrite
            # belongs to explicit maintenance, not startup after deleting one row.

        return deleted_counts

    def set_mod_repair_ignored(
        self, game_id: str, mod_uid: str, ignored: bool = True, rel_path: str | None = "*"
    ) -> None:
        """Mark or unmark a mod repair as ignored for a game."""
        with self.conn_mgr.get_connection() as conn:
            if ignored:
                path_val = rel_path if rel_path is not None else "*"
                conn.execute(
                    "INSERT OR REPLACE INTO mod_ignored_repairs "
                    "(game_id, mod_uid, rel_path) VALUES (?, ?, ?)",
                    (game_id, str(mod_uid), path_val),
                )
            else:
                if rel_path is None:
                    conn.execute(
                        "DELETE FROM mod_ignored_repairs WHERE game_id = ? AND mod_uid = ?",
                        (game_id, str(mod_uid)),
                    )
                else:
                    conn.execute(
                        "DELETE FROM mod_ignored_repairs "
                        "WHERE game_id = ? AND mod_uid = ? AND rel_path = ?",
                        (game_id, str(mod_uid), rel_path),
                    )

    def is_mod_repair_ignored(self, game_id: str, mod_uid: str, rel_path: str = "*") -> bool:
        """Check if repair is ignored for a mod or specific relative file path."""
        with self.conn_mgr.get_connection() as conn:
            if rel_path == "*":
                cur = conn.execute(
                    "SELECT 1 FROM mod_ignored_repairs WHERE game_id = ? AND mod_uid = ?",
                    (game_id, str(mod_uid)),
                )
            else:
                cur = conn.execute(
                    "SELECT 1 FROM mod_ignored_repairs "
                    "WHERE game_id = ? AND mod_uid = ? AND (rel_path = '*' OR rel_path = ?)",
                    (game_id, str(mod_uid), rel_path),
                )
            return cur.fetchone() is not None

    def get_ignored_repairs(self, game_id: str) -> set[str]:
        """Get set of all ignored mod_uids for a game."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT DISTINCT mod_uid FROM mod_ignored_repairs WHERE game_id = ?",
                (game_id,),
            )
            return {str(row["mod_uid"]) for row in cur.fetchall()}

    def get_ignored_repairs_map(self, game_id: str) -> dict[str, set[str]]:
        """Get mapping of mod_uid -> set of ignored file paths (including '*' for entire mod)."""
        with self.conn_mgr.get_connection() as conn:
            cur = conn.execute(
                "SELECT mod_uid, rel_path FROM mod_ignored_repairs WHERE game_id = ?",
                (game_id,),
            )
            res: dict[str, set[str]] = {}
            for row in cur.fetchall():
                m_id = str(row["mod_uid"])
                p = str(row["rel_path"]) if "rel_path" in row.keys() else "*"
                res.setdefault(m_id, set()).add(p)
            return res

    def delete_mod_repair_ignored(self, game_id: str, mod_uid: str) -> None:
        """Remove a mod from the ignored repairs table."""
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "DELETE FROM mod_ignored_repairs WHERE game_id = ? AND mod_uid = ?",
                (game_id, str(mod_uid)),
            )

    def reset_mods_db(self, game_id: str | None = None) -> None:
        """Clear category names and cached mod data without a registered archive."""
        scope = "game_id = ? AND " if game_id else ""
        params = (game_id,) if game_id else ()
        with self.conn_mgr.get_connection() as conn:
            # The offline scanner needs metadata, file titles and update chains
            # to reconstruct the same library groups and staging paths.
            for table in ("mod_metadata", "mod_files", "mod_file_updates"):
                conn.execute(
                    f"DELETE FROM {table} WHERE {scope}mod_uid NOT IN ("
                    "SELECT mod_uid FROM local_files UNION "
                    "SELECT mod_uid FROM downloaded_archives)",
                    params,
                )
            if game_id:
                conn.execute("DELETE FROM game_categories WHERE game_id = ?", params)
            else:
                conn.execute("DELETE FROM game_categories")
        LocalFilesRepo.clear_cached_loadouts(self.conn_mgr)
        self.conn_mgr.vacuum()

    def reset_entire_db(self, game_id: str | None = None) -> None:
        """Reset all application database tables for a specific game or globally."""
        self.delete_game_records(game_id)
        self.conn_mgr.vacuum()

    def mark_deployed_mods_disabled(self, game_id: str) -> None:
        """Downgrade deployed mod statuses to Disabled within the caller's transaction."""
        normalized_game = normalize_game_domain(game_id)
        with self.conn_mgr.get_connection() as conn:
            conn.execute(
                "UPDATE local_files SET status = ? WHERE game_id = ? AND status IN (?, ?)",
                (
                    str(ModStatus.DISABLED),
                    normalized_game,
                    str(ModStatus.ENABLED),
                    str(ModStatus.ACTIVE_TOOL),
                ),
            )
        LocalFilesRepo.invalidate_for_connection(self.conn_mgr, normalized_game)

    def reconcile_removed_game_statuses(
        self,
        game_id: str,
        *,
        staging_removed: bool,
        deployed_removed: bool,
        removed_archives: Iterable[str] = (),
    ) -> None:
        """Reconcile live local_files statuses to surviving material without altering profiles."""
        normalized_game = normalize_game_domain(game_id)
        removed_set = set(removed_archives)
        if not staging_removed and not deployed_removed and not removed_set:
            return
        with self.conn_mgr.get_connection() as conn:
            if deployed_removed and staging_removed:
                eligible = (
                    str(ModStatus.ENABLED),
                    str(ModStatus.ACTIVE_TOOL),
                    str(ModStatus.DISABLED),
                    str(ModStatus.STAGED),
                )
                conn.execute(
                    "UPDATE local_files SET status = ? "
                    "WHERE game_id = ? AND status IN (?, ?, ?, ?)",
                    (str(ModStatus.DOWNLOADED), normalized_game, *eligible),
                )
            elif deployed_removed:
                conn.execute(
                    "UPDATE local_files SET status = ? WHERE game_id = ? AND status IN (?, ?)",
                    (
                        str(ModStatus.DISABLED),
                        normalized_game,
                        str(ModStatus.ENABLED),
                        str(ModStatus.ACTIVE_TOOL),
                    ),
                )
            elif staging_removed:
                conn.execute(
                    "UPDATE local_files SET status = ? WHERE game_id = ? AND status IN (?, ?)",
                    (
                        str(ModStatus.DOWNLOADED),
                        normalized_game,
                        str(ModStatus.DISABLED),
                        str(ModStatus.STAGED),
                    ),
                )
            if removed_set:
                conn.executemany(
                    "UPDATE local_files SET status = ? "
                    "WHERE game_id = ? AND file_name = ? AND status = ?",
                    [
                        (
                            str(ModStatus.UNINSTALLED),
                            normalized_game,
                            name,
                            str(ModStatus.DOWNLOADED),
                        )
                        for name in sorted(removed_set)
                    ],
                )
        LocalFilesRepo.invalidate_for_connection(self.conn_mgr, normalized_game)

    def delete_game_records(self, game_id: str | None) -> None:
        """Delete game data within the caller's transaction, without vacuuming."""
        tables = [
            "cleanup_queue",
            "mod_overwrites",
            "mod_dependency_aliases",
            "mod_staging_recipes",
            "plugin_load_order",
            "registered_tools",
            "mod_deploy_order",
            "mod_activity_feed",
            "mod_requirement_overrides",
            "custom_mod_requirements",
            "mod_requirements",
            "mod_dlc_requirements",
            "mod_requirements_sync",
            "mod_framework_overrides",
            "mod_tags",
            "mod_profile_states",
            "mod_profiles",
            "user_tags",
            "downloaded_archives",
            "mod_files",
            "mod_file_updates",
            "game_categories",
            "local_files",
            "mod_user_options",
            "mod_ignored_repairs",
            "mod_ignored_updates",
            "mod_metadata",
            "mod_identities",
        ]
        with self.conn_mgr.get_connection() as conn:
            for table in tables:
                column = "game_domain" if table == "mod_identities" else "game_id"
                if game_id:
                    conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (game_id,))
                else:
                    conn.execute(f"DELETE FROM {table}")
            LocalFilesRepo.invalidate_for_connection(self.conn_mgr, game_id or None)
            RequirementsRepository.invalidate_cache(
                self.conn_mgr, game_id or None, publish_event=False
            )
