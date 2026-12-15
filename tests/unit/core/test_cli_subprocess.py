"""CLI bootstrap proofs run in fresh interpreters without GTK pytest fixtures."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_BOOTSTRAP_GUARD = """
import importlib.abc
import importlib.metadata
import sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'gi' or fullname.startswith('gi.'):
            raise ImportError('GI intentionally unavailable')
        if fullname.startswith(('dunamodmanager.gui', 'dunamodmanager.core.config',
                                'dunamodmanager.core.state', 'dunamodmanager.core.db',
                                'dunamodmanager.core.plugins', 'dunamodmanager.core.downloader',
                                'dunamodmanager.core.credentials')):
            raise AssertionError('Forbidden bootstrap import: ' + fullname)
sys.meta_path.insert(0, Guard())
"""


def _isolated_env(home):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DMM_")
        and key not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
    }
    env["HOME"] = str(home)
    for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
        env[f"XDG_{kind}_HOME"] = str(home / kind.lower())
    return env


def _run_fresh_cli(tmp_path, launcher, arguments):
    home = tmp_path / "home"
    if not home.exists():
        home.mkdir()
    probe = (
        _BOOTSTRAP_GUARD
        + """
import runpy
launcher = sys.argv.pop(1)
if launcher == 'module':
    runpy.run_module('dunamodmanager.cli', run_name='__main__')
else:
    entry = next(e for e in importlib.metadata.distribution('dunamodmanager').entry_points
                 if e.group == 'console_scripts' and e.name == launcher)
    entry.load()()
"""
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, launcher, *arguments],
        env=_isolated_env(home),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert list(home.iterdir()) == []
    return result


@pytest.mark.parametrize("launcher", ["dmm", "dunamodmanager", "module"])
def test_fresh_cli_launcher_equivalence(tmp_path, launcher):
    result = _run_fresh_cli(tmp_path, launcher, ["--help"])
    assert result.returncode == 0, result.stderr
    assert "--help" in result.stdout


def test_package_module_prints_help(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "dunamodmanager", "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "--help" in result.stdout


def test_fresh_cli_without_domain_or_gi(tmp_path):
    cases = [
        (["--help"], 0, False),
        (["--cli"], 0, False),
        (["update", "--help"], 0, False),
        (["dev", "launch", "--help"], 0, False),
        (["udpate", "--json"], 2, True),
        (["update", "--bad-option", "--json"], 2, True),
        (["--cli", "--focus", "test_mod", "--json"], 2, True),
        (["--json", "dev", "launch"], 2, True),
        (["--focus", "test_mod", "update", "--json"], 2, True),
        (["update", "--simulate", "--check", "--json", "-v"], 0, True),
    ]
    home = tmp_path / "home"
    home.mkdir()
    probe = (
        _BOOTSTRAP_GUARD
        + """
import contextlib
import io
import json
entry = next(e for e in importlib.metadata.distribution('dunamodmanager').entry_points
             if e.group == 'console_scripts' and e.name == 'dmm')
main_fn = entry.load()
outcomes = []
for arguments in json.loads(sys.argv[1]):
    out = io.StringIO()
    err = io.StringIO()
    sys.argv = ['dmm', *arguments]
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            main_fn()
        except SystemExit as exc:
            code = int(exc.code or 0)
    outcomes.append((code, out.getvalue()))
print(json.dumps(outcomes))
"""
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, json.dumps([args for args, _, _ in cases])],
        env=_isolated_env(home),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert list(home.iterdir()) == []
    outcomes = json.loads(result.stdout)
    assert len(outcomes) == len(cases)
    for (arguments, status, structured), (returncode, stdout) in zip(cases, outcomes, strict=True):
        assert returncode == status, (arguments, returncode, stdout)
        if structured:
            envelope = json.loads(stdout)
            assert envelope["schema_version"] == 1
            assert envelope["success"] == (status == 0)
            assert (envelope["error"] is None) == (status == 0)
        else:
            assert "--help" in stdout


def test_cli_is_package_without_module_collision():
    import dunamodmanager.cli as cli

    package = Path(cli.__file__).parent
    assert package.name == "cli"
    assert (package / "__main__.py").is_file()
    assert not package.with_suffix(".py").exists()


@pytest.mark.parametrize("unbuffered", [False, True])
def test_broken_pipe_exits_without_shutdown_traceback(tmp_path, unbuffered):
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    for kind in ("CONFIG", "DATA", "CACHE", "STATE"):
        env[f"XDG_{kind}_HOME"] = str(tmp_path / kind.lower())
    env["PYTHONUNBUFFERED"] = "1" if unbuffered else ""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        result = subprocess.run(
            [sys.executable, "-m", "dunamodmanager.cli", "--help"],
            env=env,
            stdout=write_fd,
            stderr=subprocess.PIPE,
            text=True,
            timeout=20,
        )
    finally:
        os.close(write_fd)
    assert result.returncode == 141
    assert result.stderr == ""
