"""Tests for DMM Application Update Service (DmmUpdateService)."""

import hashlib
import io
import json
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.cli import run
from dunamodmanager.core.constants import app as app_constants
from dunamodmanager.core.release_stage import ReleaseStage
from dunamodmanager.core.services import dmm_update_service as updater
from dunamodmanager.core.services.dmm_update_service import (
    DmmInstallType,
    DmmReleaseInfo,
    DmmUpdateService,
)

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def update_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DmmUpdateService:
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", ReleaseStage.STABLE)
    cache_file = tmp_path / "dmm_update_cache.json"
    service = DmmUpdateService(
        app_root=tmp_path / "app",
        current_version="1.0.0",
        cache_file=cache_file,
    )
    return service


def test_compare_versions(update_service: DmmUpdateService) -> None:
    """Test semver comparisons for updates."""
    assert update_service._compare_versions("1.0.1", "1.0.0") is True
    assert update_service._compare_versions("1.1.0", "1.0.0") is True
    assert update_service._compare_versions("2.0.0", "1.9.9") is True
    assert update_service._compare_versions("1.0.0", "1.0.0") is False
    assert update_service._compare_versions("0.9.9", "1.0.0") is False
    assert update_service._compare_versions("1.0.1", "1.0.0") is True
    assert update_service._compare_versions("invalid", "1.0.0") is False
    assert update_service._compare_versions("0.0.1", "0.5.0-git.abc") is False


def test_detect_install_type(tmp_path: Path) -> None:
    """Test detection of Git repository vs tarball vs dev install."""
    # 1. Git repository (clean manual clone)
    git_dir = tmp_path / "repo"
    (git_dir / ".git").mkdir(parents=True)
    service = DmmUpdateService(app_root=git_dir)
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="")
        assert service.detect_install_type() == DmmInstallType.MANUAL_CLONE

    # 2. Git repository with uncommitted changes -> Development
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout=" M dirty_file.py\n")
        assert service.detect_install_type() == DmmInstallType.DEVELOPMENT

    # 3. No .git -> Tarball
    tarball_dir = tmp_path / "tarball"
    tarball_dir.mkdir(parents=True)
    service2 = DmmUpdateService(app_root=tarball_dir)
    assert service2.detect_install_type() == DmmInstallType.TARBALL


def test_simulate_update(update_service: DmmUpdateService) -> None:
    """Test simulated update creation via simulate=True."""
    info = update_service.check_for_updates(simulate=True)
    assert info is not None
    assert info.is_newer is True
    assert info.is_simulated is True
    assert "What's New in Duna Mod Manager" in info.changelog_markdown
    assert info.version == "0.9.9"

    # Test applying simulated update
    progress_calls: list[tuple[str, float]] = []

    def on_prog(msg: str, pct: float) -> None:
        progress_calls.append((msg, pct))

    res = update_service.apply_update(info, on_progress=on_prog)
    assert res.success is True
    assert res.needs_restart is True
    assert len(progress_calls) == 3


@pytest.mark.parametrize("indicator", ["APPIMAGE", "APPDIR", "DMM_APPIMAGE"])
@pytest.mark.parametrize("simulated", [False, True])
def test_appimage_update_requires_manual_replacement_without_filesystem_work(
    update_service: DmmUpdateService, monkeypatch, indicator: str, simulated: bool
) -> None:
    for name in ("APPIMAGE", "APPDIR", "DMM_APPIMAGE"):
        monkeypatch.delenv(name, raising=False)
    # Stale/unavailable paths must still yield manual guidance before source preflight.
    monkeypatch.setenv(indicator, "1" if indicator == "DMM_APPIMAGE" else "/missing/bundle")
    release = DmmReleaseInfo("1.2.0", "v1.2.0", "", "", is_simulated=simulated)
    progress = MagicMock()
    with (
        patch.object(Path, "exists", side_effect=PermissionError("read-only bundle")),
        patch.object(update_service, "_apply_staged_update") as staged_update,
        patch.object(update_service, "_apply_git_update") as git_update,
    ):
        assert update_service.detect_install_type() == DmmInstallType.APPIMAGE
        result = update_service.apply_update(release, on_progress=progress)

    assert not result.success
    assert not result.needs_restart
    assert result.previous_version == "1.0.0"
    assert "AppImage" in result.message
    assert "https://github.com/dunarand/dunamodmanager/releases" in result.message
    assert "package manager" not in result.message
    staged_update.assert_not_called()
    git_update.assert_not_called()
    progress.assert_not_called()


