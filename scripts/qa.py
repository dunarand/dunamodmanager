#!/usr/bin/env python3
"""Read-only QA profiles shared by contributors and CI.

Use --compact for concise output, --profile static for intermediate checks,
and pass pytest selectors/options after --. Formatting fixes belong to just fmt.
"""

from __future__ import annotations

import argparse
import ast
import codecs
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from importlib.machinery import PathFinder
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


APPLICATION_PROFILES = {"full", "tests", "ci"}
TEST_PROFILES = APPLICATION_PROFILES | {"docker", "docker-images"}
NATIVE_PACKAGES = {
    "shellcheck": "shellcheck (Debian/Ubuntu) or ShellCheck (Fedora)",
    "appstreamcli": "appstream",
    "desktop-file-validate": "desktop-file-utils",
    "docker": "docker.io (Debian/Ubuntu) or docker-cli and moby-engine (Fedora)",
}
PROJECT_TOOLS = {"ruff", "pyright"}
IMAGE_TEST_MODULE = Path("tests/docker/test_docker_image_integration.py")
XVFB_TEST_MODULE = "scripts.pytest_xvfb"


def _in_test_lane(path: Path, root: Path, profile: str) -> bool:
    docker = root / "tests/docker"
    image = root / IMAGE_TEST_MODULE
    if profile == "docker-images":
        return path == image
    if profile == "docker":
        return path.is_relative_to(docker) and path != image
    return path.is_relative_to(root / "tests") and not path.is_relative_to(docker)


def pytest_configure(config: pytest.Config) -> None:
    """Configure the QA plugin using pytest's fully parsed options and selectors."""
    from pytest import UsageError

    profile = os.environ["DMM_QA_PYTEST_PROFILE"]
    root = config.invocation_params.dir
    if config.getoption("xmlpath", None) != "$DMM_QA_JUNIT":
        raise UsageError("QA owns the JUnit report path. Use QA's --log-dir.")
    if any(
        config.getoption(option, False)
        for option in (
            "version",
            "help",
            "collectonly",
            "setuponly",
            "setupplan",
            "showfixtures",
            "show_fixtures_per_test",
        )
    ):
        raise UsageError("QA requires test execution. Run pytest directly to inspect tests.")
    if profile == "docker-images" and config.getoption("basetemp") is None:
        config.option.basetemp = str(Path(os.environ["DMM_QA_JUNIT"]).with_name("image-tests"))

    if not config.getoption("file_or_dir"):
        config.args = {
            "docker": ["tests/docker/"],
            "docker-images": [str(IMAGE_TEST_MODULE)],
        }.get(profile, ["tests/"])
    if not config.getoption("pyargs"):
        for selector in config.args:
            path = (root / selector.split("::", 1)[0]).resolve()
            if not _in_test_lane(path, root, profile):
                raise UsageError(f"Selector {selector!r} is outside the {profile} QA test lane.")


