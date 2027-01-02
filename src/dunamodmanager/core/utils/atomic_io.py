"""Centralized atomic file persistence utilities.

Provides robust, thread-safe, and crash-resilient file persistence using:
- Target directory temporary files via tempfile.NamedTemporaryFile
- Explicit flush and disk fsync
- Atomic directory-level rename via os.replace
- Temporary file cleanup on errors
"""

import json
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, TypeGuard

from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)

_BACKUP_JOURNAL_VERSION = 1
_PENDING_BACKUP_SUFFIX = ".dmm.bak.pending.json"


def fsync_directory(path: Path) -> None:
    """Best-effort sync of directory entries after publishing a file."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as err:
        logger.debug("Failed syncing directory %s: %s", path, err)


def list_file_backups(target_path: Path) -> dict[int, Path]:
    """Return existing backup files by generation, with zero for the latest backup."""
    base_name = f"{target_path.name}.dmm.bak"
    backups: dict[int, Path] = {}
    for path in target_path.parent.iterdir():
        if path.name == base_name:
            if path.is_file():
                backups[0] = path
            continue
        if not path.name.startswith(f"{base_name}."):
            continue
        suffix = path.name[len(base_name) + 1 :]
        if suffix.isascii() and suffix.isdecimal() and suffix[0] != "0" and path.is_file():
            backups[int(suffix)] = path
    return backups


def snapshot_file_backups(target_path: Path) -> dict[Path, bytes]:
    """Capture the current backup generation files and their bytes before rotation."""
    return {path: path.read_bytes() for path in list_file_backups(target_path).values()}


def restore_file_backups(target_path: Path, snapshot: dict[Path, bytes]) -> None:
    """Restore backup generation files to a prior snapshot, removing added slots."""
    current_backups = set(list_file_backups(target_path).values())
    for path, content in sorted(snapshot.items()):
        if path not in current_backups or path.read_bytes() != content:
            atomic_write_bytes(path, content)

    created_backups = current_backups - snapshot.keys()
    for path in created_backups:
        path.unlink(missing_ok=True)
    if created_backups:
        fsync_directory(target_path.parent)


def _is_valid_backup_name(target_name: str, candidate_name: str) -> bool:
    """Return True if candidate_name matches a backup slot filename for target_name."""
    base_name = f"{target_name}.dmm.bak"
    if candidate_name == base_name:
        return True
    if not candidate_name.startswith(f"{base_name}."):
        return False
    suffix = candidate_name[len(base_name) + 1 :]
    return suffix.isascii() and suffix.isdecimal() and suffix[0] != "0"


def _is_safe_sibling_name(value: Any) -> TypeGuard[str]:
    """Return True if value is a plain basename suitable for a sibling file."""
    return (
        isinstance(value, str)
        and bool(value)
        and value not in (".", "..")
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _lstat_id(path: Path) -> tuple[int, int] | None:
    """Return (st_dev, st_ino) for path without following symlinks, or None if missing."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino)


def _safe_unlink(path: Path) -> None:
    """Unlink path if present, logging debug details on OS error."""
    try:
        path.unlink(missing_ok=True)
    except OSError as err:
        logger.debug("Failed unlinking %s: %s", path, err)


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_stat_id(value: Any) -> tuple[int, int] | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and _is_strict_int(value[0])
        and _is_strict_int(value[1])
    ):
        return (value[0], value[1])
    return None


@dataclass(frozen=True, slots=True)
class PendingBackupRotation:
    """Durable plan coordinating backup rotation with atomic target publication."""

    target_path: Path
    journal_path: Path
    staged_target: Path
    staged_backup: Path
    retention: int
    prior_target_id: tuple[int, int]
    new_target_id: tuple[int, int]
    staged_backup_id: tuple[int, int]
    moves: tuple[dict[str, Any], ...]
    prune: tuple[dict[str, Any], ...]


def pending_backup_journal_path(target_path: Path) -> Path:
    """Return the sibling path for a target's pending backup rotation journal."""
    return target_path.with_name(f".{target_path.name}{_PENDING_BACKUP_SUFFIX}")


