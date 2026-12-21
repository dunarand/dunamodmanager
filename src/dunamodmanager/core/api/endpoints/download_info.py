"""Bounded, independently validated metadata and requirement reads for downloads."""

import logging
import threading
from collections.abc import Sequence
from typing import Any

import requests

from dunamodmanager.core.api.constants import V2_GRAPHQL_URL
from dunamodmanager.core.api.endpoints.mods import _MOD_METADATA_FIELDS, MOD_METADATA_BATCH_SIZE
from dunamodmanager.core.api.endpoints.requirements import (
    _REQUIREMENT_FIELDS,
    REQUIREMENTS_BATCH_SIZE,
    _require_success,
)
from dunamodmanager.core.api.transport import RateLimitError

logger = logging.getLogger("dunamodmanager.core.api")
DOWNLOAD_INFO_BATCH_SIZE = min(MOD_METADATA_BATCH_SIZE, REQUIREMENTS_BATCH_SIZE)
_METADATA_FIELDS = {
    "gameId",
    "modId",
    "status",
    "name",
    "version",
    "author",
    "description",
    "pictureUrl",
    "adultContent",
    "updatedAt",
    "modCategory",
}
_REQUIREMENTS_FIELDS = {
    "gameId",
    "modId",
    "name",
    "legacyModRequirementsEnabled",
    "modRequirements",
}


class DownloadInfoEndpoint:
    """Read requested portions without conflating missing data with empty results."""

    def __init__(self, client: Any) -> None:
        self.client = client

    def get_mod_download_info_batch(
        self,
        game_domain: str,
        mod_ids: Sequence[str],
        *,
        metadata_ids: set[str] | None = None,
        requirement_ids: set[str] | None = None,
        allow_v3_fallback: bool = True,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return valid portions; operational per-portion failures appear in ``errors``.

        Missing portions need repair. Transport failures are not semantic misses and
        must not initiate another automatic network retry after transport exhaustion.
        A deterministic query-shape rejection marks remaining IDs ``unsupported``
        so the caller can select existing compatible batch operations instead.
        """
        ids = list(dict.fromkeys(mod_ids))
        metadata = set(ids) if metadata_ids is None else metadata_ids
        requirements = set(ids) if requirement_ids is None else requirement_ids
        ids = [mid for mid in ids if mid in metadata or mid in requirements]
        results: dict[str, dict[str, Any]] = {}
        if not ids or (cancel_token and cancel_token.is_set()):
            return results
        game_id = str(self.client.resolve_numeric_game_id(game_domain))
        for start in range(0, len(ids), DOWNLOAD_INFO_BATCH_SIZE):
            if cancel_token and cancel_token.is_set():
                break
            chunk = ids[start : start + DOWNLOAD_INFO_BATCH_SIZE]
            declarations = ["$gameId: ID!"]
            variables = {"gameId": game_id}
            fields = []
            for index, mid in enumerate(chunk):
                declarations.append(f"$modId{index}: ID!")
                variables[f"modId{index}"] = mid
                portions = ["gameId modId"]
                if mid in metadata:
                    portions.append(_MOD_METADATA_FIELDS)
                if mid in requirements:
                    portions.append(_REQUIREMENT_FIELDS)
                fields.append(
                    f"mod_{index}: mod(gameId: $gameId, modId: $modId{index}) {{"
                    + "\n".join(portions)
                    + "}"
                )
            try:
                response = self.client._request_with_backoff(
                    "POST",
                    "",
                    base_url=V2_GRAPHQL_URL,
                    read_only_graphql=True,
                    json={
                        "query": "query GetModDownloadInfoBatch("
                        + ", ".join(declarations)
                        + ") {"
                        + "\n".join(fields)
                        + "}",
                        "variables": variables,
                    },
                )
                _require_success(response)
                payload = response.json()
            except (requests.RequestException, RateLimitError, ValueError) as error:
                if (
                    isinstance(error, requests.HTTPError)
                    and error.response is not None
                    and error.response.status_code in (400, 413, 422)
                ):
                    for mid in ids[start:]:
                        results[mid] = {"unsupported": True}
                    return results
                self._record_remaining_errors(results, ids[start:], metadata, requirements, error)
                return results
            if not isinstance(payload, dict):
                continue
            raw_errors = payload.get("errors")
            errors = [] if raw_errors is None else raw_errors
            if isinstance(errors, list) and any(
                isinstance(error, dict)
                and error.get("path") in (None, [])
                and isinstance(error.get("extensions"), dict)
                and error["extensions"].get("code") == "GRAPHQL_VALIDATION_FAILED"
                for error in errors
            ):
                for mid in ids[start:]:
                    results[mid] = {"unsupported": True}
                return results
            if not isinstance(payload.get("data"), dict):
                continue
            if not isinstance(errors, list) or any(
                not isinstance(error, dict)
                or not isinstance(error.get("path"), list)
                or not error["path"]
                or not isinstance(error["path"][0], str)
                for error in errors
            ):
                continue
            for index, mid in enumerate(chunk):
                if cancel_token and cancel_token.is_set():
                    return results
                alias = f"mod_{index}"
                data = payload["data"].get(alias)
                if not isinstance(data, dict) or str(data.get("gameId")) != game_id:
                    continue
                paths = [error["path"][1:] for error in errors if error["path"][0] == alias]
                result: dict[str, Any] = {}
                if mid in metadata and not self._rejected(paths, _METADATA_FIELDS):
                    try:
                        result["metadata"] = self.client._mods._normalize_mod_metadata(
                            data, game_id, mid
                        )
                    except (ValueError, TypeError) as error:
                        logger.debug("Download metadata for %s needs repair: %s", mid, error)
                if mid in requirements and not self._rejected(paths, _REQUIREMENTS_FIELDS):
                    endpoint = self.client._requirements
                    if endpoint._is_complete_mod_shape(mid, data):
                        try:
                            complete = endpoint._complete_requirement_pages(
                                game_id, mid, data, cancel_token
                            )
                            if cancel_token and cancel_token.is_set():
                                return results
                            result["requirements"] = endpoint._parse_mod_requirements(
                                game_domain, mid, game_id, complete, allow_v3_fallback
                            )
                        except (requests.RequestException, RateLimitError) as error:
                            result["errors"] = {"requirements": error}
                            if not (
                                isinstance(error, requests.HTTPError)
                                and error.response is not None
                                and error.response.status_code in (404, 410)
                            ):
                                results[mid] = result
                                self._record_remaining_errors(
                                    results,
                                    ids[start + index + 1 :],
                                    metadata,
                                    requirements,
                                    error,
                                )
                                return results
                        except (ValueError, TypeError) as error:
                            logger.debug("Download requirements for %s need repair: %s", mid, error)
                if cancel_token and cancel_token.is_set():
                    return results
                if result:
                    results[mid] = result
        return results

    @staticmethod
    def _record_remaining_errors(
        results: dict[str, dict[str, Any]],
        mod_ids: Sequence[str],
        metadata_ids: set[str],
        requirement_ids: set[str],
        error: Exception,
    ) -> None:
        for mid in mod_ids:
            error_portions: dict[str, Any] = {}
            if mid in metadata_ids:
                error_portions["metadata"] = error
            if mid in requirement_ids:
                error_portions["requirements"] = error
            results[mid] = {"errors": error_portions}

    @staticmethod
    def _rejected(paths: list[list[Any]], consumed: set[str]) -> bool:
        return any(
            not path
            or not isinstance(path[0], str)
            or path[0] in consumed
            or path[0] not in _METADATA_FIELDS | _REQUIREMENTS_FIELDS
            for path in paths
        )
