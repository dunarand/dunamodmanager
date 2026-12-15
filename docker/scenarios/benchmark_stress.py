"""Duna Mod Manager — Engine Batch Performance and Component Benchmarks.

Executes headless performance benchmarks across modlist operations:
- Batch Archive Staging
- Batch Symlink Enable & Deployment
- Deployment Collision & Health Audit
- Dependency graph construction and overview queries
- Batch Symlink Disable
- Batch Mod Deletion with Coalesced Events
- Batch User Tags CRUD

Suites: core, deploy-order, recipes (synthetic mapping, not FOMOD parsing),
bisect (decision engine), game-switch (backend context queries), analytics,
dependencies / dep-analyzer, and all. Components disclose fixed mock fixtures
even when real payloads are requested. Small fixtures may have no orderable assets.

Designed to run inside the Docker container environment (or with DMM_DEV_ALLOW_HOST=1)
to measure and report throughput and latency profiles without machine-specific test flakiness.

Usage:
  python docker/scenarios/benchmark_stress.py --suite core --count 32 --real --json
  Optional: --extract-mode {mock,real}, --trials N, --warmup N, --compare PATH, -o OUTPUT.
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
from typing import Any

# Add project root and src to sys.path so script runs in standalone container or on host
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from docker.scenarios.scenario_lib.benchmark_environment import (
    BenchmarkEnvironment,
    benchmark_environment,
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
    measure_environment,
    operation_throughput,
    print_comparison_report,
    print_workload_disclosure,
    stable_fingerprint,
)
from docker.scenarios.scenario_lib.benchmark_text import TextReport
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.timing import SubsystemMeasurement

logger = logging.getLogger("benchmark_stress")

__all__ = [
    "BenchmarkEnvironment",
    "benchmark_environment",
    "check_container_environment",
    "main",
    "print_report",
    "run_benchmarks",
]


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container or explicitly permitted."""
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "benchmark_stress.py performs high-scale simulation and disk operations.\n"
            "Run via container CLI: ./docker/run.sh benchmark [--suite SUITE] [--count N]\n"
            "To override this check for sandboxed host testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def _run_core_lifecycle_benchmarks(
    env: BenchmarkEnvironment,
) -> dict[str, dict[str, Any]]:
    """Execute dependency DAG, symlink disable, tags CRUD, and batch deletion benchmarks."""
    from dunamodmanager.core.services.dependency.facade import DependencyService
    from dunamodmanager.core.services.dependency.graph_builder import GraphBuilder

    db_mgr = env.db
    assert env.catalog is not None
    test_mods = env.catalog.mods
    tags_repo = db_mgr.tags
    metrics: dict[str, dict[str, Any]] = {}
    local_mods = env.manager.get_local_mods(env.game_id)
    builder = GraphBuilder(db=db_mgr, get_local_mods_fn=lambda _: local_mods)

    with SubsystemMeasurement() as resources_elapsed_dag:
        t0_dag = time.perf_counter()
        dep_graph = builder.get_library_dependency_graph("benchgame")
        elapsed_dag = time.perf_counter() - t0_dag
    node_count = len(dep_graph["nodes"])
    edge_count = len(dep_graph["edges"])
    metrics["Dependency DAG Resolution"] = {
        "count": node_count,
        "unit": f"nodes ({edge_count} edges)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": elapsed_dag,
        "throughput": operation_throughput(node_count, elapsed_dag),
        **resources_elapsed_dag.as_metrics(),
    }

    # 2. Reanalyze Library Dependencies (Backend Service)
    dep_svc = DependencyService(db=db_mgr, api=None, get_local_mods_fn=lambda _: local_mods)
    with SubsystemMeasurement() as resources_elapsed_reanalyze:
        t0_reanalyze = time.perf_counter()
        overview = dep_svc.find_dependencies_overview("benchgame")
        elapsed_reanalyze = time.perf_counter() - t0_reanalyze
    overview_items = len(overview.get("items", []))
    overview_conflicts = len(overview.get("conflicts", []))
    metrics["Dependency Overview Reanalysis"] = {
        "count": len(test_mods),
        "unit": f"mods ({overview_items} items, {overview_conflicts} conflicts)",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": elapsed_reanalyze,
        "throughput": operation_throughput(len(test_mods), elapsed_reanalyze),
        **resources_elapsed_reanalyze.as_metrics(),
    }

    # 3. Batch Symlink Disable
    with SubsystemMeasurement() as resources_elapsed_disable:
        t0_fs = time.perf_counter()
        env.disable()
        elapsed_disable = time.perf_counter() - t0_fs
    metrics["Batch Symlink Disable"] = {
        "count": len(test_mods),
        "unit": "mods",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": elapsed_disable,
        "throughput": operation_throughput(len(test_mods), elapsed_disable),
        **resources_elapsed_disable.as_metrics(),
    }

    # 3. Batch User Tags CRUD
    tag_mod_ids = [env.identities[m.mod_id] for m in test_mods]
    with SubsystemMeasurement() as resources_t_tags_db:
        t0_db = time.perf_counter()
        tag_id = tags_repo.create_tag("benchgame", "BenchTag", description="Benchmark tag")
        tags_repo.add_mod_tags_batch("benchgame", tag_mod_ids, tag_id)
        assigned = tags_repo.get_all_mod_tags_for_game("benchgame")
        tags_repo.remove_mod_tags_batch("benchgame", tag_mod_ids, tag_id)
        t_tags_db = time.perf_counter() - t0_db
    metrics["Batch Tags CRUD"] = {
        "count": len(test_mods),
        "unit": f"mods ({len(assigned)} mapped)",
        "fs_s": None,
        "db_s": t_tags_db,
        "elapsed_s": t_tags_db,
        "throughput": operation_throughput(len(test_mods), t_tags_db),
        **resources_t_tags_db.as_metrics(),
    }

    # 4. Batch Deletion (All Records)
    with SubsystemMeasurement() as resources_elapsed_delete:
        t0_fs = time.perf_counter()
        env.delete()
        elapsed_delete = time.perf_counter() - t0_fs
    metrics["Batch Deletion"] = {
        "count": len(test_mods),
        "unit": "mods",
        "fs_s": None,
        "db_s": None,
        "elapsed_s": elapsed_delete,
        "throughput": operation_throughput(len(test_mods), elapsed_delete),
        **resources_elapsed_delete.as_metrics(),
    }

    return metrics


