from contextlib import closing
from unittest.mock import MagicMock, patch

import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.downloader import (
    DownloadJob,
    DownloadManager,
    GameDownloadInProgressError,
)
from tests.integration.identity_helpers import arrange_mod_identity


def test_download_job_pause_resume() -> None:
    parent_1 = _fixture_uid("101")
    dm = DownloadManager(max_concurrent=0)
    try:
        job = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_1,
            file_id="202",
            url="https://example.com/mod.zip",
            title="Test Mod",
        )

        assert job.status == "Queued"
        assert job.paused is False

        dm.pause_job(parent_1, "202")
        assert job.status == "Paused"
        assert job.paused is True
        assert job.speed_bytes_per_sec == 0.0

        dm.resume_job(parent_1, "202")
        assert job.status == "Queued"
        assert job.paused is False
    finally:
        dm.stop()


def test_download_manager_batch_pause_resume() -> None:
    parent_1 = _fixture_uid("1")
    parent_2 = _fixture_uid("2")
    dm = DownloadManager(max_concurrent=0)
    try:
        j1 = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_1,
            file_id="10",
            url="https://example.com/1.zip",
        )
        j2 = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_2,
            file_id="20",
            url="https://example.com/2.zip",
        )

        j1.status = "Downloading"
        j1.speed_bytes_per_sec = 5000.0
        j2.status = "Queued"

        assert dm.get_total_speed() == 5000.0

        dm.pause_all()
        assert j1.status == "Paused"
        assert j2.status == "Paused"
        assert dm.get_total_speed() == 0.0

        dm.resume_all()
        assert j1.status == "Queued"
        assert j2.status == "Queued"
    finally:
        dm.stop()


def test_game_cleanup_reserves_only_its_idle_download_queue() -> None:
    dm = DownloadManager(max_concurrent=0)
    parent = _fixture_uid("101")
    try:
        with dm.block_game_downloads("test_game"):
            with pytest.raises(GameDownloadInProgressError):
                dm.queue_download("test_game", parent, "1", "https://example.com/mod.zip")
            dm.queue_download("other_game", parent, "1", "https://example.com/other.zip")

        dm.queue_download("test_game", parent, "1", "https://example.com/mod.zip")
        with pytest.raises(GameDownloadInProgressError), dm.block_game_downloads("test_game"):
            pytest.fail("Game cleanup started with a queued download")
    finally:
        dm.stop()


def test_download_manager_cancel_and_retry() -> None:
    parent_1 = _fixture_uid("999")
    dm = DownloadManager(max_concurrent=0)
    try:
        job = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_1,
            file_id="888",
            url="https://example.com/cancel.zip",
        )

        with closing(DatabaseManager(config.db_path)) as db:
            arrange_mod_identity(db, parent_1, "test_game", "999")
        dm.cancel_job(parent_1, "888")
        assert job.cancelled is True

        job.status = "Cancelled"
        job.error_msg = "Cancelled by user"
        dm.retry_job(job)
        assert job.status == "Queued"
        assert job.cancelled is False
        assert job.error_msg == ""
    finally:
        dm.stop()


def test_download_worker_error_records_to_db(tmp_path, request) -> None:
    parent_1 = _fixture_uid("123")
    dm = DownloadManager(max_concurrent=0, max_retries=1, retry_delay=0.0)
    request.addfinalizer(dm.stop)
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="456",
        url="https://invalid.example.com/mod.zip",
        title="Failing Mod",
    )

    mock_manager = MagicMock()
    with (
        patch(
            "dunamodmanager.core.downloader.requests.get",
            side_effect=Exception("Connection refused"),
        ),
        patch("dunamodmanager.core.downloader.DatabaseManager", return_value=mock_manager.db),
    ):
        dm._download_worker(job)

        assert job.status == "Error"
        assert "Connection refused" in job.error_msg
        mock_manager.db.save_downloaded_archive.assert_called_once_with(
            game_id="test_game",
            mod_uid=parent_1,
            file_id="456",
            file_name=f"{parent_1}_456",
            file_size=0,
            md5_hash="",
            status="Error",
        )


def test_download_error_callback_redacts_signed_url(tmp_path, request) -> None:
    dm = DownloadManager(max_concurrent=0, max_retries=1, retry_delay=0.0)
    request.addfinalizer(dm.stop)
    received = []
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=_fixture_uid("123"),
        file_id="456",
        url="https://invalid.example.com/mod.zip",
        on_error=lambda result: received.append(result.error_msg),
    )
    with (
        patch(
            "dunamodmanager.core.downloader.requests.get",
            side_effect=Exception(
                "GET https://assets.example/file?signature=DOWNLOAD_MARKER returned 403"
            ),
        ),
        patch("dunamodmanager.core.downloader.DatabaseManager"),
    ):
        dm._download_worker(job)
    assert received == [job.error_msg]
    assert "DOWNLOAD_MARKER" not in job.error_msg
    assert "assets.example" in job.error_msg and "403" in job.error_msg


