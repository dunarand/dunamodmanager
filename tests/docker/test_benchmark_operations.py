"""Operation completion, scheduling attribution, and owned process lifetimes."""

from __future__ import annotations

import errno
import json
import os
import signal
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from gi.repository import GLib

from docker.scenarios.scenario_lib.benchmark_observer import (
    HeartbeatWatchdog,
    observe_operation,
    run_loop_background_task,
    run_loop_task,
    simulate_smooth_scroll,
    simulate_wheel_scroll,
)
from docker.scenarios.scenario_lib.benchmark_process import run_isolated

pytestmark = pytest.mark.usefixtures("allow_host_dev_scripts")


def _probe_blocked_operation(mode: str, root: str) -> dict:
    from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment

    path = Path(root)
    environment = benchmark_environment("test_game")
    env, _ = run_loop_background_task(environment.__enter__)

    def block():
        path.joinpath("owner.json").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "scratch": os.environ["TMPDIR"],
                    "environment": str(env.root),
                }
            )
        )
        with path.joinpath("release").open("rb", buffering=0) as channel:
            channel.read(1)
        env.root.joinpath("late-write").write_text("worker continued")
        path.joinpath("late-write").write_text("worker continued")

    def mutate(value):
        path.joinpath("late-callback").write_text("UI changed")

    try:
        if mode == "background":
            run_loop_background_task(block, mutate, timeout_s=0.2)
        else:
            run_loop_task(block, timeout_s=0.2)
    finally:
        run_loop_background_task(lambda: environment.__exit__(None, None, None))
    return {}


def _probe_success() -> dict:
    worker_finished = threading.Event()
    callback_finished = []

    def work():
        try:
            return 42
        finally:
            worker_finished.set()

    value, duration = run_loop_background_task(
        work,
        lambda value: callback_finished.append((value, worker_finished.is_set())),
        settle_ms=80,
    )
    return {
        "value": value,
        "finished": worker_finished.is_set(),
        "callback": callback_finished,
        **duration.observation.as_metrics(),
    }


def _probe_private_display(root: str, block: bool = False) -> dict:
    from gi.repository import Gtk

    from docker.scenarios.benchmark_ui_stress import ensure_display_backend

    backend = ensure_display_backend()
    window = Gtk.Window()
    window.destroy()
    runtime = os.environ["XDG_RUNTIME_DIR"]
    if block:
        Path(root, "display.json").write_text(json.dumps({"runtime": runtime, "pid": os.getpid()}))
        from docker.scenarios.scenario_lib.benchmark_phases import progress

        progress("ready_to_block")
        with Path(root, "release").open("rb", buffering=0) as channel:
            channel.read(1)
    return {"backend": backend, "runtime": runtime}


def test_private_display_survives_worker_timeout_and_releases_server(tmp_path, monkeypatch):
    from docker.scenarios.scenario_lib import benchmark_process

    # The daemon is a direct child of the supervisor, even when the worker dies.
    servers = []
    popen = benchmark_process.subprocess.Popen

    def record(args, **kwargs):
        process = popen(args, **kwargs)
        if args[0] == "gtk4-broadwayd":
            servers.append(process)
        return process

    monkeypatch.setattr(benchmark_process.subprocess, "Popen", record)
    monkeypatch.setenv("GDK_BACKEND", "broadway")
    os.mkfifo(tmp_path / "release")
    with pytest.raises(TimeoutError, match="bounded deadline"):
        run_isolated(
            __name__,
            "_probe_private_display",
            {"root": str(tmp_path), "block": True},
            timeout_s=2,
            display=True,
        )
    owner = json.loads((tmp_path / "display.json").read_text())
    assert not Path(owner["runtime"]).exists()
    clean = run_isolated(
        __name__, "_probe_private_display", {"root": str(tmp_path)}, timeout_s=5, display=True
    )
    assert clean["backend"] == "GdkBroadwayDisplay"
    assert clean["runtime"] != owner["runtime"]
    assert not Path(clean["runtime"]).exists()
    assert len(servers) == 2 and all(server.returncode is not None for server in servers)
    for server in servers:
        with pytest.raises(ProcessLookupError):
            os.kill(server.pid, 0)


