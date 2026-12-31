"""Challenge benchmark results against the workload's persisted public outcomes."""

import json
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from docker.scenarios import benchmark_stress as driver
from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_observer import HeartbeatWatchdog, run_loop_task
from docker.scenarios.scenario_lib.suites.deploy_order_engine import run_deploy_order_benchmark
from dunamodmanager.core.config import config
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.registry import plugin_registry

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def _inspect_driver_workload(count, mode):
    """Observe real batch state inside the process that owns the workload."""
    observed = []
    roots = []

    @contextmanager
    def inspected_environment():
        with benchmark_environment() as env, ExitStack() as patches:
            roots.append(env.root)
            for method in (
                "stage_mods_batch",
                "enable_mods_batch",
                "disable_mods_batch",
                "delete_mods_batch",
            ):
                original = getattr(env.manager, method)

                def record(*args, _original=original, _method=method, **kwargs):
                    result = _original(*args, **kwargs)
                    states = [
                        env.db.get_local_file_status(env.game_id, name) for _, _, name in env.items
                    ]
                    observed.append((_method, len(result.successful), len(result.failed), states))
                    if _method == "enable_mods_batch":
                        assert all(
                            (directory / ".dmm_manifest.json").is_file()
                            for directory in env.staged_dirs.values()
                        )
                        links = [p for p in env.plugin.deployment_root.rglob("*") if p.is_symlink()]
                        assert links and all(p.is_file() for p in links)
                        profiles = env.db.profiles.get_profile_states(env.game_id, env.profile_id)
                        assert {row["mod_uid"] for row in profiles} == set(env.identities.values())
                        assert {row["status"] for row in profiles} == {ModStatus.ENABLED}
                    if _method == "delete_mods_batch":
                        assert not env.manager.get_local_mods(env.game_id)
                        assert not any(p.exists() for p in env.staged_dirs.values())
                    return result

                patches.enter_context(patch.object(env.manager, method, side_effect=record))
            yield env

    with patch.object(driver, "benchmark_environment", inspected_environment):
        result = driver._run_single_benchmark(count=count, suite="core", extract_mode=mode)
    assert [(method, success, failed) for method, success, failed, _ in observed] == [
        (method, count, 0)
        for method in (
            "stage_mods_batch",
            "enable_mods_batch",
            "disable_mods_batch",
            "delete_mods_batch",
        )
    ]
    for row, status in zip(
        observed[:3], [ModStatus.DISABLED, ModStatus.ENABLED, ModStatus.DISABLED], strict=True
    ):
        assert row[3] == [status] * count
    assert roots and all(not root.exists() for root in roots)
    return {"result": result, "observed_batches": len(observed)}


@pytest.mark.parametrize("count,mode", [(2, "mock"), (32, "real")])
def test_driver_counts_match_its_own_batch_results_and_persisted_state(monkeypatch, count, mode):
    from docker.scenarios.scenario_lib import benchmark_process

    run_owned = benchmark_process.run_isolated
    observations = []

    def inspect_owned(module, function, arguments, **kwargs):
        assert (module, function) == ("docker.scenarios.benchmark_stress", "_run_single_benchmark")
        inspected = run_owned(
            __name__, "_inspect_driver_workload", {"count": count, "mode": mode}, **kwargs
        )
        observations.append(inspected["observed_batches"])
        return inspected["result"]

    monkeypatch.setattr(benchmark_process, "run_isolated", inspect_owned)
    result = driver.run_benchmarks(count=count, suite="core", extract_mode=mode)
    assert observations == [4]
    for name in (
        "Batch Staging",
        "Batch Symlink Enable",
        "Batch Symlink Disable",
        "Batch Deletion",
    ):
        assert result["operations"][name]["count"] == count
    assert result["dimensions"]["mods"] == count
    assert result["_meta"]["sample_count"] is None


def test_deploy_order_propagates_load_failure_without_alternate_query():
    with benchmark_environment("test_game") as env:
        with patch.object(env.manager, "get_local_mods", side_effect=PermissionError("denied")):
            with pytest.raises(PermissionError, match="denied"):
                run_deploy_order_benchmark(
                    env.db, env.db.conn_mgr, [], game_domain=env.game_id, manager=env.manager
                )