def test_update_cache_respects_ttl(update_service: DmmUpdateService, tmp_path, monkeypatch) -> None:
    """Test that cached release info within TTL avoids repeated HTTP requests."""
    cached_data = {
        "repo": update_service.repo,
        "version": "1.2.0",
        "tag_name": "v1.2.0",
        "release_date": "2026-10-01T00:00:00Z",
        "changelog_markdown": "Bug fixes",
        "tarball_url": None,
        "tarball_name": None,
        "sha256": None,
        "is_newer": True,
        "is_simulated": False,
        "cached_at": time.time(),
    }
    update_service.cache_file.parent.mkdir(parents=True, exist_ok=True)
    update_service.cache_file.write_text(json.dumps(cached_data), encoding="utf-8")

    with patch.object(updater, "_open_release_metadata") as mock_open:
        info = update_service.check_for_updates(force=False)
        mock_open.assert_not_called()
        assert info is not None
        assert info.version == "1.2.0"
        assert info.is_newer is True

        distribution = tmp_path / "dunamodmanager-1.2.0.dist-info"
        distribution.mkdir()
        (distribution / "METADATA").write_text("Name: dunamodmanager\nVersion: 1.2.0\n")
        monkeypatch.syspath_prepend(str(tmp_path))
        restarted = DmmUpdateService(
            app_root=update_service.app_root,
            cache_file=update_service.cache_file,
        )
        assert restarted.current_version == "1.2.0"
        info = restarted.check_for_updates()
        assert info is not None
        assert info.version == "1.2.0"
        assert info.is_newer is False
        mock_open.assert_not_called()


@pytest.mark.parametrize("metadata", ["sidecar", "manifest"])
@pytest.mark.parametrize("issue", ["valid", "wrong_name", "bad_digest", "untrusted_url"])
def test_release_metadata_binds_digest_to_package(update_service, monkeypatch, metadata, issue):
    name = "dunamodmanager-v1.5.0.tar.gz"
    base = f"https://github.com/{update_service.repo}/releases/download/v1.5.0/"
    digest = "A7" * 32 if issue != "bad_digest" else "123"
    filename = "another.tar.gz" if issue == "wrong_name" else name
    if metadata == "sidecar":
        asset = name + ".sha256"
        content = f"{digest}  {filename}\n".encode()
    else:
        asset = "release-manifest.json"
        content = json.dumps(
            {
                "tarball_name": filename,
                "sha256": digest,
                "version": "1.5.0",
                "tag": "v1.5.0",
                "release_date": "",
                "tarball_url": base + name,
            }
        ).encode()
    url = "https://example.invalid/" + asset if issue == "untrusted_url" else base + asset
    payload = {
        "tag_name": "v1.5.0",
        "assets": [
            {"name": name, "browser_download_url": base + name},
            {"name": asset, "browser_download_url": url},
        ],
    }
    monkeypatch.setattr(
        updater, "_open_release_metadata", lambda *a, **kw: io.BytesIO(json.dumps(payload).encode())
    )
    with patch.object(updater, "_open_release_asset", return_value=io.BytesIO(content)) as fetch:
        info = update_service.check_for_updates(force=True)
        assert info and info.is_newer and info.version == "1.5.0"
        if issue == "valid":
            assert info.tarball_name == name
            assert info.sha256 == digest.lower()
            assert update_service.check_for_updates() == info
        else:
            assert info.sha256 is None
        if issue == "untrusted_url":
            fetch.assert_not_called()


