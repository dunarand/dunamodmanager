# pyright: reportAttributeAccessIssue=false
"""Unit tests for desktop integration helpers:
open_path, reveal_in_file_manager, launch_game_process.
"""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

from dunamodmanager.gui.utils.desktop import (
    launch_game_process,
    open_path,
    open_url,
    reveal_in_file_manager,
    show_in_file_manager,
)


def test_open_path_empty() -> None:
    """Verify open_path returns early and does not call subprocess for empty string."""
    with patch("subprocess.Popen") as mock_popen:
        open_path("")
        mock_popen.assert_not_called()


def test_open_path_success(tmp_path: Path) -> None:
    """Verify open_path spawns xdg-open with string or Path targets."""
    target_dir = tmp_path / "game_directory"
    with patch("subprocess.Popen") as mock_popen:
        open_path(target_dir)
        mock_popen.assert_called_once_with(["xdg-open", str(target_dir)])

    with patch("subprocess.Popen") as mock_popen:
        open_path(str(target_dir))
        mock_popen.assert_called_once_with(["xdg-open", str(target_dir)])


def test_open_path_os_error_logged(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Verify open_path catches OSError and logs error message."""
    target = tmp_path / "crash_dump"
    with (
        patch("subprocess.Popen", side_effect=OSError("Exec format error")),
        caplog.at_level(logging.ERROR),
    ):
        open_path(target)
        assert f"Failed to open path '{target}'" in caplog.text


def test_open_url_empty() -> None:
    """Verify open_url returns early when URL is empty."""
    with patch("subprocess.Popen") as mock_popen:
        open_url("")
        mock_popen.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/handler.desktop",
        "steam://run/123",
        "nxm://test_game/mods/1/files/2",
        "ror2mm://v1/install/example.com/package/1/",
        "javascript:alert(1)",
        "data:text/html,payload",
        "mailto:user@example.com",
        "/tmp/handler.desktop",
        "//example.com/page",
        "--help",
        "https:///missing-host",
        "https://[broken",
        "https://example.com:invalid/",
        "https://example.com:99999/",
        " https://example.com",
        "https://example.com/\nfile:///tmp/handler",
    ],
)
def test_open_url_rejects_non_web_or_malformed_links(url: str) -> None:
    with patch("subprocess.Popen") as launch:
        open_url(url)
    launch.assert_not_called()


@pytest.mark.parametrize("url", ["http://example.com/docs", "HTTPS://example.com/docs?q=1#section"])
def test_open_url_preserves_web_links(url: str) -> None:
    with patch("subprocess.Popen") as launch:
        open_url(url)
    launch.assert_called_once_with(["xdg-open", url])


def test_open_url_success() -> None:
    """Verify open_url spawns xdg-open with specified URL."""
    url = "https://example.com/mods"
    with patch("subprocess.Popen") as mock_popen:
        open_url(url)
        mock_popen.assert_called_once_with(["xdg-open", url])


def test_open_url_error_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Verify open_url catches exception and logs error message."""
    url = "https://example.com/broken"
    with (
        patch("subprocess.Popen", side_effect=RuntimeError("Subprocess spawn failed")),
        caplog.at_level(logging.ERROR),
    ):
        open_url(url)
        assert f"Failed to open URL '{url}'" in caplog.text


def test_reveal_in_file_manager_empty() -> None:
    """Verify reveal_in_file_manager returns early when path is empty."""
    with patch("subprocess.Popen") as mock_popen:
        reveal_in_file_manager("")
        mock_popen.assert_not_called()


@pytest.fixture
def run_desktop_tasks_inline(monkeypatch: pytest.MonkeyPatch) -> None:
    def run_inline(task, on_success, _on_error):
        on_success(task())

    monkeypatch.setattr("dunamodmanager.gui.utils.async_helpers.run_in_background", run_inline)


def test_reveal_in_file_manager_uses_gtk_file_launcher(tmp_path: Path) -> None:
    """Verify reveal_in_file_manager delegates non-blockingly to Gtk.FileLauncher."""
    test_file = tmp_path / "target_mod.zip"
    test_file.touch()

    mock_launcher = MagicMock()
    with (
        patch("gi.repository.Gtk.FileLauncher.new", return_value=mock_launcher) as mock_new,
        patch("gi.repository.Gio.bus_get") as mock_bus_get,
        patch("gi.require_version", wraps=gi.require_version) as require_version,
    ):
        reveal_in_file_manager(test_file)

        require_version.assert_called_once_with("Gtk", "4.0")
        mock_new.assert_called_once()
        mock_launcher.open_containing_folder.assert_called_once()
        parent_arg, cancellable_arg, callback = mock_launcher.open_containing_folder.call_args.args
        assert parent_arg is None
        assert cancellable_arg is None
        callback(mock_launcher, MagicMock())
        mock_launcher.open_containing_folder_finish.assert_called_once()
        mock_bus_get.assert_not_called()


@pytest.mark.usefixtures("run_desktop_tasks_inline")
def test_reveal_in_file_manager_falls_back_to_async_dbus_then_open_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify FileLauncher failure falls back to async DBus and then open_path."""
    from gi.repository import GLib, Gtk

    monkeypatch.chdir(tmp_path)
    test_file = Path("nested") / "target mod.zip"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.touch()
    link = Path("linked_mod.zip")
    link.symlink_to(test_file)

    mock_launcher = MagicMock()
    mock_launcher.open_containing_folder_finish.side_effect = GLib.Error.new_literal(
        Gtk.dialog_error_quark(), "Portal unavailable", int(Gtk.DialogError.FAILED)
    )
    mock_bus = MagicMock()
    mock_bus.call_finish.side_effect = GLib.Error("FileManager1 unavailable")

    with (
        patch("gi.repository.Gtk.FileLauncher.new", return_value=mock_launcher),
        patch("gi.repository.Gio.bus_get") as mock_bus_get,
        patch("gi.repository.Gio.bus_get_finish", return_value=mock_bus),
        patch("dunamodmanager.gui.utils.desktop.open_path") as mock_open_path,
    ):
        reveal_in_file_manager(link)
        launcher_cb = mock_launcher.open_containing_folder.call_args.args[2]
        launcher_cb(mock_launcher, MagicMock())

        mock_bus_get.assert_called_once()
        bus_cb = mock_bus_get.call_args.args[2]
        bus_cb(None, MagicMock())

        mock_bus.call.assert_called_once()
        call_args = mock_bus.call.call_args.args
        assert call_args[0] == "org.freedesktop.FileManager1"
        assert call_args[3] == "ShowItems"
        assert call_args[4].unpack() == ([test_file.resolve().as_uri()], "")
        dbus_cb = call_args[9]
        dbus_cb(mock_bus, MagicMock())

        mock_open_path.assert_called_once_with(link.parent)


@pytest.mark.parametrize(
    "domain, reason", [("gio", "CANCELLED"), ("gtk", "CANCELLED"), ("gtk", "DISMISSED")]
)
def test_reveal_in_file_manager_cancelled_does_not_fallback(
    tmp_path: Path, domain: str, reason: str
) -> None:
    """Verify user cancellation of FileLauncher does not trigger DBus or xdg-open fallback."""
    from gi.repository import Gio, GLib, Gtk

    test_dir = tmp_path / "target_folder"
    test_dir.mkdir(parents=True, exist_ok=True)

    mock_launcher = MagicMock()
    quark, error_type = (
        (Gio.io_error_quark(), Gio.IOErrorEnum)
        if domain == "gio"
        else (Gtk.dialog_error_quark(), Gtk.DialogError)
    )
    cancelled = GLib.Error.new_literal(quark, "Cancelled", int(getattr(error_type, reason)))
    mock_launcher.open_containing_folder_finish.side_effect = cancelled

    with (
        patch("gi.repository.Gtk.FileLauncher.new", return_value=mock_launcher),
        patch("dunamodmanager.gui.utils.desktop._reveal_via_dbus_async") as mock_dbus,
        patch("dunamodmanager.gui.utils.desktop.open_path") as mock_open_path,
    ):
        reveal_in_file_manager(test_dir)
        launcher_cb = mock_launcher.open_containing_folder.call_args.args[2]
        launcher_cb(mock_launcher, MagicMock())
        mock_dbus.assert_not_called()
        mock_open_path.assert_not_called()


@pytest.mark.usefixtures("run_desktop_tasks_inline")
def test_reveal_in_file_manager_directory_fallback_opens_directory(tmp_path: Path) -> None:
    """Verify fallback opens the directory itself with open_path when target is a directory."""
    test_dir = tmp_path / "target_folder"
    test_dir.mkdir(parents=True, exist_ok=True)

    with (
        patch("gi.repository.Gtk.FileLauncher.new", side_effect=RuntimeError("no display")),
        patch("gi.repository.Gio.bus_get", side_effect=RuntimeError("no session bus")),
        patch("dunamodmanager.gui.utils.desktop.open_path") as mock_open_path,
    ):
        reveal_in_file_manager(test_dir)
        mock_open_path.assert_called_once_with(test_dir)


def test_show_in_file_manager_is_alias() -> None:
    """Verify show_in_file_manager references reveal_in_file_manager."""
    assert show_in_file_manager is reveal_in_file_manager


def test_launch_game_process_empty_command(caplog: pytest.LogCaptureFixture) -> None:
    """Verify launch_game_process rejects empty commands and logs a warning."""
    with caplog.at_level(logging.WARNING):
        result = launch_game_process([])
        assert result is None
        assert "Attempted to launch empty game command" in caplog.text


def test_launch_game_process_success() -> None:
    """Verify launch_game_process executes command and returns Popen instance."""
    mock_process = MagicMock(pid=12345)
    command = ["/usr/bin/game_binary", "--launch-option"]

    with patch("subprocess.Popen", return_value=mock_process) as mock_popen:
        proc = launch_game_process(command)
        assert proc is mock_process
        mock_popen.assert_called_once_with(command)


def test_launch_game_process_file_not_found(caplog: pytest.LogCaptureFixture) -> None:
    """Verify launch_game_process handles FileNotFoundError and returns None."""
    command = ["/usr/bin/missing_game"]
    with (
        patch("subprocess.Popen", side_effect=FileNotFoundError("No such file or directory")),
        caplog.at_level(logging.ERROR),
    ):
        proc = launch_game_process(command)
        assert proc is None
        assert "Failed to launch game process" in caplog.text


def test_launch_game_process_generic_exception(caplog: pytest.LogCaptureFixture) -> None:
    """Verify launch_game_process handles generic exception and returns None."""
    command = ["/usr/bin/denied_game"]
    with (
        patch("subprocess.Popen", side_effect=PermissionError("Permission denied")),
        caplog.at_level(logging.ERROR),
    ):
        proc = launch_game_process(command)
        assert proc is None
        assert "Failed to launch game process" in caplog.text
