"""Durable sidecar state for manifest synchronization baselines."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.xdg import xdg_state_home

logger = logging.getLogger(__name__)

_STATE_VERSION = 1
_STATE_FILENAME = ".dmm_manifest_sync_state.json"
_file_locks_guard = threading.Lock()
_file_locks: dict[str, threading.Lock] = {}


def _get_store_lock(store_path: Path) -> threading.Lock:
    key = str(store_path.resolve(strict=False))
    with _file_locks_guard:
        lock = _file_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _file_locks[key] = lock
        return lock


def _resolve_target_key(target_path: Path) -> str:
    try:
        return str(target_path.resolve(strict=False))
    except OSError, ValueError:
        return str(target_path)


def _profile_key(target_path: Path, domain: str, profile_id: str) -> str:
    return f"{_resolve_target_key(target_path)}|{domain}|{profile_id}"


@dataclass(frozen=True, slots=True)
class ManifestBaseline:
    """Last agreed synchronization snapshot for a manifest target and profile."""

    target_path: str
    domain: str
    profile_id: str
    content_sha256: str
    disk_items: tuple[str, ...]
    managed_items: tuple[str, ...]
    managed_uids: tuple[str, ...]
    updated_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_path": self.target_path,
            "domain": self.domain,
            "profile_id": self.profile_id,
            "content_sha256": self.content_sha256,
            "disk_items": list(self.disk_items),
            "managed_items": list(self.managed_items),
            "managed_uids": list(self.managed_uids),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> ManifestBaseline | None:
        if not isinstance(data, dict):
            return None
        content_sha256 = data.get("content_sha256")
        target_path = data.get("target_path")
        domain = data.get("domain")
        profile_id = data.get("profile_id")
        if not all(isinstance(v, str) for v in (content_sha256, target_path, domain, profile_id)):
            return None
        disk_items = data.get("disk_items")
        managed_items = data.get("managed_items")
        managed_uids = data.get("managed_uids")
        updated_at = data.get("updated_at", 0)
        if (
            not isinstance(disk_items, list)
            or not isinstance(managed_items, list)
            or not isinstance(managed_uids, list)
        ):
            return None
        if not isinstance(updated_at, int) or isinstance(updated_at, bool):
            updated_at = 0
        return cls(
            target_path=str(target_path),
            domain=str(domain),
            profile_id=str(profile_id),
            content_sha256=str(content_sha256),
            disk_items=tuple(str(x) for x in disk_items),
            managed_items=tuple(str(x) for x in managed_items),
            managed_uids=tuple(str(x) for x in managed_uids),
            updated_at=updated_at,
        )


@dataclass(frozen=True, slots=True)
class TargetWriteRecord:
    """Most recent verified write issued by the manager for a manifest path."""

    domain: str
    profile_id: str
    content_sha256: str
    disk_items: tuple[str, ...]
    updated_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "domain": self.domain,
            "profile_id": self.profile_id,
            "content_sha256": self.content_sha256,
            "disk_items": list(self.disk_items),
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> TargetWriteRecord | None:
        if not isinstance(data, dict):
            return None
        domain = data.get("domain")
        profile_id = data.get("profile_id")
        content_sha256 = data.get("content_sha256")
        disk_items = data.get("disk_items")
        updated_at = data.get("updated_at", 0)
        if not all(isinstance(v, str) for v in (domain, profile_id, content_sha256)):
            return None
        if not isinstance(disk_items, list):
            return None
        if not isinstance(updated_at, int) or isinstance(updated_at, bool):
            updated_at = 0
        return cls(
            domain=str(domain),
            profile_id=str(profile_id),
            content_sha256=str(content_sha256),
            disk_items=tuple(str(x) for x in disk_items),
            updated_at=updated_at,
        )


def resolve_sync_state_path(db: Any) -> Path | None:
    """Resolve the sidecar state file path scoped to db, or None for in-memory/mock DBs."""
    conn_mgr = getattr(db, "conn_mgr", None)
    db_path = getattr(conn_mgr, "db_path", None) if conn_mgr is not None else None
    if isinstance(db_path, (str, Path)):
        raw = str(db_path).strip()
        if not raw or raw == ":memory:":
            return None
        return Path(raw).resolve(strict=False).parent / _STATE_FILENAME
    if db is None:
        return None
    # Mock objects or objects without a real SQLite connection manager stay in-memory.
    if type(db).__module__.startswith("unittest.mock"):
        return None
    if conn_mgr is not None and type(conn_mgr).__module__.startswith("unittest.mock"):
        return None
    return xdg_state_home() / APP_NAME / "manifest_sync_state.json"


class ManifestSyncStateStore:
    """Thread-safe, atomically persisted store for manifest sync baselines."""

    def __init__(self, store_path: Path | None) -> None:
        self._store_path = store_path
        self._memory_baselines: dict[str, ManifestBaseline] = {}
        self._memory_target_writes: dict[str, TargetWriteRecord] = {}
        self._memory_lock = threading.Lock()

    def _load_payload(self) -> dict[str, Any]:
        if self._store_path is None or not self._store_path.is_file():
            return {"version": _STATE_VERSION, "baselines": {}, "target_writes": {}}
        try:
            raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError) as err:
            logger.warning("Failed reading manifest sync state %s: %s", self._store_path, err)
            return {"version": _STATE_VERSION, "baselines": {}, "target_writes": {}}
        if not isinstance(raw, dict):
            return {"version": _STATE_VERSION, "baselines": {}, "target_writes": {}}
        baselines = raw.get("baselines")
        target_writes = raw.get("target_writes")
        return {
            "version": _STATE_VERSION,
            "baselines": dict(baselines) if isinstance(baselines, dict) else {},
            "target_writes": dict(target_writes) if isinstance(target_writes, dict) else {},
        }

    def get_baseline(
        self, target_path: Path, domain: str, profile_id: str
    ) -> ManifestBaseline | None:
        key = _profile_key(target_path, domain, profile_id)
        if self._store_path is None:
            with self._memory_lock:
                return self._memory_baselines.get(key)
        with _get_store_lock(self._store_path):
            payload = self._load_payload()
            return ManifestBaseline.from_dict(payload["baselines"].get(key))

    def get_last_target_write(self, target_path: Path) -> TargetWriteRecord | None:
        t_key = _resolve_target_key(target_path)
        if self._store_path is None:
            with self._memory_lock:
                return self._memory_target_writes.get(t_key)
        with _get_store_lock(self._store_path):
            payload = self._load_payload()
            return TargetWriteRecord.from_dict(payload["target_writes"].get(t_key))

    def record_agreed(
        self,
        target_path: Path,
        domain: str,
        profile_id: str,
        *,
        content_sha256: str,
        disk_items: list[str],
        managed_items: list[str],
        managed_uids: list[str],
        update_target_write: bool = True,
    ) -> None:
        t_key = _resolve_target_key(target_path)
        p_key = _profile_key(target_path, domain, profile_id)
        now = int(time.time())
        baseline = ManifestBaseline(
            target_path=t_key,
            domain=domain,
            profile_id=profile_id,
            content_sha256=content_sha256,
            disk_items=tuple(disk_items),
            managed_items=tuple(managed_items),
            managed_uids=tuple(managed_uids),
            updated_at=now,
        )
        write_rec = TargetWriteRecord(
            domain=domain,
            profile_id=profile_id,
            content_sha256=content_sha256,
            disk_items=tuple(disk_items),
            updated_at=now,
        )
        if self._store_path is None:
            with self._memory_lock:
                self._memory_baselines[p_key] = baseline
                if update_target_write:
                    self._memory_target_writes[t_key] = write_rec
            return
        with _get_store_lock(self._store_path):
            payload = self._load_payload()
            payload["baselines"][p_key] = baseline.to_dict()
            if update_target_write:
                payload["target_writes"][t_key] = write_rec.to_dict()
            atomic_write_json(self._store_path, payload, indent=2)

    def record_target_write_only(
        self,
        target_path: Path,
        domain: str,
        profile_id: str,
        *,
        content_sha256: str,
        disk_items: list[str],
    ) -> None:
        t_key = _resolve_target_key(target_path)
        write_rec = TargetWriteRecord(
            domain=domain,
            profile_id=profile_id,
            content_sha256=content_sha256,
            disk_items=tuple(disk_items),
            updated_at=int(time.time()),
        )
        if self._store_path is None:
            with self._memory_lock:
                self._memory_target_writes[t_key] = write_rec
            return
        with _get_store_lock(self._store_path):
            payload = self._load_payload()
            payload["target_writes"][t_key] = write_rec.to_dict()
            atomic_write_json(self._store_path, payload, indent=2)
