"""Catalog discovery, ownership, nested entries and atomic persistence."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from dunamodmanager.core.message_contracts import PLURAL_CATEGORIES

from .freshness import METADATA_DIR_NAME
from .sync import (
    load_migrations,
    migrations_path,
)

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CATALOG = ROOT / "src" / "dunamodmanager" / "translations" / "en-US.json"
DEFAULT_PLUGIN_CATALOG = DEFAULT_CATALOG.parent / "game_plugins" / DEFAULT_CATALOG.name
ALIASES_FILENAME = "aliases.json"
SRC_DIR = ROOT / "src" / "dunamodmanager"


def load_catalog(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f, object_pairs_hook=unique_catalog_object)
        if isinstance(data, dict):
            return data
        raise ValueError(f"Catalog root must be a JSON object: {path}")


def unique_catalog_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError(f"Duplicate JSON property '{key}'")
        data[key] = value
    return data


def save_catalog_atomic(path: Path, data: dict[str, Any]) -> None:
    """Save catalog atomically with fsync and standard 2-space indentation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    dir_name = path.parent
    serialized = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = 0o644

    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=dir_name, delete=False, encoding="utf-8") as tmp:
            tmp_name = tmp.name
            tmp.write(serialized)
            tmp.flush()
            os.fsync(tmp.fileno())

        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def get_nested(data: dict[str, Any], key_path: str) -> Any:
    parts = key_path.strip().split(".")
    curr: Any = data
    for part in parts:
        if not isinstance(curr, dict) or part not in curr:
            return None
        curr = curr[part]
    return curr


def set_nested(data: dict[str, Any], key_path: str, value: Any) -> None:
    parts = key_path.strip().split(".")
    curr = data
    for i, part in enumerate(parts[:-1]):
        if part not in curr or not isinstance(curr[part], dict):
            curr[part] = {}
        curr = curr[part]
    curr[parts[-1]] = value


def delete_nested(data: dict[str, Any], key_path: str) -> bool:
    parts = key_path.strip().split(".")
    curr = data
    stack: list[tuple[dict[str, Any], str]] = []
    for part in parts[:-1]:
        if not isinstance(curr, dict) or part not in curr:
            return False
        stack.append((curr, part))
        curr = curr[part]

    last = parts[-1]
    if isinstance(curr, dict) and last in curr:
        del curr[last]
        # Clean up empty parent dicts
        for parent, key in reversed(stack):
            if isinstance(parent.get(key), dict) and not parent[key]:
                del parent[key]
            else:
                break
        return True
    return False


def deep_merge(target: dict[str, Any], source: dict[str, Any]) -> None:
    for k, v in source.items():
        if k in target and isinstance(target[k], dict) and isinstance(v, dict):
            deep_merge(target[k], v)
        else:
            target[k] = v


def flatten_catalog(
    data: dict[str, Any], prefix: str = "", *, master_keys: set[str] | None = None
) -> list[tuple[str, Any]]:
    items: list[tuple[str, Any]] = []
    for k, v in data.items():
        full_key = f"{prefix}.{k}" if prefix else k
        is_plural_leaf = (
            isinstance(v, dict)
            and bool(PLURAL_CATEGORIES.intersection(v))
            and not any(isinstance(child, dict) for child in v.values())
        )
        if (
            isinstance(v, dict)
            and not is_plural_leaf
            and (master_keys is None or full_key not in master_keys)
        ):
            items.extend(flatten_catalog(v, full_key, master_keys=master_keys))
        else:
            items.append((full_key, v))
    return items


def load_catalog_entries(
    paths: tuple[Path, ...], *, master_keys: set[str] | None = None
) -> dict[str, Any]:
    return catalog_entries_and_sources(paths, master_keys=master_keys)[0]


