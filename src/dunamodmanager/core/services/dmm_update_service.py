"""Core Duna Mod Manager application update service.

Handles checking for new DMM releases on GitHub, detecting the active installation
environment, and applying in-place updates across Git repositories and release tarballs.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zlib
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from enum import StrEnum
from functools import cached_property
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PureWindowsPath
from typing import Callable
from urllib.parse import urlsplit

from packaging.version import InvalidVersion, Version

from dunamodmanager.core.constants.app import APP_NAME, APP_RELEASE_STAGE, APP_VERSION
from dunamodmanager.core.constants.archive import MAX_ARCHIVE_FILES, MAX_UNCOMPRESSED_SIZE_BYTES
from dunamodmanager.core.constants.network import GITHUB_API_BASE_URL
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.release_stage import PRERELEASE_VERSION_PATTERN, RELEASE_VERSION_PATTERN
from dunamodmanager.core.services import appimage_update as images
from dunamodmanager.core.utils.atomic_io import (
    atomic_write_json,
    atomic_write_text,
    fsync_directory,
)
from dunamodmanager.core.utils.desktop_integration import (
    cleanup_stale_desktop_snapshots,
    refresh_desktop_integration,
)
from dunamodmanager.core.utils.fs import exchange_paths
from dunamodmanager.core.utils.xdg import xdg_cache_home, xdg_data_home

logger = logging.getLogger(__name__)

DEFAULT_REPO = "dunarand/dunamodmanager"
INSTALL_MARKER_NAME = ".dmm_install_marker"
INSTALL_MARKER_VALUE = "dunamodmanager-install-v1"
INSTALL_LOCK_NAME = ".dunamodmanager-install.lock"
SWAP_RECOVERY_NAME = ".dmm_update_recovery.json"
SWAP_PHASE_PRE_SWAP = "pre_swap"
SWAP_PHASE_EXCHANGED_PENDING_BACKUP = "exchanged_pending_backup"
SWAP_PHASE_SWAPPED_PENDING_VERIFY = "swapped_pending_verify"
_UNCOMMITTED_SWAP_PHASES = frozenset(
    {
        None,
        SWAP_PHASE_PRE_SWAP,
        SWAP_PHASE_EXCHANGED_PENDING_BACKUP,
        SWAP_PHASE_SWAPPED_PENDING_VERIFY,
    }
)
_RELEASE_BRANCHES = frozenset({"main", "master"})
_MAX_RETAINED_BACKUPS = 2
_MAX_CACHE_FUTURE_SKEW_SECONDS = 5
_CACHE_TTL_SECONDS = 86400
_EXCHANGE_UNSUPPORTED_ERRNOS = frozenset(
    code
    for code in (
        errno.ENOSYS,
        errno.EINVAL,
        errno.EOPNOTSUPP,
        errno.EXDEV,
        errno.EPERM,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
    )
)


def _exchange_directories(path_a: Path, path_b: Path) -> bool:
    """Atomically exchange two sibling directories via Linux renameat2(RENAME_EXCHANGE).

    Returns True if exchanged, False if the kernel or filesystem does not support it.
    """
    try:
        exchange_paths(path_a, path_b)
    except OSError as exc:
        if exc.errno in _EXCHANGE_UNSUPPORTED_ERRNOS:
            return False
        raise
    return True


MOCK_SIMULATED_VERSION = "0.9.9"

MOCK_SIMULATED_CHANGELOG = """## What's New in Duna Mod Manager v0.9.9

### ✨ Key Features & Enhancements
* **High-Performance Extraction**: Native `7-Zip` integration for ultra-fast archive unpacking.
* **Game Diagnostics Engine**: Automatic health checks and self-healing fixes for staging conflicts.
* **Rich Markdown Changelogs**: Interactive release notes with native styling and clickable links.

### 🐛 Bug Fixes & Stability
* Fixed an issue where rapid profile switching could result in stale symlinks (`#42`).
* Resolved a crash when parsing malformed nested FOMOD instructions (`#58`).
* Ensured background workers always release file locks on unexpected cancellation.

