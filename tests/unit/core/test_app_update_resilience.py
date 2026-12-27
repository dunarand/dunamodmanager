"""Isolated transport and filesystem failure tests for application updates."""

import errno
import http.client
import io
import json
import os
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import Mock

import pytest

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.services import dmm_update_service, release_backups
from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo, DmmUpdateService


@pytest.fixture
def updater(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DmmUpdateService:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    monkeypatch.setattr(DmmUpdateService, "is_simulation_active", staticmethod(lambda: False))
    return DmmUpdateService(
        app_root=tmp_path / "app", current_version="1.0.0", cache_file=tmp_path / "cache.json"
    )


@pytest.mark.parametrize(
    "error",
    [
        urllib.error.URLError("offline"),
        TimeoutError("idle connection"),
        ConnectionResetError("connection interrupted"),
        http.client.IncompleteRead(b"partial"),
        ValueError("invalid stream"),
    ],
)
def test_update_check_handles_interrupted_response(
    updater: DmmUpdateService, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    response = Mock(read=Mock(side_effect=error))
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(dmm_update_service, "_open_release_metadata", Mock(return_value=context))
    assert updater.check_for_updates(force=True) is None
    assert not updater.cache_file.exists()


def test_update_check_reads_at_most_one_mebibyte_plus_sentinel(
    updater: DmmUpdateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    class OversizedResponse(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024 + 1
            return super().read(size)

    metadata = b'{"tag_name":"v2.0.0"}'
    response = OversizedResponse(metadata.ljust(1024 * 1024 + 1, b" "))
    monkeypatch.setattr(dmm_update_service, "_open_release_metadata", Mock(return_value=response))
    assert updater.check_for_updates(force=True) is None
    assert response.closed
    assert not updater.cache_file.exists()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    ).stdout.strip()


@pytest.mark.parametrize("detached", [False, True], ids=["branch", "detached_commit"])
def test_manual_update_holds_install_lock_and_restores_prior_checkout(
    tmp_path: Path, updater: DmmUpdateService, monkeypatch: pytest.MonkeyPatch, detached: bool
) -> None:
    for var, value in {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "file",
    }.items():
        monkeypatch.setenv(var, value)
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-b", "main")
    _git(upstream, "config", "user.name", "Test User")
    _git(upstream, "config", "user.email", "test@example.invalid")
    version_path = upstream / "version.txt"
    version_path.write_text("old")
    module_path = upstream / "src" / APP_NAME / "__init__.py"
    module_path.parent.mkdir(parents=True)
    module_path.write_text('version = "1.0.0"\n')
    pyproject_path = upstream / "pyproject.toml"
    pyproject_path.write_text(f'[project]\nname = "{APP_NAME}"\nversion = "1.0.0"\n')
    _git(upstream, "add", ".")
    _git(upstream, "commit", "-m", "Previous release")
    previous = _git(upstream, "rev-parse", "HEAD")
    version_path.write_text("new")
    module_path.write_text('version = "2.0.0"\n')
    pyproject_path.write_text(f'[project]\nname = "{APP_NAME}"\nversion = "2.0.0"\n')
    _git(upstream, "commit", "-am", "Next release")
    _git(upstream, "tag", "v2.0.0")
    _git(tmp_path, "clone", "--no-tags", str(upstream), str(updater.app_root))
    _git(updater.app_root, "reset", "--hard", previous)
    if detached:
        _git(updater.app_root, "checkout", "--detach", previous)

    refresh_calls: list[str] = []

    def fail_refresh(*, allow_system_python):
        assert allow_system_python
        current_state = (updater.app_root / "version.txt").read_text()
        refresh_calls.append(current_state)
        if current_state == "new":
            with pytest.raises(dmm_update_service._InstallLockBusyError), updater._install_lock():
                pytest.fail("Update released the installation lock before verification")
            raise subprocess.CalledProcessError(1, ["refresh"])

    monkeypatch.setattr(updater, "_refresh_virtualenv", fail_refresh)
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "")
    with updater._install_lock():
        assert not updater.apply_update(release).success
        assert (updater.app_root / "version.txt").read_text() == "old"
        assert refresh_calls == []

    result = updater.apply_update(release)
    assert not result.success
    assert _git(updater.app_root, "rev-parse", "HEAD") == previous
    assert _git(updater.app_root, "branch", "--show-current") == ("" if detached else "main")
    assert (updater.app_root / "version.txt").read_text() == "old"
    assert refresh_calls == ["new", "old"]


@pytest.mark.parametrize("marker_failure", [False, True])
def test_staged_swap_requires_persisted_recovery_marker(
    updater: DmmUpdateService, monkeypatch: pytest.MonkeyPatch, marker_failure: bool
) -> None:
    def make_source_tree(root, version):
        module = root / "src" / APP_NAME / "__init__.py"
        module.parent.mkdir(parents=True)
        module.write_text(f"version = {version!r}\n")
        (root / "pyproject.toml").write_text(f'[project]\nname="{APP_NAME}"\nversion="{version}"\n')

    app = updater.app_root
    make_source_tree(app, "1.0.0")
    interpreter = app / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True)
    interpreter.touch()
    previous_inode = app.stat().st_ino
    monkeypatch.setattr(
        updater,
        "_prepare_tarball_candidate",
        lambda candidate, release, _: make_source_tree(candidate, release.version),
    )
    renamed = []
    real_rename = os.rename

    def fail_promotion(src, dst):
        src, dst = Path(src), Path(dst)
        renamed.append((src, dst))
        if src == app:
            marker = dst.parent / dmm_update_service.SWAP_RECOVERY_NAME
            recovery = json.loads(marker.read_text())
            assert Path(recovery["app_root"]) == app
            assert Path(recovery["backup_tree"]) == dst
            assert Path(recovery["candidate_tree"]).is_dir()
            assert recovery["previous_install"]["inode"] == previous_inode
        if dst == app and ".clone." in src.name:
            assert not app.exists()
            [(backup, _)] = [(dst, src) for src, dst in renamed if src == app]
            assert backup.stat().st_ino == previous_inode
            assert (backup.parent / dmm_update_service.SWAP_RECOVERY_NAME).is_file()
            raise OSError(errno.EIO, "candidate move failed")
        real_rename(src, dst)

    monkeypatch.setattr(dmm_update_service, "_exchange_directories", lambda _a, _b: False)
    monkeypatch.setattr(os, "rename", fail_promotion)
    if marker_failure:
        monkeypatch.setattr(
            dmm_update_service,
            "atomic_write_json",
            Mock(side_effect=OSError(errno.ENOSPC, "disk full")),
        )
    assert not updater.apply_update(DmmReleaseInfo("2.0.0", "v2.0.0", "", "")).success
    assert app.stat().st_ino == previous_inode
    assert interpreter.is_file()
    assert not list(app.parent.glob("app.backup.*"))
    assert not list(app.parent.glob("app.clone.*"))
    assert len(renamed) == (0 if marker_failure else 3)


def test_recover_interrupted_swap_restores_missing_app_root(updater: DmmUpdateService) -> None:
    app = updater.app_root
    app.mkdir(parents=True, exist_ok=True)
    (app / "marker.txt").write_text("v1", encoding="utf-8")
    backup_container = app.parent / f"{app.name}.backup.interrupted"
    backup_container.mkdir()
    backup_tree = backup_container / app.name
    prev_stat = app.lstat()
    os.rename(app, backup_tree)
    (backup_container / dmm_update_service.SWAP_RECOVERY_NAME).write_text(
        json.dumps(
            {
                "app_root": str(app.resolve()),
                "backup_tree": str(backup_tree.resolve()),
                "previous_install": {"device": prev_stat.st_dev, "inode": prev_stat.st_ino},
            }
        ),
        encoding="utf-8",
    )

    assert not app.exists()
    assert updater.recover_interrupted_swap() is True
    assert (app / "marker.txt").read_text(encoding="utf-8") == "v1"
    assert not (backup_container / dmm_update_service.SWAP_RECOVERY_NAME).exists()
    assert not backup_container.exists()


def _write_managed_tree(root: Path, version: str, *, include_share: bool = False) -> None:
    module = root / "src" / APP_NAME / "__init__.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(f"version = {version!r}\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "{APP_NAME}"\nversion = "{version}"\n', encoding="utf-8"
    )
    (root / dmm_update_service.INSTALL_MARKER_NAME).write_text(
        f"{dmm_update_service.INSTALL_MARKER_VALUE}\n", encoding="utf-8"
    )
    interpreter = root / ".venv" / "bin" / "python"
    interpreter.parent.mkdir(parents=True, exist_ok=True)
    interpreter.write_text("#!/bin/sh\n", encoding="utf-8")
    interpreter.chmod(0o755)
    (root / ".venv" / "venv_state.txt").write_text(f"v{version}-clean", encoding="utf-8")
    if include_share:
        share = root / "share"
        (share / "dbus-1" / "services").mkdir(parents=True, exist_ok=True)
        (share / "icons" / "hicolor" / "scalable" / "apps").mkdir(parents=True, exist_ok=True)
        (share / "com.github.dunarand.dunamodmanager.desktop.in").write_text(
            "[Desktop Entry]\nExec=@VENV_PYTHON@ -m dunamodmanager.cli %u\nPath=@PROJECT_DIR@\n",
            encoding="utf-8",
        )
        (
            share / "dbus-1" / "services" / "com.github.dunarand.dunamodmanager.service.in"
        ).write_text(
            "[D-BUS Service]\nName=com.github.dunarand.dunamodmanager\nExec=@VENV_PYTHON@\n",
            encoding="utf-8",
        )
        (
            share
            / "icons"
            / "hicolor"
            / "scalable"
            / "apps"
            / "com.github.dunarand.dunamodmanager.svg"
        ).write_text("<svg/>\n", encoding="utf-8")


