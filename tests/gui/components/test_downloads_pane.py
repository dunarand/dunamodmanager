import time

import pytest

from dunamodmanager.core.downloader import DownloadJob
from dunamodmanager.core.utils.formatting import format_duration
from dunamodmanager.gui.downloads import DownloadRow
from tests.async_helpers import run_in_background_sync
from tests.gui.identity_data import uid


@pytest.fixture(autouse=True)
def synchronous_history_tasks(monkeypatch):
    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error is None:
                raise
            on_error(error)
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr("dunamodmanager.gui.downloads.pane.run_in_background", dispatch)


def test_format_duration() -> None:
    assert format_duration(0) == "0s"
    assert format_duration(45) == "45s"
    assert format_duration(60) == "1m 00s"
    assert format_duration(125) == "2m 05s"
    assert format_duration(3600) == "1h 00m 00s"
    assert format_duration(3665) == "1h 01m 05s"


def test_download_row_time_display() -> None:
    job = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="https://example.com/file.zip",
        title="Sample Mod",
        status="Downloading",
        downloaded_bytes=50 * 1024 * 1024,
        total_bytes=100 * 1024 * 1024,
        speed_bytes_per_sec=10 * 1024 * 1024,  # 10 MB/s -> remaining 5s
        start_time=1000.0,
    )

    row = DownloadRow(job)
    assert hasattr(row, "speed_lbl")
    # In Downloading state, speed is displayed and ETA is in time_lbl & tooltip
    assert "10.0 MB/s" in row.speed_lbl.get_text()
    assert "ETA: 5s" in row.time_lbl.get_text()
    tip = row.speed_lbl.get_tooltip_text() or ""
    assert "Time remaining: 5s" in tip
    assert "Time taken:" in tip

    # Completed state
    job.status = "Completed"
    job.timestamp = int(time.time())
    job.start_time = 1000.0
    job.end_time = 1045.0  # 45s
    row.update(job)
    assert "Just now" in row.speed_lbl.get_text()
    assert "Took 45s" in row.time_lbl.get_text()
    assert "Total time taken: 45s" in (row.speed_lbl.get_tooltip_text() or "")


def test_download_row_pause_resume_and_error_actions() -> None:
    job = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="https://example.com/file.zip",
        title="Sample Mod",
        status="Downloading",
    )

    row = DownloadRow(job)
    assert row.pause_resume_btn.get_visible() is True
    assert row.cancel_btn.get_visible() is True

    # Paused state
    job.status = "Paused"
    row.update(job)
    assert row.pause_resume_btn.get_visible() is True
    assert "Resume Download" in (row.pause_resume_btn.get_tooltip_text() or "")
    assert row.cancel_btn.get_visible() is True

    # Error state
    job.status = "Error"
    job.error_msg = "Network Timeout"
    row.update(job)
    assert row.pause_resume_btn.get_visible() is False
    assert row.retry_btn.get_visible() is True
    assert row.trash_btn.get_visible() is True

    # Cancelled state
    job.status = "Cancelled"
    job.total_bytes = 15 * 1024 * 1024
    row.update(job)
    assert row.stats_lbl.get_text() == ""


def test_download_row_title_navigation() -> None:
    from unittest.mock import patch

    clicked_job = None

    def on_click(j):
        nonlocal clicked_job
        clicked_job = j

    job_completed = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="",
        title="Completed Mod",
        status="Completed",
    )
    row_completed = DownloadRow(job_completed, on_click=on_click)
    row_completed._handle_navigation()
    assert clicked_job == job_completed

    from unittest.mock import MagicMock

    manager = MagicMock()
    manager.__enter__.return_value = manager
    manager.get_mod_browser_url.return_value = "https://www.nexusmods.com/test_game/mods/789"
    with (
        patch("gi.repository.Gio.AppInfo.launch_default_for_uri") as mock_launch,
        patch("dunamodmanager.core.manager.ModManager", return_value=manager),
        patch(
            "dunamodmanager.gui.downloads.row.run_in_background",
            side_effect=lambda task, success, error: success(task()),
        ),
    ):
        job_active = DownloadJob(
            game_domain="test_game",
            mod_uid="2cb3faeb-4285-52df-90ad-0687a99d247d",
            file_id="101",
            url="",
            title="Active Mod",
            status="Downloading",
        )
        row_active = DownloadRow(job_active, on_click=on_click)
        row_active._handle_navigation()
        mock_launch.assert_called_once_with(
            "https://www.nexusmods.com/test_game/mods/789",
            None,
        )


