"""Complete synthetic Nexus response snapshots for provider boundary tests."""

from typing import Any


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
