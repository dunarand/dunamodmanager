import errno
import hashlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Generator, Iterable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

from dunamodmanager.core.archive import extract_archive
from dunamodmanager.core.config import config
from dunamodmanager.core.db.repositories.overwrite_repo import OverwriteAncestry
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import (
    CopyStrategy,
    DeploymentStrategy,
    DeployResult,
    HardlinkStrategy,
    IgnoreStrategy,
    SymlinkStrategy,
)
from dunamodmanager.core.utils.atomic_io import (
    atomic_write_json,
    atomic_write_text,
    fsync_directory,
)
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    is_manager_metadata_path,
    is_same_device,
    safe_rmtree,
)
from dunamodmanager.core.utils.strings import extract_mod_uid_from_staging_dir_name
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)

_HARDLINK_FALLBACK_ERRNOS: frozenset[int] = frozenset(
    {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK}
)


_MAX_PINNED_PARENT_FDS_PER_TX = 64
_MAX_PINNED_PARENT_FDS_GLOBAL = 256
_MAX_BACKUP_SEARCH_ENTRIES = 5000
_pinned_parent_fds_lock = threading.Lock()
_global_pinned_parent_fds = 0

_LIFECYCLE_JOURNAL_VERSION = 1
_LIFECYCLE_JOURNAL_PREFIX = ".dmm_lifecycle_txn_"
_ORIGINALS_METADATA_VERSION = 1
_ACTIVE_JOURNAL_PATHS: set[Path] = set()
_ACTIVE_JOURNAL_PATHS_LOCK = threading.Lock()
_ALLOWED_JOURNAL_TABLES: frozenset[str] = frozenset(
    {
        "local_files",
        "mod_user_options",
        "mod_profile_states",
        "registered_tools",
        "mod_staging_recipes",
        "mod_deploy_order",
    }
)


class DeploymentCleanupPendingError(RuntimeError):
    """Raised when a deployment committed successfully, but backup cleanup is incomplete."""

    def __init__(self, message: str, retained_backups: list[str] | None = None) -> None:
        super().__init__(message)
        self.retained_backups = list(retained_backups or [])


class DeploymentOwnershipError(RuntimeError):
    """Raised when a deployed destination no longer matches managed ownership."""

    def __init__(self, message: str, conflicts: list[Path] | None = None) -> None:
        super().__init__(message)
        self.conflicts = list(conflicts or [])


def _raise_walk_error(err: OSError) -> None:
    """Propagate os.walk enumeration errors so incomplete scans abort safely."""
    raise err


