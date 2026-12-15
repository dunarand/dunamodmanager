from unittest.mock import MagicMock

from gi.repository import GLib  # type: ignore

from dunamodmanager.gui.library_pane.batch_progress import BatchProgressWidget, TaskProgressRow
from dunamodmanager.gui.main_window import MainWindow
from tests.async_helpers import find_widgets, wait_until


def test_multi_batch_progress_concurrent_tasks() -> None:
    def _drain_glib(max_iterations: int = 50) -> None:
        ctx = GLib.MainContext.default()
        count = 0
        while ctx.pending() and count < max_iterations:
            ctx.iteration(False)
            count += 1

    bp = BatchProgressWidget()
    try:
        bp.stop_downloads_monitor()

        # Initially closed
        assert bp.get_reveal_child() is False

        cancel_mock1 = MagicMock()
        cancel_mock2 = MagicMock()

        # Start two concurrent tasks
        bp.start_task("updates", "Checking updates...", total=10, on_cancel=cancel_mock1)
        bp.start_task("staging", "Staging mods...", total=5, on_cancel=cancel_mock2)
        _drain_glib()

        assert bp.get_reveal_child() is True
        task_updates, task_staging = find_widgets(bp, TaskProgressRow)

        assert task_updates.status_label.get_text() == "Checking updates..."
        assert task_updates.counter_label.get_text() == "0/10"
        assert task_staging.status_label.get_text() == "Staging mods..."
        assert task_staging.counter_label.get_text() == "0/5"

        # Verify cancel buttons are visible
        assert task_updates.cancel_btn.get_visible() is True
        assert task_staging.cancel_btn.get_visible() is True

        # Update independent progress
        bp.update_task("updates", 4, 10, "Mod 4")
        bp.update_task("staging", 2, 5, "Mod 2")
        _drain_glib()

        assert task_updates.counter_label.get_text() == "4/10"
        assert abs(task_updates.progress_bar.get_fraction() - 0.4) < 0.01
        assert task_updates.item_label.get_text() == "Mod 4"

        assert task_staging.counter_label.get_text() == "2/5"
        assert abs(task_staging.progress_bar.get_fraction() - 0.4) < 0.01
        assert task_staging.item_label.get_text() == "Mod 2"

        # Test cancellation click
        task_updates.cancel_btn.emit("clicked")
        cancel_mock1.assert_called_once()
        assert task_updates.cancel_btn.get_sensitive() is False
        assert task_updates.item_label.get_text() in ("Cancelling…", "Cancelling...")

        # Finish updates task
        bp.finish_task("updates", "Cancelled")
        _drain_glib()
        assert task_updates.item_label.get_text() == "Cancelled"
        assert task_updates._hide_timer_id is not None

        # Remove updates task directly
        bp.remove_task("updates")
        _drain_glib()
        assert find_widgets(bp, TaskProgressRow) == [task_staging]
        assert bp.get_reveal_child() is True

        # Remove staging task
        bp.remove_task("staging")
        _drain_glib()
        assert not find_widgets(bp, TaskProgressRow)
        assert bp.get_reveal_child() is False
    finally:
        bp._on_destroy()


def test_main_window_batch_task_delegation(test_plugin) -> None:
    """Window actions update the real sidebar progress widget."""
    win = MainWindow()
    progress = win.library_pane.batch_progress
    try:
        win.start_batch_task("task1", "Title", 10)
        wait_until(progress.get_reveal_child)
        (task,) = find_widgets(progress, TaskProgressRow)
        win.update_batch_task("task1", 5, 10, "item")
        wait_until(lambda: task.counter_label.get_text() == "5/10")
        assert task.item_label.get_text() == "item"
        win.finish_batch_task("task1", "Done")
        wait_until(lambda: task.item_label.get_text() == "Done")
        win.remove_batch_task("task1")
        assert not find_widgets(progress, TaskProgressRow)
        assert not progress.get_reveal_child()
    finally:
        win.destroy()
