"""Service for discovering, ingesting, syncing, and updating mods from GitHub."""

from __future__ import annotations

import base64
import copy
import hashlib
import logging
import random
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests

from dunamodmanager.core.api.auth import get_github_token
from dunamodmanager.core.api.transport import retry_after_seconds
from dunamodmanager.core.archive_publication import merge_ingested_metadata
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.app import USER_AGENT
from dunamodmanager.core.constants.archive import (
    COMPOUND_ARCHIVE_EXTENSIONS,
    JAVA_MOD_EXTENSION,
)
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
    GITHUB_API_BASE_URL,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.download_destination import validate_download_destination
from dunamodmanager.core.downloader import GameDownloadInProgressError, downloader
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.image_cache import sanitize_remote_cover_url
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.parser import is_unavailable_mod_description
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.utils.formatting import format_version, parse_iso_timestamp
from dunamodmanager.core.utils.strings import (
    clean_title_for_grouping,
    parse_github_repo_url,
)

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_MAX_RETRY_DELAY = 10.0
_METADATA_CACHE_SIZE = 128
_metadata_cache: OrderedDict[tuple[str, str], tuple[str, Any]] = OrderedDict()
_metadata_cache_lock = threading.Lock()


class GitHubRateLimitError(requests.RequestException):
    """GitHub requires a later retry or has exhausted this request's retry budget."""


@dataclass(frozen=True)
class GitHubReleaseAsset:
    """Represents a downloadable archive asset attached to a GitHub release."""

    asset_id: str
    name: str
    display_name: str
    size_bytes: int
    download_url: str
    uploaded_timestamp: int
    version: str
    tag_name: str
    release_name: str
    is_prerelease: bool = False


@dataclass(frozen=True)
class GitHubRelease:
    """Represents a GitHub release with its tag, name, version, and attached archive assets."""

    release_id: str
    tag_name: str
    name: str
    version: str
    published_at: str
    is_prerelease: bool = False
    assets: list[GitHubReleaseAsset] = field(default_factory=list)
    body: str = ""


@dataclass(frozen=True)
class GitHubRepoSummary:
    """Aggregated repository metadata, release assets, and synthesized update chain."""

    owner: str
    repo: str
    name: str
    author: str
    description: str
    html_url: str
    picture_url: str | None
    latest_version: str
    updated_timestamp: int
    latest_assets: list[GitHubReleaseAsset] = field(default_factory=list)
    all_files: list[dict[str, Any]] = field(default_factory=list)
    file_updates: list[dict[str, Any]] = field(default_factory=list)
    repo_description: str = ""
    releases: list[GitHubRelease] = field(default_factory=list)

    @property
    def provider_mod_id(self) -> str:
        """The complete upstream mod identity, independent of game/library allocation."""
        return f"{self.owner}/{self.repo}"


