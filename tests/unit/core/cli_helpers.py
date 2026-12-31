"""Shared subprocess observation harness for read-only CLI inspection and log tests."""

from __future__ import annotations

import atexit
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from dunamodmanager.core.constants.database import CURRENT_SCHEMA_VERSION
from dunamodmanager.core.db.schema import create_tables

UID_A = "00000000-0000-4000-8000-000000000001"
UID_B = "00000000-0000-4000-8000-000000000002"


def environment(home: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("DMM_")
        and key not in {"DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS"}
    }
    env["HOME"] = str(home)
    for key in ("CONFIG", "DATA", "STATE", "CACHE"):
        env[f"XDG_{key}_HOME"] = str(home / key.lower())
    return env


GUARD_PROLOGUE = """
import importlib.abc
import sys
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'gi' or fullname.startswith('gi.'):
            raise ImportError('GI intentionally unavailable')
        if fullname.startswith(('dunamodmanager.gui', 'dunamodmanager.core.manager',
                                'dunamodmanager.core.db.manager',
                                'dunamodmanager.core.services.local_mod_scanner',
                                'dunamodmanager.core.downloader', 'dunamodmanager.core.api',
                                'keyring', 'requests')):
            raise AssertionError('Forbidden observation import: ' + fullname)
sys.meta_path.insert(0, Guard())
def deny_network(event, args):
    if event in ('socket.__new__', 'socket.connect', 'urllib.Request'):
        raise AssertionError('Forbidden observation network operation: ' + event)
sys.addaudithook(deny_network)
"""

_WORKER_SCRIPT = (
    GUARD_PROLOGUE
    + """
import contextlib
import io
import json
import os
from dunamodmanager.cli import run

ipc_out = sys.stdout
for raw_line in sys.stdin:
    line = raw_line.strip()
    if not line:
        continue
    request = json.loads(line)
    home = request['home']
    os.environ['HOME'] = home
    for key in ('CONFIG', 'DATA', 'STATE', 'CACHE'):
        os.environ[f'XDG_{key}_HOME'] = os.path.join(home, key.lower())
    results = []
    for args in request['commands']:
        buf = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            status = run(list(args) + ['--json'])
        payload = json.loads(buf.getvalue()) if buf.getvalue().strip() else {}
        results.append((status, payload))
    ipc_out.write(json.dumps(results) + '\\n')
    ipc_out.flush()
"""
)


class _ObservationWorker:
    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self._home_dir: tempfile.TemporaryDirectory[str] | None = None

    def _start(self) -> subprocess.Popen[str]:
        self.close()
        self._home_dir = tempfile.TemporaryDirectory(prefix="dmm_obs_worker_")
        self._proc = subprocess.Popen(
            [sys.executable, "-c", _WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=environment(Path(self._home_dir.name)),
        )
        return self._proc

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
            for stream in (proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    try:
                        stream.close()
                    except OSError:
                        pass
        if self._home_dir is not None:
            self._home_dir.cleanup()
            self._home_dir = None

    def run_batch(self, home: Path, commands):
        payload = (
            json.dumps({"home": str(home), "commands": [list(args) for args in commands]}) + "\n"
        )
        for attempt in range(2):
            proc = self._proc
            if proc is None or proc.poll() is not None:
                proc = self._start()
            assert proc.stdin is not None and proc.stdout is not None
            try:
                proc.stdin.write(payload)
                proc.stdin.flush()
                line = proc.stdout.readline()
            except BrokenPipeError:
                line = ""
            if line:
                return json.loads(line)
            stderr = proc.stderr.read() if proc.stderr is not None else ""
            returncode = proc.wait()
            self.close()
            if attempt == 1:
                raise AssertionError(
                    f"Observation worker exited unexpectedly ({returncode}): {stderr}"
                )
        raise AssertionError("Observation worker failed to produce a response")


_observation_worker = _ObservationWorker()
atexit.register(_observation_worker.close)


def invoke_fresh(home: Path, *arguments: str):
    probe = (
        GUARD_PROLOGUE
        + "import runpy\nrunpy.run_module('dunamodmanager.cli', run_name='__main__')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe, *arguments, "--json"],
        env=environment(home),
        capture_output=True,
        text=True,
        timeout=20,
    )
    payload = json.loads(result.stdout)
    assert payload["schema_version"] == 1
    assert (payload["error"] is None) == payload["success"]
    return result.returncode, payload


def invoke_batch(home: Path, commands):
    outcomes = _observation_worker.run_batch(home, commands)
    assert len(outcomes) == len(commands)
    for _code, payload in outcomes:
        assert payload.get("schema_version") == 1
        assert (payload.get("error") is None) == payload.get("success")
    return outcomes


def invoke(home: Path, *arguments: str):
    return invoke_batch(home, [arguments])[0]


def snapshot(home: Path) -> dict[str, tuple[int, int] | None]:
    result: dict[str, tuple[int, int] | None] = {}
    base = str(home)
    for root, dirs, files in os.walk(base):
        for d in dirs:
            result[os.path.relpath(os.path.join(root, d), base)] = None
        for name in files:
            if name.endswith(("-wal", "-shm")):
                continue
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
                result[os.path.relpath(path, base)] = (st.st_size, st.st_mtime_ns)
            except OSError:
                pass
    return result


def configured_game(home: Path) -> Path:
    plugins = home / "config/dunamodmanager/plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    game = home / "test_installation"
    game.mkdir(exist_ok=True)
    (plugins / "test_game.yaml").write_text(
        json.dumps(
            {
                "game_id": "test_installation",
                "domain_name": "test_game",
                "display_name": "Test Game",
                "deployment_root": str(game),
                "game_log_dirs": ["logs"],
                "deployment_rules": [{"pattern": "*", "strategy": "copy"}],
                "target_roots": {"external": {"path": "$XDG_DATA_HOME/other_target"}},
            }
        )
    )
    state = home / "state/dunamodmanager/state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps({"active_game_id": "Test Game", "unknown_state": {"preserve": True}})
    )
    settings = home / "config/dunamodmanager/settings.json"
    settings.write_text(
        json.dumps(
            {
                "downloaded_mods_root": str(home / "downloads"),
                "staging_root": str(home / "staging"),
                "unknown_setting": {"preserve": True},
            }
        )
    )
    return game


def baseline_database(home: Path) -> Path:
    path = home / "data/dunamodmanager/dmm.sqlite"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    create_tables(conn)
    conn.execute(f"PRAGMA user_version={CURRENT_SCHEMA_VERSION}")
    for uid, provider_id in ((UID_A, "101"), (UID_B, "102")):
        conn.execute(
            "INSERT INTO mod_identities VALUES (?, 'test_game', 'nexus', ?)", (uid, provider_id)
        )
        conn.execute(
            "INSERT INTO mod_metadata (game_id,mod_uid,name) VALUES ('test_game', ?, 'Test Mod')",
            (uid,),
        )
    conn.execute(
        "INSERT INTO downloaded_archives (game_id,mod_uid,file_id,file_name) "
        "VALUES ('test_game',?,'1','test.zip')",
        (UID_A,),
    )
    conn.execute("INSERT INTO local_files VALUES ('test_game',?,'test.zip','Disabled')", (UID_A,))
    conn.execute(
        "INSERT INTO local_files VALUES ('test_game',?,'missing.zip','Needs Repair')", (UID_B,)
    )
    conn.execute(
        "INSERT INTO mod_profiles VALUES ('test_game','test_profile','Test Profile',1,0,0)"
    )
    conn.commit()
    conn.close()
    return path
