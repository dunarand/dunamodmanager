from unittest.mock import MagicMock, patch

from gi.repository import GLib, Gtk

from dunamodmanager.core.downloader import DownloadJob
from dunamodmanager.gui.library_pane.batch_progress import BatchProgressWidget, TaskProgressRow
from dunamodmanager.gui.styles import apply_app_css
from tests.async_helpers import find_widgets, wait_until


def test_idle_monitor_stops_and_restarts_for_queued_or_retried_jobs(monkeypatch):
    from uuid import uuid4

    from dunamodmanager.core.downloader import DownloadManager

    manager = DownloadManager(max_concurrent=0)
    monkeypatch.setattr("dunamodmanager.core.downloader.downloader", manager)
    widget = BatchProgressWidget()
    try:
        assert widget._poll_downloads() is False
        assert widget._downloads_poll_id is None
        job = manager.queue_download("test_game", str(uuid4()), "1", "https://example.invalid/mod")
        wait_until(lambda: widget._downloads_poll_id is not None)
        assert widget._poll_downloads() is True
        wait_until(widget.get_reveal_child)
        (row,) = find_widgets(widget, TaskProgressRow)
        assert row.item_label.get_text()
        job.status = "Error"
        assert widget._poll_downloads() is False
        manager.retry_job(job)
        wait_until(lambda: widget._downloads_poll_id is not None)
        assert job.status == "Queued"
        assert widget._poll_downloads() is True
    finally:
        widget._on_destroy()
        manager.stop()


def test_downloads_queue_progress_lifecycle() -> None:
    def _drain_glib(max_iterations: int = 50):
        ctx = GLib.MainContext.default()
        count = 0
        while ctx.pending() and count < max_iterations:
            ctx.iteration(False)
            count += 1

    bp = BatchProgressWidget()
    try:
        # Stop initial automatic polling for deterministic manual polling in test
        bp.stop_downloads_monitor()

        # 1. Initially no active downloads
        mock_downloader = MagicMock()
        mock_downloader.get_jobs.return_value = []
        mock_downloader.get_total_speed.return_value = 0.0

        with patch("dunamodmanager.core.downloader.downloader", mock_downloader):
            bp._poll_downloads()
            _drain_glib()
            assert not find_widgets(bp, TaskProgressRow)
            assert bp.get_reveal_child() is False

        # 2. Simulate single active downloading job with long title (>20 chars)
        job1 = DownloadJob(
            game_domain="test_game",
            mod_uid="728820b3-46b9-57c8-9af0-0ebfc9ff5610",
            file_id="5678",
            url="https://example.com/mod.zip",
            title="Test Game Texture Rework Project Long Mod Title",
            status="Downloading",
            downloaded_bytes=5 * 1024 * 1024,
            total_bytes=10 * 1024 * 1024,
            speed_bytes_per_sec=2.5 * 1024 * 1024,
        )
        mock_downloader.get_jobs.return_value = [job1]
        mock_downloader.get_total_speed.return_value = 2.5 * 1024 * 1024

        with patch("dunamodmanager.core.downloader.downloader", mock_downloader):
            bp._poll_downloads()
            _drain_glib()

            assert bp.get_reveal_child() is True

            (row,) = find_widgets(bp, TaskProgressRow)
            assert row.status_label.get_text() == "Downloading"
            assert "5.0/10.0 MB" in row.counter_label.get_text()
            assert abs(row.progress_bar.get_fraction() - 0.5) < 0.02
            # Full title and speed are set with Pango MIDDLE ellipsization and tooltip sync
            desc = row.item_label.get_text()
            assert desc.startswith("Test Game Texture Rework Project Long Mod Title")
            assert "2.5 MB/s" in desc
            assert row.item_label.get_tooltip_text() == desc

            # 3. Test cancel button pauses all downloads
            row.cancel_btn.emit("clicked")
            mock_downloader.pause_all.assert_called_once()

        # 4. Simulate multiple concurrent downloads
        job2 = DownloadJob(
            game_domain="test_game",
            mod_uid="52a8afc5-a1c5-598d-a9cd-da059e52d552",
            file_id="5679",
            url="https://example.com/mod2.zip",
            title="Test Mod Core",
            status="Queued",
            downloaded_bytes=0,
            total_bytes=5 * 1024 * 1024,
        )
        mock_downloader.get_jobs.return_value = [job1, job2]
        mock_downloader.get_total_speed.return_value = 3.0 * 1024 * 1024

        with patch("dunamodmanager.core.downloader.downloader", mock_downloader):
            bp._poll_downloads()
            _drain_glib()

            assert row.status_label.get_text() == "Downloads"
            # Multiple downloads description shows count and speed
            assert row.item_label.get_text() == "2 downloads • 3.0 MB/s"

        # 5. Simulate download completion
        mock_downloader.get_jobs.return_value = []
        with patch("dunamodmanager.core.downloader.downloader", mock_downloader):
            bp._poll_downloads()
            _drain_glib()

            assert row.item_label.get_text() == "All downloads complete"
            assert row._hide_timer_id is not None

            # Clean up
            bp.remove_task("downloads")
            _drain_glib()
            assert bp.get_reveal_child() is False
    finally:
        bp._on_destroy()


