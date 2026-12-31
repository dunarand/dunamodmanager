"""Tests for smoke test credential and configuration isolation."""

from __future__ import annotations

import hashlib
import os
import select
import signal
import stat
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def test_smoke_test_preserves_preexisting_credentials(tmp_path: Path) -> None:
    """Preexisting credentials in the dev home volume remain byte-for-byte identical."""
    fake_home = tmp_path / "home"
    config_dir = fake_home / ".config" / "dunamodmanager"
    config_dir.mkdir(parents=True, exist_ok=True)
    keyring_file = config_dir / ".dev_keyring.json"

    sentinel_content = (
        '{\n  "api_key": "sentinel_dev_secret_api_key_999",\n'
        '  "github_token": "sentinel_gh_pat_token_888"\n}'
    )
    keyring_file.write_text(sentinel_content, encoding="utf-8")
    os.chmod(keyring_file, 0o600)
    initial_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()

    # The smoke script checks these specific Steam IDs as part of its contract.
    # Seed minimal synthetic Steam in fake_home so discovery passes
    steamapps = fake_home / ".local" / "share" / "Steam" / "steamapps"
    steamapps.mkdir(parents=True, exist_ok=True)
    vdf_content = (
        '"libraryfolders"\n{\n  "0"\n  {\n'
        f'    "path" "{fake_home}/.local/share/Steam"\n'
        '    "apps"\n    {\n      "1091500" "1"\n    }\n  }\n}\n'
    )
    (steamapps / "libraryfolders.vdf").write_text(vdf_content, encoding="utf-8")
    (steamapps / "appmanifest_1091500.acf").write_text(
        '"AppState"\n{\n  "appid" "1091500"\n  "name" "Test Game One"\n}\n',
        encoding="utf-8",
    )

    # Secondary drive mock
    sec_drive = tmp_path / "secondary_drive" / "SteamLibrary" / "steamapps"
    sec_drive.mkdir(parents=True, exist_ok=True)
    (sec_drive / "appmanifest_489830.acf").write_text(
        '"AppState"\n{\n  "appid" "489830"\n  "name" "Test Game Two"\n}\n',
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env["PATH"] = f"{sys.prefix}/bin:{env.get('PATH', '')}"
    env["DMM_DEV_CONTAINER"] = "1"
    env["DMM_DEV_PLAINTEXT_KEYRING"] = "1"

    smoke_script = REPO_ROOT / "docker" / "tests" / "smoke_test.sh"
    proc = subprocess.run(
        ["bash", str(smoke_script)],
        env=env,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert "Dev plaintext keyring storage" in proc.stdout, proc.stdout + proc.stderr
    assert "Dev plaintext keyring storage            ... PASS" in proc.stdout, (
        proc.stdout + proc.stderr
    )

    # Regardless of whether GUI/display succeeded or skipped on headless host,
    # the sentinel credentials MUST be byte-for-byte unchanged!
    assert keyring_file.is_file(), "Original dev keyring file was deleted"
    final_content = keyring_file.read_text(encoding="utf-8")
    assert final_content == sentinel_content, (
        f"Original dev keyring modified! Diff:\nExpected: {sentinel_content}\n"
        f"Got: {final_content}\nStdout: {proc.stdout}\nStderr: {proc.stderr}"
    )
    final_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()
    assert final_hash == initial_hash, "Hash mismatch: original dev keyring was altered"
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600


def test_smoke_test_preserves_credentials_on_interruption(tmp_path: Path) -> None:
    """Interrupted smoke test run preserves original credentials via trap cleanup."""
    fake_home = tmp_path / "home"
    config_dir = fake_home / ".config" / "dunamodmanager"
    config_dir.mkdir(parents=True, exist_ok=True)
    keyring_file = config_dir / ".dev_keyring.json"

    sentinel_content = '{\n  "api_key": "sentinel_interactive_user_key"\n}'
    keyring_file.write_text(sentinel_content, encoding="utf-8")
    os.chmod(keyring_file, 0o600)
    initial_hash = hashlib.sha256(keyring_file.read_bytes()).hexdigest()

    # Block the first check after the smoke script has installed its cleanup trap.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fifo = tmp_path / "ready"
    os.mkfifo(fifo)
    dmm = bin_dir / "dmm"
    dmm.write_text(f'#!/bin/sh\nprintf ready > "{fifo}"\nexec cat\n', encoding="utf-8")
    dmm.chmod(0o755)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    env = {
        **os.environ,
        "HOME": str(fake_home),
        "TMPDIR": str(scratch),
        "PATH": f"{bin_dir}:{sys.prefix}/bin:{os.environ.get('PATH', '')}",
    }
    ready_fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    proc = subprocess.Popen(
        ["bash", str(REPO_ROOT / "docker/tests/smoke_test.sh")],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        readable, _, _ = select.select([ready_fd], [], [], 30)
        assert readable and os.read(ready_fd, 5) == b"ready", "Smoke check did not start"
        assert list(scratch.glob("dmm_smoke_*")), "Smoke temporary directory was not created"
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, _stderr = proc.communicate(timeout=30)
    finally:
        os.close(ready_fd)
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate(timeout=30)
    assert proc.returncode == 143, f"Expected SIGTERM exit 143, got {proc.returncode}"
    assert "PyGObject GTK4" not in stdout, "Smoke script continued running checks after SIGTERM"
    assert not list(scratch.glob("dmm_smoke_*")), "Smoke temporary directory leaked"

    # Keyring must remain untouched
    assert keyring_file.is_file()
    assert keyring_file.read_text(encoding="utf-8") == sentinel_content
    assert hashlib.sha256(keyring_file.read_bytes()).hexdigest() == initial_hash
    assert stat.S_IMODE(keyring_file.stat().st_mode) == 0o600