def _fsync_file(path: Path) -> None:
    """Flush file contents to stable storage when supported."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _safe_journal_game_key(game_domain: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", (game_domain or "").strip().lower())
    return cleaned or "default"


def _lifecycle_journal_dir(game_domain: str) -> Path:
    return config.data_dir / "lifecycle_journals" / _safe_journal_game_key(game_domain)


def _originals_store_dir() -> Path:
    return config.data_dir / "originals"


def _has_original_backups_for_root(target_root_resolved: Path) -> bool:
    originals_root = _originals_store_dir()
    if not originals_root.is_dir():
        return False
    root_hash = hashlib.sha256(str(target_root_resolved).encode("utf-8")).hexdigest()
    return (originals_root / root_hash).is_dir()


def _original_entry_paths(target_root_resolved: Path, rel_path: str) -> tuple[Path, Path]:
    norm_rel = PurePosixPath(rel_path).as_posix()
    root_hash = hashlib.sha256(str(target_root_resolved).encode("utf-8")).hexdigest()
    path_hash = hashlib.sha256(norm_rel.encode("utf-8")).hexdigest()
    entry_dir = _originals_store_dir() / root_hash
    return entry_dir / f"{path_hash}.json", entry_dir / f"{path_hash}.payload"


def _load_original_metadata(meta_path: Path) -> dict[str, Any] | None:
    import json

    try:
        st = meta_path.lstat()
    except FileNotFoundError:
        return None
    except OSError as err:
        raise OSError(f"Original file backup metadata is unreadable at {meta_path}: {err}") from err
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Original file backup metadata must be a regular file: {meta_path}")
    try:
        payload = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as err:
        raise ValueError(f"Original file backup metadata is invalid at {meta_path}: {err}") from err
    if not isinstance(payload, dict) or payload.get("version") != _ORIGINALS_METADATA_VERSION:
        raise ValueError(f"Unsupported original file backup metadata at {meta_path}")
    return payload


def _remove_original_files(meta_path: Path, payload_path: Path | None) -> None:
    try:
        if payload_path is not None and not payload_path.is_symlink():
            payload_path.unlink(missing_ok=True)
    except OSError as err:
        logger.warning("Failed removing original backup payload %s: %s", payload_path, err)
    try:
        if not meta_path.is_symlink():
            meta_path.unlink(missing_ok=True)
    except OSError as err:
        logger.warning("Failed removing original backup metadata %s: %s", meta_path, err)
    try:
        fsync_directory(meta_path.parent)
    except OSError as err:
        logger.debug("Failed syncing originals directory %s: %s", meta_path.parent, err)


def _has_other_manifest_provider(
    target_root_resolved: Path,
    rel_path: str,
    exclude_mod_dir: Path | None,
    *,
    conflict_service: Any | None = None,
    game_id: str | None = None,
    profile_id: str | None = None,
    target_root_id: str | None = None,
    mod_uid: str | None = None,
    destination: Path | None = None,
    require_live_ownership: bool = False,
) -> bool:
    """Return True if another active DMM manifest tracks (target_root_resolved, rel_path)."""
    rel_fold = PurePosixPath(rel_path).as_posix().casefold()
    root_id = target_root_id or "game_root"

    if conflict_service is not None and game_id and not require_live_ownership:
        try:
            active_providers = conflict_service.get_active_providers_for_path(
                game_id,
                rel_path,
                exclude_mod_uid=mod_uid,
                exclude_source_folder=exclude_mod_dir.name if exclude_mod_dir else None,
                target_root=root_id,
                profile_id=profile_id or "default",
            )
            if active_providers:
                return True
        except Exception as err:
            logger.debug("Active provider check failed for %s: %s", rel_path, err)

    if exclude_mod_dir is None:
        return False
    staging_parent = exclude_mod_dir.parent
    if not staging_parent.is_dir():
        return False
    try:
        exclude_resolved = exclude_mod_dir.resolve()
    except OSError:
        exclude_resolved = exclude_mod_dir

    if conflict_service is not None and hasattr(
        conflict_service, "get_manifest_providers_for_path"
    ):
        try:
            candidates = conflict_service.get_manifest_providers_for_path(staging_parent, rel_path)
        except Exception as err:
            logger.debug("Indexed manifest provider lookup failed for %s: %s", rel_path, err)
        else:
            for sibling, sibling_resolved, rec_phys, rec in candidates:
                if sibling_resolved == exclude_resolved:
                    continue
                if rec_phys is not None and rec_phys != target_root_resolved:
                    continue
                if require_live_ownership:
                    if rec.strategy == "superseded" or destination is None:
                        continue
                    sib_src = sibling / (rec.source_rel_path or rec.rel_path)
                    if _owns_deployed_file(rec, destination, sib_src):
                        return True
                else:
                    return True
            return False

    try:
        siblings = list(staging_parent.iterdir())
    except OSError as err:
        logger.debug("Failed scanning sibling staging dirs in %s: %s", staging_parent, err)
        return False

    for sibling in siblings:
        if sibling.is_symlink() or not sibling.is_dir():
            continue
        try:
            if sibling.resolve() == exclude_resolved:
                continue
        except OSError:
            continue
        sib_manifest_path = sibling / ".dmm_manifest.json"
        if not os.path.lexists(sib_manifest_path):
            continue
        try:
            sib_manifest = DeploymentManifest.load(sib_manifest_path)
        except Exception as err:
            logger.debug("Skipping sibling manifest %s: %s", sib_manifest_path, err)
            continue
        if sib_manifest is None:
            continue
        for rec in sib_manifest.deployed_files:
            if rec.rel_path.casefold() != rel_fold:
                continue
            rec_phys: Path | None = None
            if rec.physical_root:
                try:
                    rec_phys = Path(rec.physical_root).resolve()
                except OSError:
                    rec_phys = None
            elif (rec.target_root or "game_root") == "game_root" and sib_manifest.deployment_root:
                try:
                    rec_phys = Path(sib_manifest.deployment_root).resolve()
                except OSError:
                    rec_phys = None
            if rec_phys is not None and rec_phys != target_root_resolved:
                continue
            if require_live_ownership:
                if rec.strategy == "superseded" or destination is None:
                    continue
                sib_src = sibling / (rec.source_rel_path or rec.rel_path)
                if _owns_deployed_file(rec, destination, sib_src):
                    return True
            else:
                return True
    return False


def _preserve_unmanaged_original(
    destination: Path,
    target_root_resolved: Path,
    rel_path: str,
    *,
    transaction: "DeploymentTransaction | None",
) -> None:
    """Durably preserve an unmanaged destination file before overriding it."""
    norm_rel = PurePosixPath(rel_path).as_posix()
    meta_path, payload_path = _original_entry_paths(target_root_resolved, norm_rel)
    if os.path.lexists(meta_path):
        # Keep the first captured original intact across provider changes.
        return
    try:
        st = os.lstat(destination)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(st.st_mode):
        return
    is_symlink = stat.S_ISLNK(st.st_mode)
    is_reg = stat.S_ISREG(st.st_mode)
    if not is_symlink and not is_reg:
        return

    entry_dir = meta_path.parent
    entry_dir.mkdir(parents=True, exist_ok=True)
    saved_payload: Path | None = None
    tmp_payload: Path | None = None
    try:
        if is_symlink:
            symlink_target = os.readlink(destination)
            meta: dict[str, Any] = {
                "version": _ORIGINALS_METADATA_VERSION,
                "physical_root": str(target_root_resolved),
                "rel_path": norm_rel,
                "kind": "symlink",
                "mode": 0,
                "size": 0,
                "sha256": None,
                "mtime_ns": st.st_mtime_ns,
                "symlink_target": symlink_target,
            }
        else:
            hasher = hashlib.sha256()
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=entry_dir,
                prefix=".dmm_orig_",
                suffix=".tmp",
                delete=False,
            ) as out_f:
                tmp_payload = Path(out_f.name)
                with destination.open("rb") as in_f:
                    while True:
                        chunk = in_f.read(65536)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        out_f.write(chunk)
                out_f.flush()
                os.fsync(out_f.fileno())
            os.replace(tmp_payload, payload_path)
            tmp_payload = None
            saved_payload = payload_path
            fsync_directory(entry_dir)
            meta = {
                "version": _ORIGINALS_METADATA_VERSION,
                "physical_root": str(target_root_resolved),
                "rel_path": norm_rel,
                "kind": "file",
                "mode": stat.S_IMODE(st.st_mode),
                "size": st.st_size,
                "sha256": hasher.hexdigest(),
                "mtime_ns": st.st_mtime_ns,
                "symlink_target": None,
            }
        atomic_write_json(meta_path, meta, fsync=True)
        if transaction is not None:
            transaction.record_created_original(meta_path, saved_payload)
    except Exception:
        if tmp_payload is not None:
            try:
                tmp_payload.unlink(missing_ok=True)
            except OSError as cleanup_err:
                logger.debug(
                    "Failed removing temp original payload %s: %s", tmp_payload, cleanup_err
                )
        if saved_payload is not None:
            try:
                saved_payload.unlink(missing_ok=True)
            except OSError as cleanup_err:
                logger.debug("Failed removing original payload %s: %s", saved_payload, cleanup_err)
        raise


def _restore_original_entry(
    destination: Path,
    target_root_dir: Path,
    target_root_resolved: Path,
    rel_path: str,
    *,
    transaction: "DeploymentTransaction | None",
) -> bool:
    """Atomically restore a preserved unmanaged original file if one exists."""
    norm_rel = PurePosixPath(rel_path).as_posix()
    meta_path, payload_path = _original_entry_paths(target_root_resolved, norm_rel)
    meta = _load_original_metadata(meta_path)
    if meta is None:
        return False

    DeploymentStrategy._validate_parent(destination.parent, target_root_dir, target_root_resolved)
    destination.parent.mkdir(parents=True, exist_ok=True)

    kind = meta.get("kind")
    if kind == "symlink":
        symlink_target = meta.get("symlink_target")
        if not isinstance(symlink_target, str):
            raise ValueError(f"Invalid symlink target in original backup {meta_path}")
        tmp_link = destination.with_name(f".dmm_restore_{uuid.uuid4().hex}")
        replaced = False
        try:
            os.symlink(symlink_target, tmp_link)
            os.replace(tmp_link, destination)
            replaced = True
            fsync_directory(destination.parent)
        finally:
            if not replaced:
                try:
                    tmp_link.unlink(missing_ok=True)
                except OSError as err:
                    logger.debug("Failed removing temp restore symlink %s: %s", tmp_link, err)
        if transaction is not None:
            transaction.defer_original_removal(meta_path, None)
        else:
            _remove_original_files(meta_path, None)
        return True

    if kind == "file":
        expected_sha = meta.get("sha256")
        try:
            pay_st = payload_path.lstat()
        except OSError as err:
            raise OSError(
                f"Original file backup payload is unavailable at {payload_path}: {err}"
            ) from err
        if stat.S_ISLNK(pay_st.st_mode) or not stat.S_ISREG(pay_st.st_mode):
            raise ValueError(f"Original file backup payload must be a regular file: {payload_path}")
        if not isinstance(expected_sha, str) or compute_file_sha256(payload_path) != expected_sha:
            raise OSError(f"Original file backup payload checksum mismatch: {payload_path}")

        tmp_file: Path | None = None
        replaced = False
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=destination.parent,
                prefix=".dmm_restore_",
                delete=False,
            ) as out_f:
                tmp_file = Path(out_f.name)
                with payload_path.open("rb") as in_f:
                    shutil.copyfileobj(in_f, out_f)
                out_f.flush()
                mode = meta.get("mode")
                if isinstance(mode, int) and not isinstance(mode, bool):
                    os.fchmod(out_f.fileno(), mode)
                os.fsync(out_f.fileno())
            mtime_ns = meta.get("mtime_ns")
            if isinstance(mtime_ns, int) and not isinstance(mtime_ns, bool):
                try:
                    os.utime(tmp_file, ns=(mtime_ns, mtime_ns))
                except OSError as err:
                    logger.debug("Could not restore mtime on %s: %s", destination, err)
            DeploymentStrategy._validate_parent(
                destination.parent, target_root_dir, target_root_resolved
            )
            os.replace(tmp_file, destination)
            replaced = True
            fsync_directory(destination.parent)
        finally:
            if not replaced and tmp_file is not None:
                try:
                    tmp_file.unlink(missing_ok=True)
                except OSError as err:
                    logger.debug("Failed removing temp restore file %s: %s", tmp_file, err)
        if transaction is not None:
            transaction.defer_original_removal(meta_path, payload_path)
        else:
            _remove_original_files(meta_path, payload_path)
        return True

    raise ValueError(f"Unknown original backup kind {kind!r} in {meta_path}")


def _encode_journal_record(record: dict[str, Any]) -> bytes:
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False).encode("utf-8") + b"\n"


def _write_all_fsync(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    total = len(view)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError(errno.EIO, "Short write while appending lifecycle journal")
        written += n
    os.fsync(fd)


def _append_lifecycle_journal_record(jpath: Path, record: dict[str, Any]) -> None:
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    data = _encode_journal_record(record)
    fd = os.open(jpath, flags)
    try:
        _write_all_fsync(fd, data)
    finally:
        os.close(fd)


def _iter_lifecycle_journal_paths(jdir: Path) -> list[Path]:
    return sorted(
        {
            *jdir.glob(f"{_LIFECYCLE_JOURNAL_PREFIX}*.json"),
            *jdir.glob(f"{_LIFECYCLE_JOURNAL_PREFIX}*.jsonl"),
        }
    )


def _load_lifecycle_journal(jpath: Path) -> dict[str, Any] | None:
    if jpath.suffix == ".json":
        try:
            data = json.loads(jpath.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as err:
            logger.warning("Skipping unreadable lifecycle journal %s: %s", jpath, err)
            return None
        if not isinstance(data, dict) or data.get("version") != _LIFECYCLE_JOURNAL_VERSION:
            logger.warning("Skipping invalid lifecycle journal %s", jpath)
            return None
        return data

    if jpath.suffix != ".jsonl":
        return None
    try:
        raw_bytes = jpath.read_bytes()
    except OSError as err:
        logger.warning("Skipping unreadable lifecycle journal %s: %s", jpath, err)
        return None
    lines = raw_bytes.splitlines(keepends=True)
    if not lines or not lines[0].endswith(b"\n"):
        logger.warning("Skipping invalid lifecycle journal header %s", jpath)
        return None
    try:
        header = json.loads(lines[0].decode("utf-8"))
    except (UnicodeDecodeError, ValueError, TypeError) as err:
        logger.warning("Skipping corrupt lifecycle journal header %s: %s", jpath, err)
        return None
    if (
        not isinstance(header, dict)
        or header.get("op") != "header"
        or header.get("version") != _LIFECYCLE_JOURNAL_VERSION
    ):
        logger.warning("Skipping invalid lifecycle journal %s", jpath)
        return None

    data: dict[str, Any] = {
        "version": header["version"],
        "txn_id": header.get("txn_id"),
        "game_domain": header.get("game_domain"),
        "mod_uid": header.get("mod_uid"),
        "operation": header.get("operation"),
        "phase": header.get("phase", "prepared"),
        "db_path": header.get("db_path"),
        "db_rows": header.get("db_rows") if isinstance(header.get("db_rows"), dict) else {},
        "entries": [],
        "new_parents": [],
        "created_originals": [],
        "pending_original_removals": [],
        "retained_backups": [],
        "updated_at": header.get("updated_at"),
    }
    seen_parents: set[str] = set()
    last_idx = len(lines) - 1
    for idx, raw_line in enumerate(lines[1:], start=1):
        is_last = idx == last_idx
        if is_last and not raw_line.endswith(b"\n"):
            logger.warning("Ignoring incomplete trailing record in lifecycle journal %s", jpath)
            break
        try:
            rec = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError) as err:
            if is_last:
                logger.warning(
                    "Ignoring corrupt trailing record in lifecycle journal %s: %s", jpath, err
                )
                break
            logger.warning(
                "Skipping corrupt lifecycle journal %s at line %d: %s", jpath, idx + 1, err
            )
            return None
        if not isinstance(rec, dict):
            if is_last:
                logger.warning("Ignoring invalid trailing record in lifecycle journal %s", jpath)
                break
            logger.warning("Skipping invalid lifecycle journal %s at line %d", jpath, idx + 1)
            return None
        if "updated_at" in rec:
            data["updated_at"] = rec["updated_at"]
        op = rec.get("op")
        if op == "entry" and isinstance(rec.get("entry"), dict):
            data["entries"].append(rec["entry"])
        elif op == "update_content_backup" and isinstance(rec.get("path"), str):
            target_path = rec["path"]
            for item in data["entries"]:
                if isinstance(item, dict) and item.get("path") == target_path:
                    item["content_backup"] = rec.get("content_backup")
                    item["content_backup_inode"] = rec.get("content_backup_inode")
                    break
        elif op == "new_parent" and isinstance(rec.get("parent"), dict):
            parent_item = rec["parent"]
            parent_path = parent_item.get("path")
            if isinstance(parent_path, str) and parent_path not in seen_parents:
                seen_parents.add(parent_path)
                data["new_parents"].append(parent_item)
        elif op == "created_original" and isinstance(rec.get("original"), dict):
            data["created_originals"].append(rec["original"])
        elif op == "pending_original_removal" and isinstance(rec.get("removal"), dict):
            data["pending_original_removals"].append(rec["removal"])
        elif (
            op == "db_rows"
            and data.get("phase") == "prepared"
            and isinstance(rec.get("db_rows"), dict)
        ):
            data["db_rows"] = rec["db_rows"]
        elif op == "phase" and isinstance(rec.get("phase"), str):
            data["phase"] = rec["phase"]
        elif op == "cleanup_pending":
            data["phase"] = "cleanup_pending"
            retained = rec.get("retained_backups")
            data["retained_backups"] = list(retained) if isinstance(retained, list) else []
    return data


class DurableLifecycleJournal:
    """Crash-resilient append-only journal persisted before destructive lifecycle mutations."""

    def __init__(
        self,
        journal_path: Path,
        payload: dict[str, Any],
    ) -> None:
        self.journal_path = journal_path
        self.payload = payload
        self._fd: int | None = None

    def close(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                os.close(fd)
            except OSError as err:
                logger.debug("Failed closing lifecycle journal fd %s: %s", self.journal_path, err)

    def _ensure_fd(self) -> int:
        if self._fd is None:
            flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
            self._fd = os.open(self.journal_path, flags)
        return self._fd

    @classmethod
    def create(
        cls,
        game_domain: str,
        mod_uid: str,
        operation: str,
        *,
        db_path: Path | None = None,
        db_rows: dict[str, list[dict[str, Any]]] | None = None,
    ) -> "DurableLifecycleJournal":
        txn_id = uuid.uuid4().hex
        jdir = _lifecycle_journal_dir(game_domain)
        jdir.mkdir(parents=True, exist_ok=True)
        jpath = jdir / f"{_LIFECYCLE_JOURNAL_PREFIX}{txn_id}.jsonl"
        now = time.time()
        payload: dict[str, Any] = {
            "version": _LIFECYCLE_JOURNAL_VERSION,
            "txn_id": txn_id,
            "game_domain": game_domain,
            "mod_uid": str(mod_uid),
            "operation": operation,
            "phase": "prepared",
            "db_path": str(db_path.resolve()) if db_path is not None else None,
            "db_rows": db_rows or {},
            "entries": [],
            "new_parents": [],
            "created_originals": [],
            "pending_original_removals": [],
            "retained_backups": [],
            "updated_at": now,
        }
        journal = cls(jpath, payload)
        with _ACTIVE_JOURNAL_PATHS_LOCK:
            _ACTIVE_JOURNAL_PATHS.add(jpath.resolve())
        tmp_path: Path | None = None
        try:
            header = {
                "op": "header",
                "version": payload["version"],
                "txn_id": payload["txn_id"],
                "game_domain": payload["game_domain"],
                "mod_uid": payload["mod_uid"],
                "operation": payload["operation"],
                "phase": payload["phase"],
                "db_path": payload["db_path"],
                "db_rows": payload["db_rows"],
                "updated_at": now,
            }
            encoded = _encode_journal_record(header)
            fd, tmp_name = tempfile.mkstemp(dir=jdir, prefix=".dmm_journal_", suffix=".tmp")
            tmp_path = Path(tmp_name)
            try:
                os.fchmod(fd, 0o600)
                _write_all_fsync(fd, encoded)
            finally:
                os.close(fd)
            os.replace(tmp_path, jpath)
            tmp_path = None
            fsync_directory(jdir)
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError as cleanup_err:
                    logger.debug(
                        "Failed removing temp lifecycle journal %s: %s", tmp_path, cleanup_err
                    )
            with _ACTIVE_JOURNAL_PATHS_LOCK:
                _ACTIVE_JOURNAL_PATHS.discard(jpath.resolve())
            raise
        return journal

    def _flush(self) -> None:
        self.close()
        self.payload["updated_at"] = time.time()
        atomic_write_json(self.journal_path, self.payload, fsync=True)

    def _append(self, record: dict[str, Any]) -> None:
        now = time.time()
        self.payload["updated_at"] = now
        if self.journal_path.suffix != ".jsonl":
            self._flush()
            return
        data = _encode_journal_record({**record, "updated_at": now})
        fd = self._ensure_fd()
        _write_all_fsync(fd, data)

    def record_entry(
        self,
        *,
        path: Path,
        backup: Path | None,
        backup_inode: tuple[int, int] | None,
        backup_mode_type: int | None,
        content_backup: Path | None,
        content_backup_inode: tuple[int, int] | None,
        directory: bool,
        renamed_dir_backup: bool,
        dest_root: Path | None,
    ) -> None:
        entry = {
            "path": str(path),
            "backup": str(backup) if backup is not None else None,
            "backup_inode": list(backup_inode) if backup_inode is not None else None,
            "backup_mode_type": backup_mode_type,
            "content_backup": str(content_backup) if content_backup is not None else None,
            "content_backup_inode": (
                list(content_backup_inode) if content_backup_inode is not None else None
            ),
            "directory": directory,
            "renamed_dir_backup": renamed_dir_backup,
            "dest_root": str(dest_root) if dest_root is not None else None,
        }
        self.payload["entries"].append(entry)
        self._append({"op": "entry", "entry": entry})

    def update_entry_content_backup(
        self,
        path: Path,
        content_backup: Path,
        content_backup_inode: tuple[int, int] | None,
    ) -> None:
        path_str = str(path)
        cb_str = str(content_backup)
        cb_inode = list(content_backup_inode) if content_backup_inode is not None else None
        for item in self.payload["entries"]:
            if item.get("path") == path_str:
                item["content_backup"] = cb_str
                item["content_backup_inode"] = cb_inode
                break
        self._append(
            {
                "op": "update_content_backup",
                "path": path_str,
                "content_backup": cb_str,
                "content_backup_inode": cb_inode,
            }
        )

    def record_new_parent(self, parent: Path, root: Path | None = None) -> None:
        parent_str = str(parent)
        existing = {item["path"] for item in self.payload["new_parents"] if isinstance(item, dict)}
        if parent_str not in existing:
            item = {"path": parent_str, "root": str(root) if root is not None else None}
            self.payload["new_parents"].append(item)
            self._append({"op": "new_parent", "parent": item})

    def record_created_original(self, meta_path: Path, payload_path: Path | None) -> None:
        item = {
            "meta": str(meta_path),
            "payload": str(payload_path) if payload_path is not None else None,
        }
        self.payload["created_originals"].append(item)
        self._append({"op": "created_original", "original": item})

    def record_pending_original_removal(self, meta_path: Path, payload_path: Path | None) -> None:
        item = {
            "meta": str(meta_path),
            "payload": str(payload_path) if payload_path is not None else None,
        }
        self.payload["pending_original_removals"].append(item)
        self._append({"op": "pending_original_removal", "removal": item})

    def update_db_rows(self, db_rows: dict[str, list[dict[str, Any]]]) -> None:
        if self.payload.get("phase") != "prepared":
            return
        self.payload["db_rows"] = db_rows
        self._append({"op": "db_rows", "db_rows": db_rows})

    def mark_committed(self) -> None:
        self.payload["phase"] = "committed"
        self._append({"op": "phase", "phase": "committed"})

    def mark_cleanup_pending(self, retained_backups: list[str]) -> None:
        retained = list(retained_backups)
        self.payload["phase"] = "cleanup_pending"
        self.payload["retained_backups"] = retained
        self._append(
            {
                "op": "cleanup_pending",
                "phase": "cleanup_pending",
                "retained_backups": retained,
            }
        )
        self.release_active()

    def release_active(self) -> None:
        self.close()
        with _ACTIVE_JOURNAL_PATHS_LOCK:
            _ACTIVE_JOURNAL_PATHS.discard(self.journal_path.resolve())

    def remove(self) -> None:
        self.close()
        try:
            if not self.journal_path.is_symlink():
                self.journal_path.unlink(missing_ok=True)
            fsync_directory(self.journal_path.parent)
        except OSError as err:
            logger.warning("Failed removing lifecycle journal %s: %s", self.journal_path, err)
        finally:
            self.release_active()


def _is_contained_non_symlink_chain(path: Path, root: Path | None) -> bool:
    if root is None:
        return True
    try:
        if root.is_symlink():
            return False
        root_res = root.resolve()
        parent = path.parent
        if not parent.is_relative_to(root):
            return False
        cur = root
        for part in parent.relative_to(root).parts:
            cur = cur / part
            if cur.is_symlink():
                return False
        return parent.resolve().is_relative_to(root_res)
    except OSError, RuntimeError, ValueError:
        return False


def _matches_journal_stat(
    path: Path,
    expected_inode: Any,
    expected_mode_type: Any,
) -> tuple[bool, os.stat_result | None]:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False, None
    except OSError as err:
        logger.debug("Could not stat journal path %s: %s", path, err)
        return False, None
    if isinstance(expected_mode_type, int) and stat.S_IFMT(st.st_mode) != expected_mode_type:
        return False, st
    if (
        isinstance(expected_inode, list)
        and len(expected_inode) == 2
        and (st.st_dev, st.st_ino) != (expected_inode[0], expected_inode[1])
    ):
        return False, st
    return True, st


def _restore_journal_db_rows(
    db: Any,
    game_domain: str,
    mod_uid: str,
    db_rows: dict[str, Any],
) -> None:
    if not db or not db_rows:
        return
    with db.get_connection() as conn:
        for table, rows in db_rows.items():
            if table not in _ALLOWED_JOURNAL_TABLES or not isinstance(rows, list):
                continue
            valid_cols = {
                str(col_info[1])
                for col_info in conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            conn.execute(
                f"DELETE FROM {table} WHERE game_id = ? AND mod_uid = ?",
                (game_domain, mod_uid),
            )
            if not rows:
                continue
            for row_dict in rows:
                if not isinstance(row_dict, dict):
                    continue
                cols = [str(k) for k in row_dict if str(k) in valid_cols]
                if not cols:
                    continue
                placeholders = ", ".join("?" for _ in cols)
                col_sql = ", ".join(cols)
                conn.execute(
                    f"INSERT INTO {table} ({col_sql}) VALUES ({placeholders})",
                    tuple(row_dict[c] for c in cols),
                )


def recover_interrupted_lifecycle_journals(
    game_domain: str,
    *,
    db: Any | None = None,
    journal_dir: Path | None = None,
) -> int:
    """Replay any interrupted durable lifecycle journals for game_domain.

    Callers must hold the game deployment lock before invoking this function.
    Returns the number of journals fully settled and removed.
    """
    jdir = journal_dir if journal_dir is not None else _lifecycle_journal_dir(game_domain)
    if not jdir.is_dir() or jdir.is_symlink():
        return 0
    try:
        journal_paths = _iter_lifecycle_journal_paths(jdir)
    except OSError as err:
        logger.debug("Failed listing lifecycle journals in %s: %s", jdir, err)
        return 0

    settled = 0
    for jpath in journal_paths:
        if jpath.is_symlink() or not jpath.is_file():
            continue
        with _ACTIVE_JOURNAL_PATHS_LOCK:
            if jpath.resolve() in _ACTIVE_JOURNAL_PATHS:
                continue
        data = _load_lifecycle_journal(jpath)
        if data is None:
            continue

        phase = data.get("phase")
        raw_entries = data.get("entries")
        entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
        errors: list[str] = []

        if phase in ("committed", "cleanup_pending"):
            # Forward cleanup only: remove remaining verified temporary backups.
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                dest_root = Path(entry["dest_root"]) if entry.get("dest_root") else None
                for path_key, inode_key, mode_key in (
                    ("backup", "backup_inode", "backup_mode_type"),
                    ("content_backup", "content_backup_inode", None),
                ):
                    b_raw = entry.get(path_key)
                    if not isinstance(b_raw, str):
                        continue
                    b_path = Path(b_raw)
                    if not os.path.lexists(b_path):
                        continue
                    if not _is_contained_non_symlink_chain(b_path, dest_root):
                        errors.append(f"{b_path}: parent containment check failed")
                        continue
                    expected_mode = stat.S_IFREG if mode_key is None else entry.get(mode_key)
                    matched, st = _matches_journal_stat(b_path, entry.get(inode_key), expected_mode)
                    if not matched or st is None:
                        errors.append(f"{b_path}: backup identity mismatch")
                        continue
                    try:
                        if stat.S_ISDIR(st.st_mode):
                            safe_rmtree(b_path)
                        else:
                            b_path.unlink(missing_ok=True)
                    except OSError as err:
                        errors.append(f"{b_path}: {err}")

            if not errors:
                for rem in data.get("pending_original_removals", ()):
                    if isinstance(rem, dict) and isinstance(rem.get("meta"), str):
                        meta_p = Path(rem["meta"])
                        pay_p = (
                            Path(rem["payload"]) if isinstance(rem.get("payload"), str) else None
                        )
                        _remove_original_files(meta_p, pay_p)
                try:
                    jpath.unlink(missing_ok=True)
                    fsync_directory(jpath.parent)
                except OSError as err:
                    logger.warning("Failed removing settled lifecycle journal %s: %s", jpath, err)
                else:
                    settled += 1
            else:
                data["phase"] = "cleanup_pending"
                data["retained_backups"] = errors
                data["updated_at"] = time.time()
                try:
                    if jpath.suffix == ".jsonl":
                        _append_lifecycle_journal_record(
                            jpath,
                            {
                                "op": "cleanup_pending",
                                "phase": "cleanup_pending",
                                "retained_backups": errors,
                                "updated_at": data["updated_at"],
                            },
                        )
                    else:
                        atomic_write_json(jpath, data, fsync=True)
                except OSError as err:
                    logger.warning("Failed updating cleanup-pending journal %s: %s", jpath, err)
            continue

        if phase in ("prepared", "applied"):
            # Pre-commit rollback: restore backups in reverse order and restore DB rows.
            for entry in reversed(entries):
                if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                    continue
                target_path = Path(entry["path"])
                dest_root = Path(entry["dest_root"]) if entry.get("dest_root") else None
                if not _is_contained_non_symlink_chain(target_path, dest_root):
                    errors.append(f"{target_path}: destination parent containment check failed")
                    continue
                b_raw = entry.get("backup")
                cb_raw = entry.get("content_backup")
                if b_raw is None:
                    if os.path.lexists(target_path):
                        try:
                            DeploymentTransaction._remove(target_path)
                            fsync_directory(target_path.parent)
                        except OSError as err:
                            errors.append(f"{target_path}: {err}")
                    continue

                backup_path = Path(str(b_raw))
                if not _is_contained_non_symlink_chain(backup_path, dest_root):
                    errors.append(f"{backup_path}: backup parent containment check failed")
                    continue
                if not os.path.lexists(backup_path):
                    # Backup may already have been moved back before interruption.
                    continue
                matched, _ = _matches_journal_stat(
                    backup_path, entry.get("backup_inode"), entry.get("backup_mode_type")
                )
                if not matched:
                    errors.append(f"{backup_path}: backup identity mismatch")
                    continue
                if isinstance(cb_raw, str) and os.path.lexists(Path(cb_raw)):
                    cb_path = Path(cb_raw)
                    cb_ok, _ = _matches_journal_stat(
                        cb_path, entry.get("content_backup_inode"), stat.S_IFREG
                    )
                    if cb_ok:
                        try:
                            if compute_file_sha256(backup_path) != compute_file_sha256(cb_path):
                                shutil.copy2(cb_path, backup_path)
                        except OSError as err:
                            errors.append(f"{cb_path}: {err}")
                            continue
                try:
                    if os.path.lexists(target_path):
                        DeploymentTransaction._remove(target_path)
                    backup_path.rename(target_path)
                    fsync_directory(target_path.parent)
                    if isinstance(cb_raw, str):
                        cb_path = Path(cb_raw)
                        if os.path.lexists(cb_path):
                            cb_ok, _ = _matches_journal_stat(
                                cb_path, entry.get("content_backup_inode"), stat.S_IFREG
                            )
                            if cb_ok:
                                cb_path.unlink(missing_ok=True)
                except OSError as err:
                    errors.append(f"{target_path}: {err}")

            if not errors:
                for orig in data.get("created_originals", ()):
                    if isinstance(orig, dict) and isinstance(orig.get("meta"), str):
                        meta_p = Path(orig["meta"])
                        pay_p = (
                            Path(orig["payload"]) if isinstance(orig.get("payload"), str) else None
                        )
                        _remove_original_files(meta_p, pay_p)

                new_parents = data.get("new_parents", ())
                for np_item in sorted(
                    (
                        x
                        for x in new_parents
                        if isinstance(x, dict) and isinstance(x.get("path"), str)
                    ),
                    key=lambda x: len(Path(x["path"]).parts),
                    reverse=True,
                ):
                    np_path = Path(np_item["path"])
                    np_root = (
                        Path(np_item["root"]) if isinstance(np_item.get("root"), str) else None
                    )
                    if not _is_contained_non_symlink_chain(np_path, np_root):
                        continue
                    try:
                        st = os.lstat(np_path)
                        if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                            np_path.rmdir()
                    except FileNotFoundError:
                        logger.debug("Recovered created directory already absent: %s", np_path)
                    except OSError as err:
                        logger.debug("Keeping non-empty created directory %s: %s", np_path, err)

                db_rows = data.get("db_rows")
                if db is not None and isinstance(db_rows, dict) and db_rows:
                    try:
                        _restore_journal_db_rows(
                            db,
                            str(data.get("game_domain") or game_domain),
                            str(data.get("mod_uid") or ""),
                            db_rows,
                        )
                    except Exception as err:
                        logger.warning(
                            "Failed restoring database rows for lifecycle journal %s: %s",
                            jpath,
                            err,
                        )
                        errors.append(f"db_restore: {err}")

            if not errors:
                try:
                    jpath.unlink(missing_ok=True)
                    fsync_directory(jpath.parent)
                except OSError as err:
                    logger.warning(
                        "Failed removing rolled-back lifecycle journal %s: %s", jpath, err
                    )
                else:
                    settled += 1
            else:
                logger.warning(
                    "Lifecycle journal %s rollback incomplete; retaining for retry: %s",
                    jpath,
                    "; ".join(errors),
                )

    return settled


def recover_all_lifecycle_journals(db: Any) -> int:
    """Replay interrupted lifecycle journals across all games under per-game deployment locks."""
    from dunamodmanager.core.deployment_lock import hold_deployment_lock

    base = config.data_dir / "lifecycle_journals"
    if not base.is_dir() or base.is_symlink():
        return 0
    total = 0
    try:
        game_dirs = sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError as err:
        logger.debug("Failed scanning lifecycle journals root %s: %s", base, err)
        return 0
    for gdir in game_dirs:
        journal_paths = _iter_lifecycle_journal_paths(gdir)
        if not journal_paths:
            continue
        lock_domains: list[str] = []
        for jpath in journal_paths:
            if jpath.is_symlink() or not jpath.is_file():
                continue
            data = _load_lifecycle_journal(jpath)
            raw_domain = data.get("game_domain") if isinstance(data, dict) else None
            if isinstance(raw_domain, str) and raw_domain.strip():
                normalized = get_game_domain(raw_domain) or raw_domain.strip()
                if normalized not in lock_domains:
                    lock_domains.append(normalized)
        domains_to_lock = sorted(lock_domains) if lock_domains else [gdir.name]
        try:
            with ExitStack() as stack:
                for domain in domains_to_lock:
                    stack.enter_context(hold_deployment_lock(domain, db=db))
                total += recover_interrupted_lifecycle_journals(
                    domains_to_lock[0], db=db, journal_dir=gdir
                )
        except Exception as err:
            logger.error(
                "Lifecycle journal recovery failed for '%s': %s",
                ", ".join(domains_to_lock),
                err,
            )
    return total


@dataclass(frozen=True, slots=True)
class _DirIdentity:
    path: Path
    path_str: str
    mode_type: int
    dev: int
    ino: int
    is_symlink: bool = False
    target_dev: int | None = None
    target_ino: int | None = None
    resolved: Path | None = None


@dataclass(frozen=True, slots=True)
class _PathBoundary:
    root: Path
    root_resolved: Path
    root_resolved_str: str
    ancestors: tuple[_DirIdentity, ...]
    missing_ancestors: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class PublishedFileIdentity:
    """Identity and content snapshot of a file published during a transaction."""

    dev: int
    ino: int
    size: int
    mtime_ns: int
    mode_type: int
    sha256: str | None = None
    symlink_target: str | None = None


@dataclass
class _PreservedPath:
    path: Path
    backup: Path | None
    directory: bool
    inode: tuple[int, int] | None = None
    content_backup: Path | None = None
    dest_boundary: _PathBoundary | None = None
    backup_boundary: _PathBoundary | None = None
    backup_inode: tuple[int, int] | None = None
    backup_mode_type: int | None = None
    backup_parent_key: tuple[int, int] | None = None
    content_backup_boundary: _PathBoundary | None = None
    content_backup_inode: tuple[int, int] | None = None
    content_backup_parent_key: tuple[int, int] | None = None
    renamed_dir_backup: bool = False
    restored_dir_inode: tuple[int, int] | None = None
    published_identity: PublishedFileIdentity | None = None
    require_published_match: bool = False


class DeploymentTransaction:
    """Restore touched paths if a compound deployment operation fails or is interrupted.

    The caller owns the game deployment lock. Backups remain on the same
    filesystem as each original and are retained if restoration fails. This
    handles in-process failures and interruptions rather than durable crash
    replay after abrupt process termination.
    """

    def __init__(self, *, durable_journal: DurableLifecycleJournal | None = None) -> None:
        self._paths: dict[Path, _PreservedPath] = {}
        self._new_parents: set[Path] = set()
        self._new_parent_boundaries: dict[Path, _PathBoundary] = {}
        self._observed_new_parent_identities: dict[Path, _DirIdentity] = {}
        self._cleanup_parents: set[tuple[Path, Path]] = set()
        self._cleanup_parent_boundaries: dict[tuple[str, str], _PathBoundary] = {}
        self._parent_boundaries: dict[tuple[str, str], _PathBoundary] = {}
        self._conflict_services: list[Any] = []
        self._rollback_only = False
        self.cleanup_complete = True
        self.retained_backups: list[str] = []
        self._tree_sources: dict[tuple[int, int], tuple[Path, Path | None]] = {}
        self._current_copy_tree_root: Path | None = None
        self._preserved_dirs: set[Path] = set()
        self._root_resolved_cache: dict[str, tuple[tuple[int, int, int], Path]] = {}
        self._tracked_verified_dirs: list[set[Path]] = []
        self._rollback_callbacks: list[Callable[[], None]] = []
        self._parent_fds: dict[tuple[int, int], int] = {}
        self._durable_journal: DurableLifecycleJournal | None = durable_journal
        self._created_originals: list[tuple[Path, Path | None]] = []
        self._pending_original_removals: list[tuple[Path, Path | None]] = []

    def record_created_original(self, meta_path: Path, payload_path: Path | None) -> None:
        """Track a newly created durable original entry so rollback removes it if uncommitted."""
        self._created_originals.append((meta_path, payload_path))
        if self._durable_journal is not None:
            self._durable_journal.record_created_original(meta_path, payload_path)

    def defer_original_removal(self, meta_path: Path, payload_path: Path | None) -> None:
        """Defer removal of a restored original backup until commit cleanup succeeds."""
        self._pending_original_removals.append((meta_path, payload_path))
        if self._durable_journal is not None:
            self._durable_journal.record_pending_original_removal(meta_path, payload_path)

    def _sync_durable_backup_and_journal(
        self,
        *,
        path: Path,
        backup: Path | None,
        backup_inode: tuple[int, int] | None,
        backup_mode_type: int | None,
        content_backup: Path | None,
        content_backup_inode: tuple[int, int] | None,
        directory: bool,
        renamed_dir_backup: bool,
        dest_boundary: _PathBoundary | None,
    ) -> None:
        if self._durable_journal is None:
            return
        if backup is not None and not directory and backup_mode_type == stat.S_IFREG:
            try:
                _fsync_file(backup)
            except OSError as err:
                logger.debug("Failed syncing backup file %s: %s", backup, err)
        if content_backup is not None:
            try:
                _fsync_file(content_backup)
            except OSError as err:
                logger.debug("Failed syncing content backup file %s: %s", content_backup, err)
        if backup is not None:
            fsync_directory(backup.parent)
        self._durable_journal.record_entry(
            path=path,
            backup=backup,
            backup_inode=backup_inode,
            backup_mode_type=backup_mode_type,
            content_backup=content_backup,
            content_backup_inode=content_backup_inode,
            directory=directory,
            renamed_dir_backup=renamed_dir_backup,
            dest_root=dest_boundary.root if dest_boundary is not None else None,
        )

    def __del__(self) -> None:
        self._close_parent_fds()

    def _close_parent_fds(self) -> None:
        global _global_pinned_parent_fds
        parent_fds = getattr(self, "_parent_fds", None)
        if not parent_fds:
            return
        fds_to_close = list(parent_fds.values())
        parent_fds.clear()
        for fd in fds_to_close:
            try:
                os.close(fd)
            except OSError as err:
                logger.debug("Failed closing pinned transaction directory fd %d: %s", fd, err)
        if _pinned_parent_fds_lock is not None:
            with _pinned_parent_fds_lock:
                _global_pinned_parent_fds = max(0, _global_pinned_parent_fds - len(fds_to_close))

    def add_rollback_callback(self, callback: Callable[[], None]) -> None:
        """Register an in-memory reconciliation callback invoked if this transaction rolls back."""
        self._rollback_callbacks.append(callback)

    def record_published(self, path: Path, identity: PublishedFileIdentity) -> None:
        """Record the identity and content digest of a destination published by this transaction."""
        normalized = Path(os.path.abspath(path))
        entry = self._paths.get(normalized)
        if entry is not None:
            entry.published_identity = identity
            entry.require_published_match = True

    @staticmethod
    def _verify_published_identity(
        path: Path, expected: PublishedFileIdentity
    ) -> tuple[bool, str | None]:
        """Verify live entry matches what this transaction published before removing it."""
        try:
            live_st = os.lstat(path)
        except FileNotFoundError:
            return True, None
        except OSError as err:
            return False, f"cannot inspect published entry {path}: {err}"
        if stat.S_IFMT(live_st.st_mode) != expected.mode_type:
            return False, f"published entry {path} type changed externally"
        if (live_st.st_dev, live_st.st_ino) != (expected.dev, expected.ino):
            return False, f"published entry {path} was replaced externally"
        if live_st.st_size != expected.size or live_st.st_mtime_ns != expected.mtime_ns:
            return False, f"published entry {path} was modified externally"
        if expected.mode_type == stat.S_IFLNK and expected.symlink_target is not None:
            try:
                cur_target = os.readlink(path)
            except OSError as err:
                return False, f"cannot read published symlink {path}: {err}"
            if cur_target != expected.symlink_target:
                return False, f"published symlink {path} target changed externally"
        elif expected.mode_type == stat.S_IFREG and expected.sha256 is not None:
            try:
                cur_sha = compute_file_sha256(path)
            except OSError as err:
                return False, f"cannot hash published file {path}: {err}"
            if cur_sha != expected.sha256:
                return False, f"published file {path} content changed externally"
        return True, None

    def _pin_parent_dir(self, boundary: _PathBoundary | None) -> tuple[int, int] | None:
        """Pin an open directory descriptor for the backup parent to track relocations."""
        global _global_pinned_parent_fds
        if boundary is None or not boundary.ancestors:
            return None
        parent_ident = boundary.ancestors[-1]
        if parent_ident.is_symlink:
            if (
                parent_ident.target_dev is None
                or parent_ident.target_ino is None
                or parent_ident.resolved is None
            ):
                return None
            parent_key = (parent_ident.target_dev, parent_ident.target_ino)
            open_target = parent_ident.resolved
        else:
            if parent_ident.mode_type != stat.S_IFDIR:
                return None
            parent_key = (parent_ident.dev, parent_ident.ino)
            open_target = parent_ident.path
        if parent_key in self._parent_fds or len(self._parent_fds) >= _MAX_PINNED_PARENT_FDS_PER_TX:
            return parent_key
        with _pinned_parent_fds_lock:
            if _global_pinned_parent_fds >= _MAX_PINNED_PARENT_FDS_GLOBAL:
                return parent_key
            _global_pinned_parent_fds += 1
        reserved_slot = True
        flags = (
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(open_target, flags)
        except OSError:
            with _pinned_parent_fds_lock:
                _global_pinned_parent_fds = max(0, _global_pinned_parent_fds - 1)
            return parent_key
        try:
            fd_st = os.fstat(fd)
            if (fd_st.st_dev, fd_st.st_ino) == parent_key:
                self._parent_fds[parent_key] = fd
                reserved_slot = False
            else:
                os.close(fd)
        except OSError as err:
            logger.debug(
                "Failed inspecting pinned transaction directory fd %d for %s: %s",
                fd,
                open_target,
                err,
            )
            try:
                os.close(fd)
            except OSError as close_err:
                logger.debug("Failed closing unverified directory fd %d: %s", fd, close_err)
        finally:
            if reserved_slot:
                with _pinned_parent_fds_lock:
                    _global_pinned_parent_fds = max(0, _global_pinned_parent_fds - 1)
        return parent_key

    def _record_missing_parents(
        self,
        root_path: Path,
        root_res_path: Path,
        ancestors: tuple[_DirIdentity, ...],
        missing: list[Path],
    ) -> None:
        prefix: list[Path] = []
        for missing_path in missing:
            prefix.append(missing_path)
            self._new_parents.add(missing_path)
            if self._durable_journal is not None:
                self._durable_journal.record_new_parent(missing_path, root_path)
            self._new_parent_boundaries.setdefault(
                missing_path,
                _PathBoundary(
                    root=root_path,
                    root_resolved=root_res_path,
                    root_resolved_str=str(root_res_path),
                    ancestors=ancestors,
                    missing_ancestors=tuple(prefix),
                ),
            )

    def _capture_anchor_for_missing(self, start: Path) -> tuple[_DirIdentity, Path, list[Path]]:
        """Walk up from a missing path to its deepest existing ancestor directory."""
        missing_rev: list[Path] = []
        curr = start
        while True:
            try:
                st = os.lstat(curr)
                break
            except FileNotFoundError:
                missing_rev.append(curr)
                parent = curr.parent
                if parent == curr:
                    raise
                curr = parent
        curr_str = str(curr)
        anchor_res = Path(os.path.realpath(curr_str))
        if stat.S_ISLNK(st.st_mode):
            target_st = os.stat(curr_str)
            if not stat.S_ISDIR(target_st.st_mode):
                raise ValueError(f"Destination ancestor {curr} is not a directory")
            ident = _DirIdentity(
                path=curr,
                path_str=curr_str,
                mode_type=stat.S_IFLNK,
                dev=st.st_dev,
                ino=st.st_ino,
                is_symlink=True,
                target_dev=target_st.st_dev,
                target_ino=target_st.st_ino,
                resolved=anchor_res,
            )
        else:
            ident = _DirIdentity(
                path=curr,
                path_str=curr_str,
                mode_type=stat.S_IFMT(st.st_mode),
                dev=st.st_dev,
                ino=st.st_ino,
            )
        missing_rev.reverse()
        return ident, anchor_res, missing_rev

    def _capture_boundary(
        self,
        path: Path,
        path_str: str,
        root: Path | None,
        *,
        record_new_parents: bool = True,
    ) -> tuple[_PathBoundary, bool]:
        """Verify live parent-chain containment and snapshot ancestor identities.

        Returns (boundary, parent_exists) where parent_exists is True if path.parent
        currently exists as a directory (or symlink to an in-root directory).
        """
        if root is None:
            ident, anchor_res, missing = self._capture_anchor_for_missing(path.parent)
            if ident.mode_type == stat.S_IFDIR and ident.path in self._new_parents:
                self._observed_new_parent_identities.setdefault(ident.path, ident)
            ancestors = (ident,)
            anchor_res_str = str(anchor_res)
            if missing:
                if record_new_parents:
                    self._record_missing_parents(ident.path, anchor_res, ancestors, missing)
                return (
                    _PathBoundary(
                        root=ident.path,
                        root_resolved=anchor_res,
                        root_resolved_str=anchor_res_str,
                        ancestors=ancestors,
                        missing_ancestors=tuple(missing),
                    ),
                    False,
                )
            parent_exists = ident.mode_type == stat.S_IFDIR or (
                ident.is_symlink and ident.target_ino is not None
            )
            return (
                _PathBoundary(
                    root=ident.path,
                    root_resolved=anchor_res,
                    root_resolved_str=anchor_res_str,
                    ancestors=ancestors,
                ),
                parent_exists,
            )

        root_str = os.path.abspath(root)
        sep = os.sep
        if path_str != root_str:
            slash_pos = path_str.rfind(sep)
            parent_str = sep if slash_pos == 0 else path_str[:slash_pos]
            cached_boundary = self._parent_boundaries.get((parent_str, root_str))
            if cached_boundary is not None:
                all_match = True
                for anc in cached_boundary.ancestors:
                    if anc.is_symlink:
                        all_match = False
                        break
                    try:
                        st = os.lstat(anc.path_str)
                    except OSError:
                        all_match = False
                        break
                    if stat.S_IFMT(st.st_mode) != anc.mode_type or (st.st_dev, st.st_ino) != (
                        anc.dev,
                        anc.ino,
                    ):
                        all_match = False
                        break
                if all_match:
                    return cached_boundary, True

        root_path = Path(root_str)
        if path_str == root_str:
            if not path.parent.resolve().is_relative_to(root_path.resolve()):
                raise ValueError(f"Destination {path} is outside root {root_path}")
            ident, anchor_res, missing = self._capture_anchor_for_missing(path.parent)
            ancestors = (ident,)
            if missing and record_new_parents:
                self._record_missing_parents(ident.path, anchor_res, ancestors, missing)
            return (
                _PathBoundary(
                    root=ident.path,
                    root_resolved=anchor_res,
                    root_resolved_str=str(anchor_res),
                    ancestors=ancestors,
                    missing_ancestors=tuple(missing),
                ),
                not missing,
            )

        if root_str == sep:
            if not path_str.startswith(sep):
                raise ValueError(f"Destination {path} is outside root {root_path}")
            rel_tail = path_str[1:]
        elif path_str.startswith(root_str + sep):
            rel_tail = path_str[len(root_str) + 1 :]
        else:
            raise ValueError(f"Destination {path} is outside root {root_path}")

        try:
            root_st = os.lstat(root_str)
        except FileNotFoundError:
            if not path.parent.resolve().is_relative_to(root_path.resolve()):
                raise ValueError(f"Destination {path} is outside root {root_path}")
            anchor_ident, anchor_res, missing = self._capture_anchor_for_missing(path.parent)
            ancestors = (anchor_ident,)
            if missing and record_new_parents:
                self._record_missing_parents(anchor_ident.path, anchor_res, ancestors, missing)
            return (
                _PathBoundary(
                    root=anchor_ident.path,
                    root_resolved=anchor_res,
                    root_resolved_str=str(anchor_res),
                    ancestors=ancestors,
                    missing_ancestors=tuple(missing),
                ),
                False,
            )

        if stat.S_ISLNK(root_st.st_mode):
            root_target_st = os.stat(root_str)
            if not stat.S_ISDIR(root_target_st.st_mode):
                raise ValueError(f"Destination root {root_path} is not a directory")
            root_res_str = os.path.realpath(root_str)
            root_res_path = Path(root_res_str)
            root_ident = _DirIdentity(
                path=root_path,
                path_str=root_str,
                mode_type=stat.S_IFLNK,
                dev=root_st.st_dev,
                ino=root_st.st_ino,
                is_symlink=True,
                target_dev=root_target_st.st_dev,
                target_ino=root_target_st.st_ino,
                resolved=root_res_path,
            )
        else:
            if not stat.S_ISDIR(root_st.st_mode):
                raise ValueError(f"Destination root {root_path} is not a directory")
            root_sig = (root_st.st_mode, root_st.st_dev, root_st.st_ino)
            cached = self._root_resolved_cache.get(root_str)
            if cached is not None and cached[0] == root_sig:
                root_res_path = cached[1]
                root_res_str = str(root_res_path)
            else:
                root_res_str = os.path.realpath(root_str)
                root_res_path = Path(root_res_str)
                self._root_resolved_cache[root_str] = (root_sig, root_res_path)
            root_ident = _DirIdentity(
                path=root_path,
                path_str=root_str,
                mode_type=stat.S_IFDIR,
                dev=root_st.st_dev,
                ino=root_st.st_ino,
            )

        slash_idx = rel_tail.rfind(sep)
        if slash_idx == -1:
            boundary = _PathBoundary(
                root=root_path,
                root_resolved=root_res_path,
                root_resolved_str=root_res_str,
                ancestors=(root_ident,),
            )
            self._parent_boundaries[(root_str, root_str)] = boundary
            return boundary, True

        parent_rel_parts = rel_tail[:slash_idx].split(sep)
        base_prefix = "" if root_str == sep else root_str
        curr_str = root_str
        ancestors_list: list[_DirIdentity] = [root_ident]
        for idx, part in enumerate(parent_rel_parts):
            curr_str = f"{base_prefix}{sep}{part}" if idx == 0 else f"{curr_str}{sep}{part}"
            curr_path = Path(curr_str)
            try:
                st = os.lstat(curr_str)
            except FileNotFoundError:
                missing_list = [curr_path]
                missing_str = curr_str
                for rem_part in parent_rel_parts[idx + 1 :]:
                    missing_str = f"{missing_str}{sep}{rem_part}"
                    missing_list.append(Path(missing_str))
                ancestors_tuple = tuple(ancestors_list)
                if record_new_parents:
                    self._record_missing_parents(
                        root_path, root_res_path, ancestors_tuple, missing_list
                    )
                return (
                    _PathBoundary(
                        root=root_path,
                        root_resolved=root_res_path,
                        root_resolved_str=root_res_str,
                        ancestors=ancestors_tuple,
                        missing_ancestors=tuple(missing_list),
                    ),
                    False,
                )
            if stat.S_ISLNK(st.st_mode):
                if not path.parent.resolve().is_relative_to(root_res_path):
                    raise ValueError(f"Destination {path} is outside root {root_path}")
                curr_res = Path(os.path.realpath(curr_str))
                if not curr_res.is_relative_to(root_res_path):
                    raise ValueError(f"Destination {path} is outside root {root_path}")
                try:
                    target_st = os.stat(curr_str)
                except FileNotFoundError:
                    ancestors_list.append(
                        _DirIdentity(
                            path=curr_path,
                            path_str=curr_str,
                            mode_type=stat.S_IFLNK,
                            dev=st.st_dev,
                            ino=st.st_ino,
                            is_symlink=True,
                            resolved=curr_res,
                        )
                    )
                    missing_list = []
                    missing_str = curr_str
                    for rem_part in parent_rel_parts[idx + 1 :]:
                        missing_str = f"{missing_str}{sep}{rem_part}"
                        missing_list.append(Path(missing_str))
                    ancestors_tuple = tuple(ancestors_list)
                    if missing_list and record_new_parents:
                        self._record_missing_parents(
                            root_path, root_res_path, ancestors_tuple, missing_list
                        )
                    return (
                        _PathBoundary(
                            root=root_path,
                            root_resolved=root_res_path,
                            root_resolved_str=root_res_str,
                            ancestors=ancestors_tuple,
                            missing_ancestors=tuple(missing_list),
                        ),
                        False,
                    )
                ancestors_list.append(
                    _DirIdentity(
                        path=curr_path,
                        path_str=curr_str,
                        mode_type=stat.S_IFLNK,
                        dev=st.st_dev,
                        ino=st.st_ino,
                        is_symlink=True,
                        target_dev=target_st.st_dev,
                        target_ino=target_st.st_ino,
                        resolved=curr_res,
                    )
                )
                if not stat.S_ISDIR(target_st.st_mode):
                    return (
                        _PathBoundary(
                            root=root_path,
                            root_resolved=root_res_path,
                            root_resolved_str=root_res_str,
                            ancestors=tuple(ancestors_list),
                        ),
                        False,
                    )
                continue
            if not stat.S_ISDIR(st.st_mode):
                ancestors_list.append(
                    _DirIdentity(
                        path=curr_path,
                        path_str=curr_str,
                        mode_type=stat.S_IFMT(st.st_mode),
                        dev=st.st_dev,
                        ino=st.st_ino,
                    )
                )
                return (
                    _PathBoundary(
                        root=root_path,
                        root_resolved=root_res_path,
                        root_resolved_str=root_res_str,
                        ancestors=tuple(ancestors_list),
                    ),
                    False,
                )
            dir_ident = _DirIdentity(
                path=curr_path,
                path_str=curr_str,
                mode_type=stat.S_IFDIR,
                dev=st.st_dev,
                ino=st.st_ino,
            )
            if curr_path in self._new_parents:
                self._observed_new_parent_identities.setdefault(curr_path, dir_ident)
            ancestors_list.append(dir_ident)

        boundary = _PathBoundary(
            root=root_path,
            root_resolved=root_res_path,
            root_resolved_str=root_res_str,
            ancestors=tuple(ancestors_list),
        )
        self._parent_boundaries[(curr_str, root_str)] = boundary
        return boundary, True

    @staticmethod
    def _verify_dir_identity(
        ident: _DirIdentity,
        root_resolved: Path,
        *,
        is_root: bool,
        root_resolved_str: str | None = None,
        verified_roots: set[tuple[str, int, int, int, str]] | None = None,
    ) -> str | None:
        label = "root" if is_root else "ancestor directory"
        try:
            st = os.lstat(ident.path_str)
        except OSError as err:
            return f"{label} {ident.path} is missing or relocated ({err})"
        mode_type = stat.S_IFMT(st.st_mode)
        if mode_type != ident.mode_type or (st.st_dev, st.st_ino) != (
            ident.dev,
            ident.ino,
        ):
            return f"{label} {ident.path} was replaced or relocated"
        if ident.is_symlink:
            try:
                cur_res = Path(os.path.realpath(ident.path_str))
            except OSError as err:
                return f"{label} symlink {ident.path} could not be resolved ({err})"
            if ident.resolved is not None and cur_res != ident.resolved:
                return f"{label} symlink {ident.path} was retargeted to {cur_res}"
            if not is_root and not cur_res.is_relative_to(root_resolved):
                return f"{label} symlink {ident.path} escapes root"
            if ident.target_dev is None or ident.target_ino is None:
                try:
                    target_st = os.stat(ident.path_str)
                except FileNotFoundError:
                    target_st = None
                except OSError as err:
                    return f"{label} symlink {ident.path} target is inaccessible ({err})"
                if target_st is not None and not stat.S_ISDIR(target_st.st_mode):
                    return f"{label} symlink {ident.path} target is not a directory"
            else:
                try:
                    target_st = os.stat(ident.path_str)
                except OSError as err:
                    return f"{label} symlink {ident.path} target is inaccessible ({err})"
                if not stat.S_ISDIR(target_st.st_mode) or (
                    target_st.st_dev,
                    target_st.st_ino,
                ) != (ident.target_dev, ident.target_ino):
                    return f"{label} symlink {ident.path} target was replaced"
        if is_root:
            expected_str = (
                root_resolved_str if root_resolved_str is not None else str(root_resolved)
            )
            root_key = (ident.path_str, mode_type, st.st_dev, st.st_ino, expected_str)
            if verified_roots is None or root_key not in verified_roots:
                try:
                    cur_root_res_str = os.path.realpath(ident.path_str)
                except OSError as err:
                    return f"root {ident.path} could not be resolved ({err})"
                if cur_root_res_str != expected_str:
                    return (
                        f"root {ident.path} was relocated "
                        f"(resolved to {cur_root_res_str}, expected {expected_str})"
                    )
                if verified_roots is not None:
                    verified_roots.add(root_key)
        return None

    def _verify_boundary(
        self,
        boundary: _PathBoundary,
        *,
        verified_roots: set[tuple[str, int, int, int, str]] | None = None,
    ) -> str | None:
        """Verify root, recorded ancestors, and any newly created parents live."""
        if not boundary.ancestors:
            return f"missing boundary metadata for root {boundary.root}"
        root_err = self._verify_dir_identity(
            boundary.ancestors[0],
            boundary.root_resolved,
            is_root=True,
            root_resolved_str=boundary.root_resolved_str,
            verified_roots=verified_roots,
        )
        if root_err is not None:
            return root_err
        for ident in boundary.ancestors[1:]:
            anc_err = self._verify_dir_identity(ident, boundary.root_resolved, is_root=False)
            if anc_err is not None:
                return anc_err
        for missing_path in boundary.missing_ancestors:
            try:
                st = os.lstat(missing_path)
            except FileNotFoundError:
                break
            except OSError as err:
                return f"created directory {missing_path} is inaccessible ({err})"
            if stat.S_ISLNK(st.st_mode):
                return f"created directory {missing_path} was replaced by a symlink"
            if not stat.S_ISDIR(st.st_mode):
                return f"created path {missing_path} is not a directory"
            observed = self._observed_new_parent_identities.get(missing_path)
            if observed is not None and (
                stat.S_IFMT(st.st_mode) != observed.mode_type
                or (st.st_dev, st.st_ino) != (observed.dev, observed.ino)
            ):
                return f"created directory {missing_path} was replaced or relocated"
            try:
                resolved_missing = Path(os.path.realpath(missing_path))
            except OSError as err:
                return f"created directory {missing_path} could not be resolved ({err})"
            if not resolved_missing.is_relative_to(boundary.root_resolved):
                return f"created directory {missing_path} resolves outside root {boundary.root}"
        return None

    def _verify_saved_backup(
        self,
        saved_path: Path,
        expected_inode: tuple[int, int] | None,
        expected_mode_type: int | None,
        boundary: _PathBoundary | None,
        *,
        verified_roots: set[tuple[str, int, int, int, str]] | None = None,
    ) -> tuple[os.stat_result | None, str | None]:
        if boundary is not None:
            boundary_err = self._verify_boundary(boundary, verified_roots=verified_roots)
            if boundary_err is not None:
                return None, boundary_err
        try:
            st = os.lstat(saved_path)
        except OSError as err:
            return None, f"backup {saved_path} is missing or inaccessible ({err})"
        if expected_mode_type is not None and stat.S_IFMT(st.st_mode) != expected_mode_type:
            return None, f"backup {saved_path} type changed"
        if expected_inode is not None and (st.st_dev, st.st_ino) != expected_inode:
            return None, f"backup {saved_path} was replaced"
        return st, None

    def _locate_retained_backup(
        self,
        saved_path: Path,
        expected_inode: tuple[int, int] | None,
        parent_key: tuple[int, int] | None,
        boundary: _PathBoundary | None,
    ) -> Path | None:
        """Discover the actual current filesystem location of a retained backup."""
        if parent_key is not None and parent_key in self._parent_fds:
            fd = self._parent_fds[parent_key]
            try:
                current_parent = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                current_parent = ""
            if current_parent and not current_parent.endswith(" (deleted)"):
                candidate = Path(current_parent) / saved_path.name
                try:
                    st = os.lstat(candidate)
                    if expected_inode is None or (st.st_dev, st.st_ino) == expected_inode:
                        return candidate
                except OSError as err:
                    logger.debug(
                        "Pinned backup candidate %s could not be inspected: %s", candidate, err
                    )
        try:
            st = os.lstat(saved_path)
            if expected_inode is None or (st.st_dev, st.st_ino) == expected_inode:
                return saved_path
        except OSError as err:
            logger.debug("Recorded backup path %s could not be inspected: %s", saved_path, err)
        if boundary is not None and expected_inode is not None:
            search_roots: list[Path] = [boundary.root]
            if boundary.root.parent != boundary.root:
                search_roots.append(boundary.root.parent)
            visited = 0
            for search_root in search_roots:
                try:
                    root_st = os.lstat(search_root)
                    if not stat.S_ISDIR(root_st.st_mode):
                        continue
                except OSError:
                    continue
                for dirpath, dirnames, filenames in os.walk(search_root, followlinks=False):
                    visited += 1
                    if visited > _MAX_BACKUP_SEARCH_ENTRIES:
                        break
                    if (
                        search_root == boundary.root.parent
                        and Path(dirpath) == boundary.root.parent
                        and boundary.root.name in dirnames
                    ):
                        dirnames.remove(boundary.root.name)
                    if saved_path.name in filenames or saved_path.name in dirnames:
                        candidate = Path(dirpath) / saved_path.name
                        try:
                            st = os.lstat(candidate)
                            if (st.st_dev, st.st_ino) == expected_inode:
                                return candidate
                        except OSError as err:
                            logger.debug(
                                "Retained backup candidate %s could not be inspected: %s",
                                candidate,
                                err,
                            )
                    visited += len(filenames)
                    if visited > _MAX_BACKUP_SEARCH_ENTRIES:
                        break
        return None

    def _format_entry_backups(self, entry: _PreservedPath) -> str:
        locations: list[str] = []
        if entry.backup is not None:
            actual = self._locate_retained_backup(
                entry.backup,
                entry.backup_inode,
                entry.backup_parent_key,
                entry.backup_boundary,
            )
            locations.append(str(actual if actual is not None else entry.backup))
        if entry.content_backup is not None:
            actual_cb = self._locate_retained_backup(
                entry.content_backup,
                entry.content_backup_inode,
                entry.content_backup_parent_key,
                entry.content_backup_boundary,
            )
            locations.append(str(actual_cb if actual_cb is not None else entry.content_backup))
        if not locations:
            return "no backup"
        return "backup " + ", ".join(locations)

    @staticmethod
    def _refresh_boundary_under_dir(
        boundary: _PathBoundary, restored_dir: Path
    ) -> _PathBoundary | None:
        if not boundary.ancestors or not any(
            anc.path == restored_dir or anc.path.is_relative_to(restored_dir)
            for anc in boundary.ancestors
        ):
            return None
        updated_ancestors: list[_DirIdentity] = []
        for anc in boundary.ancestors:
            if anc.path == restored_dir or anc.path.is_relative_to(restored_dir):
                try:
                    st = os.lstat(anc.path)
                except OSError:
                    return None
                if stat.S_IFMT(st.st_mode) != anc.mode_type:
                    return None
                if anc.is_symlink:
                    try:
                        target_st = os.stat(anc.path)
                        cur_res = Path(os.path.realpath(anc.path))
                    except OSError:
                        return None
                    if not stat.S_ISDIR(target_st.st_mode) or not cur_res.is_relative_to(
                        boundary.root_resolved
                    ):
                        return None
                    updated_ancestors.append(
                        _DirIdentity(
                            path=anc.path,
                            path_str=anc.path_str,
                            mode_type=stat.S_IFLNK,
                            dev=st.st_dev,
                            ino=st.st_ino,
                            is_symlink=True,
                            target_dev=target_st.st_dev,
                            target_ino=target_st.st_ino,
                            resolved=cur_res,
                        )
                    )
                else:
                    updated_ancestors.append(
                        _DirIdentity(
                            path=anc.path,
                            path_str=anc.path_str,
                            mode_type=stat.S_IFMT(st.st_mode),
                            dev=st.st_dev,
                            ino=st.st_ino,
                        )
                    )
            else:
                updated_ancestors.append(anc)
        return _PathBoundary(
            root=boundary.root,
            root_resolved=boundary.root_resolved,
            root_resolved_str=boundary.root_resolved_str,
            ancestors=tuple(updated_ancestors),
            missing_ancestors=boundary.missing_ancestors,
        )

    def _refresh_descendant_boundaries_after_dir_restore(
        self, restored_dir: Path, restored_inode: tuple[int, int] | None
    ) -> None:
        """Update expected ancestor identities under a directory restored from a copy backup."""
        try:
            restored_st = os.lstat(restored_dir)
        except OSError:
            return
        if not stat.S_ISDIR(restored_st.st_mode):
            return
        if (
            restored_inode is not None
            and (
                restored_st.st_dev,
                restored_st.st_ino,
            )
            != restored_inode
        ):
            return
        for other in self._paths.values():
            boundary = other.dest_boundary
            if boundary is None:
                continue
            refreshed = self._refresh_boundary_under_dir(boundary, restored_dir)
            if refreshed is not None:
                other.dest_boundary = refreshed
        for parent_path, new_boundary in list(self._new_parent_boundaries.items()):
            refreshed = self._refresh_boundary_under_dir(new_boundary, restored_dir)
            if refreshed is not None:
                self._new_parent_boundaries[parent_path] = refreshed
        for obs_path in list(self._observed_new_parent_identities):
            if obs_path == restored_dir or obs_path.is_relative_to(restored_dir):
                try:
                    obs_st = os.lstat(obs_path)
                except FileNotFoundError:
                    self._observed_new_parent_identities.pop(obs_path, None)
                    continue
                except OSError:
                    continue
                if stat.S_ISDIR(obs_st.st_mode):
                    self._observed_new_parent_identities[obs_path] = _DirIdentity(
                        path=obs_path,
                        path_str=str(obs_path),
                        mode_type=stat.S_IFDIR,
                        dev=obs_st.st_dev,
                        ino=obs_st.st_ino,
                    )

    def _prune_new_parents_under_removed_dir(self, removed_dir: Path) -> None:
        """Drop recorded new-parent entries already removed as part of a rolled-back directory."""
        for parent_path in list(self._new_parents):
            if parent_path == removed_dir or parent_path.is_relative_to(removed_dir):
                self._new_parents.discard(parent_path)
                self._new_parent_boundaries.pop(parent_path, None)
                self._observed_new_parent_identities.pop(parent_path, None)
                for tracked_dirs in self._tracked_verified_dirs:
                    tracked_dirs.discard(parent_path)

    def record_cleanup_parents(self, parents_to_clean: set[tuple[Path, Path]]) -> None:
        """Register empty parent directories for verified cleanup on transaction commit."""
        for parent_dir, root_dir in parents_to_clean:
            parent_str = os.path.abspath(parent_dir)
            root_str = os.path.abspath(root_dir)
            parent_abs = Path(parent_str)
            root_abs = Path(root_str)
            self._cleanup_parents.add((parent_abs, root_abs))
            str_key = (parent_str, root_str)
            if str_key not in self._cleanup_parent_boundaries:
                existing = self._parent_boundaries.get(str_key)
                if existing is not None:
                    self._cleanup_parent_boundaries[str_key] = existing
                else:
                    probe = parent_abs / ".dmm_cleanup_probe"
                    boundary, _ = self._capture_boundary(
                        probe, str(probe), root_abs, record_new_parents=False
                    )
                    self._cleanup_parent_boundaries[str_key] = boundary

    def _relocate_descendant_backups(
        self, directory_path: Path, target_parent: Path, target_boundary: _PathBoundary
    ) -> None:
        """Verify descendants and move earlier rollback backups inside directory_path."""
        target_err = self._verify_boundary(target_boundary)
        if target_err is not None:
            raise RuntimeError(f"Cannot relocate backups into {target_parent}: {target_err}")
        for entry in self._paths.values():
            if entry.path.is_relative_to(directory_path) and entry.dest_boundary is not None:
                dest_err = self._verify_boundary(entry.dest_boundary)
                if dest_err is not None:
                    raise RuntimeError(
                        f"Cannot snapshot directory {directory_path}: descendant {entry.path} "
                        f"({self._format_entry_backups(entry)}): {dest_err}"
                    )
        target_parent_key = self._pin_parent_dir(target_boundary)
        for entry in self._paths.values():
            if entry.backup is not None and entry.backup.is_relative_to(directory_path):
                _, err = self._verify_saved_backup(
                    entry.backup,
                    entry.backup_inode,
                    entry.backup_mode_type,
                    entry.backup_boundary,
                )
                if err is not None:
                    actual = self._locate_retained_backup(
                        entry.backup,
                        entry.backup_inode,
                        entry.backup_parent_key,
                        entry.backup_boundary,
                    )
                    raise RuntimeError(
                        f"Cannot relocate backup for {entry.path} "
                        f"(retained backup {actual or entry.backup}): {err}"
                    )
                relocated = target_parent / f".dmm_rollback_{uuid.uuid4().hex}"
                entry.backup.rename(relocated)
                entry.backup = relocated
                entry.backup_boundary = target_boundary
                entry.backup_parent_key = target_parent_key
            if entry.content_backup is not None and entry.content_backup.is_relative_to(
                directory_path
            ):
                _, err = self._verify_saved_backup(
                    entry.content_backup,
                    entry.content_backup_inode,
                    stat.S_IFREG,
                    entry.content_backup_boundary,
                )
                if err is not None:
                    actual_cb = self._locate_retained_backup(
                        entry.content_backup,
                        entry.content_backup_inode,
                        entry.content_backup_parent_key,
                        entry.content_backup_boundary,
                    )
                    raise RuntimeError(
                        f"Cannot relocate content backup for {entry.path} "
                        f"(retained backup {actual_cb or entry.content_backup}): {err}"
                    )
                relocated_cb = target_parent / f".dmm_rollback_{uuid.uuid4().hex}"
                entry.content_backup.rename(relocated_cb)
                entry.content_backup = relocated_cb
                entry.content_backup_boundary = target_boundary
                entry.content_backup_parent_key = target_parent_key

    def preserve(
        self,
        path: Path,
        root: Path | None = None,
        *,
        unlink_only: bool = False,
        verified_dirs: set[Path] | None = None,
        require_published_match: bool = False,
    ) -> None:
        """Snapshot a path once, validating a supplied destination boundary."""
        path_str = os.path.abspath(path)
        path = Path(path_str)
        if verified_dirs is not None and all(
            tracked is not verified_dirs for tracked in self._tracked_verified_dirs
        ):
            self._tracked_verified_dirs.append(verified_dirs)
        under_preserved_dir = bool(
            self._preserved_dirs and any(parent in self._preserved_dirs for parent in path.parents)
        )
        dest_boundary, parent_exists = self._capture_boundary(
            path,
            path_str,
            root,
            record_new_parents=not under_preserved_dir,
        )
        if root is not None and not parent_exists and verified_dirs is not None:
            verified_dirs.discard(path.parent)
        if path in self._paths:
            entry = self._paths[path]
            if require_published_match:
                entry.require_published_match = True
            if (
                not unlink_only
                and entry.inode is not None
                and entry.content_backup is None
                and entry.backup is not None
            ):
                _, backup_err = self._verify_saved_backup(
                    entry.backup,
                    entry.backup_inode,
                    entry.backup_mode_type,
                    entry.backup_boundary,
                )
                if backup_err is not None:
                    actual = self._locate_retained_backup(
                        entry.backup,
                        entry.backup_inode,
                        entry.backup_parent_key,
                        entry.backup_boundary,
                    )
                    raise RuntimeError(
                        f"Cannot upgrade snapshot for {entry.path} "
                        f"(retained backup {actual or entry.backup}): {backup_err}"
                    )
                content_backup = entry.backup.with_name(f".dmm_rollback_{uuid.uuid4().hex}")
                upgraded = False
                try:
                    shutil.copy2(entry.backup, content_backup)
                    cb_st = os.lstat(content_backup)
                    entry.content_backup = content_backup
                    entry.content_backup_inode = (cb_st.st_dev, cb_st.st_ino)
                    entry.content_backup_boundary = entry.backup_boundary
                    entry.content_backup_parent_key = entry.backup_parent_key
                    if self._durable_journal is not None:
                        try:
                            _fsync_file(content_backup)
                        except OSError as err:
                            logger.debug(
                                "Failed syncing content backup %s: %s", content_backup, err
                            )
                        fsync_directory(content_backup.parent)
                        self._durable_journal.update_entry_content_backup(
                            entry.path, content_backup, entry.content_backup_inode
                        )
                    upgraded = True
                finally:
                    if not upgraded and (
                        entry.backup_boundary is None
                        or self._verify_boundary(entry.backup_boundary) is None
                    ):
                        content_backup.unlink(missing_ok=True)
            return
        if under_preserved_dir:
            return

        if not parent_exists:
            self._paths[path] = _PreservedPath(
                path,
                None,
                False,
                None,
                None,
                dest_boundary=dest_boundary,
                require_published_match=require_published_match,
            )
            self._sync_durable_backup_and_journal(
                path=path,
                backup=None,
                backup_inode=None,
                backup_mode_type=None,
                content_backup=None,
                content_backup_inode=None,
                directory=False,
                renamed_dir_backup=False,
                dest_boundary=dest_boundary,
            )
            return

        try:
            info = os.lstat(path_str)
        except FileNotFoundError:
            self._paths[path] = _PreservedPath(
                path,
                None,
                False,
                None,
                None,
                dest_boundary=dest_boundary,
                require_published_match=require_published_match,
            )
            self._sync_durable_backup_and_journal(
                path=path,
                backup=None,
                backup_inode=None,
                backup_mode_type=None,
                content_backup=None,
                content_backup_inode=None,
                directory=False,
                renamed_dir_backup=False,
                dest_boundary=dest_boundary,
            )
            return

        parent = path.parent
        backup: Path | None = None
        content_backup: Path | None = None
        inode: tuple[int, int] | None = None
        backup_inode: tuple[int, int] | None = None
        backup_mode_type: int | None = None
        content_backup_inode: tuple[int, int] | None = None
        is_symlink = stat.S_ISLNK(info.st_mode)
        directory = stat.S_ISDIR(info.st_mode)

        if directory:
            # A later tree snapshot must not absorb older descendant backups.
            self._relocate_descendant_backups(path, parent, dest_boundary)
        backup = parent / f".dmm_rollback_{uuid.uuid4().hex}"
        preserved = False
        try:
            if is_symlink:
                backup.symlink_to(os.readlink(path_str))
                backup_st = os.lstat(backup)
                backup_inode = (backup_st.st_dev, backup_st.st_ino)
                backup_mode_type = stat.S_IFMT(backup_st.st_mode)
                preserved = True
            elif directory:
                self._current_copy_tree_root = path
                try:
                    shutil.copytree(path, backup, symlinks=True, copy_function=self._copy_tree_file)
                finally:
                    self._current_copy_tree_root = None
                backup_st = os.lstat(backup)
                backup_inode = (backup_st.st_dev, backup_st.st_ino)
                backup_mode_type = stat.S_IFMT(backup_st.st_mode)
                preserved = True
            else:
                try:
                    if info.st_nlink > 1 or unlink_only:
                        # Retain the original inode; only copy pristine bytes when
                        # callers may edit the target file in place.
                        if not unlink_only:
                            content_backup = parent / f".dmm_rollback_{uuid.uuid4().hex}"
                            shutil.copy2(path, content_backup)
                            cb_st = os.lstat(content_backup)
                            content_backup_inode = (cb_st.st_dev, cb_st.st_ino)
                        try:
                            os.link(path, backup)
                            inode = (info.st_dev, info.st_ino)
                            backup_inode = (info.st_dev, info.st_ino)
                            backup_mode_type = stat.S_IFMT(info.st_mode)
                        except OSError as link_err:
                            if link_err.errno not in _HARDLINK_FALLBACK_ERRNOS:
                                raise
                            if content_backup is not None:
                                content_backup.rename(backup)
                                backup_inode = content_backup_inode
                                backup_mode_type = stat.S_IFREG
                                content_backup = None
                                content_backup_inode = None
                            else:
                                shutil.copy2(path, backup)
                                backup_st = os.lstat(backup)
                                backup_inode = (backup_st.st_dev, backup_st.st_ino)
                                backup_mode_type = stat.S_IFMT(backup_st.st_mode)
                    else:
                        shutil.copy2(path, backup)
                        backup_st = os.lstat(backup)
                        backup_inode = (backup_st.st_dev, backup_st.st_ino)
                        backup_mode_type = stat.S_IFMT(backup_st.st_mode)
                    preserved = True
                except FileNotFoundError:
                    # Entry was absent or unlinked concurrently before snapshot
                    if content_backup is not None and self._verify_boundary(dest_boundary) is None:
                        self._remove(content_backup)
                    backup = None
                    content_backup = None
                    backup_inode = None
                    backup_mode_type = None
                    content_backup_inode = None
                    preserved = True
        finally:
            if not preserved and self._verify_boundary(dest_boundary) is None:
                self._remove(backup)
                if content_backup is not None:
                    self._remove(content_backup)
        parent_key = (
            self._pin_parent_dir(dest_boundary)
            if backup is not None or content_backup is not None
            else None
        )
        self._paths[path] = _PreservedPath(
            path,
            backup,
            directory,
            inode,
            content_backup,
            dest_boundary=dest_boundary,
            backup_boundary=dest_boundary if backup is not None else None,
            backup_inode=backup_inode,
            backup_mode_type=backup_mode_type,
            backup_parent_key=parent_key if backup is not None else None,
            content_backup_boundary=dest_boundary if content_backup is not None else None,
            content_backup_inode=content_backup_inode,
            content_backup_parent_key=parent_key if content_backup is not None else None,
            renamed_dir_backup=False,
        )
        self._sync_durable_backup_and_journal(
            path=path,
            backup=backup,
            backup_inode=backup_inode,
            backup_mode_type=backup_mode_type,
            content_backup=content_backup,
            content_backup_inode=content_backup_inode,
            directory=directory,
            renamed_dir_backup=False,
            dest_boundary=dest_boundary,
        )
        if directory:
            self._preserved_dirs.add(path)

    def preserve_replace_dir(self, path: Path, root: Path | None = None) -> bool:
        """Atomically rename an existing directory into a deferred rollback backup.

        Returns True if this call moved path out of place into a transaction backup
        (deferred deletion on commit; O(1) rename-back on rollback). Returns False
        if path was absent, already preserved earlier in this transaction, or not a
        regular directory.
        """
        path_str = os.path.abspath(path)
        path = Path(path_str)
        under_preserved_dir = bool(
            self._preserved_dirs and any(parent in self._preserved_dirs for parent in path.parents)
        )
        dest_boundary, parent_exists = self._capture_boundary(
            path,
            path_str,
            root,
            record_new_parents=not under_preserved_dir,
        )
        if path in self._paths or under_preserved_dir:
            return False

        if not parent_exists:
            self._paths[path] = _PreservedPath(
                path, None, True, None, None, dest_boundary=dest_boundary
            )
            self._preserved_dirs.add(path)
            return False

        try:
            info = os.lstat(path_str)
        except FileNotFoundError:
            self._paths[path] = _PreservedPath(
                path, None, True, None, None, dest_boundary=dest_boundary
            )
            self._preserved_dirs.add(path)
            return False

        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            self.preserve(path, root, unlink_only=True)
            return False

        parent = path.parent
        self._relocate_descendant_backups(path, parent, dest_boundary)
        backup = parent / f".dmm_rollback_{uuid.uuid4().hex}"
        path.rename(backup)
        parent_key = self._pin_parent_dir(dest_boundary)
        self._paths[path] = _PreservedPath(
            path,
            backup,
            True,
            None,
            None,
            dest_boundary=dest_boundary,
            backup_boundary=dest_boundary,
            backup_inode=(info.st_dev, info.st_ino),
            backup_mode_type=stat.S_IFDIR,
            backup_parent_key=parent_key,
            renamed_dir_backup=True,
        )
        self._sync_durable_backup_and_journal(
            path=path,
            backup=backup,
            backup_inode=(info.st_dev, info.st_ino),
            backup_mode_type=stat.S_IFDIR,
            content_backup=None,
            content_backup_inode=None,
            directory=True,
            renamed_dir_backup=True,
            dest_boundary=dest_boundary,
        )
        self._preserved_dirs.add(path)
        return True

    def _copy_tree_file(self, source: str, destination: str) -> str:
        info = os.stat(source)
        self._tree_sources.setdefault(
            (info.st_dev, info.st_ino), (Path(source), self._current_copy_tree_root)
        )
        return shutil.copy2(source, destination)

    @staticmethod
    def _remove(path: Path | None) -> None:
        if path is None:
            return
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return
        if stat.S_ISDIR(st.st_mode):
            safe_rmtree(path)
        else:
            path.unlink(missing_ok=True)

    def _verify_tree_source(self, source: Path, tree_root: Path | None) -> tuple[bool, str | None]:
        if tree_root is not None and tree_root in self._paths:
            tree_entry = self._paths[tree_root]
            if tree_entry.dest_boundary is not None:
                tree_err = self._verify_boundary(tree_entry.dest_boundary)
                if tree_err is not None:
                    return False, tree_err
            try:
                tree_st = os.lstat(tree_root)
            except OSError as err:
                return False, f"preserved directory {tree_root} is inaccessible ({err})"
            if stat.S_ISLNK(tree_st.st_mode) or not stat.S_ISDIR(tree_st.st_mode):
                return False, f"preserved directory {tree_root} was replaced by symlink or file"
            if (
                tree_entry.restored_dir_inode is not None
                and (
                    tree_st.st_dev,
                    tree_st.st_ino,
                )
                != tree_entry.restored_dir_inode
            ):
                return False, f"preserved directory {tree_root} was replaced or relocated"
            if tree_entry.dest_boundary is not None:
                try:
                    tree_res = Path(os.path.realpath(tree_root))
                except OSError as err:
                    return False, f"preserved directory {tree_root} could not be resolved ({err})"
                if not tree_res.is_relative_to(tree_entry.dest_boundary.root_resolved):
                    return (
                        False,
                        f"preserved directory {tree_root} escapes root "
                        f"{tree_entry.dest_boundary.root}",
                    )
            try:
                rel = source.relative_to(tree_root)
            except ValueError:
                return False, f"tree source {source} is outside preserved directory {tree_root}"
            curr = tree_root
            for part in rel.parts[:-1]:
                curr = curr / part
                try:
                    st = os.lstat(curr)
                except OSError as err:
                    return False, f"tree source parent {curr} is inaccessible ({err})"
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                    return (
                        False,
                        f"tree source parent {curr} was replaced by symlink or non-directory",
                    )
        try:
            src_st = os.lstat(source)
        except FileNotFoundError:
            return False, None
        except OSError as err:
            return False, f"tree source {source} is inaccessible ({err})"
        if not stat.S_ISREG(src_st.st_mode):
            return False, f"tree source {source} is not a regular file"
        return True, None

    def _cleanup_transaction_parents(
        self,
        errors: list[str],
        verified_roots: set[tuple[str, int, int, int, str]] | None = None,
    ) -> set[Path]:
        """Remove recorded empty parent directories after verifying root and ancestor identities."""
        removed: set[Path] = set()
        if not self._cleanup_parents:
            return removed
        unsafe_stopped: set[Path] = set()
        ordered_parents = sorted(
            self._cleanup_parents, key=lambda pair: len(pair[0].parts), reverse=True
        )
        for parent_dir, root_dir in ordered_parents:
            parent_str = os.path.abspath(parent_dir)
            root_str = os.path.abspath(root_dir)
            str_key = (parent_str, root_str)
            boundary = self._cleanup_parent_boundaries.get(str_key)
            if boundary is None:
                boundary = self._parent_boundaries.get(str_key)
            if boundary is None or not boundary.ancestors:
                errors.append(f"cleanup parent {parent_str}: missing verified root boundary")
                continue
            root_err = self._verify_dir_identity(
                boundary.ancestors[0],
                boundary.root_resolved,
                is_root=True,
                root_resolved_str=boundary.root_resolved_str,
                verified_roots=verified_roots,
            )
            if root_err is not None:
                errors.append(f"cleanup parent {parent_str}: {root_err}")
                continue
            for idx in range(len(boundary.ancestors) - 1, 0, -1):
                curr_ident = boundary.ancestors[idx]
                curr = curr_ident.path
                if curr in removed:
                    continue
                if curr in unsafe_stopped:
                    break
                ancestor_failed = False
                ancestor_already_removed = False
                for anc_ident in boundary.ancestors[1:idx]:
                    if anc_ident.path in removed:
                        ancestor_already_removed = True
                        break
                    try:
                        os.lstat(anc_ident.path_str)
                    except FileNotFoundError:
                        # A concurrent sibling worker already pruned this empty ancestor.
                        removed.add(anc_ident.path)
                        removed.add(curr)
                        ancestor_already_removed = True
                        break
                    except OSError as err:
                        errors.append(f"cleanup parent {curr}: {err}")
                        unsafe_stopped.add(curr)
                        ancestor_failed = True
                        break
                    anc_err = self._verify_dir_identity(
                        anc_ident, boundary.root_resolved, is_root=False
                    )
                    if anc_err is not None:
                        try:
                            os.lstat(anc_ident.path_str)
                        except FileNotFoundError:
                            # A sibling can prune between the presence and identity
                            # checks. Skip this subtree without removing anything.
                            removed.add(anc_ident.path)
                            removed.add(curr)
                            ancestor_already_removed = True
                            break
                        except OSError as err:
                            anc_err = f"{anc_err}; ancestor recheck failed ({err})"
                        errors.append(f"cleanup parent {curr}: {anc_err}")
                        unsafe_stopped.add(curr)
                        ancestor_failed = True
                        break
                if ancestor_failed or ancestor_already_removed:
                    break
                if curr_ident.is_symlink:
                    sym_err = self._verify_dir_identity(
                        curr_ident, boundary.root_resolved, is_root=False
                    )
                    if sym_err is not None:
                        errors.append(f"cleanup parent {curr}: {sym_err}")
                        unsafe_stopped.add(curr)
                    break
                try:
                    st = os.lstat(curr_ident.path_str)
                except FileNotFoundError:
                    removed.add(curr)
                    continue
                except OSError as err:
                    errors.append(f"cleanup parent {curr}: {err}")
                    unsafe_stopped.add(curr)
                    break
                if (
                    stat.S_ISLNK(st.st_mode)
                    or not stat.S_ISDIR(st.st_mode)
                    or (st.st_dev, st.st_ino) != (curr_ident.dev, curr_ident.ino)
                ):
                    errors.append(f"cleanup parent {curr}: directory was replaced or relocated")
                    unsafe_stopped.add(curr)
                    break
                try:
                    curr.rmdir()
                    removed.add(curr)
                except FileNotFoundError:
                    removed.add(curr)
                except OSError:
                    break
        return removed

    def _finish(self, rollback: bool) -> None:
        try:
            errors: list[str] = []
            failed_boundary_paths: set[Path] = set()
            verified_roots: set[tuple[str, int, int, int, str]] = set()
            if rollback:
                for entry in reversed(list(self._paths.values())):
                    try:
                        if entry.dest_boundary is not None:
                            dest_err = self._verify_boundary(
                                entry.dest_boundary, verified_roots=verified_roots
                            )
                            if dest_err is not None:
                                failed_boundary_paths.add(entry.path.parent)
                                errors.append(
                                    f"{entry.path} ({self._format_entry_backups(entry)}): "
                                    f"{dest_err}"
                                )
                                continue
                        if entry.backup is not None:
                            _, backup_err = self._verify_saved_backup(
                                entry.backup,
                                entry.backup_inode,
                                entry.backup_mode_type,
                                entry.backup_boundary,
                                verified_roots=verified_roots,
                            )
                            if backup_err is not None:
                                failed_boundary_paths.add(entry.path.parent)
                                errors.append(
                                    f"{entry.path} ({self._format_entry_backups(entry)}): "
                                    f"{backup_err}"
                                )
                                continue
                        if entry.content_backup is not None:
                            _, cb_err = self._verify_saved_backup(
                                entry.content_backup,
                                entry.content_backup_inode,
                                stat.S_IFREG,
                                entry.content_backup_boundary,
                                verified_roots=verified_roots,
                            )
                            if cb_err is not None:
                                failed_boundary_paths.add(entry.path.parent)
                                errors.append(
                                    f"{entry.path} ({self._format_entry_backups(entry)}): {cb_err}"
                                )
                                continue
                        if entry.content_backup is not None and entry.backup is not None:
                            if compute_file_sha256(entry.backup) != compute_file_sha256(
                                entry.content_backup
                            ):
                                shutil.copy2(entry.content_backup, entry.backup)
                        if entry.backup is None:
                            if entry.published_identity is not None:
                                match_ok, match_err = self._verify_published_identity(
                                    entry.path, entry.published_identity
                                )
                                if not match_ok:
                                    failed_boundary_paths.add(entry.path.parent)
                                    errors.append(
                                        f"{entry.path} (preserved external change): {match_err}"
                                    )
                                    continue
                                if entry.path.parent.exists() and os.path.lexists(entry.path):
                                    self._remove(entry.path)
                                    if entry.directory:
                                        self._prune_new_parents_under_removed_dir(entry.path)
                            elif entry.require_published_match:
                                # Nothing was published to this previously absent entry;
                                # preserve any file created concurrently by another writer.
                                continue
                            elif entry.path.parent.exists():
                                self._remove(entry.path)
                                if entry.directory:
                                    self._prune_new_parents_under_removed_dir(entry.path)
                        else:
                            if entry.published_identity is not None:
                                match_ok, match_err = self._verify_published_identity(
                                    entry.path, entry.published_identity
                                )
                                if not match_ok:
                                    failed_boundary_paths.add(entry.path.parent)
                                    errors.append(
                                        f"{entry.path} ({self._format_entry_backups(entry)}): "
                                        f"{match_err}"
                                    )
                                    continue
                            unchanged = False
                            try:
                                self._remove(entry.path)
                            except PermissionError:
                                if entry.directory or entry.backup_inode is None:
                                    raise
                                live = os.lstat(entry.path)
                                if (live.st_dev, live.st_ino) != entry.backup_inode:
                                    raise
                                unchanged = True
                            if not unchanged:
                                restored_inode = entry.backup_inode
                                entry.backup.rename(entry.path)
                                entry.backup = None
                                entry.backup_inode = None
                                if entry.directory:
                                    entry.restored_dir_inode = restored_inode
                                    if not entry.renamed_dir_backup:
                                        self._refresh_descendant_boundaries_after_dir_restore(
                                            entry.path, restored_inode
                                        )
                    except OSError as err:
                        errors.append(f"{entry.path} ({self._format_entry_backups(entry)}): {err}")
                if not errors:
                    for entry in self._paths.values():
                        source_info = self._tree_sources.get(entry.inode) if entry.inode else None
                        if source_info is None:
                            continue
                        source, tree_root = source_info
                        if source == entry.path:
                            continue
                        if entry.dest_boundary is not None:
                            dest_err = self._verify_boundary(entry.dest_boundary)
                            if dest_err is not None:
                                errors.append(
                                    f"Hardlink restoration {entry.path} from {source}: {dest_err}"
                                )
                                continue
                        source_exists, src_err = self._verify_tree_source(source, tree_root)
                        if src_err is not None:
                            errors.append(
                                f"Hardlink restoration {entry.path} from {source}: {src_err}"
                            )
                            continue
                        if not source_exists:
                            continue
                        if entry.content_backup is not None:
                            _, cb_err = self._verify_saved_backup(
                                entry.content_backup,
                                entry.content_backup_inode,
                                stat.S_IFREG,
                                entry.content_backup_boundary,
                            )
                            if cb_err is not None:
                                errors.append(
                                    f"Hardlink restoration {entry.path} "
                                    f"({self._format_entry_backups(entry)}): {cb_err}"
                                )
                                continue
                        replacement = entry.path.with_name(f".dmm_rollback_{uuid.uuid4().hex}")
                        try:
                            if entry.content_backup is not None:
                                shutil.copy2(entry.content_backup, source)
                            os.link(source, replacement)
                            replacement.replace(entry.path)
                        except OSError as err:
                            errors.append(f"Hardlink restoration {entry.path} from {source}: {err}")
                        finally:
                            if (
                                entry.dest_boundary is None
                                or self._verify_boundary(entry.dest_boundary) is None
                            ):
                                replacement.unlink(missing_ok=True)
                for service in self._conflict_services:
                    try:
                        service.clear_cache(clear_manifests=True)
                    except Exception as err:
                        logger.warning(
                            "Conflict cache invalidation failed during rollback: %s", err
                        )
                        errors.append(f"Conflict cache invalidation: {err}")
                for parent in sorted(self._new_parents, key=lambda p: len(p.parts), reverse=True):
                    if any(
                        failed == parent
                        or failed.is_relative_to(parent)
                        or parent.is_relative_to(failed)
                        for failed in failed_boundary_paths
                    ):
                        continue
                    new_boundary = self._new_parent_boundaries.get(parent)
                    if new_boundary is not None:
                        new_err = self._verify_boundary(new_boundary)
                        if new_err is not None:
                            errors.append(f"New directory cleanup {parent}: {new_err}")
                            continue
                    try:
                        parent_st = os.lstat(parent)
                    except FileNotFoundError:
                        for tracked_dirs in self._tracked_verified_dirs:
                            tracked_dirs.discard(parent)
                        logger.debug("Transaction-created directory already absent: %s", parent)
                        continue
                    except OSError as err:
                        logger.debug(
                            "Could not inspect transaction-created directory %s: %s", parent, err
                        )
                        continue
                    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
                        errors.append(
                            f"New directory cleanup {parent}: path was replaced or relocated"
                        )
                        continue
                    try:
                        parent.rmdir()
                        for tracked_dirs in self._tracked_verified_dirs:
                            tracked_dirs.discard(parent)
                    except FileNotFoundError:
                        for tracked_dirs in self._tracked_verified_dirs:
                            tracked_dirs.discard(parent)
                        logger.debug("Transaction-created directory already absent: %s", parent)
                    except OSError as err:
                        logger.debug(
                            "Could not remove transaction-created directory %s: %s", parent, err
                        )
                if not errors:
                    for meta_path, payload_path in self._created_originals:
                        _remove_original_files(meta_path, payload_path)
                    for callback in reversed(self._rollback_callbacks):
                        try:
                            callback()
                        except Exception as cb_err:
                            logger.warning("Transaction rollback callback failed: %s", cb_err)
            if errors:
                raise RuntimeError(
                    "Deployment restoration failed; retained backups: " + "; ".join(errors)
                )

            if not rollback and self._durable_journal is not None:
                # Persist commit before discarding any temporary backups or pending originals.
                self._durable_journal.mark_committed()

            cleanup_errors: list[str] = []
            retained_locations: list[str] = []
            for entry in self._paths.values():
                saved_items = (
                    (
                        entry.backup,
                        entry.backup_inode,
                        entry.backup_mode_type,
                        entry.backup_boundary,
                        entry.backup_parent_key,
                    ),
                    (
                        entry.content_backup,
                        entry.content_backup_inode,
                        stat.S_IFREG if entry.content_backup is not None else None,
                        entry.content_backup_boundary,
                        entry.content_backup_parent_key,
                    ),
                )
                for (
                    saved_path,
                    saved_inode,
                    saved_mode_type,
                    saved_boundary,
                    saved_parent_key,
                ) in saved_items:
                    if saved_path is None:
                        continue
                    saved_st, verify_err = self._verify_saved_backup(
                        saved_path,
                        saved_inode,
                        saved_mode_type,
                        saved_boundary,
                        verified_roots=verified_roots,
                    )
                    if verify_err is not None or saved_st is None:
                        actual = self._locate_retained_backup(
                            saved_path, saved_inode, saved_parent_key, saved_boundary
                        )
                        location = str(actual if actual is not None else saved_path)
                        retained_locations.append(location)
                        cleanup_errors.append(f"{entry.path} (backup {location}): {verify_err}")
                        continue
                    try:
                        if stat.S_ISDIR(saved_st.st_mode):
                            safe_rmtree(saved_path)
                        else:
                            saved_path.unlink(missing_ok=True)
                    except OSError as err:
                        self.cleanup_complete = False
                        retained_locations.append(str(saved_path))
                        logger.warning("Failed removing deployment backup %s: %s", saved_path, err)
            if not rollback and self._cleanup_parents:
                removed_dirs = self._cleanup_transaction_parents(
                    cleanup_errors, verified_roots=verified_roots
                )
                if removed_dirs and self._tracked_verified_dirs:
                    for tracked_dirs in self._tracked_verified_dirs:
                        tracked_dirs.difference_update(removed_dirs)
            if not rollback and not cleanup_errors:
                for meta_path, payload_path in self._pending_original_removals:
                    _remove_original_files(meta_path, payload_path)
            if cleanup_errors:
                self.cleanup_complete = False
                self.retained_backups = retained_locations
                if rollback:
                    raise RuntimeError(
                        "Deployment restoration cleanup failed; retained backups: "
                        + "; ".join(cleanup_errors)
                    )
                if self._durable_journal is not None:
                    self._durable_journal.mark_cleanup_pending(retained_locations)
                raise DeploymentCleanupPendingError(
                    "Deployment commit cleanup failed; retained backups: "
                    + "; ".join(cleanup_errors),
                    retained_backups=retained_locations,
                )
            if self._durable_journal is not None:
                if self.cleanup_complete:
                    self._durable_journal.remove()
                else:
                    self._durable_journal.mark_cleanup_pending(self.retained_backups)
        finally:
            if self._durable_journal is not None:
                self._durable_journal.release_active()
            self._close_parent_fds()


_deployment_transaction: ContextVar[DeploymentTransaction | None] = ContextVar(
    "deployment_transaction", default=None
)


@contextmanager
def deployment_transaction(
    *, durable_journal: DurableLifecycleJournal | None = None
) -> Generator[DeploymentTransaction, None, None]:
    """Share a filesystem rollback journal across nested lifecycle operations."""
    current = _deployment_transaction.get()
    if current is not None:
        succeeded = False
        try:
            yield current
            succeeded = True
        finally:
            if not succeeded:
                current._rollback_only = True
        return
    journal = DeploymentTransaction(durable_journal=durable_journal)
    token = _deployment_transaction.set(journal)
    succeeded = False
    try:
        yield journal
        if journal._rollback_only:
            raise RuntimeError("A nested deployment operation failed")
        succeeded = True
    finally:
        try:
            journal._finish(rollback=not succeeded)
        finally:
            _deployment_transaction.reset(token)


def preserve_deployment_path(
    path: Path,
    root: Path,
    *,
    unlink_only: bool = False,
    verified_dirs: set[Path] | None = None,
    require_published_match: bool = False,
) -> None:
    """Preserve a deployment destination before modifying it."""
    journal = _deployment_transaction.get()
    if journal is None:
        raise RuntimeError("Deployment mutation requires a transaction")
    journal.preserve(
        path,
        root,
        unlink_only=unlink_only,
        verified_dirs=verified_dirs,
        require_published_match=require_published_match,
    )


class _StagingLockManager:
    """Thread-safe staging directory locking manager to serialize concurrent extractions."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._mutex = threading.Lock()

    @contextmanager
    def lock(self, path: Path) -> Generator[None, None, None]:
        try:
            key = str(path.resolve())
        except (OSError, RuntimeError) as err:
            logger.debug("Failed resolving staging path %s, using raw string: %s", path, err)
            key = str(path)
        with self._mutex:
            lock = self._locks.setdefault(key, threading.Lock())
        with lock:
            yield


