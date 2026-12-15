#!/usr/bin/env python3
"""Bounded Docker development environment integration runner.

Exercises the actual built image and entrypoint lifecycle across fresh and
reused scratch states, verifying:
  1. Offline warm startup (--network none)
  2. Isolated smoke test suite execution
  3. Preexisting development credential preservation
  4. Routine scenario lifecycle (seed -> phase shift -> GUI start -> reset)
  5. Reused scratch state persistence and stability
  6. Strict container isolation and ephemeral scratch cleanup

Keeps routine correctness coverage fast and bounded (<30s), separate from
opt-in high-scale stress benchmarks.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
# Leave time for Docker's fallback kill and final removal after the first signal.
_DOCKER_REMOVE_TIMEOUT = 30.0

logger = logging.getLogger("docker_integration")


@dataclass
class StepResult:
    name: str
    status: str  # "passed", "failed", "skipped"
    duration_s: float
    log_file: str
    details: str = ""


class DockerIntegrationRunner:
    def __init__(
        self,
        image: str = "dunamodmanager-dev:latest",
        log_dir: Path | None = None,
        include_stress: bool = False,
        include_scenario: bool = True,
        scale_count: int = 50,
        keep_scratch: bool = False,
    ) -> None:
        self.image = image
        self.log_dir = log_dir or (REPO_ROOT / ".pytest_cache" / "qa" / "docker_integration")
        self.include_stress = include_stress
        self.include_scenario = include_scenario
        self.scale_count = scale_count
        self.keep_scratch = keep_scratch
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.results: list[StepResult] = []

        self.session_id: str = f"dmm-int-{os.getpid()}-{int(time.time() * 1000) % 10000000}"
        self._step_counter: int = 0
        self.owned_containers: set[str] = set()
        self.active_containers: set[str] = set()
        self.image_uid: int | None = None
        self.image_gid: int | None = None
        self.teardown_timeout_s: float = 10.0

    def _record_or_update_result(self, result: StepResult) -> None:
        """Record a step result, replacing any existing entry with the same name."""
        for idx, existing in enumerate(self.results):
            if existing.name == result.name:
                self.results[idx] = result
                return
        self.results.append(result)

    def _terminate_container(self, container_name: str) -> bool:
        """Terminate and remove a single owned container from Docker daemon."""
        if container_name not in self.owned_containers:
            logger.warning("Refusing to remove unowned container: %s", container_name)
            return False
        try:
            removed = subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=_DOCKER_REMOVE_TIMEOUT,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Failed removing container %s: %s", container_name, exc)
            return False
        if removed.returncode != 0 and not removed.stderr.strip().endswith(
            f"No such container: {container_name}"
        ):
            logger.warning(
                "Failed removing container %s: %s", container_name, removed.stderr.strip()
            )
            return False
        self.active_containers.discard(container_name)
        return True

    def _terminate_active_containers(self) -> None:
        """Forcibly terminate and remove all currently active owned containers."""
        for name in list(self.active_containers):
            self._terminate_container(name)

    def get_image_uid_gid(self) -> tuple[int, int]:
        """Detect the numeric UID and GID of the default user inside the container image."""
        if self.image_uid is not None and self.image_gid is not None:
            return self.image_uid, self.image_gid

        container_name = f"{self.session_id}-probe-uid"
        self.owned_containers.add(container_name)
        self.active_containers.add(container_name)
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "run",
                    "--network",
                    "none",
                    "--rm",
                    "--name",
                    container_name,
                    "--entrypoint",
                    "/bin/sh",
                    self.image,
                    "-c",
                    "id -u && id -g",
                ],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            if proc.returncode == 0:
                parts = proc.stdout.strip().split()
                if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                    self.image_uid = int(parts[0])
                    self.image_gid = int(parts[1])
                    return self.image_uid, self.image_gid
        except Exception as exc:
            logger.debug("Failed probing container UID/GID via container: %s", exc)
        finally:
            self._terminate_container(container_name)

        # Fallback to host UID/GID
        self.image_uid = os.getuid()
        self.image_gid = os.getgid()
        return self.image_uid, self.image_gid

    def _reconcile_scratch_ownership(
        self, scratch_dir: Path, target_uid: int, target_gid: int
    ) -> None:
        """Reconcile scratch directory ownership and permissions so target user can access it."""
        if not scratch_dir.exists():
            return

        try:
            os.chmod(scratch_dir, 0o777)
        except OSError:
            pass

        host_uid = os.getuid()
        host_gid = os.getgid()
        if target_uid == host_uid and target_gid == host_gid:
            needs_chown = False
            try:
                if scratch_dir.stat().st_uid != host_uid:
                    needs_chown = True
                else:
                    for root, dirs, files in os.walk(scratch_dir):
                        for d in dirs:
                            if (Path(root) / d).stat().st_uid != host_uid:
                                needs_chown = True
                                break
                        for f in files:
                            if (Path(root) / f).stat().st_uid != host_uid:
                                needs_chown = True
                                break
                        if needs_chown:
                            break
            except OSError:
                needs_chown = True

            if not needs_chown:
                return

        container_name = f"{self.session_id}-chown"
        self.owned_containers.add(container_name)
        self.active_containers.add(container_name)
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "--network",
                    "none",
                    "--rm",
                    "--name",
                    container_name,
                    "--user",
                    "0:0",
                    "-v",
                    f"{scratch_dir}:/scratch",
                    "--entrypoint",
                    "/bin/sh",
                    self.image,
                    "-c",
                    f"chown -R {target_uid}:{target_gid} /scratch && chmod 0777 /scratch",
                ],
                capture_output=True,
                timeout=20.0,
                check=False,
            )
        except Exception as exc:
            logger.debug("Failed reconciling scratch ownership via container: %s", exc)
        finally:
            self._terminate_container(container_name)

    def _cleanup_scratch(self, scratch_dir: Path | None) -> None:
        """Clean up ephemeral scratch directory, reconciling permissions if necessary."""
        if scratch_dir is None or not scratch_dir.exists():
            return

        if self.keep_scratch:
            logger.info("Retained scratch directory for inspection: %s", scratch_dir)
            return

        logger.debug("Cleaning up ephemeral scratch directory: %s", scratch_dir)
        try:
            self._reconcile_scratch_ownership(scratch_dir, os.getuid(), os.getgid())
        except Exception:
            pass

        try:
            shutil.rmtree(scratch_dir)
        except Exception as exc:
            logger.warning(
                "Host rmtree encountered error (%s); falling back to container removal", exc
            )
            container_name = f"{self.session_id}-rm-scratch"
            self.owned_containers.add(container_name)
            self.active_containers.add(container_name)
            try:
                subprocess.run(
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "--name",
                        container_name,
                        "--user",
                        "0:0",
                        "-v",
                        f"{scratch_dir}:/scratch",
                        "--entrypoint",
                        "/bin/sh",
                        self.image,
                        "-c",
                        "rm -rf /scratch/* /scratch/.* 2>/dev/null || true",
                    ],
                    capture_output=True,
                    timeout=15.0,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.warning(
                    "Failed removing scratch files in container %s: %s", container_name, exc
                )
            finally:
                self._terminate_container(container_name)
            shutil.rmtree(scratch_dir, ignore_errors=True)

    def _run_cmd(
        self,
        step_name: str,
        cmd: list[str],
        log_filename: str,
        *,
        env: dict[str, str] | None = None,
        timeout_s: float = 120.0,
    ) -> tuple[int, str]:
        """Execute command, record duration, and write complete output to log file."""
        log_path = self.log_dir / log_filename
        t0 = time.perf_counter()

        container_name: str | None = None
        exec_cmd = list(cmd)
        if len(exec_cmd) >= 2 and exec_cmd[0] == "docker" and exec_cmd[1] == "run":
            if "--name" in exec_cmd:
                idx = exec_cmd.index("--name")
                if idx + 1 < len(exec_cmd):
                    container_name = exec_cmd[idx + 1]
            else:
                self._step_counter += 1
                slug = "".join(c if c.isalnum() else "-" for c in step_name.lower())[:30].strip("-")
                container_name = f"{self.session_id}-{self._step_counter}-{slug}"
                exec_cmd = [exec_cmd[0], exec_cmd[1], "--name", container_name] + exec_cmd[2:]

            if container_name:
                self.owned_containers.add(container_name)
                self.active_containers.add(container_name)

        logger.info("%s...", step_name.removeprefix("Scenario Lifecycle: "))
        logger.debug("Command: %s", shlex.join(exec_cmd))

        try:
            proc = subprocess.run(
                exec_cmd,
                env=env,
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            elapsed = time.perf_counter() - t0
            output = proc.stdout + ("\n--- STDERR ---\n" + proc.stderr if proc.stderr else "")
            log_path.write_text(output, encoding="utf-8")

            status = "passed" if proc.returncode == 0 else "failed"
            details = f"Exit code {proc.returncode}" if proc.returncode != 0 else "OK"
            self.results.append(
                StepResult(
                    name=step_name,
                    status=status,
                    duration_s=round(elapsed, 3),
                    log_file=str(log_path),
                    details=details,
                )
            )
            if container_name:
                if proc.returncode != 0:
                    self._terminate_container(container_name)
                elif "--rm" in exec_cmd and "-d" not in exec_cmd and "--detach" not in exec_cmd:
                    self.active_containers.discard(container_name)
            return proc.returncode, output

        except subprocess.TimeoutExpired as exc:
            elapsed = time.perf_counter() - t0
            output = (
                f"Command timed out after {timeout_s}s:\n{exc.stdout or ''}\n{exc.stderr or ''}"
            )
            log_path.write_text(output, encoding="utf-8")
            if container_name:
                self._terminate_container(container_name)
            self.results.append(
                StepResult(
                    name=step_name,
                    status="failed",
                    duration_s=round(elapsed, 3),
                    log_file=str(log_path),
                    details=f"Timed out after {timeout_s}s",
                )
            )
            return -1, output
        except KeyboardInterrupt:
            if container_name:
                self._terminate_container(container_name)
            raise
        except Exception as exc:
            elapsed = time.perf_counter() - t0
            output = f"Execution error: {exc}"
            log_path.write_text(output, encoding="utf-8")
            if container_name:
                self._terminate_container(container_name)
            self.results.append(
                StepResult(
                    name=step_name,
                    status="failed",
                    duration_s=round(elapsed, 3),
                    log_file=str(log_path),
                    details=str(exc),
                )
            )
            return -2, output

    @staticmethod
    def _read_gui_result(res_file: Path, cmd_id: str) -> dict[str, Any] | None:
        try:
            loaded = json.loads(res_file.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return None
        if isinstance(loaded, dict) and loaded.get("id") == cmd_id:
            res_file.unlink(missing_ok=True)
            return loaded
        return None

    def _await_gui_ready(self, ipc_dir: Path, app_container: str) -> bool:
        logger.info("Waiting for the GUI to be ready...")
        t0 = time.perf_counter()
        deadline = t0 + 25.0
        ready = False
        details = "Timed out waiting for GUI readiness"
        while time.perf_counter() < deadline:
            insp = subprocess.run(
                ["docker", "inspect", "--format", "{{.State.Running}}", app_container],
                capture_output=True,
                text=True,
                check=False,
            )
            if insp.returncode != 0 or insp.stdout.strip() != "true":
                details = "Container exited before GUI readiness"
                break
            try:
                st = json.loads((ipc_dir / "status.json").read_text(encoding="utf-8"))
            except OSError, ValueError:
                st = {}
            if isinstance(st, dict) and st.get("state") == "ready":
                ready = True
                details = "GUI application ready"
                break
            time.sleep(0.05)

        log_path = self.log_dir / "04_scenario_gui_readiness.log"
        output = details
        if not ready:
            logs = subprocess.run(
                ["docker", "logs", app_container],
                capture_output=True,
                text=True,
                check=False,
            )
            output += f"\n{logs.stdout}\n{logs.stderr}"
            logger.error("GUI readiness failed: %s", details)
        log_path.write_text(output, encoding="utf-8")
        self.results.append(
            StepResult(
                "Scenario Lifecycle: GUI Readiness",
                "passed" if ready else "failed",
                round(time.perf_counter() - t0, 3),
                str(log_path),
                details,
            )
        )
        return ready

    def _send_gui_command(
        self,
        step_name: str,
        ipc_dir: Path,
        cmd: str,
        log_name: str,
        timeout_s: float = 20.0,
        app_container: str | None = None,
        record_step: bool = True,
        **payload: Any,
    ) -> tuple[int, str]:
        """Send command to running GUI agent via shared IPC directory and await result."""
        t0 = time.perf_counter()
        log_path = self.log_dir / log_name
        if record_step:
            logger.info("%s...", step_name.removeprefix("Scenario Lifecycle: "))

        cmd_id = uuid.uuid4().hex[:8]
        cmd_data = {"cmd": cmd, "id": cmd_id, **payload}

        res_file = ipc_dir / "result.json"
        res_file.unlink(missing_ok=True)

        cmd_file = ipc_dir / "command.json"
        tmp_cmd = ipc_dir / f"command_{cmd_id}.tmp"
        tmp_cmd.write_text(json.dumps(cmd_data), encoding="utf-8")
        try:
            os.chmod(tmp_cmd, 0o666)
        except OSError:
            pass
        tmp_cmd.replace(cmd_file)

        deadline = time.perf_counter() + timeout_s
        result_payload: dict[str, Any] | None = None
        while (remaining := deadline - time.perf_counter()) > 0:
            result_payload = self._read_gui_result(res_file, cmd_id)
            if result_payload is not None:
                break

            if app_container:
                insp = subprocess.run(
                    ["docker", "inspect", "--format", "{{.State.Running}}", app_container],
                    capture_output=True,
                    text=True,
                    timeout=remaining,
                    check=False,
                )
                if insp.returncode != 0 or insp.stdout.strip() != "true":
                    # The agent may publish its final result and exit while inspect runs.
                    # Once stopped it cannot publish another result, so check IPC again.
                    result_payload = self._read_gui_result(res_file, cmd_id)
                    if result_payload is not None:
                        break
                    logs = subprocess.run(
                        ["docker", "logs", app_container],
                        capture_output=True,
                        text=True,
                        timeout=max(0.01, deadline - time.perf_counter()),
                        check=False,
                    )
                    output = (
                        f"Container {app_container} exited unexpectedly during command {cmd}:\n"
                        f"{logs.stdout}\n{logs.stderr}"
                    )
                    elapsed = time.perf_counter() - t0
                    log_path.write_text(output, encoding="utf-8")
                    if record_step:
                        self.results.append(
                            StepResult(
                                name=step_name,
                                status="failed",
                                duration_s=round(elapsed, 3),
                                log_file=str(log_path),
                                details=f"Container exited during {cmd}",
                            )
                        )
                    return 1, output

            time.sleep(0.05)

        elapsed = time.perf_counter() - t0
        if result_payload is None:
            output = f"Timed out waiting for GUI IPC command '{cmd}' after {timeout_s}s"
            log_path.write_text(output, encoding="utf-8")
            if record_step:
                self.results.append(
                    StepResult(
                        name=step_name,
                        status="failed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=f"Command '{cmd}' timed out",
                    )
                )
            return 1, output

        output = json.dumps(result_payload, indent=2)
        log_path.write_text(output, encoding="utf-8")
        if result_payload.get("status") == "ok":
            if record_step:
                self.results.append(
                    StepResult(
                        name=step_name,
                        status="passed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=f"Command '{cmd}' passed",
                    )
                )
            return 0, output
        else:
            err = result_payload.get("error", "Unknown error")
            if record_step:
                self.results.append(
                    StepResult(
                        name=step_name,
                        status="failed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=f"Command '{cmd}' error: {err}",
                    )
                )
            return 1, output

    def _teardown_gui_application(
        self,
        step_name: str,
        ipc_dir: Path,
        app_container: str,
        log_name: str = "14_scenario_gui_teardown.log",
        timeout_s: float | None = None,
    ) -> bool:
        """Perform clean application teardown, verifying command result, natural exit, and exit code 0."""
        t0 = time.perf_counter()
        log_path = self.log_dir / log_name
        stop_timeout = timeout_s if timeout_s is not None else self.teardown_timeout_s
        logger.info("%s...", step_name.removeprefix("Scenario Lifecycle: "))

        try:
            # Send teardown command via IPC
            code, out = self._send_gui_command(
                step_name,
                ipc_dir,
                "teardown",
                log_name,
                app_container=app_container,
                timeout_s=stop_timeout,
                record_step=False,
            )

            if code != 0:
                logger.error("[FAIL] Application teardown command rejected or failed: %s", out)
                self._terminate_container(app_container)
                elapsed = time.perf_counter() - t0
                details = f"Command 'teardown' rejected or failed: {out.strip()}"
                self._record_or_update_result(
                    StepResult(
                        name=step_name,
                        status="failed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=details,
                    )
                )
                return False

            # Await natural container exit within deadline
            natural_exit = False
            app_exit_code: int | None = None
            stop_deadline = time.perf_counter() + stop_timeout

            while (remaining := stop_deadline - time.perf_counter()) > 0:
                try:
                    insp = subprocess.run(
                        [
                            "docker",
                            "inspect",
                            "--format",
                            "{{.State.Running}} {{.State.ExitCode}}",
                            app_container,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=remaining,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    # The inspection shares the natural-exit deadline.
                    break
                if insp.returncode == 0:
                    parts = insp.stdout.strip().split()
                    if len(parts) >= 2:
                        is_running = parts[0].lower() == "true"
                        if not is_running:
                            natural_exit = True
                            try:
                                app_exit_code = int(parts[1])
                            except ValueError:
                                app_exit_code = -1
                            break
                else:
                    logger.warning(
                        "Docker inspect returned non-zero (%d) on %s during teardown: %s",
                        insp.returncode,
                        app_container,
                        insp.stderr.strip(),
                    )
                    break
                time.sleep(0.05)

            elapsed = time.perf_counter() - t0

            if not natural_exit:
                logger.error(
                    "[FAIL] Application container %s failed to exit naturally within %.1fs; forced removal required",
                    app_container,
                    stop_timeout,
                )
                self._terminate_container(app_container)
                details = (
                    f"Application container failed to exit naturally within {stop_timeout:.1f}s deadline "
                    "(exit wait timed out; forced removal required)"
                )
                self._record_or_update_result(
                    StepResult(
                        name=step_name,
                        status="failed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=details,
                    )
                )
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(f"\n--- TEARDOWN TIMEOUT ---\n{details}\n")
                except OSError:
                    pass
                return False

            # Verify application exit status
            if app_exit_code != 0:
                logger.error(
                    "[FAIL] Application container %s exited with non-zero status %s",
                    app_container,
                    app_exit_code,
                )
                self._terminate_container(app_container)
                details = f"Application container exited with non-zero status {app_exit_code}"
                self._record_or_update_result(
                    StepResult(
                        name=step_name,
                        status="failed",
                        duration_s=round(elapsed, 3),
                        log_file=str(log_path),
                        details=details,
                    )
                )
                try:
                    with open(log_path, "a", encoding="utf-8") as f:
                        f.write(f"\n--- NONZERO EXIT CODE ---\n{details}\n")
                except OSError:
                    pass
                return False

            # Clean exit verified — remove exited container cleanly
            removed = self._terminate_container(app_container)
            details = (
                "Application container exited cleanly with status 0"
                if removed
                else f"Application exited cleanly, but Docker could not remove {app_container}"
            )
            self._record_or_update_result(
                StepResult(
                    name=step_name,
                    status="passed" if removed else "failed",
                    duration_s=round(elapsed, 3),
                    log_file=str(log_path),
                    details=details,
                )
            )
            try:
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"\n--- TEARDOWN RESULT ---\n{details}\n")
            except OSError:
                pass
            return removed

        except Exception as exc:
            logger.exception("Unexpected error during application teardown: %s", exc)
            self._terminate_container(app_container)
            elapsed = time.perf_counter() - t0
            details = f"Teardown error: {exc}"
            self._record_or_update_result(
                StepResult(
                    name=step_name,
                    status="failed",
                    duration_s=round(elapsed, 3),
                    log_file=str(log_path),
                    details=details,
                )
            )
            return False

    def check_docker_daemon(self) -> bool:
        """Verify Docker executable and daemon are accessible."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            logger.error("Docker executable not found in PATH")
            return False
        code, out = self._run_cmd(
            "Docker Daemon Probe",
            ["docker", "info"],
            "00_docker_daemon_probe.log",
            timeout_s=15.0,
        )
        return code == 0

    def check_image_available(self) -> bool:
        """Verify the specified Docker image is present."""
        code, out = self._run_cmd(
            "Docker Image Probe",
            ["docker", "image", "inspect", self.image],
            "00_docker_image_probe.log",
            timeout_s=15.0,
        )
        return code == 0

    def run_integration(self) -> int:
        """Execute the full bounded image integration lifecycle."""
        total_t0 = time.perf_counter()
        failed = True
        scratch_dir: Path | None = None
        logger.info("Testing image %s", self.image)
        logger.debug("Log directory: %s", self.log_dir)

        # Handle SIGTERM gracefully by converting to KeyboardInterrupt
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(
                signal.SIGTERM,
                lambda s, f: (_ for _ in ()).throw(KeyboardInterrupt("Received SIGTERM")),
            )
        except ValueError, AttributeError:
            pass

        try:
            if not self.check_docker_daemon():
                logger.error("[FAIL] Docker daemon is unreachable")
                return 1

            if not self.check_image_available():
                logger.error(
                    "[FAIL] Image '%s' not found. Run ./docker/run.sh build first.", self.image
                )
                return 1

            host_uid = os.getuid()
            host_gid = os.getgid()
            container_uid, container_gid = self.get_image_uid_gid()
            logger.debug(
                "Host UID/GID: %d:%d | Container UID/GID: %d:%d",
                host_uid,
                host_gid,
                container_uid,
                container_gid,
            )

            scratch_dir = Path(tempfile.mkdtemp(prefix="dmm_docker_integration_"))
            logger.debug("Ephemeral scratch directory created: %s", scratch_dir)

            # Offline Warm Startup Smoke
            code, out = self._run_cmd(
                "Offline Warm Startup Smoke",
                ["docker", "run", "--rm", "--network", "none", self.image, "dmm", "--help"],
                "01_offline_warm_startup.log",
            )
            if code != 0 or "usage: dmm" not in out:
                logger.error("[FAIL] Offline warm startup failed or missing CLI help")
                return 1

            # Seed Preexisting Sentinel Credentials in Scratch State
            cred_dir = scratch_dir / ".config" / "dunamodmanager"
            cred_dir.mkdir(parents=True, exist_ok=True)
            keyring_file = cred_dir / ".dev_keyring.json"
            sentinel_keyring = json.dumps(
                {
                    "api_key": "sentinel_integration_secret_key_8888",
                    "github_token": "sentinel_gh_integration_token_7777",
                },
                indent=2,
            )
            keyring_file.write_text(sentinel_keyring, encoding="utf-8")
            os.chmod(keyring_file, 0o600)
            initial_cred_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()

            # Reconcile scratch directory ownership and permissions for container user
            self._reconcile_scratch_ownership(scratch_dir, container_uid, container_gid)

            # Fresh Scratch State Container Smoke Test
            code, out = self._run_cmd(
                "Fresh Scratch Container Smoke Test",
                [
                    "docker",
                    "run",
                    "--network",
                    "none",
                    "--rm",
                    "-e",
                    "DMM_DEV_CONTAINER=1",
                    "-e",
                    "DMM_DEV_PLAINTEXT_KEYRING=1",
                    "-v",
                    f"{scratch_dir}:/home/dev",
                    self.image,
                    "test",
                ],
                "02_fresh_scratch_smoke.log",
            )
            if code != 0:
                logger.error("[FAIL] Fresh scratch container smoke test failed")
                return 1

            # Credential Preservation Assertion
            # Reconcile back to host so host can read keyring_file (mode 0600)
            self._reconcile_scratch_ownership(scratch_dir, host_uid, host_gid)
            current_cred_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()
            current_mode = stat.S_IMODE(keyring_file.stat().st_mode)
            if current_cred_hash != initial_cred_hash or current_mode != 0o600:
                logger.error(
                    "[FAIL] Sentinel credentials modified by container smoke test! (mode=%s)",
                    oct(current_mode),
                )
                self.results.append(
                    StepResult(
                        name="Sentinel Credential Preservation",
                        status="failed",
                        duration_s=0.001,
                        log_file=str(self.log_dir / "02_fresh_scratch_smoke.log"),
                        details="Credentials modified or permissions corrupted",
                    )
                )
                return 1
            self.results.append(
                StepResult(
                    name="Sentinel Credential Preservation",
                    status="passed",
                    duration_s=0.001,
                    log_file=str(self.log_dir / "02_fresh_scratch_smoke.log"),
                    details="Byte-for-byte identical, mode 0600 verified",
                )
            )

            # Reconcile back to container user for scenario lifecycle
            self._reconcile_scratch_ownership(scratch_dir, container_uid, container_gid)

            # Comprehensive Running Application Scenario Lifecycle
            if self.include_scenario:
                # Seed update_chains scenario in separate container invocation
                code, out = self._run_cmd(
                    "Scenario Lifecycle: Seed update_chains",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/seed_modlist.py",
                        "seed",
                        "--scenario",
                        "update_chains",
                    ],
                    "03_scenario_seed.log",
                )
                if code != 0 or "successfully seeded" not in out:
                    logger.error("[FAIL] Scenario seeding failed")
                    return 1

                # Prepare IPC directory for running GUI application
                ipc_dir = scratch_dir / ".gui_ipc"
                ipc_dir.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(ipc_dir, 0o777)
                except OSError:
                    pass
                self._reconcile_scratch_ownership(scratch_dir, container_uid, container_gid)

                # Launch running GUI application in background container
                app_container = f"{self.session_id}-gui-app"
                code, out = self._run_cmd(
                    "Scenario Lifecycle: Launch Running GUI Application",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "-d",
                        "--name",
                        app_container,
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/scenario_gui_agent.py",
                        "--ipc-dir",
                        "/home/dev/.gui_ipc",
                    ],
                    "04_scenario_gui_launch.log",
                )
                if code != 0:
                    logger.error("[FAIL] Running GUI container launch failed")
                    return 1

                if not self._await_gui_ready(ipc_dir, app_container):
                    self._terminate_container(app_container)
                    return 1

                # Usable Covers Verification in Running GUI
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Usable Covers Verification",
                    ipc_dir,
                    "check_covers",
                    "05_scenario_covers.log",
                    app_container=app_container,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Archive Port Fallback Verification in Running GUI
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Port Fallback Verification",
                    ipc_dir,
                    "check_port_fallback",
                    "06_scenario_port_fallback.log",
                    app_container=app_container,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Separate Invocation: Shift phase to published while GUI remains running
                code, out = self._run_cmd(
                    "Scenario Lifecycle: Phase Shift to Published",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/seed_modlist.py",
                        "phase",
                        "--set",
                        "published",
                    ],
                    "07_scenario_phase.log",
                )
                if code != 0 or "published" not in out:
                    logger.error("[FAIL] Scenario phase shift failed")
                    self._terminate_container(app_container)
                    return 1

                # Update Detection in Running GUI
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Live Update Detection",
                    ipc_dir,
                    "check_updates",
                    "08_scenario_update_detection.log",
                    app_container=app_container,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Real Download and Installation Outcomes in Running GUI
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Download and Installation",
                    ipc_dir,
                    "download_and_install_update",
                    "09_scenario_download_install.log",
                    app_container=app_container,
                    timeout_s=30.0,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Separate Invocation: Scenario switch to deploy_order while GUI remains running
                code, out = self._run_cmd(
                    "Scenario Lifecycle: Scenario Switch to deploy_order",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/seed_modlist.py",
                        "seed",
                        "--scenario",
                        "deploy_order",
                    ],
                    "10_scenario_switch_seed.log",
                )
                if code != 0 or "successfully seeded" not in out:
                    logger.error("[FAIL] Scenario switch seeding failed")
                    self._terminate_container(app_container)
                    return 1

                # Verify Scenario Switch in Running GUI (retired old root, HTTP 200 from new root)
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Verify Scenario Switch",
                    ipc_dir,
                    "verify_scenario_switch",
                    "11_scenario_switch_verify.log",
                    app_container=app_container,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Separate Invocation: Scenario reset while GUI remains running
                code, out = self._run_cmd(
                    "Scenario Lifecycle: Separate Reset",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/seed_modlist.py",
                        "reset",
                    ],
                    "12_scenario_reset.log",
                )
                if code != 0 or "reset complete" not in out:
                    logger.error("[FAIL] Scenario reset failed")
                    self._terminate_container(app_container)
                    return 1

                # Verify Reset in Running GUI (archive server stopped, fake_api deactivated)
                code, _ = self._send_gui_command(
                    "Scenario Lifecycle: Verify Reset",
                    ipc_dir,
                    "verify_reset",
                    "13_scenario_reset_verify.log",
                    app_container=app_container,
                )
                if code != 0:
                    self._terminate_container(app_container)
                    return 1

                # Clean Application Teardown through Normal Application Services
                teardown_ok = self._teardown_gui_application(
                    "Scenario Lifecycle: Clean Application Teardown",
                    ipc_dir,
                    app_container,
                )
                if not teardown_ok:
                    logger.error("[FAIL] Clean application teardown gate failed")
                    return 1

            # Reused Scratch State Warm Inspection
            code, out = self._run_cmd(
                "Reused Scratch State Warm Inspection",
                [
                    "docker",
                    "run",
                    "--network",
                    "none",
                    "--rm",
                    "-e",
                    "DMM_DEV_CONTAINER=1",
                    "-e",
                    "DMM_DEV_PLAINTEXT_KEYRING=1",
                    "-v",
                    f"{scratch_dir}:/home/dev",
                    self.image,
                    "dmm",
                    "--json",
                    "--version",
                ],
                "15_reused_scratch_warm_cli.log",
            )
            if code != 0 or "dunamodmanager" not in out:
                logger.error("[FAIL] Reused scratch state warm CLI inspection failed")
                return 1

            # Assert sentinel credentials remain unchanged after full lifecycle
            self._reconcile_scratch_ownership(scratch_dir, host_uid, host_gid)
            final_cred_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()
            if final_cred_hash != initial_cred_hash:
                logger.error("[FAIL] Sentinel credentials modified after full scenario lifecycle!")
                self.results.append(
                    StepResult(
                        "Post-Lifecycle Credential Preservation",
                        "failed",
                        0.0,
                        "",
                        "Sentinel credentials modified after full scenario lifecycle",
                    )
                )
                return 1

            # Opt-In Scale Stress Workload (Separate from Routine Correctness)
            if self.include_stress:
                self._reconcile_scratch_ownership(scratch_dir, container_uid, container_gid)
                code, out = self._run_cmd(
                    f"Opt-in Scale Benchmark ({self.scale_count} mods)",
                    [
                        "docker",
                        "run",
                        "--network",
                        "none",
                        "--rm",
                        "-e",
                        "DMM_DEV_CONTAINER=1",
                        "-e",
                        "DMM_DEV_PLAINTEXT_KEYRING=1",
                        "-v",
                        f"{scratch_dir}:/home/dev",
                        self.image,
                        "python3",
                        "/opt/dmm-support/docker/scenarios/benchmark_stress.py",
                        "--suite",
                        "core",
                        "--count",
                        str(self.scale_count),
                        "--mock",
                    ],
                    "08_opt_in_scale_stress.log",
                    timeout_s=300.0,
                )
                self._reconcile_scratch_ownership(scratch_dir, host_uid, host_gid)
                if code != 0:
                    logger.error("[FAIL] Opt-in scale stress workload failed")
                    return 1

            failed = False
            return 0

        except KeyboardInterrupt:
            logger.warning("Execution interrupted by user/signal")
            self.results.append(
                StepResult(
                    name="Execution Interrupted",
                    status="failed",
                    duration_s=round(time.perf_counter() - total_t0, 3),
                    log_file="",
                    details="Interrupted by KeyboardInterrupt",
                )
            )
            failed = True
            return 130
        except Exception as exc:
            logger.exception("Unexpected error in integration gate: %s", exc)
            self.results.append(
                StepResult(
                    name="Unexpected Gate Error",
                    status="failed",
                    duration_s=round(time.perf_counter() - total_t0, 3),
                    log_file="",
                    details=str(exc),
                )
            )
            failed = True
            return 1
        finally:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except ValueError, AttributeError:
                pass
            self._terminate_active_containers()
            self._cleanup_scratch(scratch_dir)
            self._write_summary(total_t0, failed=failed)

    def _write_summary(self, t0: float, failed: bool) -> None:
        """Write structured execution summary atomically and display formatted results."""
        if failed and not any(r.status == "failed" for r in self.results):
            self.results.append(
                StepResult(
                    "Integration Gate Validation",
                    "failed",
                    0.0,
                    "",
                    "Gate prerequisite or command output validation failed; see runner log",
                )
            )
        total_time = round(time.perf_counter() - t0, 3)
        summary_data: dict[str, Any] = {
            "image": self.image,
            "status": "failed" if failed else "passed",
            "total_duration_s": total_time,
            "steps_count": len(self.results),
            "passed_count": sum(1 for r in self.results if r.status == "passed"),
            "failed_count": sum(1 for r in self.results if r.status == "failed"),
            "steps": [asdict(r) for r in self.results],
        }
        summary_path = self.log_dir / "integration_summary.json"
        tmp_summary = summary_path.with_name(f"{summary_path.name}.{os.getpid()}.tmp")
        try:
            with open(tmp_summary, "w", encoding="utf-8") as f:
                json.dump(summary_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_summary, summary_path)
        except Exception as exc:
            logger.error("Failed writing summary to %s: %s", summary_path, exc)
            if tmp_summary.exists():
                tmp_summary.unlink(missing_ok=True)
            summary_path.write_text(json.dumps(summary_data, indent=2), encoding="utf-8")

        status = "FAILED" if failed else "Passed"
        print(
            f"[Docker QA] {status} in {total_time:.1f}s "
            f"({summary_data['passed_count']} passed, {summary_data['failed_count']} failed, "
            f"{sum(r.status == 'skipped' for r in self.results)} skipped)"
        )
        if failed:
            for result in self.results:
                if result.status == "failed":
                    details = result.details.splitlines()[0] if result.details else "See logs"
                    print(f"  {result.name}: {details}")
                    if result.log_file:
                        print(f"    Log: {result.log_file}")
        elif self.results:
            slowest = max(self.results, key=lambda result: result.duration_s)
            name = slowest.name.removeprefix("Scenario Lifecycle: ")
            print(f"[Docker QA] Slowest step: {name} ({slowest.duration_s:.1f}s)")
        print(f"[Docker QA] Summary: {summary_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run bounded Docker image integration checks.")
    parser.add_argument(
        "--image",
        default="dunamodmanager-dev:latest",
        help="Docker image tag to test (default: dunamodmanager-dev:latest)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="Directory to retain step logs and structured summary",
    )
    parser.add_argument(
        "--include-stress",
        action="store_true",
        help="Execute opt-in high-scale stress benchmark (default: false, routine correctness only)",
    )
    parser.add_argument(
        "--scale-count",
        type=int,
        default=50,
        help="Number of mods for opt-in scale benchmark (default: 50)",
    )
    parser.add_argument(
        "--keep-scratch",
        action="store_true",
        help="Retain ephemeral scratch directory after run for debugging",
    )
    parser.add_argument("--verbose", action="store_true", help="Show Docker commands and setup")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO, format="[Docker QA] %(message)s"
    )
    runner = DockerIntegrationRunner(
        image=args.image,
        log_dir=args.log_dir,
        include_stress=args.include_stress,
        scale_count=args.scale_count,
        keep_scratch=args.keep_scratch,
    )
    return runner.run_integration()


if __name__ == "__main__":
    sys.exit(main())
