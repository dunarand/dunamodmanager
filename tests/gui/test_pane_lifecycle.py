"""Tests for MainWindow lazy secondary pane construction, deferred imports, and teardown."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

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
    """Importing MainWindow does not eagerly import secondary pane modules."""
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
    """Background collision check updates badges without lazily mounting deployment_health_pane."""
    from dunamodmanager.core.services.conflict_service import DeploymentHealthReport
    from dunamodmanager.gui.controllers.mod_actions import lifecycle as lifecycle_mod
    from tests.async_helpers import run_in_background_sync

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "collision_lazy_game")

    win = MainWindow()
    try:
        assert win.get_mounted_pane("deployment_health") is None
        report = DeploymentHealthReport(
            game_id="collision_lazy_game",
            profile_id="default",
            physical_collisions=[],
            variant_collisions=[],
            order_collisions=[],
            checksum_mismatches=[],
            missing_links=[],
            is_healthy=True,
        )
        monkeypatch.setattr(
            win.manager.conflict_service,
            "scan_for_collisions",
            lambda _game: report,
        )
        monkeypatch.setattr(lifecycle_mod, "run_in_background", run_in_background_sync)

        win.mod_actions._start_async_collision_check("collision_lazy_game")
        assert win.get_mounted_pane("deployment_health") is None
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
                assert win._pane_lifecycle.teardown_pane(stack_name, force=False) is True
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


def test_dispose_detached_subtree_handles_nested_preferences_group_and_chrome() -> None:
    """dispose_detached_subtree handles nested Box>ListBox, ComboRow, ToolbarView, and Popover."""
    import weakref

    from tests.async_helpers import reclaim_weakrefs

    script = """
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk
from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

