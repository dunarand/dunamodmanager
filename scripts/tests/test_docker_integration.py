"""Unit tests for Docker bounded integration runner."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from scripts.docker_integration import DockerIntegrationRunner, StepResult, main


def test_docker_daemon_failure_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """Runner returns 1 when Docker daemon is not accessible, writing failure summary."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: False)

    # Prepopulate a prior success summary to ensure it gets overwritten
    summary_file = tmp_path / "integration_summary.json"
    summary_file.write_text(json.dumps({"status": "passed", "steps": []}), encoding="utf-8")

    exit_code = runner.run_integration()
    assert exit_code == 1

    assert summary_file.is_file()
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert summary["image"] == runner.image


def test_missing_image_fails_closed(tmp_path: Path, monkeypatch) -> None:
    """Runner returns 1 when specified Docker image is not built, writing failure summary."""
    runner = DockerIntegrationRunner(image="nonexistent:tag", log_dir=tmp_path)
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: False)

    # Prepopulate a prior success summary to ensure it gets overwritten
    summary_file = tmp_path / "integration_summary.json"
    summary_file.write_text(json.dumps({"status": "passed", "steps": []}), encoding="utf-8")

    exit_code = runner.run_integration()
    assert exit_code == 1

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["status"] == "failed"


def test_step_command_logs_and_timeout(tmp_path: Path) -> None:
    """Commands write logs and handle execution outcomes."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    code, output = runner._run_cmd(
        "Echo Test",
        ["python3", "-c", "import sys; sys.stdout.write('hello'); sys.stderr.write('world')"],
        "echo_test.log",
    )
    assert code == 0
    log_content = (tmp_path / "echo_test.log").read_text(encoding="utf-8")
    assert "hello" in log_content
    assert "world" in log_content
    assert len(runner.results) == 1
    assert runner.results[0].status == "passed"


def test_container_name_injection_and_tracking(tmp_path: Path) -> None:
    """Docker run commands inject a tracked owned container name if none provided."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    tracked_cmds: list[list[str]] = []

    def mock_subprocess_run(cmd, **kwargs):
        tracked_cmds.append(list(cmd))
        mock = MagicMock()
        mock.returncode = 0
        mock.stdout = "OK"
        mock.stderr = ""
        return mock

    import subprocess

    orig_run = subprocess.run
    subprocess.run = mock_subprocess_run
    try:
        # Case 1: no --name provided
        runner._run_cmd("Probe Step", ["docker", "run", "--rm", "test-img", "dmm"], "probe.log")
        assert len(tracked_cmds) == 1
        cmd1 = tracked_cmds[0]
        assert "--name" in cmd1
        name_idx = cmd1.index("--name")
        injected_name = cmd1[name_idx + 1]
        assert injected_name.startswith(runner.session_id)
        assert injected_name in runner.owned_containers
        assert injected_name not in runner.active_containers  # completed normally

        # Case 2: explicit --name provided
        runner._run_cmd(
            "Explicit Step",
            ["docker", "run", "--rm", "--name", "custom-container-name", "test-img", "dmm"],
            "explicit.log",
        )
        assert "custom-container-name" in runner.owned_containers
        assert "custom-container-name" not in runner.active_containers
    finally:
        subprocess.run = orig_run