def _resolve_checked_sibling(parent: Path, parent_resolved: Path, name: str) -> Path | None:
    if not _is_safe_sibling_name(name):
        return None
    candidate = parent / name
    try:
        resolved = candidate.resolve(strict=False)
    except OSError, ValueError:
        return None
    if not resolved.is_relative_to(parent_resolved):
        return None
    return candidate


def _load_pending_backup_rotation(target_path: Path) -> PendingBackupRotation | None:
    journal_path = pending_backup_journal_path(target_path)
    if journal_path.is_symlink():
        logger.error("Refusing symlinked pending backup journal at %s", journal_path)
        return None
    if not journal_path.is_file():
        return None
    try:
        data = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as err:
        logger.error("Unreadable pending backup journal at %s: %s", journal_path, err)
        return None

    if not isinstance(data, dict):
        logger.error("Invalid pending backup journal root at %s", journal_path)
        return None
    if data.get("version") != _BACKUP_JOURNAL_VERSION:
        logger.error("Unsupported pending backup journal version at %s", journal_path)
        return None
    if data.get("target_name") != target_path.name:
        logger.error("Pending backup journal target mismatch at %s", journal_path)
        return None

    retention = data.get("retention")
    if not _is_strict_int(retention) or retention < 1:
        logger.error("Invalid retention in pending backup journal at %s", journal_path)
        return None

    prior_target_id = _parse_stat_id(data.get("prior_target_id"))
    new_target_id = _parse_stat_id(data.get("new_target_id"))
    staged_backup_id = _parse_stat_id(data.get("staged_backup_id"))
    if prior_target_id is None or new_target_id is None or staged_backup_id is None:
        logger.error("Invalid file identifiers in pending backup journal at %s", journal_path)
        return None

    parent = target_path.parent
    parent_resolved = parent.resolve(strict=False)
    staged_target_name = data.get("staged_target")
    staged_backup_name = data.get("staged_backup")
    if not _is_safe_sibling_name(staged_target_name) or not _is_safe_sibling_name(
        staged_backup_name
    ):
        logger.error("Invalid staged file names in pending backup journal at %s", journal_path)
        return None
    staged_target = _resolve_checked_sibling(parent, parent_resolved, staged_target_name)
    staged_backup = _resolve_checked_sibling(parent, parent_resolved, staged_backup_name)
    if staged_target is None or staged_backup is None:
        logger.error("Staged paths escape target directory in %s", journal_path)
        return None

    raw_moves = data.get("moves")
    raw_prune = data.get("prune")
    if not isinstance(raw_moves, list) or not isinstance(raw_prune, list):
        logger.error("Invalid move/prune lists in pending backup journal at %s", journal_path)
        return None

    moves: list[dict[str, Any]] = []
    for item in raw_moves:
        if not isinstance(item, dict):
            return None
        src_name = item.get("src")
        dst_name = item.get("dst")
        src_dev = item.get("src_dev")
        src_ino = item.get("src_ino")
        if (
            not _is_safe_sibling_name(src_name)
            or not _is_safe_sibling_name(dst_name)
            or not _is_valid_backup_name(target_path.name, src_name)
            or not _is_valid_backup_name(target_path.name, dst_name)
            or not _is_strict_int(src_dev)
            or not _is_strict_int(src_ino)
        ):
            logger.error("Invalid move entry in pending backup journal at %s", journal_path)
            return None
        if (
            _resolve_checked_sibling(parent, parent_resolved, src_name) is None
            or _resolve_checked_sibling(parent, parent_resolved, dst_name) is None
        ):
            return None
        moves.append({"src": src_name, "dst": dst_name, "src_dev": src_dev, "src_ino": src_ino})

    prune: list[dict[str, Any]] = []
    for item in raw_prune:
        if not isinstance(item, dict):
            return None
        name = item.get("name")
        dev = item.get("dev")
        ino = item.get("ino")
        if (
            not _is_safe_sibling_name(name)
            or not _is_valid_backup_name(target_path.name, name)
            or not _is_strict_int(dev)
            or not _is_strict_int(ino)
        ):
            logger.error("Invalid prune entry in pending backup journal at %s", journal_path)
            return None
        if _resolve_checked_sibling(parent, parent_resolved, name) is None:
            return None
        prune.append({"name": name, "dev": dev, "ino": ino})

    return PendingBackupRotation(
        target_path=target_path,
        journal_path=journal_path,
        staged_target=staged_target,
        staged_backup=staged_backup,
        retention=retention,
        prior_target_id=prior_target_id,
        new_target_id=new_target_id,
        staged_backup_id=staged_backup_id,
        moves=tuple(moves),
        prune=tuple(prune),
    )


