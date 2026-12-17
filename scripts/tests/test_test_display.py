"""Display ownership succeeds and fails without touching the desktop session."""

import os
import signal
import sys
from pathlib import Path

import pytest
import test_display


@pytest.fixture(autouse=True)
def automatic_display_selection(monkeypatch):
    monkeypatch.delenv("DMM_TEST_DISPLAY", raising=False)
    monkeypatch.setattr(test_display, "_XVFB_NAMESPACED", False)
    monkeypatch.setattr(test_display, "_PARENT_XVFB_DISPLAY", None)
    monkeypatch.setattr(test_display, "_PARENT_XVFB_NAMESPACES", None)


@pytest.fixture
def broadway_socket_doubles(monkeypatch):
    # Represent the daemon's socket files with markers so no socket bind is needed.
    monkeypatch.setattr(Path, "is_socket", Path.is_file)


def test_missing_server_fails_and_restores_environment(monkeypatch):
    monkeypatch.setattr(test_display.shutil, "which", lambda name: None)
    before = os.environ.copy()
    with pytest.raises(RuntimeError, match="GUI tests require"):
        with test_display.headless_display():
            pytest.fail("missing server must not yield")
    assert os.environ == before


@pytest.mark.parametrize(
    ("selection", "error"), [("auto", "gtk4-broadwayd"), ("xvfb", "scripts.pytest_xvfb")]
)
def test_xvfb_is_never_launched_outside_the_wrapper(monkeypatch, selection, error):
    monkeypatch.setenv("DMM_TEST_DISPLAY", selection)
    monkeypatch.setattr(test_display.shutil, "which", lambda name: name if name == "Xvfb" else None)
    monkeypatch.setattr(
        test_display.subprocess, "Popen", lambda *a, **kw: pytest.fail("started a server")
    )

    with pytest.raises(RuntimeError, match=error):
        with test_display.headless_display():
            pytest.fail("a session without Broadway must not yield")


@pytest.mark.parametrize("inner_ids", [("tmp", "private-net"), ("private-tmp", "net")])
def test_xvfb_requires_both_namespaces(monkeypatch, inner_ids):
    monkeypatch.setattr(test_display, "display_namespace_ids", lambda: inner_ids)
    with pytest.raises(RuntimeError, match="private /tmp and network namespace"):
        test_display.enable_namespaced_xvfb("tmp", "net")
    monkeypatch.setenv("DMM_TEST_DISPLAY", "xvfb")
    with pytest.raises(RuntimeError, match="scripts.pytest_xvfb"), test_display.headless_display():
        pytest.fail("the rejected namespace must not enable Xvfb")


