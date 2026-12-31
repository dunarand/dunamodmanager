"""Tests for Docker boot contract, entrypoint command translation, and isolation."""

from __future__ import annotations

import hashlib
import os
import socket
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _create_mock_bin(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """Create a mock executable script that records its invocation arguments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / f"{name}_invocations.log"
    script = bin_dir / name
    script.write_text(
        f"#!/usr/bin/env bash\necho \"$@\" >> '{log_file}'\nexit 0\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)
    return script, log_file


def _create_mock_broadwayd(tmp_path: Path) -> tuple[Path, Path]:
    """Create a mock gtk4-broadwayd double that binds loopback and handles termination."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_file = tmp_path / "broadwayd_invocations.log"
    script = bin_dir / "gtk4-broadwayd"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, signal, socket, sys\n"
        "from pathlib import Path\n"
        f"Path({str(log_file)!r}).write_text(' '.join(sys.argv[1:]) + '\\n', encoding='utf-8')\n"
        "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
        "sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "sock.bind(('127.0.0.1', port))\n"
        "sock.listen()\n"
        "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "while True:\n"
        "    try:\n"
        "        conn, _ = sock.accept()\n"
        "        conn.close()\n"
        "    except Exception:\n"
        "        break\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IRUSR)
    return script, log_file


def _get_shared_runtime_sockets() -> dict[str, int]:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime or not Path(runtime).is_dir():
        return {}
    return {p.name: p.stat().st_ino for p in Path(runtime).glob("*socket*")}


def test_entrypoint_gui_translation_dispatches_plain_dmm(tmp_path: Path) -> None:
    """Invoking container 'gui' action translates to plain 'dmm' without 'gui' subcommand."""
    _, log_file = _create_mock_bin(tmp_path, "dmm")
    _, broadway_log = _create_mock_broadwayd(tmp_path)
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{tmp_path / 'bin'}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "empty_ws")
    env["VENV_DIR"] = str(tmp_path / "empty_venv")
    (tmp_path / "empty_ws").mkdir(exist_ok=True)
    (tmp_path / "empty_venv").mkdir(exist_ok=True)

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env.pop("DISPLAY", None)
    env["GDK_BACKEND"] = "broadway"
    env["BROADWAY_DISPLAY"] = ":99"
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        env["BROADWAY_PORT"] = str(reservation.getsockname()[1])

    initial_sockets = _get_shared_runtime_sockets()

    result = subprocess.run(
        ["bash", str(entrypoint), "gui"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, f"entrypoint failed: {result.stderr}"
    assert log_file.exists(), "dmm was not invoked"
    logged_args = log_file.read_text(encoding="utf-8").strip()
    assert logged_args == "", f"Expected bare dmm invocation, got args: '{logged_args}'"
    assert broadway_log.exists(), "gtk4-broadwayd double was not invoked"
    assert _get_shared_runtime_sockets() == initial_sockets, (
        "Shared session runtime socket was modified"
    )


def test_entrypoint_gui_with_arguments_preserves_flags(tmp_path: Path) -> None:
    """Extra flags passed after 'gui' are forwarded to 'dmm' without the 'gui' subcommand."""
    _, log_file = _create_mock_bin(tmp_path, "dmm")
    _, broadway_log = _create_mock_broadwayd(tmp_path)
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{tmp_path / 'bin'}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "empty_ws")
    env["VENV_DIR"] = str(tmp_path / "empty_venv")
    (tmp_path / "empty_ws").mkdir(exist_ok=True)
    (tmp_path / "empty_venv").mkdir(exist_ok=True)

    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    env["XDG_RUNTIME_DIR"] = str(runtime_dir)
    env.pop("DISPLAY", None)
    env["GDK_BACKEND"] = "broadway"
    env["BROADWAY_DISPLAY"] = ":99"
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        env["BROADWAY_PORT"] = str(reservation.getsockname()[1])

    initial_sockets = _get_shared_runtime_sockets()

    result = subprocess.run(
        ["bash", str(entrypoint), "gui", "--verbose", "--json"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, f"entrypoint failed: {result.stderr}"
    assert log_file.exists()
    logged_args = log_file.read_text(encoding="utf-8").strip()
    assert logged_args == "--verbose --json", f"Expected '--verbose --json', got '{logged_args}'"
    assert broadway_log.exists(), "gtk4-broadwayd double was not invoked"
    assert _get_shared_runtime_sockets() == initial_sockets, (
        "Shared session runtime socket was modified"
    )


def test_entrypoint_dmm_subcommand_forwarding(tmp_path: Path) -> None:
    """Invoking 'dmm' action forwards arguments cleanly to dmm."""
    _, log_file = _create_mock_bin(tmp_path, "dmm")
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{tmp_path / 'bin'}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "empty_ws")
    env["VENV_DIR"] = str(tmp_path / "empty_venv")
    (tmp_path / "empty_ws").mkdir(exist_ok=True)
    (tmp_path / "empty_venv").mkdir(exist_ok=True)

    result = subprocess.run(
        ["bash", str(entrypoint), "dmm", "update", "--check"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, f"entrypoint failed: {result.stderr}"
    assert log_file.exists()
    logged_args = log_file.read_text(encoding="utf-8").strip()
    assert logged_args == "update --check", f"Expected 'update --check', got '{logged_args}'"


def test_entrypoint_unknown_command_returns_nonzero(tmp_path: Path) -> None:
    """Unknown CLI action returns non-zero status."""
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["WORKSPACE_DIR"] = str(tmp_path)
    env["VENV_DIR"] = str(tmp_path)

    result = subprocess.run(
        ["bash", str(entrypoint), "nonexistent_subcommand_12345"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode != 0


def test_entrypoint_stale_metadata_diagnostic(tmp_path: Path) -> None:
    """Modified workspace uv.lock produces an actionable rebuild diagnostic."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    (mock_ws / "uv.lock").write_text("package_v2 = true\n", encoding="utf-8")

    mock_meta = tmp_path / "metadata"
    mock_meta.mkdir()
    (mock_meta / "uv.lock.sha256").write_text("old_stale_hash_12345  uv.lock\n", encoding="utf-8")

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["DMM_METADATA_DIR"] = str(mock_meta)
    env["VENV_DIR"] = str(tmp_path / "venv")

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0
    assert "WARNING: Workspace dependency metadata (uv.lock) differs" in result.stderr
    assert "./docker/run.sh build" in result.stderr


def test_entrypoint_matching_metadata_no_warning(tmp_path: Path) -> None:
    """Matching workspace uv.lock hash emits no rebuild warning."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    content = "locked_dependency_metadata = true\n"
    lock_file = mock_ws / "uv.lock"
    lock_file.write_text(content, encoding="utf-8")
    actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

    mock_meta = tmp_path / "metadata"
    mock_meta.mkdir()
    (mock_meta / "uv.lock.sha256").write_text(f"{actual_hash}  uv.lock\n", encoding="utf-8")

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["DMM_METADATA_DIR"] = str(mock_meta)
    env["VENV_DIR"] = str(tmp_path / "venv")

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0
    assert "WARNING: Workspace dependency metadata" not in result.stderr


def test_entrypoint_stale_pyproject_metadata_diagnostic(tmp_path: Path) -> None:
    """Modified workspace pyproject.toml produces an actionable rebuild diagnostic."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    pyproject_text = "[project]\nname = 'dunamodmanager'\nversion = '0.2.0'\n"
    (mock_ws / "pyproject.toml").write_text(pyproject_text, encoding="utf-8")

    mock_meta = tmp_path / "metadata"
    mock_meta.mkdir()
    (mock_meta / "pyproject.toml.sha256").write_text(
        "old_stale_hash_67890  pyproject.toml\n", encoding="utf-8"
    )

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_python = venv_bin / "python"
    fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_python.chmod(0o755)
    mock_uv = venv_bin / "uv"
    mock_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mock_uv.chmod(0o755)

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["DMM_METADATA_DIR"] = str(mock_meta)
    env["VENV_DIR"] = str(tmp_path / "venv")

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0
    assert "WARNING: Workspace project metadata (pyproject.toml) differs" in result.stderr
    assert "./docker/run.sh build" in result.stderr


def test_entrypoint_matching_pyproject_metadata_no_warning(tmp_path: Path) -> None:
    """Matching workspace pyproject.toml hash emits no rebuild warning."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    content = "[project]\nname = 'dunamodmanager'\nversion = '0.1.0'\n"
    pyproject_file = mock_ws / "pyproject.toml"
    pyproject_file.write_text(content, encoding="utf-8")
    actual_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

    mock_meta = tmp_path / "metadata"
    mock_meta.mkdir()
    (mock_meta / "pyproject.toml.sha256").write_text(
        f"{actual_hash}  pyproject.toml\n", encoding="utf-8"
    )

    # Also provide a matching dummy venv so refresh doesn't fail
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_python = venv_bin / "python"
    fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_python.chmod(0o755)

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["DMM_METADATA_DIR"] = str(mock_meta)
    env["VENV_DIR"] = str(tmp_path / "venv")

    # Mock uv so the editable install succeeds
    mock_uv = venv_bin / "uv"
    mock_uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    mock_uv.chmod(0o755)

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0
    assert "WARNING: Workspace project metadata" not in result.stderr


def test_entrypoint_mounted_workspace_missing_python_fails_closed(tmp_path: Path) -> None:
    """Mounted workspace without functional container venv python fails closed."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    (mock_ws / "pyproject.toml").write_text(
        "[project]\nname = 'dunamodmanager'\n", encoding="utf-8"
    )

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["VENV_DIR"] = str(tmp_path / "nonexistent_venv")

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode != 0
    assert "Refusing to silently execute baked application copy" in result.stderr


def test_entrypoint_editable_refresh_failure_fails_closed(tmp_path: Path) -> None:
    """Failed editable refresh for mounted workspace fails closed without fallback."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    (mock_ws / "pyproject.toml").write_text(
        "[project]\nname = 'dunamodmanager'\n", encoding="utf-8"
    )

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_python = venv_bin / "python"
    fake_python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_python.chmod(0o755)

    # Mock uv to fail
    mock_uv = venv_bin / "uv"
    mock_uv.write_text("#!/bin/sh\necho 'build error simulated' >&2\nexit 1\n", encoding="utf-8")
    mock_uv.chmod(0o755)

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["PATH"] = f"{venv_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["VENV_DIR"] = str(tmp_path / "venv")

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode != 0
    assert "Refusing to silently execute baked application copy" in result.stderr


def test_entrypoint_preserves_sentinel_workspace_venv(tmp_path: Path) -> None:
    """Entrypoint operations do not target or modify any existing workspace .venv."""
    mock_ws = tmp_path / "workspace"
    mock_ws.mkdir()
    sentinel_venv = mock_ws / ".venv"
    sentinel_venv.mkdir()
    sentinel_file = sentinel_venv / "sentinel.txt"
    sentinel_file.write_text("workspace_sentinel_data_protected", encoding="utf-8")
    initial_hash = hashlib.sha256(sentinel_file.read_bytes()).hexdigest()

    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["WORKSPACE_DIR"] = str(mock_ws)
    env["VENV_DIR"] = str(tmp_path / "venv")
    (tmp_path / "venv").mkdir()

    result = subprocess.run(
        ["bash", str(entrypoint), "true"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0
    assert sentinel_file.exists()
    final_hash = hashlib.sha256(sentinel_file.read_bytes()).hexdigest()
    assert initial_hash == final_hash, "Workspace .venv sentinel was modified by entrypoint"
    # Verify no additional files were created in workspace .venv
    assert list(sentinel_venv.iterdir()) == [sentinel_file]


def test_apt_install_failure_is_not_masked(tmp_path: Path) -> None:
    """Execute the Dockerfile's apt RUN with a failing apt-get double."""
    import re

    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    commands = re.findall(r"(?m)^RUN (.*(?:\\\n.*)*)", dockerfile)
    apt_runs = [
        command.replace("\\\n", " ") for command in commands if "apt-get install" in command
    ]
    assert len(apt_runs) == 1
    apt = tmp_path / "apt-get"
    apt.write_text('#!/bin/sh\n[ "$1" = update ] && exit 0\nexit 42\n')
    apt.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", apt_runs[0]],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 42, result.stderr


def test_bounded_real_application_start_smoke() -> None:
    """Bounded real GUI application launch reaches activation and terminates cleanly."""
    script = """
import sys
from pathlib import Path

repo_root = Path(__file__).resolve().parent.parent.parent if "__file__" in locals() else Path.cwd()
if str(repo_root) not in sys.path:
    sys.path.insert(0, str(repo_root))

from scripts.test_display import headless_display
with headless_display():
    from gi.repository import GLib
    from dunamodmanager.core.utils.process_identity import set_gui_process_identity
    from dunamodmanager.gui.app import DunaModManagerApp

    set_gui_process_identity()
    app = DunaModManagerApp()
    activation_error = []

    def on_activate(application: DunaModManagerApp) -> None:
        try:
            assert application.win is not None, (
                "Application activated without an initialized main window"
            )
            assert application.win.is_visible(), "Application main window is not visible"
            assert (
                hasattr(application.win, "main_paned") and application.win.main_paned is not None
            ), "Main window hierarchy incomplete"
            assert (
                getattr(application, "exit_code", 0) == 0
            ), f"Application recorded error exit code: {application.exit_code}"
        except Exception as exc:
            activation_error.append(exc)
        finally:
            def quit_when_settled():
                if not application.startup_ready and not application.exit_code:
                    return GLib.SOURCE_CONTINUE
                application.quit()
                return GLib.SOURCE_REMOVE
            GLib.timeout_add(25, quit_when_settled)

    app.connect_after("activate", on_activate)
    exit_code = app.run([])
    if activation_error:
        raise activation_error[0]
    assert exit_code == 0, f"Application run exited with {exit_code}"
    assert app.exit_code == 0, f"Application recorded failure: {app.exit_code}"
    sys.exit(exit_code)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT) + (f":{env['PYTHONPATH']}" if "PYTHONPATH" in env else "")
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"App start failed (exit {result.returncode}):\n{result.stderr}\n{result.stdout}"
    )


def test_dockerignore_excludes_build_context_bloat() -> None:
    """Root .dockerignore exists and excludes heavy development artifacts."""
    dockerignore = REPO_ROOT / ".dockerignore"
    assert dockerignore.is_file(), ".dockerignore must exist at repository root"

    lines = {
        line.strip()
        for line in dockerignore.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    }

    mandatory_patterns = {".git", ".agents", ".venv", ".pytest_cache", ".ruff_cache"}
    missing = mandatory_patterns - lines
    assert not missing, f"Missing mandatory exclusion patterns from .dockerignore: {missing}"


def test_dockerfile_pins_downloads_and_verifies_checksums() -> None:
    """Dockerfile pins download versions and validates cryptographic SHA256 checksums."""
    dockerfile_content = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")

    assert "fontconfig" in dockerfile_content

    assert 'ENV UV_VERSION="0.13.15"' in dockerfile_content
    import re

    for arch in ("amd64", "arm64"):
        assert re.search(rf"{arch}\)\s+uv_arch=\S+;\s+uv_sha256=[0-9a-f]{{64}}", dockerfile_content)
    assert 'echo "${uv_sha256}  /tmp/uv.tar.gz" | sha256sum -c -' in dockerfile_content

    # Entrypoint installed outside workspace bind mount
    assert "COPY docker/entrypoint.sh /usr/local/bin/dmm-entrypoint.sh" in dockerfile_content
    assert 'ENTRYPOINT ["/usr/local/bin/dmm-entrypoint.sh"]' in dockerfile_content

    # Metadata SHA256 hashes recorded
    assert "sha256sum /tmp/build/uv.lock > /etc/dmm-docker/uv.lock.sha256" in dockerfile_content
    assert (
        "sha256sum /tmp/build/pyproject.toml > /etc/dmm-docker/pyproject.toml.sha256"
        in dockerfile_content
    )
    # Bundled wheels for offline editable installation
    assert re.search(
        r"pip wheel --no-cache-dir --wheel-dir /etc/dmm-docker/wheels "
        r"hatchling==[0-9.]+ editables==[0-9.]+",
        dockerfile_content,
    )
    assert (
        "uv pip install --python /opt/venv/bin/python --no-index "
        "--find-links /etc/dmm-docker/wheels hatchling editables" in dockerfile_content
    )


def test_documentation_and_recipes_reconciliation() -> None:
    """Public wiki and Just recipes reconcile actual implementation behavior."""
    wiki_path = REPO_ROOT / "docs" / "wiki" / "Docker-Dev-Environment.md"
    wiki_content = wiki_path.read_text(encoding="utf-8")

    # Install.sh does not purge docker/
    assert "install.sh: Remote git-based installations automatically purge" not in wiki_content
    assert "GitHub release workflows" in wiki_content

    # Broadway default is 127.0.0.1
    assert "127.0.0.1:8085" in wiki_content
    assert "BROADWAY_HOST_IP=0.0.0.0" in wiki_content

    # Extraction modes and watchdog semantics
    assert "--extract-mode {mock,real}" in wiki_content
    assert "scheduling_delays_33ms" in wiki_content
    assert '"rendered_frames": null' in wiki_content

    # Justfile recipes
    justfile_content = (REPO_ROOT / "Justfile").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8085" in justfile_content
    assert "Run container smoke tests headlessly via Xvfb" not in justfile_content
    assert "dev-integration" in justfile_content


def test_container_update_checks_are_offline_unless_simulated(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from dunamodmanager.core.services.dmm_update_service import DmmUpdateService

    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.delenv("DMM_DEV_FAKE_UPDATE", raising=False)
    monkeypatch.delenv("DMM_FAKE_UPDATE", raising=False)
    network = Mock(side_effect=AssertionError("External HTTP must not run"))
    monkeypatch.setattr("urllib.request.urlopen", network)
    service = DmmUpdateService(cache_file=tmp_path / "update.json")
    assert service.check_for_updates(force=True) is None
    release = service.check_for_updates(force=True, simulate=True)
    assert release is not None and release.is_simulated
    monkeypatch.setenv("DMM_DEV_FAKE_UPDATE", "1")
    release = service.check_for_updates(force=True)
    assert release is not None and release.is_simulated
    network.assert_not_called()


def test_gui_launcher_does_not_own_scenario_runtime(monkeypatch):
    from unittest.mock import Mock

    from dunamodmanager.cli.desktop import _launch_gui
    from dunamodmanager.core.dev import dev_harness

    start = Mock(side_effect=AssertionError("Only the primary startup may start runtime"))
    stop = Mock(side_effect=AssertionError("Forwarding must not stop a primary runtime"))
    monkeypatch.setattr(dev_harness, "setup_scenario_runtime_async", start)
    monkeypatch.setattr(dev_harness, "stop_scenario_runtime", stop)
    gui = Mock(return_value=3)
    monkeypatch.setattr("dunamodmanager.gui.app.main", gui)
    assert _launch_gui("nxm://test_game/mods/1/files/2") == 3
    start.assert_not_called()
    stop.assert_not_called()


@pytest.mark.parametrize("entrypoint", ["agent", "main", "smoke"])
def test_scenario_agent_waits_for_init_and_returns_late_failure(tmp_path, entrypoint):
    """Force the scenario worker to fail after a real window is activated."""
    ipc = tmp_path / "ipc"
    script = r"""
import json
import sys
import threading
from pathlib import Path
from unittest.mock import patch
from gi.repository import GLib
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.dev.catalog import set_scenario_state
from dunamodmanager.core.events import event_bus
from dunamodmanager.gui.app import DunaModManagerApp as RealApp
from docker.scenarios.scenario_gui_agent import main as scenario_main
from dunamodmanager.gui.app import main as gui_main
ipc = Path(sys.argv[1])
catalog = ipc.parent / "catalog.json"
catalog.write_text("{}")
set_scenario_state(catalog, phase="installed")
release = threading.Event()
entered = threading.Event()
activated = []
def fail_after_activation(*args):
    entered.set()
    assert release.wait(10), "Window never activated"
    raise ValueError("delayed scenario failure")
def app_factory(**kwargs):
    app = RealApp(**kwargs)
    def activated_window(application):
        assert entered.wait(1)
        assert application.win is not None and application.win.is_visible()
        assert not application.startup_ready
        if entrypoint == "agent":
            assert json.loads((ipc / "status.json").read_text())["state"] == "booting"
        activated.append(True)
        release.set()
    app.connect_after("activate", activated_window)
    return app
sys.argv = ["scenario_gui_agent", "--ipc-dir", str(ipc)]
with patch.object(dev_harness, "_apply_scenario_catalog", fail_after_activation), \
     patch("dunamodmanager.gui.app.DunaModManagerApp", app_factory):
    if entrypoint == "agent":
        status = scenario_main()
    elif entrypoint == "main":
        status = gui_main()
    else:
        try:
            exec(smoke_source)
        except AssertionError as exc:
            assert "Application run exited with 1" in str(exc), str(exc)
            status = 1
        else:
            status = 0
assert activated == [True]
assert status == 1
if entrypoint == "agent":
    assert json.loads((ipc / "status.json").read_text()) == {"state": "terminated", "exit_code": 1}
assert not any(event_bus._subscribers.values()), event_bus._subscribers
assert not dev_harness.is_scenario_initializing
assert not any(t.name in {"DMM-DeferredCleanup", "DMM-ScenarioMonitor"}
               for t in threading.enumerate())
"""
    smoke_source = (
        (REPO_ROOT / "docker/tests/smoke_test.sh")
        .read_text()
        .split('check "Bounded real GUI application startup" python3 -c "\n', 1)[1]
        .split('\n"', 1)[0]
    )
    script = f"entrypoint = {entrypoint!r}\nsmoke_source = {smoke_source!r}\n" + script
    env = os.environ.copy()
    env["DMM_DEV_CONTAINER"] = "1"
    env["DMM_DEV_PLAINTEXT_KEYRING"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from scripts.test_display import headless_display\n"
            "with headless_display():\n" + textwrap.indent(script, "    "),
            str(ipc),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_scenario_agent_teardown_preserves_shutdown_failure(tmp_path):
    ipc = tmp_path / "ipc"
    script = r"""
import json
import sys
from pathlib import Path
from unittest.mock import patch
from gi.repository import GLib
from dunamodmanager.gui.app import DunaModManagerApp
from docker.scenarios.scenario_gui_agent import main
ipc = Path(sys.argv[1])
def app_factory():
    app = DunaModManagerApp()
    app.connect_after("shutdown", lambda app: setattr(app, "exit_code", 1))
    def request_teardown():
        status = ipc / "status.json"
        if not status.exists() or json.loads(status.read_text())["state"] != "ready":
            return GLib.SOURCE_CONTINUE
        (ipc / "command.json").write_text(json.dumps({"id": "teardown", "cmd": "teardown"}))
        return GLib.SOURCE_REMOVE
    GLib.timeout_add(25, request_teardown)
    return app
sys.argv = ["scenario_gui_agent", "--ipc-dir", str(ipc)]
with patch("dunamodmanager.gui.app.DunaModManagerApp", app_factory):
    assert main() == 1
assert json.loads((ipc / "result.json").read_text())["details"]["quitting"]
assert json.loads((ipc / "status.json").read_text())["exit_code"] == 1
"""
    env = os.environ.copy()
    env["DMM_DEV_CONTAINER"] = "1"
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from scripts.test_display import headless_display\n"
            "with headless_display():\n" + textwrap.indent(script, "    "),
            str(ipc),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr


def test_remote_registration_does_not_start_or_stop_scenario_runtime(tmp_path):
    bus_config = tmp_path / "bus.conf"
    bus_config.write_text(
        "<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen>"
        '<auth>EXTERNAL</auth><policy context="default"><allow send_destination="*"/>'
        '<allow receive_sender="*"/><allow own="*"/></policy></busconfig>'
    )
    script = r'''
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch
from dunamodmanager.cli.desktop import _launch_gui
from dunamodmanager.core.dev import dev_harness
marker = Path(sys.argv[1])
primary_source = """
import sys
from pathlib import Path
from gi.repository import Gio, GLib
from dunamodmanager.core.constants.app import APP_ID
app = Gio.Application(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
def startup(app):
    app.hold()
    Path(sys.argv[1]).write_text('registered')
app.connect('startup', startup)
app.connect('command-line', lambda *_: 0)
app.run(['primary'])
"""
primary = subprocess.Popen([sys.executable, "-c", primary_source, str(marker)])
try:
    deadline = time.monotonic() + 5
    poll = threading.Event()
    while not marker.exists():
        assert primary.poll() is None
        assert time.monotonic() < deadline
        poll.wait(0.01)
    with patch.object(dev_harness, "setup_scenario_runtime_async") as start, \
         patch.object(dev_harness, "stop_scenario_runtime") as stop:
        assert _launch_gui() == 0
        start.assert_not_called()
        stop.assert_not_called()
finally:
    primary.terminate()
    primary.wait(timeout=5)
'''
    env = os.environ.copy()
    env["DMM_DEV_CONTAINER"] = "1"
    result = subprocess.run(
        [
            "dbus-run-session",
            f"--config-file={bus_config}",
            "--",
            sys.executable,
            "-c",
            script,
            str(tmp_path / "registered"),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_dockerfile_installs_procps_and_configures_safe_directory() -> None:
    """Dockerfile installs procps utilities and sets git safe.directory for workspace."""
    dockerfile_content = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    assert "procps" in dockerfile_content, "Dockerfile must install procps for pgrep/pkill"
    assert (
        "git config --global --add safe.directory /workspace/dunamodmanager" in dockerfile_content
    ), "Dockerfile must register safe.directory"


def test_entrypoint_configures_git_safe_directory() -> None:
    """Entrypoint registers repository as safe directory for all container UID mappings."""
    entrypoint_content = (REPO_ROOT / "docker" / "entrypoint.sh").read_text(encoding="utf-8")
    assert (
        "git config --global --add safe.directory /workspace/dunamodmanager" in entrypoint_content
    )


def test_entrypoint_unconditionally_exports_xdg_runtime_dir(tmp_path: Path) -> None:
    """Entrypoint unconditionally creates and exports XDG_RUNTIME_DIR."""
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env.pop("WAYLAND_DISPLAY", None)
    env.pop("XDG_RUNTIME_DIR", None)
    env["WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VENV_DIR"] = str(tmp_path / "venv")
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "venv").mkdir(exist_ok=True)

    result = subprocess.run(
        ["bash", str(entrypoint), "bash", "-c", 'echo "$XDG_RUNTIME_DIR"'],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"entrypoint failed: {result.stderr}"
    lines = [line.strip() for line in result.stdout.strip().splitlines() if line.strip()]
    assert lines[-1].startswith("/tmp/runtime-") or "/runtime-" in lines[-1]


def test_entrypoint_wraps_python_in_dbus_run_session(tmp_path: Path) -> None:
    """Entrypoint wraps python benchmark executions with dbus-run-session when available."""
    entrypoint = REPO_ROOT / "docker" / "entrypoint.sh"
    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env.pop("DBUS_SESSION_BUS_ADDRESS", None)
    env["WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VENV_DIR"] = str(tmp_path / "venv")
    (tmp_path / "ws").mkdir(exist_ok=True)
    (tmp_path / "venv").mkdir(exist_ok=True)

    probe_code = (
        "import os; print('HAS_DBUS=' + str(bool(os.environ.get('DBUS_SESSION_BUS_ADDRESS'))))"
    )
    result = subprocess.run(
        ["bash", str(entrypoint), sys.executable, "-c", probe_code],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, f"entrypoint failed: {result.stderr}"
    assert "HAS_DBUS=True" in result.stdout
