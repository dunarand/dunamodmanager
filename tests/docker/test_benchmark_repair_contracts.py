"""Bounded regressions for workload identity, accounting and interrupted evidence."""

import errno
import json

import pytest

from docker.scenarios.scenario_lib.benchmark_phases import capture_phases, record_interval
from docker.scenarios.scenario_lib.benchmark_trials import (
    result_validation_errors,
    run_repeated_benchmark,
)
from docker.scenarios.scenario_lib.suites.bisect_engine import run_bisect_benchmark

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def test_bisection_repeats_the_same_natural_decision_path():
    first = run_bisect_benchmark(count=16, game_id="test_game")
    second = run_bisect_benchmark(count=16, game_id="test_game")
    assert first["_meta"]["trajectory_fingerprint"] == second["_meta"]["trajectory_fingerprint"]
    assert first["_meta"]["culprit_id"] == second["_meta"]["culprit_id"]
    assert first["Culprit Isolation"]["elapsed_s"] == pytest.approx(
        first["Bisection Scope Init"]["elapsed_s"] + first["Bisection Step Traversal"]["elapsed_s"]
    )
    assert first["Transitive Closure Calc"]["phase"] == "diagnostic"
    traversal = first["Bisection Step Traversal"]
    assert len(traversal["trajectory"]) == traversal["count"]
    assert traversal["elapsed_s"] == pytest.approx(
        sum(row["elapsed_s"] for row in traversal["trajectory"])
    )


def test_decision_scope_rejects_mutation_even_if_engine_swallows_it(monkeypatch):
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine

    record = BisectorEngine.record_outcome

    def attempted_mutation(engine, *args, **kwargs):
        try:
            engine.manager.disable_mods_batch(engine.game_id, [])
        except RuntimeError:
            pass  # Reproduce an engine recovery boundary that catches the guard.
        return record(engine, *args, **kwargs)

    monkeypatch.setattr(BisectorEngine, "record_outcome", attempted_mutation)
    with pytest.raises(RuntimeError, match="deployment mutation"):
        run_bisect_benchmark(count=8, game_id="test_game")


def test_bisection_oracle_does_not_crash_for_a_candidate_missing_from_the_loadout(monkeypatch):
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine, BisectorStage

    record = BisectorEngine.record_outcome

    def omit_candidate_from_verification(engine, *args, **kwargs):
        step = record(engine, *args, **kwargs)
        if step.stage == BisectorStage.STAGE_ISOLATED_VERIFY:
            step.deployed_mod_uids.remove(step.culprit_mod_uid)
        return step

    monkeypatch.setattr(BisectorEngine, "record_outcome", omit_candidate_from_verification)
    with pytest.raises(RuntimeError, match="Culprit mismatch"):
        run_bisect_benchmark(count=16, game_id="test_game")


def test_checkpoint_preserves_completed_attempt_when_next_is_interrupted(tmp_path):
    checkpoint = tmp_path / "attempts.json"
    calls = []

    def runner():
        calls.append(True)
        if len(calls) > 1:
            saved = json.loads(checkpoint.read_text())
            assert saved["status"] == "running" and len(saved["trials"]) == 1
            raise KeyboardInterrupt("cancelled")
        return {"status": "completed", "operations": {"work": {"count": 1, "elapsed_s": 1.0}}}

    with pytest.raises(KeyboardInterrupt):
        run_repeated_benchmark(runner, trials=3, checkpoint_path=str(checkpoint))
    saved = json.loads(checkpoint.read_text())
    assert saved["status"] == "interrupted"
    assert [row["status"] for row in saved["trials"]] == ["completed", "interrupted"]
    assert len(calls) == 2


def test_checkpoint_storage_failure_is_visible(monkeypatch, tmp_path):
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "checkpoint disk full")

    monkeypatch.setattr("docker.scenarios.scenario_lib.benchmark_trials.atomic_write_json", full)
    with pytest.raises(OSError) as error:
        run_repeated_benchmark(
            lambda: {"status": "failed"}, checkpoint_path=str(tmp_path / "run.json")
        )
    assert error.value.errno == errno.ENOSPC


