"""CLI tests for `dmm download status` and `dmm download watch`."""

from __future__ import annotations

import json
import tempfile
import threading
from pathlib import Path

import pytest

from dunamodmanager.cli import run
from dunamodmanager.cli.commands.download import handle_watch
from dunamodmanager.cli.parser import build_parser, parse
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.services.download_progress_server import DownloadProgressSocketServer
from dunamodmanager.core.services.download_progress_service import (
    DownloadJobSnapshot,
    DownloadProgressService,
)


@pytest.fixture
def short_socket_path(monkeypatch: pytest.MonkeyPatch) -> Path:
    with tempfile.TemporaryDirectory(prefix="dmm-cli-dl-") as tmp_dir:
        path = Path(tmp_dir) / "downloads.sock"
        monkeypatch.setenv("DMM_DOWNLOAD_SOCKET", str(path))
        yield path


def _snap(
    *,
    request_id: str,
    game_domain: str,
    status: DownloadStatus = DownloadStatus.DOWNLOADING,
    downloaded: int = 500,
    total: int = 1000,
    speed: float = 100.0,
) -> DownloadJobSnapshot:
    return DownloadJobSnapshot(
        request_id=request_id,
        game_domain=game_domain,
        mod_uid=f"mod-{request_id}",
        file_id="1",
        source="nexus",
        title=f"Mod {request_id}",
        filename=f"{request_id}.zip",
        status=str(status),
        downloaded_bytes=downloaded,
        total_bytes=total,
        progress=downloaded / total if total > 0 else None,
        speed_bytes_per_sec=speed if status == DownloadStatus.DOWNLOADING else 0.0,
        elapsed_seconds=5.0,
        eta_seconds=(total - downloaded) / speed
        if status == DownloadStatus.DOWNLOADING and speed > 0
        else None,
    )


