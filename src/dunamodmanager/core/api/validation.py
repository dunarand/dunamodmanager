"""Validate complete Nexus snapshots before publishing replacement cache data."""

from typing import Any


def _positive_id(value: Any) -> bool:
    return (
        type(value) in (int, str)
        and str(value).isascii()
        and str(value).isdecimal()
        and int(value) > 0
    )


def validate_mod_metadata(
    data: Any, *, game_domain: str | None = None, mod_id: str | None = None
) -> dict[str, Any]:
    """Reject absent fields while retaining explicitly nullable provider metadata."""
    strings = ("name", "version", "author", "description", "picture_url")
    fields = (*strings, "category_id", "updated_timestamp", "contains_adult_content")
    if not isinstance(data, dict) or any(key not in data for key in fields):
        raise ValueError("Incomplete Nexus mod metadata")
    if any(data[key] is not None and not isinstance(data[key], str) for key in strings):
        raise ValueError("Invalid Nexus mod metadata strings")
    category, updated = data["category_id"], data["updated_timestamp"]
    if (
        (category is not None and (type(category) is not int or category < 0))
        or (updated is not None and (type(updated) is not int or updated < 0))
        or not (
            type(data["contains_adult_content"]) is bool
            or (
                type(data["contains_adult_content"]) is int
                and data["contains_adult_content"] in (0, 1)
            )
        )
    ):
        raise ValueError("Invalid Nexus mod metadata category, timestamp or adult flag")
    if (
        mod_id is not None
        and "mod_id" in data
        and (not _positive_id(data["mod_id"]) or int(data["mod_id"]) != int(mod_id))
    ):
        raise ValueError("Nexus mod metadata belongs to a different mod")
    if game_domain is not None and "domain_name" in data and data["domain_name"] != game_domain:
        raise ValueError("Nexus mod metadata belongs to a different game")
    return {**data, "contains_adult_content": bool(data["contains_adult_content"])}


def validate_mod_files(data: Any) -> dict[str, Any]:
    """Require a complete file snapshot and update chain before replacing either."""
    if not isinstance(data, dict) or any(
        not isinstance(data.get(key), list) for key in ("files", "file_updates")
    ):
        raise ValueError("Incomplete Nexus mod files snapshot")
    files = data["files"]
    seen: set[str] = set()
    for row in files:
        fields = (
            "file_id",
            "name",
            "version",
            "category_id",
            "category_name",
            "size_kb",
            "uploaded_timestamp",
        )
        if not isinstance(row, dict) or any(key not in row for key in fields):
            raise ValueError("Incomplete Nexus mod file")
        if not _positive_id(row["file_id"]) or str(int(row["file_id"])) in seen:
            raise ValueError("Invalid or duplicate Nexus mod file ID")
        seen.add(str(int(row["file_id"])))
        for key in ("name", "version", "category_name", "file_name"):
            if key in row and row[key] is not None and not isinstance(row[key], str):
                raise ValueError("Invalid Nexus mod file strings")
        for key in ("category_id", "size_kb", "uploaded_timestamp"):
            if row[key] is not None and (type(row[key]) is not int or row[key] < 0):
                raise ValueError("Invalid Nexus mod file numeric fields")
    edges: set[tuple[str, str]] = set()
    for row in data["file_updates"]:
        fields = (
            "old_file_id",
            "new_file_id",
            "old_file_name",
            "new_file_name",
            "uploaded_timestamp",
        )
        if not isinstance(row, dict) or any(key not in row for key in fields):
            raise ValueError("Incomplete Nexus file update")
        if not _positive_id(row["old_file_id"]) or not _positive_id(row["new_file_id"]):
            raise ValueError("Invalid Nexus file update IDs")
        edge = (str(int(row["old_file_id"])), str(int(row["new_file_id"])))
        if edge in edges or edge[0] == edge[1]:
            raise ValueError("Duplicate or self-referencing Nexus file update")
        edges.add(edge)
        if any(
            row[key] is not None and not isinstance(row[key], str)
            for key in ("old_file_name", "new_file_name")
        ):
            raise ValueError("Invalid Nexus file update names")
        timestamp = row["uploaded_timestamp"]
        if timestamp is not None and (type(timestamp) is not int or timestamp < 0):
            raise ValueError("Invalid Nexus file update timestamp")
    return {
        **data,
        "files": [dict(row) for row in files],
        "file_updates": [dict(row) for row in data["file_updates"]],
    }