def test_namespaced_xvfb_sets_ready_display_and_reaps_server(monkeypatch):
    original = test_display.subprocess.Popen
    processes = []

    def launch(command, **kwargs):
        process = original(
            [
                sys.executable,
                "-c",
                "import os, sys, threading; "
                "os.write(int(sys.argv[1]), b'99\\n'); threading.Event().wait()",
                command[2],
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(
        test_display, "display_namespace_ids", lambda: ("private-tmp", "private-net")
    )
    test_display.enable_namespaced_xvfb("tmp", "net")
    monkeypatch.setattr(test_display.shutil, "which", lambda name: name if name == "Xvfb" else None)
    monkeypatch.setattr(test_display.subprocess, "Popen", launch)
    monkeypatch.setenv("DISPLAY", ":0")
    before = os.environ.copy()
    with pytest.raises(ValueError, match="example failure"), test_display.headless_display():
        assert os.environ["GDK_BACKEND"] == "x11"
        assert os.environ["DISPLAY"] == ":99"
        raise ValueError("example failure")
    assert processes[0].poll() is not None
    assert os.environ == before


def test_parent_owned_xvfb_validates_namespaces_and_reuses_display_without_spawning(monkeypatch):
    monkeypatch.setattr(test_display, "display_namespace_ids", lambda: ("tmp", "private-net"))
    with pytest.raises(RuntimeError, match="private /tmp and network namespace"):
        test_display.use_parent_namespaced_xvfb("tmp", "net", ":99")

    monkeypatch.setattr(
        test_display, "display_namespace_ids", lambda: ("private-tmp", "private-net")
    )
    with pytest.raises(RuntimeError, match="invalid Xvfb display number"):
        test_display.use_parent_namespaced_xvfb("tmp", "net", "not-a-display")

    monkeypatch.setattr(
        test_display.subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned nested server")
    )
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-host")
    before = os.environ.copy()

    assert test_display.parent_namespaced_xvfb() is None
    test_display.use_parent_namespaced_xvfb("tmp", "net", ":77")
    assert test_display.parent_namespaced_xvfb() == ("tmp", "net", ":77")
    with test_display.headless_display():
        assert os.environ["GDK_BACKEND"] == "x11"
        assert os.environ["GSK_RENDERER"] == "cairo"
        assert os.environ["DISPLAY"] == ":77"
        assert {"WAYLAND_DISPLAY", "BROADWAY_DISPLAY"}.isdisjoint(os.environ)
    assert os.environ == before

    test_display.enable_namespaced_xvfb("tmp", "net")
    assert test_display.parent_namespaced_xvfb() is None


def test_spawn_namespaced_xvfb_allocates_distinct_displays_and_reaps_each_server(monkeypatch):
    with pytest.raises(RuntimeError, match="scripts.pytest_xvfb"):
        with test_display.spawn_namespaced_xvfb():
            pytest.fail("must not spawn without parent namespace verification")

    original = test_display.subprocess.Popen
    processes = []
    displays = iter(["91", "92"])

    def launch(command, **kwargs):
        number = next(displays)
        process = original(
            [
                sys.executable,
                "-c",
                "import os, sys, threading; "
                f"os.write(int(sys.argv[1]), b'{number}\\n'); threading.Event().wait()",
                command[2],
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(
        test_display, "display_namespace_ids", lambda: ("private-tmp", "private-net")
    )
    monkeypatch.setattr(test_display.shutil, "which", lambda name: name if name == "Xvfb" else None)
    monkeypatch.setattr(test_display.subprocess, "Popen", launch)

    test_display.use_parent_namespaced_xvfb("tmp", "net", ":77")
    with (
        test_display.spawn_namespaced_xvfb() as first,
        test_display.spawn_namespaced_xvfb() as second,
    ):
        assert first == ":91"
        assert second == ":92"
        assert all(proc.poll() is None for proc in processes)
    assert len(processes) == 2
    assert all(proc.poll() is not None for proc in processes)


def test_early_server_exit_is_reported_and_cleaned(monkeypatch):
    original = test_display.subprocess.Popen
    processes = []

    def launch(*args, **kwargs):
        process = original([sys.executable, "-c", "raise SystemExit(7)"], **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(
        test_display.shutil,
        "which",
        lambda name: sys.executable if name == "gtk4-broadwayd" else None,
    )
    monkeypatch.setattr(test_display.subprocess, "Popen", launch)
    before = os.environ.copy()
    with pytest.raises(RuntimeError, match="exited before readiness"):
        with test_display.headless_display():
            pytest.fail("failed server must not yield")
    assert processes[0].poll() == 7
    assert os.environ == before


def test_broadway_timeout_reports_stderr_tail_and_reaps_unresponsive_server(monkeypatch):
    original = test_display.subprocess.Popen
    processes = []

    def launch(*args, **kwargs):
        process = original(
            [
                sys.executable,
                "-c",
                "import os, signal, threading; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "os.write(2, b'old diagnostic\\n' + b'x' * 131072 + b'\\n\\x1b[31mSocket bind denied'); "
                "threading.Event().wait()",
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(test_display.shutil, "which", lambda name: name)
    monkeypatch.setattr(test_display.subprocess, "Popen", launch)
    monkeypatch.setattr(test_display, "_STARTUP_TIMEOUT", 1.0)
    monkeypatch.setattr(test_display, "_STOP_TIMEOUT", 0.2)
    before = os.environ.copy()
    with pytest.raises(RuntimeError, match="gtk4-broadwayd.*readiness timed out") as error:
        with test_display.headless_display():
            pytest.fail("unresponsive server must not yield")
    assert processes[0].poll() == -signal.SIGKILL
    assert r"\x1b[31mSocket bind denied" in str(error.value)
    assert "old diagnostic" not in str(error.value)
    assert os.environ == before


@pytest.mark.usefixtures("broadway_socket_doubles")
@pytest.mark.parametrize("explicit", [False, True])
def test_broadway_uses_private_runtime_and_reaps_process(monkeypatch, explicit):
    original = test_display.subprocess.Popen
    processes = []
    launched_cmds = []

    def launch(command, **kwargs):
        launched_cmds.append(command[0])
        process = original(
            [
                sys.executable,
                "-c",
                "import os, pathlib, threading; "
                "runtime = pathlib.Path(os.environ['XDG_RUNTIME_DIR']); "
                "(runtime / 'broadway2.socket').touch(); (runtime / 'http.socket').touch(); "
                "threading.Event().wait()",
            ],
            **kwargs,
        )
        processes.append(process)
        return process

    monkeypatch.setattr(
        test_display.shutil,
        "which",
        lambda name: name if name in {"Xvfb", "gtk4-broadwayd"} else None,
    )
    if explicit:
        monkeypatch.setenv("DMM_TEST_DISPLAY", "broadway")
    monkeypatch.setattr(test_display.subprocess, "Popen", launch)
    monkeypatch.setenv("GSK_RENDERER", "gl")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-host")
    before = os.environ.copy()
    with test_display.headless_display():
        assert launched_cmds == ["gtk4-broadwayd"]
        assert os.environ["GDK_BACKEND"] == "broadway"
        assert os.environ["BROADWAY_DISPLAY"] == ":1"
        assert os.environ["GSK_RENDERER"] == "cairo"
        assert {"DISPLAY", "WAYLAND_DISPLAY"}.isdisjoint(os.environ)
        runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        assert runtime.exists()
    assert not runtime.exists()
    assert processes[0].poll() is not None
    assert os.environ == before


def test_server_launch_permission_error_restores_environment(monkeypatch):
    monkeypatch.setattr(test_display.shutil, "which", lambda name: name)

    def denied(*args, **kwargs):
        raise PermissionError("display executable denied")

    monkeypatch.setattr(test_display.subprocess, "Popen", denied)
    before = os.environ.copy()
    with pytest.raises(RuntimeError, match="gtk4-broadwayd failed to start: .*denied") as error:
        with test_display.headless_display():
            pytest.fail("permission error must not yield")
    assert isinstance(error.value.__cause__, PermissionError)
    assert os.environ == before