def test_download_manager_refresh_active_downloads() -> None:
    parent_1 = _fixture_uid("1")
    parent_2 = _fixture_uid("2")
    parent_3 = _fixture_uid("3")
    dm = DownloadManager(max_concurrent=0)
    try:
        j1 = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_1,
            file_id="10",
            url="https://example.com/1.zip",
        )
        j2 = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_2,
            file_id="20",
            url="https://example.com/2.zip",
        )
        j3 = dm.queue_download(
            game_domain="test_game",
            mod_uid=parent_3,
            file_id="30",
            url="https://example.com/3.zip",
        )

        j1.status = "Downloading"
        j2.status = "Downloading"
        j3.status = "Queued"

        dm.refresh_active_downloads()

        assert j1.status == "Queued"
        assert j1.paused is True
        assert j2.status == "Queued"
        assert j2.paused is True
        assert j3.status == "Queued"
        assert j3.paused is False
        assert dm.jobs[0] == j1
        assert dm.jobs[1] == j2
        assert dm.jobs[2] == j3
    finally:
        dm.stop()


def test_download_worker_preserves_part_file_on_error(tmp_path, request) -> None:
    dm = DownloadManager(max_concurrent=0, max_retries=1, retry_delay=0.0)
    request.addfinalizer(dm.stop)
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=_fixture_uid("123"),
        file_id="456",
        url="https://example.com/mod.zip",
        title="Failing Mod",
        expected_filename="archive.zip",
    )
    part_path = tmp_path / "archive.zip.part"
    part_path.write_bytes(b"downloaded 100 bytes so far")

    mock_manager = MagicMock()
    with (
        patch(
            "dunamodmanager.core.downloader.config.get_game_download_dir",
            return_value=tmp_path,
        ),
        patch(
            "dunamodmanager.core.downloader.requests.get",
            side_effect=requests.exceptions.ConnectionError("Read timed out"),
        ),
        patch("dunamodmanager.core.downloader.DatabaseManager", return_value=mock_manager.db),
    ):
        dm._download_worker(job)

        assert job.status == "Error"
        assert "Read timed out" in job.error_msg
        # Critical invariant: .part file must NOT be unlinked on error
        assert part_path.exists()
        assert part_path.read_bytes() == b"downloaded 100 bytes so far"


def test_download_cancel_unlinks_part_file(tmp_path, request) -> None:
    parent_1 = _fixture_uid("123")
    dm = DownloadManager(max_concurrent=0, max_retries=0)
    request.addfinalizer(dm.stop)
    job = dm.queue_download(
        game_domain="test_game",
        mod_uid=parent_1,
        file_id="456",
        url="https://example.com/mod.zip",
        expected_filename="archive.zip",
    )
    part_path = tmp_path / "archive.zip.part"
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Length"] = "100"
    response._content = b"partial bytes"
    response._content_consumed = True

    mock_manager = MagicMock()
    with (
        patch("dunamodmanager.core.downloader.DatabaseManager", return_value=mock_manager.db),
        patch("dunamodmanager.core.downloader.requests.get", return_value=response),
        patch.object(config, "get_game_download_dir", return_value=tmp_path),
    ):
        dm._download_worker(job)
        assert job.status == "Error"
        assert part_path.read_bytes() == b"partial bytes"
        dm.cancel_job(parent_1, "456")

        assert job.status == "Cancelled"
        assert not part_path.exists()