@pytest.mark.parametrize(
    ("stage", "newest_is_prerelease"), [(ReleaseStage.ALPHA, True), (ReleaseStage.BETA, False)]
)
def test_preview_selects_highest_published_version_and_isolates_cache(
    update_service, monkeypatch, stage, newest_is_prerelease
):
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", stage)
    preview = DmmUpdateService(current_version="0.1.0", cache_file=update_service.cache_file)
    published = {"draft": False, "published_at": "2026-10-02T00:00:00Z"}
    stable = {**published, "tag_name": "v0.3.0", "prerelease": False}
    highest = {
        **published,
        "tag_name": "v0.10.0",
        "prerelease": newest_is_prerelease,
        "body": "Release notes",
    }
    pages = [
        [
            stable,
            {**highest, "tag_name": "v99.0.0", "draft": True},
            {**highest, "tag_name": "v98.0.0", "published_at": None},
            {**highest, "tag_name": "v97.0.0-not-a-release"},
            *[{**highest, "tag_name": f"v0.1.{patch_number}"} for patch_number in range(6)],
        ],
        [{**highest, "tag_name": "v0.9.0"}, highest],
    ]
    with patch.object(
        updater,
        "_open_release_metadata",
        side_effect=[io.BytesIO(json.dumps(page).encode()) for page in [*pages, stable]],
    ) as fetch:
        release = preview.check_for_updates()
        assert release and release.is_newer
        assert (release.version, release.changelog_markdown) == ("0.10.0", "Release notes")
        assert preview.check_for_updates() == release
        assert fetch.call_count == 2
        assert "/releases?" in fetch.call_args_list[0].args[0].full_url
        assert fetch.call_args_list[1].args[0].full_url.endswith("&page=2")

        stable_release = update_service.check_for_updates()
        assert stable_release and stable_release.version == "0.3.0"
        assert fetch.call_args.args[0].full_url.endswith("/releases/latest")


def test_preview_rejects_wrong_response_shape(tmp_path, monkeypatch):
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", ReleaseStage.ALPHA)
    service = DmmUpdateService(cache_file=tmp_path / "release.json")
    with patch.object(updater, "_open_release_metadata", return_value=io.BytesIO(b"{}")):
        assert service.check_for_updates(force=True) is None
    assert not service.cache_file.exists()


def test_apply_update_git_dirty_tree_fails(
    update_service: DmmUpdateService, tmp_path: Path
) -> None:
    """Test that git update refuses to proceed when working directory is dirty."""
    git_dir = tmp_path / "git_repo"
    (git_dir / ".git").mkdir(parents=True)
    update_service.app_root = git_dir

    release = DmmReleaseInfo(
        version="1.5.0",
        tag_name="v1.5.0",
        release_date="2026-10-02T12:00:00Z",
        changelog_markdown="Notes",
    )

    with patch("subprocess.run") as mock_run:
        # Mock git status --porcelain returning modified files
        mock_run.return_value = MagicMock(returncode=0, stdout=" M src/file.py\n")
        res = update_service.apply_update(release)
        assert res.success is False
        assert "uncommitted local changes" in res.message


def test_default_updater_uses_checkout_root() -> None:
    service = DmmUpdateService()
    assert service.app_root == ROOT
    assert service.detect_install_type() != DmmInstallType.TARBALL


def test_packaged_install_leaves_interpreter_directory_untouched(tmp_path, monkeypatch):
    interpreter = tmp_path / "lib" / "python3"
    module = interpreter / "site-packages/dunamodmanager/core/services/dmm_update_service.py"
    module.parent.mkdir(parents=True)
    module.touch()
    monkeypatch.setattr("dunamodmanager.core.services.dmm_update_service.__file__", str(module))
    service = DmmUpdateService(current_version="1.0")
    release = DmmReleaseInfo("2.0", "v2.0", "", "", tarball_url="https://example.invalid/update")
    with patch.object(updater, "_open_release_asset") as download:
        result = service.apply_update(release)

    assert not result.success
    assert not result.needs_restart
    assert "package manager" in result.message
    download.assert_not_called()
    assert list(interpreter.iterdir()) == [interpreter / "site-packages"]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, timeout=15
    ).stdout.strip()


