"""Endpoints for resolving mod requirements, dependencies, and DLC requisites."""

import logging
import re
from html import unescape
from typing import Any

import requests

from dunamodmanager.core.api.constants import (
    USER_AGENT,
    V2_GRAPHQL_URL,
    V3_BASE_URL,
)
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
)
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


class RequirementsEndpoint:
    """
    Endpoints for querying author requirements via GraphQL v2, v3 REST, and legacy HTML scraper.
    """

    def __init__(self, client: Any) -> None:
        self.client = client

    def _fetch_legacy_mod_requirements(
        self, game_id_or_domain: str | int, numeric_game_id: str | int, mod_id: str | int
    ) -> dict[str, Any]:
        """Scrape legacy requirements HTML widget when GraphQL returns legacyModRequirements."""
        url = f"https://www.nexusmods.com/Core/Libs/Common/Widgets/ModRequirementsPopUp?id={mod_id}&game_id={numeric_game_id}"
        game_domain = str(game_id_or_domain)
        headers = {
            "User-Agent": USER_AGENT,
            "X-Requested-With": "XMLHttpRequest",
            "Referer": f"https://www.nexusmods.com/{game_domain}/mods/{mod_id}",
        }
        if hasattr(self.client, "_apply_client_rate_limiting"):
            self.client._apply_client_rate_limiting()
        resp = self.client.session.get(
            url, headers=headers, timeout=(DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC)
        )
        _require_success(resp)
        html = resp.text

        nexus_reqs: list[dict[str, Any]] = []
        row_pattern = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL | re.IGNORECASE)
        link_pattern = re.compile(
            r'<a\s+[^>]*href=["\'](?:https?://(?:www\.)?nexusmods\.com)?/[^/]+/mods/(\d+)[^"\']*["\'][^>]*>(.*?)</a>',
            re.DOTALL | re.IGNORECASE,
        )
        td_pattern = re.compile(r"<td[^>]*>(.*?)</td>", re.DOTALL | re.IGNORECASE)

        for row in row_pattern.findall(html):
            tds = td_pattern.findall(row)
            if not tds:
                continue
            for i, td in enumerate(tds):
                link_match = link_pattern.search(td)
                if link_match:
                    req_id, req_name = link_match.groups()
                    clean_name = unescape(re.sub(r"<[^>]+>", "", req_name)).strip()
                    notes = ""
                    if i + 1 < len(tds):
                        notes = unescape(re.sub(r"<[^>]+>", "", tds[i + 1])).strip()
                    if req_id and clean_name:
                        nexus_reqs.append(
                            {
                                "mod_id": str(req_id),
                                "mod_name": clean_name,
                                "notes": notes,
                                "url": f"https://www.nexusmods.com/{game_domain}/mods/{req_id}",
                                "is_external": False,
                            }
                        )
                    break

        return {
            "nexus_requirements": nexus_reqs,
            "dlc_requirements": [],
        }

    def _fetch_v3_mod_requirements(
        self, game_id_or_domain: str | int, mod_id: str | int
    ) -> dict[str, Any]:
        """Fetch mod dependencies from Nexus Mods REST API v3 definitions."""
        game_domain = str(game_id_or_domain).lower().strip()
        numeric_game_id = (
            self.client.resolve_numeric_game_id(game_id_or_domain)
            if hasattr(self.client, "resolve_numeric_game_id")
            else None
        )
        global_mod_id = None
        if numeric_game_id and str(numeric_game_id).isdigit() and str(mod_id).isdigit():
            global_mod_id = str((int(numeric_game_id) << 32) | int(mod_id))
        if not global_mod_id:
            mod_url = f"/games/{game_domain}/mods/{mod_id}"
            resp = self.client._request_with_backoff("GET", mod_url, base_url=V3_BASE_URL)
            _require_success(resp)
            mod_info = resp.json().get("data", {})
            global_mod_id = mod_info.get("id")
            if not global_mod_id:
                return {"nexus_requirements": [], "dlc_requirements": []}

        files_resp = self.client._request_with_backoff(
            "GET", f"/mods/{global_mod_id}/files", base_url=V3_BASE_URL
        )
        _require_success(files_resp)

        files_data = files_resp.json().get("data", {})
        mod_files = files_data.get("mod_files", [])

        nexus_reqs: list[dict[str, Any]] = []
        dlc_reqs: list[dict[str, Any]] = []
        seen_req_ids: set[str] = set()
        seen_dlc_ids: set[str] = set()

        for f in mod_files:
            if not f.get("is_active"):
                continue
            file_id = f.get("id")
            v_resp = self.client._request_with_backoff(
                "GET", f"/mod-files/{file_id}/versions", base_url=V3_BASE_URL
            )
            _require_success(v_resp)
            v_data = v_resp.json().get("data", {})
            versions = v_data.get("versions", []) or v_data.get("mod_file_versions", [])
            for ver in versions:
                if (
                    not ver.get("is_primary")
                    and len(versions) > 1
                    and ver.get("category") == "archived"
                ):
                    continue
                ver_id = ver.get("id")
                dep_resp = self.client._request_with_backoff(
                    "GET", f"/mod-file-versions/{ver_id}/dependencies", base_url=V3_BASE_URL
                )
                _require_success(dep_resp)
                dep_data = dep_resp.json()
                for dep_def in dep_data.get("dependency_definitions", []):
                    for rng in dep_def.get("ranges", []):
                        target_mf = rng.get("target_mod_file", {})
                        target_mod = target_mf.get("mod", {})
                        req_game_scoped_id = target_mod.get("game_scoped_id")
                        req_name = target_mod.get("name") or target_mf.get("name")
                        if req_game_scoped_id and str(req_game_scoped_id) not in seen_req_ids:
                            seen_req_ids.add(str(req_game_scoped_id))
                            nexus_reqs.append(
                                {
                                    "mod_id": str(req_game_scoped_id),
                                    "mod_name": req_name or f"Mod {req_game_scoped_id}",
                                    "notes": "",
                                    "url": (
                                        f"https://www.nexusmods.com/{game_domain}/"
                                        f"mods/{req_game_scoped_id}"
                                    ),
                                    "is_external": False,
                                }
                            )
                for dlc_def in dep_data.get("dlc_dependency_definitions", []):
                    for target in dlc_def.get("targets", []):
                        dlc_obj = target.get("dlc", {})
                        dlc_id = dlc_obj.get("id")
                        dlc_name = dlc_obj.get("name")
                        if dlc_id and str(dlc_id) not in seen_dlc_ids:
                            seen_dlc_ids.add(str(dlc_id))
                            dlc_reqs.append(
                                {
                                    "dlc_id": str(dlc_id),
                                    "dlc_name": dlc_name or f"DLC {dlc_id}",
                                    "notes": "",
                                }
                            )
        return {
            "nexus_requirements": nexus_reqs,
            "dlc_requirements": dlc_reqs,
        }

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
        query = """
        query GetModReqs($gameId: ID!, $modId: ID!) {
          mod(gameId: $gameId, modId: $modId) {
            modId
            name
            summary
            version
            legacyModRequirementsEnabled
            modRequirements {
              nexusRequirements {
                totalCount
                nodes {
                  modId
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
                  modId
                  modName
                  notes
                  url
                }
              }
            }
          }
        }
        """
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
        data = response.json()
        mod_data = (data.get("data") or {}).get("mod") or {}
        if data.get("errors"):
            reqs_field = mod_data.get("modRequirements")
            if not mod_data or not isinstance(reqs_field, dict) or not reqs_field:
                raise ValueError(f"GraphQL did not return requirements for mod {mod_id}")
            logger.warning(
                "GraphQL query returned errors for mod %s (game %s): %s",
                mod_id,
                numeric_game_id,
                data["errors"],
            )
        if not mod_data:
            logger.info(
                "No mod data returned from GraphQL for mod %s (game %s)",
                mod_id,
                numeric_game_id,
            )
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
        # and fallback is allowed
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

        # Fallback to legacy widget if still empty and legacy mode enabled
        if not parsed_nexus_reqs and is_legacy:
            logger.info(
                "Mod %s has legacy requirements enabled; falling back to widget scraper.",
                mod_id,
            )
            legacy_data = self.client._fetch_legacy_mod_requirements(
                str(game_id_or_domain), numeric_game_id, mod_id
            )
            if legacy_data.get("nexus_requirements"):
                parsed_nexus_reqs = legacy_data["nexus_requirements"]

        return {
            "mod_id": str(mod_data.get("modId", mod_id)),
            "mod_name": mod_data.get("name", ""),
            "legacy_enabled": is_legacy,
            "nexus_requirements": parsed_nexus_reqs,
            "dlc_requirements": parsed_dlcs,
            "mods_requiring_this_mod": [
                {
                    "mod_id": str(m.get("modId") or ""),
                    "mod_name": m.get("modName") or "",
                    "notes": m.get("notes") or "",
                    "url": m.get("url") or "",
                }
                for m in requiring_nodes
            ],
        }


def _fetch_legacy_mod_requirements(
    client: Any, game_id_or_domain: str | int, numeric_game_id: str | int, mod_id: str | int
) -> dict[str, Any]:
    return RequirementsEndpoint(client)._fetch_legacy_mod_requirements(
        game_id_or_domain, numeric_game_id, mod_id
    )


def _fetch_v3_mod_requirements(
    client: Any, game_id_or_domain: str | int, mod_id: str | int
) -> dict[str, Any]:
    return RequirementsEndpoint(client)._fetch_v3_mod_requirements(game_id_or_domain, mod_id)


def get_mod_requirements(
    client: Any,
    game_id_or_domain: str | int,
    mod_id: str | int,
    allow_v3_fallback: bool = True,
) -> dict[str, Any]:
    return RequirementsEndpoint(client).get_mod_requirements(
        game_id_or_domain, mod_id, allow_v3_fallback=allow_v3_fallback
    )