def test_only_owned_resources_are_removed(tmp_path: Path) -> None:
    """Runner terminates only containers registered in owned_containers."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    terminated_containers: list[str] = []

    def mock_subprocess_run(cmd, **kwargs):
        if len(cmd) >= 3 and cmd[0] == "docker" and cmd[1] == "rm":
            terminated_containers.append(cmd[3])
        mock = MagicMock()
        mock.returncode = 0
        return mock

    import subprocess

    orig_run = subprocess.run
    subprocess.run = mock_subprocess_run
    try:
        # Attempt to terminate unowned container
        runner._terminate_container("unrelated-host-container")
        assert "unrelated-host-container" not in terminated_containers

        # Register and terminate owned container
        owned_name = f"{runner.session_id}-owned-step"
        runner.owned_containers.add(owned_name)
        runner.active_containers.add(owned_name)

        runner._terminate_container(owned_name)
        assert owned_name in terminated_containers
        assert owned_name not in runner.active_containers

        # Multiple active containers where only one is owned
        runner.active_containers.add("unrelated-container-2")
        owned_name_2 = f"{runner.session_id}-owned-step-2"
        runner.owned_containers.add(owned_name_2)
        runner.active_containers.add(owned_name_2)

        runner._terminate_active_containers()
        assert owned_name_2 in terminated_containers
        assert "unrelated-container-2" not in terminated_containers
    finally:
        subprocess.run = orig_run


def test_timeout_cleans_up_owned_container_and_fails(tmp_path: Path, monkeypatch) -> None:
    """When a container command times out, it is terminated and failure recorded."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    terminated_containers: list[str] = []

    def mock_subprocess_run(cmd, **kwargs):
        if cmd[1:3] == ["rm", "-f"]:
            terminated_containers.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, cmd[-1], "")
        raise subprocess.TimeoutExpired(cmd, timeout=2.0)

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    code, out = runner._run_cmd(
        "Timeout Step",
        ["docker", "run", "--rm", "test-img", "sleep", "10"],
        "timeout.log",
        timeout_s=2.0,
    )
    assert code == -1
    assert "Command timed out" in out
    assert len(runner.results) == 1
    assert runner.results[0].status == "failed"
    assert "Timed out" in runner.results[0].details
    assert len(terminated_containers) == 1
    assert terminated_containers[0].startswith(runner.session_id)
    assert len(runner.active_containers) == 0


def test_failed_step_overwrites_prior_summary(tmp_path: Path, monkeypatch, capsys) -> None:
    """Step failure writes current failed summary, overwriting any prior success."""
    summary_file = tmp_path / "integration_summary.json"
    prior_summary = {
        "image": "old-image:latest",
        "status": "passed",
        "total_duration_s": 5.0,
        "steps_count": 10,
        "passed_count": 10,
        "failed_count": 0,
        "steps": [],
    }
    summary_file.write_text(json.dumps(prior_summary), encoding="utf-8")

    runner = DockerIntegrationRunner(image="new-image:test", log_dir=tmp_path)
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    monkeypatch.setattr(runner, "get_image_uid_gid", lambda: (1000, 1000))
    monkeypatch.setattr(runner, "_reconcile_scratch_ownership", lambda *args: None)

    # Make step 1 succeed, but step 3 fail
    call_count = 0

    def mock_run_cmd(name, cmd, log_name, **kwargs):
        nonlocal call_count
        call_count += 1
        log_file = tmp_path / log_name
        log_file.write_text("output", encoding="utf-8")
        if "Offline Warm Startup Smoke" in name:
            runner.results.append(StepResult(name, "passed", 0.1, str(log_file), "OK"))
            return 0, "usage: dmm"
        # Step 3 fails
        runner.results.append(StepResult(name, "failed", 0.1, str(log_file), "Exit code 1"))
        return 1, "failed"

    monkeypatch.setattr(runner, "_run_cmd", mock_run_cmd)

    exit_code = runner.run_integration()
    assert exit_code == 1

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["image"] == "new-image:test"
    assert summary["status"] == "failed"
    assert summary["failed_count"] == 1
    assert summary["passed_count"] == 1
    console = capsys.readouterr().out
    assert "1 passed, 1 failed" in console
    result = next(step for step in summary["steps"] if step["status"] == "failed")
    assert result["name"] in console and result["log_file"] in console


def test_interruption_cleans_up_and_finalizes_summary(tmp_path: Path, monkeypatch) -> None:
    """KeyboardInterrupt terminates active containers and writes failure summary."""
    summary_file = tmp_path / "integration_summary.json"
    summary_file.write_text(json.dumps({"status": "passed"}), encoding="utf-8")

    runner = DockerIntegrationRunner(log_dir=tmp_path)
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    monkeypatch.setattr(runner, "get_image_uid_gid", lambda: (1000, 1000))

    terminated: list[str] = []

    def remove(cmd, **kwargs):
        assert cmd[1:3] == ["rm", "-f"]
        terminated.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, cmd[-1], "")

    monkeypatch.setattr(subprocess, "run", remove)

    def mock_run_cmd(*args, **kwargs):
        # Add an active container to simulate mid-execution state
        runner.owned_containers.add(f"{runner.session_id}-mid-step")
        runner.active_containers.add(f"{runner.session_id}-mid-step")
        raise KeyboardInterrupt("Simulated Ctrl+C")

    monkeypatch.setattr(runner, "_run_cmd", mock_run_cmd)

    exit_code = runner.run_integration()
    assert exit_code == 130

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert any(s["name"] == "Execution Interrupted" for s in summary["steps"])
    assert terminated == [f"{runner.session_id}-mid-step"]
    assert len(runner.active_containers) == 0


