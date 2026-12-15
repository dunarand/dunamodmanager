"""Contract tests for docker/run.sh argument forwarding and status propagation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RUN_SCRIPT = REPO_ROOT / "docker" / "run.sh"


def _create_docker_stub(tmp_path: Path) -> tuple[Path, Path]:
    """Create a stub 'docker' binary that logs argv as JSON and exits with configurable code."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "docker_stub_calls.jsonl"

    stub_script = bin_dir / "docker"
    stub_content = f"""#!/usr/bin/env bash
python3 -c '
import json, os, sys
log_path = "{log_file}"
with open(log_path, "a", encoding="utf-8") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
exit_code = int(os.environ.get("STUB_DOCKER_EXIT_CODE", "0"))
sys.exit(exit_code)
' "$@"
"""
    stub_script.write_text(stub_content, encoding="utf-8")
    stub_script.chmod(0o755)
    return bin_dir, log_file


def _run_shell(
    args: list[str],
    bin_dir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        [str(RUN_SCRIPT)] + args,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def _read_calls(log_file: Path) -> list[list[str]]:
    if not log_file.exists():
        return []
    calls: list[list[str]] = []
    for line in log_file.read_text(encoding="utf-8").strip().splitlines():
        if line.strip():
            calls.append(json.loads(line))
    return calls


def test_runner_default_launches_broadway_gui(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell([], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0] == [
        "compose",
        "-f",
        str(REPO_ROOT / "docker" / "docker-compose.yml"),
        "run",
        "--rm",
        "--service-ports",
        "dmm-broadway",
        "gui",
    ]


def test_runner_broadway_forwards_extra_args(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["broadway", "--verbose", "--focus:123"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-3:] == ["gui", "--verbose", "--focus:123"]


def test_runner_native_forwards_extra_args(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["native", "--protocol-url", "nxm://test_game/mods/100/files/200"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-3:] == ["gui", "--protocol-url", "nxm://test_game/mods/100/files/200"]


def test_runner_seed_command(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["seed", "--scenario", "update_chains", "--force"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-5:] == [
        "docker/scenarios/seed_modlist.py",
        "seed",
        "--scenario",
        "update_chains",
        "--force",
    ]


def test_runner_phase_command(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["phase", "--set", "published"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-4:] == ["docker/scenarios/seed_modlist.py", "phase", "--set", "published"]


def test_runner_bisect_command(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["bisect", "--case", "culprit"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-4:] == ["docker/scenarios/seed_modlist.py", "bisect", "--case", "culprit"]


def test_runner_scenario_list_default(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-2:] == ["docker/scenarios/seed_modlist.py", "list"]


def test_runner_scenario_list_explicit(tmp_path: Path) -> None:
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "list", "--json"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-3:] == ["docker/scenarios/seed_modlist.py", "list", "--json"]


def test_runner_scenario_reset_no_duplicate_subcommand(tmp_path: Path) -> None:
    """Verify scenario reset:
    'scenario reset --scenario update_chains' does not produce 'reset reset'.
    """
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "reset", "--scenario", "update_chains"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    script_args = calls[0]
    # Check that 'reset' appears exactly once
    reset_count = sum(1 for a in script_args if a == "reset")
    assert reset_count == 1
    assert script_args[-4:] == [
        "docker/scenarios/seed_modlist.py",
        "reset",
        "--scenario",
        "update_chains",
    ]


def test_runner_scenario_seed_no_duplicate_subcommand(tmp_path: Path) -> None:
    """Verify scenario seed:
    'scenario seed --scenario update_chains' does not produce 'seed seed'.
    """
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "seed", "--scenario", "update_chains"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    script_args = calls[0]
    seed_count = sum(1 for a in script_args if a == "seed")
    assert seed_count == 1
    assert script_args[-4:] == [
        "docker/scenarios/seed_modlist.py",
        "seed",
        "--scenario",
        "update_chains",
    ]


def test_runner_scenario_preserves_quoted_spaces(tmp_path: Path) -> None:
    """Verify arguments with spaces are preserved across runner forwarding."""
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "seed", "--scenario", "my custom scenario"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-2:] == ["--scenario", "my custom scenario"]


def test_runner_exit_status_propagation(tmp_path: Path) -> None:
    """Verify non-zero Docker exit status is propagated back to caller."""
    bin_dir, _ = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "list"], bin_dir, extra_env={"STUB_DOCKER_EXIT_CODE": "42"})
    assert res.returncode == 42


def test_runner_benchmark_command_forwarding(tmp_path: Path) -> None:
    """Verify benchmark argument forwarding:
    'benchmark --suite core --mock' forwards without duplication.
    """
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["benchmark", "--suite", "core", "--mock"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-4:] == [
        "docker/scenarios/benchmark_stress.py",
        "--suite",
        "core",
        "--mock",
    ]


def test_runner_benchmark_ui_command_forwarding(tmp_path: Path) -> None:
    """Verify benchmark argument forwarding:
    'benchmark-ui --mock' forwards to benchmark_ui_stress.py without duplication.
    """
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["benchmark-ui", "--mock"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-2:] == [
        "docker/scenarios/benchmark_ui_stress.py",
        "--mock",
    ]


def test_runner_benchmark_gui_alias_forwarding(tmp_path: Path) -> None:
    """Verify benchmark argument forwarding:
    'benchmark-gui --real' forwards to benchmark_ui_stress.py without duplication.
    """
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(["benchmark-gui", "--real"], bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    assert calls[0][-2:] == [
        "docker/scenarios/benchmark_ui_stress.py",
        "--real",
    ]
