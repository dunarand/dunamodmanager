"""Tests for Docker host boundary narrowing and native display selection."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

COMPOSE_FILE = REPO_ROOT / "docker" / "docker-compose.yml"
DOCKERFILE = REPO_ROOT / "docker" / "Dockerfile"
RUN_SCRIPT = REPO_ROOT / "docker" / "run.sh"
ENTRYPOINT = REPO_ROOT / "docker" / "entrypoint.sh"


_COMPOSE_AVAILABLE: bool | None = None


def _ensure_compose_available() -> None:
    """Skip only when the docker CLI or compose plugin is unavailable (cached per module)."""
    global _COMPOSE_AVAILABLE
    if _COMPOSE_AVAILABLE is None:
        if shutil.which("docker") is None:
            _COMPOSE_AVAILABLE = False
        else:
            probe = subprocess.run(
                ["docker", "compose", "version"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            _COMPOSE_AVAILABLE = probe.returncode == 0
    if not _COMPOSE_AVAILABLE:
        pytest.skip("docker compose CLI or plugin is unavailable on host")


def _run_compose_config(*extra_args: str) -> subprocess.CompletedProcess[str]:
    """Run ``docker compose config``, skipping only when the CLI or plugin is unavailable."""
    _ensure_compose_available()
    res = subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "config", *extra_args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    return res


def _load_compose() -> dict:
    """Parse docker-compose.yml into a dictionary."""
    content = COMPOSE_FILE.read_text(encoding="utf-8")
    return yaml.safe_load(content)


# --- Port Publication & Broadway Host Boundary ---


def test_broadway_port_publishes_on_loopback_by_default() -> None:
    """Broadway service binds to 127.0.0.1 by default, preventing broad network exposure."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    # Verify the default host IP in compose port mapping is 127.0.0.1
    assert "${BROADWAY_HOST_IP:-127.0.0.1}" in compose_text, (
        "Broadway port mapping must bind to loopback (127.0.0.1) by default"
    )
    # Ensure raw 0.0.0.0 or unrestricted "8085:8085" is not published
    compose_data = _load_compose()
    ports = compose_data["services"]["dmm-broadway"]["ports"]
    assert len(ports) == 1
    assert "8085:8085" not in ports, "Unrestricted port publication '8085:8085' found in compose"


def test_broadway_port_allows_explicit_remote_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remote broadway access is possible via explicit BROADWAY_HOST_IP opt-in."""
    # Verify the fallback expansion pattern exists in compose
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert re.search(r"\$\{BROADWAY_HOST_IP:-127\.0\.0\.1\}", compose_text) is not None

    # Verify actual resolution with custom IP via docker compose
    monkeypatch.setenv("BROADWAY_HOST_IP", "0.0.0.0")
    res = _run_compose_config()
    assert "host_ip: 0.0.0.0" in res.stdout


# --- Restricted Source Mounts & Writable Cache Reconciliation ---


def test_source_bind_mount_is_read_only_by_default() -> None:
    """Workspace source repository is mounted read-only by default."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "..:/workspace/dunamodmanager:${DMM_MOUNT_MODE:-ro}" in compose_text, (
        "Source mount must default to :ro to prevent container writes to checkout"
    )


def test_writable_qa_and_cache_destinations_reconciled() -> None:
    """Tool caches and QA logs are redirected to writable paths outside workspace."""
    compose_data = _load_compose()
    for service_name in ("dmm-broadway", "dmm-native"):
        env = compose_data["services"][service_name]["environment"]
        env_str = " ".join(env)
        assert "PYTHONPYCACHEPREFIX=/home/dev/.cache/pycache" in env_str, (
            f"{service_name} must redirect bytecode cache"
        )
        assert "RUFF_CACHE_DIR=/home/dev/.cache/ruff" in env_str, (
            f"{service_name} must redirect ruff cache"
        )
        assert "DMM_QA_LOG_DIR=/home/dev/.cache/dmm_qa" in env_str, (
            f"{service_name} must redirect QA log directory"
        )
        assert "PYTEST_ADDOPTS=-o cache_dir=/home/dev/.cache/pytest" in env_str, (
            f"{service_name} must redirect pytest cache"
        )