_staging_locks = _StagingLockManager()


def _undeploy_record(
    record: DeploymentRecord,
    mod_uid: str,
    mod_dir_name: str,
    resolved_target_roots: dict[str, Path],
    plugin: BaseGamePlugin | None = None,
    conflict_service: Any | None = None,
    game_id: str | None = None,
    resolved_profile_id: str = "default",
    redeploy_fallbacks: bool = True,
    parents_to_clean: set[tuple[Path, Path]] | None = None,
    sym_strat: SymlinkStrategy | None = None,
    resolved_target_root_paths: dict[str, Path] | None = None,
    staging_index: "StagingIndex | None" = None,
    mod_dir: Path | None = None,
    restore_originals: bool = True,
    check_ownership: bool = True,
) -> bool:
    """
    Undeploy a single recorded file, falling back to lower-priority active providers
    if available, restoring preserved unmanaged originals when the final provider
    leaves, or removing the destination file.
    Returns True if successfully handled, False if skipped.
    """
    target_root_id = getattr(record, "target_root", None) or "game_root"
    if record.strategy == "superseded":
        return False
    if target_root_id not in resolved_target_roots:
        raise ValueError(
            f"Cannot resolve deployment target {target_root_id!r} for {record.rel_path}"
        )

    target_root_dir = resolved_target_roots[target_root_id]
    target_root_resolved = (
        resolved_target_root_paths[target_root_id]
        if resolved_target_root_paths is not None and target_root_id in resolved_target_root_paths
        else target_root_dir.resolve()
    )
    destination = target_root_dir / record.rel_path
    if os.path.lexists(destination):
        DeploymentStrategy._validate_parent(
            destination.parent, target_root_dir, target_root_resolved
        )
    if check_ownership and os.path.lexists(destination) and mod_dir is not None:
        source = mod_dir / (record.source_rel_path or record.rel_path)
        if not _owns_deployed_file(record, destination, source):
            if _has_other_manifest_provider(
                target_root_resolved,
                record.rel_path,
                mod_dir,
                conflict_service=conflict_service,
                game_id=game_id,
                profile_id=resolved_profile_id,
                target_root_id=target_root_id,
                mod_uid=mod_uid,
                destination=destination,
                require_live_ownership=True,
            ):
                logger.debug(
                    "Skipping %s during undeploy of %s: live entry is owned by another active mod",
                    destination,
                    mod_dir.name,
                )
                return False
            raise DeploymentOwnershipError(
                f"Refusing to alter modified or replaced file {destination}",
                conflicts=[destination],
            )
    # Both undeploy (unlink) and fallback deploy (temp + os.replace) only unlink or
    # replace directory entries and never modify an existing inode in place.
    preserve_deployment_path(
        destination,
        target_root_dir,
        unlink_only=True,
    )
    if sym_strat is None:
        sym_strat = SymlinkStrategy()

    fell_back = False
    if redeploy_fallbacks and conflict_service and game_id:
        provider_kwargs: dict[str, Any] = {
            "exclude_mod_uid": mod_uid,
            "exclude_source_folder": mod_dir_name,
            "target_root": target_root_id,
            "profile_id": resolved_profile_id,
        }
        if staging_index is not None:
            provider_kwargs["staging_index"] = staging_index
        active_providers = conflict_service.get_active_providers_for_path(
            game_id,
            record.rel_path,
            **provider_kwargs,
        )
        if active_providers:
            remaining_providers = list(active_providers)
            while remaining_providers:
                winning_id = conflict_service.resolve_winner(
                    remaining_providers, game_id, resolved_profile_id
                )
                winning_provider = next(
                    (p for p in remaining_providers if p["id"] == winning_id),
                    remaining_providers[0],
                )
                remaining_providers.remove(winning_provider)

                stage_dir: Path = winning_provider["staging_dir"]
                src_rel = winning_provider.get("source_rel_path") or record.rel_path
                src_file = stage_dir / src_rel
                try:
                    if not src_file.resolve().is_relative_to(stage_dir.resolve()):
                        logger.warning(
                            "Fallback source %s is outside staging %s, skipping",
                            src_file,
                            stage_dir,
                        )
                        continue
                except OSError, RuntimeError:
                    continue

                if not src_file.is_file():
                    logger.debug(
                        "Fallback provider %s file is missing on disk: %s", winning_id, src_file
                    )
                    continue

                can_hardlink = is_same_device(stage_dir, target_root_dir)
                if plugin:
                    strat = plugin.get_deployment_strategy(Path(src_rel), can_hardlink=can_hardlink)
                else:
                    strat = sym_strat
                if isinstance(strat, IgnoreStrategy):
                    continue

                fallback_result = DeployResult()
                try:
                    strat.deploy(
                        src_file,
                        destination,
                        target_root_dir,
                        deployment_root_resolved=target_root_resolved,
                        result=fallback_result,
                    )
                except OSError as err:
                    if (
                        not plugin
                        or not isinstance(strat, HardlinkStrategy)
                        or err.errno not in _HARDLINK_FALLBACK_ERRNOS
                    ):
                        raise
                    strat = plugin.get_deployment_strategy(Path(src_rel), can_hardlink=False)
                    fallback_result = DeployResult()
                    strat.deploy(
                        src_file,
                        destination,
                        target_root_dir,
                        deployment_root_resolved=target_root_resolved,
                        result=fallback_result,
                    )
                provider_manifest_path = stage_dir / ".dmm_manifest.json"
                get_manifest = getattr(conflict_service, "get_manifest", DeploymentManifest.load)
                provider_manifest: DeploymentManifest | None = get_manifest(provider_manifest_path)
                if provider_manifest is not None:
                    for index, provider_record in enumerate(provider_manifest.deployed_files):
                        if (
                            (provider_record.target_root or "game_root") == target_root_id
                            and provider_record.rel_path.casefold() == record.rel_path.casefold()
                            and (
                                provider_record.source_rel_path or provider_record.rel_path
                            ).casefold()
                            == str(src_rel).casefold()
                        ):
                            strategy_name = (
                                "copy"
                                if isinstance(strat, CopyStrategy)
                                else "hardlink"
                                if isinstance(strat, HardlinkStrategy)
                                else "symlink"
                            )
                            if strategy_name == "copy":
                                sha = (
                                    fallback_result.sha256
                                    if fallback_result.sha256 is not None
                                    else compute_file_sha256(src_file)
                                )
                                pub_stat = (
                                    fallback_result.dest_stat
                                    if fallback_result.dest_stat is not None
                                    else os.lstat(destination)
                                )
                                dest_dev: int | None = pub_stat.st_dev
                                dest_ino: int | None = pub_stat.st_ino
                                dest_size: int | None = pub_stat.st_size
                                dest_mtime_ns: int | None = pub_stat.st_mtime_ns
                            else:
                                sha = None
                                dest_dev = None
                                dest_ino = None
                                dest_size = None
                                dest_mtime_ns = None
                            if (
                                provider_record.strategy == strategy_name
                                and provider_record.sha256 == sha
                                and provider_record.overridden_by is None
                                and provider_record.dest_dev == dest_dev
                                and provider_record.dest_ino == dest_ino
                                and provider_record.dest_size == dest_size
                                and provider_record.dest_mtime_ns == dest_mtime_ns
                            ):
                                break
                            # Do not mutate a manifest object held by the conflict cache.
                            records = list(provider_manifest.deployed_files)
                            records[index] = replace(
                                provider_record,
                                strategy=strategy_name,
                                sha256=sha,
                                overridden_by=None,
                                dest_dev=dest_dev,
                                dest_ino=dest_ino,
                                dest_size=dest_size,
                                dest_mtime_ns=dest_mtime_ns,
                            )
                            updated_manifest = replace(provider_manifest, deployed_files=records)
                            preserve_deployment_path(
                                provider_manifest_path, stage_dir, unlink_only=True
                            )
                            updated_manifest.save(provider_manifest_path)
                            journal = _deployment_transaction.get()
                            if (
                                journal is not None
                                and conflict_service not in journal._conflict_services
                            ):
                                journal._conflict_services.append(conflict_service)
                            if hasattr(conflict_service, "invalidate_manifest"):
                                conflict_service.invalidate_manifest(provider_manifest_path)
                            break
                fell_back = True
                logger.info(
                    "Fallback redeployed %s to provider mod %s", record.rel_path, winning_id
                )
                break

    if not fell_back:
        restored_original = False
        has_original_backup = restore_originals and os.path.lexists(
            _original_entry_paths(target_root_resolved, record.rel_path)[0]
        )
        if has_original_backup and not _has_other_manifest_provider(
            target_root_resolved,
            record.rel_path,
            mod_dir,
            conflict_service=conflict_service,
            game_id=game_id,
            profile_id=resolved_profile_id,
            target_root_id=target_root_id,
            mod_uid=mod_uid,
        ):
            restored_original = _restore_original_entry(
                destination,
                target_root_dir,
                target_root_resolved,
                record.rel_path,
                transaction=_deployment_transaction.get(),
            )
        if not restored_original:
            if record.strategy == "copy":
                strategy: DeploymentStrategy = CopyStrategy()
            elif record.strategy == "hardlink":
                strategy = HardlinkStrategy()
            else:
                strategy = sym_strat
            if isinstance(
                strategy, (SymlinkStrategy, CopyStrategy, HardlinkStrategy, IgnoreStrategy)
            ):
                strategy.undeploy(
                    destination,
                    target_root_dir,
                    cleanup_parents=False,
                    deployment_root_resolved=target_root_resolved,
                )
            else:
                strategy.undeploy(destination, target_root_dir, cleanup_parents=False)
            if os.path.lexists(destination):
                raise OSError(f"Deployment destination could not be removed: {destination}")
            if parents_to_clean is not None:
                parents_to_clean.add((destination.parent, target_root_dir))

    return True


