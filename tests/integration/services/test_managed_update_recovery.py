"""Integration tests for managed Git self-update recovery and rollback safety."""

from __future__ import annotations

import base64
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import zipfile
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.cli import run
from dunamodmanager.core.services import dmm_update_service as updater
from dunamodmanager.core.services.dmm_update_service import (
    DmmInstallType,
    DmmReleaseInfo,
    DmmUpdateService,
)

MINI_BACKEND = """\
import tomllib
import zipfile
from pathlib import Path


def _meta(pyproject: Path) -> tuple[str, str, list[str], dict[str, str]]:
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    proj = data["project"]
    return (
        proj["name"],
        proj["version"],
        proj.get("dependencies", []),
        proj.get("scripts", {}),
    )


def _write_dist(
    zf: zipfile.ZipFile,
    name: str,
    version: str,
    deps: list[str],
    scripts: dict[str, str],
) -> None:
    di = f"{name}-{version}.dist-info"
    meta = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    meta.extend(f"Requires-Dist: {dep}" for dep in deps)
    zf.writestr(f"{di}/METADATA", "\\n".join(meta) + "\\n")
    zf.writestr(
        f"{di}/WHEEL",
        "Wheel-Version: 1.0\\nGenerator: mini\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n",
    )
    if scripts:
        lines = ["[console_scripts]"]
        lines.extend(f"{cmd} = {target}" for cmd, target in scripts.items())
        zf.writestr(f"{di}/entry_points.txt", "\\n".join(lines) + "\\n")
    zf.writestr(f"{di}/RECORD", "")


def build_editable(wheel_directory, config_settings=None, metadata_directory=None):
    root = Path.cwd()
    name, version, deps, scripts = _meta(root / "pyproject.toml")
    whl_name = f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / whl_name, "w") as zf:
        zf.writestr(f"{name}.pth", str(root / "src") + "\\n")
        _write_dist(zf, name, version, deps, scripts)
    return whl_name


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    return build_editable(wheel_directory, config_settings, metadata_directory)
"""


def _make_wheel(dest_dir: Path, name: str, version: str, code: str) -> Path:
    whl = dest_dir / f"{name}-{version}-py3-none-any.whl"
    dist_info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr(f"{name}/__init__.py", code)
        zf.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        zf.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{dist_info}/RECORD", "")
    return whl


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    return res.stdout.strip()


def _site_packages(venv_dir: Path) -> Path:
    matches = sorted(venv_dir.glob("lib/python*/site-packages"))
    assert matches, f"No site-packages found under {venv_dir}"
    return matches[0]


@dataclass(frozen=True)
class _ManagedTemplate:
    wheels_dir: Path
    upstream: Path
    app: Path
    uv_cache: Path
    real_uv: Path
    wheel_helper_v1: Path
    wheel_helper_v2: Path
    wheel_extra_v2: Path
    v1_commit: str
    v2_commit: str
    unreleased_tip: str


@dataclass
class ManagedFixture:
    root: Path
    upstream: Path
    app_root: Path
    launcher: Path
    venv_console_script: Path
    data_home: Path
    config_home: Path
    cache_home: Path
    user_db: Path
    user_settings: Path
    tools_dir: Path
    real_uv: Path
    wheel_helper_v1: Path
    wheel_helper_v2: Path
    wheel_extra_v2: Path
    v1_commit: str
    v2_commit: str
    unreleased_tip: str
    env: dict[str, str]

    def launch(self, executable: Path | None = None) -> subprocess.CompletedProcess[str]:
        target = executable or self.launcher
        return subprocess.run(
            [str(target)],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=20,
        )

    def install_mutating_failing_uv(self, *, write_untracked: bool = True) -> None:
        """Install a uv shim that mutates the target venv and app tree before failing."""
        untracked_line = (
            'if [ -n "$target_app" ]; then '
            'printf "partial\\n" > "$target_app/partial_build.tmp"; fi\n'
            if write_untracked
            else ""
        )
        shim = self.tools_dir / "uv"
        shim.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'target_py=""\n'
            'target_app=""\n'
            'prev=""\n'
            'for arg in "$@"; do\n'
            '  if [ "$prev" = "-p" ]; then target_py="$arg"; fi\n'
            '  if [ "$prev" = "-e" ]; then target_app="$arg"; fi\n'
            '  prev="$arg"\n'
            "done\n"
            f'{shlex.quote(str(self.real_uv))} pip install --offline -p "$target_py" '
            f"{shlex.quote(str(self.wheel_helper_v2))}\n"
            f"{untracked_line}"
            'echo "Simulated dependency installation failure after mutating target venv" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

    def restore_working_uv(self) -> None:
        shim = self.tools_dir / "uv"
        shim.write_text(
            f'#!/usr/bin/env bash\nset -euo pipefail\nexec {shlex.quote(str(self.real_uv))} "$@"\n',
            encoding="utf-8",
        )
        shim.chmod(0o755)


