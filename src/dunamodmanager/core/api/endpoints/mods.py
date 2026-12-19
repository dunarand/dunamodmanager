"""Mod metadata, file versions, download links, and game resolution endpoints."""

import logging
import threading
from collections.abc import Sequence
from typing import Any

from dunamodmanager.core.api.constants import V1_BASE_URL, V3_BASE_URL

logger = logging.getLogger("dunamodmanager.core.api")


class ModsEndpoint:
    """Endpoints for querying mod details, files, downloads, and game metadata."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self._local_numeric_game_id_cache: dict[str, str] = {}
        self._local_numeric_game_id_cache_lock = threading.Lock()

    def get_mod(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches metadata for a specific mod using v1 API."""
        response = self.client._request_with_backoff(
            "GET",
            f"/games/{game_domain}/mods/{game_scoped_id}.json",
            base_url=V1_BASE_URL,
        )
        data = response.json()
        if isinstance(data, dict):
            # Normalize contains_adult_content to boolean
            data["contains_adult_content"] = bool(data.get("contains_adult_content", False))
        return data

    def get_mod_files(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches files for a specific mod using v1 API."""
        response = self.client._request_with_backoff(
            "GET",
            f"/games/{game_domain}/mods/{game_scoped_id}/files.json",
            base_url=V1_BASE_URL,
        )
        return response.json()

    def get_mod_v3(self, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
        """Fetches metadata for a specific mod using v3 API."""
        response = self.client._request_with_backoff(
            "GET",
            f"/games/{game_domain}/mods/{game_scoped_id}",
            base_url=V3_BASE_URL,
        )
        data = response.json()
        if isinstance(data, dict):
            mod_data = data.get("data", data)
            if isinstance(mod_data, dict):
                adult = bool(
                    mod_data.get("adult_content") or mod_data.get("contains_adult_content", False)
                )
                mod_data["contains_adult_content"] = adult
                data["contains_adult_content"] = adult
        return data

    def get_mods_batch(
        self, game_id_or_domain: str | int, mod_ids: Sequence[str | int]
    ) -> list[dict[str, Any]]:
        """
        Batch resolve mod display details (name, adult_content, status, thumbnail_url)
        via Nexus Mods v3 API (/mods/batch).
        Resolves composite mod UIDs: (numeric_game_id << 32) | mod_id.
        """
        if not mod_ids:
            return []

        numeric_game_id_str = self.client.resolve_numeric_game_id(game_id_or_domain)
        if not numeric_game_id_str or not numeric_game_id_str.isdigit():
            logger.warning(
                "Cannot resolve numeric game ID for '%s'; skipping v3 mods batch",
                game_id_or_domain,
            )
            return []

        numeric_game_id = int(numeric_game_id_str)
        results: list[dict[str, Any]] = []

        chunk_size = 1000
        valid_numeric_ids = [int(m) for m in mod_ids if str(m).isdigit()]
        for i in range(0, len(valid_numeric_ids), chunk_size):
            chunk = valid_numeric_ids[i : i + chunk_size]
            composite_map: dict[str, int] = {
                str((numeric_game_id << 32) | mid): mid for mid in chunk
            }
            try:
                response = self.client._request_with_backoff(
                    "POST",
                    "/mods/batch",
                    base_url=V3_BASE_URL,
                    json={"mod_ids": list(composite_map.keys())},
                )
                data = response.json()
                mods_list = data.get("data", {}).get("mods", [])
                for mod_info in mods_list:
                    comp_id = str(mod_info.get("id", ""))
                    original_mod_id = composite_map.get(comp_id)
                    if original_mod_id is not None:
                        mod_info["mod_id"] = str(original_mod_id)
                    mod_info["contains_adult_content"] = bool(mod_info.get("adult_content", False))
                    results.append(mod_info)
            except Exception as e:
                logger.warning(
                    "Failed to fetch v3 mods batch for game '%s' (chunk %d-%d): %s",
                    game_id_or_domain,
                    i,
                    i + len(chunk),
                    e,
                )

        return results

    def get_download_link(
        self,
        game_domain: str,
        game_scoped_id: str,
        file_id: str,
        key: str | None = None,
        expires: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch the temporary CDN download links for a specific file."""
        params = {}
        if key and expires:
            params["key"] = key
            params["expires"] = expires

        response = self.client._request_with_backoff(
            "GET",
            (f"/games/{game_domain}/mods/{game_scoped_id}/files/{file_id}/download_link.json"),
            base_url=V1_BASE_URL,
            params=params,
        )
        return response.json()

    def get_mod_file_versions_batch(self, version_ids: list[str]) -> dict[str, Any]:
        """Batch fetch mod file versions using v3 API."""
        response = self.client._request_with_backoff(
            "POST",
            "/mod-file-versions/batch",
            json={"mod_file_version_ids": version_ids},
        )
        return response.json()

    def get_game_info(self, game_id: str) -> dict[str, Any]:
        """Fetches game info, including categories using v1 API."""
        response = self.client._request_with_backoff(
            "GET", f"/games/{game_id}.json", base_url=V1_BASE_URL
        )
        info = response.json()
        if isinstance(info, dict):
            self._remember_numeric_game_id(str(game_id).strip(), info.get("id"))
        return info

    def _remember_numeric_game_id(self, game_key: str, numeric_id: Any) -> str:
        """Share game IDs from game-info fetches without caching mutable game details."""
        cache = getattr(self.client, "_numeric_game_id_cache", None)
        lock = getattr(self.client, "_numeric_game_id_cache_lock", None)
        if not isinstance(cache, dict) or lock is None:
            cache = self._local_numeric_game_id_cache
            lock = self._local_numeric_game_id_cache_lock
        value = str(numeric_id).strip()
        with lock:
            if value.isascii() and value.isdecimal() and int(value) > 0:
                return cache.setdefault(game_key, value)
            return cache.get(game_key, game_key)

    def resolve_numeric_game_id(self, game_id_or_domain: str | int) -> str:
        """Resolve a game domain name or ID to numeric game ID string."""
        str_val = str(game_id_or_domain).strip()
        if str_val.isdigit():
            return str_val

        cache = getattr(self.client, "_numeric_game_id_cache", None)
        lock = getattr(self.client, "_numeric_game_id_cache_lock", None)
        if not isinstance(cache, dict) or lock is None:
            cache = self._local_numeric_game_id_cache
            lock = self._local_numeric_game_id_cache_lock
        with lock:
            cached = cache.get(str_val)
        if cached is not None:
            return cached

        info = self.client.get_game_info(str_val)
        return self._remember_numeric_game_id(str_val, info.get("id"))


def get_mod(client: Any, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
    return ModsEndpoint(client).get_mod(game_domain, game_scoped_id)


def get_mod_files(client: Any, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
    return ModsEndpoint(client).get_mod_files(game_domain, game_scoped_id)


def get_mod_v3(client: Any, game_domain: str, game_scoped_id: str) -> dict[str, Any]:
    return ModsEndpoint(client).get_mod_v3(game_domain, game_scoped_id)


def get_mods_batch(
    client: Any, game_id_or_domain: str | int, mod_ids: Sequence[str | int]
) -> list[dict[str, Any]]:
    return ModsEndpoint(client).get_mods_batch(game_id_or_domain, mod_ids)


def get_download_link(
    client: Any,
    game_domain: str,
    game_scoped_id: str,
    file_id: str,
    key: str | None = None,
    expires: str | None = None,
) -> list[dict[str, Any]]:
    return ModsEndpoint(client).get_download_link(
        game_domain, game_scoped_id, file_id, key=key, expires=expires
    )


def get_mod_file_versions_batch(client: Any, version_ids: list[str]) -> dict[str, Any]:
    return ModsEndpoint(client).get_mod_file_versions_batch(version_ids)


def get_game_info(client: Any, game_id: str) -> dict[str, Any]:
    return ModsEndpoint(client).get_game_info(game_id)


def resolve_numeric_game_id(client: Any, game_id_or_domain: str | int) -> str:
    return ModsEndpoint(client).resolve_numeric_game_id(game_id_or_domain)
