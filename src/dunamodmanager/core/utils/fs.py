"""Filesystem utilities for safe, atomic, and high-performance operations."""

import ctypes
import errno
import hashlib
import logging
import os
import shutil
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from dunamodmanager.core.utils.atomic_io import atomic_write_bytes as atomic_write_bytes
from dunamodmanager.core.utils.atomic_io import atomic_write_json as atomic_write_json
from dunamodmanager.core.utils.timing import timed

logger = logging.getLogger(__name__)


def rename_without_replacing(source: Path, target: Path) -> None:
    """Atomically rename a Linux directory entry without clobbering the target."""
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as error:
        raise OSError(errno.ENOSYS, "Atomic no-clobber rename is unavailable", target) from error
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    at_fdcwd, rename_noreplace = -100, 1
    if (
        renameat2(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), rename_noreplace)
        != 0
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), target)


def exchange_paths(path_a: Path, path_b: Path) -> None:
    """Atomically exchange two Linux directory entries via renameat2(RENAME_EXCHANGE).

    Raises OSError (including ENOSYS, EINVAL, or EOPNOTSUPP) if the operation is
    unsupported or fails on the target platform or filesystem.
    """
    if not sys.platform.startswith("linux"):
        raise OSError(
            errno.ENOSYS,
            "Atomic path exchange is unavailable on this platform",
            str(path_a),
            None,
            str(path_b),
        )
    try:
        renameat2 = ctypes.CDLL(None, use_errno=True).renameat2
    except (OSError, AttributeError) as error:
        raise OSError(
            errno.ENOSYS,
            "Atomic path exchange is unavailable",
            str(path_a),
            None,
            str(path_b),
        ) from error
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    at_fdcwd, rename_exchange = -100, 2
    if (
        renameat2(at_fdcwd, os.fsencode(path_a), at_fdcwd, os.fsencode(path_b), rename_exchange)
        != 0
    ):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(path_a), None, str(path_b))


def contained_file_cloner(
    source_root: Path,
    destination_root: Path,
    *,
    copy_file: Callable[[Path, Path], object] | None = None,
) -> Callable[[str | Path, str | Path], str]:
    """Clone immutable transform inputs, copying only if hardlinks are unsupported.

    Roots belong to one private transform candidate. Resolve them once, but resolve
    every source and destination parent afresh so changed symlinks cannot escape.
    Callers must replace shared payloads rather than modify an inode in place.
    """
    resolved_source_root = source_root.resolve()
    resolved_destination_root = destination_root.resolve()

    def clone(source: str | Path, destination: str | Path) -> str:
        source, destination = Path(source), Path(destination)
        resolved_source = source.resolve()
        if not resolved_source.is_relative_to(resolved_source_root):
            raise ValueError(f"Source {source} is outside root {source_root}")
        if not destination.parent.resolve().is_relative_to(resolved_destination_root):
            raise ValueError(f"Destination {destination} is outside root {destination_root}")
        temporary = destination.with_name(f".dmm_clone_{uuid.uuid4().hex}")
        try:
            try:
                os.link(resolved_source, temporary)
            except OSError as exc:
                if exc.errno not in {errno.EXDEV, errno.EPERM, errno.EOPNOTSUPP, errno.EMLINK}:
                    raise
                (copy_file or shutil.copy2)(resolved_source, temporary)
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
        return str(destination)

    return clone


def is_manager_metadata_path(path: str | Path) -> bool:
    """Return True if any path component belongs to the manager's reserved metadata namespace."""
    return any(
        part.casefold().startswith(".dmm_") for part in str(path).replace("\\", "/").split("/")
    )


def reject_manager_metadata_path(path: str | Path) -> None:
    """Reject package content paths in the manager's reserved metadata namespace."""
    if is_manager_metadata_path(path):
        raise ValueError(f"Archive content uses reserved manager metadata path: {path}")


