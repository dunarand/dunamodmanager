"""Verify pane measurements against completed operations in their own environment."""

from __future__ import annotations

import json
import threading
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from docker.scenarios.scenario_lib.benchmark_process import run_isolated

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def _probe_pane(suite: str, fault: str = "") -> dict:
    from gi.repository import Gtk

    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
    from docker.scenarios.scenario_lib.benchmark_observer import (
        OperationObservation,
        run_loop_background_task,
    )
    from docker.scenarios.scenario_lib.suites import (
        activity_feed_ui,
        analytics_ui,
        dependency_analyzer_ui,
        deploy_order_ui,
    )
    from dunamodmanager.core.analytics.collector import AnalyticsCollector
    from dunamodmanager.core.config import config

    environment = benchmark_environment("test_game")
    env, _ = run_loop_background_task(environment.__enter__)
    window = Gtk.Window()
    window.set_default_size(1000, 700)
    original = Gtk.Box()
    window.set_child(original)
    window.present()
    seen = []
    dismissed = []
    feed_fault_exercised = []
    patches = ExitStack()
    paint_handlers = []
    try:

        def setup():
            early_faults = {
                "missing_frame_clock",
                "paint_connect_failed",
                "pane_construction_failed",
                "load_failed",
                "seed_failed",
                "context",
            }
            if suite == "deploy":
                env.prepare(count=16)
                env.stage()
                env.enable()
                return
            if fault in early_faults:
                env.prepare(count=2)
                if fault in {"load_failed", "context"}:
                    env.stage()
                    env.enable()
                return
            env.prepare(count=16 if not fault else 4)
            env.stage()
            env.enable()

        run_loop_background_task(setup)
        if fault == "context":
            config.state.set_active_game_id("unseeded_game", auto_save=False)
        if fault == "wrong_report":
            collect = AnalyticsCollector.collect_game_report

            def wrong(self, game):
                report = collect(self, game)
                report.game_domain = "unseeded_game"
                return report

            patches.enter_context(patch.object(AnalyticsCollector, "collect_game_report", wrong))
        if fault in ("never", "stale"):
            if fault == "stale":
                init = analytics_ui.ModAnalyticsPane.__init__

                def stale(self, *args, **kwargs):
                    init(self, *args, **kwargs)
                    self._current_report = AnalyticsCollector(env.db.conn_mgr).collect_game_report(
                        env.game_id
                    )

                patches.enter_context(
                    patch.object(analytics_ui.ModAnalyticsPane, "__init__", stale)
                )
            patches.enter_context(
                patch.object(analytics_ui.ModAnalyticsPane, "load_analytics", lambda *a, **k: None)
            )
            measure = deploy_order_ui.PaneOperations.measure

            def bounded(self, *a, **k):
                return measure(self, *a, **dict(k, timeout_s=0.15))

            patches.enter_context(patch.object(deploy_order_ui.PaneOperations, "measure", bounded))
        if suite in ("deploy", "dependency", "activity"):
            clock = window.get_frame_clock()
            assert clock is not None
            connect = clock.connect_after

            def record_paint(*args):
                if fault == "paint_connect_failed":
                    raise ValueError("paint connection failed")
                handler = connect(*args)
                paint_handlers.append((clock, handler))
                return handler

            patches.enter_context(patch.object(clock, "connect_after", record_paint))
            if fault == "missing_frame_clock":
                patches.enter_context(patch.object(window, "get_frame_clock", lambda: None))
            if fault == "pane_construction_failed":
                module, name = (
                    (deploy_order_ui, "DeployOrderPane")
                    if suite == "deploy"
                    else (activity_feed_ui, "ActivityFeedPane")
                    if suite == "activity"
                    else (dependency_analyzer_ui, "DependencyAnalyzerPane")
                )
                patches.enter_context(
                    patch.object(module, name, side_effect=ValueError("pane failed"))
                )
        if suite == "deploy":
            if fault in ("missing_model_item", "scrambled_model", "unallocated_viewport"):
                render = deploy_order_ui.DeployOrderPane._render_rows

                def incomplete(pane):
                    render(pane)
                    if fault == "missing_model_item":
                        pane.order_model.remove(pane.order_model.get_n_items() - 1)
                    elif fault == "scrambled_model":
                        records = list(pane.order_model)
                        pane.order_model.splice(0, len(records), list(reversed(records)))
                    else:
                        pane.order_list.set_visible(False)

                patches.enter_context(
                    patch.object(deploy_order_ui.DeployOrderPane, "_render_rows", incomplete)
                )
                measure = deploy_order_ui.PaneOperations.measure

                def bounded_deploy(self, *a, **k):
                    return measure(self, *a, **dict(k, timeout_s=0.2))

                patches.enter_context(
                    patch.object(deploy_order_ui.PaneOperations, "measure", bounded_deploy)
                )
            apply = env.manager.apply_deploy_orders

            def recorded(*a, **k):
                seen.append(True)
                if fault == "apply_failed" and len(seen) > 1:
                    raise OSError("apply failed")
                return apply(*a, **k)

            patches.enter_context(patch.object(env.manager, "apply_deploy_orders", recorded))
            if fault == "relink_failed":
                patches.enter_context(
                    patch.object(
                        env.manager,
                        "relink_all_deploy_orders",
                        side_effect=OSError("relink failed"),
                    )
                )
        if fault in ("dismiss_failed", "dismiss_false", "dismiss_delayed"):
            dismiss = env.manager.dismiss_activity

            def controlled(*a, **k):
                if fault == "dismiss_failed":
                    raise PermissionError("dismiss denied")
                if fault == "dismiss_false":
                    return False
                released = threading.Event()
                from gi.repository import GLib

                def release():
                    released.set()
                    return False

                GLib.idle_add(release)
                assert released.wait(3)
                result = dismiss(*a, **k)
                dismissed.append(True)
                return result

            patches.enter_context(patch.object(env.manager, "dismiss_activity", controlled))
        if fault == "load_failed":
            method = {
                "deploy": "get_deploy_order",
                "dependency": "find_dependencies_overview",
                "activity": "get_activity_feed",
            }[suite]
            patches.enter_context(
                patch.object(env.manager, method, side_effect=PermissionError("load denied"))
            )
        if fault == "seed_failed":
            patches.enter_context(
                patch.object(
                    activity_feed_ui,
                    "seed_realistic_activity_events",
                    side_effect=OSError("fixture disk full"),
                )
            )
        if suite == "activity" and fault in {
            "missing_feed_card",
            "scrambled_feed_cards",
            "unallocated_feed",
            "stale_feed_paint",
        }:
            step = activity_feed_ui.ActivityFeedPane._step_render_chunk

            def incomplete_feed(pane, state):
                more = step(pane, state)
                if not more:
                    feed_fault_exercised.append(True)
                    if fault == "missing_feed_card":
                        pane.cards_box.remove(pane.cards_box.get_last_child())
                    elif fault == "scrambled_feed_cards":
                        pane.cards_box.reorder_child_after(pane.cards_box.get_last_child(), None)
                    elif fault == "unallocated_feed":
                        pane.cards_box.set_visible(False)
                return more

            patches.enter_context(
                patch.object(
                    activity_feed_ui.ActivityFeedPane, "_step_render_chunk", incomplete_feed
                )
            )
            if fault == "stale_feed_paint":
                patches.enter_context(
                    patch.object(
                        activity_feed_ui.FeedPresentation,
                        "after_paint",
                        lambda *_: feed_fault_exercised.append(True),
                    )
                )
            measure = deploy_order_ui.PaneOperations.measure

            def bounded_feed(self, *args, **kwargs):
                return measure(self, *args, **dict(kwargs, timeout_s=0.25))

            patches.enter_context(
                patch.object(deploy_order_ui.PaneOperations, "measure", bounded_feed)
            )
        if fault == "reanalysis_failed":
            overview = env.manager.find_dependencies_overview
            calls = []

            def fail_second(*a, **k):
                calls.append(True)
                if len(calls) > 1:
                    raise PermissionError("reanalysis denied")
                return overview(*a, **k)

            patches.enter_context(
                patch.object(env.manager, "find_dependencies_overview", fail_second)
            )
        if fault == "row_factory_failed":
            patches.enter_context(
                patch.object(
                    dependency_analyzer_ui.DependencyAnalyzerPane,
                    "_create_missing_row",
                    side_effect=ValueError("invalid dependency row"),
                )
            )
        if suite == "dependency" and fault in {
            "missing_logical_row",
            "scrambled_logical_rows",
            "unallocated_dependency_viewport",
            "missing_dependency_binding",
            "stale_dependency_paint",
        }:
            render = dependency_analyzer_ui.DependencyAnalyzerPane._render_items

            def incomplete(pane):
                render(pane)
                if fault == "missing_logical_row":
                    pane.row_model.remove(pane.row_model.get_n_items() - 1)
                elif fault == "scrambled_logical_rows":
                    records = list(pane.row_model)
                    pane.row_model.splice(0, len(records), list(reversed(records)))
                elif fault == "unallocated_dependency_viewport":
                    pane.row_list.set_visible(False)

            patches.enter_context(
                patch.object(
                    dependency_analyzer_ui.DependencyAnalyzerPane, "_render_items", incomplete
                )
            )
            if fault == "missing_dependency_binding":
                bind = dependency_analyzer_ui.DependencyAnalyzerPane._bind_list_item

                def missing_binding(pane, factory, item):
                    bind(pane, factory, item)
                    if item.get_item().spec is not None:
                        item.set_child(None)

                patches.enter_context(
                    patch.object(
                        dependency_analyzer_ui.DependencyAnalyzerPane,
                        "_bind_list_item",
                        missing_binding,
                    )
                )
            if fault == "stale_dependency_paint":
                patches.enter_context(
                    patch.object(
                        dependency_analyzer_ui.DependencyPresentation,
                        "after_paint",
                        lambda *args: None,
                    )
                )
            measure = deploy_order_ui.PaneOperations.measure

            def bounded_dependency(self, *args, **kwargs):
                return measure(self, *args, **dict(kwargs, timeout_s=0.2))

            patches.enter_context(
                patch.object(deploy_order_ui.PaneOperations, "measure", bounded_dependency)
            )
        kwargs = dict(window=window, mod_view=original, env=env, watchdog=None)

        def scroll(*a, **k):
            return OperationObservation.inapplicable("No scrolling in correctness probe")

        try:
            if suite == "analytics":
                result = analytics_ui.run_analytics_ui_benchmark(**kwargs)
            elif suite == "dependency":
                result = dependency_analyzer_ui.run_dependency_analyzer_ui_benchmark(
                    **kwargs, simulate_smooth_scroll_fn=scroll
                )
            elif suite == "activity":
                result = activity_feed_ui.run_activity_feed_ui_benchmark(**kwargs, count=30)
            else:
                result = deploy_order_ui.run_deploy_order_ui_benchmark(
                    **kwargs, simulate_smooth_scroll_fn=scroll
                )
        except (ValueError, OSError) as exc:
            if suite == "activity":
                assert getattr(window, "manager", None) is None
            return {
                "error": type(exc).__name__,
                "message": str(exc),
                "restored": window.get_child() == original,
                "feed_fault_exercised": bool(feed_fault_exercised),
            }
        assert window.get_child() == original
        if suite == "deploy":
            assert len(seen) >= 2

            def validate():
                orders = env.db.deploy_order.get_ordered_mods(env.game_id, env.profile_id)
                assert orders
                links = [p for p in env.plugin.deployment_root.rglob("*") if p.is_symlink()]
                assert links and all(p.is_file() for p in links)
                manifests = [
                    json.loads((p / ".dmm_manifest.json").read_text())
                    for p in env.staged_dirs.values()
                ]
                assert manifests and all(manifests)

            run_loop_background_task(validate)
        if suite == "activity":
            feed, _ = run_loop_background_task(lambda: env.manager.get_activity_feed(env.game_id))
            assert len(feed) == result["Activity Feed Load & Cards"]["count"] - 1
            if fault == "dismiss_delayed":
                assert dismissed
        return {"metrics": result, "restored": True}
    finally:
        assert all(not clock.handler_is_connected(handler) for clock, handler in paint_handlers)
        patches.close()
        window.destroy()
        run_loop_background_task(lambda: environment.__exit__(None, None, None))


