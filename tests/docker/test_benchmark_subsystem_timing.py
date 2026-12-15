"""Real service attribution survives workers, repeated trials and validity guards."""

from copy import deepcopy
from pathlib import Path

import pytest

from docker.scenarios import benchmark_stress
from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_trials import (
    IncompatibleBenchmarkError,
    compare_benchmark_results,
    result_validation_errors,
)
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.utils.timing import SubsystemMeasurement

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def test_real_batch_workers_attribute_files_and_queries_without_changing_outcomes():
    with benchmark_environment("test_game") as env:
        env.prepare(count=4, extract_mode="real")
        with SubsystemMeasurement() as staging:
            result = env.stage()
        assert len(result.successful) == 4 and not result.failed
        assert all(path.is_dir() for path in env.staged_dirs.values())
        assert staging.as_metrics()["fs_accumulated_s"] > 0
        assert staging.as_metrics()["db_accumulated_s"] > 0

        with SubsystemMeasurement() as enabling:
            result = env.enable()
        assert len(result.successful) == 4 and not result.failed
        assert all(
            env.db.get_local_file_status(env.game_id, name) == ModStatus.ENABLED
            for _, _, name in env.items
        )
        root = env.plugin.deployment_root
        assert isinstance(root, Path)
        links = [p for p in root.rglob("*") if p.is_symlink()]
        assert links and all(p.is_file() for p in links)
        assert enabling.as_metrics()["fs_accumulated_s"] > 0
        assert enabling.as_metrics()["db_accumulated_s"] > 0


def test_repeated_real_work_keeps_per_trial_subsystem_samples():
    result = benchmark_stress.run_benchmarks(count=4, suite="core", trials=2, warmup=1)
    assert result["status"] == "completed" and not result_validation_errors(result)
    assert result["summary"]["valid_trials_analyzed"] == 2
    assert [trial["included_in_summary"] for trial in result["trials"]] == [False, True, True]
    operation = result["operations"]["Batch Staging"]
    assert operation["count"] == 4
    for subsystem in ("fs", "db"):
        values = operation[f"raw_{subsystem}_accumulated_s"]
        assert len(values) == 2 and all(value > 0 for value in values)
        assert operation[f"{subsystem}_accumulated_s"] == pytest.approx(sum(values) / 2)
        assert operation[f"{subsystem}_s"] == operation[f"{subsystem}_accumulated_s"]
    single = result["trials"][-1]
    assert compare_benchmark_results(result, single)["compatible"]
    changed = deepcopy(single)
    changed["operations"]["Batch Staging"]["subsystem_timing"] = "different-instrumentation"
    with pytest.raises(IncompatibleBenchmarkError, match="subsystem_timing"):
        compare_benchmark_results(result, changed)


def test_recipe_persistence_and_extraction_report_real_subsystem_work():
    small = benchmark_stress.run_benchmarks(count=4, suite="recipes", extract_mode="real")
    assert small["status"] == "completed" and small["dimensions"]["actual_staged_bytes"] > 0
    assert small["operations"]["Recipe Transformation"]["fs_accumulated_s"] is None
    result = benchmark_stress.run_benchmarks(count=16, suite="recipes", extract_mode="real")
    assert result["status"] == "completed" and not result_validation_errors(result)
    assert result["dimensions"]["actual_staged_bytes"] > 0
    for name in ("Recipe Archive Extract", "Recipe Transformation", "Recipe Symlink Deploy"):
        assert result["operations"][name]["fs_accumulated_s"] is not None, (
            name,
            result["operations"][name],
        )
        assert result["operations"][name]["fs_accumulated_s"] > 0
    for name in ("Recipe DB Auto-Commit", "Recipe DB Batch Commit", "Recipe Multi-File Resolution"):
        operation = result["operations"][name]
        assert operation["count"] > 0 and operation["db_accumulated_s"] > 0


@pytest.mark.parametrize("fault", ["missing", "failed", "invalid-time"])
def test_subsystem_samples_do_not_make_invalid_domain_work_comparable(fault):
    baseline = benchmark_stress.run_benchmarks(count=2, suite="core")
    candidate = deepcopy(baseline)
    if fault == "missing":
        candidate["operations"].pop("Batch Staging")
    elif fault == "failed":
        candidate["operations"]["Batch Staging"]["status"] = "failed"
    else:
        candidate["operations"]["Batch Staging"]["fs_accumulated_s"] = float("nan")
    with pytest.raises(IncompatibleBenchmarkError):
        compare_benchmark_results(baseline, candidate)
