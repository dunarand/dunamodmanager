"""Behavioral coverage for AppImage WebKit sandbox path registration."""

from pathlib import Path
from unittest.mock import MagicMock

import gi

gi.require_version("WebKit", "6.0")
from gi.repository import WebKit  # noqa: E402

from dunamodmanager.gui.dependency_graph import view as graph_view  # noqa: E402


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
    try:
        first.cleanup()
    finally:
        pass

    second = graph_view.DependencyGraphView()
    try:
        second.cleanup()
    finally:
        pass

    fake_context.add_path_to_sandbox.assert_called_once_with(str(appdir.resolve()), True)
