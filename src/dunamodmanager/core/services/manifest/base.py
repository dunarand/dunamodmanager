"""Base classes for load-order manifest and text-file serialization."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import stat
import tempfile
import threading
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dunamodmanager.core.utils.atomic_io import (
    PendingBackupRotation,
    abort_backup_rotation,
    commit_backup_rotation,
    fsync_directory,
    prepare_backup_rotation,
    reconcile_file_backups,
    snapshot_file_backups,
)
from dunamodmanager.core.utils.fs import (
    compute_file_sha256,
    exchange_paths,
    rename_without_replacing,
)

logger = logging.getLogger(__name__)

_EXCHANGE_FALLBACK_ERRNOS = frozenset(
    {
        errno.ENOSYS,
        errno.EINVAL,
        errno.EOPNOTSUPP,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
    }
)


class ManifestSerializationError(RuntimeError):
    """Raised when external manifest serialization fails due to invalid templates,
    missing identity, or corrupt metadata.
    """


class ManifestSyncError(ManifestSerializationError):
    """Raised when external manifest synchronization fails or is rejected to prevent state loss."""

    def __init__(self, message: str, result: Any = None) -> None:
        super().__init__(message)
        self.result = result


class ManifestStaleOperationError(ManifestSerializationError):
    """Raised when a manifest write or restore is rejected because newer content
    has already been committed to the target path.
    """

    def __init__(self, message: str, *, recovery_path: Path | None = None) -> None:
        super().__init__(message)
        self.recovery_path = recovery_path


@dataclass(frozen=True, slots=True)
class ManifestRevision:
    """Stat identity and content digest for revision-bound manifest operations."""

    exists: bool
    inode_id: tuple[int, int] | None = None
    size: int = 0
    mtime_ns: int = 0
    sha256: str = ""
    is_symlink: bool = False

    def matches(self, other: ManifestRevision) -> bool:
        """Return True when both revisions represent the same presence, inode, and bytes."""
        if self.exists != other.exists:
            return False
        if not self.exists:
            return True
        if self.is_symlink != other.is_symlink:
            return False
        if self.inode_id != other.inode_id:
            return False
        if self.is_symlink:
            return True
        return self.sha256 == other.sha256


@dataclass(frozen=True, slots=True)
class ManifestWriteReceipt:
    """Published manifest payload and identity returned for post-write verification."""

    content: str
    sha256: str
    inode_id: tuple[int, int] | None = None


def capture_manifest_revision(target_path: Path) -> ManifestRevision:
    """Capture a target manifest's stat identity and SHA-256 without modifying it."""
    try:
        st_before = os.lstat(target_path)
    except FileNotFoundError:
        return ManifestRevision(exists=False)
    if stat.S_ISLNK(st_before.st_mode):
        return ManifestRevision(
            exists=True,
            inode_id=(st_before.st_dev, st_before.st_ino),
            size=st_before.st_size,
            mtime_ns=st_before.st_mtime_ns,
            is_symlink=True,
        )
    digest = compute_file_sha256(target_path)
    st_after = os.lstat(target_path)
    if (
        st_before.st_dev != st_after.st_dev
        or st_before.st_ino != st_after.st_ino
        or st_before.st_size != st_after.st_size
        or st_before.st_mtime_ns != st_after.st_mtime_ns
    ):
        raise ManifestStaleOperationError(
            f"Manifest target changed while reading revision: {target_path}"
        )
    return ManifestRevision(
        exists=True,
        inode_id=(st_after.st_dev, st_after.st_ino),
        size=st_after.st_size,
        mtime_ns=st_after.st_mtime_ns,
        sha256=digest,
    )


def capture_manifest_snapshot(target_path: Path) -> tuple[str | None, ManifestRevision]:
    """Read manifest UTF-8 text together with its verified stat identity and SHA-256."""
    try:
        st_before = os.lstat(target_path)
    except FileNotFoundError:
        return None, ManifestRevision(exists=False)
    is_symlink = stat.S_ISLNK(st_before.st_mode)
    text = target_path.read_text(encoding="utf-8")
    digest = "" if is_symlink else compute_file_sha256(target_path)
    st_after = os.lstat(target_path)
    if (
        st_before.st_dev != st_after.st_dev
        or st_before.st_ino != st_after.st_ino
        or st_before.st_size != st_after.st_size
        or st_before.st_mtime_ns != st_after.st_mtime_ns
    ):
        raise ManifestStaleOperationError(
            f"Manifest target changed while reading snapshot: {target_path}"
        )
    return (
        text,
        ManifestRevision(
            exists=True,
            inode_id=(st_after.st_dev, st_after.st_ino),
            size=st_after.st_size,
            mtime_ns=st_after.st_mtime_ns,
            sha256=digest,
            is_symlink=is_symlink,
        ),
    )


