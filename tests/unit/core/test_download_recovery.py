"""Download recovery and the archive promotion boundary."""

import errno
import json
import os
import sqlite3
from email.utils import formatdate
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.downloader import DownloadManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference


def response(status=200, body=b"new", headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = body
    result._content_consumed = True
    result.headers.update(headers or {})
    return result


@pytest.fixture
def downloads(monkeypatch, tmp_path):
    directory = tmp_path / "downloads"
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: directory)
    manager = DownloadManager(max_concurrent=0, max_retries=0)
    db = DatabaseManager(config.db_path)
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    try:
        yield manager, db, identity.mod_uid, directory
    finally:
        manager.stop()
        db.close()


def queue(downloads, **callbacks):
    manager, _, mod_uid, _ = downloads
    return manager.queue_download(
        "test_game", mod_uid, "1", "https://example.invalid/archive.bin", **callbacks
    )


def save_completed(db, job):
    assert job.file_path is not None
    db.save_downloaded_archive(
        job.game_domain, job.mod_uid, job.file_id, job.file_path.name, job.downloaded_bytes, ""
    )


@pytest.mark.parametrize("action", ["retry_error", "resume_error", "resume_paused"])
def test_interrupted_download_runs_original_callbacks_when_requeued(downloads, monkeypatch, action):
    manager, db, _, _ = downloads
    progress, errors = [], []
    complete = Mock(side_effect=lambda job: save_completed(db, job))
    job = queue(
        downloads,
        on_progress=lambda job: progress.append(job.status),
        on_complete=complete,
        on_error=lambda job: errors.append(job.status),
    )
    ok = response()
    job.status = "Downloading"
    if action == "resume_paused":

        def pause_during_stream(**_kwargs):
            yield b"partial"
            manager.pause_job(job.mod_uid, job.file_id)
            yield b"ignored"

        first = response()
        first.iter_content = pause_during_stream
    else:
        first = requests.ConnectionError("offline")

    send = Mock(side_effect=[first, ok])
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)
    manager._download_worker(job)
    if action == "resume_paused":
        assert "Paused" in progress
        assert not errors
    else:
        assert errors == ["Error"]
        assert "Error" in progress

    if action == "retry_error":
        manager.retry_job(job)
    else:
        manager.resume_job(job.mod_uid, job.file_id)
    assert job.status == "Queued"
    manager._download_worker(job)

    assert progress[-1] == job.status == "Completed"
    complete.assert_called_once_with(job)
    assert db.get_download_history()[0]["file_name"] == "archive.bin"
    assert db.get_download_history()[0]["status"] == "Completed"
    assert job.on_complete is job.on_progress is job.on_error is None


def test_completion_callback_failure_keeps_promoted_file_and_history(
    downloads, monkeypatch, caplog
):
    manager, db, _, directory = downloads

    def register_then_fail(job):
        save_completed(db, job)
        raise sqlite3.OperationalError("post-download database action failed")

    on_error = Mock()
    job = queue(downloads, on_complete=register_then_fail, on_error=on_error)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", Mock(return_value=response())
    )
    manager._download_worker(job)

    assert job.status == "Completed"
    assert (directory / "archive.bin").read_bytes() == b"new"
    history = db.get_download_history()
    assert [(row["file_name"], row["status"]) for row in history] == [("archive.bin", "Completed")]
    assert "post-download database action failed" in caplog.text
    on_error.assert_not_called()


@pytest.mark.parametrize("status", [206, 416])
def test_invalid_range_discards_partial_and_restarts_from_zero(downloads, monkeypatch, status):
    manager, _, _, directory = downloads
    manager.max_retries = 1
    job = queue(downloads)
    directory.mkdir()
    part = directory / "archive.bin.part"
    sidecar = directory / "archive.bin.part.json"
    part.write_bytes(b"old")
    sidecar.write_text(json.dumps({"url": job.url, "etag": '"old"', "total": 6}))
    attempts = []

    def send(_url, *, headers, **_kwargs):
        attempts.append(headers)
        if len(attempts) == 1:
            assert headers["Range"] == "bytes=3-"
            return response(status, headers={"ETag": '"new"', "Content-Range": "bytes 3-5/6"})
        assert "Range" not in headers
        assert not part.exists()
        assert not sidecar.exists()
        return response()

    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)
    manager._download_worker(job)
    assert len(attempts) == 2
    assert job.status == "Completed"
    assert (directory / "archive.bin").read_bytes() == b"new"


