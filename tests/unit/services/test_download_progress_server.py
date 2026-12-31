"""Unix domain socket server tests for download progress streaming."""

from __future__ import annotations

import os
import socket
import stat
import tempfile
from pathlib import Path

import pytest

from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.services.download_progress_server import (
    DownloadProgressSocketServer,
    fetch_socket_snapshot,
    iter_socket_events,
)
from dunamodmanager.core.services.download_progress_service import (
    DownloadJobSnapshot,
    DownloadProgressService,
)


@pytest.fixture
def short_socket_path() -> Path:
    # Keep Unix socket paths well below the Linux 108-byte sun_path limit.
    with tempfile.TemporaryDirectory(prefix="dmm-sock-") as tmp_dir:
        yield Path(tmp_dir) / "downloads.sock"


def _snap(
    request_id: str = "req-1",
    game_domain: str = "test_game",
    status: DownloadStatus = DownloadStatus.DOWNLOADING,
    downloaded: int = 250,
    total: int = 1000,
) -> DownloadJobSnapshot:
    return DownloadJobSnapshot(
        request_id=request_id,
        game_domain=game_domain,
        mod_uid="mod-1",
        file_id="file-1",
        source="nexus",
        title="Test Mod",
        filename="test.zip",
        status=str(status),
        downloaded_bytes=downloaded,
        total_bytes=total,
        progress=downloaded / total if total > 0 else None,
        speed_bytes_per_sec=125.0 if status == DownloadStatus.DOWNLOADING else 0.0,
        elapsed_seconds=2.0,
        eta_seconds=6.0 if status == DownloadStatus.DOWNLOADING else None,
    )


def test_socket_server_streams_snapshot_updates_and_shutdown(short_socket_path: Path) -> None:
    service = DownloadProgressService()
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    assert server.start() is True
    try:
        mode = stat.S_IMODE(short_socket_path.lstat().st_mode)
        assert mode == 0o600
        dir_mode = stat.S_IMODE(short_socket_path.parent.lstat().st_mode)
        assert dir_mode == 0o700

        stream = iter_socket_events(short_socket_path, connect_timeout=2.0, read_timeout=2.0)
        first = next(stream)
        assert first["schema_version"] == 1
        assert first["event"] == "snapshot"
        assert first["running"] is True
        assert first["jobs"] == []

        service.publish_job_updated(_snap(downloaded=500))
        second = next(stream)
        assert second["event"] == "job_updated"
        assert second["job"]["downloaded_bytes"] == 500
        assert second["summary"]["active_count"] == 1

        service.close()
        third = next(stream)
        assert third["event"] == "shutdown"
        assert third["running"] is False
    finally:
        service.close()
        assert server.stop() is True
        assert not short_socket_path.exists()


def test_socket_server_guards_live_lock_and_cleans_stale_socket(short_socket_path: Path) -> None:
    # Create an unlocked stale socket file to simulate a previous SIGKILL crash.
    stale_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale_sock.bind(str(short_socket_path))
    stale_sock.close()
    assert short_socket_path.exists()

    service1 = DownloadProgressService()
    server1 = DownloadProgressSocketServer(service1, socket_path=short_socket_path)
    assert server1.start() is True
    try:
        # A second instance must not unlink the live instance's socket.
        service2 = DownloadProgressService()
        server2 = DownloadProgressSocketServer(service2, socket_path=short_socket_path)
        assert server2.start() is False
        assert server2.stop() is True
        service2.close()

        snap = fetch_socket_snapshot(short_socket_path, timeout=2.0)
        assert snap is not None and snap["event"] == "snapshot"
    finally:
        service1.close()
        assert server1.stop() is True


def test_socket_server_refuses_non_socket_file(short_socket_path: Path) -> None:
    short_socket_path.write_text("not a socket")
    service = DownloadProgressService()
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    with pytest.raises(OSError, match="non-socket"):
        server.start()
    assert short_socket_path.read_text() == "not a socket"
    service.close()


def test_fetch_socket_snapshot_returns_none_when_offline(short_socket_path: Path) -> None:
    assert not short_socket_path.exists()
    assert fetch_socket_snapshot(short_socket_path, timeout=0.5) is None
    # Also ensure lockfile cleanup didn't leave anything behind.
    assert not os.path.exists(str(short_socket_path))


def test_socket_server_handles_truncated_json_and_oversized_initial_snapshot(
    short_socket_path: Path,
) -> None:
    # Truncated JSON from a crashed server yields None rather than JSONDecodeError.
    raw_server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    raw_server.bind(str(short_socket_path))
    raw_server.listen(1)
    raw_server.settimeout(2.0)

    def _serve_truncated() -> None:
        try:
            conn, _ = raw_server.accept()
        except OSError:
            return
        with conn:
            conn.sendall(b'{"schema_version": 1, "event": "snap')

    import threading

    t = threading.Thread(target=_serve_truncated, daemon=True)
    t.start()
    try:
        assert fetch_socket_snapshot(short_socket_path, timeout=2.0) is None
    finally:
        raw_server.close()
        t.join(timeout=2.0)
        short_socket_path.unlink(missing_ok=True)

    # Large single initial snapshot (> 256 KiB) still delivers cleanly when pending is empty.
    service = DownloadProgressService()
    for idx in range(700):
        service.publish_job_updated(_snap(request_id=f"large-{idx:04d}"))
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    assert server.start() is True
    try:
        snap = fetch_socket_snapshot(short_socket_path, timeout=3.0)
        assert snap is not None and snap["event"] == "snapshot"
        assert len(snap["jobs"]) == 700
    finally:
        service.close()
        assert server.stop() is True
