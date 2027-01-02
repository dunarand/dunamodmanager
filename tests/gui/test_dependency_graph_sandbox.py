"""Behavioral coverage for AppImage WebKit sandbox path registration and preflight checks."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
from gi.repository import Gtk, WebKit  # noqa: E402

from dunamodmanager.core.events import GameSelected, event_bus  # noqa: E402
from dunamodmanager.gui.dependency_graph import sandbox as graph_sandbox  # noqa: E402
from dunamodmanager.gui.dependency_graph import view as graph_view  # noqa: E402
from dunamodmanager.gui.dependency_graph import window as graph_window  # noqa: E402
from tests.async_helpers import wait_until  # noqa: E402


@pytest.fixture(autouse=True)
def reset_preflight(monkeypatch):
    cls = graph_window.DependencyGraphWindow
    cls._take_pending_request()
    monkeypatch.delenv("DMM_DISABLE_DEPENDENCY_GRAPH", raising=False)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(cls, "_instance", None)
    monkeypatch.setattr(cls, "_sandbox_verified", False)
    monkeypatch.setattr(cls, "_preflight_in_progress", False)
    yield
    cls._take_pending_request()


def test_appdir_sandbox_path_registered_only_once_across_reopens(monkeypatch, tmp_path: Path):
    """Each view registers APPDIR on its own context; default registration stays idempotent."""
    appdir = tmp_path / "mount_appimage"
    appdir.mkdir()
    monkeypatch.setenv("APPDIR", str(appdir))
    monkeypatch.setattr(graph_view, "_REGISTERED_APPDIR_SANDBOX_PATHS", set())
    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda *args: None)

    created_contexts: list[WebKit.WebContext] = []
    created_sessions: list[WebKit.NetworkSession] = []
    orig_new_ctx = WebKit.WebContext.new
    orig_new_ephemeral = WebKit.NetworkSession.new_ephemeral

    def _track_ctx() -> WebKit.WebContext:
        ctx = orig_new_ctx()
        created_contexts.append(ctx)
        return ctx

    def _track_session() -> WebKit.NetworkSession:
        sess = orig_new_ephemeral()
        created_sessions.append(sess)
        return sess

    sandbox_calls: list[tuple[object, str, bool]] = []
    orig_add_path = WebKit.WebContext.add_path_to_sandbox

    def _spy_add_path(self_ctx: WebKit.WebContext, path: str, read_only: bool) -> None:
        sandbox_calls.append((self_ctx, path, read_only))
        orig_add_path(self_ctx, path, read_only)

    monkeypatch.setattr(WebKit.WebContext, "new", _track_ctx)
    monkeypatch.setattr(WebKit.NetworkSession, "new_ephemeral", _track_session)
    monkeypatch.setattr(WebKit.WebContext, "add_path_to_sandbox", _spy_add_path)

    first = graph_view.DependencyGraphView()
    try:
        assert first._web_context is created_contexts[0]
        assert first._network_session is created_sessions[0]
        assert first._network_session.is_ephemeral()
    finally:
        first.cleanup()
    assert first._web_context is None
    assert first._network_session is None

    second = graph_view.DependencyGraphView()
    try:
        assert second._web_context is created_contexts[1]
        assert second._web_context is not created_contexts[0]
        assert second._network_session is created_sessions[1]
    finally:
        second.cleanup()

    resolved = str(appdir.resolve())
    assert sandbox_calls == [
        (created_contexts[0], resolved, True),
        (created_contexts[1], resolved, True),
    ]

    # Default-context helper used by preflight remains idempotent across calls.
    fake_default = MagicMock()
    monkeypatch.setattr(WebKit.WebContext, "get_default", lambda: fake_default)
    graph_view._ensure_appimage_sandbox_path()
    graph_view._ensure_appimage_sandbox_path()
    fake_default.add_path_to_sandbox.assert_called_once_with(resolved, True)


def test_sandbox_preflight_respects_explicit_sandbox_override(monkeypatch):
    monkeypatch.setenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", "1")
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: False)

    result = graph_sandbox.check_webkit_sandbox()
    assert result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.AVAILABLE


def test_sandbox_preflight_reports_missing_tools(monkeypatch):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(
        graph_sandbox.os,
        "access",
        lambda path, _mode: path == "/usr/bin/bwrap",
    )

    result = graph_sandbox.check_webkit_sandbox()
    assert not result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.MISSING_TOOLS
    assert "/usr/bin/xdg-dbus-proxy" in result.detail


@pytest.mark.parametrize("returncode", [1, -5, -6])
def test_sandbox_preflight_contains_failed_or_aborted_webkit_startup(monkeypatch, returncode):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)
    monkeypatch.setattr(
        graph_sandbox.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["/usr/bin/bwrap"],
            returncode=returncode,
            stdout="",
            stderr="bwrap: setting up uid map: Permission denied\n",
        ),
    )

    result = graph_sandbox.check_webkit_sandbox()
    assert not result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.STARTUP_FAILED
    assert "Permission denied" in result.detail


@pytest.mark.parametrize(
    "error", [subprocess.TimeoutExpired(cmd="probe", timeout=15), PermissionError("denied")]
)
def test_sandbox_preflight_reports_timeout_or_os_error(monkeypatch, error):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)

    def _raise_timeout(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(graph_sandbox.subprocess, "run", _raise_timeout)

    result = graph_sandbox.check_webkit_sandbox()
    assert not result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.CHECK_FAILED


def test_sandbox_preflight_passes_when_webkit_loads(monkeypatch):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)
    run = MagicMock(return_value=subprocess.CompletedProcess(args=[], returncode=0, stderr=""))
    monkeypatch.setattr(graph_sandbox.subprocess, "run", run)

    result = graph_sandbox.check_webkit_sandbox()
    assert result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.AVAILABLE
    # The probe must use the application's interpreter and preserve relocation/display env.
    assert run.call_args.args[0][0] == graph_sandbox.sys.executable
    assert "env" not in run.call_args.kwargs


def test_open_presents_dialog_instead_of_launching_when_sandbox_blocked(monkeypatch):
    cls = graph_window.DependencyGraphWindow
    monkeypatch.delenv("DMM_DISABLE_DEPENDENCY_GRAPH", raising=False)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(cls, "_instance", None)
    monkeypatch.setattr(cls, "_sandbox_verified", False)
    monkeypatch.setattr(cls, "_preflight_in_progress", False)

    blocked = graph_sandbox.SandboxPreflightResult(
        graph_sandbox.SandboxPreflightStatus.STARTUP_FAILED,
        detail="bwrap: setting up uid map: Permission denied",
    )
    monkeypatch.setattr(
        graph_window,
        "run_in_background",
        lambda _task, on_success, _on_error: on_success(blocked),
    )
    create_mock = MagicMock()
    dialog_mock = MagicMock()
    monkeypatch.setattr(cls, "_create_or_focus_window", create_mock)
    monkeypatch.setattr(cls, "_present_unavailable_dialog", dialog_mock)

    result = cls.open("test_game", MagicMock(), parent_window="parent")

    assert result is None
    assert cls._sandbox_verified is False
    assert cls._preflight_in_progress is False
    create_mock.assert_not_called()
    dialog_mock.assert_called_once()
    assert dialog_mock.call_args.args[0] == "parent"


def test_open_caches_verified_sandbox_and_creates_window(monkeypatch):
    cls = graph_window.DependencyGraphWindow
    monkeypatch.delenv("DMM_DISABLE_DEPENDENCY_GRAPH", raising=False)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(cls, "_instance", None)
    monkeypatch.setattr(cls, "_sandbox_verified", False)
    monkeypatch.setattr(cls, "_preflight_in_progress", False)

    available = graph_sandbox.SandboxPreflightResult(graph_sandbox.SandboxPreflightStatus.AVAILABLE)
    monkeypatch.setattr(
        graph_window,
        "run_in_background",
        lambda _task, on_success, _on_error: on_success(available),
    )
    create_mock = MagicMock()
    monkeypatch.setattr(cls, "_create_or_focus_window", create_mock)

    cls.open("test_game", MagicMock())

    assert cls._sandbox_verified is True
    assert cls._preflight_in_progress is False
    create_mock.assert_called_once()

    cls.open("test_game", MagicMock())
    assert create_mock.call_count == 2


@pytest.mark.parametrize("fails", [False, True])
def test_pending_preflight_uses_latest_game_focus_and_parent(monkeypatch, fails):
    cls = graph_window.DependencyGraphWindow
    callbacks = []
    monkeypatch.setattr(
        graph_window, "run_in_background", lambda task, success, error: callbacks.append(success)
    )
    create = MagicMock()
    dialog = MagicMock()
    monkeypatch.setattr(cls, "_create_or_focus_window", create)
    monkeypatch.setattr(cls, "_present_unavailable_dialog", dialog)
    first_parent, latest_parent = Gtk.Window(), Gtk.Window()
    manager = MagicMock()
    try:
        cls.open("test_game_a", manager, "mod_a", first_parent)
        cls.open("test_game_b", manager, "mod_b", latest_parent, isolated_view=True)
        # Replacing a pending request must also detach its former owner.
        first_parent.emit("close-request")
        assert len(callbacks) == 1
        assert not create.called and not dialog.called
        status = (
            graph_sandbox.SandboxPreflightStatus.STARTUP_FAILED
            if fails
            else graph_sandbox.SandboxPreflightStatus.AVAILABLE
        )
        callbacks[0](graph_sandbox.SandboxPreflightResult(status))
        if fails:
            create.assert_not_called()
            assert dialog.call_args.args[0] is latest_parent
        else:
            create.assert_called_once_with(
                game_name="test_game_b",
                mod_manager=manager,
                focus_mod_uid="mod_b",
                parent_window=latest_parent,
                isolated_view=True,
            )
            dialog.assert_not_called()
    finally:
        first_parent.destroy()
        latest_parent.destroy()


@pytest.mark.parametrize("cancel", ["close-request", "destroy", "game_selected"])
@pytest.mark.parametrize("outcome", ["available", "blocked", "error"])
def test_pending_preflight_does_not_present_after_owner_or_game_changes(
    monkeypatch, cancel, outcome
):
    cls = graph_window.DependencyGraphWindow
    callbacks = []
    monkeypatch.setattr(
        graph_window,
        "run_in_background",
        lambda task, success, error: callbacks.append((success, error)),
    )
    create, dialog = MagicMock(), MagicMock()
    monkeypatch.setattr(cls, "_create_or_focus_window", create)
    monkeypatch.setattr(cls, "_present_unavailable_dialog", dialog)
    parent = Gtk.Window()
    try:
        cls.open("test_game_a", MagicMock(), parent_window=parent)
        if cancel == "game_selected":
            event_bus.publish(GameSelected(game_id="test_game_b"))
            wait_until(lambda: cls._pending_request is None)
        elif cancel == "destroy":
            parent.destroy()
        else:
            parent.emit(cancel)
        success, error = callbacks[0]
        if outcome == "error":
            error(RuntimeError("failed"))
        else:
            status = (
                graph_sandbox.SandboxPreflightStatus.AVAILABLE
                if outcome == "available"
                else graph_sandbox.SandboxPreflightStatus.STARTUP_FAILED
            )
            success(graph_sandbox.SandboxPreflightResult(status))
        create.assert_not_called()
        dialog.assert_not_called()
        assert not cls._preflight_in_progress
    finally:
        parent.destroy()


def test_preflight_error_releases_request_and_allows_retry(monkeypatch):
    cls = graph_window.DependencyGraphWindow
    callbacks = []
    monkeypatch.setattr(
        graph_window,
        "run_in_background",
        lambda task, success, error: callbacks.append((success, error)),
    )
    create, dialog = MagicMock(), MagicMock()
    monkeypatch.setattr(cls, "_create_or_focus_window", create)
    monkeypatch.setattr(cls, "_present_unavailable_dialog", dialog)
    cls.open("test_game", MagicMock(), parent_window=None)
    callbacks[0][1](RuntimeError("failed"))
    dialog.assert_called_once()
    create.assert_not_called()
    cls.open("test_game", MagicMock(), focus_mod_uid="retry")
    callbacks[1][0](
        graph_sandbox.SandboxPreflightResult(graph_sandbox.SandboxPreflightStatus.AVAILABLE)
    )
    assert create.call_args.kwargs["focus_mod_uid"] == "retry"