@pytest.fixture(scope="module")
def managed_template(tmp_path_factory: pytest.TempPathFactory) -> _ManagedTemplate:
    real_uv_str = shutil.which("uv")
    if not real_uv_str:
        pytest.skip("uv executable is required for isolated local virtual environment tests")
    real_uv = Path(real_uv_str)

    template_root = tmp_path_factory.mktemp("managed_update_template")
    wheels = template_root / "wheels"
    wheels.mkdir()
    whl_helper_v1 = _make_wheel(wheels, "helperdep", "1.0.0", "API_VERSION = 1\n")
    whl_helper_v2 = _make_wheel(wheels, "helperdep", "2.0.0", "API_VERSION = 2\n")
    whl_extra_v2 = _make_wheel(wheels, "newdep", "1.0.0", "FEATURE = 'v2'\n")

    uv_cache = template_root / "uv-cache"
    uv_cache.mkdir()
    env = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")
    }
    env.update(
        {
            "UV_CACHE_DIR": str(uv_cache),
            "UV_OFFLINE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
        }
    )

    upstream = template_root / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-b", "main", env=env)
    _git(upstream, "config", "user.name", "Test Author", env=env)
    _git(upstream, "config", "user.email", "test@example.invalid", env=env)

    (upstream / "mini_backend.py").write_text(MINI_BACKEND, encoding="utf-8")
    (upstream / ".gitignore").write_text(".venv/\n__pycache__/\n", encoding="utf-8")
    (upstream / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "mini_backend"\nbackend-path = ["."]\n\n'
        '[project]\nname = "dunamodmanager"\nversion = "1.0.0"\n'
        f'dependencies = ["helperdep @ {whl_helper_v1.as_uri()}"]\n\n'
        '[project.scripts]\ndmm = "dunamodmanager.cli:main"\n',
        encoding="utf-8",
    )
    pkg = upstream / "src" / "dunamodmanager"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "1.0.0"\n', encoding="utf-8")
    (pkg / "cli.py").write_text(
        "import helperdep\n\n"
        "def main() -> None:\n"
        "    assert helperdep.API_VERSION == 1, f'unexpected helperdep {helperdep.API_VERSION}'\n"
        "    print('RELEASE=1.0.0 HELPER=1')\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    desktop_id = "com.github.dunarand.dunamodmanager"
    share = upstream / "share"
    dbus = share / "dbus-1/services"
    icons = share / "icons/hicolor/scalable/apps"
    dbus.mkdir(parents=True)
    icons.mkdir(parents=True)
    desktop_template = share / f"{desktop_id}.desktop.in"
    service_template = dbus / f"{desktop_id}.service.in"
    desktop_template.write_text(
        "[Desktop Entry]\nExec=/usr/bin/env @VENV_PYTHON@ -m dunamodmanager.cli --old %u\n"
        "Path=@PROJECT_DIR@\n"
    )
    service_template.write_text("[D-BUS Service]\nExec=@VENV_PYTHON@ --old\n")
    (icons / f"{desktop_id}.svg").write_text("<svg/>")
    obsolete = pkg / "obsolete.py"
    obsolete.write_text("OLD = True\n")
    _git(upstream, "add", ".", env=env)
    _git(upstream, "commit", "-m", "Release 1.0.0", env=env)
    _git(upstream, "tag", "v1.0.0", env=env)
    v1_commit = _git(upstream, "rev-parse", "HEAD", env=env)

    # Release v2.0.0 requires helperdep==2.0.0 and newdep==1.0.0
    (upstream / "pyproject.toml").write_text(
        '[build-system]\nrequires = []\nbuild-backend = "mini_backend"\nbackend-path = ["."]\n\n'
        '[project]\nname = "dunamodmanager"\nversion = "2.0.0"\n'
        "dependencies = [\n"
        f'    "helperdep @ {whl_helper_v2.as_uri()}",\n'
        f'    "newdep @ {whl_extra_v2.as_uri()}",\n'
        "]\n\n"
        '[project.scripts]\ndmm = "dunamodmanager.cli:main"\n',
        encoding="utf-8",
    )
    (pkg / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")
    (pkg / "cli.py").write_text(
        "import helperdep\n"
        "import newdep\n\n"
        "def main() -> None:\n"
        "    assert helperdep.API_VERSION == 2, f'unexpected helperdep {helperdep.API_VERSION}'\n"
        "    print(f'RELEASE=2.0.0 HELPER=2 EXTRA={newdep.FEATURE}')\n\n"
        "if __name__ == '__main__':\n"
        "    main()\n",
        encoding="utf-8",
    )
    obsolete.unlink()
    for template in (desktop_template, service_template):
        template.write_text(template.read_text().replace("--old", "--updated"))
    _git(upstream, "add", ".", env=env)
    _git(upstream, "commit", "-m", "Release 2.0.0", env=env)
    _git(upstream, "tag", "-a", "v2.0.0", "-m", "Release 2.0.0", env=env)
    v2_commit = _git(upstream, "rev-parse", "HEAD", env=env)

    # Add an unreleased branch tip commit after v2.0.0
    (upstream / "UNRELEASED.txt").write_text("unreleased tip\n", encoding="utf-8")
    _git(upstream, "add", "UNRELEASED.txt", env=env)
    _git(upstream, "commit", "-m", "Unreleased tip", env=env)
    unreleased_tip = _git(upstream, "rev-parse", "HEAD", env=env)

    # Build clean v1.0.0 app + .venv template and verify baseline launch
    template_app = template_root / "app"
    _git(template_root, "clone", "--branch", "main", str(upstream), str(template_app), env=env)
    _git(template_app, "reset", "--hard", "v1.0.0", env=env)
    (template_app / ".dmm_install_marker").write_text(
        "dunamodmanager-install-v1\n", encoding="utf-8"
    )
    template_venv = template_app / ".venv"
    subprocess.run(
        [
            str(real_uv),
            "venv",
            "--python",
            sys.executable,
            "--no-managed-python",
            str(template_venv),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    template_python = template_venv / "bin" / "python"
    subprocess.run(
        [
            str(real_uv),
            "pip",
            "install",
            "--offline",
            "-p",
            str(template_python),
            "-e",
            str(template_app),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    pre = subprocess.run(
        [str(template_python), "-B", "-m", "dunamodmanager.cli"],
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert pre.returncode == 0, pre.stderr
    assert pre.stdout.strip() == "RELEASE=1.0.0 HELPER=1"

    # Warm uv-cache with v2 wheels in a throwaway copy so template_app stays cleanly on v1.0.0
    warmup_venv = template_root / "warmup_venv"
    shutil.copytree(template_venv, warmup_venv, symlinks=True)
    subprocess.run(
        [
            str(real_uv),
            "pip",
            "install",
            "--offline",
            "-p",
            str(warmup_venv / "bin" / "python"),
            str(whl_helper_v2),
            str(whl_extra_v2),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    shutil.rmtree(warmup_venv)

    return _ManagedTemplate(
        wheels_dir=wheels,
        upstream=upstream,
        app=template_app,
        uv_cache=uv_cache,
        real_uv=real_uv,
        wheel_helper_v1=whl_helper_v1,
        wheel_helper_v2=whl_helper_v2,
        wheel_extra_v2=whl_extra_v2,
        v1_commit=v1_commit,
        v2_commit=v2_commit,
        unreleased_tip=unreleased_tip,
    )


def _rebind_copied_installation(
    template: _ManagedTemplate,
    app_root: Path,
    upstream: Path,
    *,
    start_detached: bool,
) -> None:
    """Point a copied template app and virtualenv at its per-test upstream and app_root paths."""
    git_config = app_root / ".git" / "config"
    config_text = git_config.read_text(encoding="utf-8")
    updated_config = config_text.replace(f"\turl = {template.upstream}\n", f"\turl = {upstream}\n")
    assert updated_config != config_text
    git_config.write_text(updated_config, encoding="utf-8")
    if start_detached:
        (app_root / ".git" / "HEAD").write_text(f"{template.v1_commit}\n", encoding="utf-8")

    venv_dir = app_root / ".venv"
    venv_python = venv_dir / "bin" / "python"
    site_packages = _site_packages(venv_dir)

    pth_bytes = f"{app_root / 'src'}\n".encode()
    (site_packages / "dunamodmanager.pth").write_bytes(pth_bytes)

    dist_info = site_packages / "dunamodmanager-1.0.0.dist-info"
    direct_url_bytes = json.dumps(
        {"url": app_root.as_uri(), "dir_info": {"editable": True}},
        separators=(",", ":"),
    ).encode("utf-8")
    (dist_info / "direct_url.json").write_bytes(direct_url_bytes)

    console_script = venv_dir / "bin" / "dmm"
    _, marker, body = console_script.read_text(encoding="utf-8").partition(
        "# -*- coding: utf-8 -*-"
    )
    assert marker
    py_str = str(venv_python)
    if any(ch.isspace() for ch in py_str) or any(ch in py_str for ch in ("'", '"', "$")):
        shebang = f"#!/bin/sh\n'''exec' {shlex.quote(py_str)} \"$0\" \"$@\"\n' '''\n"
    else:
        shebang = f"#!{py_str}\n"
    console_bytes = (shebang + marker + body).encode("utf-8")
    console_script.write_bytes(console_bytes)
    console_script.chmod(0o755)

    template_app_str = str(template.app)
    app_root_str = str(app_root)
    for activate in (venv_dir / "bin").glob("activate*"):
        text = activate.read_text(encoding="utf-8")
        if template_app_str in text:
            activate.write_text(text.replace(template_app_str, app_root_str), encoding="utf-8")

    record_file = dist_info / "RECORD"
    if record_file.is_file():
        rewrites = {
            "../../../bin/dmm": (console_bytes, True),
            "dunamodmanager-1.0.0.dist-info/direct_url.json": (direct_url_bytes, True),
            "dunamodmanager.pth": (pth_bytes, False),
        }
        updated_lines = []
        for line in record_file.read_text(encoding="utf-8").splitlines():
            path_part = line.split(",", 1)[0]
            if path_part in rewrites:
                payload, include_hash = rewrites[path_part]
                digest = ""
                if include_hash:
                    b64 = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).rstrip(b"=")
                    digest = f"sha256={b64.decode('ascii')}"
                updated_lines.append(f"{path_part},{digest},{len(payload)}")
            else:
                updated_lines.append(line)
        record_file.write_text("\n".join(updated_lines) + "\n", encoding="utf-8")


def _create_managed_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    template: _ManagedTemplate,
    *,
    start_detached: bool = False,
    data_dirname: str = "data",
) -> ManagedFixture:
    home = tmp_path / "home"
    data_home = tmp_path / data_dirname
    config_home = tmp_path / "config"
    cache_home = tmp_path / "cache"
    bin_dir = home / ".local" / "bin"
    tools_dir = tmp_path / "tools"
    for directory in (home, data_home, config_home, cache_home, bin_dir, tools_dir):
        directory.mkdir(parents=True)

    env = {
        k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME")
    }
    env.update(
        {
            "HOME": str(home),
            "XDG_DATA_HOME": str(data_home),
            "XDG_CONFIG_HOME": str(config_home),
            "XDG_CACHE_HOME": str(cache_home),
            "UV_CACHE_DIR": str(template.uv_cache),
            "UV_OFFLINE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "PATH": f"{tools_dir}:{os.environ['PATH']}",
        }
    )
    for key in (
        "HOME",
        "XDG_DATA_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "UV_OFFLINE",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_GLOBAL",
        "PATH",
    ):
        monkeypatch.setenv(key, env[key])

    # Exercise registration without consulting the session bus or system MIME database.
    mime_tool = tools_dir / "xdg-mime"
    mime_tool.write_text(
        '#!/bin/sh\nif [ "$1" = query ]; then echo previous.desktop; exit 0; fi\n'
        'echo "$3=$2" >> "$XDG_CONFIG_HOME/mimeapps.list"\n'
    )
    mime_tool.chmod(0o755)
    for name in (
        "update-desktop-database",
        "gtk-update-icon-cache",
        "busctl",
        "gdbus",
        "dbus-send",
    ):
        cache_tool = tools_dir / name
        cache_tool.write_text('#!/bin/sh\necho "$0 $*" >> "$XDG_CACHE_HOME/desktop-tools"\n')
        cache_tool.chmod(0o755)

    upstream = tmp_path / "upstream"
    shutil.copytree(template.upstream, upstream)

    # Set up managed installation at XDG_DATA_HOME/dunamodmanager/app
    app_parent = data_home / "dunamodmanager"
    app_parent.mkdir(parents=True)
    app_root = app_parent / "app"
    shutil.copytree(template.app, app_root, symlinks=True)
    _rebind_copied_installation(
        template,
        app_root,
        upstream,
        start_detached=start_detached,
    )
    venv_dir = app_root / ".venv"
    venv_python = venv_dir / "bin" / "python"

    launcher = bin_dir / "dmm"
    launcher.write_text(
        f"#!/usr/bin/env bash\n# DMM_MANAGED_LAUNCHER v1\n"
        f'exec {shlex.quote(str(venv_python))} -m dunamodmanager.cli "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    # Seed user data alongside the managed app directory
    user_db = app_parent / "dmm.sqlite"
    with closing(sqlite3.connect(user_db)) as conn, conn:
        conn.execute("CREATE TABLE user_state (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO user_state VALUES ('profile', 'preserved')")
    cfg_dir = config_home / "dunamodmanager"
    cfg_dir.mkdir(parents=True)
    user_settings = cfg_dir / "settings.json"
    user_settings.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")

    fixture = ManagedFixture(
        root=tmp_path,
        upstream=upstream,
        app_root=app_root,
        launcher=launcher,
        venv_console_script=venv_dir / "bin" / "dmm",
        data_home=data_home,
        config_home=config_home,
        cache_home=cache_home,
        user_db=user_db,
        user_settings=user_settings,
        tools_dir=tools_dir,
        real_uv=template.real_uv,
        wheel_helper_v1=template.wheel_helper_v1,
        wheel_helper_v2=template.wheel_helper_v2,
        wheel_extra_v2=template.wheel_extra_v2,
        v1_commit=template.v1_commit,
        v2_commit=template.v2_commit,
        unreleased_tip=template.unreleased_tip,
        env=env,
    )
    fixture.restore_working_uv()
    return fixture


def _assert_user_data_preserved(fixture: ManagedFixture) -> None:
    with closing(sqlite3.connect(fixture.user_db)) as conn:
        row = conn.execute("SELECT value FROM user_state WHERE key = 'profile'").fetchone()
    assert row == ("preserved",)
    assert json.loads(fixture.user_settings.read_text(encoding="utf-8")) == {"theme": "dark"}


@pytest.mark.parametrize("start_detached", [False, True], ids=["branch", "detached_tag"])
def test_managed_git_dependency_failure_rolls_back_and_allows_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_template: _ManagedTemplate,
    start_detached: bool,
) -> None:
    fixture = _create_managed_fixture(
        tmp_path, monkeypatch, managed_template, start_detached=start_detached
    )
    fixture.install_mutating_failing_uv(write_untracked=True)

    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "dmm_update_cache.json",
    )
    assert service.detect_install_type() == DmmInstallType.GIT_REPO

    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)
    failed = service.apply_update(release)
    assert failed.success is False
    assert failed.needs_restart is False
    assert "v2.0.0" in failed.message
    assert "previous installation was restored" in failed.message

    # Previous commit, branch/detached state, working tree, user data, and launcher all intact
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    if start_detached:
        assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == ""
        assert (
            _git(fixture.app_root, "describe", "--exact-match", "--tags", "HEAD", env=fixture.env)
            == "v1.0.0"
        )
    else:
        assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == "main"
    assert not (fixture.app_root / "partial_build.tmp").exists()
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    assert not list(fixture.app_root.parent.glob("app.backup.*"))
    _assert_user_data_preserved(fixture)

    # Fresh processes via both managed launcher and venv console script run v1 with working deps
    for entry in (fixture.launcher, fixture.venv_console_script):
        launched = fixture.launch(entry)
        assert launched.returncode == 0, launched.stderr
        assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"

    # Genuine local edits are still protected before retrying
    tracked = fixture.app_root / "pyproject.toml"
    original_pyproject = tracked.read_text(encoding="utf-8")
    tracked.write_text(original_pyproject + "# local user edit\n", encoding="utf-8")
    dirty_result = service.apply_update(release)
    assert dirty_result.success is False
    assert dirty_result.needs_restart is False
    assert "uncommitted local changes" in dirty_result.message
    assert tracked.read_text(encoding="utf-8").endswith("# local user edit\n")
    tracked.write_text(original_pyproject, encoding="utf-8")

    fixture.launcher.write_text(fixture.launcher.read_text() + "# old launcher revision\n")

    # Once dependencies can install, retrying installs exact selected tag v2.0.0 (not main tip)
    tracked.write_text(original_pyproject + "# stashed work\n", encoding="utf-8")
    _git(fixture.app_root, "stash", "push", "-m", "user work", env=fixture.env)
    note = fixture.app_root / ".venv" / "personal-notes"
    note.write_text("keep")
    fixture.restore_working_uv()
    retried = service.apply_update(release)
    assert retried.success is True, retried.message
    assert retried.needs_restart is True
    assert retried.new_version == "2.0.0"
    assert "# old launcher revision" not in fixture.launcher.read_text()
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v2_commit
    assert fixture.v2_commit != fixture.unreleased_tip
    assert not (fixture.app_root / "UNRELEASED.txt").exists()
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    (backup_container,) = fixture.app_root.parent.glob("app.backup.*")
    backup = backup_container / "app"
    assert str(backup) in retried.message
    assert (backup / ".venv/personal-notes").read_text() == "keep"
    assert "stashed work" in _git(backup, "stash", "show", "-p", env=fixture.env)
    _assert_user_data_preserved(fixture)

    # Embedded paths in console script and editable .pth point to final app_root, not a candidate
    shebang = fixture.venv_console_script.read_text(encoding="utf-8").splitlines()[0]
    assert str(fixture.app_root / ".venv" / "bin" / "python") in shebang
    assert ".clone." not in shebang
    pth_text = (_site_packages(fixture.app_root / ".venv") / "dunamodmanager.pth").read_text(
        encoding="utf-8"
    )
    assert pth_text.strip() == str(fixture.app_root / "src")

    # Fresh processes launch v2.0.0 cleanly with its new dependencies
    for entry in (fixture.launcher, fixture.venv_console_script):
        launched = fixture.launch(entry)
        assert launched.returncode == 0, launched.stderr
        assert launched.stdout.strip() == "RELEASE=2.0.0 HELPER=2 EXTRA=v2"


def test_cli_managed_dependency_failure_reports_no_restart_and_preserves_working_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_template: _ManagedTemplate,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    fixture.install_mutating_failing_uv()
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)

    with (
        patch.object(DmmUpdateService, "_resolve_app_root", return_value=fixture.app_root),
        patch.object(DmmUpdateService, "check_for_updates", return_value=release),
    ):
        exit_code = run(["update", "--json"])

    output = capsys.readouterr()
    payload = json.loads(output.out)
    assert exit_code == 1
    assert payload["success"] is False
    assert payload["error"]["code"] == "update.apply_failed"
    assert payload["data"]["applied"] is False
    assert payload["data"]["needs_restart"] is False
    assert "previous installation was restored" in output.err

    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"


@pytest.mark.parametrize("failure_mode", ["active_incomplete", "missing_target"])
def test_managed_rollback_failure_reports_state_preserves_backup_and_recovers_manually(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_template: _ManagedTemplate,
    failure_mode: str,
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    fixture.install_mutating_failing_uv()
    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "dmm_update_cache.json",
    )
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)

    real_rename = os.rename

    def failing_rename(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        src_p = Path(src)
        dst_p = Path(dst)
        if (
            failure_mode == "active_incomplete"
            and src_p == fixture.app_root
            and dst_p.name == "failed"
        ):
            raise PermissionError(errno.EACCES, "Permission denied", str(src_p))
        if (
            failure_mode == "missing_target"
            and dst_p == fixture.app_root
            and ".backup." in str(src_p)
        ):
            raise PermissionError(errno.EACCES, "Permission denied", str(dst_p))
        real_rename(src, dst)

    with patch(
        "dunamodmanager.core.services.dmm_update_service.os.rename", side_effect=failing_rename
    ):
        result = service.apply_update(release)

    assert result.success is False
    assert result.needs_restart is False
    assert "automatic rollback failed" in result.message
    assert str(fixture.app_root) in result.message

    backups = list(fixture.app_root.parent.glob("app.backup.*"))
    assert len(backups) == 1
    preserved_backup = backups[0] / "app"
    assert preserved_backup.is_dir()
    assert str(preserved_backup) in result.message

    if failure_mode == "active_incomplete":
        assert "still contains the incomplete update" in result.message
        assert f"Replace {fixture.app_root} with {preserved_backup}" in result.message
        assert fixture.app_root.is_dir()
        # Execute the documented manual recovery action and verify the previous release launches
        aside = fixture.app_root.parent / "manual_broken_aside"
        real_rename(fixture.app_root, aside)
        real_rename(preserved_backup, fixture.app_root)
    else:
        assert "is currently missing" in result.message
        assert f"Move {preserved_backup} to {fixture.app_root}" in result.message
        assert not fixture.app_root.exists()
        # Execute the documented manual recovery action and verify the previous release launches
        real_rename(preserved_backup, fixture.app_root)

    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == "main"
    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"
    _assert_user_data_preserved(fixture)


def test_managed_rollback_refuses_unmanaged_replacement_and_preserves_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_template: _ManagedTemplate
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "dmm_update_cache.json",
    )
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)

    def external_mutation_then_fail() -> None:
        displaced = fixture.app_root.parent / "displaced_candidate"
        os.rename(fixture.app_root, displaced)
        fixture.app_root.mkdir()
        (fixture.app_root / "personal.txt").write_text("do not overwrite\n", encoding="utf-8")
        raise subprocess.CalledProcessError(1, ["uv"])

    with patch.object(service, "_refresh_virtualenv", side_effect=external_mutation_then_fail):
        result = service.apply_update(release)

    assert result.success is False
    assert result.needs_restart is False
    assert "changed unexpectedly" in result.message
    assert (fixture.app_root / "personal.txt").read_text(encoding="utf-8") == "do not overwrite\n"

    match = re.search(r"preserved at ([^\s]+app)\.", result.message)
    assert match is not None, result.message
    preserved_backup = Path(match.group(1))
    assert preserved_backup.is_dir()
    assert _git(preserved_backup, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit


def test_cli_sigterm_during_managed_dependency_refresh_rolls_back_installation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_template: _ManagedTemplate,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)

    def mutate_then_sigterm(self: DmmUpdateService) -> None:
        venv_python = self.app_root / ".venv" / "bin" / "python"
        subprocess.run(
            [
                str(fixture.real_uv),
                "pip",
                "install",
                "--offline",
                "-p",
                str(venv_python),
                str(fixture.wheel_helper_v2),
            ],
            check=True,
            capture_output=True,
            text=True,
            env=fixture.env,
            timeout=30,
        )
        signal.raise_signal(signal.SIGTERM)

    with (
        patch.object(DmmUpdateService, "_resolve_app_root", return_value=fixture.app_root),
        patch.object(DmmUpdateService, "check_for_updates", return_value=release),
        patch.object(DmmUpdateService, "_refresh_virtualenv", mutate_then_sigterm),
    ):
        exit_code = run(["update", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 143
    assert payload["error"]["code"] == "terminated"
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == "main"
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    assert not list(fixture.app_root.parent.glob("app.backup.*"))

    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"


def test_managed_update_respects_shared_install_lock_without_mutating_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_template: _ManagedTemplate
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "dmm_update_cache.json",
    )
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)
    lock_file = fixture.data_home / ".dunamodmanager-install.lock"

    with lock_file.open("a", encoding="utf-8") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            result = service.apply_update(release)
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)

    assert result.success is False
    assert result.needs_restart is False
    assert "already running" in result.message
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    assert not list(fixture.app_root.parent.glob("app.backup.*"))


def test_manual_clone_preserves_in_place_git_path_without_managed_backup_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_template: _ManagedTemplate
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    manual_clone = tmp_path / "manual-checkout"
    _git(
        tmp_path,
        "clone",
        "--branch",
        "main",
        str(fixture.upstream),
        str(manual_clone),
        env=fixture.env,
    )
    _git(manual_clone, "reset", "--hard", "v1.0.0", env=fixture.env)

    service = DmmUpdateService(
        app_root=manual_clone,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "manual_cache.json",
    )
    assert service.detect_install_type() == DmmInstallType.MANUAL_CLONE

    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)
    with patch.object(service, "_refresh_virtualenv") as refresh:
        result = service.apply_update(release)

    assert result.success is True
    assert result.needs_restart is True
    refresh.assert_called_once()
    assert _git(manual_clone, "rev-parse", "HEAD", env=fixture.env) == fixture.v2_commit
    assert not list(manual_clone.parent.glob("manual-checkout.clone.*"))
    assert not list(manual_clone.parent.glob("manual-checkout.backup.*"))