def _format_size(num_bytes: int) -> str:
    """Render byte count in human-readable notation (B, KB, MB, GB)."""
    val = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


def _run_deploy_order_suite(
    count: int = 100,
    extract_mode: str = "mock",
) -> dict[str, dict[str, Any]]:
    """Execute deploy order benchmark as a dedicated component suite."""
    from docker.scenarios.scenario_lib.suites import run_deploy_order_benchmark

    lifecycle_timing: dict[str, Any] = {}
    setup_started = time.perf_counter()
    with measure_environment(benchmark_environment(), lifecycle_timing) as env:
        db_mgr = env.db
        conn_mgr = db_mgr.conn_mgr
        conflict_svc = env.manager.conflict_service
        catalog, _, _, _ = env.prepare(count, extract_mode)
        test_mods = catalog.mods[:count]
        env.stage()
        env.enable()
        active_mods = conflict_svc._get_active_mods("benchgame", "default")
        report = conflict_svc.scan_for_collisions("benchgame", local_mods=active_mods)
        setup_wall_s = time.perf_counter() - setup_started
        metrics = run_deploy_order_benchmark(
            db_mgr, conn_mgr, test_mods, report, game_domain="benchgame", manager=env.manager
        )
        workload = describe_workload(env, extract_mode, "order_discovery_and_relink")
        workload["setup_wall_s"] = setup_wall_s
        workload["setup_scope"] = "catalog/archive/DB preparation, staging, and deployment"
        metrics["_meta"].update(workload)
        metrics["_meta"]["lifecycle_timing"] = lifecycle_timing
        return metrics