def _persist_displaced_conflict(displaced_tmp: Path, target_path: Path) -> Path:
    """Move a displaced external file to a durable sibling recovery copy."""
    stamp = int(time.time())
    recovery_path = target_path.with_name(
        f"{target_path.name}.dmm.conflict.{stamp}.{uuid.uuid4().hex[:8]}"
    )
    os.replace(displaced_tmp, recovery_path)
    fsync_directory(target_path.parent)
    return recovery_path


class _ManifestTargetState:
    """State tracked for a specific manifest target path."""

    __slots__ = ("lock", "next_generation", "committed_generation")

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.next_generation: int = 0
        self.committed_generation: int = 0


class _ManifestTargetLockManager:
    """Coordinates per-target reentrant locking and generation sequencing for manifest files."""

    def __init__(self) -> None:
        self._states: dict[str, _ManifestTargetState] = {}
        self._mutex = threading.Lock()

    def _get_key(self, path: Path | str) -> str:
        p = Path(path)
        try:
            return str(p.resolve())
        except (OSError, ValueError) as err:
            logger.debug("Failed resolving manifest path key %s: %s", path, err)
            return str(p)

    def get_state(self, path: Path | str) -> _ManifestTargetState:
        key = self._get_key(path)
        with self._mutex:
            state = self._states.get(key)
            if state is None:
                state = _ManifestTargetState()
                self._states[key] = state
            return state

    def allocate_generation(self, path: Path | str) -> int:
        state = self.get_state(path)
        return self.reserve_generation(state, None)

    def reserve_generation(self, state: _ManifestTargetState, generation: int | None) -> int:
        """Reserve or advance the operation generation under the manager mutex."""
        with self._mutex:
            if generation is None:
                state.next_generation += 1
                return state.next_generation
            state.next_generation = max(state.next_generation, generation)
            return generation

    def get_committed_generation(self, path: Path | str) -> int:
        state = self.get_state(path)
        return state.committed_generation

    @contextmanager
    def lock(self, path: Path | str) -> Generator[_ManifestTargetState, None, None]:
        state = self.get_state(path)
        with state.lock:
            yield state


_manifest_target_locks = _ManifestTargetLockManager()


def allocate_manifest_generation(target_path: Path | str) -> int:
    """Allocate a monotonically increasing ticket for an upcoming manifest operation."""
    return _manifest_target_locks.allocate_generation(target_path)


def get_committed_manifest_generation(target_path: Path | str) -> int:
    """Return the latest successfully committed generation for target_path."""
    return _manifest_target_locks.get_committed_generation(target_path)


@contextmanager
def lock_manifest_target(target_path: Path | str) -> Generator[_ManifestTargetState, None, None]:
    """Acquire the per-target manifest reentrant lock for target_path."""
    with _manifest_target_locks.lock(target_path) as state:
        yield state


