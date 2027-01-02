"""Tests for MainWindow lazy secondary pane construction, deferred imports, and teardown."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.plugins.base import BaseGamePlugin  # noqa: E402
from dunamodmanager.core.plugins.registry import plugin_registry  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402


def _register_test_game(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, game_id: str) -> None:
    plugin = BaseGamePlugin(
        game_id=game_id,
        domain_name=game_id,
        display_name=f"Game {game_id}",
        deployment_root=tmp_path / f"deploy_{game_id}",
        staging_root=tmp_path / f"staging_{game_id}",
    )
    plugin.deployment_root.mkdir(parents=True, exist_ok=True)
    plugin.staging_root.mkdir(parents=True, exist_ok=True)
    plugin_registry.register(plugin)
    monkeypatch.setattr(config, "active_game_id", game_id)
    monkeypatch.setattr(config, "startup_page", "last_game")


def test_importing_main_window_defers_secondary_pane_modules() -> None:
    """Importing MainWindow does not eagerly import secondary pane modules or cairo."""
    script = """
import sys
import dunamodmanager.gui.main_window
forbidden = [
    "dunamodmanager.gui.activity_feed",
    "dunamodmanager.gui.downloads",
    "dunamodmanager.gui.game_switcher",
    "dunamodmanager.gui.logs_pane",
    "dunamodmanager.gui.views.analytics.analytics_view",
    "dunamodmanager.gui.views.dependency_analyzer_pane",
    "dunamodmanager.gui.views.deploy_order_view",
    "dunamodmanager.gui.views.deployment_health_view",
    "dunamodmanager.gui.views.game_log_parser_pane",
    "dunamodmanager.gui.views.modding_tools_pane",
    "dunamodmanager.gui.views.onboarding_view",
    "dunamodmanager.gui.views.troubleshooting_pane",
]
loaded = [name for name in forbidden if name in sys.modules]
assert not loaded, f"Eagerly imported secondary panes: {loaded}"
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_main_window_starts_with_zero_secondary_panes_mounted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Cold MainWindow launch with an active game mounts placeholders only for secondary panes."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "lazy_start_game")

    win = MainWindow()
    try:
        assert win.stack.get_visible_child_name() == "list"
        for name in win._pane_lifecycle.managed_names:
            assert win.get_mounted_pane(name) is None, f"Pane {name!r} mounted eagerly"
            assert win.stack.get_child_by_name(name) is not None

        # Passive background helpers must not trigger lazy construction.
        win._on_protocol_download_queued()
        win._flush_troubleshooting_session()
        assert win.get_mounted_pane("downloads") is None
        assert win.get_mounted_pane("troubleshoot") is None

        # Navigating to a secondary view materializes only that pane.
        win.stack.set_visible_child_name("logs")
        logs = win.get_mounted_pane("logs")
        assert logs is not None
        assert win.stack.get_child_by_name("logs") is logs
        assert win.get_mounted_pane("downloads") is None
        assert win.get_mounted_pane("analytics") is None
    finally:
        win.destroy()


def test_teardown_pane_respects_visibility_and_guards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """teardown_pane skips visible or busy panes and unmounts idle safe panes to placeholders."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "teardown_guard_game")

    win = MainWindow()
    try:
        # Open deploy_order, then try tearing down while visible -> must refuse.
        win.stack.set_visible_child_name("deploy_order")
        pane = win.get_mounted_pane("deploy_order")
        assert pane is not None
        assert win._pane_lifecycle.teardown_pane("deploy_order") is False
        assert win.get_mounted_pane("deploy_order") is pane

        # Switch back to list, mark dirty -> guard must refuse teardown.
        win.stack.set_visible_child_name("list")
        pane._is_dirty = True
        assert win._pane_lifecycle.teardown_pane("deploy_order") is False
        assert win.get_mounted_pane("deploy_order") is pane

        # Clear dirty flag -> teardown succeeds and restores a lightweight Gtk.Box placeholder.
        pane._is_dirty = False
        assert win._pane_lifecycle.teardown_pane("deploy_order") is True
        assert win.get_mounted_pane("deploy_order") is None
        placeholder = win.stack.get_child_by_name("deploy_order")
        assert isinstance(placeholder, Gtk.Box)
        assert placeholder is not pane

        # Re-navigating reconstructs a fresh pane cleanly.
        win.stack.set_visible_child_name("deploy_order")
        rebuilt = win.get_mounted_pane("deploy_order")
        assert rebuilt is not None
        assert rebuilt is not pane
    finally:
        win.destroy()


def test_passive_collision_check_does_not_instantiate_deployment_health_pane(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Background collision check inspects only mounted deployment_health_pane."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "collision_lazy_game")

    win = MainWindow()
    try:
        assert win.get_mounted_pane("deployment_health") is None
        from dunamodmanager.gui.window.pane_lifecycle import get_mounted_pane

        assert get_mounted_pane(win, "deployment_health", "deployment_health_pane") is None
        assert win.get_mounted_pane("deployment_health") is None

        # Lightweight mock window without get_mounted_pane falls back to attribute.
        stub = MagicMock(spec=["deployment_health_pane"])
        stub.deployment_health_pane = "fake-pane"
        assert get_mounted_pane(stub, "deployment_health", "deployment_health_pane") == "fake-pane"
    finally:
        win.destroy()
