"""Complete synthetic Nexus response snapshots for provider boundary tests."""

import json
from typing import Any

import requests


def nexus_metadata(**overrides: Any) -> dict[str, Any]:
    return {
        "name": "Test Mod",
        "version": "1.0",
        "author": "Test Author",
        "description": "Test description",
        "picture_url": None,
        "category_id": 7,
        "updated_timestamp": 1700000000,
        "contains_adult_content": False,
        **overrides,
    }


def graphql_metadata(mod_id: int | str) -> dict[str, Any]:
    return {
        "gameId": 42,
        "modId": int(mod_id),
        "status": "published",
        "name": f"Test Mod {mod_id}",
        "version": "2.0",
        "author": "Test Author",
        "description": "[b]Raw description[/b]\nA & B <literal>",
        "pictureUrl": "https://example.test/cover.png",
        "adultContent": True,
        "updatedAt": "2023-11-14T22:13:40Z",
        "modCategory": {"gameId": 42, "categoryId": 7},
    }


def rest_metadata(mod_id: int | str) -> dict[str, Any]:
    raw = graphql_metadata(mod_id)
    return {
        "name": raw["name"],
        "version": raw["version"],
        "author": raw["author"],
        "description": raw["description"],
        "picture_url": raw["pictureUrl"],
        "contains_adult_content": raw["adultContent"],
        "category_id": 7,
        "updated_timestamp": 1700000020,
    }


def requirement_node(mod_id: int | str) -> dict[str, Any]:
    return {
        "modId": mod_id,
        "modName": f"Dependency {mod_id}",
        "notes": "Required",
        "url": "",
        "externalRequirement": False,
    }


def requirements_mod_result(
    mod_id: int | str, *, dependencies: list[dict[str, Any]] | None = None, legacy: bool = True
) -> dict[str, Any]:
    nodes = [requirement_node(900)] if dependencies is None else dependencies
    return {
        "modId": int(mod_id),
        "name": f"Test Mod {mod_id}",
        "legacyModRequirementsEnabled": legacy,
        "modRequirements": {
            "nexusRequirements": {"totalCount": len(nodes), "nodes": nodes},
            "dlcRequirements": [],
            "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
        },
    }


def http_json_response(
    status: int, payload: Any = None, headers: dict[str, str] | None = None
) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    result._content_consumed = True
    result.headers.update(headers or {})
    return result


def nexus_file(**overrides: Any) -> dict[str, Any]:
    return {
        "file_id": 1,
        "name": "Main File",
        "version": "1.0",
        "category_id": 1,
        "category_name": "MAIN",
        "size_kb": 1,
        "uploaded_timestamp": 1700000000,
        "file_name": "test.zip",
        **overrides,
    }


def nexus_file_update(**overrides: Any) -> dict[str, Any]:
    return {
        "old_file_id": 1,
        "new_file_id": 2,
        "old_file_name": "old.zip",
        "new_file_name": "new.zip",
        "uploaded_timestamp": 1700000010,
        **overrides,
    }


def nexus_files_snapshot(
    files: list[dict[str, Any]], file_updates: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "files": [nexus_file(**row) for row in files],
        "file_updates": [nexus_file_update(**row) for row in file_updates or []],
    }
