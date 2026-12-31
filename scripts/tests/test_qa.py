"""Behavioral regressions for read-only QA orchestration and process handling."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from textwrap import dedent

import pytest
import qa


@pytest.fixture(autouse=True)
def _isolate_github_actions_env(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    which = shutil.which
    monkeypatch.setattr(
        qa.shutil, "which", lambda name: "/fixture/bwrap" if name == "bwrap" else which(name)
    )


def test_default_gate_does_not_reformat_source(tmp_path, monkeypatch, capsys):
    for folder in ("src", "tests", "scripts", ".venv/bin"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[tool.pyright]\nignore = []\n")
    source = tmp_path / "src" / "example.py"
    original = "result=  1\n"
    source.write_text(original)
    ruff = shutil.which("ruff") or str(Path(sys.executable).parent / "ruff")
    (tmp_path / ".venv/bin/ruff").symlink_to(ruff)
    (tmp_path / ".venv/bin/python").symlink_to(sys.executable)
    monkeypatch.setattr(qa, "__file__", str(tmp_path / "scripts/qa.py"))
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact"])
    monkeypatch.setattr(
        qa, "find_tool", lambda name, root: ruff if name == "ruff" else sys.executable
    )
    assert qa.main() != 0
    assert source.read_text() == original
    assert "Formatting and lint FAILED" in capsys.readouterr().out


@pytest.mark.parametrize("keep_going", [False, True])
def test_plugin_failure_propagates_and_controls_later_checks(monkeypatch, capsys, keep_going):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        return (7, "invalid plugin") if "scripts/validate_plugin.py" in command else (0, "")

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--compact", *(["--keep-going"] if keep_going else [])]
    )
    assert qa.main() == 7
    assert any("scripts/lint_rules.py" in command for command in commands)
    assert any("scripts/i18n.py" in command for command in commands)
    assert any(qa._is_pytest_command(command) for command in commands) is keep_going
    assert "invalid plugin" in capsys.readouterr().out


def test_skip_and_narrowed_runs_report_their_scope(monkeypatch, capsys):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if qa._is_pytest_command(command):
            record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--skip-tests"])
    assert qa.main() == 0
    assert not any(qa._is_pytest_command(command) for command in commands)
    assert "tests skipped" in capsys.readouterr().out
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--compact", "--profile", "tests", "--", "-k", "example"]
    )
    assert qa.main() == 0
    assert commands[-1][-2:] == ["-k", "example"]
    assert "pytest selection forwarded" in capsys.readouterr().out


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_invalid_deadlines_do_not_launch_commands(monkeypatch, value):
    monkeypatch.setattr(sys, "argv", ["qa.py", "--timeout", value])
    with pytest.raises(SystemExit) as error:
        qa.main()
    assert error.value.code == 2


def test_missing_tool_reports_configuration_failure(monkeypatch, capsys):
    def missing(name, root):
        raise FileNotFoundError("missing required tool")

    monkeypatch.setattr(qa, "find_tool", missing)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact"])
    assert qa.main() == 2
    assert "missing required tool" in capsys.readouterr().err


def test_managed_tool_does_not_silently_use_global_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/" + name)
    with pytest.raises(FileNotFoundError):
        qa.find_tool("ruff", tmp_path)
    assert qa.find_tool("shellcheck", tmp_path) == "/usr/bin/shellcheck"


def test_packaging_validates_desktop_template_in_checkout_with_spaces_and_percent(tmp_path):
    root = tmp_path / "checkout with 100% mods"
    share = root / "share"
    share.mkdir(parents=True)
    template = "com.github.dunarand.dunamodmanager.desktop.in"
    shutil.copyfile(Path(qa.__file__).resolve().parents[1] / "share" / template, share / template)
    validator = shutil.which("desktop-file-validate")

    python = root / ".venv/bin/python"
    steps = dict(qa.build_steps(root, str(python), "packaging", [], tmp_path / "artifacts"))
    [command] = steps["Desktop metadata"]
    target = Path(command[-1])
    assert not target.exists()
    qa.render_desktop_entry(root, str(python), target)
    rendered = target.read_text()
    exec_argument = str(python).replace("%", "%%")
    assert f'Exec=/usr/bin/env "{exec_argument}" -m dunamodmanager.cli %u' in rendered.splitlines()
    assert f"Path={root}" in rendered.splitlines()
    if validator:
        result = subprocess.run(
            [validator, str(target)], check=False, capture_output=True, text=True
        )
        assert result.returncode == 0, result.stdout + result.stderr


def test_forced_finalization_is_not_accepted_as_a_completion_gate(monkeypatch, capsys):
    monkeypatch.setenv("DMM_TEST_FORCE_EXIT", "1")
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact"])
    assert qa.main() == 2
    assert "Unset DMM_TEST_FORCE_EXIT" in capsys.readouterr().err


def test_live_output_is_visible_before_timeout_and_child_is_terminated(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "timeout.log"
    before_termination = []
    killpg = os.killpg

    def terminate(pid, signal):
        before_termination.append(capsys.readouterr().out)
        killpg(pid, signal)

    monkeypatch.setattr(os, "killpg", terminate)
    code, output = qa.run_command(
        [
            sys.executable,
            "-c",
            "import threading; print('ready', flush=True); threading.Event().wait()",
        ],
        cwd=tmp_path,
        env=os.environ.copy(),
        log_path=path,
        timeout=0.5,
        live_output=True,
    )
    assert code == 124
    assert "ready" in path.read_text()
    assert "process group terminated" in output
    assert "ready\n" in "".join(before_termination)
    assert "process group terminated" in capsys.readouterr().out


def test_large_unicode_output_is_bounded_but_full_log_is_preserved(tmp_path):
    path = tmp_path / "failure.log"
    code, output = qa.run_command(
        [sys.executable, "-c", "print('é' * 100000); raise SystemExit(3)"],
        cwd=tmp_path,
        env=os.environ.copy(),
        log_path=path,
        timeout=10,
    )
    assert code == 3
    assert len(output) < 66000
    assert path.read_text().count("é") == 100000
    assert str(path) in output


def test_missing_executable_returns_failure(tmp_path):
    code, output = qa.run_command(
        [str(tmp_path / "does-not-exist")],
        cwd=tmp_path,
        env=os.environ.copy(),
        log_path=tmp_path / "missing.log",
        timeout=10,
    )
    assert code == 127
    assert "Cannot execute" in output


def test_scripts_marker_does_not_select_application_tests(tmp_path):
    scripts = tmp_path / "scripts/tests"
    scripts.mkdir(parents=True)
    app = tmp_path / "tests"
    app.mkdir()
    (scripts / "conftest.py").write_bytes(Path(__file__).with_name("conftest.py").read_bytes())
    (scripts / "__init__.py").write_text("")
    (tmp_path / "scripts/__init__.py").write_bytes(
        (Path(__file__).resolve().parents[2] / "scripts/__init__.py").read_bytes()
    )
    (app / "__init__.py").write_text("")
    (scripts / "test_tool.py").write_text("def test_tool():\n    assert True\n")
    (app / "docker").mkdir()
    (app / "docker/test_environment.py").write_text("def test_environment():\n    assert True\n")
    (app / "test_application.py").write_text("def test_application():\n    assert True\n")
    (tmp_path / "pyproject.toml").write_bytes(
        (Path(__file__).resolve().parents[2] / "pyproject.toml").read_bytes()
    )
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests",
            "scripts/tests",
            "-q",
            "-m",
            "scripts",
            "--junitxml=results.xml",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    cases = ET.parse(tmp_path / "results.xml").findall(".//testcase")
    assert [case.attrib["name"] for case in cases] == ["test_tool"]
    default_run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--junitxml=default.xml"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert default_run.returncode == 0, default_run.stdout + default_run.stderr
    default_cases = ET.parse(tmp_path / "default.xml").findall(".//testcase")
    assert [case.attrib["name"] for case in default_cases] == ["test_application"]
    ignored = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests",
            "--ignore=" + str(app / "docker"),
            "--junitxml=application.xml",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert ignored.returncode == 0, ignored.stdout + ignored.stderr
    assert [
        case.attrib["name"]
        for case in ET.parse(tmp_path / "application.xml").findall(".//testcase")
    ] == ["test_application"]
    explicit = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/docker", "-q", "--junitxml=docker.xml"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert explicit.returncode == 0, explicit.stdout + explicit.stderr
    assert [
        case.attrib["name"] for case in ET.parse(tmp_path / "docker.xml").findall(".//testcase")
    ] == ["test_environment"]


@pytest.mark.parametrize("profile", ["full", "tests", "ci"])
def test_regular_profiles_select_application_tests_only(monkeypatch, tmp_path, profile):
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    steps = qa.build_steps(
        Path(__file__).resolve().parents[2], sys.executable, profile, [], tmp_path
    )
    commands = [
        command for _, group in steps for command in group if qa._is_pytest_command(command)
    ]
    assert len(commands) == 1
    assert commands[0][1:3] == ["-m", "scripts.pytest_xvfb"]
    assert "scripts/tests" not in commands[0]
    assert "--ignore=" + str(Path(__file__).resolve().parents[2] / "tests/docker") in commands[0]
    assert not any(arg.startswith("--durations") for arg in commands[0])


def test_check_ownership_is_split_between_application_and_docker(monkeypatch, tmp_path):
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    root = Path(__file__).resolve().parents[2]
    app = [
        cmd
        for _, group in qa.build_steps(root, sys.executable, "ci", [], tmp_path)
        for cmd in group
    ]
    docker = [
        cmd
        for _, group in qa.build_steps(root, sys.executable, "docker", [], tmp_path)
        for cmd in group
    ]
    assert all("docker/" not in cmd for cmd in app)
    assert all("docker/run.sh" not in cmd for cmd in app)
    assert any("docker/run.sh" in cmd for cmd in docker)
    assert any("docker/" in cmd and "pyright" in cmd for cmd in docker)
    [docker_tests] = [cmd for cmd in docker if qa._is_pytest_command(cmd)]
    assert "--ignore=" + str(root / qa.IMAGE_TEST_MODULE) in docker_tests
    assert all("--extend-exclude" in cmd for cmd in app if "ruff" in cmd)


def test_image_profile_cannot_silently_skip_missing_setup(monkeypatch, capsys):
    monkeypatch.delenv("DMM_DOCKER_IMAGE", raising=False)
    monkeypatch.delenv("DMM_DOCKER_UID_IMAGE", raising=False)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--profile", "docker-images"])
    monkeypatch.setattr(qa, "run_command", lambda *a, **k: pytest.fail("must not launch"))
    assert qa.main() == 2
    assert "explicitly built images" in capsys.readouterr().err


def test_image_profile_runs_lifecycle_only_through_pytest(tmp_path):
    steps = qa.build_steps(tmp_path, sys.executable, "docker-images", [], tmp_path)
    commands = [cmd for _, group in steps for cmd in group]
    assert len(commands) == 1
    assert "pytest" in commands[0]
    assert not any("scripts/docker_integration.py" in cmd for cmd in commands)


def record_test_results(env, name="test_example"):
    report = Path(env["DMM_QA_JUNIT"])
    report.write_text(f'<testsuite><testcase name="{name}"/></testsuite>')
    report.with_name("session-complete").touch()


@pytest.mark.parametrize("tool", ["ruff", "pyright", "shellcheck"])
def test_shared_docker_check_failure_still_fails_with_keep_going(tmp_path, monkeypatch, tool):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if qa._is_pytest_command(command):
            record_test_results(kwargs["env"])
        return (7, "shared check failed") if command[0] == tool else (0, "")

    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--compact", "--keep-going", "--profile", "docker", "--log-dir", str(tmp_path)],
    )
    assert qa.main() == 7
    assert any(qa._is_pytest_command(command) for command in commands)
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["exit_code"] == 7
    assert any(check["status"] == "failed" for check in summary["checks"])


def test_image_profile_forwards_selection_and_reports_narrowed_scope(tmp_path, monkeypatch):
    commands = []
    log_dir = tmp_path / "logs"

    def execute(command, **kwargs):
        commands.append(command)
        record_test_results(
            kwargs["env"], "test_broadway_docker_stop_runs_cleanup_without_sigkill[docker-stop]"
        )
        return 0, "selected test passed"

    monkeypatch.setenv("DMM_DOCKER_IMAGE", "test:base")
    monkeypatch.setenv("DMM_DOCKER_UID_IMAGE", "test:uid")
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--compact",
            "--profile",
            "docker-images",
            "--log-dir",
            str(log_dir),
            "--",
            "-k",
            "docker-stop",
        ],
    )
    assert qa.main() == 0
    assert commands[0][-2:] == ["-k", "docker-stop"]
    summary = json.loads((log_dir / "summary.json").read_text())
    assert summary["scope"]["narrowed"] is True
    assert summary["scope"]["pytest_args"] == ["-k", "docker-stop"]
    assert summary["checks"][0]["status"] == "passed"


@pytest.fixture
def display_session(tmp_path):
    """Exercise the repository conftest through a fresh, synthetic pytest session."""
    root = Path(__file__).resolve().parents[2]
    tests = tmp_path / "tests"
    tests.mkdir()
    shutil.copyfile(root / "tests/conftest.py", tests / "conftest.py")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\ntestpaths = tests\nmarkers = gui: requires a private display\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    broadway = bin_dir / "gtk4-broadwayd"
    broadway.write_text(
        f"#!{sys.executable}\n"
        "import os, socket, sys, threading\n"
        "with open('launches', 'a') as log: log.write('started\\n')\n"
        "assert all(key not in os.environ for key in "
        "('DISPLAY', 'WAYLAND_DISPLAY', 'BROADWAY_DISPLAY'))\n"
        "if os.environ['PROBE_SERVER'] == 'fail':\n"
        "    sys.exit('fixture display socket bind denied')\n"
        "with socket.socket(socket.AF_UNIX) as gdk, socket.socket(socket.AF_UNIX) as http:\n"
        "    gdk.bind(os.path.join(os.environ['XDG_RUNTIME_DIR'], 'broadway2.socket'))\n"
        "    http.bind(sys.argv[2])\n"
        "    gdk.listen()\n"
        "    http.listen()\n"
        "    threading.Event().wait()\n"
    )
    broadway.chmod(0o700)

    def write_test(relative, source):
        path = tests / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(dedent(source))

    def run(*args, server="ready"):
        env = os.environ | {
            "PYTHONPATH": os.pathsep.join(map(str, (root, root / "src"))),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "PYTEST_ADDOPTS": "",
            "DISPLAY": ":123",
            "WAYLAND_DISPLAY": "host-wayland",
            "BROADWAY_DISPLAY": ":123",
            "GDK_BACKEND": "wayland",
            "DMM_TEST_DISPLAY": "auto",
            "PROBE_SERVER": server,
            "PATH": str(bin_dir),
        }
        for setting in ("PYTEST_PLUGINS", "DMM_TEST_FORCE_EXIT", "DMM_QA_COMPACT"):
            env.pop(setting, None)
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-q", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    return write_test, run, tmp_path / "launches"


@pytest.mark.parametrize("relative", ["gui/test_cleanup.py", "test_cleanup.py"])
def test_gtk_cleanup_handles_unavailable_toolkit(display_session, relative):
    write_test, run, launches = display_session
    mark = "pytestmark = pytest.mark.gui" if relative == "test_cleanup.py" else ""
    write_test(
        relative,
        f"""
        import os
        import sys
        import pytest

        assert os.environ["BROADWAY_DISPLAY"] == ":1"
        {mark}
        sys.modules["gi"] = None

        def test_runs_without_toolkit():
            assert os.environ["BROADWAY_DISPLAY"] == ":1"
        """,
    )
    result = run(f"tests/{relative}::test_runs_without_toolkit")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 passed" in result.stdout
    assert launches.read_text() == "started\n"


def test_missing_display_stops_before_constructing_widgets(display_session):
    write_test, run, _ = display_session
    write_test(
        "gui/test_cleanup.py",
        """
        import sys
        from types import SimpleNamespace

        sys.modules["gi"] = SimpleNamespace(require_version=lambda *_: None)
        sys.modules["gi.repository"] = SimpleNamespace(
            Adw=SimpleNamespace(init=lambda: None),
            Gdk=SimpleNamespace(Display=SimpleNamespace(get_default=lambda: None)),
            Gtk=object(),
        )

        def test_widget():
            raise AssertionError("GUI test ran without a display")
        """,
    )
    result = run("tests/gui")
    assert result.returncode == 4, result.stdout + result.stderr
    assert "GTK could not connect to the private display" in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("selection", "cached_failure", "exit_code", "attempted"),
    [
        (["-m", "not gui"], None, 0, False),
        (["-k", "backend"], None, 0, True),
        (["-m", "gui"], None, 4, True),
        (["--lf"], "test_backend", 0, True),
        (["--lf"], "test_gui[0]", 4, True),
    ],
)
def test_display_startup_failure_respects_pytest_selection(
    display_session, selection, cached_failure, exit_code, attempted
):
    write_test, run, launches = display_session
    write_test(
        "test_mixed.py",
        """
        import os
        import pytest

        def test_backend():
            assert all(key not in os.environ for key in
                       ("DISPLAY", "WAYLAND_DISPLAY", "BROADWAY_DISPLAY"))

        @pytest.mark.gui
        @pytest.mark.parametrize("number", range(5))
        def test_gui(number):
            raise AssertionError("GUI test ran without a display")
        """,
    )
    if cached_failure:
        cache = launches.parent / ".pytest_cache/v/cache"
        cache.mkdir(parents=True)
        (cache / "lastfailed").write_text(
            json.dumps({f"tests/test_mixed.py::{cached_failure}": True})
        )
    result = run(*selection, server="fail")
    assert result.returncode == exit_code, result.stdout + result.stderr
    assert launches.exists() is attempted
    if attempted:
        assert launches.read_text() == "started\n"
    if exit_code:
        output = result.stdout + result.stderr
        assert output.count("fixture display socket bind denied") == 1
        assert "GTK display unavailable" in output
        assert "ERROR at setup" not in result.stdout
    else:
        assert "1 passed" in result.stdout


def test_explicit_broadway_does_not_require_bubblewrap(monkeypatch, capsys):
    commands = []
    monkeypatch.setenv("GDK_BACKEND", "wayland")
    monkeypatch.setattr(
        shutil, "which", lambda name: "/fixture/xvfb-run" if name == "xvfb-run" else None
    )

    def execute(command, **kwargs):
        commands.append((command, kwargs["env"]))
        record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setenv("DMM_TEST_DISPLAY", "xvfb")
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--broadway", "--profile", "tests"])
    assert qa.main() == 0
    assert commands[0][0][1:3] == ["-m", "pytest"]
    assert commands[0][1]["GDK_BACKEND"] == "wayland"
    assert commands[0][1]["DMM_TEST_DISPLAY"] == "broadway"
    assert os.environ["GDK_BACKEND"] == "wayland"
    assert "profile=tests passed" in capsys.readouterr().out


@pytest.mark.parametrize("flags", [[], ["--xvfb"]])
def test_qa_xvfb_uses_isolated_launcher_and_verifies_junit(tmp_path, monkeypatch, flags):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(
        qa.shutil, "which", lambda name: "/fixture/bwrap" if name == "bwrap" else None
    )
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--compact",
            *flags,
            "--profile",
            "tests",
            "--log-dir",
            str(tmp_path),
            "--",
            "-m",
            "gui",
        ],
    )
    assert qa.main() == 0
    [command] = commands
    assert command[1:3] == ["-m", "scripts.pytest_xvfb"]
    assert command[-2:] == ["-m", "gui"]
    [check] = json.loads((tmp_path / "summary.json").read_text())["checks"]
    assert check["status"] == "passed"
    assert Path(check["junit"]).exists()


@pytest.mark.parametrize("flags", [[], ["--xvfb"]])
def test_qa_xvfb_reports_missing_bubblewrap_without_launching(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.setattr(qa.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        qa, "run_command", lambda *a, **k: pytest.fail("launched without Bubblewrap")
    )
    monkeypatch.setattr(
        sys, "argv", ["qa.py", *flags, "--profile", "tests", "--log-dir", str(tmp_path)]
    )
    assert qa.main() == 2
    assert "requires Bubblewrap" in capsys.readouterr().err


def test_qa_xvfb_supports_docker_profile(tmp_path, monkeypatch):
    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if "-m" in command and "scripts.pytest_xvfb" in command:
            record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(
        qa.shutil, "which", lambda name: "/fixture/bwrap" if name == "bwrap" else None
    )
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--compact", "--xvfb", "--profile", "docker", "--log-dir", str(tmp_path)],
    )
    assert qa.main() == 0
    pytest_cmds = [cmd for cmd in commands if cmd[1:3] == ["-m", "scripts.pytest_xvfb"]]
    assert len(pytest_cmds) == 1


def test_summary_retains_failure_and_fail_fast_scope(tmp_path, monkeypatch):
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(
        qa, "run_command", lambda *args, **kwargs: (7, "sample.py:2:4: error: broken")
    )
    destination = tmp_path / "result.json"
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--json-summary", str(destination)])
    assert qa.main() == 7
    summary = json.loads(destination.read_text())
    assert summary["exit_code"] == 7
    assert summary["checks"][0]["status"] == "failed"
    assert all(c["status"] == "not_run" for c in summary["checks"][1:])
    assert summary["checks"][0]["diagnostics"] == ["sample.py:2:4: error: broken"]


def test_pyright_scope_reports_configured_exclusions(tmp_path, monkeypatch, capsys):
    (tmp_path / "scripts").mkdir()
    (tmp_path / ".venv/bin").mkdir(parents=True)
    (tmp_path / ".venv/bin/python").symlink_to(sys.executable)
    (tmp_path / "pyproject.toml").write_text("""[tool.pyright]
