"""Endpoints for resolving mod requirements, dependencies, and DLC requisites."""

import logging
import re
import threading
from collections.abc import Sequence
from typing import Any

import requests

from dunamodmanager.core.api.constants import (
    V2_GRAPHQL_URL,
    V3_BASE_URL,
)
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.utils import (
    extract_nexus_mod_id_from_url,
    generate_external_requirement_id,
)

logger = logging.getLogger("dunamodmanager.core.api")


def _require_success(response: requests.Response) -> None:
    if response.status_code != 200:
        raise requests.HTTPError(
            f"Requirements fetch returned HTTP {response.status_code}", response=response
        )


_REQUIREMENT_FIELDS = """
            modId
            name
            legacyModRequirementsEnabled
            modRequirements(skipDisabledRequirements: false) {
              nexusRequirements {
                totalCount
                nodes {
                  id
                  modId
                  gameId
                  modName
                  notes
                  url
                  externalRequirement
                }
              }
              dlcRequirements {
                notes
                gameExpansion {
                  id
                  name
                }
              }
              modsRequiringThisMod {
                totalCount
                nodes {
                  id
                  modId
                  gameId
                  modName
                  notes
                  url
                  externalRequirement
                }
              }
            }
"""

# Bound each read operation independently of provider query-complexity limits.
REQUIREMENTS_BATCH_SIZE = 4
_MAX_REQUIREMENT_PAGE_REQUESTS = 100


