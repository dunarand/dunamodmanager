"""Result accounting checked against live fixtures and invalid observations."""

from contextlib import contextmanager
from copy import deepcopy

import pytest

from docker.scenarios import benchmark_stress, benchmark_ui_stress
from docker.scenarios.scenario_lib import benchmark_trials
from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_results import (
    compute_workload_dimensions,
    operation_throughput,
)
from docker.scenarios.scenario_lib.suites import recipes_engine

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


@pytest.mark.parametrize("mode", ["mock", "real"])
def test_recipe_dimensions_match_live_transformed_staging(monkeypatch, mode):
    observed = {}

    @contextmanager
    def inspected_environment(game_id):
        with benchmark_environment(game_id) as env:
            yield env
            payloads = [
                p
                for directory in env.staged_dirs.values()
                for p in directory.rglob("*")
                if p.is_file() and not p.name.startswith(".dmm")
            ]
            observed.update(files=len(payloads), bytes=sum(p.stat().st_size for p in payloads))

    monkeypatch.setattr(recipes_engine, "benchmark_environment", inspected_environment)
    result = benchmark_stress._run_single_benchmark(count=2, suite="recipes", extract_mode=mode)
    assert observed["files"] > 0 and observed["bytes"] > 0
    assert result["dimensions"]["staged_files"] == observed["files"]
    assert result["dimensions"]["actual_staged_bytes"] == observed["bytes"]
    dimensions = result["dimensions"]
    assert result["operations"]["Recipe Multi-File Setup"]["phase"] == "setup"
    assert result["timing"]["operations_wall_s"] == sum(
        row["elapsed_s"]
        for row in result["operations"].values()
        if row["phase"] == "operation" and not row.get("composite")
    )
    assert (
        dimensions["archive_input_files"]
        == dimensions["declared_layout_files"] + dimensions["archive_marker_files"]
    )
    assert (
        dimensions["staged_files"]
        == dimensions["transformed_payload_files"] + dimensions["staged_marker_files"]
    )
    assert (
        dimensions["actual_staged_bytes"]
        == dimensions["transformed_payload_bytes"] + dimensions["staged_marker_bytes"]
    )


def test_unmeasured_dimensions_are_not_literal_zero():
    dimensions = compute_workload_dimensions()
    for key in ("mods", "files", "declared_archive_bytes", "actual_staged_bytes", "staged_files"):
        assert dimensions[key] is None
    assert operation_throughput(1, 0.00000001) == 100000000
    assert operation_throughput(1, None) is None
    assert operation_throughput(1, 0) is None


def test_all_failed_ui_trials_keep_requested_identity(monkeypatch):
    from docker.scenarios.scenario_lib import benchmark_process

    def fail(*args, **kwargs):
        raise PermissionError("fixture denied")

    monkeypatch.setattr(benchmark_process, "run_isolated", fail)
    result = benchmark_ui_stress.run_benchmarks(
        count=5, suite="game-switch", extract_mode="real", trials=2
    )
    assert result["driver"] == "benchmark_ui_stress"
    assert result["suite"] == "game-switch"
    assert result["parameters"]["requested_count"] == 5
    assert result["parameters"]["requested_mode"] == "real"
    assert result["effective_mode"] is None
    assert result["_meta"]["workload_count"] is None
    assert len(result["trials"]) == 2 and result["status"] == "failed"


@pytest.fixture(scope="module")
def _engine_result_template(tmp_path_factory):
    scratch_home = tmp_path_factory.mktemp("engine_result_home")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("HOME", str(scratch_home))
        mp.setenv("DMM_DEV_ALLOW_HOST", "1")
        return benchmark_stress.run_benchmarks(count=2, suite="core")


@pytest.fixture
def engine_result(_engine_result_template):
    return deepcopy(_engine_result_template)


@pytest.mark.parametrize(
    "change", ["bytes", "edges", "fingerprint", "renderer", "cadence", "failed", "insufficient"]
)
def test_comparison_rejects_contract_drift(engine_result, change):
    candidate = deepcopy(engine_result)
    if change in {"bytes", "edges"}:
        key = "actual_staged_bytes" if change == "bytes" else "edges"
        candidate["dimensions"][key] += 1
    elif change in {"fingerprint", "renderer"}:
        key = "topology_fingerprint" if change == "fingerprint" else "renderer"
        candidate["provenance"][key] = "changed"
    elif change == "cadence":
        candidate["_meta"]["scheduled_interval_ms"] = 34
    elif change == "failed":
        candidate["operations"]["Batch Staging"]["status"] = "failed"
    else:
        candidate["operations"]["Batch Staging"].update(
            observation_status="insufficient", sample_count=0
        )
    compatible, reasons = benchmark_trials.check_benchmark_compatibility(engine_result, candidate)
    assert not compatible and reasons