def _apply_forward_rotation(plan: PendingBackupRotation) -> None:
    parent = plan.target_path.parent
    base_backup = plan.target_path.with_name(f"{plan.target_path.name}.dmm.bak")
    for move in plan.moves:
        src = parent / move["src"]
        dst = parent / move["dst"]
        expected_id = (move["src_dev"], move["src_ino"])
        if _lstat_id(src) == expected_id:
            os.replace(src, dst)

    if _lstat_id(plan.staged_backup) == plan.staged_backup_id:
        os.replace(plan.staged_backup, base_backup)

    for entry in plan.prune:
        path = parent / entry["name"]
        if _lstat_id(path) == (entry["dev"], entry["ino"]):
            path.unlink(missing_ok=True)


def _reverse_rotation_moves(plan: PendingBackupRotation) -> None:
    parent = plan.target_path.parent
    for move in reversed(plan.moves):
        src = parent / move["src"]
        dst = parent / move["dst"]
        expected_id = (move["src_dev"], move["src_ino"])
        if _lstat_id(src) is None and _lstat_id(dst) == expected_id:
            os.replace(dst, src)


def prepare_backup_rotation(
    target_path: Path, staged_target: Path, retention: int
) -> PendingBackupRotation | None:
    """Stage the outgoing target backup and persist a durable rotation journal before publish.

    Leaves target_path and all existing backup slots untouched until commit_backup_rotation runs.
    """
    if retention <= 0 or not target_path.exists():
        return None

    prior_target_id = _lstat_id(target_path)
    new_target_id = _lstat_id(staged_target)
    if prior_target_id is None or new_target_id is None:
        return None

    base_backup = target_path.with_name(f"{target_path.name}.dmm.bak")
    backups = list_file_backups(target_path)
    moves: list[dict[str, Any]] = []
    for slot in sorted(backups, reverse=True):
        if slot < retention - 1:
            src_path = backups[slot]
            src_id = _lstat_id(src_path)
            if src_id is not None:
                moves.append(
                    {
                        "src": src_path.name,
                        "dst": f"{base_backup.name}.{slot + 1}",
                        "src_dev": src_id[0],
                        "src_ino": src_id[1],
                    }
                )

    prune: list[dict[str, Any]] = []
    for slot, path in sorted(backups.items()):
        if slot >= retention:
            path_id = _lstat_id(path)
            if path_id is not None:
                prune.append({"name": path.name, "dev": path_id[0], "ino": path_id[1]})

    journal_path = pending_backup_journal_path(target_path)
    tmp_backup: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=f".{base_backup.name}.tmp.",
            suffix=".tmp",
            delete=False,
        ) as destination:
            tmp_backup = Path(destination.name)
            with target_path.open("rb") as source:
                shutil.copyfileobj(source, destination)
            destination.flush()
            os.fsync(destination.fileno())

        staged_backup_id = _lstat_id(tmp_backup)
        if staged_backup_id is None:
            raise OSError("Staged backup disappeared before journal creation")

        payload: dict[str, Any] = {
            "version": _BACKUP_JOURNAL_VERSION,
            "target_name": target_path.name,
            "retention": retention,
            "staged_target": staged_target.name,
            "staged_backup": tmp_backup.name,
            "prior_target_id": list(prior_target_id),
            "new_target_id": list(new_target_id),
            "staged_backup_id": list(staged_backup_id),
            "moves": moves,
            "prune": prune,
        }
        atomic_write_json(journal_path, payload)
        return PendingBackupRotation(
            target_path=target_path,
            journal_path=journal_path,
            staged_target=staged_target,
            staged_backup=tmp_backup,
            retention=retention,
            prior_target_id=prior_target_id,
            new_target_id=new_target_id,
            staged_backup_id=staged_backup_id,
            moves=tuple(moves),
            prune=tuple(prune),
        )
    except Exception:
        if tmp_backup is not None:
            _safe_unlink(tmp_backup)
        raise


