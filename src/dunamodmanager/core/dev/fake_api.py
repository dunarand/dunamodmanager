"""Synthetic Nexus Mods API client for offline testing and GUI simulation."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Sequence

from dunamodmanager.core.dev.archive_server import build_archive_url
from dunamodmanager.core.dev.catalog import (
    ScenarioCatalog,
    get_scenario_state,
    load_scenario_catalog,
)

logger = logging.getLogger(__name__)


def _resolve_scenario_picture_url(url: str | None) -> str | None:
    """Adjust fixed-port picture URLs to the active bound archive/media server port."""
    if not url:
        return url
    try:
        from dunamodmanager.core.dev import dev_harness

        actual_port = dev_harness.archive_server_port
        if actual_port != 8765:
            return url.replace("127.0.0.1:8765", f"127.0.0.1:{actual_port}").replace(
                "localhost:8765", f"127.0.0.1:{actual_port}"
            )
    except Exception as e:
        logger.debug("Failed resolving scenario picture url port: %s", e)
    return url


class FakeNexusClient:
    """Mock Nexus Mods API client conforming to the NexusAPIClient protocol."""

    def __init__(self) -> None:
        self.daily_remaining: int = 2500
        self.daily_limit: int = 2500
        self.hourly_remaining: int = 100
        self.hourly_limit: int = 100
        self.is_premium: bool = False
        self.simulate_rate_limit: bool = False
        self.simulate_network_error: bool = False
        self._lock = threading.Lock()
        self.tracked_mods: set[str] = set()
        self.endorsed_mods: dict[str, str] = {}
        self._scenario_catalog: ScenarioCatalog | None = None
        self._scenario_mtime: float = 0.0
        self._scenario_path: Path | None = None
        self._scenario_phase: str = "installed"

    def _sync_scenario_catalog(self) -> tuple[ScenarioCatalog | None, str]:
        """Synchronize active scenario catalog and current test phase."""
        from dunamodmanager.core.dev import dev_harness

        if threading.current_thread() is threading.main_thread():
            return dev_harness.scenario_catalog_snapshot

        if dev_harness.is_scenario_initializing:
            dev_harness.wait_for_scenario_runtime()
        dev_harness.sync_scenario_runtime()
        with self._lock:
            cat_path, phase = get_scenario_state()
            if cat_path is None:
                self._scenario_catalog = None
                self._scenario_path = None
                self._scenario_mtime = 0.0
                return None, phase

            try:
                curr_mtime = cat_path.stat().st_mtime
                if (
                    self._scenario_catalog is None
                    or self._scenario_path != cat_path
                    or self._scenario_mtime != curr_mtime
                ):
                    self._scenario_catalog = load_scenario_catalog(cat_path)
                    self._scenario_path = cat_path
                    self._scenario_mtime = curr_mtime
                    logger.info(
                        "Loaded scenario catalog '%s' (%s mods, phase: %s)",
                        self._scenario_catalog.scenario,
                        len(self._scenario_catalog.mods),
                        phase,
                    )
            except Exception as e:
                logger.warning("Failed to load scenario catalog from %s: %s", cat_path, e)
                self._scenario_catalog = None

            self._scenario_phase = phase
            return self._scenario_catalog, self._scenario_phase

    def _check_simulation_errors(self) -> None:
        """Raise simulated network or rate limit errors if configured."""
        if self.simulate_network_error:
            import requests

            raise requests.RequestException(
                "Simulated network connection failure (DMM_DEV_FAKE_API)"
            )
        if self.simulate_rate_limit:
            self.hourly_remaining = 0
            from dunamodmanager.core.api.transport import RateLimitError

            raise RateLimitError("Simulated HTTP 429: Nexus Mods hourly rate limit exceeded")

    def validate_key(self, api_key: str | None = None) -> dict[str, Any]:
        """Simulate user validation."""
        self._check_simulation_errors()
        return {
            "user_id": 99999,
            "name": "SimulatedDeveloper",
            "is_premium": self.is_premium,
            "is_supporter": True,
            "email": "dev@example.local",
            "profile_url": "https://example.local/users/99999",
        }

    def validate_user(self) -> dict[str, Any]:
        """Validate authenticated user credentials and return profile metadata."""
        return self.validate_key()

    def get_account_info(self) -> dict[str, Any]:
        """Alias for validate_user returning user profile and quota info."""
        return self.validate_user()

    def check_api_limits(self) -> dict[str, Any]:
        """Fetches and returns current API limits and user info."""
        self._check_simulation_errors()
        return {
            "is_premium": self.is_premium,
            "daily_remaining": self.daily_remaining,
            "daily_limit": self.daily_limit,
            "hourly_remaining": self.hourly_remaining,
            "hourly_limit": self.hourly_limit,
            "user": self.validate_user(),
        }

    def update_api_limits(self) -> None:
        """Simulate updating rate limits."""
        self._check_simulation_errors()

    def log_api_limits(self) -> None:
        """Simulate logging API limits."""
        logger.debug(
            "Fake API Limits: Daily=%d/%d, Hourly=%d/%d",
            self.daily_remaining,
            self.daily_limit,
            self.hourly_remaining,
            self.hourly_limit,
        )

    def get_game_info(self, game_id: str) -> dict[str, Any]:
        """Simulate game info lookup."""
        self._check_simulation_errors()
        return {
            "id": 1001,
            "name": f"Simulated Game ({game_id})",
            "domain_name": game_id,
            "categories": [
                {"category_id": 1, "name": "Visuals and Graphics"},
                {"category_id": 2, "name": "Gameplay and Mechanics"},
                {"category_id": 3, "name": "Audio and Music"},
                {"category_id": 4, "name": "User Interface"},
            ],
        }

    def resolve_numeric_game_id(self, game_id_or_domain: str | int) -> str:
        """Simulate numeric game ID resolution."""
        return "1001"

    def get_mod(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Simulate fetching mod details via v1 API."""
        self._check_simulation_errors()
        now = int(time.time())

        catalog, phase = self._sync_scenario_catalog()
        if catalog:
            sc_mod = catalog.get_mod(game_scoped_id)
            if sc_mod:
                rev = sc_mod.get_revision(phase)
                return {
                    "mod_id": sc_mod.mod_id,
                    "name": sc_mod.name,
                    "summary": rev.summary or sc_mod.name,
                    "description": rev.description or rev.summary or sc_mod.name,
                    "picture_url": _resolve_scenario_picture_url(rev.picture_url)
                    or "https://example.local/images/cover.jpg",
                    "version": rev.version,
                    "author": rev.author or sc_mod.author,
                    "uploaded_timestamp": now - 86400,
                    "updated_timestamp": now - 3600,
                    "created_timestamp": now - (30 * 86400),
                    "category_id": 1,
                    "contains_adult_content": False,
                    "status": "published",
                    "available": True,
                    "user": {"member_id": 99999, "name": rev.author or sc_mod.author},
                    "endorsement_count": 420,
                }

        return {
            "mod_id": int(game_scoped_id) if str(game_scoped_id).isdigit() else 999,
            "name": f"Simulated Mod {game_scoped_id}",
            "summary": "High-fidelity simulated mod metadata for offline UI development.",
            "description": "Comprehensive simulated mod description with detailed features.",
            "picture_url": "https://example.local/images/cover.jpg",
            "version": "1.2.0",
            "author": "Simulated Mod Author",
            "uploaded_timestamp": now - 86400,
            "updated_timestamp": now - 3600,
            "created_timestamp": now - (30 * 86400),
            "category_id": 1,
            "contains_adult_content": False,
            "status": "published",
            "available": True,
            "user": {"member_id": 99999, "name": "Simulated Mod Author"},
            "endorsement_count": 420,
        }

    def get_mod_v3(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Simulate fetching mod details via v3 API."""
        return self.get_mod(game_domain, game_scoped_id)

    def get_mod_files(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Simulate fetching file listings for a mod."""
        self._check_simulation_errors()
        now = int(time.time())

        catalog, phase = self._sync_scenario_catalog()
        if catalog:
            sc_mod = catalog.get_mod(game_scoped_id)
            if sc_mod:
                rev = sc_mod.get_revision(phase)
                file_names = {
                    file.file_id: file.file_name
                    for revision in sc_mod.revisions.values()
                    for file in revision.files
                }
                return {
                    # Catalogs do not declare upload dates; represent that absence explicitly.
                    "files": [
                        dict(file.to_nexus_file_dict(), uploaded_timestamp=None)
                        for file in rev.files
                    ],
                    "file_updates": [
                        dict(
                            update.to_dict(),
                            old_file_name=file_names.get(update.old_file_id),
                            new_file_name=file_names.get(update.new_file_id),
                        )
                        for update in rev.file_updates
                    ],
                }

        return {
            "files": [
                {
                    "file_id": 10001,
                    "name": f"Simulated Mod {game_scoped_id} - Main Release",
                    "version": "1.2.0",
                    "category_id": 1,
                    "category_name": "MAIN",
                    "is_primary": True,
                    "size_kb": 51200,
                    "size_in_bytes": 52428800,
                    "file_name": f"mod_{game_scoped_id}_v1.2.0.zip",
                    "uploaded_timestamp": now - 3600,
                    "description": "Main release archive containing core textures and binaries.",
                    "mod_version": "1.2.0",
                },
                {
                    "file_id": 10002,
                    "name": f"Simulated Mod {game_scoped_id} - Optional 4K Textures",
                    "version": "1.2.0",
                    "category_id": 3,
                    "category_name": "OPTIONAL",
                    "is_primary": False,
                    "size_kb": 204800,
                    "size_in_bytes": 209715200,
                    "file_name": f"mod_{game_scoped_id}_4k_textures.zip",
                    "uploaded_timestamp": now - 1800,
                    "description": "Optional ultra-resolution texture pack.",
                    "mod_version": "1.2.0",
                },
            ],
            "file_updates": [],
        }

    def get_download_link(
        self,
        game_domain: str,
        game_scoped_id: str,
        file_id: str,
        key: str | None = None,
        expires: str | None = None,
    ) -> list[dict[str, Any]]:
        """Simulate generating CDN download links."""
        self._check_simulation_errors()

        catalog, phase = self._sync_scenario_catalog()
        if catalog:
            sc_mod = catalog.get_mod(game_scoped_id)
            if sc_mod:
                rev = sc_mod.get_revision(phase)
                file_name = f"mod_{game_scoped_id}_{file_id}.zip"
                for f in rev.files:
                    if str(f.file_id) == str(file_id):
                        file_name = f.file_name
                        break
                from dunamodmanager.core.dev import dev_harness

                port = dev_harness.archive_server_port
                archive_url = build_archive_url(
                    "127.0.0.1", port, game_scoped_id, file_id, file_name
                )
                return [
                    {
                        "name": "Scenario Loopback CDN",
                        "short_name": "ScenarioCDN",
                        "URI": archive_url,
                    }
                ]

        return [
            {
                "name": "Nexus CDN (Simulated)",
                "short_name": "Nexus",
                "URI": f"https://example.local/downloads/{game_domain}/{game_scoped_id}/{file_id}.zip",
            }
        ]

    def get_mods_batch(
        self, game_id_or_domain: str | int, mod_ids: Sequence[str | int]
    ) -> list[dict[str, Any]]:
        """Simulate batch mod detail lookups."""
        self._check_simulation_errors()
        catalog, phase = self._sync_scenario_catalog()
        res: list[dict[str, Any]] = []
        for mid in mod_ids:
            sc_mod = catalog.get_mod(mid) if catalog else None
            if sc_mod:
                rev = sc_mod.get_revision(phase)
                res.append(
                    {
                        "uid": sc_mod.mod_id,
                        "mod_id": sc_mod.mod_id,
                        "name": sc_mod.name,
                        "adult_content": False,
                        "status": "published",
                        "thumbnail_url": _resolve_scenario_picture_url(rev.picture_url)
                        or "https://example.local/images/thumb.jpg",
                    }
                )
            else:
                res.append(
                    {
                        "uid": int(mid) if str(mid).isdigit() else 999,
                        "mod_id": int(mid) if str(mid).isdigit() else 999,
                        "name": f"Simulated Mod {mid}",
                        "adult_content": False,
                        "status": "published",
                        "thumbnail_url": "https://example.local/images/thumb.jpg",
                    }
                )
        return res

    def get_mod_file_versions_batch(self, version_ids: list[str]) -> dict[str, Any]:
        """Simulate batch mod file version lookup."""
        self._check_simulation_errors()
        catalog, phase = self._sync_scenario_catalog()
        out: dict[str, Any] = {}
        target_fids = set(str(vid) for vid in version_ids)

        if catalog:
            for sc_mod in catalog.mods:
                rev = sc_mod.get_revision(phase)
                for f in rev.files:
                    fid_str = str(f.file_id)
                    if fid_str in target_fids:
                        out[fid_str] = {"version": f.version, "name": f.file_name}

        for vid in version_ids:
            if vid not in out:
                out[vid] = {"version": "1.2.0", "name": f"File {vid}"}
        return out

    def endorse_mod(
        self, game_domain: str, mod_id: str | int, version: str | None = None
    ) -> dict[str, Any]:
        """Simulate mod endorsement."""
        self._check_simulation_errors()
        self.endorsed_mods[str(mod_id)] = version or "1.0.0"
        return {"status": "success", "message": f"Mod {mod_id} endorsed successfully"}

    def abstain_mod(
        self, game_domain: str, mod_id: str | int, version: str | None = None
    ) -> dict[str, Any]:
        """Simulate mod endorsement abstention."""
        self._check_simulation_errors()
        self.endorsed_mods.pop(str(mod_id), None)
        return {"status": "success", "message": f"Mod {mod_id} abstained successfully"}

    def get_user_endorsements(self) -> list[dict[str, Any]]:
        """Simulate listing user endorsements."""
        self._check_simulation_errors()
        return [{"mod_id": int(m), "version": v} for m, v in self.endorsed_mods.items()]

    def track_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Simulate mod tracking."""
        self._check_simulation_errors()
        self.tracked_mods.add(str(mod_id))
        return {"status": "success", "message": f"Mod {mod_id} tracked successfully"}

    def untrack_mod(self, game_domain: str, mod_id: str | int) -> dict[str, Any]:
        """Simulate untracking a mod."""
        self._check_simulation_errors()
        self.tracked_mods.discard(str(mod_id))
        return {"status": "success", "message": f"Mod {mod_id} untracked successfully"}

    def get_tracked_mods(self) -> list[dict[str, Any]]:
        """Simulate retrieving tracked mod list."""
        self._check_simulation_errors()
        return [{"mod_id": int(m), "domain_name": "test_game"} for m in self.tracked_mods]

    def get_mod_requirements(
        self,
        game_id_or_domain: str | int,
        mod_id: str | int,
        allow_v3_fallback: bool = True,
    ) -> dict[str, Any]:
        """Simulate mod dependency and requirements lookup."""
        self._check_simulation_errors()

        catalog, phase = self._sync_scenario_catalog()
        if catalog:
            sc_mod = catalog.get_mod(mod_id)
            if sc_mod:
                rev = sc_mod.get_revision(phase)
                nexus_reqs = [r.to_nexus_dict() for r in rev.requirements]
                return {
                    "mod_id": str(sc_mod.mod_id),
                    "mod_name": sc_mod.name,
                    "nexus_requirements": nexus_reqs,
                    "nexusRequirements": [
                        {
                            "modId": r.mod_id,
                            "modName": r.mod_name or f"Requirement {r.mod_id}",
                            "gameId": 1001,
                            "notes": r.notes,
                        }
                        for r in rev.requirements
                    ],
                    "externalRequirements": [],
                    "dlc_requirements": [],
                    "dlcRequirements": [],
                    "mods_requiring_this_mod": [],
                }

        return {
            "nexusRequirements": [
                {
                    "modId": 100,
                    "modName": "Simulated Script Extender Core",
                    "gameId": 1001,
                    "notes": "Essential runtime dependency.",
                }
            ],
            "externalRequirements": [],
        }

    def close(self) -> None:
        """Close simulated client."""
        pass


class FakeThunderstoreClient:
    """Mock Thunderstore API client for offline testing and GUI simulation."""

    def __init__(self) -> None:
        self.simulate_network_error: bool = False
        self.simulate_rate_limit: bool = False
        self._lock = threading.Lock()

    def _check_simulation_errors(self) -> None:
        """Raise simulated network or rate limit errors if configured."""
        if self.simulate_network_error:
            import requests

            raise requests.RequestException(
                "Simulated network connection failure (DMM_DEV_FAKE_API)"
            )
        if self.simulate_rate_limit:
            from dunamodmanager.core.api.transport import RateLimitError

            raise RateLimitError("Simulated HTTP 429: Thunderstore rate limit exceeded")

    def get_package(self, namespace: str, name: str) -> dict[str, Any]:
        """Simulate fetching package summary for a namespace and package name."""
        self._check_simulation_errors()
        now_iso = "2026-10-01T12:00:00.000000Z"
        canonical_key = f"{namespace.strip().lower()}/{name.strip().lower()}"

        if canonical_key in (
            "denikson/bepinexpack_valheim",
            "denikson/bepinexpack-valheim",
        ):
            return {
                "namespace": "denikson",
                "name": "BepInExPack_Valheim",
                "full_name": "denikson-BepInExPack_Valheim",
                "owner": "denikson",
                "package_url": "https://thunderstore.io/package/denikson/BepInExPack_Valheim/",
                "date_created": "2021-02-14T18:07:34.498403Z",
                "date_updated": now_iso,
                "rating_score": 420,
                "is_pinned": True,
                "is_deprecated": False,
                "total_downloads": 483647,
                "latest": {
                    "namespace": "denikson",
                    "name": "BepInExPack_Valheim",
                    "version_number": "5.4.2351",
                    "full_name": "denikson-BepInExPack_Valheim-5.4.2351",
                    "description": "BepInEx pack for Valheim. Preconfigured entry point.",
                    "icon": "https://example.local/icons/denikson-BepInExPack_Valheim.png",
                    "dependencies": [],
                    "download_url": "https://example.local/package/download/denikson/BepInExPack_Valheim/5.4.2351/",
                    "downloads": 483647,
                    "date_created": now_iso,
                    "website_url": "https://github.com/valheim-modding/BepInExPack",
                    "is_active": True,
                },
                "community_listings": [
                    {
                        "community": "valheim",
                        "has_nsfw_content": False,
                        "categories": ["Tools", "Core"],
                    }
                ],
            }

        # Generic package synthesizer
        clean_ns = namespace.strip()
        clean_name = name.strip()
        return {
            "namespace": clean_ns,
            "name": clean_name,
            "full_name": f"{clean_ns}-{clean_name}",
            "owner": clean_ns,
            "package_url": f"https://thunderstore.io/package/{clean_ns}/{clean_name}/",
            "date_created": "2024-01-01T00:00:00.000000Z",
            "date_updated": now_iso,
            "rating_score": 100,
            "is_pinned": False,
            "is_deprecated": False,
            "total_downloads": 1000,
            "latest": {
                "namespace": clean_ns,
                "name": clean_name,
                "version_number": "1.0.0",
                "full_name": f"{clean_ns}-{clean_name}-1.0.0",
                "description": f"Simulated Thunderstore mod {clean_name} by {clean_ns}.",
                "icon": "https://example.local/icons/mod.png",
                "dependencies": [],
                "download_url": f"https://example.local/package/download/{clean_ns}/{clean_name}/1.0.0/",
                "downloads": 1000,
                "date_created": now_iso,
                "website_url": f"https://example.local/{clean_ns}/{clean_name}",
                "is_active": True,
            },
            "community_listings": [
                {
                    "community": "valheim",
                    "has_nsfw_content": False,
                    "categories": ["Mods"],
                }
            ],
        }

    def get_package_version(self, namespace: str, name: str, version: str) -> dict[str, Any]:
        """Simulate fetching specific pinned version metadata."""
        self._check_simulation_errors()
        now_iso = "2026-10-01T12:00:00.000000Z"
        clean_ns = namespace.strip()
        clean_name = name.strip()
        clean_ver = version.strip()

        return {
            "namespace": clean_ns,
            "name": clean_name,
            "version_number": clean_ver,
            "full_name": f"{clean_ns}-{clean_name}-{clean_ver}",
            "description": f"Simulated version {clean_ver} of {clean_name}.",
            "icon": "https://example.local/icons/mod.png",
            "dependencies": [],
            "download_url": f"https://example.local/package/download/{clean_ns}/{clean_name}/{clean_ver}/",
            "downloads": 500,
            "date_created": now_iso,
            "website_url": f"https://example.local/{clean_ns}/{clean_name}",
            "is_active": True,
        }

    def get_package_readme(
        self, namespace: str, name: str, version: str | None = None
    ) -> dict[str, str]:
        """Simulate fetching package Markdown README."""
        self._check_simulation_errors()
        return {
            "markdown": (
                f"# {name.replace('_', ' ')}\n\n"
                f"Simulated Thunderstore README documentation for `{namespace}/{name}`."
            )
        }

    def get_package_changelog(self, namespace: str, name: str, version: str) -> dict[str, str]:
        """Simulate fetching version Markdown changelog."""
        self._check_simulation_errors()
        return {
            "markdown": (
                f"## {version}\n\n"
                f"- Simulated changelog entry for `{namespace}/{name}` version {version}."
            )
        }

    def get_package_metrics(self, namespace: str, name: str) -> dict[str, Any]:
        """Simulate fetching package metrics (downloads, rating)."""
        self._check_simulation_errors()
        return {
            "downloads": 483647,
            "rating_score": 420,
            "latest_version": "5.4.2351",
        }

    def get_community_index(self, community: str) -> list[dict[str, Any]]:
        """Simulate fetching bulk community package listings."""
        self._check_simulation_errors()
        now_iso = "2026-10-01T12:00:00.000000Z"
        return [
            {
                "name": "BepInExPack_Valheim",
                "namespace": "denikson",
                "owner": "denikson",
                "full_name": "denikson-BepInExPack_Valheim",
                "package_url": "https://thunderstore.io/package/denikson/BepInExPack_Valheim/",
                "date_created": "2021-02-14T18:07:34.498403Z",
                "date_updated": now_iso,
                "rating_score": 420,
                "is_pinned": True,
                "is_deprecated": False,
                "has_nsfw_content": False,
                "categories": ["Tools", "Core"],
                "versions": [
                    {
                        "name": "BepInExPack_Valheim",
                        "namespace": "denikson",
                        "version_number": "5.4.2351",
                        "full_name": "denikson-BepInExPack_Valheim-5.4.2351",
                        "description": "BepInEx pack for Valheim. Preconfigured entry point.",
                        "icon": "https://example.local/icons/denikson-BepInExPack_Valheim.png",
                        "dependencies": [],
                        "download_url": "https://example.local/package/download/denikson/BepInExPack_Valheim/5.4.2351/",
                        "file_size": 25000000,
                        "downloads": 483647,
                        "date_created": now_iso,
                        "website_url": "https://github.com/valheim-modding/BepInExPack",
                        "is_active": True,
                    }
                ],
            }
        ]
