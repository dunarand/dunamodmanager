"""Process-crash recovery for game removal across SQLite and multiple filesystems."""

import fcntl
import json
import logging
import os
import re
import shutil
import stat
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.strategies import CopyStrategy
from dunamodmanager.core.utils.fs import compute_file_sha256, rename_without_replacing

logger = logging.getLogger(__name__)


@contextmanager
def lock_game_removal(db: DatabaseManager, *, wait: bool = True) -> Iterator[bool]:
    """Serialize game removal and recovery across processes sharing the database."""
    if db.conn_mgr.in_connection_scope:
        raise RuntimeError("Game removal requires control of the database commit")
    # Lock the library directory so a purge has no lockfile to remove.
    fd = os.open(db.db_path.resolve().parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _identity(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)]


def _reject_mounted_tree(path: Path) -> None:
    # st_dev cannot detect same-filesystem bind mounts.
    with Path("/proc/self/mountinfo").open(encoding="utf-8") as mounts:
        for line in mounts:
            mount = re.sub(r"\\([0-7]{3})", lambda part: chr(int(part[1], 8)), line.split()[4])
            if Path(mount).is_relative_to(path):
                raise OSError(f"Game removal cannot move or erase mounted contents: {path}")


def _snapshot_tree(root: Path) -> dict[str, list[int]]:
    """Record every descendant's relative path and lstat identity without following symlinks."""
    entries: dict[str, list[int]] = {}
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        for name in (*dirnames, *filenames):
            item = current_path / name
            identity = _identity(item)
            if identity is None:
                continue
            entries[item.relative_to(root).as_posix()] = identity
    return entries


def _remove_verified_tree(backup: Path, recorded: dict[str, list[int]]) -> None:
    """Erase only recorded original entries inside a committed backup directory."""
    # Check for unexpected additions or replaced entries before removing anything.
    observed_dirs: list[tuple[str, Path]] = []
    observed_leaves: list[tuple[str, Path]] = []
    for current, dirnames, filenames in os.walk(backup, topdown=False, followlinks=False):
        current_path = Path(current)
        for name in filenames:
            item = current_path / name
            rel = item.relative_to(backup).as_posix()
            expected = recorded.get(rel)
            if expected is None or _identity(item) != expected:
                raise OSError(f"Game removal backup contents changed: {item}")
            observed_leaves.append((rel, item))
        for name in dirnames:
            item = current_path / name
            rel = item.relative_to(backup).as_posix()
            expected = recorded.get(rel)
            current_id = _identity(item)
            if expected is None or current_id is None or current_id != expected:
                raise OSError(f"Game removal backup contents changed: {item}")
            if current_id[2] == stat.S_IFLNK:
                observed_leaves.append((rel, item))
            else:
                observed_dirs.append((rel, item))

    for rel, item in sorted(observed_leaves):
        if _identity(item) != recorded[rel]:
            raise OSError(f"Game removal backup entry changed: {item}")
        item.unlink()
    for rel, item in sorted(observed_dirs, reverse=True):
        if _identity(item) != recorded[rel]:
            raise OSError(f"Game removal backup entry changed: {item}")
        item.rmdir()
    backup.rmdir()


@dataclass
class _Move:
    path: str
    backup: str
    original: list[int]
    parents: dict[str, list[int]]
    copy_planned: bool = False
    workspace: list[int] | None = None
    copy_sha256: str | None = None
    entries: dict[str, list[int]] | None = None

    def verify_parents(self) -> None:
        for parent, expected in self.parents.items():
            if _identity(Path(parent)) != expected:
                raise OSError(f"Game removal parent changed: {parent}")

    @property
    def copy_directory(self) -> Path:
        return Path(self.backup + ".copy")

    def finish(self, *, committed: bool) -> None:
        self.verify_parents()
        path, backup = Path(self.path), Path(self.backup)
        saved = _identity(backup)
        if saved is not None and saved != self.original:
            raise OSError(f"Game removal backup changed: {backup}")
        workspace = _identity(self.copy_directory) if self.workspace is not None else None
        if workspace is not None and workspace != self.workspace:
            raise OSError(f"Game removal workspace changed: {self.copy_directory}")
        if committed:
            if saved is not None:
                if saved[2] == stat.S_IFDIR:
                    _reject_mounted_tree(backup)
                    if self.entries is not None:
                        _remove_verified_tree(backup, self.entries)
                    else:
                        shutil.rmtree(backup)
                else:
                    backup.unlink()
        else:
            current = _identity(path)
            if saved is None and current != self.original:
                raise OSError(f"Game removal original and backup are unavailable: {path}")
            if saved is not None:
                if current is not None:
                    replacement = _identity(self.copy_directory / path.name) if workspace else None
                    if (
                        replacement != current
                        or self.copy_sha256 is None
                        or compute_file_sha256(path) != self.copy_sha256
                    ):
                        raise FileExistsError(f"Cannot restore game removal backup over {path}")
                    path.unlink()
                rename_without_replacing(backup, path)
        if workspace is not None:
            _reject_mounted_tree(self.copy_directory)
            shutil.rmtree(self.copy_directory)
        elif self.copy_planned and self.workspace is None:
            # A crash after mkdir but before recording the inode can only leave
            # an empty workspace. Refuse to remove it if it acquired contents.
            try:
                self.copy_directory.rmdir()
            except FileNotFoundError:
                return