def test_sigterm_cancels_and_reaps_worker_before_removing_runtime(tmp_path, monkeypatch):
    from docker.scenarios.scenario_lib import benchmark_process

    select = benchmark_process.select.select
    previous_handler = signal.getsignal(signal.SIGTERM)
    monkeypatch.setenv("GDK_BACKEND", "broadway")
    os.mkfifo(tmp_path / "release")

    def cancel_when_ready(*args):
        ready = select(*args)
        if (tmp_path / "display.json").exists():
            assert callable(signal.getsignal(signal.SIGTERM))
            os.kill(os.getpid(), signal.SIGTERM)
        return ready

    monkeypatch.setattr(benchmark_process.select, "select", cancel_when_ready)
    with pytest.raises(KeyboardInterrupt, match="SIGTERM"):
        run_isolated(
            __name__,
            "_probe_private_display",
            {"root": str(tmp_path), "block": True},
            timeout_s=5,
            display=True,
        )
    owner = json.loads((tmp_path / "display.json").read_text())
    assert not Path(owner["runtime"]).exists()
    with pytest.raises(ProcessLookupError):
        os.kill(owner["pid"], 0)
    assert signal.getsignal(signal.SIGTERM) == previous_handler


def _probe_environment_recovery() -> dict:
    from gi.repository import Gtk

    from docker.scenarios import benchmark_ui_stress as driver
    from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
    from dunamodmanager.core.config import config
    from dunamodmanager.core.plugins.registry import plugin_registry

    roots = config.staging_root, config.downloaded_mods_root
    state = config.state
    registry = dict(plugin_registry._plugins)
    windows = Gtk.Window.get_toplevels().get_n_items()
    failed_roots = []
    watchdogs = []
    watchdog_type = driver.HeartbeatWatchdog

    def make_watchdog(*args, **kwargs):
        watchdog = watchdog_type(*args, **kwargs)
        watchdogs.append(watchdog)
        return watchdog

    def denied(env, *args):
        failed_roots.append(env.root)
        raise PermissionError("fixture denied")

    with (
        patch.object(BenchmarkEnvironment, "prepare", denied),
        patch.object(driver, "HeartbeatWatchdog", side_effect=make_watchdog),
    ):
        try:
            driver._run_benchmarks(count=2, suite="core")
        except PermissionError:
            pass
        else:
            raise AssertionError("Fixture failure was accepted")
    restored = (
        roots == (config.staging_root, config.downloaded_mods_root)
        and state is config.state
        and registry == plugin_registry._plugins
        and Gtk.Window.get_toplevels().get_n_items() == windows
        and bool(failed_roots)
        and all(not root.exists() for root in failed_roots)
    )
    stopped_stats = watchdogs[0].get_stats()
    clean = driver._run_benchmarks(count=2, suite="core")
    return {
        "restored": restored,
        "clean_samples": clean["_meta"]["sample_count"],
        "watchdog_stopped": stopped_stats == watchdogs[0].get_stats(),
    }


def test_failed_environment_releases_window_watchdog_and_recovers():
    result = run_isolated(__name__, "_probe_environment_recovery", {})
    assert result["restored"] and result["clean_samples"] > 0 and result["watchdog_stopped"]


def _probe_background_errors() -> dict:
    changed = []

    def denied():
        raise PermissionError("background denied")

    with pytest.raises(PermissionError):
        run_loop_background_task(denied, changed.append)

    def callback(value):
        raise ValueError("UI callback failed")

    with pytest.raises(ValueError):
        run_loop_background_task(lambda: 42, callback)
    value, duration = run_loop_background_task(lambda: "fresh", changed.append)
    return {"changed": changed, "value": value, "status": duration.observation.status}


def test_background_and_ui_errors_allow_next_operation():
    result = run_isolated(__name__, "_probe_background_errors", {})
    assert result == {"changed": ["fresh"], "value": "fresh", "status": "completed"}