@pytest.mark.parametrize("stale_local_tag", [False, True], ids=["missing_tag", "stale_local_tag"])
def test_managed_update_missing_remote_tag_leaves_installation_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_template: _ManagedTemplate,
    stale_local_tag: bool,
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    release = DmmReleaseInfo("9.9.9", "v9.9.9", "", "", is_newer=True)
    if stale_local_tag:
        _git(fixture.app_root, "tag", release.tag_name, env=fixture.env)

    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "missing_tag_cache.json",
    )
    with patch.object(service, "_refresh_virtualenv") as refresh:
        result = service.apply_update(release)

    assert result.success is False
    assert result.needs_restart is False
    assert f"Could not install release {release.tag_name}" in result.message
    refresh.assert_not_called()
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == "main"
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    assert not list(fixture.app_root.parent.glob("app.backup.*"))

    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"


def test_unmarked_checkout_at_standard_path_stays_manual_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_template: _ManagedTemplate
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    (fixture.app_root / ".dmm_install_marker").unlink()
    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "unmarked_cache.json",
    )
    assert service.detect_install_type() == DmmInstallType.MANUAL_CLONE


def test_managed_swap_failure_restores_backup_and_cleans_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed_template: _ManagedTemplate
) -> None:
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template, start_detached=False)
    service = DmmUpdateService(
        app_root=fixture.app_root,
        current_version="1.0.0",
        cache_file=fixture.cache_home / "swap_fail_cache.json",
    )
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", is_newer=True)
    real_rename = os.rename

    def fail_candidate_promote(src: os.PathLike[str] | str, dst: os.PathLike[str] | str) -> None:
        src_p = Path(src)
        dst_p = Path(dst)
        if ".clone." in src_p.name and dst_p == fixture.app_root:
            raise OSError(errno.EIO, "Simulated swap promotion error")
        real_rename(src, dst)

    with (
        patch(
            "dunamodmanager.core.services.dmm_update_service._exchange_directories",
            return_value=False,
        ),
        patch(
            "dunamodmanager.core.services.dmm_update_service.os.rename",
            side_effect=fail_candidate_promote,
        ),
    ):
        result = service.apply_update(release)

    assert result.success is False
    assert result.needs_restart is False
    assert "previous installation was restored" in result.message
    assert _git(fixture.app_root, "rev-parse", "HEAD", env=fixture.env) == fixture.v1_commit
    assert _git(fixture.app_root, "branch", "--show-current", env=fixture.env) == "main"
    assert not list(fixture.app_root.parent.glob("app.clone.*"))
    assert not list(fixture.app_root.parent.glob("app.backup.*"))

    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"


