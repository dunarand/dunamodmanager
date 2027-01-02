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


def test_populated_secondary_panes_and_rows_are_collected_on_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Populated secondary panes release child rows, cards, sections, and pickers on teardown."""
    import weakref

    from dunamodmanager.core.models.enums import (
        ToolDeploymentStrategy,
        ToolRunnerType,
    )
    from dunamodmanager.core.models.tool import Tool
    from dunamodmanager.core.models.tool_config import PreconfiguredTool, ToolMatchRule
    from dunamodmanager.gui.downloads.pane import DownloadsPane
    from dunamodmanager.gui.downloads.row import DownloadRow
    from dunamodmanager.gui.game_switcher.pane import GameSwitcherPane
    from dunamodmanager.gui.views.dependency_analyzer_pane import DependencyAnalyzerPane
    from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane
    from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree
    from tests.async_helpers import reclaim_weakrefs

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "populated_teardown_game")

    win = MainWindow()
    try:
        # 1. Populated DownloadsPane with active + completed DownloadRows (off-tree action buttons).
        def _build_downloads() -> tuple[weakref.ReferenceType[object], ...]:
            pane = DownloadsPane(manager=win.manager)
            pane.window = win
            pane._apply_history_rows(
                [
                    {
                        "mod_uid": "00000000-0000-0000-0000-000000000001",
                        "file_id": "101",
                        "title": "Sample Archive A",
                        "file_name": "sample_a.zip",
                        "game_id": "populated_teardown_game",
                        "status": "completed",
                        "file_size": 1024,
                        "downloaded_timestamp": 1700000000,
                    },
                    {
                        "mod_uid": "00000000-0000-0000-0000-000000000002",
                        "file_id": "102",
                        "title": "Sample Archive B",
                        "file_name": "sample_b.zip",
                        "game_id": "populated_teardown_game",
                        "status": "error",
                        "file_size": 2048,
                        "downloaded_timestamp": 1700000100,
                    },
                ]
            )
            rows = [r for r in list(pane.history_rows.values()) if isinstance(r, DownloadRow)]
            assert len(rows) == 2
            refs = (
                weakref.ref(pane),
                *(weakref.ref(r) for r in rows),
                *(weakref.ref(r.retry_btn) for r in rows),
                *(weakref.ref(r.cancel_btn) for r in rows),
            )
            pane.stop_polling()
            pane._on_destroy()
            dispose_detached_subtree(pane)
            return refs

        dl_refs = _build_downloads()
        reclaim_weakrefs(*dl_refs)
        assert all(r() is None for r in dl_refs), "Populated DownloadsPane or rows leaked"

        # 2. Populated GameSwitcherPane with GameCards (AspectFrame, actions, off-tree list row).
        def _build_game_switcher() -> tuple[weakref.ReferenceType[object], ...]:
            from tests.async_helpers import wait_until

            pane = GameSwitcherPane(win)
            pane.reload()
            wait_until(lambda: len(pane._cards) >= 1, timeout=5.0)
            cards = list(pane._cards)
            assert len(cards) >= 1
            refs = (weakref.ref(pane), *(weakref.ref(c) for c in cards))
            pane._on_destroy()
            dispose_detached_subtree(pane)
            return refs

        gs_refs = _build_game_switcher()
        reclaim_weakrefs(*gs_refs)
        assert all(r() is None for r in gs_refs), "Populated GameSwitcherPane or GameCards leaked"

        # 3. Populated ModdingToolsPane (PreferencesPage, ExpanderRow, BreakpointBin, picker).
        def _build_modding_tools() -> tuple[weakref.ReferenceType[object], ...]:
            pane = ModdingToolsPane(win, win.manager)
            tool = Tool(
                tool_id="tool_sample",
                game_id="populated_teardown_game",
                name="Sample Utility",
                executable_path="bin/sample.exe",
                runner_type=ToolRunnerType.NATIVE,
                deployment_strategy=ToolDeploymentStrategy.ISOLATED,
            )
            preset = PreconfiguredTool(
                id="preset_sample",
                name="Preset Utility",
                description="Sample description",
                match=ToolMatchRule(exe_names=["sample.exe"]),
            )
            reg_row = pane._create_tool_row(tool)
            pane.tools_group.add(reg_row)
            pane._registered_rows.append(reg_row)
            rec_row = pane._create_recommended_tool_row(preset, ["staged"], None)
            pane.recommended_expander.add_row(rec_row)
            pane._recommended_rows.append(rec_row)
            refs = (
                weakref.ref(pane),
                weakref.ref(pane.tool_config_view),
                weakref.ref(pane.tool_config_view.mod_picker_row),
                weakref.ref(reg_row),
                weakref.ref(rec_row),
            )
            pane._on_destroy(pane)
            dispose_detached_subtree(pane)
            return refs

        mt_refs = _build_modding_tools()
        reclaim_weakrefs(*mt_refs)
        assert all(r() is None for r in mt_refs), "Populated ModdingToolsPane or rows leaked"

        # 4. Populated DependencyAnalyzerPane (AnalyzerSections, materialized rows, override menu).
        def _build_dependency_analyzer() -> tuple[weakref.ReferenceType[object], ...]:
            pane = DependencyAnalyzerPane(win, win.manager)
            pane._data = {
                "items": [
                    {
                        "req_mod_uid": "req_1",
                        "provider_mod_id": "101",
                        "req_mod_name": "Sample Requirement",
                        "is_optional": False,
                        "is_downloaded": False,
                        "required_by": [{"mod_uid": "mod_1", "title": "Sample Consumer"}],
                    }
                ],
                "affected_mods": [],
                "conflicts": [],
                "aliases": [],
                "ignored_rules": [],
            }
            pane._update_metrics(pane._data)
            pane._populate_rows()
            # Force materialization of the first logical record to verify row disposal.
            first_record = pane.row_model.get_item(0)
            assert first_record is not None and first_record.spec is not None
            first_record.widget = first_record.spec.factory()
            sections = list(pane._sections_by_key().values())
            refs = (
                weakref.ref(pane),
                weakref.ref(first_record.widget),
                *(weakref.ref(sec) for sec in sections),
            )
            pane._on_destroy(pane)
            dispose_detached_subtree(pane)
            return refs

        da_refs = _build_dependency_analyzer()
        reclaim_weakrefs(*da_refs)
        assert all(r() is None for r in da_refs), (
            "Populated DependencyAnalyzerPane or AnalyzerSections leaked"
        )
    finally:
        win.destroy()


def test_filter_panel_rebuild_disposes_replaced_accordion_widgets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Rebuilding FilterPanel groups disposes detached accordion widgets with zero retention."""
    import weakref

    from dunamodmanager.gui.library_pane.filter_panel import FilterPanel
    from dunamodmanager.gui.models import ModItem
    from tests.async_helpers import reclaim_weakrefs

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "filter_rebuild_game")

    win = MainWindow()
    panel = FilterPanel(win)
    try:

        def _populate_and_replace() -> tuple[weakref.ReferenceType[object], ...]:
            win.list_store.append(
                ModItem(
                    mod_uid="mod_1",
                    title="Sample Mod A",
                    author="Author A",
                    category="Category A",
                )
            )
            panel.build_filter_panel_content(refresh_metadata=False)
            old_children = []
            child = panel.filter_groups_box.get_first_child()
            while child is not None:
                old_children.append(child)
                child = child.get_next_sibling()
            assert old_children
            refs = tuple(weakref.ref(c) for c in old_children)
            win.list_store.append(
                ModItem(
                    mod_uid="mod_2",
                    title="Sample Mod B",
                    author="Author B",
                    category="Category B",
                )
            )
            panel.build_filter_panel_content(refresh_metadata=False)
            return refs

        old_refs = _populate_and_replace()
        reclaim_weakrefs(*old_refs)
        assert all(r() is None for r in old_refs), "Replaced FilterPanel accordion widgets leaked"
    finally:
        panel.cleanup()
        win.destroy()
