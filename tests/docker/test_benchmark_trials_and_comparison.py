"""Tests for repeated trials, warmup exclusion, summary statistics, and comparison guards.

Verifies:
1. Deterministic trial summary math (median, spread, min, max, range, IQR).
2. Explicit warmup exclusion from summary calculations while preserving per-trial raw records.
3. Proper handling of invalid, insufficient, and failed trials without crashing.
4. Strict rejection of incompatible comparison baselines (pre-remediation schema, mode drift,
   count mismatch, backend/toolkit mismatch, suite mismatch).
5. Accurate operation and timing deltas/speedups on compatible benchmarks.
6. Runtime trial isolation in fresh environments across repeated executions.
7. CLI driver option parsing for --trials, --warmup, and --compare.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from docker.scenarios.benchmark_stress import (
    main as stress_main,
)
from docker.scenarios.benchmark_stress import (
    run_benchmarks as run_stress_benchmarks,
)
from docker.scenarios.scenario_lib.benchmark_results import (
    IncompatibleBenchmarkError,
    build_benchmark_envelope,
    check_benchmark_compatibility,
    compare_benchmark_results,
    compute_trial_statistics,
    format_benchmark_json,
    get_benchmark_provenance,
    require_benchmark_compatibility,
    summarize_trials,
)

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def declare_synthetic_workload(result):
    """The arithmetic fixture has known, fixed inputs and no display observer."""
    result["provenance"].update(seed=42, topology_fingerprint="synthetic-arithmetic-fixture")
    dimensions = {
        "files": 0,
        "edges": 0,
        "staged_files": 0,
        "declared_archive_bytes": 0,
        "declared_member_bytes": 0,
        "actual_staged_bytes": 0,
        "archive_input_files": 0,
        "archive_input_member_bytes": 0,
        "archive_file_bytes": 0,
        "staged_file_policy": "synthetic arithmetic fixture without files",
        **result["dimensions"],
    }
    result["dimensions"] = dimensions
    for operation in result["operations"].values():
        operation.setdefault("unit", "items")
    result["suites"] = {
        "core": {
            "scope": "synthetic-arithmetic-fixture",
            "effective_payload_mode": "mock",
            "dimensions": result["dimensions"],
            "seed": 42,
            "topology_fingerprint": "synthetic-arithmetic-fixture",
        }
    }


class TestTrialSummaryMath:
    """Verifies deterministic calculation of median, spread, and quartiles."""

    def test_empty_numeric_sequence(self) -> None:
        stats = compute_trial_statistics([])
        assert stats["count"] == 0
        assert stats["median"] is None
        assert stats["mean"] is None
        assert stats["stdev"] is None
        assert stats["cv_pct"] is None
        assert stats["ci_95"] is None
        assert stats["outliers_count"] == 0
        assert stats["spread"] is None
        assert stats["min"] is None
        assert stats["max"] is None
        assert stats["range"] is None
        assert stats["iqr"] is None
        assert stats["raw"] == []

    def test_single_sample_statistics(self) -> None:
        stats = compute_trial_statistics([0.042])
        assert stats["count"] == 1
        assert stats["median"] == 0.042
        assert stats["mean"] == 0.042
        assert stats["stdev"] == 0.0
        assert stats["cv_pct"] == 0.0
        assert stats["ci_95"] == (0.042, 0.042)
        assert stats["outliers_count"] == 0
        assert stats["spread"] == 0.0
        assert stats["min"] == 0.042
        assert stats["max"] == 0.042
        assert stats["range"] == 0.0
        assert stats["iqr"] == 0.0
        assert stats["raw"] == [0.042]

    def test_variance_confidence_and_outlier_detection(self) -> None:
        # Sample with 5 clustered values and 1 severe outlier
        inputs = [10.0, 10.2, 9.8, 10.1, 9.9, 100.0]
        stats = compute_trial_statistics(inputs)
        assert stats["count"] == 6
        assert stats["mean"] == pytest.approx(25.0)
        assert stats["stdev"] > 0.0
        assert stats["cv_pct"] == pytest.approx((stats["stdev"] / stats["mean"]) * 100.0)
        ci_lower, ci_upper = stats["ci_95"]
        assert ci_lower < stats["mean"] < ci_upper
        # 100.0 is well outside Tukey's fences
        assert stats["outliers_count"] == 1

    def test_odd_sample_count_median_and_spread(self) -> None:
        # Unsorted input
        inputs = [10.0, 14.0, 11.0, 15.0, 12.0]
        stats = compute_trial_statistics(inputs)
        assert stats["count"] == 5
        # sorted: [10.0, 11.0, 12.0, 14.0, 15.0] -> median is 12.0
        assert stats["median"] == 12.0
        assert stats["min"] == 10.0
        assert stats["max"] == 15.0
        assert stats["range"] == 5.0
        assert stats["spread"] == 5.0
        assert stats["iqr"] > 0.0

    def test_even_sample_count_median(self) -> None:
        inputs = [10.0, 12.0, 14.0, 16.0]
        stats = compute_trial_statistics(inputs)
        assert stats["count"] == 4
        # median of [10.0, 12.0, 14.0, 16.0] is (12.0 + 14.0) / 2 = 13.0
        assert stats["median"] == 13.0
        assert stats["min"] == 10.0
        assert stats["max"] == 16.0
        assert stats["range"] == 6.0
        assert stats["spread"] == 6.0

    def test_summarize_trials_preserves_watchdog_metrics_and_spread(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_ui_stress")
        trials = []
        for avg_lat, p99_lat, hitch, delayed in [
            (16.0, 30.0, 10.0, 0),
            (18.0, 34.0, 14.0, 2),
            (20.0, 38.0, 18.0, 1),
        ]:
            env = build_benchmark_envelope(
                driver="benchmark_ui_stress",
                suite="core",
                requested_count=2,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
                operations={
                    "UI Mod Action": {
                        "count": 2,
                        "elapsed_s": 0.05,
                        "avg_latency_ms": avg_lat,
                        "p99_latency_ms": p99_lat,
                        "max_hitch_ms": hitch,
                        "delayed_ticks": delayed,
                        "delayed_pct": float(delayed),
                        "scheduled_hz": 60.0,
                        "observation_status": "observed",
                        "sample_count": 60,
                        "status": "completed",
                    }
                },
                session_wall_s=0.1,
                operations_wall_s=0.05,
                summary={
                    "operations_wall_s": 0.05,
                    "avg_latency_ms": avg_lat,
                    "p99_latency_ms": p99_lat,
                    "max_hitch_ms": hitch,
                    "delayed_ticks": delayed,
                    "delayed_pct": float(delayed),
                    "total_ticks": 60,
                },
            )
            env["is_warmup"] = False
            trials.append(env)

        summary = summarize_trials(trials, warmup_count=0)
        op = summary["operations"]["UI Mod Action"]
        assert op["avg_latency_ms"] == 18.0
        assert op["avg_latency_ms_spread"] == 4.0
        assert op["p99_latency_ms"] == 34.0
        assert op["p99_latency_ms_spread"] == 8.0
        assert op["max_hitch_ms"] == 14.0
        assert op["max_hitch_ms_spread"] == 8.0
        assert op["delayed_ticks"] == 1
        assert op["delayed_ticks_spread"] == 2.0

    def test_summarize_trials_filters_none_subsystem_samples(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        trials = []
        for fs_val, db_val in [(0.10, 0.02), (None, None), (0.20, 0.04)]:
            env = build_benchmark_envelope(
                driver="benchmark_stress",
                suite="core",
                requested_count=2,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
                operations={
                    "Batch Staging": {
                        "count": 2,
                        "elapsed_s": 0.05,
                        "fs_accumulated_s": fs_val,
                        "db_accumulated_s": db_val,
                        "fs_s": fs_val,
                        "db_s": db_val,
                        "status": "completed",
                    }
                },
                session_wall_s=0.1,
                operations_wall_s=0.05,
            )
            env["is_warmup"] = False
            trials.append(env)

        summary = summarize_trials(trials, warmup_count=0)
        op = summary["operations"]["Batch Staging"]
        assert op["fs_s"] == pytest.approx(0.15)
        assert op["db_s"] == pytest.approx(0.03)
        assert op["fs_accumulated_s"] == pytest.approx(0.15)
        assert op["db_accumulated_s"] == pytest.approx(0.03)
        assert op["raw_fs_accumulated_s"] == [0.10, None, 0.20]


class TestWarmupExclusion:
    """Verifies that warmup trials are explicitly excluded from summary calculations."""

    def _make_dummy_envelope(
        self,
        elapsed_val: float,
        is_warmup: bool = False,
        status: str = "completed",
    ) -> dict[str, Any]:
        prov = get_benchmark_provenance(driver="test_driver")
        env = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 2,
                    "unit": "mods",
                    "mode": "mock",
                    "status": status,
                    "elapsed_s": elapsed_val,
                    "throughput": 2.0 / elapsed_val if elapsed_val > 0 else 0.0,
                    "fs_s": None,
                    "db_s": None,
                }
            },
            session_wall_s=elapsed_val + 0.01,
            setup_wall_s=0.005,
            operations_wall_s=elapsed_val,
            status=status,
        )
        env["is_warmup"] = is_warmup
        return env

    def test_warmup_trials_are_excluded_from_median_and_spread(self) -> None:
        # 2 warmup runs with high artificial latency (e.g. cold JIT/disk)
        # 3 valid runs with fast latency [0.010, 0.020, 0.030]
        warmup1 = self._make_dummy_envelope(99.0, is_warmup=True)
        warmup2 = self._make_dummy_envelope(88.0, is_warmup=True)
        valid1 = self._make_dummy_envelope(0.010, is_warmup=False)
        valid2 = self._make_dummy_envelope(0.020, is_warmup=False)
        valid3 = self._make_dummy_envelope(0.030, is_warmup=False)

        trials = [warmup1, warmup2, valid1, valid2, valid3]
        summary = summarize_trials(trials, warmup_count=2)

        assert summary["trials_total"] == 5
        assert summary["warmup_trials_requested"] == 2
        assert summary["warmup_trials_excluded"] == 2
        assert summary["valid_trials_analyzed"] == 3
        assert summary["failed_trials_count"] == 0

        # Operation median MUST be 0.020, not distorted by 99.0 or 88.0
        op_stats = summary["operations"]["Batch Staging"]
        assert op_stats["median_s"] == 0.020
        assert op_stats["min_s"] == 0.010
        assert op_stats["max_s"] == 0.030
        assert op_stats["spread_s"] == pytest.approx(0.020)

        # All 5 trials must be retained in raw per-trial results
        annotated = summary["annotated_trials"]
        assert len(annotated) == 5
        assert annotated[0]["is_warmup"] is True
        assert annotated[0]["included_in_summary"] is False
        assert annotated[1]["is_warmup"] is True
        assert annotated[1]["included_in_summary"] is False
        assert annotated[2]["is_warmup"] is False
        assert annotated[2]["included_in_summary"] is True


class TestInvalidAndFailedTrialTreatment:
    """Verifies that failed or insufficient trials do not crash summary math."""

    def test_failed_trial_excluded_from_valid_summary(self) -> None:
        prov = get_benchmark_provenance(driver="test_driver")
        valid1 = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op A": {"count": 2, "elapsed_s": 0.05, "status": "completed"}},
            status="completed",
        )
        failed_trial = {
            "status": "failed",
            "error": "Simulated I/O failure",
            "operations": {},
        }
        valid2 = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=2,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op A": {"count": 2, "elapsed_s": 0.07, "status": "completed"}},
            status="completed",
        )

        summary = summarize_trials([valid1, failed_trial, valid2], warmup_count=0)
        assert summary["trials_total"] == 3
        assert summary["valid_trials_analyzed"] == 2
        assert summary["failed_trials_count"] == 1
        assert summary["operations"]["Op A"]["median_s"] == pytest.approx(0.06)

    def test_all_trials_failed_handled_gracefully(self) -> None:
        failed1 = {"status": "failed", "error": "Crash 1"}
        failed2 = {"status": "failed", "error": "Crash 2"}

        summary = summarize_trials([failed1, failed2], warmup_count=0)
        assert summary["status"] == "failed"
        assert summary["trials_total"] == 2
        assert summary["valid_trials_analyzed"] == 0
        assert summary["failed_trials_count"] == 2
        assert summary["timing"] == {}
        assert summary["operations"] == {}


def make_valid_envelope(**overrides: Any) -> dict[str, Any]:
    prov = get_benchmark_provenance(driver="benchmark_stress")
    base_params = {
        "driver": "benchmark_stress",
        "suite": "core",
        "requested_count": 10,
        "requested_mode": "mock",
        "effective_mode": "mock",
        "provenance": prov,
        "workload_dimensions": {
            "mods": 10,
            "files": 20,
            "edges": 5,
            "actual_staged_bytes": 100,
            "logical_bytes": 1000,
        },
        "operations": {
            "Batch Staging": {
                "count": 10,
                "elapsed_s": 0.05,
                "median_s": 0.05,
                "spread_s": 0.005,
                "status": "completed",
            }
        },
        "session_wall_s": 0.1,
        "operations_wall_s": 0.05,
        "status": "completed",
    }
    base_params.update(overrides)
    return build_benchmark_envelope(**base_params)


class TestIncompatibleResultRejection:
    """Verifies strict rejection of incompatible comparisons."""

    def _make_valid_envelope(self, **overrides: Any) -> dict[str, Any]:
        return make_valid_envelope(**overrides)

    def test_rejects_pre_remediation_schema_baseline(self) -> None:
        baseline = self._make_valid_envelope()
        # Simulate legacy baseline without schema_version or with outdated schema
        baseline["schema_version"] = "2025-10-01"
        candidate = self._make_valid_envelope()

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("Pre-remediation baselines cannot establish a speedup" in r for r in reasons)

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            require_benchmark_compatibility(baseline, candidate)
        assert "Incompatible measurement schema" in str(exc_info.value)

    def test_rejects_driver_mismatch(self) -> None:
        baseline = self._make_valid_envelope(driver="benchmark_stress")
        candidate = self._make_valid_envelope(driver="benchmark_ui_stress")

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("Driver mismatch" in r for r in exc_info.value.reasons)

    def test_rejects_suite_mismatch(self) -> None:
        baseline = self._make_valid_envelope(suite="core")
        candidate = self._make_valid_envelope(suite="recipes")

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("Suite mismatch" in r for r in exc_info.value.reasons)

    def test_rejects_workload_count_mismatch(self) -> None:
        baseline = self._make_valid_envelope(requested_count=10)
        candidate = self._make_valid_envelope(requested_count=50)

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("Workload count mismatch" in r for r in exc_info.value.reasons)

    def test_rejects_mode_mismatch(self) -> None:
        baseline = self._make_valid_envelope(requested_mode="mock", effective_mode="mock")
        candidate = self._make_valid_envelope(requested_mode="real", effective_mode="real")

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("mode mismatch" in r.lower() for r in exc_info.value.reasons)

    def test_rejects_backend_mismatch(self) -> None:
        prov_base = get_benchmark_provenance(driver="test", backend="engine")
        prov_cand = get_benchmark_provenance(driver="test", backend="broadway")
        baseline = make_valid_envelope(provenance=prov_base)
        candidate = make_valid_envelope(provenance=prov_cand)

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("Backend mismatch" in r for r in exc_info.value.reasons)

    def test_rejects_failed_status(self) -> None:
        baseline = self._make_valid_envelope(status="failed")
        candidate = self._make_valid_envelope(status="completed")

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            compare_benchmark_results(baseline, candidate)
        assert any("status is 'failed'" in r for r in exc_info.value.reasons)

    def test_rejects_differing_slow_io_instrumentation(self) -> None:
        prov_base = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_SLOW_IO_MS": 0})
        prov_cand = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_SLOW_IO_MS": 1})
        baseline = make_valid_envelope(provenance=prov_base)
        candidate = make_valid_envelope(provenance=prov_cand)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any(
            "Measurement instrumentation mismatch (DMM_DEV_SLOW_IO_MS)" in r for r in reasons
        )

        with pytest.raises(IncompatibleBenchmarkError) as exc_info:
            require_benchmark_compatibility(baseline, candidate)
        assert any(
            "Measurement instrumentation mismatch (DMM_DEV_SLOW_IO_MS)" in r
            for r in exc_info.value.reasons
        )

    def test_rejects_differing_simulation_flag_instrumentation(self) -> None:
        prov_base = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_FAKE_API": "0"})
        prov_cand = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_FAKE_API": "1"})
        baseline = make_valid_envelope(provenance=prov_base)
        candidate = make_valid_envelope(provenance=prov_cand)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("Measurement instrumentation mismatch (DMM_DEV_FAKE_API)" in r for r in reasons)

    def test_accepts_matching_slow_io_instrumentation(self) -> None:
        prov_base = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_SLOW_IO_MS": 5})
        prov_cand = get_benchmark_provenance(driver="test", dev_flags={"DMM_DEV_SLOW_IO_MS": 5})
        baseline = make_valid_envelope(provenance=prov_base)
        candidate = make_valid_envelope(provenance=prov_cand)

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert compatible
        assert len(reasons) == 0


class TestCompatibleBenchmarkComparison:
    """Verifies that compatible benchmarks produce accurate deltas and speedups."""

    def test_comparison_computes_accurate_deltas_and_speedups(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.050,
                    "median_s": 0.050,
                    "status": "completed",
                }
            },
            operations_wall_s=0.050,
            session_wall_s=0.100,
            status="completed",
        )
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.025,
                    "median_s": 0.025,
                    "status": "completed",
                }
            },
            operations_wall_s=0.025,
            session_wall_s=0.075,
            status="completed",
        )

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        comparison = compare_benchmark_results(baseline, candidate)
        assert comparison["status"] == "compared"
        assert comparison["compatible"] is True

        op_comp = comparison["operations"]["Batch Staging"]
        assert op_comp["baseline_s"] == 0.050
        assert op_comp["candidate_s"] == 0.025
        assert op_comp["delta_s"] == -0.025
        assert op_comp["percent_change"] == -50.0
        assert op_comp["speedup"] == 2.0  # 0.050 / 0.025 = 2.0x
        assert op_comp["classification"] == "unreplicated_point_estimate"

    def test_welch_t_test_significant_speedup(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.100,
                    "median_s": 0.100,
                    "raw_elapsed_s": [0.099, 0.100, 0.101],
                    "status": "completed",
                }
            },
            operations_wall_s=0.100,
            session_wall_s=0.200,
            status="completed",
        )
        baseline["workload"]["trials"] = 3
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.050,
                    "median_s": 0.050,
                    "raw_elapsed_s": [0.049, 0.050, 0.051],
                    "status": "completed",
                }
            },
            operations_wall_s=0.050,
            session_wall_s=0.150,
            status="completed",
        )
        candidate["workload"]["trials"] = 3

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        comparison = compare_benchmark_results(baseline, candidate)
        op_comp = comparison["operations"]["Batch Staging"]
        assert op_comp["classification"] == "significant_speedup"
        assert op_comp["p_value"] is not None and op_comp["p_value"] < 0.05
        assert op_comp["percent_change"] == pytest.approx(-50.0)

    def test_welch_t_test_significant_regression(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.050,
                    "median_s": 0.050,
                    "raw_elapsed_s": [0.049, 0.050, 0.051],
                    "status": "completed",
                }
            },
            operations_wall_s=0.050,
            session_wall_s=0.150,
            status="completed",
        )
        baseline["workload"]["trials"] = 3
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.100,
                    "median_s": 0.100,
                    "raw_elapsed_s": [0.099, 0.100, 0.101],
                    "status": "completed",
                }
            },
            operations_wall_s=0.100,
            session_wall_s=0.200,
            status="completed",
        )
        candidate["workload"]["trials"] = 3

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        comparison = compare_benchmark_results(baseline, candidate)
        op_comp = comparison["operations"]["Batch Staging"]
        assert op_comp["classification"] == "significant_regression"
        assert op_comp["p_value"] is not None and op_comp["p_value"] < 0.05
        assert op_comp["percent_change"] == pytest.approx(100.0)

    def test_noise_threshold_indistinguishable(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.100,
                    "median_s": 0.100,
                    "raw_elapsed_s": [0.0999, 0.1000, 0.1001],
                    "status": "completed",
                }
            },
            operations_wall_s=0.100,
            session_wall_s=0.200,
            status="completed",
        )
        baseline["workload"]["trials"] = 3
        # Candidate is only 1% slower (|delta| < 3.0%)
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.101,
                    "median_s": 0.101,
                    "raw_elapsed_s": [0.1009, 0.1010, 0.1011],
                    "status": "completed",
                }
            },
            operations_wall_s=0.101,
            session_wall_s=0.201,
            status="completed",
        )
        candidate["workload"]["trials"] = 3

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        comparison = compare_benchmark_results(baseline, candidate, noise_threshold_pct=3.0)
        op_comp = comparison["operations"]["Batch Staging"]
        assert op_comp["classification"] == "noise_or_indistinguishable"

    def test_high_variance_indistinguishable(self) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        # Overlapping broad distributions with p >= 0.05
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.100,
                    "median_s": 0.100,
                    "raw_elapsed_s": [0.060, 0.100, 0.140],
                    "status": "completed",
                }
            },
            operations_wall_s=0.100,
            session_wall_s=0.200,
            status="completed",
        )
        baseline["workload"]["trials"] = 3
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "files": 20, "actual_staged_bytes": 0},
            operations={
                "Batch Staging": {
                    "count": 10,
                    "elapsed_s": 0.090,
                    "median_s": 0.090,
                    "raw_elapsed_s": [0.050, 0.090, 0.130],
                    "status": "completed",
                }
            },
            operations_wall_s=0.090,
            session_wall_s=0.190,
            status="completed",
        )
        candidate["workload"]["trials"] = 3

        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)
        comparison = compare_benchmark_results(baseline, candidate)
        op_comp = comparison["operations"]["Batch Staging"]
        # Because of high variance, p-value >= 0.05
        assert op_comp["classification"] == "noise_or_indistinguishable"
        assert op_comp["p_value"] is not None and op_comp["p_value"] >= 0.05

    def test_preserves_source_change_comparisons(self) -> None:
        """Verify comparing source revisions succeeds when measurement boundaries match."""
        prov_base = get_benchmark_provenance(driver="benchmark_stress")
        prov_base["git_commit"] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        prov_base["git"]["revision"] = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

        prov_cand = get_benchmark_provenance(driver="benchmark_stress")
        prov_cand["git_commit"] = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        prov_cand["git"]["revision"] = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

        baseline = make_valid_envelope(provenance=prov_base)
        candidate = make_valid_envelope(provenance=prov_cand)
        declare_synthetic_workload(baseline)
        declare_synthetic_workload(candidate)

        comparison = compare_benchmark_results(baseline, candidate)
        assert comparison["status"] == "compared"
        assert comparison["compatible"] is True


class TestRuntimeRepeatIsolation:
    """Verifies that running repeated trials executes in isolated environments.

    Note: This is a semantic check for environment cleanup, per-trial raw preservation,
    and summary metadata. It does not claim any performance speedup or timing threshold.
    """

    def test_stress_repeated_trials_execution(self) -> None:
        # Run 2 valid trials with 1 warmup trial on minimal mock workload
        result = run_stress_benchmarks(
            count=2,
            suite="core",
            extract_mode="mock",
            trials=2,
            warmup=1,
        )

        assert result["driver"] == "benchmark_stress"
        assert result["suite"] == "core"
        assert result["parameters"]["trials"] == 2
        assert result["parameters"]["warmup"] == 1
        assert result["workload"]["trials"] == 2
        assert result["workload"]["warmup"] == 1

        # Raw trials: total 3 runs (1 warmup + 2 valid)
        raw_trials = result["trials"]
        assert len(raw_trials) == 3
        assert raw_trials[0]["is_warmup"] is True
        assert raw_trials[0]["included_in_summary"] is False
        assert raw_trials[1]["is_warmup"] is False
        assert raw_trials[1]["included_in_summary"] is True
        assert raw_trials[2]["is_warmup"] is False
        assert raw_trials[2]["included_in_summary"] is True

        # Statistical summary
        summary = result["summary"]
        assert summary["trials_total"] == 3
        assert summary["warmup_trials_excluded"] == 1
        assert summary["valid_trials_analyzed"] == 2
        assert summary["failed_trials_count"] == 0

        # Operations report median and spread
        assert "Catalog Generation" in result["operations"]
        cat_op = result["operations"]["Catalog Generation"]
        assert cat_op["median_s"] is not None
        assert cat_op["spread_s"] is not None
        assert cat_op["spread"]["range"] is not None
        assert cat_op["min_s"] <= cat_op["max_s"]

    def test_run_repeated_benchmark_clears_cache_and_collects_gc(self) -> None:
        import gc

        from docker.scenarios.scenario_lib.benchmark_trials import run_repeated_benchmark
        from dunamodmanager.core.cache.memory_cache import memory_cache

        cache_clears = 0
        gc_collects = 0

        orig_clear = memory_cache.clear
        orig_collect = gc.collect

        def counted_clear():
            nonlocal cache_clears
            cache_clears += 1
            return orig_clear()

        def counted_collect():
            nonlocal gc_collects
            gc_collects += 1
            return orig_collect()

        prov = get_benchmark_provenance(driver="test_driver")

        def mock_runner():
            return build_benchmark_envelope(
                driver="benchmark_stress",
                suite="core",
                requested_count=2,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 2, "actual_staged_bytes": 0, "logical_bytes": 0},
                operations={"Op": {"count": 2, "elapsed_s": 0.01, "status": "completed"}},
                session_wall_s=0.02,
                operations_wall_s=0.01,
            )

        with (
            patch.object(memory_cache, "clear", side_effect=counted_clear),
            patch.object(gc, "collect", side_effect=counted_collect),
        ):
            res = run_repeated_benchmark(mock_runner, trials=2, warmup=1)

        assert res["status"] == "completed"
        # 3 total runs (1 warmup + 2 trials). Before and after each -> 2 calls per run -> 6 total.
        assert cache_clears >= 6
        assert gc_collects >= 6

    def test_fault_counters_do_not_claim_kernel_cache_state_or_force_writeback(self) -> None:
        from unittest.mock import MagicMock

        from docker.scenarios.scenario_lib.benchmark_trials import run_repeated_benchmark

        sync_calls = 0

        def fake_sync():
            nonlocal sync_calls
            sync_calls += 1

        rusage_sequence = [
            # Trial 0: majflt from 10 to 15 (delta = 5 > 0 -> cold)
            MagicMock(ru_majflt=10, ru_minflt=100),
            MagicMock(ru_majflt=15, ru_minflt=150),
            # Trial 1: majflt from 15 to 15 (delta = 0 == 0 -> warm)
            MagicMock(ru_majflt=15, ru_minflt=150),
            MagicMock(ru_majflt=15, ru_minflt=190),
        ]

        def fake_getrusage(who):
            return rusage_sequence.pop(0)

        prov = get_benchmark_provenance(driver="test_driver")

        def mock_runner():
            return build_benchmark_envelope(
                driver="benchmark_stress",
                suite="core",
                requested_count=2,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 2, "files": 2, "actual_staged_bytes": 0},
                operations={"Op": {"count": 2, "elapsed_s": 0.01, "status": "completed"}},
                operations_wall_s=0.01,
                session_wall_s=0.02,
                status="completed",
            )

        with (
            patch("os.sync", side_effect=fake_sync),
            patch("resource.getrusage", side_effect=fake_getrusage),
        ):
            res = run_repeated_benchmark(mock_runner, trials=2, warmup=0)

        assert sync_calls == 0
        trials = res["trials"]
        assert len(trials) == 2

        assert trials[0]["ru_majflt"] == 5
        assert trials[0]["ru_minflt"] == 50
        assert trials[0]["cache_state"] == "unmeasured"
        assert "supervisor" in trials[0]["fault_counter_scope"]

        assert trials[1]["ru_majflt"] == 0
        assert trials[1]["ru_minflt"] == 40
        assert trials[1]["cache_state"] == "unmeasured"
        assert res["summary"]["trials_total"] == 2


class TestDriverCliRepeatsAndComparison:
    """Tests CLI argument parsing and execution for --trials, --warmup, and --compare."""

    def test_cli_accepts_trials_and_warmup(self) -> None:
        with patch("docker.scenarios.benchmark_stress.run_benchmarks") as mock_run:
            mock_run.return_value = {
                "driver": "benchmark_stress",
                "suite": "core",
                "operations": {},
                "_meta": {"mode": "mock"},
            }
            ret = stress_main(["--count", "4", "--suite", "core", "--trials", "3", "--warmup", "1"])
            assert ret == 0
            mock_run.assert_called_once_with(
                count=4, suite="core", extract_mode="mock", trials=3, warmup=1
            )

    def test_cli_executes_compare_against_baseline(self, tmp_path: Path) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=4,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op 1": {"count": 4, "elapsed_s": 0.05, "status": "completed"}},
            status="completed",
        )
        baseline_file = tmp_path / "baseline.json"
        declare_synthetic_workload(baseline)
        baseline_file.write_text(format_benchmark_json(baseline), encoding="utf-8")

        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=4,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op 1": {"count": 4, "elapsed_s": 0.03, "status": "completed"}},
            status="completed",
        )

        declare_synthetic_workload(candidate)
        with patch("docker.scenarios.benchmark_stress.run_benchmarks", return_value=candidate):
            ret = stress_main(
                [
                    "--count",
                    "4",
                    "--suite",
                    "core",
                    "--compare",
                    str(baseline_file),
                    "--json",
                ]
            )
            assert ret == 0
            assert "comparison" in candidate
            assert candidate["comparison"]["compatible"] is True

    def test_cli_executes_documented_repeated_baseline_and_single_candidate(
        self, tmp_path: Path
    ) -> None:
        """Verify documented CLI workflow: repeated baseline vs default single candidate."""
        from docker.scenarios.scenario_lib.benchmark_trials import (
            build_multi_trial_envelope,
        )

        prov = get_benchmark_provenance(driver="benchmark_stress")
        raw_runs = []
        for i in range(4):  # 1 warmup + 3 trials
            run_env = build_benchmark_envelope(
                driver="benchmark_stress",
                suite="core",
                requested_count=4,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
                operations={
                    "Op 1": {"count": 4, "elapsed_s": 0.05 + (i * 0.001), "status": "completed"}
                },
                status="completed",
            )
            declare_synthetic_workload(run_env)
            raw_runs.append(run_env)

        multi_baseline = build_multi_trial_envelope(raw_runs, warmup_count=1)
        baseline_file = tmp_path / "baseline.json"
        baseline_file.write_text(format_benchmark_json(multi_baseline), encoding="utf-8")

        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=4,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op 1": {"count": 4, "elapsed_s": 0.03, "status": "completed"}},
            status="completed",
        )
        declare_synthetic_workload(candidate)

        with patch("docker.scenarios.benchmark_stress.run_benchmarks", return_value=candidate):
            ret = stress_main(
                [
                    "--count",
                    "4",
                    "--suite",
                    "core",
                    "--compare",
                    str(baseline_file),
                    "--json",
                ]
            )
            assert ret == 0
            assert "comparison" in candidate
            assert candidate["comparison"]["compatible"] is True
            assert candidate["comparison"]["baseline_summary"]["trials"] == 3
            assert candidate["comparison"]["candidate_summary"]["trials"] == 1

    def test_cli_rejects_incompatible_comparison_baseline(self, tmp_path: Path) -> None:
        prov = get_benchmark_provenance(driver="benchmark_stress")
        # Incompatible count (10 vs 4)
        baseline = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=10,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 10, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={},
            status="completed",
        )
        baseline_file = tmp_path / "baseline.json"
        baseline_file.write_text(format_benchmark_json(baseline), encoding="utf-8")

        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=4,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={},
            status="completed",
        )

        with patch("docker.scenarios.benchmark_stress.run_benchmarks", return_value=candidate):
            ret = stress_main(
                [
                    "--count",
                    "4",
                    "--suite",
                    "core",
                    "--compare",
                    str(baseline_file),
                ]
            )
            # Must return exit code 1 on incompatible comparison
            assert ret == 1

    def test_cli_writes_output_to_writable_path(self, tmp_path: Path) -> None:
        """Verify CLI -o option writes valid envelope JSON to a writable destination path."""
        out_file = tmp_path / "test_out.json"
        prov = get_benchmark_provenance(driver="benchmark_stress")
        candidate = build_benchmark_envelope(
            driver="benchmark_stress",
            suite="core",
            requested_count=4,
            requested_mode="mock",
            effective_mode="mock",
            provenance=prov,
            workload_dimensions={"mods": 4, "actual_staged_bytes": 0, "logical_bytes": 0},
            operations={"Op 1": {"count": 4, "elapsed_s": 0.03, "status": "completed"}},
            status="completed",
        )
        with patch("docker.scenarios.benchmark_stress.run_benchmarks", return_value=candidate):
            ret = stress_main(["--count", "4", "--suite", "core", "-o", str(out_file)])
            assert ret == 0
            assert out_file.is_file()
            parsed = json.loads(out_file.read_text(encoding="utf-8"))
            assert parsed["driver"] == "benchmark_stress"
            assert parsed["parameters"]["requested_count"] == 4
            assert parsed["schema_version"] == candidate["schema_version"]


class TestLivePairComparison:
    """Verifies genuinely matching live runs and rejection of instrumentation differences."""

    def test_live_matching_and_differing_instrumentation_pair(self, tmp_path: Path) -> None:
        baseline_out = tmp_path / "baseline.json"
        cand_matching_out = tmp_path / "cand_matching.json"
        cand_differing_out = tmp_path / "cand_differing.json"

        # 1. Generate live baseline run with DMM_DEV_ALLOW_HOST=1 and slow_io=0
        with patch.dict(
            "os.environ",
            {"DMM_DEV_ALLOW_HOST": "1", "DMM_DEV_SLOW_IO_MS": "0"},
            clear=False,
        ):
            res_base = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")
            baseline_out.write_text(format_benchmark_json(res_base), encoding="utf-8")

        # 2. Run genuinely matching live candidate with same slow_io=0
        with patch.dict(
            "os.environ",
            {"DMM_DEV_ALLOW_HOST": "1", "DMM_DEV_SLOW_IO_MS": "0"},
            clear=False,
        ):
            res_cand = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")
            cand_matching_out.write_text(format_benchmark_json(res_cand), encoding="utf-8")

        # Genuinely matching pair MUST succeed comparison
        comp = compare_benchmark_results(res_base, res_cand)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True

        # 3. Run candidate with differing instrumentation (DMM_DEV_SLOW_IO_MS=1)
        with patch.dict(
            "os.environ",
            {"DMM_DEV_ALLOW_HOST": "1", "DMM_DEV_SLOW_IO_MS": "1"},
            clear=False,
        ):
            res_diff = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")
            cand_differing_out.write_text(format_benchmark_json(res_diff), encoding="utf-8")

        # Differing instrumentation pair MUST be rejected
        compatible, reasons = check_benchmark_compatibility(res_base, res_diff)
        assert not compatible
        assert any(
            "Measurement instrumentation mismatch (DMM_DEV_SLOW_IO_MS)" in r for r in reasons
        )
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(res_base, res_diff)


class TestSamplingCountComparisonContract:
    """Verifies that comparisons support differing sampling counts with constant domain work,

    while strictly rejecting varying per-trial work, mismatched dimensions, and invalid runs.
    """

    def _make_trial_run(
        self,
        *,
        trials: int = 1,
        warmup: int = 0,
        count: int = 10,
        elapsed_base: float = 0.05,
        varying_work: bool = False,
        status: str = "completed",
    ) -> dict[str, Any]:
        """Construct a synthetic benchmark envelope with given trial/warmup and operation work."""
        from docker.scenarios.scenario_lib.benchmark_trials import (
            build_multi_trial_envelope,
        )

        prov = get_benchmark_provenance(driver="benchmark_stress")
        raw_runs = []
        for i in range(warmup + trials):
            op_count = count + i if varying_work else count
            envelope = build_benchmark_envelope(
                driver="benchmark_stress",
                suite="core",
                requested_count=count,
                requested_mode="mock",
                effective_mode="mock",
                provenance=prov,
                workload_dimensions={"mods": count, "files": 20, "actual_staged_bytes": 0},
                operations={
                    "Batch Staging": {
                        "count": op_count,
                        "elapsed_s": elapsed_base + (i * 0.001),
                        "unit": "mods",
                        "status": status,
                    }
                },
                session_wall_s=0.1,
                operations_wall_s=elapsed_base,
                status=status,
            )
            declare_synthetic_workload(envelope)
            raw_runs.append(envelope)

        if trials == 1 and warmup == 0:
            return raw_runs[0]
        return build_multi_trial_envelope(raw_runs, warmup_count=warmup)

    def test_single_and_single_comparison_succeeds(self) -> None:
        """Verify baseline (1 trial) and candidate (1 trial) comparison succeeds."""
        baseline = self._make_trial_run(trials=1, warmup=0, count=10, elapsed_base=0.05)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10, elapsed_base=0.03)

        comp = compare_benchmark_results(baseline, candidate)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["operations"]["Batch Staging"]["baseline_s"] == pytest.approx(0.05)
        assert comp["operations"]["Batch Staging"]["candidate_s"] == pytest.approx(0.03)

    def test_repeated_and_repeated_identical_trial_counts_succeeds(self) -> None:
        """Verify baseline (3 trials) and candidate (3 trials) comparison succeeds."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10, elapsed_base=0.05)
        candidate = self._make_trial_run(trials=3, warmup=1, count=10, elapsed_base=0.03)

        comp = compare_benchmark_results(baseline, candidate)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["baseline_summary"]["trials"] == 3
        assert comp["candidate_summary"]["trials"] == 3

    def test_repeated_baseline_and_single_candidate_documented_sequence_succeeds(self) -> None:
        """Verify documented sequence: repeated baseline (3 trials, 1 warmup) compared

        against single candidate (1 trial, 0 warmup) succeeds with constant domain work.
        """
        baseline = self._make_trial_run(trials=3, warmup=1, count=10, elapsed_base=0.05)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10, elapsed_base=0.03)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert compatible, f"Expected compatibility, but got reasons: {reasons}"

        comp = compare_benchmark_results(baseline, candidate)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["baseline_summary"]["trials"] == 3
        assert comp["candidate_summary"]["trials"] == 1
        assert comp["operations"]["Batch Staging"]["speedup"] > 1.0

    def test_single_baseline_and_repeated_candidate_succeeds(self) -> None:
        """Verify single baseline (1 trial) vs repeated candidate (3 trials) succeeds."""
        baseline = self._make_trial_run(trials=1, warmup=0, count=10, elapsed_base=0.05)
        candidate = self._make_trial_run(trials=3, warmup=1, count=10, elapsed_base=0.03)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert compatible, f"Expected compatibility, but got reasons: {reasons}"

        comp = compare_benchmark_results(baseline, candidate)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["baseline_summary"]["trials"] == 1
        assert comp["candidate_summary"]["trials"] == 3

    def test_differing_repeated_trial_counts_succeeds(self) -> None:
        """Verify comparing 3-trial baseline against 5-trial candidate with constant work."""
        baseline = self._make_trial_run(trials=3, warmup=0, count=10, elapsed_base=0.05)
        candidate = self._make_trial_run(trials=5, warmup=2, count=10, elapsed_base=0.04)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert compatible, f"Expected compatibility, but got reasons: {reasons}"

        comp = compare_benchmark_results(baseline, candidate)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["baseline_summary"]["trials"] == 3
        assert comp["candidate_summary"]["trials"] == 5

    def test_rejects_varying_work_per_trial_in_baseline(self) -> None:
        """Verify comparison rejects baseline when per-trial work varies across trials."""
        baseline = self._make_trial_run(trials=3, warmup=0, count=10, varying_work=True)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10, varying_work=False)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("varying work" in r.lower() or "unavailable" in r.lower() for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_varying_work_per_trial_in_candidate(self) -> None:
        """Verify comparison rejects candidate when per-trial work varies across trials."""
        baseline = self._make_trial_run(trials=3, warmup=0, count=10, varying_work=False)
        candidate = self._make_trial_run(trials=3, warmup=0, count=10, varying_work=True)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("varying work" in r.lower() or "unavailable" in r.lower() for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_differing_work_counts_across_sampling(self) -> None:
        """Verify comparison rejects when constant domain work count differs (10 vs 20)."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10)
        candidate = self._make_trial_run(trials=1, warmup=0, count=20)

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_failed_status_across_sampling(self) -> None:
        """Verify comparison rejects when candidate has failed status."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10, status="completed")
        candidate = self._make_trial_run(trials=1, warmup=0, count=10, status="failed")

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("status" in r for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_instrumentation_mismatch_across_sampling(self) -> None:
        """Verify comparison rejects when dev_flags differ across sampling counts."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10)
        candidate["provenance"]["dev_flags"]["DMM_DEV_SLOW_IO_MS"] = 10

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("DMM_DEV_SLOW_IO_MS" in r for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_topology_mismatch_across_sampling(self) -> None:
        """Verify comparison rejects when topology_fingerprint differs across sampling counts."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10)
        candidate["provenance"]["topology_fingerprint"] = "different-topology"
        candidate["suites"]["core"]["topology_fingerprint"] = "different-topology"

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("topology" in r.lower() for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    def test_rejects_insufficient_observations_across_sampling(self) -> None:
        """Verify comparison rejects when candidate has insufficient UI observations."""
        baseline = self._make_trial_run(trials=3, warmup=1, count=10)
        candidate = self._make_trial_run(trials=1, warmup=0, count=10)
        candidate["operations"]["Batch Staging"]["observation_status"] = "insufficient"
        candidate["operations"]["Batch Staging"]["sample_count"] = 0

        compatible, reasons = check_benchmark_compatibility(baseline, candidate)
        assert not compatible
        assert any("insufficient" in r.lower() for r in reasons)
        with pytest.raises(IncompatibleBenchmarkError):
            require_benchmark_compatibility(baseline, candidate)

    @pytest.mark.parametrize("field", ["counts_per_trial", "observations"])
    @pytest.mark.parametrize("side", ["baseline", "candidate"])
    def test_rejects_constant_claim_with_inconsistent_trial_work(self, field, side) -> None:
        baseline = self._make_trial_run(trials=3, warmup=1)
        candidate = self._make_trial_run(trials=5, warmup=0)
        result = baseline if side == "baseline" else candidate
        operation = result["operations"]["Batch Staging"]
        if field == "counts_per_trial":
            operation[field][-1] += 1
        else:
            operation[field][-1]["count"] += 1

        with pytest.raises(IncompatibleBenchmarkError, match="inconsistent per-trial work"):
            compare_benchmark_results(baseline, candidate)

    @pytest.mark.parametrize(
        "change",
        ["schema", "dimensions", "missing-operation", "failed-outcome", "missing-observation"],
    )
    def test_differing_sampling_preserves_validity_guards(self, change) -> None:
        baseline = self._make_trial_run(trials=3, warmup=1)
        candidate = self._make_trial_run(trials=1, warmup=0)
        operation = candidate["operations"]["Batch Staging"]
        if change == "schema":
            candidate.pop("schema_version")
        elif change == "dimensions":
            candidate["dimensions"]["files"] += 1
        elif change == "missing-operation":
            candidate["operations"].clear()
        elif change == "failed-outcome":
            operation["validation"] = False
        else:
            for result in (baseline, candidate):
                result["driver"] = "benchmark_ui_stress"
                result["_meta"].update(scheduled_interval_ms=16, delayed_threshold_ms=32)

        with pytest.raises(IncompatibleBenchmarkError):
            compare_benchmark_results(baseline, candidate)

    def test_live_differing_sampling_counts_with_constant_domain_work(self, tmp_path: Path) -> None:
        """Verify live runs: 2-trial baseline compares cleanly against 1-trial candidate."""
        baseline_out = tmp_path / "live_baseline.json"
        cand_out = tmp_path / "live_candidate.json"

        with patch.dict(
            "os.environ",
            {"DMM_DEV_ALLOW_HOST": "1", "DMM_DEV_SLOW_IO_MS": "0"},
            clear=False,
        ):
            # Baseline with 2 trials + 1 warmup
            res_base = run_stress_benchmarks(
                count=2, suite="core", extract_mode="mock", trials=2, warmup=1
            )
            baseline_out.write_text(format_benchmark_json(res_base), encoding="utf-8")

            # Candidate with default 1 trial + 0 warmup
            res_cand = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")
            cand_out.write_text(format_benchmark_json(res_cand), encoding="utf-8")

        comp = compare_benchmark_results(res_base, res_cand)
        assert comp["status"] == "compared"
        assert comp["compatible"] is True
        assert comp["baseline_summary"]["trials"] == 2
        assert comp["candidate_summary"]["trials"] == 1