class RequirementsEndpoint:
    """
    Endpoints for querying author requirements via GraphQL v2 and v3 REST.
    """

    def __init__(self, client: Any) -> None:
        self.client = client

    def get_mod_requirements_batch(
        self,
        game_id_or_domain: str | int,
        mod_ids: Sequence[str],
        allow_v3_fallback: bool = True,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return complete results keyed by provider ID; omitted IDs need individual lookup."""
        results: dict[str, dict[str, Any]] = {}
        ids = list(dict.fromkeys(mod_ids))
        if not ids or (cancel_token and cancel_token.is_set()):
            return results
        numeric_game_id = self.client.resolve_numeric_game_id(game_id_or_domain)
        for start in range(0, len(ids), REQUIREMENTS_BATCH_SIZE):
            if cancel_token and cancel_token.is_set():
                break
            chunk = ids[start : start + REQUIREMENTS_BATCH_SIZE]
            declarations = ["$gameId: ID!"]
            fields = []
            variables = {"gameId": str(numeric_game_id)}
            for index, mod_id in enumerate(chunk):
                declarations.append(f"$modId{index}: ID!")
                variables[f"modId{index}"] = mod_id
                fields.append(
                    f"mod_{index}: mod(gameId: $gameId, modId: $modId{index}) {{"
                    + _REQUIREMENT_FIELDS
                    + "}"
                )
            response = self.client._request_with_backoff(
                "POST",
                "",
                base_url=V2_GRAPHQL_URL,
                read_only_graphql=True,
                json={
                    "query": "query GetModRequirementsBatch("
                    + ", ".join(declarations)
                    + ") {"
                    + "\n".join(fields)
                    + "}",
                    "variables": variables,
                },
            )
            _require_success(response)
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
            rejected = {
                error["path"][0]
                for error in errors
                if error["path"][1:] not in (["summary"], ["version"])
            }
            for index, mod_id in enumerate(chunk):
                if cancel_token and cancel_token.is_set():
                    return results
                alias = f"mod_{index}"
                mod_data = payload["data"].get(alias)
                if alias in rejected or not self._is_complete_mod_shape(mod_id, mod_data):
                    continue
                try:
                    mod_data = self._complete_requirement_pages(
                        numeric_game_id, mod_id, mod_data, cancel_token
                    )
                    if cancel_token and cancel_token.is_set():
                        return results
                    results[mod_id] = self._parse_mod_requirements(
                        game_id_or_domain, mod_id, numeric_game_id, mod_data, allow_v3_fallback
                    )
                except (requests.RequestException, RateLimitError, ValueError, TypeError) as error:
                    logger.debug("Requirements batch result for %s needs retry: %s", mod_id, error)
        return results

    @staticmethod
    def _is_complete_mod_shape(mod_id: str, data: Any) -> bool:
        """Reject partial GraphQL objects instead of treating missing fields as empty lists."""
        if (
            not isinstance(data, dict)
            or str(data.get("modId")) != str(mod_id)
            or not isinstance(data.get("name"), str)
            or type(data.get("legacyModRequirementsEnabled")) is not bool
        ):
            return False
        requirements = data.get("modRequirements")
        if not isinstance(requirements, dict):
            return False
        for name in ("nexusRequirements", "modsRequiringThisMod"):
            page = requirements.get(name)
            if not isinstance(page, dict):
                return False
            nodes, total = page.get("nodes"), page.get("totalCount")
            if not isinstance(nodes, list) or type(total) is not int or total < len(nodes):
                return False
            seen_ids: set[str] = set()
            for node in nodes:
                if not isinstance(node, dict) or "modId" not in node:
                    return False
                if any(
                    key not in node or (node[key] is not None and not isinstance(node[key], str))
                    for key in ("modName", "notes", "url")
                ):
                    return False
                if (
                    name == "nexusRequirements"
                    and type(node.get("externalRequirement")) is not bool
                ):
                    return False
                record_id = node.get("id")
                if record_id is not None:
                    if type(record_id) not in (str, int) or str(record_id) in seen_ids:
                        return False
                    seen_ids.add(str(record_id))
        dlcs = requirements.get("dlcRequirements")
        return isinstance(dlcs, list) and all(
            isinstance(dlc, dict)
            and isinstance(dlc.get("gameExpansion"), dict)
            and "id" in dlc["gameExpansion"]
            and type(dlc["gameExpansion"]["id"]) in (str, int)
            and isinstance(dlc["gameExpansion"].get("name"), str)
            and "notes" in dlc
            and (dlc["notes"] is None or isinstance(dlc["notes"], str))
            for dlc in dlcs
        )

    def _read_graphql_mod(self, data: Any, mod_id: str) -> dict[str, Any]:
        """Accept only complete consumed fields, including individual batch fallbacks."""
        if not isinstance(data, dict) or not isinstance(data.get("data"), dict):
            raise ValueError(f"GraphQL did not return complete requirements for mod {mod_id}")
        errors = data.get("errors", [])
        # Tolerate display-field errors from older responses; these fields are not consumed.
        # Errors in any identity, requirements or legacy-mode field invalidate the result.
        if not isinstance(errors, list) or any(
            not isinstance(error, dict)
            or error.get("path") not in (["mod", "summary"], ["mod", "version"])
            for error in errors
        ):
            raise ValueError(f"GraphQL did not return complete requirements for mod {mod_id}")
        mod_data = data["data"].get("mod")
        if not self._is_complete_mod_shape(str(mod_id), mod_data):
            raise ValueError(f"GraphQL did not return complete requirements for mod {mod_id}")
        return mod_data

    def _complete_requirement_pages(
        self,
        numeric_game_id: str,
        mod_id: str,
        mod_data: dict[str, Any],
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Fetch remaining forward and reverse requirements without accepting truncated pages."""
        requirements = dict(mod_data["modRequirements"])
        names = ("nexusRequirements", "modsRequiringThisMod")
        for name in names:
            requirements[name] = dict(requirements[name])
            requirements[name]["nodes"] = list(requirements[name]["nodes"])
        for page_number in range(_MAX_REQUIREMENT_PAGE_REQUESTS + 1):
            if all(
                len(requirements[name]["nodes"]) == requirements[name]["totalCount"]
                for name in names
            ):
                return dict(mod_data, modRequirements=requirements)
            if page_number == _MAX_REQUIREMENT_PAGE_REQUESTS:
                break
            if cancel_token and cancel_token.is_set():
                raise ValueError("Requirements lookup cancelled")
            fields = _REQUIREMENT_FIELDS
            for name in names:
                offset = len(requirements[name]["nodes"])
                fields = fields.replace(f"{name} {{", f"{name}(offset: {offset}, count: 100) {{")
            response = self.client._request_with_backoff(
                "POST",
                "",
                base_url=V2_GRAPHQL_URL,
                read_only_graphql=True,
                json={
                    "query": "query GetModReqsPage($gameId: ID!, $modId: ID!) {"
                    "mod(gameId: $gameId, modId: $modId) {" + fields + "}}",
                    "variables": {"gameId": str(numeric_game_id), "modId": str(mod_id)},
                },
            )
            _require_success(response)
            page_data = self._read_graphql_mod(response.json(), mod_id)
            for name in names:
                current = requirements[name]
                page = page_data["modRequirements"][name]
                if page["totalCount"] != current["totalCount"]:
                    raise ValueError("Requirements changed during pagination")
                if len(current["nodes"]) < current["totalCount"]:
                    seen_ids = {
                        str(node["id"]) for node in current["nodes"] if node.get("id") is not None
                    }
                    if not page["nodes"] or any(
                        str(node["id"]) in seen_ids
                        if node.get("id") is not None
                        else node in current["nodes"]
                        for node in page["nodes"]
                    ):
                        raise ValueError("Requirements pagination made no progress")
                    current["nodes"].extend(page["nodes"])
                    if len(current["nodes"]) > current["totalCount"]:
                        raise ValueError("Requirements page exceeded total count")
        raise ValueError("Requirements pagination exceeded request budget")

    def _fetch_v3_mod_requirements(
        self, game_id_or_domain: str | int, mod_id: str | int
    ) -> dict[str, Any]:
        """Fetch mod dependencies from Nexus Mods REST API v3 definitions."""
        numeric_game_id = self.client.resolve_numeric_game_id(game_id_or_domain)

        def read(endpoint: str, *, wrapped: bool = True) -> dict[str, Any]:
            response = self.client._request_with_backoff("GET", endpoint, base_url=V3_BASE_URL)
            _require_success(response)
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid Nexus dependency response")
            result = payload.get("data") if wrapped else payload
            if not isinstance(result, dict):
                raise ValueError("Incomplete Nexus dependency response")
            return result

        def records(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
            value = data.get(key)
            if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
                raise ValueError(f"Incomplete Nexus dependency collection: {key}")
            return value

        def identifier(data: dict[str, Any], key: str = "id") -> str:
            value = data.get(key)
            if type(value) not in (str, int) or not str(value).strip():
                raise ValueError(f"Invalid Nexus dependency identifier: {key}")
            return str(value)

        if not str(mod_id).isascii() or not str(mod_id).isdecimal() or int(mod_id) <= 0:
            raise ValueError("Invalid Nexus dependency mod ID")
        if (
            str(numeric_game_id).isascii()
            and str(numeric_game_id).isdecimal()
            and int(numeric_game_id) > 0
        ):
            global_mod_id = str((int(numeric_game_id) << 32) | int(mod_id))
        else:
            info = read(f"/games/{str(game_id_or_domain).lower().strip()}/mods/{mod_id}")
            global_mod_id = identifier(info)
        files_data = read(f"/mods/{global_mod_id}/files")
        mod_files = records(files_data, "mod_files")
        nexus_reqs: list[dict[str, Any]] = []
        dlc_reqs: list[dict[str, Any]] = []
        seen_req_ids: set[tuple[str, str]] = set()
        seen_dlc_ids: set[str] = set()
        seen_files: set[str] = set()
        for file in mod_files:
            file_id = identifier(file)
            if file_id in seen_files or type(file.get("is_active")) is not bool:
                raise ValueError("Invalid Nexus dependency file")
            seen_files.add(file_id)
            if not file["is_active"]:
                continue
            version_data = read(f"/mod-files/{file_id}/versions")
            versions = records(
                version_data, "versions" if "versions" in version_data else "mod_file_versions"
            )
            if not versions:
                raise ValueError("Active Nexus mod file has no versions")
            if "versions_count" in file and (
                type(file["versions_count"]) is not int or len(versions) != file["versions_count"]
            ):
                raise ValueError("Incomplete Nexus dependency versions")
            seen_versions: set[str] = set()
            for version in versions:
                version_id = identifier(version)
                if (
                    version_id in seen_versions
                    or not isinstance(version.get("category"), str)
                    or ("is_primary" in version and type(version["is_primary"]) is not bool)
                ):
                    raise ValueError("Invalid Nexus dependency version")
                seen_versions.add(version_id)
                if (
                    not version.get("is_primary", False)
                    and len(versions) > 1
                    and version["category"] == "archived"
                ):
                    continue
                data = read(f"/mod-file-versions/{version_id}/dependencies", wrapped=False)
                definitions = records(data, "dependency_definitions")
                dlc_definitions = records(data, "dlc_dependency_definitions")
                for definition in definitions:
                    identifier(definition)
                    for span in records(definition, "ranges"):
                        target_file = span.get("target_mod_file")
                        target = target_file.get("mod") if isinstance(target_file, dict) else None
                        if not isinstance(target, dict) or not isinstance(target.get("name"), str):
                            raise ValueError("Incomplete Nexus dependency target")
                        target_id = identifier(target, "game_scoped_id")
                        game = target.get("game")
                        if not isinstance(game, dict):
                            raise ValueError("Missing Nexus dependency target game")
                        game_id = identifier(game)
                        domain = game.get("domain_name")
                        if (
                            not target_id.isascii()
                            or not target_id.isdecimal()
                            or int(target_id) <= 0
                            or not game_id.isascii()
                            or not game_id.isdecimal()
                            or int(game_id) <= 0
                            or not isinstance(domain, str)
                            or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", domain)
                        ):
                            raise ValueError("Invalid Nexus dependency target game or mod")
                        key = game_id, target_id
                        if key not in seen_req_ids:
                            seen_req_ids.add(key)
                            nexus_reqs.append(
                                {
                                    "game_id": game_id,
                                    "mod_id": target_id,
                                    "mod_name": target["name"],
                                    "notes": "",
                                    "url": f"https://www.nexusmods.com/{domain}/mods/{target_id}",
                                    "is_external": False,
                                }
                            )
                for definition in dlc_definitions:
                    identifier(definition)
                    if "dlc_targets" in definition:
                        targets = records(definition, "dlc_targets")
                    else:
                        targets = []
                        for legacy_target in records(definition, "targets"):
                            legacy_dlc = legacy_target.get("dlc")
                            if not isinstance(legacy_dlc, dict):
                                raise ValueError("Incomplete legacy Nexus DLC dependency")
                            targets.append({**legacy_dlc, "dlc_id": identifier(legacy_dlc)})
                    for target in targets:
                        dlc_id = identifier(target, "dlc_id")
                        if not isinstance(target.get("name"), str):
                            raise ValueError("Incomplete Nexus DLC dependency")
                        if dlc_id not in seen_dlc_ids:
                            seen_dlc_ids.add(dlc_id)
                            dlc_reqs.append(
                                {"dlc_id": dlc_id, "dlc_name": target["name"], "notes": ""}
                            )
        return {"nexus_requirements": nexus_reqs, "dlc_requirements": dlc_reqs}

    def get_mod_requirements(
        self,
        game_id_or_domain: str | int,
        mod_id: str | int,
        allow_v3_fallback: bool = True,
    ) -> dict[str, Any]:
        """
        Fetch author requirements and dependencies for a mod via GraphQL v2.
        Returns a dict containing nexus_requirements, dlc_requirements,
        and mods_requiring_this_mod.
        """
        numeric_game_id = self.client.resolve_numeric_game_id(game_id_or_domain)
        query = (
            "query GetModReqs($gameId: ID!, $modId: ID!) {"
            "mod(gameId: $gameId, modId: $modId) {" + _REQUIREMENT_FIELDS + "}}"
        )
        response = self.client._request_with_backoff(
            "POST",
            "",
            base_url=V2_GRAPHQL_URL,
            read_only_graphql=True,
            json={
                "query": query,
                "variables": {
                    "gameId": str(numeric_game_id),
                    "modId": str(mod_id),
                },
            },
        )
        _require_success(response)
        mod_data = self._read_graphql_mod(response.json(), str(mod_id))
        mod_data = self._complete_requirement_pages(numeric_game_id, str(mod_id), mod_data)
        return self._parse_mod_requirements(
            game_id_or_domain, mod_id, numeric_game_id, mod_data, allow_v3_fallback
        )

    def _parse_mod_requirements(
        self,
        game_id_or_domain: str | int,
        mod_id: str | int,
        numeric_game_id: str,
        mod_data: dict[str, Any],
        allow_v3_fallback: bool,
    ) -> dict[str, Any]:
        """Normalize a complete mod result using GraphQL v2 with optional v3 REST fallback."""
        reqs_obj = mod_data.get("modRequirements") or {}

        nexus_nodes = reqs_obj.get("nexusRequirements", {}).get("nodes", [])
        dlc_nodes = reqs_obj.get("dlcRequirements", [])
        requiring_nodes = reqs_obj.get("modsRequiringThisMod", {}).get("nodes", [])
        is_legacy = bool(mod_data.get("legacyModRequirementsEnabled"))

        parsed_nexus_reqs = []
        for i, node in enumerate(nexus_nodes):
            raw_mod_id = str(node.get("modId") or "").strip()
            mod_name = node.get("modName") or ""
            notes = node.get("notes") or ""
            url = (node.get("url") or "").strip()
            is_external = bool(node.get("externalRequirement"))

            extracted_mod_id = extract_nexus_mod_id_from_url(url)
            if extracted_mod_id:
                if not raw_mod_id or raw_mod_id == "0":
                    raw_mod_id = extracted_mod_id
                is_external = False
            elif is_external:
                if not raw_mod_id or raw_mod_id == "0":
                    raw_mod_id = generate_external_requirement_id(mod_name, url, i + 1)

            parsed_nexus_reqs.append(
                {
                    "record_id": str(node.get("id") or ""),
                    "game_id": str(node.get("gameId") or numeric_game_id),
                    "mod_id": raw_mod_id,
                    "mod_name": mod_name,
                    "notes": notes,
                    "url": url,
                    "is_external": is_external,
                }
            )

        parsed_dlcs = [
            {
                "dlc_id": str(dlc.get("gameExpansion", {}).get("id") or ""),
                "dlc_name": dlc.get("gameExpansion", {}).get("name") or "",
                "notes": dlc.get("notes") or "",
            }
            for dlc in dlc_nodes
        ]

        # Fall back to v3 REST API dependencies if GraphQL returned 0 requirements
        # and fallback is allowed.
        if not parsed_nexus_reqs and not parsed_dlcs and allow_v3_fallback:
            logger.info(
                "GraphQL returned 0 requirements for mod %s; checking v3 API.",
                mod_id,
            )
            v3_data = self.client._fetch_v3_mod_requirements(str(game_id_or_domain), mod_id)
            if v3_data.get("nexus_requirements"):
                parsed_nexus_reqs = v3_data["nexus_requirements"]
            if v3_data.get("dlc_requirements"):
                parsed_dlcs = v3_data["dlc_requirements"]

        return {
            "game_id": str(numeric_game_id),
            "mod_id": str(mod_data.get("modId", mod_id)),
            "mod_name": mod_data.get("name", ""),
            "legacy_enabled": is_legacy,
            "nexus_requirements": parsed_nexus_reqs,
            "dlc_requirements": parsed_dlcs,
            "mods_requiring_this_mod": [
                {
                    "is_external": bool(m.get("externalRequirement")),
                    "record_id": str(m.get("id") or ""),
                    "game_id": str(m.get("gameId") or numeric_game_id),
                    "mod_id": str(m.get("modId") or ""),
                    "mod_name": m.get("modName") or "",
                    "notes": m.get("notes") or "",
                    "url": m.get("url") or "",
                }
                for m in requiring_nodes
            ],
        }


def get_mod_requirements(
    client: Any,
    game_id_or_domain: str | int,
    mod_id: str | int,
    allow_v3_fallback: bool = True,
) -> dict[str, Any]:
    return RequirementsEndpoint(client).get_mod_requirements(
        game_id_or_domain, mod_id, allow_v3_fallback=allow_v3_fallback
    )
