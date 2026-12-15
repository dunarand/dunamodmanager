"""Repeated trials, warmup exclusion, summary statistics, and comparison guards.

Provides minimal repetition and warmup support for benchmarking corrected workloads
in independent fresh environments or owned processes. Rejects comparisons against
incompatible measurement schemas, workload counts, modes, or backends.
"""

from __future__ import annotations

import gc
import logging
import math
import resource
import statistics
import traceback
import warnings
from collections.abc import Callable, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from docker.scenarios.scenario_lib.benchmark_phases import progress
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "2026-11-09.3"

# Behavioral settings that directly affect benchmark execution, SQLite instrumentation,
# or synthetic state
MEASUREMENT_AFFECTING_DEV_FLAGS = (
    "DMM_DEV_SLOW_IO_MS",
    "DMM_DEV_FAKE_API",
    "DMM_DEV_FAKE_ARCHIVES",
    "DMM_DEV_STRESS_MODS",
    "DMM_DEV_FAKE_CONFLICTS",
    "DMM_DEV_MOCK_PROTON",
    "DMM_DEV_FAKE_TROUBLESHOOT",
)

# Environmental containment flags that configure sandboxing without altering domain algorithms
CONTAINMENT_DEV_FLAGS = (
    "DMM_DEV_CONTAINER",
    "DMM_DEV_ALLOW_HOST",
    "DMM_DEV_PLAINTEXT_KEYRING",
    "DMM_DISABLE_WEBKIT_SANDBOX",
)

# Canonical development flags captured in benchmark telemetry.
# Excludes non-measurement host network addresses (e.g. BROADWAY_HOST_IP)
# and avoids sweeping environment secrets.
DEV_FLAG_NAMES = MEASUREMENT_AFFECTING_DEV_FLAGS + CONTAINMENT_DEV_FLAGS


class IncompatibleBenchmarkError(ValueError):
    """Raised when two benchmark results cannot be compared due to schema or workload drift."""

    def __init__(self, message: str, reasons: list[str] | None = None) -> None:
        super().__init__(message)
        self.reasons = reasons or []


def _betacf(a: float, b: float, x: float, max_iter: int = 200, eps: float = 1e-12) -> float:
    """Continued fraction for regularized incomplete beta function (Lentz's method)."""
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < 1e-30:
        d = 1e-30
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        # Even step
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        h *= d * c

        # Odd step
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < 1e-30:
            d = 1e-30
        c = 1.0 + aa / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        del_h = d * c
        h *= del_h
        if abs(del_h - 1.0) < eps:
            break
    return h