def get_sequential_stem_indices(
    mod_dir: Path, plugin: BaseGamePlugin, order_index: int | None
) -> dict[tuple[str, str], int]:
    """Assign one sequential position per orderable stem within each directory."""
    if order_index is None or not getattr(plugin.deploy_order, "is_sequential_strategy", False):
        return {}

    stems: set[tuple[str, str]] = set()
    for root, dirs, files in os.walk(mod_dir, onerror=_raise_walk_error):
        dirs[:] = [d for d in dirs if not d.casefold().startswith(".dmm_")]
        rel_dir = Path(root).relative_to(mod_dir)
        for name in files:
            if name.casefold().startswith(".dmm_"):
                continue
            rel_path = rel_dir / name
            if plugin.deploy_order.is_orderable_path(rel_path):
                stems.add((rel_path.parent.as_posix(), rel_path.stem))
    return {stem: order_index + index for index, stem in enumerate(sorted(stems))}


def get_deployed_rel_path(
    rel_path: Path,
    plugin: BaseGamePlugin,
    order_index: int | None,
    tier: str | None,
    sequential_stem_indices: Mapping[tuple[str, str], int],
) -> Path:
    """Return the physical relative path for a source at the given deploy order."""
    order = getattr(plugin, "deploy_order", None)
    if (
        order_index is None
        or not order
        or not order.enabled
        or not order.is_orderable_path(rel_path)
    ):
        return rel_path

    if order.uses_prefix_rename:
        prefix = (
            order.format_tier_prefix(tier, order_index)
            if hasattr(order, "format_tier_prefix")
            else order.format_prefix(order_index)
        )
        if prefix:
            return rel_path.with_name(f"{prefix}{rel_path.name}")
    elif order.is_sequential_strategy:
        stem = (rel_path.parent.as_posix(), rel_path.stem)
        index = sequential_stem_indices.get(stem, order_index)
        return rel_path.with_name(order.format_sequential_name(index, extension=rel_path.suffix))
    return rel_path