@timed("fs")
def compute_file_sha256(path: Path) -> str:
    """Compute the SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


@timed("fs")
def compute_file_md5(path: Path, chunk_size: int = 65536) -> str:
    """Compute the MD5 hex digest of a file in streaming chunks."""
    hasher = hashlib.md5()
    with open(path, "rb") as f:
        while chunk := f.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()


def is_physical_winner(src_file: Path, dest_path: Path) -> bool:
    """Verify whether dest_path on disk physically belongs to src_file."""
    if dest_path.is_symlink():
        try:
            return dest_path.resolve() == src_file.resolve()
        except OSError as err:
            logger.debug("Failed resolving symlink comparison for %s: %s", dest_path, err)
            return False
    if dest_path.is_file():
        try:
            if os.path.samefile(dest_path, src_file):
                return True
        except OSError as err:
            logger.debug("samefile check failed between %s and %s: %s", dest_path, src_file, err)
        try:
            return compute_file_sha256(dest_path) == compute_file_sha256(src_file)
        except OSError as err:
            logger.debug("SHA256 check failed between %s and %s: %s", dest_path, src_file, err)
            return False
    return True


@timed("fs")
def get_directory_size(path: Path | str) -> int:
    """Recursively calculate the total byte size of all files under path safely."""
    p = Path(path)
    if not p.exists():
        return 0
    if p.is_file():
        try:
            return p.stat().st_size
        except OSError as e:
            logger.debug("Failed stat on '%s': %s", p, e)
            return 0

    total_size = 0
    stack = [p]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total_size += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError as e:
                        logger.debug("Failed stat on entry '%s': %s", entry.name, e)
                        continue
        except OSError as e:
            logger.debug("Failed scandir on '%s': %s", current, e)
            continue
    return total_size


@timed("fs")
def scan_staged_dirs(staged_root: Path | str) -> set[str]:
    """
    Index all existing folder names in the staging root using a fast O(1) directory scan.
    Returns a set of directory names directly inside the staging directory.
    """
    root = Path(staged_root)
    if not root.is_dir():
        return set()

    staged_names: set[str] = set()
    try:
        with os.scandir(root) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        staged_names.add(entry.name)
                except OSError as e:
                    logger.debug("Failed checking directory status for '%s': %s", entry.name, e)
                    continue
    except OSError as e:
        logger.debug("Failed to scan staged root %s: %s", root, e)
    return staged_names


def is_safe_path(base_dir: Path | str, target_path: Path | str) -> bool:
    """Verify that target_path is within base_dir to guard against Zip-Slip / traversal."""
    try:
        base = Path(base_dir).resolve()
        target = Path(target_path).resolve()
        return target == base or base in target.parents
    except (ValueError, OSError) as e:
        logger.debug("is_safe_path failed between '%s' and '%s': %s", base_dir, target_path, e)
        return False


@timed("fs")
def safe_rmtree(
    path: Path | str,
    max_retries: int = 5,
    base_delay: float = 0.05,
    ignore_errors: bool = False,
) -> None:
    """
    Safely delete a directory tree with exponential backoff retries.
    Handles [Errno 39] Directory not empty (ENOTEMPTY), EBUSY, and filesystem
    latency caused by open file descriptors or asynchronous file monitors.
    """
    p = Path(path)
    if not p.exists() and not p.is_symlink():
        return

    if p.is_symlink() or p.is_file():
        try:
            p.unlink(missing_ok=True)
            return
        except OSError as e:
            if e.errno == errno.ENOENT or ignore_errors:
                return
            raise e

    for attempt in range(max_retries):
        try:
            shutil.rmtree(p)
            return
        except OSError as e:
            if e.errno == errno.ENOENT:
                # Directory was already removed by concurrent worker or sibling task
                return

            # Check for ENOTEMPTY (39), EBUSY (16), or EACCES (13)
            is_transient = e.errno in (errno.ENOTEMPTY, errno.EBUSY, errno.EACCES)
            if is_transient and attempt < max_retries - 1:
                time.sleep(base_delay * (2**attempt))
                continue

            if attempt == max_retries - 1:
                # Last resort fallback: rename to temporary trash and attempt deletion
                trash = p.with_name(f".trash_{p.name}_{uuid.uuid4().hex[:8]}")
                retained = p
                try:
                    p.rename(trash)
                    retained = trash
                    shutil.rmtree(trash, ignore_errors=ignore_errors)
                    return
                except Exception as fallback_err:
                    if ignore_errors:
                        logger.warning("safe_rmtree failed to clean %s: %s", retained, fallback_err)
                        return
                    logger.error(
                        "safe_rmtree failed to remove %s after %d retries: %s",
                        retained,
                        max_retries,
                        fallback_err,
                    )
                    raise e from fallback_err
            if ignore_errors:
                return
            raise


def get_mount_point(path: Path | str) -> Path:
    """Traverse upward from path to determine the filesystem mount point."""
    curr = Path(path).resolve()
    while not os.path.ismount(curr) and curr.parent != curr:
        curr = curr.parent
    return curr


def is_same_device(path_a: Path | str, path_b: Path | str) -> bool:
    """Check if two paths reside on the same filesystem/device (st_dev)."""
    try:
        pa = Path(path_a).resolve()
        pb = Path(path_b).resolve()
        # If a path doesn't exist yet, check its closest existing ancestor
        while not pa.exists() and pa.parent != pa:
            pa = pa.parent
        while not pb.exists() and pb.parent != pb:
            pb = pb.parent
        return pa.stat().st_dev == pb.stat().st_dev
    except OSError as e:
        logger.debug("Device comparison failed between '%s' and '%s': %s", path_a, path_b, e)
        return False


def get_default_secondary_staging_dir(game_path: Path | str, game_id: str) -> Path:
    """Compute default secondary staging path on the game's partition."""
    import re

    from dunamodmanager.core.config import config

    mount = get_mount_point(game_path)
    safe_game = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", game_id).lower().strip(".")
    if not safe_game or safe_game in {".", ".."} or ".." in Path(safe_game).parts:
        safe_game = "game"

    staging_base = (mount / "dmm_staging").resolve()
    if os.access(mount, os.W_OK):
        candidate = (staging_base / safe_game).resolve()
        if not candidate.is_relative_to(staging_base):
            raise ValueError(f"Derived staging directory escapes {staging_base}: {game_id}")
        return candidate

    # If mount root is not writable (e.g. /home or / owned by root),
    # check whether the configured staging root is on the game's device.
    gp = Path(game_path).resolve()
    if is_same_device(gp, config.staging_root):
        global_base = config.staging_root.resolve()
        candidate = (global_base / safe_game).resolve()
        if not candidate.is_relative_to(global_base):
            raise ValueError(f"Derived staging directory escapes {global_base}: {game_id}")
        return candidate

    # Walk upward from gp.parent to find the highest writable directory below mount
    # without nesting secondary staging inside the game directory itself.
    curr = gp.parent
    writable_parent = curr
    while curr != mount and curr.parent != curr:
        if os.access(curr, os.W_OK):
            writable_parent = curr
        curr = curr.parent

    fallback_base = (writable_parent / "dmm_staging").resolve()
    candidate = (fallback_base / safe_game).resolve()
    if not candidate.is_relative_to(fallback_base):
        raise ValueError(f"Derived staging directory escapes {fallback_base}: {game_id}")
    return candidate
