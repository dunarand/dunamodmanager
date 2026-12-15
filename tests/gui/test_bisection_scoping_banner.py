"""Unit tests for BisectionScopingBanner and MainWindow scoping mode."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402  # type: ignore

from dunamodmanager.core.troubleshooting.constants import (  # noqa: E402
    TAG_ALWAYS_INCLUDE,
    TAG_NEVER_INCLUDE,
    TAG_SAVE_PREREQ,
)
from dunamodmanager.gui.components.troubleshooting.scoping_banner import (  # noqa: E402
    BisectionScopingBanner,
)


def test_bisection_scoping_banner_initial_state() -> None:
    """Test initial disabled state for action buttons when 0 items are selected."""
    on_pin = MagicMock()
    on_exclude = MagicMock()
    on_clear = MagicMock()
    on_done = MagicMock()

    banner = BisectionScopingBanner(
        on_pin=on_pin,
        on_exclude=on_exclude,
        on_clear=on_clear,
        on_done=on_done,
    )

    assert isinstance(banner, Gtk.Box)
    assert not banner.pin_btn.get_sensitive()
    assert not banner.exclude_btn.get_sensitive()
    assert not banner.clear_btn.get_sensitive()
    assert banner.done_btn.get_sensitive()
    assert not banner.status_label.get_text()


def test_bisection_scoping_banner_update_selection() -> None:
    """Test updating selection count toggles action button sensitivity and label."""
    banner = BisectionScopingBanner()

    banner.update_selection_count(5)
    assert banner.pin_btn.get_sensitive()
    assert banner.exclude_btn.get_sensitive()
    assert banner.clear_btn.get_sensitive()
    assert "(5 selected)" in banner.status_label.get_text()

    banner.update_selection_count(1)
    assert "(1 selected)" in banner.status_label.get_text()

    banner.update_selection_count(0)
    assert not banner.pin_btn.get_sensitive()
    assert not banner.exclude_btn.get_sensitive()
    assert not banner.clear_btn.get_sensitive()
    assert not banner.status_label.get_text()


def test_bisection_scoping_banner_callbacks() -> None:
    """Test clicking buttons triggers bound callbacks."""
    on_pin = MagicMock()
    on_exclude = MagicMock()
    on_clear = MagicMock()
    on_done = MagicMock()

    banner = BisectionScopingBanner(
        on_pin=on_pin,
        on_exclude=on_exclude,
        on_clear=on_clear,
        on_done=on_done,
    )

    banner.update_selection_count(2)

    banner.pin_btn.emit("clicked")
    on_pin.assert_called_once()

    banner.exclude_btn.emit("clicked")
    on_exclude.assert_called_once()

    banner.clear_btn.emit("clicked")
    on_clear.assert_called_once()

    banner.done_btn.emit("clicked")
    on_done.assert_called_once()


def test_main_window_scoping_mode_logic() -> None:
    """Test MainWindow scoping mode helper methods without rendering full window."""
    from dunamodmanager.gui.main_window import MainWindow

    # Instantiate mock MainWindow with necessary attributes
    win = MagicMock(spec=MainWindow)
    win.bisection_scoping_banner = BisectionScopingBanner()
    win.exit_bisection_scoping_mode = lambda: MainWindow.exit_bisection_scoping_mode(win)
    win.selection_model = MagicMock()
    win.selection_model.get_selection().get_size.return_value = 2
    win.stack = MagicMock()
    win.manager = MagicMock()
    win.active_game_id = "other_game"

    mock_mod1 = MagicMock()
    mock_mod1.mod_uid = "b6cc3ced-c898-5804-8ee6-4221d2a23247"
    mock_mod1.group_id = None
    mock_mod2 = MagicMock()
    mock_mod2.mod_uid = "ed7d6a70-d847-574c-b674-4cc3f3077f17"
    mock_mod2.group_id = None

    win._get_selected_mods.return_value = [mock_mod1, mock_mod2]
    win._subscriptions_cleaned = False

    def _sync_bg(task, on_success=None, on_error=None, **_kwargs):
        try:
            res = task()
        except Exception as err:
            if on_error:
                on_error(err)
        else:
            if on_success:
                on_success(res)

    with patch("dunamodmanager.gui.main_window.run_in_background", side_effect=_sync_bg):
        # Test enter_bisection_scoping_mode
        on_done = MagicMock()
        MainWindow.enter_bisection_scoping_mode(win, "other_game", on_done=on_done)
        assert win.bisection_scoping_banner.get_visible()
        assert win._bisection_scoping_game_id == "other_game"
        assert win._bisection_scoping_on_done is on_done

        # Test _on_scoping_pin_selected
        MainWindow._on_scoping_pin_selected(win)
        win.manager.add_mod_tags_batch.assert_called_with(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_ALWAYS_INCLUDE,
        )
        win.manager.remove_mod_tags_batch.assert_called_with(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_NEVER_INCLUDE,
        )
        win.update_multiple_mod_tags_in_place.assert_called()

        # Test _on_scoping_exclude_selected
        win.manager.reset_mock()
        MainWindow._on_scoping_exclude_selected(win)
        win.manager.add_mod_tags_batch.assert_called_with(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_NEVER_INCLUDE,
        )
        win.manager.remove_mod_tags_batch.assert_any_call(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_ALWAYS_INCLUDE,
        )
        win.manager.remove_mod_tags_batch.assert_any_call(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_SAVE_PREREQ,
        )

        # Test _on_scoping_clear_tags
        win.manager.reset_mock()
        MainWindow._on_scoping_clear_tags(win)
        win.manager.remove_mod_tags_batch.assert_any_call(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_ALWAYS_INCLUDE,
        )
        win.manager.remove_mod_tags_batch.assert_any_call(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_NEVER_INCLUDE,
        )
        win.manager.remove_mod_tags_batch.assert_any_call(
            "other_game",
            ["b6cc3ced-c898-5804-8ee6-4221d2a23247", "ed7d6a70-d847-574c-b674-4cc3f3077f17"],
            TAG_SAVE_PREREQ,
        )

        # Test _on_scoping_done
        MainWindow._on_scoping_done(win)
        assert not win.bisection_scoping_banner.get_visible()
        win.stack.set_visible_child_name.assert_called_with("troubleshoot")
        on_done.assert_called_once()


pytestmark = pytest.mark.usefixtures("test_plugin")
