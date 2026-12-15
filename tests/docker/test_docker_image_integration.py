"""Contract and integration test for bounded Docker image execution."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from scripts.docker_integration import DockerIntegrationRunner

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


IMAGE = os.environ.get("DMM_DOCKER_IMAGE", "")
UID_IMAGE = os.environ.get("DMM_DOCKER_UID_IMAGE", "")


def _docker_run(*args, **kwargs):
    """Bound direct Docker calls as well as the integration runner's own calls."""
    kwargs.setdefault("timeout", 120)
    command = list(args[0])
    container_name = None
    if command[:2] == ["docker", "run"]:
        if "--name" in command:
            container_name = command[command.index("--name") + 1]
        else:
            container_name = f"dmm-image-test-{uuid.uuid4().hex}"
            command[2:2] = ["--name", container_name]
    try:
        return subprocess.run(command, *args[1:], **kwargs)
    except subprocess.TimeoutExpired:
        if container_name:
            subprocess.run(
                ["docker", "rm", "-f", container_name], capture_output=True, timeout=30, check=False
            )
        raise


@pytest.fixture(scope="module", autouse=True)
def required_images():
    """Explicit image selection fails closed; pytest never builds or skips prerequisites."""
    assert IMAGE and UID_IMAGE, (
        "Set DMM_DOCKER_IMAGE and DMM_DOCKER_UID_IMAGE after explicit build setup"
    )
    assert shutil.which("docker"), "Docker executable required"
    assert _docker_run(["docker", "info"], capture_output=True, timeout=15).returncode == 0
    for image in (IMAGE, UID_IMAGE):
        assert (
            _docker_run(["docker", "image", "inspect", image], capture_output=True).returncode == 0
        ), image


def test_docker_integration_gate_passes_cleanly(tmp_path: Path) -> None:
    """Bounded Docker image integration passes across fresh and reused scratch state."""

    log_dir = tmp_path / "integration_logs"
    runner = DockerIntegrationRunner(
        image=IMAGE,
        log_dir=log_dir,
        include_stress=False,  # Keep routine correctness separate from opt-in stress
    )

    exit_code = runner.run_integration()
    assert exit_code == 0, f"Docker integration gate failed. Logs at: {log_dir}"

    summary_file = log_dir / "integration_summary.json"
    assert summary_file.is_file(), "integration_summary.json was not generated"

    # Verify log retention for all executed steps across the full running application lifecycle
    assert (log_dir / "01_offline_warm_startup.log").is_file()
    assert (log_dir / "02_fresh_scratch_smoke.log").is_file()
    assert (log_dir / "03_scenario_seed.log").is_file()
    assert (log_dir / "04_scenario_gui_launch.log").is_file()
    assert (log_dir / "05_scenario_covers.log").is_file()
    assert (log_dir / "06_scenario_port_fallback.log").is_file()
    assert (log_dir / "07_scenario_phase.log").is_file()
    assert (log_dir / "08_scenario_update_detection.log").is_file()
    assert (log_dir / "09_scenario_download_install.log").is_file()
    assert (log_dir / "10_scenario_switch_seed.log").is_file()
    assert (log_dir / "11_scenario_switch_verify.log").is_file()
    assert (log_dir / "12_scenario_reset.log").is_file()
    assert (log_dir / "13_scenario_reset_verify.log").is_file()
    assert (log_dir / "14_scenario_gui_teardown.log").is_file()
    assert (log_dir / "15_reused_scratch_warm_cli.log").is_file()

    # Verify observable outcomes inside log outputs
    import json

    covers_log = json.loads((log_dir / "05_scenario_covers.log").read_text(encoding="utf-8"))
    assert covers_log["status"] == "ok"
    assert covers_log["details"]["width"] > 0
    assert covers_log["details"]["texture_width"] > 0

    port_log = json.loads((log_dir / "06_scenario_port_fallback.log").read_text(encoding="utf-8"))
    assert port_log["status"] == "ok"
    assert port_log["details"]["fallback_port"] != 8765

    update_log_path = log_dir / "08_scenario_update_detection.log"
    update_log = json.loads(update_log_path.read_text(encoding="utf-8"))
    assert update_log["status"] == "ok"
    assert update_log["details"]["is_outdated"] is True
    assert update_log["details"]["update_file_id"] == "1002"

    install_log_path = log_dir / "09_scenario_download_install.log"
    install_log = json.loads(install_log_path.read_text(encoding="utf-8"))
    assert install_log["status"] == "ok"
    assert install_log["details"]["status"] == "Enabled"
    assert Path(install_log["details"]["deployed_file"]).name.endswith(".archive")

    switch_log = json.loads((log_dir / "11_scenario_switch_verify.log").read_text(encoding="utf-8"))
    assert switch_log["status"] == "ok"
    assert switch_log["details"]["status_code"] == 200

    reset_log = json.loads((log_dir / "13_scenario_reset_verify.log").read_text(encoding="utf-8"))
    assert reset_log["status"] == "ok"
    assert reset_log["details"]["reset_verified"] is True