def test_entrypoint_reconciles_cache_defaults_when_unset(tmp_path: Path) -> None:
    """Entrypoint establishes writable cache destinations if not provided in env."""
    test_bin = tmp_path / "bin"
    test_bin.mkdir()
    dmm_mock = test_bin / "dmm"
    dmm_mock.write_text(
        "#!/usr/bin/env bash\n"
        'echo "PYTHONPYCACHEPREFIX=$PYTHONPYCACHEPREFIX"\n'
        'echo "RUFF_CACHE_DIR=$RUFF_CACHE_DIR"\n'
        'echo "DMM_QA_LOG_DIR=$DMM_QA_LOG_DIR"\n'
        'echo "PYTEST_ADDOPTS=$PYTEST_ADDOPTS"\n'
        "exit 0\n",
        encoding="utf-8",
    )
    dmm_mock.chmod(0o755)

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{test_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VENV_DIR"] = str(tmp_path / "venv")
    env.pop("GDK_BACKEND", None)
    (tmp_path / "ws").mkdir()
    (tmp_path / "venv").mkdir()

    # Clear cache vars if present in parent
    env.pop("PYTHONPYCACHEPREFIX", None)
    env.pop("RUFF_CACHE_DIR", None)
    env.pop("DMM_QA_LOG_DIR", None)
    env.pop("PYTEST_ADDOPTS", None)

    res = subprocess.run(
        ["bash", str(ENTRYPOINT), "gui"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    assert "PYTHONPYCACHEPREFIX=" in res.stdout
    assert "RUFF_CACHE_DIR=" in res.stdout
    assert "DMM_QA_LOG_DIR=" in res.stdout
    assert "cache_dir=" in res.stdout


# --- Runtime Privileges (Sudo Removal) ---


def test_dockerfile_does_not_grant_runtime_sudo() -> None:
    """Dockerfile removes unnecessary runtime sudo privileges and NOPASSWD grant."""
    dockerfile_content = DOCKERFILE.read_text(encoding="utf-8")
    assert "NOPASSWD:ALL" not in dockerfile_content, (
        "Passwordless sudo grant must be removed from dev container image"
    )
    assert "sudoers.d" not in dockerfile_content, "Sudoers modifications must be removed"


# --- WebKit Exception Handling Scoped to Need ---


def test_cli_launcher_does_not_unconditionally_disable_webkit_sandbox() -> None:
    """CLI desktop launcher does not disable WebKit sandbox unconditionally in container."""
    env = os.environ.copy()
    env["DMM_DEV_CONTAINER"] = "1"
    env.pop("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", None)
    env.pop("DMM_DISABLE_WEBKIT_SANDBOX", None)

    script = """
import os
import sys
sys.modules["dunamodmanager.gui.app"] = None
from dunamodmanager.cli.desktop import _launch_gui

# Simulate import failure to exit early without full GUI
# We only want to inspect environment mutations before gui_main is invoked
try:
    _launch_gui()
except Exception:
    pass

val = os.environ.get("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS")
print(f"WEBKIT_ENV={val}")
"""
    res = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "WEBKIT_ENV=None" in res.stdout, (
        "WebKit sandbox must remain active by default even with DMM_DEV_CONTAINER=1"
    )


def test_cli_launcher_honors_explicit_webkit_sandbox_opt_in() -> None:
    """Explicit DMM_DISABLE_WEBKIT_SANDBOX=1 triggers the exception when needed."""
    env = os.environ.copy()
    env["DMM_DEV_CONTAINER"] = "1"
    env["DMM_DISABLE_WEBKIT_SANDBOX"] = "1"
    env.pop("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", None)

    script = """
import os
import sys
sys.modules["dunamodmanager.gui.app"] = None
from dunamodmanager.cli.desktop import _launch_gui
try:
    _launch_gui()
except Exception:
    pass
print("WEBKIT_ENV=" + str(os.environ.get("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS")))
"""
    res = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "WEBKIT_ENV=1" in res.stdout


def test_compose_and_dockerfile_do_not_default_webkit_sandbox_disabled() -> None:
    """Compose and Dockerfile do not default WEBKIT_DISABLE_SANDBOX to 1."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    dockerfile_text = DOCKERFILE.read_text(encoding="utf-8")
    assert "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1" not in compose_text
    assert "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS=1" not in dockerfile_text


@pytest.mark.parametrize("value", [None, "0", "1"])
def test_compose_forwards_explicit_webkit_workaround(monkeypatch, value) -> None:
    """Both display modes honor the requested workaround without enabling it by default."""
    import json

    if value is None:
        monkeypatch.delenv("DMM_DISABLE_WEBKIT_SANDBOX", raising=False)
    else:
        monkeypatch.setenv("DMM_DISABLE_WEBKIT_SANDBOX", value)
    result = _run_compose_config("--format", "json")
    services = json.loads(result.stdout)["services"]
    for name in ("dmm-broadway", "dmm-native"):
        assert services[name]["environment"].get("DMM_DISABLE_WEBKIT_SANDBOX") == value


# --- Native Backend Selection & Empty Backend Sanitization ---


def test_compose_does_not_pass_empty_gdk_backend() -> None:
    """Compose service uses bare GDK_BACKEND, preventing empty string interpolation."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "GDK_BACKEND=${GDK_BACKEND:-}" not in compose_text, (
        "GDK_BACKEND must not use '${GDK_BACKEND:-}' which passes empty string"
    )
    compose_data = _load_compose()
    native_env = compose_data["services"]["dmm-native"]["environment"]
    assert "GDK_BACKEND" in native_env, "GDK_BACKEND must be passed through without empty default"


def test_entrypoint_sanitizes_empty_gdk_backend(tmp_path: Path) -> None:
    """Entrypoint unsets empty GDK_BACKEND so GTK default backend negotiation succeeds."""
    test_bin = tmp_path / "bin"
    test_bin.mkdir()
    dmm_mock = test_bin / "dmm"
    dmm_mock.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -z "${GDK_BACKEND+x}" ]; then\n'
        '    echo "GDK_BACKEND_STATUS=UNSET"\n'
        "else\n"
        '    echo "GDK_BACKEND_STATUS=SET:${GDK_BACKEND}"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    dmm_mock.chmod(0o755)

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{test_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VENV_DIR"] = str(tmp_path / "venv")
    env.pop("GDK_BACKEND", None)
    (tmp_path / "ws").mkdir()
    (tmp_path / "venv").mkdir()

    # Pass empty string
    env["GDK_BACKEND"] = ""

    res = subprocess.run(
        ["bash", str(ENTRYPOINT), "gui"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    assert "GDK_BACKEND_STATUS=UNSET" in res.stdout, (
        "Empty GDK_BACKEND must be stripped by entrypoint"
    )


def test_cli_launcher_strips_empty_gdk_backend() -> None:
    """desktop._launch_gui deletes empty GDK_BACKEND before starting GUI."""
    env = os.environ.copy()
    env["GDK_BACKEND"] = ""

    script = """
import os
import sys
sys.modules["dunamodmanager.gui.app"] = None
from dunamodmanager.cli.desktop import _launch_gui
try:
    _launch_gui()
except Exception:
    pass
print("IS_SET=" + str("GDK_BACKEND" in os.environ))
"""
    res = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert "IS_SET=False" in res.stdout


def test_run_script_backend_resolution() -> None:
    """run.sh sets explicit backend for 'wayland' and 'x11', and clears empty for 'native'."""
    run_content = RUN_SCRIPT.read_text(encoding="utf-8")
    assert 'export GDK_BACKEND="${GDK_BACKEND:-wayland}"' in run_content
    assert 'export GDK_BACKEND="${GDK_BACKEND:-x11}"' in run_content
    assert "unset GDK_BACKEND" in run_content


# --- UID/GID Handling & Parameterization ---


def test_compose_parameterizes_user_uid_gid() -> None:
    """Compose services parameterize user as ${DMM_UID:-1000}:${DMM_GID:-1000}."""
    compose_data = _load_compose()
    assert compose_data["services"]["dmm-broadway"]["user"] == "${DMM_UID:-1000}:${DMM_GID:-1000}"
    assert compose_data["services"]["dmm-native"]["user"] == "${DMM_UID:-1000}:${DMM_GID:-1000}"


def test_run_script_exports_current_host_uid_and_gid() -> None:
    """run.sh detects and exports host user UID and GID."""
    run_content = RUN_SCRIPT.read_text(encoding="utf-8")
    assert 'export DMM_UID="${DMM_UID:-$(id -u)}"' in run_content
    assert 'export DMM_GID="${DMM_GID:-$(id -g)}"' in run_content


# --- Display Authorization & Host Runtime Directory Isolation ---


def test_native_mode_does_not_mount_full_host_xdg_runtime_dir() -> None:
    """Compose native mode does NOT mount the full host runtime directory."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    # Must NOT mount full host runtime dir like ${XDG_RUNTIME_DIR}:${XDG_RUNTIME_DIR}
    assert (
        "${XDG_RUNTIME_DIR:-/run/user/1000}:${XDG_RUNTIME_DIR:-/run/user/1000}" not in compose_text
    )
    # Must NOT share host network or IPC
    assert "network_mode: host" not in compose_text
    assert "ipc: host" not in compose_text


def test_native_mode_mounts_exact_display_sockets() -> None:
    """Native mode specifies exact Wayland and X11 sockets, not credential directories."""
    compose_text = COMPOSE_FILE.read_text(encoding="utf-8")
    assert "/tmp/.X11-unix:/tmp/.X11-unix:ro" in compose_text
    assert "${DMM_WAYLAND_SOCKET:-/dev/null}" in compose_text
    assert "${DMM_XAUTHORITY:-/dev/null}" in compose_text


def test_run_script_xhost_has_temporary_cleanup_trap() -> None:
    """run.sh registers a cleanup trap for xhost grant rather than broad permanent grants."""
    run_content = RUN_SCRIPT.read_text(encoding="utf-8")
    # Must not grant broad access to local family or root
    assert "xhost +local:" not in run_content
    assert "xhost -local:" not in run_content
    assert "xhost +local:root" not in run_content
    assert "xhost +local:1000" not in run_content
    # Must use exact per-user Server-Interpreted authorization
    assert "+si:localuser:" in run_content
    assert "-${OWNED_XHOST_GRANT}" in run_content or '-"${OWNED_XHOST_GRANT}"' in run_content
    # Must have a cleanup trap
    assert "cleanup_xhost" in run_content
    assert "trap cleanup_xhost EXIT INT TERM" in run_content


# --- Development Flags & Opt-Outs Forwarding Through Compose ---


def test_compose_forwards_development_opt_outs() -> None:
    """Both Compose services forward development opt-outs and flags into container."""
    compose_data = _load_compose()
    for service_name in ("dmm-broadway", "dmm-native"):
        env = compose_data["services"][service_name]["environment"]
        env_str = " ".join(env)
        assert "DMM_DEV_PLAINTEXT_KEYRING=${DMM_DEV_PLAINTEXT_KEYRING:-1}" in env_str, (
            f"{service_name} must default plaintext keyring to 1 while allowing host override"
        )
        assert "DMM_DEV_FAKE_API" in env, f"{service_name} must forward DMM_DEV_FAKE_API"


def test_compose_resolved_environments_with_host_opt_outs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolved Compose configuration honors host dev opt-outs (keyring=0 and fake_api=0)."""
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "0")
    monkeypatch.setenv("DMM_DEV_FAKE_API", "0")
    res = _run_compose_config()
    config = yaml.safe_load(res.stdout)
    for service_name in ("dmm-broadway", "dmm-native"):
        service_env = config["services"][service_name]["environment"]
        assert str(service_env.get("DMM_DEV_PLAINTEXT_KEYRING")) == "0", (
            f"{service_name} must resolve DMM_DEV_PLAINTEXT_KEYRING to '0'"
        )
        assert str(service_env.get("DMM_DEV_FAKE_API")) == "0", (
            f"{service_name} must resolve DMM_DEV_FAKE_API to '0'"
        )


def test_compose_resolved_environments_default_opt_outs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolved Compose configuration defaults dev keyring to 1 and omits fake_api when unset."""
    monkeypatch.delenv("DMM_DEV_PLAINTEXT_KEYRING", raising=False)
    monkeypatch.delenv("DMM_DEV_FAKE_API", raising=False)
    res = _run_compose_config()
    config = yaml.safe_load(res.stdout)
    for service_name in ("dmm-broadway", "dmm-native"):
        service_env = config["services"][service_name]["environment"]
        assert str(service_env.get("DMM_DEV_PLAINTEXT_KEYRING")) == "1", (
            f"{service_name} must default DMM_DEV_PLAINTEXT_KEYRING to '1'"
        )
        assert service_env.get("DMM_DEV_FAKE_API") is None, (
            f"{service_name} must not set DMM_DEV_FAKE_API when unset on host"
        )


def test_compose_xauthority_resolution_explicit_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compose resolves XAUTHORITY to explicit path or fallback DMM_XAUTHORITY."""
    # Case 1: DMM_XAUTHORITY set, XAUTHORITY unset
    monkeypatch.setenv("DMM_XAUTHORITY", "/tmp/fallback.xauth")
    monkeypatch.delenv("XAUTHORITY", raising=False)
    res = _run_compose_config()
    config = yaml.safe_load(res.stdout)
    native_env = config["services"]["dmm-native"]["environment"]
    assert native_env.get("XAUTHORITY") == "/tmp/fallback.xauth"

    # Case 2: Explicit XAUTHORITY set
    monkeypatch.setenv("XAUTHORITY", "/tmp/explicit.xauth")
    res = _run_compose_config()
    config = yaml.safe_load(res.stdout)
    native_env = config["services"]["dmm-native"]["environment"]
    assert native_env.get("XAUTHORITY") == "/tmp/explicit.xauth"


def test_entrypoint_sanitizes_empty_xauthority(tmp_path: Path) -> None:
    """Entrypoint unsets empty XAUTHORITY so X11 default authentication fallback functions."""
    test_bin = tmp_path / "bin"
    test_bin.mkdir()
    dmm_mock = test_bin / "dmm"
    dmm_mock.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -z "${XAUTHORITY+x}" ]; then\n'
        '    echo "XAUTHORITY_STATUS=UNSET"\n'
        "else\n"
        '    echo "XAUTHORITY_STATUS=SET:${XAUTHORITY}"\n'
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
    )
    dmm_mock.chmod(0o755)

    env = os.environ.copy()
    env["TMPDIR"] = str(tmp_path)
    env["PATH"] = f"{test_bin}:{env.get('PATH', '')}"
    env["WORKSPACE_DIR"] = str(tmp_path / "ws")
    env["VENV_DIR"] = str(tmp_path / "venv")
    env.pop("GDK_BACKEND", None)
    (tmp_path / "ws").mkdir()
    (tmp_path / "venv").mkdir()

    # Pass empty XAUTHORITY
    env["XAUTHORITY"] = ""
    res = subprocess.run(
        ["bash", str(ENTRYPOINT), "gui"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    assert "XAUTHORITY_STATUS=UNSET" in res.stdout, (
        "Empty XAUTHORITY must be stripped by entrypoint"
    )

    # Pass populated XAUTHORITY
    env["XAUTHORITY"] = "/tmp/valid.xauth"
    res = subprocess.run(
        ["bash", str(ENTRYPOINT), "gui"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    assert "XAUTHORITY_STATUS=SET:/tmp/valid.xauth" in res.stdout


# --- Runner Contract & Native X11 Authorization Isolation ---


def test_run_script_x11_cookie_explicit_and_fallback(tmp_path: Path) -> None:
    """run.sh forwards explicit and fallback Xauthority cookies without xhost."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    docker_log = tmp_path / "docker.log"
    docker_stub = bin_dir / "docker"
    docker_stub.write_text(
        f"#!/usr/bin/env bash\n"
        f'echo "DOCKER_DMM_XAUTH=$DMM_XAUTHORITY" >> "{docker_log}"\n'
        f'echo "DOCKER_XAUTH=$XAUTHORITY" >> "{docker_log}"\n'
        f"exit 0\n",
        encoding="utf-8",
    )
    docker_stub.chmod(0o755)

    xhost_log = tmp_path / "xhost.log"
    xhost_stub = bin_dir / "xhost"
    xhost_stub.write_text(
        f"#!/usr/bin/env bash\necho \"$@\" >> '{xhost_log}'\nexit 0\n",
        encoding="utf-8",
    )
    xhost_stub.chmod(0o755)

    base_env = os.environ.copy()
    base_env["PATH"] = f"{bin_dir}:{base_env.get('PATH', '')}"
    base_env["DISPLAY"] = ":0"

    # 1. Explicit XAUTHORITY file exists
    explicit_xauth = tmp_path / "custom.xauth"
    explicit_xauth.touch()
    env1 = base_env.copy()
    env1["XAUTHORITY"] = str(explicit_xauth)

    res1 = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=env1,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res1.returncode == 0
    assert f"DOCKER_DMM_XAUTH={explicit_xauth}" in docker_log.read_text(encoding="utf-8")
    assert f"DOCKER_XAUTH={explicit_xauth}" in docker_log.read_text(encoding="utf-8")
    assert not xhost_log.exists(), "xhost must not be invoked when explicit XAUTHORITY file exists"

    # 2. Fallback ~/.Xauthority exists with XAUTHORITY unset
    docker_log.unlink()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fallback_xauth = fake_home / ".Xauthority"
    fallback_xauth.touch()

    env2 = base_env.copy()
    env2.pop("XAUTHORITY", None)
    env2["HOME"] = str(fake_home)

    res2 = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=env2,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res2.returncode == 0
    assert f"DOCKER_DMM_XAUTH={fallback_xauth}" in docker_log.read_text(encoding="utf-8")
    assert f"DOCKER_XAUTH={fallback_xauth}" in docker_log.read_text(encoding="utf-8")
    assert not xhost_log.exists(), "xhost must not be invoked when fallback ~/.Xauthority exists"


def test_run_script_x11_preserves_preexisting_grants(tmp_path: Path) -> None:
    """run.sh preserves preexisting xhost grants without revoking them on exit."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    docker_stub = bin_dir / "docker"
    docker_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    docker_stub.chmod(0o755)

    xhost_log = tmp_path / "xhost.log"
    xhost_out_file = tmp_path / "xhost_out.txt"
    xhost_stub = bin_dir / "xhost"
    xhost_stub.write_text(
        f"#!/usr/bin/env bash\n"
        f'echo "$@" >> "{xhost_log}"\n'
        f'if [ -z "$1" ]; then cat "{xhost_out_file}" 2>/dev/null; fi\n'
        f"exit 0\n",
        encoding="utf-8",
    )
    xhost_stub.chmod(0o755)

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()

    base_env = os.environ.copy()
    base_env["PATH"] = f"{bin_dir}:{base_env.get('PATH', '')}"
    base_env["DISPLAY"] = ":0"
    base_env.pop("XAUTHORITY", None)
    base_env["HOME"] = str(empty_home)

    # Subcase A: Preexisting per-user grant
    current_uid = os.getuid()
    xhost_out_file.write_text(
        f"access control enabled\nSI:localuser:#{current_uid}\n",
        encoding="utf-8",
    )
    res = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    calls = [c.strip() for c in xhost_log.read_text(encoding="utf-8").splitlines() if c.strip()]
    assert calls == [], "Preexisting user grant must be preserved: no grant addition or revocation"

    # Subcase B: Preexisting LOCAL: family grant
    xhost_log.unlink()
    xhost_out_file.write_text(
        "access control enabled, only authorized clients can connect\nLOCAL:\n", encoding="utf-8"
    )
    res = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    calls = [c.strip() for c in xhost_log.read_text(encoding="utf-8").splitlines() if c.strip()]
    assert calls == [], (
        "Preexisting LOCAL family grant must be preserved: no grant addition or revocation"
    )

    # Subcase C: Broad access control already disabled
    xhost_log.unlink()
    xhost_out_file.write_text(
        "access control disabled, clients can connect from any host\n", encoding="utf-8"
    )
    res = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0
    calls = [c.strip() for c in xhost_log.read_text(encoding="utf-8").splitlines() if c.strip()]
    assert calls == [], "Disabled access control must not trigger grant addition or revocation"


def test_run_script_x11_cleans_up_runner_owned_grant(tmp_path: Path) -> None:
    """run.sh adds exact per-user grant when missing and revokes ONLY owned grant on exit."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    docker_stub = bin_dir / "docker"
    docker_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    docker_stub.chmod(0o755)

    xhost_log = tmp_path / "xhost.log"
    xhost_stub = bin_dir / "xhost"
    xhost_stub.write_text(
        f"#!/usr/bin/env bash\n"
        f'echo "$@" >> "{xhost_log}"\n'
        f'if [ -z "$1" ]; then echo "access control enabled"; fi\n'
        f"exit 0\n",
        encoding="utf-8",
    )
    xhost_stub.chmod(0o755)

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()

    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["DISPLAY"] = ":0"
    env.pop("XAUTHORITY", None)
    env["HOME"] = str(empty_home)
    env["DMM_UID"] = "2001"

    res = subprocess.run(
        [str(RUN_SCRIPT), "native"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0

    calls = [c.strip() for c in xhost_log.read_text(encoding="utf-8").splitlines() if c.strip()]
    # Expect: inspect xhost (empty args), add +si:localuser:#2001, exit cleanup -si:localuser:#2001
    assert calls == ["+si:localuser:#2001", "-si:localuser:#2001"]

    # Must NEVER grant or revoke broad local: family
    for call in calls:
        assert "+local:" not in call
        assert "-local:" not in call


def test_broadway_tmpfs_mount_configured() -> None:
    """Compose configuration provides high-speed in-memory tmpfs mount for container scratch."""
    compose_data = _load_compose()
    broadway_service = compose_data["services"]["dmm-broadway"]
    assert "tmpfs" in broadway_service, "dmm-broadway must define tmpfs mounts"
    assert "/tmp:exec,mode=1777,size=4G" in broadway_service["tmpfs"]


def test_writable_benchmarks_volume_configured() -> None:
    """Compose configuration mounts a dedicated writable output directory for benchmark results."""
    compose_data = _load_compose()
    expected_mount = "../benchmarks:/workspace/dunamodmanager/benchmarks:rw"
    for service_name in ("dmm-broadway", "dmm-native"):
        volumes = compose_data["services"][service_name]["volumes"]
        assert expected_mount in volumes, (
            f"{service_name} must mount dedicated writable benchmark results volume"
        )


def test_run_script_ensures_host_benchmarks_directory(tmp_path: Path) -> None:
    """Runner script creates host benchmarks directory before launching containers."""
    run_text = RUN_SCRIPT.read_text(encoding="utf-8")
    assert 'mkdir -p "${REPO_ROOT}/benchmarks"' in run_text
