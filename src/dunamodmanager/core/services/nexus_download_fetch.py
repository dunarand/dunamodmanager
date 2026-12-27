"""Collect Nexus download information independently of archive transfer progress."""

from __future__ import annotations

import logging
import math
import os
import sqlite3
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from weakref import ReferenceType, WeakSet, WeakValueDictionary, ref

import requests

from dunamodmanager.core.api.endpoints.download_info import DOWNLOAD_INFO_BATCH_SIZE
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.api.validation import validate_mod_metadata
from dunamodmanager.core.constants.network import NEXUS_REQUIREMENTS_COOLDOWN_SECONDS
from dunamodmanager.core.db.repositories.mods.metadata_repo import register_mod_purge_listener
from dunamodmanager.core.events import (
    DependenciesUpdated,
    GamePluginsChanged,
    ModListUpdated,
    NexusCredentialsChanged,
    NexusDownloadInfoUpdated,
    event_bus,
)
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)
_JOURNAL = "nexus_download_fetch_queue"
_PORTIONS = frozenset({"metadata", "requirements"})
_MAX_PENDING_PURGES_PER_DB = 10_000
_registry_lock = threading.RLock()
_queues: WeakValueDictionary[tuple[str, int], NexusDownloadFetchQueue] = WeakValueDictionary()
_all_queues: WeakSet[NexusDownloadFetchQueue] = WeakSet()
_states_by_db: dict[str, WeakSet[Any]] = {}
_pending_purges_by_db: dict[str, OrderedDict[tuple[str, str], None]] = {}
_published_queues: dict[tuple[str, int], ReferenceType[NexusDownloadFetchQueue]] = {}


def _resolve_db_path_str(db_path: object) -> str:
    if db_path is None:
        return ""
    try:
        return str(Path(os.fspath(db_path)).resolve())  # type: ignore[arg-type]
    except (TypeError, OSError, ValueError) as exc:
        logger.debug("Falling back to string db_path for %r: %s", db_path, exc)
        return str(db_path)


def _prune_state_journal_intents(state: Any, keys: set[tuple[str, str]]) -> None:
    """Remove purged (game, uid) intents from a persisted journal if present."""
    if state is None or not keys:
        return
    if getattr(state, "read_only", False) or getattr(state, "load_failed", False):
        return
    try:
        payload = state.get_runtime_section(_JOURNAL)
    except Exception:
        logger.debug("Could not read Nexus fetch journal while pruning purged mods", exc_info=True)
        return
    if not isinstance(payload, dict):
        return
    raw_intents = payload.get("intents")
    if not isinstance(raw_intents, list) or not raw_intents:
        return
    remaining: list[Any] = []
    pruned = False
    for raw in raw_intents:
        if isinstance(raw, dict):
            raw_game = raw.get("game")
            raw_uid = raw.get("uid")
            if isinstance(raw_game, str) and isinstance(raw_uid, str):
                norm_game = get_game_domain(raw_game) or raw_game
                if (norm_game, raw_uid) in keys:
                    pruned = True
                    continue
        remaining.append(raw)
    if not pruned:
        return
    updated_payload = dict(payload, intents=remaining)
    try:
        state.save_runtime_section(_JOURNAL, updated_payload)
    except Exception:
        logger.warning(
            "Failed persisting pruned Nexus fetch journal after mod purge", exc_info=True
        )


def notify_mods_purged(db_path: object, game_id: str, mod_uids: list[str]) -> None:
    """Drop pending deferred fetch intents for mods purged from the given database."""
    target_path = _resolve_db_path_str(db_path)
    if not target_path or not mod_uids:
        return
    domain = get_game_domain(game_id) or game_id
    keys = {(domain, str(uid)) for uid in mod_uids}
    with _registry_lock:
        queues = list(_all_queues)
        pending_set = _pending_purges_by_db.setdefault(target_path, OrderedDict())
        for key in keys:
            pending_set.pop(key, None)
            pending_set[key] = None
        while len(pending_set) > _MAX_PENDING_PURGES_PER_DB:
            pending_set.popitem(last=False)
        state_set = _states_by_db.get(target_path)
        states = list(state_set) if state_set is not None else []
    for queue in queues:
        if queue._closed:
            continue
        q_path = getattr(getattr(queue.manager, "db", None), "db_path", None)
        if q_path is not None and _resolve_db_path_str(q_path) == target_path:
            queue.mark_mods_purged(game_id, mod_uids)
    try:
        from dunamodmanager.core.config import config

        if _resolve_db_path_str(config.db_path) == target_path:
            cfg_state = getattr(config, "state", None)
            if cfg_state is not None and all(cfg_state is not s for s in states):
                states.append(cfg_state)
    except Exception:
        logger.debug("Could not inspect configured state during mod purge", exc_info=True)
    for state in states:
        _prune_state_journal_intents(state, keys)