def test_offline_mounted_source_behavior_and_provenance(tmp_path: Path) -> None:
    """Offline mounted-source startup executes mounted changes without silent fallback."""

    ws_dir = tmp_path / "workspace"
    scratch_home = tmp_path / "scratch_home"
    scratch_home.mkdir(mode=0o777)
    scratch_home.chmod(0o777)

    # Copy minimal project structure needed for editable install
    shutil.copytree(REPO_ROOT / "src", ws_dir / "src")
    shutil.copy2(REPO_ROOT / "pyproject.toml", ws_dir / "pyproject.toml")
    shutil.copy2(REPO_ROOT / "uv.lock", ws_dir / "uv.lock")
    shutil.copy2(REPO_ROOT / "README.md", ws_dir / "README.md")
    shutil.copy2(REPO_ROOT / "LICENSE", ws_dir / "LICENSE")
    shutil.copytree(REPO_ROOT / "docker" / "scenarios", ws_dir / "docker" / "scenarios")

    # Inject recognizable mounted-source changes
    metadata = ws_dir / "pyproject.toml"
    sentinel_version = "9999.0.0+offline.provenance.test"
    content, replacements = re.subn(
        r'(?m)^version = "[^"]+"$',
        f'version = "{sentinel_version}"',
        metadata.read_text(encoding="utf-8"),
        count=1,
    )
    assert replacements == 1
    metadata.write_text(content, encoding="utf-8")

    init_file = ws_dir / "src" / "dunamodmanager" / "__init__.py"
    init_content = init_file.read_text(encoding="utf-8")
    init_file.write_text(
        init_content + '\nPROVENANCE_MARKER = "RECOGNIZABLE_MOUNTED_PROVENANCE_PASS"\n',
        encoding="utf-8",
    )

    probe_script = (
        'python3 -c "'
        "import dunamodmanager; "
        "print('PROVENANCE_FILE=' + str(dunamodmanager.__file__)); "
        "print('PROVENANCE_MARKER=' + getattr(dunamodmanager, 'PROVENANCE_MARKER', '')); "
        '" && dmm --version'
    )

    for step_label in ["fresh_scratch_home", "reused_scratch_home"]:
        cmd = [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "-v",
            f"{ws_dir}:/workspace/dunamodmanager:ro",
            "-v",
            f"{scratch_home}:/home/dev",
            IMAGE,
            "bash",
            "-c",
            probe_script,
        ]
        result = _docker_run(cmd, capture_output=True, text=True, check=False)
        assert result.returncode == 0, (
            f"Step {step_label} failed:\n{result.stderr}\n{result.stdout}"
        )

        # 1. Verify imported source location
        expected_import = "PROVENANCE_FILE=/workspace/dunamodmanager/src/dunamodmanager/__init__.py"
        assert expected_import in result.stdout
        assert "PROVENANCE_MARKER=RECOGNIZABLE_MOUNTED_PROVENANCE_PASS" in result.stdout

        # 2. Verify executed behavior (sentinel version executed by CLI)
        assert f"dunamodmanager {sentinel_version}" in result.stdout