def test_failed_required_row_invalidates_completed_trial(engine_result):
    engine_result["operations"]["Batch Staging"]["status"] = "failed"
    summary = benchmark_trials.summarize_trials([engine_result])
    assert summary["valid_trials_analyzed"] == 0
    assert summary["status"] == "failed"


def test_actual_inapplicable_chart_survives_summary():
    result = benchmark_ui_stress.run_benchmarks(count=2, suite="analytics")
    summary = benchmark_trials.summarize_trials([result])
    name = "Analytics Cairo Charts Redraw"
    assert result["operations"][name]["status"] == "inapplicable"
    assert summary["operations"][name]["status"] == "inapplicable"
    assert summary["operations"][name]["elapsed_s"] is None


def test_actual_ui_cadence_pair_rejected():
    slow = benchmark_ui_stress.run_benchmarks(count=6, suite="sort", fps=30)
    fast = benchmark_ui_stress.run_benchmarks(count=6, suite="sort", fps=120)
    assert not benchmark_trials.check_benchmark_compatibility(slow, fast)[0]
    missing_observation = deepcopy(slow)
    operation = next(
        row for row in missing_observation["operations"].values() if row["status"] == "completed"
    )
    operation.pop("observation_status")
    operation.pop("sample_count")
    summary = benchmark_trials.summarize_trials([missing_observation])
    assert summary["valid_trials_analyzed"] == 0
    assert summary["status"] == "failed"


def test_actual_compatible_pair_compares(engine_result):
    other = benchmark_stress.run_benchmarks(count=2, suite="core")
    assert benchmark_trials.compare_benchmark_results(engine_result, other)["compatible"]


@pytest.mark.parametrize("fault", ["failed", "insufficient", "absent"])
def test_partial_trials_preserve_failure_and_exclude_invalid_work(engine_result, fault):
    invalid = deepcopy(engine_result)
    if fault == "absent":
        invalid["operations"].pop("Batch Staging")
    elif fault == "insufficient":
        invalid["operations"]["Batch Staging"].update(observation_status="observed", sample_count=0)
    else:
        invalid["operations"]["Batch Staging"]["status"] = "failed"
    summary = benchmark_trials.build_multi_trial_envelope([engine_result, invalid])
    assert summary["status"] == "partial-failure"
    assert summary["summary"]["valid_trials_analyzed"] == 1
    assert summary["operations"]["Batch Staging"]["valid_samples"] == 1
    assert summary["trials"][1]["validation_errors"]
    assert not summary["trials"][1]["included_in_summary"]
    assert summary["trials"][1]["operations"] == invalid["operations"]


def test_failed_warmup_is_retained_and_reported(engine_result, capsys):
    failed = {"status": "failed", "error": "fixture denied"}
    result = benchmark_trials.build_multi_trial_envelope([failed, engine_result], warmup_count=1)
    assert result["status"] == "partial-failure"
    assert result["summary"]["failed_warmup_trials_count"] == 1
    assert result["summary"]["warmup_trials_excluded"] == 1
    assert result["summary"]["valid_trials_analyzed"] == 1
    assert result["trials"][0]["error"] == "fixture denied"
    benchmark_stress.print_report(result, 2)
    assert "partial-failure" in capsys.readouterr().out


def test_all_failed_text_report_does_not_claim_completion(capsys):
    result = benchmark_trials.build_multi_trial_envelope([{"status": "failed", "error": "denied"}])
    benchmark_stress.print_report(result, 2)
    benchmark_ui_stress.print_report(result, 2)
    report = capsys.readouterr().out
    assert "Status: failed" in report
    assert "Completed" not in report
    assert result["operations"] == {}


@pytest.mark.parametrize("driver", [benchmark_stress, benchmark_ui_stress])
def test_cli_returns_failure_and_preserves_failed_attempts(monkeypatch, capsys, driver):
    result = benchmark_trials.build_multi_trial_envelope([{"status": "failed", "error": "denied"}])
    monkeypatch.setattr(driver, "run_benchmarks", lambda **kwargs: result)
    assert driver.main(["--suite", "core", "--count", "2", "--trials", "2", "--json"]) == 1
    assert '"error": "denied"' in capsys.readouterr().out


def test_skipped_phase_preserves_reason_without_completed_samples(engine_result):
    engine_result["operations"]["Optional Phase"] = {
        "status": "skipped",
        "reason": "Fixture has no optional content",
        "elapsed_s": None,
        "count": 0,
        "unit": "items",
    }
    result = benchmark_trials.build_multi_trial_envelope([engine_result, engine_result])
    phase = result["operations"]["Optional Phase"]
    assert phase["status"] == "skipped"
    assert phase["reason"] == "Fixture has no optional content"
    assert phase["valid_samples"] == 0 and phase["elapsed_s"] is None