def test_downloads_pane_header_controls() -> None:
    from unittest.mock import MagicMock, patch

    from gi.repository import Adw

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (5, 1024 * 1024)
    mock_manager.db.get_download_history.return_value = []

    dialogs: list[Adw.AlertDialog] = []
    orig_present = Adw.AlertDialog.present

    def capture_present(self, parent=None):
        dialogs.append(self)
        return orig_present(self, parent)

    with (
        patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager),
        patch.object(Adw.AlertDialog, "present", capture_present),
    ):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            assert hasattr(pane, "queue_stats_lbl")
            assert hasattr(pane, "refresh_btn")
            assert hasattr(pane, "pause_all_btn")
            assert hasattr(pane, "resume_all_btn")
            assert hasattr(pane, "clear_history_btn")
            assert pane.clear_history_btn.get_sensitive() is True

            # Cancelling confirmation preserves history
            pane._on_clear_history(pane.clear_history_btn)
            assert len(dialogs) == 1
            dlg = dialogs.pop()
            assert dlg.get_default_response() == "cancel"
            assert dlg.get_close_response() == "cancel"
            dlg.emit("response", "cancel")
            dlg.close()
            mock_manager.db.clear_all_download_history.assert_not_called()

            # Confirming clear executes deletion
            pane._on_clear_history(pane.clear_history_btn)
            dlg2 = dialogs.pop()
            dlg2.emit("response", "clear")
            dlg2.close()
            mock_manager.db.clear_all_download_history.assert_called_once()
        finally:
            pane._on_destroy()


def test_download_row_keyboard_activation_confirmations_and_flexible_widths() -> None:
    """DownloadRow supports keyboard activation, destructive confirmations, and flexible widths."""
    from unittest.mock import MagicMock, patch

    from gi.repository import Adw, Gtk

    from dunamodmanager.gui.downloads import DownloadsPane

    clicked_jobs: list[DownloadJob] = []
    deleted_jobs: list[DownloadJob] = []
    job = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="",
        title="Sample Mod With Long Title",
        status="Completed",
        total_bytes=2048,
    )
    row = DownloadRow(job, on_delete=deleted_jobs.append, on_click=clicked_jobs.append)
    assert row.get_focusable() is True
    assert row.get_activatable() is True

    # Relaxed suffix labels allow the row to fit cleanly in compact viewports (< 400px min width)
    min_w, _nat_w, _, _ = row.measure(Gtk.Orientation.HORIZONTAL, -1)
    assert min_w < 400

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (0, 0)
    mock_manager.db.get_download_history.return_value = []
    pane = DownloadsPane(manager=mock_manager)
    try:
        assert pane.queue_listbox.get_activate_on_single_click() is False
        assert pane.history_listbox.get_activate_on_single_click() is False
        pane.history_listbox.append(row)

        # Keyboard row activation navigates without pointer click
        row.emit("activate")
        assert clicked_jobs == [job]

        dialogs: list[Adw.AlertDialog] = []
        orig_present = Adw.AlertDialog.present

        def capture_present(self, parent=None):
            dialogs.append(self)
            return orig_present(self, parent)

        with (
            patch.object(Adw.AlertDialog, "present", capture_present),
            patch("dunamodmanager.gui.downloads.row.downloader") as mock_dl,
            patch(
                "dunamodmanager.gui.downloads.row.run_in_background",
                side_effect=run_in_background_sync,
            ),
        ):
            # Cancel active download requires confirmation with safe default/close
            row.update(
                DownloadJob(
                    game_domain="test_game",
                    mod_uid=job.mod_uid,
                    file_id=job.file_id,
                    url="",
                    title="Sample Mod",
                    status="Downloading",
                )
            )
            row._on_cancel_clicked(row.cancel_btn)
            dlg_cancel = dialogs.pop()
            assert dlg_cancel.get_default_response() == "keep"
            assert dlg_cancel.get_close_response() == "keep"
            dlg_cancel.emit("response", "keep")
            dlg_cancel.close()
            mock_dl.cancel_job.assert_not_called()

            row._on_cancel_clicked(row.cancel_btn)
            dlg_cancel2 = dialogs.pop()
            dlg_cancel2.emit("response", "confirm_cancel")
            dlg_cancel2.close()
            mock_dl.cancel_job.assert_called_once_with(job.mod_uid, job.file_id, job.game_domain)

            # Remove history item requires confirmation with safe default/close
            row._on_trash_clicked(row.trash_btn)
            dlg_trash = dialogs.pop()
            assert dlg_trash.get_default_response() == "cancel"
            assert dlg_trash.get_close_response() == "cancel"
            dlg_trash.emit("response", "cancel")
            dlg_trash.close()
            assert deleted_jobs == []

            row._on_trash_clicked(row.trash_btn)
            dlg_trash2 = dialogs.pop()
            dlg_trash2.emit("response", "remove")
            dlg_trash2.close()
            assert len(deleted_jobs) == 1
    finally:
        pane._on_destroy()


