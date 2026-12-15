"""Regression tests for engine benchmark driver and environment isolation.

Verifies:
1. Importing the engine driver or benchmark environment creates zero host application state.
2. Invoking --help on the engine driver creates zero host application state and requires no display.
3. Refused host commands exit with code 1 and create zero host application state.
4. Guarded execution with DMM_DEV_ALLOW_HOST=1 executes the real engine core lifecycle.
5. Benchmark environment preserves type annotations and dynamic export boundaries.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _make_clean_env(scratch_home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(scratch_home),
        "PYTHONPATH": f"{REPO_ROOT}:{SRC_DIR}",
        "XDG_CONFIG_HOME": str(scratch_home / ".config"),
        "XDG_DATA_HOME": str(scratch_home / ".local" / "share"),
        "XDG_STATE_HOME": str(scratch_home / ".local" / "state"),
        "XDG_CACHE_HOME": str(scratch_home / ".cache"),
    }


def test_engine_driver_and_environment_imports_create_no_state(tmp_path: Path) -> None:
    """Importing driver or environment must not initialize application directories."""
    scratch = tmp_path / "scratch_home"
    scratch.mkdir()
    env = _make_clean_env(scratch)

    for mod in (
        "docker.scenarios.scenario_lib.benchmark_environment",
        "docker.scenarios.benchmark_stress",
    ):
        res = subprocess.run(
            [sys.executable, "-c", f"import {mod}"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 0, f"import {mod} failed: {res.stderr}"

    items = list(scratch.rglob("*"))
    assert items == [], f"Importing engine driver/environment leaked host state: {items}"


def test_engine_driver_help_creates_no_state_and_needs_no_display(tmp_path: Path) -> None:
    """Running --help on benchmark_stress.py must create zero state without a display."""
    scratch = tmp_path / "scratch_home"
    scratch.mkdir()
    env = _make_clean_env(scratch)
    # Ensure display environment variables are absent
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("BROADWAY_DISPLAY", None)

    script_path = str(REPO_ROOT / "docker/scenarios/benchmark_stress.py")
    res = subprocess.run(
        [sys.executable, script_path, "--help"], env=env, capture_output=True, text=True, timeout=60
    )
    assert res.returncode == 0, f"--help failed: {res.stderr}"
    assert "DMM Engine" in res.stdout or "benchmark_stress.py" in res.stdout
    assert "--suite" in res.stdout
    assert "--extract-mode" in res.stdout

    items = list(scratch.rglob("*"))
    assert items == [], f"--help leaked host filesystem state: {items}"


def test_engine_driver_refused_commands_exit_1_with_zero_state(tmp_path: Path) -> None:
    """Unpermitted host runs must be refused by the container guard without creating state."""
    scratch = tmp_path / "scratch_home"
    scratch.mkdir()
    env = _make_clean_env(scratch)
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)

    script_path = str(REPO_ROOT / "docker/scenarios/benchmark_stress.py")
    for suite in ("core", "recipes", "all"):
        res = subprocess.run(
            [sys.executable, script_path, "--suite", suite],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res.returncode == 1, (
            f"Expected exit 1 on refused host command ({suite}), got {res.returncode}: {res.stderr}"
        )
        assert "Host Environment Protection Guard" in res.stderr

    items = list(scratch.rglob("*"))
    assert items == [], f"Refused host commands leaked state: {items}"


def test_engine_driver_guarded_real_core_10_execution(tmp_path: Path) -> None:
    """When authorized, a real engine core count-10 run completes all domain operations."""
    scratch = tmp_path / "scratch_home"
    scratch.mkdir()
    env = _make_clean_env(scratch)
    env["DMM_DEV_ALLOW_HOST"] = "1"

    script_path = str(REPO_ROOT / "docker/scenarios/benchmark_stress.py")
    res = subprocess.run(
        [
            sys.executable,
            script_path,
            "--suite",
            "core",
            "--count",
            "10",
            "--real",
            "--json",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode == 0, f"Guarded benchmark run failed: {res.stderr}"

    telemetry: dict[str, Any] = json.loads(res.stdout)
    assert telemetry.get("status") == "completed"
    assert telemetry.get("driver") == "benchmark_stress"
    assert telemetry.get("suite") == "core"

    operations = telemetry.get("operations", {})
    expected_operations = [
        "Catalog Generation",
        "Batch Staging",
        "Batch Symlink Enable",
        "Collision Health Audit",
        "Dependency DAG Resolution",
        "Dependency Overview Reanalysis",
        "Batch Symlink Disable",
        "Batch Tags CRUD",
        "Batch Deletion",
    ]
    for op in expected_operations:
        assert op in operations, f"Missing expected operation in telemetry: {op}"
        assert operations[op].get("status") == "completed"
        assert operations[op].get("count") == 10


def test_benchmark_environment_exports_and_types() -> None:
    """BenchmarkEnvironment module must export expected interfaces and dynamic symbols."""
    import docker.scenarios.scenario_lib.benchmark_environment as be

    assert hasattr(be, "BenchmarkEnvironment")
    assert hasattr(be, "benchmark_environment")
    assert hasattr(be, "benchmark_plugin")
    assert hasattr(be, "require_complete")

    # Dynamic exports via __getattr__
    assert be.BatchResult is not None
    assert be.DatabaseManager is not None
    assert be.ModManager is not None
    assert be.plugin_registry is not None
    assert be.post_download_service is not None
    assert be.get_mod_staging_dir is not None