def test_docker_timeout_cleans_up_owned_container_preserving_unowned(tmp_path: Path) -> None:
    """Timeout stops and removes owned container in Docker daemon,
    leaving unowned containers untouched.
    """

    unowned_name = f"dmm-unowned-sentinel-{int(time.time() * 1000) % 1000000}"
    # Start an unowned background container
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            unowned_name,
            "--network",
            "none",
            IMAGE,
            "sleep",
            "120",
        ],
        capture_output=True,
        check=True,
    )

    try:
        log_dir = tmp_path / "timeout_logs"
        runner = DockerIntegrationRunner(
            image=IMAGE,
            log_dir=log_dir,
        )

        owned_name = f"{runner.session_id}-intentional-timeout"
        code, out = runner._run_cmd(
            "Intentional Timeout Step",
            [
                "docker",
                "run",
                "--rm",
                "--name",
                owned_name,
                "--network",
                "none",
                IMAGE,
                "sleep",
                "1",
            ],
            "timeout.log",
            timeout_s=0.2,
        )

        assert code == -1
        assert "Command timed out" in out

        # Verify owned container is NOT running in Docker daemon
        inspect_owned = _docker_run(
            ["docker", "inspect", "--format", "{{.State.Running}}", owned_name],
            capture_output=True,
            text=True,
            check=False,
        )
        assert inspect_owned.returncode != 0 or inspect_owned.stdout.strip() != "true"

        # Verify UNOWNED container IS still running in Docker daemon
        inspect_unowned = _docker_run(
            ["docker", "inspect", "--format", "{{.State.Running}}", unowned_name],
            capture_output=True,
            text=True,
            check=False,
        )
        assert inspect_unowned.returncode == 0
        assert inspect_unowned.stdout.strip() == "true"

    finally:
        _docker_run(["docker", "rm", "-f", unowned_name], capture_output=True, check=False)


def test_docker_integration_gate_differing_uid(tmp_path: Path) -> None:
    """Integration runner succeeds when container image UID differs from host UID."""

    uid_image = UID_IMAGE

    log_dir = tmp_path / "differing_uid_logs"
    runner = DockerIntegrationRunner(
        image=uid_image,
        log_dir=log_dir,
        include_stress=False,
        include_scenario=False,
    )

    exit_code = runner.run_integration()
    assert exit_code == 0, f"Integration runner failed for differing UID image. Logs: {log_dir}"

    summary_file = log_dir / "integration_summary.json"
    assert summary_file.is_file()
    import json

    summary = json.loads(summary_file.read_text(encoding="utf-8"))
    assert summary["status"] == "passed"
    assert summary["failed_count"] == 0
    assert summary["image"] == uid_image


def test_docker_teardown_rejected_command_fails_gate_and_cleans_up(tmp_path: Path) -> None:
    """Real container teardown fails and cleans up when application rejects teardown command."""

    runner = DockerIntegrationRunner(
        image=IMAGE,
        log_dir=tmp_path / "rejected_logs",
    )
    app_container = f"{runner.session_id}-real-rejected"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    # Launch real container in background
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            app_container,
            "--network",
            "none",
            IMAGE,
            "sleep",
            "30",
        ],
        capture_output=True,
        check=True,
    )

    try:
        # Simulate rejected teardown response from IPC
        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir(parents=True, exist_ok=True)
        runner._send_gui_command = lambda *args, **kwargs: (
            1,
            json.dumps({"status": "error", "error": "Teardown command rejected by application"}),
        )

        ok = runner._teardown_gui_application(
            "Scenario Lifecycle: Clean Application Teardown",
            ipc_dir,
            app_container,
        )
        assert ok is False
        assert len(runner.results) == 1
        res = runner.results[0]
        assert res.status == "failed"
        assert "rejected or failed" in res.details

        # Verify container was forcibly removed from Docker daemon
        insp = _docker_run(
            ["docker", "inspect", app_container],
            capture_output=True,
            check=False,
        )
        assert insp.returncode != 0, f"Container {app_container} was not removed from Docker daemon"
        assert app_container not in runner.active_containers
    finally:
        _docker_run(["docker", "rm", "-f", app_container], capture_output=True, check=False)