@pytest.mark.parametrize(
    "crash_point", ["after_backup_rename", "after_exchange", "during_venv_refresh"]
)
def test_interrupted_staged_swap_recovers_in_fresh_subprocess(
    tmp_path: Path, crash_point: str
) -> None:
    import sys

    data_home = tmp_path / "data"
    app_root = data_home / "dunamodmanager" / "app"
    _write_managed_tree(app_root, "0.1.0")
    original_inode = app_root.stat().st_ino

    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "XDG_DATA_HOME": str(data_home),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }
    crash_script = f"""
import os
from pathlib import Path
from unittest.mock import patch
from dunamodmanager.core.services import dmm_update_service as u

app_root = Path({str(app_root)!r})
svc = u.DmmUpdateService(
    app_root=app_root,
    current_version="0.1.0",
    cache_file=Path({str(tmp_path / "cache.json")!r}),
)

def make_candidate(candidate, release, _cb):
    module = candidate / "src" / {APP_NAME!r} / "__init__.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("version = '0.2.0'\\n")
    (candidate / "pyproject.toml").write_text(
        '[project]\\nname = "{APP_NAME}"\\nversion = "0.2.0"\\n'
    )

real_rename = os.rename
real_exchange = u._exchange_directories
crash_point = {crash_point!r}

def patched_rename(src, dst):
    res = real_rename(src, dst)
    if crash_point == "after_backup_rename" and Path(src) == app_root:
        os._exit(42)
    return res

def patched_exchange(a, b):
    if crash_point == "after_backup_rename":
        return False
    res = real_exchange(a, b)
    if crash_point == "after_exchange" and res:
        os._exit(43)
    return res

def patched_refresh(self):
    if crash_point == "during_venv_refresh":
        (self.app_root / ".venv" / "venv_state.txt").write_text("HALF_REFRESHED_CORRUPT")
        os._exit(44)

with (
    patch.object(svc, "_prepare_tarball_candidate", side_effect=make_candidate),
    patch.object(u, "_exchange_directories", side_effect=patched_exchange),
    patch.object(os, "rename", side_effect=patched_rename),
    patch.object(u.DmmUpdateService, "_refresh_virtualenv", patched_refresh),
):
    svc.apply_update(u.DmmReleaseInfo("0.2.0", "v0.2.0", "", "", is_newer=True))
"""
    crashed = subprocess.run([sys.executable, "-c", crash_script], env=env, timeout=20)
    expected_code = {
        "after_backup_rename": 42,
        "after_exchange": 43,
        "during_venv_refresh": 44,
    }[crash_point]
    assert crashed.returncode == expected_code

    recover_script = f"""
from pathlib import Path
from dunamodmanager.core.services.dmm_update_service import (
    DmmUpdateService,
    recover_interrupted_swap_on_startup,
)
assert recover_interrupted_swap_on_startup() is True
app_root = Path({str(app_root)!r})
assert app_root.is_dir()
assert app_root.stat().st_ino == {original_inode}
assert 'version = "0.1.0"' in (app_root / "pyproject.toml").read_text()
assert (app_root / ".venv" / "venv_state.txt").read_text() == "v0.1.0-clean"
assert not list(app_root.parent.glob("app.backup.*"))
assert not list(app_root.parent.glob("app.clone.*"))
svc = DmmUpdateService(app_root=app_root, current_version="0.1.0")
assert svc.detect_install_type().value == "tarball"
"""
    recovered = subprocess.run(
        [sys.executable, "-c", recover_script],
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert recovered.returncode == 0, recovered.stderr


def test_failed_backup_rename_after_exchange_reports_preserved_candidate_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_home = tmp_path / "data"
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    app_root = data_home / "dunamodmanager" / "app"
    _write_managed_tree(app_root, "0.1.0")
    original_inode = app_root.stat().st_ino

    svc = DmmUpdateService(
        app_root=app_root,
        current_version="0.1.0",
        cache_file=tmp_path / "cache.json",
    )

    def make_candidate(candidate: Path, release: DmmReleaseInfo, _cb) -> None:
        module = candidate / "src" / APP_NAME / "__init__.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"version = {release.version!r}\n", encoding="utf-8")
        (candidate / "pyproject.toml").write_text(
            f'[project]\nname = "{APP_NAME}"\nversion = "{release.version}"\n', encoding="utf-8"
        )

    real_rename = os.rename
    real_exchange = dmm_update_service._exchange_directories
    exchange_calls = 0

    def exchange_once(a: Path, b: Path) -> bool:
        nonlocal exchange_calls
        exchange_calls += 1
        if exchange_calls == 1:
            return real_exchange(a, b)
        return False

    def fail_backup_rename(src, dst) -> None:
        if ".clone." in Path(src).name and ".backup." in str(dst):
            raise PermissionError(errno.EACCES, "backup rename denied")
        real_rename(src, dst)

    monkeypatch.setattr(svc, "_prepare_tarball_candidate", make_candidate)
    monkeypatch.setattr(dmm_update_service, "_exchange_directories", exchange_once)
    monkeypatch.setattr(os, "rename", fail_backup_rename)

    result = svc.apply_update(DmmReleaseInfo("0.2.0", "v0.2.0", "", "", is_newer=True))
    assert result.success is False
    assert "automatic rollback failed" in result.message
    clones = list(app_root.parent.glob("app.clone.*"))
    assert len(clones) == 1
    assert str(clones[0]) in result.message
    assert clones[0].stat().st_ino == original_inode


def test_desktop_integration_env_modes_symlinks_control_chars_and_snapshot_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat
    import sys

    from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration

    home = tmp_path / "home"
    ambient_data = tmp_path / "ambient_data"
    target_data = tmp_path / "target_data"
    config_home = tmp_path / "config"
    bin_dir = tmp_path / "bin"
    for directory in (home, ambient_data, target_data, config_home, bin_dir):
        directory.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(ambient_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")

    env_log = tmp_path / "xdg_mime_env.json"
    xdg_mime = bin_dir / "xdg-mime"
    xdg_mime.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(env_log)!r}, 'a', encoding='utf-8') as f:\n"
        "    record = {\n"
        "        'argv': sys.argv[1:],\n"
        "        'data': os.environ.get('XDG_DATA_HOME'),\n"
        "        'config': os.environ.get('XDG_CONFIG_HOME'),\n"
        "    }\n"
        "    f.write(json.dumps(record) + '\\n')\n",
        encoding="utf-8",
    )
    xdg_mime.chmod(0o755)

    source = tmp_path / "source"
    _write_managed_tree(source, "0.1.0", include_share=True)

    apps = target_data / "applications"
    apps.mkdir(parents=True)
    external_desktop = tmp_path / "external.desktop"
    external_desktop.write_text("[Desktop Entry]\nName=External\n", encoding="utf-8")
    desktop_link = apps / "com.github.dunarand.dunamodmanager.desktop"
    desktop_link.symlink_to(external_desktop)

    service_target = (
        target_data / "dbus-1" / "services" / "com.github.dunarand.dunamodmanager.service"
    )
    service_target.parent.mkdir(parents=True)
    service_target.write_text("[D-BUS Service]\n", encoding="utf-8")
    service_target.chmod(0o644)

    with refresh_desktop_integration(source, target_data):
        pass

    assert desktop_link.is_symlink()
    assert not env_log.exists()
    assert service_target.read_text() == "[D-BUS Service]\n"
    desktop_link.unlink()
    icons = target_data / "icons/hicolor/scalable/apps"
    icons.mkdir(parents=True, exist_ok=True)
    personal = icons / "dmm.svg"
    personal.write_text("personal")
    alias = icons / "dunamodmanager.svg"
    owner = icons / ".com.github.dunarand.dunamodmanager.svg.dunamodmanager.svg"
    with pytest.raises(OSError, match="interrupted"):
        with refresh_desktop_integration(source, target_data):
            assert alias.is_symlink()
            raise OSError("interrupted")
    assert not alias.is_symlink() and not owner.is_symlink()
    for _ in range(2):
        with refresh_desktop_integration(source, target_data):
            pass
        assert personal.read_text() == "personal"
        assert alias.read_text() == "<svg/>\n"
        assert os.path.samestat(alias.lstat(), owner.lstat())
    assert stat.S_IMODE(service_target.stat().st_mode) == 0o644
    logged = [json.loads(line) for line in env_log.read_text(encoding="utf-8").splitlines()]
    assert logged
    assert all(entry["data"] == str(target_data) for entry in logged)
    assert all(entry["config"] == str(config_home) for entry in logged)

    # Control characters in source path are rejected before writing .service
    evil_source = tmp_path / "src\nSystemdService=evil.service"
    with pytest.raises(ValueError, match="control characters"):
        with refresh_desktop_integration(evil_source, tmp_path / "nl_data"):
            pass

    # Symlinked share/ template escaping source is rejected
    secret = tmp_path / "secret.txt"
    secret.write_text("PRIVATE_DATA", encoding="utf-8")
    sym_source = tmp_path / "sym_source"
    _write_managed_tree(sym_source, "0.1.0", include_share=True)
    tpl = sym_source / "share" / "com.github.dunarand.dunamodmanager.desktop.in"
    tpl.unlink()
    tpl.symlink_to(secret)
    with pytest.raises(ValueError, match="symlinked"):
        with refresh_desktop_integration(sym_source, tmp_path / "sym_data"):
            pass

    # Abrupt exit leaves snapshots that are cleaned up by the next refresh
    crash_data = tmp_path / "crash_data"
    crash_cmd = f"""
import os
from pathlib import Path
from dunamodmanager.core.utils.desktop_integration import refresh_desktop_integration
with refresh_desktop_integration(Path({str(source)!r}), Path({str(crash_data)!r})):
    os._exit(45)
"""
    crashed = subprocess.run(
        [sys.executable, "-c", crash_cmd],
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_DATA_HOME": str(crash_data),
            "XDG_CONFIG_HOME": str(config_home),
            "PATH": str(bin_dir),
        },
        timeout=20,
    )
    assert crashed.returncode == 45
    assert list(crash_data.rglob(".dmm-integration-*"))

    with refresh_desktop_integration(source, crash_data):
        pass
    assert not list(crash_data.rglob(".dmm-integration-*"))