def _select_update(fixture, monkeypatch, source):
    service = DmmUpdateService(app_root=fixture.app_root, current_version="1.0.0")
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "")
    if source == "git":
        return service, release
    package = "dunamodmanager-v2.0.0"
    archive = subprocess.run(
        [
            "git",
            "-C",
            str(fixture.upstream),
            "archive",
            "--format=tar.gz",
            f"--prefix={package}/" if source == "wrapped" else "--prefix=",
            release.tag_name,
        ],
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    shutil.rmtree(fixture.app_root / ".git")
    release = replace(
        release,
        tarball_name=package + ".tar.gz",
        tarball_url=f"https://github.com/{service.repo}/releases/download/{release.tag_name}/{package}.tar.gz",
        sha256=hashlib.sha256(archive).hexdigest(),
    )
    monkeypatch.setattr(updater, "_open_release_asset", lambda url: io.BytesIO(archive))
    return service, release


@pytest.mark.parametrize("source", ["git", "wrapped", "flat"])
def test_managed_release_refreshes_integrations_and_preserves_unowned_launcher(
    tmp_path, monkeypatch, managed_template, source
):
    # Exercise percent field codes, Exec quoting and keyfile escaping independently.
    fixture = _create_managed_fixture(
        tmp_path, monkeypatch, managed_template, data_dirname='a % "quoted" $directory'
    )
    service, release = _select_update(fixture, monkeypatch, source)
    desktop_id = "com.github.dunarand.dunamodmanager"
    desktop = fixture.data_home / "applications" / f"{desktop_id}.desktop"
    dbus = fixture.data_home / "dbus-1/services" / f"{desktop_id}.service"
    for target in (desktop, dbus):
        target.parent.mkdir(parents=True)
        target.write_text("Exec=python -m dunamodmanager.cli %u\n")
    fixture.launcher.write_bytes(b"\x00personal launcher\xff\n")
    obsolete = fixture.app_root / "src/dunamodmanager/obsolete.py"
    assert obsolete.is_file()

    result = service.apply_update(release)

    assert result.success, result.message
    assert result.needs_restart and not obsolete.exists()
    assert fixture.launcher.read_bytes() == b"\x00personal launcher\xff\n"
    assert (fixture.app_root / ".dmm_install_marker").read_text() == "dunamodmanager-install-v1\n"
    python = str(fixture.app_root / ".venv/bin/python")
    quoted = '"' + python.replace('"', '\\"').replace("$", "\\$") + '"'
    desktop_arg = quoted.replace("%", "%%").replace("\\", "\\\\")
    assert (
        f"Exec=/usr/bin/env {desktop_arg} -m dunamodmanager.cli --updated %u\n"
        in desktop.read_text()
    )
    assert f"Path={fixture.app_root}\n" in desktop.read_text()
    assert f"Exec={quoted} --updated\n" in dbus.read_text()
    icon_root = fixture.data_home / "icons/hicolor/scalable/apps"
    for alias in ["dunamodmanager.svg", "dmm.svg"]:
        assert (icon_root / alias).readlink() == Path(f"{desktop_id}.svg")
        assert (icon_root / alias).read_text() == "<svg/>"
    assert set((fixture.config_home / "mimeapps.list").read_text().splitlines()) == {
        f"x-scheme-handler/{scheme}={desktop_id}.desktop" for scheme in ("nxm", "ror2mm")
    }
    for scheme in ("nxm", "ror2mm"):
        assert (
            fixture.app_root.parent / f".prev_{scheme}_handler"
        ).read_text() == "previous.desktop"
    commands = (fixture.cache_home / "desktop-tools").read_text()
    assert (
        "gtk-update-icon-cache -f -t" in commands
        and "update-desktop-database " in commands
        and "ReloadConfig" in commands
    )
    launched = fixture.launch(fixture.venv_console_script)
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=2.0.0 HELPER=2 EXTRA=v2"
    _assert_user_data_preserved(fixture)


def test_tarball_dependency_failure_restores_independent_environment(
    tmp_path, monkeypatch, managed_template
):
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template)
    service, release = _select_update(fixture, monkeypatch, "wrapped")
    fixture.install_mutating_failing_uv()
    result = service.apply_update(release)
    assert not result.success and not result.needs_restart
    assert "previous installation was restored" in result.message
    assert (fixture.app_root / "src/dunamodmanager/obsolete.py").is_file()
    assert not (fixture.app_root / "partial_build.tmp").exists()
    launched = fixture.launch()
    assert launched.returncode == 0, launched.stderr
    assert launched.stdout.strip() == "RELEASE=1.0.0 HELPER=1"
    assert not list(fixture.app_root.parent.glob("app.backup.*"))
    _assert_user_data_preserved(fixture)


