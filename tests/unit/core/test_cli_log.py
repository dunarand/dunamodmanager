"""Offline diagnostics preserve managed inputs and expose incomplete checks."""

import errno
import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing
from unittest.mock import patch

import pytest

from tests.unit.core.test_cli_inspection import (
    UID_A,
    baseline_database,
    configured_game,
    environment,
    invoke,
    invoke_batch,
    snapshot,
)


@pytest.fixture
def diagnostic_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    return home


def library(home, *, strategy="copy", manifest=True):
    game = configured_game(home)
    db = baseline_database(home)
    stage = home / f"staging/test_installation/Test_Mod_{UID_A}"
    stage.mkdir(parents=True)
    (stage / ".dmm_staged").write_text("test.zip")
    (stage / "payload.bin").write_bytes(b"payload")
    (stage / "config.json").write_text('{"mutable": true}')
    downloads = home / "downloads/test_installation"
    downloads.mkdir(parents=True)
    (downloads / "test.zip").write_bytes(b"archive")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE local_files SET status='Enabled' WHERE mod_uid=?", (UID_A,))
        conn.execute(
            "INSERT INTO mod_requirements_sync VALUES ('test_game', ?, ?)",
            (UID_A, int(time.time())),
        )
    overlay = home / "config/dunamodmanager/plugins/test_game.yaml"
    data = json.loads(overlay.read_text())
    data["deployment_rules"][0]["strategy"] = strategy
    overlay.write_text(json.dumps(data))
    records = []
    for name in ("payload.bin", "config.json"):
        source, target = stage / name, game / name
        if strategy == "symlink":
            target.symlink_to(source)
        elif strategy == "hardlink":
            os.link(source, target)
        else:
            target.write_bytes(source.read_bytes())
        records.append(
            {
                "rel_path": name,
                "strategy": strategy,
                "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "target_root": "game_root",
            }
        )
    if manifest:
        (stage / ".dmm_manifest.json").write_text(
            json.dumps({"mod_uid": UID_A, "file_name": "test.zip", "deployed_files": records})
        )
    return game, stage, db


def test_fresh_logs_do_not_initialize(diagnostic_home):
    # Export is tested below outside HOME; this branch uses a temp absolute destination.
    export_path = diagnostic_home.parent / "export.json"
    before = snapshot(diagnostic_home)
    outcomes = invoke_batch(
        diagnostic_home,
        [
            ("log", "app"),
            ("log", "export", "--out", str(export_path)),
        ],
    )
    for status, result in outcomes:
        assert status == 0, result
        assert result["data"]["entries"] == []
    assert snapshot(diagnostic_home) == before


def app_log(home, content):
    path = home / "data/dunamodmanager/logs/dmm_2026-10-29_10-00-00.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_finite_logs_minimum_level_tail_multiline_and_redaction(diagnostic_home):
    path = app_log(
        diagnostic_home,
        (
            "[INFO] hidden\n[ERROR] Authorization: Bearer SECRET_A\n"
            "  at secret api_key=SECRET_B\n"
            "[CRITICAL] nxm://test_game/mods/1?key=SECRET_C&expires=123\n"
            "[WARNING] \\u001b[31m safe\n"
        ).replace("\\u001b", "\x1b"),
    )
    before = snapshot(diagnostic_home)
    status, payload = invoke(diagnostic_home, "log", "app", "--level", "warning", "--tail", "2")
    assert status == 0, payload
    data = payload["data"]
    assert [e["severity"] for e in data["entries"]] == ["CRITICAL", "WARNING"]
    assert data["tail_truncated"] is True
    raw = json.dumps(data)
    assert all(
        secret not in raw for secret in ("SECRET_A", "SECRET_B", "SECRET_C", "hidden", "\x1b")
    )
    assert "REDACTED" in raw
    assert snapshot(diagnostic_home) == before
    assert path.is_file()


def test_log_limits_exposed_and_newest_session_selected(diagnostic_home):
    app_log(diagnostic_home, "[ERROR] old\n")
    newer = diagnostic_home / "data/dunamodmanager/logs/dmm_2026-10-29_11-00-00.log"
    newer.write_text("[ERROR] payload\n" * 35000)
    before = snapshot(diagnostic_home)
    status, result = invoke(diagnostic_home, "log", "app", "--tail", "10000")
    assert status == 0, result
    data = result["data"]
    assert data["sources"][0]["path"] == str(newer)
    assert data["sources"][0]["byte_truncated"] is True
    assert data["sources"][0]["line_truncated"] is True
    assert len(data["entries"]) <= 5000
    assert snapshot(diagnostic_home) == before