def test_staged_updates_prune_old_backups_and_uninstall_cleans_owned_clones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    from contextlib import nullcontext

    data_home = tmp_path / "data"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(data_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(
        dmm_update_service, "refresh_desktop_integration", lambda *_args: nullcontext()
    )
    app_root = data_home / "dunamodmanager" / "app"
    _write_managed_tree(app_root, "0.1.0")
    svc = DmmUpdateService(
        app_root=app_root,
        current_version="0.1.0",
        cache_file=tmp_path / "cache.json",
    )

    def make_candidate(candidate: Path, release: DmmReleaseInfo, _cb) -> None:
        module = candidate / "src" / APP_NAME / "__init__.py"
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"version = {release.version!r}\n", encoding="utf-8")
        (candidate / "pyproject.toml").write_text(
            f'[project]\nname = "{APP_NAME}"\nversion = "{release.version}"\n', encoding="utf-8"
        )

    monkeypatch.setattr(svc, "_prepare_tarball_candidate", make_candidate)
    monkeypatch.setattr(svc, "_refresh_virtualenv", lambda: None)

    installer = app_root.parent / "app.backup.installer"
    _write_managed_tree(installer, "0.0.1")
    for version in ("0.2.0", "0.3.0", "0.4.0"):
        svc.current_version = "0.1.0"
        res = svc.apply_update(DmmReleaseInfo(version, f"v{version}", "", "", is_newer=True))
        assert res.success is True, res.message

    backups = list(app_root.parent.glob("app.backup.*"))
    (remaining,) = backups
    assert 'version = "0.3.0"' in (remaining / "app/pyproject.toml").read_text()
    assert not installer.exists()

    owned_clone = app_root.parent / "app.clone.orphaned1"
    _write_managed_tree(owned_clone, "0.5.0")
    unknown_clone = app_root.parent / "app.clone.personal"
    unknown_clone.mkdir()
    (unknown_clone / "notes.txt").write_text("keep", encoding="utf-8")

    spec = importlib.util.spec_from_file_location(
        "uninstall_data", Path(__file__).resolve().parents[3] / "scripts" / "uninstall_data.py"
    )
    assert spec and spec.loader
    uninstall_data = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(uninstall_data)

    assert uninstall_data.delete_backups(app_root.parent) is False
    assert not list(app_root.parent.glob("app.backup.*"))
    assert not owned_clone.exists()
    assert (unknown_clone / "notes.txt").read_text(encoding="utf-8") == "keep"


