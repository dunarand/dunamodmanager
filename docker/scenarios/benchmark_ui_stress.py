#!/usr/bin/env python3
"""Duna Mod Manager — GTK 4 Main-Loop Responsiveness and Scheduling Benchmark.

Measures GLib heartbeat dispatch latency while mod operations run in workers and
bind to UI models. Application selection, whole-text search with the production
150 ms debounce, category actions, and pane operations retain completion checks.
Additional switch/search fixtures and the minimum 50 feed events are disclosed
per suite. Heartbeats do not measure rendered display frames or GPU presentation.

Designed to run inside the Docker development container environment (or with DMM_DEV_ALLOW_HOST=1)
under Broadway (GDK_BACKEND=broadway) or active Wayland/X11 display.

Usage:
  python docker/scenarios/benchmark_ui_stress.py --suite filter --count 6 --fps 60 --json
  Optional: --extract-mode {mock,real}, --mock / --real, --trials N, --warmup N,
  --compare PATH, -o OUTPUT. Trial session time includes public process launch/reaping;
  child_session_wall_s covers only the child runner through environment cleanup.
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import logging
import math
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

# Add project root and src to sys.path so script runs in standalone container or on host
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dunamodmanager.core.utils.atomic_io import atomic_write_json


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container or explicitly permitted."""
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "benchmark_ui_stress.py performs high-scale simulation and UI benchmark operations.\n"
            "Run via container CLI: ./docker/run.sh benchmark-ui [--suite SUITE] [--count N]\n"
            "To override this check for sandboxed host testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def ensure_display_backend() -> str:
    """Verify the connection provided by the supervisor or native display owner."""
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk

    Adw.init()
    disp = Gdk.Display.get_default()
    if disp is None:
        raise RuntimeError("Benchmark could not connect to its requested GTK display")
    return type(disp).__name__


if TYPE_CHECKING:
    from dunamodmanager.core.db.repositories.tags_repo import TagsRepository
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

logger = logging.getLogger(__name__)


from docker.scenarios.scenario_lib.benchmark_observer import (
    HeartbeatWatchdog,
    MeasuredDuration,
    observe_operation,
    run_loop_background_task,
    run_loop_task,
    simulate_smooth_scroll,
    simulate_wheel_scroll,
)
from docker.scenarios.scenario_lib.benchmark_results import (
    IncompatibleBenchmarkError,
    build_benchmark_envelope,
    compare_benchmark_results,
    describe_workload,
    extract_benchmark_json,
    finalize_result,
    format_benchmark_json,
    get_benchmark_provenance,
    operation_throughput,
    print_comparison_report,
    print_workload_disclosure,
    stable_fingerprint,
)
from docker.scenarios.scenario_lib.benchmark_text import TextReport


def _run_filter_and_tags_ui_benchmark(
    mod_view: ModColumnView,
    tags_repo: TagsRepository,
    test_mods: list[Any],
    count: int,
    watchdog: HeartbeatWatchdog,
) -> dict[str, dict[str, Any]]:
    """Measure component-only in-place tag updates."""
    from gi.repository import Gtk

    from dunamodmanager.gui.models import ModItem

    metrics: dict[str, dict[str, Any]] = {}

    # UI In-Place Tag Operations
    p6_start = watchdog.mark_point()
    mod_uids = [
        item.mod_uid
        for i in range(mod_view.list_store.get_n_items())
        if isinstance((item := mod_view.list_store.get_item(i)), ModItem)
    ]

    def prepare_tags():
        tag_id = tags_repo.create_tag("benchgame", "BenchmarkTag", description="UI Stress Tag")
        tags_repo.add_mod_tags_batch("benchgame", mod_uids, tag_id)
        return tag_id

    tag_id, t_tag_db = run_loop_background_task(prepare_tags)

    def _update_tags_in_place() -> None:
        for i in range(mod_view.list_store.get_n_items()):
            item = mod_view.list_store.get_item(i)
            if isinstance(item, ModItem):
                item.update_from_dict({"user_tags": [{"tag_id": tag_id, "name": "BenchmarkTag"}]})
        mod_view.filter.changed(Gtk.FilterChange.DIFFERENT)

    elapsed_p6 = run_loop_task(_update_tags_in_place, settle_ms=50)
    p6_end = watchdog.mark_point()

    p6_stats = watchdog.get_stats_slice(p6_start, p6_end)
    metrics["UI In-Place Tag Updates"] = {
        "count": count,
        "unit": "items",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": elapsed_p6,
        "throughput": operation_throughput(count, elapsed_p6),
        **p6_stats,
        **elapsed_p6.observation.as_metrics(),
    }

    return metrics