def _owns_deployed_file(
    record: DeploymentRecord,
    destination: Path,
    source: Path,
    *,
    expected_root: Path | None = None,
) -> bool:
    if record.strategy == "superseded":
        return False
    if record.physical_root:
        try:
            recorded_root = Path(record.physical_root).resolve()
            if expected_root is not None:
                if expected_root.resolve() != recorded_root:
                    return False
            elif not destination.parent.resolve().is_relative_to(recorded_root):
                return False
        except OSError, ValueError:
            return False
    try:
        dest_st = os.lstat(destination)
    except OSError:
        return False
    if record.strategy == "copy":
        if not stat.S_ISREG(dest_st.st_mode):
            return False
        if not record.sha256:
            return False
        if (
            record.dest_dev is not None
            and record.dest_ino is not None
            and (dest_st.st_dev, dest_st.st_ino) != (record.dest_dev, record.dest_ino)
        ):
            return False
        try:
            return compute_file_sha256(destination) == record.sha256
        except OSError:
            return False
    if record.strategy == "symlink":
        if not stat.S_ISLNK(dest_st.st_mode):
            return False
        try:
            return os.path.samefile(destination, source)
        except FileNotFoundError:
            try:
                raw_target = os.readlink(destination)
                target_path = (
                    Path(raw_target)
                    if os.path.isabs(raw_target)
                    else destination.parent / raw_target
                )
                return target_path.resolve(strict=False) == source.resolve(strict=False)
            except OSError:
                return False
        except OSError:
            return False
    if record.strategy == "hardlink":
        if not stat.S_ISREG(dest_st.st_mode):
            return False
        try:
            return os.path.samefile(destination, source)
        except FileNotFoundError:
            if not record.sha256:
                return False
            try:
                return compute_file_sha256(destination) == record.sha256
            except OSError:
                return False
        except OSError:
            return False
    return False


