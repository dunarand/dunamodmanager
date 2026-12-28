"""Unix domain socket NDJSON server and client for download progress streaming."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import selectors
import socket
import stat
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.services.download_progress_service import (
    DOWNLOAD_STREAM_SCHEMA_VERSION,
    DownloadProgressService,
    DownloadProgressSubscription,
    DownloadQueueSummary,
)

logger = logging.getLogger(__name__)

_MAX_UNIX_SOCKET_PATH_BYTES = 104
_MAX_CLIENTS = 64
_MAX_CLIENT_BUFFER_BYTES = 256 * 1024
_MAX_SINGLE_FRAME_BYTES = 4 * 1024 * 1024
_DEFAULT_CLIENT_WRITE_TIMEOUT = 10.0
_SELECT_POLL_INTERVAL = 0.5
_SOCKET_FILENAME = "downloads.sock"


def resolve_download_socket_path() -> Path:
    """Resolve the per-user Unix domain socket path for download progress streaming."""
    override = os.getenv("DMM_DOWNLOAD_SOCKET", "").strip()
    if override:
        candidate = Path(override)
        if candidate.is_absolute():
            return candidate

    xdg_runtime = os.getenv("XDG_RUNTIME_DIR", "").strip()
    if xdg_runtime:
        runtime_root = Path(xdg_runtime)
        if runtime_root.is_absolute() and runtime_root.is_dir():
            return runtime_root / APP_NAME / _SOCKET_FILENAME

    return Path(tempfile.gettempdir()) / f"{APP_NAME}-{os.getuid()}" / _SOCKET_FILENAME


def _ensure_private_directory(directory: Path) -> None:
    """Create or verify a user-owned runtime directory, securing app-owned directories to 0700."""
    if directory.is_symlink():
        raise OSError(f"Refusing to use symlinked runtime directory: {directory}")
    existed = directory.exists()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise OSError(f"Runtime path is not a directory: {directory}")
    if info.st_uid != os.getuid():
        raise OSError(f"Runtime directory is not owned by current user: {directory}")
    if not existed or directory.name == APP_NAME or directory.name.startswith(f"{APP_NAME}-"):
        os.chmod(directory, 0o700)


@dataclass
class _ClientState:
    conn: socket.socket
    subscription: DownloadProgressSubscription
    pending: bytearray = field(default_factory=bytearray)
    pending_since: float | None = None
    closing_after_flush: bool = False


class DownloadProgressSocketServer:
    """Single-threaded non-blocking AF_UNIX NDJSON server for DownloadProgressService."""

    def __init__(
        self,
        service: DownloadProgressService,
        *,
        socket_path: Path | None = None,
        max_clients: int = _MAX_CLIENTS,
        client_write_timeout: float = _DEFAULT_CLIENT_WRITE_TIMEOUT,
    ) -> None:
        self._service = service
        self.socket_path = (
            socket_path if socket_path is not None else resolve_download_socket_path()
        )
        self._max_clients = max(1, int(max_clients))
        self._client_write_timeout = max(0.5, float(client_write_timeout))

        self._lock = threading.Lock()
        self._wake_lock = threading.Lock()
        self._started = False
        self._stopped = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._selector: selectors.BaseSelector | None = None
        self._server_sock: socket.socket | None = None
        self._lock_fd: int | None = None
        self._wake_r: int | None = None
        self._wake_w: int | None = None
        self._clients: dict[int, _ClientState] = {}

    @property
    def running(self) -> bool:
        with self._lock:
            return self._started and not self._stopped

    def start(self) -> bool:
        """Bind the Unix domain socket and start serving subscribers.

        Returns True when listening, or False if another active instance already holds
        the socket lock.
        """
        with self._lock:
            if self._started:
                return not self._stopped
            if self._stopped:
                raise RuntimeError("Cannot restart a stopped DownloadProgressSocketServer")

        encoded_path = os.fsencode(self.socket_path)
        if len(encoded_path) > _MAX_UNIX_SOCKET_PATH_BYTES:
            raise OSError(f"Unix socket path exceeds platform limit: {self.socket_path}")

        _ensure_private_directory(self.socket_path.parent)

        lock_path = self.socket_path.with_name(f"{self.socket_path.name}.lock")
        lock_fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        server_sock: socket.socket | None = None
        selector: selectors.BaseSelector | None = None
        wake_r: int | None = None
        wake_w: int | None = None
        bound_socket = False
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(lock_fd)
                logger.info(
                    "Download progress socket %s is already owned by another instance",
                    self.socket_path,
                )
                return False

            if self.socket_path.exists() or self.socket_path.is_symlink():
                st = self.socket_path.lstat()
                if not stat.S_ISSOCK(st.st_mode):
                    raise OSError(f"Refusing to remove non-socket file at {self.socket_path}")
                self.socket_path.unlink()

            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server_sock.setblocking(False)
            server_sock.bind(str(self.socket_path))
            bound_socket = True
            os.chmod(self.socket_path, 0o600)
            server_sock.listen(16)

            wake_r, wake_w = os.pipe()
            os.set_blocking(wake_r, False)
            os.set_blocking(wake_w, False)

            selector = selectors.DefaultSelector()
            selector.register(server_sock, selectors.EVENT_READ, data="accept")
            selector.register(wake_r, selectors.EVENT_READ, data="wake")

            thread = threading.Thread(
                target=self._serve_loop,
                name="dmm-download-progress-socket",
                daemon=True,
            )
            with self._lock:
                self._lock_fd = lock_fd
                self._server_sock = server_sock
                with self._wake_lock:
                    self._wake_r = wake_r
                    self._wake_w = wake_w
                self._selector = selector
                self._thread = thread
                self._started = True
            try:
                thread.start()
            except Exception:
                with self._lock:
                    self._started = False
                    self._thread = None
                    self._lock_fd = None
                    self._server_sock = None
                    self._selector = None
                    with self._wake_lock:
                        self._wake_r = None
                        self._wake_w = None
                raise
        except Exception:
            if selector is not None:
                try:
                    selector.close()
                except OSError as err:
                    logger.debug("Cleanup selector close failed: %s", err)
            if server_sock is not None:
                try:
                    server_sock.close()
                except OSError as err:
                    logger.debug("Cleanup server socket close failed: %s", err)
            if bound_socket:
                try:
                    self.socket_path.unlink(missing_ok=True)
                except OSError as err:
                    logger.debug("Cleanup socket unlink failed: %s", err)
            for fd in (wake_r, wake_w, lock_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError as err:
                        logger.debug("Cleanup fd close failed: %s", err)
            raise
        return True

    def _wake(self) -> None:
        with self._wake_lock:
            wake_w = self._wake_w
            if wake_w is None:
                return
            try:
                os.write(wake_w, b"\x01")
            except (BlockingIOError, OSError) as err:
                logger.debug("Download progress wakeup write skipped: %s", err)

    def _drain_wakeup(self) -> None:
        with self._wake_lock:
            wake_r = self._wake_r
            if wake_r is None:
                return
            while True:
                try:
                    chunk = os.read(wake_r, 4096)
                    if not chunk:
                        return
                except BlockingIOError, OSError:
                    return

    def _serve_loop(self) -> None:
        selector = self._selector
        if selector is None:
            return
        try:
            while not self._stop_event.is_set():
                events = selector.select(timeout=_SELECT_POLL_INTERVAL)
                for key, mask in events:
                    if key.data == "accept":
                        self._accept_clients()
                    elif key.data == "wake":
                        self._drain_wakeup()
                        self._pump_all_clients()
                    elif isinstance(key.data, _ClientState):
                        self._handle_client_io(key.data, mask)
                self._pump_all_clients()
                self._evict_stalled_clients()
            # Perform one final non-blocking pump so queued shutdown frames reach clients.
            self._pump_all_clients()
        except Exception:
            logger.exception("Download progress socket server loop failed")
        finally:
            self._cleanup_runtime()

    def _accept_clients(self) -> None:
        server_sock = self._server_sock
        selector = self._selector
        if server_sock is None or selector is None:
            return
        while True:
            try:
                conn, _ = server_sock.accept()
            except BlockingIOError:
                return
            except OSError:
                return

            if len(self._clients) >= self._max_clients:
                try:
                    conn.close()
                except OSError as err:
                    logger.debug("Error closing excess download progress client: %s", err)
                continue

            conn.setblocking(False)
            subscription = self._service.subscribe(on_wakeup=self._wake)
            client = _ClientState(conn=conn, subscription=subscription)
            try:
                fd = conn.fileno()
                selector.register(conn, selectors.EVENT_READ, data=client)
            except (ValueError, OSError) as err:
                logger.debug("Failed registering accepted download progress client: %s", err)
                subscription.close()
                try:
                    conn.close()
                except OSError as close_err:
                    logger.debug("Error closing rejected client socket: %s", close_err)
                continue

            self._clients[fd] = client
            if self._drain_subscription(client):
                self._flush_client(client)

    def _drain_subscription(self, client: _ClientState) -> bool:
        """Move queued NDJSON frames into the client's send buffer.

        Returns False if the client exceeded its buffer cap and was disconnected.
        """
        while True:
            event = client.subscription.pop_nowait()
            if event is None:
                break
            encoded = event.to_json_line().encode("utf-8")
            if len(encoded) > _MAX_SINGLE_FRAME_BYTES:
                logger.warning("Disconnecting download progress client (single frame too large)")
                self._disconnect_client(client)
                return False
            if client.pending and len(client.pending) + len(encoded) > _MAX_CLIENT_BUFFER_BYTES:
                logger.debug("Disconnecting slow download progress client (buffer full)")
                self._disconnect_client(client)
                return False
            was_empty = not client.pending
            client.pending.extend(encoded)
            if was_empty and client.pending:
                client.pending_since = time.monotonic()
            if event.event == "shutdown":
                client.closing_after_flush = True
                break
        if client.subscription.closed and not client.pending:
            client.closing_after_flush = True
        return True

    def _update_client_events(self, client: _ClientState) -> None:
        selector = self._selector
        if selector is None:
            return
        try:
            fd = client.conn.fileno()
        except OSError:
            return
        if fd not in self._clients:
            return
        desired = selectors.EVENT_READ | (selectors.EVENT_WRITE if client.pending else 0)
        try:
            key = selector.get_key(client.conn)
            if key.events != desired:
                selector.modify(client.conn, desired, data=client)
        except (KeyError, ValueError, OSError) as err:
            logger.debug("Skipping selector update for closing client: %s", err)

    def _flush_client(self, client: _ClientState) -> None:
        while client.pending:
            try:
                sent = client.conn.send(client.pending)
            except BlockingIOError:
                if client.pending_since is None:
                    client.pending_since = time.monotonic()
                self._update_client_events(client)
                return
            except OSError:
                self._disconnect_client(client)
                return
            if sent <= 0:
                self._disconnect_client(client)
                return
            del client.pending[:sent]
            client.pending_since = time.monotonic() if client.pending else None

        if client.closing_after_flush:
            self._disconnect_client(client)
            return
        self._update_client_events(client)

    def _pump_all_clients(self) -> None:
        for client in list(self._clients.values()):
            try:
                fd = client.conn.fileno()
            except OSError:
                continue
            if fd not in self._clients:
                continue
            if self._drain_subscription(client):
                self._flush_client(client)

    def _handle_client_io(self, client: _ClientState, mask: int) -> None:
        if mask & selectors.EVENT_READ:
            try:
                data = client.conn.recv(256)
            except BlockingIOError:
                data = None
            except OSError:
                data = b""
            if data == b"":
                self._disconnect_client(client)
                return
        if mask & selectors.EVENT_WRITE:
            self._flush_client(client)
            try:
                fd = client.conn.fileno()
            except OSError:
                return
            if fd in self._clients and not client.pending:
                if self._drain_subscription(client):
                    self._flush_client(client)

    def _evict_stalled_clients(self) -> None:
        now = time.monotonic()
        for client in list(self._clients.values()):
            if (
                client.pending
                and client.pending_since is not None
                and (now - client.pending_since) >= self._client_write_timeout
            ):
                logger.debug("Disconnecting stalled download progress client")
                self._disconnect_client(client)

    def _disconnect_client(self, client: _ClientState) -> None:
        selector = self._selector
        try:
            fd = client.conn.fileno()
        except OSError:
            fd = -1
        self._clients.pop(fd, None)
        if selector is not None:
            try:
                selector.unregister(client.conn)
            except (KeyError, ValueError, OSError) as err:
                logger.debug("Client already unregistered from selector: %s", err)
        try:
            client.subscription.close()
        except Exception:
            logger.debug("Error closing client subscription", exc_info=True)
        try:
            client.conn.close()
        except OSError as err:
            logger.debug("Error closing client socket: %s", err)

    def _cleanup_runtime(self) -> None:
        for client in list(self._clients.values()):
            self._disconnect_client(client)
        self._clients.clear()

        selector = self._selector
        self._selector = None
        if selector is not None:
            try:
                selector.close()
            except OSError as err:
                logger.debug("Error closing download progress selector: %s", err)

        server_sock = self._server_sock
        self._server_sock = None
        if server_sock is not None:
            try:
                server_sock.close()
            except OSError as err:
                logger.debug("Error closing download progress server socket: %s", err)

        if self._lock_fd is not None:
            try:
                if self.socket_path.exists() or self.socket_path.is_symlink():
                    st = self.socket_path.lstat()
                    if stat.S_ISSOCK(st.st_mode):
                        self.socket_path.unlink(missing_ok=True)
            except OSError as err:
                logger.debug("Error unlinking download progress socket: %s", err)
            try:
                os.close(self._lock_fd)
            except OSError as err:
                logger.debug("Error closing download progress lock fd: %s", err)
            self._lock_fd = None

        with self._wake_lock:
            for attr in ("_wake_r", "_wake_w"):
                fd = getattr(self, attr)
                setattr(self, attr, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError as err:
                        logger.debug("Error closing download progress wakeup fd: %s", err)

        with self._lock:
            self._stopped = True

    def stop(self, timeout: float = 2.0) -> bool:
        """Stop the socket server, disconnect clients, and remove the socket file."""
        with self._lock:
            thread = self._thread
            if not self._started:
                self._stopped = True
                return True
        self._stop_event.set()
        self._wake()
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=timeout)
            return not thread.is_alive()
        return True


def offline_snapshot_payload(*, event: str = "snapshot") -> dict[str, Any]:
    """Build a valid offline/disconnected payload when no DMM instance is active."""
    from datetime import datetime, timezone

    return {
        "schema_version": DOWNLOAD_STREAM_SCHEMA_VERSION,
        "seq": 0,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "running": False,
        "summary": DownloadQueueSummary().to_dict(),
        "jobs": [],
    }


def iter_socket_events(
    socket_path: Path | None = None,
    *,
    connect_timeout: float = 2.0,
    read_timeout: float | None = None,
) -> Iterator[dict[str, Any]]:
    """Connect to the Unix socket and yield parsed NDJSON progress frames."""
    path = socket_path if socket_path is not None else resolve_download_socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(connect_timeout)
    try:
        sock.connect(str(path))
        sock.settimeout(read_timeout)
        with sock.makefile("r", encoding="utf-8", errors="replace") as reader:
            for line in reader:
                stripped = line.strip()
                if not stripped:
                    continue
                payload = json.loads(stripped)
                if isinstance(payload, dict):
                    yield payload
    finally:
        try:
            sock.close()
        except OSError as err:
            logger.debug("Error closing download progress client socket: %s", err)


def fetch_socket_snapshot(
    socket_path: Path | None = None,
    *,
    timeout: float = 2.0,
) -> dict[str, Any] | None:
    """Read the initial snapshot frame from a running instance, or None if unavailable."""
    try:
        for frame in iter_socket_events(
            socket_path=socket_path,
            connect_timeout=timeout,
            read_timeout=timeout,
        ):
            return frame
    except FileNotFoundError, ConnectionRefusedError, TimeoutError, OSError, json.JSONDecodeError:
        return None
    return None