def commit_backup_rotation(plan: PendingBackupRotation) -> None:
    """Apply the prepared backup rotation after target publication and clear the journal."""
    _apply_forward_rotation(plan)
    plan.journal_path.unlink(missing_ok=True)
    fsync_directory(plan.target_path.parent)


def abort_backup_rotation(
    plan: PendingBackupRotation,
    *,
    restore_target: bool = False,
    backup_snapshot: dict[Path, bytes] | None = None,
) -> None:
    """Roll back an uncommitted or failed backup rotation and clear its journal."""
    if restore_target:
        base_backup = plan.target_path.with_name(f"{plan.target_path.name}.dmm.bak")
        if _lstat_id(plan.staged_backup) == plan.staged_backup_id:
            os.replace(plan.staged_backup, plan.target_path)
        elif _lstat_id(base_backup) == plan.staged_backup_id:
            os.replace(base_backup, plan.target_path)
        _reverse_rotation_moves(plan)
    if backup_snapshot is not None:
        restore_file_backups(plan.target_path, backup_snapshot)

    if _lstat_id(plan.staged_target) == plan.new_target_id:
        _safe_unlink(plan.staged_target)
    if _lstat_id(plan.staged_backup) == plan.staged_backup_id:
        _safe_unlink(plan.staged_backup)
    plan.journal_path.unlink(missing_ok=True)
    fsync_directory(plan.target_path.parent)


def discard_pending_backup_rotation_after_target_rollback(target_path: Path) -> bool:
    """Abort an uncommitted pending backup rotation after the caller rolled back target_path.

    Returns True when a valid pending journal was aborted and removed, False otherwise.
    """
    target_path = Path(target_path)
    plan = _load_pending_backup_rotation(target_path)
    if plan is None:
        return False
    abort_backup_rotation(plan, restore_target=False)
    return True


def reconcile_file_backups(target_path: Path) -> bool:
    """Reconcile any interrupted backup rotation journal for target_path.

    Returns True when a valid pending journal was reconciled and removed, False otherwise.
    """
    target_path = Path(target_path)
    plan = _load_pending_backup_rotation(target_path)
    if plan is None:
        return False

    target_id = _lstat_id(target_path)
    staged_target_id = _lstat_id(plan.staged_target)

    if target_id == plan.new_target_id and staged_target_id in (None, plan.prior_target_id):
        _apply_forward_rotation(plan)
        if staged_target_id == plan.prior_target_id:
            _safe_unlink(plan.staged_target)
        plan.journal_path.unlink(missing_ok=True)
        fsync_directory(target_path.parent)
        return True

    if target_id in (plan.prior_target_id, plan.staged_backup_id):
        if target_id == plan.staged_backup_id:
            _reverse_rotation_moves(plan)
        if staged_target_id == plan.new_target_id:
            _safe_unlink(plan.staged_target)
        if _lstat_id(plan.staged_backup) == plan.staged_backup_id:
            _safe_unlink(plan.staged_backup)
        plan.journal_path.unlink(missing_ok=True)
        fsync_directory(target_path.parent)
        return True

    if staged_target_id == plan.new_target_id:
        _safe_unlink(plan.staged_target)
        if _lstat_id(plan.staged_backup) == plan.staged_backup_id:
            _safe_unlink(plan.staged_backup)
        plan.journal_path.unlink(missing_ok=True)
        fsync_directory(target_path.parent)
        return True

    logger.warning(
        "Leaving pending backup journal at %s intact because target %s changed externally",
        plan.journal_path,
        target_path,
    )
    return False


def rotate_file_backups(target_path: Path, retention: int) -> None:
    """Back up the current file before publication, keeping at most retention generations.

    The caller owns serialization and syncs the directory after publishing the target.
    """
    if retention <= 0 or not target_path.exists():
        return

    base_backup = target_path.with_name(f"{target_path.name}.dmm.bak")
    backups = list_file_backups(target_path)
    tmp_backup: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target_path.parent,
            prefix=f".{base_backup.name}.tmp.",
            suffix=".tmp",
            delete=False,
        ) as destination:
            tmp_backup = Path(destination.name)
            with target_path.open("rb") as source:
                shutil.copyfileobj(source, destination)
            destination.flush()
            os.fsync(destination.fileno())

        for slot in sorted(backups, reverse=True):
            if slot < retention - 1:
                os.replace(backups[slot], base_backup.with_name(f"{base_backup.name}.{slot + 1}"))
        os.replace(tmp_backup, base_backup)

        for slot, path in backups.items():
            if slot >= retention:
                path.unlink(missing_ok=True)
    finally:
        if tmp_backup is not None:
            try:
                tmp_backup.unlink(missing_ok=True)
            except OSError as err:
                logger.debug("Failed unlinking temporary backup %s: %s", tmp_backup, err)