def test_download_row_paused_elapsed_time_freezes() -> None:
    from unittest.mock import patch

    job = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="https://example.com/file.zip",
        title="Test Mod",
        status="Downloading",
        start_time=100.0,
    )
    with patch("time.time", return_value=110.0):
        assert job.elapsed_seconds == 10.0

    # Paused at t = 110.0
    job.status = "Paused"
    job.pause_time = 110.0

    # While paused, elapsed_seconds must freeze at 10.0 even as time.time advances
    with patch("time.time", return_value=200.0):
        assert job.elapsed_seconds == 10.0
        row = DownloadRow(job)
        assert "Took 10s" in row.time_lbl.get_text()

    # Resumed at t = 200.0
    job.total_paused_time += 200.0 - job.pause_time
    job.pause_time = 0.0
    job.status = "Downloading"

    with patch("time.time", return_value=205.0):
        assert job.elapsed_seconds == 15.0
        row.update(job)
        assert "Took 15s" in row.time_lbl.get_text()


def test_downloads_pane_reload_history_excludes_offsite() -> None:
    from unittest.mock import MagicMock, patch

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (1, 1024)
    mock_manager.db.get_download_history.return_value = [
        {
            "game_id": "test_game",
            "mod_uid": "4ec61769-b917-5b89-8b36-5e1ab9f305b3",
            "file_id": "local_123",
            "file_name": "offsite_mod.zip",
            "file_size": 1024,
            "title": "Offsite Mod",
            "status": "Completed",
            "downloaded_timestamp": 12345,
        },
        {
            "game_id": "test_game",
            "mod_uid": "cddfa1ac-cf32-5074-8fa4-04579ec96f31",
            "file_id": "888",
            "file_name": "nexus_mod.zip",
            "file_size": 2048,
            "title": "Nexus Mod",
            "status": "Completed",
            "downloaded_timestamp": 12346,
        },
    ]

    with patch(
        "dunamodmanager.gui.downloads.pane.ModManager",
        return_value=mock_manager,
    ):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            pane.reload_history()

            assert len(pane.history_rows) == 2
            assert "test_game_cddfa1ac-cf32-5074-8fa4-04579ec96f31_888" in pane.history_rows
        finally:
            pane._on_destroy()