def test_export_is_atomic_redacted_and_refuses_existing_or_managed_destinations(diagnostic_home):
    log = app_log(diagnostic_home, "[ERROR] password=SECRET\n")
    before = snapshot(diagnostic_home)
    output = diagnostic_home.parent / "report.json"
    (s1, r1), (s2, r2), (s3, r3), (s4, r4) = invoke_batch(
        diagnostic_home,
        [
            ("log", "export", "--out", str(output)),
            ("log", "export", "--out", str(output)),
            ("log", "export", "--out", str(output), "--overwrite"),
            ("log", "export", "--out", str(log), "--overwrite"),
        ],
    )
    assert s1 == 0, r1
    assert "SECRET" not in output.read_text()
    assert json.loads(output.read_text())["sources"][0]["included"] is True
    assert s2 == 3 and r2["error"]["code"] == "output_exists"
    assert s3 == 0, r3
    assert s4 == 3 and r4["error"]["code"] == "unsafe_export_path"
    assert snapshot(diagnostic_home) == before


@pytest.mark.parametrize("error", [errno.EACCES, errno.ENOSPC])
def test_export_write_failures_preserve_existing_output_and_clean_temp_files(
    diagnostic_home, monkeypatch, error
):
    from dunamodmanager.cli import run

    for key, value in environment(diagnostic_home).items():
        if key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, value)
    output = diagnostic_home.parent / "report.json"
    output.write_text("prior")
    before = snapshot(diagnostic_home)
    with patch("dunamodmanager.core.utils.fs.os.replace", side_effect=OSError(error, "failure")):
        assert run(["log", "export", "--out", str(output), "--overwrite", "--json"]) == 1
    assert output.read_text() == "prior"
    assert list(output.parent.glob(".dmm_tmp_*")) == []
    assert snapshot(diagnostic_home) == before


def test_deferred_or_invalid_modes_fail_before_loading(diagnostic_home):
    before = snapshot(diagnostic_home)
    outcomes = invoke_batch(
        diagnostic_home,
        [
            ("log", "app", "--follow"),
            ("log", "app", "--jsonl"),
            ("log", "app", "--tail", "0"),
        ],
    )
    for status, data in outcomes:
        assert status == 2 and data["error"]["code"] == "invalid_arguments"
    assert snapshot(diagnostic_home) == before


@pytest.mark.parametrize(
    "contents", ["[ERROR] engine\n  at frame\n", '{"CrashReason":"test crash"}', "{broken"]
)
def test_game_log_discovery_and_strict_crash_parsing(diagnostic_home, contents):
    game = configured_game(diagnostic_home)
    logs = game / "logs"
    logs.mkdir()
    path = logs / ("crash.json" if contents.startswith("{") else "engine.log")
    path.write_text(contents)
    before = snapshot(diagnostic_home)
    status, payload = invoke(diagnostic_home, "log", "game", "--category", "engine")
    assert status == (1 if contents == "{broken" else 0), payload
    data = payload["data"]
    assert data["sources"][0]["path"] == str(path)
    if contents == "{broken":
        assert data["sources"][0]["reason"] == "log_parse_failed"
        assert data["complete"] is False
    elif contents.startswith("{"):
        assert data["entries"][0]["severity"] == "CRITICAL"
    else:
        assert data["entries"][0]["traceback_lines"] == ["  at frame"]
    assert snapshot(diagnostic_home) == before