def pytest_itemcollected(item: pytest.Item) -> None:
    """Check collected paths, including package selectors and symlink targets."""
    from pytest import UsageError

    profile = os.environ["DMM_QA_PYTEST_PROFILE"]
    root = item.config.invocation_params.dir
    if not _in_test_lane(item.path.resolve(), root, profile):
        raise UsageError(f"Test {item.nodeid!r} is outside the {profile} QA test lane.")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Record that pytest completed with the lane checks active."""
    if exitstatus == 0 and not hasattr(session.config, "workerinput"):
        Path(os.environ["DMM_QA_JUNIT"]).with_name("session-complete").touch(exist_ok=False)


def find_tool(name: str, repo_root: Path) -> str:
    """Prefer project tools, with explicit failure instead of a guessed command."""
    candidate = repo_root / ".venv" / "bin" / name
    if name != "docker" and candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    if name in PROJECT_TOOLS:
        raise FileNotFoundError(f"Project executable '{candidate}' not found; run just setup.")
    found = shutil.which(name)
    if found:
        return found
    package = NATIVE_PACKAGES.get(name, name)
    raise FileNotFoundError(f"Required executable '{name}' not found. Install {package}.")


def run_command(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_path: Path,
    timeout: float,
    live_output: bool = False,
) -> tuple[int, str]:
    """Bound child lifetime and memory usage; retain complete output on disk."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w+b") as log:
        offset = 0
        last_character = "\n"
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

        def mirror_log(*, final: bool = False) -> None:
            nonlocal offset, last_character
            size = os.fstat(log.fileno()).st_size
            while offset < size:
                # The child shares the log's write offset. Read without moving it.
                chunk = os.pread(log.fileno(), min(65536, size - offset), offset)
                if not chunk:
                    break
                offset += len(chunk)
                if text := decoder.decode(chunk):
                    print(text, end="", flush=True)
                    last_character = text[-1]
            if final:
                if text := decoder.decode(b"", final=True):
                    print(text, end="", flush=True)
                    last_character = text[-1]
                if last_character != "\n":
                    print(flush=True)

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
        except OSError as error:
            message = f"Cannot execute {cmd[0]}: {error}"
            log.write((message + "\n").encode())
            if live_output:
                print(message, flush=True)
            return 127, message
        timed_out = False
        try:
            deadline = time.monotonic() + timeout
            while True:
                wait_timeout = deadline - time.monotonic()
                if live_output:
                    wait_timeout = min(wait_timeout, 0.1)
                try:
                    proc.wait(timeout=max(0, wait_timeout))
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline or not live_output:
                        raise
                    mirror_log()
        except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError) as error:
            timed_out = isinstance(error, subprocess.TimeoutExpired)
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            if not timed_out:
                raise
        if live_output:
            mirror_log(final=True)
        log.flush()
        # Keep console failures useful without loading an unbounded test log.
        size = log.seek(0, os.SEEK_END)
        log.seek(0)
        if size > 65536:
            head = log.read(16384).decode("utf-8", errors="replace").rsplit("\n", 1)[0]
            log.seek(size - 49152)
            tail = log.read().decode("utf-8", errors="replace").partition("\n")[2]
            output = head + "\n[Middle output retained in full log]\n" + tail
        else:
            output = log.read().decode("utf-8", errors="replace")
        if timed_out:
            message = f"Command exceeded {timeout:g}s; process group terminated."
            output += "\n" + message
            if live_output:
                print(f"[QA] {message}", flush=True)
        code = 124 if timed_out else proc.wait()
        if code:
            output += f"\nFull log: {log_path}"
        return code, output.strip()


def desktop_keyfile_string(value: str) -> str:
    return (
        value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    )


def _is_pytest_command(command: list[str]) -> bool:
    return command[1:3] in (["-m", "pytest"], ["-m", XVFB_TEST_MODULE])


def build_steps(
    root: Path,
    python: str,
    profile: str,
    test_args: list[str],
    artifact_dir: Path,
    *,
    xvfb: bool = False,
) -> list[tuple[str, list[list[str]]]]:
    """One check selection contract used by local and reusable CI jobs."""
    steps: list[tuple[str, list[list[str]]]] = []
    pytest_command = [
        python,
        "-m",
        XVFB_TEST_MODULE if xvfb else "pytest",
        "-p",
        "scripts.qa",
        "--tb=short",
        "--junitxml=$DMM_QA_JUNIT",
    ]
    if profile in {"full", "static", "ci"}:
        steps.extend(
            [
                (
                    "Formatting and lint",
                    [
                        [
                            "ruff",
                            "format",
                            "--check",
                            "--extend-exclude",
                            "tests/docker,scripts/tests,scripts/docker_*.py",
                            "src/",
                            "tests/",
                            "scripts/",
                        ],
                        [
                            "ruff",
                            "check",
                            "--extend-exclude",
                            "tests/docker,scripts/tests,scripts/docker_*.py",
                            "src/",
                            "tests/",
                            "scripts/",
                        ],
                    ],
                ),
                ("Architectural rules", [[python, "scripts/lint_rules.py"]]),
                ("Translation audit", [[python, "scripts/i18n.py", "audit", "--strict"]]),
                ("Plugin validation", [[python, "scripts/validate_plugin.py", "--all"]]),
                (
                    "Static types (configured exclusions apply)",
                    [["pyright"]],
                ),
            ]
        )
    if profile in APPLICATION_PROFILES:
        steps.append(
            (
                "Application tests",
                [
                    [
                        *pytest_command,
                        "--no-header",
                        "--ignore=" + str(root / "tests/docker"),
                        *test_args,
                    ]
                ],
            )
        )
    if profile == "docker":
        targets = [
            "docker/",
            "tests/docker/",
            "scripts/docker_integration.py",
            "scripts/docker_build.py",
            "src/dunamodmanager/core/dev/",
        ]
        steps.extend(
            [
                (
                    "Docker formatting and lint",
                    [["ruff", "format", "--check", *targets], ["ruff", "check", *targets]],
                ),
                (
                    "Docker static types",
                    [
                        [
                            "pyright",
                            "docker/",
                            "scripts/docker_integration.py",
                            "scripts/docker_build.py",
                            "src/dunamodmanager/core/dev/",
                        ]
                    ],
                ),
                (
                    "Docker shell checks",
                    [
                        [
                            "shellcheck",
                            "docker/run.sh",
                            "docker/entrypoint.sh",
                            "docker/tests/smoke_test.sh",
                        ]
                    ],
                ),
                (
                    "Docker environment tests (daemon-free)",
                    [
                        [
                            *pytest_command,
                            "--ignore=" + str(root / IMAGE_TEST_MODULE),
                            *test_args,
                        ]
                    ],
                ),
            ]
        )
    if profile == "docker-images":
        steps.append(
            (
                "Docker image tests (required, no implicit builds)",
                [
                    [
                        *pytest_command,
                        *test_args,
                    ]
                ],
            )
        )
    if profile in {"packaging", "ci"}:
        steps.extend(
            [
                (
                    "Shell script checks",
                    [
                        [
                            "shellcheck",
                            "install.sh",
                            "uninstall.sh",
                        ]
                    ],
                ),
                (
                    "AppStream metadata",
                    [
                        [
                            "appstreamcli",
                            "validate",
                            "--no-net",
                            "share/com.github.dunarand.dunamodmanager.metainfo.xml",
                        ]
                    ],
                ),
            ]
        )
        templates = sorted((root / "share").glob("*.desktop.in"))
        commands = [["desktop-file-validate", str(artifact_dir / path.stem)] for path in templates]
        steps.append(("Desktop metadata", commands or [["desktop-file-validate"]]))
    return steps