def test_docker_teardown_hung_container_fails_gate_and_forces_removal(tmp_path: Path) -> None:
    """Real container teardown fails and forces removal when container hangs without exiting."""

    runner = DockerIntegrationRunner(
        image=IMAGE,
        log_dir=tmp_path / "hung_logs",
    )
    runner.teardown_timeout_s = 0.5  # Fast timeout for test
    app_container = f"{runner.session_id}-real-hung"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    # Launch real container that stays alive (sleep 30)
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            app_container,
            "--network",
            "none",
            IMAGE,
            "sleep",
            "30",
        ],
        capture_output=True,
        check=True,
    )

    try:
        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir(parents=True, exist_ok=True)
        # Mock acknowledging teardown without actually quitting
        runner._send_gui_command = lambda *args, **kwargs: (
            0,
            json.dumps({"status": "ok", "details": {"quitting": True}}),
        )

        ok = runner._teardown_gui_application(
            "Scenario Lifecycle: Clean Application Teardown",
            ipc_dir,
            app_container,
        )
        assert ok is False
        assert len(runner.results) == 1
        res = runner.results[0]
        assert res.status == "failed"
        assert "failed to exit naturally within" in res.details
        assert "forced removal required" in res.details

        # Verify live container was forcibly removed from Docker daemon
        insp = _docker_run(
            ["docker", "inspect", app_container],
            capture_output=True,
            check=False,
        )
        assert insp.returncode != 0, f"Container {app_container} was not removed from Docker daemon"
        assert app_container not in runner.active_containers
    finally:
        _docker_run(["docker", "rm", "-f", app_container], capture_output=True, check=False)


def test_docker_teardown_nonzero_exit_fails_gate_and_cleans_up(tmp_path: Path) -> None:
    """Real teardown fails and cleans up when application container exits with nonzero status."""

    runner = DockerIntegrationRunner(
        image=IMAGE,
        log_dir=tmp_path / "nonzero_logs",
    )
    runner.teardown_timeout_s = 5.0
    app_container = f"{runner.session_id}-real-nonzero"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    # Launch real container that exits naturally with status 42 after brief delay
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            app_container,
            "--network",
            "none",
            IMAGE,
            "sh",
            "-c",
            "sleep 0.1 && exit 42",
        ],
        capture_output=True,
        check=True,
    )

    try:
        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir(parents=True, exist_ok=True)
        runner._send_gui_command = lambda *args, **kwargs: (
            0,
            json.dumps({"status": "ok", "details": {"quitting": True}}),
        )

        ok = runner._teardown_gui_application(
            "Scenario Lifecycle: Clean Application Teardown",
            ipc_dir,
            app_container,
        )
        assert ok is False
        assert len(runner.results) == 1
        res = runner.results[0]
        assert res.status == "failed"
        assert "non-zero status 42" in res.details

        # Verify exited container was removed from Docker daemon
        insp = _docker_run(
            ["docker", "inspect", app_container],
            capture_output=True,
            check=False,
        )
        assert insp.returncode != 0, f"Container {app_container} was not removed from Docker daemon"
        assert app_container not in runner.active_containers
    finally:
        _docker_run(["docker", "rm", "-f", app_container], capture_output=True, check=False)


def test_docker_teardown_normal_shutdown_passes_and_cleans_up(tmp_path: Path) -> None:
    """Real teardown passes and cleans up when container exits naturally with status 0."""

    runner = DockerIntegrationRunner(
        image=IMAGE,
        log_dir=tmp_path / "normal_logs",
    )
    runner.teardown_timeout_s = 5.0
    app_container = f"{runner.session_id}-real-normal"
    runner.owned_containers.add(app_container)
    runner.active_containers.add(app_container)

    # Launch real container that exits naturally with status 0 after brief delay
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            app_container,
            "--network",
            "none",
            IMAGE,
            "sh",
            "-c",
            "sleep 0.1 && exit 0",
        ],
        capture_output=True,
        check=True,
    )

    try:
        ipc_dir = tmp_path / "ipc"
        ipc_dir.mkdir(parents=True, exist_ok=True)
        runner._send_gui_command = lambda *args, **kwargs: (
            0,
            json.dumps({"status": "ok", "details": {"quitting": True}}),
        )

        ok = runner._teardown_gui_application(
            "Scenario Lifecycle: Clean Application Teardown",
            ipc_dir,
            app_container,
        )
        assert ok is True
        assert len(runner.results) == 1
        res = runner.results[0]
        assert res.status == "passed"
        assert "cleanly with status 0" in res.details

        # Verify exited container was removed from Docker daemon
        insp = _docker_run(
            ["docker", "inspect", app_container],
            capture_output=True,
            check=False,
        )
        assert insp.returncode != 0, f"Container {app_container} was not removed from Docker daemon"
        assert app_container not in runner.active_containers
    finally:
        _docker_run(["docker", "rm", "-f", app_container], capture_output=True, check=False)