def _run_column_sorting_ui_benchmark(
    mod_view: ModColumnView,
    count: int,
    watchdog: HeartbeatWatchdog,
) -> dict[str, dict[str, Any]]:
    """Execute column header sorting benchmarks across string and multisorter columns."""
    from gi.repository import Gtk

    metrics: dict[str, dict[str, Any]] = {}

    sort_targets = [
        ("Title", Gtk.SortType.ASCENDING, "Mod List Column Sort (Title Asc)"),
        ("Title", Gtk.SortType.DESCENDING, "Mod List Column Sort (Title Desc)"),
        ("Status", Gtk.SortType.ASCENDING, "Mod List Column Sort (Status)"),
    ]

    from docker.scenarios.scenario_lib.application_interactions import model_items
    from docker.scenarios.scenario_lib.suites.deploy_order_ui import phase
    from dunamodmanager.core.models.enums import ModStatus

    items = model_items(mod_view.list_store)
    statuses = (ModStatus.ENABLED, ModStatus.DISABLED, ModStatus.DOWNLOADED)
    for i, item in enumerate(items):
        status = str(statuses[i % 3])
        item.update_from_dict(
            {"status": status, "files": [{"file_name": item.active_file_name, "status": status}]}
        )
    for col_key, direction, metric_name in sort_targets:
        col = mod_view.column_objects[col_key]

        def _sort_start(
            done: Callable[[Any], None],
            _fail: Callable[[Exception], None],
            target_col=col,
            target_dir=direction,
        ) -> None:
            mod_view.column_view.sort_by_column(target_col, target_dir)
            done(None)

        observation = observe_operation(
            _sort_start,
            watchdog=watchdog,
        )
        ordered = model_items(mod_view.sort_model)
        sorter = mod_view.sort_model.get_sorter()
        if sorter is None:
            raise AssertionError("Sort model missing sorter")
        if any(
            sorter.compare(left, right) == Gtk.Ordering.LARGER
            for left, right in zip(ordered, ordered[1:])
        ):
            raise AssertionError("Column sort did not produce sorted results")
        if col_key == "Title":
            titles = [item.title for item in ordered]
            if titles != sorted(
                titles, key=str.casefold, reverse=direction == Gtk.SortType.DESCENDING
            ):
                raise AssertionError("Title column has unexpected ordering")
        metrics[metric_name] = {
            **phase(observation, len(items), "items (column sort component)"),
            "ordered_ids": [item.mod_uid for item in ordered],
            "ordered_statuses": [item.active_status for item in ordered],
        }

    return metrics