def test_registration_failure_restores_rendered_files_and_application(
    tmp_path, monkeypatch, managed_template
):
    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template)
    service, release = _select_update(fixture, monkeypatch, "git")
    launcher = fixture.launcher.read_bytes()
    desktop_id = "com.github.dunarand.dunamodmanager"
    applications = fixture.data_home / "applications"
    applications.mkdir()
    desktop = applications / f"{desktop_id}.desktop"
    desktop.write_text("Exec=python -m dunamodmanager.cli %u\n")
    mime = fixture.config_home / "mimeapps.list"
    referent = fixture.config_home / "user-defaults"
    referent.write_text("original settings")
    mime.symlink_to(referent.name)
    tool = fixture.tools_dir / "xdg-mime"
    tool.write_text(tool.read_text() + 'test "$3" != x-scheme-handler/ror2mm\n')

    result = service.apply_update(release)

    assert not result.success and not result.needs_restart
    assert desktop.read_text() == "Exec=python -m dunamodmanager.cli %u\n"
    assert mime.is_symlink() and referent.read_text() == "original settings"
    assert fixture.launcher.read_bytes() == launcher
    assert not (fixture.data_home / "dbus-1/services" / f"{desktop_id}.service").exists()
    assert not list((fixture.data_home / "icons/hicolor/scalable/apps").iterdir())
    assert not list(fixture.data_home.rglob(".dmm-integration-*"))
    assert not list(fixture.app_root.parent.glob(".prev_*_handler"))
    assert _git(fixture.app_root, "rev-parse", "HEAD") == fixture.v1_commit
    assert fixture.launch().stdout.strip() == "RELEASE=1.0.0 HELPER=1"