def ibeta(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta function I_x(a, b)."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    lbeta = math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)
    front = math.exp(math.log(x) * a + math.log(1.0 - x) * b - lbeta)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    else:
        return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def student_t_two_tailed_p(t: float, df: float) -> float:
    """Compute two-tailed p-value for Student's t distribution with df degrees of freedom."""
    if df <= 0.0:
        return 1.0
    if math.isnan(t):
        return 1.0
    if math.isinf(t):
        return 0.0
    t_sq = t * t
    x = df / (df + t_sq)
    return ibeta(0.5 * df, 0.5, x)


def t_critical_95(df: int | float) -> float:
    """Return two-tailed 95% critical value (p = 0.05) for Student's t distribution."""
    if df < 1:
        return 0.0
    # Exact precomputed values for common integer degrees of freedom 1..30
    _t_table = {
        1: 12.7062,
        2: 4.3027,
        3: 3.1824,
        4: 2.7764,
        5: 2.5706,
        6: 2.4469,
        7: 2.3646,
        8: 2.3060,
        9: 2.2622,
        10: 2.2281,
        11: 2.2010,
        12: 2.1788,
        13: 2.1604,
        14: 2.1448,
        15: 2.1314,
        16: 2.1199,
        17: 2.1098,
        18: 2.1009,
        19: 2.0930,
        20: 2.0860,
        21: 2.0796,
        22: 2.0739,
        23: 2.0687,
        24: 2.0639,
        25: 2.0595,
        26: 2.0555,
        27: 2.0518,
        28: 2.0484,
        29: 2.0452,
        30: 2.0423,
    }
    int_df = int(round(df))
    if int_df in _t_table and abs(df - int_df) < 1e-4:
        return _t_table[int_df]
    if df >= 100:
        return 1.95996

    # Bisection for df outside table
    low, high = 1.95996, 12.7062
    for _ in range(30):
        mid = (low + high) / 2.0
        p = student_t_two_tailed_p(mid, df)
        if p > 0.05:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def welch_t_test(
    sample_baseline: Sequence[float],
    sample_candidate: Sequence[float],
) -> tuple[float | None, float | None, float | None]:
    """Compute Welch's t-test for unequal variances between baseline and candidate samples.

    Returns:
        (t_statistic, degrees_of_freedom, two_tailed_p_value)
    """
    n1 = len(sample_baseline)
    n2 = len(sample_candidate)
    if n1 < 2 or n2 < 2:
        return None, None, None

    m1 = statistics.fmean(sample_baseline)
    m2 = statistics.fmean(sample_candidate)
    s1 = statistics.stdev(sample_baseline)
    s2 = statistics.stdev(sample_candidate)

    v1 = (s1**2) / n1
    v2 = (s2**2) / n2
    se = math.sqrt(v1 + v2)

    if se == 0.0:
        if m1 == m2:
            return 0.0, float(n1 + n2 - 2), 1.0
        else:
            return float("inf"), float(n1 + n2 - 2), 0.0

    t_stat = (m2 - m1) / se

    denom = 0.0
    if n1 > 1 and v1 > 0:
        denom += (v1**2) / (n1 - 1)
    if n2 > 1 and v2 > 0:
        denom += (v2**2) / (n2 - 1)

    df = ((v1 + v2) ** 2) / denom if denom > 0 else float(n1 + n2 - 2)
    p_val = student_t_two_tailed_p(t_stat, df)
    return t_stat, df, p_val


def compute_trial_statistics(values: Sequence[float]) -> dict[str, Any]:
    """Compute deterministic median, spread, and variance across numeric samples."""
    if not values:
        return {
            "count": 0,
            "median": None,
            "mean": None,
            "stdev": None,
            "cv_pct": None,
            "ci_95": None,
            "outliers_count": 0,
            "spread": None,
            "min": None,
            "max": None,
            "range": None,
            "iqr": None,
            "raw": [],
        }

    sorted_vals = sorted(values)
    n = len(sorted_vals)
    min_val = float(sorted_vals[0])
    max_val = float(sorted_vals[-1])
    range_val = max_val - min_val
    med_val = float(statistics.median(sorted_vals))
    mean_val = float(statistics.fmean(sorted_vals))
    stdev_val = float(statistics.stdev(sorted_vals)) if n >= 2 else 0.0
    cv_pct = (stdev_val / mean_val * 100.0) if mean_val != 0.0 else 0.0

    if n >= 2:
        quartiles = statistics.quantiles(sorted_vals, n=4, method="inclusive")
        iqr_val = quartiles[2] - quartiles[0]
        q1 = quartiles[0]
        q3 = quartiles[2]
        lower_fence = q1 - 1.5 * iqr_val
        upper_fence = q3 + 1.5 * iqr_val
        outliers_count = sum(1 for v in sorted_vals if v < lower_fence or v > upper_fence)

        margin = t_critical_95(n - 1) * (stdev_val / math.sqrt(n))
        ci_95 = (mean_val - margin, mean_val + margin)
    else:
        iqr_val = 0.0
        outliers_count = 0
        ci_95 = (mean_val, mean_val)

    return {
        "count": n,
        "median": med_val,
        "mean": mean_val,
        "stdev": stdev_val,
        "cv_pct": cv_pct,
        "ci_95": ci_95,
        "outliers_count": outliers_count,
        "spread": range_val,
        "min": min_val,
        "max": max_val,
        "range": range_val,
        "iqr": iqr_val,
        "raw": [float(v) for v in values],
    }


def result_validation_errors(result: dict[str, Any], expected_operations=()) -> list[str]:
    """Validate required work and observations independently of the root status."""
    errors = []
    if result.get("status") != "completed" or result.get("error"):
        errors.append(f"benchmark status is {result.get('status')!r}: {result.get('error') or ''}")
    operations = result.get("operations", {})
    if not operations:
        errors.append("No operations recorded")
    required = set(expected_operations) | set(result.get("required_operations", []))
    if result.get("schema_version") == SCHEMA_VERSION and "required_operations" not in result:
        errors.append("Required operation contract is unavailable")
    for name in sorted(required - operations.keys()):
        errors.append(f"Missing required operation: {name}")
    for name, op in operations.items():
        status = op.get("status", "completed")
        if status in ("inapplicable", "skipped"):
            if not op.get("reason"):
                errors.append(f"{name}: {status} without reason")
            continue
        if status != "completed":
            errors.append(f"{name}: status {status!r}")
        elapsed = op.get("elapsed_s")
        if not isinstance(elapsed, (float, int)) or not math.isfinite(elapsed) or elapsed < 0:
            errors.append(f"{name}: unavailable or invalid operation timing")
        throughput = op.get("throughput")
        count = op.get("count")
        if (
            isinstance(count, (int, float))
            and count > 0
            and isinstance(elapsed, (int, float))
            and elapsed > 0
            and throughput is not None
            and (
                not isinstance(throughput, (int, float))
                or not math.isclose(throughput * elapsed, count, rel_tol=1e-6)
            )
            and "valid_samples" not in op
        ):
            errors.append(f"{name}: throughput denominator differs from elapsed_s")
        observation = op.get("observation_status")
        if (
            result.get("driver") == "benchmark_ui_stress"
            and not op.get("observations")
            and observation != "observed"
        ):
            errors.append(f"{name}: required UI observation metadata is unavailable")
        if observation is not None and (
            observation != "observed" or (op.get("sample_count", op.get("total_ticks", 0)) or 0) < 1
        ):
            errors.append(f"{name}: insufficient required observations")
        if op.get("validation") is False:
            errors.append(f"{name}: outcome validation failed")
        if op.get("subsystem_timing"):
            for subsystem in ("fs", "db"):
                accumulated = op.get(f"{subsystem}_accumulated_s")
                if accumulated != op.get(f"{subsystem}_s"):
                    errors.append(f"{name}: inconsistent {subsystem} timing aliases")
                if accumulated is not None and (
                    not isinstance(accumulated, (int, float))
                    or not math.isfinite(accumulated)
                    or accumulated < 0
                ):
                    errors.append(f"{name}: invalid accumulated {subsystem} time")
        if "valid_samples" in op and status == "completed":
            if op["valid_samples"] < 1 or len(op.get("raw_elapsed_s", [])) != op["valid_samples"]:
                errors.append(f"{name}: invalid aggregate sample count")
        for observation_row in op.get("observations", []):
            errors.extend(
                result_validation_errors(
                    {
                        "status": "completed",
                        "driver": result.get("driver"),
                        "operations": {name: observation_row},
                    }
                )
            )
    return errors


def summarize_trials(raw_trials: Sequence[dict[str, Any]], warmup_count: int = 0) -> dict[str, Any]:
    """Exclude invalid/warmup trials; retain phase status, observations and varying work."""
    annotated = []
    valid = []
    expected = set().union(*(trial.get("operations", {}) for trial in raw_trials))
    for idx, trial in enumerate(raw_trials):
        row = deepcopy(trial)
        row["trial_index"] = idx
        row["is_warmup"] = idx < warmup_count
        row["validation_errors"] = result_validation_errors(trial, expected)
        if valid and not row["validation_errors"]:
            reference = compatibility_signature(valid[0])
            current = compatibility_signature(trial)
            for key in (
                "identity",
                "dimensions",
                "provenance",
                "observer",
                "suites",
                "timing_contract",
            ):
                if reference[key] != current[key]:
                    row["validation_errors"].append(f"Repeated workload differs: {key}")
            for name, operation in trial.get("operations", {}).items():
                previous = valid[0].get("operations", {}).get(name, {})
                if operation.get("status") == previous.get("status") == "completed":
                    for key in (
                        "unit",
                        "mode",
                        "fixture_mode",
                        "phase",
                        "composite",
                        "subsystem_timing",
                    ):
                        if operation.get(key) != previous.get(key):
                            row["validation_errors"].append(
                                f"Repeated operation differs: {name}.{key}"
                            )
        row["included_in_summary"] = not row["is_warmup"] and not row["validation_errors"]
        annotated.append(row)
        if row["included_in_summary"]:
            valid.append(row)
    failed = [row for row in annotated if row["validation_errors"] and not row["is_warmup"]]
    failed_warmups = [row for row in annotated if row["validation_errors"] and row["is_warmup"]]
    operations = {}
    for name in sorted(expected):
        rows = [trial["operations"][name] for trial in valid]
        if not rows:
            continue
        statuses = [row.get("status", "completed") for row in rows]
        completed = [row for row in rows if row.get("status", "completed") == "completed"]
        counts = [row.get("count") for row in completed]
        stats = compute_trial_statistics([row["elapsed_s"] for row in completed])
        homogeneous = len(set(statuses)) == 1
        status = statuses[0] if homogeneous else "mixed"
        operations[name] = {
            **{
                key: deepcopy(rows[0][key])
                for key in ("unit", "mode", "fixture_mode", "phase", "composite", "reason")
                if key in rows[0]
            },
            "status": status,
            "count": counts[0] if counts and all(c == counts[0] for c in counts) else None,
            "counts_per_trial": [row.get("count") for row in rows],
            "count_semantics": "constant"
            if counts and all(c == counts[0] for c in counts)
            else "per-trial; elapsed samples cover varying work",
            "valid_samples": stats["count"],
            "elapsed_s": stats["median"],
            "median_s": stats["median"],
            "spread_s": stats["spread"],
            "min_s": stats["min"],
            "max_s": stats["max"],
            "spread": {key: stats[key] for key in ("min", "max", "range", "iqr")},
            "raw_elapsed_s": stats["raw"],
            "throughput": compute_trial_statistics(
                [row["throughput"] for row in completed if row.get("throughput") is not None]
            )["median"],
            "fs_s": None,
            "db_s": None,
            "observations": deepcopy(rows),
        }
        # Report the median of each trial's accumulated time, not the sum of trials.
        # Missing scope measurements remain unavailable rather than becoming zero.
        contracts = [row.get("subsystem_timing") for row in rows]
        if contracts and contracts[0] and all(value == contracts[0] for value in contracts):
            operations[name]["subsystem_timing"] = contracts[0]
        for subsystem in ("fs", "db"):
            key = f"{subsystem}_accumulated_s"
            values = [
                row.get(key) if row.get(key) is not None else row.get(f"{subsystem}_s")
                for row in completed
            ]
            valid_values = [v for v in values if v is not None]
            resource_stats = compute_trial_statistics(valid_values) if valid_values else None
            value = resource_stats["median"] if resource_stats else None
            operations[name][key] = value
            operations[name][f"{subsystem}_s"] = value
            operations[name][f"raw_{key}"] = values
            operations[name][f"{subsystem}_statistics"] = resource_stats
        operations[name]["subsystem_spans_per_trial"] = [row.get("subsystem_spans") for row in rows]
        # A first observation's sample count/latency is not an aggregate observation.
        for key in (
            "sample_count",
            "total_ticks",
            "observation_status",
            "action_s",
            "settle_s",
            "sampling_s",
            "priming_s",
            "observation_wall_s",
        ):
            operations[name].pop(key, None)
        for metric in (
            "avg_latency_ms",
            "p99_latency_ms",
            "max_hitch_ms",
            "delayed_ticks",
            "delayed_pct",
        ):
            samples = [row[metric] for row in completed if row.get(metric) is not None]
            if samples:
                metric_stats = compute_trial_statistics(samples)
                med = metric_stats["median"]
                if metric == "delayed_ticks" and isinstance(med, float) and med.is_integer():
                    med = int(med)
                operations[name][metric] = med
                operations[name][f"{metric}_spread"] = metric_stats["spread"]
                operations[name][f"{metric}_statistics"] = metric_stats
    timing = {}
    for key in set().union(*(trial.get("timing", {}) for trial in valid)):
        timing[key] = compute_trial_statistics(
            [trial["timing"][key] for trial in valid if trial["timing"].get(key) is not None]
        )
    status = (
        "completed"
        if valid and not failed and not failed_warmups
        else "partial-failure"
        if valid
        else "failed"
        if failed or failed_warmups
        else "no-valid-trials"
    )
    return {
        "status": status,
        "trials_total": len(raw_trials),
        "warmup_trials_requested": warmup_count,
        "warmup_trials_excluded": min(warmup_count, len(raw_trials)),
        "failed_warmup_trials_count": len(failed_warmups),
        "valid_trials_analyzed": len(valid),
        "failed_trials_count": len(failed),
        "timing": timing,
        "operations": operations,
        "annotated_trials": annotated,
    }


def build_multi_trial_envelope(
    raw_trials: Sequence[dict[str, Any]], warmup_count: int = 0
) -> dict[str, Any]:
    """Build a consolidated benchmark envelope summarizing repeated trials."""
    summary = summarize_trials(raw_trials, warmup_count=warmup_count)
    annotated = summary.pop("annotated_trials", list(raw_trials))

    # Base metadata from first valid trial, or first trial
    valid = [t for t in annotated if t.get("included_in_summary")]
    base = valid[0] if valid else annotated[0] if annotated else {}

    timing: dict[str, float | None] = {k: summary["timing"][k]["median"] for k in summary["timing"]}

    watchdog_summary: dict[str, Any] = {}
    if valid:
        for key in (
            "fs_time_s",
            "db_time_s",
            "total_ticks",
            "min_latency_ms",
            "avg_latency_ms",
            "p50_latency_ms",
            "p90_latency_ms",
            "p95_latency_ms",
            "p99_latency_ms",
            "max_latency_ms",
            "max_hitch_ms",
            "delayed_ticks",
            "delayed_pct",
            "scheduling_delays_33ms",
            "hitches_50ms",
            "freezes_100ms",
        ):
            vals = [
                trial.get("_summary", {}).get(key)
                for trial in valid
                if trial.get("_summary", {}).get(key) is not None
            ]
            if vals:
                med = compute_trial_statistics(vals)["median"]
                if (
                    key
                    in (
                        "delayed_ticks",
                        "total_ticks",
                        "scheduling_delays_33ms",
                        "hitches_50ms",
                        "freezes_100ms",
                    )
                    and isinstance(med, float)
                    and med.is_integer()
                ):
                    med = int(med)
                watchdog_summary[key] = med

    req_count = base.get("requested_count", base.get("parameters", {}).get("requested_count", 0))
    req_mode = base.get("requested_mode", base.get("parameters", {}).get("requested_mode", "mock"))
    eff_mode = base.get("effective_mode", base.get("parameters", {}).get("effective_mode", "mock"))
    dims = base.get("dimensions", base.get("workload", {}).get("dimensions", {}))
    provenance = base.get("provenance", {})

    envelope: dict[str, Any] = {
        "version": 1,
        "schema_version": SCHEMA_VERSION,
        "driver": base.get("driver", "benchmark_stress"),
        "suite": base.get("suite", "core"),
        "status": summary["status"],
        "parameters": {
            "requested_count": req_count,
            "requested_mode": req_mode,
            "effective_mode": eff_mode,
            "trials": len(raw_trials) - warmup_count,
            "warmup": warmup_count,
        },
        "requested_count": req_count,
        "requested_mode": req_mode,
        "effective_mode": eff_mode,
        "provenance": provenance,
        "dimensions": dims,
        "workload": {
            "requested_count": req_count,
            "requested_mode": req_mode,
            "effective_mode": eff_mode,
            "trials": len(raw_trials) - warmup_count,
            "warmup": warmup_count,
            "dimensions": dims,
        },
        "timing": timing,
        "operations": summary["operations"],
        "suites": deepcopy(base.get("suites", {})),
        "trials": annotated,
        "summary": summary,
        "_meta": {
            **base.get("_meta", {}),
            "schema_version": SCHEMA_VERSION,
            "driver": base.get("driver", "benchmark_stress"),
            "suite": base.get("suite", "core"),
            "count": req_count,
            "requested_count": req_count,
            "workload_count": dims.get("mods"),
            "trials_count": len(raw_trials) - warmup_count,
            "warmup_count": warmup_count,
            "mode": req_mode,
            "requested_payload_mode": req_mode,
            "effective_payload_mode": eff_mode,
            "toolkit": provenance.get("toolkit", "core"),
            "backend": provenance.get("backend", "engine"),
            "workload_dimensions": dims,
            "provenance": provenance,
            "timing": timing,
        },
        "_summary": {
            "trials_total": summary["trials_total"],
            "valid_trials_analyzed": summary["valid_trials_analyzed"],
            "warmup_trials_excluded": summary["warmup_trials_excluded"],
            "operations_wall_s": timing.get("operations_wall_s"),
            "session_wall_s": timing.get("session_wall_s"),
            **watchdog_summary,
        },
    }

    # Root operation aliases for backward compatibility
    for op_name, op_metrics in summary["operations"].items():
        envelope[op_name] = op_metrics

    envelope["required_operations"] = base.get("required_operations", list(summary["operations"]))
    envelope["_meta"]["sample_count"] = None
    envelope["_meta"]["generation_time_s"] = timing.get("setup_wall_s")
    envelope["_meta"]["session_wall_clock_s"] = timing.get("session_wall_s")
    if valid:
        variation = {}
        aggregated_meta = {"timing", "generation_time_s", "session_wall_clock_s", "sample_count"}
        for key in base.get("_meta", {}):
            values = [trial.get("_meta", {}).get(key) for trial in valid]
            if key not in aggregated_meta and any(value != values[0] for value in values):
                envelope["_meta"][key] = None
                variation[key] = values
        envelope["_meta"]["per_trial_variation"] = variation
        for name, workload in envelope["suites"].items():
            rows = [trial["suites"][name] for trial in valid]
            varying = {
                key: [row.get(key) for row in rows]
                for key in workload
                if any(row.get(key) != workload[key] for row in rows)
            }
            envelope["suites"][name] = {
                **workload,
                **dict.fromkeys(varying),
                "per_trial_variation": varying,
            }
        for name in ("recipes", "bisect", "analytics", "game-switch", "deploy-order"):
            for alias in (name, name.replace("-", "_")):
                if alias in envelope["_meta"]:
                    envelope["_meta"][alias] = envelope["suites"].get(name)

    return envelope


def run_repeated_benchmark(
    runner: Callable[[], dict[str, Any]],
    trials: int = 1,
    warmup: int = 0,
    failure_context: dict[str, Any] | None = None,
    checkpoint_path: str | None = None,
) -> dict[str, Any]:
    """Execute repeated trials of a benchmark runner, excluding warmup from summary.

    Each trial should execute in an isolated environment or owned process to prevent
    warmed caches, leftover models, or subscriptions from polluting subsequent runs.
    """
    if trials < 1:
        raise ValueError(f"trials must be >= 1, got {trials}")
    if warmup < 0:
        raise ValueError(f"warmup must be >= 0, got {warmup}")

    total_runs = warmup + trials
    raw_trials: list[dict[str, Any]] = []
    from dunamodmanager.core.cache.memory_cache import memory_cache

    def checkpoint(status):
        if checkpoint_path is not None:
            atomic_write_json(
                Path(checkpoint_path),
                {
                    "schema_version": SCHEMA_VERSION,
                    "status": status,
                    "trials_requested": trials,
                    "warmup_requested": warmup,
                    "trials": raw_trials,
                },
            )

    for idx in range(total_runs):
        is_warmup = idx < warmup
        trial_result: dict[str, Any]
        memory_cache.clear()
        gc.collect()
        progress("trial_start", trial=idx, attempts=total_runs, warmup=is_warmup)
        r_before = resource.getrusage(resource.RUSAGE_SELF)
        try:
            res_val = runner()
            if not isinstance(res_val, dict):
                trial_result = {
                    "status": "failed",
                    "error": f"Runner returned {type(res_val).__name__}, expected dict",
                }
            else:
                trial_result = res_val
        except (KeyboardInterrupt, SystemExit) as exc:
            raw_trials.append(
                {
                    **(failure_context or {}),
                    "status": "interrupted",
                    "error": str(exc),
                    "trial_index": idx,
                    "is_warmup": is_warmup,
                }
            )
            checkpoint("interrupted")
            progress("trial_interrupted", trial=idx)
            raise
        except Exception as exc:
            trial_result = {
                "status": "failed",
                "error": str(exc),
                "traceback": traceback.format_exc(),
            }
        finally:
            r_after = resource.getrusage(resource.RUSAGE_SELF)
            memory_cache.clear()
            gc.collect()

        major_faults = max(0, r_after.ru_majflt - r_before.ru_majflt)
        minor_faults = max(0, r_after.ru_minflt - r_before.ru_minflt)

        trial_result["ru_majflt"] = major_faults
        trial_result["ru_minflt"] = minor_faults
        trial_result["major_page_faults"] = major_faults
        trial_result["minor_page_faults"] = minor_faults
        trial_result["fault_counter_scope"] = "supervisor process only; excludes owned children"
        trial_result["cache_state"] = "unmeasured"
        trial_result["application_cache_policy"] = (
            "runner-defined isolation; supervisor application cache cleared; "
            "no kernel cache eviction"
        )

        trial_result["trial_index"] = idx
        if trial_result.get("status") == "failed" and failure_context:
            trial_result = {**deepcopy(failure_context), **trial_result}
        trial_result["is_warmup"] = is_warmup
        raw_trials.append(trial_result)
        checkpoint("finished" if idx == total_runs - 1 else "running")
        progress("trial_end", trial=idx, status=trial_result.get("status"))

    if trials == 1 and warmup == 0 and raw_trials:
        res = raw_trials[0]
        if "workload" in res and isinstance(res["workload"], dict):
            res["workload"]["trials"] = 1
            res["workload"]["warmup"] = 0
        return res

    return build_multi_trial_envelope(raw_trials, warmup_count=warmup)


def check_benchmark_compatibility(
    baseline: dict[str, Any], candidate: dict[str, Any]
) -> tuple[bool, list[str]]:
    """Verify that two benchmark results share compatible schemas, workloads, modes, and backends.

    Rejects pre-remediation baselines and metadata mismatches to ensure speedup comparisons
    are legitimate.
    """
    reasons: list[str] = []

    # 1. Schema version check
    base_schema = baseline.get("schema_version")
    cand_schema = candidate.get("schema_version")
    base_ver = baseline.get("version")
    cand_ver = candidate.get("version")

    if base_schema != SCHEMA_VERSION or base_ver != 1:
        reasons.append(
            f"Incompatible measurement schema: baseline has schema_version={base_schema!r} "
            f"(envelope version={base_ver!r}), expected current schema_version={SCHEMA_VERSION!r} "
            f"(envelope version=1). Pre-remediation baselines cannot establish a speedup after "
            f"the API boundary changed."
        )
    if cand_schema != SCHEMA_VERSION or cand_ver != 1:
        reasons.append(
            f"Incompatible measurement schema: candidate has schema_version={cand_schema!r} "
            f"(envelope version={cand_ver!r}), expected current schema_version={SCHEMA_VERSION!r} "
            f"(envelope version=1)."
        )

    # 2. Driver check
    base_driver = baseline.get("driver")
    cand_driver = candidate.get("driver")
    if base_driver != cand_driver:
        reasons.append(
            f"Driver mismatch: baseline was '{base_driver}', candidate is '{cand_driver}'."
        )

    # 3. Suite check
    base_suite = baseline.get("suite")
    cand_suite = candidate.get("suite")
    if base_suite != cand_suite:
        reasons.append(
            f"Suite mismatch: baseline suite was '{base_suite}', candidate suite is '{cand_suite}'."
        )

    # 4. Count / Workload check
    base_count = (
        baseline.get("parameters", {}).get("requested_count")
        if "parameters" in baseline
        else baseline.get("requested_count")
    )
    cand_count = (
        candidate.get("parameters", {}).get("requested_count")
        if "parameters" in candidate
        else candidate.get("requested_count")
    )
    if base_count != cand_count:
        reasons.append(
            f"Workload count mismatch: baseline count {base_count} vs candidate count {cand_count}."
        )

    # 5. Mode checks
    base_req_mode = (
        baseline.get("parameters", {}).get("requested_mode")
        if "parameters" in baseline
        else baseline.get("requested_mode")
    )
    cand_req_mode = (
        candidate.get("parameters", {}).get("requested_mode")
        if "parameters" in candidate
        else candidate.get("requested_mode")
    )
    if base_req_mode != cand_req_mode:
        reasons.append(
            f"Requested mode mismatch: baseline mode '{base_req_mode}' "
            f"vs candidate mode '{cand_req_mode}'."
        )

    base_eff_mode = (
        baseline.get("parameters", {}).get("effective_mode")
        if "parameters" in baseline
        else baseline.get("effective_mode")
    )
    cand_eff_mode = (
        candidate.get("parameters", {}).get("effective_mode")
        if "parameters" in candidate
        else candidate.get("effective_mode")
    )
    if base_eff_mode != cand_eff_mode:
        reasons.append(
            f"Effective mode mismatch: baseline mode '{base_eff_mode}' "
            f"vs candidate mode '{cand_eff_mode}'."
        )

    # 6. Dimensions check
    base_dims = baseline.get("dimensions") or baseline.get("workload", {}).get("dimensions", {})
    cand_dims = candidate.get("dimensions") or candidate.get("workload", {}).get("dimensions", {})
    if base_dims.get("mods") != cand_dims.get("mods"):
        reasons.append(
            f"Dimension mismatch (mods): baseline has {base_dims.get('mods')}, "
            f"candidate has {cand_dims.get('mods')}."
        )
    if base_dims.get("files") != cand_dims.get("files"):
        reasons.append(
            f"Dimension mismatch (files): baseline has {base_dims.get('files')}, "
            f"candidate has {cand_dims.get('files')}."
        )

    # 7. Backend & Toolkit metadata from provenance
    base_prov = baseline.get("provenance", {})
    cand_prov = candidate.get("provenance", {})
    if base_prov.get("backend") != cand_prov.get("backend"):
        reasons.append(
            f"Backend mismatch: baseline backend '{base_prov.get('backend')}' "
            f"vs candidate backend '{cand_prov.get('backend')}'."
        )
    if base_prov.get("toolkit") != cand_prov.get("toolkit"):
        reasons.append(
            f"Toolkit mismatch: baseline toolkit '{base_prov.get('toolkit')}' "
            f"vs candidate toolkit '{cand_prov.get('toolkit')}'."
        )

    # 8. Measurement instrumentation & behavioral flags check
    base_flags = base_prov.get("dev_flags", {})
    cand_flags = cand_prov.get("dev_flags", {})
    for flag in MEASUREMENT_AFFECTING_DEV_FLAGS:
        base_val = base_flags.get(flag)
        cand_val = cand_flags.get(flag)
        if base_val != cand_val:
            reasons.append(
                f"Measurement instrumentation mismatch ({flag}): baseline has "
                f"{base_val!r}, candidate has {cand_val!r}."
            )

    # 9. Status check
    if baseline.get("status") != "completed":
        reasons.append(
            f"Baseline benchmark status is '{baseline.get('status')}', expected 'completed'."
        )
    if candidate.get("status") != "completed":
        reasons.append(
            f"Candidate benchmark status is '{candidate.get('status')}', expected 'completed'."
        )

    for label, result in (("baseline", baseline), ("candidate", candidate)):
        reasons.extend(f"{label}: {reason}" for reason in result_validation_errors(result))
        provenance = result.get("provenance", {})
        for field in (
            "python_version",
            "backend",
            "toolkit",
            "toolkit_version",
            "renderer",
            "seed",
            "topology_fingerprint",
        ):
            if provenance.get(field) is None:
                reasons.append(f"{label}: compatibility-critical provenance {field} is unavailable")
        suites = result.get("suites", {})
        if not suites:
            reasons.append(f"{label}: effective suite workloads are unavailable")
        for name, workload in suites.items():
            for field in (
                "scope",
                "effective_payload_mode",
                "seed",
                "topology_fingerprint",
                "dimensions",
            ):
                if workload.get(field) is None:
                    reasons.append(f"{label}: suite {name} has unavailable {field}")
            for key, value in workload.get("dimensions", {}).items():
                if value is None:
                    reasons.append(f"{label}: suite {name} dimension {key} is unavailable")
            dimensions = workload.get("dimensions", {})
            required_dimensions = (
                ("events", "events_requested")
                if "events" in dimensions
                else (
                    "mods",
                    "files",
                    "edges",
                    "staged_files",
                    "declared_archive_bytes",
                    "declared_member_bytes",
                    "actual_staged_bytes",
                    "archive_input_files",
                    "archive_input_member_bytes",
                    "archive_file_bytes",
                    "staged_file_policy",
                )
            )
            for field in required_dimensions:
                if dimensions.get(field) is None:
                    reasons.append(f"{label}: suite {name} has unavailable dimension {field}")
        for name, operation in result.get("operations", {}).items():
            if operation.get("status") == "completed":
                if operation.get("count") is None:
                    reasons.append(
                        f"{label}: operation '{name}' has unavailable or varying work count"
                    )
                if (
                    operation.get("count_semantics")
                    == "per-trial; elapsed samples cover varying work"
                ):
                    reasons.append(
                        f"{label}: operation '{name}' has varying work across trials "
                        f"({operation.get('counts_per_trial')})"
                    )
                if not operation.get("unit"):
                    reasons.append(f"{label}: {name} has unavailable count semantics")
                # Sampling length is not workload identity, but retained samples
                # must agree with the claimed constant operation volume.
                counts = operation.get("counts_per_trial", [])
                observations = operation.get("observations", [])
                if any(count != operation.get("count") for count in counts) or any(
                    row.get("count") != operation.get("count") for row in observations
                ):
                    reasons.append(f"{label}: operation '{name}' has inconsistent per-trial work")
        if not result.get("_meta", {}).get("timing_contract"):
            reasons.append(f"{label}: timing contract is unavailable")
        if result.get("driver") == "benchmark_ui_stress":
            for key in ("scheduled_interval_ms", "delayed_threshold_ms"):
                if result.get("_meta", {}).get(key) is None:
                    reasons.append(f"{label}: observer {key} is unavailable")

    signatures = [compatibility_signature(result) for result in (baseline, candidate)]

    def differences(left, right, path=""):
        if isinstance(left, dict) and isinstance(right, dict):
            for key in sorted(left.keys() | right.keys()):
                differences(left.get(key), right.get(key), f"{path}.{key}" if path else key)
        elif left != right:
            reasons.append(f"Compatibility mismatch: {path}")

    differences(signatures[0], signatures[1])

    # Machine provenance warnings (mismatched CPU architectures or CFS quotas)
    base_prov = baseline.get("provenance", {})
    cand_prov = candidate.get("provenance", {})
    base_mach = base_prov.get("machine", {})
    cand_mach = cand_prov.get("machine", {})

    base_cpu = base_mach.get("cpu_model") or base_prov.get("cpu_model")
    cand_cpu = cand_mach.get("cpu_model") or cand_prov.get("cpu_model")
    if base_cpu and cand_cpu and base_cpu != cand_cpu:
        msg = (
            f"Mismatched CPU architecture/model: baseline ran on {base_cpu!r}, "
            f"candidate ran on {cand_cpu!r}. Hardware differences may distort timing comparisons."
        )
        warnings.warn(msg, UserWarning, stacklevel=2)
        logger.warning(msg)

    base_quota = (
        base_mach.get("cfs_quota_us")
        if "cfs_quota_us" in base_mach
        else base_prov.get("cfs_quota_us")
    )
    cand_quota = (
        cand_mach.get("cfs_quota_us")
        if "cfs_quota_us" in cand_mach
        else cand_prov.get("cfs_quota_us")
    )
    if (base_quota is not None or cand_quota is not None) and base_quota != cand_quota:
        msg = (
            f"Mismatched CFS quota: baseline has quota={base_quota!r}, "
            f"candidate has quota={cand_quota!r}. CPU throttling discrepancies may distort results."
        )
        warnings.warn(msg, UserWarning, stacklevel=2)
        logger.warning(msg)

    return len(reasons) == 0, reasons


def compatibility_signature(result: dict[str, Any]) -> dict[str, Any]:
    """Select stable workload/measurement semantics, excluding timings and runtime IDs."""
    provenance = result.get("provenance", {})

    def workload_contract(workload):
        contract = {
            key: workload.get(key)
            for key in (
                "scope",
                "decision_contract",
                "trajectory_fingerprint",
                "effective_payload_mode",
                "seed",
                "dimensions",
                "topology_fingerprint",
            )
        }
        contract["contexts"] = [
            workload_contract(context) for context in (workload.get("contexts") or [])
        ]
        return contract

    return {
        "identity": {
            key: result.get(key)
            for key in (
                "version",
                "schema_version",
                "driver",
                "suite",
                "requested_count",
                "requested_mode",
                "effective_mode",
            )
        },
        "dimensions": result.get("dimensions"),
        "provenance": {
            key: provenance.get(key)
            for key in (
                "python_version",
                "platform",
                "backend",
                "toolkit",
                "toolkit_version",
                "renderer",
                "seed",
                "topology_fingerprint",
                "dev_flags",
                "subsystem_timing",
            )
        },
        "observer": {
            key: result.get("_meta", {}).get(key)
            for key in ("fps", "scheduled_interval_ms", "delayed_threshold_ms")
        },
        "suites": {
            name: workload_contract(workload) for name, workload in result.get("suites", {}).items()
        },
        "operations": {
            name: {
                key: (
                    "constant"
                    if key == "count_semantics"
                    and operation.get(key) is None
                    and operation.get("count") is not None
                    else operation.get(key)
                )
                for key in (
                    "count",
                    "count_semantics",
                    "unit",
                    "mode",
                    "fixture_mode",
                    "phase",
                    "composite",
                    "elapsed_endpoint",
                    "status",
                    "subsystem_timing",
                    "reason",
                    "scheduled_interval_ms",
                    "delayed_threshold_ms",
                )
            }
            for name, operation in result.get("operations", {}).items()
        },
        "timing_contract": result.get("_meta", {}).get("timing_contract"),
    }


def require_benchmark_compatibility(baseline: dict[str, Any], candidate: dict[str, Any]) -> None:
    """Assert that baseline and candidate benchmarks are compatible, raising on discrepancy."""
    compatible, reasons = check_benchmark_compatibility(baseline, candidate)
    if not compatible:
        detail = "\n".join(f"  - {r}" for r in reasons)
        raise IncompatibleBenchmarkError(
            f"Benchmark comparison rejected due to incompatible metadata:\n{detail}",
            reasons=reasons,
        )


def compare_benchmark_results(
    baseline: dict[str, Any],
    candidate: dict[str, Any],
    noise_threshold_pct: float = 3.0,
) -> dict[str, Any]:
    """Compare candidate benchmark results against a baseline, computing timing deltas and speedups.

    Requires compatibility of measurement schemas, workload counts, modes, and backends.
    Applies noise thresholds and Welch's t-test hypothesis testing when replicated samples exist.
    """
    require_benchmark_compatibility(baseline, candidate)

    # Machine provenance warnings (mismatched CPU architectures or CFS quotas)
    prov_warnings: list[str] = []
    base_prov = baseline.get("provenance", {})
    cand_prov = candidate.get("provenance", {})
    base_mach = base_prov.get("machine", {})
    cand_mach = cand_prov.get("machine", {})

    base_cpu = base_mach.get("cpu_model") or base_prov.get("cpu_model")
    cand_cpu = cand_mach.get("cpu_model") or cand_prov.get("cpu_model")
    if base_cpu and cand_cpu and base_cpu != cand_cpu:
        prov_warnings.append(
            f"Mismatched CPU architecture/model: baseline ran on {base_cpu!r}, "
            f"candidate ran on {cand_cpu!r}."
        )

    base_quota = (
        base_mach.get("cfs_quota_us")
        if "cfs_quota_us" in base_mach
        else base_prov.get("cfs_quota_us")
    )
    cand_quota = (
        cand_mach.get("cfs_quota_us")
        if "cfs_quota_us" in cand_mach
        else cand_prov.get("cfs_quota_us")
    )
    if (base_quota is not None or cand_quota is not None) and base_quota != cand_quota:
        prov_warnings.append(
            f"Mismatched CFS quota: baseline has quota={base_quota!r}, "
            f"candidate has quota={cand_quota!r}."
        )

    def extract_op_time(op_data: dict[str, Any]) -> float | None:
        if not isinstance(op_data, dict):
            return None
        val = op_data.get("median_s")
        if val is None:
            val = op_data.get("elapsed_s")
        return float(val) if val is not None else None

    def extract_op_samples(op_data: dict[str, Any]) -> list[float]:
        if not isinstance(op_data, dict):
            return []
        raw = op_data.get("raw_elapsed_s")
        if raw and isinstance(raw, list):
            return [float(v) for v in raw if v is not None]
        obs = op_data.get("observations")
        if obs and isinstance(obs, list):
            extracted = [
                float(row["elapsed_s"])
                for row in obs
                if isinstance(row, dict) and row.get("elapsed_s") is not None
            ]
            if extracted:
                return extracted
        el = op_data.get("elapsed_s")
        if el is not None:
            return [float(el)]
        return []

    def extract_timing_time(timing_data: dict[str, Any], key: str) -> float | None:
        if not isinstance(timing_data, dict):
            return None
        val = timing_data.get(key)
        if isinstance(val, dict):
            val = val.get("median")
        return float(val) if val is not None else None

    def extract_timing_samples(timing_data: dict[str, Any], key: str) -> list[float]:
        if not isinstance(timing_data, dict):
            return []
        val = timing_data.get(key)
        if isinstance(val, dict):
            raw = val.get("raw")
            if raw and isinstance(raw, list):
                return [float(v) for v in raw if v is not None]
            med = val.get("median")
            if med is not None:
                return [float(med)]
        elif isinstance(val, (int, float)):
            return [float(val)]
        return []

    base_ops = baseline.get("operations", {})
    cand_ops = candidate.get("operations", {})
    all_ops = list(cand_ops.keys())
    for k in base_ops:
        if k not in all_ops:
            all_ops.append(k)

    base_trials_count = baseline.get("workload", {}).get("trials", 1)
    cand_trials_count = candidate.get("workload", {}).get("trials", 1)

    ops_comparison: dict[str, Any] = {}
    for op_name in all_ops:
        b_data = base_ops.get(op_name)
        c_data = cand_ops.get(op_name)
        b_time = extract_op_time(b_data) if b_data else None
        c_time = extract_op_time(c_data) if c_data else None

        delta_s = c_time - b_time if (b_time is not None and c_time is not None) else None
        pct_change = (
            ((c_time - b_time) / b_time) * 100.0
            if (b_time is not None and c_time is not None and b_time > 0)
            else None
        )
        speedup = (
            b_time / c_time if (b_time is not None and c_time is not None and c_time > 0) else None
        )

        b_samples = extract_op_samples(b_data) if b_data else []
        c_samples = extract_op_samples(c_data) if c_data else []
        b_n = len(b_samples)
        c_n = len(c_samples)

        classification: str
        t_stat: float | None = None
        df: float | None = None
        p_val: float | None = None

        abs_pct = abs(pct_change) if pct_change is not None else None

        if pct_change is None or b_time is None or c_time is None:
            classification = "noise_or_indistinguishable"
        elif c_n == 1 or cand_trials_count == 1:
            classification = "unreplicated_point_estimate"
        elif b_n >= 3 and c_n >= 3:
            t_stat, df, p_val = welch_t_test(b_samples, c_samples)
            if abs_pct is not None and abs_pct < noise_threshold_pct:
                classification = "noise_or_indistinguishable"
            elif p_val is not None and p_val >= 0.05:
                classification = "noise_or_indistinguishable"
            elif pct_change < 0:
                classification = "significant_speedup"
            else:
                classification = "significant_regression"
        else:
            if b_n == 1 or base_trials_count == 1:
                classification = "unreplicated_point_estimate"
            elif abs_pct is not None and abs_pct < noise_threshold_pct:
                classification = "noise_or_indistinguishable"
            else:
                classification = "unreplicated_point_estimate"

        ops_comparison[op_name] = {
            "baseline_s": b_time,
            "candidate_s": c_time,
            "delta_s": delta_s,
            "percent_change": pct_change,
            "speedup": speedup,
            "classification": classification,
            "p_value": p_val,
            "t_statistic": t_stat,
            "degrees_of_freedom": df,
            "noise_threshold_pct": noise_threshold_pct,
            "baseline_spread": b_data.get("spread_s") if isinstance(b_data, dict) else None,
            "candidate_spread": c_data.get("spread_s") if isinstance(c_data, dict) else None,
        }

    base_timing = baseline.get("timing", {})
    cand_timing = candidate.get("timing", {})
    timing_keys = (
        "operations_wall_s",
        "setup_wall_s",
        "session_wall_s",
        "settle_sampling_wall_s",
    )
    timing_comparison: dict[str, Any] = {}
    for t_key in timing_keys:
        b_val = extract_timing_time(base_timing, t_key)
        c_val = extract_timing_time(cand_timing, t_key)
        delta_s = c_val - b_val if (b_val is not None and c_val is not None) else None
        pct_change = (
            ((c_val - b_val) / b_val) * 100.0
            if (b_val is not None and c_val is not None and b_val > 0)
            else None
        )
        speedup = b_val / c_val if (b_val is not None and c_val is not None and c_val > 0) else None

        t_b_samples = extract_timing_samples(base_timing, t_key)
        t_c_samples = extract_timing_samples(cand_timing, t_key)
        t_bn = len(t_b_samples)
        t_cn = len(t_c_samples)
        t_stat, t_df, t_pval = (None, None, None)
        t_class: str
        t_abs = abs(pct_change) if pct_change is not None else None

        if pct_change is None or b_val is None or c_val is None:
            t_class = "noise_or_indistinguishable"
        elif t_cn == 1 or cand_trials_count == 1:
            t_class = "unreplicated_point_estimate"
        elif t_bn >= 3 and t_cn >= 3:
            t_stat, t_df, t_pval = welch_t_test(t_b_samples, t_c_samples)
            if t_abs is not None and t_abs < noise_threshold_pct:
                t_class = "noise_or_indistinguishable"
            elif t_pval is not None and t_pval >= 0.05:
                t_class = "noise_or_indistinguishable"
            elif pct_change < 0:
                t_class = "significant_speedup"
            else:
                t_class = "significant_regression"
        else:
            if t_bn == 1 or base_trials_count == 1:
                t_class = "unreplicated_point_estimate"
            elif t_abs is not None and t_abs < noise_threshold_pct:
                t_class = "noise_or_indistinguishable"
            else:
                t_class = "unreplicated_point_estimate"

        timing_comparison[t_key] = {
            "baseline_s": b_val,
            "candidate_s": c_val,
            "delta_s": delta_s,
            "percent_change": pct_change,
            "speedup": speedup,
            "classification": t_class,
            "p_value": t_pval,
            "t_statistic": t_stat,
            "degrees_of_freedom": t_df,
            "noise_threshold_pct": noise_threshold_pct,
        }

    base_workload = baseline.get("workload", {})
    cand_workload = candidate.get("workload", {})

    return {
        "status": "compared",
        "compatible": True,
        "noise_threshold_pct": noise_threshold_pct,
        "warnings": prov_warnings,
        "operations": ops_comparison,
        "timing": timing_comparison,
        "baseline_summary": {
            "driver": baseline.get("driver"),
            "suite": baseline.get("suite"),
            "count": baseline.get("requested_count"),
            "mode": baseline.get("requested_mode"),
            "effective_mode": baseline.get("effective_mode"),
            "schema_version": baseline.get("schema_version"),
            "trials": base_workload.get("trials", 1),
            "git_commit": baseline.get("provenance", {}).get("git_commit"),
            "backend": baseline.get("provenance", {}).get("backend"),
            "machine": base_prov.get("machine"),
        },
        "candidate_summary": {
            "driver": candidate.get("driver"),
            "suite": candidate.get("suite"),
            "count": candidate.get("requested_count"),
            "mode": candidate.get("requested_mode"),
            "effective_mode": candidate.get("effective_mode"),
            "schema_version": candidate.get("schema_version"),
            "trials": cand_workload.get("trials", 1),
            "git_commit": candidate.get("provenance", {}).get("git_commit"),
            "backend": candidate.get("provenance", {}).get("backend"),
            "machine": cand_prov.get("machine"),
        },
    }


def print_comparison_report(comparison: dict[str, Any]) -> None:
    """Render structured ASCII comparison table between baseline and candidate benchmarks."""
    ops = comparison.get("operations", {})
    if not ops:
        return

    base_sum = comparison.get("baseline_summary", {})
    cand_sum = comparison.get("candidate_summary", {})

    op_w = max(len("Operation"), max(len(k) for k in ops)) + 2
    base_w = 13
    cand_w = 13
    delta_w = 13
    pct_w = 12
    speedup_w = 10
    class_w = 28

    total_w = op_w + base_w + cand_w + delta_w + pct_w + speedup_w + class_w
    border = "=" * total_w
    divider = "-" * total_w

    b_commit = base_sum.get("git_commit")
    b_commit_str = b_commit[:8] if b_commit else "unknown"
    c_commit = cand_sum.get("git_commit")
    c_commit_str = c_commit[:8] if c_commit else "unknown"

    print("\n" + border)
    print(" Duna Mod Manager — Benchmark Workload Comparison")
    b_mode = base_sum.get("effective_mode")
    b_cnt = base_sum.get("count")
    c_mode = cand_sum.get("effective_mode")
    c_cnt = cand_sum.get("count")
    print(
        f" Baseline:  {base_sum.get('driver')}/{base_sum.get('suite')} "
        f"(count={b_cnt}, mode={b_mode}, commit={b_commit_str})"
    )
    print(
        f" Candidate: {cand_sum.get('driver')}/{cand_sum.get('suite')} "
        f"(count={c_cnt}, mode={c_mode}, commit={c_commit_str})"
    )
    print(border)
    header = (
        f"{'Operation':<{op_w}}"
        f"{'Baseline':>{base_w}}"
        f"{'Candidate':>{cand_w}}"
        f"{'Delta':>{delta_w}}"
        f"{'% Change':>{pct_w}}"
        f"{'Speedup':>{speedup_w}}"
        f"{'Classification':>{class_w}}"
    )
    print(header)
    print(divider)

    for op_name, data in ops.items():
        b_s = f"{data['baseline_s']:.4f}s" if data.get("baseline_s") is not None else "-"
        c_s = f"{data['candidate_s']:.4f}s" if data.get("candidate_s") is not None else "-"
        delta = f"{data['delta_s']:+.4f}s" if data.get("delta_s") is not None else "-"
        pct = f"{data['percent_change']:+.2f}%" if data.get("percent_change") is not None else "-"
        sp = f"{data['speedup']:.2f}x" if data.get("speedup") is not None else "-"
        classification = data.get("classification", "-")
        print(
            f"{op_name:<{op_w}}"
            f"{b_s:>{base_w}}"
            f"{c_s:>{cand_w}}"
            f"{delta:>{delta_w}}"
            f"{pct:>{pct_w}}"
            f"{sp:>{speedup_w}}"
            f"{classification:>{class_w}}"
        )

    print(divider)
    timing = comparison.get("timing", {})
    for t_name, label in (
        ("operations_wall_s", "Total Operations Wall Time"),
        ("session_wall_s", "Overall Session Wall Time"),
    ):
        if t_name in timing:
            t_data = timing[t_name]
            b_s = f"{t_data['baseline_s']:.4f}s" if t_data.get("baseline_s") is not None else "-"
            c_s = f"{t_data['candidate_s']:.4f}s" if t_data.get("candidate_s") is not None else "-"
            delta = f"{t_data['delta_s']:+.4f}s" if t_data.get("delta_s") is not None else "-"
            pct = (
                f"{t_data['percent_change']:+.2f}%"
                if t_data.get("percent_change") is not None
                else "-"
            )
            sp = f"{t_data['speedup']:.2f}x" if t_data.get("speedup") is not None else "-"
            classification = t_data.get("classification", "-")
            print(
                f"{label:<{op_w}}"
                f"{b_s:>{base_w}}"
                f"{c_s:>{cand_w}}"
                f"{delta:>{delta_w}}"
                f"{pct:>{pct_w}}"
                f"{sp:>{speedup_w}}"
                f"{classification:>{class_w}}"
            )
    warnings_list = comparison.get("warnings", [])
    if warnings_list:
        print(divider)
        for w in warnings_list:
            print(f" Warning: {w}")
    print(border + "\n")