def render_desktop_entry(root: Path, python: str, target: Path) -> None:
    # Match the desktop entry installed by install.sh.
    exec_argument = "".join(
        "\\" + char if char in '\\"`$' else char for char in python.replace("%", "%%")
    )
    replacements = {
        "@VENV_PYTHON@": desktop_keyfile_string(f'"{exec_argument}"'),
        "@PROJECT_DIR@": desktop_keyfile_string(str(root)),
    }
    template = root / "share" / (target.name + ".in")
    contents = re.sub(
        r"@VENV_PYTHON@|@PROJECT_DIR@",
        lambda match: replacements[match[0]],
        template.read_text(encoding="utf-8"),
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=target.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def preflight_command(
    root: Path,
    command: list[str],
    python: str,
    python_ready: bool,
    profile: str,
    env: dict[str, str],
    resolved_tools: dict[str, tuple[str, str | None]],
) -> tuple[list[str], str | None]:
    executable = command[0]
    if executable == python:
        if not python_ready:
            return command, f"Project Python is missing at {python}. Run just setup."
        module = {
            "-m": "pytest",
            "scripts/i18n.py": "yaml",
            "scripts/validate_plugin.py": "yaml",
        }.get(command[1])
        # When QA uses its own interpreter, inspect the import path without loading the module.
        if module and python == sys.executable and PathFinder.find_spec(module) is None:
            package = "PyYAML" if module == "yaml" else module
            return command, f"Project Python is missing {package}. Run just setup."
        if not _is_pytest_command(command):
            return command, None
        if env.get("DMM_TEST_FORCE_EXIT") == "1":
            return command, (
                "Unset DMM_TEST_FORCE_EXIT for completion checks. The tests require normal finalization."
            )
        if command[2] == XVFB_TEST_MODULE and not shutil.which("bwrap"):
            return command, "--xvfb requires Bubblewrap (bwrap) on PATH."
        if profile != "docker-images":
            return command, None
        if not all(env.get(key) for key in ("DMM_DOCKER_IMAGE", "DMM_DOCKER_UID_IMAGE")):
            return (
                command,
                "Set DMM_DOCKER_IMAGE and DMM_DOCKER_UID_IMAGE to explicitly built images.",
            )
        executable = "docker"
    elif command == ["desktop-file-validate"]:
        return (
            command,
            f"No desktop templates found in {root / 'share'}. Restore the checkout's templates.",
        )

    if executable not in resolved_tools:
        try:
            resolved_tools[executable] = find_tool(executable, root), None
        except FileNotFoundError as error:
            resolved_tools[executable] = executable, str(error)
    path, error = resolved_tools[executable]
    return (command if executable == "docker" else [path, *command[1:]]), error


def verify_image_results(root: Path, cases: list[ET.Element], *, narrowed: bool) -> None:
    """Require successful executed image tests and complete coverage unless explicitly narrowed."""
    module = root / IMAGE_TEST_MODULE
    expected = {
        node.name
        for node in ast.parse(module.read_text()).body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    }
    executed = {case.get("name", "").split("[", 1)[0] for case in cases}
    valid_selection = executed <= expected if narrowed else executed == expected
    if (
        not expected
        or not executed
        or not valid_selection
        or any(
            case.find(tag) is not None for case in cases for tag in ("skipped", "failure", "error")
        )
    ):
        raise ValueError("Required image tests were missing, skipped, or unsuccessful")


def verify_test_results(root: Path, report: Path, profile: str, *, narrowed: bool) -> None:
    if not report.with_name("session-complete").is_file():
        raise ValueError("pytest did not complete an execution session with QA lane checks active")
    cases = ET.parse(report).findall(".//testcase")
    if profile == "docker-images":
        verify_image_results(root, cases, narrowed=narrowed)
    elif not cases or not any(case.find("skipped") is None for case in cases):
        raise ValueError("pytest reported no executed test cases")
    elif any(case.find(tag) is not None for case in cases for tag in ("failure", "error")):
        raise ValueError("pytest reported unsuccessful test cases")


def strip_pytest_progress(output: str) -> str:
    """Remove pytest progress dot/percentage blocks from failure output."""
    progress_line = re.compile(r"^(?:[.sFxXEFoP\s]*\[\s*\d+%\]|[.sFxXEFoP]{2,}[.sFxXEFoP\s]*)$")
    cleaned_lines = [line for line in output.splitlines() if not progress_line.match(line)]
    return "\n".join(cleaned_lines).strip()


def failure_excerpt(output: str, *, compact: bool, pytest_log: bool) -> str:
    """Keep the first traceback for each repeated pytest setup error."""
    lines = strip_pytest_progress(output).splitlines() if pytest_log else output.splitlines()
    shown = []
    seen_setup = set()
    seen_summaries = set()
    repeated = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if re.match(r"^_+ ERROR at setup of .+ _+$", line):
            end = index + 1
            while end < len(lines) and not re.match(r"^(?:_+ .+ _+|=+ .+ =+)$", lines[end]):
                end += 1
            traceback = lines[index + 1 : end]
            cause = tuple(
                part.strip()
                for part in traceback
                if part.startswith("E ") or re.match(r"^\S+:\d+: ", part)
            )
            if cause and cause in seen_setup:
                repeated += 1
            else:
                if cause:
                    seen_setup.add(cause)
                shown.extend(lines[index:end])
            index = end
            continue
        if pytest_log and line.startswith("ERROR ") and " - " in line:
            cause_summary = line.partition(" - ")[2]
            if cause_summary in seen_summaries:
                index += 1
                continue
            seen_summaries.add(cause_summary)
        shown.append(line)
        index += 1
    # Bound both line count and line length even when a command emits a huge traceback.
    limit = 12 if compact else 24
    if len(shown) > limit:
        shown = [*shown[: limit - 4], "[More output in full log]", *shown[-3:]]
    if repeated:
        shown.append(f"[Consolidated {repeated} repeated setup tracebacks from this excerpt]")
    return "\n".join(line if len(line) <= 320 else line[:317] + "..." for line in shown)


def test_totals(report: Path) -> str:
    try:
        suites = list(ET.parse(report).iter("testsuite"))
        total, failed, errors, skipped = (
            sum(int(suite.attrib[field]) for suite in suites)
            for field in ("tests", "failures", "errors", "skipped")
        )
    except OSError, ET.ParseError, KeyError, ValueError:
        return ""
    passed = total - failed - errors - skipped
    tests = "test" if total == 1 else "tests"
    return f"{total} {tests}: {passed} passed, {failed} failed, {errors} errors, {skipped} skipped"


def coverage_total(log_path: Path) -> str:
    """Read the pytest-cov terminal TOTAL row even when the console excerpt omits it."""
    try:
        with log_path.open(errors="replace") as stream:
            for line in stream:
                match = re.fullmatch(
                    r"TOTAL\s+(\d+)\s+(\d+)(?:\s+\d+)*\s+(\d+(?:\.\d+)?%)\s*", line
                )
                if match:
                    statements, missed, percent = match.groups()
                    return f"{percent} ({statements} {'statement' if statements == '1' else 'statements'}, {missed} missed)"
    except OSError:
        pass
    return ""


def extract_diagnostics(output: str | Iterable[str], root: Path) -> list[str]:
    """Keep diagnostic locations so additional failures at new call sites stay visible."""
    diagnostics = set()
    for line in output.splitlines() if isinstance(output, str) else output:
        line = line.strip().replace(str(root) + "/", "")
        if re.search(r"(\berror:|\bwarning:|^FAILED |^ERROR |Would reformat:|\.py:\d+:\d+:)", line):
            diagnostics.add(line)
    return sorted(diagnostics)


def compare_diagnostics(current: dict, previous: dict) -> dict:
    """Only compare identical scopes and completed command sets."""

    def completed(summary):
        return {
            (c["group"], tuple(c.get("command_key", [])), i)
            for i, c in enumerate(summary["checks"])
            if c["status"] in {"passed", "failed"}
        }

    if current["scope"] != previous.get("scope") or completed(current) != completed(previous):
        return {"comparable": False}

    def inventory(summary):
        return {c["group"] + ": " + d for c in summary["checks"] for d in c["diagnostics"]}

    now, before = inventory(current), inventory(previous)
    return {
        "comparable": True,
        "new": sorted(now - before),
        "unchanged": sorted(now & before),
        "resolved": sorted(before - now),
    }


def write_summary(path: Path, summary: dict) -> None:
    """Replace summaries atomically so interrupted writes cannot become baselines."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(summary, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compact", "-c", action="store_true")
    parser.add_argument(
        "--xvfb",
        action="store_true",
        help="Run application tests with Xvfb inside Bubblewrap (default: Broadway)",
    )
    parser.add_argument("--keep-going", "-k", action="store_true")
    parser.add_argument(
        "--profile",
        choices=("full", "static", "tests", "packaging", "ci", "docker", "docker-images"),
        default="full",
    )
    parser.add_argument(
        "--plan",
        action="store_true",
        help="Show checks, prerequisites and artifacts without executing",
    )
    parser.add_argument(
        "--check-only", action="store_true", help="Compatibility alias; checks are always read-only"
    )
    parser.add_argument(
        "--skip-tests", action="store_true", help="Run static checks instead of the full profile"
    )
    parser.add_argument(
        "--timeout", type=float, default=900, help="Per-command deadline in seconds (default: 900)"
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        help="Store full command logs here (default: .pytest_cache/qa/<run>)",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print interpreter, exclusions, and executed commands",
    )
    parser.add_argument("--json-summary", type=Path, help="Also write the JSON result to this path")
    parser.add_argument(
        "--compare-to",
        type=Path,
        help="Compare diagnostics with an earlier QA JSON summary; failures still fail",
    )
    raw = sys.argv[1:]
    separator = raw.index("--") if "--" in raw else len(raw)
    args = parser.parse_args(raw[:separator])
    test_args = raw[separator + 1 :]
    if args.timeout <= 0 or not math.isfinite(args.timeout):
        parser.error("--timeout must be finite and greater than zero")
    if args.skip_tests:
        if args.profile != "full":
            parser.error(
                "--skip-tests is only supported with the default full profile; use --profile"
            )
        args.profile = "static"
    if args.xvfb and args.profile not in APPLICATION_PROFILES:
        parser.error("--xvfb requires the full, tests, or ci profile")
    if test_args and args.profile not in TEST_PROFILES:
        parser.error("pytest arguments require a profile that runs tests")
    root = Path(__file__).resolve().parent.parent
    log_dir = args.log_dir
    run_name = "<run>" if args.plan else f"{time.time_ns()}-{os.getpid()}"
    fallback = None
    if not log_dir:
        env_log_dir = os.environ.get("DMM_QA_LOG_DIR")
        if env_log_dir:
            log_dir = Path(env_log_dir) / run_name
        else:
            log_dir = root / ".pytest_cache" / "qa" / run_name
            cache_base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
            fallback = cache_base / "dunamodmanager" / "qa" / run_name
            if not args.plan:
                try:
                    log_dir.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryFile(dir=log_dir):
                        pass
                except OSError:
                    log_dir = fallback
    scope = {
        "profile": args.profile,
        "pytest_args": test_args,
        "narrowed": bool(test_args) or args.profile in {"static", "tests", "packaging"},
        "lane": "docker" if args.profile in {"docker", "docker-images"} else "application",
        "tests_run": args.profile in TEST_PROFILES,
    }

    try:
        log_dir = log_dir.expanduser().resolve()
        if not args.plan:
            log_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=log_dir):
                pass
        elif log_dir.exists() and not log_dir.is_dir():
            raise ValueError("not a directory")
    except (OSError, RuntimeError, ValueError) as error:
        print(f"[QA] Invalid log directory {log_dir}: {error}", file=sys.stderr)
        return 2

    primary_summary = log_dir / "summary.json"
    if primary_summary.is_symlink() or (primary_summary.exists() and not primary_summary.is_file()):
        print(f"[QA] Invalid QA summary destination: {primary_summary}", file=sys.stderr)
        return 2
    destinations = [primary_summary]

    def publish_summary(result: dict) -> bool:
        written = []
        errors = []
        for destination in reversed(destinations):
            try:
                write_summary(destination, result)
            except OSError as error:
                message = f"Cannot write summary {destination}: {error}"
                print(f"[QA] {message}", file=sys.stderr)
                if not result["exit_code"]:
                    result["exit_code"] = 2
                errors.append(message)
                result["summary_errors"] = errors
                for previous in written:
                    try:
                        write_summary(previous, result)
                    except OSError as retry_error:
                        print(
                            f"[QA] Cannot update summary {previous}: {retry_error}", file=sys.stderr
                        )
            else:
                written.append(destination)
        return not errors

    def configuration_failure(message: str) -> int:
        print(f"[QA] {message}", file=sys.stderr)
        result = {
            "version": 1,
            "scope": scope,
            "checks": [],
            "exit_code": 2,
            "configuration_error": message,
        }
        if not args.plan:
            publish_summary(result)
        return 2

    try:
        if args.json_summary:
            destination = args.json_summary.expanduser().resolve()
            if destination.exists() and not destination.is_file():
                raise ValueError(f"{destination} is not a regular file")
            if destination != destinations[0]:
                if destination.is_relative_to(log_dir / "metadata"):
                    raise ValueError(f"{destination} overlaps QA metadata")
                if not args.plan:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryFile(dir=destination.parent):
                        pass
                destinations.append(destination)
        if args.compare_to:
            args.compare_to = args.compare_to.expanduser().resolve()
    except (OSError, RuntimeError, ValueError) as error:
        return configuration_failure(f"Invalid summary destination or baseline path: {error}")

    try:
        project_config = tomllib.loads((root / "pyproject.toml").read_text())
    except (OSError, ValueError) as error:
        return configuration_failure(f"Cannot read QA configuration: {error}")
    pyright_config = project_config.get("tool", {}).get("pyright", {})
    exclusions = [
        f"{key}: {path}" for key in ("ignore", "exclude") for path in pyright_config.get(key, [])
    ]
    for environment in pyright_config.get("executionEnvironments", []):
        for key, value in environment.items():
            if key.startswith("report") and (value == "none" or value is False):
                exclusions.append(f"{environment.get('root', '.')} : {key}={value}")
    scope["pyright_exclusions"] = exclusions
    candidate = root / ".venv" / "bin" / "python"
    python_ready = candidate.is_file() and os.access(candidate, os.X_OK)
    python = str(candidate) if python_ready or args.profile != "packaging" else sys.executable
    python_ready = python_ready or args.profile == "packaging"
    env = os.environ.copy()
    env.setdefault("GSK_RENDERER", "cairo")
    env.setdefault("GTK_A11Y", "test")
    env["PYTHONUNBUFFERED"] = "1"
    env["PYTHONPATH"] = str(root / "src")
    if args.compact:
        env["DMM_QA_COMPACT"] = "1"
    else:
        env.pop("DMM_QA_COMPACT", None)

    steps = build_steps(root, python, args.profile, test_args, log_dir / "metadata", xvfb=args.xvfb)
    checks: list[dict] = []
    resolved_tools: dict[str, tuple[str, str | None]] = {}
    for index, (name, commands) in enumerate(steps, 1):
        for number, command in enumerate(commands, 1):
            command, error = preflight_command(
                root, command, python, python_ready, args.profile, env, resolved_tools
            )
            check = {
                "group": name,
                "command": command,
                "command_key": [
                    part.replace(str(log_dir), "<log_dir>").replace(str(root) + "/", "")
                    for part in command
                ],
                "status": "not_run",
                "exit_code": None,
                "log": str(log_dir / f"{index}-{number}.log"),
                "diagnostics": [],
            }
            if error:
                check["reason"] = error
            checks.append(check)

    blocked = [check for check in checks if "reason" in check]
    if blocked and not (args.keep_going or args.plan):
        return configuration_failure(f"Configuration failure: {blocked[0]['reason']}")
    if args.verbose:
        print(f"[QA] Python: {python}")
        print(f"[QA] Pyright diagnostic exclusions: {exclusions}")
    baseline = None
    if args.compare_to:
        try:
            baseline = json.loads(args.compare_to.read_text())
            if (
                not isinstance(baseline, dict)
                or baseline.get("version") != 1
                or not isinstance(baseline.get("scope"), dict)
                or not isinstance(baseline.get("checks"), list)
            ):
                raise ValueError("unsupported QA summary")
            for check in baseline["checks"]:
                if (
                    not isinstance(check, dict)
                    or not isinstance(check.get("group"), str)
                    or check.get("status") not in {"passed", "failed", "not_run"}
                    or not isinstance(check.get("diagnostics"), list)
                    or not all(isinstance(d, str) for d in check["diagnostics"])
                    or not isinstance(check.get("command_key", []), list)
                    or not all(isinstance(part, str) for part in check.get("command_key", []))
                ):
                    raise ValueError("invalid check record")
        except (OSError, ValueError, AttributeError) as error:
            return configuration_failure(f"Invalid comparison summary: {error}")
    for check in checks:
        log_path = Path(check["log"])
        if log_path in destinations:
            destinations.remove(log_path)
            return configuration_failure(
                f"Summary destination overlaps a QA command log: {log_path}"
            )
        if log_path.is_symlink() or (log_path.exists() and not log_path.is_file()):
            return configuration_failure(f"Invalid QA command log destination: {log_path}")
    if args.plan:
        print(f"[QA] Plan for profile={args.profile}; narrowed={scope['narrowed']}")
        print(f"[QA] Summary: {', '.join(map(str, destinations))}")
        if fallback is not None:
            print(f"[QA] Fallback artifact directory if checkout cache is unwritable: {fallback}")
        if scope["tests_run"]:
            print(f"[QA] JUnit: {log_dir / 'pytest-<session>' / 'pytest.xml'}")
            print("[QA] Test commands require the project's pytest environment.")
        if args.profile in {"full", "static", "ci"}:
            print("[QA] Translation and plugin checks require PyYAML in the project environment.")
        if args.xvfb:
            print("[QA] --xvfb requires Bubblewrap and namespace support. GUI tests require Xvfb.")
        elif args.profile in APPLICATION_PROFILES:
            print("[QA] Selected GUI tests require gtk4-broadwayd (libgtk-4-bin on Debian/Ubuntu).")
        if args.profile == "docker-images":
            print(
                "[QA] Image tests require Docker daemon access and built images named by "
                "DMM_DOCKER_IMAGE and DMM_DOCKER_UID_IMAGE."
            )
        for check in checks:
            print(f"[QA] {check['group']}: {shlex.join(check['command'])}")
            print(f"  Log: {check['log']}")
            if check.get("reason"):
                print(f"  Blocked: {check['reason']}")
        return 2 if blocked else 0

    test_check = next((check for check in checks if _is_pytest_command(check["command"])), None)
    if test_check is not None and not test_check.get("reason"):
        try:
            junit = Path(tempfile.mkdtemp(prefix="pytest-", dir=log_dir)) / "pytest.xml"
        except OSError as error:
            message = f"Cannot create pytest artifact directory: {error}"
            if not args.keep_going:
                return configuration_failure(message)
            test_check["reason"] = message
        else:
            test_check["junit"] = str(junit)
            env["DMM_QA_JUNIT"] = str(junit)
            env["DMM_QA_PYTEST_PROFILE"] = args.profile
    summary = {"version": 1, "scope": scope, "checks": checks, "exit_code": 1}
    run_started = time.monotonic()
    exit_code = 0
    stopped = False
    interrupted = False
    blocked_groups: dict[str, set[str]] = {}
    try:
        for check in checks:
            name, command = check["group"], check["command"]
            if reason := check.get("reason"):
                blocked_groups.setdefault(reason, set()).add(name)
                exit_code = exit_code or 2
                continue
            if stopped:
                continue
            label = f"{name} ({command[1]})" if command[1:2] in (["format"], ["check"]) else name
            if not args.compact:
                print(f"[QA] {label}...", flush=True)
            if args.verbose:
                print(f"[QA] {shlex.join(command)}", flush=True)
            started = time.monotonic()
            log_path = Path(check["log"])
            is_pytest = "junit" in check
            live_output = is_pytest and not args.compact
            runner_error = False

            try:
                if name == "Desktop metadata":
                    render_desktop_entry(root, python, Path(command[1]))
                code, output = run_command(
                    command,
                    cwd=root,
                    env=env,
                    log_path=log_path,
                    timeout=args.timeout,
                    live_output=live_output,
                )
            except OSError as error:
                runner_error = True
                code, output = 2, str(error)
                try:
                    log_path.write_text(output + "\n", encoding="utf-8")
                except OSError:
                    pass
            if code == 0 and is_pytest:
                try:
                    verify_test_results(
                        root, Path(check["junit"]), args.profile, narrowed=bool(test_args)
                    )
                except (OSError, ValueError, ET.ParseError) as error:
                    runner_error = True
                    code, output = (
                        1,
                        f"Test result verification failed: {error}\nFull log: {log_path}",
                    )
            check["duration_s"] = time.monotonic() - started
            check.update(status="failed" if code else "passed", exit_code=code)
            try:
                with log_path.open(errors="replace") as stream:
                    check["diagnostics"] = extract_diagnostics(stream, root)
            except OSError:
                check["diagnostics"] = extract_diagnostics(output, root)
            details = f"{check['duration_s']:.1f}s"
            if is_pytest and (totals := test_totals(Path(check["junit"]))):
                details += f", {totals}"
            if code:
                exit_code = exit_code or (code if code > 0 else 1)
                print(f"[QA] {name} FAILED ({code}): {details}", flush=True)
                if not live_output or runner_error:
                    excerpt = failure_excerpt(
                        output.partition(f"\nFull log: {log_path}")[0],
                        compact=args.compact,
                        pytest_log=is_pytest,
                    )
                    if excerpt:
                        print(excerpt, flush=True)
                print(f"[QA] Full log: {log_path}", flush=True)
                stopped = not args.keep_going
            elif not live_output and (not args.compact or is_pytest):
                print(f"[QA] {label} passed ({details})", flush=True)
            if is_pytest and not live_output and (coverage := coverage_total(log_path)):
                print(f"[QA] Coverage: {coverage}", flush=True)
        for reason, groups in blocked_groups.items():
            print(f"[QA] Skipped {', '.join(sorted(groups))}: {reason}", file=sys.stderr)
        if baseline is not None:
            summary["comparison"] = compare_diagnostics(summary, baseline)
            comparison = summary["comparison"]
            if comparison["comparable"]:
                print(
                    f"[QA] Diagnostics: {len(comparison['new'])} new, "
                    f"{len(comparison['unchanged'])} unchanged, "
                    f"{len(comparison['resolved'])} resolved"
                )
            else:
                print("[QA] Diagnostic comparison unavailable: scope or executed checks differ")
    except KeyboardInterrupt:
        interrupted = True
        exit_code = 130
        raise
    finally:
        summary["exit_code"] = exit_code or (
            1 if any(c["status"] == "not_run" for c in checks) else 0
        )
        published = publish_summary(summary)
        if interrupted and published:
            print(f"[QA] JSON summary: {destinations[-1]}", flush=True)
        if not published and not exit_code:
            exit_code = 2
    elapsed = time.monotonic() - run_started
    if exit_code:
        print(
            f"[QA] Failed in {elapsed:.1f}s; profile={args.profile}; "
            f"narrowed={scope['narrowed']}; logs: {log_dir}"
        )
    else:
        label = "pytest selection forwarded" if test_args else "default test collection"
        if not scope["tests_run"]:
            label = "tests skipped"
        groups = "check group" if len(steps) == 1 else "check groups"
        print(
            f"✓ QA profile={args.profile} passed ({len(steps)} {groups}, {label}, {elapsed:.1f}s)."
        )
    if published:
        print(f"[QA] JSON summary: {destinations[-1]}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
