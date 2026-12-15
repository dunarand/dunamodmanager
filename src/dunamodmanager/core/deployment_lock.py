"""Per-game reentrant deployment lock coordination across manager and services."""

import threading
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

from dunamodmanager.core.parser import get_game_domain

NATIVE_LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()))

_BATCH_WORKER_LOCAL = threading.local()


def _normalize_lock_key(game_name: str) -> str:
    domain = get_game_domain(game_name)
    return domain if domain else str(game_name).strip().lower()


def resolve_deployment_lock(
    game_name: str,
    *,
    manager: Any = None,
    db: Any = None,
) -> AbstractContextManager[Any]:
    """Resolve the shared per-game reentrant deployment lock for manager/db callers."""
    domain = _normalize_lock_key(game_name)

    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager

    if db is None and manager is not None:
        db = getattr(manager, "db", None)
    if db is not None and hasattr(db, "get_deployment_lock"):
        lock = db.get_deployment_lock(domain)
        if isinstance(lock, NATIVE_LOCK_TYPES):
            return lock
    if manager is not None and hasattr(manager, "_get_deployment_lock"):
        lock = manager._get_deployment_lock(domain)
        if isinstance(lock, NATIVE_LOCK_TYPES):
            return lock

    # Standalone filesystem callers may have no open database handle.
    from dunamodmanager.core.models.mod_identity import normalize_game_domain

    db_path = getattr(db, "db_path", None)
    key = (
        (db_path if isinstance(db_path, Path) else config.db_path).resolve(),
        normalize_game_domain(domain),
    )
    with DatabaseManager._deployment_locks_mutex:
        return DatabaseManager._deployment_locks.setdefault(key, threading.RLock())


def is_batch_deployment_worker(game_name: str, *, manager: Any = None, db: Any = None) -> bool:
    """Return whether this worker is borrowing the parent's database/game lock."""
    locks = getattr(_BATCH_WORKER_LOCAL, "locks", ())
    return bool(locks and resolve_deployment_lock(game_name, manager=manager, db=db) in locks)


@contextmanager
def batch_deployment_worker_scope(
    game_name: str, *, manager: Any = None, db: Any = None
) -> Generator[None, None, None]:
    """Mark the specific lock already held by the parent of a batch worker."""
    previous = getattr(_BATCH_WORKER_LOCAL, "locks", ())
    lock = resolve_deployment_lock(game_name, manager=manager, db=db)
    _BATCH_WORKER_LOCAL.locks = (*previous, lock)
    try:
        yield
    finally:
        _BATCH_WORKER_LOCAL.locks = previous


@contextmanager
def hold_deployment_lock(
    game_name: str,
    *,
    manager: Any = None,
    db: Any = None,
) -> Generator[None, None, None]:
    """Acquire the shared per-game deployment RLock unless inside a parent-locked batch worker."""
    if is_batch_deployment_worker(game_name, manager=manager, db=db):
        yield
        return

    lock = resolve_deployment_lock(game_name, manager=manager, db=db)
    with lock:
        yield
