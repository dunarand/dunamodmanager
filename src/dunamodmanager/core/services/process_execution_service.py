"""Owned process lifetimes and bounded single-writer output capture."""

from __future__ import annotations

import logging
import os
import selectors
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from queue import Queue
from typing import IO, BinaryIO

from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState

logger = logging.getLogger(__name__)
ProcessCallback = Callable[[ProcessSnapshot], None]


def _reject_unsafe_log_path(path: Path) -> None:
    """Reject symlinks and non-regular files at a process log path."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing to follow symlink for process log: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise IsADirectoryError(f"Process log path is not a regular file: {path}")


def _write_log_snapshot_atomic(log_path: Path, header: bytes, tail: bytes | bytearray) -> None:
    """Atomically replace log_path with header+tail so errors never corrupt prior bytes."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=log_path.parent,
            prefix=f".{log_path.name}.tmp.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(header)
            tmp_file.write(tail)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, log_path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as err:
                logger.debug("Failed removing temporary log file '%s': %s", tmp_path, err)


@dataclass
class _Execution:
    snapshot: ProcessSnapshot
    process: subprocess.Popen[bytes] | None = None
    done: threading.Event = field(default_factory=threading.Event)
    notifications: Queue[ProcessSnapshot | None] = field(default_factory=Queue)
    observer: threading.Thread | None = None
    observer_done: threading.Event = field(default_factory=threading.Event)


