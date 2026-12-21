"""Exercise Just recipes with isolated commands and a synthetic pytest cache."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
JUST = shutil.which("just")
pytestmark = pytest.mark.skipif(JUST is None, reason="Just is not installed")


def write_executable(path: Path, command: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\n{command}\n")
    path.chmod(0o755)


@pytest.fixture
def project(tmp_path):
    shutil.copy(ROOT / "Justfile", tmp_path)
    return tmp_path


def run_just(project, *args, check=True):
    env = {
        **os.environ,
        "PYTEST_ADDOPTS": "",
        "PYTEST_PLUGINS": "",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    return subprocess.run(
        [JUST or "just", *args],
        cwd=project,
        env=env,
        check=check,
        capture_output=True,
        text=True,
        timeout=15,
    )


@pytest.mark.parametrize(
    ("command", "arguments", "expected"),
    [
        (
            ".venv/bin/python",
            [
                "qa",
                "--compact",
                "--json-summary",
                "reports with spaces/summary.json",
                "--",
                "-k",
                "alpha or beta",
            ],
            [
                "scripts/qa.py",
                "--compact",
                "--json-summary",
                "reports with spaces/summary.json",
                "--",
                "-k",
                "alpha or beta",
            ],
        ),
        (
            ".venv/bin/ruff",
            ["fmt", "path with spaces/example.py", "another.py"],
            [
                "format",
                "path with spaces/example.py",
                "another.py",
                "check",
                "--fix",
                "path with spaces/example.py",
                "another.py",
            ],
        ),
        (".venv/bin/python", ["test"], ["-m", "scripts.pytest_xvfb"]),
        (".venv/bin/python", ["t"], ["-m", "scripts.pytest_xvfb"]),
        (
            ".venv/bin/python",
            ["test-gui", "-k", "alpha or beta"],
            ["-m", "scripts.pytest_xvfb", "tests/gui", "-k", "alpha or beta"],
        ),
        (
            ".venv/bin/python",
            ["test-unit"],
            ["-m", "scripts.pytest_xvfb", "tests/unit", "tests/core"],
        ),
        (
            ".venv/bin/python",
            ["test-int"],
            ["-m", "scripts.pytest_xvfb", "tests/integration"],
        ),
        (
            ".venv/bin/python",
            ["test-cov"],
            ["-m", "scripts.pytest_xvfb", "--cov=dunamodmanager", "--cov-report=term-missing"],
        ),
        (
            ".venv/bin/python",
            ["test-time"],
            ["-m", "scripts.pytest_xvfb", "--durations=10"],
        ),
        (
            ".venv/bin/python",
            ["test-time", "3", "-k", "alpha or beta", "--", "spec with spaces.py"],
            [
                "-m",
                "scripts.pytest_xvfb",
                "--durations=3",
                "-k",
                "alpha or beta",
                "--",
                "spec with spaces.py",
            ],
        ),
        (
            "docker/run.sh",
            ["bench-ui", "scroll", "-o", "results with spaces.json"],
            ["benchmark-ui", "--suite", "scroll", "-o", "results with spaces.json"],
        ),
        (
            "docker/run.sh",
            ["dev", "exec", "pytest", "-k", "alpha or beta"],
            ["exec", "pytest", "-k", "alpha or beta"],
        ),
        (".venv/bin/python", ["tr"], ["scripts/i18n.py", "audit", "--strict"]),
        (
            ".venv/bin/python",
            ["tr", "search", "two words"],
            ["scripts/i18n.py", "search", "two words"],
        ),
        (".venv/bin/python", ["tr-status"], ["scripts/i18n.py", "status"]),
        (
            ".venv/bin/python",
            ["tr-status", "xx-XX", "-v"],
            ["scripts/i18n.py", "status", "xx-XX", "-v"],
        ),
        ("docker/run.sh", ["scenario-phase"], ["phase"]),
        ("docker/run.sh", ["scenario-phase", "published"], ["phase", "--set", "published"]),
        ("docker/run.sh", ["scenario-bisect"], ["bisect", "--case", "culprit"]),
        (
            "docker/run.sh",
            ["scenario-bisect", "conflict", "--path-pattern", "a b/*.esp"],
            ["bisect", "--case", "conflict", "--path-pattern", "a b/*.esp"],
        ),
        ("docker/run.sh", ["scenario-reset"], ["scenario", "reset"]),
        ("docker/run.sh", ["dev-exec", "pytest", "-k", "a b"], ["exec", "pytest", "-k", "a b"]),
        (".venv/bin/python", ["validate-plugin"], ["scripts/validate_plugin.py", "--all"]),
        (
            ".venv/bin/python",
            ["validate-plugin", "test_game"],
            ["scripts/validate_plugin.py", "src/dunamodmanager/configs/plugins/test_game/"],
        ),
        (".venv/bin/dmm", ["harness", "stress", "--mods", "5"], ["dev", "stress", "--mods", "5"]),
    ],
)
def test_argument_boundaries(project, command, arguments, expected):
    write_executable(project / command, r"""printf '%s\0' "$@" """)
    assert run_just(project, *arguments).stdout.split("\0") == [*expected, ""]


def test_broadway_fallback_is_explicit_and_forwards_selection(project):
    write_executable(project / ".venv/bin/pytest", r'''printf '%s\0' "$DMM_TEST_DISPLAY" "$@"''')
    result = run_just(project, "test-broadway", "tests/gui", "-k", "alpha or beta")
    assert result.stdout.split("\0") == ["broadway", "tests/gui", "-k", "alpha or beta", ""]


def test_unavailable_default_launcher_does_not_fall_back(project):
    write_executable(project / ".venv/bin/python", "exit 4")
    write_executable(project / ".venv/bin/pytest", "echo unexpected-fallback")
    result = run_just(project, "test-gui", check=False)
    assert result.returncode == 4
    assert "unexpected-fallback" not in result.stdout


def test_docker_shortcuts_dispatch_commands(project):
    write_executable(project / "docker/run.sh", r"""printf '%s\n' "$@" """)
    commands = ["native", "shell", "test", "reset", "build"]
    result = run_just(project, *(f"dev-{command}" for command in commands))
    assert result.stdout.splitlines() == commands


def test_scenario_list_dispatches_catalog_listing(project):
    write_executable(project / "docker/run.sh", r"""printf '%s\n' "$@" """)
    assert run_just(project, "scenario-list").stdout.splitlines() == ["scenario", "list"]


def test_only_cached_failures_run(project):
    write_executable(project / ".venv/bin/python", f'exec {shlex.quote(sys.executable)} "$@"')
    write_executable(project / ".venv/bin/pytest", 'exec python -m pytest "$@"')
    scripts = project / "scripts"
    scripts.mkdir()
    shutil.copy(ROOT / "scripts/__init__.py", scripts)
    shutil.copy(ROOT / "scripts/pytest_cached_failures.py", scripts)
    # Exercise failure-cache behavior without requiring a real display or namespaces.
    (scripts / "pytest_xvfb.py").write_text(
        "import sys\nimport pytest\nraise SystemExit(pytest.main(sys.argv[1:]))\n"
    )
    (project / "test_cases.py").write_text(
        "def test_alpha():\n    assert False, 'cached failure'\n\n"
        "def test_beta():\n    assert False, 'uncached failure'\n"
    )

    empty = run_just(project, "test-failed", check=False)
    assert empty.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, empty.stdout + empty.stderr

    first_run = run_just(project, "test", "-k", "alpha", check=False)
    assert first_run.returncode == pytest.ExitCode.TESTS_FAILED
    assert "cached failure" in first_run.stdout

    result = run_just(project, "test-failed", "test_cases.py", "-k", "beta", check=False)
    assert result.returncode == pytest.ExitCode.NO_TESTS_COLLECTED, result.stdout + result.stderr

    rerun = run_just(project, "test-failed", check=False)
    assert rerun.returncode == pytest.ExitCode.TESTS_FAILED
    assert "test_cases.py::test_alpha" in rerun.stdout
    assert "uncached failure" not in rerun.stdout

    cases = project / "test_cases.py"
    cases.write_text(cases.read_text().replace("assert False, 'cached failure'", "assert True"))
    recovered = run_just(project, "test-failed")
    assert "test_cases.py::test_alpha PASSED" in recovered.stdout
    assert (
        run_just(project, "test-failed", check=False).returncode
        == pytest.ExitCode.NO_TESTS_COLLECTED
    )
