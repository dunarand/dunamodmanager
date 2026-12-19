"""Mod metadata, file versions, download links, and game resolution endpoints."""

import logging
import re
import threading
from collections.abc import Sequence
from typing import Any

from dunamodmanager.core.api.constants import V1_BASE_URL, V2_GRAPHQL_URL, V3_BASE_URL
from dunamodmanager.core.utils.formatting import parse_iso_timestamp

logger = logging.getLogger("dunamodmanager.core.api")

# Local bound for complete metadata reads, independent of provider query limits.
MOD_METADATA_BATCH_SIZE = 4
_MOD_METADATA_FIELDS = """
    gameId modId status name version author description pictureUrl adultContent updatedAt
    modCategory { categoryId gameId }
"""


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

    def get_mod_metadata_batch(
        self,
        game_domain: str,
        mod_ids: Sequence[str],
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Fetch persisted metadata fields; omitted IDs require the existing REST lookup."""
        results: dict[str, dict[str, Any]] = {}
        ids = list(dict.fromkeys(mod_ids))
        if not ids or (cancel_token and cancel_token.is_set()):
            return results
        game_id = self.client.resolve_numeric_game_id(game_domain)
        for start in range(0, len(ids), MOD_METADATA_BATCH_SIZE):
            if cancel_token and cancel_token.is_set():
                break
            chunk = ids[start : start + MOD_METADATA_BATCH_SIZE]
            declarations = ["$gameId: ID!"]
            fields = []
            variables = {"gameId": str(game_id)}
            for index, mod_id in enumerate(chunk):
                declarations.append(f"$modId{index}: ID!")
                variables[f"modId{index}"] = mod_id
                fields.append(
                    f"mod_{index}: mod(gameId: $gameId, modId: $modId{index}) {{"
                    + _MOD_METADATA_FIELDS
                    + "}"
                )
            response = self.client._request_with_backoff(
                "POST",
                "",
                base_url=V2_GRAPHQL_URL,
                read_only_graphql=True,
                json={
                    "query": "query GetModMetadataBatch("
                    + ", ".join(declarations)
                    + ") {"
                    + "\n".join(fields)
                    + "}",
                    "variables": variables,
                },
            )
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
                continue
            errors = payload.get("errors") or []
            if not isinstance(errors, list) or any(
                not isinstance(error, dict)
                or not isinstance(error.get("path"), list)
                or not error["path"]
                or not isinstance(error["path"][0], str)
                for error in errors
            ):
                continue
            rejected = {error["path"][0] for error in errors}
            for index, mod_id in enumerate(chunk):
                if cancel_token and cancel_token.is_set():
                    return results
                alias = f"mod_{index}"
                if alias in rejected:
                    continue
                try:
                    results[mod_id] = self._normalize_mod_metadata(
                        payload["data"].get(alias), str(game_id), mod_id
                    )
                except ValueError as error:
                    logger.debug("Metadata for %s needs individual REST lookup: %s", mod_id, error)
        return results

    @staticmethod
    def _normalize_mod_metadata(data: Any, game_id: str, mod_id: str) -> dict[str, Any]:
        """Map complete published-mod fields without guessing missing metadata values."""
        if (
            not isinstance(data, dict)
            or str(data.get("gameId")) != game_id
            or str(data.get("modId")) != mod_id
            or data.get("status") != "published"
        ):
            raise ValueError("Missing, unavailable or mismatched metadata")
        mapping = {
            "name": "name",
            "version": "version",
            "author": "author",
            "description": "description",
            "picture_url": "pictureUrl",
        }
        if any(not isinstance(data.get(source), str) for source in mapping.values()):
            raise ValueError("Incomplete metadata strings")
        category = data.get("modCategory")
        if (
            not isinstance(category, dict)
            or str(category.get("gameId")) != game_id
            or type(category.get("categoryId")) is not int
            or category["categoryId"] <= 0
            or type(data.get("adultContent")) is not bool
        ):
            raise ValueError("Incomplete metadata category or adult flag")
        updated = data.get("updatedAt")
        # A timezone-less date must never be interpreted in the host's timezone.
        if not isinstance(updated, str) or not re.search(r"(?:Z|[+-]\d{2}:\d{2})$", updated):
            raise ValueError("Metadata timestamp has no explicit timezone")
        timestamp = parse_iso_timestamp(updated)
        if timestamp is None or timestamp < 0:
            raise ValueError("Invalid metadata timestamp")
        return {
            **{target: data[source] for target, source in mapping.items()},
            "category_id": category["categoryId"],
            "updated_timestamp": int(timestamp),
            "contains_adult_content": data["adultContent"],
        }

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