def _retire_single_deployment(
    record: DeploymentRecord,
    root: Path,
    mod_dir: Path,
    mod_dir_resolved: Path,
    *,
    remove_deployed: bool,
    retire_path: Callable[[Path, Path, Path | None], None],
    require_source_containment: bool = True,
) -> bool:
    """Validate containment and retire one deployed file record; return True if retired."""
    try:
        root_mode = root.stat().st_mode
    except OSError as exc:
        raise OSError(f"Deployment target root is unavailable: {root}") from exc
    if not stat.S_ISDIR(root_mode):
        raise NotADirectoryError(f"Deployment target root is not a directory: {root}")
    root_resolved = root.resolve()
    destination = root / record.rel_path
    source = mod_dir / (record.source_rel_path or record.rel_path)
    parent = destination.parent.resolve()
    if (
        destination.name in ("", ".", "..")
        or not parent.is_relative_to(root_resolved)
        or not (parent / destination.name).is_relative_to(root_resolved)
        or parent.is_relative_to(mod_dir_resolved)
    ):
        raise ValueError(f"Deployment destination is outside its target: {destination}")
    if not source.resolve().is_relative_to(mod_dir_resolved):
        if require_source_containment or os.path.lexists(destination):
            raise ValueError(f"Deployment source is outside staging: {source}")
        return False
    symlink = destination.is_symlink()
    if not remove_deployed:
        if not symlink:
            return False
        if record.strategy != "copy" and destination.resolve() == source.resolve():
            if not source.is_file():
                raise OSError(
                    f"Cannot preserve deployed symlink without readable source: {destination}"
                )
        else:
            return False
    owned = (
        record.strategy != "copy" and destination.resolve() == source.resolve()
        if symlink
        else _owns_deployed_file(record, destination, source, expected_root=root_resolved)
    )
    if not owned:
        return False

    retire_path(parent / destination.name, root, None if remove_deployed else source)
    return True


def _legacy_candidate_target_roots(
    rel_path: Path,
    target_roots: dict[str, Path],
    plugin: BaseGamePlugin | None,
    runtime_targets: dict[str, str],
) -> list[str]:
    ordered: list[str] = []
    preferred: str | None = None
    if plugin is not None:
        get_target_root_id = getattr(plugin, "get_target_root_id", None)
        if callable(get_target_root_id):
            candidate = get_target_root_id(rel_path)
            if isinstance(candidate, str) and candidate:
                preferred = candidate
        if preferred is None and hasattr(plugin, "get_deployment_rule"):
            rule = plugin.get_deployment_rule(rel_path)
            if rule and isinstance(getattr(rule, "target_root", None), str):
                preferred = rule.target_root
        if preferred is not None:
            preferred = runtime_targets.get(preferred, preferred)

    for root_id in (preferred, "game_root", *target_roots.keys()):
        if root_id and root_id in target_roots and root_id not in ordered:
            ordered.append(root_id)
    return ordered


def _find_legacy_renamed_rel_path(
    source: Path,
    rel_path: Path,
    root: Path,
    root_resolved: Path,
    mod_dir_resolved: Path,
    plugin: BaseGamePlugin | None,
) -> Path | None:
    if (
        plugin is None
        or not plugin.deploy_order.enabled
        or not plugin.deploy_order.renames_deployed_files
        or not plugin.deploy_order.is_orderable_path(rel_path)
    ):
        return None
    dest_parent = (root / rel_path).parent
    if not dest_parent.is_dir():
        return None
    parent_resolved = dest_parent.resolve()
    if not parent_resolved.is_relative_to(root_resolved) or parent_resolved.is_relative_to(
        mod_dir_resolved
    ):
        return None
    try:
        source_resolved = source.resolve()
        for cand in sorted(dest_parent.iterdir(), key=lambda p: p.name):
            if cand.name.startswith(".dmm_"):
                continue
            if cand.suffix.lower() != rel_path.suffix.lower():
                continue
            try:
                if (cand.is_symlink() and cand.resolve() == source_resolved) or (
                    not cand.is_symlink() and cand.is_file() and os.path.samefile(cand, source)
                ):
                    return cand.relative_to(root)
            except OSError:
                continue
    except OSError as err:
        logger.debug(
            "Failed scanning %s for legacy renamed deployment of %s: %s",
            dest_parent,
            source,
            err,
        )
    return None


def retire_mod_deployment(
    mod_dir: Path,
    target_roots: dict[str, Path],
    *,
    remove_deployed: bool,
    retire_path: Callable[[Path, Path, Path | None], None],
    known_target_roots: set[str] | None = None,
    plugin: BaseGamePlugin | None = None,
) -> None:
    """Remove owned deployment files or keep deployed symlinks as standalone copies."""
    mod_dir_resolved = mod_dir.resolve()
    manifest_path = mod_dir / ".dmm_manifest.json"
    try:
        manifest_mode = manifest_path.lstat().st_mode
    except FileNotFoundError:
        manifest_mode = None

    if manifest_mode is not None:
        if not stat.S_ISREG(manifest_mode):
            raise ValueError(f"Deployment manifest must be a regular file: {manifest_path}")
        records = DeploymentManifest.from_json(manifest_path.read_text(encoding="utf-8"))
        for record in records.deployed_files:
            if record.strategy == "superseded":
                continue
            root = target_roots.get(record.target_root)
            if root is None:
                if known_target_roots is not None and record.target_root in known_target_roots:
                    continue
                raise ValueError(f"Cannot resolve deployment target {record.target_root!r}")
            _retire_single_deployment(
                record,
                root,
                mod_dir,
                mod_dir_resolved,
                remove_deployed=remove_deployed,
                retire_path=retire_path,
                require_source_containment=True,
            )
        if remove_deployed:
            retire_path(manifest_path, mod_dir, None)
        return

    # Legacy deployments without a manifest can be proven by their staging link or inode.
    runtime_targets = (
        plugin.get_runtime_target_ids(target_roots.get("game_root"))
        if plugin is not None and getattr(plugin, "has_runtime_targets", False)
        else {}
    )
    for path in sorted(mod_dir.rglob("*")):
        if not path.is_file():
            continue
        rel_path = path.relative_to(mod_dir)
        if is_manager_metadata_path(rel_path):
            continue
        rel_str = rel_path.as_posix()
        candidate_roots = _legacy_candidate_target_roots(
            rel_path, target_roots, plugin, runtime_targets
        )
        for root_id in candidate_roots:
            root = target_roots[root_id]
            record = DeploymentRecord(rel_str, "legacy", target_root=root_id)
            if _retire_single_deployment(
                record,
                root,
                mod_dir,
                mod_dir_resolved,
                remove_deployed=remove_deployed,
                retire_path=retire_path,
                require_source_containment=False,
            ):
                break
            if not path.resolve().is_relative_to(mod_dir_resolved):
                continue
            renamed_rel = _find_legacy_renamed_rel_path(
                path,
                rel_path,
                root,
                root.resolve(),
                mod_dir_resolved,
                plugin,
            )
            if renamed_rel is not None:
                renamed_record = DeploymentRecord(
                    renamed_rel.as_posix(),
                    "legacy",
                    source_rel_path=rel_str,
                    target_root=root_id,
                )
                if _retire_single_deployment(
                    renamed_record,
                    root,
                    mod_dir,
                    mod_dir_resolved,
                    remove_deployed=remove_deployed,
                    retire_path=retire_path,
                    require_source_containment=False,
                ):
                    break


def _cleanup_parent_directories(parents_to_clean: set[tuple[Path, Path]]) -> set[Path]:
    """Clean up empty parent directories up to their respective target roots."""
    removed: set[Path] = set()
    if not parents_to_clean:
        return removed
    root_res_cache: dict[Path, Path] = {}
    stopped: set[Path] = set()
    ordered_parents = sorted(parents_to_clean, key=lambda pair: len(pair[0].parts), reverse=True)
    for parent_dir, root_dir in ordered_parents:
        try:
            root_res = root_res_cache.get(root_dir)
            if root_res is None:
                root_res = root_dir.resolve()
                root_res_cache[root_dir] = root_res
            curr = parent_dir
            while curr not in stopped:
                if curr.is_symlink():
                    stopped.add(curr)
                    break
                curr_res = curr.resolve()
                if curr_res == root_res or not curr_res.is_relative_to(root_res):
                    stopped.add(curr)
                    break
                try:
                    curr.rmdir()
                    removed.add(curr)
                    curr = curr.parent
                except FileNotFoundError:
                    removed.add(curr)
                    curr = curr.parent
                except OSError:
                    stopped.add(curr)
                    break
        except OSError as e:
            logger.debug("Failed cleaning parent directory %s: %s", parent_dir, e)
    return removed


@dataclass
class RuntimeDeploymentSwitch:
    """Target selection and files already moved during one manifest sync."""

    target_ids: dict[str, str]
    deployed_paths: set[Path] = field(default_factory=set)
    deployed_providers: dict[Path, str] = field(default_factory=dict)
    preferred_winners: dict[tuple[str, str], Path] = field(default_factory=dict)
    published: dict[Path, PublishedFileIdentity] = field(default_factory=dict)

    def destination_id(self, plugin: BaseGamePlugin, record: DeploymentRecord) -> str:
        if not self.target_ids:
            return record.target_root
        # A runtime-specific rule can also replace a legacy install-relative destination.
        rule = plugin.get_deployment_rule(Path(record.source_rel_path or record.rel_path))
        return (
            self.target_ids.get(rule.target_root, record.target_root)
            if rule
            else record.target_root
        )

    def needs_move(self, plugin: BaseGamePlugin, manifest: DeploymentManifest) -> bool:
        return any(
            self.destination_id(plugin, record) != record.target_root
            for record in manifest.deployed_files
        )

    def verify_active_deployments(
        self, entries: Iterable[tuple[Path, DeploymentManifest]], plugin: BaseGamePlugin
    ) -> list[str]:
        """Verify deployed files exist at their currently resolved physical roots."""
        issues: list[str] = []
        root = plugin.deployment_root
        if root is None:
            return ["Runtime deployment requires a configured game directory"]
        resolved_roots: dict[str, Path] = {"game_root": root.resolve()}
        if hasattr(plugin, "resolve_target_roots"):
            extra = plugin.resolve_target_roots(deployment_root=root, read_only=True)
            if isinstance(extra, dict):
                resolved_roots.update(extra)
        resolved_root_paths: dict[str, Path] = {
            root_id: path.resolve() for root_id, path in resolved_roots.items()
        }
        for staging_dir, manifest in entries:
            for record in manifest.deployed_files:
                expected_id = self.destination_id(plugin, record)
                if expected_id != record.target_root:
                    continue
                target_root_id = record.target_root or "game_root"
                current_root = resolved_roots.get(target_root_id)
                if current_root is None:
                    issues.append(
                        f"Deployment target root '{target_root_id}' could not be resolved "
                        f"for '{manifest.file_name}'"
                    )
                    continue
                current_root_resolved = resolved_root_paths[target_root_id]
                if record.physical_root:
                    recorded_root = Path(record.physical_root).resolve()
                    if current_root_resolved != recorded_root:
                        issues.append(
                            f"Recorded physical root '{recorded_root}' for '{record.rel_path}' "
                            f"({manifest.file_name}) does not match current root "
                            f"'{current_root_resolved}'"
                        )
                        continue
                if record.strategy == "superseded":
                    continue
                dest_path = current_root / record.rel_path
                src_path = staging_dir / (record.source_rel_path or record.rel_path)
                if not os.path.lexists(dest_path):
                    issues.append(
                        f"Missing deployed file '{dest_path}' for enabled component "
                        f"'{manifest.file_name}'"
                    )
                elif not _owns_deployed_file(
                    record, dest_path, src_path, expected_root=current_root_resolved
                ):
                    issues.append(
                        f"Deployed file '{dest_path}' no longer matches managed deployment "
                        f"for '{manifest.file_name}'"
                    )
        return issues

    def move(
        self,
        staging_dirs: Iterable[Path],
        plugin: BaseGamePlugin,
        *,
        db: Any | None = None,
    ) -> None:
        root = plugin.deployment_root
        if root is None:
            raise ValueError("Runtime deployment requires a configured game directory")

        durable_journal: DurableLifecycleJournal | None = None
        if _deployment_transaction.get() is None:
            game_domain = plugin.domain_name or plugin.game_id
            durable_journal = DurableLifecycleJournal.create(
                game_domain,
                "__runtime__",
                "runtime_switch",
                db_path=db.db_path if db is not None else None,
            )

        with deployment_transaction(durable_journal=durable_journal):
            for staging_dir in staging_dirs:
                stage_mod(staging_dir, root, plugin, runtime_switch=self)


