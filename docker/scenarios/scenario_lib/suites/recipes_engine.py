"""Duna Mod Manager — Staging Recipes Benchmark Suite.

Executes bounded synthetic recipe staging, variant elevation, folder mapping,
persistence, and update drift evaluation stress profiling.
"""

from __future__ import annotations

from typing import Any

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_results import (
    measure_environment,
    operation_throughput,
)
from docker.scenarios.scenario_lib.recipe_inspector import RecipeInspector


def run_recipes_benchmark(
    count: int = 100,
    game_id: str | None = None,
    extract_mode: str = "mock",
) -> dict[str, dict[str, Any]]:
    """Execute end-to-end recipe stress profiling and return standardized metrics."""
    metrics: dict[str, dict[str, Any]] = {}
    lifecycle_timing = {}

    with measure_environment(
        benchmark_environment(game_id or "benchgame"), lifecycle_timing
    ) as env:
        with RecipeInspector(
            env.manager, env.game_id, staging_root=env.root / "staging"
        ) as inspector:
            stress_data = inspector.run_stress_profile(count, extract_mode, env)

            # Standardize into benchmark metrics format
            extract_s = stress_data.get("real_extract_s", 0.0)
            raw_files = stress_data.get("real_raw_files", 0)
            metrics["Recipe Archive Extract"] = {
                "count": count,
                "unit": f"mods ({raw_files} files)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": extract_s,
                **stress_data["real_subsystem_timings"]["extract"],
                "throughput": operation_throughput(count, extract_s),
            }

            recipe_s = stress_data.get("real_recipe_s", 0.0)
            discarded = stress_data.get("real_discarded_files", 0)
            metrics["Recipe Transformation"] = {
                "count": count,
                "unit": f"mods ({discarded} pruned)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": recipe_s,
                **stress_data["real_subsystem_timings"]["recipe"],
                "throughput": operation_throughput(count, recipe_s),
            }

            deploy_s = stress_data.get("real_deploy_s", 0.0)
            links = stress_data.get("real_game_symlinks", 0)
            metrics["Recipe Symlink Deploy"] = {
                "count": count,
                "unit": f"mods ({links} links)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": deploy_s,
                **stress_data["real_subsystem_timings"]["deploy"],
                "throughput": operation_throughput(count, deploy_s),
            }

            db_auto_s = stress_data.get("db_autocommit_s", 0.0)
            auto_cnt = stress_data.get("db_autocommit_count", 0)
            metrics["Recipe DB Auto-Commit"] = {
                "count": auto_cnt,
                "unit": "single saves",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": db_auto_s,
                **stress_data["subsystem_timings"]["db_auto_time"],
                "throughput": operation_throughput(auto_cnt, db_auto_s),
            }

            db_batch_s = stress_data.get("db_batch_s", 0.0)
            batch_cnt = stress_data.get("db_batch_count", 0)
            metrics["Recipe DB Batch Commit"] = {
                "count": batch_cnt,
                "unit": "bulk saves",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": db_batch_s,
                **stress_data["subsystem_timings"]["db_batch_time"],
                "throughput": operation_throughput(batch_cnt, db_batch_s),
            }

            drift_s = stress_data.get("drift_eval_s", 0.0)
            drift_cnt = stress_data.get("drift_eval_count", 500)
            metrics["Recipe Drift Evaluation"] = {
                "count": drift_cnt,
                "unit": "checks",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": drift_s,
                **stress_data["subsystem_timings"]["drift_time"],
                "throughput": operation_throughput(drift_cnt, drift_s),
            }

            resolution_s = stress_data["multi_file_resolution_s"]
            lookups = stress_data["multi_file_lookup_count"]
            setup_s = stress_data["multi_file_setup_s"]
            setup_count = stress_data["multi_file_recipes_count"]
            metrics["Recipe Multi-File Setup"] = {
                "phase": "setup",
                "count": setup_count,
                "unit": "recipe saves",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": setup_s,
                **stress_data["subsystem_timings"]["multi_file_setup_s"],
                "throughput": operation_throughput(setup_count, setup_s),
            }
            metrics["Recipe Multi-File Resolution"] = {
                "count": lookups,
                "unit": "lookups",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": resolution_s,
                **stress_data["subsystem_timings"]["mres_time"],
                "throughput": stress_data["multi_file_resolution_ops_s"],
                "resolved_hits": stress_data["multi_file_resolution_hits"],
            }
            metrics["_meta"] = {
                "requested_payload_mode": stress_data["requested_payload_mode"],
                "effective_payload_mode": stress_data["effective_payload_mode"],
                "fixture_kind": stress_data["fixture_kind"],
                "setup_s": stress_data["real_setup_s"],
                "drift_applicable_count": stress_data["drift_applicable_count"],
                "drift_rejected_count": stress_data["drift_rejected_count"],
                "count": count,
                "files": raw_files,
                **stress_data["real_workload"],
            }
            metrics["_meta"]["effective_payload_mode"] = stress_data["effective_payload_mode"]

    metrics["_meta"]["setup_wall_s"] = (
        stress_data["real_setup_s"] + lifecycle_timing["environment_setup_wall_s"]
    )
    metrics["_meta"]["lifecycle_timing"] = lifecycle_timing
    metrics["_meta"]["setup_scope"] = (
        "environment and archive/recipe preparation; DB stress fixtures excluded"
    )
    metrics["_meta"]["dimensions"].update(
        drift_applicable_checks=stress_data["drift_applicable_count"],
        drift_rejected_checks=stress_data["drift_rejected_count"],
    )
    return metrics