def test_desktop_render_disk_full_rolls_back_tarball_and_desktop(
    tmp_path, monkeypatch, managed_template
):
    from dunamodmanager.core.utils import desktop_integration

    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template)
    service, release = _select_update(fixture, monkeypatch, "wrapped")
    desktop_id = "com.github.dunarand.dunamodmanager"
    desktop = fixture.data_home / "applications" / f"{desktop_id}.desktop"
    desktop.parent.mkdir()
    desktop.write_text("Exec=python -m dunamodmanager.cli %u\n")
    write = desktop_integration.atomic_write_text

    def fail_service_write(path, content, **options):
        if path.suffix == ".service":
            assert "--updated" in desktop.read_text()
            raise OSError(errno.ENOSPC, "disk full")
        write(path, content, **options)

    monkeypatch.setattr(desktop_integration, "atomic_write_text", fail_service_write)

    result = service.apply_update(release)

    assert not result.success and not result.needs_restart
    assert desktop.read_text() == "Exec=python -m dunamodmanager.cli %u\n"
    assert (fixture.app_root / "src/dunamodmanager/obsolete.py").is_file()
    assert fixture.launch().stdout.strip() == "RELEASE=1.0.0 HELPER=1"
    assert not list(fixture.app_root.parent.glob("app.backup.*"))


