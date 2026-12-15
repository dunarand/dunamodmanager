"""Duna Mod Manager — Game Switch Context-Query Benchmark Suite.

Measures backend query latency, deploy-order discovery, dependency graph resolution,
and collision scanning across distinct managed game contexts (bench_a and bench_b).

Note: This is a context-query component workload evaluating backend query
and analysis performance across two game datasets. Actual application switching
(UI controllers, active view replacement, signal propagation) belongs to
the application interaction benchmark suite.
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

from docker.scenarios.scenario_lib.benchmark_environment import (
    BenchmarkEnvironment,
    benchmark_environment,
    benchmark_plugin,
    require_complete,
)
from docker.scenarios.scenario_lib.benchmark_results import (
    describe_workload,
    measure_environment,
    operation_throughput,
)
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog
from dunamodmanager.core.config import config
from dunamodmanager.core.dev.archive_builder import build_scenario_archive
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.timing import SubsystemMeasurement


def run_game_switch_benchmark(
    count_per_game: int = 50,
    extract_mode: str = "mock",
) -> dict[str, dict[str, Any]]:
    """Execute active game switch context-query performance benchmark."""
    metrics: dict[str, dict[str, Any]] = {}
    lifecycle_timing = {}
    setup_started = time.perf_counter()

    with measure_environment(benchmark_environment(game_id="bench_a"), lifecycle_timing) as env:
        # 1. Setup Game A catalog with nonempty staged files and injected collision hotspot
        cat_a = generate_stress_catalog(count=count_per_game, game_domain="bench_a", seed=101)
        if count_per_game >= 2:
            cat_a.mods[0].get_revision("installed").files[0].layout["r6/scripts/conflict.reds"] = (
                "<bytes:10>"
            )
            cat_a.mods[1].get_revision("installed").files[0].layout["r6/scripts/conflict.reds"] = (
                "<bytes:10>"
            )
            cat_a.mods[0].get_revision("installed").files[0].layout[
                "archive/pc/mod/shared_order.archive"
            ] = "<bytes:10>"
            cat_a.mods[1].get_revision("installed").files[0].layout[
                "archive/pc/mod/shared_order.archive"
            ] = "<bytes:10>"

        env.prepare(count=count_per_game, extract_mode=extract_mode, catalog=cat_a)
        env.stage()
        env.enable()

        # 2. Setup Game B with its own plugin, database records, archives, and real staged files
        game_b_root = env.root / "game_b"
        game_b_root.mkdir(parents=True, exist_ok=True)
        plugin_b = benchmark_plugin(game_b_root, "bench_b")
        plugin_registry.register(plugin_b)
        env.db.profiles.ensure_default_profile("bench_b")
        env.db.profiles.set_active_profile("bench_b", "default")

        cat_b = generate_stress_catalog(count=count_per_game, game_domain="bench_b", seed=202)
        if count_per_game >= 2:
            cat_b.mods[0].get_revision("installed").files[0].layout["r6/scripts/conflict.reds"] = (
                "<bytes:10>"
            )
            cat_b.mods[1].get_revision("installed").files[0].layout["r6/scripts/conflict.reds"] = (
                "<bytes:10>"
            )
            cat_b.mods[0].get_revision("installed").files[0].layout[
                "archive/pc/mod/shared_order.archive"
            ] = "<bytes:10>"
            cat_b.mods[1].get_revision("installed").files[0].layout[
                "archive/pc/mod/shared_order.archive"
            ] = "<bytes:10>"

        dl_b = config.get_game_download_dir("bench_b")
        dl_b.mkdir(parents=True, exist_ok=True)
        items_b: list[tuple[str, str, str]] = []

        with env.db.get_connection():
            for mod in cat_b.mods:
                rev = mod.get_revision("installed")
                assert rev is not None
                file = rev.files[0]
                uid = scenario_mod_uid(env.db, "bench_b", mod.mod_id)
                archive = dl_b / file.file_name
                payload_file = (
                    replace(file, layout=dict.fromkeys(file.layout, ""))
                    if extract_mode == "mock"
                    else file
                )
                build_scenario_archive(archive, mod.mod_id, payload_file, mod_name=mod.name)
                items_b.append((uid, mod.name, file.file_name))
                env.db.save_mod_metadata(
                    "bench_b",
                    uid,
                    {"name": mod.name, "author": mod.author, "version": file.version},
                )
                env.db.save_downloaded_archive(
                    "bench_b",
                    uid,
                    str(file.file_id),
                    file.file_name,
                    archive.stat().st_size,
                    "",
                )
                env.db.save_local_file("bench_b", uid, file.file_name, str(ModStatus.DOWNLOADED))
                env.db.save_mod_requirements(
                    "bench_b",
                    uid,
                    [
                        {
                            "req_mod_uid": scenario_mod_uid(env.db, "bench_b", req.mod_id),
                            "req_mod_name": req.mod_name,
                            "notes": req.notes,
                            "url": req.url,
                            "is_external": req.is_external,
                        }
                        for req in rev.requirements
                    ],
                )

        require_complete(
            env.manager.stage_mods_batch("bench_b", items_b, sync_profile_id="default"),
            len(items_b),
        )
        require_complete(
            env.manager.enable_mods_batch("bench_b", items_b, profile_id="default"),
            len(items_b),
        )

        deploy_svc = env.manager.deploy_order_service
        conflict_svc = env.manager.conflict_service
        dep_svc = env.manager.dependency_service

        # -------------------------------------------------------------
        # 1. Forward Context Query (Game A -> Game B)
        # -------------------------------------------------------------
        fixture_setup_wall_s = time.perf_counter() - setup_started
        with SubsystemMeasurement() as resources_elapsed_fwd:
            t0_fwd = time.perf_counter()
            summaries_b = env.db.get_installed_mod_summaries("bench_b")
            prof_b = env.db.profiles.ensure_default_profile("bench_b")
            prof_b_id = prof_b["profile_id"] if prof_b else "default"
            orders_b = deploy_svc.get_ordered_mods("bench_b", profile_id=prof_b_id)
            graph_b = dep_svc.get_library_dependency_graph("bench_b")
            report_b = conflict_svc.scan_for_collisions("bench_b", profile_id=prof_b_id)
            elapsed_fwd = time.perf_counter() - t0_fwd

        if len(summaries_b) != count_per_game:
            raise RuntimeError(
                f"Expected {count_per_game} summaries for bench_b, got {len(summaries_b)}"
            )
        if len(graph_b.get("nodes", [])) == 0:
            raise RuntimeError("Nonvacuous dependency graph failed for bench_b: 0 nodes found")
        if count_per_game >= 2 and len(orders_b) == 0:
            raise RuntimeError(
                "Nonvacuous deploy order discovery failed for bench_b: 0 orders found"
            )
        total_coll_b = len(report_b.physical_collisions) + len(report_b.order_collisions)
        if count_per_game >= 2 and total_coll_b == 0:
            raise RuntimeError("Nonvacuous collision scan failed for bench_b: 0 collisions found")

        metrics["Game Switch Forward (A->B)"] = {
            "count": count_per_game,
            "unit": f"mods ({len(summaries_b)} queried)",
            "context_transitions": 1,
            "collisions": total_coll_b,
            "ordered_mods": len(orders_b),
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_fwd,
            "throughput": operation_throughput(count_per_game, elapsed_fwd),
            **resources_elapsed_fwd.as_metrics(),
        }

        # -------------------------------------------------------------
        # 2. Reverse Context Query (Game B -> Game A)
        # -------------------------------------------------------------
        with SubsystemMeasurement() as resources_elapsed_rev:
            t0_rev = time.perf_counter()
            summaries_a = env.db.get_installed_mod_summaries("bench_a")
            prof_a = env.db.profiles.ensure_default_profile("bench_a")
            prof_a_id = prof_a["profile_id"] if prof_a else "default"
            orders_a = deploy_svc.get_ordered_mods("bench_a", profile_id=prof_a_id)
            graph_a = dep_svc.get_library_dependency_graph("bench_a")
            report_a = conflict_svc.scan_for_collisions("bench_a", profile_id=prof_a_id)
            elapsed_rev = time.perf_counter() - t0_rev

        if len(summaries_a) != count_per_game:
            raise RuntimeError(
                f"Expected {count_per_game} summaries for bench_a, got {len(summaries_a)}"
            )
        if len(graph_a.get("nodes", [])) == 0:
            raise RuntimeError("Nonvacuous dependency graph failed for bench_a: 0 nodes found")
        if count_per_game >= 2 and len(orders_a) == 0:
            raise RuntimeError(
                "Nonvacuous deploy order discovery failed for bench_a: 0 orders found"
            )
        total_coll_a = len(report_a.physical_collisions) + len(report_a.order_collisions)
        if count_per_game >= 2 and total_coll_a == 0:
            raise RuntimeError("Nonvacuous collision scan failed for bench_a: 0 collisions found")

        metrics["Game Switch Reverse (B->A)"] = {
            "count": count_per_game,
            "unit": f"mods ({len(summaries_a)} queried)",
            "context_transitions": 1,
            "collisions": total_coll_a,
            "ordered_mods": len(orders_a),
            "fs_s": None,
            "db_s": None,
            "elapsed_s": elapsed_rev,
            "throughput": operation_throughput(count_per_game, elapsed_rev),
            **resources_elapsed_rev.as_metrics(),
        }

        total_roundtrip = elapsed_fwd + elapsed_rev
        total_queried = len(summaries_a) + len(summaries_b)
        metrics["Game Switch Roundtrip"] = {
            "count": total_queried,
            "unit": "mods queried (2 context transitions)",
            "context_transitions": 2,
            "count_game_a": len(summaries_a),
            "count_game_b": len(summaries_b),
            "scope": "context_query",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": total_roundtrip,
            "throughput": operation_throughput(total_queried, total_roundtrip),
            "composite": True,
        }

        metrics["_meta"] = {
            "count": total_queried,
            "context_transitions": 2,
            "game_a_mods": len(summaries_a),
            "game_b_mods": len(summaries_b),
            "scope": "context_query",
        }

        workload = describe_workload(env, extract_mode, "context_query", seed=101)
        from docker.scenarios.scenario_lib.benchmark_results import combine_workloads

        fixture_b = BenchmarkEnvironment(env.root, plugin_b, env.db, env.manager, catalog=cat_b)
        fixture_b.items = items_b
        fixture_b.identities = {
            mod.mod_id: item[0] for mod, item in zip(cat_b.mods, items_b, strict=True)
        }
        fixture_b.archives = {
            (mod.mod_id, file.file_id): dl_b / file.file_name
            for mod in cat_b.mods
            for file in mod.get_revision("installed").files
        }
        workload = combine_workloads(
            [workload, describe_workload(fixture_b, extract_mode, "context_query", seed=202)],
            "context_query",
        )
        workload["seed"] = [101, 202]
        workload["dimensions"].update(
            game_a_mods=len(summaries_a),
            game_b_mods=len(summaries_b),
            context_transitions=2,
            count_per_game=count_per_game,
            total_queried=total_queried,
        )
        metrics["_meta"].update(workload)

    metrics["_meta"]["setup_wall_s"] = fixture_setup_wall_s
    metrics["_meta"]["setup_scope"] = "environment and both context fixtures through first query"
    metrics["_meta"]["lifecycle_timing"] = lifecycle_timing
    return metrics