def test_inaccessible_inputs_are_explicit_failures(diagnostic_home, monkeypatch, capsys):
    from dunamodmanager.cli import run

    log = app_log(diagnostic_home, "[ERROR] test\n")
    for key, value in environment(diagnostic_home).items():
        if key == "HOME" or key.startswith("XDG_"):
            monkeypatch.setenv(key, value)
    denied = log
    original = os.open

    def guarded_open(path, *args, **kwargs):
        if str(path) == str(denied):
            raise PermissionError(errno.EACCES, "denied")
        return original(path, *args, **kwargs)

    before = snapshot(diagnostic_home)
    with patch("os.open", side_effect=guarded_open):
        assert run(["log", "app", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["complete"] is False
    assert data["sources"][0]["errno"] == errno.EACCES
    assert snapshot(diagnostic_home) == before


def test_atomic_export_publication_refuses_creation_race(diagnostic_home):
    from dunamodmanager.core.utils.fs import atomic_write_bytes

    output = diagnostic_home / "export.json"
    original = os.link

    def race(source, destination):
        output.write_text("concurrent")
        return original(source, destination)

    with (
        patch("dunamodmanager.core.utils.fs.os.link", side_effect=race),
        pytest.raises(FileExistsError),
    ):
        atomic_write_bytes(output, b"new", overwrite=False)
    assert output.read_text() == "concurrent"
    assert list(diagnostic_home.glob(".dmm_tmp_*")) == []


def test_redaction_covers_headers_urls_nested_values_and_terminal_controls():
    from dunamodmanager.core.services.logging.sanitizing import sanitize

    source = {
        "Authorization": "Bearer SECRET_A",
        "nested": [
            "Authorization=Bearer SECRET_B",
            "Cookie: session=SECRET_C",
            "https://user:SECRET_D@example.test/file?X-Signature=SECRET_E",
            "nxm://test_game/mods/1?key=SECRET_F",
            "api-key='SECRET G'",
            "\x1b]52;clipboard\x07\x9b31m\u202e",
        ],
    }
    output = json.dumps(sanitize(source), ensure_ascii=False)
    assert "SECRET" not in output
    assert all(char not in output for char in ("\x1b", "\x07", "\x9b", "\u202e"))


def test_source_limit_and_category_selection_are_explicit(diagnostic_home):
    game = configured_game(diagnostic_home)
    engine = game / "logs"
    engine.mkdir()
    for n in range(25):
        (engine / f"engine_{n}.log").write_text("[ERROR] engine\n")
    mod = game / "framework.log"
    mod.write_text("[WARNING] framework\n")
    overlay = diagnostic_home / "config/dunamodmanager/plugins/test_game.yaml"
    data = json.loads(overlay.read_text())
    data["mod_log_dirs"] = [str(mod)]
    overlay.write_text(json.dumps(data))
    before = snapshot(diagnostic_home)
    (s_engine, d_engine), (s_mod, d_mod) = invoke_batch(
        diagnostic_home,
        [
            ("log", "game", "--category", "engine"),
            ("log", "game", "--category", "mod"),
        ],
    )
    assert s_engine == 0, d_engine
    assert d_engine["data"]["truncated"] is True
    assert d_engine["data"]["discovery_truncated"] is True
    assert sum(s["included"] for s in d_engine["data"]["sources"]) == 16
    assert d_engine["data"]["sources"][-1]["reason"] == "source_limit"
    assert s_mod == 0, d_mod
    assert d_mod["data"]["entries"][0]["message"] == "framework"
    assert snapshot(diagnostic_home) == before


def test_special_log_source_cannot_block(diagnostic_home):
    app_log(diagnostic_home, "[ERROR] prior\n").unlink()
    fifo = diagnostic_home / "data/dunamodmanager/logs/dmm_pipe.log"
    os.mkfifo(fifo)
    status, data = invoke(diagnostic_home, "log", "app")
    assert status == 1, data
    assert data["data"]["sources"][0]["reason"] == "log_read_failed"
    assert fifo.stat().st_size == 0


def test_no_network_keyring_gi_or_writable_runtime_in_fresh_process(diagnostic_home):
    import subprocess
    import sys

    library(diagnostic_home)
    app_log(diagnostic_home, "[INFO] test\n")
    probe = """
import importlib.abc
import socket
import sys
import io
import json
import contextlib
class Guard(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'gi' or fullname.startswith('gi.'):
            raise ImportError('GI unavailable')
        if fullname.startswith(('keyring', 'requests', 'dunamodmanager.gui',
              'dunamodmanager.core.manager', 'dunamodmanager.core.db.manager',
              'dunamodmanager.core.api', 'dunamodmanager.core.downloader',
              'dunamodmanager.core.cache', 'dunamodmanager.core.parser',
              'dunamodmanager.core.staging')):
            raise AssertionError('Forbidden import: ' + fullname)
sys.meta_path.insert(0, Guard())
def forbidden(*args, **kwargs):
    raise AssertionError('Network access forbidden')
socket.socket.connect = forbidden
socket.socket.connect_ex = forbidden
socket.create_connection = forbidden
from dunamodmanager.core.config import AppConfig
original = AppConfig.__init__
def construct(self, *args, **kwargs):
    assert kwargs.get('read_only') is True, 'Writable AppConfig constructed'
    original(self, *args, **kwargs)
AppConfig.__init__ = construct
from dunamodmanager.cli import run

for args in (["game", "list"], ["mod", "list"], ["log", "app"]):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        status = run([*args, "--json"])
    assert status == 0, f"Command {args} exited with status {status}: {buf.getvalue()}"
    assert json.loads(buf.getvalue())["success"] is True
"""
    before = snapshot(diagnostic_home)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        env=environment(diagnostic_home),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert snapshot(diagnostic_home) == before


@pytest.mark.parametrize("signal,status", [(KeyboardInterrupt, 130), ("terminate", 143)])
def test_interrupted_export_cleans_temp_and_preserves_previous_output(
    diagnostic_home, monkeypatch, capsys, signal, status
):
    from dunamodmanager.cli import TerminationError, run

    for key, value in environment(diagnostic_home).items():
        if key == "HOME" or key.startswith("XDG_"):
            monkeypatch.setenv(key, value)
    output = diagnostic_home.parent / "report.json"
    output.write_text("previous")
    before = snapshot(diagnostic_home)
    exception = TerminationError if signal == "terminate" else signal
    with patch("dunamodmanager.core.utils.fs.os.fsync", side_effect=exception):
        assert run(["log", "export", "--out", str(output), "--overwrite", "--json"]) == status
    assert json.loads(capsys.readouterr().out)["success"] is False
    assert output.read_text() == "previous"
    assert list(output.parent.glob(".dmm_tmp_*")) == []
    assert snapshot(diagnostic_home) == before


def test_game_log_discovery_rejects_escaping_symlink(diagnostic_home):
    game = configured_game(diagnostic_home)
    logs = game / "logs"
    logs.mkdir()
    outside = diagnostic_home.parent.parent / "sensitive.txt"
    outside.write_text("secret")
    symlink = logs / "escape.log"
    symlink.symlink_to(outside)
    try:
        before = snapshot(diagnostic_home)
        status, payload = invoke(diagnostic_home, "log", "game", "--category", "engine")
        assert status == 3, payload
        assert payload["error"]["code"] == "unsafe_path"
        assert snapshot(diagnostic_home) == before
    finally:
        if outside.exists():
            outside.unlink()


def test_log_export_refuses_plugin_staging_path(diagnostic_home):
    _, stage, _ = library(diagnostic_home)
    output = stage / "export.json"
    status, payload = invoke(
        diagnostic_home, "log", "export", "--game", "test_game", "--out", str(output), "--overwrite"
    )
    assert status == 3, payload
    assert payload["error"]["code"] == "unsafe_export_path"


def test_redaction_covers_compound_credential_names_and_bare_tokens(diagnostic_home):
    from dunamodmanager.core.services.logging.sanitizing import sanitize, sanitize_text

    jwt_token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyXzQ1NiJ9.sig_JWT_LEAK_789"
    structured = {
        "nexus_api_key": "NEXUS_DICT_LEAK",
        "github_token": "ghp_DICT_LEAK_123",
        "oauth_access_token": "OAUTH_ACCESS_DICT_LEAK",
        "oauth_refresh_token": "OAUTH_REFRESH_DICT_LEAK",
        "oauth_state": "OAUTH_STATE_DICT_LEAK",
        "status_code": 404,
        "exit_code": 1,
        "window_state": "maximized",
        "sort_key": "name",
    }
    cleaned = sanitize(structured)
    for field in (
        "nexus_api_key",
        "github_token",
        "oauth_access_token",
        "oauth_refresh_token",
        "oauth_state",
    ):
        assert cleaned[field] == "[REDACTED]"
    assert cleaned["status_code"] == 404
    assert cleaned["exit_code"] == 1
    assert cleaned["window_state"] == "maximized"
    assert cleaned["sort_key"] == "name"

    raw_line = (
        f"ghp_BARE_123 github_pat_BARE_456 {jwt_token} Bearer BARE_BEARER_789 "
        "status_code=404 exit_code=0"
    )
    cleaned_line = sanitize_text(raw_line)
    for secret in ("ghp_BARE_123", "github_pat_BARE_456", "sig_JWT_LEAK_789", "BARE_BEARER_789"):
        assert secret not in cleaned_line
    assert "status_code=404" in cleaned_line
    assert "exit_code=0" in cleaned_line

    app_log(
        diagnostic_home,
        (
            '[ERROR] github_token="ghp_EXPORT_LEAK_123" '
            "oauth_access_token=eyJ_EXPORT_LEAK_456 "
            "oauth_refresh_token: ref_EXPORT_LEAK_789 "
            "nexus_api_key=NEXUS_EXPORT_LEAK_012 "
            f"bare_jwt {jwt_token} Bearer BEARER_EXPORT_345\n"
        ),
    )
    export_path = diagnostic_home.parent / "diag_export.json"
    status, payload = invoke(
        diagnostic_home, "log", "export", "--out", str(export_path), "--overwrite"
    )
    assert status == 0, payload
    exported_text = export_path.read_text(encoding="utf-8")
    for secret in (
        "ghp_EXPORT_LEAK_123",
        "eyJ_EXPORT_LEAK_456",
        "ref_EXPORT_LEAK_789",
        "NEXUS_EXPORT_LEAK_012",
        "sig_JWT_LEAK_789",
        "BEARER_EXPORT_345",
    ):
        assert secret not in exported_text


def test_read_logs_handles_zero_and_negative_tail(diagnostic_home):
    from dunamodmanager.core.services.logging.observation import read_logs

    log_path = app_log(
        diagnostic_home,
        "[ERROR] line one\n[ERROR] line two\n[ERROR] line three\n",
    )
    zero_result = read_logs(log_path.parent, tail=0)
    assert zero_result["entries"] == []
    assert zero_result["tail_truncated"] is True
    assert zero_result["truncated"] is True

    with pytest.raises(ValueError, match="non-negative"):
        read_logs(log_path.parent, tail=-1)
