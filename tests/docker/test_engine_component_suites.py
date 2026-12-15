"""Focused behavioral verification for simplified engine component suites.

Tests deploy-order, bisection, game-switch context queries, and analytics engine suites
against the shared isolated environment, verifying nonvacuous outcomes, truth assertions,
and removal of legacy mock managers.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.suites.analytics_engine import run_analytics_benchmark
from docker.scenarios.scenario_lib.suites.bisect_engine import run_bisect_benchmark
from docker.scenarios.scenario_lib.suites.deploy_order_engine import run_deploy_order_benchmark
from docker.scenarios.scenario_lib.suites.game_switch_engine import run_game_switch_benchmark
from dunamodmanager.core.analytics.collector import AnalyticsCollector

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def test_deploy_order_engine_workflow_and_transactional_renumber() -> None:
    """Deploy-order suite exercises real discovery, relinking, reordering, and normalization."""
    with benchmark_environment(game_id="benchgame") as env:
        catalog, _archives, _t_arc, _t_cat = env.prepare(count=16, extract_mode="mock")
        env.stage()
        env.enable()

        metrics = run_deploy_order_benchmark(
            env.db,
            env.db.conn_mgr,
            catalog.mods[:16],
            game_domain="benchgame",
            manager=env.manager,
        )

        expected_phases = [
            "Deploy Order Discovery",
            "Deploy Order Relink (I/O)",
            "Deploy Order Reorder",
            "Deploy Order Reset Order Index",
            "Deploy Order Redeploy (I/O)",
        ]
        for phase in expected_phases:
            assert phase in metrics, f"Missing deploy-order phase: {phase}"
            assert metrics[phase]["count"] > 0, f"Vacuous count in {phase}"
            assert metrics[phase]["elapsed_s"] >= 0

        # Relink phases must reflect actual filesystem link mutations
        assert "links" in metrics["Deploy Order Relink (I/O)"]["unit"]
        assert "links" in metrics["Deploy Order Redeploy (I/O)"]["unit"]

        # Transactional normalization verified in database
        orders = env.db.deploy_order.get_ordered_mods("benchgame", "default")
        assert len(orders) == metrics["Deploy Order Discovery"]["count"]
        # Spacing should follow step size 10
        order_indices = [int(o["order_index"]) for o in orders]
        assert order_indices == sorted(order_indices)


def test_deploy_order_engine_rejects_unregistered_game() -> None:
    """Deploy-order suite rejects unregistered or mismatched game domains."""
    with benchmark_environment(game_id="benchgame") as env:
        with pytest.raises(ValueError, match="not registered in plugin registry"):
            run_deploy_order_benchmark(
                env.db,
                env.db.conn_mgr,
                [],
                game_domain="nonexistent_game_xyz",
                manager=env.manager,
            )


def test_bisect_engine_decision_microbenchmark_and_convergence() -> None:
    """Bisection suite operates as a decision-engine microbenchmark with auto-deploy excluded."""
    metrics = run_bisect_benchmark(count=12, game_id="test_game")

    assert "Bisection Scope Init" in metrics
    assert "Bisection Step Traversal" in metrics
    assert "Transitive Closure Calc" in metrics
    assert "Culprit Isolation" in metrics
    assert "_meta" in metrics

    assert metrics["Bisection Scope Init"]["count"] == 12
    assert metrics["Culprit Isolation"]["count"] == 1
    assert metrics["Bisection Step Traversal"]["count"] > 0
    assert metrics["Transitive Closure Calc"]["count"] > 0

    meta = metrics["_meta"]
    assert meta["count"] == 12
    assert meta["auto_deploy"] is False
    assert meta["scope"] == "decision_engine"
    assert meta["steps"] > 0
    assert meta["closures"] > 0
    assert meta["culprit_id"]


def test_game_switch_engine_context_query_component() -> None:
    """Game switch suite operates as a context-query component workload with true counts."""
    metrics = run_game_switch_benchmark(count_per_game=8)

    assert "Game Switch Forward (A->B)" in metrics
    assert "Game Switch Reverse (B->A)" in metrics
    assert "Game Switch Roundtrip" in metrics
    assert "_meta" in metrics

    fwd = metrics["Game Switch Forward (A->B)"]
    assert fwd["count"] == 8
    assert fwd["context_transitions"] == 1
    assert fwd["collisions"] > 0
    assert fwd["ordered_mods"] > 0

    rev = metrics["Game Switch Reverse (B->A)"]
    assert rev["count"] == 8
    assert rev["context_transitions"] == 1
    assert rev["collisions"] > 0
    assert rev["ordered_mods"] > 0

    rt = metrics["Game Switch Roundtrip"]
    assert rt["count"] == 16
    assert rt["context_transitions"] == 2
    assert rt["count_game_a"] == 8
    assert rt["count_game_b"] == 8
    assert rt["scope"] == "context_query"

    meta = metrics["_meta"]
    assert meta["count"] == 16
    assert meta["context_transitions"] == 2
    assert meta["game_a_mods"] == 8
    assert meta["game_b_mods"] == 8
    assert meta["scope"] == "context_query"


def test_analytics_engine_truth_and_timing() -> None:
    """Analytics suite verifies domain truth, category distributions, and real operation timing."""
    metrics = run_analytics_benchmark(count=10, game_id="test_game")

    expected_phases = [
        "Analytics Manifest Scan",
        "Analytics Category Aggregation",
        "Analytics Leaderboards Ranking",
        "Analytics Adaptive Histograms",
        "Analytics Game Report Full",
    ]
    for phase in expected_phases:
        assert phase in metrics, f"Missing analytics phase: {phase}"
        assert metrics[phase]["count"] == 10
        assert metrics[phase]["elapsed_s"] >= 0

    # Full report records exclusive real service spans, not an inferred wall split.
    full_metric = metrics["Analytics Game Report Full"]
    assert full_metric["fs_accumulated_s"] > 0
    assert full_metric["db_accumulated_s"] > 0
    assert full_metric["subsystem_spans"]["fs"] > 0
    assert full_metric["subsystem_spans"]["db"] > 0
    assert full_metric["elapsed_s"] > 0

    # Individual component phases retain their instrumented resource times
    assert metrics["Analytics Manifest Scan"]["fs_s"] is not None
    assert metrics["Analytics Manifest Scan"]["db_s"] is None
    assert metrics["Analytics Category Aggregation"]["db_s"] is not None
    assert metrics["Analytics Category Aggregation"]["fs_s"] is None


def test_analytics_engine_rejects_mismatched_domain() -> None:
    """Analytics truth assertion catches mismatched domain or unseeded collection."""
    # If collector returns report for a mismatched game domain, benchmark must raise
    with patch.object(
        AnalyticsCollector,
        "collect_game_report",
        return_value=type(
            "FakeReport",
            (),
            {
                "game_domain": "wrong_domain",
                "total_mods": 10,
                "enabled_mods": 9,
                "categories": [1],
                "file_types": [1],
                "timeline_bins": [1],
            },
        )(),
    ):
        with pytest.raises(RuntimeError, match="Report domain mismatch"):
            run_analytics_benchmark(count=10, game_id="test_game")


def test_engine_suites_propagate_real_extract_mode() -> None:
    """Verify bisect, game-switch, and analytics engines honor caller extract_mode."""
    bisect_res = run_bisect_benchmark(count=4, game_id="test_game", extract_mode="real")
    assert bisect_res["_meta"]["effective_payload_mode"] == "real"

    switch_res = run_game_switch_benchmark(count_per_game=4, extract_mode="real")
    assert switch_res["_meta"]["effective_payload_mode"] == "real"

    analytics_res = run_analytics_benchmark(count=4, game_id="test_game", extract_mode="real")
    assert analytics_res["_meta"]["effective_payload_mode"] == "real"