register_mod_purge_listener(notify_mods_purged)


def _publish_queues() -> None:
    """Publish an immutable lookup snapshot while holding the writer lock."""
    global _published_queues
    _published_queues = {key: ref(queue) for key, queue in _queues.items()}


def find_nexus_fetch_queue(manager: Any) -> NexusDownloadFetchQueue | None:
    """Find an explicitly owned service using already-resolved database identity."""
    # Readers never wait behind restoration or a worker's SQLite transaction.
    # The published mapping is replaced as a whole and is never mutated.
    reference = _published_queues.get((str(manager.db.db_path), id(manager.nexus_client)))
    queue = reference() if reference is not None else None
    return queue if queue is not None and not queue._closed else None


def enable_nexus_fetch_queue(manager: Any) -> NexusDownloadFetchQueue:
    """Create one service per database/client; only its creator owns cleanup."""
    with _registry_lock:
        if queue := find_nexus_fetch_queue(manager):
            return queue
        if any(
            path == str(manager.db.db_path) and not existing._closed
            for (path, _client), existing in _queues.items()
        ):
            raise ValueError("Database already has a Nexus fetch owner with a different client")
        queue = NexusDownloadFetchQueue(manager, state=manager.config.state)
        _queues[(str(manager.db.db_path), id(manager.nexus_client))] = queue
        manager._owned_fetch_queue = queue
        _publish_queues()
        return queue


def replace_nexus_fetch_client(manager: Any, client: Any) -> None:
    """Atomically rebind an owned coordinator without orphaning its workers."""
    with _registry_lock:
        queue = find_nexus_fetch_queue(manager)
        if queue is None:
            manager._api = client
            return
        if queue.manager is not manager:
            raise ValueError("Only the Nexus fetch owner can replace its client")
        with queue._application_lock:
            old_key = (str(manager.db.db_path), id(manager.nexus_client))
            queue._credentials_changed(NexusCredentialsChanged())
            manager._api = client
            _queues.pop(old_key, None)
            _queues[(str(manager.db.db_path), id(manager.nexus_client))] = queue
            _publish_queues()


@dataclass(frozen=True)
class NexusFetchSnapshot:
    pending: int = 0
    active: int = 0
    completed: int = 0
    failed: int = 0
    paused: bool = False
    remaining_seconds: float = 0.0
    status: str = "idle"
    message: str = ""


@dataclass
class _Intent:
    game: str
    uid: str
    provider_id: str
    portions: set[str]
    baseline: dict[str, Any] | None
    interests: set[str] = field(default_factory=set)
    result: dict[str, Any] = field(default_factory=dict)
    failure: str = ""
    generation: int = 0
    policies: set[str] = field(default_factory=set)