def test_baked_support_imports_image_package_without_workspace(tmp_path: Path) -> None:
    """Every baked harness can import dependencies without resolving host application source."""
    probe = """
import runpy
import sys
from pathlib import Path
import dunamodmanager
assert Path(dunamodmanager.__file__).is_relative_to('/opt/venv')
assert not Path('/workspace/dunamodmanager/pyproject.toml').exists()
for name in ('seed_modlist.py', 'scenario_gui_agent.py', 'benchmark_stress.py'):
    runpy.run_path('/opt/dmm-support/docker/scenarios/' + name, run_name='import_probe')
assert Path(sys.modules['dunamodmanager'].__file__).is_relative_to('/opt/venv')
from scripts.test_display import headless_display
assert callable(headless_display)
print('BAKED_PACKAGE_VERIFIED')
"""
    result = _docker_run(
        ["docker", "run", "--rm", "--network", "none", IMAGE, "python3", "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "BAKED_PACKAGE_VERIFIED" in result.stdout


def test_real_result_published_between_poll_and_container_inspection(tmp_path, monkeypatch):
    """A real agent publishes and exits in the precise initial-poll/inspect window."""
    runner = DockerIntegrationRunner(image=IMAGE, log_dir=tmp_path / "logs")
    ipc = tmp_path / "ipc"
    ipc.mkdir(mode=0o777)
    ipc.chmod(0o777)
    name = f"{runner.session_id}-race"
    agent = """
import json
import threading
from pathlib import Path
ipc = Path('/ipc')
ready = threading.Event()
while not (ipc / 'release').exists():
    ready.wait(0.005)
cmd = json.loads((ipc / 'command.json').read_text())
pending = ipc / 'result.tmp'
pending.write_text(json.dumps({'id': cmd['id'], 'status': 'ok'}))
pending.replace(ipc / 'result.json')
"""
    _docker_run(
        [
            "docker",
            "run",
            "-d",
            "--network",
            "none",
            "--name",
            name,
            "-v",
            f"{ipc}:/ipc",
            "--entrypoint",
            "/opt/venv/bin/python",
            IMAGE,
            "-c",
            agent,
        ],
        capture_output=True,
        check=True,
    )
    runner.owned_containers.add(name)
    runner.active_containers.add(name)
    original_run = subprocess.run
    released = False

    def release_before_inspect(command, **kwargs):
        nonlocal released
        if command[:3] == ["docker", "inspect", "--format"] and command[-1] == name:
            if not released:
                released = True
                assert not (ipc / "result.json").exists()
                (ipc / "release").touch()
                waited = original_run(
                    ["docker", "wait", name], capture_output=True, text=True, timeout=15
                )
                assert waited.returncode == 0 and waited.stdout.strip() == "0"
                assert (ipc / "result.json").is_file()
        return original_run(command, **kwargs)

    monkeypatch.setattr(subprocess, "run", release_before_inspect)
    try:
        assert runner._teardown_gui_application("Racing Teardown", ipc, name)
        assert released
        assert runner.results[0].status == "passed"
        assert not runner.active_containers
    finally:
        runner._terminate_active_containers()


def test_real_early_gui_crash_records_readiness_failure(tmp_path, monkeypatch):
    """Run real readiness inspection against a GUI process that exited before status publication."""
    from scripts.docker_integration import StepResult

    runner = DockerIntegrationRunner(image=IMAGE, log_dir=tmp_path / "logs")
    monkeypatch.setattr(runner, "check_docker_daemon", lambda: True)
    monkeypatch.setattr(runner, "check_image_available", lambda: True)
    real_run_cmd = runner._run_cmd

    def run_until_crash(step, command, log_name, **kwargs):
        if any("scenario_gui_agent.py" in arg for arg in command):
            name = command[command.index("--name") + 1]
            code, out = real_run_cmd(
                step,
                [
                    "docker",
                    "run",
                    "-d",
                    "--network",
                    "none",
                    "--name",
                    name,
                    "--entrypoint",
                    "/opt/venv/bin/python",
                    IMAGE,
                    "-c",
                    "import sys; sys.stderr.write('early GUI crash\\n'); sys.exit(1)",
                ],
                log_name,
                **kwargs,
            )
            assert code == 0, out
            waited = _docker_run(["docker", "wait", name], capture_output=True, text=True)
            assert waited.returncode == 0 and waited.stdout.strip() == "1"
            return code, out
        runner.results.append(StepResult(step, "passed", 0.0, "", "Setup stub"))
        return 0, "usage: dmm; successfully seeded"

    monkeypatch.setattr(runner, "_run_cmd", run_until_crash)
    assert runner.run_integration() == 1
    summary = json.loads((runner.log_dir / "integration_summary.json").read_text())
    assert summary["status"] == "failed"
    assert summary["failed_count"] == 1
    failure = next(step for step in summary["steps"] if step["status"] == "failed")
    assert failure["name"] == "Scenario Lifecycle: GUI Readiness"
    assert "exited" in failure["details"]
    assert "early GUI crash" in Path(failure["log_file"]).read_text()
    assert not runner.active_containers


@pytest.mark.parametrize("delivery", ["docker-stop", "in-container"])
def test_broadway_docker_stop_runs_cleanup_without_sigkill(delivery) -> None:
    """Docker SIGTERM reaches PID 1's trap while a real GUI owns a private bus."""
    name = f"dmm-display-stop-{uuid.uuid4().hex}"
    try:
        _docker_run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                "none",
                "-e",
                "GDK_BACKEND=broadway",
                "-e",
                "DMM_DEV_FAKE_API=0",
                IMAGE,
                "gui",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        # Wait on observable process/socket readiness inside this scratch container.
        probe = """
import socket
import threading
import time
from pathlib import Path
from dunamodmanager.core.constants.app import APP_ID
end = time.monotonic() + 20
while time.monotonic() < end:
    commands = []
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            commands.append(path.read_bytes().split(b'\\0'))
        except FileNotFoundError:
            continue
    if any(args[0] == APP_ID.encode() for args in commands):
        try:
            with socket.create_connection(('127.0.0.1', 8085), timeout=1):
                print('GUI_PROCESS_AND_BROADWAY_READY')
                break
        except OSError:
            pass
    threading.Event().wait(0.02)
else:
    raise RuntimeError('GUI/Broadway failed to become ready')
"""
        ready = _docker_run(
            ["docker", "exec", name, "python3", "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert ready.returncode == 0, ready.stdout + ready.stderr
        command = (
            ["docker", "stop", "-t", "5", name]
            if delivery == "docker-stop"
            else ["docker", "exec", name, "kill", "-TERM", "1"]
        )
        stopped = _docker_run(command, capture_output=True, text=True, timeout=15)
        assert stopped.returncode == 0, stopped.stderr
        _docker_run(["docker", "wait", name], capture_output=True, check=True, timeout=15)
        state = _docker_run(
            ["docker", "inspect", "--format", "{{.State.ExitCode}} {{.State.OOMKilled}}", name],
            capture_output=True,
            text=True,
            check=True,
        )
        logs = _docker_run(
            ["docker", "logs", name],
            capture_output=True,
            text=True,
            check=True,
        )
        assert state.stdout.strip() == "143 false", logs.stdout + logs.stderr
        assert "Stopping Broadway daemon" in logs.stdout
        assert "Traceback" not in logs.stderr
    finally:
        _docker_run(["docker", "rm", "-f", name], capture_output=True, check=False)