class GitHubModService:
    """Handles GitHub repository metadata fetching, release asset mapping, and mod ingestion."""

    def __init__(self, db: DatabaseManager, manager: Any = None) -> None:
        self.db = db
        self.manager = manager
        self._session = requests.Session()
        self._request_lock = threading.Lock()

    def close(self) -> None:
        """Release the provider's pooled HTTP connections."""
        with self._request_lock:
            self._session.close()

    @staticmethod
    def _rate_limit_error(response: requests.Response) -> GitHubRateLimitError:
        reset = response.headers.get("X-RateLimit-Reset")
        try:
            reset_time = datetime.fromtimestamp(float(reset or ""), timezone.utc).isoformat()
        except ValueError, OverflowError, OSError:
            reset_time = None
        message = (
            translate("ui.downloads.errors.github_rate_limit_reset", reset=reset_time)
            if reset_time
            else translate("ui.downloads.errors.github_rate_limit")
        )
        return GitHubRateLimitError(message, response=response)

    @staticmethod
    def _retry_delay(value: str | None) -> float | None:
        """Reject long server cooldowns rather than truncating them and retrying early."""
        if value:
            try:
                raw = value.strip()
                if raw.isascii() and raw.isdecimal():
                    delay = float(raw)
                else:
                    retry_at = parsedate_to_datetime(raw)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=timezone.utc)
                    delay = retry_at.timestamp() - time.time()
                if delay > _MAX_RETRY_DELAY:
                    return None
            except ValueError, OverflowError, OSError:
                return None
        return retry_after_seconds(value)

    def _get(self, url: str, *, headers: dict[str, str]) -> requests.Response:
        """Perform a bounded API request; the caller owns the returned response."""
        for attempt in range(_MAX_ATTEMPTS):
            delay = 2.0**attempt + random.uniform(0.0, 1.0)
            try:
                response = self._session.get(
                    url,
                    headers=headers,
                    timeout=(DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC),
                    allow_redirects=False,
                )
            except (
                requests.ConnectionError,
                requests.Timeout,
                requests.exceptions.ChunkedEncodingError,
            ):
                if attempt == _MAX_ATTEMPTS - 1:
                    raise
                time.sleep(delay)
                continue

            limited = response.status_code == 429 or (
                response.status_code == 403
                and (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or "Retry-After" in response.headers
                )
            )
            if limited:
                error = self._rate_limit_error(response)
                retry_after = response.headers.get("Retry-After")
                server_delay = self._retry_delay(retry_after)
                response.close()
                if (
                    response.headers.get("X-RateLimit-Remaining") == "0"
                    or attempt == _MAX_ATTEMPTS - 1
                    or (retry_after is not None and server_delay is None)
                ):
                    raise error
                delay = max(delay, server_delay or 0.0)
            elif response.status_code in (502, 503, 504):
                if attempt == _MAX_ATTEMPTS - 1:
                    try:
                        response.raise_for_status()
                    finally:
                        response.close()
                response.close()
            elif 300 <= response.status_code < 400 and response.status_code != 304:
                response.close()
                raise requests.RequestException(
                    translate("ui.downloads.errors.github_api_redirect"), response=response
                )
            else:
                return response
            time.sleep(delay)
        raise AssertionError("GitHub request retry budget exhausted")

    def _get_metadata(
        self, url: str, headers: dict[str, str], *, required: bool = True
    ) -> tuple[int, Any]:
        """Cache decoded metadata by URL and credentials; never retain live responses."""
        auth_scope = hashlib.sha256(headers.get("Authorization", "").encode()).hexdigest()
        key = (url, auth_scope)
        # Serialize this session, but allow separate update workers to request concurrently.
        with self._request_lock:
            with _metadata_cache_lock:
                cached = _metadata_cache.get(key)
            request_headers = dict(headers)
            if cached is not None:
                request_headers["If-None-Match"] = cached[0]
            response = self._get(url, headers=request_headers)
            try:
                if response.status_code == 304:
                    if cached is None:
                        raise requests.RequestException(
                            translate("ui.downloads.errors.github_cache_missing")
                        )
                    with _metadata_cache_lock:
                        if key in _metadata_cache:
                            _metadata_cache.move_to_end(key)
                    return 200, copy.deepcopy(cached[1])
                if required:
                    response.raise_for_status()
                if response.status_code != 200:
                    return response.status_code, None
                payload = response.json()
                etag = response.headers.get("ETag")
                with _metadata_cache_lock:
                    if etag:
                        _metadata_cache[key] = (etag, copy.deepcopy(payload))
                        _metadata_cache.move_to_end(key)
                        while len(_metadata_cache) > _METADATA_CACHE_SIZE:
                            _metadata_cache.popitem(last=False)
                    else:
                        _metadata_cache.pop(key, None)
                return 200, payload
            finally:
                response.close()

    @staticmethod
    def _build_headers() -> dict[str, str]:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github+json",
        }
        token = get_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @staticmethod
    def _clean_repo_display_name(repo: str) -> str:
        cleaned = re.sub(r"[-_.]+", " ", repo.strip()).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned or repo

    @classmethod
    def build_files_and_releases(
        cls,
        releases: list[dict[str, Any]],
        owner: str,
        repo: str,
    ) -> tuple[
        list[GitHubReleaseAsset],
        list[dict[str, Any]],
        list[dict[str, Any]],
        str,
        int,
        list[GitHubRelease],
    ]:
        """Convert GitHub API releases into assets, files, update chain, and release models."""
        valid_releases = [r for r in releases if isinstance(r, dict) and not r.get("draft", False)]
        if not valid_releases:
            return [], [], [], "1.0", 0, []

        latest_assets: list[GitHubReleaseAsset] = []
        all_files: list[dict[str, Any]] = []
        release_asset_groups: list[list[dict[str, Any]]] = []
        parsed_releases: list[GitHubRelease] = []
        latest_version = "1.0"
        max_timestamp = 0

        for rel_idx, rel in enumerate(valid_releases):
            raw_tag = str(rel.get("tag_name") or "").strip()
            version = format_version(raw_tag) or raw_tag.lstrip("vV") or "1.0"
            rel_name = str(rel.get("name") or raw_tag or version).strip()
            rel_body = str(rel.get("body") or "").strip()
            is_prerelease = bool(rel.get("prerelease", False))

            rel_ts = int(
                parse_iso_timestamp(rel.get("published_at") or rel.get("created_at")) or time.time()
            )
            if rel_ts > max_timestamp:
                max_timestamp = rel_ts

            if rel_idx == 0:
                latest_version = version

            raw_assets = rel.get("assets") or []
            archive_assets: list[dict[str, Any]] = []
            for a in raw_assets:
                if not isinstance(a, dict):
                    continue
                a_name = str(a.get("name") or "").strip()
                if a_name.lower().endswith((*COMPOUND_ARCHIVE_EXTENSIONS, JAVA_MOD_EXTENSION)):
                    archive_assets.append(a)

            # Fallback to tag source zip archive when a release has no binary archive assets
            if not archive_assets and raw_tag:
                rel_id = rel.get("id") or raw_tag
                archive_assets.append(
                    {
                        "id": f"src_{rel_id}",
                        "name": f"{repo}-{version}.zip",
                        "size": 0,
                        "updated_at": rel.get("published_at") or rel.get("created_at"),
                        "browser_download_url": (
                            f"https://github.com/{owner}/{repo}/archive/refs/tags/{raw_tag}.zip"
                        ),
                    }
                )

            current_rel_files: list[dict[str, Any]] = []
            current_rel_assets: list[GitHubReleaseAsset] = []
            for asset in archive_assets:
                asset_id = str(asset.get("id") or "").strip()
                asset_name = str(asset.get("name") or "").strip()
                if not asset_id or not asset_name:
                    continue

                inferred_title, _ = OffsiteModService.parse_archive_name_heuristics(asset_name)
                display_name = inferred_title or cls._clean_repo_display_name(repo)
                size_bytes = int(asset.get("size") or 0)
                size_kb = max(1, size_bytes // 1024) if size_bytes > 0 else 0
                asset_ts = int(
                    parse_iso_timestamp(asset.get("updated_at") or asset.get("created_at"))
                    or rel_ts
                )
                if asset_ts > max_timestamp:
                    max_timestamp = asset_ts

                dl_url = str(asset.get("browser_download_url") or "").strip()

                is_latest_rel = rel_idx == 0
                cat_id = 1 if is_latest_rel else 4
                cat_name = "MAIN" if is_latest_rel else "OLD_VERSION"

                file_entry: dict[str, Any] = {
                    "file_id": asset_id,
                    "name": display_name,
                    "file_name": asset_name,
                    "version": version,
                    "category_id": cat_id,
                    "category_name": cat_name,
                    "original_category": "MAIN",
                    "size_kb": size_kb,
                    "uploaded_timestamp": asset_ts,
                    "description": rel_body[:2000] if rel_body else "",
                    "browser_download_url": dl_url,
                    "tag_name": raw_tag,
                }
                all_files.append(file_entry)
                current_rel_files.append(file_entry)

                asset_obj = GitHubReleaseAsset(
                    asset_id=asset_id,
                    name=asset_name,
                    display_name=display_name,
                    size_bytes=size_bytes,
                    download_url=dl_url,
                    uploaded_timestamp=asset_ts,
                    version=version,
                    tag_name=raw_tag,
                    release_name=rel_name,
                    is_prerelease=is_prerelease,
                )
                current_rel_assets.append(asset_obj)
                if is_latest_rel:
                    latest_assets.append(asset_obj)

            if current_rel_files:
                release_asset_groups.append(current_rel_files)

            parsed_releases.append(
                GitHubRelease(
                    release_id=str(rel.get("id") or raw_tag),
                    tag_name=raw_tag,
                    name=rel_name,
                    version=version,
                    published_at=str(rel.get("published_at") or rel.get("created_at") or ""),
                    is_prerelease=is_prerelease,
                    assets=current_rel_assets,
                    body=rel_body,
                )
            )

        # Synthesize mod_file_updates edges from oldest release to newest release
        file_updates: list[dict[str, Any]] = []
        chronological_groups = list(reversed(release_asset_groups))
        for idx in range(len(chronological_groups) - 1):
            older_group = chronological_groups[idx]
            newer_group = chronological_groups[idx + 1]

            if len(older_group) == 1 and len(newer_group) == 1:
                old_f = older_group[0]
                new_f = newer_group[0]
                file_updates.append(
                    {
                        "old_file_id": old_f["file_id"],
                        "new_file_id": new_f["file_id"],
                        "old_file_name": old_f["file_name"],
                        "new_file_name": new_f["file_name"],
                        "uploaded_timestamp": new_f["uploaded_timestamp"],
                    }
                )
            else:
                for old_f in older_group:
                    old_clean = clean_title_for_grouping(old_f["file_name"])
                    matched_new = next(
                        (
                            nf
                            for nf in newer_group
                            if clean_title_for_grouping(nf["file_name"]) == old_clean
                        ),
                        newer_group[0] if len(newer_group) == 1 else None,
                    )
                    if matched_new:
                        file_updates.append(
                            {
                                "old_file_id": old_f["file_id"],
                                "new_file_id": matched_new["file_id"],
                                "old_file_name": old_f["file_name"],
                                "new_file_name": matched_new["file_name"],
                                "uploaded_timestamp": matched_new["uploaded_timestamp"],
                            }
                        )

        return (
            latest_assets,
            all_files,
            file_updates,
            latest_version,
            max_timestamp,
            parsed_releases,
        )

    def fetch_repo_summary(
        self,
        github_url_or_slug: str,
        include_readme: bool = False,
        *,
        require_releases: bool = False,
    ) -> GitHubRepoSummary:
        """Fetch repository metadata and release history from the GitHub REST API."""
        parsed = parse_github_repo_url(github_url_or_slug)
        if not parsed:
            parts = [
                p.strip() for p in github_url_or_slug.strip().strip("/").split("/") if p.strip()
            ]
            if len(parts) == 2:
                parsed = (parts[0], parts[1].removesuffix(".git"))
        if not parsed:
            raise ValueError(f"Invalid GitHub repository URL: {github_url_or_slug}")

        owner, repo = parsed
        headers = self._build_headers()

        repo_url = f"{GITHUB_API_BASE_URL}/repos/{owner}/{repo}"
        _, repo_data = self._get_metadata(repo_url, headers)

        canon_owner = str(repo_data.get("owner", {}).get("login") or owner).strip()
        canon_repo = str(repo_data.get("name") or repo).strip()

        releases_url = (
            f"{GITHUB_API_BASE_URL}/repos/{canon_owner}/{canon_repo}/releases?per_page=30"
        )
        releases_status, raw_json = self._get_metadata(releases_url, headers, required=False)
        if require_releases and releases_status != 200:
            raise requests.RequestException(
                f"GitHub release lookup failed (HTTP {releases_status})"
            )
        releases_data: list[dict[str, Any]] = []
        if releases_status == 200:
            if isinstance(raw_json, list):
                releases_data = raw_json
            elif require_releases:
                raise ValueError("GitHub release response did not contain a list")

        (
            latest_assets,
            all_files,
            file_updates,
            latest_version,
            max_rel_ts,
            parsed_releases,
        ) = self.build_files_and_releases(releases_data, canon_owner, canon_repo)

        repo_updated_ts = int(
            parse_iso_timestamp(repo_data.get("updated_at") or repo_data.get("pushed_at"))
            or time.time()
        )
        updated_timestamp = max(repo_updated_ts, max_rel_ts)

        short_desc = str(repo_data.get("description") or "").strip()
        latest_rel_body = ""
        if releases_data and isinstance(releases_data[0], dict):
            latest_rel_body = str(releases_data[0].get("body") or "").strip()

        readme_text = ""
        if include_readme or (not short_desc and not latest_rel_body):
            try:
                readme_url = f"{GITHUB_API_BASE_URL}/repos/{canon_owner}/{canon_repo}/readme"
                rm_status, rm_data = self._get_metadata(readme_url, headers, required=False)
                if rm_status == 200:
                    encoded = rm_data.get("content")
                    if encoded and rm_data.get("encoding") == "base64":
                        readme_text = (
                            base64.b64decode(encoded).decode("utf-8", errors="replace").strip()
                        )
            except Exception as e:
                logger.debug(
                    "Optional README fetch failed for %s/%s: %s", canon_owner, canon_repo, e
                )

        description_parts = [p for p in (short_desc, readme_text or latest_rel_body) if p]
        description = "\n\n".join(description_parts)

        picture_url = repo_data.get("owner", {}).get("avatar_url")
        html_url = str(
            repo_data.get("html_url") or f"https://github.com/{canon_owner}/{canon_repo}"
        )
        display_name = self._clean_repo_display_name(canon_repo)

        return GitHubRepoSummary(
            owner=canon_owner,
            repo=canon_repo,
            name=display_name,
            author=canon_owner,
            description=description,
            html_url=html_url,
            picture_url=sanitize_remote_cover_url(picture_url),
            latest_version=latest_version,
            updated_timestamp=updated_timestamp,
            latest_assets=latest_assets,
            all_files=all_files,
            file_updates=file_updates,
            repo_description=short_desc,
            releases=parsed_releases,
        )

    def save_summary_to_db(
        self,
        game_domain: str,
        summary: GitHubRepoSummary,
        custom_name: str | None = None,
        custom_version: str | None = None,
        custom_author: str | None = None,
        custom_description: str | None = None,
        category_id: int | None = None,
        picture_url: str | None = None,
        mod_uid: str | None = None,
    ) -> str:
        """Persist GitHubRepoSummary metadata, release files, update chain, and system tag."""
        identity_service = ProviderIdentityService(self.db)
        identity = identity_service.for_provider(
            ProviderModReference(game_domain, ModSourceType.GITHUB, summary.provider_mod_id),
            mod_uid,
        )
        mod_uid = identity.mod_uid
        existing = self.db.get_mod_metadata(game_domain, mod_uid)
        existing_dict = dict(existing) if existing else {}

        resolved_name = (
            custom_name.strip()
            if custom_name and custom_name.strip()
            else existing_dict.get("name") or summary.name
        )
        resolved_version = (
            custom_version.strip()
            if custom_version and custom_version.strip()
            else summary.latest_version or existing_dict.get("version") or "1.0"
        )
        resolved_author = (
            custom_author.strip()
            if custom_author and custom_author.strip()
            else existing_dict.get("author") or summary.author
        )
        resolved_desc = (
            custom_description.strip()
            if custom_description is not None and custom_description.strip()
            else summary.description or existing_dict.get("description") or ""
        )
        resolved_cat = (
            category_id if category_id is not None else int(existing_dict.get("category_id") or 0)
        )
        resolved_pic = picture_url or existing_dict.get("picture_url") or summary.picture_url

        meta: dict[str, Any] = {
            "name": resolved_name,
            "version": resolved_version,
            "author": resolved_author,
            "description": resolved_desc,
            "picture_url": resolved_pic,
            "category_id": resolved_cat,
            "updated_timestamp": summary.updated_timestamp,
            "contains_adult_content": int(existing_dict.get("contains_adult_content") or 0),
            "custom_url": summary.html_url,
        }
        self.db.save_mod_metadata(game_domain, mod_uid, meta)

        if summary.all_files:
            self.db.save_mod_files(
                game_domain,
                mod_uid,
                summary.all_files,
                summary.file_updates,
            )

        return mod_uid

    def ingest_from_path(
        self,
        game_id: str,
        source_path: Path | str,
        github_url: str,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
        summary: GitHubRepoSummary | None = None,
        mod_uid: str | None = None,
    ) -> str:
        """Ingest a local archive or directory and associate it with a GitHub repository."""
        parsed = parse_github_repo_url(github_url)
        if not parsed:
            raise ValueError(f"Invalid GitHub repository URL: {github_url}")

        owner, repo = parsed
        source = Path(source_path).resolve()
        if not source.exists():
            raise FileNotFoundError(f"Source path does not exist: {source}")

        game_domain = get_game_domain(game_id)
        from dunamodmanager.core import downloader as dl_mod

        dl = getattr(self.manager, "downloader", None) or getattr(dl_mod, "downloader", downloader)
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)
        cfg = getattr(self.manager, "config", None) or config
        download_dir = cfg.get_game_download_dir(game_domain)
        download_dir.mkdir(parents=True, exist_ok=True)

        identity_service = ProviderIdentityService(self.db)
        reference = ProviderModReference(game_domain, ModSourceType.GITHUB, f"{owner}/{repo}")
        mod_uid = identity_service.for_provider(reference, mod_uid).mod_uid
        inferred_name, inferred_ver = OffsiteModService.parse_archive_name_heuristics(source.name)

        if summary is None:
            try:
                summary = self.fetch_repo_summary(github_url, include_readme=True)
            except Exception as e:
                logger.warning(
                    "Could not fetch live GitHub metadata for %s/%s during local ingest, "
                    "using fallback: %s",
                    owner,
                    repo,
                    e,
                )

        matched_fid = None
        if summary is not None:
            matched_fid = next(
                (str(f["file_id"]) for f in summary.all_files if f.get("file_name") == source.name),
                None,
            )
            if not matched_fid and len(summary.latest_assets) == 1:
                matched_fid = summary.latest_assets[0].asset_id
        OffsiteModService(self.db, manager=self.manager).import_archive(
            source, download_dir, game_domain, mod_uid, matched_fid
        )

        if summary is not None:
            mod_uid = self.save_summary_to_db(
                game_domain=game_domain,
                summary=summary,
                custom_name=custom_name,
                custom_version=custom_version or inferred_ver,
                custom_author=author,
                custom_description=description,
                mod_uid=mod_uid,
            )
        else:
            metadata = merge_ingested_metadata(
                self.db,
                game_domain,
                mod_uid,
                {
                    "name": self._clean_repo_display_name(repo) or inferred_name,
                    "version": inferred_ver,
                    "author": owner,
                    "description": "",
                    "picture_url": None,
                    "category_id": 0,
                    "updated_timestamp": int(time.time()),
                    "contains_adult_content": 0,
                    "custom_url": f"https://github.com/{owner}/{repo}",
                },
                name=custom_name,
                version=custom_version,
                author=author,
                description=description,
            )
            self.db.save_mod_metadata(game_domain, mod_uid, metadata)

        return mod_uid

    def check_existing_download(
        self,
        game_id: str,
        mod_uid: str,
        asset_id: str | None = None,
        expected_filename: str | None = None,
        version: str | None = None,
    ) -> str | None:
        """Check if the specific release asset is already downloaded for this mod.

        Returns the existing archive filename if downloaded and on disk, else None.
        Guards against re-downloading the same mod's same file's same version,
        while allowing:
        - Different versions on the same file name (e.g. v2.0 vs v1.0 of mod.zip)
        - Different release assets on the same version (e.g. linux_x64 vs windows_x64)
        """
        game_domain = get_game_domain(game_id)
        cfg = getattr(self.manager, "config", None) or config
        dl_dir = cfg.get_game_download_dir(game_domain)
        from dunamodmanager.core.archive_publication import find_existing_provider_download

        return find_existing_provider_download(
            self.db,
            dl_dir,
            game_domain,
            mod_uid,
            file_id=asset_id,
            expected_filename=expected_filename,
            version=version,
        )

    def download_release_asset(
        self,
        game_id: str,
        github_url: str,
        asset_id: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str:
        """Fetch release metadata and queue an in-app download of the target asset."""
        game_domain = get_game_domain(game_id)
        from dunamodmanager.core import downloader as dl_mod

        dl = getattr(self.manager, "downloader", None) or getattr(dl_mod, "downloader", downloader)
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)
        summary = self.fetch_repo_summary(github_url, include_readme=True)
        if asset_id is None and not summary.all_files:
            raise ValueError(
                f"No downloadable release archives found for {summary.owner}/{summary.repo}"
            )

        if asset_id is None:
            target_file = summary.all_files[0]
        else:
            target_file = next(
                (f for f in summary.all_files if str(f.get("file_id")) == str(asset_id)),
                None,
            )
            if target_file is None:
                raise ValueError(translate("ui.downloads.errors.github_asset_unavailable"))

        download_url = target_file.get("browser_download_url")
        if not isinstance(download_url, str) or not download_url:
            raise ValueError("Selected GitHub release asset has no download URL.")
        validate_download_destination(download_url, ModSourceType.GITHUB)

        resolved_version = (
            custom_version.strip()
            if custom_version and custom_version.strip()
            else target_file.get("version")
        )

        resolved_file_id = str(target_file["file_id"])
        target_version = resolved_version or str(
            target_file.get("version") or summary.latest_version or "1.0"
        )
        expected_filename = str(
            target_file.get("file_name") or f"{summary.repo}-{target_version}.zip"
        )

        reference = ProviderModReference(game_domain, ModSourceType.GITHUB, summary.provider_mod_id)
        mod_uid = ProviderIdentityService(self.db).for_provider(reference).mod_uid
        existing_file = self.check_existing_download(
            game_id=game_id,
            mod_uid=mod_uid,
            asset_id=resolved_file_id,
            expected_filename=expected_filename,
            version=target_version,
        )
        if existing_file:
            logger.info(
                "File %s for GitHub mod %s ('%s', v%s) is already downloaded.",
                resolved_file_id,
                summary.provider_mod_id,
                existing_file,
                target_version,
            )
            if on_error:
                on_error(f"File already downloaded: {existing_file}")
            raise ValueError(f"File already downloaded: {existing_file}")

        mod_uid = self.save_summary_to_db(
            game_domain=game_domain,
            summary=summary,
            custom_name=custom_name,
            custom_version=resolved_version,
        )

        title = custom_name.strip() if custom_name and custom_name.strip() else summary.name

        cfg = getattr(self.manager, "config", None) or config
        from dunamodmanager.core.services.provider_download import queue_provider_download

        queue_provider_download(
            dl,
            db=self.db,
            download_dir=cfg.get_game_download_dir(game_domain),
            game_domain=game_domain,
            mod_uid=mod_uid,
            file_id=resolved_file_id,
            download_url=download_url,
            title=title,
            expected_filename=expected_filename,
            reference=reference,
            is_premium=True,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )
        return mod_uid

    def sync_mod(
        self,
        game_domain: str,
        mod_uid: str,
        existing_meta: dict[str, Any] | None = None,
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]] | None,
        list[dict[str, Any]] | None,
        Exception | None,
    ]:
        """Fetch latest metadata and release update chain for an installed GitHub mod."""
        meta = existing_meta or (
            dict(row) if (row := self.db.get_mod_metadata(game_domain, mod_uid)) else None
        )
        try:
            identity = ProviderIdentityService(self.db).require(
                game_domain, mod_uid, ModSourceType.GITHUB
            )
            owner, repo = str(identity.provider_mod_id).split("/")
            summary = self.fetch_repo_summary(
                f"https://github.com/{owner}/{repo}", require_releases=True
            )
            ProviderIdentityService(self.db).for_provider(
                ProviderModReference(game_domain, ModSourceType.GITHUB, summary.provider_mod_id),
                mod_uid,
            )
            updated_meta: dict[str, Any] = {
                "name": (meta.get("name") if meta and meta.get("name") else None) or summary.name,
                "version": (
                    summary.latest_version
                    if (summary.releases or summary.all_files)
                    else (
                        (meta.get("version") if meta and meta.get("version") else None)
                        or summary.latest_version
                    )
                ),
                "author": (meta.get("author") if meta and meta.get("author") else None)
                or summary.author,
                "description": (
                    meta.get("description")
                    if meta
                    and meta.get("description")
                    and not is_unavailable_mod_description(meta.get("description"))
                    else summary.description
                ),
                "picture_url": (
                    meta.get("picture_url")
                    if meta and meta.get("picture_url")
                    else summary.picture_url
                ),
                "category_id": int(meta.get("category_id") or 0) if meta else 0,
                "updated_timestamp": summary.updated_timestamp,
                "contains_adult_content": int(meta.get("contains_adult_content") or 0)
                if meta
                else 0,
                "custom_url": summary.html_url,
            }
            return updated_meta, summary.all_files, summary.file_updates, None
        except Exception as err:
            logger.debug("GitHub sync failed for %s: %s", mod_uid, err)
            return None, None, None, err
