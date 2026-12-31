"""Contract tests for docker/run.sh argument forwarding and status propagation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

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


@pytest.mark.parametrize(
    ("runner_args", "expected_tail", "unique_token"),
    [
        (["broadway", "--verbose", "--focus:123"], ["gui", "--verbose", "--focus:123"], None),
        (
            ["native", "--protocol-url", "nxm://test_game/mods/100/files/200"],
            ["gui", "--protocol-url", "nxm://test_game/mods/100/files/200"],
            None,
        ),
        (
            ["seed", "--scenario", "update_chains", "--force"],
            ["docker/scenarios/seed_modlist.py", "seed", "--scenario", "update_chains", "--force"],
            None,
        ),
        (
            ["phase", "--set", "published"],
            ["docker/scenarios/seed_modlist.py", "phase", "--set", "published"],
            None,
        ),
        (
            ["bisect", "--case", "culprit"],
            ["docker/scenarios/seed_modlist.py", "bisect", "--case", "culprit"],
            None,
        ),
        (["scenario"], ["docker/scenarios/seed_modlist.py", "list"], None),
        (
            ["scenario", "list", "--json"],
            ["docker/scenarios/seed_modlist.py", "list", "--json"],
            None,
        ),
        (
            ["scenario", "reset", "--scenario", "update_chains"],
            ["docker/scenarios/seed_modlist.py", "reset", "--scenario", "update_chains"],
            "reset",
        ),
        (
            ["scenario", "seed", "--scenario", "update_chains"],
            ["docker/scenarios/seed_modlist.py", "seed", "--scenario", "update_chains"],
            "seed",
        ),
        (
            ["scenario", "seed", "--scenario", "my custom scenario"],
            ["--scenario", "my custom scenario"],
            None,
        ),
        (
            ["benchmark", "--suite", "core", "--mock"],
            ["docker/scenarios/benchmark_stress.py", "--suite", "core", "--mock"],
            None,
        ),
        (
            ["benchmark-ui", "--mock"],
            ["docker/scenarios/benchmark_ui_stress.py", "--mock"],
            None,
        ),
        (
            ["benchmark-gui", "--real"],
            ["docker/scenarios/benchmark_ui_stress.py", "--real"],
            None,
        ),
    ],
)
def test_runner_command_forwarding(
    tmp_path: Path,
    runner_args: list[str],
    expected_tail: list[str],
    unique_token: str | None,
) -> None:
    """Verify run.sh forwards subcommands, flags, aliases, and quoted args without duplication."""
    bin_dir, log_file = _create_docker_stub(tmp_path)
    res = _run_shell(runner_args, bin_dir)
    assert res.returncode == 0
    calls = _read_calls(log_file)
    assert len(calls) == 1
    script_args = calls[0]
    if unique_token is not None:
        assert sum(1 for arg in script_args if arg == unique_token) == 1
    assert script_args[-len(expected_tail) :] == expected_tail


def test_runner_exit_status_propagation(tmp_path: Path) -> None:
    """Verify non-zero Docker exit status is propagated back to caller."""
    bin_dir, _ = _create_docker_stub(tmp_path)
    res = _run_shell(["scenario", "list"], bin_dir, extra_env={"STUB_DOCKER_EXIT_CODE": "42"})
    assert res.returncode == 42
