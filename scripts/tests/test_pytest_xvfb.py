"""The opt-in launcher fails before entering pytest if isolation is unavailable."""

import os
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from scripts import pytest_xvfb


def test_missing_bubblewrap_reports_requirement(monkeypatch, capsys):
    monkeypatch.setattr(pytest_xvfb.shutil, "which", lambda name: None)
    assert pytest_xvfb.main() == 4
    assert "requires Bubblewrap" in capsys.readouterr().err


def test_unchanged_namespaces_prevent_pytest_start(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["isolated pytest", *pytest_xvfb.test_display.display_namespace_ids()]
    )
    monkeypatch.setattr(
        pytest_xvfb.subprocess, "run", lambda *a, **kw: pytest.fail("started pytest child")
    )
    assert pytest_xvfb._run_inside() == 4
    assert "private /tmp and network namespace" in capsys.readouterr().err


def test_child_rejects_unchanged_namespaces(monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["isolated child", *pytest_xvfb.test_display.display_namespace_ids(), ":42"]
    )
    monkeypatch.setattr(pytest, "main", lambda args: pytest.fail("started pytest"))
    assert pytest_xvfb._run_pytest_child() == 4
    assert "private /tmp and network namespace" in capsys.readouterr().err


def test_supervisor_runs_pytest_child_while_xvfb_stays_alive(monkeypatch):
    events: list[str] = []
    captured_cmd: list[str] = []

    @contextmanager
    def fake_headless_display():
        events.append("xvfb-start")
        monkeypatch.setenv("DISPLAY", ":88")
        try:
            yield
        finally:
            events.append("xvfb-reap")

    def fake_run(cmd, *, check):
        assert check is False
        captured_cmd.extend(cmd)
        events.append("child-run")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pytest_xvfb.test_display, "enable_namespaced_xvfb", lambda t, n: None)
    monkeypatch.setattr(pytest_xvfb.test_display, "headless_display", fake_headless_display)
    monkeypatch.setattr(pytest_xvfb.subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["isolated pytest", "host-tmp", "host-net", "-q", "tests/"])

    assert pytest_xvfb._run_inside() == 0
    assert events == ["xvfb-start", "child-run", "xvfb-reap"]
    assert captured_cmd[3:] == ["host-tmp", "host-net", ":88", "-q", "tests/"]
    assert os.environ.get("DISPLAY") == ":88"


def test_xdist_worker_reuses_parent_xvfb_handoff_and_rejects_unisolated_namespaces(monkeypatch):
    import importlib.util
    from pathlib import Path

    conftest_path = Path(__file__).resolve().parents[2] / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("_root_tests_conftest", conftest_path)
    assert spec is not None and spec.loader is not None
    root_conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(root_conftest)

    display_mod = pytest_xvfb.test_display
    monkeypatch.setattr(display_mod, "_XVFB_NAMESPACED", False)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_DISPLAY", None)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_NAMESPACES", None)
    monkeypatch.setattr(
        display_mod, "display_namespace_ids", lambda: ("private-tmp", "private-net")
    )
    monkeypatch.setattr(
        display_mod.subprocess, "Popen", lambda *a, **kw: pytest.fail("spawned nested server")
    )

    display_mod.use_parent_namespaced_xvfb("tmp", "net", ":88")
    node = SimpleNamespace(workerinput={})
    root_conftest.pytest_configure_node(node)
    assert node.workerinput["dmm_parent_xvfb"] == ("tmp", "net", ":88")

    # Simulate a fresh xdist worker process with cleared module globals.
    monkeypatch.setattr(display_mod, "_XVFB_NAMESPACED", False)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_DISPLAY", None)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_NAMESPACES", None)

    cleanups: list[object] = []
    config = SimpleNamespace(
        stash=pytest.Stash(),
        add_cleanup=cleanups.append,
        getoption=lambda name: "" if name == "markexpr" else None,
        workerinput=dict(node.workerinput),
    )
    try:
        root_conftest.pytest_sessionstart(SimpleNamespace(config=config))
        assert root_conftest._DISPLAY_ERROR not in config.stash
        assert os.environ["GDK_BACKEND"] == "x11"
        assert os.environ["DISPLAY"] == ":88"
        assert "BROADWAY_DISPLAY" not in os.environ
    finally:
        for cleanup in reversed(cleanups):
            cleanup()

    # An unisolated worker must fail display validation rather than falling back to Broadway.
    monkeypatch.setattr(display_mod, "display_namespace_ids", lambda: ("tmp", "private-net"))
    monkeypatch.setattr(display_mod, "_XVFB_NAMESPACED", False)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_DISPLAY", None)
    monkeypatch.setattr(display_mod, "_PARENT_XVFB_NAMESPACES", None)

    bad_cleanups: list[object] = []
    bad_config = SimpleNamespace(
        stash=pytest.Stash(),
        add_cleanup=bad_cleanups.append,
        getoption=lambda name: "" if name == "markexpr" else None,
        workerinput=dict(node.workerinput),
    )
    try:
        root_conftest.pytest_sessionstart(SimpleNamespace(config=bad_config))
        assert (
            "private /tmp and network namespace" in bad_config.stash[root_conftest._DISPLAY_ERROR]
        )
    finally:
        for cleanup in reversed(bad_cleanups):
            cleanup()
