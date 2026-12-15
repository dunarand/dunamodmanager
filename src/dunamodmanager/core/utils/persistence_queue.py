"""Serialized, coalesced atomic JSON persistence for interactive applications."""

import copy
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)


class JsonPersistenceQueue:
    """Own detached snapshots and keep only the latest pending save per path."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="DMM-Persistence")
        self._lock = threading.Lock()
        self._pending: dict[Path, dict[str, Any]] = {}
        self._confirmations: dict[Path, list[Future[None]]] = {}
        self._future: Future[None] | None = None
        self._running = False
        self._closed = False
        self._write_errors: dict[Path, Exception] = {}

    def submit(
        self, path: Path, data: dict[str, Any], *, confirm: bool = False
    ) -> Future[None] | None:
        """Optionally report the result of the pending write for this path."""
        snapshot = copy.deepcopy(data)
        confirmation = Future[None]() if confirm else None
        with self._lock:
            if self._closed:
                raise RuntimeError("JSON persistence queue is closed")
            self._pending[path] = snapshot
            if confirmation is not None:
                self._confirmations.setdefault(path, []).append(confirmation)
            if not self._running:
                self._start_drain()
        return confirmation

    def _start_drain(self) -> None:
        # The caller holds the lock, so the worker cannot run ahead of publication.
        self._future = self._executor.submit(self._drain)
        self._running = True

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._running = False
                    return
                path = next(iter(self._pending))
                data = self._pending.pop(path)
                confirmations = self._confirmations.pop(path, [])
            try:
                atomic_write_json(path, data, indent=4)
            except Exception as err:
                logger.exception("Failed to persist JSON snapshot to %s", path)
                with self._lock:
                    self._write_errors[path] = err
                for confirmation in confirmations:
                    confirmation.set_exception(err)
            else:
                with self._lock:
                    self._write_errors.pop(path, None)
                for confirmation in confirmations:
                    confirmation.set_result(None)

    def close(self) -> None:
        """Flush all submitted snapshots before releasing the worker."""
        with self._lock:
            self._closed = True
        try:
            self.flush()
        finally:
            self._executor.shutdown(wait=True)

    def flush(self) -> None:
        """Wait until idle and raise any write failure still unresolved by a later save."""
        while True:
            with self._lock:
                if not self._running:
                    if self._pending:
                        self._start_drain()
                    else:
                        if self._write_errors:
                            raise next(iter(self._write_errors.values()))
                        return
                future = self._future
            assert future is not None
            future.result()
