"""Behavioral tests for DownloadProgressService and DownloadManager observer hooks."""

from __future__ import annotations

import json
from pathlib import Path

from dunamodmanager.core.downloader import DownloadJob, DownloadManager
from dunamodmanager.core.models.enums import DownloadStatus
from dunamodmanager.core.services.download_progress_service import (
    DownloadJobSnapshot,
    DownloadProgressService,
    snapshot_from_job,
    summarize_jobs,
)


def _make_snapshot(
    *,
    request_id: str = "req-1",
    game_domain: str = "test_game",
    mod_uid: str = "mod-1",
    file_id: str = "file-1",
    status: DownloadStatus = DownloadStatus.DOWNLOADING,
    downloaded_bytes: int = 500,
    total_bytes: int = 1000,
    speed_bytes_per_sec: float = 100.0,
    error: str | None = None,
) -> DownloadJobSnapshot:
    progress = min(1.0, max(0.0, downloaded_bytes / total_bytes)) if total_bytes > 0 else None
    eta = (
        max(0.0, (total_bytes - downloaded_bytes) / speed_bytes_per_sec)
        if status == DownloadStatus.DOWNLOADING and total_bytes > 0 and speed_bytes_per_sec > 0
        else None
    )
    return DownloadJobSnapshot(
        request_id=request_id,
        game_domain=game_domain,
        mod_uid=mod_uid,
        file_id=file_id,
        source="nexus",
        title="Test Mod",
        filename="test_mod.zip",
        status=str(status),
        downloaded_bytes=downloaded_bytes,
        total_bytes=total_bytes,
        progress=progress,
        speed_bytes_per_sec=speed_bytes_per_sec if status == DownloadStatus.DOWNLOADING else 0.0,
        elapsed_seconds=5.0,
        eta_seconds=eta,
        error=error,
    )


def test_snapshot_sanitizes_private_fields_and_computes_metrics() -> None:
    mod_uid = "00000000-0000-4000-8000-000000000001"
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=mod_uid,
        file_id="10",
        url="https://files.example.invalid/mod.zip?key=SECRET_TOKEN&expires=999999",
        title="Test Mod",
        status=DownloadStatus.DOWNLOADING,
        downloaded_bytes=250,
        total_bytes=1000,
        speed_bytes_per_sec=250.0,
        expected_filename="mod.zip",
        part_file_path=Path("/tmp/private-secret-path.part"),
    )
    snap = snapshot_from_job(job)
    encoded = json.dumps(snap.to_dict())
    assert "SECRET_TOKEN" not in encoded
    assert "private-secret-path" not in encoded
    assert snap.progress == 0.25
    assert snap.eta_seconds == 3.0
    assert snap.filename == "mod.zip"
    assert snap.error is None


def test_summary_handles_unknown_totals_truthfully() -> None:
    known = _make_snapshot(
        request_id="req-known", downloaded_bytes=500, total_bytes=1000, speed_bytes_per_sec=100.0
    )
    unknown = _make_snapshot(
        request_id="req-unknown", downloaded_bytes=200, total_bytes=0, speed_bytes_per_sec=50.0
    )
    summary = summarize_jobs([known, unknown])
    assert summary.active_count == 2
    assert summary.downloading_count == 2
    assert summary.total_speed_bytes_per_sec == 150.0
    assert summary.total_downloaded_bytes == 700
    assert summary.total_bytes == 1000
    assert summary.has_unknown_total is True
    assert summary.progress is None
    assert summary.eta_seconds is None


def test_subscribe_emits_initial_snapshot_and_filters_by_game_domain() -> None:
    service = DownloadProgressService()
    job_a = _make_snapshot(request_id="a", game_domain="test_game", downloaded_bytes=200)
    job_b = _make_snapshot(request_id="b", game_domain="other_game", downloaded_bytes=400)
    service.publish_job_updated(job_a)
    service.publish_job_updated(job_b)

    with (
        service.subscribe() as all_sub,
        service.subscribe(game_domain="test_game") as game_sub,
    ):
        snap_all = all_sub.get(timeout=1.0)
        snap_game = game_sub.get(timeout=1.0)
        assert snap_all is not None and snap_all.event == "snapshot"
        assert snap_all.jobs is not None and len(snap_all.jobs) == 2
        assert snap_all.summary.active_count == 2

        assert snap_game is not None and snap_game.event == "snapshot"
        assert snap_game.jobs is not None
        assert [j.request_id for j in snap_game.jobs] == ["a"]
        assert snap_game.summary.active_count == 1

        # Updating other_game reaches all_sub but not game_sub.
        service.publish_job_updated(
            _make_snapshot(request_id="b", game_domain="other_game", downloaded_bytes=600)
        )
        ev_all = all_sub.get(timeout=1.0)
        assert ev_all is not None and ev_all.event == "job_updated"
        assert ev_all.job is not None and ev_all.job.request_id == "b"
        assert game_sub.pop_nowait() is None

        # Terminal state emits once, then drops from subsequent snapshots.
        service.publish_job_updated(
            _make_snapshot(
                request_id="a",
                game_domain="test_game",
                status=DownloadStatus.COMPLETED,
                downloaded_bytes=1000,
                total_bytes=1000,
            )
        )
        ev_done = game_sub.get(timeout=1.0)
        assert ev_done is not None and ev_done.event == "job_updated"
        assert ev_done.job is not None and ev_done.job.status == DownloadStatus.COMPLETED
        assert ev_done.summary.active_count == 0
        later_snap = service.get_snapshot(game_domain="test_game")
        assert later_snap.jobs == ()
        assert later_snap.summary.active_count == 0

    service.close()