class ProcessExecutionService:
    """Track only Popen children; never infer ownership of Wine servers or descendants.

    Output retains a bounded header and tail, with two previous runs. One monitor
    owns each active log. Capture errors are recorded on log_error without forcing
    a zero-exit process into FAILED, while continuing to drain output and reap
    the child. Call wait() for capture completion; Popen.wait() alone only waits
    for OS process exit.
    """

    def __init__(self, max_log_bytes: int = 1024 * 1024, retained_logs: int = 2) -> None:
        if max_log_bytes < 1024 or retained_logs < 0:
            raise ValueError("Invalid process log limits")
        self.max_log_bytes = max_log_bytes
        self.retained_logs = retained_logs
        self._lock = threading.RLock()
        self._runs: dict[str, _Execution] = {}
        self._closed = False

    @staticmethod
    def _deliver(callback: ProcessCallback, run: _Execution) -> None:
        # External observers never run under launch/tracking locks. A callback
        # may wait for OS completion without blocking the output monitor.
        try:
            while (snapshot := run.notifications.get()) is not None:
                try:
                    callback(snapshot)
                except Exception:
                    logger.exception("Process state callback failed for %s", snapshot.process_key)
        finally:
            run.observer_done.set()

    @staticmethod
    def _notify(run: _Execution, snapshot: ProcessSnapshot, *, terminal: bool = False) -> None:
        run.notifications.put(snapshot)
        if terminal:
            run.notifications.put(None)

    def record_failure(
        self,
        process_key: str,
        log_path: Path,
        error: Exception,
        callback: ProcessCallback | None = None,
    ) -> None:
        """Expose preparation failure without replacing another active execution."""
        with self._lock:
            previous = self._runs.get(process_key)
            if previous and not previous.done.is_set():
                return
            run = _Execution(
                ProcessSnapshot(process_key, ProcessState.FAILED, log_path, error=str(error))
            )
            run.done.set()
            self._runs[process_key] = run
        if callback:
            try:
                callback(run.snapshot)
            except Exception:
                logger.exception("Process preparation callback failed for %s", process_key)

    def launch(
        self,
        process_key: str,
        command: list[str],
        working_dir: Path,
        environment: dict[str, str],
        log_path: Path,
        header: str,
        callback: ProcessCallback | None = None,
        tracking_scope: str = "dispatched_process",
    ) -> subprocess.Popen[bytes]:
        """Reserve identity before rotating/opening; dispatch errors propagate to caller."""
        run: _Execution | None = None
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("Process execution service is closed")
                previous = self._runs.get(process_key)
                if previous and not previous.done.is_set():
                    raise RuntimeError("Process is already active")
                if any(
                    run.snapshot.log_path == log_path and not run.done.is_set()
                    for run in self._runs.values()
                ):
                    raise RuntimeError("Process log is already active")
                run = _Execution(
                    ProcessSnapshot(
                        process_key,
                        ProcessState.DISPATCHED,
                        log_path,
                        tracking_scope=tracking_scope,
                    )
                )
                self._runs[process_key] = run
                handle: BinaryIO | None = None
                proc: subprocess.Popen[bytes] | None = None
                selector: selectors.BaseSelector | None = None
                try:
                    if callback:
                        observer = threading.Thread(
                            target=self._deliver,
                            args=(callback, run),
                            daemon=True,
                            name="process-events",
                        )
                        observer.start()
                        run.observer = observer
                    self._notify(run, run.snapshot)
                    selector = selectors.DefaultSelector()
                    log_path.parent.mkdir(parents=True, exist_ok=True)
                    _reject_unsafe_log_path(log_path)
                    for index in range(1, self.retained_logs + 1):
                        _reject_unsafe_log_path(Path(f"{log_path}.{index}"))

                    rotated_moves: list[tuple[Path, Path]] = []
                    new_log_created = False
                    try:
                        for index in range(self.retained_logs, 0, -1):
                            source = log_path if index == 1 else Path(f"{log_path}.{index - 1}")
                            dest = Path(f"{log_path}.{index}")
                            if source.exists():
                                source.replace(dest)
                                rotated_moves.append((source, dest))
                        open_flags = (
                            os.O_RDWR | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                        )
                        fd = os.open(log_path, open_flags, 0o600)
                        new_log_created = True
                        try:
                            handle = os.fdopen(fd, "w+b")
                        except Exception:
                            os.close(fd)
                            raise
                        header_bytes = header.encode("utf-8")[: self.max_log_bytes // 4]
                        handle.write(header_bytes)
                        handle.flush()
                        proc = subprocess.Popen(
                            command,
                            cwd=str(working_dir),
                            env=environment,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                    except Exception:
                        if handle is not None:
                            try:
                                handle.close()
                            except OSError:
                                logger.exception(
                                    "Failed closing process log after dispatch failure"
                                )
                            handle = None
                        if new_log_created:
                            try:
                                log_path.unlink(missing_ok=True)
                            except OSError:
                                logger.debug("Failed removing unstarted log %s", log_path)
                        for source, dest in reversed(rotated_moves):
                            try:
                                if dest.exists():
                                    dest.replace(source)
                            except OSError:
                                logger.debug("Failed restoring rotated log %s -> %s", dest, source)
                        raise
                    assert proc.stdout is not None
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    run.process = proc
                    run.snapshot = replace(run.snapshot, state=ProcessState.RUNNING, pid=proc.pid)
                    self._notify(run, run.snapshot)
                    monitor = threading.Thread(
                        target=self._monitor,
                        args=(run, handle, header_bytes, selector),
                        name=f"process-output-{proc.pid}",
                        daemon=True,
                    )
                    monitor.start()
                except Exception as error:
                    if selector is not None:
                        selector.close()
                    if proc is not None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        if proc.stdout:
                            proc.stdout.close()
                    if handle:
                        try:
                            handle.close()
                        except OSError:
                            logger.exception("Failed closing process log after dispatch failure")
                    run.snapshot = replace(
                        run.snapshot, state=ProcessState.FAILED, error=str(error)
                    )
                    run.done.set()
                    self._notify(run, run.snapshot, terminal=True)
                    raise
                return proc
        except Exception:
            if run is not None and run.observer is None and callback:
                # Observer setup failed before it could deliver the terminal state.
                # This boundary is outside the tracking lock.
                try:
                    callback(run.snapshot)
                except Exception:
                    logger.exception("Process failure callback failed for %s", process_key)
            raise

    def _monitor(
        self,
        run: _Execution,
        handle: BinaryIO,
        header: bytes,
        selector: selectors.BaseSelector,
    ) -> None:
        proc = run.process
        assert proc is not None and proc.stdout is not None
        tail = bytearray()
        error: str | None = None
        log_error: str | None = None
        detached_output = False
        post_exit_bytes = 0
        try:
            while True:
                ready = selector.select(timeout=0.1)
                if not ready:
                    if proc.poll() is not None:
                        detached_output = True
                        break
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                if proc.poll() is not None:
                    post_exit_bytes += len(chunk)
                if log_error is not None:
                    if post_exit_bytes >= self.max_log_bytes:
                        detached_output = True
                        break
                    continue
                tail.extend(chunk)
                limit = self.max_log_bytes - len(header)
                del tail[: max(0, len(tail) - limit)]
                try:
                    _write_log_snapshot_atomic(run.snapshot.log_path, header, tail)
                except OSError as capture_error:
                    log_error = str(capture_error)
                    logger.warning(
                        "Process log capture failed for %s: %s",
                        run.snapshot.process_key,
                        log_error,
                    )
                if post_exit_bytes >= self.max_log_bytes:
                    detached_output = True
                    break
        except OSError as read_error:
            log_error = str(read_error)
            logger.warning(
                "Process output read failed for %s: %s", run.snapshot.process_key, log_error
            )
        finally:
            selector.close()
            returncode = proc.wait()
            try:
                if log_error is None:
                    tail.extend(f"\nProcess exit code: {returncode}\n".encode())
                    limit = self.max_log_bytes - len(header)
                    del tail[: max(0, len(tail) - limit)]
                    _write_log_snapshot_atomic(run.snapshot.log_path, header, tail)
                handle.close()
            except OSError as close_error:
                log_error = str(close_error)
                logger.warning(
                    "Process log completion failed for %s: %s",
                    run.snapshot.process_key,
                    log_error,
                )
                try:
                    handle.close()
                except OSError:
                    logger.exception("Failed closing process log")
            drain_in_monitor = False
            if detached_output:
                drainer = threading.Thread(
                    target=ProcessExecutionService._drain_detached_output,
                    args=(proc.stdout,),
                    daemon=True,
                    name=f"process-drain-{proc.pid}",
                )
                try:
                    drainer.start()
                except RuntimeError as drain_error:
                    # Preserve the pipe even when no more threads can be created.
                    # This exceptional fallback retains the monitor until EOF.
                    error = str(drain_error)
                    drain_in_monitor = True
                    logger.warning(
                        "Cannot detach output drain for %s: %s", run.snapshot.process_key, error
                    )
            with self._lock:
                run.snapshot = replace(
                    run.snapshot,
                    state=ProcessState.FAILED if (returncode or error) else ProcessState.EXITED,
                    returncode=returncode,
                    error=error,
                    log_error=log_error,
                )
                run.done.set()
                self._notify(run, run.snapshot, terminal=True)
            if drain_in_monitor:
                self._drain_detached_output(proc.stdout)
            elif not detached_output:
                proc.stdout.close()

    @staticmethod
    def _drain_detached_output(stream: IO[bytes]) -> None:
        try:
            while stream.read(65536):
                pass
        except OSError:
            logger.exception("Detached process output drain failed")
        finally:
            stream.close()

    def snapshot(self, process_key: str) -> ProcessSnapshot | None:
        with self._lock:
            run = self._runs.get(process_key)
            return run.snapshot if run else None

    def wait(self, process_key: str, timeout: float | None = None) -> ProcessSnapshot:
        with self._lock:
            run = self._runs[process_key]
        started = time.monotonic()
        if not run.done.wait(timeout):
            raise TimeoutError("Process has not completed output capture")
        if run.observer is not None and threading.current_thread() is not run.observer:
            remaining = None if timeout is None else max(0, timeout - (time.monotonic() - started))
            if not run.observer_done.wait(remaining):
                raise TimeoutError("Process state callbacks have not completed")
        return run.snapshot

    def is_running(self, process_key: str) -> bool:
        with self._lock:
            run = self._runs.get(process_key)
            return bool(run and not run.done.is_set())

    def get_running_process(self, process_key: str) -> subprocess.Popen[bytes] | None:
        with self._lock:
            run = self._runs.get(process_key)
            return run.process if run and not run.done.is_set() else None

    def terminate(self, process_key: str) -> bool:
        """Signal the owned wrapper only; retain it until reaping/capture finish."""
        with self._lock:
            run = self._runs.get(process_key)
            if not run or not run.process or run.process.poll() is not None:
                return False
            run.process.terminate()
            return True

    def close(self, *, terminate: bool = False) -> None:
        """Reject new launches; optionally terminate owned wrappers, never wineserver.

        Existing daemon monitors continue reaping. No automatic kill escalation:
        Windows descendants and inherited output pipes can outlive their wrapper.
        """
        with self._lock:
            self._closed = True
            keys = list(self._runs)
        if terminate:
            for key in keys:
                self.terminate(key)