def _atomic_write_file(
    target_path: Path | str,
    writer: Callable[[IO[Any]], Any],
    *,
    file_mode: str = "w",
    encoding: str | None = "utf-8",
    overwrite: bool = True,
    lock: Any = None,
    fsync: bool = True,
    mode: int | None = None,
    temp_prefix: str | None = None,
) -> None:
    """Write and atomically publish a same-directory temporary file."""
    target_path = Path(target_path)
    target_dir = target_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)

    def _write_op() -> None:
        tmp_path: Path | None = None
        try:
            open_kwargs: dict[str, Any] = {
                "mode": file_mode,
                "dir": target_dir,
                "delete": False,
                "suffix": ".tmp",
                "prefix": temp_prefix,
            }
            if "b" not in file_mode:
                open_kwargs["encoding"] = encoding
            with tempfile.NamedTemporaryFile(**open_kwargs) as f:
                tmp_path = Path(f.name)
                if mode is not None:
                    try:
                        os.fchmod(f.fileno(), mode)
                    except AttributeError, NotImplementedError:
                        os.chmod(tmp_path, mode)
                writer(f)
                f.flush()
                if fsync:
                    os.fsync(f.fileno())
            if overwrite:
                os.replace(tmp_path, target_path)
            else:
                os.link(tmp_path, target_path)
                tmp_path.unlink()
            if fsync:
                fsync_directory(target_dir)
        finally:
            if tmp_path and tmp_path.is_file():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError as err:
                    logger.debug("Failed cleaning up temporary file '%s': %s", tmp_path, err)

    if lock is not None:
        with lock:
            _write_op()
    else:
        _write_op()


@timed("fs")
def atomic_write_json(
    target_path: Path,
    data: Any,
    indent: int | None = 4,
    lock: Any = None,
    fsync: bool = True,
    mode: int | None = None,
) -> None:
    """Atomically write JSON data to target_path with optional fsync guarantees."""

    def _dump_json(f: IO[Any]) -> None:
        if indent is None:
            json.dump(data, f, separators=(",", ":"))
        else:
            json.dump(data, f, indent=indent)

    _atomic_write_file(
        target_path,
        _dump_json,
        file_mode="w",
        encoding="utf-8",
        lock=lock,
        fsync=fsync,
        mode=mode,
    )


@timed("fs")
def atomic_write_yaml(
    target_path: Path,
    data: Any,
    lock: Any = None,
    mode: int | None = None,
) -> None:
    """Atomically write YAML data to target_path with fsync guarantees."""
    import yaml

    _atomic_write_file(
        target_path,
        lambda f: yaml.safe_dump(data, f, sort_keys=False, default_flow_style=False),
        file_mode="w",
        encoding="utf-8",
        lock=lock,
        fsync=True,
        mode=mode,
    )


@timed("fs")
def atomic_write_text(
    target_path: Path,
    text: str,
    encoding: str = "utf-8",
    lock: Any = None,
    mode: int | None = None,
) -> None:
    """Atomically write text content to target_path with fsync guarantees."""
    _atomic_write_file(
        target_path,
        lambda f: f.write(text),
        file_mode="w",
        encoding=encoding,
        lock=lock,
        fsync=True,
        mode=mode,
    )


@timed("fs")
def atomic_write_bytes(
    target_path: Path | str,
    data: bytes,
    *,
    overwrite: bool = True,
    lock: Any = None,
    fsync: bool = True,
    mode: int | None = None,
) -> None:
    """Atomically write bytes, raising FileExistsError if no-clobber publication loses."""
    _atomic_write_file(
        target_path,
        lambda f: f.write(data),
        file_mode="wb",
        encoding=None,
        overwrite=overwrite,
        lock=lock,
        fsync=fsync,
        mode=mode,
        temp_prefix=".dmm_tmp_",
    )
