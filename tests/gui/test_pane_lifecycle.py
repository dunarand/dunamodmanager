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


def test_all_twelve_secondary_panes_are_garbage_collected_on_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Tearing down every managed secondary pane breaks GTK4 C/Python cycles and collects it."""
    import weakref

    from tests.async_helpers import reclaim_weakrefs

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "weakref_all_panes_game")

    win = MainWindow()
    try:
        for name in win._pane_lifecycle.managed_names:

            def _visit_and_teardown(
                stack_name: str,
            ) -> tuple[weakref.ReferenceType[object], ...]:
                win.stack.set_visible_child_name(stack_name)
                pane = win.get_mounted_pane(stack_name)
                page = win.stack.get_child_by_name(stack_name)
                assert pane is not None
                assert page is not None
                extra_refs: list[weakref.ReferenceType[object]] = []
                if stack_name == "analytics":
                    extra_refs.append(weakref.ref(pane.card_studio))
                    extra_refs.append(weakref.ref(pane.tech_analytics))
                refs = (weakref.ref(pane), weakref.ref(page), *extra_refs)
                win.stack.set_visible_child_name("list")
                assert win._pane_lifecycle.teardown_pane(stack_name, force=True) is True
                assert win.get_mounted_pane(stack_name) is None
                return refs

            refs = _visit_and_teardown(name)
            reclaim_weakrefs(*refs)
            assert refs[0]() is None, f"Secondary pane {name!r} leaked after teardown"
            assert refs[1]() is None, f"Stack page for {name!r} leaked after teardown"
            for sub_ref in refs[2:]:
                assert sub_ref() is None, f"Child view of {name!r} leaked after teardown"
    finally:
        win.destroy()


def test_idle_eviction_tears_down_inactive_panes_after_grace_period(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Panes idle beyond the 60s grace period are torn down and trigger coalesced reclamation."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "idle_eviction_game")

    now = [100.0]
    reclaimed_calls: list[int] = []

    win = MainWindow()
    try:
        win._pane_lifecycle._clock = lambda: now[0]
        win._pane_lifecycle._on_reclaimed = lambda: reclaimed_calls.append(1)

        win.stack.set_visible_child_name("analytics")
        assert win.get_mounted_pane("analytics") is not None

        # Leaving analytics starts its idle clock.
        win.stack.set_visible_child_name("list")
        assert "analytics" in win._pane_lifecycle._idle_since

        # Still within the 60s grace period -> remains mounted.
        now[0] = 159.0
        assert win._pane_lifecycle.evict_idle_panes() == []
        assert win.get_mounted_pane("analytics") is not None
        assert reclaimed_calls == []

        # Past the 60s grace period -> torn down back to placeholder and reclaim scheduled.
        now[0] = 160.5
        assert win._pane_lifecycle.evict_idle_panes() == ["analytics"]
        assert win.get_mounted_pane("analytics") is None
        assert reclaimed_calls == [1]
        assert win._pane_lifecycle._idle_timer_id == 0
    finally:
        win.destroy()


def test_game_switch_tears_down_hidden_game_panes_and_evicts_previous_game_caches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Switching games tears down hidden game-scoped panes, evicts backend caches, and trims."""
    import weakref

    from dunamodmanager.gui.cache.texture_cache import texture_cache
    from tests.async_helpers import reclaim_weakrefs, wait_until

    Adw.init()
    plugin_a = BaseGamePlugin(
        game_id="Test Game: Edition A",
        domain_name="switch_game_a",
        display_name="Test Game: Edition A",
        deployment_root=tmp_path / "deploy_switch_game_a",
        staging_root=tmp_path / "staging_switch_game_a",
    )
    plugin_a.deployment_root.mkdir(parents=True, exist_ok=True)
    plugin_a.staging_root.mkdir(parents=True, exist_ok=True)
    plugin_registry.register(plugin_a)
    monkeypatch.setattr(config, "active_game_id", "Test Game: Edition A")
    monkeypatch.setattr(config, "startup_page", "last_game")

    plugin_b = BaseGamePlugin(
        game_id="Test Game: Edition B",
        domain_name="switch_game_b",
        display_name="Test Game: Edition B",
        deployment_root=tmp_path / "deploy_switch_game_b",
        staging_root=tmp_path / "staging_switch_game_b",
    )
    plugin_b.deployment_root.mkdir(parents=True, exist_ok=True)
    plugin_b.staging_root.mkdir(parents=True, exist_ok=True)
    plugin_registry.register(plugin_b)

    evict_texture_calls: list[bool] = []
    orig_evict_aggressive = texture_cache.evict_aggressive
    monkeypatch.setattr(
        texture_cache,
        "evict_aggressive",
        lambda *, trim=True: evict_texture_calls.append(trim) or orig_evict_aggressive(trim=trim),
    )

    win = MainWindow()
    try:
        # Open several game-scoped panes and one cross-game pane (logs), then return to list.
        refs: dict[str, weakref.ReferenceType[object]] = {}
        for name in (
            "deploy_order",
            "deployment_health",
            "dependency_analyzer",
            "analytics",
            "activity",
            "game_logs",
            "logs",
        ):
            win.stack.set_visible_child_name(name)
            pane = win.get_mounted_pane(name)
            assert pane is not None
            refs[name] = weakref.ref(pane)
        del pane
        win.stack.set_visible_child_name("list")

        # Seed previous-game backend caches under the resolved domain slug.
        win.manager.conflict_service._active_profile_cache["switch_game_a"] = "default"
        win.manager.db.mods.memory_cache.set("mod_summaries:switch_game_a", [{"id": 1}])
        win.manager._vanilla_dirs_cache["switch_game_a"] = {"data"}

        reclaim_calls: list[int] = []
        monkeypatch.setattr(win, "_schedule_memory_reclaim", lambda: reclaim_calls.append(1))

        win.on_game_selected("Test Game: Edition B")

        # All hidden game-scoped panes are immediately torn down and collectable.
        for name in (
            "deploy_order",
            "deployment_health",
            "dependency_analyzer",
            "analytics",
            "activity",
            "game_logs",
        ):
            assert win.get_mounted_pane(name) is None, f"Game pane {name!r} stayed mounted"
        reclaim_weakrefs(
            refs["deploy_order"],
            refs["deployment_health"],
            refs["dependency_analyzer"],
            refs["analytics"],
            refs["activity"],
            refs["game_logs"],
        )
        for name in (
            "deploy_order",
            "deployment_health",
            "dependency_analyzer",
            "analytics",
            "activity",
            "game_logs",
        ):
            assert refs[name]() is None, f"Game pane {name!r} leaked across game switch"

        # Cross-game pane (logs) stays mounted until idle timeout.
        assert win.get_mounted_pane("logs") is not None

        # Background eviction clears previous-game backend caches without blocking the main thread.
        wait_until(
            lambda: (
                "switch_game_a" not in win.manager.conflict_service._active_profile_cache
                and win.manager.db.mods.memory_cache.get("mod_summaries:switch_game_a") is None
                and "switch_game_a" not in win.manager._vanilla_dirs_cache
            ),
            timeout=5.0,
        )
        assert evict_texture_calls == [False]
        assert len(reclaim_calls) >= 1
    finally:
        win.destroy()


def test_dispose_detached_subtree_preserves_adw_template_rows() -> None:
    """Disposing a detached PreferencesGroup with Libadwaita template rows emits zero criticals."""
    import weakref

    from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree
    from tests.async_helpers import reclaim_weakrefs

    Adw.init()

    def _build_and_dispose() -> tuple[weakref.ReferenceType[object], ...]:
        group = Adw.PreferencesGroup(title="Test Group")
        combo = Adw.ComboRow(title="Combo", model=Gtk.StringList.new(["One", "Two"]))
        switch = Adw.SwitchRow(title="Switch")
        spin = Adw.SpinRow.new_with_range(0, 10, 1)
        expander = Adw.ExpanderRow(title="Expander")
        entry = Adw.EntryRow(title="Entry")
        for row in (combo, switch, spin, expander, entry):
            group.add(row)
        refs = (
            weakref.ref(group),
            weakref.ref(combo),
            weakref.ref(switch),
            weakref.ref(spin),
            weakref.ref(expander),
            weakref.ref(entry),
        )
        dispose_detached_subtree(group)
        return refs

    refs = _build_and_dispose()
    reclaim_weakrefs(*refs)
    assert all(ref() is None for ref in refs)