@pytest.mark.parametrize("local_tag", [False, True])
def test_cli_missing_release_does_not_apply_branch_tip(
    tmp_path, monkeypatch, capsys, local_tag
) -> None:
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    git(upstream, "init", "-b", "main")
    git(upstream, "config", "user.name", "Test Author")
    git(upstream, "config", "user.email", "test@example.invalid")
    (upstream / "app.py").write_text("print('installed version')\n")
    git(upstream, "add", "app.py")
    git(upstream, "commit", "-m", "Installed version")
    checkout = tmp_path / "checkout"
    git(tmp_path, "clone", str(upstream), str(checkout))
    original = git(checkout, "rev-parse", "HEAD")
    assert original == git(upstream, "rev-parse", "HEAD")
    release = DmmReleaseInfo("1.5.0", "v1.5.0", "", "", is_newer=True)
    assert git(upstream, "tag", "--list", release.tag_name) == ""
    if local_tag:
        git(checkout, "tag", release.tag_name)

    with (
        patch.object(DmmUpdateService, "_resolve_app_root", return_value=checkout),
        patch.object(DmmUpdateService, "check_for_updates", return_value=release),
        patch.object(DmmUpdateService, "_refresh_virtualenv") as refresh,
    ):
        exit_code = run(["update", "--json"])

    output = capsys.readouterr()
    result = json.loads(output.out)
    assert exit_code == 1
    assert result["success"] is False
    assert result["error"]["code"] == "update.apply_failed"
    assert result["data"]["applied"] is False
    assert result["data"]["needs_restart"] is False
    assert f"Could not install release {release.tag_name}" in output.err
    refresh.assert_not_called()
    assert git(checkout, "rev-parse", "HEAD") == original
    assert git(checkout, "branch", "--show-current") == "main"
    assert git(checkout, "status", "--porcelain") == ""
    app = subprocess.run(
        ["python3", str(checkout / "app.py")],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert app.stdout.strip() == "installed version"


@pytest.fixture
def tarball_install(update_service):
    app = update_service.app_root
    package = app / "src/dunamodmanager"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("# original\n")
    (app / "pyproject.toml").touch()
    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/bin/python").touch()
    name = "dunamodmanager-v2.0.0.tar.gz"
    url = f"https://github.com/{update_service.repo}/releases/download/v2.0.0/{name}"
    release = DmmReleaseInfo("2.0.0", "v2.0.0", "", "", url, name, "0" * 64)
    return update_service, release


def test_alpha_cli_installs_a_discovered_prerelease(tarball_install, tmp_path, monkeypatch, capsys):
    service, release = tarball_install
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", ReleaseStage.ALPHA)
    monkeypatch.setattr(
        DmmUpdateService, "_resolve_app_root", staticmethod(lambda: service.app_root)
    )
    monkeypatch.setattr(DmmUpdateService, "_refresh_virtualenv", lambda self: None)

    new_source = b"# updated release\n"
    project = f'[project]\nname = "dunamodmanager"\nversion = "{release.version}"\n'
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        for path, content in {
            "pyproject.toml": project.encode(),
            "src/dunamodmanager/__init__.py": new_source,
        }.items():
            entry = tarfile.TarInfo(path)
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))
    checksum = hashlib.sha256(stream.getvalue()).hexdigest()
    stream.seek(0)
    package_name = release.tarball_name
    package_url = release.tarball_url
    metadata = [
        {
            "tag_name": release.tag_name,
            "draft": False,
            "prerelease": True,
            "published_at": "2026-10-02T00:00:00Z",
            "assets": [
                {"name": package_name, "browser_download_url": package_url},
                {"name": f"{package_name}.sha256", "browser_download_url": f"{package_url}.sha256"},
            ],
        }
    ]
    with (
        patch.object(
            updater,
            "_open_release_metadata",
            return_value=io.BytesIO(json.dumps(metadata).encode()),
        ),
        patch.object(
            updater,
            "_open_release_asset",
            side_effect=[io.BytesIO(f"{checksum}  {package_name}\n".encode()), stream],
        ),
    ):
        assert run(["update", "--json"]) == 0

    result = json.loads(capsys.readouterr().out)
    assert result["data"]["applied"] and result["data"]["needs_restart"]
    assert (service.app_root / "src/dunamodmanager/__init__.py").read_bytes() == new_source


@pytest.mark.parametrize(
    "overrides",
    [
        {"sha256": None},
        {"sha256": "g" * 64},
        {"tarball_url": "file:///dev/null"},
        {"tarball_url": "https://example.invalid/update"},
        {
            "tarball_url": "https://github.com/other/project/releases/download/v2.0.0/dunamodmanager-v2.0.0.tar.gz"
        },
        {"tarball_name": "../update.tar.gz"},
        {"tarball_name": "/tmp/update.tar.gz"},
        {"tarball_name": "dir\\update.tar.gz"},
    ],
)
def test_invalid_release_refused_before_download(tarball_install, overrides):
    service, release = tarball_install
    with patch.object(updater, "_open_release_asset") as fetch:
        result = service.apply_update(replace(release, **overrides))
        fetch.assert_not_called()
    assert not result.success and not result.needs_restart
    assert (service.app_root / "src/dunamodmanager/__init__.py").read_text() == "# original\n"
    assert not list(service.app_root.parent.glob("app.backup.*"))


