"""Deferred background garbage collection and disk cache cleanup pipeline."""

import fcntl
import logging
import shutil
import threading
import time
from pathlib import Path
from typing import Any

from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import TEMP_DOWNLOAD_SUFFIXES
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.image_cache import COVER_EXTENSIONS, invalidate_cover_image
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.parser import get_game_domain

logger = logging.getLogger(__name__)


def is_safe_cleanup_path(target: Path, allowed_roots: list[Path] | None = None) -> bool:
    """
    Validates that a path is safe to delete and strictly resides within one
    of the authorized DunaModManager directory roots.
    """
    try:
        resolved = target.resolve()
    except (OSError, RuntimeError) as e:
        logger.debug("Path resolution failed for '%s': %s", target, e)
        return False

    if allowed_roots is None:
        allowed_roots = [
            config.cache_dir.resolve(),
            config.image_cache_dir.resolve(),
            config.downloads_dir.resolve(),
            config.staging_root.resolve(),
        ]
        # Also include game-specific download and staging dirs dynamically via plugin registry
        try:
            from dunamodmanager.core.plugins.registry import plugin_registry

            for plugin in plugin_registry.get_all_plugins():
                gid = getattr(plugin, "game_id", None)
                if gid:
                    try:
                        allowed_roots.append(
                            config.get_game_download_dir(gid, create=False).resolve()
                        )
                        allowed_roots.append(
                            config.get_game_staging_dir(gid, create=False).resolve()
                        )
                    except Exception as e:
                        logger.debug("Failed resolving allowed roots for %s: %s", gid, e)
        except Exception as e:
            logger.debug("Failed querying plugin registry for allowed roots: %s", e)

    for root in allowed_roots:
        try:
            if resolved == root:
                # Never allow deleting the root container itself
                return False
            if resolved.is_relative_to(root):
                return True
        except (ValueError, OSError) as e:
            logger.debug("Relative root check failed between '%s' and '%s': %s", resolved, root, e)
            continue

    return False


def process_cleanup_queue(db: DatabaseManager, limit: int = 100) -> dict[str, int]:
    """
    Resume interrupted work and process pending cleanup under exclusive ownership.

    The persistent sidecar must not be removed: replacing its inode would let
    another worker acquire a different lock. Closing the descriptor releases
    ownership even after abrupt process termination.
    """
    db_path = db.db_path.resolve()
    lock_path = db_path.with_name(db_path.name + ".cleanup.lock")
    with lock_path.open("a+b") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return _empty_cleanup_stats()
        try:
            db.cleanup.recover_interrupted_cleanups()
            return _process_cleanup_queue(db, limit)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _empty_cleanup_stats() -> dict[str, int]:
    return {
        "processed": 0,
        "failed": 0,
        "files_deleted": 0,
        "dirs_deleted": 0,
        "db_records_purged": 0,
    }


def _variant_was_reimported(db: DatabaseManager, game_id: str, payload: dict) -> bool:
    """A legacy deletion may refer to a path now owned by a different archive."""
    names = {Path(path).name for path in payload.get("archive_paths", [])}
    for directory in payload.get("staging_dirs", []):
        marker = Path(directory) / ".dmm_staged"
        if marker.is_file() and not marker.is_symlink() and is_safe_cleanup_path(marker):
            names.add(marker.read_text(encoding="utf-8").strip())
    with db.get_connection() as conn:
        return any(
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND file_name = ? "
                "UNION ALL SELECT 1 FROM downloaded_archives "
                "WHERE game_id = ? AND file_name = ? LIMIT 1",
                (game_id, name, game_id, name),
            ).fetchone()
            is not None
            for name in names
        )