def test_desktop_refresh_handles_missing_default_query_and_unwritable_mimeapps_symlinks(
    tmp_path, monkeypatch, managed_template
):
    from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration

    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template)
    share = fixture.app_root / "share"
    (share / "dbus-1/services/com.github.dunarand.dunamodmanager.service.in").unlink()
    (share / "icons/hicolor/scalable/apps/com.github.dunarand.dunamodmanager.svg").unlink()

    dangling_parent = tmp_path / "should_not_be_created"
    config_mime = fixture.config_home / "mimeapps.list"
    config_mime.symlink_to(dangling_parent / "mimeapps.list")

    readonly_dir = tmp_path / "readonly_store"
    readonly_dir.mkdir()
    readonly_target = readonly_dir / "mimeapps.list"
    readonly_target.write_text("[Default Applications]\n")
    readonly_dir.chmod(0o555)
    app_mime = fixture.data_home / "applications" / "mimeapps.list"
    app_mime.parent.mkdir(parents=True, exist_ok=True)
    app_mime.symlink_to(readonly_target)

    xdg_mime = fixture.tools_dir / "xdg-mime"
    xdg_mime.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = query ]; then exit 4; fi\n'
        'printf "%s\\n" "$*" >> "$XDG_CACHE_HOME/xdg-mime-calls"\n'
    )
    xdg_mime.chmod(0o755)
    try:
        with refresh_desktop_integration(fixture.app_root, fixture.data_home):
            pass
    finally:
        readonly_dir.chmod(0o755)

    assert not dangling_parent.exists()
    assert (fixture.data_home / "applications/com.github.dunarand.dunamodmanager.desktop").is_file()
    assert not (
        fixture.data_home / "dbus-1/services/com.github.dunarand.dunamodmanager.service"
    ).exists()
    calls = (fixture.cache_home / "xdg-mime-calls").read_text().splitlines()
    assert "default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/nxm" in calls
    assert "default com.github.dunarand.dunamodmanager.desktop x-scheme-handler/ror2mm" in calls


