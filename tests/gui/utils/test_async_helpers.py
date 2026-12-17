"""Behavioral tests for async_helpers background task dispatching and safety."""

import threading
from unittest.mock import MagicMock, patch

from dunamodmanager.gui.utils.async_helpers import run_in_background


def test_run_in_background_safe_success_returns_false() -> None:
    """run_in_background schedules an idle callback returning False even if on_success is truthy."""
    captured_cbs = []
    done_event = threading.Event()

    def mock_idle_add(cb, *args):
        captured_cbs.append(cb)
        done_event.set()
        return 1

    on_success = MagicMock(return_value={"status": "ok", "items": [1, 2, 3]})

    with patch("gi.repository.GLib.idle_add", side_effect=mock_idle_add):
        run_in_background(lambda: "success_result", on_success=on_success)
        assert done_event.wait(timeout=10.0)

    assert len(captured_cbs) == 1
    res = captured_cbs[0]()
    assert res is False
    on_success.assert_called_once_with("success_result")


def test_run_in_background_safe_error_returns_false() -> None:
    """run_in_background schedules an idle callback returning False even if on_error is True."""
    captured_cbs = []
    done_event = threading.Event()

    def mock_idle_add(cb, *args):
        captured_cbs.append(cb)
        done_event.set()
        return 1

    on_error = MagicMock(return_value=True)

    def _failing_task():
        raise ValueError("simulated test failure")

    with patch("gi.repository.GLib.idle_add", side_effect=mock_idle_add):
        run_in_background(_failing_task, on_error=on_error)
        assert done_event.wait(timeout=10.0)

    assert len(captured_cbs) == 1
    res = captured_cbs[0]()
    assert res is False
    on_error.assert_called_once()
    assert isinstance(on_error.call_args[0][0], ValueError)