def test_differing_uid_gid_handling(tmp_path: Path, monkeypatch, capsys) -> None:
    """When container UID differs from host, ownership is reconciled appropriately."""
    runner = DockerIntegrationRunner(log_dir=tmp_path, include_scenario=False)
    reconciled_targets: list[tuple[int, int]] = []

    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    monkeypatch.setattr(runner, "get_image_uid_gid", lambda: (2001, 2001))

    def mock_reconcile(scratch_dir, target_uid, target_gid):
        reconciled_targets.append((target_uid, target_gid))

    monkeypatch.setattr(runner, "_reconcile_scratch_ownership", mock_reconcile)

    def mock_run_cmd(name, cmd, log_name, **kwargs):
        log_file = tmp_path / log_name
        log_file.write_text("output", encoding="utf-8")
        if "Offline Warm Startup Smoke" in name:
            out = "usage: dmm"
        elif "Seed update_chains" in name or "Scenario Switch" in name:
            out = "successfully seeded"
        elif "Phase Shift" in name:
            out = "published"
        elif "Reset" in name:
            out = "reset complete"
        elif "Warm Inspection" in name:
            out = "dunamodmanager"
        else:
            out = "OK"
        runner.results.append(StepResult(name, "passed", 0.05, str(log_file), "OK"))
        return 0, out

    monkeypatch.setattr(runner, "_run_cmd", mock_run_cmd)

    exit_code = runner.run_integration()
    assert exit_code == 0

    # Verify reconciliation alternated between container UID (2001) and host UID
    import os

    host_uid, host_gid = os.getuid(), os.getgid()
    assert (2001, 2001) in reconciled_targets
    assert (host_uid, host_gid) in reconciled_targets

    summary = json.loads((tmp_path / "integration_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "passed"
    assert summary["failed_count"] == 0
    console = capsys.readouterr().out
    assert f"{summary['passed_count']} passed, 0 failed" in console
    assert "Slowest step:" in console
    assert str(tmp_path / "integration_summary.json") in console


def test_cli_argument_parsing(monkeypatch, tmp_path: Path) -> None:
    """CLI parser correctly parses image, flags, and log dir."""
    invoked_with: dict[str, object] = {}

    class MockRunner:
        def __init__(self, **kwargs):
            invoked_with.update(kwargs)

        def run_integration(self) -> int:
            return 0

    monkeypatch.setattr("scripts.docker_integration.DockerIntegrationRunner", MockRunner)
    monkeypatch.setattr(
        "sys.argv",
        [
            "docker_integration.py",
            "--image",
            "custom-image:1.0",
            "--log-dir",
            str(tmp_path),
            "--include-stress",
            "--scale-count",
            "100",
            "--keep-scratch",
        ],
    )

    exit_code = main()
    assert exit_code == 0
    assert invoked_with["image"] == "custom-image:1.0"
    assert invoked_with["log_dir"] == tmp_path
    assert invoked_with["include_stress"] is True
    assert invoked_with["scale_count"] == 100
    assert invoked_with["keep_scratch"] is True


def test_teardown_rejected_command_fails_gate_and_forces_removal(
    tmp_path: Path, monkeypatch
) -> None:
    """When teardown command is rejected or errors, container is removed and gate fails."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    app_container = f"{runner.session_id}-gui-app"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    terminated: list[str] = []
    monkeypatch.setattr(runner, "_terminate_container", lambda name: terminated.append(name))

    def mock_send_cmd(*args, **kwargs):
        return 1, json.dumps({"status": "error", "error": "Teardown rejected by application"})

    monkeypatch.setattr(runner, "_send_gui_command", mock_send_cmd)

    ok = runner._teardown_gui_application(
        "Scenario Lifecycle: Clean Application Teardown",
        tmp_path,
        app_container,
    )
    assert ok is False
    assert app_container in terminated
    assert len(runner.results) == 1
    res = runner.results[0]
    assert res.name == "Scenario Lifecycle: Clean Application Teardown"
    assert res.status == "failed"
    assert "rejected or failed" in res.details


def test_teardown_acknowledged_but_hung_container_fails_gate_and_forces_removal(
    tmp_path: Path, monkeypatch
) -> None:
    """When GUI acknowledges teardown but hangs, timeout triggers forced removal and gate fails."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    runner.teardown_timeout_s = 0.05
    app_container = f"{runner.session_id}-gui-app"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    terminated: list[str] = []
    monkeypatch.setattr(runner, "_terminate_container", lambda name: terminated.append(name))

    def mock_send_cmd(*args, **kwargs):
        # Even if probe/mock injected a passed StepResult:
        runner.results.append(
            StepResult(
                "Scenario Lifecycle: Clean Application Teardown", "passed", 0.01, "", "Mock ack"
            )
        )
        return 0, json.dumps({"status": "ok", "details": {"quitting": True}})

    monkeypatch.setattr(runner, "_send_gui_command", mock_send_cmd)

    def mock_subprocess_run(cmd, **kwargs):
        mock = MagicMock()
        mock.returncode = 0
        mock.stdout = "true 0\n"  # Still running!
        mock.stderr = ""
        return mock

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    ok = runner._teardown_gui_application(
        "Scenario Lifecycle: Clean Application Teardown",
        tmp_path,
        app_container,
    )
    assert ok is False
    assert app_container in terminated
    # Must have overwritten the premature 'passed' result:
    assert len(runner.results) == 1
    res = runner.results[0]
    assert res.name == "Scenario Lifecycle: Clean Application Teardown"
    assert res.status == "failed"
    assert "failed to exit naturally within" in res.details
    assert "forced removal required" in res.details


def test_teardown_nonzero_application_exit_fails_gate_and_removes_container(
    tmp_path: Path, monkeypatch
) -> None:
    """When GUI exits naturally within deadline with nonzero status, step fails and gate fails."""
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    app_container = f"{runner.session_id}-gui-app"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    terminated: list[str] = []
    monkeypatch.setattr(runner, "_terminate_container", lambda name: terminated.append(name))

    def mock_send_cmd(*args, **kwargs):
        return 0, json.dumps({"status": "ok", "details": {"quitting": True}})

    monkeypatch.setattr(runner, "_send_gui_command", mock_send_cmd)

    def mock_subprocess_run(cmd, **kwargs):
        mock = MagicMock()
        mock.returncode = 0
        mock.stdout = "false 1\n"  # Exited with status 1
        mock.stderr = ""
        return mock

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    ok = runner._teardown_gui_application(
        "Scenario Lifecycle: Clean Application Teardown",
        tmp_path,
        app_container,
    )
    assert ok is False
    assert app_container in terminated
    assert len(runner.results) == 1
    res = runner.results[0]
    assert res.name == "Scenario Lifecycle: Clean Application Teardown"
    assert res.status == "failed"
    assert "non-zero status 1" in res.details


@pytest.mark.parametrize("removal_succeeds", [True, False])
def test_teardown_clean_exit_requires_successful_removal(
    tmp_path: Path, monkeypatch, removal_succeeds
) -> None:
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    app_container = f"{runner.session_id}-gui-app"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    def mock_send_cmd(*args, **kwargs):
        return 0, json.dumps({"status": "ok", "details": {"quitting": True}})

    monkeypatch.setattr(runner, "_send_gui_command", mock_send_cmd)

    def mock_subprocess_run(cmd, **kwargs):
        assert cmd[-1] == app_container
        if cmd[1] == "inspect":
            assert 0 < kwargs["timeout"] <= runner.teardown_timeout_s
            return subprocess.CompletedProcess(cmd, 0, "false 0\n", "")
        assert cmd[1:3] == ["rm", "-f"]
        assert 10 < kwargs["timeout"] <= 30
        return subprocess.CompletedProcess(cmd, int(not removal_succeeds), "", "daemon unavailable")

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    ok = runner._teardown_gui_application(
        "Scenario Lifecycle: Clean Application Teardown",
        tmp_path,
        app_container,
    )
    assert ok is removal_succeeds
    assert (app_container not in runner.active_containers) is removal_succeeds
    assert len(runner.results) == 1
    res = runner.results[0]
    assert res.name == "Scenario Lifecycle: Clean Application Teardown"
    assert res.status == ("passed" if removal_succeeds else "failed")
    assert ("cleanly with status 0" if removal_succeeds else "could not remove") in res.details


def test_full_lifecycle_fails_summary_and_cleans_up_on_hung_gui(
    tmp_path: Path, monkeypatch
) -> None:
    """Full lifecycle with simulated failure probe injection fails with exit 1, writing failure summary."""
    summary_file = tmp_path / "integration_summary.json"
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    runner.teardown_timeout_s = 0.05
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    monkeypatch.setattr(runner, "get_image_uid_gid", lambda: (1000, 1000))
    monkeypatch.setattr(runner, "_reconcile_scratch_ownership", lambda *args: None)

    terminated: list[str] = []
    orig_terminate = runner._terminate_container

    def tracking_terminate(name):
        terminated.append(name)
        orig_terminate(name)

    monkeypatch.setattr(runner, "_terminate_container", tracking_terminate)

    # Send gui command succeeds for intermediate checks, and acknowledges teardown (failure probe)
    def mock_send_cmd(step_name, ipc_dir, cmd, log_name, **kwargs):
        log_file = tmp_path / log_name
        output = json.dumps({"status": "ok", "details": {"quitting": True}})
        log_file.write_text(output, encoding="utf-8")
        if cmd == "teardown":
            # Mutation probe injected passed step
            runner.results.append(
                StepResult(
                    step_name, "passed", 0.001, str(log_file), "Teardown ack injected without quit"
                )
            )
        else:
            runner.results.append(StepResult(step_name, "passed", 0.01, str(log_file), "OK"))
        return 0, output

    monkeypatch.setattr(runner, "_send_gui_command", mock_send_cmd)

    def mock_subprocess_run(cmd, **kwargs):
        mock = MagicMock()
        mock.returncode = 0
        cmd_str = " ".join(cmd) if isinstance(cmd, list) else str(cmd)
        if "scenario_gui_agent.py" in cmd_str:
            # Simulate GUI writing status.json on startup
            for i, arg in enumerate(cmd):
                if arg == "-v" and i + 1 < len(cmd) and ":/home/dev" in cmd[i + 1]:
                    host_scratch = Path(cmd[i + 1].split(":/home/dev")[0])
                    sf = host_scratch / ".gui_ipc" / "status.json"
                    sf.parent.mkdir(parents=True, exist_ok=True)
                    sf.write_text(json.dumps({"state": "ready"}), encoding="utf-8")
            mock.stdout = "OK"
        elif "inspect" in cmd_str and "{{.State.Running}}" in cmd_str:
            mock.stdout = "true 0\n" if "ExitCode" in cmd_str else "true\n"
        elif "--help" in cmd_str:
            mock.stdout = "usage: dmm"
        elif "phase" in cmd_str:
            mock.stdout = "published"
        elif "reset" in cmd_str:
            mock.stdout = "reset complete"
        elif "switch" in cmd_str or "seed_modlist.py seed" in cmd_str or " seed " in cmd_str:
            mock.stdout = "successfully seeded"
        elif "--version" in cmd_str:
            mock.stdout = "dunamodmanager 0.1.0"
        else:
            mock.stdout = "OK"
        mock.stderr = ""
        return mock

    monkeypatch.setattr("subprocess.run", mock_subprocess_run)

    exit_code = runner.run_integration()
    assert exit_code == 1, f"Expected gate failure (1), got {exit_code}"

    # Summary must exist and reflect failure
    assert summary_file.is_file()
    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["status"] == "failed"
    assert summary["failed_count"] == 1

    teardown_step = next(
        s for s in summary["steps"] if s["name"] == "Scenario Lifecycle: Clean Application Teardown"
    )
    assert teardown_step["status"] == "failed"
    assert "forced removal required" in teardown_step["details"]

    # Active containers must be empty (cleanly terminated)
    assert len(runner.active_containers) == 0
    app_container = f"{runner.session_id}-gui-app"
    assert app_container in terminated


@pytest.mark.parametrize("response", ["ok", "error", "wrong_id", "malformed", "absent"])
def test_command_result_published_during_exit_inspection(tmp_path, monkeypatch, response):
    runner = DockerIntegrationRunner(log_dir=tmp_path / "logs")
    inspections = []

    def inspect_after_publish(cmd, **kwargs):
        if cmd[1] == "inspect":
            inspections.append(cmd)
            command = json.loads((tmp_path / "command.json").read_text())
            if response != "absent":
                result = {"id": command["id"], "status": response}
                if response == "wrong_id":
                    result["id"] = "stale-command"
                (tmp_path / "result.json").write_text(
                    "{" if response == "malformed" else json.dumps(result)
                )
            return subprocess.CompletedProcess(cmd, 0, "false", "")
        return subprocess.CompletedProcess(cmd, 0, "agent stopped", "")

    # Changing _run_cmd must not bypass IPC or liveness polling.
    monkeypatch.setattr(runner, "_run_cmd", lambda *args: pytest.fail("unused"))
    monkeypatch.setattr("subprocess.run", inspect_after_publish)
    code, _ = runner._send_gui_command(
        "Teardown", tmp_path, "teardown", "teardown.log", app_container="owned-app"
    )
    assert inspections
    assert code == (0 if response == "ok" else 1)
    assert runner.results[0].status == ("passed" if response == "ok" else "failed")


def _fake_gate_process(monkeypatch, runner, *, crash=False, corrupt_credentials=False):
    """Fake the external process boundary; keep gate control flow and IPC polling real."""
    commands = []
    home = None
    ipc = None
    stopped = False

    def run(cmd, **kwargs):
        nonlocal home, ipc, stopped
        commands.append(cmd)
        out = "OK"
        if cmd[:2] == ["docker", "run"]:
            for arg in cmd:
                if arg.endswith(":/home/dev"):
                    home = Path(arg.removesuffix(":/home/dev"))
            if "--help" in cmd:
                out = "usage: dmm"
            elif cmd[-1] == "test":
                out = "smoke ok"
            elif "seed" in cmd:
                out = "successfully seeded"
            elif "phase" in cmd:
                out = "published"
            elif "reset" in cmd:
                out = "reset complete"
            elif "--version" in cmd:
                out = "dunamodmanager"
                if corrupt_credentials:
                    assert home is not None
                    (home / ".config/dunamodmanager/.dev_keyring.json").write_text("changed")
            elif any("scenario_gui_agent.py" in arg for arg in cmd):
                assert home is not None
                ipc = home / ".gui_ipc"
                if not crash:
                    (ipc / "status.json").write_text(json.dumps({"state": "ready"}))
        elif cmd[1] == "inspect":
            if cmd[3] == "{{.State.Status}}":
                return subprocess.CompletedProcess(cmd, 1, "", "removed")
            if ipc and (ipc / "command.json").is_file():
                command = json.loads((ipc / "command.json").read_text())
                (ipc / "command.json").unlink()
                (ipc / "result.json").write_text(json.dumps({"id": command["id"], "status": "ok"}))
                stopped = command["cmd"] == "teardown"
            out = "false" if crash or stopped else "true"
            if "ExitCode" in cmd[3]:
                out += " 0"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    monkeypatch.setattr(runner, "get_image_uid_gid", lambda: (1000, 1000))
    monkeypatch.setattr(runner, "_reconcile_scratch_ownership", lambda *args: None)
    monkeypatch.setattr("subprocess.run", run)
    return commands


def test_image_gate_runs_unmounted_and_offline_including_stress(tmp_path, monkeypatch):
    runner = DockerIntegrationRunner(log_dir=tmp_path, include_stress=True)
    commands = _fake_gate_process(monkeypatch, runner)
    assert runner.run_integration() == 0
    runs = [cmd for cmd in commands if cmd[:2] == ["docker", "run"]]
    assert len(runs) == 9
    for cmd in runs:
        assert cmd[cmd.index("--network") + 1] == "none"
        assert not any("/workspace" in arg for arg in cmd)
    for harness in ("seed_modlist.py", "scenario_gui_agent.py", "benchmark_stress.py"):
        assert any(f"/opt/dmm-support/docker/scenarios/{harness}" in cmd for cmd in runs)
    assert any(cmd[-1] == "test" for cmd in runs)
    assert any(r.name.endswith("GUI Readiness") and r.status == "passed" for r in runner.results)


@pytest.mark.parametrize("crash,corrupt", [(True, False), (False, True)])
def test_lifecycle_failures_have_explicit_failed_summary_steps(
    tmp_path, monkeypatch, crash, corrupt
):
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    commands = _fake_gate_process(monkeypatch, runner, crash=crash, corrupt_credentials=corrupt)
    assert runner.run_integration() == 1
    summary = json.loads((tmp_path / "integration_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["failed_count"] == 1
    failure = next(step for step in summary["steps"] if step["status"] == "failed")
    assert failure["name"] == (
        "Scenario Lifecycle: GUI Readiness" if crash else "Post-Lifecycle Credential Preservation"
    )
    if crash:
        inspections = [cmd for cmd in commands if cmd[1] == "inspect" and "Running" in cmd[3]]
        assert len(inspections) == 1
        assert "exited" in failure["details"]
    assert not runner.active_containers


@pytest.mark.parametrize("failure", ["timeout", "daemon-error"])
def test_failed_container_removal_is_retried_at_final_cleanup(tmp_path, monkeypatch, failure):
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    calls = []

    def docker(cmd, *, timeout, **kwargs):
        assert 0 < timeout <= 30
        calls.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, timeout)
        assert cmd[1:3] == ["rm", "-f"]
        assert timeout > 10  # Allow the daemon's initial kill deadline and fallback.
        if len(calls) == 2:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, timeout)
            return subprocess.CompletedProcess(cmd, 1, "", "daemon unavailable")
        return subprocess.CompletedProcess(
            cmd, 1, "", f"Error response from daemon: No such container: {cmd[-1]}"
        )

    monkeypatch.setattr(subprocess, "run", docker)
    code, _ = runner._run_cmd(
        "Timed out", ["docker", "run", "--rm", "test-image"], "timeout.log", timeout_s=2
    )
    assert code != 0
    [name] = runner.active_containers

    runner._terminate_active_containers()

    assert [cmd[-1] for cmd in calls if cmd[1] == "rm"] == [name, name]
    assert not runner.active_containers


@pytest.mark.parametrize("during", ["ipc-inspect", "ipc-logs", "exit-inspect"])
def test_teardown_docker_probes_use_deadlines_and_cleanup_owned_container(
    tmp_path, monkeypatch, during
):
    runner = DockerIntegrationRunner(log_dir=tmp_path)
    name = "owned-gui-container"
    runner.owned_containers.add(name)
    runner.active_containers.add(name)
    calls = []

    def docker(cmd, *, timeout, **kwargs):
        calls.append(cmd[1])
        assert cmd[-1] == name
        if cmd[1] == "rm":
            assert 10 < timeout <= 30
            return subprocess.CompletedProcess(cmd, 0, name, "")
        assert 0 < timeout <= 0.5
        if during == "ipc-logs" and cmd[1] == "inspect":
            return subprocess.CompletedProcess(cmd, 0, "false", "")
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(subprocess, "run", docker)
    if during == "exit-inspect":
        monkeypatch.setattr(runner, "_send_gui_command", lambda *args, **kwargs: (0, "ok"))

    assert not runner._teardown_gui_application("Teardown", tmp_path, name, timeout_s=0.5)
    assert calls == (["inspect", "logs", "rm"] if during == "ipc-logs" else ["inspect", "rm"])
    assert not runner.active_containers
    [result] = runner.results
    assert result.status == "failed"
    assert "timed out" in result.details
    if during == "exit-inspect":
        assert "failed to exit naturally within" in result.details
        assert "forced removal required" in result.details
        assert "TEARDOWN TIMEOUT" in Path(result.log_file).read_text()