def test_desktop_refresh_reloads_dbus_with_fallback_and_handles_missing_bus(
    tmp_path, monkeypatch, managed_template
):
    from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration

    fixture = _create_managed_fixture(tmp_path, monkeypatch, managed_template)
    (fixture.tools_dir / "busctl").write_text(
        '#!/bin/sh\necho "busctl $*" >> "$XDG_CACHE_HOME/dbus-calls"\nexit 1\n'
    )
    (fixture.tools_dir / "gdbus").write_text(
        '#!/bin/sh\necho "gdbus $*" >> "$XDG_CACHE_HOME/dbus-calls"\nexit 0\n'
    )
    with refresh_desktop_integration(fixture.app_root, fixture.data_home):
        pass

    dbus_log = fixture.cache_home / "dbus-calls"
    assert dbus_log.read_text().splitlines() == [
        "busctl --user call org.freedesktop.DBus /org/freedesktop/DBus "
        "org.freedesktop.DBus ReloadConfig",
        "gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus "
        "--method org.freedesktop.DBus.ReloadConfig",
    ]

    dbus_log.unlink()
    for name in ("busctl", "gdbus", "dbus-send"):
        (fixture.tools_dir / name).write_text(
            f'#!/bin/sh\necho "{name} $*" >> "$XDG_CACHE_HOME/dbus-calls"\nexit 1\n'
        )
    with refresh_desktop_integration(fixture.app_root, fixture.data_home):
        pass
    assert len(dbus_log.read_text().splitlines()) == 3
