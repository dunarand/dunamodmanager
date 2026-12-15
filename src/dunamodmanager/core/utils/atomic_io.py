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
from pathlib import Path
from typing import IO, Any

import yaml

from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)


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
