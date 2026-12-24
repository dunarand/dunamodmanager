"""Deferred background garbage collection and disk cache cleanup pipeline."""

import fcntl
import json
import logging
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import Any

from dunamodmanager.core import image_cache
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.download_resume import lock_partial, read_resume_metadata
from dunamodmanager.core.image_cache import COVER_EXTENSIONS, invalidate_cover_image
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.parser import get_game_domain

logger = logging.getLogger(__name__)
COVER_BACKUP_MAX_AGE_SECONDS = 300.0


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


def _has_live_archive_registration(db: DatabaseManager, game_id: str, names: set[str]) -> bool:
    """Return True if any filename is currently registered for the game under any owner."""
    clean_names = [name for name in names if name]
    if not clean_names:
        return False
    with db.get_connection() as conn:
        return any(
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND file_name = ? "
                "UNION ALL SELECT 1 FROM downloaded_archives "
                "WHERE game_id = ? AND file_name = ? LIMIT 1",
                (game_id, name, game_id, name),
            ).fetchone()
            is not None
            for name in clean_names
        )


def _legacy_deletion_conflicts_with_live_records(
    db: DatabaseManager, game_id: str, payload: dict
) -> bool:
    """A legacy deletion without generation proof must not erase a reimported archive."""
    names = {Path(path).name for path in payload.get("archive_paths", []) if path}
    manifest_uids: set[str] = set()
    for directory in payload.get("staging_dirs", []):
        dir_path = Path(directory)
        marker = dir_path / ".dmm_staged"
        if marker.is_file() and not marker.is_symlink() and is_safe_cleanup_path(marker):
            try:
                names.add(marker.read_text(encoding="utf-8").strip())
            except OSError:
                return True
        manifest = dir_path / ".dmm_manifest.json"
        if manifest.is_file() and not manifest.is_symlink() and is_safe_cleanup_path(manifest):
            try:
                raw = json.loads(manifest.read_text(encoding="utf-8"))
            except OSError, ValueError, TypeError:
                return True
            if isinstance(raw, dict):
                file_name = raw.get("file_name")
                if isinstance(file_name, str) and file_name.strip():
                    names.add(file_name.strip())
                raw_uid = raw.get("mod_uid")
                if isinstance(raw_uid, str) and raw_uid.strip():
                    try:
                        manifest_uids.add(normalize_mod_uid(raw_uid))
                    except ValueError:
                        return True
    if _has_live_archive_registration(db, game_id, names):
        return True
    if manifest_uids:
        with db.get_connection() as conn:
            return any(
                conn.execute(
                    "SELECT 1 FROM local_files WHERE game_id = ? AND mod_uid = ? "
                    "UNION ALL SELECT 1 FROM downloaded_archives "
                    "WHERE game_id = ? AND mod_uid = ? LIMIT 1",
                    (game_id, uid, game_id, uid),
                ).fetchone()
                is not None
                for uid in manifest_uids
            )
    return False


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
                    and not payload.get("paths_removed")
                    and _legacy_deletion_conflicts_with_live_records(db, game_id, payload)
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

                elif item_type == "file_deletion" and payload.get("paths_removed"):
                    if payload.get("file_name"):
                        db.mods.local_files.invalidate_game_cache(game_id)

                elif item_type == "file_deletion" and not payload.get("paths_removed"):
                    file_name = payload.get("file_name")
                    archive_paths = payload.get("archive_paths", [])
                    candidate_names = {Path(p_str).name for p_str in archive_paths if p_str}
                    if file_name:
                        candidate_names.add(str(file_name))
                    if _has_live_archive_registration(db, game_id, candidate_names):
                        # Legacy file_deletion lacks generation proof; preserve live
                        # registrations and files (including same-UUID reimports).
                        db.delete_cleanup_item(item_id)
                        stats["processed"] += 1
                        continue
                    for p_str in archive_paths:
                        p = Path(p_str)
                        if p.exists() and is_safe_cleanup_path(p):
                            p.unlink(missing_ok=True)
                            stats["files_deleted"] += 1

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