@pytest.mark.parametrize("mode", ["background", "main-loop"])
def test_deadline_stops_worker_before_scratch_cleanup(mode, tmp_path):
    os.mkfifo(tmp_path / "release")
    with pytest.raises(TimeoutError, match="bounded deadline"):
        run_isolated(__name__, "_probe_blocked_operation", {"mode": mode, "root": str(tmp_path)})
    owner = json.loads((tmp_path / "owner.json").read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(owner["pid"], 0)
    assert not Path(owner["scratch"]).exists()
    assert not Path(owner["environment"]).exists()
    # Releasing a blocked writer after return is impossible: the reader died.
    with pytest.raises(OSError) as exc:
        os.open(tmp_path / "release", os.O_WRONLY | os.O_NONBLOCK)
    assert exc.value.errno == errno.ENXIO
    assert not (tmp_path / "late-write").exists()
    assert not (tmp_path / "late-callback").exists()
    clean = run_isolated(__name__, "_probe_success", {})
    assert clean["finished"] and clean["callback"] == [[42, True]]


@pytest.mark.gui
def test_post_action_heartbeat_attributes_synchronous_stall():
    watchdog = HeartbeatWatchdog(fps=120)
    watchdog.start()
    try:

        def stall():
            # Deliberate fault injection, rather than a test synchronization sleep.
            deadline = time.perf_counter() + 0.120
            while time.perf_counter() < deadline:
                pass

        # Reproduce the old mark/work/mark boundary with no dispatch between marks.
        unsampled_start = watchdog.mark_point()
        stall()
        unsampled_end = watchdog.mark_point()
        unsampled = watchdog.get_stats_slice(unsampled_start, unsampled_end)
        assert unsampled["sample_count"] == 0
        assert unsampled["max_latency_ms"] is None
        # Drain that intentionally unobserved block, then start a fresh boundary.
        run_loop_task(lambda: None, settle_ms=0)
        watchdog.start()

        before = watchdog.mark_point()
        duration = run_loop_task(stall, settle_ms=0)
        after = watchdog.mark_point()
        first = watchdog.get_stats_slice(before, after)
        next_duration = run_loop_task(lambda: None, settle_ms=0)
        assert first["freezes_100ms"] >= 1
        assert duration.observation.stats["freezes_100ms"] >= 1
        assert (
            next_duration.observation.stats["max_latency_ms"]
            < duration.observation.stats["max_latency_ms"]
        )
        assert duration.observation.action_s >= 0.115
        assert duration.observation.sampling_s > 0
        assert duration.observation.stats["rendered_frames"] is None
        # Deterministic single-stall attribution check without host scheduling noise.
        exact = watchdog._compute_metrics([9.0, 120.0, 9.0], [0.0, 120.0, 0.0])
        clean = watchdog._compute_metrics([9.0, 9.0, 9.0], [0.0, 0.0, 0.0])
        assert exact["freezes_100ms"] == 1
        assert clean["freezes_100ms"] == 0
        # Overlapping slices are counted once in the summary.
        assert watchdog.get_measured_stats()["sample_count"] <= watchdog.get_stats()["sample_count"]
    finally:
        watchdog.stop()


@pytest.mark.parametrize("fps,scheduled", [(30, 34), (60, 17), (120, 9)])
def test_cadence_threshold_and_absent_observations(fps, scheduled):
    watchdog = HeartbeatWatchdog(fps)
    empty = watchdog.get_stats()
    assert empty["observation_status"] == "insufficient"
    assert empty["avg_latency_ms"] is None
    assert empty["freezes_100ms"] is None
    assert empty["scheduled_interval_ms"] == scheduled
    assert empty["delayed_threshold_ms"] == 2 * scheduled
    stats = watchdog._compute_metrics([scheduled, 2 * scheduled + 1], [0, scheduled + 1])
    assert stats["delayed_ticks"] == 1
    assert stats["scheduled_hz"] == 1000 / scheduled


@pytest.mark.gui
def test_late_success_is_suppressed_after_observation_timeout():
    callbacks = []
    changed = []

    def start(done, fail):
        callbacks.append(done)

    with pytest.raises(TimeoutError):
        observe_operation(start, on_ui_success=changed.append, timeout_s=0.06)
    callbacks[0]("late")
    assert not changed
    clean = observe_operation(lambda done, fail: done("fresh"), on_ui_success=changed.append)
    callbacks[0]("later")
    assert clean.value == "fresh"
    assert changed == ["fresh"]


@pytest.mark.gui
@pytest.mark.parametrize("boundary", ["start", "error", "predicate", "callback", "after-success"])
def test_exception_paths_release_sources_and_allow_clean_run(boundary):
    def fail():
        raise PermissionError("operation denied")

    def start(done, error):
        if boundary == "start":
            fail()
        elif boundary == "error":
            error(PermissionError("worker denied"))
        elif boundary == "callback":
            done(None)
        elif boundary == "after-success":
            done(None)
            fail()

    with pytest.raises(PermissionError):
        observe_operation(
            start,
            is_complete=fail if boundary == "predicate" else None,
            on_ui_success=(lambda value: fail()) if boundary == "callback" else None,
        )
    clean = run_loop_task(lambda: None, settle_ms=0)
    assert clean.observation.status == "completed"


@pytest.mark.gui
def test_action_duration_excludes_settle_and_requires_changed_state():
    state = []

    def start(done, fail):
        def finish():
            state.append("ready")
            return False

        GLib.timeout_add(25, finish)

    observation = observe_operation(start, is_complete=lambda: state == ["ready"], settle_ms=80)
    assert observation.status == "completed"
    assert observation.action_s >= 0.020
    assert observation.wall_s >= observation.action_s + 0.075
    assert observation.stats["sample_count"] > 0
    assert observation.wall_s == pytest.approx(
        observation.priming_s + observation.action_s + observation.settle_s + observation.sampling_s
    )


@pytest.mark.gui
def test_stopped_watchdog_cannot_accumulate_later_samples():
    watchdog = HeartbeatWatchdog(fps=120)
    watchdog.start()
    run_loop_task(lambda: None, settle_ms=0)
    watchdog.stop()
    stats = watchdog.get_stats()
    run_loop_task(lambda: None, settle_ms=30)
    assert stats["sample_count"] > 0
    assert watchdog.get_stats() == stats


@pytest.mark.gui
def test_success_at_expired_deadline_cannot_mutate_ui(monkeypatch):
    import docker.scenarios.scenario_lib.benchmark_observer as observer

    clock = [0.0]
    monkeypatch.setattr(observer.time, "perf_counter", lambda: clock[0])
    changed = []

    def start(done, fail):
        clock[0] = 1.0
        done("expired")

    with pytest.raises(TimeoutError):
        observe_operation(start, on_ui_success=changed.append, timeout_s=0.5)
    assert not changed


@pytest.mark.gui
@pytest.mark.parametrize("wheel", [False, True])
def test_scroll_movement_and_explicit_inapplicable_status(wheel):
    from gi.repository import Gtk

    scrolled = Gtk.ScrolledWindow()
    adjustment = scrolled.get_vadjustment()
    helper = simulate_wheel_scroll if wheel else simulate_smooth_scroll
    options = {"notch_count": 2, "interval_s": 0.005} if wheel else {"duration_s": 0.05}
    skipped = helper(scrolled, **options)
    assert skipped.status == "inapplicable" and skipped.reason == "unscrollable"
    assert skipped.action_s is None and skipped.stats["avg_latency_ms"] is None
    assert round(helper(scrolled, **options), 4) is None
    adjustment.configure(0, 0, 1000, 10, 100, 100)
    values = []
    adjustment.connect("value-changed", lambda adj: values.append(adj.get_value()))
    observation = helper(scrolled, **options)
    assert observation.status == "completed"
    assert max(values) > 0 and values[-1] == 0


def test_report_accepts_unavailable_observations(capsys):
    from docker.scenarios.benchmark_ui_stress import print_report
    from docker.scenarios.scenario_lib.benchmark_observer import OperationObservation

    unavailable = OperationObservation.inapplicable("missing-capability").as_metrics()
    metrics = {
        "Skipped Action": {"count": 0, "unit": "items", **unavailable},
        "_summary": HeartbeatWatchdog().get_stats(),
    }
    print_report(metrics, count=0)
    output = capsys.readouterr().out
    assert "unavailable" in output
    assert "insufficient heartbeat samples" in output