def run_benchmarks(
    count: int = 100,
    fps: int = 60,
    suite: str = "all",
    extract_mode: str = "mock",
    trials: int = 1,
    warmup: int = 0,
    checkpoint_path: str | None = None,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Run with an external deadline and ownership of non-cancellable workers.

    When trials > 1 or warmup > 0, executes repeated trials in independent owned processes,
    excluding warmup runs from the summary statistics while preserving per-trial raw results.
    """
    from docker.scenarios.scenario_lib.benchmark_process import run_isolated
    from docker.scenarios.scenario_lib.benchmark_trials import run_repeated_benchmark

    if extract_mode not in ("mock", "real"):
        raise ValueError(f"Invalid extract_mode: {extract_mode!r}")

    def single_runner() -> dict[str, Any]:
        started = time.perf_counter()
        result = run_isolated(
            "docker.scenarios.benchmark_ui_stress",
            "_run_benchmarks",
            {"count": count, "fps": fps, "suite": suite, "extract_mode": extract_mode},
            timeout_s=timeout_s,
            display=True,
        )
        finalize_result(result)
        result["timing"]["child_session_wall_s"] = result["timing"]["session_wall_s"]
        result["timing"]["session_wall_s"] = time.perf_counter() - started
        result["_summary"]["session_wall_s"] = result["timing"]["session_wall_s"]
        result["_meta"]["session_wall_clock_s"] = result["timing"]["session_wall_s"]
        return result

    if trials == 1 and warmup == 0 and checkpoint_path is None:
        return single_runner()

    return run_repeated_benchmark(
        single_runner,
        trials=trials,
        warmup=warmup,
        checkpoint_path=checkpoint_path,
        failure_context={
            "driver": "benchmark_ui_stress",
            "suite": suite,
            "requested_count": count,
            "requested_mode": extract_mode,
            "effective_mode": None,
            "dimensions": {},
        },
    )


def _run_benchmarks(
    count: int = 100, fps: int = 60, suite: str = "all", extract_mode: str = "mock"
) -> dict[str, Any]:
    """Execute GTK work inside the owned session process."""
    child_started = time.perf_counter()
    display_backend = ensure_display_backend()

    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gtk

    from docker.scenarios.scenario_lib.suites import (
        run_activity_feed_ui_benchmark,
        run_analytics_ui_benchmark,
        run_dependency_analyzer_ui_benchmark,
        run_deploy_order_ui_benchmark,
        run_game_switch_ui_benchmark,
    )
    from dunamodmanager.core.models.enums import ModStatus
    from dunamodmanager.gui.models import ModItem
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

    if extract_mode not in ("mock", "real"):
        raise ValueError(f"Invalid extract_mode: '{extract_mode}'. Expected 'mock' or 'real'.")

    metrics: dict[str, dict[str, Any]] = {}
    sub_suites = {}

    def include_suite(name, result):
        metadata = result.pop("_meta", None)
        if metadata and "effective_payload_mode" in metadata:
            sub_suites[name] = metadata
        else:
            metadata = metadata or {}
            sub_suites[name] = {
                **core_workload,
                "scope": name,
                **metadata,
                "dimensions": {**core_workload["dimensions"], **metadata.get("dimensions", {})},
                "topology_fingerprint": stable_fingerprint(
                    [core_workload["topology_fingerprint"], metadata.get("topology_fingerprint")]
                ),
            }
        metrics.update(result)

    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment

    environment_context = benchmark_environment()
    env, _ = run_loop_background_task(environment_context.__enter__)
    window = None
    watchdog = None
    try:
        db_mgr = env.db
        plugin = env.plugin
        game_root = plugin.deployment_root
        tags_repo = db_mgr.tags
        # Instantiate UI shell and ColumnView
        from docker.scenarios.scenario_lib.suites.deploy_order_ui import BenchmarkUIWindow

        window = BenchmarkUIWindow(title="DMM Headless UI Benchmark")
        window.set_default_size(1280, 800)
        mod_view = ModColumnView(window=window)
        window.set_child(mod_view)
        window.present()

        watchdog = HeartbeatWatchdog(fps=fps)
        watchdog.start()

        overall_t0 = time.perf_counter()

        # -------------------------------------------------------------
        # Procedural Catalog Generation & Archive Building
        # -------------------------------------------------------------
        p1_start = watchdog.mark_point()

        def _bg_generate_catalog() -> tuple[Any, dict[tuple[int, int], Path], float, float]:
            return env.prepare(count, extract_mode)

        res_p1, elapsed_p1 = run_loop_background_task(
            _bg_generate_catalog, settle_ms=50, timeout_s=max(60.0, count * 0.35)
        )
        catalog, built_archives, t_gen_fs, t_gen_db = res_p1
        p1_end = watchdog.mark_point()

        p1_stats = watchdog.get_stats_slice(p1_start, p1_end)
        metrics["Catalog Generation"] = {
            "count": count,
            "unit": "mods",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_p1,
            "throughput": operation_throughput(count, elapsed_p1),
            **elapsed_p1.observation.as_metrics(),
            **p1_stats,
        }

        # -------------------------------------------------------------
        # Mod List Population / Batch Insertion
        # -------------------------------------------------------------
        p2_start = watchdog.mark_point()
        test_mods = catalog.mods[:count]
        # Construct ModItem instances from DB/catalog metadata
        mod_items = [
            ModItem(
                mod_uid=env.identities[mod.mod_id],
                title=mod.name,
                author=getattr(mod, "author", f"Author {mod.mod_id}"),
                categories=getattr(mod, "category", "General"),
                status=str(ModStatus.DOWNLOADED),
                active_file_name=(
                    mod.get_revision("installed").files[0].file_name
                    if mod.get_revision("installed")
                    else ""
                ),
                files=(
                    [
                        {
                            "file_name": mod.get_revision("installed").files[0].file_name,
                            "status": str(ModStatus.DOWNLOADED),
                            "version": "1.0.0",
                        }
                    ]
                    if mod.get_revision("installed")
                    else []
                ),
            )
            for mod in test_mods
        ]

        def _populate_progressively(done, fail):
            mod_view.populate_items(
                mod_items,
                progressive=True,
                initial_count=12,
                chunk_size=18,
                on_finished=lambda: done(None),
            )

        elapsed_p2 = MeasuredDuration(
            observe_operation(_populate_progressively, settle_ms=80, timeout_s=10)
        )
        p2_end = watchdog.mark_point()

        p2_stats = watchdog.get_stats_slice(p2_start, p2_end)
        metrics["Mod List Population"] = {
            "count": count,
            "unit": "mods",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_p2,
            "throughput": operation_throughput(count, elapsed_p2),
            **elapsed_p2.observation.as_metrics(),
            **p2_stats,
        }

        # -------------------------------------------------------------
        # Active Background Deployment
        # -------------------------------------------------------------
        p3_start = watchdog.mark_point()
        total_staged_bytes = 0
        total_staged_files = 0

        def _bg_deploy_task() -> tuple[float, float, int]:
            nonlocal total_staged_bytes, total_staged_files
            t0 = time.perf_counter()
            env.stage()
            env.enable()
            elapsed = time.perf_counter() - t0
            payloads = [
                p
                for directory in env.staged_dirs.values()
                for p in directory.rglob("*")
                if p.is_file() and not p.name.startswith(".dmm")
            ]
            total_staged_files = len(payloads)
            total_staged_bytes = sum(p.stat().st_size for p in payloads)
            links = sum(p.is_symlink() for p in game_root.rglob("*"))
            return elapsed, time.perf_counter() - t0 - elapsed, links

        def _on_deploy_ui_success(res: tuple[float, float, int]) -> None:
            # Update ModItem statuses in list_store on main thread
            for i in range(mod_view.list_store.get_n_items()):
                item = mod_view.list_store.get_item(i)
                if isinstance(item, ModItem):
                    item.update_from_dict({"status": str(ModStatus.ENABLED)})

        deploy_res, elapsed_p3 = run_loop_background_task(
            _bg_deploy_task,
            on_ui_success=_on_deploy_ui_success,
            settle_ms=80,
            timeout_s=max(60.0, count * 0.35),
        )
        elapsed, validation_s, symlink_count = deploy_res
        p3_end = watchdog.mark_point()

        p3_stats = watchdog.get_stats_slice(p3_start, p3_end)
        metrics["Active BG Deployment"] = {
            "count": count,
            "unit": f"mods ({symlink_count} links)",
            "mode": extract_mode,
            "actual_bytes": total_staged_bytes,
            "fs_s": None,
            "db_s": None,
            "backend_action_s": elapsed,
            "validation_s": validation_s,
            "ui_completion_s": float(elapsed_p3),
            "elapsed_endpoint": "dispatch through worker census and UI status callback",
            "throughput": operation_throughput(count, float(elapsed_p3)),
            **elapsed_p3.observation.as_metrics(),
            **p3_stats,
        }
        core_workload, _ = run_loop_background_task(
            lambda: describe_workload(env, extract_mode, "column_view_batch_lifecycle")
        )
        sub_suites["core"] = core_workload
        core_workload.update(
            setup_wall_s=t_gen_fs + t_gen_db,
            setup_scope="catalog/archive/DB preparation only; environment/window setup excluded",
        )

        # -------------------------------------------------------------
        # Mod List Drag & Wheel Scroll (Virtualized ColumnView)
        # -------------------------------------------------------------
        if suite in ("all", "scroll"):
            # Continuous Drag Scroll (Coarse linear sweep)
            p4_drag_start = watchdog.mark_point()
            drag_duration = simulate_smooth_scroll(mod_view.col_scroll, duration_s=1.5, fps=fps)
            p4_drag_end = watchdog.mark_point()

            p4_drag_stats = watchdog.get_stats_slice(p4_drag_start, p4_drag_end)
            metrics["Mod List Drag Scroll"] = {
                "count": count,
                "unit": "items (drag sweep)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": drag_duration,
                "throughput": None,
                **p4_drag_stats,
                **drag_duration.as_metrics(),
            }

            # Discrete Wheel Scroll (Native EventControllerScroll)
            p4_wheel_start = watchdog.mark_point()
            wheel_duration = simulate_wheel_scroll(
                mod_view.col_scroll, notch_count=30, interval_s=0.025
            )
            p4_wheel_end = watchdog.mark_point()

            p4_wheel_stats = watchdog.get_stats_slice(p4_wheel_start, p4_wheel_end)
            metrics["Mod List Wheel Scroll"] = {
                "count": count,
                "unit": "items (wheel notches)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": wheel_duration,
                "throughput": None,
                **p4_wheel_stats,
                **wheel_duration.as_metrics(),
            }

        # -------------------------------------------------------------
        # Mod List Column Sorting
        # -------------------------------------------------------------
        if suite in ("all", "core", "sort"):
            sort_metrics = _run_column_sorting_ui_benchmark(
                mod_view=mod_view,
                count=count,
                watchdog=watchdog,
            )
            metrics.update(sort_metrics)

        # -------------------------------------------------------------
        # UI Filter, Search, & In-Place Tag Operations
        # -------------------------------------------------------------
        if suite in ("all", "core", "filter"):
            filter_metrics = _run_filter_and_tags_ui_benchmark(
                mod_view=mod_view,
                tags_repo=tags_repo,
                test_mods=test_mods,
                count=count,
                watchdog=watchdog,
            )
            metrics.update(filter_metrics)
            from docker.scenarios.scenario_lib.application_search import run_application_search

            include_suite(
                "application-search", run_application_search(env, watchdog, count, extract_mode)
            )

        # -------------------------------------------------------------
        # Deploy Order View, Scroll, & Mutation Suite
        # -------------------------------------------------------------
        if suite in ("all", "scroll", "deploy-order"):
            do_ui_metrics = run_deploy_order_ui_benchmark(
                window=window,
                mod_view=mod_view,
                env=env,
                watchdog=watchdog,
                simulate_smooth_scroll_fn=simulate_smooth_scroll,
                fps=fps,
                include_mutations=(suite in ("all", "deploy-order")),
                simulate_wheel_scroll_fn=simulate_wheel_scroll,
            )
            include_suite("deploy-order", do_ui_metrics)

        # -------------------------------------------------------------
        # Dependency Analyzer View, Scroll, Filter & Reanalyze
        # -------------------------------------------------------------
        if suite in ("all", "scroll", "dep-analyzer", "dependencies"):
            dep_ui_metrics = run_dependency_analyzer_ui_benchmark(
                window=window,
                mod_view=mod_view,
                env=env,
                watchdog=watchdog,
                simulate_smooth_scroll_fn=simulate_smooth_scroll,
                fps=fps,
                include_actions=(suite in ("all", "dep-analyzer", "dependencies")),
                simulate_wheel_scroll_fn=simulate_wheel_scroll,
            )
            include_suite("dep-analyzer", dep_ui_metrics)

        # -------------------------------------------------------------
        # Game Switch UI Transitions
        # -------------------------------------------------------------
        if suite in ("all", "game-switch"):
            switch_ui_metrics = run_game_switch_ui_benchmark(
                env=env,
                watchdog=watchdog,
                count_per_game=max(count // 2, 3),
                extract_mode=extract_mode,
            )
            include_suite("game-switch", switch_ui_metrics)

        # -------------------------------------------------------------
        # Mod Analytics UI
        # -------------------------------------------------------------
        if suite in ("all", "analytics"):
            analytics_ui_metrics = run_analytics_ui_benchmark(
                window=window,
                mod_view=mod_view,
                env=env,
                watchdog=watchdog,
                fps=fps,
                include_canvas_export=(suite in ("all", "analytics")),
            )
            include_suite("analytics", analytics_ui_metrics)

        # -------------------------------------------------------------
        # Activity Feed Pagination & UI Hitch Benchmark
        # -------------------------------------------------------------
        if suite in ("all", "activity-feed"):
            activity_feed_metrics = run_activity_feed_ui_benchmark(
                window=window,
                mod_view=mod_view,
                env=env,
                watchdog=watchdog,
                fps=fps,
                count=max(count, 50),
                include_dismissal=(suite in ("all", "activity-feed")),
            )
            include_suite("activity-feed", activity_feed_metrics)

        # -------------------------------------------------------------
        # Active Background Teardown
        # -------------------------------------------------------------
        p12_start = watchdog.mark_point()

        def _bg_teardown_task() -> tuple[float, float]:
            t0 = time.perf_counter()
            env.disable()
            env.delete()
            return time.perf_counter() - t0, 0.0

        def _on_teardown_ui_success(res: tuple[float, float]) -> None:
            mod_view.list_store.remove_all()

        td_res, elapsed_p12 = run_loop_background_task(
            _bg_teardown_task,
            on_ui_success=_on_teardown_ui_success,
            settle_ms=50,
            timeout_s=max(60.0, count * 0.35),
        )
        t_td_fs, t_td_db = td_res
        p12_end = watchdog.mark_point()

        p12_stats = watchdog.get_stats_slice(p12_start, p12_end)
        metrics["Active BG Teardown"] = {
            "count": count,
            "unit": "mods",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_p12,
            "throughput": operation_throughput(count, elapsed_p12),
            **elapsed_p12.observation.as_metrics(),
            **p12_stats,
            "phase": "cleanup",
        }

        watchdog.stop()
        overall_ui_elapsed = time.perf_counter() - overall_t0

        dims = core_workload["dimensions"]
        total_settle_sampling = sum(
            (data.get("settle_s", 0.0) or 0.0)
            + (data.get("sampling_s", 0.0) or 0.0)
            + (data.get("priming_s", 0.0) or 0.0)
            for data in metrics.values()
            if not data.get("composite")
        )
        summary_stats = watchdog.get_measured_stats()

        op_wall = sum(
            (data.get("elapsed_s") or 0.0)
            for name, data in metrics.items()
            if not data.get("composite")
            and name not in ("Catalog Generation", "Active BG Teardown")
        )

        renderer_obj = window.get_renderer()
        if renderer_obj is not None:
            gtype = getattr(renderer_obj, "__gtype__", None)
            renderer = getattr(gtype, "name", None) or type(renderer_obj).__name__
        else:
            renderer = None
        toolkit_version = (
            f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}.{Gtk.get_micro_version()}; "
            f"Adw {Adw.get_major_version()}.{Adw.get_minor_version()}.{Adw.get_micro_version()}"
        )
        prov, _ = run_loop_background_task(
            lambda: get_benchmark_provenance(
                driver="benchmark_ui_stress",
                backend=display_backend,
                toolkit="GTK 4 / Libadwaita",
                renderer=renderer,
                toolkit_version=toolkit_version,
                seed={name: data["seed"] for name, data in sub_suites.items()},
                topology_fingerprint=stable_fingerprint(
                    {name: data["topology_fingerprint"] for name, data in sub_suites.items()}
                ),
                dev_flags={"extract_mode": extract_mode, "fps": fps},
            )
        )

        summary = {
            "mode": extract_mode,
            "operations_wall_s": op_wall,
            "session_wall_s": overall_ui_elapsed,
            "setup_wall_s": t_gen_fs + t_gen_db,
            "settle_sampling_wall_s": total_settle_sampling,
            "fs_time_s": None,
            "db_time_s": None,
            "min_latency_ms": summary_stats["min_latency_ms"],
            "avg_latency_ms": summary_stats["avg_latency_ms"],
            "p50_latency_ms": summary_stats["p50_latency_ms"],
            "p90_latency_ms": summary_stats["p90_latency_ms"],
            "p95_latency_ms": summary_stats["p95_latency_ms"],
            "p99_latency_ms": summary_stats["p99_latency_ms"],
            "max_latency_ms": summary_stats["max_latency_ms"],
            "max_hitch_ms": summary_stats["max_hitch_ms"],
            "total_ticks": summary_stats["total_ticks"],
            "delayed_ticks": summary_stats.get("delayed_ticks", 0),
            "delayed_pct": summary_stats.get("delayed_pct", 0.0),
            "scheduling_delays_33ms": summary_stats.get("scheduling_delays_33ms", 0),
            "dropped_frames": summary_stats.get("dropped_frames"),
            "dropped_pct": summary_stats.get("dropped_pct"),
            "hitches_50ms": summary_stats.get("hitches_50ms", 0),
            "freezes_100ms": summary_stats.get("freezes_100ms", 0),
            "rendered_frames": None,
        }

        meta_extra = {
            "fps": fps,
            "target_interval_ms": watchdog.target_interval_ms,
            "scheduled_interval_ms": watchdog.interval_timeout_ms,
            "scheduled_hz": 1000 / watchdog.interval_timeout_ms,
            "delayed_threshold_ms": watchdog.delayed_threshold_ms,
            "display_backend": display_backend,
        }

        envelope = build_benchmark_envelope(
            driver="benchmark_ui_stress",
            suite=suite,
            requested_count=count,
            requested_mode=extract_mode,
            effective_mode=extract_mode,
            provenance=prov,
            workload_dimensions=dims,
            operations=metrics,
            session_wall_s=overall_ui_elapsed,
            setup_wall_s=t_gen_fs + t_gen_db,
            operations_wall_s=op_wall,
            settle_sampling_wall_s=total_settle_sampling,
            sub_suites=sub_suites,
            summary=summary,
            meta_extra=meta_extra,
        )

    finally:
        cleanup_started = time.perf_counter()
        if watchdog is not None:
            watchdog.stop()
        if window is not None:
            window.destroy()
        run_loop_background_task(lambda: environment_context.__exit__(None, None, None))

    envelope["timing"]["child_cleanup_wall_s"] = time.perf_counter() - cleanup_started
    envelope["timing"]["session_wall_s"] = time.perf_counter() - child_started
    envelope["_summary"]["session_wall_s"] = envelope["timing"]["session_wall_s"]
    envelope["_meta"]["session_wall_clock_s"] = envelope["timing"]["session_wall_s"]
    return envelope


def _format_size(num_bytes: int | None) -> str:
    """Render byte count in human-readable notation (GB, MB)."""
    val = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


def print_report(metrics: dict[str, Any], count: int, fps: int = 60) -> None:
    """Render structured ASCII benchmark profile table and summary."""
    if "operations" in metrics and isinstance(metrics["operations"], dict):
        op_metrics = metrics["operations"]
    else:
        op_metrics = {
            k: v
            for k, v in metrics.items()
            if not k.startswith("_") and isinstance(v, dict) and "count" in v
        }
    report = TextReport()
    meta = metrics.get("_meta", {})
    print_workload_disclosure(metrics)
    summary = metrics.get("_summary", {})

    def latency(data, key):
        value = data.get(key)
        return f"{value:.1f} ms" if value is not None else "unavailable"

    def delays(data):
        ticks = data.get("delayed_ticks", data.get("dropped_frames"))
        percent = data.get("delayed_pct", data.get("dropped_pct"))
        return f"{ticks} ({percent:.1f}%)" if percent is not None else "unavailable"

    gen_time = meta.get("generation_time_s")
    if gen_time is not None:
        report.text(f"[benchmark] Synthetic modlist generation: {gen_time:.4f}s ({count} mods)\n")

    if not op_metrics:
        report.text(
            f"[benchmark] Status: {metrics.get('status', 'unavailable')}; "
            "no valid operation samples."
        )
        return
    report.text(f"[benchmark] Status: {metrics.get('status', 'unavailable')}")

    summary_data = metrics.get("summary", {})
    if summary_data.get("valid_trials_analyzed", 0) > 0:
        total_runs = summary_data.get("trials_total")
        warmup_ex = summary_data.get("warmup_trials_excluded")
        valid_an = summary_data.get("valid_trials_analyzed")
        report.text(
            f"[benchmark] Repeated trials: {total_runs} runs "
            f"({warmup_ex} warmup excluded, {valid_an} valid analyzed - reporting median/spread)\n"
        )

    total_logical_bytes = meta.get("logical_bytes", 0)
    size_str = _format_size(total_logical_bytes)
    target_int_ms = meta.get("target_interval_ms", 1000.0 / fps)

    report.text("=" * report.width)
    report.text("Duna Mod Manager — GTK 4 Headless Main-Loop Responsiveness & Hitch Profile")
    report.text("=" * report.width)
    report.text(
        f"Scale: {count} mods ({size_str}) | Heartbeat Target: {fps} Hz ({target_int_ms:.1f} ms)"
    )
    rows = []
    for data in op_metrics.values():
        row = [
            f"{data[key]:.4f}s" if data.get(key) is not None else "-"
            for key in ("fs_s", "db_s", "elapsed_s")
        ]
        row.extend(
            latency(data, key) for key in ("avg_latency_ms", "p99_latency_ms", "max_hitch_ms")
        )
        row.append(delays(data))
        rows.append(row)
    report.operations(
        [
            "Operation",
            "Volume",
            "FS Time",
            "DB Time",
            "Total Elapsed",
            "Avg Tick",
            "P99 Latency",
            "Max Hitch",
            "Delayed Ticks",
        ],
        op_metrics,
        rows,
    )
    report.text()
    if "trials" in metrics:
        report.text("Heartbeat observations and phase statuses are retained per trial in JSON.")

    ui_tot = (
        f"{summary['operations_wall_s']:.4f}s"
        if summary.get("operations_wall_s") is not None
        else "unavailable"
    )
    ui_avg = latency(summary, "avg_latency_ms")
    ui_p99 = latency(summary, "p99_latency_ms")
    ui_hitch = latency(summary, "max_hitch_ms")
    delayed_summary = summary.get("delayed_ticks", summary.get("dropped_frames", 0))
    delayed_pct_summary = summary.get("delayed_pct", summary.get("dropped_pct", 0.0))
    ui_drop = delays(summary)

    fs_val = summary.get("fs_time_s")
    fs_tot = f"{fs_val:.4f}s" if fs_val is not None else "-"
    db_val = summary.get("db_time_s")
    db_tot = f"{db_val:.4f}s" if db_val is not None else "-"

    report.table(
        ["Summary", "Total (s)", "Avg Tick", "P99 Latency", "Max Hitch", "Delayed Ticks"],
        [
            ["Operations (Wall)", ui_tot, ui_avg, ui_p99, ui_hitch, ui_drop],
            ["FS Time", fs_tot, "—", "—", "—", "—"],
            ["DB Time", db_tot, "—", "—", "—", "—"],
        ],
    )
    report.text()

    # Scheduling latency distribution & stability breakdown
    ticks = summary.get("total_ticks", 0)
    min_l = summary.get("min_latency_ms", 0.0)
    avg_l = summary.get("avg_latency_ms", 0.0)
    p50_l = summary.get("p50_latency_ms", 0.0)
    p90_l = summary.get("p90_latency_ms", 0.0)
    p95_l = summary.get("p95_latency_ms", 0.0)
    p99_l = summary.get("p99_latency_ms", 0.0)
    max_h = summary.get("max_hitch_ms", 0.0)
    h50 = summary.get("hitches_50ms", 0)
    f100 = summary.get("freezes_100ms", 0)

    mode = meta.get("mode", "mock")
    actual_bytes = meta.get("actual_staged_bytes", meta.get("actual_bytes", 0))
    actual_str = _format_size(actual_bytes)
    member_bytes = meta.get("declared_member_bytes", meta.get("logical_bytes", 0))
    member_str = _format_size(member_bytes)

    report.text("Main-Loop Scheduling Latency & Dispatch Jitter:")
    if not ticks:
        report.text(
            "  Unavailable: insufficient heartbeat samples. Rendered frames are unmeasured."
        )
        return
    report.text(
        f"  • Target Interval: {target_int_ms:.1f} ms ({fps} Hz heartbeat) | "
        f"Total Samples: {ticks} | "
        f"Delayed Ticks (>{meta.get('delayed_threshold_ms', 2 * target_int_ms):.1f}ms): "
        f"{delayed_summary} ({delayed_pct_summary:.1f}%)"
    )
    report.text(
        f"  • Scheduling Latency: Min: {min_l:.1f} ms | Avg: {avg_l:.1f} ms | "
        f"Median (P50): {p50_l:.1f} ms | P90: {p90_l:.1f} ms | P95: {p95_l:.1f} ms | "
        f"P99: {p99_l:.1f} ms"
    )
    report.text(
        f"  • Delay Profile:     Max Delay: {max_h:.1f} ms | "
        f"Stalls (>50ms): {h50} | Severe Freezes (>100ms): {f100}"
    )
    report.text(
        "  • Rendered Frames:   Unmeasured (headless GLib heartbeat monitor; "
        "browser presentation not monitored)"
    )
    if mode == "real":
        report.text(
            f"  • Staging Mode:      Real extraction ({actual_str} staged via stat().st_size)"
        )
    else:
        report.text(
            f"  • Staging Mode:      Mock placeholder files "
            f"({actual_str} staged via stat().st_size, {member_str} declared member payload)"
        )
    report.text()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DMM Headless GTK 4 Main-Loop Responsiveness & Scheduling Benchmark"
    )
    parser.add_argument(
        "--count",
        type=int,
        default=100,
        help="Number of synthetic mods to benchmark (default: 100)",
    )
    parser.add_argument(
        "--fps",
        type=int,
        default=60,
        help="GLib heartbeat target cadence in Hz; not rendered FPS (default: 60)",
    )
    parser.add_argument(
        "--suite",
        choices=[
            "all",
            "core",
            "scroll",
            "sort",
            "deploy-order",
            "dep-analyzer",
            "dependencies",
            "filter",
            "game-switch",
            "analytics",
            "activity-feed",
        ],
        default="all",
        help="UI benchmark suite to execute (default: all)",
    )
    parser.add_argument(
        "--extract-mode",
        choices=["mock", "real"],
        default="mock",
        help=(
            "ZIP input mode: 'mock' empties declared layout members (markers remain); "
            "'real' retains bounded synthetic payloads and sparse markers (default: mock)"
        ),
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--mock",
        dest="flag_mock",
        action="store_true",
        default=False,
        help="Extract valid ZIPs with empty layout members and scenario markers (default)",
    )
    mode_group.add_argument(
        "--real",
        dest="flag_real",
        action="store_true",
        default=False,
        help=("Extract bounded synthetic ZIP payloads (sparse declarations remain small markers)"),
    )
    parser.add_argument(
        "--trials",
        type=int,
        default=1,
        help="Number of measured attempts; failed attempts are retained (default: 1)",
    )
    parser.add_argument("--timeout-s", type=float, default=600.0, help="Hard per-trial deadline")
    parser.add_argument(
        "--warmup",
        type=int,
        default=0,
        help="Number of warmup trials to run and exclude from summary (default: 0)",
    )
    parser.add_argument(
        "--compare",
        type=str,
        default=None,
        help="Path to baseline benchmark JSON to compare against",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output raw JSON telemetry instead of ASCII table",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default=None,
        help="Write benchmark JSON telemetry to output file",
    )
    args = parser.parse_args(argv)

    # Validate mode combinations
    raw_args = argv if argv is not None else sys.argv[1:]
    has_extract_mode = any(
        arg == "--extract-mode" or arg.startswith("--extract-mode=") for arg in raw_args
    )

    if args.flag_mock and has_extract_mode and args.extract_mode == "real":
        parser.error("Conflicting options: --mock cannot be used together with --extract-mode real")
    if args.flag_real and has_extract_mode and args.extract_mode == "mock":
        parser.error("Conflicting options: --real cannot be used together with --extract-mode mock")

    if not math.isfinite(args.timeout_s) or args.timeout_s <= 0:
        parser.error("--timeout-s must be positive")
    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.warmup < 0:
        parser.error("--warmup must be >= 0")

    baseline_data: dict[str, Any] | None = None
    if args.compare:
        compare_path = Path(args.compare)
        if not compare_path.is_file():
            parser.error(f"Baseline comparison file does not exist: {args.compare}")
        try:
            baseline_data = extract_benchmark_json(compare_path.read_text(encoding="utf-8"))
        except Exception as exc:
            parser.error(f"Failed to read baseline JSON from {args.compare}: {exc}")

    extract_mode = "real" if args.flag_real else ("mock" if args.flag_mock else args.extract_mode)

    check_container_environment()

    run_options = {}
    if args.output:
        run_options["checkpoint_path"] = args.output + ".checkpoint.json"
    if args.timeout_s != 600.0:
        run_options["timeout_s"] = args.timeout_s
    if args.trials > 1 or args.warmup > 0:
        metrics = run_benchmarks(
            count=args.count,
            fps=args.fps,
            suite=args.suite,
            extract_mode=extract_mode,
            trials=args.trials,
            warmup=args.warmup,
            **run_options,
        )
    else:
        metrics = run_benchmarks(
            count=args.count,
            fps=args.fps,
            suite=args.suite,
            extract_mode=extract_mode,
            **run_options,
        )

    comparison: dict[str, Any] | None = None
    if baseline_data is not None:
        try:
            comparison = compare_benchmark_results(baseline_data, metrics)
            metrics["comparison"] = comparison
        except IncompatibleBenchmarkError as exc:
            sys.stderr.write(f"\n[ERROR] Benchmark comparison rejected:\n{exc}\n")
            return 1

    json_text = format_benchmark_json(metrics)
    if args.output:
        atomic_write_json(Path(args.output), metrics, indent=2)

    if args.json:
        print(json_text)
    else:
        print_report(metrics, count=args.count, fps=args.fps)
        if comparison is not None:
            print_comparison_report(comparison)

    return 0 if metrics.get("status", "completed") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