def test_untrusted_cached_download_is_discarded(tarball_install):
    service, release = tarball_install
    modified = replace(release, tarball_url="https://example.invalid/package", is_simulated=True)
    service.cache_file.write_text(json.dumps(asdict(modified)))
    with (
        patch.object(
            updater, "_open_release_metadata", side_effect=urllib.error.URLError("offline")
        ),
        patch.object(updater, "_open_release_asset") as fetch,
    ):
        assert service.check_for_updates() is None
        fetch.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "http://release-assets.githubusercontent.com/a",
        "https://release-assets.githubusercontent.com.example.invalid/a",
        "https://github.com/another/repo/asset",
    ],
)
def test_release_download_refuses_untrusted_redirect_before_following(url):
    request = urllib.request.Request(
        "https://github.com/owner/project/releases/download/v1/release"
    )
    handler = updater._ReleaseRedirectHandler()
    with pytest.raises(ValueError):
        handler.redirect_request(request, None, 302, "Found", {}, url)


@pytest.mark.parametrize(
    "failure", ["checksum", "limit", "symlink", "hardlink", "parent", "fifo", "read_error"]
)
def test_rejected_download_preserves_installed_files(tarball_install, monkeypatch, failure):
    service, release = tarball_install
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        entry = tarfile.TarInfo("../outside" if failure == "parent" else "entry")
        entry.type = {
            "symlink": tarfile.SYMTYPE,
            "hardlink": tarfile.LNKTYPE,
            "fifo": tarfile.FIFOTYPE,
        }.get(failure, tarfile.REGTYPE)
        if entry.islnk() or entry.issym():
            entry.linkname = "other"
        archive.addfile(entry)
    if failure != "checksum":
        release = replace(release, sha256=hashlib.sha256(stream.getvalue()).hexdigest())
    if failure == "limit":
        monkeypatch.setattr(updater, "_DOWNLOAD_LIMIT", 5)
    stream.seek(0)
    with patch.object(
        updater,
        "_open_release_asset",
        return_value=stream,
        side_effect=TimeoutError if failure == "read_error" else None,
    ):
        result = service.apply_update(release)
    assert not result.success and not result.needs_restart
    if failure in {"symlink", "hardlink", "parent", "fifo"}:
        assert "unsafe entry" in result.message
    elif failure == "checksum":
        assert "checksum" in result.message
    elif failure == "limit":
        assert "size limit" in result.message
    assert (service.app_root / "src/dunamodmanager/__init__.py").read_text() == "# original\n"
    assert not list(service.app_root.parent.glob("app.clone.*"))
    assert not list(service.app_root.parent.glob("app.backup.*"))


