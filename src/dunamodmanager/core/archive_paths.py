"""Pure-stdlib member path validation helpers shared by archive extraction and workers."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TypeVar

MAGIC_7Z = b"7z\xbc\xaf\x27\x1c"

_Member = TypeVar("_Member")


def reject_reserved_metadata_path(path: str | Path) -> None:
    """Reject package content paths in the manager's reserved metadata namespace."""
    if any(part.casefold().startswith(".dmm_") for part in str(path).replace("\\", "/").split("/")):
        raise ValueError(f"Archive content uses reserved manager metadata path: {path}")


def is_absolute_member_path(member_name: str) -> bool:
    """Return True if an archive member path is absolute or drive-anchored."""
    stripped = member_name.strip()
    if not stripped:
        return False
    if stripped.startswith(("/", "\\")):
        return True
    win = PureWindowsPath(stripped)
    if win.is_absolute() or bool(win.drive):
        return True
    if PurePosixPath(stripped).is_absolute():
        return True
    return False


def normalize_member_path(member_name: str) -> str:
    """Normalize Windows backslashes to forward slashes and clean path."""
    clean = member_name.replace("\\", "/").strip()
    parts = [p for p in clean.split("/") if p and p != "."]
    return "/".join(parts)


def safe_extract_path(
    member_name: str, target_dir: Path, resolved_target: Path | None = None
) -> Path:
    """Resolve and validate the extraction path for a single member."""
    clean_name = normalize_member_path(member_name)
    if is_absolute_member_path(member_name) or ".." in clean_name.split("/"):
        raise ValueError(f"Path traversal detected: {member_name}")
    reject_reserved_metadata_path(clean_name)
    base = resolved_target if resolved_target is not None else target_dir.resolve()
    if not clean_name:
        return base
    dest = (target_dir / clean_name).resolve()
    if not dest.is_relative_to(base):
        raise ValueError(f"Path traversal detected: {member_name}")
    return dest


def find_archive_member(
    members: Iterable[_Member], name_of: Callable[[_Member], str], member_name: str
) -> _Member:
    """Locate a unique archive member by exact or case-folded normalized path."""
    normalized = normalize_member_path(member_name).casefold()
    exact_matches = []
    matches = []
    for member in members:
        name = name_of(member)
        if name == member_name:
            exact_matches.append(member)
        elif normalize_member_path(name).casefold() == normalized:
            matches.append(member)
    candidates = exact_matches or matches
    if not candidates:
        raise KeyError(member_name)
    if len(candidates) != 1:
        raise ValueError("Archive metadata member is ambiguous")
    return candidates[0]


def reject_conflicting_member_destinations(member_entries: Iterable[tuple[str, bool]]) -> None:
    """Raise ValueError when distinct archive entries collapse to the same destination."""
    seen_files: dict[str, str] = {}
    seen_dirs: dict[str, str] = {}
    for raw_name, is_dir in member_entries:
        normalized = normalize_member_path(raw_name)
        if not normalized:
            continue
        if is_dir:
            file_conflict = seen_files.get(normalized)
            if file_conflict is not None:
                raise ValueError(
                    f"Archive contains conflicting entries mapping to '{normalized}': "
                    f"'{file_conflict}' and '{raw_name}'"
                )
            seen_dirs.setdefault(normalized, raw_name)
        else:
            conflict = seen_files.get(normalized) or seen_dirs.get(normalized)
            if conflict is not None:
                raise ValueError(
                    f"Archive contains conflicting entries mapping to '{normalized}': "
                    f"'{conflict}' and '{raw_name}'"
                )
            seen_files[normalized] = raw_name


def validate_member_name(member_name: str) -> None:
    """Validate that an archive member name is relative and free of traversal."""
    normalized = normalize_member_path(member_name)
    if not normalized or is_absolute_member_path(member_name) or ".." in normalized.split("/"):
        raise ValueError(f"Unsafe archive member: {member_name}")