@pytest.mark.parametrize("suite", ["deploy", "dependency", "analytics", "activity"])
def test_pane_operations_finish_in_seeded_environment(suite):
    result = run_isolated(__name__, "_probe_pane", {"suite": suite})
    assert "metrics" in result, result
    assert result["restored"]
    measured = [
        m
        for name, m in result["metrics"].items()
        if not name.startswith("_") and m["status"] == "completed"
    ]
    assert measured and all(m["sample_count"] > 0 for m in measured)


@pytest.mark.parametrize("fault", ["context", "wrong_report", "never", "stale"])
def test_analytics_rejects_wrong_or_missing_report(fault):
    if fault in ("never", "stale"):
        with pytest.raises(TimeoutError):
            run_isolated(__name__, "_probe_pane", {"suite": "analytics", "fault": fault})
        return
    result = run_isolated(__name__, "_probe_pane", {"suite": "analytics", "fault": fault})
    assert result["error"] in ("ValueError", "TimeoutError")
    assert result["restored"]


@pytest.mark.parametrize("fault", ["dismiss_failed", "dismiss_false", "dismiss_delayed"])
def test_dismissal_requires_persistence_and_visible_change(fault):
    result = run_isolated(__name__, "_probe_pane", {"suite": "activity", "fault": fault})
    if fault == "dismiss_delayed":
        assert result["metrics"]["Activity Feed In-Place Dismissal"]["status"] == "completed"
    else:
        assert result["error"] in ("PermissionError", "ValueError")
    assert result["restored"]