class NexusDownloadFetchQueue:
    """Own the timer, dispatched snapshots, and bounded repair of download reads.

    Commands only change memory and wake the worker. Persistence, API calls and
    result application belong to the worker; pausing never interrupts a cycle
    that was already explicitly or automatically dispatched.
    """

    def __init__(
        self,
        manager: Any,
        *,
        state: Any = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.manager = manager
        self._clock = clock
        self._state = state
        self._condition = threading.Condition(threading.RLock())
        self._application_lock = threading.RLock()
        self._window = float(manager.config.nexus_download_fetch_window_seconds)
        self._paused = bool(manager.config.nexus_download_fetch_start_paused)
        self._remaining = self._window
        self._deadline: float | None = None
        self._pending: dict[tuple[str, str], _Intent] = {}
        self._active: dict[tuple[str, str], _Intent] = {}
        self._authorized: deque[dict[tuple[str, str], _Intent]] = deque()
        self._failed: dict[tuple[str, str], _Intent] = {}
        self._completed = 0
        self._generation = 0
        self._dirty = False
        self._saving = False
        self._journal_error = False
        self._auth_blocked = False
        self._combined_available = True
        self._stop = threading.Event()
        self._closed = False
        self._worker_done = False
        self._purged_keys: set[tuple[str, str]] = set()
        resolved_db_path = _resolve_db_path_str(
            getattr(getattr(self.manager, "db", None), "db_path", None)
        )
        with _registry_lock:
            _all_queues.add(self)
            if resolved_db_path and self._state is not None:
                state_set = _states_by_db.setdefault(resolved_db_path, WeakSet())
                try:
                    state_set.add(self._state)
                except TypeError as exc:
                    logger.debug("State object does not support weak references: %s", exc)
        self._restore()
        self._unsubscribers = [
            event_bus.subscribe(GamePluginsChanged, self._plugins_changed),
            event_bus.subscribe(NexusCredentialsChanged, self._credentials_changed),
        ]
        self._worker = threading.Thread(target=self._run, daemon=True, name="DMM-Nexus-Fetch")
        self._journal_worker = threading.Thread(
            target=self._save_loop, daemon=True, name="DMM-Nexus-Journal"
        )
        self._journal_worker.start()
        self._worker.start()

    def _changed(self) -> None:
        if not self._pending:
            self._deadline = None
        self._dirty = True
        self._condition.notify_all()

    def _remaining_time(self) -> float:
        return (
            max(0.0, self._deadline - self._clock())
            if self._deadline is not None
            else self._remaining
        )

    def snapshot(self) -> NexusFetchSnapshot:
        """Return memory-only status, safe for a main-loop countdown."""
        with self._condition:
            pending = set(self._pending)
            for collection in self._authorized:
                pending.update(collection)
            failures = list(self._failed.values())
            status = "idle"
            if self._journal_error:
                status = "persistence"
            elif self._active:
                status = "fetching"
            elif failures:
                status = failures[0].failure
            elif self._paused:
                status = "paused"
            elif pending:
                status = "collecting"
            remaining = 0.0 if (not self._pending and self._authorized) else self._remaining_time()
            return NexusFetchSnapshot(
                len(pending),
                len(self._active),
                self._completed,
                len(self._failed) + int(self._journal_error),
                self._paused,
                remaining,
                status,
            )

    def portions(self, game: str, uid: str) -> frozenset[str]:
        """Report unresolved information without querying storage."""
        domain = get_game_domain(game)
        with self._condition:
            portions: set[str] = set()
            for collection in (self._pending, self._active, self._failed, *self._authorized):
                if intent := collection.get((domain, uid)):
                    portions.update(intent.portions)
            return frozenset(portions)

    def begin(
        self,
        game: str,
        uid: str,
        file_id: str,
        *,
        metadata: bool,
        requirements: bool,
        policy: str | None = None,
        interest_id: str | None = None,
    ) -> frozenset[str]:
        """Register a validated accepted download from a backend task."""
        identity = ProviderIdentityService(self.manager.db).require(game, uid, ModSourceType.NEXUS)
        game, uid = identity.game_domain, identity.mod_uid
        interest = str(file_id) if interest_id is None else f"{file_id}:{interest_id}"
        cfg = self.manager.config
        policies = (
            {"download"}
            if requirements and cfg.auto_fetch_requirements_on_download and policy != "update"
            else set()
        )
        with self.manager.db.get_connection() as conn:
            conn.execute(
                "DELETE FROM downloaded_archives "
                "WHERE game_id=? AND mod_uid=? AND file_id=? "
                "AND status IN ('Cancelled', 'Error')",
                (game, uid, str(file_id)),
            )
            if requirements and cfg.refetch_requirements_on_update:
                published = conn.execute(
                    "SELECT 1 FROM downloaded_archives WHERE game_id=? AND mod_uid=? "
                    "AND COALESCE(status, 'Completed')='Completed' "
                    "UNION ALL "
                    "SELECT 1 FROM local_files WHERE game_id=? AND mod_uid=? "
                    "LIMIT 1",
                    (game, uid, game, uid),
                ).fetchone()
                if published:
                    policies.add("update")
        requirements = bool(policies)
        client = self.manager.nexus_client
        if (
            requirements
            and self.manager.db.has_mod_requirements_synced(game, uid)
            and hasattr(client, "is_action_allowed")
            and client.is_action_allowed(
                f"req_fetch:{game}:{uid}",
                cooldown_seconds=NEXUS_REQUIREMENTS_COOLDOWN_SECONDS,
            )
            is False
        ):
            requirements = False
        wanted = {
            part
            for part, enabled in (("metadata", metadata), ("requirements", requirements))
            if enabled
        }
        baseline_row = self.manager.db.get_mod_metadata(game, uid)
        baseline = dict(baseline_row) if baseline_row is not None else None
        key = (game, uid)
        resolved_db_path = _resolve_db_path_str(
            getattr(getattr(self.manager, "db", None), "db_path", None)
        )
        with _registry_lock:
            with self._condition:
                if self._closed:
                    raise RuntimeError("Nexus fetch queue is closed")
                if resolved_db_path:
                    pending_purges = _pending_purges_by_db.get(resolved_db_path)
                    if pending_purges is not None:
                        pending_purges.pop(key, None)
                        if not pending_purges:
                            _pending_purges_by_db.pop(resolved_db_path, None)
                self._purged_keys.discard(key)
                deferred: set[str] = set()
                modified = False
                for collection in (self._pending, self._active, *self._authorized, self._failed):
                    if existing := collection.get(key):
                        if existing.portions:
                            existing.interests.add(interest)
                            if requirements:
                                existing.policies.update(policies)
                            wanted.difference_update(existing.portions)
                            deferred.update(existing.portions)
                            modified = True
                if not wanted:
                    if modified:
                        self._changed()
                    return frozenset(deferred)
                if key in self._pending:
                    self._pending[key].portions.update(wanted)
                    self._pending[key].interests.add(interest)
                    if requirements:
                        self._pending[key].policies.update(policies)
                else:
                    self._pending[key] = _Intent(
                        game,
                        uid,
                        str(identity.provider_mod_id),
                        wanted,
                        baseline,
                        {interest},
                        generation=self._generation,
                        policies=policies,
                    )
                deferred.update(self._pending[key].portions)
                if not self._detach_ready_batches():
                    self._remaining = self._window
                    self._deadline = None if self._paused else self._clock() + self._window
                    self._changed()
                return frozenset(deferred)

    def remove_interest(
        self, game: str, uid: str, file_id: str, *, interest_id: str | None = None
    ) -> None:
        """Remove cancelled/failed work only when no other download needs it."""
        key = (get_game_domain(game), uid)
        interest = str(file_id) if interest_id is None else f"{file_id}:{interest_id}"
        with self._condition:
            for collection in (self._pending, self._active, self._failed, *self._authorized):
                if intent := collection.get(key):
                    intent.interests.discard(interest)
                    if not intent.interests:
                        del collection[key]
            self._changed()

    def pause(self) -> None:
        with self._condition:
            if self._closed or self._paused:
                return
            self._remaining = self._remaining_time()
            self._deadline = None
            self._paused = True
            self._changed()

    def resume(self) -> None:
        with self._condition:
            if self._closed or not self._paused:
                return
            self._paused = False
            self._deadline = self._clock() + self._remaining if self._pending else None
            if not self._detach_ready_batches():
                self._changed()

    def _detach_ready_batches(self) -> bool:
        """Authorize complete per-game batches immediately when unpaused."""
        if self._closed or self._paused or not self._pending:
            return False
        by_game: dict[str, list[tuple[str, str]]] = {}
        for key in self._pending:
            by_game.setdefault(key[0], []).append(key)
        detached = False
        for keys in by_game.values():
            while len(keys) >= DOWNLOAD_INFO_BATCH_SIZE:
                batch_keys = keys[:DOWNLOAD_INFO_BATCH_SIZE]
                del keys[:DOWNLOAD_INFO_BATCH_SIZE]
                self._authorized.append({key: self._pending.pop(key) for key in batch_keys})
                detached = True
        if detached:
            if not self._pending:
                self._deadline = None
                self._remaining = self._window
            self._changed()
        return detached

    def _detach(self) -> bool:
        if not self._pending:
            return False
        self._authorized.append(self._pending)
        self._pending = {}
        self._deadline = None
        self._remaining = self._window
        self._changed()
        return True

    def fetch_now(self) -> bool:
        """Authorize the current collection without changing its pause policy."""
        with self._condition:
            return self._detach()

    def dispatch_due(self) -> bool:
        """Evaluate the deadline and full-batch threshold for scheduler integration."""
        with self._condition:
            if self._closed or self._paused:
                return False
            if self._deadline is not None and self._deadline <= self._clock():
                return self._detach()
            return self._detach_ready_batches()

    def retry_failed(self) -> None:
        with self._condition:
            if self._failed:
                collection, self._failed = self._failed, {}
                for intent in collection.values():
                    intent.failure = ""
                    intent.generation = self._generation
                self._authorized.append(collection)
            self._changed()

    def refresh_requirements(self, game: str, uid: str, **options: Any) -> dict[str, Any]:
        """Fulfill one explicit refresh without releasing unrelated held work."""
        with self._application_lock:
            result = self.manager.dependency_service.fetch_and_store_mod_requirements(
                game, uid, **options
            )
            if result.get("error") or (
                result.get("from_cache")
                and not self.manager.db.has_mod_requirements_synced(game, uid)
            ):
                return result
            with self._condition:
                for collection in (self._pending, self._active, self._failed, *self._authorized):
                    if item := collection.get((game, uid)):
                        item.portions.discard("requirements")
                        item.result.pop("requirements", None)
                        if not item.portions:
                            del collection[(game, uid)]
                self._changed()
            return result

    def configure(self) -> None:
        """Apply preference changes without overriding a manual timer hold."""
        cfg = self.manager.config
        window = float(cfg.nexus_download_fetch_window_seconds)
        with self._condition:
            if self._closed:
                return
            if window != self._window:
                self._window = self._remaining = window
                self._deadline = (
                    self._clock() + window if self._pending and not self._paused else None
                )
            enabled_policies = set()
            if cfg.auto_fetch_requirements_on_download:
                enabled_policies.add("download")
            if cfg.refetch_requirements_on_update:
                enabled_policies.add("update")
            for collection in (self._pending, self._failed, *self._authorized):
                for key, intent in list(collection.items()):
                    if not intent.policies & enabled_policies:
                        intent.portions.discard("requirements")
                        intent.result.pop("requirements", None)
                        if not intent.portions:
                            del collection[key]
            self._changed()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """Wait for authorized work and journal writes; never flush a held queue."""
        with self._condition:
            return self._condition.wait_for(
                lambda: not (self._active or self._authorized or self._dirty or self._saving),
                timeout=timeout,
            )

    def close(self, timeout: float = 30.0) -> bool:
        """Stop unsent requests and persist remaining intents without dispatching."""
        with self._condition:
            if self._closed:
                return (
                    not (self._worker.is_alive() or self._journal_worker.is_alive())
                    and not self._journal_error
                )
            self._closed = True
            self._stop.set()
            self._changed()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._worker.join(timeout)
        self._journal_worker.join(timeout)
        return (
            not (self._worker.is_alive() or self._journal_worker.is_alive())
            and not self._journal_error
        )

    def _credentials_changed(self, _event: NexusCredentialsChanged) -> None:
        with self._application_lock, self._condition:
            self._generation += 1
            self._auth_blocked = False
            self._combined_available = True
            for collection in (self._pending, self._failed, *self._authorized):
                for item in collection.values():
                    item.generation = self._generation
                    item.result.clear()
            self._changed()

    def _plugins_changed(self, event: GamePluginsChanged) -> None:
        if not event.removed:
            return
        with self._application_lock, self._condition:
            for collection in (self._pending, self._active, self._failed, *self._authorized):
                for key in list(collection):
                    if event.domain_name is None or key[0] == event.domain_name:
                        del collection[key]
            self._changed()

    def _journal(self) -> dict[str, Any]:
        intents = []
        for collection in (self._pending, self._active, *self._authorized, self._failed):
            for item in collection.values():
                intents.append(
                    {
                        "game": item.game,
                        "uid": item.uid,
                        "provider_id": item.provider_id,
                        "portions": sorted(item.portions),
                        "baseline": item.baseline,
                        "interests": sorted(item.interests),
                        "failure": item.failure,
                        "policies": sorted(item.policies),
                    }
                )
        return {
            "version": 1,
            "paused": self._paused,
            "remaining": self._remaining_time(),
            "intents": intents,
        }

    def _restore(self) -> None:
        if self._state is None:
            return
        payload = self._state.get_runtime_section(_JOURNAL)
        if payload is None:
            return
        if payload.get("version") != 1 or type(payload.get("paused")) is not bool:
            raise ValueError("Unsupported Nexus fetch journal")
        remaining = payload.get("remaining")
        if type(remaining) not in (float, int) or not math.isfinite(remaining) or remaining < 0:
            raise ValueError("Invalid Nexus fetch duration")
        raw_intents = payload.get("intents")
        if not isinstance(raw_intents, list):
            raise ValueError("Invalid Nexus fetch intents")
        if not raw_intents and not payload["paused"]:
            # A drained automatic session has no hold to restore. Honor the
            # configured start-paused policy for this new session.
            return
        resolved_db_path = _resolve_db_path_str(
            getattr(getattr(self.manager, "db", None), "db_path", None)
        )
        with _registry_lock:
            pending_purges = (
                set(_pending_purges_by_db.get(resolved_db_path, ())) if resolved_db_path else set()
            )
        skipped_purged = False
        for raw in raw_intents:
            if not isinstance(raw, dict):
                raise ValueError("Invalid Nexus fetch identity")
            game, uid = raw.get("game"), raw.get("uid")
            if not isinstance(game, str) or not isinstance(uid, str):
                raise ValueError("Invalid Nexus fetch identity")
            norm_game = get_game_domain(game) or game
            if (norm_game, uid) in pending_purges:
                with self._condition:
                    self._purged_keys.add((norm_game, uid))
                skipped_purged = True
                continue
            try:
                identity = ProviderIdentityService(self.manager.db).require(
                    game, uid, ModSourceType.NEXUS
                )
            except ValueError, KeyError:
                continue
            if str(identity.provider_mod_id) != raw.get("provider_id"):
                logger.warning(
                    "Discarding stale Nexus fetch intent for %s in %s "
                    "(journal provider_id=%r, current=%r)",
                    uid,
                    game,
                    raw.get("provider_id"),
                    identity.provider_mod_id,
                )
                continue
            portions, interests, baseline = (
                raw.get("portions"),
                raw.get("interests"),
                raw.get("baseline"),
            )
            if (
                not isinstance(portions, list)
                or any(p not in _PORTIONS for p in portions)
                or not isinstance(interests, list)
                or any(not isinstance(i, str) for i in interests)
                or (baseline is not None and not isinstance(baseline, dict))
            ):
                raise ValueError("Invalid Nexus fetch intent")
            # Persisted failed/cancelled archive history is authoritative; an
            # absent registration may still be a recoverable interrupted job.
            with self.manager.db.get_connection() as conn:
                dead = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT d.file_id FROM downloaded_archives d "
                        "WHERE d.game_id=? AND d.mod_uid=? "
                        "AND d.status IN ('Cancelled', 'Error') AND NOT EXISTS "
                        "(SELECT 1 FROM local_files l WHERE l.game_id=d.game_id "
                        "AND l.mod_uid=d.mod_uid AND l.file_name=d.file_name)",
                        (game, uid),
                    )
                }
            live = {interest for interest in interests if interest.split(":", 1)[0] not in dead}
            if not live or not portions:
                continue
            item = _Intent(game, uid, str(identity.provider_mod_id), set(portions), baseline, live)
            policies = raw.get("policies", ["download"])
            if not isinstance(policies, list) or any(
                p not in ("download", "update") for p in policies
            ):
                raise ValueError("Invalid Nexus fetch policy")
            item.policies.update(policies)
            item.failure = str(raw.get("failure") or "")
            target = self._failed if item.failure else self._pending
            self._merge_into(target, item)
        if self._pending or self._failed:
            self._paused, self._remaining = payload["paused"], float(remaining)
        elif not raw_intents and payload["paused"]:
            self._paused = True
        if self._pending and not self._paused:
            self._deadline = self._clock() + self._remaining
        if skipped_purged:
            with self._condition:
                self._dirty = True

    def _persist(self, payload: dict[str, Any]) -> None:
        if self._state is None:
            return
        try:
            self._state.save_runtime_section(_JOURNAL, payload)
        except Exception:
            logger.exception("Failed to persist Nexus download fetch queue")
            with self._condition:
                self._journal_error = True
        else:
            with self._condition:
                self._journal_error = False

    def _save_loop(self) -> None:
        """Coalesce journal mutations even while an HTTP cycle is blocked."""
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._dirty or self._worker_done)
                if not self._dirty and self._worker_done:
                    return
                payload = self._journal()
                self._dirty = False
                self._saving = True
            try:
                self._persist(payload)
            except Exception:
                logger.exception("Unexpected error in Nexus download fetch journal loop")
                with self._condition:
                    self._journal_error = True
            finally:
                with self._condition:
                    self._saving = False
                    self._condition.notify_all()

    def _run(self) -> None:
        try:
            self._dispatch_loop()
        finally:
            with self._condition:
                self._worker_done = True
                self._changed()

    def _dispatch_loop(self) -> None:
        while True:
            collection: dict[tuple[str, str], _Intent] | None = None
            with self._condition:
                self.dispatch_due()
                if self._closed:
                    return
                if self._authorized:
                    collection = self._authorized.popleft()
                    self._active = collection
                    self._completed = 0
                    self._changed()
                if collection is None:
                    delay = (
                        max(0.0, self._deadline - self._clock())
                        if self._deadline is not None
                        else None
                    )
                    self._condition.wait(timeout=delay)
                    continue
            if collection is not None:
                try:
                    self._process(collection)
                except Exception:
                    logger.exception("Unexpected Nexus download information failure")
                    with self._condition:
                        for intent in list(collection.values()):
                            if not (intent.portions and intent.interests):
                                continue
                            if self._stop.is_set():
                                self._merge_into(self._pending, intent)
                            else:
                                intent.failure = "failed"
                                self._merge_into(self._failed, intent)
                finally:
                    with self._condition:
                        self._active = {}
                        self._changed()

    @staticmethod
    def _failure(error: Exception) -> str:
        if isinstance(error, RateLimitError):
            return "cooldown"
        if isinstance(error, requests.HTTPError) and error.response is not None:
            if error.response.status_code in (401, 403):
                return "auth"
            if error.response.status_code == 429:
                return "cooldown"
        return "failed"

    def mark_mods_purged(self, game: str, mod_uids: list[str]) -> None:
        """Discard pending, active, and failed intents for mods deleted from SQLite."""
        domain = get_game_domain(game) or game
        keys = {(domain, str(uid)) for uid in mod_uids}
        if not keys:
            return
        with self._condition:
            self._purged_keys.update(keys)
            changed = False
            for key in keys:
                for collection in (self._pending, self._active, *self._authorized, self._failed):
                    if collection.pop(key, None) is not None:
                        changed = True
            if changed:
                self._changed()

    def _valid(self, item: _Intent) -> bool:
        with self._condition:
            return (
                not self._stop.is_set()
                and item.generation == self._generation
                and bool(item.interests)
                and (item.game, item.uid) not in self._purged_keys
                and (item.game, item.uid) in self._active
            )

    def _process(self, collection: dict[tuple[str, str], _Intent]) -> None:
        groups: dict[str, list[_Intent]] = {}
        with self._condition:
            candidates = list(collection.values())
        for item in candidates:
            groups.setdefault(item.game, []).append(item)
        for game, items in groups.items():
            for start in range(0, len(items), DOWNLOAD_INFO_BATCH_SIZE):
                chunk = [
                    item
                    for item in items[start : start + DOWNLOAD_INFO_BATCH_SIZE]
                    if self._valid(item)
                ]
                with self._condition:
                    if self._auth_blocked:
                        for item in chunk:
                            item.failure = "auth"
                # Local-write failures carry complete fetched portions into an
                # explicit retry, so they do not cause a duplicate remote read.
                categories_checked = False
                for round_number in range(2):
                    with self._condition:
                        if self._stop.is_set():
                            break
                        combined_available = self._combined_available
                        missing: list[tuple[_Intent, set[str], int]] = []
                        metadata_ids: set[str] = set()
                        requirement_ids: set[str] = set()
                        for item in chunk:
                            if item.failure or not self._valid(item):
                                continue
                            wanted = set(item.portions) - item.result.keys()
                            if not wanted:
                                continue
                            missing.append((item, wanted, item.generation))
                            if "metadata" in wanted:
                                metadata_ids.add(item.provider_id)
                            if "requirements" in wanted:
                                requirement_ids.add(item.provider_id)
                    if not missing:
                        break
                    if metadata_ids and not categories_checked:
                        categories_checked = True
                        if not self.manager.db.get_game_categories(game):
                            NexusService(
                                self.manager.db, lambda: self.manager.nexus_client
                            ).ensure_game_categories(game)
                    result: dict[str, dict[str, Any]] = {}
                    try:
                        if round_number == 0 and combined_available:
                            result = self.manager.nexus_client.get_mod_download_info_batch(
                                game,
                                [item.provider_id for item, _, _ in missing],
                                metadata_ids=metadata_ids,
                                requirement_ids=requirement_ids,
                                cancel_token=self._stop,
                            )
                        else:
                            # Repair with existing separate shapes, avoiding a
                            # second identical unsupported combined query.
                            result = {}
                            if metadata_ids:
                                for uid, value in self.manager.nexus_client.get_mod_metadata_batch(
                                    game, sorted(metadata_ids), cancel_token=self._stop
                                ).items():
                                    result.setdefault(uid, {})["metadata"] = value
                            if requirement_ids:
                                for (
                                    uid,
                                    value,
                                ) in self.manager.nexus_client.get_mod_requirements_batch(
                                    game, sorted(requirement_ids), cancel_token=self._stop
                                ).items():
                                    result.setdefault(uid, {})["requirements"] = value
                    except (requests.RequestException, RateLimitError) as error:
                        self._block_invalid_credentials(error, missing[0][2])
                        failure = self._failure(error)
                        with self._condition:
                            for item, _, _ in missing:
                                item.failure = failure
                    except ValueError, TypeError:
                        logger.debug(
                            "Nexus information batch needs compatible lookup", exc_info=True
                        )
                    with self._condition:
                        for item, _, _ in missing:
                            data = result.get(item.provider_id, {})
                            if (
                                data.get("unsupported") is True
                                and item.generation == self._generation
                            ):
                                self._combined_available = False
                            for part in item.portions:
                                if part in data:
                                    item.result[part] = data[part]
                            if errors := data.get("errors"):
                                for error in errors.values():
                                    self._block_invalid_credentials(error, item.generation)
                                item.failure = self._failure(next(iter(errors.values())))
                    if round_number == 1:
                        break
                for item in chunk:
                    with self._condition:
                        if not self._valid(item):
                            continue
                        missing_parts = (
                            [] if item.failure else sorted(item.portions - item.result.keys())
                        )
                        gen = item.generation
                    for part in missing_parts:
                        try:
                            if part == "metadata":
                                fetched = self.manager.nexus_client.get_mod(game, item.provider_id)
                            else:
                                fetched = self.manager.nexus_client.get_mod_requirements(
                                    game, int(item.provider_id)
                                )
                        except (
                            requests.RequestException,
                            RateLimitError,
                            ValueError,
                            TypeError,
                        ) as error:
                            with self._condition:
                                item.failure = self._failure(error)
                            self._block_invalid_credentials(error, gen)
                            break
                        with self._condition:
                            if part in item.portions:
                                item.result[part] = fetched
                    self._apply(item)
        with self._condition:
            for item in list(collection.values()):
                if not (item.portions and item.interests):
                    continue
                if self._stop.is_set():
                    self._merge_into(self._pending, item)
                elif item.generation != self._generation:
                    item.generation = self._generation
                    item.result.clear()
                    item.failure = "auth"
                    self._merge_into(self._failed, item)
                else:
                    item.failure = item.failure or "failed"
                    self._merge_into(self._failed, item)

    @staticmethod
    def _merge_into(target: dict[tuple[str, str], _Intent], item: _Intent) -> None:
        key = (item.game, item.uid)
        if existing := target.get(key):
            if "metadata" in item.portions:
                existing.baseline = item.baseline
            existing.portions.update(item.portions)
            existing.interests.update(item.interests)
            existing.policies.update(item.policies)
            existing.result.update(item.result)
            existing.failure = item.failure or existing.failure
        else:
            target[key] = item

    def _block_invalid_credentials(self, error: Exception, generation: int) -> None:
        if (
            isinstance(error, requests.HTTPError)
            and error.response is not None
            and error.response.status_code == 401
        ):
            with self._condition:
                if generation == self._generation:
                    self._auth_blocked = True

    def _mod_exists_for_requirements(self, game: str, uid: str) -> bool:
        db = self.manager.db
        if db.get_mod_metadata(game, uid) is not None:
            return True
        with db.get_connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM local_files WHERE game_id=? AND mod_uid=? "
                "UNION ALL "
                "SELECT 1 FROM downloaded_archives WHERE game_id=? AND mod_uid=? "
                "AND COALESCE(status, 'Completed') = 'Completed' "
                "LIMIT 1",
                (game, uid, game, uid),
            ).fetchone()
        return row is not None

    def _apply(self, item: _Intent) -> None:
        applied: set[str] = set()
        skipped: set[str] = set()
        metadata_category_id: int | None = None
        metadata_saved = False
        with self._condition:
            parts = sorted(item.portions & item.result.keys())
        for part in parts:
            try:
                with self._application_lock:
                    with self._condition:
                        if (
                            not self._valid(item)
                            or part not in item.portions
                            or part not in item.result
                        ):
                            return
                        payload = item.result[part]
                    if part == "metadata":
                        saved, category_id = self._apply_metadata(item, payload)
                        if saved:
                            metadata_saved = True
                            metadata_category_id = category_id
                        else:
                            skipped.add(part)
                            continue
                    else:
                        if not self._mod_exists_for_requirements(item.game, item.uid):
                            skipped.add(part)
                            continue
                        result = self.manager.dependency_service.fetch_and_store_mod_requirements(
                            item.game,
                            item.uid,
                            requirements_data=payload,
                            bypass_cooldown=True,
                        )
                        if result.get("error"):
                            raise ValueError("Could not persist fetched requirements")
            except OSError, ValueError, RuntimeError, sqlite3.Error:
                logger.exception("Could not apply Nexus %s for %s", part, item.uid)
                with self._condition:
                    item.failure = "failed"
            else:
                applied.add(part)
        if metadata_saved and not self._stop.is_set():
            NexusService(self.manager.db, lambda: self.manager.nexus_client).ensure_game_categories(
                item.game, metadata_category_id
            )
        with self._condition:
            item.portions.difference_update(applied | skipped)
            for part in applied | skipped:
                item.result.pop(part, None)
            if applied and not item.portions:
                self._completed += 1
        if applied:
            event_bus.publish(
                NexusDownloadInfoUpdated(
                    item.game, item.uid, "metadata" in applied, "requirements" in applied
                )
            )
            if "metadata" in applied:
                event_bus.publish(ModListUpdated(item.game))
            if "requirements" in applied:
                event_bus.publish(DependenciesUpdated(item.game, item.uid))

    def _apply_metadata(self, item: _Intent, raw: dict[str, Any]) -> tuple[bool, int | None]:
        data = validate_mod_metadata(raw, game_domain=item.game, mod_id=item.provider_id)
        db = self.manager.db
        with db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            current_row = db.get_mod_metadata(item.game, item.uid)
            current = dict(current_row) if current_row is not None else None
            if item.baseline is not None and current is None:
                return False, None
            with self._condition:
                if (item.game, item.uid) in self._purged_keys:
                    return False, None
            baseline = item.baseline or {}
            placeholder, adult_override = db.mods.metadata.get_metadata_provenance(
                item.game, item.uid
            )
            # Provider placeholders are replaceable; explicit adult overrides,
            # including false, remain authoritative during initial ingestion.
            if current is not None and not placeholder:
                for key, value in current.items():
                    if key in data and (
                        value != baseline.get(key) or key == "contains_adult_content"
                    ):
                        data[key] = value
            if current is not None and adult_override:
                data["contains_adult_content"] = current["contains_adult_content"]
            if current is not None and str(current.get("picture_url") or "").startswith("file:"):
                data["picture_url"] = current["picture_url"]
            db.save_mod_metadata(
                item.game,
                item.uid,
                dict(data, metadata_placeholder=False, upstream_status=None),
            )
            if (
                (placeholder or (current is None and item.baseline is None))
                and not adult_override
                and self.manager.config.auto_tag_adult_content
                and data.get("contains_adult_content")
            ):
                from dunamodmanager.core.i18n import translate

                db.ensure_system_tag(
                    item.game,
                    "system_adult",
                    translate("ui.tags.system_adult_title"),
                    "#e01b24",
                    translate("ui.tags.system_adult_description"),
                )
                db.add_mod_tag(item.game, item.uid, "system_adult")
        return True, data.get("category_id")