def test_download_row_icons_follow_playback_transitions() -> None:
    """Verify that active controls and their icons follow the job state."""
    from gi.repository import Gtk

    from dunamodmanager.core.downloader import DownloadJob
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.downloads import DownloadRow

    job = DownloadJob(
        game_domain="test_game",
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        file_id="456",
        url="https://example.com/file.zip",
        title="Test Mod",
        status="Downloading",
        downloaded_bytes=50 * 1024 * 1024,
        total_bytes=100 * 1024 * 1024,
    )
    row = DownloadRow(job)

    btn_child = row.pause_resume_btn.get_child()
    assert isinstance(btn_child, Gtk.Image)
    assert row.slot1_bin.get_child() is row.pause_resume_btn
    assert btn_child.get_icon_name() == icons.PAUSE

    cancel_child = row.cancel_btn.get_child()
    assert isinstance(cancel_child, Gtk.Image)
    assert row.slot2_bin.get_child() is row.cancel_btn
    assert cancel_child.get_icon_name() == icons.STOP

    job.status = "Paused"
    row.update(job)
    assert row.pause_resume_btn.get_child() is btn_child
    assert btn_child.get_icon_name() == icons.LAUNCH
    assert row.pause_resume_btn.get_tooltip_text() == translate("ui.downloads.row.resume_download")

    job.status = "Queued"
    row.update(job)
    assert btn_child.get_icon_name() == icons.PAUSE
    assert row.pause_resume_btn.get_tooltip_text() == translate("ui.downloads.row.pause_download")

    job.status = "Completed"
    row.update(job)
    trash_child = row.trash_btn.get_child()
    assert isinstance(trash_child, Gtk.Image)
    assert row.slot2_bin.get_child() is row.trash_btn
    assert trash_child.get_icon_name() == icons.REMOVE_ENTRY


def test_downloads_pane_split_ratio() -> None:
    from unittest.mock import MagicMock, patch

    from gi.repository import Gtk

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (0, 0)
    mock_manager.db.get_download_history.return_value = []

    with patch(
        "dunamodmanager.gui.downloads.pane.ModManager",
        return_value=mock_manager,
    ):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            assert isinstance(pane.paned, Gtk.Paned)
            assert pane.paned.get_resize_start_child() is True
            assert pane.paned.get_resize_end_child() is True

            # Test dynamic 50/50 split adjustment when paned bounds update
            with patch.object(pane.paned, "get_height", return_value=800):
                pane._on_paned_bounds_changed(pane.paned, None)
                assert pane.paned.get_position() == 400
                assert pane._user_adjusted_split is False

            # If user manually moves the split, automatic 50/50 resizing ceases
            with patch.object(pane.paned, "get_height", return_value=800):
                with patch.object(pane.paned, "get_position", return_value=250):
                    pane._on_paned_position_changed(pane.paned, None)
                    assert pane._user_adjusted_split is True

            # Now when height changes, position remains untouched
            with patch.object(pane.paned, "get_height", return_value=1000):
                pane._on_paned_bounds_changed(pane.paned, None)
                assert pane.paned.get_position() == 400
        finally:
            pane._on_destroy()


def test_downloads_pane_multi_game_same_mod_id_no_collision() -> None:
    from unittest.mock import MagicMock, patch

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (2, 2048)
    mock_manager.db.get_download_history.return_value = [
        {
            "game_id": "game_a",
            "mod_uid": "dd0e464f-2af5-57cd-be7a-d54139e3841a",
            "file_id": "100",
            "file_name": "test_framework.zip",
            "file_size": 1024,
            "title": "Test Framework A",
            "status": "Completed",
            "downloaded_timestamp": 1000,
        },
        {
            "game_id": "game_b",
            "mod_uid": "dd0e464f-2af5-57cd-be7a-d54139e3841a",
            "file_id": "100",
            "file_name": "test_framework.zip",
            "file_size": 1024,
            "title": "Test Framework B",
            "status": "Completed",
            "downloaded_timestamp": 900,
        },
    ]

    with patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            assert "game_a_dd0e464f-2af5-57cd-be7a-d54139e3841a_100" in pane.history_rows
            assert "game_b_dd0e464f-2af5-57cd-be7a-d54139e3841a_100" in pane.history_rows
            assert len(pane.history_rows) == 2

            # Verify both rows are distinct children in listbox
            children = []
            c = pane.history_listbox.get_first_child()
            while c:
                children.append(c)
                c = c.get_next_sibling()
            assert len(children) == 2
            assert children[0] is not children[1]
        finally:
            pane._on_destroy()