def _run_driver_with_environment_probe(marker, fail):
    """Record the owned environment even if its first trial fails."""

    @contextmanager
    def inspected_environment():
        with benchmark_environment() as env:
            with Path(marker).open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(str(env.root)) + "\n")
            assert env.manager.get_local_mods(env.game_id) == []
            if fail:
                raise PermissionError("first trial fixture denied")
            yield env

    with patch.object(driver, "benchmark_environment", inspected_environment):
        return driver._run_single_benchmark(count=2, suite="core", extract_mode="mock")


def test_repeated_driver_failure_then_success_uses_fresh_environment(monkeypatch, tmp_path):
    from docker.scenarios.scenario_lib import benchmark_process

    marker = tmp_path / "roots.jsonl"
    state = config.state
    plugins = dict(plugin_registry._plugins)
    run_owned = benchmark_process.run_isolated
    attempts = 0

    def run_instrumented(module, function, arguments, **kwargs):
        nonlocal attempts
        assert (module, function) == ("docker.scenarios.benchmark_stress", "_run_single_benchmark")
        attempts += 1
        return run_owned(
            __name__,
            "_run_driver_with_environment_probe",
            {"marker": str(marker), "fail": attempts == 1},
            **kwargs,
        )

    monkeypatch.setattr(benchmark_process, "run_isolated", run_instrumented)
    result = driver.run_benchmarks(count=2, suite="core", trials=2)
    assert [trial["status"] for trial in result["trials"]] == ["failed", "completed"]
    assert "first trial fixture denied" in result["trials"][0]["error"]
    assert result["summary"]["valid_trials_analyzed"] == 1
    assert result["operations"]["Batch Deletion"]["count"] == 2
    roots = [Path(json.loads(line)) for line in marker.read_text().splitlines()]
    assert len(roots) == len(set(roots)) == 2 and all(not root.exists() for root in roots)
    assert config.state is state and plugin_registry._plugins == plugins


def test_repeated_ui_trials_reap_each_process_and_remove_its_scratch():
    from docker.scenarios import benchmark_ui_stress
    from docker.scenarios.scenario_lib import benchmark_process

    processes = []
    launch = benchmark_process.subprocess.Popen

    def record(*args, **kwargs):
        process = launch(*args, **kwargs)
        processes.append((process, Path(kwargs["env"]["TMPDIR"])))
        return process

    with patch.object(benchmark_process.subprocess, "Popen", side_effect=record):
        result = benchmark_ui_stress.run_benchmarks(count=2, suite="analytics", trials=2, warmup=1)
    workers = [(process, root) for process, root in processes if "-m" in process.args]
    displays = [(process, root) for process, root in processes if "-m" not in process.args]
    assert len(workers) == 3
    assert len(displays) in (0, 3)  # Native displays need no owned server.
    assert len({process.pid for process, _ in processes}) == len(processes)
    assert len({root for _, root in workers}) == 3
    assert all(process.poll() is not None and not root.exists() for process, root in processes)
    assert [trial["included_in_summary"] for trial in result["trials"]] == [False, True, True]
    assert all(
        trial["operations"]["Analytics View Load & Ingestion"]["count"] == 2
        for trial in result["trials"]
    )


@pytest.mark.gui
@pytest.mark.parametrize("hz", [30, 60, 120])
def test_real_observer_stall_belongs_to_its_action_at_each_cadence(hz):
    watchdog = HeartbeatWatchdog(hz)
    watchdog.start()
    try:

        def block():
            # Inject the audited synchronous fault; this is not synchronization.
            until = time.perf_counter() + 0.120
            while time.perf_counter() < until:
                pass

        blocked = run_loop_task(block, settle_ms=0).observation
        following = run_loop_task(lambda: None, settle_ms=0).observation
        assert blocked.action_s >= 0.115
        assert blocked.stats["max_latency_ms"] >= 100
        assert blocked.stats["freezes_100ms"] >= 1
        assert following.stats["max_latency_ms"] < blocked.stats["max_latency_ms"]
        assert blocked.stats["scheduled_interval_ms"] == {30: 34, 60: 17, 120: 9}[hz]
        assert blocked.stats["rendered_frames"] is None
    finally:
        watchdog.stop()