def test_download_worker_retries_and_resumes_stream(tmp_path, request) -> None:
    dm = DownloadManager(max_concurrent=0, max_retries=2, retry_delay=0.0)
    request.addfinalizer(dm.stop)
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=_fixture_uid("123"),
        file_id="456",
        url="https://example.com/mod.zip",
        title="Resume Mod",
        expected_filename="archive.zip",
    )

    # Attempt 1: yields first 10 bytes then raises connection error
    resp1 = MagicMock()
    resp1.url = job.url
    resp1.status_code = 200
    resp1.headers = {"content-length": "20", "ETag": '"stable"'}

    def iter1(chunk_size: int = 65536):
        yield b"0123456789"
        raise requests.exceptions.ConnectionError("CDN stall / read timeout")

    resp1.iter_content = iter1
    resp1.__enter__.return_value = resp1
    resp1.__exit__.return_value = False

    # Attempt 2: server responds to Range: bytes=10- with 206 Partial Content
    resp2 = MagicMock()
    resp2.url = job.url
    resp2.status_code = 206
    resp2.headers = {
        "Content-Range": "bytes 10-19/20",
        "content-length": "10",
        "ETag": '"stable"',
    }

    def iter2(chunk_size: int = 65536):
        yield b"ABCDEFGHIJ"

    resp2.iter_content = iter2
    resp2.__enter__.return_value = resp2
    resp2.__exit__.return_value = False

    recorded_calls = []

    def mock_get(url, stream=True, headers=None, timeout=None, **kwargs):
        recorded_calls.append(dict(headers or {}))
        if len(recorded_calls) == 1:
            return resp1
        return resp2

    with closing(DatabaseManager(config.db_path)) as db:
        arrange_mod_identity(db, job.mod_uid, job.game_domain, "123")
    with (
        patch(
            "dunamodmanager.core.downloader.config.get_game_download_dir",
            return_value=tmp_path,
        ),
        patch("dunamodmanager.core.downloader.requests.get", side_effect=mock_get),
        patch("dunamodmanager.core.downloader.sanitize_archive"),
    ):
        dm._download_worker(job)

        assert job.status == "Completed"
        assert job.downloaded_bytes == 20
        assert len(recorded_calls) == 2
        # Verify second attempt requested Range from 10 bytes
        assert recorded_calls[1].get("Range") == "bytes=10-"
        assert recorded_calls[1].get("If-Range") == '"stable"'

        final_path = tmp_path / "archive.zip"
        assert final_path.exists()
        assert final_path.read_bytes() == b"0123456789ABCDEFGHIJ"


def test_download_worker_http_416_resets_part_file(tmp_path, request) -> None:
    dm = DownloadManager(max_concurrent=0, max_retries=1, retry_delay=0.0)
    request.addfinalizer(dm.stop)
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=_fixture_uid("123"),
        file_id="456",
        url="https://example.com/mod.zip",
        title="Offset Reset Mod",
        expected_filename="archive.zip",
    )
    part_path = tmp_path / "archive.zip.part"
    part_path.write_bytes(b"stale corrupted data")
    from dunamodmanager.core.utils.atomic_io import atomic_write_json

    atomic_write_json(
        part_path.with_suffix(".part.json"),
        {
            "url": job.url,
            "etag": '"old"',
            "total": 100,
        },
    )

    # Attempt 1: 416 Range Not Satisfiable
    resp1 = MagicMock()
    resp1.status_code = 416
    resp1.raise_for_status.side_effect = requests.exceptions.HTTPError("416 Client Error")
    resp1.__enter__.return_value = resp1
    resp1.__exit__.return_value = False

    # Attempt 2: 200 OK starting from byte 0
    resp2 = MagicMock()
    resp2.url = job.url
    resp2.status_code = 200
    resp2.headers = {"content-length": "10"}
    resp2.iter_content = lambda chunk_size=65536: [b"fresh-data"]
    resp2.__enter__.return_value = resp2
    resp2.__exit__.return_value = False

    recorded_headers = []

    def mock_get(url, stream=True, headers=None, timeout=None, **kwargs):
        recorded_headers.append(dict(headers or {}))
        if len(recorded_headers) == 1:
            return resp1
        return resp2

    with closing(DatabaseManager(config.db_path)) as db:
        arrange_mod_identity(db, job.mod_uid, job.game_domain, "123")
    with (
        patch(
            "dunamodmanager.core.downloader.config.get_game_download_dir",
            return_value=tmp_path,
        ),
        patch("dunamodmanager.core.downloader.requests.get", side_effect=mock_get),
        patch("dunamodmanager.core.downloader.sanitize_archive"),
    ):
        dm._download_worker(job)

        assert job.status == "Completed"
        assert len(recorded_headers) == 2
        assert "Range" in recorded_headers[0]
        # Second call should have cleared the Range header
        assert "Range" not in recorded_headers[1]
        final_path = tmp_path / "archive.zip"
        assert final_path.exists()
        assert final_path.read_bytes() == b"fresh-data"


def test_download_manager_reentrant_on_progress_does_not_deadlock(request) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from dunamodmanager.core.models.enums import DownloadStatus

    dm = DownloadManager(max_concurrent=0)
    request.addfinalizer(dm.stop)
    mod_a = _fixture_uid("501")
    mod_b = _fixture_uid("502")
    observed: list[tuple[str, int]] = []

    def on_progress(updated_job: DownloadJob) -> None:
        jobs_snapshot = dm.get_jobs()
        observed.append((str(updated_job.status), len(jobs_snapshot)))

    j1 = dm.queue_download(
        game_domain="test_game",
        mod_uid=mod_a,
        file_id="1",
        url="https://example.com/a.zip",
        on_progress=on_progress,
    )
    j2 = dm.queue_download(
        game_domain="test_game",
        mod_uid=mod_b,
        file_id="2",
        url="https://example.com/b.zip",
        on_progress=on_progress,
    )
    assert j1.status == DownloadStatus.QUEUED
    assert j1.status == "Queued"

    def exercise() -> None:
        dm.pause_job(mod_a, "1")
        dm.resume_job(mod_a, "1")
        dm.pause_all()
        dm.resume_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(exercise).result(timeout=5)

    assert observed == [
        (DownloadStatus.PAUSED, 2),
        (DownloadStatus.QUEUED, 2),
        (DownloadStatus.PAUSED, 2),
        (DownloadStatus.PAUSED, 2),
        (DownloadStatus.QUEUED, 2),
        (DownloadStatus.QUEUED, 2),
    ]
    assert j1.status == DownloadStatus.QUEUED
    assert j2.status == DownloadStatus.QUEUED


