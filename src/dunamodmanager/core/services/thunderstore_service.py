"""Service for discovering, ingesting, syncing, and updating mods from Thunderstore."""

from __future__ import annotations

import email.utils
import gzip
import json
import logging
import random
import re
import threading
import time
import zipfile
import zlib
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from dunamodmanager.core.api.transport import RateLimitError, retry_after_seconds
from dunamodmanager.core.archive_publication import (
    import_archive_to_downloads,
    merge_ingested_metadata,
    parse_archive_name_heuristics,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.app import USER_AGENT
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
    THUNDERSTORE_API_BASE_URL,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.download_destination import validate_download_destination
from dunamodmanager.core.downloader import GameDownloadInProgressError, downloader
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.image_cache import sanitize_remote_cover_url
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.parser import is_unavailable_mod_description
from dunamodmanager.core.services.logging.sanitizing import sanitize_text
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.utils.formatting import format_version, parse_iso_timestamp
from dunamodmanager.core.utils.fs import atomic_write_bytes
from dunamodmanager.core.utils.strings import (
    parse_thunderstore_package_url,
)
from dunamodmanager.core.utils.version import parse_version

logger = logging.getLogger(__name__)

SYSTEM_TAG_DEPRECATED: str = "system_deprecated"
SYSTEM_TAG_ADULT: str = "system_adult"

THUNDERSTORE_CATEGORY_OFFSET: int = 10000
THUNDERSTORE_BULK_SYNC_THRESHOLD: int = 15

_DEPENDENCY_STRING_REGEX = re.compile(
    r"^(?P<namespace>[a-zA-Z0-9_]+)-(?P<name>[a-zA-Z0-9_]+?)(?:-(?P<version>\d+\.\d+\.\d+[a-zA-Z0-9._\-]*))?$"
)
_MAX_MANIFEST_BYTES: int = 1024 * 1024  # 1 MiB
_MAX_ICON_BYTES: int = 10 * 1024 * 1024  # 10 MiB


@dataclass(frozen=True)
class ThunderstoreVersion:
    """Represents a single versioned package artifact on Thunderstore."""

    version_number: str
    full_name: str
    description: str
    icon: str | None
    dependencies: list[str] = field(default_factory=list)
    download_url: str = ""
    downloads: int = 0
    date_created: str = ""
    uploaded_timestamp: int = 0
    website_url: str = ""
    file_size: int = 0
    is_active: bool = True
    changelog: str = ""


@dataclass(frozen=True)
class ThunderstorePackageSummary:
    """Aggregated Thunderstore package metadata, versions, update chain, and dependencies."""

    namespace: str
    name: str
    full_name: str
    display_name: str
    author: str
    description: str
    short_description: str
    package_url: str
    website_url: str
    donation_link: str | None
    picture_url: str | None
    community: str | None
    categories: list[str] = field(default_factory=list)
    has_nsfw_content: bool = False
    is_deprecated: bool = False
    is_pinned: bool = False
    rating_score: int = 0
    total_downloads: int = 0
    latest_version: str = "1.0.0"
    updated_timestamp: int = 0
    versions: list[ThunderstoreVersion] = field(default_factory=list)
    all_files: list[dict[str, Any]] = field(default_factory=list)
    file_updates: list[dict[str, Any]] = field(default_factory=list)
    requirements: list[dict[str, Any]] = field(default_factory=list)
    listed_communities: tuple[str, ...] = ()
    readme_complete: bool = True

    @property
    def provider_mod_id(self) -> str:
        """The complete upstream mod identity, independent of game/library allocation."""
        return f"{self.namespace}/{self.name}"


class ThunderstoreModService:
    """Handles Thunderstore package metadata fetching, dependency mapping, and mod ingestion."""

    def __init__(self, db: DatabaseManager, manager: Any = None) -> None:
        self.db = db
        self.manager = manager
        self._session_lock = threading.Lock()
        self._idle_sessions: list[requests.Session] = []
        self._closed = False
        self._rate_limit_lock = threading.Lock()
        self._tokens: float = 10.0
        self._last_token_time: float = time.monotonic()
        self._cooldown_until: float = 0.0
        self._index_lock = threading.Lock()
        self._parsed_indexes: OrderedDict[
            Path, tuple[int, int, dict[str, dict[str, Any]], str | None]
        ] = OrderedDict()

    def close(self) -> None:
        """Release the provider's pooled HTTP connections and parsed community indexes."""
        with self._session_lock:
            self._closed = True
            sessions, self._idle_sessions = self._idle_sessions, []
        for session in sessions:
            session.close()
        with self._index_lock:
            self._parsed_indexes.clear()

    @staticmethod
    def _close_response(response: Any) -> None:
        close_fn = getattr(response, "close", None)
        if callable(close_fn):
            close_fn()

    def _pace_request(self) -> None:
        """Apply token-bucket pacing so burst lookups do not flood Thunderstore endpoints."""
        fill_rate = 10.0
        capacity = 10.0
        sleep_needed = 0.0
        with self._rate_limit_lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last_token_time)
            self._last_token_time = now
            self._tokens = min(capacity, self._tokens + elapsed * fill_rate)
            self._tokens -= 1.0
            if self._tokens < 0.0:
                sleep_needed = -self._tokens / fill_rate
        if sleep_needed > 0.0:
            time.sleep(sleep_needed)

    def _get(self, url: str, **kwargs: Any) -> requests.Response:
        kwargs["allow_redirects"] = False
        max_retries = 3
        with self._session_lock:
            if self._closed:
                raise RuntimeError("Thunderstore service is closed")
            session = self._idle_sessions.pop() if self._idle_sessions else requests.Session()
        try:
            attempt = 0
            while True:
                with self._session_lock:
                    if self._closed:
                        raise RuntimeError("Thunderstore service is closed")
                with self._rate_limit_lock:
                    if time.monotonic() < self._cooldown_until:
                        raise RateLimitError("Thunderstore API cooldown is active")
                self._pace_request()
                with self._rate_limit_lock:
                    if time.monotonic() < self._cooldown_until:
                        raise RateLimitError("Thunderstore API cooldown is active")
                can_retry = attempt < max_retries
                try:
                    response = session.get(url, **kwargs)
                except (
                    requests.ConnectionError,
                    requests.Timeout,
                    requests.exceptions.ChunkedEncodingError,
                ) as error:
                    if not can_retry:
                        raise
                    logger.warning("Transient Thunderstore network error: %s", error)
                    delay = None
                else:
                    status = response.status_code
                    if 300 <= status < 400 and status != 304:
                        self._close_response(response)
                        raise requests.HTTPError(
                            f"Thunderstore API returned an unexpected redirect (HTTP {status})",
                            response=response,
                        )
                    if status in (429, 502, 503, 504):
                        headers = getattr(response, "headers", None)
                        retry_after_hdr = (
                            headers.get("Retry-After") if isinstance(headers, Mapping) else None
                        )
                        delay = retry_after_seconds(retry_after_hdr)
                        if delay is not None:
                            with self._rate_limit_lock:
                                self._cooldown_until = max(
                                    self._cooldown_until, time.monotonic() + delay
                                )
                        self._close_response(response)
                        if not can_retry or (delay is not None and delay > 60):
                            if status == 429 or (delay is not None and delay > 60):
                                raise RateLimitError(
                                    f"Thunderstore API request deferred (HTTP {status})"
                                )
                            raise requests.HTTPError(
                                f"Thunderstore API request failed after retries (HTTP {status})",
                                response=response,
                            )
                    else:
                        return response

                if delay is None:
                    delay = (2**attempt) + random.uniform(0, 1)
                with self._session_lock:
                    if self._closed:
                        raise RuntimeError("Thunderstore service is closed")
                logger.warning("Retrying Thunderstore API request in %.2fs", delay)
                time.sleep(delay)
                attempt += 1
        finally:
            with self._session_lock:
                closed = self._closed
                if not closed:
                    self._idle_sessions.append(session)
            if closed:
                session.close()

    def _get_dev_delegate(self) -> Any:
        try:
            from dunamodmanager.core.dev import dev_harness

            if dev_harness.fake_api:
                return dev_harness.get_fake_thunderstore_client()
        except Exception as e:
            logger.debug("Failed checking dev delegate: %s", e)
        return None

    @staticmethod
    def _build_headers() -> dict[str, str]:
        return {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }

    @staticmethod
    def _decode_json_or_gzip(resp: Any) -> Any:
        """Decode JSON payload from an HTTP response that may be raw gzip-compressed bytes."""
        raw_content = getattr(resp, "content", None)
        if isinstance(raw_content, (bytes, bytearray)) and raw_content:
            data_bytes = bytes(raw_content)
            if data_bytes.startswith(b"\x1f\x8b"):
                data_bytes = gzip.decompress(data_bytes)
            return json.loads(data_bytes.decode("utf-8-sig", errors="replace"))
        return resp.json()

    @staticmethod
    def clean_package_display_name(name: str) -> str:
        """Convert a Thunderstore package name (e.g. 'BepInExPack_Valheim') into a clean title."""
        cleaned = re.sub(r"[-_.]+", " ", name.strip()).strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned or name

    @staticmethod
    def compute_category_id(category_name: str) -> int:
        """Compute a deterministic category ID >= 10000 for a Thunderstore category name."""
        norm = category_name.strip().lower().encode("utf-8")
        return THUNDERSTORE_CATEGORY_OFFSET + (zlib.crc32(norm) % 9000)

    @classmethod
    def parse_dependency_string(
        cls,
        dep_str: str | None,
        community: str | None = None,
    ) -> dict[str, Any] | None:
        """Parse a Thunderstore dependency string ('Namespace-Package-1.2.0') into a req dict."""
        if not dep_str:
            return None
        cleaned = dep_str.strip()
        if not cleaned:
            return None

        match = _DEPENDENCY_STRING_REGEX.match(cleaned)
        if match:
            dep_ns = match.group("namespace").strip()
            dep_name = match.group("name").strip()
            raw_ver = (match.group("version") or "").strip()
        else:
            parts = [p.strip() for p in cleaned.split("-") if p.strip()]
            if len(parts) < 2:
                return None
            dep_ns = parts[0]
            if len(parts) >= 3 and re.match(r"^\d+\.\d+", parts[-1]):
                raw_ver = parts[-1]
                dep_name = "-".join(parts[1:-1])
            else:
                raw_ver = ""
                dep_name = "-".join(parts[1:])

        if not dep_ns or not dep_name:
            return None

        dep_ver = format_version(raw_ver) if raw_ver else ""
        provider_mod_id = f"{dep_ns}/{dep_name}"
        req_mod_name = cls.clean_package_display_name(dep_name)
        notes = f"Requires v{dep_ver} or newer" if dep_ver else ""
        if community:
            url = f"{THUNDERSTORE_API_BASE_URL}/c/{community}/p/{dep_ns}/{dep_name}/"
        else:
            url = f"{THUNDERSTORE_API_BASE_URL}/package/{dep_ns}/{dep_name}/"

        return {
            "provider_mod_id": provider_mod_id,
            "source": ModSourceType.THUNDERSTORE,
            "req_mod_name": req_mod_name,
            "notes": notes,
            "url": url,
            "is_external": False,
            "namespace": dep_ns,
            "package_name": dep_name,
            "version": dep_ver,
        }

    @classmethod
    def build_requirements(
        cls,
        dependencies: Sequence[str],
        community: str | None = None,
        self_provider_mod_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Convert a list of Thunderstore dependency strings into deduplicated mod_requirements."""
        seen: set[str] = set()
        requirements: list[dict[str, Any]] = []
        for dep_raw in dependencies:
            parsed = cls.parse_dependency_string(dep_raw, community=community)
            if not parsed:
                continue
            req_id = parsed["provider_mod_id"]
            if self_provider_mod_id and req_id == self_provider_mod_id:
                continue
            if req_id in seen:
                continue
            seen.add(req_id)
            requirements.append(parsed)
        return requirements

    @classmethod
    def build_files_and_versions(
        cls,
        versions_data: Sequence[dict[str, Any]],
        namespace: str,
        name: str,
    ) -> tuple[
        list[ThunderstoreVersion],
        list[dict[str, Any]],
        list[dict[str, Any]],
        str,
        int,
    ]:
        """Convert Thunderstore version payloads into versions, mod_files, and update chain."""
        valid_versions = [
            v
            for v in versions_data
            if isinstance(v, dict) and str(v.get("version_number") or "").strip()
        ]
        if not valid_versions:
            return [], [], [], "1.0.0", 0

        has_active = any(bool(v.get("is_active", True)) for v in valid_versions)

        def _version_sort_key(ver_dict: dict[str, Any]) -> tuple[int, tuple[Any, ...], int]:
            is_act = 1 if bool(ver_dict.get("is_active", True)) else 0
            ver_num = format_version(str(ver_dict["version_number"]))
            ver_ts = int(parse_iso_timestamp(str(ver_dict.get("date_created") or "")) or 0)
            return (is_act, parse_version(ver_num), ver_ts)

        valid_versions = sorted(valid_versions, key=_version_sort_key, reverse=True)

        display_name = cls.clean_package_display_name(name)
        parsed_versions: list[ThunderstoreVersion] = []
        all_files: list[dict[str, Any]] = []
        active_chain_files: list[dict[str, Any]] = []
        seen_file_ids: set[str] = set()
        latest_version = "1.0.0"
        max_timestamp = 0

        for ver_dict in valid_versions:
            ver_num = format_version(str(ver_dict["version_number"]))
            file_id = f"ts_{namespace}_{name}_{ver_num}"
            fid_key = file_id.casefold()
            if fid_key in seen_file_ids:
                continue
            seen_file_ids.add(fid_key)

            date_created = str(ver_dict.get("date_created") or "")
            ver_ts = int(parse_iso_timestamp(date_created) or time.time())
            if ver_ts > max_timestamp:
                max_timestamp = ver_ts

            file_size = int(ver_dict.get("file_size") or 0)
            size_kb = max(1, file_size // 1024) if file_size > 0 else 0
            dl_url = str(
                ver_dict.get("download_url")
                or f"{THUNDERSTORE_API_BASE_URL}/package/download/{namespace}/{name}/{ver_num}/"
            ).strip()
            desc = str(ver_dict.get("description") or "").strip()
            changelog = str(ver_dict.get("changelog") or "").strip()
            icon = ver_dict.get("icon")
            raw_deps = ver_dict.get("dependencies") or []
            deps = [str(d).strip() for d in raw_deps if str(d).strip()]
            full_name = str(ver_dict.get("full_name") or f"{namespace}-{name}-{ver_num}").strip()
            website_url = str(ver_dict.get("website_url") or "").strip()
            downloads = max(0, int(ver_dict.get("downloads") or 0))
            is_active = bool(ver_dict.get("is_active", True))

            is_latest = len(all_files) == 0
            if is_latest:
                latest_version = ver_num
            cat_id = 1 if is_latest else 4
            cat_name = "MAIN" if is_latest else "OLD_VERSION"
            file_name = f"{namespace}-{name}-{ver_num}.zip"

            file_entry: dict[str, Any] = {
                "file_id": file_id,
                "name": display_name,
                "file_name": file_name,
                "version": ver_num,
                "category_id": cat_id,
                "category_name": cat_name,
                "original_category": "MAIN",
                "size_kb": size_kb,
                "uploaded_timestamp": ver_ts,
                "description": (changelog or desc)[:2000],
                "browser_download_url": dl_url,
                "tag_name": ver_num,
            }
            if "file_size" not in ver_dict:
                file_entry.pop("size_kb")
            all_files.append(file_entry)
            if not has_active or is_active:
                active_chain_files.append(file_entry)

            parsed_versions.append(
                ThunderstoreVersion(
                    version_number=ver_num,
                    full_name=full_name,
                    description=desc,
                    icon=str(icon) if icon else None,
                    dependencies=deps,
                    download_url=dl_url,
                    downloads=downloads,
                    date_created=date_created,
                    uploaded_timestamp=ver_ts,
                    website_url=website_url,
                    file_size=file_size,
                    is_active=is_active,
                    changelog=changelog,
                )
            )

        # Synthesize acyclic mod_file_updates edges from oldest active version to newest
        file_updates: list[dict[str, Any]] = []
        chronological_files = list(reversed(active_chain_files))
        for idx in range(len(chronological_files) - 1):
            old_f = chronological_files[idx]
            new_f = chronological_files[idx + 1]
            if str(old_f["file_id"]).casefold() != str(new_f["file_id"]).casefold():
                file_updates.append(
                    {
                        "old_file_id": old_f["file_id"],
                        "new_file_id": new_f["file_id"],
                        "old_file_name": old_f["file_name"],
                        "new_file_name": new_f["file_name"],
                        "uploaded_timestamp": new_f["uploaded_timestamp"],
                    }
                )

        return (
            parsed_versions,
            all_files,
            file_updates,
            latest_version,
            max_timestamp,
        )

    def _fetch_version_changelog(self, namespace: str, name: str, version: str) -> str:
        """Fetch Markdown changelog for a specific package version if available."""
        if fake := self._get_dev_delegate():
            cl_data = fake.get_package_changelog(namespace, name, version)
            if isinstance(cl_data, dict) and cl_data.get("markdown"):
                return str(cl_data["markdown"]).strip()
            return ""

        headers = self._build_headers()
        timeout = (DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC)
        try:
            cl_url = (
                f"{THUNDERSTORE_API_BASE_URL}/api/experimental/package/"
                f"{namespace}/{name}/{version}/changelog/"
            )
            cl_resp = self._get(cl_url, headers=headers, timeout=timeout)
            if cl_resp.status_code == 200:
                cl_data = cl_resp.json()
                if isinstance(cl_data, dict) and cl_data.get("markdown"):
                    return str(cl_data["markdown"]).strip()
        except Exception as e:
            logger.debug(
                "Optional changelog fetch failed for %s/%s@%s: %s",
                namespace,
                name,
                version,
                e,
            )
        return ""

    @classmethod
    def _validate_version_payload(cls, value: Any, namespace: str, name: str) -> None:
        """Reject incomplete versions before their defaults become persisted state."""
        if not isinstance(value, dict):
            raise ValueError("Invalid Thunderstore version object")
        version = value.get("version_number")
        dependencies = value.get("dependencies")
        if (
            not isinstance(version, str)
            or not re.fullmatch(r"\d+\.\d+\.\d+[0-9A-Za-z._+-]*", version)
            or not isinstance(dependencies, list)
            or any(
                not isinstance(dep, str) or cls.parse_dependency_string(dep) is None
                for dep in dependencies
            )
            or not isinstance(value.get("description"), str)
            or not isinstance(value.get("date_created"), str)
            or not parse_iso_timestamp(value["date_created"])
        ):
            raise ValueError("Incomplete Thunderstore version metadata")
        if "full_name" in value and value["full_name"] != f"{namespace}-{name}-{version}":
            raise ValueError("Thunderstore version identity mismatch")
        for key in ("namespace", "name"):
            if key in value and value[key] != (namespace if key == "namespace" else name):
                raise ValueError("Thunderstore version identity mismatch")
        for key in ("downloads", "file_size"):
            if key in value and (type(value[key]) is not int or value[key] < 0):
                raise ValueError("Invalid Thunderstore version metrics")
        if "is_active" in value and type(value["is_active"]) is not bool:
            raise ValueError("Invalid Thunderstore version activity flag")
        for key in ("icon", "website_url", "download_url"):
            if key in value and value[key] is not None and not isinstance(value[key], str):
                raise ValueError("Invalid Thunderstore version URL")

    @classmethod
    def _validate_package_payload(cls, payload: Any, *, listing: bool) -> tuple[str, str]:
        if not isinstance(payload, dict):
            raise ValueError("Invalid Thunderstore package object")
        namespace = payload.get("namespace") or payload.get("owner")
        name = payload.get("name")
        if (
            not isinstance(namespace, str)
            or not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_]+", namespace)
            or not re.fullmatch(r"[A-Za-z0-9_]+", name)
        ):
            raise ValueError("Invalid Thunderstore package identity")
        if type(payload.get("is_deprecated")) is not bool:
            raise ValueError("Missing Thunderstore deprecation state")
        if "is_pinned" in payload and type(payload["is_pinned"]) is not bool:
            raise ValueError("Invalid Thunderstore pin state")
        for key in ("date_updated", "date_created"):
            if key in payload and (
                not isinstance(payload[key], str) or not parse_iso_timestamp(payload[key])
            ):
                raise ValueError("Invalid Thunderstore package timestamp")
        if listing:
            categories = payload.get("categories")
            if (
                not isinstance(categories, list)
                or any(not isinstance(cat, str) or not cat.strip() for cat in categories)
                or type(payload.get("has_nsfw_content")) is not bool
            ):
                raise ValueError("Incomplete Thunderstore listing metadata")
            versions = payload.get("versions")
        else:
            communities = payload.get("community_listings")
            if not isinstance(communities, list):
                raise ValueError("Missing Thunderstore community listings")
            for community in communities:
                if (
                    not isinstance(community, dict)
                    or not isinstance(community.get("community"), str)
                    or not community["community"].strip()
                    or type(community.get("has_nsfw_content")) is not bool
                    or not isinstance(community.get("categories"), list)
                    or any(
                        not isinstance(cat, str) or not cat.strip()
                        for cat in community["categories"]
                    )
                ):
                    raise ValueError("Invalid Thunderstore community listing")
            cls._validate_version_payload(payload.get("latest"), namespace, name)
            versions = payload.get("versions", [payload["latest"]])
        if not isinstance(versions, list) or not versions:
            raise ValueError("Missing Thunderstore package versions")
        for version in versions:
            cls._validate_version_payload(version, namespace, name)
        return namespace, name

    def fetch_package_summary(
        self,
        url_or_slug: str,
        community: str | None = None,
        include_readme: bool = True,
        include_changelog: bool = False,
        *,
        requested_version: str | None = None,
    ) -> ThunderstorePackageSummary:
        """Fetch package metadata, readme, metrics, and dependencies from the Thunderstore API."""
        parsed = parse_thunderstore_package_url(url_or_slug)
        if not parsed:
            raise ValueError(f"Invalid Thunderstore package URL or identifier: {url_or_slug}")

        parsed_community, namespace, name, pinned_version = parsed
        headers = self._build_headers()
        timeout = (DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC)

        fake = self._get_dev_delegate()
        if fake:
            pkg_data = fake.get_package(namespace, name)
        else:
            pkg_api_url = (
                f"{THUNDERSTORE_API_BASE_URL}/api/experimental/package/{namespace}/{name}/"
            )
            resp = self._get(pkg_api_url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            pkg_data = resp.json()

        canon_ns, canon_name = self._validate_package_payload(pkg_data, listing=False)
        if (canon_ns.casefold(), canon_name.casefold()) != (namespace.casefold(), name.casefold()):
            raise ValueError("Package summary does not match the requested identity")
        canon_ns = str(pkg_data.get("namespace") or namespace).strip()
        canon_name = str(pkg_data.get("name") or name).strip()
        full_name = str(pkg_data.get("full_name") or f"{canon_ns}-{canon_name}").strip()
        owner = str(pkg_data.get("owner") or canon_ns).strip()

        latest_dict = dict(pkg_data.get("latest") or {})
        versions_raw: list[dict[str, Any]] = []
        if latest_dict:
            versions_raw.append(latest_dict)

        if requested_version is not None:
            file_id_prefix = f"ts_{canon_ns}_{canon_name}_"
            pinned_version = requested_version.removeprefix(file_id_prefix)
        pinned_version = format_version(pinned_version)
        latest_ver_raw = str(latest_dict.get("version_number") or "").strip()
        latest_ver_num = format_version(latest_ver_raw) or latest_ver_raw

        # If a specific pinned version was requested and differs from latest, fetch its metadata
        if pinned_version != latest_ver_num and re.fullmatch(
            r"[0-9][0-9A-Za-z._+-]*", pinned_version
        ):
            if fake:
                p_data = fake.get_package_version(canon_ns, canon_name, pinned_version)
                self._validate_version_payload(p_data, canon_ns, canon_name)
                if format_version(p_data["version_number"]) == pinned_version:
                    versions_raw.append(p_data)
            else:
                try:
                    pinned_url = (
                        f"{THUNDERSTORE_API_BASE_URL}/api/experimental/package/"
                        f"{canon_ns}/{canon_name}/{pinned_version}/"
                    )
                    p_resp = self._get(pinned_url, headers=headers, timeout=timeout)
                    if p_resp.status_code == 200:
                        p_data = p_resp.json()
                        self._validate_version_payload(p_data, canon_ns, canon_name)
                        if format_version(p_data["version_number"]) == pinned_version:
                            versions_raw.append(p_data)
                except Exception as e:
                    logger.debug(
                        "Optional pinned version fetch failed for %s/%s@%s: %s",
                        canon_ns,
                        canon_name,
                        pinned_version,
                        e,
                    )

        # Also support full versions[] list if returned by a listing payload
        extra_versions = pkg_data.get("versions")
        if isinstance(extra_versions, list):
            for ev in extra_versions:
                if isinstance(ev, dict):
                    versions_raw.append(ev)

        if include_changelog and latest_ver_raw and versions_raw:
            cl_md = self._fetch_version_changelog(canon_ns, canon_name, latest_ver_raw)
            if cl_md:
                versions_raw[0] = dict(versions_raw[0])
                versions_raw[0]["changelog"] = cl_md

        (
            parsed_versions,
            all_files,
            file_updates,
            latest_version,
            max_ver_ts,
        ) = self.build_files_and_versions(versions_raw, canon_ns, canon_name)

        pkg_updated_ts = int(
            parse_iso_timestamp(pkg_data.get("date_updated") or pkg_data.get("date_created"))
            or max_ver_ts
        )
        updated_timestamp = max(pkg_updated_ts, max_ver_ts)

        # Resolve community listings, categories, and NSFW status
        community_listings = pkg_data.get("community_listings") or []
        listed_communities: tuple[str, ...] = ()
        resolved_community = community or parsed_community
        categories: list[str] = []
        has_nsfw = bool(pkg_data.get("has_nsfw_content", False))

        if isinstance(community_listings, list) and community_listings:
            listed_communities = tuple(
                community_name.strip()
                for listing in community_listings
                if isinstance(listing, dict)
                and isinstance(community_name := listing.get("community"), str)
                and community_name.strip()
            )
            matched_listing = None
            if resolved_community:
                matched_listing = next(
                    (
                        cl
                        for cl in community_listings
                        if isinstance(cl, dict)
                        and str(cl.get("community") or "").lower() == resolved_community.lower()
                    ),
                    None,
                )
            if matched_listing is None:
                matched_listing = next(
                    (cl for cl in community_listings if isinstance(cl, dict)),
                    None,
                )
            if matched_listing is not None:
                if not resolved_community and matched_listing.get("community"):
                    resolved_community = str(matched_listing["community"]).strip()
                raw_cats = matched_listing.get("categories") or []
                if isinstance(raw_cats, list):
                    categories = [str(c).strip() for c in raw_cats if str(c).strip()]

            if any(
                isinstance(cl, dict) and bool(cl.get("has_nsfw_content"))
                for cl in community_listings
            ):
                has_nsfw = True

        if not categories and isinstance(pkg_data.get("categories"), list):
            categories = [str(c).strip() for c in pkg_data["categories"] if str(c).strip()]

        rating_score = int(pkg_data.get("rating_score") or 0)
        total_downloads = int(pkg_data.get("total_downloads") or 0)
        if fake:
            m_data = fake.get_package_metrics(canon_ns, canon_name)
            if isinstance(m_data, dict):
                rating_score = int(m_data.get("rating_score") or max(0, rating_score))
                total_downloads = int(m_data.get("downloads") or max(0, total_downloads))
        elif rating_score < 0 or total_downloads < 0:
            try:
                metrics_url = (
                    f"{THUNDERSTORE_API_BASE_URL}/api/v1/package-metrics/{canon_ns}/{canon_name}/"
                )
                m_resp = self._get(metrics_url, headers=headers, timeout=timeout)
                if m_resp.status_code == 200:
                    m_data = m_resp.json()
                    if isinstance(m_data, dict):
                        rating_score = int(m_data.get("rating_score") or max(0, rating_score))
                        total_downloads = int(m_data.get("downloads") or max(0, total_downloads))
            except Exception as e:
                logger.debug(
                    "Optional package-metrics fetch failed for %s/%s: %s", canon_ns, canon_name, e
                )
        rating_score = max(0, rating_score)
        if total_downloads < 0:
            total_downloads = max(0, int(latest_dict.get("downloads") or 0))

        short_desc = str(latest_dict.get("description") or "").strip()
        readme_text = ""
        readme_complete = False
        if include_readme:
            if fake:
                rm_data = fake.get_package_readme(canon_ns, canon_name, latest_ver_raw)
                if isinstance(rm_data, dict) and isinstance(rm_data.get("markdown"), str):
                    readme_text = rm_data["markdown"].strip()
                    readme_complete = True
            else:
                try:
                    readme_url = (
                        f"{THUNDERSTORE_API_BASE_URL}/api/experimental/package/"
                        f"{canon_ns}/{canon_name}/{latest_ver_raw}/readme/"
                    )
                    rm_resp = self._get(readme_url, headers=headers, timeout=timeout)
                    if rm_resp.status_code == 200:
                        rm_data = rm_resp.json()
                        if isinstance(rm_data, dict) and isinstance(rm_data.get("markdown"), str):
                            readme_text = rm_data["markdown"].strip()
                            readme_complete = True
                except Exception as e:
                    logger.debug(
                        "Optional readme fetch failed for %s/%s: %s", canon_ns, canon_name, e
                    )

        description_parts = [p for p in (short_desc, readme_text) if p]
        description = "\n\n".join(description_parts) if description_parts else ""

        if resolved_community:
            package_url = (
                f"{THUNDERSTORE_API_BASE_URL}/c/{resolved_community}/p/{canon_ns}/{canon_name}/"
            )
        else:
            package_url = str(
                pkg_data.get("package_url")
                or f"{THUNDERSTORE_API_BASE_URL}/package/{canon_ns}/{canon_name}/"
            )

        website_url = str(latest_dict.get("website_url") or "").strip()
        donation_link = pkg_data.get("donation_link")
        picture_url = latest_dict.get("icon")
        display_name = self.clean_package_display_name(canon_name)

        raw_deps = latest_dict.get("dependencies") or []
        deps_list = [str(d).strip() for d in raw_deps if str(d).strip()]
        requirements = self.build_requirements(
            deps_list,
            community=resolved_community,
            self_provider_mod_id=f"{canon_ns}/{canon_name}",
        )

        return ThunderstorePackageSummary(
            namespace=canon_ns,
            name=canon_name,
            full_name=full_name,
            display_name=display_name,
            author=owner,
            description=description,
            short_description=short_desc,
            package_url=package_url,
            website_url=website_url,
            donation_link=str(donation_link).strip() if donation_link else None,
            picture_url=sanitize_remote_cover_url(picture_url),
            community=resolved_community,
            categories=categories,
            listed_communities=listed_communities,
            readme_complete=readme_complete,
            has_nsfw_content=has_nsfw,
            is_deprecated=bool(pkg_data.get("is_deprecated", False)),
            is_pinned=bool(pkg_data.get("is_pinned", False)),
            rating_score=rating_score,
            total_downloads=total_downloads,
            latest_version=latest_version,
            updated_timestamp=updated_timestamp,
            versions=parsed_versions,
            all_files=all_files,
            file_updates=file_updates,
            requirements=requirements,
        )

    def get_community_index_cache_path(self, community: str) -> Path:
        """Return the cache file path for a community's gzipped package listing index."""
        cfg = getattr(self.manager, "config", None) or config
        cache_root = getattr(cfg, "cache_dir", None) or config.cache_dir
        comm_slug = re.sub(r"[^a-zA-Z0-9_-]", "", community.strip().lower()) or "default"
        return Path(cache_root) / "thunderstore" / f"{comm_slug}_index.json.gz"

    def fetch_community_package_index(self, community: str) -> dict[str, dict[str, Any]]:
        """Serialize refreshes and reuse a bounded cache of parsed community indexes."""
        with self._index_lock:
            return self._fetch_community_package_index(community)

    @classmethod
    def _index_lookup(cls, listings: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(listings, list):
            raise ValueError("Invalid Thunderstore package index")
        lookup: dict[str, dict[str, Any]] = {}
        for item in listings:
            namespace, name = cls._validate_package_payload(item, listing=True)
            key = f"{namespace}/{name}".casefold()
            if key in lookup:
                raise ValueError("Duplicate Thunderstore package identity")
            lookup[key] = item
        return lookup

    @staticmethod
    def _origin_last_modified(value: Any) -> str | None:
        """Accept only a usable origin date, never a local file timestamp."""
        if not isinstance(value, str) or not value.strip() or "\r" in value or "\n" in value:
            return None
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                return None
            parsed.timestamp()
        except ValueError, TypeError, OverflowError, OSError:
            return None
        return value.strip()

    def _fetch_community_package_index(self, community: str) -> dict[str, dict[str, Any]]:
        """Fetch or load cached gzipped package listing index for a Thunderstore community.

        Supports conditional If-Modified-Since / HTTP 304 Not Modified caching in
        ~/.cache/dunamodmanager/thunderstore/{community}_index.json.gz.
        Returns a dictionary keyed by complete namespace/name pairs (case-insensitive).
        """
        comm = community.strip()
        if not comm:
            raise ValueError("Community slug is required for bulk package index fetch.")

        fake = self._get_dev_delegate()
        if fake:
            return self._index_lookup(fake.get_community_index(comm.lower()))

        cache_path = self.get_community_index_cache_path(comm)
        headers = self._build_headers()
        headers["Accept-Encoding"] = "gzip"
        cached_lookup: dict[str, dict[str, Any]] | None = None
        last_modified: str | None = None
        try:
            stat_info = cache_path.stat()
            cached = self._parsed_indexes.get(cache_path)
            if cached is not None and cached[:2] == (stat_info.st_mtime_ns, stat_info.st_size):
                cached_lookup, last_modified = cached[2:]
                self._parsed_indexes.move_to_end(cache_path)
            else:
                raw_bytes = cache_path.read_bytes()
                if raw_bytes.startswith(b"\x1f\x8b"):
                    raw_bytes = gzip.decompress(raw_bytes)
                cached_data = json.loads(raw_bytes.decode("utf-8-sig"))
                if isinstance(cached_data, dict):
                    cached_lookup = self._index_lookup(cached_data.get("listings"))
                    last_modified = self._origin_last_modified(cached_data.get("last_modified"))
                else:
                    # Legacy lists remain readable, but have no proven origin validator.
                    cached_lookup = self._index_lookup(cached_data)
                self._parsed_indexes[cache_path] = (
                    stat_info.st_mtime_ns,
                    stat_info.st_size,
                    cached_lookup,
                    last_modified,
                )
                self._parsed_indexes.move_to_end(cache_path)
                while len(self._parsed_indexes) > 2:
                    self._parsed_indexes.popitem(last=False)
        except FileNotFoundError:
            self._parsed_indexes.pop(cache_path, None)
        except (OSError, ValueError, EOFError, zlib.error) as error:
            logger.warning("Could not read Thunderstore index cache %s: %s", cache_path, error)
            self._parsed_indexes.pop(cache_path, None)
            cached_lookup, last_modified = None, None
        if last_modified is not None:
            headers["If-Modified-Since"] = last_modified

        timeout = (DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC)
        index_url = f"{THUNDERSTORE_API_BASE_URL}/c/{comm}/api/v1/package-listing-index/"
        resp = self._get(index_url, headers=headers, timeout=timeout)
        if resp.status_code == 304:
            if last_modified is None or cached_lookup is None:
                raise requests.HTTPError(
                    "Thunderstore returned 304 for an unconditional request", response=resp
                )
            return cached_lookup

        resp.raise_for_status()
        decoded = self._decode_json_or_gzip(resp)
        if not isinstance(decoded, list):
            raise ValueError("Invalid Thunderstore package index")
        listings: list[dict[str, Any]] = []
        if decoded and all(isinstance(u, str) for u in decoded):
            chunk_headers = self._build_headers()
            chunk_headers["Accept-Encoding"] = "gzip"
            for chunk_url in decoded:
                validate_download_destination(chunk_url, ModSourceType.THUNDERSTORE)
                c_resp = self._get(chunk_url, headers=chunk_headers, timeout=timeout)
                c_resp.raise_for_status()
                c_data = self._decode_json_or_gzip(c_resp)
                if not isinstance(c_data, list) or not all(
                    isinstance(item, dict) for item in c_data
                ):
                    raise ValueError("Invalid Thunderstore package index chunk")
                listings.extend(c_data)
        else:
            listings = decoded
        lookup = self._index_lookup(listings)
        last_modified = self._origin_last_modified(
            resp.headers.get("Last-Modified") if isinstance(resp.headers, Mapping) else None
        )
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            envelope = {"listings": listings, "last_modified": last_modified}
            compressed = gzip.compress(json.dumps(envelope).encode("utf-8"))
            atomic_write_bytes(cache_path, compressed)
            stat_info = cache_path.stat()
            self._parsed_indexes[cache_path] = (
                stat_info.st_mtime_ns,
                stat_info.st_size,
                lookup,
                last_modified,
            )
            self._parsed_indexes.move_to_end(cache_path)
            while len(self._parsed_indexes) > 2:
                self._parsed_indexes.popitem(last=False)
        except OSError as error:
            logger.debug("Failed writing Thunderstore index cache %s: %s", cache_path, error)
        return lookup

    def summary_from_package_listing(
        self,
        listing: dict[str, Any],
        community: str | None = None,
    ) -> ThunderstorePackageSummary:
        """Build a ThunderstorePackageSummary from a v1 PackageListing index entry."""
        self._validate_package_payload(listing, listing=True)
        canon_name = str(listing.get("name") or "").strip()
        canon_ns = str(listing.get("owner") or listing.get("namespace") or "").strip()
        if not canon_ns and listing.get("full_name"):
            parts = str(listing["full_name"]).split("-")
            if len(parts) >= 2:
                canon_ns = parts[0].strip()
        full_name = str(listing.get("full_name") or f"{canon_ns}-{canon_name}").strip()

        versions_raw = listing.get("versions")
        versions_list = (
            [v for v in versions_raw if isinstance(v, dict)]
            if isinstance(versions_raw, list)
            else []
        )

        (
            parsed_versions,
            all_files,
            file_updates,
            latest_version,
            max_ver_ts,
        ) = self.build_files_and_versions(versions_list, canon_ns, canon_name)

        pkg_updated_ts = int(
            parse_iso_timestamp(listing.get("date_updated") or listing.get("date_created"))
            or max_ver_ts
        )
        updated_timestamp = max(pkg_updated_ts, max_ver_ts)

        raw_cats = listing.get("categories") or []
        categories = (
            [str(c).strip() for c in raw_cats if str(c).strip()]
            if isinstance(raw_cats, list)
            else []
        )
        has_nsfw = bool(listing.get("has_nsfw_content", False))
        is_deprecated = bool(listing.get("is_deprecated", False))
        is_pinned = bool(listing.get("is_pinned", False))
        rating_score = max(0, int(listing.get("rating_score") or 0))
        total_downloads = sum(v.downloads for v in parsed_versions)

        latest_ver_obj = parsed_versions[0] if parsed_versions else None
        short_desc = latest_ver_obj.description if latest_ver_obj else ""
        website_url = latest_ver_obj.website_url if latest_ver_obj else ""
        picture_url = latest_ver_obj.icon if latest_ver_obj else None
        deps_list = latest_ver_obj.dependencies if latest_ver_obj else []

        if community:
            package_url = f"{THUNDERSTORE_API_BASE_URL}/c/{community}/p/{canon_ns}/{canon_name}/"
        else:
            package_url = str(
                listing.get("package_url")
                or f"{THUNDERSTORE_API_BASE_URL}/package/{canon_ns}/{canon_name}/"
            )

        donation_link = listing.get("donation_link")
        display_name = self.clean_package_display_name(canon_name)
        requirements = self.build_requirements(
            deps_list,
            community=community,
            self_provider_mod_id=f"{canon_ns}/{canon_name}",
        )

        return ThunderstorePackageSummary(
            namespace=canon_ns,
            name=canon_name,
            full_name=full_name,
            display_name=display_name,
            author=canon_ns,
            description=short_desc,
            short_description=short_desc,
            package_url=package_url,
            website_url=website_url,
            donation_link=str(donation_link).strip() if donation_link else None,
            picture_url=sanitize_remote_cover_url(picture_url),
            community=community,
            categories=categories,
            readme_complete=False,
            has_nsfw_content=has_nsfw,
            is_deprecated=is_deprecated,
            is_pinned=is_pinned,
            rating_score=rating_score,
            total_downloads=total_downloads,
            latest_version=latest_version,
            updated_timestamp=updated_timestamp,
            versions=parsed_versions,
            all_files=all_files,
            file_updates=file_updates,
            requirements=requirements,
        )

    def ensure_deprecated_system_tag(self, game_domain: str) -> None:
        """Ensure the system_deprecated warning tag exists for the target game."""
        self.db.ensure_system_tag(
            game_id=game_domain,
            tag_id=SYSTEM_TAG_DEPRECATED,
            name="Deprecated",
            color="#e66100",
            description="Mod marked as deprecated upstream",
        )

    def _merge_with_existing_files(
        self,
        game_domain: str,
        mod_uid: str,
        new_files: list[dict[str, Any]],
        new_updates: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Merge newly fetched mod_files with existing DB versions into an acyclic chain."""
        if not new_files:
            return new_files, new_updates

        existing_rows = self.db.get_mod_files_all(game_domain, mod_uid)
        if not existing_rows:
            return new_files, new_updates

        def _canonical_filename(fid: str, ver: str) -> str:
            if fid.startswith("ts_"):
                prefix = fid[3:]
                suffix = f"_{ver}"
                if prefix.casefold().endswith(suffix.casefold()):
                    slug = prefix[: -len(suffix)]
                    parts = slug.split("_", 1)
                    if len(parts) == 2 and parts[0] and parts[1]:
                        return f"{parts[0]}-{parts[1]}-{ver}.zip"
            ref_name = str(new_files[0].get("file_name") or "")
            ref_ver = str(new_files[0].get("version") or "")
            if ref_name and ref_ver and ref_name.endswith(f"-{ref_ver}.zip"):
                return f"{ref_name[: -(len(ref_ver) + 5)]}-{ver}.zip"
            return f"{slug_part}-{ver}.zip" if (slug_part := fid.removeprefix("ts_")) else ref_name

        by_fid: dict[str, dict[str, Any]] = {}
        for row in existing_rows:
            r_dict = dict(row)
            fid = str(r_dict.get("file_id") or "")
            if not fid:
                continue
            ver = str(r_dict.get("version") or "1.0.0")
            fid_key = fid.casefold()
            by_fid[fid_key] = {
                "file_id": fid,
                "name": str(r_dict.get("name") or new_files[0].get("name") or ""),
                "file_name": str(r_dict.get("file_name") or _canonical_filename(fid, ver)),
                "version": ver,
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "original_category": str(r_dict.get("original_category") or "MAIN"),
                "size_kb": int(r_dict.get("size_kb") or 0),
                "uploaded_timestamp": int(r_dict.get("uploaded_timestamp") or 0),
                "description": "",
                "tag_name": str(r_dict.get("tag_name") or ver),
            }

        for nf in new_files:
            fid = str(nf.get("file_id") or "")
            if fid:
                fid_key = fid.casefold()
                by_fid[fid_key] = {**by_fid.get(fid_key, {}), **nf}

        # Sort merged files newest-first by semantic version then timestamp
        merged_files = sorted(
            by_fid.values(),
            key=lambda f: (
                parse_version(str(f.get("version") or "0.0.0")),
                int(f.get("uploaded_timestamp") or 0),
            ),
            reverse=True,
        )
        for idx, mf in enumerate(merged_files):
            mf["category_id"] = 1 if idx == 0 else 4
            mf["category_name"] = "MAIN" if idx == 0 else "OLD_VERSION"

        chronological = list(reversed(merged_files))
        merged_updates: list[dict[str, Any]] = []
        seen_edges: set[tuple[str, str]] = set()
        for idx in range(len(chronological) - 1):
            old_f = chronological[idx]
            new_f = chronological[idx + 1]
            old_key = str(old_f["file_id"]).casefold()
            new_key = str(new_f["file_id"]).casefold()
            if old_key == new_key:
                continue
            edge = (old_key, new_key)
            if edge not in seen_edges:
                seen_edges.add(edge)
                merged_updates.append(
                    {
                        "old_file_id": old_f["file_id"],
                        "new_file_id": new_f["file_id"],
                        "old_file_name": old_f.get("file_name", ""),
                        "new_file_name": new_f.get("file_name", ""),
                        "uploaded_timestamp": int(new_f.get("uploaded_timestamp") or 0),
                    }
                )

        return merged_files, merged_updates

    def save_summary_to_db(
        self,
        game_domain: str,
        summary: ThunderstorePackageSummary,
        custom_name: str | None = None,
        custom_version: str | None = None,
        custom_author: str | None = None,
        custom_description: str | None = None,
        category_id: int | None = None,
        picture_url: str | None = None,
        mod_uid: str | None = None,
    ) -> str:
        """Persist ThunderstorePackageSummary metadata, files, update chain, and tags."""
        identity_service = ProviderIdentityService(self.db)
        with self.db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            identity = identity_service.for_provider(
                ProviderModReference(
                    game_domain, ModSourceType.THUNDERSTORE, summary.provider_mod_id
                ),
                mod_uid,
            )
            mod_uid = identity.mod_uid
            existing = self.db.get_mod_metadata(game_domain, mod_uid)
            was_existing = existing is not None
            existing_dict = dict(existing) if existing else {}
            is_placeholder, adult_override = (
                self.db.mods.metadata.get_metadata_provenance(game_domain, mod_uid)
                if hasattr(self.db, "mods") and hasattr(self.db.mods, "metadata")
                else (False, False)
            )

            resolved_name = (
                custom_name.strip()
                if custom_name and custom_name.strip()
                else existing_dict.get("name") or summary.display_name
            )
            resolved_version = (
                custom_version.strip()
                if custom_version and custom_version.strip()
                else summary.latest_version or existing_dict.get("version") or "1.0.0"
            )
            resolved_author = (
                custom_author.strip()
                if custom_author and custom_author.strip()
                else existing_dict.get("author") or summary.author
            )
            resolved_desc = (
                custom_description.strip()
                if custom_description is not None and custom_description.strip()
                else summary.description
                if summary.readme_complete
                or not existing_dict.get("description")
                or is_unavailable_mod_description(existing_dict.get("description"))
                else existing_dict["description"]
            )

            # Save community categories into game_categories with synthetic offset >= 10000
            if summary.categories:
                cat_payloads = [
                    {"category_id": self.compute_category_id(cat_name), "name": cat_name}
                    for cat_name in summary.categories
                ]
                self.db.mods.save_categories(game_domain, cat_payloads)

            if category_id is not None:
                resolved_cat = category_id
            elif existing_dict.get("category_id"):
                resolved_cat = int(existing_dict["category_id"])
            elif summary.categories:
                resolved_cat = self.compute_category_id(summary.categories[0])
            else:
                resolved_cat = 0

            existing_pic = existing_dict.get("picture_url")
            if str(existing_pic or "").startswith("file:") and not str(
                picture_url or ""
            ).startswith("file:"):
                resolved_pic = existing_pic
            else:
                resolved_pic = picture_url or existing_pic or summary.picture_url
            if was_existing and (adult_override or not is_placeholder):
                contains_adult = int(existing_dict.get("contains_adult_content", 0))
            else:
                contains_adult = 1 if summary.has_nsfw_content else 0

            meta: dict[str, Any] = {
                "name": resolved_name,
                "version": resolved_version,
                "author": resolved_author,
                "description": resolved_desc,
                "picture_url": resolved_pic,
                "category_id": resolved_cat,
                "updated_timestamp": max(
                    summary.updated_timestamp, int(existing_dict.get("updated_timestamp") or 0)
                ),
                "contains_adult_content": contains_adult,
                "custom_url": summary.package_url,
                "metadata_placeholder": False,
                "upstream_status": None,
            }
            self.db.save_mod_metadata(game_domain, mod_uid, meta)

            if summary.all_files:
                merged_files, merged_updates = self._merge_with_existing_files(
                    game_domain,
                    mod_uid,
                    summary.all_files,
                    summary.file_updates,
                )
                self.db.save_mod_files(
                    game_domain,
                    mod_uid,
                    merged_files,
                    merged_updates,
                )

            self.db.save_mod_requirements(
                game_domain,
                mod_uid,
                identity_service.resolve_requirements(game_domain, mod_uid, summary.requirements),
            )

            # Adult tag ingestion guard: only auto-tag on initial ingestion (not was_existing)
            if (
                (not was_existing or is_placeholder)
                and not adult_override
                and summary.has_nsfw_content
            ):
                self.db.ensure_system_tag(
                    game_id=game_domain,
                    tag_id=SYSTEM_TAG_ADULT,
                    name="Adult",
                    color="#e01b24",
                    description="Nexus Mods adult content",
                )
                self.db.add_mod_tag(game_domain, mod_uid, SYSTEM_TAG_ADULT)

            if summary.is_deprecated:
                self.ensure_deprecated_system_tag(game_domain)
                self.db.add_mod_tag(game_domain, mod_uid, SYSTEM_TAG_DEPRECATED)
            elif was_existing:
                self.db.remove_mod_tag(game_domain, mod_uid, SYSTEM_TAG_DEPRECATED)

        return mod_uid

    @staticmethod
    def extract_manifest_from_archive(archive_path: Path | str) -> dict[str, Any] | None:
        """Inspect a .zip archive for a Thunderstore manifest.json without extracting to disk."""
        path = Path(archive_path)
        if path.is_dir():
            manifest = path / "manifest.json"
            if not manifest.exists():
                return None
            if not manifest.resolve().is_relative_to(path.resolve()):
                raise ValueError("Manifest path escapes the package directory")
            if manifest.stat().st_size > _MAX_MANIFEST_BYTES:
                raise ValueError("Package manifest is too large")
            data = json.loads(manifest.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict) or not data.get("name") or not data.get("version_number"):
                raise ValueError("Package manifest has no name or version")
            return data
        if not path.is_file() or path.suffix.lower() != ".zip":
            return None
        try:
            with zipfile.ZipFile(path, "r") as zf:
                candidates: list[tuple[int, zipfile.ZipInfo]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    norm_name = info.filename.replace("\\", "/").strip("/")
                    parts = [p for p in norm_name.split("/") if p]
                    if parts and parts[-1].lower() == "manifest.json" and len(parts) <= 2:
                        candidates.append((len(parts), info))
                if not candidates:
                    return None
                candidates.sort(key=lambda item: item[0])
                target_info = candidates[0][1]
                if target_info.file_size <= 0 or target_info.file_size > _MAX_MANIFEST_BYTES:
                    return None
                raw_bytes = zf.read(target_info)
                data = json.loads(raw_bytes.decode("utf-8-sig", errors="replace"))
                if isinstance(data, dict) and data.get("name") and data.get("version_number"):
                    return data
        except (zipfile.BadZipFile, OSError, ValueError, json.JSONDecodeError) as e:
            logger.debug("Archive %s does not contain a valid Thunderstore manifest: %s", path, e)
        return None

    @classmethod
    def is_thunderstore_archive(cls, archive_path: Path | str) -> bool:
        """Return True if archive_path is a {namespace}-{name}-{version}.zip with manifest.json."""
        path = Path(archive_path)
        if not path.is_file() or path.suffix.lower() != ".zip":
            return False
        parsed = parse_thunderstore_package_url(path.name)
        if not parsed or not parsed[3]:
            return False
        return cls.extract_manifest_from_archive(path) is not None

    @staticmethod
    def extract_icon_from_archive(archive_path: Path | str, mod_uid: str) -> Path | None:
        """Extract a bounded icon into shared parent UUID cover storage."""
        path = Path(archive_path)
        if not path.is_file() or path.suffix.lower() != ".zip":
            return None
        try:
            with zipfile.ZipFile(path, "r") as zf:
                candidates: list[tuple[int, zipfile.ZipInfo]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    norm_name = info.filename.replace("\\", "/").strip("/")
                    parts = [p for p in norm_name.split("/") if p]
                    if parts and parts[-1].lower() == "icon.png" and len(parts) <= 2:
                        candidates.append((len(parts), info))
                if not candidates:
                    return None
                candidates.sort(key=lambda item: item[0])
                target_info = candidates[0][1]
                if target_info.file_size <= 0 or target_info.file_size > _MAX_ICON_BYTES:
                    return None
                raw_bytes = zf.read(target_info)
                from dunamodmanager.core.image_cache import save_cover_image_bytes

                return save_cover_image_bytes(mod_uid, raw_bytes, ".png")
        except (zipfile.BadZipFile, OSError, ValueError) as e:
            logger.debug("Could not extract icon.png from %s: %s", path, e)
        return None

    def ingest_from_path(
        self,
        game_id: str,
        source_path: Path | str,
        thunderstore_url: str | None = None,
        community: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        author: str | None = None,
        description: str | None = None,
        summary: ThunderstorePackageSummary | None = None,
        mod_uid: str | None = None,
    ) -> str:
        """Ingest a local Thunderstore archive or directory and register metadata and deps."""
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

        backing_archive = source
        manifest = self.extract_manifest_from_archive(backing_archive)
        parsed = (
            parse_thunderstore_package_url(thunderstore_url)
            if thunderstore_url
            else parse_thunderstore_package_url(backing_archive.name)
        )

        manifest_name = str(manifest.get("name") or "").strip() if manifest else ""
        manifest_ver = (
            format_version(str(manifest.get("version_number") or "").strip()) if manifest else ""
        )
        manifest_namespace = str(manifest.get("namespace") or "").strip() if manifest else ""

        if summary is not None:
            namespace, pkg_name = summary.namespace, summary.name
            resolved_comm = community or summary.community
            parsed_ver = manifest_ver or None
        elif parsed:
            parsed_comm, namespace, pkg_name, parsed_ver = parsed
            resolved_comm = community or parsed_comm
        elif manifest_name and manifest_namespace:
            resolved_comm = community
            namespace = manifest_namespace
            pkg_name = manifest_name
            parsed_ver = manifest_ver or None
        else:
            raise ValueError(
                f"Could not determine Thunderstore package identity for {backing_archive.name}"
            )

        identity_service = ProviderIdentityService(self.db)
        reference = ProviderModReference(
            game_domain, ModSourceType.THUNDERSTORE, f"{namespace}/{pkg_name}"
        )
        mod_uid = identity_service.for_provider(reference, mod_uid).mod_uid
        inferred_name, inferred_ver = parse_archive_name_heuristics(source.name)
        effective_version = (
            (custom_version.strip() if custom_version and custom_version.strip() else None)
            or manifest_ver
            or parsed_ver
            or inferred_ver
            or "1.0.0"
        )

        if summary is None:
            lookup_target = thunderstore_url or f"{namespace}/{pkg_name}"
            try:
                summary = self.fetch_package_summary(
                    lookup_target,
                    community=resolved_comm,
                    include_readme=True,
                )
            except Exception as e:
                logger.warning(
                    "Could not fetch live Thunderstore metadata for %s/%s during local ingest, "
                    "using manifest/filename fallback: %s",
                    namespace,
                    pkg_name,
                    e,
                )

        if summary is not None:
            matched_fid = next(
                (
                    str(f["file_id"])
                    for f in summary.all_files
                    if f.get("file_name") == source.name
                    or format_version(str(f.get("version") or ""))
                    == format_version(effective_version)
                ),
                None,
            )
            file_id = matched_fid or f"ts_{summary.namespace}_{summary.name}_{effective_version}"
        else:
            file_id = f"ts_{namespace}_{pkg_name}_{effective_version}"

        backing_archive = import_archive_to_downloads(
            self.db, source, download_dir, game_domain, mod_uid, file_id
        )
        extracted_icon = self.extract_icon_from_archive(backing_archive, mod_uid)
        local_icon_path = extracted_icon.as_uri() if extracted_icon is not None else None

        if summary is not None:
            mod_uid = self.save_summary_to_db(
                game_domain=game_domain,
                summary=summary,
                custom_name=custom_name,
                custom_version=effective_version,
                custom_author=author,
                custom_description=description,
                picture_url=summary.picture_url or local_icon_path,
                mod_uid=mod_uid,
            )
        else:
            file_size = backing_archive.stat().st_size
            if resolved_comm:
                custom_url = (
                    f"{THUNDERSTORE_API_BASE_URL}/c/{resolved_comm}/p/{namespace}/{pkg_name}/"
                )
            else:
                custom_url = f"{THUNDERSTORE_API_BASE_URL}/package/{namespace}/{pkg_name}/"

            now_ts = int(time.time())
            manifest_description = (
                str(manifest.get("description") or "").strip() if manifest else ""
            )
            metadata = merge_ingested_metadata(
                self.db,
                game_domain,
                mod_uid,
                {
                    "name": self.clean_package_display_name(pkg_name) or inferred_name,
                    "version": effective_version,
                    "author": namespace,
                    "description": manifest_description,
                    "picture_url": local_icon_path,
                    "category_id": 0,
                    "updated_timestamp": now_ts,
                    "contains_adult_content": 0,
                    "custom_url": custom_url,
                },
                name=custom_name,
                version=custom_version,
                author=author,
                description=description,
            )
            self.db.save_mod_metadata(game_domain, mod_uid, metadata)
            fallback_files = [
                {
                    "file_id": file_id,
                    "name": metadata["name"],
                    "file_name": backing_archive.name,
                    "version": effective_version,
                    "category_id": 1,
                    "category_name": "MAIN",
                    "original_category": "MAIN",
                    "size_kb": max(1, file_size // 1024) if file_size > 0 else 0,
                    "uploaded_timestamp": now_ts,
                    "description": metadata["description"][:2000],
                    "browser_download_url": (
                        f"{THUNDERSTORE_API_BASE_URL}/package/download/"
                        f"{namespace}/{pkg_name}/{effective_version}/"
                    ),
                    "tag_name": effective_version,
                }
            ]
            merged_files, merged_updates = self._merge_with_existing_files(
                game_domain,
                mod_uid,
                fallback_files,
                [],
            )
            self.db.save_mod_files(game_domain, mod_uid, merged_files, merged_updates)

            if manifest and isinstance(manifest.get("dependencies"), list):
                raw_deps = [str(d).strip() for d in manifest["dependencies"] if str(d).strip()]
                reqs = self.build_requirements(
                    raw_deps,
                    community=resolved_comm,
                    self_provider_mod_id=reference.provider_mod_id,
                )
                self.db.save_mod_requirements(
                    game_domain,
                    mod_uid,
                    identity_service.resolve_requirements(game_domain, mod_uid, reqs),
                )

        return mod_uid

    def check_existing_download(
        self,
        game_id: str,
        mod_uid: str,
        file_id: str | None = None,
        expected_filename: str | None = None,
        version: str | None = None,
    ) -> str | None:
        """Check if the specific Thunderstore package version is already downloaded on disk."""
        from dunamodmanager.core.archive_publication import find_existing_provider_download

        game_domain = get_game_domain(game_id)
        cfg = getattr(self.manager, "config", None) or config
        dl_dir = cfg.get_game_download_dir(game_domain)
        return find_existing_provider_download(
            self.db,
            dl_dir,
            game_domain,
            mod_uid,
            file_id=file_id,
            expected_filename=expected_filename,
            version=version,
        )

    def download_package(
        self,
        game_id: str,
        url_or_slug: str,
        version: str | None = None,
        community: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str:
        """Fetch package metadata and queue a direct CDN download of the Thunderstore package."""
        game_domain = get_game_domain(game_id)
        from dunamodmanager.core import downloader as dl_mod

        dl = getattr(self.manager, "downloader", None) or getattr(dl_mod, "downloader", downloader)
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)
        summary = self.fetch_package_summary(
            url_or_slug,
            community=community,
            include_readme=True,
            requested_version=version,
        )
        return self._download_from_summary(
            game_id,
            url_or_slug,
            summary,
            version=version,
            custom_name=custom_name,
            custom_version=custom_version,
            on_progress=on_progress,
            on_complete=on_complete,
            on_error=on_error,
            on_queued=on_queued,
        )

    def _download_from_summary(
        self,
        game_id: str,
        url_or_slug: str,
        summary: ThunderstorePackageSummary,
        *,
        version: str | None = None,
        custom_name: str | None = None,
        custom_version: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str:
        """Queue a download using metadata freshly fetched by the current operation."""
        from dunamodmanager.core import downloader as dl_mod

        game_domain = get_game_domain(game_id)
        dl = getattr(self.manager, "downloader", None) or getattr(dl_mod, "downloader", downloader)
        if dl.is_game_blocked(game_domain) is True:
            raise GameDownloadInProgressError(game_domain)
        parsed = parse_thunderstore_package_url(url_or_slug)
        if not parsed or (parsed[1].casefold(), parsed[2].casefold()) != (
            summary.namespace.casefold(),
            summary.name.casefold(),
        ):
            raise ValueError("Package summary does not match the requested identity")
        requested_ver = version if version is not None else (parsed[3] if parsed else None)

        if requested_ver is not None:
            norm_req = format_version(requested_ver)
            target_file = next(
                (
                    f
                    for f in summary.all_files
                    if norm_req
                    and (
                        format_version(str(f.get("version") or "")) == norm_req
                        or (version is not None and str(f.get("file_id")) == version)
                    )
                ),
                None,
            )
            if target_file is None:
                raise ValueError(translate("ui.downloads.errors.thunderstore_version_unavailable"))
        else:
            if not summary.all_files:
                raise ValueError(
                    f"No downloadable package versions found for {summary.namespace}/{summary.name}"
                )
            target_file = summary.all_files[0]

        download_url = str(target_file.get("browser_download_url") or "").strip()
        if not download_url:
            raise ValueError("Selected Thunderstore package version has no download URL.")
        validate_download_destination(download_url, ModSourceType.THUNDERSTORE)

        resolved_version = (
            custom_version.strip()
            if custom_version and custom_version.strip()
            else str(target_file.get("version") or summary.latest_version or "1.0.0")
        )
        resolved_file_id = str(target_file["file_id"])
        expected_filename = str(
            target_file.get("file_name")
            or f"{summary.namespace}-{summary.name}-{resolved_version}.zip"
        )

        reference = ProviderModReference(
            game_domain, ModSourceType.THUNDERSTORE, summary.provider_mod_id
        )
        mod_uid = ProviderIdentityService(self.db).for_provider(reference).mod_uid
        existing_file = self.check_existing_download(
            game_id=game_id,
            mod_uid=mod_uid,
            file_id=resolved_file_id,
            expected_filename=expected_filename,
            version=resolved_version,
        )
        if existing_file:
            logger.info(
                "File %s for Thunderstore mod %s ('%s', v%s) is already downloaded.",
                resolved_file_id,
                summary.provider_mod_id,
                existing_file,
                resolved_version,
            )
            if on_error:
                on_error(f"File already downloaded: {existing_file}")
            raise ValueError(f"File already downloaded: {existing_file}")

        title = custom_name.strip() if custom_name and custom_name.strip() else summary.display_name

        def _persist_on_accepted(_job: Any) -> None:
            self.save_summary_to_db(
                game_domain=game_domain,
                summary=summary,
                custom_name=custom_name,
                custom_version=None,
                mod_uid=mod_uid,
            )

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
            on_accepted=_persist_on_accepted,
        )
        return mod_uid

    def handle_ror2mm_url(
        self,
        ror2mm_url: str,
        game_name: str | None = None,
        on_progress: Any = None,
        on_complete: Any = None,
        on_error: Any = None,
        on_queued: Any = None,
    ) -> str | None:
        """Parse a ror2mm:// URL, resolve package/community, and download the package."""
        parsed = parse_thunderstore_package_url(ror2mm_url)
        if not parsed or not parsed[1] or not parsed[2]:
            err = "Invalid ROR2MM URL format"
            logger.error(err)
            if on_error:
                on_error(err)
            return None

        try:
            summary = self.fetch_package_summary(ror2mm_url)
        except Exception as e:
            err = sanitize_text(f"Failed fetching Thunderstore metadata: {e}")
            logger.error(err)
            if on_error:
                on_error(err)
            return None

        target_game = game_name
        if not target_game:
            from dunamodmanager.core.config import get_active_game_id
            from dunamodmanager.core.plugins.registry import plugin_registry

            community = summary.community or parsed[0]
            plugin = plugin_registry.find_plugin(community) if community else None
            target_game = plugin.game_id if plugin else get_active_game_id()

        try:
            return self._download_from_summary(
                game_id=target_game,
                url_or_slug=ror2mm_url,
                summary=summary,
                version=parsed[3],
                on_progress=on_progress,
                on_complete=on_complete,
                on_error=on_error,
                on_queued=on_queued,
            )
        except Exception as e:
            logger.error("Failed downloading Thunderstore package: %s", e)
            if on_error:
                on_error(sanitize_text(str(e)))
            return None

    def _finalize_sync_from_summary(
        self,
        game_domain: str,
        mod_uid: str,
        summary: ThunderstorePackageSummary,
        meta: dict[str, Any] | None,
        *,
        persist_side_effects: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], None]:
        """Merge files/updates, fetch changelog on version change, and update tags/requirements."""
        provider_ref = ProviderModReference(
            game_domain, ModSourceType.THUNDERSTORE, summary.provider_mod_id
        )
        cat_payloads = [
            {"category_id": self.compute_category_id(cat_name), "name": cat_name}
            for cat_name in summary.categories
        ]
        if persist_side_effects:
            ProviderIdentityService(self.db).for_provider(provider_ref, mod_uid)
        existing_ver = format_version(str(meta.get("version") or "")) if meta else ""
        if (
            existing_ver
            and format_version(summary.latest_version) != existing_ver
            and summary.all_files
        ):
            cl_md = self._fetch_version_changelog(
                summary.namespace,
                summary.name,
                summary.latest_version,
            )
            if cl_md:
                summary.all_files[0]["description"] = cl_md[:2000]

        merged_files, merged_updates = self._merge_with_existing_files(
            game_domain,
            mod_uid,
            summary.all_files,
            summary.file_updates,
        )
        if persist_side_effects:
            self.db.save_mod_requirements(
                game_domain,
                mod_uid,
                ProviderIdentityService(self.db).resolve_requirements(
                    game_domain, mod_uid, summary.requirements
                ),
            )
            if cat_payloads:
                self.db.mods.save_categories(game_domain, cat_payloads)

            if summary.is_deprecated:
                self.ensure_deprecated_system_tag(game_domain)
                self.db.add_mod_tag(game_domain, mod_uid, SYSTEM_TAG_DEPRECATED)
            else:
                self.db.remove_mod_tag(game_domain, mod_uid, SYSTEM_TAG_DEPRECATED)

        resolved_cat = int(meta.get("category_id") or 0) if meta else 0
        if not resolved_cat and summary.categories:
            resolved_cat = self.compute_category_id(summary.categories[0])

        updated_meta: dict[str, Any] = {
            "name": (meta.get("name") if meta and meta.get("name") else None)
            or summary.display_name,
            "version": summary.latest_version,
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
                meta.get("picture_url") if meta and meta.get("picture_url") else summary.picture_url
            ),
            "category_id": resolved_cat,
            "updated_timestamp": max(
                summary.updated_timestamp, int(meta.get("updated_timestamp") or 0) if meta else 0
            ),
            "contains_adult_content": int(meta.get("contains_adult_content") or 0)
            if meta
            else (1 if summary.has_nsfw_content else 0),
            "custom_url": summary.package_url,
            "is_deprecated": summary.is_deprecated,
        }
        if not persist_side_effects:
            updated_meta["_sync_effects"] = {
                "provider_reference": provider_ref,
                "requirements": summary.requirements,
                "categories": cat_payloads,
                "is_deprecated": summary.is_deprecated,
            }
        return updated_meta, merged_files, merged_updates, None

    def sync_mod_from_listing(
        self,
        game_domain: str,
        mod_uid: str,
        listing: dict[str, Any],
        existing_meta: dict[str, Any] | None = None,
        community: str | None = None,
        *,
        persist_side_effects: bool = True,
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]] | None,
        list[dict[str, Any]] | None,
        Exception | None,
    ]:
        """Sync a Thunderstore mod using a pre-fetched PackageListing entry from the bulk index."""
        meta = existing_meta or (
            dict(row) if (row := self.db.get_mod_metadata(game_domain, mod_uid)) else None
        )
        try:
            identity = ProviderIdentityService(self.db).require(
                game_domain, mod_uid, ModSourceType.THUNDERSTORE
            )
            summary = self.summary_from_package_listing(listing, community=community)
            if summary.provider_mod_id.casefold() != str(identity.provider_mod_id).casefold():
                raise ValueError("Package summary does not match the requested identity")
            return self._finalize_sync_from_summary(
                game_domain,
                mod_uid,
                summary,
                meta,
                persist_side_effects=persist_side_effects,
            )
        except Exception as err:
            logger.debug("Thunderstore bulk listing sync failed for %s: %s", mod_uid, err)
            return None, None, None, err

    def sync_mod(
        self,
        game_domain: str,
        mod_uid: str,
        existing_meta: dict[str, Any] | None = None,
        community: str | None = None,
        *,
        persist_side_effects: bool = True,
    ) -> tuple[
        dict[str, Any] | None,
        list[dict[str, Any]] | None,
        list[dict[str, Any]] | None,
        Exception | None,
    ]:
        """Fetch latest metadata, dependencies, and update chain for a Thunderstore mod."""
        meta = existing_meta or (
            dict(row) if (row := self.db.get_mod_metadata(game_domain, mod_uid)) else None
        )
        try:
            identity = ProviderIdentityService(self.db).require(
                game_domain, mod_uid, ModSourceType.THUNDERSTORE
            )
            namespace, name = str(identity.provider_mod_id).split("/")
            parsed = (
                parse_thunderstore_package_url(str(meta.get("custom_url") or "")) if meta else None
            )
            resolved_comm = community or (parsed[0] if parsed else None)
            summary = self.fetch_package_summary(
                f"{namespace}/{name}",
                community=resolved_comm,
                include_readme=False,
            )
            if summary.provider_mod_id.casefold() != str(identity.provider_mod_id).casefold():
                raise ValueError("Package summary does not match the requested identity")
            return self._finalize_sync_from_summary(
                game_domain,
                mod_uid,
                summary,
                meta,
                persist_side_effects=persist_side_effects,
            )
        except Exception as err:
            logger.debug("Thunderstore sync failed for %s: %s", mod_uid, err)
            return None, None, None, err