@pytest.mark.parametrize(
    "fault", ["missing_feed_card", "scrambled_feed_cards", "unallocated_feed", "stale_feed_paint"]
)
def test_feed_requires_complete_ordered_allocated_and_freshly_painted_page(fault):
    with pytest.raises(TimeoutError):
        run_isolated(__name__, "_probe_pane", {"suite": "activity", "fault": fault})


@pytest.mark.parametrize("suite", ["deploy", "dependency"])
def test_load_failures_do_not_become_successful_rows(suite):
    result = run_isolated(__name__, "_probe_pane", {"suite": suite, "fault": "load_failed"})
    assert result["error"] == "PermissionError"


def test_reanalysis_error_rejects_old_overview():
    result = run_isolated(
        __name__, "_probe_pane", {"suite": "dependency", "fault": "reanalysis_failed"}
    )
    assert result["error"] == "PermissionError"


def test_dependency_materialization_error_cannot_pass_as_empty_success():
    result = run_isolated(
        __name__, "_probe_pane", {"suite": "dependency", "fault": "row_factory_failed"}
    )
    assert result["error"] == "ValueError"
    assert result["restored"]


@pytest.mark.parametrize(
    "fault",
    [
        "missing_logical_row",
        "scrambled_logical_rows",
        "unallocated_dependency_viewport",
        "missing_dependency_binding",
        "stale_dependency_paint",
    ],
)
def test_dependency_completion_requires_logical_content_allocated_cells_and_fresh_paint(fault):
    with pytest.raises(TimeoutError):
        run_isolated(__name__, "_probe_pane", {"suite": "dependency", "fault": fault})