def test_download_status_offline_returns_valid_json(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not short_socket_path.exists()
    code = run(["download", "status", "--json"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["success"] is True
    assert payload["command"] == "download status"
    assert payload["data"]["running"] is False
    assert payload["data"]["jobs"] == []
    assert payload["data"]["summary"]["active_count"] == 0


def test_download_status_live_game_agnostic_and_filtered(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = DownloadProgressService()
    service.publish_job_updated(_snap(request_id="r1", game_domain="test_game", downloaded=250))
    service.publish_job_updated(_snap(request_id="r2", game_domain="other_game", downloaded=750))
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    assert server.start() is True
    try:
        # Game-agnostic status returns both games and aggregate summary.
        assert run(["download", "status", "--json"]) == 0
        all_payload = json.loads(capsys.readouterr().out)
        assert all_payload["data"]["running"] is True
        assert len(all_payload["data"]["jobs"]) == 2
        assert all_payload["data"]["summary"]["active_count"] == 2
        assert all_payload["data"]["summary"]["progress"] == 0.5

        # Filtered status returns only test_game and recomputes summary.
        assert run(["download", "status", "--game", "test_game", "--json"]) == 0
        filtered = json.loads(capsys.readouterr().out)
        assert [j["request_id"] for j in filtered["data"]["jobs"]] == ["r1"]
        assert filtered["data"]["summary"]["active_count"] == 1
        assert filtered["data"]["summary"]["progress"] == 0.25
    finally:
        service.close()
        assert server.stop() is True


def test_download_watch_streams_ndjson_until_idle(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = DownloadProgressService()
    service.publish_job_updated(_snap(request_id="r1", game_domain="test_game", downloaded=500))
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    assert server.start() is True

    stop_event = threading.Event()

    def _finish_soon() -> None:
        # Wait until the CLI client subscribes before emitting completion.
        while service.subscriber_count == 0 and not stop_event.is_set():
            stop_event.wait(0.01)
        if stop_event.is_set():
            return
        service.publish_job_updated(
            _snap(
                request_id="r1",
                game_domain="test_game",
                status=DownloadStatus.COMPLETED,
                downloaded=1000,
                total=1000,
                speed=0.0,
            )
        )

    worker = threading.Thread(target=_finish_soon, daemon=True)
    worker.start()
    try:
        code = run(["download", "watch", "--json", "--until-idle"])
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert len(lines) >= 2
        assert lines[0]["event"] == "snapshot"
        assert lines[0]["summary"]["active_count"] == 1
        assert lines[-1]["event"] == "job_updated"
        assert lines[-1]["job"]["status"] == DownloadStatus.COMPLETED
        assert lines[-1]["summary"]["active_count"] == 0
    finally:
        stop_event.set()
        worker.join(timeout=2.0)
        service.close()
        assert server.stop() is True


def test_download_watch_reconnect_recovers_when_server_starts(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = DownloadProgressService()
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    parser = build_parser()
    args = parse(parser, ["download", "watch", "--json", "--reconnect"])

    def _start_on_first_sleep(_interval: float) -> None:
        if not server.running:
            assert server.start() is True
            # Close shortly after connecting so handle_watch exits on shutdown if we flip flag,
            # or raise KeyboardInterrupt on second sleep.
            return
        raise KeyboardInterrupt

    stop_event = threading.Event()

    def _stop_once_subscribed() -> None:
        while (not server.running or service.subscriber_count == 0) and not stop_event.is_set():
            stop_event.wait(0.01)
        if stop_event.is_set():
            return
        service.close()

    stopper = threading.Thread(target=_stop_once_subscribed, daemon=True)
    stopper.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            handle_watch(
                args,
                socket_path=short_socket_path,
                sleep_fn=_start_on_first_sleep,
                reconnect_interval=0.0,
            )
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
        events = [frame["event"] for frame in lines]
        assert events[0] == "disconnected"
        assert "snapshot" in events
        assert "shutdown" in events
        # Shutdown in --reconnect mode must not emit an immediate duplicate disconnected frame.
        shutdown_idx = events.index("shutdown")
        assert events[shutdown_idx:] == ["shutdown"]
    finally:
        stop_event.set()
        stopper.join(timeout=2.0)
        service.close()
        assert server.stop() is True


def test_download_watch_reconnect_until_idle_waits_past_offline_and_shutdown(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = DownloadProgressService()
    service.publish_job_updated(_snap(request_id="r1", game_domain="test_game", downloaded=500))
    server = DownloadProgressSocketServer(service, socket_path=short_socket_path)
    parser = build_parser()
    args = parse(parser, ["download", "watch", "--json", "--reconnect", "--until-idle"])
    sleeps = 0

    def _on_sleep(_interval: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 1 and not server.running:
            assert server.start() is True

    stop_event = threading.Event()

    def _complete_once_connected() -> None:
        while (not server.running or service.subscriber_count == 0) and not stop_event.is_set():
            stop_event.wait(0.01)
        if stop_event.is_set():
            return
        service.publish_job_updated(
            _snap(
                request_id="r1",
                game_domain="test_game",
                status=DownloadStatus.COMPLETED,
                downloaded=1000,
                total=1000,
                speed=0.0,
            )
        )

    worker = threading.Thread(target=_complete_once_connected, daemon=True)
    worker.start()
    try:
        code = handle_watch(
            args,
            socket_path=short_socket_path,
            sleep_fn=_on_sleep,
            reconnect_interval=0.0,
        )
        assert code == 0
        lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
        assert lines[0]["event"] == "disconnected"
        assert lines[1]["event"] == "snapshot"
        assert lines[-1]["event"] == "job_updated"
        assert lines[-1]["summary"]["active_count"] == 0
    finally:
        stop_event.set()
        worker.join(timeout=2.0)
        service.close()
        assert server.stop() is True


def test_download_invalid_game_argument_returns_usage_error(
    short_socket_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(["download", "status", "--game", "   ", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["success"] is False
    assert payload["error"]["code"] == "invalid_arguments"