@pytest.mark.parametrize("case", ["corrupt_gzip", "enospc", "forbidden_git", "forbidden_venv"])
def test_tarball_candidate_rejects_corrupt_gzip_enospc_and_forbidden_entries(
    tarball_install, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Corrupt gzip, ENOSPC writes, and forbidden top-level dirs preserve the existing install."""
    import errno as _errno

    service, release = tarball_install
    if case == "corrupt_gzip":
        payload = b"not valid gzip bytes"
        release = replace(release, sha256=hashlib.sha256(payload).hexdigest())
        stream = io.BytesIO(payload)
        open_cm = patch.object(updater, "_open_release_asset", return_value=stream)
    elif case == "enospc":

        class _EnospcStream(io.BytesIO):
            def read(self, size: int = -1) -> bytes:
                raise OSError(_errno.ENOSPC, "No space left on device")

        open_cm = patch.object(updater, "_open_release_asset", return_value=_EnospcStream())
    else:
        forbidden_root = ".git" if case == "forbidden_git" else ".venv"
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as archive:
            for rel_name, body in (
                ("src/dunamodmanager/__init__.py", b"__version__ = '2.0.0'\n"),
                ("pyproject.toml", b"[project]\nname = 'dunamodmanager'\nversion = '2.0.0'\n"),
                (f"{forbidden_root}/injected.txt", b"bad"),
            ):
                info = tarfile.TarInfo(rel_name)
                info.size = len(body)
                archive.addfile(info, io.BytesIO(body))
        release = replace(release, sha256=hashlib.sha256(stream.getvalue()).hexdigest())
        stream.seek(0)
        open_cm = patch.object(updater, "_open_release_asset", return_value=stream)

    with open_cm:
        result = service.apply_update(release)

    assert not result.success and not result.needs_restart
    assert (service.app_root / "src/dunamodmanager/__init__.py").read_text() == "# original\n"
    assert not list(service.app_root.parent.glob("app.clone.*"))
    assert not list(service.app_root.parent.glob("app.backup.*"))


def test_tarball_update_refuses_busy_lock_before_download(tarball_install):
    service, release = tarball_install
    with service._install_lock(), patch.object(updater, "_open_release_asset") as download:
        result = service.apply_update(release)
    assert not result.success and "already running" in result.message
    download.assert_not_called()


def test_release_redirect_handler_enforces_https_github_asset_hosts():
    import urllib.request

    handler = updater._ReleaseRedirectHandler()
    request = urllib.request.Request(
        "https://github.com/dunarand/dunamodmanager/releases/download/v2.0.0/pkg.tar.gz"
    )
    for allowed in (
        "https://objects.githubusercontent.com/bucket/pkg.tar.gz",
        "https://release-assets.githubusercontent.com/bucket/pkg.tar.gz",
    ):
        redirected = handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, allowed)
        assert redirected is not None and redirected.full_url == allowed

    for rejected in (
        "http://objects.githubusercontent.com/bucket/pkg.tar.gz",
        "https://github.com@evil.example/pkg.tar.gz",
        "https://objects.githubusercontent.com@evil.example/pkg.tar.gz",
        "https://evil.example/pkg.tar.gz",
    ):
        response = io.BytesIO()
        with pytest.raises(ValueError, match="Untrusted release asset redirect"):
            handler.redirect_request(request, response, 302, "Found", {}, rejected)
        assert response.closed


def test_nul_byte_tar_member_is_rejected_as_unsafe_archive(tarball_install):
    service, release = tarball_install
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as archive:
        entry = tarfile.TarInfo("src/good.py")
        archive.addfile(entry, io.BytesIO(b""))
    release = replace(release, sha256=hashlib.sha256(stream.getvalue()).hexdigest())
    stream.seek(0)
    bad_member = tarfile.TarInfo("src/bad\x00.py")
    with (
        patch.object(updater, "_open_release_asset", return_value=stream),
        patch.object(tarfile.TarFile, "__iter__", return_value=iter([bad_member])),
    ):
        result = service.apply_update(release)
    assert not result.success and "unsafe entry" in result.message


def test_read_cache_rejects_non_string_release_metadata(tmp_path):
    cache = tmp_path / "dmm_update_cache.json"
    cache.write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "tag_name": ["v2.0.0"],
                "release_date": "2026-01-01T00:00:00Z",
                "changelog_markdown": "Notes",
            }
        )
    )
    service = DmmUpdateService(app_root=tmp_path, current_version="1.0.0", cache_file=cache)
    assert service._read_cache() is None


def test_apply_update_refuses_downgrade_unless_explicitly_allowed(tarball_install):
    service, _release = tarball_install
    older = DmmReleaseInfo(
        version="0.9.0",
        tag_name="v0.9.0",
        release_date="2026-01-01T00:00:00Z",
        changelog_markdown="Older release",
        is_newer=False,
    )
    with patch.object(updater, "_open_release_asset") as fetch:
        result = service.apply_update(older)
        fetch.assert_not_called()
    assert result.success is False
    assert result.needs_restart is False
    assert "0.9.0" in result.message
    assert (service.app_root / "src/dunamodmanager/__init__.py").read_text() == "# original\n"


def test_prerelease_discovery_accepts_and_orders_prerelease_tags(tmp_path, monkeypatch):
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", ReleaseStage.ALPHA)
    service = DmmUpdateService(
        app_root=tmp_path / "app",
        current_version="0.1.0",
        cache_file=tmp_path / "cache.json",
    )
    entries = [
        {"tag_name": "v0.2.0a1", "draft": False, "prerelease": True, "published_at": "2026-01-01"},
        {
            "tag_name": "v0.2.0-beta.1",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-01-02",
        },
        {"tag_name": "v0.2.0rc1", "draft": False, "prerelease": True, "published_at": "2026-01-03"},
    ]
    with patch.object(
        updater,
        "_open_release_metadata",
        return_value=io.BytesIO(json.dumps(entries).encode()),
    ):
        found = service.check_for_updates(force=True)
    assert found is not None
    assert found.tag_name == "v0.2.0rc1"
    assert found.version == "0.2.0rc1"
    assert found.is_newer is True


def test_prerelease_pagination_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(app_constants, "APP_RELEASE_STAGE", ReleaseStage.BETA)
    service = DmmUpdateService(
        app_root=tmp_path / "app",
        current_version="0.1.0",
        cache_file=tmp_path / "cache.json",
    )
    full_page = [
        {
            "tag_name": f"v0.1.{idx}",
            "draft": False,
            "prerelease": True,
            "published_at": "2026-01-01T00:00:00Z",
        }
        for idx in range(updater._RELEASES_PER_PAGE)
    ]
    calls = 0

    def fake_fetch(_req):
        nonlocal calls
        calls += 1
        return io.BytesIO(json.dumps(full_page).encode())

    with patch.object(updater, "_open_release_metadata", side_effect=fake_fetch):
        selected = service._select_release_metadata()
    assert isinstance(selected, dict)
    assert calls == updater._MAX_RELEASE_PAGES


def test_metadata_redirect_handler_blocks_downgrade_and_foreign_hosts():
    handler = updater._MetadataRedirectHandler()
    request = urllib.request.Request("https://api.github.com/repos/example/project/releases")
    with pytest.raises(ValueError, match="Untrusted release metadata redirect"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "http://evil.example.test/releases.json"
        )
    with pytest.raises(ValueError, match="Untrusted release metadata redirect"):
        handler.redirect_request(
            request, None, 302, "Found", {}, "https://evil.example.test/releases.json"
        )
    redirected = handler.redirect_request(
        request, None, 302, "Found", {}, "https://api.github.com/repositories/123/releases"
    )
    assert redirected is not None
    assert redirected.full_url == "https://api.github.com/repositories/123/releases"


def test_release_digest_accepts_crlf_and_falls_back_to_manifest(update_service):
    name = "dunamodmanager-v1.5.0.tar.gz"
    base = f"https://github.com/{update_service.repo}/releases/download/v1.5.0/"
    digest = "ab" * 32
    assets = {
        f"{name}.sha256": f"{base}{name}.sha256",
        "release-manifest.json": f"{base}release-manifest.json",
    }
    crlf_body = f"{digest}  {name}\r\n".encode("ascii")
    with patch.object(updater, "_open_release_asset", return_value=io.BytesIO(crlf_body)):
        assert update_service._release_digest(assets, "v1.5.0", name) == digest

    manifest_body = json.dumps({"tarball_name": name, "sha256": digest}).encode("utf-8")
    with patch.object(
        updater,
        "_open_release_asset",
        side_effect=[io.BytesIO(b"corrupt sidecar\r\n"), io.BytesIO(manifest_body)],
    ):
        assert update_service._release_digest(assets, "v1.5.0", name) == digest


def test_empty_or_relative_xdg_cache_home_falls_back_to_home_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for raw in ("", "relative/cache"):
        monkeypatch.setenv("XDG_CACHE_HOME", raw)
        service = DmmUpdateService(app_root=tmp_path / "app", current_version="1.0.0")
        assert service.cache_file.is_absolute()
        assert service.cache_file.parent == tmp_path / "home" / ".cache" / "dunamodmanager"


@pytest.mark.parametrize(
    "tamper",
    [
        {"tag_name": "--upload-pack=evil:refs/heads/main", "version": "9.9.9"},
        {"is_simulated": True},
        {"repo": "other/project"},
        {"cached_at": time.time() + 365 * 86400},
        {"cached_at": 1.0},
        {"cached_at": 10**500},
    ],
)
def test_cache_rejects_poisoned_or_expired_entries(update_service, tamper):
    import os

    payload = {
        "repo": update_service.repo,
        "version": "2.0.0",
        "tag_name": "v2.0.0",
        "release_date": "2026-01-01T00:00:00Z",
        "changelog_markdown": "Notes",
        "tarball_url": None,
        "tarball_name": None,
        "sha256": None,
        "is_simulated": False,
        "include_prereleases": False,
        "cached_at": time.time(),
        **tamper,
    }
    update_service.cache_file.write_text(json.dumps(payload), encoding="utf-8")
    future = time.time() + 365 * 86400
    os.utime(update_service.cache_file, (future, future))
    with patch.object(
        updater, "_open_release_metadata", side_effect=urllib.error.URLError("offline")
    ):
        assert update_service.check_for_updates(force=False) is None


def test_clean_feature_branch_is_classified_as_development(tmp_path):
    repo = tmp_path / "clone"
    (repo / ".git").mkdir(parents=True)
    service = DmmUpdateService(app_root=repo, current_version="1.0.0")
    with patch.object(
        service,
        "_run_git",
        side_effect=lambda *args, **kwargs: "feature/my-dev-branch" if "branch" in args else "",
    ):
        assert service.detect_install_type() == DmmInstallType.DEVELOPMENT


def test_git_update_rejects_invalid_tag_and_mismatched_project_version(tmp_path, monkeypatch):
    import os

    for var, value in {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ALLOW_PROTOCOL": "file",
    }.items():
        monkeypatch.setenv(var, value)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))

    upstream = tmp_path / "upstream"
    upstream.mkdir()

    def git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()

    git(upstream, "init", "-b", "main")
    git(upstream, "config", "user.name", "Test User")
    git(upstream, "config", "user.email", "test@example.invalid")
    mod_init = upstream / "src" / "dunamodmanager" / "__init__.py"
    mod_init.parent.mkdir(parents=True)
    mod_init.write_text('version = "0.1.0"\n')
    (upstream / "pyproject.toml").write_text('[project]\nname="dunamodmanager"\nversion="0.1.0"\n')
    git(upstream, "add", ".")
    git(upstream, "commit", "-m", "v0.1.0")
    git(upstream, "tag", "v0.1.0")

    mod_init.write_text('version = "0.2.0"\n')
    (upstream / "pyproject.toml").write_text('[project]\nname="dunamodmanager"\nversion="0.2.0"\n')
    git(upstream, "commit", "-am", "v0.2.0")
    git(upstream, "tag", "v0.9.0")

    clone = tmp_path / "manual-clone"
    git(tmp_path, "clone", "--branch", "main", str(upstream), str(clone))
    git(clone, "reset", "--hard", "v0.1.0")

    service = DmmUpdateService(
        app_root=clone, current_version="0.1.0", cache_file=tmp_path / "cache.json"
    )
    bad_tag = DmmReleaseInfo("0.2.0", "--upload-pack=evil:main", "", "", is_newer=True)
    assert service.apply_update(bad_tag).success is False

    mismatched = DmmReleaseInfo("0.9.0", "v0.9.0", "", "", is_newer=True)
    with patch.object(service, "_refresh_virtualenv") as refresh:
        res = service.apply_update(mismatched)
    assert res.success is False
    refresh.assert_not_called()
    assert git(clone, "branch", "--show-current") == "main"
    assert (clone / "pyproject.toml").read_text(encoding="utf-8").find('version="0.1.0"') != -1


def test_cli_explicit_image_replacement_refreshes_cached_current_version(
    update_service, monkeypatch, capsys
):
    monkeypatch.setenv("DMM_APPIMAGE", "1")
    name = "dunamodmanager-v1.0.0-x86_64.AppImage"
    prefix = f"https://github.com/{update_service.repo}/releases/download/v1.0.0/"
    current = {
        "tag_name": "v1.0.0",
        "assets": [
            {"name": n, "browser_download_url": prefix + n, "size": 10}
            for n in (name, name + ".sha256")
        ],
    }
    with (
        patch.object(updater, "DmmUpdateService", return_value=update_service),
        patch.object(
            update_service,
            "_select_release_metadata",
            side_effect=[current, {"tag_name": "v1.1.0"}],
        ) as fetch,
        patch.object(
            updater,
            "_open_release_asset",
            return_value=io.BytesIO(f"{'a' * 64}  {name}\n".encode()),
        ),
    ):
        assert update_service.check_for_updates().image
        assert update_service.check_for_updates().version == "1.0.0"
        assert fetch.call_count == 1
        # New version has no matching image. Report the release and manual path,
        # instead of falsely reporting that the installed image is up to date.
        assert run(["update", "--replace-appimage", "/missing/portable", "--json"]) == 1
        data = json.loads(capsys.readouterr().out)["data"]
        assert data["version"] == "1.1.0"
        assert data["is_newer"] and not data["applied"]


def test_forced_discovery_bypasses_broken_cache(update_service):
    with (
        patch.object(
            update_service, "_read_cache", side_effect=AssertionError("unexpected cache read")
        ),
        patch.object(
            update_service, "_select_release_metadata", return_value={"tag_name": "v1.1.0"}
        ),
    ):
        assert update_service.check_for_updates(force=True).version == "1.1.0"