ignore = ["legacy"]
exclude = ["tests", ".venv"]
executionEnvironments = [
  { root = "src/gui", reportAttributeAccessIssue = "none" },
  { root = "src/core" },
]
""")
    monkeypatch.setattr(qa, "__file__", str(tmp_path / "scripts/qa.py"))
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", lambda *args, **kwargs: (0, ""))
    destination = tmp_path / "result.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--compact",
            "--profile",
            "static",
            "--verbose",
            "--json-summary",
            str(destination),
        ],
    )
    assert qa.main() == 0
    exclusions = json.loads(destination.read_text())["scope"]["pyright_exclusions"]
    assert exclusions == [
        "ignore: legacy",
        "exclude: tests",
        "exclude: .venv",
        "src/gui : reportAttributeAccessIssue=none",
    ]
    assert str(exclusions) in capsys.readouterr().out


def test_baseline_comparison_never_masks_existing_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", lambda *args, **kwargs: (3, "error: unfinished caller"))
    baseline = tmp_path / "before.json"
    result = tmp_path / "after.json"
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--json-summary", str(baseline)])
    assert qa.main() == 3
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--compact", "--json-summary", str(result), "--compare-to", str(baseline)],
    )
    assert qa.main() == 3
    comparison = json.loads(result.read_text())["comparison"]
    assert comparison["comparable"]
    assert comparison["new"] == []
    assert comparison["unchanged"]
    assert "0 new" in capsys.readouterr().out


def test_comparison_rejects_different_scope_and_identifies_new_diagnostics():
    before = {
        "scope": {"profile": "static"},
        "checks": [{"group": "types", "status": "failed", "diagnostics": ["old"]}],
    }
    now = {
        "scope": {"profile": "static"},
        "checks": [{"group": "types", "status": "failed", "diagnostics": ["new"]}],
    }
    comparison = qa.compare_diagnostics(now, before)
    assert comparison["new"] == ["types: new"]
    assert comparison["resolved"] == ["types: old"]
    now["scope"] = {"profile": "tests"}
    assert qa.compare_diagnostics(now, before) == {"comparable": False}


def test_broken_baseline_is_configuration_error(tmp_path, monkeypatch):
    baseline = tmp_path / "bad.json"
    baseline.write_text("invalid json")
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compare-to", str(baseline)])
    assert qa.main() == 2


def test_backend_cleanup_does_not_import_or_initialize_gtk(display_session):
    write_test, run, launches = display_session
    write_test(
        "test_backend.py",
        """
        import builtins
        from unittest.mock import patch

        original = builtins.__import__

        def reject_gtk(name, globals=None, locals=None, fromlist=(), level=0):
            toolkit = {"Gtk", "Gdk", "Adw"}
            if name.startswith("gi.repository") and (
                toolkit.intersection(fromlist or ()) or name.rsplit(".", 1)[-1] in toolkit
            ):
                raise AssertionError("backend cleanup must not load GTK")
            return original(name, globals, locals, fromlist, level)

        patch("builtins.__import__", reject_gtk).start()

        def test_backend():
            pass
        """,
    )
    result = run("-m", "not gui")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not launches.exists()


def test_backend_cleanup_releases_existing_gui_singletons(display_session):
    write_test, run, _ = display_session
    write_test(
        "test_backend.py",
        """
        import sys
        from types import SimpleNamespace

        window = SimpleNamespace(_instance=object())
        iterations = []
        context = SimpleNamespace(
            pending=lambda: len(iterations) < 2,
            iteration=lambda blocking: iterations.append(blocking),
        )

        def test_leaves_gui_state():
            sys.modules["dunamodmanager.gui.help_window"] = SimpleNamespace(HelpWindow=window)
            sys.modules["gi.repository.GLib"] = SimpleNamespace(
                MainContext=SimpleNamespace(default=lambda: context)
            )
            assert window._instance is not None

        def test_teardown_reset_gui_state():
            assert window._instance is None
            assert iterations == [False, False]
        """,
    )
    result = run("-m", "not gui")
    assert result.returncode == 0, result.stdout + result.stderr


def test_summary_configuration_failure_is_structured(tmp_path, monkeypatch):
    destination = tmp_path / "failure.json"
    monkeypatch.setattr(sys, "argv", ["qa.py", "--json-summary", str(destination)])

    def missing(name, root):
        raise FileNotFoundError("required tool unavailable")

    monkeypatch.setattr(qa, "find_tool", missing)
    assert qa.main() == 2
    result = json.loads(destination.read_text())
    assert result["exit_code"] == 2 and result["checks"] == []
    assert "required tool unavailable" in result["configuration_error"]


def test_summary_write_failure_preserves_existing_file(tmp_path, monkeypatch):
    import errno

    destination = tmp_path / "summary.json"
    destination.write_text('{"previous": true}')

    def no_space(*args):
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(qa.os, "replace", no_space)
    with pytest.raises(OSError) as error:
        qa.write_summary(destination, {"exit_code": 0})
    assert error.value.errno == errno.ENOSPC
    assert json.loads(destination.read_text()) == {"previous": True}
    assert list(tmp_path.iterdir()) == [destination]


def test_full_log_diagnostics_are_kept_when_console_tail_omits_them(tmp_path, monkeypatch):
    def execute(command, **kwargs):
        kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["log_path"].write_text(
            "sample.py:1:2: error: early diagnostic\n" + "output\n" * 20000
        )
        return 1, "console tail without the error"

    destination = tmp_path / "summary.json"
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--profile", "tests", "--json-summary", str(destination)]
    )
    assert qa.main() == 1
    result = json.loads(destination.read_text())
    assert result["checks"][0]["diagnostics"] == ["sample.py:1:2: error: early diagnostic"]


def test_repeated_error_at_new_call_site_remains_visible():
    root = Path("/project")
    before = qa.extract_diagnostics("/project/sample.py:1:2 - error: missing argument", root)
    now = qa.extract_diagnostics(
        "/project/sample.py:1:2 - error: missing argument\n"
        "/project/sample.py:9:2 - error: missing argument",
        root,
    )
    scope = {"profile": "static"}
    previous = {
        "scope": scope,
        "checks": [{"group": "types", "status": "failed", "diagnostics": before}],
    }
    current = {
        "scope": scope,
        "checks": [{"group": "types", "status": "failed", "diagnostics": now}],
    }
    assert qa.compare_diagnostics(current, previous)["new"] == [
        "types: sample.py:9:2 - error: missing argument"
    ]


def test_qa_reconciles_writable_log_dir_on_readonly_root(tmp_path, monkeypatch):
    """When workspace root is read-only, QA logs fall back to user cache or DMM_QA_LOG_DIR."""
    for folder in ("src", "tests", "scripts", ".venv/bin"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[tool.pyright]\nignore = []\n")
    (tmp_path / ".venv/bin/python").symlink_to(sys.executable)

    fallback_cache = tmp_path / "custom_cache"
    fallback_cache.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(fallback_cache))

    def mock_mkdir(self, *args, **kwargs):
        if ".pytest_cache" in str(self):
            raise OSError(30, "Read-only file system")
        return original_mkdir(self, *args, **kwargs)

    original_mkdir = Path.mkdir
    monkeypatch.setattr(Path, "mkdir", mock_mkdir)

    executed_logs = []

    def execute(command, **kwargs):
        executed_logs.append(kwargs["log_path"])
        kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["log_path"].write_text("ok")
        record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "__file__", str(tmp_path / "scripts/qa.py"))
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(qa, "find_tool", lambda name, root: sys.executable)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--profile", "tests"])

    assert qa.main() == 0
    assert len(executed_logs) > 0
    for log in executed_logs:
        assert str(fallback_cache) in str(log)
        assert ".pytest_cache" not in str(log)


@pytest.mark.parametrize(
    "report",
    [
        '<testsuite><testcase name="test_first"/></testsuite>',
        '<testsuite><testcase name="test_first"/><testcase name="test_second"><skipped/></testcase></testsuite>',
        "<testsuite/>",
    ],
)
def test_required_image_report_rejects_partial_or_skipped_runs(tmp_path, report):
    folder = tmp_path / "tests/docker"
    folder.mkdir(parents=True)
    (folder / "test_docker_image_integration.py").write_text(
        "def test_first(): pass\ndef test_second(): pass\n"
    )
    xml = tmp_path / "pytest.xml"
    xml.write_text(report)
    xml.with_name("session-complete").touch()
    with pytest.raises(ValueError, match="missing, skipped"):
        qa.verify_test_results(tmp_path, xml, "docker-images", narrowed=False)
    xml.write_text(
        '<testsuite><testcase name="test_first"/><testcase name="test_second"/></testsuite>'
    )
    qa.verify_test_results(tmp_path, xml, "docker-images", narrowed=False)


@pytest.mark.parametrize("result", ["<skipped/>", "<failure/>", "<error/>", "empty", "unknown"])
def test_narrowed_image_report_still_requires_successful_known_tests(tmp_path, result):
    folder = tmp_path / "tests/docker"
    folder.mkdir(parents=True)
    (folder / "test_docker_image_integration.py").write_text("def test_first(): pass\n")
    xml = tmp_path / "pytest.xml"
    case = f'<testcase name="test_first">{result}</testcase>'
    if result == "empty":
        case = ""
    elif result == "unknown":
        case = '<testcase name="test_unrelated"/>'
    xml.write_text(f"<testsuite>{case}</testsuite>")
    xml.with_name("session-complete").touch()
    with pytest.raises(ValueError, match="missing, skipped"):
        qa.verify_test_results(tmp_path, xml, "docker-images", narrowed=True)


@pytest.fixture
def qa_checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    root.mkdir()
    (root / ".venv").symlink_to(Path(sys.prefix), target_is_directory=True)
    (root / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\ntestpaths = ["scripts/tests"]\n'
    )
    for module, tests in {
        "tests/test_app.py": ["test_first", "test_second"],
        "tests/docker/test_environment.py": ["test_environment"],
        "tests/docker/test_other.py": ["test_other"],
        str(qa.IMAGE_TEST_MODULE): ["test_image_first", "test_image_second"],
        "scripts/tests/test_tool.py": ["test_tool"],
    }.items():
        path = root / module
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"def {name}():\n    assert True\n" for name in tests))
    (root / "scripts/qa.py").symlink_to(Path(qa.__file__).resolve())
    (root / "scripts/__init__.py").touch()
    monkeypatch.setattr(qa, "__file__", str(root / "scripts" / "runner.py"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.setenv("DMM_DOCKER_IMAGE", "unused:base")
    monkeypatch.setenv("DMM_DOCKER_UID_IMAGE", "unused:uid")
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    run_command = qa.run_command

    def execute(command, **kwargs):
        if qa._is_pytest_command(command):
            # This synthetic checkout exercises report/process contracts, without a display.
            command = [command[0], "-m", "pytest", *command[3:]]
            return run_command(command, **kwargs)
        return 0, ""

    monkeypatch.setattr(qa, "run_command", execute)
    return root


def invoke_qa(monkeypatch, profile, log_dir, *pytest_args, qa_args=()):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--compact",
            "--log-dir",
            str(log_dir),
            "--profile",
            profile,
            *qa_args,
            "--",
            *pytest_args,
        ],
    )
    code = qa.main()
    summary = json.loads((log_dir / "summary.json").read_text())
    [check] = [check for check in summary["checks"] if "junit" in check]
    return code, check


@pytest.mark.parametrize("compact", [False, True])
def test_normal_qa_mirrors_pytest_output_and_compact_keeps_it_in_the_log(
    qa_checkout, tmp_path, monkeypatch, capsys, compact
):
    log_dir = tmp_path / "logs"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--profile",
            "tests",
            "--log-dir",
            str(log_dir),
            *(["--compact"] if compact else []),
        ],
    )

    assert qa.main() == 0
    logged = (log_dir / "1-1.log").read_text()
    console = capsys.readouterr().out
    assert "[100%]" in logged
    assert "2 passed in" in logged
    assert (logged in console) is not compact
    assert ("2 tests: 2 passed" in console) is compact


@pytest.mark.parametrize(
    ("profile", "args", "names"),
    [
        ("tests", [], ["test_first", "test_second"]),
        ("tests", ["-k", "second", "-r", "a"], ["test_second"]),
        ("docker", [], ["test_environment", "test_other"]),
        ("docker-tests", [], ["test_environment", "test_other"]),
        ("docker-tests", ["tests/docker/test_environment.py"], ["test_environment"]),
        ("docker", ["tests/docker/test_environment.py::test_environment"], ["test_environment"]),
        ("docker-images", [], ["test_image_first", "test_image_second"]),
        ("docker-images", [f"{qa.IMAGE_TEST_MODULE}::test_image_second"], ["test_image_second"]),
    ],
)
def test_qa_executes_only_the_selected_tests(
    qa_checkout, tmp_path, monkeypatch, profile, args, names
):
    code, check = invoke_qa(monkeypatch, profile, tmp_path / "logs", *args)
    assert (code, check["status"]) == (0, "passed")
    assert [
        case.attrib["name"] for case in ET.parse(check["junit"]).findall(".//testcase")
    ] == names


@pytest.mark.parametrize("outcome", ["pass", "fail", "empty"])
def test_docker_tests_profile_runs_only_tests_and_preserves_failures(
    qa_checkout, tmp_path, monkeypatch, outcome
):
    test = qa_checkout / "tests/docker/test_environment.py"
    test.write_text(
        "" if outcome == "empty" else f"def test_environment():\n    assert {outcome == 'pass'}\n"
    )
    log_dir = tmp_path / "logs"
    code, check = invoke_qa(monkeypatch, "docker-tests", log_dir, str(test), qa_args=("--xvfb",))
    assert (code == 0) is (outcome == "pass")
    assert check["status"] == ("passed" if outcome == "pass" else "failed")
    summary = json.loads((log_dir / "summary.json").read_text())
    assert summary["checks"] == [check]
    assert summary["scope"]["lane"] == "docker"
    assert summary["scope"]["narrowed"] is True


@pytest.mark.parametrize(
    ("profile", "selector", "inherited"),
    [
        ("tests", "scripts/tests/test_tool.py", False),
        ("tests", "tests/docker", False),
        ("tests", "scripts/tests/test_tool.py", True),
        ("docker", str(qa.IMAGE_TEST_MODULE), False),
        ("docker-tests", str(qa.IMAGE_TEST_MODULE), False),
        ("docker-tests", "tests/test_app.py", False),
        ("docker-images", "tests/docker", False),
    ],
)
def test_qa_rejects_selectors_from_other_lanes(
    qa_checkout, tmp_path, monkeypatch, profile, selector, inherited
):
    if inherited:
        monkeypatch.setenv("PYTEST_ADDOPTS", selector)
    code, check = invoke_qa(
        monkeypatch, profile, tmp_path / "logs", *([] if inherited else [selector])
    )
    assert code != 0 and check["status"] == "failed"
    assert "outside the" in Path(check["log"]).read_text()
    assert not Path(check["junit"]).exists()


def test_package_selector_cannot_hide_out_of_lane_tests_with_keyword_filter(
    qa_checkout, tmp_path, monkeypatch
):
    code, check = invoke_qa(
        monkeypatch,
        "tests",
        tmp_path / "logs",
        "--pyargs",
        "scripts.tests.test_tool",
        "tests/test_app.py",
        "-k",
        "first",
    )
    assert code != 0 and check["status"] == "failed"
    assert "outside the tests QA test lane" in Path(check["log"]).read_text()


@pytest.mark.parametrize(
    ("option", "source"),
    [
        ("--version", "forwarded"),
        ("--collect-only", "forwarded"),
        ("--setup-only", "forwarded"),
        ("--collect-only", "environment"),
        ("--collect-only", "config"),
        ("--version", "config"),
    ],
)
def test_non_execution_cannot_pass_with_a_reused_log_directory(
    qa_checkout, tmp_path, monkeypatch, option, source
):
    log_dir = tmp_path / "logs"
    code, previous = invoke_qa(monkeypatch, "tests", log_dir)
    assert code == 0
    previous_report = Path(previous["junit"])
    (log_dir / "pytest.xml").write_bytes(previous_report.read_bytes())
    if source == "environment":
        monkeypatch.setenv("PYTEST_ADDOPTS", option)
    elif source == "config":
        (qa_checkout / "pytest.ini").write_text(f"[pytest]\naddopts = {option}\n")
    code, current = invoke_qa(
        monkeypatch, "tests", log_dir, *([option] if source == "forwarded" else [])
    )
    assert code != 0 and current["status"] == "failed"
    assert previous_report.is_file()
    assert current["junit"] != previous["junit"]


def test_qa_rejects_overridden_junit_even_if_a_passing_report_exists(
    qa_checkout, tmp_path, monkeypatch
):
    log_dir = tmp_path / "logs"
    code, previous = invoke_qa(monkeypatch, "tests", log_dir)
    assert code == 0
    report = Path(previous["junit"])
    original = report.read_bytes()
    code, current = invoke_qa(monkeypatch, "tests", log_dir, "--junit-xml", str(report))
    assert code != 0 and current["status"] == "failed"
    assert report.read_bytes() == original
    assert "QA owns the JUnit report path" in Path(current["log"]).read_text()


def test_qa_uses_its_report_path_with_inherited_junit_configuration(
    qa_checkout, tmp_path, monkeypatch
):
    inherited = tmp_path / "inherited.xml"
    inherited.write_text("original")
    monkeypatch.setenv("PYTEST_ADDOPTS", f"--junitxml={inherited}")
    code, check = invoke_qa(monkeypatch, "tests", tmp_path / "logs")
    assert code == 0
    assert Path(check["junit"]).is_file()
    assert inherited.read_text() == "original"


def test_qa_requires_an_executed_case_when_every_test_is_skipped(
    qa_checkout, tmp_path, monkeypatch
):
    (qa_checkout / "tests/test_skipped.py").write_text(
        "import pytest\n@pytest.mark.skip(reason='fixture')\ndef test_skipped():\n    assert False\n"
    )
    code, check = invoke_qa(monkeypatch, "tests", tmp_path / "logs", "tests/test_skipped.py")
    assert code != 0 and check["status"] == "failed"
    [case] = ET.parse(check["junit"]).findall(".//testcase")
    assert case.find("skipped") is not None


def test_relative_artifacts_are_resolved_from_the_invoking_directory(
    qa_checkout, tmp_path, monkeypatch
):
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    log_dir = Path("logs with spaces")
    code, check = invoke_qa(
        monkeypatch, "tests", log_dir, qa_args=("--json-summary", "reports/result.json")
    )
    assert code == 0
    assert Path(check["junit"]).is_relative_to(caller / log_dir)
    assert Path(check["junit"]).is_file()
    assert Path(check["log"]).is_relative_to(caller / log_dir)
    assert Path(check["log"]).is_file()
    assert (caller / log_dir / "summary.json").read_bytes() == (
        caller / "reports/result.json"
    ).read_bytes()
    assert not (qa_checkout / log_dir).exists()


@pytest.mark.parametrize("destination", ["log-dir", "json-summary", "default-summary"])
def test_invalid_artifact_destination_fails_cleanly(tmp_path, monkeypatch, capsys, destination):
    invalid = tmp_path / "file"
    invalid.write_text("original")
    log_dir = invalid if destination == "log-dir" else tmp_path / "logs"
    extra = (
        ["--json-summary", str(invalid / "summary.json")] if destination == "json-summary" else []
    )
    if destination == "default-summary":
        (log_dir / "summary.json").mkdir(parents=True)
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--profile", "tests", "--log-dir", str(log_dir), *extra]
    )
    monkeypatch.setattr(qa, "run_command", lambda *a, **k: pytest.fail("must not launch"))
    assert qa.main() == 2
    error = capsys.readouterr().err
    expected = log_dir / "summary.json" if destination == "default-summary" else invalid
    assert str(expected) in error and "Traceback" not in error
    assert invalid.read_text() == "original"


def test_strip_pytest_progress_removes_progress_blocks_and_preserves_failures():
    raw_output = (
        "........................................................................ [  2%]\n"
        "............................F........................................... [ 89%]\n"
        "....................................                                     [100%]\n"
        "=================================== FAILURES ===================================\n"
        "___ test_example ___\n"
        "tests/test_example.py:10: in test_example\n"
        "    assert 1 == 2\n"
        "E   AssertionError: assert 1 == 2\n"
        "=========================== short test summary info ============================\n"
        "FAILED tests/test_example.py::test_example - AssertionError: assert 1 == 2\n"
    )
    cleaned = qa.strip_pytest_progress(raw_output)
    assert "[  2%]" not in cleaned
    assert "[ 89%]" not in cleaned
    assert "[100%]" not in cleaned
    assert "................" not in cleaned
    assert "=== FAILURES ===" in cleaned
    assert "AssertionError: assert 1 == 2" in cleaned
    assert "FAILED tests/test_example.py::test_example" in cleaned


def test_qa_failure_output_strips_progress_lines(monkeypatch, capsys):
    commands = []

    def execute(command, **kwargs):
        commands.append((command, kwargs["env"]))
        failing_log = (
            "........................................................................ [ 50%]\n"
            "........................................................................ [100%]\n"
            "=================================== FAILURES ===================================\n"
            "___ test_one ___\n"
            "E   AssertionError\n"
            "FAILED tests/test_one.py::test_one\n"
        )
        kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["log_path"].write_text(failing_log)
        return 1, failing_log

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(sys, "argv", ["qa.py", "--compact", "--profile", "tests"])
    assert qa.main() == 1
    assert commands[0][1].get("DMM_QA_COMPACT") == "1"
    captured = capsys.readouterr().out
    assert "[ 50%]" not in captured
    assert "[100%]" not in captured
    assert "................" not in captured
    assert "Application tests FAILED (1):" in captured
    assert "=== FAILURES ===" in captured
    assert "AssertionError" in captured


def test_ci_plan_lists_missing_native_tools_and_creates_no_artifacts(tmp_path, monkeypatch, capsys):
    real_find_tool = qa.find_tool
    monkeypatch.setattr(
        qa,
        "find_tool",
        lambda name, root: real_find_tool(name, root) if name == "shellcheck" else name,
    )
    monkeypatch.setattr(shutil, "which", lambda name: None)
    destination = tmp_path / "extra" / "summary.json"
    log_dir = tmp_path / "qa"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--plan",
            "--profile",
            "ci",
            "--log-dir",
            str(log_dir),
            "--json-summary",
            str(destination),
            "--",
            "-k",
            "example",
        ],
    )

    assert qa.main() == 2
    output = capsys.readouterr().out
    assert "Shell script checks" in output and "Install shellcheck" in output
    assert "Application tests" in output and "-k example" in output
    assert "Desktop metadata" in output and "metadata/" in output
    assert str(log_dir / "pytest-<session>" / "pytest.xml") in output
    assert str(destination) in output
    assert list(tmp_path.iterdir()) == []


def test_keep_going_skips_only_the_unavailable_commands(tmp_path, monkeypatch, capsys):
    def find_tool(name, root):
        if name == "ruff":
            raise FileNotFoundError("Install the project Ruff with just setup.")
        return name

    executed = []

    def execute(command, **kwargs):
        executed.append(command)
        if "-m" in command:
            record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "find_tool", find_tool)
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--compact", "--keep-going", "--log-dir", str(tmp_path)]
    )
    assert qa.main() == 2
    result = json.loads((tmp_path / "summary.json").read_text())
    assert result["exit_code"] == 2
    assert [check["status"] for check in result["checks"]] == ["not_run", "not_run"] + [
        "passed"
    ] * 5
    assert result["checks"][0]["reason"] == result["checks"][1]["reason"]
    assert executed[-1][1:3] == ["-m", "scripts.pytest_xvfb"]
    assert ["pyright"] in executed
    assert capsys.readouterr().err.count("Install the project Ruff") == 1


def test_qa_shows_completed_test_totals_and_coverage(tmp_path, monkeypatch, capsys):
    def execute(command, **kwargs):
        report = Path(kwargs["env"]["DMM_QA_JUNIT"])
        report.write_text(
            '<testsuite tests="2" failures="0" errors="0" skipped="1">'
            '<testcase name="test_passed"/><testcase name="test_skipped"><skipped/></testcase>'
            "</testsuite>"
        )
        report.with_name("session-complete").touch()
        kwargs["log_path"].write_text("Name   Stmts   Miss  Cover\nTOTAL    20     5    75%\n")
        return 0, "test output excerpt"

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--compact", "--profile", "tests", "--log-dir", str(tmp_path), "--", "--cov"],
    )
    assert qa.main() == 0
    output = capsys.readouterr().out
    assert "Application tests passed (" in output
    assert "2 tests: 1 passed, 0 failed, 0 errors, 1 skipped" in output
    assert "Coverage: 75% (20 statements, 5 missed)" in output


def test_compact_qa_consolidates_repeat_setup_tracebacks_and_keeps_full_log(
    tmp_path, monkeypatch, capsys
):
    output = "===================== ERRORS =====================\n"
    for index in range(100):
        output += (
            f"___ ERROR at setup of test_case_{index} ___\n"
            "tests/conftest.py:5: in fixture\n    initialize()\nE   RuntimeError: fixture unavailable\n"
        )
    output += (
        "___ ERROR at setup of test_separate_cause ___\n"
        "tests/conftest.py:10: in other_fixture\nE   RuntimeError: different fixture\n"
    )

    def execute(command, **kwargs):
        kwargs["log_path"].write_text(output)
        return 1, output

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--profile",
            "tests",
            "--log-dir",
            str(tmp_path),
            "--compact",
        ],
    )
    assert qa.main() == 1
    console = capsys.readouterr().out
    assert console.count("RuntimeError: fixture unavailable") == 1
    assert "RuntimeError: different fixture" in console
    assert "99 repeated setup tracebacks" in console
    assert (tmp_path / "1-1.log").read_text() == output


@pytest.mark.parametrize(
    ("code", "expected_signal", "expected_label"),
    [
        (-5, "SIGTRAP", "-5 / SIGTRAP"),
        (133, "SIGTRAP", "133 / SIGTRAP"),
        (-11, "SIGSEGV", "-11 / SIGSEGV"),
        (139, "SIGSEGV", "139 / SIGSEGV"),
        (-6, "SIGABRT", "-6 / SIGABRT"),
        (134, "SIGABRT", "134 / SIGABRT"),
        (124, None, "124"),
        (127, None, "127"),
        (1, None, "1"),
        (0, None, "0"),
    ],
)
def test_signal_exit_code_formatting_handles_negative_and_shell_codes(
    code, expected_signal, expected_label
):
    assert qa.signal_name_for_exit_code(code) == expected_signal
    assert qa.format_exit_code(code) == expected_label


@pytest.mark.parametrize("raw_code", [-5, 133])
def test_signal_crash_with_empty_log_reports_signal_name_and_hint(
    tmp_path, monkeypatch, capsys, raw_code
):
    def execute(command, **kwargs):
        kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
        kwargs["log_path"].write_text("")
        return raw_code, ""

    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--compact", "--profile", "tests", "--log-dir", str(tmp_path)],
    )
    assert qa.main() == 133
    console = capsys.readouterr().out
    assert f"Application tests FAILED ({raw_code} / SIGTRAP):" in console
    assert "Process terminated by SIGTRAP with no captured output." in console
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["exit_code"] == 133
    assert summary["checks"][0]["exit_code"] == raw_code
    assert summary["checks"][0]["signal"] == "SIGTRAP"


def test_real_sigtrap_crash_captures_native_stderr_active_test_and_faulthandler(
    qa_checkout, tmp_path, monkeypatch, capsys
):
    (qa_checkout / "tests/test_native_crash.py").write_text(
        "import os, signal\n"
        "def test_previous_passing_stderr():\n"
        "    os.write(2, b'benign earlier stderr\\n')\n"
        "def test_native_sigtrap():\n"
        "    os.write(2, b'ERROR **: native dbus-proxy failure\\n')\n"
        "    os.kill(os.getpid(), signal.SIGTRAP)\n"
    )
    log_dir = tmp_path / "logs"
    step_summary = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--profile",
            "tests",
            "--log-dir",
            str(log_dir),
            "--",
            "tests/test_native_crash.py",
        ],
    )
    assert qa.main() == 133
    console = capsys.readouterr().out
    assert "Application tests FAILED (-5 / SIGTRAP):" in console
    assert "Last active test: running: tests/test_native_crash.py::test_native_sigtrap" in console
    assert "Captured stderr before crash (captured-stderr.log):" in console
    assert "ERROR **: native dbus-proxy failure" in console
    assert "benign earlier stderr" not in console
    assert "Faulthandler traceback (faulthandler.log):" in console
    assert "test_native_sigtrap" in console

    summary = json.loads((log_dir / "summary.json").read_text())
    [check] = summary["checks"]
    assert check["signal"] == "SIGTRAP"
    assert check["last_test"] == "running: tests/test_native_crash.py::test_native_sigtrap"
    fault_log = Path(check["faulthandler_log"])
    assert fault_log.is_file()
    assert "test_native_sigtrap" in fault_log.read_text()
    stderr_log = Path(check["captured_stderr_log"])
    assert stderr_log.is_file()
    assert "ERROR **: native dbus-proxy failure" in stderr_log.read_text()
    assert "benign earlier stderr" not in stderr_log.read_text()

    markdown = step_summary.read_text(encoding="utf-8")
    assert "ERROR **: native dbus-proxy failure" in markdown
    assert "test_native_sigtrap" in markdown


def test_clean_pytest_run_removes_crash_tracking_files(qa_checkout, tmp_path, monkeypatch):
    log_dir = tmp_path / "logs"
    code, check = invoke_qa(monkeypatch, "tests", log_dir)
    assert code == 0
    report_dir = Path(check["junit"]).parent
    assert not (report_dir / "current-test.txt").exists()
    assert not (report_dir / "faulthandler.log").exists()
    assert not (report_dir / "captured-stderr.log").exists()


@pytest.mark.parametrize(
    ("pytest_args", "expected_narrowed"),
    [
        ([], False),
        (
            [
                "--cov=dunamodmanager",
                "--cov-report=xml:.pytest_cache/qa/ci/coverage.xml",
                "--cov-report=term",
            ],
            False,
        ),
        (["--cov"], False),
        (["-vv", "--tb=long", "--durations=10", "-ra", "--color=yes"], False),
        (["--tb", "short", "-r", "fE", "-W", "default", "--capture", "sys"], False),
        (["-n", "auto", "--dist", "worksteal"], False),
        (["-n=4", "--numprocesses=2", "--dist=loadgroup"], False),
        (["-k", "example"], True),
        (["-m", "gui"], True),
        (["--lf"], True),
        (["--last-failed"], True),
        (["tests/unit/test_example.py"], True),
        (["--cov=dunamodmanager", "-k", "example"], True),
        (["--cov=dunamodmanager", "tests/unit/test_example.py"], True),
        (["-n", "auto", "-k", "example"], True),
        (["-n"], True),
        (["-x"], True),
        (["--maxfail=1"], True),
        (["--ignore=tests/gui"], True),
        (["-o", "testpaths=tests/unit"], True),
        (["--cov", "tests/unit/test_example.py"], True),
        (["--tb"], True),
        (["--tb", "-k"], True),
        (["--unknown-flag"], True),
    ],
)
def test_forwarded_args_narrow_selection_is_fail_closed(pytest_args, expected_narrowed):
    assert qa.forwarded_args_narrow_selection(pytest_args) is expected_narrowed


def test_ci_profile_with_coverage_flags_is_not_marked_narrowed(tmp_path, monkeypatch, capsys):
    def execute(command, **kwargs):
        if qa._is_pytest_command(command):
            record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            "--profile",
            "ci",
            "--log-dir",
            str(tmp_path),
            "--",
            "--cov=dunamodmanager",
            "--cov-report=xml:.pytest_cache/qa/ci/coverage.xml",
            "--cov-report=term",
        ],
    )
    assert qa.main() == 0
    summary = json.loads((tmp_path / "summary.json").read_text())
    assert summary["scope"]["narrowed"] is False
    assert "default test collection" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("extra_flags", "github_actions", "expect_truncated"),
    [
        (["--compact"], False, True),
        ([], False, True),
        (["--full-failures"], False, False),
        ([], True, False),
    ],
)
def test_failure_excerpt_truncation_expands_for_full_failures_and_ci(
    tmp_path, monkeypatch, capsys, extra_flags, github_actions, expect_truncated
):
    if github_actions:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    long_output = "\n".join(
        [
            "In docker/entrypoint.sh line 10:",
            *[f"warning line {i}" for i in range(1, 30)],
            "In docker/tests/smoke_test.sh line 99:",
            "SC2086: Double quote to prevent globbing.",
        ]
    )

    def execute(command, **kwargs):
        if "shellcheck" in command[0]:
            kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
            kwargs["log_path"].write_text(long_output)
            return 1, long_output
        if qa._is_pytest_command(command):
            record_test_results(kwargs["env"])
        return 0, ""

    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "qa.py",
            *extra_flags,
            "--keep-going",
            "--profile",
            "docker",
            "--log-dir",
            str(tmp_path),
        ],
    )
    assert qa.main() == 1
    console = capsys.readouterr().out
    assert ("[More output in full log]" in console) is expect_truncated
    assert "In docker/entrypoint.sh line 10:" in console
    assert "In docker/tests/smoke_test.sh line 99:" in console
    if not expect_truncated:
        assert "warning line 20" in console
    if github_actions:
        assert "(artifact: 3-1.log)" in console
    if "--compact" not in extra_flags:
        assert "[QA] Check summary:" in console
        assert "FAIL  Docker shell checks (1," in console
        assert "PASS  Docker formatting and lint (format)" in console


def test_github_step_summary_renders_table_and_failure_details(tmp_path, monkeypatch):
    step_summary = tmp_path / "step_summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(step_summary))
    shellcheck_output = (
        "In docker/entrypoint.sh line 10:\n"
        "```sh\n"
        "echo $UNQUOTED\n"
        "```\n"
        "In docker/tests/smoke_test.sh line 42:\n"
        "SC2086: Double quote.\n"
    )

    def execute(command, **kwargs):
        kwargs["log_path"].parent.mkdir(parents=True, exist_ok=True)
        if "shellcheck" in command[0]:
            kwargs["log_path"].write_text(shellcheck_output)
            return 1, shellcheck_output
        if qa._is_pytest_command(command):
            record_test_results(kwargs["env"])
            kwargs["log_path"].write_text("TOTAL 10 2 80%\n")
        return 0, ""

    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", execute)
    monkeypatch.setattr(
        sys,
        "argv",
        ["qa.py", "--keep-going", "--profile", "docker", "--log-dir", str(tmp_path / "logs")],
    )
    assert qa.main() == 1
    markdown = step_summary.read_text(encoding="utf-8")
    assert "### QA Summary — `docker` (FAILED (1)," in markdown
    assert "| Docker shell checks | `failed` | `1` |" in markdown
    assert "| Docker environment tests (daemon-free) | `passed` | `0` |" in markdown
    assert "coverage=`80% (10 statements, 2 missed)`" in markdown
    assert "In docker/tests/smoke_test.sh line 42:" in markdown
    assert "````text" in markdown


def test_unwritable_github_step_summary_warns_without_failing_passing_run(
    tmp_path, monkeypatch, capsys
):
    bad_summary = tmp_path / "as_directory"
    bad_summary.mkdir()
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(bad_summary))
    monkeypatch.setattr(qa, "find_tool", lambda name, root: name)
    monkeypatch.setattr(qa, "run_command", lambda *a, **k: (0, ""))
    monkeypatch.setattr(
        sys, "argv", ["qa.py", "--compact", "--profile", "static", "--log-dir", str(tmp_path / "q")]
    )
    assert qa.main() == 0
    assert "Cannot write GitHub step summary" in capsys.readouterr().err


def test_pytest_configure_allows_xdist_worker_without_xmlpath(tmp_path, monkeypatch):
    from types import SimpleNamespace

    (tmp_path / "tests").mkdir()
    monkeypatch.setenv("DMM_QA_PYTEST_PROFILE", "docker")

    def make_config(*, with_worker: bool):
        attrs = {
            "invocation_params": SimpleNamespace(dir=tmp_path),
            "args": [],
            "option": SimpleNamespace(),
            "pluginmanager": SimpleNamespace(get_plugin=lambda _name: None),
            "getoption": lambda name, default=None: (
                None if name == "xmlpath" else ([] if name == "file_or_dir" else False)
            ),
        }
        if with_worker:
            attrs["workerinput"] = {"workerid": "gw0"}
        return SimpleNamespace(**attrs)

    with pytest.raises(pytest.UsageError, match="QA owns the JUnit report path"):
        qa.pytest_configure(make_config(with_worker=False))

    qa.pytest_configure(make_config(with_worker=True))
