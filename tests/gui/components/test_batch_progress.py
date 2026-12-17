from unittest.mock import MagicMock, patch

import pytest
from gi.repository import GLib  # type: ignore

from dunamodmanager.core.events import DependenciesUpdated, event_bus
from dunamodmanager.gui.library_pane.batch_progress import TaskProgressRow
from dunamodmanager.gui.main_window import MainWindow, ModItem
from tests.async_helpers import find_widgets


def test_batch_progress_widget_lifecycle() -> None:
    """Test start, update, and finish lifecycle of the sidebar batch progress widget."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    def _drain_glib(max_iterations: int = 50):
        ctx = GLib.MainContext.default()
        count = 0
        while ctx.pending() and count < max_iterations:
            ctx.iteration(False)
            count += 1

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()

        # Initially not revealed
        assert win.batch_progress.get_reveal_child() is False

        # Start batch progress
        win.start_batch_progress("Checking updates...", total=10)
        _drain_glib()
        assert win.batch_progress.get_reveal_child() is True
        (task,) = find_widgets(win.batch_progress, TaskProgressRow)
        assert task.status_label.get_text() == "Checking updates..."
        assert task.counter_label.get_text() == "0/10"
        assert task.progress_bar.get_fraction() == 0.0

        # Update batch progress
        win.update_batch_progress(5, 10, "Test Script Extender")
        _drain_glib()
        assert task.counter_label.get_text() == "5/10"
        assert abs(task.progress_bar.get_fraction() - 0.5) < 0.01
        assert task.item_label.get_text() == "Test Script Extender"

        # Finish batch progress
        win.finish_batch_progress("All mods up to date")
        _drain_glib()
        assert task.progress_bar.get_fraction() == 1.0
        assert task.item_label.get_text() == "All mods up to date"
        assert task._hide_timer_id is not None

        # Starting a new progress cancels pending hide timer
        win.start_batch_progress("Verifying deployments...", total=5)
        _drain_glib()
        (task2,) = find_widgets(win.batch_progress, TaskProgressRow)
        assert task2.status_label.get_text() == "Verifying deployments..."
        assert task2.counter_label.get_text() == "0/5"
        assert task2._hide_timer_id is None

        # Clean up
        win.destroy()


def test_missing_dependencies_filter_searchable_and_active(monkeypatch) -> None:
    """Test missing dependencies filter row exists, is searchable, and filters properly."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []
    mock_manager.get_tags.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        # The window fixture suppresses presentation; exercise these controls as visible.
        monkeypatch.setattr(win.filter_panel, "get_mapped", lambda: True)
        win.filter_panel.build_filter_panel_content()

        # Verify filter item row is registered with "missing dependencies" search keyword
        found_missing_dep_row = False
        for _row, search_key, _ in win.filter_panel._filter_item_rows:
            if "missing dependencies" in search_key:
                found_missing_dep_row = True
                assert "unsatisfied requirements" in search_key
                break
        assert found_missing_dep_row, (
            "Missing dependencies filter row was not registered in _filter_item_rows"
        )

        # Create test items
        item_ok = ModItem(
            mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
            source="nexus",
            provider_mod_id="101",
            title="Healthy Mod",
        )
        item_missing = ModItem(
            mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            source="nexus",
            provider_mod_id="102",
            title="Unsatisfied Mod",
        )

        win.filter_panel._cached_unsatisfied_ids = {"7de77ab8-a9ad-530a-a2d0-6818cd9293c6"}
        win.filter_panel.filter_unsatisfied_deps = True

        # Test filter_mod_func logic
        assert win.filter_panel.filter_mod_func(item_missing) is True
        assert win.filter_panel.filter_mod_func(item_ok) is False

        # Disable filter
        win.filter_panel.filter_unsatisfied_deps = False
        assert win.filter_panel.filter_mod_func(item_ok) is True
        assert win.filter_panel.filter_mod_func(item_missing) is True

        # Clean up
        win.destroy()


def test_dependencies_updated_event_refreshes_unsatisfied_cache() -> None:
    """Test DependenciesUpdated event bus publication calls _refresh_unsatisfied_ids."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.get_local_mods.return_value = []

    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            with patch.object(win, "_refresh_unsatisfied_ids") as mock_refresh:
                event_bus.publish(
                    DependenciesUpdated(
                        game_id="test_game", mod_uid="728820b3-46b9-57c8-9af0-0ebfc9ff5610"
                    )
                )
                from tests.async_helpers import wait_until

                wait_until(lambda: mock_refresh.called)
                mock_refresh.assert_called_once_with()
        finally:
            win.destroy()


def test_task_progress_row_downloads_keyboard_focusable_and_activatable() -> None:
    """Downloads TaskProgressRow is focusable and navigates to Downloads on Enter/Space."""
    from gi.repository import Gdk, Gtk

    mock_win = MagicMock()
    parent_widget = MagicMock()
    parent_widget.window = mock_win

    row = TaskProgressRow(
        task_id="downloads",
        title="Downloading",
        total=100,
        on_cancel=MagicMock(),
        parent_widget=parent_widget,
    )
    assert row.get_focusable() is True
    assert row.get_accessible_role() == Gtk.AccessibleRole.BUTTON

    # Enter activates navigation to downloads
    assert row._on_row_key_pressed(MagicMock(), Gdk.KEY_Return, 0, Gdk.ModifierType(0)) is True
    mock_win.navigation.switch_to_downloads.assert_called_once()

    # Space also activates when cancel button does not hold focus
    mock_win.navigation.switch_to_downloads.reset_mock()
    assert row._on_row_key_pressed(MagicMock(), Gdk.KEY_space, 0, Gdk.ModifierType(0)) is True
    mock_win.navigation.switch_to_downloads.assert_called_once()

    # Does not intercept keys when cancel button has focus
    mock_win.navigation.switch_to_downloads.reset_mock()
    with patch.object(row.cancel_btn, "has_focus", return_value=True):
        assert row._on_row_key_pressed(MagicMock(), Gdk.KEY_space, 0, Gdk.ModifierType(0)) is False
    mock_win.navigation.switch_to_downloads.assert_not_called()

    row.stop_pulsing()


def test_batch_progress_restart_invalidates_stale_hide_timer(monkeypatch) -> None:
    """Restarting a task prevents a stale auto-hide timer from removing the new run."""
    from dunamodmanager.gui.library_pane.batch_progress import BatchProgressWidget

    hide_callbacks: list[object] = []
    monkeypatch.setattr(GLib, "idle_add", lambda fn, *args: fn(*args) or 1)
    monkeypatch.setattr(
        GLib,
        "timeout_add_seconds",
        lambda _sec, fn, *args: hide_callbacks.append(fn) or len(hide_callbacks),
    )
    monkeypatch.setattr(GLib, "source_remove", lambda _sid: True)

    widget = BatchProgressWidget(window=MagicMock())
    try:
        widget.start_task("sync", "First run", total=2)
        widget.finish_task("sync", "Done", hide_delay_sec=3)
        assert len(hide_callbacks) == 1
        stale_hide = hide_callbacks[0]
        assert callable(stale_hide)

        # Restart the same task id before the stale hide timer fires.
        widget.start_task("sync", "Second run", total=4)
        assert "sync" in widget._tasks

        # Firing the stale hide timer must not remove the restarted run.
        stale_hide()
        assert "sync" in widget._tasks
        assert widget._tasks["sync"].title == "Second run"
    finally:
        widget._on_destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