class GameRemovalJournal:
    """Record each backup before its rename and commit the decision with the mod records.

    Backups live next to each original, so a removal can span filesystems. The
    journal is replayable after process death. The caller holds the removal lock
    and must start and commit the journal outside any surrounding DB transaction.
    """

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.position = 0
        self.parents: dict[Path, list[int]] = {}

    def begin(self, aliases: tuple[str, ...]) -> None:
        self._write(0, {"aliases": aliases, "committed": False, "selection_done": False})

    def mark_committed(self, aliases: tuple[str, ...], *, selection_done: bool = False) -> None:
        self._write(0, {"aliases": aliases, "committed": True, "selection_done": selection_done})

    def mark_selection_done(self, aliases: tuple[str, ...]) -> None:
        self._write(0, {"aliases": aliases, "committed": True, "selection_done": True})

    def _write(self, position: int, payload: object) -> None:
        with self.db.get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO game_removal_journal (position, payload) VALUES (?, ?)",
                (position, json.dumps(payload)),
            )

    def move(self, path: Path, root: Path, copy_source: Path | None = None) -> None:
        path = path.parent.resolve() / path.name
        if not path.parent.is_relative_to(root):
            raise ValueError(f"Game removal path is outside its root: {path}")
        original = _identity(path)
        if original is None:
            raise FileNotFoundError(path)
        entries: dict[str, list[int]] | None = None
        if original[2] == stat.S_IFDIR:
            _reject_mounted_tree(path)
            entries = _snapshot_tree(path)
        parents = {}
        for parent in reversed(path.parents):
            if parent not in self.parents:
                identity = _identity(parent)
                if identity is None or identity[2] != stat.S_IFDIR:
                    raise NotADirectoryError(parent)
                self.parents[parent] = identity
            parents[str(parent)] = self.parents[parent]
        backup = path.with_name(f".dmm_rollback_{uuid.uuid4().hex}")
        move = _Move(
            str(path),
            str(backup),
            original,
            parents,
            copy_planned=copy_source is not None,
            entries=entries,
        )
        if move.copy_planned and _identity(move.copy_directory) is not None:
            raise FileExistsError(move.copy_directory)
        self.position += 1
        self._write(self.position, asdict(move))
        move.verify_parents()
        if copy_source is not None:
            # The published copy and its workspace entry share an inode. Recovery
            # can distinguish our replacement from a file written after the crash.
            workspace = move.copy_directory
            try:
                workspace.mkdir(mode=0o700)
            except FileExistsError:
                # A directory that appeared after the reservation belongs to its creator.
                move.copy_planned = False
                self._write(self.position, asdict(move))
                raise
            move.workspace = _identity(workspace)
            try:
                self._write(self.position, asdict(move))
            except Exception:
                workspace.rmdir()
                raise
            copy = workspace / path.name
            CopyStrategy(make_source_executable=False).deploy(copy_source, copy, workspace)
            move.copy_sha256 = compute_file_sha256(copy)
            self._write(self.position, asdict(move))
        move.verify_parents()
        if _identity(path) != original or _identity(backup) is not None:
            raise OSError(f"Game removal path changed: {path}")
        rename_without_replacing(path, backup)
        if copy_source is not None:
            os.link(move.copy_directory / path.name, path)

    def pending(self) -> tuple[bool, tuple[str, ...], bool] | None:
        with self.db.get_connection() as conn:
            row = conn.execute(
                "SELECT payload FROM game_removal_journal WHERE position = 0"
            ).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload"])
        return bool(data["committed"]), tuple(data["aliases"]), bool(data.get("selection_done"))

    def finish(self, *, committed: bool) -> bool:
        with self.db.get_connection() as conn:
            rows = conn.execute(
                "SELECT position, payload FROM game_removal_journal "
                "WHERE position > 0 ORDER BY position DESC"
            ).fetchall()
        complete = True
        for row in rows:
            move = _Move(**json.loads(row["payload"]))
            try:
                move.finish(committed=committed)
            except OSError:
                logger.exception(
                    "Game removal recovery retained for %s at %s", move.path, move.backup
                )
                complete = False
            else:
                with self.db.get_connection() as conn:
                    conn.execute(
                        "DELETE FROM game_removal_journal WHERE position = ?", (row["position"],)
                    )
        if complete:
            with self.db.get_connection() as conn:
                conn.execute("DELETE FROM game_removal_journal WHERE position = 0")
        return complete
