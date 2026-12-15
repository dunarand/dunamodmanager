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