Adw.init()
tv = Adw.ToolbarView()
tv.add_top_bar(Adw.HeaderBar())
tv.add_bottom_bar(Gtk.Box())
group = Adw.PreferencesGroup(title="Group")
group.add(Adw.ActionRow(title="Row"))
combo = Adw.ComboRow(title="Combo")
combo.add_prefix(Gtk.Box())
group.add(combo)
nested_box = Gtk.Box()
nested_list = Gtk.ListBox()
nested_list.append(Gtk.Label(label="Nested"))
nested_box.append(nested_list)
group.add(nested_box)
menu_btn = Gtk.MenuButton()
menu_btn.set_popover(Gtk.Popover())
group.add(menu_btn)
tv.set_content(group)
dispose_detached_subtree(tv)
"""
    import os

    env = dict(os.environ)
    env["G_DEBUG"] = "fatal-criticals"
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    # Also verify in-process that nested Box > ListBox and ComboRow prefix widgets are collected.
    Adw.init()
    from dunamodmanager.gui.window.pane_lifecycle import dispose_detached_subtree

    def _build_and_dispose() -> tuple[weakref.ReferenceType[object], ...]:
        group = Adw.PreferencesGroup(title="Group")
        combo = Adw.ComboRow(title="Combo")
        prefix = Gtk.Box()
        combo.add_prefix(prefix)
        group.add(combo)
        nested_box = Gtk.Box()
        nested_list = Gtk.ListBox()
        nested_list.append(Gtk.Label(label="Nested"))
        nested_box.append(nested_list)
        group.add(nested_box)
        refs = (weakref.ref(prefix), weakref.ref(nested_box), weakref.ref(nested_list))
        dispose_detached_subtree(group)
        return refs

    refs = _build_and_dispose()
    reclaim_weakrefs(*refs)
    assert all(r() is None for r in refs)


def test_pane_teardown_guards_blocked_idle_rearm_and_offscreen_ensure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Teardown guards block busy panes, re-arm idle eviction, and off-screen ensure tracks idle."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "guards_and_offscreen_game")

    now = [100.0]
    win = MainWindow()
    try:
        win._pane_lifecycle._clock = lambda: now[0]

        # Off-screen ensure (e.g. sidebar delete profile while on "list") schedules idle eviction.
        assert win.stack.get_visible_child_name() == "list"
        switcher = win.game_switcher_pane
        assert switcher is not None
        assert "game_switcher" in win._pane_lifecycle._idle_since
        now[0] = 161.0
        assert win._pane_lifecycle.evict_idle_panes() == ["game_switcher"]
        assert win.get_mounted_pane("game_switcher") is None

        # Blocked idle eviction re-arms the grace window and evicts once unblocked.
        win.stack.set_visible_child_name("deployment_health")
        health = win.get_mounted_pane("deployment_health")
        assert health is not None
        win.stack.set_visible_child_name("list")
        health._active_mutations = 1
        now[0] = 230.0
        assert win._pane_lifecycle.evict_idle_panes() == []
        assert win.get_mounted_pane("deployment_health") is health
        assert win._pane_lifecycle._idle_since["deployment_health"] == 230.0

        health._active_mutations = 0
        now[0] = 289.0
        assert win._pane_lifecycle.evict_idle_panes() == []
        now[0] = 291.0
        assert win._pane_lifecycle.evict_idle_panes() == ["deployment_health"]
        assert win.get_mounted_pane("deployment_health") is None

        # Activity, modding_tools, and onboarding guards refuse teardown while busy.
        win.stack.set_visible_child_name("activity")
        activity = win.get_mounted_pane("activity")
        assert activity is not None
        win.stack.set_visible_child_name("list")
        activity._dismiss_all_in_flight = True
        assert win._pane_lifecycle.teardown_pane("activity") is False
        activity._dismiss_all_in_flight = False
        assert win._pane_lifecycle.teardown_pane("activity") is True

        win.stack.set_visible_child_name("modding_tools")
        tools = win.get_mounted_pane("modding_tools")
        assert tools is not None
        win.stack.set_visible_child_name("list")
        tools._pending_mutations.add("tool_1")
        assert win._pane_lifecycle.teardown_pane("modding_tools") is False
        tools._pending_mutations.clear()
        assert win._pane_lifecycle.teardown_pane("modding_tools") is True

        win.stack.set_visible_child_name("onboarding")
        onboarding = win.get_mounted_pane("onboarding")
        assert onboarding is not None
        win.stack.set_visible_child_name("game_switcher")
        gs = win.get_mounted_pane("game_switcher")
        assert gs is not None
        gs._config_return_view = "onboarding"
        assert win._pane_lifecycle.teardown_pane("onboarding") is False
        gs._config_return_view = None
        assert win._pane_lifecycle.teardown_pane("onboarding") is True
    finally:
        win.destroy()


def test_idle_reclaim_closes_idle_sqlite_handles_and_coalesces_trim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """MainWindow._on_idle_panes_reclaimed closes idle SQLite handles and schedules trim_memory."""
    from dunamodmanager.core import config as config_mod
    from tests.async_helpers import wait_until

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "idle_sqlite_reclaim_game")

    trim_calls: list[int] = []
    monkeypatch.setattr(config_mod, "trim_memory", lambda: trim_calls.append(1))

    now = [100.0]
    win = MainWindow()
    try:
        win._pane_lifecycle._clock = lambda: now[0]
        with win.manager.db.conn_mgr.get_connection() as conn:
            conn.execute("SELECT 1")
        state = win.manager.db.conn_mgr._local.state
        assert state.connection is not None

        win.stack.set_visible_child_name("analytics")
        win.stack.set_visible_child_name("list")
        now[0] = 165.0
        assert win._pane_lifecycle.evict_idle_panes() == ["analytics"]
        wait_until(lambda: state.connection is None and len(trim_calls) >= 1)
    finally:
        win.destroy()


def test_hidden_dirty_deploy_order_is_not_reloaded_for_another_games_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Hidden dirty DeployOrderPane kept across game switch must not reload for another game."""
    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "dirty_deploy_a")
    plugin_b = BaseGamePlugin(
        game_id="dirty_deploy_b",
        domain_name="dirty_deploy_b",
        display_name="Game B",
        deployment_root=tmp_path / "deploy_b",
        staging_root=tmp_path / "staging_b",
    )
    plugin_b.deployment_root.mkdir(parents=True, exist_ok=True)
    plugin_b.staging_root.mkdir(parents=True, exist_ok=True)
    plugin_registry.register(plugin_b)

    win = MainWindow()
    try:
        win.stack.set_visible_child_name("deploy_order")
        deploy = win.get_mounted_pane("deploy_order")
        assert deploy is not None
        deploy.current_game = "dirty_deploy_a"
        deploy._items = [{"mod_uid": "mod_1", "order_index": 1}]
        deploy._entry_drafts["mod_1"] = "2"
        deploy._is_dirty = True
        win.stack.set_visible_child_name("list")

        win.on_game_selected("dirty_deploy_b")
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)

        assert win.get_mounted_pane("deploy_order") is deploy
        assert deploy.current_game == "dirty_deploy_a"
        assert deploy._is_dirty is True
        assert deploy._entry_drafts == {"mod_1": "2"}
        assert deploy._items == [{"mod_uid": "mod_1", "order_index": 1}]

        reloads: list[str] = []
        monkeypatch.setattr(deploy, "load_orders", lambda: reloads.append(deploy.current_game))
        win._on_return_to_active_profile()
        assert reloads == []
        assert deploy._entry_drafts == {"mod_1": "2"}
    finally:
        win.destroy()


