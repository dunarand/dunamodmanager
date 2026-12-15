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
from dunamodmanager.core.services import dmm_update_service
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
    monkeypatch.setattr(dmm_update_service.urllib.request, "urlopen", Mock(return_value=context))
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
    monkeypatch.setattr(dmm_update_service.urllib.request, "urlopen", Mock(return_value=response))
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
    _git(upstream, "add", "version.txt")
    _git(upstream, "commit", "-m", "Previous release")
    previous = _git(upstream, "rev-parse", "HEAD")
    version_path.write_text("new")
    _git(upstream, "commit", "-am", "Next release")
    _git(upstream, "tag", "v2.0.0")
    _git(tmp_path, "clone", "--no-tags", str(upstream), str(updater.app_root))
    _git(updater.app_root, "reset", "--hard", previous)
    if detached:
        _git(updater.app_root, "checkout", "--detach", previous)

    def fail_refresh(*, allow_system_python):
        assert allow_system_python
        assert (updater.app_root / "version.txt").read_text() == "new"
        with pytest.raises(dmm_update_service._InstallLockBusyError), updater._install_lock():
            pytest.fail("Update released the installation lock before verification")
        raise subprocess.CalledProcessError(1, ["refresh"])

    monkeypatch.setattr(updater, "_refresh_virtualenv", fail_refresh)
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "")
    with updater._install_lock():
        assert not updater.apply_update(release).success
        assert (updater.app_root / "version.txt").read_text() == "old"

    result = updater.apply_update(release)
    assert not result.success
    assert _git(updater.app_root, "rev-parse", "HEAD") == previous
    assert _git(updater.app_root, "branch", "--show-current") == ("" if detached else "main")
    assert (updater.app_root / "version.txt").read_text() == "old"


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