def catalog_entries_and_sources(
    paths: tuple[Path, ...], *, master_keys: set[str] | None = None
) -> tuple[dict[str, Any], dict[str, Path]]:
    """Read one locale's effective keyspace, rejecting ambiguous key ownership."""
    entries: dict[str, Any] = {}
    owners: dict[str, Path] = {}
    for path in paths:
        if not path.is_file():
            raise ValueError(f"Catalog file not found: {path}")
        try:
            prefix = catalog_prefix(path)
            local_keys = (
                {k.removeprefix(prefix) for k in master_keys if k.startswith(prefix)}
                if master_keys
                else None
            )
            flattened = flatten_catalog(load_catalog(path), master_keys=local_keys)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{path}:{exc.lineno}:{exc.colno}: error: {exc.msg}") from exc
        except (OSError, ValueError) as exc:
            raise ValueError(f"{path}: error: {exc}") from exc
        for key, value in flattened:
            if "::" in key:
                raise ValueError(f"{path}: reserved owner separator in key {key!r}")
            key = prefix + key
            if key in owners:
                raise ValueError(f"Duplicate catalog key '{key}' in {owners[key]} and {path}")
            entries[key] = value
            owners[key] = path

    for key in entries:
        prefix, _, _ = key.rpartition(".")
        while prefix:
            if prefix in entries:
                raise ValueError(
                    f"Catalog key '{prefix}' in {owners[prefix]} conflicts with "
                    f"'{key}' in {owners[key]}"
                )
            prefix, _, _ = prefix.rpartition(".")
    return entries, owners


def plugin_owner(directory: Path) -> str:
    if directory.parent.name == "_workflows":
        return f"workflow:{directory.name}"
    return "generic" if directory.name == "generic" else f"plugin:{directory.name}"


def catalog_prefix(path: Path) -> str:
    directory = path.parent.parent
    if path.parent.name == "translations" and directory.parent.name in {"plugins", "_workflows"}:
        return plugin_owner(directory) + "::"
    return ""


def catalog_owner(path: Path) -> str:
    prefix = catalog_prefix(path)
    if prefix:
        return prefix.removesuffix("::")
    return "legacy" if path == DEFAULT_PLUGIN_CATALOG else "app"


def discover_locales(catalog_paths: tuple[Path, ...]) -> list[str]:
    locales: set[str] = set()
    for master in catalog_paths:
        for path in sorted(master.parent.glob("*.json")):
            if (
                path.is_file()
                and path.resolve() != master.resolve()
                and not path.name.startswith(".")
            ):
                locales.add(path.stem)
    return sorted(locales)


def read_catalog_paths(
    file: str | None, src: Path = SRC_DIR, *, include_retired: bool = False
) -> tuple[Path, ...]:
    if file:
        return (Path(file),)
    plugins = src / "configs" / "plugins"
    scoped = sorted(
        folder / "en-US.json"
        for pattern in ("*/translations", "_workflows/*/translations")
        for folder in plugins.glob(pattern)
        if folder.is_dir()
    )
    base: list[Path] = [DEFAULT_CATALOG]
    if DEFAULT_PLUGIN_CATALOG.is_file():
        base.append(DEFAULT_PLUGIN_CATALOG)
    if not include_retired and any(not p.exists() for p in scoped):
        retired = set(load_migrations(migrations_path(DEFAULT_CATALOG)).retired_owners)
        scoped = [p for p in scoped if p.exists() or catalog_owner(p) not in retired]
    return (*base, *scoped)


def aliases_path(default_catalog: Path = DEFAULT_CATALOG) -> Path:
    return default_catalog.parent / METADATA_DIR_NAME / ALIASES_FILENAME


def validate_aliases(path: Path, english_entries: dict[str, Any]) -> list[str]:
    """Validate legacy key aliases against the active English owner catalogs."""
    if not path.is_file():
        return []
    try:
        data = load_catalog(path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return [f"{path}: {exc}"]
    issues: list[str] = []
    for legacy_key, target in sorted(data.items()):
        if not isinstance(legacy_key, str) or not legacy_key.strip():
            issues.append(f"{path}: alias key must be a non-empty string")
            continue
        if legacy_key in english_entries:
            issues.append(f"{path}: alias '{legacy_key}' collides with an active catalog key")
            continue
        if not isinstance(target, dict):
            issues.append(f"{path}: alias '{legacy_key}' must map to an object")
            continue
        owner = target.get("owner")
        key = target.get("key")
        literal = target.get("literal")
        if owner is not None or key is not None:
            if (
                set(target) != {"owner", "key"}
                or not isinstance(owner, str)
                or not owner.strip()
                or not isinstance(key, str)
                or not key.strip()
            ):
                issues.append(f"{path}: alias '{legacy_key}' has invalid owner/key target")
                continue
            qualified = f"{owner}::{key}"
            if qualified not in english_entries:
                issues.append(
                    f"{path}: alias '{legacy_key}' targets missing English key '{qualified}'"
                )
        elif set(target) == {"literal"} and isinstance(literal, str) and literal.strip():
            continue
        else:
            issues.append(
                f"{path}: alias '{legacy_key}' must specify either owner/key or a non-empty literal"
            )
    return issues