def test_game_config_view_and_switcher_are_garbage_collected_after_open_game_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Opening and closing GameConfigView inside GameSwitcherPane must not pin either view."""
    import weakref

    from tests.async_helpers import reclaim_weakrefs

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "gcv_gc_game")

    win = MainWindow()
    try:

        def _visit_config_and_teardown() -> tuple[weakref.ReferenceType[object], ...]:
            win.stack.set_visible_child_name("game_switcher")
            switcher = win.get_mounted_pane("game_switcher")
            assert switcher is not None
            switcher.open_game_config("gcv_gc_game")
            gcv = switcher._game_config_view
            assert gcv is not None
            refs = (weakref.ref(switcher), weakref.ref(gcv))
            switcher.show_grid(force=True)
            win.stack.set_visible_child_name("list")
            assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is True
            assert win.get_mounted_pane("game_switcher") is None
            return refs

        refs = _visit_config_and_teardown()
        reclaim_weakrefs(*refs)
        assert refs[0]() is None, "GameSwitcherPane leaked after open_game_config()"
        assert refs[1]() is None, "GameConfigView leaked after open_game_config()"
    finally:
        win.destroy()


def test_onboarding_custom_game_save_completes_even_if_onboarding_was_evicted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Custom game save from onboarding still activates even after onboarding is torn down."""
    from dunamodmanager.gui.views import onboarding_view as onboarding_mod
    from tests.async_helpers import run_in_background_sync

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "existing_onboarding_game")
    monkeypatch.setattr(onboarding_mod, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(config, "save_settings", lambda: None)

    win = MainWindow()
    try:
        win.stack.set_visible_child_name("onboarding")
        onboarding = win.get_mounted_pane("onboarding")
        assert onboarding is not None

        captured_cb: list[object] = []
        switcher = win.game_switcher_pane
        monkeypatch.setattr(
            switcher,
            "open_new_game_config",
            lambda **kwargs: captured_cb.append(kwargs["on_created_cb"]),
        )
        selected_games: list[str] = []
        monkeypatch.setattr(win, "on_game_selected", lambda gid: selected_games.append(gid))

        onboarding._open_new_game_in_config_view(initial_name="Custom Test Game")
        assert len(captured_cb) == 1
        assert win.stack.get_visible_child_name() == "game_switcher"

        # Force teardown of onboarding to simulate idle eviction while filling the form.
        assert win._pane_lifecycle.teardown_pane("onboarding", force=True) is True
        assert onboarding._destroyed is True

        saved_plugin = BaseGamePlugin(
            game_id="custom_saved_game",
            domain_name="custom_saved_game",
            display_name="Custom Saved Game",
            deployment_root=tmp_path / "deploy_custom",
            staging_root=tmp_path / "staging_custom",
        )
        on_created = captured_cb[0]
        assert callable(on_created)
        on_created(saved_plugin)

        assert selected_games == ["Custom Saved Game"]
        assert win.stack.get_visible_child_name() == "list"
    finally:
        win.destroy()


def test_download_history_remove_confirmation_survives_history_refresh_and_guards_teardown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Confirming Remove still deletes after a history rebuild, but skips after pane teardown."""
    from uuid import NAMESPACE_DNS, uuid5

    from dunamodmanager.core.downloader import DownloadStatus, downloader
    from dunamodmanager.gui.downloads import pane as downloads_pane_mod
    from tests.async_helpers import run_in_background_sync

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "dl_confirm_game")
    monkeypatch.setattr(downloads_pane_mod, "run_in_background", run_in_background_sync)
    monkeypatch.setattr(downloader, "get_jobs", lambda: [])

    dialogs: list[Adw.AlertDialog] = []
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dlg, _parent=None: dialogs.append(dlg))

    win = MainWindow()
    try:
        deleted_db: list[tuple[str, str, str]] = []
        removed_jobs: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            win.manager.db,
            "delete_downloaded_archive_by_id",
            lambda game_id, mod_uid, file_id: deleted_db.append((game_id, mod_uid, file_id)),
        )
        monkeypatch.setattr(
            downloader,
            "remove_job",
            lambda mod_uid, file_id, game_domain: removed_jobs.append(
                (game_domain, mod_uid, file_id)
            ),
        )

        win.stack.set_visible_child_name("downloads")
        pane = win.get_mounted_pane("downloads")
        assert pane is not None

        first_uid = str(uuid5(NAMESPACE_DNS, "dl-confirm-first"))
        second_uid = str(uuid5(NAMESPACE_DNS, "dl-confirm-second"))
        row_record = {
            "game_id": "dl_confirm_game",
            "mod_uid": first_uid,
            "file_id": "10",
            "file_size": 128,
            "title": "Sample Archive",
            "file_name": "sample.zip",
            "downloaded_timestamp": 1000,
            "status": DownloadStatus.COMPLETED,
        }
        pane._apply_history_rows([row_record])
        key = f"dl_confirm_game_{first_uid}_10"
        original_row = pane.history_rows[key]

        original_row._on_trash_clicked(original_row.trash_btn)
        assert len(dialogs) == 1

        # Another download finishing rebuilds history rows and disposes the original row.
        pane._apply_history_rows(
            [
                row_record,
                {
                    **row_record,
                    "mod_uid": second_uid,
                    "file_id": "20",
                    "title": "Second Archive",
                    "file_name": "second.zip",
                    "downloaded_timestamp": 2000,
                },
            ]
        )
        assert original_row.on_delete is None
        assert pane.history_rows[key] is not original_row

        dialogs[0].emit("response", "remove")
        assert key not in pane.history_rows
        assert deleted_db == [("dl_confirm_game", first_uid, "10")]
        assert removed_jobs == [("dl_confirm_game", first_uid, "10")]

        # Pane-lifetime guard: confirming Remove after the pane is torn down is a no-op.
        second_key = f"dl_confirm_game_{second_uid}_20"
        second_row = pane.history_rows[second_key]
        second_row._on_trash_clicked(second_row.trash_btn)
        assert len(dialogs) == 2

        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("downloads", force=False) is True
        dialogs[1].emit("response", "remove")
        assert deleted_db == [("dl_confirm_game", first_uid, "10")]
        assert removed_jobs == [("dl_confirm_game", first_uid, "10")]
    finally:
        win.destroy()


def test_game_config_teardown_blocked_during_reeval_and_reset_and_released_after_stale_completion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Teardown blocks during reeval/reset, releases on stale completion, and isolates ops."""
    from types import SimpleNamespace

    from dunamodmanager.gui.game_switcher import game_config_view as gcv_mod
    from tests.async_helpers import QueuedBackgroundJob

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "cfg_guard_a")
    plugin_b = BaseGamePlugin(
        game_id="cfg_guard_b",
        domain_name="cfg_guard_b",
        display_name="Game cfg_guard_b",
        deployment_root=tmp_path / "deploy_cfg_guard_b",
        staging_root=tmp_path / "staging_cfg_guard_b",
    )
    plugin_b.deployment_root.mkdir(parents=True, exist_ok=True)
    plugin_b.staging_root.mkdir(parents=True, exist_ok=True)
    plugin_registry.register(plugin_b)

    queued_jobs: list[QueuedBackgroundJob] = []

    def _capture_bg(
        task,
        on_success=None,
        on_error=None,
        *args,
        heavy=False,
        **_kwargs,
    ) -> None:
        queued_jobs.append(
            QueuedBackgroundJob(
                task=task,
                on_success=on_success,
                on_error=on_error,
                args=args,
                heavy=heavy,
            )
        )

    dialogs: list[Adw.AlertDialog] = []
    monkeypatch.setattr(gcv_mod, "run_in_background", _capture_bg)
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dlg, _parent=None: dialogs.append(dlg))

    win = MainWindow()
    try:
        reeval_summary = SimpleNamespace(
            evaluated=2, updated=1, unchanged=1, skipped_missing_archive=0, failed=0
        )
        win.manager.staging_recipe_service = SimpleNamespace(
            reevaluate_auto_transformed_mods=lambda _domain: reeval_summary
        )

        win.stack.set_visible_child_name("game_switcher")
        switcher = win.get_mounted_pane("game_switcher")
        assert switcher is not None
        switcher.open_game_config("cfg_guard_a")
        gcv = switcher._game_config_view
        assert gcv is not None
        assert gcv.is_dirty() is False

        # Start reevaluation on a clean form, then leave the pane.
        queued_jobs.clear()
        gcv._on_reevaluate_mods()
        assert len(dialogs) == 1
        dialogs[-1].emit("response", "reeval")
        assert len(queued_jobs) == 1
        reeval_job_a = queued_jobs.pop()

        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is False

        # Returning to the grid invalidates the clean editor while work is still running.
        switcher.show_grid()
        assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is False

        # Stale completion must release the reevaluation guard so teardown succeeds.
        reeval_job_a.run()
        assert gcv._reevaluating is False
        assert gcv.has_active_operations is False

        # Verify an older stale completion cannot clear a newer operation's guard.
        switcher.open_game_config("cfg_guard_a")
        queued_jobs.clear()
        gcv._on_reevaluate_mods()
        dialogs[-1].emit("response", "reeval")
        old_reeval = queued_jobs.pop()

        switcher.open_game_config("cfg_guard_b")
        queued_jobs.clear()
        gcv._on_reevaluate_mods()
        dialogs[-1].emit("response", "reeval")
        new_reeval = queued_jobs.pop()

        old_reeval.run()
        assert gcv._reevaluating is True
        assert gcv.has_active_operations is True
        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is False

        new_reeval.run()
        assert gcv._reevaluating is False
        assert gcv.has_active_operations is False

        # Reset-to-defaults on a clean form also blocks teardown and releases on stale completion.
        switcher.open_game_config("cfg_guard_a")
        monkeypatch.setattr(
            plugin_registry.overlay_loader,
            "load_bundled_raw",
            lambda _domain: None,
        )
        queued_jobs.clear()
        gcv._execute_reset_defaults()
        assert len(queued_jobs) == 1
        reset_job = queued_jobs.pop()
        switcher.show_grid()
        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is False

        reset_job.run()
        assert gcv._saving is False
        assert gcv.has_active_operations is False
        assert win._pane_lifecycle.teardown_pane("game_switcher", force=False) is True
    finally:
        win.destroy()


