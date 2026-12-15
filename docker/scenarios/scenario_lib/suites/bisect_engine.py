"""Duna Mod Manager — Bisection Engine Scaling Benchmark Suite.

Profiles binary search troubleshooting decision-engine performance across modlists:
- Scope initialization and active candidate discovery
- Transitive dependency closure computation
- Binary partition step traversal and history snapshotting
- Isolated verification and culprit convergence

Note: Auto-deployment is explicitly excluded; this suite evaluates decision
and dependency convergence rather than filesystem redeployment.
"""

from __future__ import annotations

import time
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import patch

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_results import (
    describe_workload,
    measure_environment,
    operation_throughput,
    stable_fingerprint,
)
from dunamodmanager.core.troubleshooting.bisector import BisectorEngine
from dunamodmanager.core.troubleshooting.state import BisectorStage
from dunamodmanager.core.utils.timing import SubsystemMeasurement


@contextmanager
def decision_scope(manager):
    """Reject physical mutations, including attempts swallowed by engine recovery."""
    attempts = []

    def reject(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("Decision benchmark attempted a deployment mutation")

    with ExitStack() as stack:
        for method in (
            "stage_mod",
            "enable_mod",
            "disable_mod",
            "delete_local_mod",
            "stage_mods_batch",
            "enable_mods_batch",
            "disable_mods_batch",
            "delete_mods_batch",
        ):
            stack.enter_context(patch.object(manager, method, reject))
        yield
    if attempts:
        raise RuntimeError("Decision benchmark attempted a deployment mutation")


def run_bisect_benchmark(
    count: int = 100,
    game_id: str = "benchgame",
    extract_mode: str = "mock",
) -> dict[str, dict[str, Any]]:
    """Execute decision-engine bisection benchmark and return standardized metrics."""
    metrics: dict[str, dict[str, Any]] = {}
    lifecycle_timing = {}
    setup_started = time.perf_counter()

    with measure_environment(benchmark_environment(game_id=game_id), lifecycle_timing) as env:
        # Prepare identities, requirements, archives, staging and deployment outside
        # timed operations
        catalog, _archives, _t_arc, t_setup = env.prepare(count=count, extract_mode=extract_mode)
        env.stage()
        env.enable()
        test_mods = catalog.mods[:count]
        dependency_edges = {}
        for mod in test_mods:
            revision = mod.get_revision("installed")
            assert revision is not None
            dependency_edges[env.identities[mod.mod_id]] = {
                env.identities[req.mod_id]
                for req in revision.requirements
                if req.mod_id in env.identities
                and not req.is_external
                and not env.manager.dependency_service.is_notes_matching_optional(req.notes)
            }

        # Plant a culprit mod in the upper-mid quartile of the modlist
        culprit_idx = int(count * 0.65)
        culprit_id = env.identities[test_mods[culprit_idx].mod_id]

        engine = BisectorEngine(
            manager=env.manager,
            dependency_service=env.manager.dependency_service,
            auto_deploy=False,
            initial_conflict_check=False,
        )

        # 1. Bisection Scope Initialization
        fixture_setup_wall_s = time.perf_counter() - setup_started
        with decision_scope(env.manager):
            with SubsystemMeasurement() as resources_t_init:
                t0_init = time.perf_counter()
                step = engine.start_bisection(game_id)
                t_init = time.perf_counter() - t0_init

            if len(engine.initial_active_ids) != count:
                raise RuntimeError(
                    f"Bisection scope mod count mismatch: expected {count}, "
                    f"got {len(engine.initial_active_ids)}"
                )

            metrics["Bisection Scope Init"] = {
                "count": count,
                "unit": "candidates",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": t_init,
                "throughput": operation_throughput(count, t_init),
                **resources_t_init.as_metrics(),
            }

            # 2. Binary Partition Step Traversal
            steps_taken = 0
            t_steps_total = 0.0
            closures_calculated = 0
            t_closure_total = 0.0
            resources_steps = SubsystemMeasurement()
            resources_closures = SubsystemMeasurement()
            closure_queries = []
            trajectory = []
            catalog_ids = {uid: mod_id for mod_id, uid in env.identities.items()}

            max_safety_iterations = 60
            while not step.is_terminal and steps_taken < max_safety_iterations:
                proposed = set(step.deployed_mod_uids)
                is_crash = culprit_id in proposed
                if proposed:
                    closure_queries.append(proposed)
                outcome = {
                    "stage": str(step.stage),
                    "subset": sorted(catalog_ids[uid] for uid in proposed),
                    "candidates": step.candidate_pool_size,
                    "crashed": is_crash,
                }

                with resources_steps:
                    t0_step = time.perf_counter()
                    step = engine.record_outcome(game_id, crashed=is_crash)
                    duration = time.perf_counter() - t0_step
                    t_steps_total += duration
                trajectory.append({**outcome, "elapsed_s": duration})
                steps_taken += 1

            # Component probes run after natural convergence and never warm the
            # decision traversal or contribute to its primary aggregate.
            for proposed in closure_queries:
                with resources_closures:
                    t0_closure = time.perf_counter()
                    closure = engine.compute_transitive_closure(proposed, game_id)
                    t_closure_total += time.perf_counter() - t0_closure
                expected = set(proposed)
                pending = list(proposed)
                while pending:
                    for dependency in dependency_edges.get(pending.pop(), set()) - expected:
                        expected.add(dependency)
                        pending.append(dependency)
                if closure != expected:
                    raise RuntimeError("Closure probe returned an invalid dependency set")
                if proposed != expected:
                    raise RuntimeError("Bisection proposed a loadout with missing prerequisites")
                closures_calculated += 1

            metrics["Bisection Step Traversal"] = {
                "count": steps_taken,
                "unit": f"outcomes ({count} mods)",
                "trajectory": trajectory,
                "fs_s": None,
                "db_s": None,
                "elapsed_s": t_steps_total,
                **resources_steps.as_metrics(),
                "throughput": operation_throughput(steps_taken, t_steps_total),
            }

            total_reqs = sum(
                len(m.get_revision("installed").requirements)
                for m in test_mods
                if m.get_revision("installed")
            )
            metrics["Transitive Closure Calc"] = {
                "count": closures_calculated,
                "phase": "diagnostic",
                "unit": f"closures ({total_reqs} reqs)",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": t_closure_total,
                **resources_closures.as_metrics(),
                "throughput": operation_throughput(closures_calculated, t_closure_total),
            }

            # 3. Culprit Convergence Validation
            if not step.is_terminal:
                raise RuntimeError("Bisection did not reach a terminal resolution")
            if step.culprit_mod_uid != culprit_id:
                raise RuntimeError(
                    f"Culprit mismatch: found {step.culprit_mod_uid}, expected {culprit_id}"
                )
            culprit_catalog_id = catalog_ids[culprit_id]
            clean_subsets = {frozenset(row["subset"]) for row in trajectory if not row["crashed"]}
            if not any(
                row["stage"] == BisectorStage.STAGE_ISOLATED_VERIFY
                and row["crashed"]
                and frozenset(row["subset"]) - {culprit_catalog_id} in clean_subsets
                for row in trajectory
            ):
                raise RuntimeError("Bisection reported a culprit without a matched clean loadout")

            metrics["Culprit Isolation"] = {
                "count": 1,
                "unit": "culprit",
                "fs_s": None,
                "db_s": None,
                "elapsed_s": t_init + t_steps_total,
                "throughput": operation_throughput(1, t_init + t_steps_total),
                "elapsed_endpoint": (
                    "scope initialization plus natural outcome traversal; no session persistence"
                ),
                "composite": True,
            }

            metrics["_meta"] = {
                "count": count,
                "steps": steps_taken,
                "closures": closures_calculated,
                "culprit_id": culprit_id,
                "auto_deploy": False,
                "scope": "decision_engine",
                "decision_contract": "natural-traversal-without-deployment-or-session-save-v2",
                "trajectory_fingerprint": stable_fingerprint(
                    [
                        {key: value for key, value in row.items() if key != "elapsed_s"}
                        for row in trajectory
                    ]
                ),
                "setup_time_s": t_setup,
                **describe_workload(env, extract_mode, "decision_engine"),
            }

    metrics["_meta"]["setup_wall_s"] = fixture_setup_wall_s
    metrics["_meta"]["setup_scope"] = "environment/fixture/engine setup through first operation"
    metrics["_meta"]["dimensions"]["culprit_index"] = culprit_idx
    metrics["_meta"]["lifecycle_timing"] = lifecycle_timing
    return metrics