def test_downloads_pane_incremental_history_addition_and_bounding() -> None:
    from unittest.mock import MagicMock, patch

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (0, 0)
    mock_manager.db.get_download_history.return_value = []

    with patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            assert len(pane.history_rows) == 0

            # Rapidly add 55 items
            for i in range(55):
                job = DownloadJob(
                    game_domain="test_game",
                    mod_uid=uid(f"mod_{i}"),
                    file_id=f"file_{i}",
                    url="",
                    title=f"Mod {i}",
                    status="Completed",
                    total_bytes=1000,
                )
                pane._add_completed_to_history(job)

            # Upper bound must be strictly enforced at 50
            assert len(pane.history_rows) == 50

            # Top item must be the most recently added item (mod_54)
            top_child = pane.history_listbox.get_first_child()
            assert top_child is not None
            assert top_child.title_lbl.get_text() == "Mod 54"

            # Listbox children count must equal 50
            count = 0
            c = pane.history_listbox.get_first_child()
            while c:
                count += 1
                c = c.get_next_sibling()
            assert count == 50
        finally:
            pane._on_destroy()


def test_downloads_pane_sleep_on_idle_polling() -> None:
    from unittest.mock import MagicMock, patch

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (0, 0)
    mock_manager.db.get_download_history.return_value = []

    with patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.stop_polling()
            pane.reload_history()
            # When queue is empty, _on_poll must return False and clear the timer ID
            with patch.object(pane, "update_ui", return_value=False):
                pane._poll_source_id = 123
                res = pane._on_poll()
                assert res is False
                assert pane._poll_source_id == 0

            # When queue has active items, _on_poll must return True and keep the real timer active
            pane.start_polling()
            active_source_id = pane._poll_source_id
            assert active_source_id > 0
            with patch.object(pane, "update_ui", return_value=True):
                res = pane._on_poll()
                assert res is True
                assert pane._poll_source_id == active_source_id
        finally:
            pane._on_destroy()


def test_downloads_pane_consecutive_reloads_do_not_drop_rows() -> None:
    from unittest.mock import MagicMock, patch

    from dunamodmanager.gui.downloads import DownloadsPane

    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (3, 3000)
    mock_manager.db.get_download_history.return_value = [
        {
            "game_id": "game_1",
            "mod_uid": "c0db8ea4-786b-511d-bb01-fe280391f2c4",
            "file_id": "f_1",
            "file_name": "mod1.zip",
            "file_size": 1000,
            "title": "Mod 1",
            "status": "Completed",
            "downloaded_timestamp": 100,
        },
        {
            "game_id": "game_2",
            "mod_uid": "08d053d9-4927-500d-8368-82396927bf0e",
            "file_id": "f_2",
            "file_name": "mod2.zip",
            "file_size": 1000,
            "title": "Mod 2",
            "status": "Completed",
            "downloaded_timestamp": 90,
        },
        {
            "game_id": "game_3",
            "mod_uid": "7622fb90-cfdf-5452-8659-c0d2e268b3b0",
            "file_id": "f_3",
            "file_name": "mod3.zip",
            "file_size": 1000,
            "title": "Mod 3",
            "status": "Completed",
            "downloaded_timestamp": 80,
        },
    ]

    with patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            assert len(pane.history_rows) == 3

            # Call reload_history multiple times consecutively
            for _ in range(5):
                pane.reload_history()
                assert len(pane.history_rows) == 3

                count = 0
                c = pane.history_listbox.get_first_child()
                while c:
                    count += 1
                    c = c.get_next_sibling()
                assert count == 3
        finally:
            pane._on_destroy()


