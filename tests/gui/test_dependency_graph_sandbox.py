"""Behavioral coverage for AppImage WebKit sandbox path registration and preflight checks."""

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import gi

gi.require_version("WebKit", "6.0")
from gi.repository import WebKit  # noqa: E402

from dunamodmanager.gui.dependency_graph import sandbox as graph_sandbox  # noqa: E402
from dunamodmanager.gui.dependency_graph import view as graph_view  # noqa: E402
from dunamodmanager.gui.dependency_graph import window as graph_window  # noqa: E402


def test_appdir_sandbox_path_registered_only_once_across_reopens(monkeypatch, tmp_path: Path):
    """Reopening the dependency graph must not re-add sandbox paths after subprocess spawn."""
    appdir = tmp_path / "mount_appimage"
    appdir.mkdir()
    monkeypatch.setenv("APPDIR", str(appdir))
    monkeypatch.setattr(graph_view, "_REGISTERED_APPDIR_SANDBOX_PATHS", set())
    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda *args: None)

    fake_context = MagicMock()
    monkeypatch.setattr(WebKit.WebContext, "get_default", lambda: fake_context)

    first = graph_view.DependencyGraphView()
    first.cleanup()

    second = graph_view.DependencyGraphView()
    second.cleanup()

    fake_context.add_path_to_sandbox.assert_called_once_with(str(appdir.resolve()), True)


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


def test_sandbox_preflight_reports_blocked_user_namespaces(monkeypatch):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)
    monkeypatch.setattr(
        graph_sandbox.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["/usr/bin/bwrap"],
            returncode=1,
            stdout="",
            stderr="bwrap: setting up uid map: Permission denied\n",
        ),
    )

    result = graph_sandbox.check_webkit_sandbox()
    assert not result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.USERNS_BLOCKED
    assert "Permission denied" in result.detail


def test_sandbox_preflight_reports_timeout_or_os_error(monkeypatch):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)

    def _raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["/usr/bin/bwrap"], timeout=5)

    monkeypatch.setattr(graph_sandbox.subprocess, "run", _raise_timeout)

    result = graph_sandbox.check_webkit_sandbox()
    assert not result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.CHECK_FAILED


def test_sandbox_preflight_passes_when_bwrap_succeeds(monkeypatch):
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(graph_sandbox.os, "access", lambda *_args: True)
    monkeypatch.setattr(
        graph_sandbox.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["/usr/bin/bwrap"], returncode=0, stdout="", stderr=""
        ),
    )

    result = graph_sandbox.check_webkit_sandbox()
    assert result.is_available
    assert result.status is graph_sandbox.SandboxPreflightStatus.AVAILABLE


def test_open_presents_dialog_instead_of_launching_when_sandbox_blocked(monkeypatch):
    cls = graph_window.DependencyGraphWindow
    monkeypatch.delenv("DMM_DISABLE_DEPENDENCY_GRAPH", raising=False)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.setattr(cls, "_instance", None)
    monkeypatch.setattr(cls, "_sandbox_verified", False)
    monkeypatch.setattr(cls, "_preflight_in_progress", False)

    blocked = graph_sandbox.SandboxPreflightResult(
        graph_sandbox.SandboxPreflightStatus.USERNS_BLOCKED,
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