@pytest.mark.parametrize("fault", ["apply_failed", "relink_failed"])
def test_deploy_mutation_errors_reject_success_rows(fault):
    result = run_isolated(__name__, "_probe_pane", {"suite": "deploy", "fault": fault})
    assert result["error"] == "OSError"
    assert result["restored"]


def _probe_setup_faults(suite: str) -> list[dict]:
    return [
        _probe_pane(suite=suite, fault=fault)
        for fault in ("missing_frame_clock", "paint_connect_failed", "pane_construction_failed")
    ]


@pytest.mark.parametrize("suite", ["deploy", "dependency", "activity"])
def test_pane_setup_failures_restore_window_and_release_paint_handler(suite):
    results = run_isolated(__name__, "_probe_setup_faults", {"suite": suite})
    assert len(results) == 3
    assert all(item["error"] == "ValueError" and item["restored"] for item in results)


@pytest.mark.parametrize("fault", ["missing_model_item", "scrambled_model", "unallocated_viewport"])
def test_deploy_completion_requires_ordered_model_and_allocated_new_viewport(fault):
    with pytest.raises(TimeoutError):
        run_isolated(__name__, "_probe_pane", {"suite": "deploy", "fault": fault})


def _probe_teardown() -> dict:
    from types import SimpleNamespace

    from gi.repository import GLib

    from docker.scenarios.scenario_lib.suites.deploy_order_ui import PaneOperations
    from dunamodmanager.gui.utils.async_helpers import run_in_background

    module = SimpleNamespace(run_in_background=run_in_background)
    released = threading.Event()
    finished = threading.Event()
    callbacks = []

    def work():
        assert released.wait(3)
        finished.set()

    def release():
        released.set()
        return False

    try:
        with PaneOperations(None, module) as operations:

            def fail_after_launch():
                module.run_in_background(work, lambda _: callbacks.append("late"))
                GLib.idle_add(release)
                raise ValueError("owner failed")

            operations.measure(fail_after_launch)
    except ValueError:
        pass
    assert finished.is_set() and not callbacks
    assert module.run_in_background is run_in_background
    with PaneOperations(None, module) as operations:
        result = operations.measure(
            lambda: module.run_in_background(lambda: 42, callbacks.append), worker=True
        )
    return {"callbacks": callbacks, "status": result.status}


def test_failed_phase_drains_workers_suppresses_late_callbacks_and_recovers():
    result = run_isolated(__name__, "_probe_teardown", {})
    assert result == {"callbacks": [42], "status": "completed"}


def test_activity_seed_failure_does_not_replace_window_manager():
    result = run_isolated(__name__, "_probe_pane", {"suite": "activity", "fault": "seed_failed"})
    assert result["error"] == "OSError"
    assert result["restored"]
