"""Contract and behavioral tests for benchmark modes, telemetry, and deadlines."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from docker.scenarios.benchmark_stress import (
    main as stress_main,
)
from docker.scenarios.benchmark_stress import (
    run_benchmarks as run_stress_benchmarks,
)
from docker.scenarios.benchmark_ui_stress import (
    HeartbeatWatchdog,
    run_loop_background_task,
    run_loop_task,
)
from docker.scenarios.benchmark_ui_stress import (
    main as ui_stress_main,
)
from docker.scenarios.benchmark_ui_stress import (
    run_benchmarks as run_ui_benchmarks,
)

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")

# ---------------------------------------------------------------------------
# 1. Mode Selection & CLI Command Contracts
# ---------------------------------------------------------------------------


def test_benchmark_stress_parser_defaults_to_mock() -> None:
    """Verify benchmark_stress.py defaults to mock extraction mode."""
    with patch("docker.scenarios.benchmark_stress.run_benchmarks") as mock_run:
        mock_run.return_value = {"_meta": {"mode": "mock"}}
        ret = stress_main(["--count", "4", "--suite", "core"])
        assert ret == 0
        mock_run.assert_called_once_with(count=4, suite="core", extract_mode="mock")


def test_benchmark_stress_parser_accepts_flag_mock() -> None:
    """Verify documented --mock argument is accepted and passes extract_mode='mock'."""
    with patch("docker.scenarios.benchmark_stress.run_benchmarks") as mock_run:
        mock_run.return_value = {"_meta": {"mode": "mock"}}
        ret = stress_main(["--count", "6", "--suite", "core", "--mock"])
        assert ret == 0
        mock_run.assert_called_once_with(count=6, suite="core", extract_mode="mock")


def test_benchmark_stress_parser_accepts_flag_real() -> None:
    """Verify --real flag is accepted and passes extract_mode='real'."""
    with patch("docker.scenarios.benchmark_stress.run_benchmarks") as mock_run:
        mock_run.return_value = {"_meta": {"mode": "real"}}
        ret = stress_main(["--count", "8", "--suite", "core", "--real"])
        assert ret == 0
        mock_run.assert_called_once_with(count=8, suite="core", extract_mode="real")


def test_benchmark_stress_parser_accepts_extract_mode_param() -> None:
    """Verify explicit --extract-mode {mock,real} parameter is honored."""
    with patch("docker.scenarios.benchmark_stress.run_benchmarks") as mock_run:
        mock_run.return_value = {"_meta": {"mode": "real"}}
        ret = stress_main(["--count", "5", "--suite", "core", "--extract-mode", "real"])
        assert ret == 0
        mock_run.assert_called_once_with(count=5, suite="core", extract_mode="real")


def test_benchmark_stress_parser_rejects_conflicting_modes() -> None:
    """Verify mutually exclusive or contradictory flags are rejected with code 2."""
    with pytest.raises(SystemExit) as exc_info:
        stress_main(["--mock", "--real"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info2:
        stress_main(["--mock", "--extract-mode", "real"])
    assert exc_info2.value.code == 2

    with pytest.raises(SystemExit) as exc_info3:
        stress_main(["--real", "--extract-mode", "mock"])
    assert exc_info3.value.code == 2


def test_benchmark_ui_stress_parser_contracts() -> None:
    """Verify benchmark_ui_stress.py honors the same coherent extraction mode contract."""
    with patch("docker.scenarios.benchmark_ui_stress.run_benchmarks") as mock_run:
        mock_run.return_value = {"_meta": {"mode": "mock"}}
        ret = ui_stress_main(["--count", "3", "--fps", "30", "--mock"])
        assert ret == 0
        mock_run.assert_called_once_with(count=3, fps=30, suite="all", extract_mode="mock")

    with patch("docker.scenarios.benchmark_ui_stress.run_benchmarks") as mock_run2:
        mock_run2.return_value = {"_meta": {"mode": "real"}}
        ret2 = ui_stress_main(["--count", "3", "--fps", "60", "--real"])
        assert ret2 == 0
        mock_run2.assert_called_once_with(count=3, fps=60, suite="all", extract_mode="real")

    with pytest.raises(SystemExit) as exc_info:
        ui_stress_main(["--mock", "--real"])
    assert exc_info.value.code == 2

    with patch("docker.scenarios.benchmark_ui_stress.run_benchmarks") as mock_run3:
        mock_run3.return_value = {
            "version": 1,
            "schema_version": "2026-11-08",
            "driver": "benchmark_ui_stress",
            "suite": "scroll",
            "status": "completed",
            "parameters": {
                "requested_count": 3,
                "requested_mode": "mock",
                "effective_mode": "mock",
            },
            "dimensions": {"mods": 3},
            "provenance": {},
            "timing": {},
            "operations": {},
        }
        import tempfile

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            out_path = Path(tf.name)
        try:
            ret3 = ui_stress_main(["--count", "3", "--suite", "scroll", "-o", str(out_path)])
            assert ret3 == 0
            assert out_path.is_file()
            parsed = json.loads(out_path.read_text(encoding="utf-8"))
            assert parsed["driver"] == "benchmark_ui_stress"
            assert parsed["suite"] == "scroll"
        finally:
            out_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# 2. Workload Execution & Physical I/O Measurement Distinction
# ---------------------------------------------------------------------------


def test_benchmark_stress_mock_workload_distinguishes_logical_from_physical_bytes() -> None:
    """Verify empty ZIP payload mode remains distinct from declared catalog size."""
    metrics = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")

    meta = metrics["_meta"]
    assert meta["mode"] == "mock"
    assert meta["toolkit"] == "core"
    assert meta["backend"] == "engine"
    assert meta["workload_count"] == 2
    assert meta["sample_count"] is None

    # ZIP members are empty except the tiny archive fixture marker.
    assert meta["actual_bytes"] < 500
    assert meta["actual_bytes"] > 0

    # Logical payload bytes declared by synthetic catalog are much larger (~40 MB)
    assert meta["logical_bytes"] > 1_000_000
    assert meta["actual_bytes"] != meta["logical_bytes"]

    # Workload dimensions dictionary
    dims = meta["workload_dimensions"]
    assert dims["mods"] == 2
    assert dims["files"] == meta["files"]
    assert dims["edges"] == meta["edges"]
    assert dims["actual_bytes"] == meta["actual_bytes"]
    assert dims["logical_bytes"] == meta["logical_bytes"]

    # Batch Staging metric in mock mode does NOT claim real decompression throughput
    staging_metric = metrics["Batch Staging"]
    assert staging_metric["mode"] == "mock"
    assert staging_metric["extraction_throughput_mb_s"] is None
    assert staging_metric["actual_bytes"] == meta["actual_bytes"]


def test_benchmark_stress_real_workload_exercises_physical_archive_io() -> None:
    """Verify real mode stages physical archives through the batch lifecycle."""
    metrics_mock = run_stress_benchmarks(count=2, suite="core", extract_mode="mock")
    metrics_real = run_stress_benchmarks(count=2, suite="core", extract_mode="real")

    meta_real = metrics_real["_meta"]
    assert meta_real["mode"] == "real"
    assert meta_real["toolkit"] == "core"
    assert meta_real["backend"] == "engine"
    assert meta_real["workload_count"] == 2
    assert meta_real["sample_count"] is None

    # In real mode, actual physical bytes reflect full extracted files (~7 KB uncompressed)
    assert meta_real["actual_bytes"] > metrics_mock["_meta"]["actual_bytes"]
    assert meta_real["actual_bytes"] >= 5000

    # The batch wall time includes orchestration/DB work, not isolated decompression.
    staging_metric = metrics_real["Batch Staging"]
    assert staging_metric["mode"] == "real"
    assert staging_metric["actual_bytes"] == meta_real["actual_bytes"]
    assert staging_metric["extraction_throughput_mb_s"] is None
    assert staging_metric["throughput"] > 0.0


# ---------------------------------------------------------------------------
# 3. HeartbeatWatchdog Telemetry Semantics & Rendered-Frame Separation
# ---------------------------------------------------------------------------


def test_heartbeat_watchdog_nominal_telemetry() -> None:
    """Verify HeartbeatWatchdog emits scheduling latency and labels rendered_frames as None."""
    watchdog = HeartbeatWatchdog(fps=60)
    # Simulate nominal 16.6ms ticks
    nominal_latencies = [16.6, 16.7, 16.5, 16.6, 16.8]
    hitches = [0.0, 0.03, 0.0, 0.0, 0.13]

    stats = watchdog._compute_metrics(nominal_latencies, hitches)
    assert stats["total_ticks"] == 5
    assert stats["sample_count"] == 5
    assert stats["delayed_ticks"] == 0
    assert stats["delayed_pct"] == 0.0
    assert stats["scheduling_delays_33ms"] == 0
    assert stats["hitches_50ms"] == 0
    assert stats["freezes_100ms"] == 0

    # Explicit requirement: watchdog does not observe browser presentation / GPU frames
    assert stats["rendered_frames"] is None

    # Backward compatibility aliases
    assert stats["dropped_frames"] == 0
    assert stats["dropped_pct"] == 0.0


def test_heartbeat_watchdog_synthetic_jitter() -> None:
    """Verify synthetic scheduling delays are counted as delayed ticks, not display FPS."""
    watchdog = HeartbeatWatchdog(fps=60)
    # Target interval is ~16.67ms.
    # Delays: 16.6ms (normal), 42.0ms (late tick > 33.3ms), 16.5ms (normal), 110ms (freeze > 100ms)
    jitter_latencies = [16.6, 42.0, 16.5, 110.0]
    hitches = [0.0, 25.33, 0.0, 93.33]

    stats = watchdog._compute_metrics(jitter_latencies, hitches)
    assert stats["total_ticks"] == 4
    assert stats["sample_count"] == 4
    assert stats["delayed_ticks"] == 2
    assert stats["delayed_pct"] == 50.0
    assert stats["scheduling_delays_33ms"] == 2
    assert stats["hitches_50ms"] == 1  # 110.0ms > 50ms
    assert stats["freezes_100ms"] == 1  # 110.0ms > 100ms
    assert stats["max_latency_ms"] == 110.0
    assert stats["max_hitch_ms"] == max(hitches)

    # Rendered frames remains None
    assert stats["rendered_frames"] is None

    # Backward compatibility aliases
    assert stats["dropped_frames"] == 2
    assert stats["dropped_pct"] == 50.0


# ---------------------------------------------------------------------------
# 4. Bounded Deadline on Loop & Background Task Helpers
# ---------------------------------------------------------------------------


def test_run_loop_task_bounded_deadline_timeout() -> None:
    """Verify run_loop_task raises TimeoutError when task blocks beyond bounded deadline."""
    clock = [0.0]
    with patch("time.perf_counter", side_effect=lambda: clock[0]):
        with pytest.raises(TimeoutError) as exc_info:
            run_loop_task(lambda: clock.__setitem__(0, 100.0), settle_ms=10, timeout_s=30.0)

    assert "bounded deadline" in str(exc_info.value)


def test_run_loop_background_task_requires_worker_ownership() -> None:
    """Reject work before launch when its thread cannot be contained on timeout."""
    launched = []
    with pytest.raises(RuntimeError, match="process ownership"):
        run_loop_background_task(lambda: launched.append(True), timeout_s=0.01)
    assert not launched


# ---------------------------------------------------------------------------
# 5. UI Benchmark Telemetry & Dimensions
# ---------------------------------------------------------------------------


@pytest.mark.gui
def test_benchmark_ui_stress_emits_telemetry_and_dimensions() -> None:
    """Verify UI benchmark execution emits toolkit, backend, sample count, and dimensions."""
    metrics = run_ui_benchmarks(count=2, fps=60, suite="core", extract_mode="mock")

    meta = metrics["_meta"]
    assert meta["mode"] == "mock"
    assert meta["toolkit"] == "GTK 4 / Libadwaita"
    assert "backend" in meta
    assert meta["sample_count"] > 0
    assert meta["actual_bytes"] < 500
    assert meta["logical_bytes"] > 1_000_000

    dims = meta["workload_dimensions"]
    assert dims["mods"] == 2
    assert dims["actual_bytes"] == meta["actual_bytes"]
    assert dims["logical_bytes"] == meta["logical_bytes"]

    summary = metrics["_summary"]
    assert summary["mode"] == "mock"
    assert summary["delayed_ticks"] >= 0
    assert summary["delayed_pct"] >= 0.0
    assert summary["rendered_frames"] is None
