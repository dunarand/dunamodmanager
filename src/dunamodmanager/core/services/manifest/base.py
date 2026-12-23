"""Base classes for load-order manifest and text-file serialization."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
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

logger = logging.getLogger(__name__)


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
    ) -> str:
        """Generate on-disk manifest content from ordered active entries, optionally reconciling
        with existing on-disk document content.
        """

    @abstractmethod
    def parse_content(self, content: str) -> list[str]:
        """Parse existing on-disk manifest content into a list of entry identifier strings."""

    def write(
        self,
        entries: list[ManifestEntry],
        target_path: Path,
        plugin: Any,
        retention: int = 5,
        generation: int | None = None,
        reconcile: bool = False,
    ) -> None:
        """Atomically writes serialized manifest to target_path with backup rotation
        and per-target serialization.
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
            if reconcile:
                try:
                    target_path.lstat()
                except FileNotFoundError:
                    logger.debug("No existing manifest to reconcile at %s", target_path)
                else:
                    existing_content = target_path.read_text(encoding="utf-8")

            content = self.generate_content(entries, plugin, existing_content=existing_content)

            fd, tmp_file_str = tempfile.mkstemp(
                dir=target_path.parent,
                prefix=f".{target_path.name}.tmp.",
                suffix=".tmp",
            )
            tmp_file = Path(tmp_file_str)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())

                if op_gen < state.committed_generation:
                    raise ManifestStaleOperationError(
                        f"Stale manifest write rejected: newer generation "
                        f"{state.committed_generation} committed while preparing "
                        f"generation {op_gen} for {target_path}"
                    )

                backup_snapshot: dict[Path, bytes] | None = None
                rotation_plan: PendingBackupRotation | None = None
                published = False
                if retention > 0 and target_path.exists():
                    backup_snapshot = snapshot_file_backups(target_path)
                    rotation_plan = prepare_backup_rotation(target_path, tmp_file, retention)

                try:
                    os.replace(tmp_file, target_path)
                    published = True
                    if rotation_plan is not None:
                        commit_backup_rotation(rotation_plan)
                    else:
                        fsync_directory(target_path.parent)
                except Exception:
                    if rotation_plan is not None:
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