def test_variable_operation_counts_are_not_paired_with_first_trial(engine_result, capsys):
    engine_result["_meta"]["steps"] = 2
    other = deepcopy(engine_result)
    other["_meta"]["steps"] = 3
    name = "Batch Staging"
    other["operations"][name].update(
        count=3, elapsed_s=0.0000000123456789, throughput=3 / 0.0000000123456789
    )
    result = benchmark_trials.build_multi_trial_envelope([engine_result, other])
    operation = result["operations"][name]
    assert operation["count"] is None
    assert operation["counts_per_trial"] == [2, 3]
    assert operation["raw_elapsed_s"][-1] == 0.0000000123456789
    assert operation["observations"][1] == other["operations"][name]
    assert result["_meta"]["steps"] is None
    assert result["_meta"]["per_trial_variation"]["steps"] == [2, 3]
    benchmark_stress.print_report(result, 2)
    assert "[2, 3] per trial" in capsys.readouterr().out


@pytest.mark.parametrize("field", ["seed", "topology_fingerprint", "renderer", "toolkit_version"])
def test_compatibility_critical_unknown_does_not_match_itself(engine_result, field):
    engine_result["provenance"][field] = None
    compatible, reasons = benchmark_trials.check_benchmark_compatibility(
        engine_result, engine_result
    )
    assert not compatible
    assert any(field in reason for reason in reasons)


@pytest.mark.parametrize("change", ["bytes", "mode", "unit"])
def test_changed_workload_is_not_aggregated(engine_result, change):
    other = deepcopy(engine_result)
    if change == "bytes":
        other["dimensions"]["actual_staged_bytes"] += 1
    elif change == "mode":
        other["requested_mode"] = "real"
    else:
        other["operations"]["Batch Staging"]["unit"] = "files"
    result = benchmark_trials.build_multi_trial_envelope([engine_result, other])
    assert result["summary"]["valid_trials_analyzed"] == 1
    assert result["status"] == "partial-failure"


@pytest.mark.parametrize("count,mode", [(2, "mock"), (16, "real")])
def test_all_engine_preserves_standalone_effective_workloads(count, mode):
    if count == 2:
        with pytest.raises(RuntimeError, match="no orderable"):
            benchmark_stress.run_benchmarks(count=count, suite="all", extract_mode=mode)
        return
    combined = benchmark_stress.run_benchmarks(count=count, suite="all", extract_mode=mode)
    for suite in ("recipes", "bisect", "analytics", "game-switch"):
        standalone = benchmark_stress.run_benchmarks(count=count, suite=suite, extract_mode=mode)
        assert standalone["suites"][suite]["dimensions"] == combined["suites"][suite]["dimensions"]
        assert (
            standalone["suites"][suite]["topology_fingerprint"]
            == combined["suites"][suite]["topology_fingerprint"]
        )
    assert combined["suites"]["analytics"]["effective_payload_mode"] == mode
    assert combined["suites"]["bisect"]["effective_payload_mode"] == mode


def test_odd_engine_switch_discloses_actual_volume():
    result = benchmark_stress.run_benchmarks(count=5, suite="game-switch", extract_mode="real")
    assert result["parameters"]["requested_count"] == 5
    assert result["dimensions"]["mods"] == 4
    assert result["suites"]["game-switch"]["effective_payload_mode"] == "real"
    assert result["operations"]["Game Switch Roundtrip"]["count"] == 4


@pytest.mark.parametrize("count,mode", [(2, "real"), (9, "mock")])
def test_ui_all_discloses_expanded_application_and_feed_fixtures(count, mode):
    result = benchmark_ui_stress.run_benchmarks(count=count, suite="all", extract_mode=mode)
    suites = result["suites"]
    assert suites["core"]["dimensions"]["mods"] == count
    switch_counts = [context["dimensions"]["mods"] for context in suites["game-switch"]["contexts"]]
    assert switch_counts == [max(count // 2, 3), max(count // 2, 3) + 1]
    assert result["operations"]["Game Switch UI (A->B)"]["count"] == switch_counts[1]
    search_counts = [
        context["dimensions"]["mods"] for context in suites["application-search"]["contexts"]
    ]
    assert search_counts == [max(3, count), max(3, count) + 1]
    assert suites["activity-feed"]["dimensions"]["events"] == max(count, 50)
    assert result["timing"]["session_wall_s"] >= result["timing"]["child_session_wall_s"]
    assert result["timing"]["child_cleanup_wall_s"] > 0


def test_public_engine_session_includes_cleanup(monkeypatch):
    cleaned = []

    @contextmanager
    def environment():
        with benchmark_environment() as env:
            yield env
        cleaned.append(True)

    monkeypatch.setattr(benchmark_stress, "benchmark_environment", environment)
    result = benchmark_stress._run_single_benchmark(count=2, suite="core")
    assert cleaned == [True]
    assert result["timing"]["cleanup_wall_s"] > 0
    assert result["timing"]["session_wall_s"] >= result["timing"]["cleanup_wall_s"]
    assert result["timing"]["operations_wall_s"] == sum(
        row["elapsed_s"]
        for row in result["operations"].values()
        if row.get("phase") == "operation" and not row.get("composite")
    )