def test_nested_phase_ledger_is_disjoint_and_keeps_unclassified_time(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(
        "docker.scenarios.scenario_lib.benchmark_phases.time.perf_counter", lambda: clock[0]
    )
    with capture_phases() as recorder:
        record_interval("setup", 1.0, 5.0)
        record_interval("validation", 2.0, 3.0)
        clock[0] = 6.0
        result = recorder.summary()
    assert result["exclusive_s"] == {"unclassified": 2.0, "setup": 3.0, "validation": 1.0}
    assert sum(result["exclusive_s"].values()) == result["wall_s"]


def test_throughput_must_use_primary_elapsed_endpoint():
    result = {
        "status": "completed",
        "operations": {"work": {"count": 2, "elapsed_s": 2.0, "throughput": 1.0}},
    }
    assert result_validation_errors(result) == []
    result["operations"]["work"]["throughput"] = 2.0
    assert any("denominator" in error for error in result_validation_errors(result))


def test_gui_deployment_retains_separate_costs_and_consistent_rate():
    from docker.scenarios.benchmark_ui_stress import run_benchmarks

    result = run_benchmarks(count=2, suite="core", timeout_s=15)
    assert result["status"] == "completed", result.get("validation_errors")
    deployment = result["operations"]["Active BG Deployment"]
    assert deployment["throughput"] * deployment["elapsed_s"] == pytest.approx(deployment["count"])
    assert deployment["backend_action_s"] > 0 and deployment["validation_s"] > 0
    assert (
        deployment["ui_completion_s"] >= deployment["backend_action_s"] + deployment["validation_s"]
    )
    ledger = result["phase_ledger"]
    assert sum(ledger["exclusive_s"].values()) == pytest.approx(ledger["wall_s"])


def _probe_dependency_case(fixture_kind):
    from docker.scenarios.benchmark_ui_stress import ensure_display_backend

    ensure_display_backend()
    from gi.repository import Gtk

    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
    from docker.scenarios.scenario_lib.benchmark_observer import (
        run_loop_background_task,
        simulate_smooth_scroll,
    )
    from docker.scenarios.scenario_lib.suites.dependency_analyzer_ui import (
        run_dependency_analyzer_ui_benchmark,
    )
    from docker.scenarios.scenario_lib.suites.deploy_order_ui import BenchmarkUIWindow

    context = benchmark_environment("test_game")
    env, _ = run_loop_background_task(context.__enter__)
    window = BenchmarkUIWindow()
    original = Gtk.Box()
    window.set_child(original)
    window.set_default_size(1000, 700)
    window.present()
    try:

        def setup():
            env.prepare(count=4)
            env.stage()
            env.enable()
            return env.manager.find_dependencies_overview(env.game_id)

        before, _ = run_loop_background_task(setup)

        def fast_scroll(scrolled, _duration_s=1.5, fps=60):
            return simulate_smooth_scroll(scrolled, duration_s=0.15, fps=fps)

        result = run_dependency_analyzer_ui_benchmark(
            window,
            original,
            env,
            None,
            fast_scroll,
            fixture_kind=fixture_kind,
        )
        after, _ = run_loop_background_task(
            lambda: env.manager.find_dependencies_overview(env.game_id)
        )
        assert before == after
        return {
            "rows": result["Dependency Analyzer Load & Render"]["count"],
            "dimensions": result["_meta"]["dimensions"],
            "scroll": result["Dependency Analyzer Drag Scroll"]["status"],
        }
    finally:
        window.destroy()
        run_loop_background_task(lambda: context.__exit__(None, None, None))


@pytest.mark.parametrize("fixture_kind", ["empty", "nonempty"])
def test_dependency_fixture_exercises_rows_and_restores_original_requirements(fixture_kind):
    from docker.scenarios.scenario_lib.benchmark_process import run_isolated

    result = run_isolated(
        __name__,
        "_probe_dependency_case",
        {"fixture_kind": fixture_kind},
        display=True,
        # Filters and offscreen navigation now each require a fresh allocated paint.
        timeout_s=45,
    )
    if fixture_kind == "empty":
        assert result["rows"] == 0 and result["scroll"] == "inapplicable"
    else:
        assert result["rows"] > 4
        assert all(
            result["dimensions"][key] > 0
            for key in (
                "required",
                "optional",
                "downloaded",
                "aliases",
                "ignored_rules",
                "conflicts",
            )
        )
        assert result["scroll"] == "completed"