def test_download_manager_blocked_game_guards_and_purge(tmp_path) -> None:
    from dunamodmanager.core.events import DownloadQueueChanged, event_bus
    from dunamodmanager.core.models.enums import DownloadStatus

    dm = DownloadManager(max_concurrent=0)
    mod_a = _fixture_uid("601")
    mod_b = _fixture_uid("602")
    mod_c = _fixture_uid("603")
    queue_events: list[DownloadQueueChanged] = []
    unsub = event_bus.subscribe(DownloadQueueChanged, queue_events.append)
    try:
        # Paused jobs block game removal; Cancelled and Completed jobs do not.
        paused_job = dm.queue_download("test_game", mod_a, "1", "https://example.com/a.zip")
        dm.pause_job(mod_a, "1", "test_game")
        assert paused_job.status == DownloadStatus.PAUSED
        with pytest.raises(GameDownloadInProgressError) as exc_info:
            with dm.block_game_downloads("test_game"):
                pytest.fail("block_game_downloads entered while paused job existed")
        assert "test_game" in str(exc_info.value)

        paused_job.status = DownloadStatus.CANCELLED
        completed_job = dm.queue_download("test_game", mod_b, "2", "https://example.com/b.zip")
        completed_job.status = DownloadStatus.COMPLETED
        errored_job = dm.queue_download("test_game", mod_c, "3", "https://example.com/c.zip")
        errored_job.status = DownloadStatus.ERROR
        other_done = dm.queue_download("other_game", mod_a, "4", "https://example.com/d.zip")
        other_done.status = DownloadStatus.COMPLETED

        # Exceptions inside block_game_downloads release the reservation cleanly.
        with pytest.raises(RuntimeError, match="boom"):
            with dm.block_game_downloads("test_game"):
                assert dm.is_game_blocked("Test_Game") is True
                raise RuntimeError("boom")
        assert dm.is_game_blocked("test_game") is False

        with dm.block_game_downloads("test_game"):
            assert dm.is_game_blocked("test_game") is True
            assert dm.is_game_blocked("other_game") is False

            # Nested reservation on the same game is rejected.
            with pytest.raises(GameDownloadInProgressError):
                with dm.block_game_downloads("test_game"):
                    pytest.fail("Nested block_game_downloads should fail")

            # retry_job and resume_job raise GameDownloadInProgressError while blocked.
            with pytest.raises(GameDownloadInProgressError):
                dm.retry_job(errored_job)
            assert errored_job.status == DownloadStatus.ERROR

            with pytest.raises(GameDownloadInProgressError):
                dm.resume_job(mod_c, "3", "test_game")
            assert errored_job.status == DownloadStatus.ERROR

            # _process_queue skips queued jobs for blocked games without starting workers.
            queued_job = DownloadJob("test_game", mod_b, "99", "https://example.com/skip.zip")
            dm.jobs.append(queued_job)

            class _OnePassEvent:
                def __init__(self) -> None:
                    self._calls = 0

                def wait(self, timeout: float | None = None) -> bool:
                    self._calls += 1
                    return self._calls > 1

                def is_set(self) -> bool:
                    return False

                def set(self) -> None:
                    pass

            dm.stop()
            orig_stop_event = dm._stop_event
            dm.max_concurrent = 1
            dm._stop_event = _OnePassEvent()  # type: ignore[assignment]
            try:
                with patch.object(dm, "_download_worker") as worker_mock:
                    dm._process_queue()
            finally:
                dm._stop_event = orig_stop_event
            worker_mock.assert_not_called()
            assert queued_job.status == DownloadStatus.QUEUED
            dm.jobs.remove(queued_job)

        # purge_game_jobs removes non-active jobs for the target game and leaves other games.
        queue_events.clear()
        removed = dm.purge_game_jobs("test_game")
        assert removed == 3
        assert len(queue_events) == 1
        assert dm.get_jobs() == [other_done]

        # Calling purge_game_jobs when nothing matches emits no event and returns 0.
        queue_events.clear()
        assert dm.purge_game_jobs("test_game") == 0
        assert queue_events == []
    finally:
        unsub()
        dm.stop()


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