@dataclass(slots=True)
class ManifestEntry:
    """Represents a single orderable mod entry in an external manifest file."""

    mod_uid: str
    name: str
    package_id: str = ""
    folder_name: str = ""
    uuid: str = ""
    version: str = "1"
    enabled: bool = True
    order_index: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    metadata_error: str | None = None

    def to_template_context(self) -> dict[str, Any]:
        """Builds a single merged template context with documented key precedence.

        Precedence (highest to lowest):
        1. Canonical ManifestEntry properties when non-empty / explicitly populated:
           - 'mod_uid': entry.mod_uid
           - 'name': entry.name
           - 'package_id': entry.package_id
           - 'folder_name': entry.folder_name
           - 'uuid': entry.uuid
           - 'version': entry.version
           - 'order_index': entry.order_index
           - Aliases: 'id', 'folder', 'mod_id'
        2. Extracted mod metadata (entry.metadata), preserving arbitrary author and
           engine attributes (e.g. MD5, Author, Description, Version64, Folder, UUID, etc.).
        3. Default fallbacks if neither canonical property nor metadata provided a value.
        """
        context: dict[str, Any] = dict(self.metadata)

        canonical: dict[str, Any] = {
            "mod_uid": self.mod_uid,
            "package_id": self.package_id,
            "name": self.name,
            "folder_name": self.folder_name,
            "uuid": self.uuid,
            "version": self.version,
            "order_index": self.order_index,
        }

        for key, val in canonical.items():
            if val or key not in context:
                context[key] = val

        # Handle case-insensitive metadata attributes if canonical is empty
        if not context.get("uuid") and context.get("UUID"):
            context["uuid"] = str(context["UUID"])
        if not context.get("folder_name") and context.get("Folder"):
            context["folder_name"] = str(context["Folder"])
        if not context.get("name") and context.get("Name"):
            context["name"] = str(context["Name"])
        if not context.get("version") and context.get("Version64"):
            context["version"] = str(context["Version64"])

        # Provide standard aliases if not already in context
        if not context.get("id"):
            context["id"] = self.package_id or context.get("package_id") or self.mod_uid
        if not context.get("mod_id"):
            context["mod_id"] = self.package_id or context.get("package_id") or self.mod_uid
        if not context.get("folder"):
            context["folder"] = self.folder_name or context.get("folder_name") or ""

        return context

    def matches_identifier(self, identifier: str) -> bool:
        """Check if an identifier string from an on-disk manifest matches this entry."""
        target = identifier.strip().lower()
        if not target:
            return False
        candidates = {
            self.mod_uid.strip().lower(),
            self.name.strip().lower(),
            self.package_id.strip().lower(),
            self.folder_name.strip().lower(),
            self.uuid.strip().lower(),
            str(self.metadata.get("folder", "")).strip().lower(),
            str(self.metadata.get("folder_name", "")).strip().lower(),
            str(self.metadata.get("package_id", "")).strip().lower(),
            str(self.metadata.get("Name", "")).strip().lower(),
            str(self.metadata.get("UUID", "")).strip().lower(),
            str(self.metadata.get("Folder", "")).strip().lower(),
            str(self.metadata.get("id", "")).strip().lower(),
            str(self.metadata.get("mod_id", "")).strip().lower(),
        }
        candidates.discard("")
        return target in candidates


