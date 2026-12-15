"""Unit and boundary tests for desktop protocol handler routing and owner probe."""

from __future__ import annotations

from argparse import Namespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.cli.desktop import (
    dispatch_protocol_url,
    is_remote_app_active,
    launch,
)


def test_is_remote_app_active_probe_true() -> None:
    mock_bus = MagicMock()
    mock_variant = MagicMock()
    mock_variant.unpack.return_value = (True,)
    mock_bus.call_sync.return_value = mock_variant

    with (
        patch("gi.repository.Gio.bus_get_sync", return_value=mock_bus),
        patch("gi.repository.Gio.DBusCallFlags") as mock_flags,
    ):
        mock_flags.NO_AUTO_START = 1
        active = is_remote_app_active("com.github.dunarand.dunamodmanager")
        assert active is True
        mock_bus.call_sync.assert_called_once()
        args = mock_bus.call_sync.call_args[0]
        assert args[0] == "org.freedesktop.DBus"
        assert args[1] == "/org/freedesktop/DBus"
        assert args[2] == "org.freedesktop.DBus"
        assert args[3] == "NameHasOwner"
        assert args[6] == 1  # NO_AUTO_START


def test_is_remote_app_active_probe_false() -> None:
    mock_bus = MagicMock()
    mock_variant = MagicMock()
    mock_variant.unpack.return_value = (False,)
    mock_bus.call_sync.return_value = mock_variant

    with patch("gi.repository.Gio.bus_get_sync", return_value=mock_bus):
        active = is_remote_app_active("com.github.dunarand.dunamodmanager")
        assert active is False


def test_is_remote_app_active_exception_resilience() -> None:
    with patch("gi.repository.Gio.bus_get_sync", side_effect=RuntimeError("No D-Bus daemon")):
        assert is_remote_app_active() is False


def test_dispatch_protocol_url_forward_to_active_gui() -> None:
    with (
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=True),
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=0) as mock_forward,
        patch("dunamodmanager.cli.desktop._launch_gui") as mock_launch,
    ):
        status = dispatch_protocol_url("nxm://test_game/mods/10/files/20?key=k&expires=100")
        assert status == 0
        mock_forward.assert_called_once_with("nxm://test_game/mods/10/files/20?key=k&expires=100")
        mock_launch.assert_not_called()


def test_dispatch_protocol_url_launches_gui_when_remote_not_active() -> None:
    with (
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=False),
        patch("dunamodmanager.cli.desktop.forward_to_remote_app") as mock_forward,
        patch("dunamodmanager.cli.desktop._launch_gui", return_value=0) as mock_launch,
    ):
        status = dispatch_protocol_url("nxm://test_game/mods/10/files/20?key=k&expires=100")
        assert status == 0
        mock_forward.assert_not_called()
        mock_launch.assert_called_once_with(
            "nxm://test_game/mods/10/files/20?key=k&expires=100",
            verbose=False,
            gapplication_service=False,
        )


def test_dispatch_protocol_url_falls_back_to_launch_when_forward_returns_none() -> None:
    with (
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=True),
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=None),
        patch("dunamodmanager.cli.desktop._launch_gui", return_value=0) as mock_launch,
    ):
        status = dispatch_protocol_url("nxm://test_game/mods/10/files/20?key=k&expires=100")
        assert status == 0
        mock_launch.assert_called_once_with(
            "nxm://test_game/mods/10/files/20?key=k&expires=100",
            verbose=False,
            gapplication_service=False,
        )


def test_launch_focus_mod_always_gui() -> None:
    args = Namespace(
        focus_mod="mod_123",
        protocol_url=None,
        verbose=False,
        gapplication_service=False,
    )

    with (
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=None),
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=False),
        patch("dunamodmanager.cli.desktop._launch_gui", return_value=0) as mock_gui,
        patch("dunamodmanager.cli.desktop.dispatch_protocol_url") as mock_dispatch,
    ):
        status = launch(args)
        assert status == 0
        mock_gui.assert_called_once()
        mock_dispatch.assert_not_called()


def test_launch_bare_gui_always_gui() -> None:
    args = Namespace(
        focus_mod=None,
        protocol_url=None,
        verbose=False,
        gapplication_service=False,
    )

    with (
        patch("dunamodmanager.cli.desktop.forward_to_remote_app", return_value=None),
        patch("dunamodmanager.cli.desktop.is_remote_app_active", return_value=False),
        patch("dunamodmanager.cli.desktop._launch_gui", return_value=0) as mock_gui,
        patch("dunamodmanager.cli.desktop.dispatch_protocol_url") as mock_dispatch,
    ):
        status = launch(args)
        assert status == 0
        mock_gui.assert_called_once()
        mock_dispatch.assert_not_called()


def test_launch_with_protocol_url_routes_to_dispatch() -> None:
    args = Namespace(
        focus_mod=None,
        protocol_url="nxm://test_game/mods/1/files/2",
        verbose=False,
        gapplication_service=False,
    )

    with (
        patch("dunamodmanager.cli.desktop.dispatch_protocol_url", return_value=0) as mock_dispatch,
        patch("dunamodmanager.cli.desktop._launch_gui") as mock_gui,
    ):
        status = launch(args)
        assert status == 0
        mock_dispatch.assert_called_once_with(
            "nxm://test_game/mods/1/files/2",
            verbose=False,
            gapplication_service=False,
        )
        mock_gui.assert_not_called()


def test_protocol_url_does_not_hijack_sigterm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Invoking a protocol URL does not install CLI _terminate SIGTERM handler."""
    import signal

    from dunamodmanager.cli import _run, _terminate

    original_handler = signal.getsignal(signal.SIGTERM)
    captured_handler = None

    def fake_launch(args):
        nonlocal captured_handler
        captured_handler = signal.getsignal(signal.SIGTERM)
        return 0

    monkeypatch.setattr("dunamodmanager.cli.desktop.launch", fake_launch)
    status = _run(["nxm://testgame/mods/1/files/2"])
    assert status == 0
    assert captured_handler is not _terminate
    assert captured_handler == original_handler