def test_subscriber_coalesces_progress_and_resyncs_on_overflow() -> None:
    service = DownloadProgressService()
    with service.subscribe(max_queue_size=3) as sub:
        initial = sub.get(timeout=1.0)
        assert initial is not None and initial.event == "snapshot"

        # Repeated progress ticks for the same active request coalesce in-place.
        for downloaded in (100, 200, 300, 400):
            service.publish_job_updated(
                _make_snapshot(request_id="req-1", downloaded_bytes=downloaded)
            )
        ev = sub.get(timeout=1.0)
        assert ev is not None and ev.event == "job_updated"
        assert ev.job is not None and ev.job.downloaded_bytes == 400
        assert sub.pop_nowait() is None

        # Overflowing with distinct jobs collapses backlog into a fresh snapshot resync.
        for idx in range(6):
            service.publish_job_updated(_make_snapshot(request_id=f"burst-{idx}"))
        resync = sub.get(timeout=1.0)
        assert resync is not None and resync.event == "snapshot"
        assert resync.jobs is not None and len(resync.jobs) == 7

    service.close()


def test_close_emits_shutdown_and_download_manager_observer_hooks() -> None:
    mod_uid = "00000000-0000-4000-8000-000000000001"
    manager = DownloadManager(max_concurrent=0)
    service = DownloadProgressService(manager)
    try:
        with service.subscribe() as sub:
            initial = sub.get(timeout=1.0)
            assert initial is not None and initial.jobs == ()

            job = manager.queue_download(
                "test_game",
                mod_uid,
                "file-1",
                "https://files.example.invalid/archive.zip",
                title="Queued Mod",
            )
            ev_queued = sub.get(timeout=1.0)
            assert ev_queued is not None and ev_queued.event == "job_updated"
            assert ev_queued.job is not None
            assert ev_queued.job.request_id == job.request_id
            assert ev_queued.job.status == DownloadStatus.QUEUED

            manager.pause_job(mod_uid, "file-1", "test_game")
            ev_paused = sub.get(timeout=1.0)
            assert ev_paused is not None and ev_paused.job is not None
            assert ev_paused.job.status == DownloadStatus.PAUSED

            manager.resume_job(mod_uid, "file-1", "test_game")
            ev_resumed = sub.get(timeout=1.0)
            assert ev_resumed is not None and ev_resumed.job is not None
            assert ev_resumed.job.status == DownloadStatus.QUEUED

            manager.remove_job(mod_uid, "file-1", "test_game")
            ev_removed = sub.get(timeout=1.0)
            assert ev_removed is not None and ev_removed.event == "job_removed"
            assert ev_removed.request_id == job.request_id

            service.close()
            ev_shutdown = sub.get(timeout=1.0)
            assert ev_shutdown is not None and ev_shutdown.event == "shutdown"
            assert ev_shutdown.running is False
    finally:
        service.close()
        manager.stop()


def test_stale_revision_cannot_resurrect_removed_or_completed_job() -> None:
    service = DownloadProgressService()
    with service.subscribe() as sub:
        assert sub.get(timeout=1.0) is not None

        service.publish_job_updated(
            _make_snapshot(request_id="req-1", downloaded_bytes=200), revision=2
        )
        assert sub.get(timeout=1.0) is not None

        service.publish_job_removed("req-1", "test_game", revision=5)
        ev_removed = sub.get(timeout=1.0)
        assert ev_removed is not None and ev_removed.event == "job_removed"

        # Stale out-of-order progress tick (revision 3 < 5) must be ignored.
        service.publish_job_updated(
            _make_snapshot(request_id="req-1", downloaded_bytes=400), revision=3
        )
        assert sub.pop_nowait() is None
        snap = service.get_snapshot()
        assert snap.jobs == ()
        assert snap.summary.active_count == 0
    service.close()


def test_resync_discards_older_queued_events() -> None:
    service = DownloadProgressService()
    with service.subscribe(max_queue_size=2) as sub:
        assert sub.get(timeout=1.0) is not None
        for idx in range(5):
            service.publish_job_updated(_make_snapshot(request_id=f"r-{idx}"))
        resync = sub.get(timeout=1.0)
        assert resync is not None and resync.event == "snapshot"
        assert sub.pop_nowait() is None
    service.close()