def test_download_row_history_retry_preserves_nexus_source_and_sanitizes_errors(tmp_path) -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from dunamodmanager.core.models import ModSourceType
    from dunamodmanager.gui.downloads import DownloadsPane

    mod_uid = uid("retry_history_mod")
    mock_manager = MagicMock()
    mock_manager.db.get_download_history_stats.return_value = (1, 1024)
    mock_manager.db.get_download_history.return_value = [
        {
            "game_id": "test_game",
            "mod_uid": mod_uid,
            "file_id": "42",
            "file_name": "archive.zip",
            "file_size": 1024,
            "title": "Retryable Mod",
            "status": "Error",
            "downloaded_timestamp": 1000,
        }
    ]
    mock_manager.get_api_key.return_value = "INERT_API_KEY"
    mock_manager.config.get_game_download_dir.return_value = tmp_path
    mock_manager.get_mod_identity.return_value = SimpleNamespace(
        game_domain="test_game",
        mod_uid=mod_uid,
        source=ModSourceType.NEXUS,
        provider_mod_id="777",
    )

    with (
        patch("dunamodmanager.gui.downloads.pane.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.downloads.row.run_in_background",
            side_effect=lambda task, ok=None, err=None: ok(task()) if ok else task(),
        ),
        patch("dunamodmanager.gui.downloads.row.downloader") as mock_dl,
        patch("dunamodmanager.core.api.nexus_client") as mock_nexus,
    ):
        pane = DownloadsPane(manager=mock_manager)
        try:
            pane.reload_history()
            row = pane.history_rows[f"test_game_{mod_uid}_42"]
            assert row.job.reference is None

            # Unauthorized host returned by provider must be rejected before retry_job
            mock_nexus.get_download_link.return_value = [
                {"URI": "https://untrusted.example/archive.zip?key=SECRET_TOKEN"}
            ]
            row._on_retry_clicked(row.retry_btn)
            mock_dl.retry_job.assert_not_called()
            assert row.job.source == ModSourceType.NEXUS
            assert row.job.download_dir == tmp_path
            assert "SECRET_TOKEN" not in (row.status_lbl.get_tooltip_text() or "")

            # Authorized Nexus CDN host proceeds with Nexus provider reference intact
            valid_url = "https://cf-files.nexusmods.com/cdn/1/archive.zip?md5=abc&expires=999"
            mock_nexus.get_download_link.return_value = [{"URI": valid_url}]
            row._on_retry_clicked(row.retry_btn)
            mock_dl.retry_job.assert_called_once_with(row.job)
            assert row.job.source == ModSourceType.NEXUS
            assert row.job.reference is not None
            assert row.job.reference.provider_mod_id == "777"
            assert row.job.url == valid_url
        finally:
            pane._on_destroy()


def test_retry_admission_runs_off_main_thread_and_preserves_deferred_completion(
    tmp_path, monkeypatch
):
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    from dunamodmanager.core.downloader import DownloadManager
    from dunamodmanager.core.events import DownloadCompleted, event_bus
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.gui.downloads import row as row_module
    from tests.async_helpers import wait_until

    main_thread = threading.get_ident()
    admissions = []
    successes = []
    completions = []
    manager = DownloadManager(max_concurrent=0)
    monkeypatch.setattr(row_module, "downloader", manager)

    def accepted(job):
        admissions.append(threading.get_ident())
        job.deferred_information = True

    job = DownloadJob(
        game_domain="test_game",
        mod_uid=uid("deferred_retry"),
        file_id="42",
        url="https://cf-files.nexusmods.com/archive.zip",
        title="Sample Mod",
        status="Error",
        error_msg="Interrupted",
        database=Mock(),
        download_dir=tmp_path,
        reference=ProviderModReference("test_game", ModSourceType.NEXUS, "101"),
        on_accepted=accepted,
    )
    row = DownloadRow(
        job,
        get_manager=lambda: SimpleNamespace(),
        on_retry_succeeded=lambda: successes.append(threading.get_ident()),
    )
    unsubscribe = event_bus.subscribe(DownloadCompleted, completions.append)
    try:
        row.retry_btn.emit("clicked")
        wait_until(lambda: bool(successes))
        assert admissions and admissions[0] != main_thread
        assert successes == [main_thread]
        assert job.status == "Queued"
        assert job.error_msg == ""
        assert job in manager.get_jobs()
        assert row.retry_btn.get_sensitive()
        assert job.on_complete is not None
        job.file_path = tmp_path / "archive.zip"
        job.on_complete(job)
        assert len(completions) == 1
        assert completions[0].mod_uid == job.mod_uid
        assert completions[0].deferred_information is True
    finally:
        unsubscribe()
        row.run_dispose()
        manager.shutdown()