def test_downloads_queue_progress_click_navigation() -> None:
    def _drain_glib(max_iterations: int = 50):
        ctx = GLib.MainContext.default()
        count = 0
        while ctx.pending() and count < max_iterations:
            ctx.iteration(False)
            count += 1

    mock_window = MagicMock()
    bp = BatchProgressWidget(window=mock_window)
    try:
        bp.stop_downloads_monitor()

        job = DownloadJob(
            game_domain="test_game",
            mod_uid="728820b3-46b9-57c8-9af0-0ebfc9ff5610",
            file_id="5678",
            url="https://example.com/mod.zip",
            title="Test Mod",
            status="Downloading",
            downloaded_bytes=100,
            total_bytes=1000,
            speed_bytes_per_sec=100,
        )
        with (
            patch("dunamodmanager.core.downloader.downloader.get_jobs", return_value=[job]),
            patch("dunamodmanager.core.downloader.downloader.get_total_speed", return_value=100.0),
        ):
            bp._poll_downloads()
            _drain_glib()

        (row,) = find_widgets(bp, TaskProgressRow)

        # Trigger row click
        (click,) = (
            controller
            for controller in row.observe_controllers()
            if isinstance(controller, Gtk.GestureClick)
        )
        click.emit("released", 1, 0.0, 0.0)
        mock_window.navigation.switch_to_downloads.assert_called_once()
    finally:
        bp._on_destroy()


def test_task_progress_row_height_stability_and_pulse_lifecycle() -> None:
    """Verify TaskProgressRow maintains invariant vertical size and manages pulse timer."""
    apply_app_css()

    task = TaskProgressRow("test_task", "Testing", total=0, on_cancel=lambda: None)
    try:
        # 1. Starting state (indeterminate total=0)
        h_starting = task.measure(Gtk.Orientation.VERTICAL, 260)
        assert task._pulse_timer_id is not None, "Pulse timer must be running on total=0"

        # 2. Progressing state (determinate total > 0)
        task.update_progress(current=40, total=100, item_name="Test Item • 1.5 MB/s")
        h_progressing = task.measure(Gtk.Orientation.VERTICAL, 260)
        assert task._pulse_timer_id is None, "Pulse timer must stop when total > 0"
        assert abs(task.progress_bar.get_fraction() - 0.4) < 0.01

        # 3. Finished state (determinate fraction 1.0, cancel button hidden)
        task.finish_progress("Complete")
        h_finished = task.measure(Gtk.Orientation.VERTICAL, 260)
        assert task._pulse_timer_id is None, "Pulse timer must remain stopped on finish"
        assert abs(task.progress_bar.get_fraction() - 1.0) < 0.01

        # Assert zero vertical height shift across all three states
        assert h_starting[0] == h_progressing[0] == h_finished[0], (
            f"Row min heights mismatch: {h_starting[0]} vs {h_progressing[0]} vs {h_finished[0]}"
        )
        assert h_starting[1] == h_progressing[1] == h_finished[1], (
            f"Row nat heights mismatch: {h_starting[1]} vs {h_progressing[1]} vs {h_finished[1]}"
        )
    finally:
        task.stop_pulsing()
        if task._hide_timer_id:
            GLib.source_remove(task._hide_timer_id)