@deployment_transaction()
@timed("fs")
def stage_mod(
    mod_dir: Path,
    deployment_root: Path,
    plugin: BaseGamePlugin | None = None,
    is_isolated_tool: bool = False,
    order_index: int | None = None,
    conflict_service: Any | None = None,
    game_id: str | None = None,
    profile_id: str | None = None,
    preserve_superseded: bool = False,
    clear_conflict_cache: bool = True,
    verified_dirs: set[Path] | None = None,
    tier: str | None = None,
    overwrite_ancestry: OverwriteAncestry | None = None,
    runtime_switch: RuntimeDeploymentSwitch | None = None,
) -> list[Path]:
    """
    Stages a mod by deploying its contents into the deployment root using
    the strategies specified by the game plugin (symlink or copy).
    Creates a .dmm_manifest.json record in the mod staging directory.
    If is_isolated_tool is True, bypasses game deployment to keep the game directory clean.
    If order_index is specified and plugin.deploy_order is enabled, orderable assets
    receive a prefixed filename in deployment_root while pristine staging files
    remain untouched.
    overwrite_ancestry, when supplied by repair, must belong to this component
    and profile and is reused only for this call; provider/file checks stay live.
    runtime_switch, when supplied during manifest sync, limits deployment to
    files already tracked in a different runtime's target.
    Returns a list of deployed destination paths.
    """
    if plugin is None:
        game_identifier = mod_dir.parent.name
        plugin = plugin_registry.get_plugin(game_identifier)

    manifest_path = mod_dir / ".dmm_manifest.json"
    preserve_deployment_path(manifest_path, mod_dir, unlink_only=True)
    journal = _deployment_transaction.get()
    if journal is not None and conflict_service is not None:
        journal._conflict_services.append(conflict_service)

    # Read extracted archive name if available
    marker_path = mod_dir / ".dmm_staged"
    try:
        file_name = marker_path.read_text(encoding="utf-8").strip()
    except OSError as err:
        logger.debug(
            "Failed reading marker %s, falling back to directory name %s: %s",
            marker_path,
            mod_dir.name,
            err,
        )
        file_name = mod_dir.name

    mod_uid = extract_mod_uid_from_staging_dir_name(mod_dir.name)
    if overwrite_ancestry is not None:
        overwrite_ancestry.for_component(game_id or "", profile_id or "", mod_uid, mod_dir.name)

    if is_isolated_tool:
        # Clean up any legacy deployed files in game directory first
        manifest_path = mod_dir / ".dmm_manifest.json"
        if manifest_path.exists():
            disable_mod(
                mod_dir,
                deployment_root,
                plugin=plugin,
                conflict_service=conflict_service,
                game_id=game_id,
                profile_id=profile_id,
                clear_conflict_cache=clear_conflict_cache,
            )

        # Save empty manifest recording isolated staging status
        manifest = DeploymentManifest(
            mod_uid=mod_uid,
            file_name=file_name,
            deployed_files=[],
            deployment_root=str(deployment_root.resolve()),
        )
        manifest_path = mod_dir / ".dmm_manifest.json"
        manifest.save(manifest_path)
        if conflict_service and hasattr(conflict_service, "cache_manifest"):
            try:
                conflict_service.cache_manifest(manifest_path, manifest)
            except Exception as err:
                logger.debug("Optional manifest caching failed for %s: %s", manifest_path, err)
        logger.debug(
            "Staged mod %s as isolated tool (0 deployed files in game directory)", mod_dir.name
        )
        return []

    deployed_paths: list[Path] = []
    records: list[DeploymentRecord] = []

    resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "resolve_target_roots"):
        try:
            roots = plugin.resolve_target_roots(deployment_root=deployment_root)
            if isinstance(roots, dict):
                resolved_target_roots.update(roots)
        except Exception as e:
            logger.debug("Failed resolving target roots in staging: %s", e)

    resolved_target_root_paths: dict[str, Path] = {
        root_id: root_path.resolve() for root_id, root_path in resolved_target_roots.items()
    }

    old_manifest = DeploymentManifest.load_strict(manifest_path)
    runtime_selection = runtime_switch or RuntimeDeploymentSwitch(
        plugin.get_runtime_target_ids(deployment_root)
    )
    runtime_targets = runtime_selection.target_ids
    moving_records: dict[str, DeploymentRecord] = {}
    if runtime_switch is not None and old_manifest:
        for record in old_manifest.deployed_files:
            if runtime_selection.destination_id(plugin, record) != record.target_root:
                moving_records[record.source_rel_path or record.rel_path] = record
            else:
                records.append(record)

    can_hardlink_cache: dict[str, bool] = {}

    def can_hardlink_to(target_dir: Path) -> bool:
        key = str(target_dir)
        if key not in can_hardlink_cache:
            can_hardlink_cache[key] = is_same_device(mod_dir, target_dir)
        return can_hardlink_cache[key]

    active_verified_dirs = verified_dirs if verified_dirs is not None else set()

    mod_dir_str = str(mod_dir)
    mod_dir_resolved = mod_dir.resolve()
    prefix_len = len(mod_dir_str) + 1

    active_superseded_prof: str | None = None
    has_superseded_dominants = True
    if preserve_superseded and conflict_service and game_id:
        try:
            active_superseded_prof = profile_id or conflict_service.get_active_profile_id(game_id)
            if overwrite_ancestry is None:
                cs_db = getattr(conflict_service, "db", None)
                overwrites_repo = getattr(cs_db, "overwrites", None) if cs_db is not None else None
                snapshot_fn = getattr(overwrites_repo, "snapshot_ancestry", None)
                if callable(snapshot_fn):
                    snapshotted = snapshot_fn(
                        game_id, active_superseded_prof, mod_uid, source_folder=mod_dir.name
                    )
                    if isinstance(snapshotted, OverwriteAncestry):
                        overwrite_ancestry = snapshotted
            if overwrite_ancestry is not None:
                has_superseded_dominants = bool(
                    overwrite_ancestry.for_component(
                        game_id, active_superseded_prof or "", mod_uid, mod_dir.name
                    )
                )
        except Exception as e:
            logger.debug("Failed snapshotting supersede ancestry during staging: %s", e)

    sequential_stem_indices = get_sequential_stem_indices(mod_dir, plugin, order_index)

    from dunamodmanager.core.fomod import has_unconfigured_fomod

    if has_unconfigured_fomod(mod_dir):
        logger.warning(
            "Skipping deployment for unconfigured FOMOD staging directory: %s", mod_dir.name
        )
        walk_entries: Iterable[tuple[str, list[str], list[str]]] = ()
    else:
        walk_entries = os.walk(mod_dir_str, onerror=_raise_walk_error)

    for root, dirs, files in walk_entries:
        dirs[:] = [
            d for d in dirs if not d.casefold().startswith(".dmm_") and d.casefold() != "__macosx"
        ]
        rel_dir = root[prefix_len:]
        for f in files:
            if f.casefold().startswith(".dmm_") or f.startswith("._"):
                continue
            rel_path = Path(rel_dir, f) if rel_dir else Path(f)
            moving = moving_records.pop(rel_path.as_posix(), None)
            if runtime_switch is not None and moving is None:
                continue

            rule = (
                plugin.get_deployment_rule(rel_path)
                if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "get_deployment_rule")
                else None
            )
            target_root_id = (
                rule.target_root
                if rule and isinstance(getattr(rule, "target_root", None), str)
                else "game_root"
            )
            target_root_id = runtime_targets.get(target_root_id, target_root_id)
            if target_root_id != "game_root" and target_root_id not in resolved_target_roots:
                raise RuntimeError(
                    f"Deployment target root '{target_root_id}' could not be resolved "
                    f"for '{rel_path}'; refusing to deploy to game root"
                )
            target_root_dir = resolved_target_roots[target_root_id]
            target_root_resolved = resolved_target_root_paths[target_root_id]

            strategy = plugin.get_deployment_strategy(
                rel_path, can_hardlink=can_hardlink_to(target_root_dir)
            )
            if isinstance(strategy, IgnoreStrategy):
                logger.debug("Skipping non-deployable file: %s/%s", root, f)
                continue

            dest_rel = get_deployed_rel_path(
                rel_path, plugin, order_index, tier, sequential_stem_indices
            )

            destination = target_root_dir / dest_rel
            item = Path(root, f)
            if not item.resolve().is_relative_to(mod_dir_resolved):
                raise ValueError(f"Source {item} is outside staging {mod_dir}")
            if not item.is_file():
                raise FileNotFoundError(f"Staging source is missing: {item}")

            allow_replace = True
            if moving is not None:
                old_root = resolved_target_roots.get(moving.target_root)
                old_root_resolved = resolved_target_root_paths.get(moving.target_root)
                old_path = old_root / moving.rel_path if old_root is not None else None
                assert runtime_switch is not None
                dest_key = (target_root_id, dest_rel.as_posix().casefold())
                preferred_winner = runtime_switch.preferred_winners.get(dest_key)
                if destination in runtime_switch.deployed_paths:
                    records.append(
                        replace(
                            moving,
                            target_root=target_root_id,
                            strategy="superseded",
                            overridden_by=runtime_switch.deployed_providers.get(destination),
                            physical_root=str(target_root_resolved),
                        )
                    )
                    continue
                if preferred_winner is not None and preferred_winner != mod_dir:
                    records.append(
                        replace(
                            moving,
                            target_root=target_root_id,
                            strategy="superseded",
                            overridden_by=preferred_winner.name,
                            physical_root=str(target_root_resolved),
                        )
                    )
                    continue
                if moving.strategy == "superseded" and preferred_winner != mod_dir:
                    records.append(
                        replace(
                            moving,
                            target_root=target_root_id,
                            strategy="superseded",
                        )
                    )
                    continue
                if moving.physical_root and moving.strategy != "superseded":
                    recorded_old_root = Path(moving.physical_root).resolve()
                    if old_root_resolved is None or old_root_resolved != recorded_old_root:
                        raise DeploymentOwnershipError(
                            f"Recorded physical root '{recorded_old_root}' for "
                            f"'{moving.rel_path}' no longer matches current root "
                            f"'{old_root_resolved}'; reconcile before switching runtimes",
                            conflicts=[old_path] if old_path is not None else [],
                        )
                if (
                    moving.strategy != "superseded"
                    and old_path is not None
                    and os.path.lexists(old_path)
                    and not _owns_deployed_file(
                        moving, old_path, item, expected_root=old_root_resolved
                    )
                ):
                    raise DeploymentOwnershipError(
                        f"Cannot switch runtime for '{moving.rel_path}': existing file at "
                        f"'{old_path}' was modified externally and does not match the "
                        "managed deployment",
                        conflicts=[old_path],
                    )
                if moving.sha256:
                    pre_source_sha = compute_file_sha256(item)
                    if pre_source_sha != moving.sha256:
                        raise DeploymentOwnershipError(
                            f"Staged source '{item}' no longer matches recorded digest for "
                            f"'{moving.rel_path}'; reconcile before switching runtimes",
                            conflicts=[item],
                        )
                if os.path.lexists(destination):
                    if not _owns_deployed_file(
                        moving, destination, item, expected_root=target_root_resolved
                    ):
                        raise FileExistsError(
                            f"Runtime deployment destination is occupied: {destination}"
                        )
                else:
                    allow_replace = False

            if preserve_superseded and conflict_service and game_id and has_superseded_dominants:
                try:
                    active_prof = (
                        active_superseded_prof
                        if active_superseded_prof is not None
                        else (profile_id or conflict_service.get_active_profile_id(game_id))
                    )
                    dom_winner = None
                    if hasattr(conflict_service, "get_path_superseded_by"):
                        ancestry_kwargs = (
                            {"overwrite_ancestry": overwrite_ancestry}
                            if overwrite_ancestry is not None
                            else {}
                        )
                        dom_winner = conflict_service.get_path_superseded_by(
                            game_domain=game_id,
                            profile_id=active_prof,
                            mod_uid=mod_uid,
                            rel_path=rel_path.as_posix(),
                            actual_deployed_path=destination,
                            source_folder=mod_dir.name,
                            **ancestry_kwargs,
                        )
                    elif conflict_service.is_path_superseded(
                        game_domain=game_id,
                        profile_id=active_prof,
                        mod_uid=mod_uid,
                        rel_path=rel_path.as_posix(),
                        actual_deployed_path=destination,
                        source_folder=mod_dir.name,
                    ):
                        dom_winner = ""

                    if dom_winner is not None:
                        logger.debug(
                            "Preserved superseded file %s for mod %s (overridden by %s)",
                            rel_path,
                            mod_uid,
                            dom_winner or "dominant",
                        )
                        records.append(
                            DeploymentRecord(
                                rel_path=dest_rel.as_posix(),
                                strategy="superseded",
                                source_rel_path=rel_path.as_posix(),
                                sha256=compute_file_sha256(item),
                                overridden_by=dom_winner or None,
                                target_root=target_root_id,
                                physical_root=str(target_root_dir.resolve()),
                            )
                        )
                        continue
                except Exception as e:
                    logger.debug("Failed checking supersede status during staging: %s", e)

            preserve_deployment_path(
                destination,
                target_root_dir,
                unlink_only=True,
                verified_dirs=active_verified_dirs,
                require_published_match=not allow_replace,
            )
            if os.path.lexists(destination) and not (
                destination.is_dir() and not destination.is_symlink()
            ):
                owned_by_self = False
                if old_manifest and old_manifest.deployed_files:
                    dest_rel_posix = dest_rel.as_posix().casefold()
                    for old_rec in old_manifest.deployed_files:
                        if (
                            old_rec.target_root or "game_root"
                        ) == target_root_id and old_rec.rel_path.casefold() == dest_rel_posix:
                            old_src = mod_dir / (old_rec.source_rel_path or old_rec.rel_path)
                            if _owns_deployed_file(
                                old_rec,
                                destination,
                                old_src,
                                expected_root=target_root_resolved,
                            ):
                                owned_by_self = True
                                break
                if not owned_by_self and not _has_other_manifest_provider(
                    target_root_resolved,
                    dest_rel.as_posix(),
                    mod_dir,
                    conflict_service=conflict_service,
                    game_id=game_id,
                    profile_id=profile_id,
                    target_root_id=target_root_id,
                    mod_uid=mod_uid,
                    destination=destination,
                    require_live_ownership=True,
                ):
                    _preserve_unmanaged_original(
                        destination,
                        target_root_resolved,
                        dest_rel.as_posix(),
                        transaction=_deployment_transaction.get(),
                    )

            pre_source_st = os.lstat(item) if isinstance(strategy, CopyStrategy) else None
            deploy_result = DeployResult()
            try:
                strategy.deploy(
                    item,
                    destination,
                    target_root_dir,
                    deployment_root_resolved=target_root_resolved,
                    verified_dirs=active_verified_dirs,
                    source_verified=True,
                    allow_replace=allow_replace,
                    result=deploy_result,
                )
            except OSError as err:
                if (
                    not isinstance(strategy, HardlinkStrategy)
                    or err.errno not in _HARDLINK_FALLBACK_ERRNOS
                ):
                    raise
                strategy = plugin.get_deployment_strategy(rel_path, can_hardlink=False)
                if isinstance(strategy, CopyStrategy):
                    pre_source_st = os.lstat(item)
                deploy_result = DeployResult()
                strategy.deploy(
                    item,
                    destination,
                    target_root_dir,
                    deployment_root_resolved=target_root_resolved,
                    verified_dirs=active_verified_dirs,
                    source_verified=True,
                    allow_replace=allow_replace,
                    result=deploy_result,
                )
            deployed_paths.append(destination)
            if runtime_switch is not None:
                runtime_switch.deployed_paths.add(destination)
                runtime_switch.deployed_providers[destination] = mod_dir.name

            if isinstance(strategy, CopyStrategy):
                strat_name = "copy"
            elif isinstance(strategy, HardlinkStrategy):
                strat_name = "hardlink"
            else:
                strat_name = "symlink"

            if isinstance(strategy, CopyStrategy):
                sha = (
                    deploy_result.sha256
                    if deploy_result.sha256 is not None
                    else compute_file_sha256(destination)
                )
            else:
                sha = compute_file_sha256(item)

            pub_stat = (
                deploy_result.dest_stat
                if deploy_result.dest_stat is not None
                else os.lstat(destination)
            )
            pub_symlink_target = deploy_result.symlink_target
            if pub_symlink_target is None and stat.S_ISLNK(pub_stat.st_mode):
                pub_symlink_target = os.readlink(destination)
            pub_identity = PublishedFileIdentity(
                dev=pub_stat.st_dev,
                ino=pub_stat.st_ino,
                size=pub_stat.st_size,
                mtime_ns=pub_stat.st_mtime_ns,
                mode_type=stat.S_IFMT(pub_stat.st_mode),
                sha256=sha if stat.S_ISREG(pub_stat.st_mode) else None,
                symlink_target=pub_symlink_target,
            )
            if journal is not None:
                journal.record_published(destination, pub_identity)
            if runtime_switch is not None:
                runtime_switch.published[destination] = pub_identity

            if isinstance(strategy, CopyStrategy):
                if (
                    runtime_switch is not None
                    and moving is not None
                    and moving.sha256
                    and sha != moving.sha256
                ):
                    raise DeploymentOwnershipError(
                        f"Copied snapshot for '{item}' diverged from recorded digest",
                        conflicts=[item],
                    )
                post_source_st = os.lstat(item)
                post_source_sha = compute_file_sha256(item)
                if post_source_sha != sha or (
                    pre_source_st is not None
                    and (post_source_st.st_dev, post_source_st.st_ino)
                    != (pre_source_st.st_dev, pre_source_st.st_ino)
                ):
                    raise DeploymentOwnershipError(
                        f"Staged source '{item}' changed during copy deployment of '{dest_rel}'",
                        conflicts=[item],
                    )
            elif (
                runtime_switch is not None
                and moving is not None
                and moving.sha256
                and sha != moving.sha256
            ):
                raise DeploymentOwnershipError(
                    f"Staged source '{item}' changed during deployment of '{dest_rel}'",
                    conflicts=[item],
                )

            records.append(
                DeploymentRecord(
                    rel_path=dest_rel.as_posix(),
                    strategy=strat_name,
                    source_rel_path=rel_path.as_posix(),
                    sha256=sha,
                    target_root=target_root_id,
                    physical_root=str(target_root_resolved),
                    deployment_id=uuid.uuid4().hex,
                    dest_dev=pub_stat.st_dev if strat_name == "copy" else None,
                    dest_ino=pub_stat.st_ino if strat_name == "copy" else None,
                    dest_size=pub_stat.st_size if strat_name == "copy" else None,
                    dest_mtime_ns=pub_stat.st_mtime_ns if strat_name == "copy" else None,
                )
            )

    if moving_records:
        raise FileNotFoundError(
            f"Staging sources are missing in {mod_dir}: {', '.join(moving_records)}"
        )

    # Undeploy obsolete files recorded in old_manifest that are no longer in new records
    if old_manifest and old_manifest.deployed_files:
        new_deployed_rel_paths = {(r.target_root, r.rel_path) for r in records}
        obsolete_records = [
            r
            for r in old_manifest.deployed_files
            if (r.target_root, r.rel_path) not in new_deployed_rel_paths
        ]
        if obsolete_records:
            resolved_prof = profile_id or (
                conflict_service.get_active_profile_id(game_id)
                if conflict_service and game_id
                else "default"
            )
            parents_to_clean: set[tuple[Path, Path]] = set()
            new_paths_by_fold: dict[tuple[str, str], list[str]] = defaultdict(list)
            for new_record in records:
                new_paths_by_fold[
                    (new_record.target_root or "game_root", new_record.rel_path.casefold())
                ].append(new_record.rel_path)
            for obs_rec in obsolete_records:
                root_id = obs_rec.target_root or "game_root"
                root = resolved_target_roots.get(root_id)
                obs_root_resolved = resolved_target_root_paths.get(root_id)
                active_root_id = runtime_selection.destination_id(plugin, obs_rec)
                if active_root_id != root_id:
                    if obs_rec.physical_root and obs_rec.strategy != "superseded":
                        recorded_obs_root = Path(obs_rec.physical_root).resolve()
                        if obs_root_resolved is None or obs_root_resolved != recorded_obs_root:
                            raise DeploymentOwnershipError(
                                f"Recorded physical root '{recorded_obs_root}' for "
                                f"'{obs_rec.rel_path}' no longer matches current root "
                                f"'{obs_root_resolved}'; refusing to remove from redirected "
                                "directory",
                                conflicts=[root / obs_rec.rel_path] if root is not None else [],
                            )
                    if root is None or root == resolved_target_roots.get(active_root_id):
                        continue
                    old_path = root / obs_rec.rel_path
                    source = mod_dir / (obs_rec.source_rel_path or obs_rec.rel_path)
                    # A pack may have been replaced externally in the inactive runtime.
                    if not _owns_deployed_file(
                        obs_rec, old_path, source, expected_root=obs_root_resolved
                    ):
                        continue
                case_match_owned = False
                if root is not None:
                    old_path = root / obs_rec.rel_path
                    aliases_new = False
                    for new_rel_path in new_paths_by_fold.get(
                        (root_id, obs_rec.rel_path.casefold()), ()
                    ):
                        new_path = root / new_rel_path
                        try:
                            aliases_new = os.path.samefile(
                                old_path.parent, new_path.parent
                            ) and os.path.samefile(old_path, new_path)
                            if aliases_new:
                                entries = {entry.name for entry in old_path.parent.iterdir()}
                                if (
                                    old_path.name != new_path.name
                                    and {old_path.name, new_path.name} <= entries
                                ):
                                    aliases_new = False
                        except FileNotFoundError:
                            aliases_new = False
                        if aliases_new:
                            break
                        obs_src = mod_dir / (obs_rec.source_rel_path or obs_rec.rel_path)
                        if not os.path.lexists(obs_src) and _owns_deployed_file(
                            obs_rec, old_path, mod_dir / new_rel_path
                        ):
                            case_match_owned = True
                    if aliases_new:
                        continue
                _undeploy_record(
                    obs_rec,
                    mod_uid=mod_uid,
                    mod_dir_name=mod_dir.name,
                    resolved_target_roots=resolved_target_roots,
                    plugin=plugin,
                    conflict_service=conflict_service,
                    game_id=game_id,
                    resolved_profile_id=resolved_prof,
                    redeploy_fallbacks=True,
                    parents_to_clean=parents_to_clean,
                    resolved_target_root_paths=resolved_target_root_paths,
                    mod_dir=mod_dir,
                    check_ownership=(active_root_id == root_id and not case_match_owned),
                )
            if parents_to_clean:
                if journal is not None:
                    journal.record_cleanup_parents(parents_to_clean)
                else:
                    _cleanup_parent_directories(parents_to_clean)
    # Save deployment manifest
    manifest = DeploymentManifest(
        mod_uid=mod_uid,
        file_name=file_name,
        deployed_files=records,
        deployment_root=str(deployment_root.resolve()),
    )
    manifest.save(manifest_path)
    if conflict_service and hasattr(conflict_service, "cache_manifest"):
        try:
            conflict_service.cache_manifest(manifest_path, manifest)
        except Exception as err:
            logger.debug("Optional manifest caching failed for %s: %s", manifest_path, err)

    if clear_conflict_cache and conflict_service and hasattr(conflict_service, "clear_cache"):
        conflict_service.clear_cache()

    logger.debug("Staged %d file(s) for mod at %s", len(deployed_paths), mod_dir.name)
    return deployed_paths


@deployment_transaction()
@timed("fs")
def disable_mod(
    mod_dir: Path,
    deployment_root: Path,
    plugin: BaseGamePlugin | None = None,
    conflict_service: Any | None = None,
    game_id: str | None = None,
    profile_id: str | None = None,
    clear_conflict_cache: bool = True,
    redeploy_fallbacks: bool = True,
    staging_index: "StagingIndex | None" = None,
) -> None:
    """
    Disables a mod by undeploying files from the deployment root.
    Reads .dmm_manifest.json if present, or falls back to scanning files.
    If subordinate active providers exist for an undeployed file, automatically
    and atomically falls back to redeploying the next highest-priority provider's version.
    """
    if plugin is None:
        try:
            game_identifier = game_id or mod_dir.parent.name
            plugin = plugin_registry.find_plugin(game_identifier)
        except Exception as e:
            logger.debug("Plugin lookup failed in disable_mod: %s", e)

    if not game_id and plugin:
        game_id = plugin.domain_name or plugin.game_id

    if redeploy_fallbacks and conflict_service is None and game_id:
        from contextlib import ExitStack, closing

        with ExitStack() as resources:
            try:
                from dunamodmanager.core.config import config
                from dunamodmanager.core.db.manager import DatabaseManager
                from dunamodmanager.core.services.conflict_service import ConflictService

                db = resources.enter_context(closing(DatabaseManager(config.db_path)))
                fallback = resources.enter_context(closing(ConflictService(db)))
            except Exception as e:
                logger.debug("Could not initialize fallback conflict_service: %s", e)
            else:
                return disable_mod(
                    mod_dir,
                    deployment_root,
                    plugin=plugin,
                    conflict_service=fallback,
                    game_id=game_id,
                    profile_id=profile_id,
                    clear_conflict_cache=clear_conflict_cache,
                    redeploy_fallbacks=redeploy_fallbacks,
                    staging_index=staging_index,
                )

    resolved_profile_id = profile_id or (
        conflict_service.get_active_profile_id(game_id)
        if conflict_service and game_id
        else "default"
    )

    resolved_target_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    if isinstance(plugin, BaseGamePlugin) and hasattr(plugin, "resolve_target_roots"):
        try:
            roots = plugin.resolve_target_roots(deployment_root=deployment_root)
            if isinstance(roots, dict):
                resolved_target_roots.update(roots)
        except Exception as e:
            logger.debug("Failed resolving target roots in disable_mod: %s", e)

    resolved_target_root_paths: dict[str, Path] = {
        root_id: root_path.resolve() for root_id, root_path in resolved_target_roots.items()
    }

    manifest_path = mod_dir / ".dmm_manifest.json"
    # Read manifest before creating the rollback hardlink so os.link() bumping
    # st_ctime_ns does not needlessly invalidate conflict_service's warm cache.
    manifest = (
        conflict_service.get_manifest_strict(manifest_path)
        if conflict_service and hasattr(conflict_service, "get_manifest_strict")
        else DeploymentManifest.load_strict(manifest_path)
    )
    if manifest is None and os.path.lexists(manifest_path):
        # Do not let a caching helper swallow unreadable or malformed manifests.
        manifest = DeploymentManifest.load_strict(manifest_path)
    preserve_deployment_path(manifest_path, mod_dir, unlink_only=True)
    journal = _deployment_transaction.get()
    if journal is not None and conflict_service is not None:
        journal._conflict_services.append(conflict_service)
    removed_count = 0
    parents_to_clean: set[tuple[Path, Path]] = set()
    deployment_root_resolved = resolved_target_root_paths["game_root"]
    sym_strat = SymlinkStrategy()

    if manifest is not None:
        mod_uid = manifest.mod_uid
        ownership_conflicts: list[Path] = []
        manifest_index_ctx = (
            conflict_service.manifest_provider_index_scope()
            if conflict_service is not None
            and hasattr(conflict_service, "manifest_provider_index_scope")
            else nullcontext()
        )
        with manifest_index_ctx:
            root_has_originals: dict[str, bool] = {}
            seen_rel_keys: set[tuple[str, str]] = set()
            skip_record_indices: set[int] = set()
            has_duplicate_rel_keys = False
            for idx, record in enumerate(manifest.deployed_files):
                if record.strategy == "superseded":
                    continue
                target_root_id = getattr(record, "target_root", None) or "game_root"
                rel_key = (target_root_id, record.rel_path.casefold())
                if rel_key in seen_rel_keys:
                    has_duplicate_rel_keys = True
                else:
                    seen_rel_keys.add(rel_key)
                target_root_dir = resolved_target_roots.get(target_root_id)
                if target_root_dir is None:
                    continue
                destination = target_root_dir / record.rel_path
                if os.path.lexists(destination):
                    target_root_resolved = resolved_target_root_paths.get(
                        target_root_id, target_root_dir.resolve()
                    )
                    DeploymentStrategy._validate_parent(
                        destination.parent, target_root_dir, target_root_resolved
                    )
                    source = mod_dir / (record.source_rel_path or record.rel_path)
                    if not _owns_deployed_file(
                        record, destination, source, expected_root=target_root_resolved
                    ):
                        if _has_other_manifest_provider(
                            target_root_resolved,
                            record.rel_path,
                            mod_dir,
                            conflict_service=conflict_service,
                            game_id=game_id,
                            profile_id=resolved_profile_id,
                            target_root_id=target_root_id,
                            mod_uid=mod_uid,
                            destination=destination,
                            require_live_ownership=True,
                        ):
                            skip_record_indices.add(idx)
                            continue
                        ownership_conflicts.append(destination)
            if ownership_conflicts:
                conflict_list = ", ".join(str(p) for p in ownership_conflicts)
                raise DeploymentOwnershipError(
                    f"Cannot disable '{mod_dir.name}': modified or replaced files require repair: "
                    f"{conflict_list}",
                    conflicts=ownership_conflicts,
                )
            for root_id, root_resolved in resolved_target_root_paths.items():
                root_has_originals[root_id] = _has_original_backups_for_root(root_resolved)
            for idx, record in enumerate(manifest.deployed_files):
                if idx in skip_record_indices:
                    logger.debug(
                        "Skipping %s during disable of %s: live entry is owned by another mod",
                        record.rel_path,
                        mod_dir.name,
                    )
                    continue
                target_root_id = getattr(record, "target_root", None) or "game_root"
                if _undeploy_record(
                    record,
                    mod_uid=mod_uid,
                    mod_dir_name=mod_dir.name,
                    resolved_target_roots=resolved_target_roots,
                    plugin=plugin,
                    conflict_service=conflict_service,
                    game_id=game_id,
                    resolved_profile_id=resolved_profile_id,
                    redeploy_fallbacks=redeploy_fallbacks,
                    parents_to_clean=parents_to_clean,
                    sym_strat=sym_strat,
                    resolved_target_root_paths=resolved_target_root_paths,
                    staging_index=staging_index,
                    mod_dir=mod_dir,
                    restore_originals=root_has_originals.get(target_root_id, True),
                    check_ownership=has_duplicate_rel_keys,
                ):
                    removed_count += 1
        manifest_path.unlink(missing_ok=True)
        if conflict_service and hasattr(conflict_service, "invalidate_manifest"):
            try:
                conflict_service.invalidate_manifest(manifest_path)
            except Exception as err:
                logger.debug("Optional manifest invalidation failed for %s: %s", manifest_path, err)
    else:
        # Legacy staged mods without a manifest require positive link/inode ownership
        # evidence before removing or replacing any destination file.
        for walk_root, walk_dirs, walk_files in os.walk(mod_dir, onerror=_raise_walk_error):
            walk_dirs[:] = [d for d in walk_dirs if not d.casefold().startswith(".dmm_")]
            for file_entry in walk_files:
                if file_entry.casefold().startswith(".dmm_"):
                    continue
                item = Path(walk_root) / file_entry
                if not item.is_file():
                    continue
                rel_path = item.relative_to(mod_dir)
                destination = deployment_root / rel_path

                # Fast check: if destination does not exist and parent does not exist,
                # this mod never deployed this file to deployment_root.
                dest_exists = destination.is_symlink() or destination.exists()
                parent_exists = destination.parent.exists() and destination.parent.is_dir()
                if not dest_exists and not parent_exists:
                    continue

                if (
                    not dest_exists
                    and parent_exists
                    and plugin
                    and plugin.deploy_order.enabled
                    and plugin.deploy_order.renames_deployed_files
                    and plugin.deploy_order.is_orderable_path(rel_path)
                    and destination.parent.resolve().is_relative_to(deployment_root_resolved)
                ):
                    try:
                        item_resolved = item.resolve()
                        for cand in sorted(destination.parent.iterdir(), key=lambda p: p.name):
                            if cand.name.startswith(".dmm_"):
                                continue
                            if cand.suffix.lower() != rel_path.suffix.lower():
                                continue
                            if (cand.is_symlink() and cand.resolve() == item_resolved) or (
                                cand.is_file() and os.path.samefile(cand, item)
                            ):
                                destination = cand
                                dest_exists = True
                                break
                    except OSError as err:
                        logger.debug(
                            "Failed scanning %s for legacy renamed deployment of %s: %s",
                            destination.parent,
                            item,
                            err,
                        )

                if not dest_exists:
                    continue

                strat = sym_strat
                if plugin:
                    can_hardlink = is_same_device(mod_dir, deployment_root)
                    strat = plugin.get_deployment_strategy(rel_path, can_hardlink=can_hardlink)
                if isinstance(strat, IgnoreStrategy):
                    continue
                # Without a manifest digest, copy files lack positive ownership proof.
                if isinstance(strat, CopyStrategy):
                    continue
                strategy_name = "hardlink" if isinstance(strat, HardlinkStrategy) else "symlink"
                if plugin is None and strategy_name == "symlink" and not destination.is_symlink():
                    try:
                        if os.path.samefile(destination, item):
                            strategy_name = "hardlink"
                    except OSError as err:
                        logger.debug(
                            "Could not compare inode for legacy entry %s and %s: %s",
                            destination,
                            item,
                            err,
                        )
                record = DeploymentRecord(
                    rel_path=destination.relative_to(deployment_root).as_posix(),
                    source_rel_path=rel_path.as_posix(),
                    strategy=strategy_name,
                )
                if not _owns_deployed_file(record, destination, item):
                    continue
                _undeploy_record(
                    record,
                    mod_uid=extract_mod_uid_from_staging_dir_name(mod_dir.name),
                    mod_dir_name=mod_dir.name,
                    resolved_target_roots=resolved_target_roots,
                    plugin=plugin,
                    conflict_service=conflict_service,
                    game_id=game_id,
                    resolved_profile_id=resolved_profile_id,
                    redeploy_fallbacks=redeploy_fallbacks,
                    parents_to_clean=parents_to_clean,
                    sym_strat=sym_strat,
                    resolved_target_root_paths=resolved_target_root_paths,
                    staging_index=staging_index,
                    mod_dir=mod_dir,
                )
                removed_count += 1

    if parents_to_clean:
        if journal is not None:
            journal.record_cleanup_parents(parents_to_clean)
        else:
            _cleanup_parent_directories(parents_to_clean)

    if clear_conflict_cache and conflict_service and hasattr(conflict_service, "clear_cache"):
        conflict_service.clear_cache()

    logger.debug("Disabled mod at %s (removed %d files)", mod_dir.name, removed_count)