def test_release_rotation_preserves_incomplete_and_unowned_trees(tmp_path: Path) -> None:
    keep = tmp_path / "app.backup.keep"
    _write_managed_tree(keep, "0.3.0")
    old = tmp_path / "app.backup.old"
    _write_managed_tree(old, "0.2.0")
    external = tmp_path / "external"
    _write_managed_tree(external, "0.1.0")
    link = tmp_path / "app.backup.link"
    link.symlink_to(external)
    pending = tmp_path / "app.backup.pending"
    _write_managed_tree(pending / "app", "0.1.0")
    (pending / ".dmm_update_recovery.json").write_text("{}")
    git = tmp_path / "app.backup.git"
    _write_managed_tree(git, "0.1.0")
    (git / ".git").mkdir()
    unknown = tmp_path / "app.backup.other"
    unknown.mkdir()
    (unknown / "notes").write_text("personal")
    parent = tmp_path.stat()
    with pytest.raises(OSError):
        release_backups.prune_releases(keep, (parent.st_dev, parent.st_ino + 1))
    assert old.exists()
    release_backups.prune_releases(keep, (parent.st_dev, parent.st_ino))
    assert not old.exists()
    assert keep.is_dir() and link.is_symlink() and external.is_dir()
    assert (pending / "app").is_dir() and (git / ".git").is_dir()
    assert (unknown / "notes").read_text() == "personal"
