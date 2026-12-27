"""Rotate managed releases after commit under the installer lock.

Also run directly by install.sh, so keep this module standard-library only.
"""

import logging
import os
import re
import shutil
import stat
import sys
from pathlib import Path

logger = logging.getLogger(__name__)
INSTALL_MARKER_NAME = ".dmm_install_marker"
INSTALL_MARKER_VALUE = "dunamodmanager-install-v1"
SWAP_RECOVERY_NAME = ".dmm_update_recovery.json"


def _completed_release(entry: Path) -> bool:
    if not stat.S_ISDIR(entry.lstat().st_mode) or os.path.lexists(entry / SWAP_RECOVERY_NAME):
        return False
    # install.sh moves the tree directly. The updater wraps it in a directory.
    tree = entry
    if not os.path.lexists(entry / INSTALL_MARKER_NAME):
        tree = entry / "app"
        if list(entry.iterdir()) != [tree] or not stat.S_ISDIR(tree.lstat().st_mode):
            return False
    # Git trees can contain local refs and stashes that no release can replace.
    marker = tree / INSTALL_MARKER_NAME
    return (
        not os.path.lexists(tree / ".git")
        and not os.path.lexists(tree / SWAP_RECOVERY_NAME)
        and marker.is_file()
        and not marker.is_symlink()
        and marker.read_bytes().rstrip(b"\n") == INSTALL_MARKER_VALUE.encode()
    )


def prune_releases(keep: Path, parent_id: tuple[int, int]) -> None:
    """Keep the exact rollback tree from this operation, regardless of timestamps."""
    parent = keep.parent
    with Path("/proc/self/mountinfo").open(encoding="utf-8") as stream:
        mounts = [
            Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), line.split()[4]))
            for line in stream
        ]
    fd = os.open(parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != parent_id or parent.resolve() != parent:
            raise OSError("Installation parent changed")
        root = Path(f"/proc/self/fd/{fd}")
        if not _completed_release(root / keep.name):
            return
        for entry in root.glob("app.backup.*"):
            if entry.name == keep.name:
                continue
            try:
                before = entry.lstat()
                if any(point.is_relative_to(parent / entry.name) for point in mounts):
                    logger.warning("Preserving mounted backup %s", parent / entry.name)
                    continue
                if (
                    _completed_release(entry)
                    and os.path.samestat(before, entry.lstat())
                    and os.path.samestat(info, parent.lstat())
                ):
                    shutil.rmtree(entry.name, dir_fd=fd)
            except OSError as exc:
                logger.warning("Could not prune %s: %s", parent / entry.name, exc)
    finally:
        os.close(fd)


if __name__ == "__main__":
    backup = Path(sys.argv[1])
    parent_info = backup.parent.lstat()
    prune_releases(backup, (parent_info.st_dev, parent_info.st_ino))