def test_dependency_analyzer_teardown_guard_and_cache_invalidation_after_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Analyzer blocks idle teardown during writes and invalidates caches even if destroyed."""
    from dunamodmanager.gui.views import dependency_analyzer_pane as analyzer_mod
    from tests.async_helpers import QueuedBackgroundJob

    Adw.init()
    _register_test_game(monkeypatch, tmp_path, "analyzer_write_game")

    queued_jobs: list[QueuedBackgroundJob] = []

    def _capture_bg(
        task,
        on_success=None,
        on_error=None,
        *args,
        heavy=False,
        **_kwargs,
    ) -> None:
        queued_jobs.append(
            QueuedBackgroundJob(
                task=task,
                on_success=on_success,
                on_error=on_error,
                args=args,
                heavy=heavy,
            )
        )

    monkeypatch.setattr(analyzer_mod, "run_in_background", _capture_bg)

    win = MainWindow()
    try:
        invalidations: list[str] = []
        details_refreshes: list[bool] = []

        class _FakeItem:
            def invalidate_requirements_cache(self) -> None:
                invalidations.append("mod_item")

        class _FakeListStore:
            def get_n_items(self) -> int:
                return 1

            def get_item(self, idx: int) -> _FakeItem | None:
                return _FakeItem() if idx == 0 else None

        monkeypatch.setattr(win, "list_store", _FakeListStore())
        monkeypatch.setattr(
            win.details_pane,
            "refresh_requirements",
            lambda: details_refreshes.append(True),
        )
        monkeypatch.setattr(
            win.manager,
            "set_ignored_dependency_for_all",
            lambda *_args, **_kwargs: None,
        )

        win.stack.set_visible_child_name("dependency_analyzer")
        pane = win.get_mounted_pane("dependency_analyzer")
        assert pane is not None
        pane.current_game = "analyzer_write_game"
        win.current_game = "analyzer_write_game"

        # An in-flight ignore write blocks normal teardown until completion.
        queued_jobs.clear()
        pane._on_ignore_clicked("req:1", "Req One")
        assert len(queued_jobs) == 1
        ignore_job = queued_jobs.pop()

        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("dependency_analyzer", force=False) is False

        ignore_job.run()
        assert invalidations == ["mod_item"]
        assert details_refreshes == [True]
        assert win._pane_lifecycle.teardown_pane("dependency_analyzer", force=False) is True

        # Even if forcibly torn down mid-write, cache invalidation still runs for the same game.
        invalidations.clear()
        details_refreshes.clear()
        win.stack.set_visible_child_name("dependency_analyzer")
        pane2 = win.get_mounted_pane("dependency_analyzer")
        assert pane2 is not None
        pane2.current_game = "analyzer_write_game"
        queued_jobs.clear()
        pane2._on_ignore_clicked("req:2", "Req Two")
        assert len(queued_jobs) == 1
        forced_job = queued_jobs.pop()

        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("dependency_analyzer", force=True) is True
        assert pane2._destroyed is True

        forced_job.run()
        assert invalidations == ["mod_item"]
        assert details_refreshes == [True]

        # If the window switched to another game before completion, skip stale invalidation.
        invalidations.clear()
        details_refreshes.clear()
        win.stack.set_visible_child_name("dependency_analyzer")
        pane3 = win.get_mounted_pane("dependency_analyzer")
        assert pane3 is not None
        pane3.current_game = "analyzer_write_game"
        queued_jobs.clear()
        pane3._on_ignore_clicked("req:3", "Req Three")
        stale_game_job = queued_jobs.pop()

        win.stack.set_visible_child_name("list")
        assert win._pane_lifecycle.teardown_pane("dependency_analyzer", force=True) is True
        win.current_game = "other_game"
        stale_game_job.run()
        assert invalidations == []
        assert details_refreshes == []
    finally:
        win.destroy()