def test_download_row_displays_allocated_file_path_name(tmp_path) -> None:
    allocated = tmp_path / "archive-0123456789abcdef0123.zip"
    job = DownloadJob(
        game_domain="test_game",
        mod_uid=uid("allocated_name_mod"),
        file_id="99",
        url="https://cf-files.nexusmods.com/cdn/1/archive.zip",
        title="Allocated Mod",
        status="Downloading",
        expected_filename="archive.zip",
    )
    row = DownloadRow(job)
    assert row.file_lbl.get_text() == "• archive.zip"

    job.file_path = allocated
    job.status = "Completed"
    row.update(job)
    assert row.file_lbl.get_text() == f"• {allocated.name}"
    assert row.file_lbl.get_tooltip_text() == allocated.name


def test_downloads_pane_fetch_timer_lifecycle_and_row_pending_init() -> None:
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from gi.repository import Gtk

    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.downloads import DownloadsPane
    from tests.async_helpers import wait_until

    queued_uid = uid("queued_pending_mod")
    history_uid = uid("history_pending_mod")
    portions_map = {
        ("test_game", queued_uid): frozenset({"metadata"}),
        ("test_game", history_uid): frozenset({"requirements"}),
    }

    class FakeQueue:
        def snapshot(self):
            return SimpleNamespace(
                pending=1,
                active=0,
                completed=0,
                failed=0,
                paused=False,
                remaining_seconds=30,
                status="collecting",
            )

        def portions(self, game: str, mod_uid: str) -> frozenset[str]:
            return portions_map.get((game, mod_uid), frozenset())

    mock_manager = MagicMock()
    mock_manager.nexus_fetch_queue = FakeQueue()
    mock_manager.db.get_download_history_stats.return_value = (1, 1024)
    mock_manager.db.get_download_history.return_value = [
        {
            "game_id": "test_game",
            "mod_uid": history_uid,
            "file_id": "901",
            "file_name": "history_mod.zip",
            "file_size": 1024,
            "title": "History Mod",
            "status": "Completed",
            "downloaded_timestamp": 1000,
        }
    ]
    active_job = DownloadJob(
        game_domain="test_game",
        mod_uid=queued_uid,
        file_id="902",
        url="https://example.com/queued.zip",
        title="Queued Mod",
        status="Downloading",
    )

    pane = DownloadsPane(manager=mock_manager)
    window = Gtk.Window()
    window.set_child(pane)
    try:
        # Unmapped pane must not start the 1s fetch timer
        assert pane._fetch_timer_id == 0

        with patch("dunamodmanager.gui.downloads.pane.downloader") as mock_dl:
            mock_dl.get_jobs.return_value = [active_job]
            mock_dl.get_total_speed.return_value = 0.0
            pane.update_ui()
            pane.reload_history()

        q_row = pane.queue_rows[f"test_game_{queued_uid}_902"]
        h_row = pane.history_rows[f"test_game_{history_uid}_901"]
        assert q_row.information_pending_lbl.get_visible() is True
        assert q_row.information_pending_lbl.get_text() == translate(
            "ui.downloads.fetch_queue.metadata_pending"
        )
        assert h_row.information_pending_lbl.get_visible() is True
        assert h_row.information_pending_lbl.get_text() == translate(
            "ui.downloads.fetch_queue.requirements_pending"
        )

        # Mapping refreshes immediately and enables the 1s timer; unmapping stops it
        with patch("dunamodmanager.gui.downloads.pane.downloader") as mock_dl:
            mock_dl.get_jobs.return_value = []
            Gtk.Widget.set_visible(window, True)
            wait_until(pane.get_mapped)
            assert pane._fetch_timer_id > 0
            assert pane.fetch_banner.get_visible() is True

        Gtk.Widget.set_visible(window, False)
        wait_until(lambda: not pane.get_mapped())
        assert pane._fetch_timer_id == 0

        with patch("dunamodmanager.gui.downloads.pane.downloader") as mock_dl:
            mock_dl.get_jobs.return_value = []
            Gtk.Widget.set_visible(window, True)
            wait_until(pane.get_mapped)
            assert pane._fetch_timer_id > 0

        pane.stop_polling()
        assert pane._fetch_timer_id == 0
    finally:
        pane._on_destroy()
        assert pane.fetch_banner._closed is True
        assert pane._fetch_timer_id == 0
        window.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