def _process_cleanup_queue(db: DatabaseManager, limit: int) -> dict[str, int]:
    stats = _empty_cleanup_stats()

    pending_items = db.get_pending_cleanups(limit=limit)
    if not pending_items:
        return stats

    logger.info("Processing %d deferred cleanup item(s) from queue...", len(pending_items))

    for item in pending_items:
        item_id = item["id"]
        game_id = item["game_id"]
        mod_uid = item.get("mod_uid")
        item_type = item["item_type"]
        payload = item.get("payload") or {}

        with hold_deployment_lock(game_id, db=db):
            db.mark_cleanup_status(item_id, "processing")
            try:
                if mod_uid:
                    mod_uid = normalize_mod_uid(mod_uid)
                    identity = db.identities.get(mod_uid)
                    if identity is not None and identity.game_domain != game_id:
                        raise ValueError("Cleanup UUID belongs to a different game")
                if item_type == "mod_deletion" and mod_uid:
                    with db.get_connection() as conn:
                        remaining = conn.execute(
                            "SELECT 1 FROM local_files WHERE game_id = ? AND mod_uid = ? "
                            "UNION ALL SELECT 1 FROM downloaded_archives "
                            "WHERE game_id = ? AND mod_uid = ? LIMIT 1",
                            (game_id, mod_uid, game_id, mod_uid),
                        ).fetchone()
                    if remaining:
                        db.delete_cleanup_item(item_id)
                        stats["processed"] += 1
                        continue
                if (
                    item_type == "mod_deletion"
                    and not mod_uid
                    and not payload.get("paths_removed")
                    and _variant_was_reimported(db, game_id, payload)
                ):
                    db.delete_cleanup_item(item_id)
                    stats["processed"] += 1
                    continue
                if item_type == "mod_deletion":
                    # 1. Unlink archive files
                    archive_paths = (
                        [] if payload.get("paths_removed") else payload.get("archive_paths", [])
                    )
                    for p_str in archive_paths:
                        p = Path(p_str)
                        if p.exists() and is_safe_cleanup_path(p):
                            if p.is_file() or p.is_symlink():
                                p.unlink(missing_ok=True)
                                stats["files_deleted"] += 1

                    # 2. Recursively delete staging directories
                    staging_dirs = (
                        [] if payload.get("paths_removed") else payload.get("staging_dirs", [])
                    )
                    for s_str in staging_dirs:
                        s = Path(s_str)
                        if s.exists() and is_safe_cleanup_path(s):
                            if s.is_dir():
                                shutil.rmtree(s)
                                stats["dirs_deleted"] += 1
                            elif s.is_file() or s.is_symlink():
                                s.unlink(missing_ok=True)
                                stats["files_deleted"] += 1

                    if mod_uid:
                        if payload.get("image_cache", True):
                            stats["files_deleted"] += invalidate_cover_image(mod_uid)
                        if payload.get("purge_subsidiary", True):
                            purged = db.delete_all_mod_subsidiary_records(game_id, mod_uid)
                            stats["db_records_purged"] += sum(purged.values())

                elif item_type == "file_deletion" and not payload.get("paths_removed"):
                    file_name = payload.get("file_name")
                    if file_name:
                        with db.get_connection() as conn:
                            owners = conn.execute(
                                "SELECT mod_uid FROM local_files "
                                "WHERE game_id = ? AND file_name = ? "
                                "UNION SELECT mod_uid FROM downloaded_archives "
                                "WHERE game_id = ? AND file_name = ?",
                                (game_id, file_name, game_id, file_name),
                            ).fetchall()
                        if any(row[0] != mod_uid for row in owners):
                            db.delete_cleanup_item(item_id)
                            stats["processed"] += 1
                            continue
                    archive_paths = payload.get("archive_paths", [])
                    for p_str in archive_paths:
                        p = Path(p_str)
                        if p.exists() and is_safe_cleanup_path(p):
                            p.unlink(missing_ok=True)
                            stats["files_deleted"] += 1

                    file_name = payload.get("file_name")
                    if file_name:
                        with db.get_connection() as conn:
                            conn.execute(
                                "DELETE FROM local_files WHERE game_id = ? AND file_name = ? "
                                "AND mod_uid = ?",
                                (game_id, file_name, mod_uid),
                            )
                            conn.execute(
                                "DELETE FROM downloaded_archives "
                                "WHERE game_id = ? AND file_name = ? "
                                "AND mod_uid = ?",
                                (game_id, file_name, mod_uid),
                            )
                        db.mods.local_files.invalidate_game_cache(game_id)

                elif item_type == "path_deletion":
                    paths = payload.get("paths", [])
                    for p_str in paths:
                        p = Path(p_str)
                        if p.exists() and is_safe_cleanup_path(p):
                            if p.is_dir():
                                shutil.rmtree(p)
                                stats["dirs_deleted"] += 1
                            else:
                                p.unlink(missing_ok=True)
                                stats["files_deleted"] += 1

                # Task completed successfully -> delete from queue
                db.delete_cleanup_item(item_id)
                stats["processed"] += 1

            except Exception as e:
                logger.error("Failed to process cleanup queue task %d: %s", item_id, e)
                db.mark_cleanup_status(item_id, "failed", str(e))
                stats["failed"] += 1

    return stats