def _run_workload(
    count: int = 100, suite: str = "all", extract_mode: str = "mock"
) -> dict[str, Any]:
    """Execute single benchmark suite run and return recorded telemetry envelope."""
    from docker.scenarios.scenario_lib.suites import (
        run_analytics_benchmark,
        run_bisect_benchmark,
        run_deploy_order_benchmark,
        run_game_switch_benchmark,
        run_recipes_benchmark,
    )

    if extract_mode not in ("mock", "real"):
        raise ValueError(f"Invalid extract_mode: '{extract_mode}'. Expected 'mock' or 'real'.")

    session_t0 = time.perf_counter()

    component_runners = {
        "recipes": lambda: run_recipes_benchmark(count=count, extract_mode=extract_mode),
        "bisect": lambda: run_bisect_benchmark(count=count, extract_mode=extract_mode),
        "game-switch": lambda: run_game_switch_benchmark(
            count_per_game=max(1, count // 2), extract_mode=extract_mode
        ),
        "analytics": lambda: run_analytics_benchmark(count=count, extract_mode=extract_mode),
        "deploy-order": lambda: _run_deploy_order_suite(count=count, extract_mode=extract_mode),
    }
    if suite in component_runners:
        res = component_runners[suite]()
        ops = {k: v for k, v in res.items() if not k.startswith("_")}
        meta_sub = res["_meta"]
        prov = get_benchmark_provenance(
            driver="benchmark_stress",
            seed=meta_sub["seed"],
            topology_fingerprint=meta_sub["topology_fingerprint"],
        )
        return build_benchmark_envelope(
            driver="benchmark_stress",
            suite=suite,
            requested_count=count,
            requested_mode=extract_mode,
            effective_mode=meta_sub["effective_payload_mode"]
            if suite == "recipes"
            else meta_sub["scope"],
            provenance=prov,
            workload_dimensions=meta_sub["dimensions"],
            operations=ops,
            setup_wall_s=meta_sub.get("setup_wall_s"),
            operations_wall_s=sum(
                (v.get("elapsed_s") or 0.0)
                for v in ops.values()
                if not v.get("composite")
                and v.get("phase") not in ("setup", "cleanup", "diagnostic")
            ),
            sub_suites={suite: meta_sub},
            meta_extra=meta_sub,
        )

    metrics: dict[str, dict[str, Any]] = {}
    sub_suites: dict[str, Any] = {}

    lifecycle_timing = {}
    with measure_environment(benchmark_environment(), lifecycle_timing) as env:
        db_mgr = env.db
        conn_mgr = db_mgr.conn_mgr
        conflict_svc = env.manager.conflict_service
        # 1. Procedural Catalog Generation
        with SubsystemMeasurement() as resources_generation:
            catalog, built_archives, t_gen_fs, t_gen_db = env.prepare(count, extract_mode)
        elapsed_gen = t_gen_db + t_gen_fs
        metrics["Catalog Generation"] = {
            "count": count,
            "unit": "mods",
            "mode": extract_mode,
            "phase": "setup",
            "status": "completed",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_gen,
            **resources_generation.as_metrics(),
            "throughput": operation_throughput(count, elapsed_gen),
        }

        # 2. Batch Staging
        test_mods = catalog.mods[:count]
        with SubsystemMeasurement() as resources_elapsed_stage:
            t0 = time.perf_counter()
            env.stage()
            elapsed_stage = time.perf_counter() - t0
        staged_dirs = env.staged_dirs
        payloads = [
            p
            for directory in staged_dirs.values()
            for p in directory.rglob("*")
            if p.is_file() and not p.name.startswith(".dmm")
        ]
        total_staged_files = len(payloads)
        total_staged_bytes = sum(p.stat().st_size for p in payloads)
        staging_metric = {
            "count": len(test_mods),
            "unit": f"mods ({total_staged_files} files, {extract_mode})",
            "mode": extract_mode,
            "status": "completed",
            "actual_bytes": total_staged_bytes,
            "logical_bytes": sum(
                f.size_in_bytes for m in test_mods for f in m.get_revision("installed").files
            ),
            "extraction_throughput_mb_s": None,
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_stage,
            "throughput": operation_throughput(len(test_mods), elapsed_stage),
            **resources_elapsed_stage.as_metrics(),
        }
        if suite == "deploy-order":
            staging_metric["phase"] = "setup"
        metrics["Batch Staging"] = staging_metric

        with SubsystemMeasurement() as resources_elapsed_enable:
            t0 = time.perf_counter()
            env.enable()
            elapsed_enable = time.perf_counter() - t0
        symlink_count = sum(p.is_symlink() for p in env.plugin.deployment_root.rglob("*"))
        enable_metric = {
            "count": len(test_mods),
            "unit": f"mods ({symlink_count} links)",
            "status": "completed",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_enable,
            "throughput": operation_throughput(len(test_mods), elapsed_enable),
            **resources_elapsed_enable.as_metrics(),
        }
        if suite == "deploy-order":
            enable_metric["phase"] = "setup"
        metrics["Batch Symlink Enable"] = enable_metric

        # 4. Collision & Deployment Health Audit
        with SubsystemMeasurement() as resources_audit:
            t0_db = time.perf_counter()
            active_mods = conflict_svc._get_active_mods("benchgame", "default")
            t_audit_db = time.perf_counter() - t0_db

            t0_fs = time.perf_counter()
            report = conflict_svc.scan_for_collisions("benchgame", local_mods=active_mods)
            t_audit_fs = time.perf_counter() - t0_fs
        elapsed_audit = t_audit_db + t_audit_fs
        audit_metric = {
            "count": len(test_mods),
            "unit": f"mods ({len(report.physical_collisions)} coll.)",
            "status": "completed",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_audit,
            **resources_audit.as_metrics(),
            "throughput": operation_throughput(len(test_mods), elapsed_audit),
        }
        if suite == "deploy-order":
            audit_metric["phase"] = "setup"
        metrics["Collision Health Audit"] = audit_metric

        core_workload = describe_workload(env, extract_mode, "batch_lifecycle")
        core_workload.update(
            setup_wall_s=elapsed_gen,
            setup_scope="catalog/archive/DB preparation only; environment setup excluded",
        )
        # 5. Deploy Order Operations (Discovery, Relink, Reorder, Reset Index, Redeploy)
        if suite in ("all", "deploy-order"):
            do_metrics = run_deploy_order_benchmark(
                db_mgr, conn_mgr, test_mods, report, game_domain="benchgame", manager=env.manager
            )
            for k, v in do_metrics.items():
                if not k.startswith("_"):
                    metrics[k] = v
            sub_suites["deploy-order"] = do_metrics.get("_meta", {})

        # 6. Core Lifecycle Operations (DAG, Dependencies, Disable, Tags, Delete)
        if suite in ("all", "core", "dependencies", "dep-analyzer"):
            lifecycle_metrics = _run_core_lifecycle_benchmarks(env)
            metrics.update(lifecycle_metrics)

        if suite == "all":
            recipes_metrics = run_recipes_benchmark(count=count, extract_mode=extract_mode)
            for k, v in recipes_metrics.items():
                if not k.startswith("_"):
                    metrics[k] = v
            sub_suites["recipes"] = recipes_metrics.get("_meta", {})

            bisect_metrics = run_bisect_benchmark(count=count, extract_mode=extract_mode)
            for k, v in bisect_metrics.items():
                if not k.startswith("_"):
                    metrics[k] = v
            sub_suites["bisect"] = bisect_metrics.get("_meta", {})

            count_per_game = max(1, count // 2)
            switch_metrics = run_game_switch_benchmark(
                count_per_game=count_per_game, extract_mode=extract_mode
            )
            for k, v in switch_metrics.items():
                if not k.startswith("_"):
                    metrics[k] = v
            sub_suites["game-switch"] = switch_metrics.get("_meta", {})

            analytics_metrics = run_analytics_benchmark(count=count, extract_mode=extract_mode)
            for k, v in analytics_metrics.items():
                if not k.startswith("_"):
                    metrics[k] = v
            sub_suites["analytics"] = analytics_metrics.get("_meta", {})

        dims = core_workload["dimensions"]
        session_wall = time.perf_counter() - session_t0
        ops = {k: v for k, v in metrics.items() if not k.startswith("_")}
        op_wall = sum(
            (v.get("elapsed_s") or 0.0)
            for v in ops.values()
            if not v.get("composite") and v.get("phase") not in ("setup", "cleanup", "diagnostic")
        )
        prov = get_benchmark_provenance(
            driver="benchmark_stress",
            backend="engine",
            toolkit="core",
            dev_flags={"extract_mode": extract_mode},
        )
        sub_suites["core"] = core_workload
        if "deploy-order" in sub_suites:
            sub_suites["deploy-order"].update(
                {**core_workload, "scope": "order_discovery_and_relink"}
            )
        prov["seed"] = {name: value["seed"] for name, value in sub_suites.items()}
        prov["topology_fingerprint"] = stable_fingerprint(
            {name: value["topology_fingerprint"] for name, value in sub_suites.items()}
        )
        prov["topology"] = prov["topology_fingerprint"]
        meta_extra = {
            "lifecycle_timing": lifecycle_timing,
            "recipes": sub_suites.get("recipes", {}),
            "bisect": sub_suites.get("bisect", {}),
            "game_switch": sub_suites.get("game-switch", {}),
            "game-switch": sub_suites.get("game-switch", {}),
            "analytics": sub_suites.get("analytics", {}),
            "deploy_order": sub_suites.get("deploy-order", {}),
            "deploy-order": sub_suites.get("deploy-order", {}),
        }
        return build_benchmark_envelope(
            driver="benchmark_stress",
            suite=suite,
            requested_count=count,
            requested_mode=extract_mode,
            effective_mode=extract_mode,
            provenance=prov,
            workload_dimensions=dims,
            operations=ops,
            session_wall_s=session_wall,
            setup_wall_s=elapsed_gen,
            operations_wall_s=op_wall,
            sub_suites=sub_suites,
            meta_extra=meta_extra,
        )


def _run_single_benchmark(
    count: int = 100, suite: str = "all", extract_mode: str = "mock"
) -> dict[str, Any]:
    """Time the public in-process runner through environment and worker cleanup."""
    started = time.perf_counter()
    result = _run_workload(count=count, suite=suite, extract_mode=extract_mode)
    finalize_result(result)
    result["timing"].update(result["_meta"].get("lifecycle_timing", {}))
    result["timing"]["cleanup_wall_s"] = result["timing"].get("environment_cleanup_wall_s")
    result["timing"]["session_wall_s"] = time.perf_counter() - started
    result["_meta"]["session_wall_clock_s"] = result["timing"]["session_wall_s"]
    result["_summary"]["session_wall_s"] = result["timing"]["session_wall_s"]
    return result


def run_benchmarks(
    count: int = 100,
    suite: str = "all",
    extract_mode: str = "mock",
    trials: int = 1,
    warmup: int = 0,
    checkpoint_path: str | None = None,
    timeout_s: float = 600.0,
) -> dict[str, Any]:
    """Execute benchmark suite and return recorded latency and throughput metrics.

    When trials > 1 or warmup > 0, executes repeated trials in independent fresh environments,
    excluding warmup runs from the summary statistics while preserving per-trial raw results.
    """
    from docker.scenarios.scenario_lib.benchmark_process import run_isolated
    from docker.scenarios.scenario_lib.benchmark_trials import run_repeated_benchmark

    def single_runner():
        started = time.perf_counter()
        result = run_isolated(
            "docker.scenarios.benchmark_stress",
            "_run_single_benchmark",
            {"count": count, "suite": suite, "extract_mode": extract_mode},
            timeout_s=timeout_s,
        )
        result["timing"]["child_session_wall_s"] = result["timing"]["session_wall_s"]
        result["timing"]["session_wall_s"] = time.perf_counter() - started
        result["_meta"]["session_wall_clock_s"] = result["timing"]["session_wall_s"]
        result["_summary"]["session_wall_s"] = result["timing"]["session_wall_s"]
        return result

    if trials == 1 and warmup == 0 and checkpoint_path is None:
        return single_runner()

    return run_repeated_benchmark(
        single_runner,
        trials=trials,
        warmup=warmup,
        checkpoint_path=checkpoint_path,
        failure_context={
            "driver": "benchmark_stress",
            "suite": suite,
            "requested_count": count,
            "requested_mode": extract_mode,
            "effective_mode": None,
            "dimensions": {},
        },
    )


def print_report(metrics: dict[str, Any], count: int) -> None:
    """Render structured ASCII benchmark profile table with aligned columns."""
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
    timing = meta.get("timing", {})

    gen_time = meta.get("generation_time_s", timing.get("setup_wall_s"))
    if gen_time is not None:
        report.text(f"[benchmark] Synthetic modlist setup: {gen_time:.4f}s ({count} mods)\n")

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

    has_trials = any(d.get("spread_s") is not None for d in op_metrics.values())

    report.text("=" * report.width)
    report.text(
        "Duna Mod Manager — High-Scale Batch Performance Profile"
        + (" (Repeated Trials)" if has_trials else "")
    )
    report.text("=" * report.width)
    headers = [
        "Operation",
        "Volume",
        "FS Accum",
        "DB Accum",
        "Median Elapsed" if has_trials else "Total Elapsed",
    ]
    if has_trials:
        headers.append("Spread (Range)")
    headers.append("Throughput")
    rows = []
    for data in op_metrics.values():
        row = [
            f"{data[key]:.4f}s" if data.get(key) is not None else "-"
            for key in ("fs_s", "db_s", "elapsed_s")
        ]
        if has_trials:
            row.append(f"{data['spread_s']:.4f}s" if data.get("spread_s") is not None else "-")
        row.append(f"{data['throughput']:.1f} ops/s" if data.get("throughput") is not None else "-")
        rows.append(row)
    report.operations(headers, op_metrics, rows)

    fs_applicable = [
        d
        for d in op_metrics.values()
        if d.get("fs_s") is not None
        and not d.get("composite")
        and d.get("phase") not in ("setup", "cleanup", "diagnostic")
    ]
    db_applicable = [
        d
        for d in op_metrics.values()
        if d.get("db_s") is not None
        and not d.get("composite")
        and d.get("phase") not in ("setup", "cleanup", "diagnostic")
    ]
    elapsed_total = timing.get("operations_wall_s")
    elapsed_total_str = f"{elapsed_total:.4f}s" if elapsed_total is not None else "unavailable"

    if fs_applicable:
        fs_total = sum(d["fs_s"] for d in fs_applicable)
        fs_tot_str = f"{fs_total:.4f}s"
    else:
        fs_tot_str = "-"

    if db_applicable:
        db_total = sum(d["db_s"] for d in db_applicable)
        db_tot_str = f"{db_total:.4f}s"
    else:
        db_tot_str = "-"

    mode = meta.get("mode", "mock")
    actual_bytes = meta.get("actual_staged_bytes", meta.get("actual_bytes", 0))
    actual_str = _format_size(actual_bytes) if actual_bytes else "0 B"
    member_bytes = meta.get("declared_member_bytes", meta.get("logical_bytes", 0))
    member_str = _format_size(member_bytes) if member_bytes else "0 B"

    if mode == "real":
        scale_line = (
            f"Scale: {count} mods (real extraction: {actual_str} staged via stat().st_size, "
            f"{member_str} declared member payload)"
        )
    else:
        scale_line = (
            f"Scale: {count} mods (mock mode: {actual_str} staged via stat().st_size, "
            f"{member_str} declared member payload)"
        )

    if meta.get("files") is not None and meta.get("edges") is not None:
        scale_line += f" | {meta['files']:,} files | {meta['edges']:,} edges"

    dims = metrics.get("dimensions", meta.get("dimensions", {}))
    declared_archive_bytes = (
        meta.get("declared_archive_bytes")
        or dims.get("declared_archive_bytes")
        or meta.get("logical_bytes")
        or dims.get("logical_bytes")
        or 0
    )
    actual_staged_bytes = (
        meta.get("actual_staged_bytes")
        or dims.get("actual_staged_bytes")
        or meta.get("actual_bytes")
        or dims.get("actual_bytes")
        or 0
    )
    disclosure_notice: str | None = None
    if declared_archive_bytes > 0 and actual_staged_bytes < 0.10 * declared_archive_bytes:
        disclosure_notice = (
            f"Notice: Physical staged data ({actual_str}) represents synthetic markers "
            f"rather than extracted multi-gigabyte upstream payloads "
            f"({_format_size(declared_archive_bytes)} declared archive volume)."
        )

    session_wall = timing.get("session_wall_s", meta.get("session_wall_clock_s"))
    session_str = f"{session_wall:.4f}s" if session_wall is not None else "-"
    setup_wall = timing.get("setup_wall_s", meta.get("generation_time_s"))
    setup_str = f"{setup_wall:.4f}s" if setup_wall is not None else "-"

    scale_border = "-" * report.width

    report.text(scale_border)
    report.text(
        "FS/DB Accum: exclusive service/API time per thread, summed across owned workers; "
        "partial scope coverage, not device time or a wall-time partition."
    )
    if has_trials:
        report.text(
            "Accumulated columns show per-trial medians; totals sum displayed operation medians."
        )
    report.text(scale_line)
    if disclosure_notice:
        report.text(disclosure_notice)
    staging_info = op_metrics.get("Batch Staging")
    if staging_info and staging_info.get("extraction_throughput_mb_s") is not None:
        tp_mb = staging_info["extraction_throughput_mb_s"]
        fs_time = staging_info.get("fs_s") or 0.0
        report.text(
            f"Extraction Throughput: {tp_mb:.2f} MB/s ({actual_str} extracted in {fs_time:.4f}s)"
        )
    elif mode == "mock":
        report.text("Extraction: valid ZIPs with empty layout members; scenario markers remain")
    report.text(scale_border)
    totals = [
        ["Operations Wall", elapsed_total_str],
        ["Setup (Wall)", setup_str],
        ["Session Wall", session_str],
    ]
    if fs_applicable:
        totals.append(["FS Accum", fs_tot_str])
    if db_applicable:
        totals.append(["DB Accum", db_tot_str])
    report.table(["Summary", "Total (s)"], totals)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="DMM Engine Batch Performance and Component Benchmark"
    )
    parser.add_argument(
        "--count",
        type=int,
        default=100,
        help="Number of synthetic mods to benchmark (default: 100)",
    )
    parser.add_argument(
        "--suite",
        choices=[
            "all",
            "core",
            "deploy-order",
            "recipes",
            "bisect",
            "game-switch",
            "dependencies",
            "dep-analyzer",
            "analytics",
        ],
        default="all",
        help="Benchmark suite to execute (default: all)",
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
            suite=args.suite,
            extract_mode=extract_mode,
            trials=args.trials,
            warmup=args.warmup,
            **run_options,
        )
    else:
        metrics = run_benchmarks(
            count=args.count, suite=args.suite, extract_mode=extract_mode, **run_options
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
        print_report(metrics, count=args.count)
        if comparison is not None:
            print_comparison_report(comparison)

    return 0 if metrics.get("status", "completed") == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())