def cleanup_orphaned_image_cache(
    db: DatabaseManager,
    *,
    backup_max_age_seconds: float = COVER_BACKUP_MAX_AGE_SECONDS,
) -> int:
    """
    Scans the image cache directory and deletes cover art for mods that are no
    longer registered in any active game library, as well as stale cover backup
    directories left behind by interrupted replacements.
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

        allowed_cache_root = [cache_dir.resolve()]
        cutoff = time.time() - max(0.0, backup_max_age_seconds)
        with image_cache._lock:
            for item in cache_dir.iterdir():
                if not item.name.startswith(".cover_backup_") or item.is_symlink():
                    continue
                if not item.is_dir():
                    continue
                try:
                    if item.stat().st_mtime > cutoff:
                        continue
                except OSError:
                    continue
                if is_safe_cleanup_path(item, allowed_roots=allowed_cache_root):
                    try:
                        shutil.rmtree(item)
                        removed += 1
                        logger.debug("Cleaned stale cover backup directory: %s", item.name)
                    except OSError as exc:
                        logger.debug("Failed removing stale cover backup %s: %s", item.name, exc)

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


def _has_dmm_resume_metadata(metadata_path: Path) -> bool:
    """Return True if a .part.json sidecar contains valid downloader resume metadata."""
    try:
        if not stat.S_ISREG(metadata_path.lstat().st_mode):
            return False
    except OSError:
        return False
    payload = read_resume_metadata(metadata_path)
    if not payload:
        return False
    owner = payload.get("owner")
    has_owner = (
        isinstance(owner, list) and len(owner) == 3 and all(isinstance(v, str) for v in owner)
    )
    return (
        isinstance(payload.get("url_sha256"), str)
        or isinstance(payload.get("partial_id"), str)
        or has_owner
    )


def _classify_owned_download_temp(entry: Path) -> tuple[bool, Path | None, bool]:
    """Identify DMM-owned partial downloads and import temp files.

    Returns ``(is_owned, lock_target, is_orphan_part_meta)``.
    """
    try:
        mode = entry.lstat().st_mode
    except OSError:
        return False, None, False
    if not stat.S_ISREG(mode):
        return False, None, False

    name = entry.name
    name_lower = name.lower()
    if name.startswith(".dmm-download-"):
        if name_lower.endswith(".part"):
            return True, entry, False
        if name_lower.endswith(".part.json"):
            paired_part = entry.with_name(name[:-5])
            if paired_part.exists():
                return False, None, False
            return True, paired_part, True
        return False, None, False

    if name_lower.endswith(".part"):
        meta_path = entry.with_name(name + ".json")
        if _has_dmm_resume_metadata(meta_path):
            return True, entry, False
        return False, None, False

    if name_lower.endswith(".part.json"):
        paired_part = entry.with_name(name[:-5])
        if not paired_part.exists() and _has_dmm_resume_metadata(entry):
            return True, paired_part, True
        return False, None, False

    if name.startswith(".import_"):
        return True, None, False

    return False, None, False


def _collect_registered_archive_paths(
    db: DatabaseManager | None,
    downloads_root: Path | None,
) -> tuple[set[Path], set[str]]:
    """Collect resolved final archive paths and game IDs registered in the database."""
    registered_paths: set[Path] = set()
    game_ids: set[str] = set()
    if db is None:
        return registered_paths, game_ids
    try:
        with db.get_connection() as conn:
            rows = conn.execute(
                "SELECT game_id, file_name FROM local_files "
                "UNION SELECT game_id, file_name FROM downloaded_archives"
            ).fetchall()
    except Exception as exc:
        logger.debug("Failed querying registered archive paths during cleanup: %s", exc)
        return registered_paths, game_ids

    for row in rows:
        game_id = str(row[0] or "").strip()
        file_name = str(row[1] or "").strip()
        if not game_id or not file_name:
            continue
        game_ids.add(game_id)
        try:
            game_dl = config.get_game_download_dir(game_id, create=False)
            registered_paths.add((game_dl / file_name).resolve())
        except (OSError, RuntimeError) as err:
            logger.debug("Skipping download path resolution for %s/%s: %s", game_id, file_name, err)
        if downloads_root is not None:
            try:
                registered_paths.add((downloads_root / file_name).resolve())
            except (OSError, RuntimeError) as err:
                logger.debug("Skipping root download path resolution for %s: %s", file_name, err)
    return registered_paths, game_ids


def cleanup_partial_downloads(
    downloads_root: Path | None = None,
    max_age_seconds: int = 0,
    *,
    db: DatabaseManager | None = None,
) -> int:
    """
    Sweeps DMM download directories for uncleaned DMM-owned partial downloads
    and temporary import files, preserving registered archives, unrecognized
    user files, active download jobs, and locked partials.

    Returns the count of removed partial/temporary files.
    """
    registered_paths, db_game_ids = _collect_registered_archive_paths(db, downloads_root)
    roots_to_check: list[Path] = []
    seen_roots: set[Path] = set()

    def _add_root(candidate: Path) -> None:
        try:
            if not candidate.exists() or not candidate.is_dir() or candidate.is_symlink():
                return
            resolved = candidate.resolve()
        except OSError, RuntimeError:
            return
        if resolved not in seen_roots:
            seen_roots.add(resolved)
            roots_to_check.append(candidate)

    if downloads_root is not None:
        _add_root(downloads_root)
    else:
        _add_root(config.downloads_dir)
        try:
            from dunamodmanager.core.plugins.registry import plugin_registry

            for plugin in plugin_registry.get_all_plugins():
                gid = getattr(plugin, "game_id", None)
                if gid:
                    try:
                        _add_root(config.get_game_download_dir(gid, create=False))
                    except Exception as e:
                        logger.debug("Failed resolving plugin download dir for %s: %s", gid, e)
        except Exception as e:
            logger.debug("Failed querying plugin registry for download roots: %s", e)
        for gid in sorted(db_game_ids):
            try:
                _add_root(config.get_game_download_dir(gid, create=False))
            except Exception as e:
                logger.debug("Failed resolving DB game download dir for %s: %s", gid, e)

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

    now = time.time()
    removed = 0
    seen: set[Path] = set()

    for root in roots_to_check:
        try:
            for p in root.iterdir():
                is_owned, lock_target, is_orphan_part_meta = _classify_owned_download_temp(p)
                if not is_owned:
                    continue

                try:
                    resolved = p.resolve()
                except (OSError, RuntimeError) as e:
                    logger.debug("Failed resolving path '%s': %s", p, e)
                    continue

                if resolved in seen:
                    continue
                seen.add(resolved)

                if resolved in registered_paths:
                    logger.debug("Skipping registered archive path: %s", p.name)
                    continue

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
                    if lock_target is not None:
                        with lock_partial(lock_target) as acquired:
                            if not acquired:
                                logger.debug("Skipping locked partial download: %s", p.name)
                                continue
                            if is_orphan_part_meta and lock_target.exists():
                                continue
                            p.unlink(missing_ok=True)
                            removed += 1
                            if p.name.lower().endswith(".part"):
                                meta_sibling = p.with_name(p.name + ".json")
                                if not meta_sibling.is_symlink():
                                    meta_sibling.unlink(missing_ok=True)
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
        from dunamodmanager.core.staging import recover_all_lifecycle_journals

        recovered_lifecycle_journals = recover_all_lifecycle_journals(active_db)
        recovered_journals = recover_interrupted_relink_journals(active_db)
        queue_stats = process_cleanup_queue(active_db)

        orphaned_images = 0
        partial_downloads = 0
        db_orphans: dict[str, int] = {}

        if full_sweep:
            logger.info("Starting full deferred garbage collection sweep...")
            orphaned_images = cleanup_orphaned_image_cache(active_db)
            partial_downloads = cleanup_partial_downloads(max_age_seconds=86400, db=active_db)
            db_orphans = active_db.cleanup_orphaned_records()

        elapsed = time.perf_counter() - start_time
        summary = {
            "elapsed_seconds": round(elapsed, 3),
            "lifecycle_journals_recovered": recovered_lifecycle_journals,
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