### 🔗 Useful Links
* Full Release Notes: https://github.com/dunarand/dunamodmanager/releases
* Documentation & Wiki: https://github.com/dunarand/dunamodmanager/blob/main/README.md
"""


class DmmInstallType(StrEnum):
    """Execution environment and packaging type of the running DMM instance."""

    GIT_REPO = "git_repo"  # Standard automated installation with .git
    MANUAL_CLONE = "manual_clone"  # Custom user git clone
    TARBALL = "tarball"  # Extracted release tarball (no .git)
    DEVELOPMENT = "development"  # Working tree with uncommitted changes or dev branch
    APPIMAGE = "appimage"  # Mounted or extracted AppImage bundle


@dataclass(frozen=True)
class DmmReleaseInfo:
    """Information regarding an upstream DMM application release."""

    version: str
    tag_name: str
    release_date: str
    changelog_markdown: str
    tarball_url: str | None = None
    tarball_name: str | None = None
    sha256: str | None = None
    is_newer: bool = False
    is_simulated: bool = False
    image: images.ImageAsset | None = None


@dataclass(frozen=True)
class DmmUpdateResult:
    """Outcome of an applied application update."""

    success: bool
    message: str
    needs_restart: bool = False
    previous_version: str = ""
    new_version: str = ""
    restart_digest: str | None = None


_DOWNLOAD_LIMIT = 128 * 1024 * 1024
_RELEASE_METADATA_LIMIT = 1024 * 1024
_RELEASES_PER_PAGE = 10
_MAX_RELEASE_PAGES = 10
_GITHUB_API_HOST = urlsplit(GITHUB_API_BASE_URL).netloc
_RELEASE_TAG = re.compile(rf"v({RELEASE_VERSION_PATTERN})")
_PRERELEASE_TAG = re.compile(rf"v({PRERELEASE_VERSION_PATTERN})")
_DIGEST = re.compile(r"[a-fA-F0-9]{64}")


class _MetadataRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Only follow release metadata redirects within GitHub's HTTPS API host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc != _GITHUB_API_HOST:
            if fp is not None:
                fp.close()
            raise ValueError("Untrusted release metadata redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_release_metadata(request: urllib.request.Request):
    return urllib.request.build_opener(_MetadataRedirectHandler()).open(request, timeout=10)


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Only follow release downloads onto GitHub's HTTPS asset storage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in {
            "release-assets.githubusercontent.com",
            "objects.githubusercontent.com",
        }:
            if fp is not None:
                fp.close()
            raise ValueError("Untrusted release asset redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open_release_asset(url: str):
    return urllib.request.build_opener(_ReleaseRedirectHandler()).open(url, timeout=30)


class _ReleasePackageError(ValueError):
    """A package cannot be installed. The message is suitable for display."""


class _InstallLockBusyError(RuntimeError):
    """Raised when another installer, uninstaller, or updater holds the lock."""


class _DirtyCheckoutError(RuntimeError):
    """Raised when a managed installation has uncommitted local edits."""


class _UpdateVerificationError(RuntimeError):
    """Raised when a swapped managed installation fails post-refresh checks."""


@dataclass(frozen=True)
class _DirIdentity:
    """Device and inode identity of a non-symlink directory."""

    dev: int
    ino: int

    @classmethod
    def from_lstat(cls, path: Path) -> _DirIdentity:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode):
            raise OSError(errno.ENOTDIR, "Expected a non-symlink directory", str(path))
        return cls(dev=st.st_dev, ino=st.st_ino)


@dataclass(frozen=True)
class _ManagedInstallLayout:
    """Validated pre-update identities and desktop integration ownership."""

    parent_dir: Path
    parent_id: _DirIdentity
    app_id: _DirIdentity
    managed: bool


class DmmUpdateService:
    """Coordinates application release checking and automated upgrades."""

    def __init__(
        self,
        app_root: Path | None = None,
        current_version: str | None = None,
        repo: str = DEFAULT_REPO,
        cache_file: Path | None = None,
    ) -> None:
        self.app_root = app_root or self._resolve_app_root()
        if current_version is not None:
            self.current_version = current_version
        self.repo = repo
        self._include_prereleases = APP_RELEASE_STAGE.is_prerelease
        cache_name = (
            "dmm_prerelease_update_cache.json"
            if self._include_prereleases
            else "dmm_update_cache.json"
        )
        self._cache_file = cache_file or (xdg_cache_home() / "dunamodmanager" / cache_name)

    @property
    def cache_file(self) -> Path:
        """Returns the path to the update check cache file."""
        return self._cache_file

    @cached_property
    def current_version(self) -> str:
        """Read the running distribution's version before any update replaces it."""
        try:
            return version(APP_NAME)
        except PackageNotFoundError:
            return APP_VERSION

    @staticmethod
    def _resolve_app_root() -> Path:
        """Locates the root directory of the DMM repository/installation."""
        return Path(__file__).parents[4]

    @staticmethod
    def is_simulation_active() -> bool:
        """Checks if update simulation mode is enabled via environment variable or dev harness."""
        from dunamodmanager.core.dev import dev_harness

        return dev_harness.fake_update_active

    @staticmethod
    def _resolve_data_home() -> Path:
        return xdg_data_home()

    @staticmethod
    def is_appimage() -> bool:
        """Recognize AppImage runtime variables and direct extracted AppRun execution.

        This is a conservative update guard, not validation of an image path.
        """
        return os.environ.get("DMM_APPIMAGE") == "1" or bool(
            os.environ.get("APPIMAGE") or os.environ.get("APPDIR")
        )

    def detect_install_type(self) -> DmmInstallType:
        """Determines how DMM is installed in the local environment."""
        if self.is_appimage():
            return DmmInstallType.APPIMAGE
        git_dir = self.app_root / ".git"
        if not git_dir.exists():
            return DmmInstallType.TARBALL

        changes = self._run_git("status", "--porcelain", "--untracked-files=normal", timeout=5)
        if changes and not self._has_only_install_marker(changes):
            return DmmInstallType.DEVELOPMENT

        branch = self._run_git("branch", "--show-current", timeout=5).strip()
        if branch and branch not in _RELEASE_BRANCHES:
            return DmmInstallType.DEVELOPMENT

        standard_path = self._resolve_data_home() / "dunamodmanager" / "app"
        try:
            if (
                not self.app_root.is_symlink()
                and not standard_path.is_symlink()
                and self.app_root.resolve() == standard_path.resolve()
                and self._has_valid_install_marker()
            ):
                return DmmInstallType.GIT_REPO
        except (OSError, RuntimeError) as e:
            logger.debug("app_root resolve check failed: %s", e)

        return DmmInstallType.MANUAL_CLONE

    def _has_valid_install_marker(self) -> bool:
        marker = self.app_root / INSTALL_MARKER_NAME
        try:
            st = os.lstat(marker)
            if not stat.S_ISREG(st.st_mode):
                return False
            return marker.read_bytes().rstrip(b"\n") == INSTALL_MARKER_VALUE.encode("ascii")
        except OSError:
            return False

    def _has_only_install_marker(self, changes: str) -> bool:
        if changes != f"?? {INSTALL_MARKER_NAME}":
            return False
        return self._has_valid_install_marker()

    def _tag_pattern(self) -> re.Pattern[str]:
        return _PRERELEASE_TAG if self._include_prereleases else _RELEASE_TAG

    @staticmethod
    def _validate_release_tag(tag_name: str, version_str: str | None = None) -> None:
        """Ensure ``tag_name`` is a valid release tag matching ``version_str``."""
        match = _PRERELEASE_TAG.fullmatch(tag_name) if isinstance(tag_name, str) else None
        if match is None:
            raise _UpdateVerificationError(f"Invalid release tag: {tag_name!r}")
        try:
            parsed_tag = Version(match[1])
            if version_str is not None and Version(version_str) != parsed_tag:
                raise _UpdateVerificationError(
                    f"Release tag {tag_name!r} does not match version {version_str!r}"
                )
        except InvalidVersion as err:
            raise _UpdateVerificationError(f"Invalid release tag version: {tag_name!r}") from err

    def check_for_updates(
        self, force: bool = False, simulate: bool = False
    ) -> DmmReleaseInfo | None:
        """Checks upstream GitHub releases to determine if a newer version exists."""
        current_version = self.current_version
        if simulate or self.is_simulation_active():
            logger.info("DMM Update check operating in SIMULATION mode.")
            return DmmReleaseInfo(
                version=MOCK_SIMULATED_VERSION,
                tag_name=f"v{MOCK_SIMULATED_VERSION}",
                release_date="2026-10-02T22:00:00Z",
                changelog_markdown=MOCK_SIMULATED_CHANGELOG,
                tarball_url=f"https://github.com/{self.repo}/releases/download/v{MOCK_SIMULATED_VERSION}/dunamodmanager-v{MOCK_SIMULATED_VERSION}.tar.gz",
                tarball_name=f"dunamodmanager-v{MOCK_SIMULATED_VERSION}.tar.gz",
                sha256="mock_sha256_simulation_only",
                is_newer=True,
                is_simulated=True,
            )

        if os.environ.get("DMM_DEV_CONTAINER") == "1":
            logger.debug("Skipping live application update check in dev container")
            return None

        if not force and (cached := self._read_cache()) is not None:
            logger.debug("Using cached DMM update check results.")
            return cached

        try:
            data = self._select_release_metadata()
            if data is None:
                return None
            if not isinstance(data, dict):
                raise ValueError("Expected a release metadata object")
            tag_name = data.get("tag_name")
            tag_match = (
                self._tag_pattern().fullmatch(tag_name) if isinstance(tag_name, str) else None
            )
            body = data.get("body")
            published_at = data.get("published_at", "")
            release_assets = data.get("assets", [])
            if (
                tag_match is None
                or data.get("draft", False) is not False
                or (not self._include_prereleases and data.get("prerelease", False) is not False)
                or (body is not None and not isinstance(body, str))
                or not isinstance(published_at, str)
                or not isinstance(release_assets, list)
            ):
                raise ValueError("Invalid release metadata fields")
            try:
                Version(tag_match[1])
            except InvalidVersion as err:
                raise ValueError("Invalid release tag version") from err
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            ValueError,
            http.client.HTTPException,
        ) as e:
            logger.warning("Failed to check for DMM application updates: %s", e)
            return None

        version_str = tag_match[1]
        tag_name = tag_match[0]

        assets = {
            a["name"]: a.get("browser_download_url")
            for a in release_assets
            if isinstance(a, dict) and isinstance(a.get("name"), str)
        }
        tarball_name = f"dunamodmanager-v{version_str}.tar.gz"
        appimage = self.is_appimage()
        tarball_url = None if appimage else assets.get(tarball_name)
        sha256 = None
        if tarball_url:
            try:
                self._validate_asset_url(tag_name, tarball_name, tarball_url)
                sha256 = self._release_digest(assets, tag_name, tarball_name)
            except (OSError, ValueError, http.client.HTTPException) as err:
                logger.warning("Could not verify the release package metadata: %s", err)
                tarball_url = None

        is_newer = self._compare_versions(version_str, current_version)

        release = DmmReleaseInfo(
            version=version_str,
            tag_name=tag_name,
            release_date=published_at,
            changelog_markdown=body or "",
            tarball_url=tarball_url,
            tarball_name=tarball_name if tarball_url else None,
            sha256=sha256,
            image=self._image_asset(release_assets, tag_name) if appimage else None,
            is_newer=is_newer,
            is_simulated=False,
        )

        if release.image or (not appimage and (tarball_name not in assets or sha256 is not None)):
            self._write_cache(release)
        return release

    def _image_asset(self, assets: list, tag: str) -> images.ImageAsset | None:
        name = f"dunamodmanager-{tag}-x86_64.AppImage"
        sidecar = f"{name}.sha256"
        matches = [a for a in assets if isinstance(a, dict) and a.get("name") in (name, sidecar)]
        if len(matches) != 2:
            return None
        urls = {item["name"]: item.get("browser_download_url") for item in matches}
        try:
            url = urls.get(name)
            if not isinstance(url, str):
                return None
            self._validate_asset_url(tag, name, url)
            self._validate_asset_url(tag, sidecar, urls.get(sidecar))
            size = next(item.get("size") for item in matches if item["name"] == name)
            if type(size) is not int or not 0 < size <= images.IMAGE_LIMIT:
                return None
            digest = self._release_digest(urls, tag, name)
            if digest:
                return images.ImageAsset(url, size, digest)
        except (OSError, ValueError, http.client.HTTPException) as exc:
            logger.warning("Invalid AppImage release metadata: %s", exc)
        return None

    def _select_release_metadata(self) -> object:
        releases_url = f"{GITHUB_API_BASE_URL}/repos/{self.repo}/releases"
        if not self._include_prereleases:
            return self._fetch_release_metadata(f"{releases_url}/latest")

        # GitHub's listing order need not match version order.
        newest = None
        newest_version = None
        tag_pattern = self._tag_pattern()
        for page in range(1, _MAX_RELEASE_PAGES + 1):
            data = self._fetch_release_metadata(
                f"{releases_url}?per_page={_RELEASES_PER_PAGE}&page={page}"
            )
            if not isinstance(data, list):
                raise ValueError("Expected a list of release metadata")
            for entry in data:
                if not isinstance(entry, dict) or entry.get("draft") is not False:
                    continue
                published = entry.get("published_at")
                tag = entry.get("tag_name")
                if not isinstance(published, str) or not published or not isinstance(tag, str):
                    continue
                match = tag_pattern.fullmatch(tag)
                if match is None:
                    continue
                try:
                    candidate_version = Version(match[1])
                except InvalidVersion:
                    continue
                if newest_version is None or candidate_version > newest_version:
                    newest = entry
                    newest_version = candidate_version
            if len(data) < _RELEASES_PER_PAGE:
                return newest
        return newest

    def _fetch_release_metadata(self, url: str) -> object:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": f"DunaModManager/{self.current_version}",
                "Accept": "application/vnd.github.v3+json",
            },
        )
        with _open_release_metadata(request) as response:
            content = response.read(_RELEASE_METADATA_LIMIT + 1)
        if len(content) > _RELEASE_METADATA_LIMIT:
            raise ValueError("Release metadata exceeds the response size limit")
        return json.loads(content)

    def _validate_asset_url(self, tag: str, name: str, url: object) -> None:
        if not (
            isinstance(tag, str)
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", tag)
            and isinstance(name, str)
            and Path(name).name == name
            and ".." not in name
            and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", name)
            and url == f"https://github.com/{self.repo}/releases/download/{tag}/{name}"
        ):
            raise _ReleasePackageError(translate("app_update.invalid_asset"))

    def _release_digest(self, assets: dict, tag: str, name: str) -> str | None:
        last_error: Exception | None = None
        for metadata in (f"{name}.sha256", "release-manifest.json"):
            if metadata not in assets:
                continue
            try:
                self._validate_asset_url(tag, metadata, assets[metadata])
                with _open_release_asset(assets[metadata]) as response:
                    content = response.read(65537)
                if len(content) > 65536:
                    raise ValueError("Release metadata exceeds size limit")
                if metadata.endswith(".sha256"):
                    digest, separator, filename = (
                        content.decode("ascii").rstrip("\r\n").partition("  ")
                    )
                    if not separator or filename != name:
                        raise ValueError("Unexpected checksum filename")
                else:
                    manifest = json.loads(content)
                    if not isinstance(manifest, dict) or manifest.get("tarball_name") != name:
                        raise ValueError("Unexpected release manifest filename")
                    digest = manifest.get("sha256")
                if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                    raise ValueError("Invalid release checksum")
                return digest.lower()
            except (OSError, ValueError, http.client.HTTPException) as err:
                logger.warning("Release digest source %s failed: %s", metadata, err)
                last_error = err
        if last_error is not None:
            raise last_error
        return None

    def _apply_image(
        self,
        release: DmmReleaseInfo,
        approved: str | None,
        progress: Callable[[str, float], None] | None,
    ) -> DmmUpdateResult:
        previous = self.current_version

        def failure(message: str) -> DmmUpdateResult:
            return DmmUpdateResult(False, message, previous_version=previous)

        if (
            not approved
            or not release.image
            or release.is_simulated
            or self.is_simulation_active()
            or not self._compare_versions(release.version, previous)
            or images.eligible_image() != Path(approved)
        ):
            return failure(
                translate(
                    "app_update.appimage_manual", url=f"https://github.com/{self.repo}/releases"
                )
            )
        try:
            # Cached data can inform a prompt, never authorize executable bytes.
            fresh = self.check_for_updates(force=True)
            if (
                not fresh
                or fresh.is_simulated
                or fresh.tag_name != release.tag_name
                or fresh.version != release.version
                or fresh.image != release.image
            ):
                return failure(translate("app_update.image_changed"))
            with _open_release_asset(release.image.url) as response:
                length = response.headers.get("Content-Length")
                if length is not None and length != str(release.image.size):
                    return failure(translate("app_update.digest_mismatch"))
                outcome = images.replace_image(
                    Path(approved), release.image, response, release.version, progress
                )
        except ValueError as exc:
            return failure(str(exc))
        except subprocess.SubprocessError:
            logger.exception("AppImage version probe failed")
            return failure(translate("app_update.image_probe_failed"))
        except (OSError, http.client.HTTPException) as exc:
            logger.warning("AppImage update failed: %s", exc)
            return failure(translate("app_update.image_failed", error=str(exc)))
        return DmmUpdateResult(
            True,
            translate(
                "app_update.updated_backup" if outcome.durable else "app_update.image_sync_failed",
                version=release.version,
                backup=str(outcome.backup),
            ),
            needs_restart=outcome.durable,
            previous_version=previous,
            new_version=release.version,
            restart_digest=release.image.sha256 if outcome.durable else None,
        )

    def apply_update(
        self,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None = None,
        *,
        allow_downgrade: bool = False,
        approved_image: str | None = None,
    ) -> DmmUpdateResult:
        """Applies an approved release update to the running installation."""
        previous_version = self.current_version
        if self.is_appimage() or approved_image is not None:
            return self._apply_image(release, approved_image, on_progress)
        if release.is_simulated:
            logger.info("Executing simulated DMM update...")
            if on_progress:
                on_progress("Simulating download and package verification...", 0.3)
                on_progress("Simulating virtual environment refresh...", 0.7)
                on_progress("Update completed successfully!", 1.0)
            return DmmUpdateResult(
                success=True,
                message=f"Simulated update to v{release.version} succeeded.",
                needs_restart=True,
                previous_version=previous_version,
                new_version=release.version,
            )

        if not allow_downgrade and not self._compare_versions(release.version, previous_version):
            return DmmUpdateResult(
                success=False,
                message=translate(
                    "app_update.downgrade_blocked",
                    default=(
                        "Cannot install v{target} over v{current}; only newer releases are allowed."
                    ),
                    target=release.version,
                    current=previous_version,
                ),
                previous_version=previous_version,
            )

        try:
            with self._install_lock():
                self.recover_interrupted_swap(cleanup_orphaned_clones=True)
                try:
                    install_type = self.detect_install_type()
                except (subprocess.SubprocessError, OSError) as e:
                    logger.exception(
                        "Could not check working tree: %s", getattr(e, "stderr", None) or e
                    )
                    return DmmUpdateResult(
                        success=False,
                        message=translate("app_update.status_failed"),
                        previous_version=previous_version,
                    )

                if install_type == DmmInstallType.DEVELOPMENT:
                    return DmmUpdateResult(
                        success=False,
                        message=translate("app_update.dirty_checkout"),
                        previous_version=previous_version,
                    )

                if install_type == DmmInstallType.MANUAL_CLONE:
                    return self._apply_git_update_locked(release, on_progress)

                layout = self._validate_install_for_update(install_type)
                return self._apply_staged_update_locked(release, install_type, layout, on_progress)
        except _InstallLockBusyError:
            message = translate("app_update.lock_busy")
        except _DirtyCheckoutError:
            message = translate("app_update.dirty_checkout")
        except _ReleasePackageError as err:
            message = str(err)
        except (OSError, subprocess.SubprocessError) as err:
            logger.exception("Update preflight failed: %s", err)
            message = translate("app_update.git_failed", tag=release.tag_name)
        return DmmUpdateResult(False, message, previous_version=previous_version)

    def _run_git(self, *args: str, timeout: int = 20) -> str:
        return self._run_git_in(self.app_root, *args, timeout=timeout)

    @staticmethod
    def _run_git_in(repo_dir: Path, *args: str, timeout: int = 20) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.stdout.rstrip("\n")

    @contextmanager
    def _install_lock(self) -> Iterator[None]:
        """Acquire the shared installation lock without unlinking its inode."""
        data_home = self._resolve_data_home()
        data_home.mkdir(parents=True, exist_ok=True)
        lock_path = data_home / INSTALL_LOCK_NAME
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(
                    errno.EINVAL, "Refusing an unsafe installation lock path", str(lock_path)
                )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as err:
                raise _InstallLockBusyError("Installation lock is currently held") from err
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    @staticmethod
    def _is_source_tree(root: Path) -> bool:
        return (root / "pyproject.toml").is_file() and (
            root / "src" / APP_NAME / "__init__.py"
        ).is_file()

    def _validate_install_for_update(self, install_type: DmmInstallType) -> _ManagedInstallLayout:
        """Recheck the live installation under the shared installer lock."""
        app_id = _DirIdentity.from_lstat(self.app_root)
        parent_dir = self.app_root.parent.resolve()
        parent_id = _DirIdentity.from_lstat(parent_dir)
        standard_path = self._resolve_data_home() / "dunamodmanager" / "app"
        marked = self._has_valid_install_marker()
        managed = (
            marked
            and not standard_path.is_symlink()
            and self.app_root.resolve() == standard_path.resolve()
        )
        if install_type == DmmInstallType.GIT_REPO:
            _DirIdentity.from_lstat(self.app_root / ".git")
            if not managed or standard_path.is_symlink():
                raise OSError(errno.EACCES, "Refusing to update an unowned installation path")
            changes = self._run_git("status", "--porcelain", "--untracked-files=normal", timeout=5)
            if changes and not self._has_only_install_marker(changes):
                raise _DirtyCheckoutError("Uncommitted local changes detected in working tree")
            branch = self._run_git("branch", "--show-current", timeout=5).strip()
            if branch and branch not in _RELEASE_BRANCHES:
                raise _DirtyCheckoutError("Refusing to overwrite non-release development branch")
        elif os.path.lexists(self.app_root / ".git") or not self._is_source_tree(self.app_root):
            raise _ReleasePackageError(translate("app_update.package_manager_required"))

        venv_path = self.app_root / ".venv"
        _DirIdentity.from_lstat(venv_path)
        if not (venv_path / "bin" / "python").is_file():
            raise FileNotFoundError("Managed installation has no virtual environment interpreter")

        return _ManagedInstallLayout(
            parent_dir=parent_dir,
            parent_id=parent_id,
            app_id=app_id,
            managed=managed,
        )

    @staticmethod
    def _copy_tree_independent(src: Path, dst: Path) -> None:
        """Create an independent copy of a directory tree without hardlink sharing."""
        cp_bin = shutil.which("cp")
        if cp_bin:
            subprocess.run(
                [cp_bin, "-a", "--reflink=auto", "--", str(src), str(dst)],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            return
        shutil.copytree(src, dst, symlinks=True)

    @staticmethod
    def _cleanup_owned_directory(
        target: Path,
        parent_dir: Path,
        parent_id: _DirIdentity,
        expected_id: _DirIdentity,
    ) -> None:
        """Remove an operation-owned directory after rechecking parent and target identity."""
        try:
            live_parent = target.parent.resolve()
            if live_parent != parent_dir or _DirIdentity.from_lstat(live_parent) != parent_id:
                logger.warning(
                    "Skipping cleanup of %s because its parent directory changed", target
                )
                return
            if _DirIdentity.from_lstat(target) != expected_id:
                logger.warning("Skipping cleanup of %s because its identity changed", target)
                return
            shutil.rmtree(target)
        except FileNotFoundError:
            return
        except OSError as err:
            logger.warning("Could not remove temporary directory %s: %s", target, err)

    def _rollback_staged_update(
        self,
        *,
        layout: _ManagedInstallLayout,
        backup_container: Path,
        backup_container_id: _DirIdentity,
        backup_tree: Path,
        backup_tree_id: _DirIdentity,
        candidate_id: _DirIdentity,
        tag_name: str,
    ) -> str | None:
        """Restore the preserved pre-update managed installation tree.

        Returns ``None`` on full restoration, or a user-facing diagnostic message
        describing the remaining state and preserved backup path if rollback fails.
        """
        try:
            live_parent = self.app_root.parent.resolve()
            if (
                live_parent != layout.parent_dir
                or _DirIdentity.from_lstat(live_parent) != layout.parent_id
            ):
                raise OSError(errno.EXDEV, "Installation parent directory changed during update")
            if (
                backup_container.parent.resolve() != layout.parent_dir
                or _DirIdentity.from_lstat(backup_container) != backup_container_id
                or _DirIdentity.from_lstat(backup_tree) != backup_tree_id
            ):
                raise OSError(errno.ENOENT, "Backup directory changed unexpectedly")
        except OSError as err:
            logger.error(
                "Managed update rollback refused due to unexpected directory state: %s", err
            )
            return translate(
                "app_update.rollback_failed_unmanaged_change",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(backup_tree),
            )

        app_root_exists = False
        try:
            live_app_id = _DirIdentity.from_lstat(self.app_root)
            app_root_exists = True
        except FileNotFoundError:
            live_app_id = None
        except OSError as err:
            logger.error(
                "Managed update rollback refused because %s is no longer a directory: %s",
                self.app_root,
                err,
            )
            return translate(
                "app_update.rollback_failed_unmanaged_change",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(backup_tree),
            )

        failed_tree = backup_container / "failed"
        if app_root_exists:
            if live_app_id != candidate_id:
                logger.error(
                    "Managed update rollback refused because %s changed outside this update",
                    self.app_root,
                )
                return translate(
                    "app_update.rollback_failed_unmanaged_change",
                    tag=tag_name,
                    app_root=str(self.app_root),
                    backup=str(backup_tree),
                )
            try:
                os.rename(self.app_root, failed_tree)
            except OSError as err:
                logger.error(
                    "Could not move failed update %s aside during rollback: %s",
                    self.app_root,
                    err,
                )
                return translate(
                    "app_update.rollback_failed_active_incomplete",
                    tag=tag_name,
                    app_root=str(self.app_root),
                    backup=str(backup_tree),
                )

        try:
            os.rename(backup_tree, self.app_root)
            if _DirIdentity.from_lstat(self.app_root) != backup_tree_id:
                raise OSError(errno.EIO, "Restored installation identity mismatch")
            fsync_directory(layout.parent_dir)
            fsync_directory(backup_container)
        except OSError as err:
            logger.error("Could not restore backup %s to %s: %s", backup_tree, self.app_root, err)
            return translate(
                "app_update.rollback_failed_missing_target",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(backup_tree),
            )

        self._cleanup_owned_directory(
            backup_container, layout.parent_dir, layout.parent_id, backup_container_id
        )
        return None

    def _rollback_exchanged_update(
        self,
        *,
        layout: _ManagedInstallLayout,
        candidate_dir: Path,
        candidate_id: _DirIdentity,
        backup_container: Path | None,
        backup_container_id: _DirIdentity | None,
        tag_name: str,
    ) -> str | None:
        """Reverse an ``RENAME_EXCHANGE`` swap whose backup rename never completed."""
        try:
            live_parent = self.app_root.parent.resolve()
            if (
                live_parent != layout.parent_dir
                or _DirIdentity.from_lstat(live_parent) != layout.parent_id
            ):
                raise OSError(errno.EXDEV, "Installation parent directory changed during update")
            if (
                candidate_dir.parent.resolve() != layout.parent_dir
                or _DirIdentity.from_lstat(candidate_dir) != layout.app_id
                or _DirIdentity.from_lstat(self.app_root) != candidate_id
            ):
                raise OSError(errno.ENOENT, "Exchanged installation directories changed")
        except OSError as err:
            logger.error(
                "Exchanged update rollback refused due to unexpected directory state: %s", err
            )
            return translate(
                "app_update.rollback_failed_unmanaged_change",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(candidate_dir),
            )

        try:
            restored = _exchange_directories(candidate_dir, self.app_root)
        except OSError as err:
            logger.error(
                "Could not reverse exchanged directories %s and %s: %s",
                candidate_dir,
                self.app_root,
                err,
            )
            restored = False

        if not restored:
            logger.error(
                "Exchanged update rollback failed; original installation remains at %s",
                candidate_dir,
            )
            return translate(
                "app_update.rollback_failed_active_incomplete",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(candidate_dir),
            )

        try:
            if _DirIdentity.from_lstat(self.app_root) != layout.app_id:
                raise OSError(errno.EIO, "Restored installation identity mismatch")
            fsync_directory(layout.parent_dir)
        except OSError as err:
            logger.error("Could not verify reversed exchange at %s: %s", self.app_root, err)
            return translate(
                "app_update.rollback_failed_unmanaged_change",
                tag=tag_name,
                app_root=str(self.app_root),
                backup=str(candidate_dir),
            )

        if backup_container is not None and backup_container_id is not None:
            try:
                if _DirIdentity.from_lstat(backup_container) == backup_container_id:
                    (backup_container / SWAP_RECOVERY_NAME).unlink(missing_ok=True)
                    backup_container.rmdir()
            except OSError as err:
                logger.warning("Preserving backup directory %s: %s", backup_container, err)

        self._cleanup_owned_directory(
            candidate_dir, layout.parent_dir, layout.parent_id, candidate_id
        )
        return None

    @staticmethod
    def _matches_identity(path: Path, raw_id: object) -> bool:
        if not isinstance(raw_id, dict):
            return False
        try:
            actual = _DirIdentity.from_lstat(path)
        except OSError:
            return False
        return actual.dev == raw_id.get("device") and actual.ino == raw_id.get("inode")

    def _is_owned_backup_container(self, backup_container: Path) -> bool:
        """Return True if ``backup_container`` holds a marked, completed backup."""
        if backup_container.is_symlink() or not backup_container.is_dir():
            return False
        if os.path.lexists(backup_container / SWAP_RECOVERY_NAME):
            return False
        try:
            children = list(backup_container.iterdir())
        except OSError:
            return False
        if not children:
            return False
        # Updater wraps the old tree inside <container>/<app_root.name>.
        inner = backup_container / self.app_root.name
        if any(child.name != self.app_root.name for child in children):
            return False
        if inner.is_symlink() or not inner.is_dir():
            return False
        marker = inner / INSTALL_MARKER_NAME
        try:
            st = os.lstat(marker)
            return stat.S_ISREG(st.st_mode) and marker.read_bytes().rstrip(
                b"\n"
            ) == INSTALL_MARKER_VALUE.encode("ascii")
        except OSError:
            return False

    def _prune_old_backups(self, layout: _ManagedInstallLayout, *, keep: Path) -> None:
        """Retain at most ``_MAX_RETAINED_BACKUPS`` verified completed backup containers."""
        try:
            keep_resolved = keep.resolve()
            candidates: list[tuple[float, str, Path, _DirIdentity]] = []
            for entry in layout.parent_dir.glob(f"{self.app_root.name}.backup.*"):
                if entry.resolve() == keep_resolved:
                    continue
                if not self._is_owned_backup_container(entry):
                    continue
                try:
                    st = os.lstat(entry)
                except OSError:
                    continue
                candidates.append(
                    (st.st_mtime, entry.name, entry, _DirIdentity(dev=st.st_dev, ino=st.st_ino))
                )
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            for _mtime, _name, old_backup, old_id in candidates[_MAX_RETAINED_BACKUPS - 1 :]:
                self._cleanup_owned_directory(
                    old_backup, layout.parent_dir, layout.parent_id, old_id
                )
        except OSError as err:
            logger.warning("Could not prune older application backups: %s", err)

    def _is_owned_orphan_clone(self, clone_dir: Path) -> bool:
        if clone_dir.is_symlink() or not clone_dir.is_dir():
            return False
        marker = clone_dir / INSTALL_MARKER_NAME
        try:
            if marker.is_file() and not marker.is_symlink():
                if marker.read_bytes().rstrip(b"\n") == INSTALL_MARKER_VALUE.encode("ascii"):
                    return True
            if self._is_source_tree(clone_dir):
                pyproject = clone_dir / "pyproject.toml"
                if not pyproject.is_symlink():
                    with pyproject.open("rb") as stream:
                        project = tomllib.load(stream).get("project")
                    return isinstance(project, dict) and project.get("name") == APP_NAME
        except OSError, ValueError:
            return False
        return False

    def _cleanup_orphaned_clones(self, parent_dir: Path, active_prev_inodes: set[int]) -> None:
        parent_id = _DirIdentity.from_lstat(parent_dir)
        prefix = f"{self.app_root.name}.clone."
        for clone_dir in sorted(parent_dir.glob(f"{prefix}*")):
            if clone_dir.is_symlink() or not clone_dir.is_dir():
                continue
            try:
                clone_id = _DirIdentity.from_lstat(clone_dir)
            except OSError:
                continue
            if clone_id.ino in active_prev_inodes:
                continue
            if self._is_owned_orphan_clone(clone_dir):
                self._cleanup_owned_directory(clone_dir, parent_dir, parent_id, clone_id)

    def _finalize_recovery_container(self, backup_container: Path, marker: Path) -> None:
        marker.unlink(missing_ok=True)
        fsync_directory(backup_container)
        try:
            backup_container.rmdir()
        except OSError as err:
            logger.debug("Backup container '%s' not removed: %s", backup_container, err)

    def recover_interrupted_swap(self, *, cleanup_orphaned_clones: bool = False) -> bool:
        """Recover uncommitted staged swaps across pre-swap, exchanged, and swapped states."""
        parent_dir = self.app_root.parent.resolve()
        if not parent_dir.is_dir():
            return False
        expected_root = str(parent_dir / self.app_root.name)
        parent_id = _DirIdentity.from_lstat(parent_dir)
        recovered = False
        rolled_back_managed = False
        active_prev_inodes: set[int] = set()
        clone_prefix = f"{self.app_root.name}.clone."

        for backup_container in sorted(parent_dir.glob(f"{self.app_root.name}.backup.*")):
            if backup_container.is_symlink() or not backup_container.is_dir():
                continue
            marker = backup_container / SWAP_RECOVERY_NAME
            if not marker.is_file() or marker.is_symlink():
                continue
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or data.get("app_root") != expected_root:
                    continue
                if data.get("phase") not in _UNCOMMITTED_SWAP_PHASES:
                    continue
                prev = data.get("previous_install")
                cand = data.get("candidate_install")
                if not isinstance(prev, dict):
                    continue
                raw_backup = data.get("backup_tree")
                backup_tree = (
                    Path(raw_backup) if isinstance(raw_backup, str) and raw_backup else None
                )
                if (
                    backup_tree is not None
                    and backup_tree.parent.resolve() != backup_container.resolve()
                ):
                    continue
                raw_candidate = data.get("candidate_tree")
                candidate_tree = (
                    Path(raw_candidate)
                    if isinstance(raw_candidate, str) and raw_candidate
                    else None
                )
                if candidate_tree is not None and (
                    candidate_tree.parent.resolve() != parent_dir
                    or not candidate_tree.name.startswith(clone_prefix)
                ):
                    candidate_tree = None

                backup_has_prev = backup_tree is not None and self._matches_identity(
                    backup_tree, prev
                )
                candidate_has_prev = candidate_tree is not None and self._matches_identity(
                    candidate_tree, prev
                )
                app_exists = os.path.lexists(self.app_root)
                app_has_prev = app_exists and self._matches_identity(self.app_root, prev)
                app_has_cand = (
                    app_exists
                    and isinstance(cand, dict)
                    and self._matches_identity(self.app_root, cand)
                )

                did_restore = False
                if not app_exists:
                    if backup_has_prev and backup_tree is not None:
                        os.rename(backup_tree, self.app_root)
                        fsync_directory(parent_dir)
                        fsync_directory(backup_container)
                        did_restore = True
                    elif candidate_has_prev and candidate_tree is not None:
                        os.rename(candidate_tree, self.app_root)
                        fsync_directory(parent_dir)
                        did_restore = True
                    else:
                        if isinstance(prev.get("inode"), int):
                            active_prev_inodes.add(prev["inode"])
                        continue
                elif app_has_cand:
                    failed_tree = backup_container / "failed"
                    if backup_has_prev and backup_tree is not None:
                        if os.path.lexists(failed_tree):
                            failed_id = _DirIdentity.from_lstat(failed_tree)
                            self._cleanup_owned_directory(
                                failed_tree,
                                backup_container.resolve(),
                                _DirIdentity.from_lstat(backup_container),
                                failed_id,
                            )
                        os.rename(self.app_root, failed_tree)
                        try:
                            os.rename(backup_tree, self.app_root)
                        except OSError:
                            os.rename(failed_tree, self.app_root)
                            raise
                        fsync_directory(parent_dir)
                        fsync_directory(backup_container)
                        try:
                            failed_id = _DirIdentity.from_lstat(failed_tree)
                            self._cleanup_owned_directory(
                                failed_tree,
                                backup_container.resolve(),
                                _DirIdentity.from_lstat(backup_container),
                                failed_id,
                            )
                        except OSError as err:
                            logger.debug(
                                "Deferred cleanup of failed update tree '%s': %s", failed_tree, err
                            )
                        did_restore = True
                    elif candidate_has_prev and candidate_tree is not None:
                        if _exchange_directories(candidate_tree, self.app_root):
                            fsync_directory(parent_dir)
                            did_restore = True
                        else:
                            if os.path.lexists(failed_tree):
                                failed_id = _DirIdentity.from_lstat(failed_tree)
                                self._cleanup_owned_directory(
                                    failed_tree,
                                    backup_container.resolve(),
                                    _DirIdentity.from_lstat(backup_container),
                                    failed_id,
                                )
                            os.rename(self.app_root, failed_tree)
                            try:
                                os.rename(candidate_tree, self.app_root)
                            except OSError:
                                os.rename(failed_tree, self.app_root)
                                raise
                            fsync_directory(parent_dir)
                            try:
                                failed_id = _DirIdentity.from_lstat(failed_tree)
                                self._cleanup_owned_directory(
                                    failed_tree,
                                    backup_container.resolve(),
                                    _DirIdentity.from_lstat(backup_container),
                                    failed_id,
                                )
                            except OSError as err:
                                logger.debug(
                                    "Deferred cleanup of failed update tree '%s': %s",
                                    failed_tree,
                                    err,
                                )
                            did_restore = True
                    else:
                        if isinstance(prev.get("inode"), int):
                            active_prev_inodes.add(prev["inode"])
                        continue
                elif not app_has_prev:
                    if isinstance(prev.get("inode"), int):
                        active_prev_inodes.add(prev["inode"])
                    continue

                if candidate_tree is not None and isinstance(cand, dict):
                    if self._matches_identity(candidate_tree, cand):
                        cand_dir_id = _DirIdentity(dev=cand["device"], ino=cand["inode"])
                        self._cleanup_owned_directory(
                            candidate_tree, parent_dir, parent_id, cand_dir_id
                        )
                self._finalize_recovery_container(backup_container, marker)
                recovered = True
                if did_restore and self._has_valid_install_marker():
                    rolled_back_managed = True
                logger.warning(
                    "Recovered interrupted application update swap from %s", backup_container
                )
            except (OSError, ValueError) as err:
                logger.warning("Failed replaying update recovery marker %s: %s", marker, err)

        if cleanup_orphaned_clones:
            self._cleanup_orphaned_clones(parent_dir, active_prev_inodes)

        if rolled_back_managed or cleanup_orphaned_clones:
            data_home = self._resolve_data_home()
            stale_removed = cleanup_stale_desktop_snapshots(data_home)
            if rolled_back_managed and stale_removed > 0:
                desktop_template = (
                    self.app_root / "share" / "com.github.dunarand.dunamodmanager.desktop.in"
                )
                if desktop_template.is_file() and not desktop_template.is_symlink():
                    try:
                        with refresh_desktop_integration(self.app_root, data_home):
                            pass
                    except (OSError, ValueError, subprocess.SubprocessError) as err:
                        logger.warning(
                            "Could not re-apply desktop integration after swap recovery: %s", err
                        )
        return recovered

    def _apply_staged_update(
        self,
        release: DmmReleaseInfo,
        install_type: DmmInstallType,
        on_progress: Callable[[str, float], None] | None,
    ) -> DmmUpdateResult:
        try:
            with self._install_lock():
                self.recover_interrupted_swap()
                layout = self._validate_install_for_update(install_type)
                return self._apply_staged_update_locked(release, install_type, layout, on_progress)
        except _InstallLockBusyError:
            message = translate("app_update.lock_busy")
        except _DirtyCheckoutError:
            message = translate("app_update.dirty_checkout")
        except _ReleasePackageError as err:
            message = str(err)
        except (OSError, subprocess.SubprocessError) as err:
            logger.exception("Update preflight failed: %s", err)
            message = translate("app_update.git_failed", tag=release.tag_name)
        return DmmUpdateResult(False, message, previous_version=self.current_version)

    def _apply_staged_update_locked(
        self,
        release: DmmReleaseInfo,
        install_type: DmmInstallType,
        layout: _ManagedInstallLayout,
        on_progress: Callable[[str, float], None] | None,
    ) -> DmmUpdateResult:
        """Prepare a sibling candidate, swap at the final path, and roll back on failure."""
        candidate_dir: Path | None = None
        candidate_id: _DirIdentity | None = None
        candidate_active = False
        exchanged_to_app_root = False
        backup_container: Path | None = None
        backup_container_id: _DirIdentity | None = None
        backup_tree: Path | None = None
        backup_tree_id: _DirIdentity | None = None
        backup_created = False
        committed = False
        unwound = False

        def _unwind() -> str | None:
            nonlocal unwound
            unwound = True
            unwind_error: str | None = None
            if (
                backup_container is not None
                and backup_container_id is not None
                and backup_tree is not None
                and backup_tree_id is not None
                and candidate_id is not None
                and (backup_created or backup_tree.exists())
            ):
                unwind_error = self._rollback_staged_update(
                    layout=layout,
                    backup_container=backup_container,
                    backup_container_id=backup_container_id,
                    backup_tree=backup_tree,
                    backup_tree_id=backup_tree_id,
                    candidate_id=candidate_id,
                    tag_name=release.tag_name,
                )
            elif exchanged_to_app_root and candidate_dir is not None and candidate_id is not None:
                unwind_error = self._rollback_exchanged_update(
                    layout=layout,
                    candidate_dir=candidate_dir,
                    candidate_id=candidate_id,
                    backup_container=backup_container,
                    backup_container_id=backup_container_id,
                    tag_name=release.tag_name,
                )
            elif backup_container is not None and backup_container_id is not None:
                try:
                    if (
                        self.app_root.parent.resolve() == layout.parent_dir
                        and _DirIdentity.from_lstat(layout.parent_dir) == layout.parent_id
                        and _DirIdentity.from_lstat(self.app_root) == layout.app_id
                        and _DirIdentity.from_lstat(backup_container) == backup_container_id
                    ):
                        (backup_container / SWAP_RECOVERY_NAME).unlink(missing_ok=True)
                        backup_container.rmdir()
                except OSError as err:
                    logger.warning("Preserving backup directory %s: %s", backup_container, err)

            if candidate_active and candidate_dir is not None and candidate_id is not None:
                self._cleanup_owned_directory(
                    candidate_dir, layout.parent_dir, layout.parent_id, candidate_id
                )
            return unwind_error

        try:
            candidate_dir = Path(
                tempfile.mkdtemp(prefix=f"{self.app_root.name}.clone.", dir=layout.parent_dir)
            )
            candidate_id = _DirIdentity.from_lstat(candidate_dir)
            candidate_active = True

            selected = None
            if install_type == DmmInstallType.GIT_REPO:
                selected = self._prepare_git_candidate(candidate_dir, release, on_progress)
            else:
                self._prepare_tarball_candidate(candidate_dir, release, on_progress)
            if self._has_valid_install_marker():
                atomic_write_text(candidate_dir / INSTALL_MARKER_NAME, f"{INSTALL_MARKER_VALUE}\n")
            self._copy_tree_independent(self.app_root / ".venv", candidate_dir / ".venv")

            backup_container = Path(
                tempfile.mkdtemp(prefix=f"{self.app_root.name}.backup.", dir=layout.parent_dir)
            )
            backup_container_id = _DirIdentity.from_lstat(backup_container)
            backup_tree = backup_container / self.app_root.name

            if (
                self.app_root.parent.resolve() != layout.parent_dir
                or _DirIdentity.from_lstat(layout.parent_dir) != layout.parent_id
                or _DirIdentity.from_lstat(self.app_root) != layout.app_id
                or _DirIdentity.from_lstat(candidate_dir) != candidate_id
            ):
                raise OSError(errno.EXDEV, "Installation layout changed before swap")

            backup_tree_id = layout.app_id
            recovery_marker = backup_container / SWAP_RECOVERY_NAME
            recovery_payload = {
                "app_root": str(layout.parent_dir / self.app_root.name),
                "backup_tree": str(backup_tree),
                "candidate_tree": str(candidate_dir),
                "previous_install": {"device": layout.app_id.dev, "inode": layout.app_id.ino},
                "candidate_install": {"device": candidate_id.dev, "inode": candidate_id.ino},
                "release": release.tag_name,
                "phase": SWAP_PHASE_PRE_SWAP,
            }
            atomic_write_json(recovery_marker, recovery_payload)
            fsync_directory(layout.parent_dir)

            if _exchange_directories(candidate_dir, self.app_root):
                candidate_active = False
                exchanged_to_app_root = True
                fsync_directory(layout.parent_dir)
                try:
                    recovery_payload["phase"] = SWAP_PHASE_EXCHANGED_PENDING_BACKUP
                    atomic_write_json(recovery_marker, recovery_payload)
                    fsync_directory(backup_container)
                    os.rename(candidate_dir, backup_tree)
                except OSError:
                    if _exchange_directories(candidate_dir, self.app_root):
                        candidate_active = True
                        exchanged_to_app_root = False
                        fsync_directory(layout.parent_dir)
                    raise
                backup_created = True
                recovery_payload["phase"] = SWAP_PHASE_SWAPPED_PENDING_VERIFY
                atomic_write_json(recovery_marker, recovery_payload)
                fsync_directory(backup_container)
                fsync_directory(layout.parent_dir)
            else:
                os.rename(self.app_root, backup_tree)
                backup_created = True
                fsync_directory(backup_container)
                fsync_directory(layout.parent_dir)

                os.rename(candidate_dir, self.app_root)
                candidate_active = False
                exchanged_to_app_root = True
                recovery_payload["phase"] = SWAP_PHASE_SWAPPED_PENDING_VERIFY
                atomic_write_json(recovery_marker, recovery_payload)
                fsync_directory(backup_container)
                fsync_directory(layout.parent_dir)

            if on_progress:
                on_progress(translate("app_update.refreshing_environment"), 0.8)
            self._refresh_virtualenv()

            if _DirIdentity.from_lstat(self.app_root) != candidate_id:
                raise _UpdateVerificationError("Installed candidate directory changed")
            if selected is not None:
                installed = self._run_git("rev-parse", "--verify", "HEAD")
                if installed != selected:
                    raise _UpdateVerificationError(
                        f"Expected release commit {selected} but found {installed}"
                    )
            self._verify_tarball_tree(self.app_root, release)
            venv_dir = self.app_root / ".venv"
            _DirIdentity.from_lstat(venv_dir)
            if layout.managed and not self._has_valid_install_marker():
                raise _UpdateVerificationError("Managed installation marker missing")
            if not (venv_dir / "bin" / "python").is_file():
                raise _UpdateVerificationError("Managed virtual environment interpreter missing")
            with (
                refresh_desktop_integration(self.app_root, self._resolve_data_home())
                if layout.managed
                else nullcontext()
            ):
                committed = True
        except (
            subprocess.SubprocessError,
            OSError,
            ValueError,
            tarfile.TarError,
            EOFError,
            zlib.error,
            http.client.HTTPException,
            _UpdateVerificationError,
        ) as exc:
            logger.exception("Staged update failed: %s", getattr(exc, "stderr", None) or exc)
            rollback_error = _unwind()
            if rollback_error:
                return DmmUpdateResult(
                    success=False,
                    message=rollback_error,
                    previous_version=self.current_version,
                )
            if backup_created or exchanged_to_app_root:
                return DmmUpdateResult(
                    success=False,
                    message=translate("app_update.git_failed_restored", tag=release.tag_name),
                    previous_version=self.current_version,
                )
            return DmmUpdateResult(
                success=False,
                message=str(exc)
                if isinstance(exc, _ReleasePackageError)
                else translate("app_update.git_failed", tag=release.tag_name),
                previous_version=self.current_version,
            )
        finally:
            if not committed and not unwound:
                interrupted_error = _unwind()
                if interrupted_error:
                    logger.error(
                        "Update interrupted and rollback failed: %s",
                        interrupted_error,
                    )

        # As in install.sh, the old checkout can contain ignored files and local Git refs.
        try:
            if (
                recovery_marker.parent.parent.resolve() != layout.parent_dir
                or _DirIdentity.from_lstat(layout.parent_dir) != layout.parent_id
                or _DirIdentity.from_lstat(recovery_marker.parent) != backup_container_id
            ):
                raise OSError(
                    errno.EXDEV, "Backup directory changed before recovery marker cleanup"
                )
            recovery_marker.unlink()
            fsync_directory(recovery_marker.parent)
        except OSError as err:
            logger.warning("Could not clear update recovery marker %s: %s", recovery_marker, err)
        self._prune_old_backups(layout, keep=backup_container)
        message = translate(
            "app_update.updated_backup", version=release.version, backup=str(backup_tree)
        )
        logger.info("%s", message)
        if on_progress:
            on_progress(message, 1.0)

        return DmmUpdateResult(
            success=True,
            message=message,
            needs_restart=True,
            previous_version=self.current_version,
            new_version=release.version,
        )

    def _apply_git_update(
        self,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None = None,
    ) -> DmmUpdateResult:
        """Apply the release while retaining the prior Git checkout for rollback."""
        try:
            with self._install_lock():
                return self._apply_git_update_locked(release, on_progress)
        except _InstallLockBusyError:
            message = translate("app_update.lock_busy")
        except _DirtyCheckoutError:
            message = translate("app_update.dirty_checkout")
        except (subprocess.SubprocessError, OSError, _UpdateVerificationError) as err:
            logger.exception("Git update failed: %s", getattr(err, "stderr", None) or err)
            message = translate("app_update.git_failed", tag=release.tag_name)
        return DmmUpdateResult(False, message, previous_version=self.current_version)

    def _apply_git_update_locked(
        self,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None = None,
    ) -> DmmUpdateResult:
        """Apply a manual-clone Git release update while holding ``_install_lock``."""
        try:
            changes = self._run_git("status", "--porcelain", "--untracked-files=normal", timeout=5)
            if changes and not self._has_only_install_marker(changes):
                raise _DirtyCheckoutError("Uncommitted local changes detected in working tree")
            branch = self._run_git("branch", "--show-current", timeout=5).strip()
            if branch and branch not in _RELEASE_BRANCHES:
                raise _DirtyCheckoutError("Refusing to detach non-release development branch")
            self._checkout_git_release(release, on_progress)
        except _DirtyCheckoutError:
            message = translate("app_update.dirty_checkout")
        except (subprocess.SubprocessError, OSError, _UpdateVerificationError) as err:
            logger.exception("Git update failed: %s", getattr(err, "stderr", None) or err)
            message = translate("app_update.git_failed", tag=release.tag_name)
        else:
            if on_progress:
                on_progress(translate("app_update.complete"), 1.0)
            return DmmUpdateResult(
                success=True,
                message=translate("app_update.updated", version=release.version),
                needs_restart=True,
                previous_version=self.current_version,
                new_version=release.version,
            )
        return DmmUpdateResult(False, message, previous_version=self.current_version)

    def _checkout_git_release(
        self,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None,
    ) -> None:
        self._validate_release_tag(release.tag_name, release.version)
        previous_commit = self._run_git("rev-parse", "--verify", "HEAD")
        previous_branch = self._run_git("branch", "--show-current")
        tag_ref = f"refs/tags/{release.tag_name}"
        if on_progress:
            on_progress(translate("app_update.fetching", tag=release.tag_name), 0.2)
        self._run_git("fetch", "--no-tags", "origin", f"{tag_ref}:{tag_ref}", timeout=30)
        selected = self._run_git("rev-parse", "--verify", f"{tag_ref}^{{commit}}")
        if on_progress:
            on_progress(translate("app_update.checking_out", tag=release.tag_name), 0.5)

        verified = False
        refresh_attempted = False
        try:
            self._run_git("checkout", "--detach", selected)
            self._verify_tarball_tree(self.app_root, release)
            if on_progress:
                on_progress(translate("app_update.refreshing_environment"), 0.8)
            refresh_attempted = True
            self._refresh_virtualenv(allow_system_python=True)
            installed = self._run_git("rev-parse", "--verify", "HEAD")
            if installed != selected:
                raise _UpdateVerificationError(
                    f"Expected release commit {selected} but found {installed}"
                )
            self._verify_tarball_tree(self.app_root, release)
            verified = True
        finally:
            if not verified:
                try:
                    if previous_branch:
                        self._run_git("switch", "--no-guess", "--", previous_branch)
                    else:
                        self._run_git("checkout", "--detach", previous_commit)
                    if self._run_git("rev-parse", "--verify", "HEAD") != previous_commit:
                        raise _UpdateVerificationError("Previous Git commit could not be restored")
                    if refresh_attempted:
                        try:
                            self._refresh_virtualenv(allow_system_python=True)
                        except OSError, subprocess.SubprocessError:
                            logger.exception(
                                "Could not re-synchronize virtual environment after restoring %s",
                                previous_branch or previous_commit,
                            )
                except OSError, subprocess.SubprocessError, _UpdateVerificationError:
                    logger.exception(
                        "Could not restore prior Git checkout %s (%s) at %s",
                        previous_branch or "detached HEAD",
                        previous_commit,
                        self.app_root,
                    )

    def _prepare_git_candidate(
        self,
        candidate_dir: Path,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None,
    ) -> str:
        self._validate_release_tag(release.tag_name, release.version)
        tag_ref = f"refs/tags/{release.tag_name}"
        origin = self._run_git("remote", "get-url", "origin", timeout=10)
        if on_progress:
            on_progress(translate("app_update.fetching", tag=release.tag_name), 0.2)

        subprocess.run(
            [
                "git",
                "clone",
                "--no-hardlinks",
                "--no-tags",
                "--no-checkout",
                str(self.app_root),
                str(candidate_dir),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self._run_git_in(candidate_dir, "remote", "set-url", "origin", origin)
        self._run_git_in(
            candidate_dir, "fetch", "--no-tags", "origin", f"{tag_ref}:{tag_ref}", timeout=30
        )
        selected = self._run_git_in(candidate_dir, "rev-parse", "--verify", f"{tag_ref}^{{commit}}")

        if on_progress:
            on_progress(translate("app_update.checking_out", tag=release.tag_name), 0.5)
        self._run_git_in(candidate_dir, "checkout", "--detach", selected)
        candidate_head = self._run_git_in(candidate_dir, "rev-parse", "--verify", "HEAD")
        if candidate_head != selected:
            raise _UpdateVerificationError(
                f"Expected candidate commit {selected} but found {candidate_head}"
            )
        self._verify_tarball_tree(candidate_dir, release)

        return selected

    @staticmethod
    def _verify_tarball_tree(root: Path, release: DmmReleaseInfo) -> None:
        if not DmmUpdateService._is_source_tree(root):
            raise _UpdateVerificationError("Release is missing its source tree")
        with (root / "pyproject.toml").open("rb") as stream:
            project = tomllib.load(stream).get("project")
        if not isinstance(project, dict) or project.get("name") != APP_NAME:
            raise _UpdateVerificationError(
                "Release project metadata does not match selected version"
            )
        project_version = project.get("version")
        if not isinstance(project_version, str):
            raise _UpdateVerificationError(
                "Release project metadata does not match selected version"
            )
        try:
            matches = Version(project_version) == Version(release.version)
        except InvalidVersion as err:
            raise _UpdateVerificationError(
                "Release project metadata does not match selected version"
            ) from err
        if not matches:
            raise _UpdateVerificationError(
                "Release project metadata does not match selected version"
            )

    def _prepare_tarball_candidate(
        self,
        candidate: Path,
        release: DmmReleaseInfo,
        on_progress: Callable[[str, float], None] | None,
    ) -> None:
        name = release.tarball_name
        url = release.tarball_url
        if not isinstance(name, str) or not name.endswith(".tar.gz") or not url:
            raise _ReleasePackageError(translate("app_update.invalid_asset"))
        self._validate_asset_url(release.tag_name, name, url)
        if not isinstance(release.sha256, str) or not _DIGEST.fullmatch(release.sha256):
            raise _ReleasePackageError(translate("app_update.missing_digest"))
        if on_progress:
            on_progress(translate("app_update.downloading_package"), 0.2)

        with tempfile.TemporaryDirectory(dir=candidate.parent) as temp:
            package = Path(temp) / name
            digest = hashlib.sha256()
            with _open_release_asset(url) as response, package.open("xb") as output:
                while chunk := response.read(256 * 1024):
                    if output.tell() + len(chunk) > _DOWNLOAD_LIMIT:
                        raise _ReleasePackageError(translate("app_update.package_too_large"))
                    output.write(chunk)
                    digest.update(chunk)
            if digest.hexdigest() != release.sha256.lower():
                raise _ReleasePackageError(translate("app_update.digest_mismatch"))

            if on_progress:
                on_progress(translate("app_update.extracting_package"), 0.5)
            extract_dir = Path(temp) / "source"
            extract_dir.mkdir()
            total = 0
            with tarfile.open(package, "r:gz", errorlevel=2) as archive:
                for member_count, member in enumerate(archive, start=1):
                    if "\x00" in member.name:
                        raise _ReleasePackageError(translate("app_update.unsafe_archive"))
                    path = Path(member.name)
                    total += member.size
                    if (
                        (
                            not member.isdir()
                            and member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                        )
                        or member.size < 0
                        or member_count > MAX_ARCHIVE_FILES
                        or total > MAX_UNCOMPRESSED_SIZE_BYTES
                        or path.is_absolute()
                        or PureWindowsPath(member.name).drive
                        or ".." in path.parts
                        or "\\" in member.name
                        or not (extract_dir / path).resolve().is_relative_to(extract_dir)
                    ):
                        raise _ReleasePackageError(translate("app_update.unsafe_archive"))
                    archive.extract(member, extract_dir, filter="data")

            source = extract_dir
            entries = list(source.iterdir())
            if (
                len(entries) == 1
                and entries[0].name == name.removesuffix(".tar.gz")
                and entries[0].is_dir()
            ):
                source = entries[0]
            self._verify_tarball_tree(source, release)
            for item in source.iterdir():
                if item.name in {".git", ".venv", INSTALL_MARKER_NAME}:
                    raise _ReleasePackageError(translate("app_update.unsafe_archive"))
                item.rename(candidate / item.name)

    def _refresh_virtualenv(self, *, allow_system_python: bool = False) -> None:
        """Re-synchronizes virtual environment packages after an update."""
        venv_python = self.app_root / ".venv" / "bin" / "python"
        if not venv_python.is_file():
            if not allow_system_python:
                raise FileNotFoundError(venv_python)
            venv_python = Path(sys.executable)

        # Prefer uv if available, else pip
        if shutil.which("uv"):
            cmd = ["uv", "pip", "install", "-p", str(venv_python), "-e", str(self.app_root)]
        else:
            cmd = [str(venv_python), "-m", "pip", "install", "-e", str(self.app_root)]

        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )

    @staticmethod
    def _compare_versions(upstream: str, local: str) -> bool:
        """Compare semantic/PEP 440 versions; fail closed on invalid version strings."""
        try:
            return Version(upstream) > Version(local)
        except InvalidVersion as e:
            logger.debug(
                "Invalid version string (%s, %s); refusing update comparison: %s",
                upstream,
                local,
                e,
            )
            return False

    def _read_cache(self) -> DmmReleaseInfo | None:
        """Reads cached release information if present and valid."""
        try:
            # Validate freshness and metadata from a single bounded snapshot. The CLI
            # and desktop may replace the same cache during an update check.
            with self._cache_file.open("rb") as stream:
                raw_cache = stream.read(_RELEASE_METADATA_LIMIT + 1)
            if len(raw_cache) > _RELEASE_METADATA_LIMIT:
                return None
            data = json.loads(raw_cache)
            if not isinstance(data, dict) or not all(
                isinstance(data.get(field), str)
                for field in ("version", "tag_name", "release_date", "changelog_markdown")
            ):
                return None
            if data.get("is_simulated") is not False:
                return None
            if data.get("repo") != self.repo:
                return None
            if data.get("include_prereleases", False) is not self._include_prereleases:
                return None
            tag_match = self._tag_pattern().fullmatch(data["tag_name"])
            if tag_match is None or tag_match[1] != data["version"]:
                return None
            Version(data["version"])
            cached_at = data.get("cached_at")
            now = time.time()
            if (
                isinstance(cached_at, bool)
                or not isinstance(cached_at, (int, float))
                or not now - _CACHE_TTL_SECONDS <= cached_at <= now + _MAX_CACHE_FUTURE_SKEW_SECONDS
            ):
                return None
            image = None
            if self.is_appimage():
                raw = data.get("image")
                if not isinstance(raw, dict):
                    return None
                size, digest = raw.get("size"), raw.get("sha256")
                if (
                    type(size) is not int
                    or not 0 < size <= images.IMAGE_LIMIT
                    or not isinstance(digest, str)
                    or not _DIGEST.fullmatch(digest)
                ):
                    return None
                self._validate_asset_url(
                    data["tag_name"],
                    f"dunamodmanager-{data['tag_name']}-x86_64.AppImage",
                    raw.get("url"),
                )
                image = images.ImageAsset(raw["url"], size, digest)
            elif data.get("image") is not None:
                return None
            name = data.get("tarball_name")
            url = data.get("tarball_url")
            if name is not None or url is not None:
                if not isinstance(name, str) or not name.endswith(".tar.gz"):
                    return None
                self._validate_asset_url(data["tag_name"], name, url)
                digest = data.get("sha256")
                if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                    return None
            return DmmReleaseInfo(
                version=data["version"],
                tag_name=data["tag_name"],
                release_date=data["release_date"],
                changelog_markdown=data["changelog_markdown"],
                image=image,
                tarball_url=data.get("tarball_url"),
                tarball_name=data.get("tarball_name"),
                sha256=data.get("sha256"),
                is_newer=self._compare_versions(data["version"], self.current_version),
                is_simulated=False,
            )
        except (ValueError, KeyError, OSError, RecursionError) as e:
            logger.debug("Failed loading update cache: %s", e)
            return None

    def _write_cache(self, release: DmmReleaseInfo) -> None:
        """Persists release metadata to user cache atomically."""
        try:
            self._cache_file.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "repo": self.repo,
                "version": release.version,
                "tag_name": release.tag_name,
                "release_date": release.release_date,
                "changelog_markdown": release.changelog_markdown,
                "image": asdict(release.image) if release.image else None,
                "tarball_url": release.tarball_url,
                "tarball_name": release.tarball_name,
                "sha256": release.sha256,
                "is_simulated": release.is_simulated,
                "include_prereleases": self._include_prereleases,
                "cached_at": time.time(),
            }
            atomic_write_json(self._cache_file, payload, indent=2)
        except OSError as e:
            logger.debug("Failed to write DMM update cache: %s", e)


def recover_interrupted_swap_on_startup() -> bool:
    """Recover an interrupted managed update swap on application startup if markers exist."""
    try:
        data_home = xdg_data_home()
        managed_parent = data_home / "dunamodmanager"
        if not managed_parent.is_dir():
            return False
        has_marker = any(
            (entry / SWAP_RECOVERY_NAME).is_file()
            for entry in managed_parent.glob("app.backup.*")
            if not entry.is_symlink() and entry.is_dir()
        )
        has_clone = any(managed_parent.glob("app.clone.*"))
        if not has_marker and not has_clone:
            return False
        service = DmmUpdateService(app_root=managed_parent / "app")
        with service._install_lock():
            return service.recover_interrupted_swap(cleanup_orphaned_clones=True)
    except _InstallLockBusyError:
        logger.debug("Skipping startup update swap recovery because install lock is busy")
        return False
    except OSError as err:
        logger.warning("Startup update swap recovery failed: %s", err)
        return False