def read_staging_marker(staging_dir: Path) -> tuple[str | None, str | None]:
    """Read a staging directory's .dmm_staged marker without masking read errors.

    Returns ``(file_name, None)`` when present and valid, ``(None, None)`` when absent,
    and ``(None, error_message)`` when unreadable, invalid UTF-8, empty, or unsafe.
    """
    marker = staging_dir / ".dmm_staged"
    try:
        st = marker.lstat()
    except FileNotFoundError:
        return None, None
    except OSError as err:
        logger.warning("Failed inspecting staging marker '%s': %s", marker, err)
        return None, str(err)
    if stat.S_ISLNK(st.st_mode):
        msg = "Staging marker must not be a symlink"
        logger.warning("Invalid staging marker '%s': %s", marker, msg)
        return None, msg
    if not stat.S_ISREG(st.st_mode):
        msg = "Staging marker must be a regular file"
        logger.warning("Invalid staging marker '%s': %s", marker, msg)
        return None, msg
    try:
        value = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as err:
        logger.warning("Failed reading staging marker '%s': %s", marker, err)
        return None, str(err)
    if not value:
        msg = "Staging marker is empty"
        logger.warning("Invalid staging marker '%s': %s", marker, msg)
        return None, msg
    return value, None


@dataclass(slots=True)
class StagingIndex:
    """Pre-computed thread-safe index of existing staging directories for O(1) lookups."""

    exact_dirs: dict[str, Path]
    mod_uid_dirs: dict[str, list[Path]]
    all_dirs: set[Path]
    staging_root: Path
    staged_files: dict[Path, str] = field(default_factory=dict)
    unreadable_markers: dict[Path, str] = field(default_factory=dict)
    root_errors: dict[Path, str] = field(default_factory=dict)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False, compare=False)

    def register(self, staging_dir: Path, file_name: str | None = None) -> None:
        """Record a newly created or updated staging directory in the operation index."""
        extracted_uid = extract_mod_uid_from_staging_dir_name(staging_dir.name)
        with self._lock:
            self.exact_dirs[staging_dir.name] = staging_dir
            self.all_dirs.add(staging_dir)
            if extracted_uid:
                uid_list = self.mod_uid_dirs.setdefault(extracted_uid, [])
                if staging_dir not in uid_list:
                    uid_list.append(staging_dir)
            if file_name is not None:
                self.staged_files[staging_dir] = file_name
                self.unreadable_markers.pop(staging_dir, None)

    def unregister(self, staging_dir: Path) -> None:
        """Remove an unstaged or rolled-back directory from the operation index."""
        extracted_uid = extract_mod_uid_from_staging_dir_name(staging_dir.name)
        with self._lock:
            if self.exact_dirs.get(staging_dir.name) == staging_dir:
                self.exact_dirs.pop(staging_dir.name, None)
            self.all_dirs.discard(staging_dir)
            self.staged_files.pop(staging_dir, None)
            self.unreadable_markers.pop(staging_dir, None)
            if extracted_uid and extracted_uid in self.mod_uid_dirs:
                remaining = [p for p in self.mod_uid_dirs[extracted_uid] if p != staging_dir]
                if remaining:
                    self.mod_uid_dirs[extracted_uid] = remaining
                else:
                    self.mod_uid_dirs.pop(extracted_uid, None)


def _get_staging_roots_to_check(game_id: str, staging_root: Path) -> list[Path]:
    """Return all candidate staging roots for a game (display name, domain name, aliases)."""
    roots = [staging_root]
    if isinstance(config.staging_root, Path) and config.staging_root.exists():
        from dunamodmanager.core.parser import get_game_domain
        from dunamodmanager.core.plugins.registry import plugin_registry

        domain = get_game_domain(game_id)
        candidates = {domain, game_id}
        plugin = plugin_registry.find_plugin(game_id) or plugin_registry.find_plugin(domain)
        if plugin:
            for attr in ("game_id", "display_name", "domain_name"):
                val = getattr(plugin, attr, None)
                if val:
                    candidates.add(val)

        for alt_name in candidates:
            if not alt_name:
                continue
            alt_root = config.staging_root / alt_name
            if alt_root != staging_root and alt_root.exists() and alt_root.is_dir():
                roots.append(alt_root)
    return roots


@timed("fs")
def build_staging_index(game_id: str, mod_uids: set[str] | None = None) -> StagingIndex:
    """Build an in-memory index of all existing staging directories for a game.

    Eliminates repeated full-directory scans during bulk operations.
    """
    staging_root = config.get_game_staging_dir(game_id)
    roots_to_check = _get_staging_roots_to_check(game_id, staging_root)

    exact_dirs: dict[str, Path] = {}
    mod_uid_dirs: dict[str, list[Path]] = defaultdict(list)
    all_dirs: set[Path] = set()
    staged_files: dict[Path, str] = {}
    unreadable_markers: dict[Path, str] = {}
    root_errors: dict[Path, str] = {}

    for root in roots_to_check:
        if not root.exists() or not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir(), key=lambda entry: entry.name)
        except OSError as e:
            logger.warning("Failed building staging index from root '%s': %s", root, e)
            root_errors[root] = str(e)
            continue
        for p in entries:
            extracted_uid = extract_mod_uid_from_staging_dir_name(p.name)
            if mod_uids is not None and extracted_uid not in mod_uids:
                continue
            try:
                is_dir = p.is_dir()
            except OSError as e:
                logger.warning("Failed inspecting staging entry '%s': %s", p, e)
                root_errors[p] = str(e)
                continue
            if is_dir:
                exact_dirs[p.name] = p
                all_dirs.add(p)
                if extracted_uid:
                    mod_uid_dirs[extracted_uid].append(p)
                marker_value, marker_err = read_staging_marker(p)
                if marker_err is not None:
                    unreadable_markers[p] = marker_err
                elif marker_value is not None:
                    staged_files[p] = marker_value

    return StagingIndex(
        exact_dirs=exact_dirs,
        mod_uid_dirs=mod_uid_dirs,
        all_dirs=all_dirs,
        staging_root=staging_root,
        staged_files=staged_files,
        unreadable_markers=unreadable_markers,
        root_errors=root_errors,
    )


def _find_matching_staging_dir(
    matches: list[Path],
    mod_uid: str,
    mod_name: str,
    safe_name: str,
    file_name: str | None = None,
    staged_files_map: dict[Path, str] | None = None,
    unreadable_markers: dict[Path, str] | set[Path] | None = None,
) -> Path | None:
    if not matches:
        return None
    clean_s = safe_name.lower().replace("_", "").removesuffix(str(mod_uid))

    def _get_marker_state(p: Path) -> tuple[str | None, bool]:
        if unreadable_markers is not None and p in unreadable_markers:
            return None, True
        if staged_files_map is not None and p in staged_files_map:
            return staged_files_map[p], False
        if staged_files_map is not None:
            return None, False
        value, err = read_staging_marker(p)
        return value, err is not None

    # 1. Exact marker match for file_name takes precedence for multi-package/variant mods
    if file_name:
        for cand in matches:
            marker_file, unreadable = _get_marker_state(cand)
            if not unreadable and marker_file and marker_file == file_name:
                return cand
    if not mod_name:
        return matches[0] if len(matches) == 1 else None

    for cand in matches:
        cand_stem = cand.name.lower().replace("_", "").removesuffix(str(mod_uid))
        if cand_stem == clean_s:
            marker_file, unreadable = _get_marker_state(cand)
            if unreadable and file_name:
                continue
            if not file_name or not marker_file or marker_file == file_name:
                return cand

    return None


def get_mod_staging_dir(
    game_id: str,
    mod_uid: str,
    mod_name: str,
    staging_index: StagingIndex | None = None,
    file_name: str | None = None,
) -> Path:
    """Returns the staging directory for a specific mod."""
    mod_uid = normalize_mod_uid(mod_uid)
    safe_name = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", mod_name)
    dir_name = f"{safe_name}_{mod_uid}"

    if staging_index is not None:
        lock = getattr(staging_index, "_lock", None)
        if lock is not None:
            with lock:
                if dir_name in staging_index.exact_dirs:
                    exact_cand = staging_index.exact_dirs[dir_name]
                    exact_marker = staging_index.staged_files.get(exact_cand)
                    exact_unreadable = exact_cand in staging_index.unreadable_markers
                    if not file_name or (
                        not exact_unreadable and (not exact_marker or exact_marker == file_name)
                    ):
                        return exact_cand

                matches_snap = list(staging_index.mod_uid_dirs.get(str(mod_uid), ()))
                staged_files_snap = (
                    {
                        p: staging_index.staged_files[p]
                        for p in matches_snap
                        if p in staging_index.staged_files
                    }
                    if matches_snap
                    else {}
                )
                unreadable_snap = {p for p in matches_snap if p in staging_index.unreadable_markers}
                staging_root_snap = staging_index.staging_root
        else:
            if dir_name in staging_index.exact_dirs:
                exact_cand = staging_index.exact_dirs[dir_name]
                exact_marker = staging_index.staged_files.get(exact_cand)
                exact_unreadable = exact_cand in staging_index.unreadable_markers
                if not file_name or (
                    not exact_unreadable and (not exact_marker or exact_marker == file_name)
                ):
                    return exact_cand
            matches_snap = list(staging_index.mod_uid_dirs.get(str(mod_uid), ()))
            staged_files_snap = staging_index.staged_files
            unreadable_snap = set(staging_index.unreadable_markers)
            staging_root_snap = staging_index.staging_root

        cand = _find_matching_staging_dir(
            matches=matches_snap,
            mod_uid=mod_uid,
            mod_name=mod_name,
            safe_name=safe_name,
            file_name=file_name,
            staged_files_map=staged_files_snap,
            unreadable_markers=unreadable_snap,
        )
        if cand is not None:
            return cand

        return staging_root_snap / dir_name

    staging_root = config.get_game_staging_dir(game_id)
    target = staging_root / dir_name
    if target.exists():
        marker, marker_err = read_staging_marker(target)
        if not file_name or (marker_err is None and (not marker or marker == file_name)):
            return target

    # Also check alternate roots (display name vs domain name)
    roots_to_check = _get_staging_roots_to_check(game_id, staging_root)
    for alt_root in roots_to_check:
        alt_target = alt_root / dir_name
        if alt_target.exists():
            marker, marker_err = read_staging_marker(alt_target)
            if not file_name or (marker_err is None and (not marker or marker == file_name)):
                return alt_target

    # Fall back to matching existing directory ending with _{mod_uid}
    matches: list[Path] = []
    for root in roots_to_check:
        if not root.exists() or not root.is_dir():
            continue
        try:
            matches.extend(
                p
                for p in sorted(root.iterdir(), key=lambda entry: entry.name)
                if p.is_dir()
                and (p.name.endswith(f"_{mod_uid}") or p.name.startswith(f"{mod_uid}_"))
            )
        except OSError as e:
            logger.debug("Failed iterating root '%s' for staging match: %s", root, e)

    cand = _find_matching_staging_dir(
        matches=matches,
        mod_uid=mod_uid,
        mod_name=mod_name,
        safe_name=safe_name,
        file_name=file_name,
    )
    if cand is not None:
        return cand

    return target


def get_staged_file_name(
    game_id: str,
    mod_uid: str,
    mod_name: str,
    staging_dir: Path | None = None,
    staging_index: StagingIndex | None = None,
    file_name: str | None = None,
) -> str | None:
    """
    Returns the filename of the archive currently extracted in the staging
    directory, or None if no staging directory or marker exists.
    """
    if staging_dir is None:
        staging_dir = get_mod_staging_dir(
            game_id,
            mod_uid,
            mod_name,
            staging_index=staging_index,
            file_name=file_name,
        )
    if not staging_dir.exists():
        return None
    if staging_index is not None:
        lock = getattr(staging_index, "_lock", None)
        if lock is not None:
            with lock:
                if staging_dir in staging_index.unreadable_markers:
                    return None
                cached_marker = staging_index.staged_files.get(staging_dir)
        else:
            if staging_dir in staging_index.unreadable_markers:
                return None
            cached_marker = staging_index.staged_files.get(staging_dir)
        if cached_marker is not None:
            return cached_marker
    marker_value, marker_err = read_staging_marker(staging_dir)
    if marker_err is not None:
        return None
    return marker_value


@timed("fs")
def extract_mod_to_staging(
    archive_path: Path,
    game_id: str,
    mod_uid: str,
    mod_name: str,
    *,
    staging_index: StagingIndex | None = None,
) -> Path:
    """
    Prepares a downloaded mod package in its staging directory.
    Uses an isolated temporary staging directory and atomically swaps it
    into place with rollback protection to prevent corrupt states.
    Returns the path to the staged mod directory.
    """
    if staging_index is not None:
        staging_dir = get_mod_staging_dir(
            game_id,
            mod_uid,
            mod_name,
            staging_index=staging_index,
            file_name=archive_path.name,
        )
    else:
        staging_dir = get_mod_staging_dir(
            game_id,
            mod_uid,
            mod_name,
            file_name=archive_path.name,
        )
    staging_dir.parent.mkdir(parents=True, exist_ok=True)

    with _staging_locks.lock(staging_dir):
        journal = _deployment_transaction.get()
        temp_staging = staging_dir.parent / f"{staging_dir.name}.extract.{uuid.uuid4().hex[:8]}"
        temp_staging.mkdir(parents=True, exist_ok=True)
        logger.info("Staging mod package: %s", archive_path.name)
        logger.debug("Staging %s in %s", archive_path, temp_staging)

        try:
            extract_archive(archive_path, temp_staging)
            marker = temp_staging / ".dmm_staged"
            atomic_write_text(marker, archive_path.name)

            moved_to_journal = (
                journal.preserve_replace_dir(staging_dir, root=staging_dir.parent)
                if journal is not None
                else False
            )
            if moved_to_journal:
                temp_staging.rename(staging_dir)
            elif staging_dir.exists():
                trash_dir: Path | None = staging_dir.with_name(
                    f"{staging_dir.name}.trash.{uuid.uuid4().hex[:8]}"
                )
                staging_dir.rename(trash_dir)

                try:
                    temp_staging.rename(staging_dir)
                    if trash_dir and trash_dir.exists():
                        safe_rmtree(trash_dir, ignore_errors=True)
                except (Exception, KeyboardInterrupt, SystemExit) as swap_err:
                    logger.error(
                        "Failed swapping extracted staging dir %s: %s", staging_dir, swap_err
                    )
                    if trash_dir and trash_dir.exists() and not staging_dir.exists():
                        trash_dir.rename(staging_dir)
                    raise
            else:
                temp_staging.rename(staging_dir)

            if staging_index is not None and hasattr(staging_index, "register"):
                staging_index.register(staging_dir, archive_path.name)
                if journal is not None:
                    journal.add_rollback_callback(
                        lambda idx=staging_index, sdir=staging_dir: _reconcile_staging_index(
                            idx, sdir
                        )
                    )
            return staging_dir
        except (Exception, KeyboardInterrupt, SystemExit) as e:
            logger.error("Failed to stage mod package %s: %s", archive_path, e)
            if temp_staging.exists():
                safe_rmtree(temp_staging, ignore_errors=True)
            raise


def _reconcile_staging_index(staging_index: Any, staging_dir: Path) -> None:
    """Synchronize an operation-scoped StagingIndex entry with post-rollback disk state."""
    if staging_dir.is_dir() and not staging_dir.is_symlink():
        marker = staging_dir / ".dmm_staged"
        staged_file_name: str | None = None
        if marker.is_file():
            try:
                staged_file_name = marker.read_text(encoding="utf-8").strip() or None
            except OSError:
                staged_file_name = None
        if hasattr(staging_index, "register"):
            staging_index.register(staging_dir, staged_file_name)
    elif hasattr(staging_index, "unregister"):
        staging_index.unregister(staging_dir)


@timed("fs")
def unstage_mod(
    game_id: str,
    mod_uid: str,
    mod_name: str,
    file_name: str | None = None,
    staging_dir: Path | None = None,
    *,
    staging_index: StagingIndex | None = None,
) -> None:
    """Removes the staging directory for a mod."""
    if staging_dir is None:
        if staging_index is not None:
            staging_dir = get_mod_staging_dir(
                game_id, mod_uid, mod_name, staging_index=staging_index, file_name=file_name
            )
        else:
            staging_dir = get_mod_staging_dir(game_id, mod_uid, mod_name, file_name=file_name)
    if staging_dir.exists():
        journal = _deployment_transaction.get()
        if journal is not None and journal.preserve_replace_dir(
            staging_dir, root=staging_dir.parent
        ):
            logger.debug("Moved staging directory to transaction backup: %s", staging_dir)
            if staging_index is not None and hasattr(staging_index, "unregister"):
                staging_index.unregister(staging_dir)
                journal.add_rollback_callback(
                    lambda idx=staging_index, sdir=staging_dir: _reconcile_staging_index(idx, sdir)
                )
            return
        if journal is not None:
            journal.preserve(staging_dir, root=staging_dir.parent, unlink_only=True)
        logger.debug("Removing staging directory: %s", staging_dir)
        trash_dir = staging_dir.with_name(f"{staging_dir.name}.trash.{uuid.uuid4().hex[:8]}")
        try:
            staging_dir.rename(trash_dir)
            safe_rmtree(trash_dir, ignore_errors=True)
        except OSError as e:
            logger.debug("Staging rename to trash failed, falling back to safe_rmtree: %s", e)
            safe_rmtree(staging_dir)
        if staging_index is not None and hasattr(staging_index, "unregister"):
            staging_index.unregister(staging_dir)
            if journal is not None:
                journal.add_rollback_callback(
                    lambda idx=staging_index, sdir=staging_dir: _reconcile_staging_index(idx, sdir)
                )