@pytest.mark.parametrize("cancel_while_streaming", [False, True])
def test_cancellation_removes_partial_and_metadata(downloads, monkeypatch, cancel_while_streaming):
    manager, db, _, directory = downloads
    job = queue(downloads)
    job.status = "Downloading"

    def stream(**_kwargs):
        yield b"partial"
        if cancel_while_streaming:
            manager.cancel_job(job.mod_uid, job.file_id)
            yield b"ignored"
        else:
            manager.pause_job(job.mod_uid, job.file_id)

    result = response()
    result.iter_content = stream
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", Mock(return_value=result))
    manager._download_worker(job)
    if not cancel_while_streaming:
        assert (directory / "archive.bin.part").is_file()
        assert (directory / "archive.bin.part.json").is_file()
        manager.cancel_job(job.mod_uid, job.file_id)
    assert not (directory / "archive.bin.part").exists()
    assert not (directory / "archive.bin.part.json").exists()
    assert job.status == db.get_download_history()[0]["status"] == "Cancelled"


@pytest.mark.parametrize(
    ("status", "header", "seconds"),
    [(429, "100000", 100000.0), (503, formatdate(1_700_000_006, usegmt=True), 6.0)],
)
def test_download_retry_preserves_server_minimum_delay(
    downloads, monkeypatch, status, header, seconds
):
    manager, _, _, _ = downloads
    manager.max_retries = 1
    monkeypatch.setattr("dunamodmanager.core.downloader.time.time", lambda: 1_700_000_000)
    wait = Mock()
    monkeypatch.setattr(manager, "_sleep_with_cancel_check", wait)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get",
        Mock(side_effect=[response(status, headers={"Retry-After": header}), response()]),
    )
    job = queue(downloads)
    manager._download_worker(job)
    wait.assert_called_once_with(seconds, job)
    assert job.status == "Completed"


def test_download_does_not_promote_if_partial_fsync_fails(downloads, monkeypatch):
    manager, _, _, directory = downloads
    real_fsync = os.fsync
    directory.mkdir()
    target = directory / "archive.bin"
    target.write_bytes(b"previous")
    part = directory / "archive.bin.part"

    def fsync(fd):
        if part.exists() and os.fstat(fd).st_ino == part.stat().st_ino:
            assert part.read_bytes() == b"new"
            raise OSError(errno.ENOSPC, "disk full")
        real_fsync(fd)

    monkeypatch.setattr("dunamodmanager.core.downloader.os.fsync", fsync)
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", Mock(return_value=response())
    )
    complete = Mock()
    job = queue(downloads, on_complete=complete)
    manager._download_worker(job)
    assert job.status == "Error"
    assert target.read_bytes() == b"previous"
    complete.assert_not_called()


def test_retry_job_reattaches_detached_history_job_and_populates_end_time(downloads, monkeypatch):
    manager, _, mod_uid, _ = downloads
    observed_end_times: list[float] = []
    monkeypatch.setattr(
        "dunamodmanager.core.downloader.requests.get", Mock(return_value=response())
    )
    from dunamodmanager.core.downloader import DownloadJob

    detached = DownloadJob(
        game_domain="test_game",
        mod_uid=mod_uid,
        file_id="77",
        url="https://example.invalid/detached.bin",
        expected_filename="detached.bin",
        status="Error",
        on_complete=lambda j: observed_end_times.append(j.end_time),
    )
    assert detached not in manager.get_jobs()
    manager.retry_job(detached)
    assert detached in manager.get_jobs()
    assert detached.status == "Queued"

    manager._download_worker(detached)
    assert detached.status == "Completed"
    assert observed_end_times and observed_end_times[0] > 0.0


def test_long_server_download_wait_can_be_cancelled_without_retry(downloads, monkeypatch):
    manager, _, _, _ = downloads
    manager.max_retries = 1
    send = Mock(return_value=response(429, headers={"Retry-After": "100000"}))
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", send)
    complete = Mock()
    job = queue(downloads, on_complete=complete)

    def cancel_while_waiting(*, timeout):
        assert timeout == 100000.0
        job.cancelled = True
        job.cancel_event.set()
        return True

    monkeypatch.setattr(job.cancel_event, "wait", cancel_while_waiting)
    manager._download_worker(job)
    send.assert_called_once()
    assert job.status == "Cancelled"
    complete.assert_not_called()
