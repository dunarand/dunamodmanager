"""Serialized, coalesced atomic JSON persistence for interactive applications."""

import copy
import logging
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)


class _WriteJob:
    __slots__ = (
        "path",
        "data",
        "build_snapshot",
        "on_success",
        "on_error",
        "confirmations",
        "coalesce_key",
    )

    def __init__(
        self,
        path: Path,
        *,
        data: dict[str, Any] | None = None,
        build_snapshot: Callable[[], dict[str, Any]] | None = None,
        on_success: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        confirmations: list[Future[None]] | None = None,
        coalesce_key: Path | None = None,
    ) -> None:
        self.path = path
        self.data = data
        self.build_snapshot = build_snapshot
        self.on_success = on_success
        self.on_error = on_error
        self.confirmations = confirmations if confirmations is not None else []
        self.coalesce_key = coalesce_key


class JsonPersistenceQueue:
    """Own detached snapshots and coalesce compatible pending saves per path."""

    def __init__(self) -> None:
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="DMM-Persistence")
        self._lock = threading.Lock()
        self._pending: list[_WriteJob] = []
        self._future: Future[None] | None = None
        self._running = False
        self._closed = False
        self._write_errors: dict[Path, Exception] = {}

    @property
    def closed(self) -> bool:
        """Return True once close() has started rejecting new submissions."""
        with self._lock:
            return self._closed

    def error_for(self, path: Path) -> Exception | None:
        """Return the last unresolved write error for path, if any."""
        with self._lock:
            return self._write_errors.get(path)

    def clear_error(self, path: Path) -> None:
        """Clear a stored write error for path when no pending write remains for it."""
        with self._lock:
            if any(job.path == path for job in self._pending):
                return
            self._write_errors.pop(path, None)

    def _enqueue_locked(self, job: _WriteJob) -> None:
        if self._closed:
            raise RuntimeError("JSON persistence queue is closed")
        if job.coalesce_key is not None:
            for existing in reversed(self._pending):
                if existing.path != job.path:
                    continue
                if existing.coalesce_key != job.coalesce_key:
                    break
                existing.data = job.data
                existing.build_snapshot = job.build_snapshot
                existing.on_success = job.on_success
                existing.on_error = job.on_error
                existing.confirmations.extend(job.confirmations)
                if not self._running:
                    self._start_drain()
                return
        self._pending.append(job)
        if not self._running:
            self._start_drain()

    def submit(
        self,
        path: Path,
        data: dict[str, Any] | None = None,
        *,
        confirm: bool = False,
        build_snapshot: Callable[[], dict[str, Any]] | None = None,
        on_success: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
        coalesce: bool = True,
    ) -> Future[None] | None:
        """Optionally report the result of the pending write for this path."""
        if data is None and build_snapshot is None:
            raise ValueError("submit requires either data or build_snapshot")
        snapshot = copy.deepcopy(data) if data is not None else None
        confirmation = Future[None]() if confirm else None
        job = _WriteJob(
            path,
            data=snapshot,
            build_snapshot=build_snapshot,
            on_success=on_success,
            on_error=on_error,
            confirmations=[confirmation] if confirmation is not None else [],
            coalesce_key=path if coalesce else None,
        )
        with self._lock:
            self._enqueue_locked(job)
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
                job = self._pending.pop(0)
            try:
                data = job.build_snapshot() if job.build_snapshot is not None else job.data
                assert data is not None
                atomic_write_json(job.path, data, indent=4)
            except Exception as err:
                logger.exception("Failed to persist JSON snapshot to %s", job.path)
                if job.on_error is not None:
                    try:
                        job.on_error(err)
                    except Exception:
                        logger.exception("Persistence error callback failed for %s", job.path)
                with self._lock:
                    self._write_errors[job.path] = err
                for confirmation in job.confirmations:
                    confirmation.set_exception(err)
            else:
                if job.on_success is not None:
                    try:
                        job.on_success()
                    except Exception as err:
                        logger.exception("Persistence success callback failed for %s", job.path)
                        if job.on_error is not None:
                            try:
                                job.on_error(err)
                            except Exception:
                                logger.exception(
                                    "Persistence error callback failed for %s", job.path
                                )
                        with self._lock:
                            self._write_errors[job.path] = err
                        for confirmation in job.confirmations:
                            confirmation.set_exception(err)
                        continue
                with self._lock:
                    self._write_errors.pop(job.path, None)
                for confirmation in job.confirmations:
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
