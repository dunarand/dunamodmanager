"""Terminal reports retain measurements and explanations within the available width."""

from copy import deepcopy

import pytest

from docker.scenarios import benchmark_stress, benchmark_ui_stress


@pytest.mark.parametrize("driver", [benchmark_stress, benchmark_ui_stress])
@pytest.mark.parametrize("width", [40, 80, 120])
@pytest.mark.parametrize("repeated", [False, True])
def test_reports_fit_terminal_and_preserve_observations(
    monkeypatch, capsys, driver, width, repeated
):
    monkeypatch.setenv("COLUMNS", str(width))
    measured = {
        "count": 100,
        "unit": "mods (1426 links)",
        "fs_s": 1.2345,
        "db_s": 0.1234,
        "elapsed_s": 2.3456,
        "throughput": 42.6,
        "avg_latency_ms": 17.8,
        "p99_latency_ms": 31.2,
        "max_hitch_ms": 14.2,
        "delayed_ticks": 1,
        "delayed_pct": 0.6,
    }
    if repeated:
        measured["spread_s"] = 0.4567
    metrics = {
        "status": "completed",
        "operations": {
            "Batch Deployment": measured,
            "Analytics Charts Redraw": {
                "count": 7,
                "unit": "charts",
                "status": "inapplicable",
                "reason": "On-screen chart presentation completion is not observed",
            },
            "Variable Work": {"counts_per_trial": [2, 3], "unit": "mods"},
        },
        "_summary": {"operations_wall_s": 2.3456},
        "suites": {"core": {"scope": "batch_lifecycle", "dimensions": {"files": 1426}}},
    }
    original = deepcopy(metrics)
    driver.print_report(metrics, count=100)
    output = capsys.readouterr().out
    assert max(map(len, output.splitlines())) <= width
    flattened = " ".join(output.split())
    assert "1426 links" in flattened
    assert "inapplicable: On-screen chart presentation completion is not observed" in flattened
    assert "[2, 3] per trial" in flattened
    assert "1.2345s" in flattened and "0.1234s" in flattened and "2.3456s" in flattened
    if driver is benchmark_stress:
        assert "42.6 ops/s" in flattened
        if repeated:
            assert "0.4567s" in flattened
    else:
        assert "31.2 ms" in flattened and "1 (0.6%)" in flattened
    assert metrics == original


def test_table_aligns_separators_when_values_and_labels_wrap(monkeypatch, capsys):
    from docker.scenarios.scenario_lib.benchmark_text import TextReport

    monkeypatch.setenv("COLUMNS", "80")
    report = TextReport()
    report.table(
        ["Summary", "Total (s)", "Delayed Ticks"],
        [
            ["Operations (Wall)", "123456.7890s", "100000 (99.9%)"],
            ["A very long operation label that needs a continuation", "unavailable", "—"],
        ],
    )
    lines = capsys.readouterr().out.splitlines()
    rows = [line for line in lines if " | " in line]
    separators = [[i for i, char in enumerate(line) if char == "|"] for line in rows]
    assert len(rows) > 3
    assert all(positions == separators[0] for positions in separators)
    assert all(len(line) == len(lines[0]) for line in lines)
    assert "123456.7890s" in " ".join(lines)


def test_benchmark_stress_synthetic_scaling_disclosure(capsys):
    """Verify print_report emits disclosure when actual bytes < 10% of declared."""
    metrics_synthetic = {
        "status": "completed",
        "operations": {
            "Batch Staging": {
                "count": 100,
                "elapsed_s": 0.5,
                "throughput": 200.0,
            }
        },
        "_meta": {
            "declared_archive_bytes": 100_000_000,
            "actual_staged_bytes": 50_000,
        },
    }
    benchmark_stress.print_report(metrics_synthetic, count=100)
    out_synthetic = capsys.readouterr().out
    flattened_synthetic = " ".join(out_synthetic.split())
    msg = "synthetic markers rather than extracted multi-gigabyte upstream payloads"
    assert msg in flattened_synthetic

    metrics_real = {
        "status": "completed",
        "operations": {
            "Batch Staging": {
                "count": 100,
                "elapsed_s": 0.5,
                "throughput": 200.0,
            }
        },
        "_meta": {
            "declared_archive_bytes": 100_000_000,
            "actual_staged_bytes": 15_000_000,
        },
    }
    benchmark_stress.print_report(metrics_real, count=100)
    out_real = capsys.readouterr().out
    assert msg not in out_real