def cleanup_orphaned_image_cache(db: DatabaseManager) -> int:
    """
    Scans the image cache directory and deletes cover art for mods that are no
    longer registered in any active game library.
    """
    cache_dir = config.image_cache_dir
    if not cache_dir.exists():
        return 0

    removed = 0
    try:
        # Collect all known mod IDs across metadata and local files
        with db.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT DISTINCT mod_uid FROM mod_metadata
                UNION
                SELECT DISTINCT mod_uid FROM local_files
                UNION
                SELECT DISTINCT mod_uid FROM downloaded_archives
                """
            )
            known_mod_uids = {str(row[0]).strip() for row in cur.fetchall() if row[0]}

        for item in cache_dir.iterdir():
            if not item.is_file() or item.name.startswith("."):
                continue
            # Non-cover image assets and legacy filenames are managed by asset migration
            # routines, not cover garbage collection.
            if item.suffix.lower() not in COVER_EXTENSIONS:
                continue
            try:
                mod_uid = normalize_mod_uid(item.stem)
            except ValueError:
                continue
            if item.stem != mod_uid:
                continue
            if mod_uid not in known_mod_uids and is_safe_cleanup_path(item):
                removed += invalidate_cover_image(mod_uid)
                logger.debug("Cleaned orphaned cover image: %s", item.name)

    except Exception as e:
        logger.warning("Error during image cache sweep: %s", e)

    return removed


def cleanup_partial_downloads(
    downloads_root: Path | None = None,
    max_age_seconds: int = 0,
) -> int:
    """
    Sweeps download roots for uncleaned partial or temporary download
    files (.part, .crdownload, .download, .tmp), safely skipping any files
    currently associated with active download jobs.

    Returns the count of removed partial download files.
    """
    roots_to_check: list[Path] = []
    base_dl = downloads_root or config.downloads_dir
    if base_dl.exists():
        roots_to_check.append(base_dl)

    try:
        from dunamodmanager.core.plugins.registry import plugin_registry

        for plugin in plugin_registry.get_all_plugins():
            gid = getattr(plugin, "game_id", None)
            if gid:
                try:
                    game_dl = config.get_game_download_dir(gid, create=False)
                    if game_dl.exists() and game_dl not in roots_to_check:
                        roots_to_check.append(game_dl)
                except Exception as e:
                    logger.debug("Failed resolving plugin download dir for %s: %s", gid, e)
    except Exception as e:
        logger.debug("Failed querying plugin registry for download roots: %s", e)

    active_part_files: set[Path] = set()
    try:
        from dunamodmanager.core.downloader import downloader

        for job in downloader.get_jobs():
            if job.part_file_path:
                try:
                    active_part_files.add(job.part_file_path.resolve())
                except (OSError, RuntimeError) as e:
                    logger.debug("Failed resolving active part file path: %s", e)
    except Exception as e:
        logger.debug("Failed inspecting active downloader jobs: %s", e)

    temp_suffixes = TEMP_DOWNLOAD_SUFFIXES
    now = time.time()
    removed = 0
    seen: set[Path] = set()

    for root in roots_to_check:
        try:
            for p in root.rglob("*"):
                is_orphan_part_meta = p.name.lower().endswith(".part.json")
                if not p.is_file() or (
                    p.suffix.lower() not in temp_suffixes and not is_orphan_part_meta
                ):
                    continue
                if is_orphan_part_meta:
                    paired_part = p.with_name(p.name[:-5])
                    if paired_part.exists():
                        continue

                try:
                    resolved = p.resolve()
                except (OSError, RuntimeError) as e:
                    logger.debug("Failed resolving path '%s': %s", p, e)
                    continue

                if resolved in seen:
                    continue
                seen.add(resolved)

                if resolved in active_part_files:
                    logger.debug("Skipping active partial download: %s", p.name)
                    continue

                if max_age_seconds > 0:
                    try:
                        mtime = p.stat().st_mtime
                        if (now - mtime) <= max_age_seconds:
                            continue
                    except OSError as e:
                        logger.debug("Failed reading mtime for '%s': %s", p, e)
                        continue

                if not is_safe_cleanup_path(p):
                    logger.warning("Unsafe path rejected during partial download cleanup: %s", p)
                    continue

                try:
                    from dunamodmanager.core.download_resume import lock_partial

                    lock_target: Path | None = None
                    if p.suffix.lower() == ".part":
                        lock_target = p
                    elif is_orphan_part_meta:
                        lock_target = p.with_name(p.name[:-5])

                    if lock_target is not None:
                        with lock_partial(lock_target) as acquired:
                            if not acquired:
                                logger.debug("Skipping locked partial download: %s", p.name)
                                continue
                            if is_orphan_part_meta and lock_target.exists():
                                continue
                            p.unlink(missing_ok=True)
                            removed += 1
                            if p.suffix.lower() == ".part":
                                p.with_name(p.name + ".json").unlink(missing_ok=True)
                    else:
                        p.unlink(missing_ok=True)
                        removed += 1
                    logger.info("Cleaned uncleaned partial download file: %s", p.name)
                except OSError as e:
                    logger.warning("Failed unlinking partial download file '%s': %s", p, e)
        except Exception as e:
            logger.warning("Error sweeping directory '%s' for partial downloads: %s", root, e)

    return removed


def recover_interrupted_relink_journals(
    db: DatabaseManager,
    staging_root: Path | None = None,
) -> int:
    """Replay any interrupted relink journals across game staging directories under game locks."""
    game_roots_by_domain: dict[str, list[Path]] = {}
    seen_roots: set[Path] = set()

    def _add_game_root(game_key: str, root: Path) -> None:
        if not root.exists() or not root.is_dir() or root.is_symlink():
            return
        try:
            resolved = root.resolve()
        except OSError, RuntimeError:
            return
        if resolved in seen_roots:
            return
        seen_roots.add(resolved)
        domain = get_game_domain(game_key)
        game_roots_by_domain.setdefault(domain, []).append(root)

    try:
        from dunamodmanager.core.plugins.registry import plugin_registry

        for plugin in plugin_registry.get_all_plugins():
            domain_key = getattr(plugin, "domain_name", None) or getattr(plugin, "game_id", None)
            if not domain_key:
                continue
            for lookup_key in dict.fromkeys(
                k
                for k in (getattr(plugin, "domain_name", None), getattr(plugin, "game_id", None))
                if k
            ):
                try:
                    _add_game_root(
                        str(domain_key),
                        config.get_game_staging_dir(str(lookup_key), create=False),
                    )
                except Exception as err:
                    logger.debug(
                        "Failed resolving plugin staging dir for %s during journal recovery: %s",
                        lookup_key,
                        err,
                    )
    except Exception as err:
        logger.debug("Failed querying plugin registry for relink journal recovery: %s", err)

    base_staging = staging_root or config.staging_root
    if base_staging.exists() and base_staging.is_dir() and not base_staging.is_symlink():
        try:
            for child in sorted(base_staging.iterdir()):
                if child.is_dir() and not child.is_symlink():
                    _add_game_root(child.name, child)
        except OSError as err:
            logger.debug(
                "Failed scanning staging_root %s for relink journals: %s", base_staging, err
            )

    recovered_total = 0
    deploy_svc = None

    for domain, roots in game_roots_by_domain.items():
        mod_dirs: list[Path] = []
        has_pending_txn = False
        for root in roots:
            try:
                for mod_dir in sorted(root.iterdir()):
                    if not mod_dir.is_dir() or mod_dir.is_symlink():
                        continue
                    mod_dirs.append(mod_dir)
                    if not has_pending_txn and any(mod_dir.glob(".dmm_relink_txn_*.json")):
                        has_pending_txn = True
            except OSError as err:
                logger.debug("Failed scanning game staging dir %s: %s", root, err)

        if not has_pending_txn or not mod_dirs:
            continue

        if deploy_svc is None:
            from dunamodmanager.core.services.deploy_order_service import DeployOrderService

            deploy_svc = DeployOrderService(db)

        try:
            with hold_deployment_lock(domain, db=db):
                recovered_total += deploy_svc.recover_interrupted_relinks(mod_dirs)
        except Exception as err:
            logger.error(
                "Interrupted relink journal recovery failed during cleanup for '%s': %s",
                domain,
                err,
            )

    return recovered_total


def run_deferred_cleanup_pipeline(
    db: DatabaseManager | None = None,
    full_sweep: bool = True,
) -> dict[str, Any]:
    """
    Executes the deferred garbage collection pipeline:
    0. Replay any interrupted relink commit journals.
    1. Process items in cleanup_queue.
    If full_sweep is True:
    2. Sweep orphaned cover images from image cache.
    3. Sweep uncleaned partial download files and stale temporary files.
    4. Sweep orphaned database records.
    """
    owns_db = db is None
    active_db = DatabaseManager(config.db_path) if db is None else db
    try:
        start_time = time.perf_counter()
        recovered_journals = recover_interrupted_relink_journals(active_db)
        queue_stats = process_cleanup_queue(active_db)

        orphaned_images = 0
        partial_downloads = 0
        db_orphans: dict[str, int] = {}

        if full_sweep:
            logger.info("Starting full deferred garbage collection sweep...")
            orphaned_images = cleanup_orphaned_image_cache(active_db)
            partial_downloads = cleanup_partial_downloads(max_age_seconds=86400)
            db_orphans = active_db.cleanup_orphaned_records()

        elapsed = time.perf_counter() - start_time
        summary = {
            "elapsed_seconds": round(elapsed, 3),
            "relink_journals_recovered": recovered_journals,
            "queue_stats": queue_stats,
            "orphaned_images_removed": orphaned_images,
            "partial_downloads_removed": partial_downloads,
            "temp_files_removed": partial_downloads,
            "db_orphaned_records": db_orphans,
        }
        logger.debug("Deferred cleanup completed in %.3fs: %s", elapsed, summary)
        return summary
    finally:
        if owns_db:
            active_db.close()


def start_deferred_cleanup_pipeline_async(
    db: DatabaseManager | None = None,
    delay_seconds: float = 2.0,
    full_sweep: bool = True,
    stop_event: threading.Event | None = None,
    done_event: threading.Event | None = None,
) -> threading.Thread:
    """
    Launches the deferred cleanup pipeline asynchronously in a background
    daemon thread with an optional delay to allow the GUI to present smoothly.
    """

    cancel = stop_event if stop_event is not None else threading.Event()

    def _worker():
        try:
            if cancel.wait(max(0.0, delay_seconds)):
                return
            try:
                run_deferred_cleanup_pipeline(db, full_sweep=full_sweep)
            except Exception as e:
                logger.error("Error in asynchronous cleanup pipeline: %s", e)
        finally:
            if done_event is not None:
                done_event.set()

    thread = threading.Thread(target=_worker, name="DMM-DeferredCleanup", daemon=True)
    thread.start()
    return thread


def register_post_launch_cleanup(
    db: DatabaseManager | None = None,
    delay_seconds: float = 2.0,
    stop_event: threading.Event | None = None,
    done_event: threading.Event | None = None,
) -> threading.Thread:
    """
    Registers and launches the post-launch background cleanup sequence.
    Sweeps uncleaned partial download files, processes pending cleanup queue items,
    and purges orphaned records and image caches without blocking the UI.
    """
    return start_deferred_cleanup_pipeline_async(
        db=db,
        delay_seconds=delay_seconds,
        full_sweep=True,
        stop_event=stop_event,
        done_event=done_event,
    )