class BaseManifestWriter(ABC):
    """Abstract base class for external load-order manifest serializers."""

    @abstractmethod
    def generate_content(
        self,
        entries: list[ManifestEntry],
        plugin: Any,
        existing_content: str | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> str:
        """Generate on-disk manifest content from ordered active entries, optionally reconciling
        with existing on-disk document content.
        """

    @abstractmethod
    def parse_content(self, content: str, plugin: Any = None) -> list[str]:
        """Parse existing on-disk manifest content into a list of entry identifier strings."""

    def write(
        self,
        entries: list[ManifestEntry],
        target_path: Path,
        plugin: Any,
        retention: int = 5,
        generation: int | None = None,
        reconcile: bool = False,
        expected_revision: ManifestRevision | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> None:
        """Atomically writes serialized manifest to target_path with backup rotation
        and per-target serialization.
        """
        self.write_checked(
            entries,
            target_path,
            plugin,
            retention=retention,
            generation=generation,
            reconcile=reconcile,
            expected_revision=expected_revision,
            preserve_external_order=preserve_external_order,
        )

    def write_checked(
        self,
        entries: list[ManifestEntry],
        target_path: Path,
        plugin: Any,
        retention: int = 5,
        generation: int | None = None,
        reconcile: bool = False,
        expected_revision: ManifestRevision | None = None,
        *,
        preserve_external_order: bool = False,
    ) -> ManifestWriteReceipt:
        """Atomically publish a revision-bound manifest and return the published receipt.

        When overwriting an existing target, uses ``exchange_paths`` so the exact displaced
        inode is verified against the reviewed baseline; concurrent external edits are
        restored or preserved in a durable recovery sibling before raising a conflict error.
        When creating a new target, uses ``rename_without_replacing`` so a concurrent
        newcomer is never overwritten.
        """
        target_path = Path(target_path)

        with _manifest_target_locks.lock(target_path) as state:
            if generation is not None and generation < state.committed_generation:
                raise ManifestStaleOperationError(
                    f"Stale manifest write rejected: requested generation {generation} "
                    f"is older than committed generation {state.committed_generation} "
                    f"for {target_path}"
                )

            op_gen = _manifest_target_locks.reserve_generation(state, generation)

            target_path.parent.mkdir(parents=True, exist_ok=True)
            reconcile_file_backups(target_path)
            existing_content: str | None = None
            baseline_rev: ManifestRevision | None = None
            if reconcile or expected_revision is not None:
                existing_content, current_rev = capture_manifest_snapshot(target_path)
                if expected_revision is not None and not expected_revision.matches(current_rev):
                    raise ManifestStaleOperationError(
                        f"Manifest target changed before write could begin: {target_path}"
                    )
                baseline_rev = expected_revision if expected_revision is not None else current_rev
            else:
                baseline_rev = capture_manifest_revision(target_path)

            content = self.generate_content(
                entries,
                plugin,
                existing_content=existing_content,
                preserve_external_order=preserve_external_order,
            )
            payload = content.encode("utf-8")
            published_sha256 = hashlib.sha256(payload).hexdigest()

            fd, tmp_file_str = tempfile.mkstemp(
                dir=target_path.parent,
                prefix=f".{target_path.name}.tmp.",
                suffix=".tmp",
            )
            tmp_file = Path(tmp_file_str)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(payload)
                    f.flush()
                    os.fsync(f.fileno())

                if op_gen < state.committed_generation:
                    raise ManifestStaleOperationError(
                        f"Stale manifest write rejected: newer generation "
                        f"{state.committed_generation} committed while preparing "
                        f"generation {op_gen} for {target_path}"
                    )

                tmp_stat = os.lstat(tmp_file)
                new_target_id = (tmp_stat.st_dev, tmp_stat.st_ino)
                backup_snapshot: dict[Path, bytes] | None = None
                rotation_plan: PendingBackupRotation | None = None
                published = False
                rotation_aborted = False
                if retention > 0 and baseline_rev.exists:
                    backup_snapshot = snapshot_file_backups(target_path)
                    rotation_plan = prepare_backup_rotation(target_path, tmp_file, retention)
                    if (
                        rotation_plan is not None
                        and rotation_plan.prior_target_id != baseline_rev.inode_id
                    ):
                        abort_backup_rotation(rotation_plan, restore_target=False)
                        rotation_aborted = True
                        raise ManifestStaleOperationError(
                            f"Manifest target changed while preparing backup rotation: "
                            f"{target_path}"
                        )

                try:
                    if baseline_rev.exists:
                        try:
                            exchange_paths(tmp_file, target_path)
                        except OSError as exchange_err:
                            if exchange_err.errno not in _EXCHANGE_FALLBACK_ERRNOS:
                                raise
                            logger.debug(
                                "Atomic exchange unavailable for %s (errno %s); verifying baseline "
                                "before fallback replace",
                                target_path,
                                exchange_err.errno,
                            )
                            current_rev = capture_manifest_revision(target_path)
                            if not baseline_rev.matches(current_rev):
                                raise ManifestStaleOperationError(
                                    f"Concurrent external edit detected on {target_path}; "
                                    f"existing file was left untouched"
                                ) from exchange_err
                            os.replace(tmp_file, target_path)
                            published = True
                            fsync_directory(target_path.parent)
                        else:
                            published = True
                            displaced_stat = os.lstat(tmp_file)
                            displaced_is_link = stat.S_ISLNK(displaced_stat.st_mode)
                            displaced_sha = (
                                "" if displaced_is_link else compute_file_sha256(tmp_file)
                            )
                            displaced_rev = ManifestRevision(
                                exists=True,
                                inode_id=(displaced_stat.st_dev, displaced_stat.st_ino),
                                size=displaced_stat.st_size,
                                mtime_ns=displaced_stat.st_mtime_ns,
                                sha256=displaced_sha,
                                is_symlink=displaced_is_link,
                            )
                            if not baseline_rev.matches(displaced_rev):
                                recovery_path: Path | None = None
                                restored = False
                                try:
                                    live_rev = capture_manifest_revision(target_path)
                                except (OSError, ManifestStaleOperationError) as check_err:
                                    logger.warning(
                                        "Could not verify live manifest %s during conflict "
                                        "handling: %s",
                                        target_path,
                                        check_err,
                                    )
                                    live_rev = ManifestRevision(exists=False)
                                if (
                                    live_rev.exists
                                    and not live_rev.is_symlink
                                    and live_rev.inode_id == new_target_id
                                    and live_rev.sha256 == published_sha256
                                ):
                                    exchange_paths(tmp_file, target_path)
                                    restored = True
                                    published = False
                                    try:
                                        swapped_back_sha = compute_file_sha256(tmp_file)
                                    except OSError as verify_err:
                                        logger.warning(
                                            "Failed verifying swapped-back manifest temp %s: %s",
                                            tmp_file,
                                            verify_err,
                                        )
                                        swapped_back_sha = ""
                                    if swapped_back_sha != published_sha256:
                                        recovery_path = _persist_displaced_conflict(
                                            tmp_file, target_path
                                        )
                                else:
                                    recovery_path = _persist_displaced_conflict(
                                        tmp_file, target_path
                                    )
                                if rotation_plan is not None:
                                    abort_backup_rotation(rotation_plan, restore_target=False)
                                    rotation_aborted = True
                                if recovery_path is not None:
                                    raise ManifestStaleOperationError(
                                        f"Concurrent external edit detected on {target_path}; "
                                        f"displaced content preserved at {recovery_path}",
                                        recovery_path=recovery_path,
                                    )
                                if restored:
                                    raise ManifestStaleOperationError(
                                        f"Concurrent external edit detected on {target_path}; "
                                        f"external file was restored untouched"
                                    )
                            tmp_file.unlink(missing_ok=True)
                    else:
                        try:
                            rename_without_replacing(tmp_file, target_path)
                        except FileExistsError as exist_err:
                            raise ManifestStaleOperationError(
                                f"Concurrent manifest creation detected at {target_path}; "
                                f"existing file was left untouched"
                            ) from exist_err
                        published = True

                    if rotation_plan is not None:
                        commit_backup_rotation(rotation_plan)
                    else:
                        fsync_directory(target_path.parent)
                except Exception:
                    if rotation_plan is not None and not rotation_aborted:
                        try:
                            abort_backup_rotation(
                                rotation_plan,
                                restore_target=published,
                                backup_snapshot=backup_snapshot if published else None,
                            )
                        except OSError as rb_err:
                            logger.error(
                                "Failed rolling back backup history for %s: %s",
                                target_path,
                                rb_err,
                            )
                    raise
                state.committed_generation = max(state.committed_generation, op_gen)
                return ManifestWriteReceipt(
                    content=content,
                    sha256=published_sha256,
                    inode_id=new_target_id,
                )
            finally:
                if tmp_file.exists():
                    try:
                        tmp_file.unlink(missing_ok=True)
                    except OSError as err:
                        logger.debug("Failed cleaning up tmp manifest file %s: %s", tmp_file, err)

    def restore_backup(
        self,
        target_path: Path,
        backup_path: Path,
        *,
        generation: int | None = None,
    ) -> None:
        """Restores a previous backup file to target_path with serialization."""
        if not backup_path.is_file():
            raise FileNotFoundError(f"Backup file does not exist: {backup_path}")

        target_path = Path(target_path)
        target_path.parent.mkdir(parents=True, exist_ok=True)

        with _manifest_target_locks.lock(target_path) as state:
            reconcile_file_backups(target_path)
            if generation is not None and generation < state.committed_generation:
                raise ManifestStaleOperationError(
                    f"Stale manifest restore rejected: requested generation {generation} "
                    f"is older than committed generation {state.committed_generation} "
                    f"for {target_path}"
                )

            op_gen = _manifest_target_locks.reserve_generation(state, generation)

            tmp_file = None
            try:
                with (
                    open(backup_path, "rb") as src,
                    tempfile.NamedTemporaryFile(
                        dir=target_path.parent,
                        prefix=f".{target_path.name}.tmp.",
                        suffix=".tmp",
                        delete=False,
                    ) as dst,
                ):
                    tmp_file = Path(dst.name)
                    shutil.copyfileobj(src, dst)
                    dst.flush()
                    os.fsync(dst.fileno())

                if op_gen < state.committed_generation:
                    raise ManifestStaleOperationError(
                        f"Stale manifest restore rejected: newer generation "
                        f"{state.committed_generation} committed while preparing "
                        f"restore generation {op_gen} for {target_path}"
                    )

                os.replace(tmp_file, target_path)
                fsync_directory(target_path.parent)
                state.committed_generation = max(state.committed_generation, op_gen)
            finally:
                if tmp_file is not None:
                    try:
                        tmp_file.unlink(missing_ok=True)
                    except OSError as err:
                        logger.debug("Failed cleaning up tmp manifest file %s: %s", tmp_file, err)
