"""Multi-format profile importers and translation engine.

Supports:
- Dunamodmanager native JSON profiles (schema versions 1 and 2)
- Vortex profiles (modState) and Vortex collections (collection.json / info.json)
- Mod Organizer 2 (MO2) modlist.txt and profile ZIP archives (with meta.ini parsing)
- URL lists and freeform text containing Nexus/NXM/Thunderstore/GitHub mod links
"""

import configparser
import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference, normalize_mod_uid
from dunamodmanager.core.utils.mod_url_parser import parse_mod_links

logger = logging.getLogger(__name__)

MAX_PROFILE_INPUT = 8 * 1024 * 1024
MAX_PROFILE_EXPANDED = 16 * 1024 * 1024
MAX_PROFILE_MEMBERS = 10000
MAX_PROFILE_ITEMS = 10000

NATIVE_SCHEMA_VERSION_CURRENT = 2
SUPPORTED_NATIVE_SCHEMA_VERSIONS = frozenset({1, 2})
_VALID_SOURCES = frozenset({src.value for src in ModSourceType} | {"dmm", "unknown"})
_PROVIDER_SOURCES = frozenset({src.value for src in ModSourceType} - {ModSourceType.OFFSITE.value})
_EXTERNAL_PREFIX = "external:"


def _check_input_size(size: int) -> None:
    if size > MAX_PROFILE_INPUT:
        raise ValueError("Profile input is too large")


def _check_items(count: int) -> None:
    if count > MAX_PROFILE_ITEMS:
        raise ValueError("Profile contains too many items")


def _require_bool(value: Any, context: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{context} must be a boolean")
    return value


def _require_strict_int(value: Any, context: str, *, allow_negative: bool = False) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{context} must be an integer")
    if not allow_negative and value < 0:
        raise ValueError(f"{context} must be non-negative")
    return value


def _require_optional_str(value: Any, context: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{context} must be a string")
    return value.strip()


def _normalize_declared_game(raw_game: Any, context: str) -> str:
    if raw_game is None:
        return ""
    if not isinstance(raw_game, str):
        raise ValueError(f"{context} must be a string")
    cleaned = raw_game.strip()
    if not cleaned:
        return ""
    return get_game_domain(cleaned)


def _validate_declared_game(declared_raw: str, target_game: str, context: str) -> str:
    """Validate declared game domain against target game, honoring plugin domain aliases."""
    if not declared_raw:
        return ""
    target_domain = get_game_domain(target_game)
    declared_domain = get_game_domain(declared_raw)
    if declared_domain != target_domain:
        raise ValueError(
            f"{context} belongs to game '{declared_domain}', expected '{target_domain}'"
        )
    return declared_domain


def _parse_status_value(raw_status: Any, context: str) -> ModStatus:
    if not isinstance(raw_status, str):
        raise ValueError(f"{context} must be a string")
    cleaned = raw_status.strip()
    try:
        return ModStatus(cleaned)
    except ValueError as err:
        raise ValueError(f"{context} has invalid status '{cleaned}'") from err


def _parse_file_id_value(raw_file_id: Any, context: str) -> str:
    if raw_file_id is None:
        return ""
    if isinstance(raw_file_id, bool):
        raise ValueError(f"{context} must be a string or integer")
    if isinstance(raw_file_id, int):
        if raw_file_id < 0:
            raise ValueError(f"{context} must be non-negative")
        return str(raw_file_id)
    if isinstance(raw_file_id, str):
        return raw_file_id.strip()
    raise ValueError(f"{context} must be a string or integer")


def is_unresolved_reference(file_name: str | None) -> bool:
    """Return True if a persisted profile state filename encodes an unresolved reference."""
    return isinstance(file_name, str) and file_name.startswith(_EXTERNAL_PREFIX)


def encode_unresolved_reference(
    *,
    source: str,
    provider_mod_id: str | None,
    name: str,
    file_id: str = "",
    version: str = "",
    requested_file_name: str = "",
    md5_hash: str = "",
    file_size: int | None = None,
) -> str:
    """Serialize an unresolved imported reference without masquerading as a local filename."""
    payload: list[Any] = [source, provider_mod_id, name, file_id, version]
    if requested_file_name or md5_hash or file_size is not None:
        payload.extend([requested_file_name, md5_hash, file_size])
    return _EXTERNAL_PREFIX + json.dumps(payload, separators=(",", ":"))


def parse_unresolved_reference(file_name: str) -> dict[str, Any] | None:
    """Decode a structured unresolved reference encoded in mod_profile_states.file_name."""
    if not is_unresolved_reference(file_name):
        return None
    raw = file_name[len(_EXTERNAL_PREFIX) :]
    try:
        parsed = json.loads(raw)
    except ValueError as err:
        logger.debug("Failed decoding unresolved profile reference %r: %s", file_name, err)
        return None
    if not isinstance(parsed, list) or len(parsed) < 5:
        return None
    source = parsed[0] if isinstance(parsed[0], str) else ""
    provider_mod_id = parsed[1] if isinstance(parsed[1], str) else ""
    name = parsed[2] if isinstance(parsed[2], str) else ""
    file_id = parsed[3] if isinstance(parsed[3], str) else ""
    version = parsed[4] if isinstance(parsed[4], str) else ""
    requested_file_name = parsed[5] if len(parsed) > 5 and isinstance(parsed[5], str) else ""
    md5_hash = parsed[6] if len(parsed) > 6 and isinstance(parsed[6], str) else ""
    file_size_raw = parsed[7] if len(parsed) > 7 else None
    file_size = (
        file_size_raw
        if isinstance(file_size_raw, int) and not isinstance(file_size_raw, bool)
        else None
    )
    return {
        "source": source,
        "provider_mod_id": provider_mod_id,
        "name": name,
        "file_id": file_id,
        "version": version,
        "requested_file_name": requested_file_name,
        "md5_hash": md5_hash,
        "file_size": file_size,
    }


def _candidate_source_str(candidate: dict[str, Any]) -> str:
    raw = candidate.get("source")
    if isinstance(raw, ModSourceType):
        return raw.value
    if isinstance(raw, str):
        return raw.strip().lower()
    return ""


def _archive_evidence_compatible(
    *,
    expected_md5: str,
    expected_size: int | None,
    candidate: dict[str, Any],
) -> bool:
    if expected_md5:
        cand_md5 = str(candidate.get("md5_hash") or "").strip()
        if cand_md5 and cand_md5.casefold() != expected_md5.casefold():
            return False
    if expected_size is not None:
        cand_size = candidate.get("file_size")
        if (
            isinstance(cand_size, int)
            and not isinstance(cand_size, bool)
            and cand_size != expected_size
        ):
            return False
    return True


def _expand_local_candidates(local_mods: list[dict[str, Any]]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for mod in local_mods:
        files = mod.get("files") or [mod]
        for file_entry in files:
            merged = {**mod, **file_entry}
            fn = str(merged.get("file_name") or "").strip()
            if not fn:
                continue
            candidates.append(merged)
    return candidates


def resolve_structured_reference(
    state_row: dict[str, Any],
    local_candidates: list[dict[str, Any]],
    game_domain: str,
) -> dict[str, Any] | None:
    """Re-resolve an encoded unresolved profile state row to a single exact local component.

    Requires unambiguous owner identity plus any recorded package constraints
    (file_id, version, requested filename, size, digest). Ambiguous parents
    with multiple matching files remain unresolved.
    """
    ref_info = parse_unresolved_reference(str(state_row.get("file_name") or ""))
    if ref_info is None:
        return None
    target_domain = get_game_domain(game_domain)
    source = ref_info["source"].strip().lower()
    provider_mod_id = ref_info["provider_mod_id"].strip()
    state_mod_uid = str(state_row.get("mod_uid") or "").strip()
    file_id = ref_info["file_id"].strip()
    version = ref_info["version"].strip()
    requested_file_name = ref_info["requested_file_name"].strip()
    md5_hash = ref_info["md5_hash"].strip()
    file_size = ref_info["file_size"]

    matches: list[dict[str, Any]] = []
    if provider_mod_id and source in _PROVIDER_SOURCES:
        reference = ProviderModReference(target_domain, ModSourceType(source), provider_mod_id)
        matches = [
            c
            for c in local_candidates
            if _candidate_source_str(c) == reference.source.value
            and str(c.get("provider_mod_id") or "").casefold()
            == reference.provider_mod_id.casefold()
        ]
    elif state_mod_uid:
        try:
            uid = normalize_mod_uid(state_mod_uid)
        except ValueError:
            return None
        matches = [c for c in local_candidates if str(c.get("mod_uid") or "") == uid]
    else:
        return None

    if file_id:
        matches = [c for c in matches if str(c.get("file_id") or "").strip() == file_id]
    if version:
        matches = [
            c
            for c in matches
            if str(c.get("local_version") or c.get("version") or "").strip() == version
        ]
    if requested_file_name:
        matches = [
            c for c in matches if str(c.get("file_name") or "").strip() == requested_file_name
        ]
    if md5_hash or file_size is not None:
        matches = [
            c
            for c in matches
            if _archive_evidence_compatible(
                expected_md5=md5_hash, expected_size=file_size, candidate=c
            )
        ]

    unique = {
        (str(c.get("mod_uid") or ""), str(c.get("file_name") or "")): c
        for c in matches
        if c.get("mod_uid") and c.get("file_name")
    }
    return next(iter(unique.values())) if len(unique) == 1 else None


@dataclass
class ImportedModItem:
    """Normalized mod representation parsed from an external profile format."""

    name: str
    mod_uid: str = ""
    provider_mod_id: str = ""
    game_domain: str = ""
    url: str = ""
    file_id: str = ""
    file_name: str = ""
    enabled: bool = True
    status: ModStatus | None = None
    source: str = "unknown"
    version: str = ""
    file_size: int | None = None
    md5_hash: str = ""


@dataclass
class ImportResult:
    """Summary of a translated profile import."""

    profile_name: str
    source_format: str
    states: list[dict[str, Any]] = field(default_factory=list)
    matched_count: int = 0
    unmatched_mods: list[dict[str, Any]] = field(default_factory=list)
    total_items: int = 0
    warnings: list[str] = field(default_factory=list)
    unconsumed_lines: list[str] = field(default_factory=list)
    deploy_orders: list[dict[str, Any]] = field(default_factory=list)
    plugin_load_orders: list[dict[str, Any]] = field(default_factory=list)
    overwrites: list[dict[str, Any]] = field(default_factory=list)
    recipes: list[dict[str, Any]] = field(default_factory=list)
    reconciled_from_active_count: int = 0


def _clean_mod_title(title: str) -> str:
    """Clean and normalize a mod title for fuzzy matching."""
    if not title:
        return ""
    cleaned = title.lower()
    cleaned = re.sub(r"\.(zip|7z|rar|tar(\.gz|\.bz2|\.xz)?)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[-_ ]*v?\d+(\.\d+)+[a-z]?\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return " ".join(cleaned.split())


def _item_owner_key(state: dict[str, Any]) -> tuple[str, str, str]:
    mod_uid = str(state.get("mod_uid") or "").strip()
    source = str(state.get("source") or "").strip().lower()
    provider_mod_id = str(state.get("provider_mod_id") or "").strip().casefold()
    if mod_uid and not provider_mod_id:
        return ("uid", mod_uid, "")
    if provider_mod_id and source in _PROVIDER_SOURCES:
        return ("provider", source, provider_mod_id)
    if mod_uid:
        return ("uid", mod_uid, "")
    return ("name", source, str(state.get("name") or "").strip().casefold())


def _deduplicate_matched_states(
    states: list[dict[str, Any]],
    unmatched: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Validate and coalesce duplicate profile state decisions before persistence.

    Raises ValueError atomically if two entries target the same destination key
    with incompatible owners or statuses. Identical decisions coalesce into one
    persisted row so reported counts match saved state.
    """
    deduped_states: list[dict[str, Any]] = []
    by_dest: dict[str, tuple[tuple[str, str, str], str, dict[str, Any]]] = {}
    matched_count = 0
    deduped_unmatched: list[dict[str, Any]] = []
    unmatched_by_key: dict[str, dict[str, Any]] = {}

    unmatched_lookup: dict[str, dict[str, Any]] = {}
    for entry in unmatched:
        key = str(entry.get("_dest_key") or "")
        if key:
            unmatched_lookup[key] = entry

    for state in states:
        dest_key = str(state.get("file_name") or "")
        status = str(state.get("status") or "")
        owner = _item_owner_key(state)
        existing = by_dest.get(dest_key)
        if existing is not None:
            prev_owner, prev_status, _prev_state = existing
            if prev_owner != owner:
                raise ValueError(
                    f"Conflicting duplicate profile entries for '{dest_key}': incompatible owners"
                )
            if prev_status != status:
                raise ValueError(
                    f"Conflicting duplicate profile entries for '{dest_key}': "
                    f"'{prev_status}' vs '{status}'"
                )
            continue

        by_dest[dest_key] = (owner, status, state)
        deduped_states.append(state)
        if is_unresolved_reference(dest_key):
            raw_entry = unmatched_lookup.get(dest_key)
            if raw_entry is not None and dest_key not in unmatched_by_key:
                clean_entry = {k: v for k, v in raw_entry.items() if k != "_dest_key"}
                unmatched_by_key[dest_key] = clean_entry
                deduped_unmatched.append(clean_entry)
        else:
            matched_count += 1

    return deduped_states, matched_count, deduped_unmatched


def match_imported_items(
    imported_items: list[ImportedModItem],
    local_mods: list[dict[str, Any]],
    game_name: str,
) -> tuple[list[dict[str, Any]], int, list[dict[str, Any]]]:
    """Match imported mod items against locally installed mods for the given game.

    Args:
        imported_items: List of normalized mod items from external profile.
        local_mods: Current local mods returned by db.get_local_mods(game_name) or
            db.mods.get_local_file_candidates(game_name).
        game_name: Target game identifier.

    Returns:
        tuple of (states, matched_count, unmatched_mods):
          - states: deduplicated list of dicts suitable for db.profiles.save_profile_state
          - matched_count: exact number of unique matched local components
          - unmatched_mods: deduplicated list of imported items that were not found locally
    """
    target_domain = get_game_domain(game_name)
    states: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []
    candidates = _expand_local_candidates(local_mods)

    for item in imported_items:
        reference: ProviderModReference | None = None
        if item.provider_mod_id and item.source in _PROVIDER_SOURCES:
            declared = _validate_declared_game(item.game_domain, target_domain, "Profile item")
            reference = ProviderModReference(
                declared or target_domain, ModSourceType(item.source), item.provider_mod_id
            )
        elif item.game_domain:
            _validate_declared_game(item.game_domain, target_domain, "Profile item")

        uid_norm = normalize_mod_uid(item.mod_uid) if item.mod_uid else ""
        matches: list[dict[str, Any]] = []
        matched_by_local_uid = False

        if uid_norm:
            uid_matches = [m for m in candidates if str(m.get("mod_uid") or "") == uid_norm]
            if uid_matches:
                matches = uid_matches
                matched_by_local_uid = True

        if not matched_by_local_uid and reference is not None:
            matches = [
                m
                for m in candidates
                if (
                    _candidate_source_str(m) == reference.source.value
                    and str(m.get("provider_mod_id") or "").casefold()
                    == reference.provider_mod_id.casefold()
                )
            ]
        elif not matched_by_local_uid and not uid_norm:
            clean_title = _clean_mod_title(item.name)
            matches = [
                m
                for m in candidates
                if (
                    item.file_name
                    and item.file_name.casefold() == str(m.get("file_name") or "").casefold()
                    or clean_title
                    and clean_title == _clean_mod_title(str(m.get("title") or m.get("name") or ""))
                )
            ]

        if item.file_name:
            matches = [m for m in matches if str(m.get("file_name") or "") == item.file_name]
        if item.file_id:
            matches = [m for m in matches if str(m.get("file_id") or "") == item.file_id]
        if item.version:
            matches = [
                m
                for m in matches
                if str(m.get("local_version") or m.get("version") or "") == item.version
            ]
        if item.md5_hash or item.file_size is not None:
            matches = [
                m
                for m in matches
                if _archive_evidence_compatible(
                    expected_md5=item.md5_hash,
                    expected_size=item.file_size,
                    candidate=m,
                )
            ]

        unique = {
            (str(m.get("mod_uid") or ""), str(m.get("file_name") or "")): m
            for m in matches
            if m.get("mod_uid") and m.get("file_name")
        }
        target = next(iter(unique.values())) if len(unique) == 1 else None
        status = (
            item.status or (ModStatus.ENABLED if item.enabled else ModStatus.DOWNLOADED)
        ).value

        if target:
            states.append(
                {
                    "mod_uid": str(target["mod_uid"]),
                    "file_name": str(target["file_name"]),
                    "status": status,
                    "source": reference.source.value
                    if reference
                    else _candidate_source_str(target),
                    "provider_mod_id": (
                        reference.provider_mod_id
                        if reference
                        else str(target.get("provider_mod_id") or "")
                    ),
                    "_original_mod_uid": uid_norm or None,
                }
            )
        else:
            unresolved_key = encode_unresolved_reference(
                source=reference.source.value if reference else item.source,
                provider_mod_id=reference.provider_mod_id if reference else None,
                name=item.name,
                file_id=item.file_id,
                version=item.version,
                requested_file_name=item.file_name,
                md5_hash=item.md5_hash,
                file_size=item.file_size,
            )
            entry: dict[str, Any] = {
                "name": item.name,
                "mod_uid": uid_norm or None,
                "source": reference.source.value if reference else item.source,
                "provider_mod_id": reference.provider_mod_id if reference else None,
                "file_id": item.file_id,
                "version": item.version,
                "file_name": item.file_name,
                "md5_hash": item.md5_hash,
                "file_size": item.file_size,
                "enabled": item.enabled,
                "url": item.url,
                "_dest_key": unresolved_key,
            }
            unmatched.append(entry)
            states.append(
                {
                    "name": item.name,
                    "mod_uid": uid_norm or None,
                    "source": entry["source"],
                    "provider_mod_id": entry["provider_mod_id"],
                    "file_id": item.file_id,
                    "version": item.version,
                    "md5_hash": item.md5_hash,
                    "file_size": item.file_size,
                    "enabled": item.enabled,
                    "url": item.url,
                    "file_name": unresolved_key,
                    "status": status,
                    "requested_file_name": item.file_name,
                    "ambiguous": len(unique) > 1,
                    "_original_mod_uid": uid_norm or None,
                }
            )

    return _deduplicate_matched_states(states, unmatched)


def _validate_native_deploy_orders(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("deploy_orders")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("deploy_orders must be a list")
    _check_items(len(raw))
    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"deploy_orders[{idx}] must be an object")
        mod_uid = _require_optional_str(entry.get("mod_uid"), f"deploy_orders[{idx}].mod_uid")
        if mod_uid:
            mod_uid = normalize_mod_uid(mod_uid)
        provider_mod_id = _require_optional_str(
            entry.get("provider_mod_id"), f"deploy_orders[{idx}].provider_mod_id"
        )
        if not mod_uid and not provider_mod_id:
            raise ValueError(f"deploy_orders[{idx}] must specify 'mod_uid' or 'provider_mod_id'")
        source = _require_optional_str(entry.get("source"), f"deploy_orders[{idx}].source").lower()
        if source and source not in _VALID_SOURCES:
            raise ValueError(f"deploy_orders[{idx}].source has invalid value '{source}'")
        tier = _require_optional_str(entry.get("tier"), f"deploy_orders[{idx}].tier") or "BODY"
        tier_index = (
            _require_strict_int(
                entry["tier_index"], f"deploy_orders[{idx}].tier_index", allow_negative=True
            )
            if "tier_index" in entry and entry["tier_index"] is not None
            else 0
        )
        if "order_index" not in entry:
            raise ValueError(f"deploy_orders[{idx}].order_index is required")
        order_index = _require_strict_int(
            entry["order_index"], f"deploy_orders[{idx}].order_index", allow_negative=True
        )
        result.append(
            {
                "mod_uid": mod_uid,
                "source": source,
                "provider_mod_id": provider_mod_id,
                "tier": tier,
                "tier_index": tier_index,
                "order_index": order_index,
            }
        )
    return result


def _validate_native_plugin_load_orders(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("plugin_load_orders")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("plugin_load_orders must be a list")
    _check_items(len(raw))
    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"plugin_load_orders[{idx}] must be an object")
        plugin_name = _require_optional_str(
            entry.get("plugin_name"), f"plugin_load_orders[{idx}].plugin_name"
        )
        if not plugin_name:
            raise ValueError(f"plugin_load_orders[{idx}].plugin_name is required")
        if "load_index" not in entry:
            raise ValueError(f"plugin_load_orders[{idx}].load_index is required")
        load_index = _require_strict_int(
            entry["load_index"], f"plugin_load_orders[{idx}].load_index", allow_negative=True
        )
        enabled = _require_bool(entry.get("enabled", True), f"plugin_load_orders[{idx}].enabled")
        mod_uid = _require_optional_str(entry.get("mod_uid"), f"plugin_load_orders[{idx}].mod_uid")
        if mod_uid:
            mod_uid = normalize_mod_uid(mod_uid)
        source = _require_optional_str(
            entry.get("source"), f"plugin_load_orders[{idx}].source"
        ).lower()
        if source and source not in _VALID_SOURCES:
            raise ValueError(f"plugin_load_orders[{idx}].source has invalid value '{source}'")
        provider_mod_id = _require_optional_str(
            entry.get("provider_mod_id"), f"plugin_load_orders[{idx}].provider_mod_id"
        )
        tier = _require_optional_str(entry.get("tier"), f"plugin_load_orders[{idx}].tier") or "BODY"
        result.append(
            {
                "plugin_name": plugin_name,
                "load_index": load_index,
                "enabled": enabled,
                "mod_uid": mod_uid or None,
                "source": source,
                "provider_mod_id": provider_mod_id,
                "tier": tier,
            }
        )
    return result


def _validate_native_overwrites(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("overwrites")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("overwrites must be a list")
    _check_items(len(raw))
    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"overwrites[{idx}] must be an object")
        dom_uid = _require_optional_str(
            entry.get("dominant_mod_uid"), f"overwrites[{idx}].dominant_mod_uid"
        )
        if dom_uid:
            dom_uid = normalize_mod_uid(dom_uid)
        sub_uid = _require_optional_str(
            entry.get("subordinate_mod_uid"), f"overwrites[{idx}].subordinate_mod_uid"
        )
        if sub_uid:
            sub_uid = normalize_mod_uid(sub_uid)
        dom_pid = _require_optional_str(
            entry.get("dominant_provider_mod_id"), f"overwrites[{idx}].dominant_provider_mod_id"
        )
        sub_pid = _require_optional_str(
            entry.get("subordinate_provider_mod_id"),
            f"overwrites[{idx}].subordinate_provider_mod_id",
        )
        if not (dom_uid or dom_pid) or not (sub_uid or sub_pid):
            raise ValueError(f"overwrites[{idx}] must identify both dominant and subordinate mods")
        dom_src = _require_optional_str(
            entry.get("dominant_source"), f"overwrites[{idx}].dominant_source"
        ).lower()
        sub_src = _require_optional_str(
            entry.get("subordinate_source"), f"overwrites[{idx}].subordinate_source"
        ).lower()
        if dom_src and dom_src not in _VALID_SOURCES:
            raise ValueError(f"overwrites[{idx}].dominant_source has invalid value '{dom_src}'")
        if sub_src and sub_src not in _VALID_SOURCES:
            raise ValueError(f"overwrites[{idx}].subordinate_source has invalid value '{sub_src}'")
        result.append(
            {
                "dominant_mod_uid": dom_uid,
                "dominant_source": dom_src,
                "dominant_provider_mod_id": dom_pid,
                "dominant_component": _require_optional_str(
                    entry.get("dominant_component"), f"overwrites[{idx}].dominant_component"
                ),
                "subordinate_mod_uid": sub_uid,
                "subordinate_source": sub_src,
                "subordinate_provider_mod_id": sub_pid,
                "subordinate_component": _require_optional_str(
                    entry.get("subordinate_component"), f"overwrites[{idx}].subordinate_component"
                ),
            }
        )
    return result


def _validate_native_recipes(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("recipes")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("recipes must be a list")
    _check_items(len(raw))
    result: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"recipes[{idx}] must be an object")
        mod_uid = _require_optional_str(entry.get("mod_uid"), f"recipes[{idx}].mod_uid")
        if mod_uid:
            mod_uid = normalize_mod_uid(mod_uid)
        provider_mod_id = _require_optional_str(
            entry.get("provider_mod_id"), f"recipes[{idx}].provider_mod_id"
        )
        if not mod_uid and not provider_mod_id:
            raise ValueError(f"recipes[{idx}] must specify 'mod_uid' or 'provider_mod_id'")
        source = _require_optional_str(entry.get("source"), f"recipes[{idx}].source").lower()
        if source and source not in _VALID_SOURCES:
            raise ValueError(f"recipes[{idx}].source has invalid value '{source}'")
        recipe_data = entry.get("recipe_data")
        if not isinstance(recipe_data, dict):
            raise ValueError(f"recipes[{idx}].recipe_data must be an object")
        variant_key = _require_optional_str(entry.get("variant_key"), f"recipes[{idx}].variant_key")
        recipe_type = (
            _require_optional_str(entry.get("recipe_type"), f"recipes[{idx}].recipe_type")
            or "file_filter"
        )
        archive_hash = _require_optional_str(
            entry.get("archive_hash"), f"recipes[{idx}].archive_hash"
        )
        created_at = (
            _require_strict_int(entry["created_at"], f"recipes[{idx}].created_at")
            if "created_at" in entry and entry["created_at"] is not None
            else 0
        )
        updated_at = (
            _require_strict_int(entry["updated_at"], f"recipes[{idx}].updated_at")
            if "updated_at" in entry and entry["updated_at"] is not None
            else 0
        )
        result.append(
            {
                "mod_uid": mod_uid,
                "source": source,
                "provider_mod_id": provider_mod_id,
                "variant_key": variant_key,
                "recipe_type": recipe_type,
                "recipe_data": dict(recipe_data),
                "archive_hash": archive_hash or None,
                "created_at": created_at,
                "updated_at": updated_at,
            }
        )
    return result


class DmmProfileImporter:
    """Importer for native Dunamodmanager JSON profile exports."""

    @staticmethod
    def can_import(data: dict[str, Any]) -> bool:
        """Check if data structure matches DMM profile export."""
        return isinstance(data, dict) and "states" in data and isinstance(data["states"], list)

    @staticmethod
    def declared_game(data: dict[str, Any]) -> str:
        """Return declared game domain/id string if present."""
        raw = data.get("game_domain")
        if raw is None:
            raw = data.get("game_id")
        return _normalize_declared_game(raw, "game_domain/game_id")

    @staticmethod
    def parse(
        data: dict[str, Any], default_name: str = "Imported Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse and strictly validate a DMM profile dictionary."""
        if "schema_version" in data and data["schema_version"] is not None:
            schema_version = _require_strict_int(data["schema_version"], "schema_version")
            if schema_version not in SUPPORTED_NATIVE_SCHEMA_VERSIONS:
                raise ValueError(f"Unsupported native profile schema_version: {schema_version}")

        raw_name = data.get("profile_name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError("profile_name must be a string")
        profile_name = (raw_name or default_name).strip() or default_name

        declared_game = DmmProfileImporter.declared_game(data)
        raw_states = data.get("states")
        if not isinstance(raw_states, list):
            raise ValueError("states must be a list")

        items: list[ImportedModItem] = []
        for idx, s in enumerate(raw_states):
            if not isinstance(s, dict):
                raise ValueError(f"states[{idx}] must be an object")

            f_name = _require_optional_str(s.get("file_name"), f"states[{idx}].file_name")
            m_id = _require_optional_str(s.get("mod_uid"), f"states[{idx}].mod_uid")
            if not f_name and not m_id:
                raise ValueError(f"states[{idx}] must specify 'file_name' or 'mod_uid'")

            uid_norm = normalize_mod_uid(m_id) if m_id else ""
            raw_status = s.get("status", ModStatus.DOWNLOADED.value)
            status = _parse_status_value(raw_status, f"states[{idx}].status")
            is_enabled = status in (ModStatus.ENABLED, ModStatus.STAGED, ModStatus.ACTIVE_TOOL)
            if "enabled" in s and s["enabled"] is not None:
                is_enabled = _require_bool(s["enabled"], f"states[{idx}].enabled")

            source = (
                _require_optional_str(s.get("source"), f"states[{idx}].source").lower() or "dmm"
            )
            if source not in _VALID_SOURCES:
                raise ValueError(f"states[{idx}].source has invalid value '{source}'")
            provider_mod_id = _require_optional_str(
                s.get("provider_mod_id"), f"states[{idx}].provider_mod_id"
            )
            file_id = _parse_file_id_value(s.get("file_id"), f"states[{idx}].file_id")
            file_size = (
                _require_strict_int(s["file_size"], f"states[{idx}].file_size")
                if "file_size" in s and s["file_size"] is not None
                else None
            )
            md5_hash = _require_optional_str(s.get("md5_hash"), f"states[{idx}].md5_hash")
            version = _require_optional_str(s.get("version"), f"states[{idx}].version")

            items.append(
                ImportedModItem(
                    name=f_name or f"Mod-{uid_norm}",
                    mod_uid=uid_norm,
                    provider_mod_id=provider_mod_id,
                    game_domain=declared_game,
                    file_id=file_id,
                    file_name=f_name,
                    enabled=is_enabled,
                    status=status,
                    source=source,
                    version=version,
                    file_size=file_size,
                    md5_hash=md5_hash,
                )
            )

        return profile_name, items


class VortexProfileImporter:
    """Importer for Vortex profile JSON exports and Vortex collection JSON manifests."""

    @staticmethod
    def can_import(data: dict[str, Any]) -> bool:
        """Check if data matches Vortex profile or collection structure."""
        if not isinstance(data, dict):
            return False
        if "modState" in data or (
            "id" in data and "mods" in data and isinstance(data["mods"], dict)
        ):
            return True
        if "info" in data and ("mods" in data or "collection" in data):
            return True
        return False

    @staticmethod
    def declared_game(data: dict[str, Any]) -> str:
        """Return declared game domain/id string if present."""
        if "info" in data and isinstance(data["info"], dict):
            info = data["info"]
            raw = info.get("domainName")
            if raw is None:
                raw = info.get("gameId")
            if raw is None:
                raw = info.get("game_id")
            return _normalize_declared_game(raw, "info.domainName/gameId")
        raw = data.get("gameId")
        if raw is None:
            raw = data.get("game_id")
        if raw is None:
            raw = data.get("game_domain")
        return _normalize_declared_game(raw, "gameId")

    @staticmethod
    def parse(
        data: dict[str, Any], default_name: str = "Vortex Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse and strictly validate Vortex profile or collection data."""
        items: list[ImportedModItem] = []
        declared_game = VortexProfileImporter.declared_game(data)

        # 1. Vortex Collection format
        if "info" in data:
            info = data["info"]
            if not isinstance(info, dict):
                raise ValueError("info must be an object")
            raw_name = info.get("name")
            if raw_name is not None and not isinstance(raw_name, str):
                raise ValueError("info.name must be a string")
            profile_name = (raw_name or default_name).strip() or default_name
            raw_mods = data.get("mods", [])
            if not isinstance(raw_mods, list):
                raise ValueError("mods must be a list")

            for idx, m in enumerate(raw_mods):
                if not isinstance(m, dict):
                    raise ValueError(f"mods[{idx}] must be an object")
                source_obj = m.get("source")
                if source_obj is not None and not isinstance(source_obj, dict):
                    raise ValueError(f"mods[{idx}].source must be an object")
                source_dict = source_obj or {}
                m_name = _require_optional_str(m.get("name"), f"mods[{idx}].name")
                raw_mod_id = m.get("modId") if "modId" in m else source_dict.get("modId")
                m_id = _parse_file_id_value(raw_mod_id, f"mods[{idx}].modId")
                raw_file_id = m.get("fileId") if "fileId" in m else source_dict.get("fileId")
                file_id = _parse_file_id_value(raw_file_id, f"mods[{idx}].fileId")
                version = _require_optional_str(m.get("version"), f"mods[{idx}].version")
                optional = (
                    _require_bool(m["optional"], f"mods[{idx}].optional")
                    if "optional" in m
                    else False
                )
                if not m_name and not m_id:
                    raise ValueError(f"mods[{idx}] must specify 'name' or 'modId'")

                items.append(
                    ImportedModItem(
                        name=m_name or f"Mod-{m_id}",
                        provider_mod_id=m_id,
                        game_domain=declared_game,
                        file_id=file_id,
                        enabled=not optional,
                        source=ModSourceType.NEXUS.value,
                        version=version,
                    )
                )
            return profile_name, items

        # 2. Vortex Profile format (modState or mods dict)
        raw_name = data.get("name") if data.get("name") is not None else data.get("id")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError("profile name/id must be a string")
        profile_name = (raw_name or default_name).strip() or default_name
        mod_state = data["modState"] if "modState" in data else data.get("mods")
        if not isinstance(mod_state, dict):
            raise ValueError("modState/mods must be an object")

        for key, val in mod_state.items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError(f"modState key {key!r} must be a non-empty string")
            if isinstance(val, dict):
                if "enabled" in val:
                    is_enabled = _require_bool(val["enabled"], f"modState[{key!r}].enabled")
                else:
                    is_enabled = True
            elif isinstance(val, bool):
                is_enabled = val
            else:
                raise ValueError(f"modState[{key!r}] must be a boolean or object")

            provider_mod_id = key if key.isascii() and key.isdigit() else ""
            items.append(
                ImportedModItem(
                    name=key,
                    provider_mod_id=provider_mod_id,
                    game_domain=declared_game,
                    enabled=is_enabled,
                    source=ModSourceType.NEXUS.value,
                )
            )

        return profile_name, items


class Mo2ProfileImporter:
    """Importer for Mod Organizer 2 modlist.txt and profile archives."""

    @staticmethod
    def parse_modlist_text(
        text: str, default_name: str = "MO2 Profile"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse MO2 modlist.txt text lines into imported items.

        Format:
        +Enabled Mod
        -Disabled Mod
        *Separator (ignored)
        # Comment (ignored)
        """
        _check_input_size(len(text.encode("utf-8")))
        items: list[ImportedModItem] = []
        lines = text.splitlines()
        _check_items(len(lines))

        for line in lines:
            line_str = line.strip()
            if not line_str or line_str.startswith("#") or line_str.startswith("*"):
                continue

            prefix = line_str[0]
            name = line_str[1:].strip()
            if not name:
                continue

            if prefix == "+":
                items.append(
                    ImportedModItem(
                        name=name,
                        enabled=True,
                        source=ModSourceType.NEXUS.value,
                    )
                )
            elif prefix == "-":
                items.append(
                    ImportedModItem(
                        name=name,
                        enabled=False,
                        source=ModSourceType.NEXUS.value,
                    )
                )

        # MO2 lists modlist.txt in reverse priority order; reversing gives installation order
        items.reverse()
        return default_name, items

    @staticmethod
    def _normalize_zip_member_path(filename: str) -> PurePosixPath:
        cleaned = filename.replace("\\", "/").lstrip("/")
        parts = [p for p in cleaned.split("/") if p and p != "."]
        if any(p == ".." for p in parts):
            raise ValueError(f"ZIP member path contains traversal segments: '{filename}'")
        return PurePosixPath(*parts) if parts else PurePosixPath(".")

    @classmethod
    def parse_zip(
        cls, zip_data_or_path: str | Path | bytes | BytesIO, default_name: str = "MO2 Archive"
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse an MO2 profile ZIP archive safely in memory without extracting to disk."""
        target_name = default_name
        if isinstance(zip_data_or_path, (str, Path)):
            p = Path(zip_data_or_path)
            target_name = p.stem

        if isinstance(zip_data_or_path, (str, Path)):
            with open(zip_data_or_path, "rb") as stream:
                raw = stream.read(MAX_PROFILE_INPUT + 1)
        elif isinstance(zip_data_or_path, bytes):
            raw = zip_data_or_path
        else:
            raw = zip_data_or_path.getbuffer()
        _check_input_size(len(raw))
        target_file = BytesIO(raw)
        with zipfile.ZipFile(target_file, "r") as zf:
            members = zf.infolist()
            if len(members) > MAX_PROFILE_MEMBERS:
                raise ValueError("Profile archive contains too many members")
            selected: list[tuple[PurePosixPath, zipfile.ZipInfo]] = []
            for m in members:
                if m.is_dir():
                    continue
                norm = cls._normalize_zip_member_path(m.filename)
                if norm.name.lower() in ("modlist.txt", "meta.ini"):
                    selected.append((norm, m))

            if sum(m.file_size for _, m in selected) > MAX_PROFILE_EXPANDED:
                raise ValueError("Profile archive is too large when decompressed")
            expanded = 0

            def read_member(member: zipfile.ZipInfo) -> str:
                nonlocal expanded
                with zf.open(member) as stream:
                    data = stream.read(MAX_PROFILE_EXPANDED - expanded + 1)
                expanded += len(data)
                if expanded > MAX_PROFILE_EXPANDED:
                    raise ValueError("Profile archive is too large when decompressed")
                try:
                    return data.decode("utf-8")
                except UnicodeDecodeError as err:
                    raise ValueError(
                        f"MO2 archive entry '{member.filename}' is not valid UTF-8"
                    ) from err

            modlist_entries = sorted(
                ((norm, m) for norm, m in selected if norm.name.lower() == "modlist.txt"),
                key=lambda pair: pair[0].as_posix().casefold(),
            )
            if not modlist_entries:
                raise ValueError("ZIP archive does not contain a valid MO2 'modlist.txt'")
            if len(modlist_entries) > 1:
                names = ", ".join(norm.as_posix() for norm, _ in modlist_entries)
                raise ValueError(f"ZIP archive contains multiple MO2 'modlist.txt' files: {names}")

            modlist_norm, modlist_member = modlist_entries[0]
            modlist_dir = modlist_norm.parent
            modlist_raw = read_member(modlist_member)
            _, items = cls.parse_modlist_text(modlist_raw, default_name=target_name)

            meta_entries = sorted(
                ((norm, m) for norm, m in selected if norm.name.lower() == "meta.ini"),
                key=lambda pair: pair[0].as_posix().casefold(),
            )
            meta_map: dict[str, dict[str, str]] = {}
            for norm, member in meta_entries:
                ini_dir = norm.parent
                try:
                    rel = ini_dir.relative_to(modlist_dir)
                except ValueError:
                    continue
                if len(rel.parts) == 1:
                    mod_folder = rel.parts[0]
                elif len(rel.parts) == 2 and rel.parts[0].lower() == "mods":
                    mod_folder = rel.parts[1]
                else:
                    continue

                raw_ini = read_member(member)
                try:
                    parser = configparser.ConfigParser(interpolation=None)
                    parser.read_string(raw_ini)
                except configparser.Error as err:
                    raise ValueError(
                        f"Failed to parse MO2 metadata '{norm.as_posix()}': {err}"
                    ) from err

                provider_mod_id = parser.get("General", "modid", fallback="").strip()
                version = parser.get("General", "version", fallback="").strip()
                if provider_mod_id and provider_mod_id != "0":
                    if not provider_mod_id.isascii() or not provider_mod_id.isdigit():
                        raise ValueError(
                            f"Invalid modid '{provider_mod_id}' in '{norm.as_posix()}'"
                        )

                info = {"modid": provider_mod_id, "version": version}
                key = mod_folder.lower()
                if key in meta_map and meta_map[key] != info:
                    raise ValueError(
                        f"Conflicting meta.ini entries for mod '{mod_folder}' "
                        f"at '{norm.as_posix()}'"
                    )
                meta_map[key] = info

            for item in items:
                info = meta_map.get(item.name.lower())
                if info:
                    if info.get("modid") and info["modid"] != "0":
                        item.provider_mod_id = info["modid"]
                    if info.get("version"):
                        item.version = info["version"]

            return target_name, items


class UrlListProfileImporter:
    """Importer for URL lists and freeform text containing Nexus/NXM/Thunderstore/GitHub links."""

    @staticmethod
    def parse_text(
        text: str, default_name: str = "Imported Links", filter_game: str | None = None
    ) -> tuple[str, list[ImportedModItem]]:
        """Parse text for mod links and convert into imported mod items."""
        _check_input_size(len(text.encode("utf-8")))
        target_domain = get_game_domain(filter_game) if filter_game else None
        parsed_links = parse_mod_links(text, filter_game=None, max_matches=MAX_PROFILE_ITEMS)
        items: list[ImportedModItem] = []

        for link in parsed_links:
            link_domain = get_game_domain(link.game_domain) if link.game_domain else ""
            if (
                target_domain
                and link.source == ModSourceType.NEXUS
                and link_domain
                and link_domain != target_domain
            ):
                continue
            name = link.title_hint or f"{link.source.value}: {link.provider_mod_id}"
            items.append(
                ImportedModItem(
                    name=name,
                    provider_mod_id=link.provider_mod_id,
                    file_id=link.file_id or "",
                    enabled=True,
                    source=link.source.value,
                    game_domain=(target_domain or "")
                    if link.source != ModSourceType.NEXUS
                    else link_domain,
                    url=link.original_url,
                    version=link.version or "",
                )
            )

        return default_name, items


class ProfileTranslationEngine:
    """Unified engine to auto-detect and translate diverse mod profile formats."""

    @classmethod
    def detect_and_parse(
        cls,
        source: str | Path | bytes,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Auto-detect format of source (file path, raw JSON, text, or archive) and translate."""
        if isinstance(source, str):
            _check_input_size(len(source))
            _check_input_size(len(source.encode("utf-8")))
        elif isinstance(source, bytes):
            _check_input_size(len(source))
        if (
            isinstance(source, (str, Path))
            and not (isinstance(source, str) and source.lstrip().startswith(("{", "[")))
            and not (isinstance(source, str) and ("\n" in source or len(source) > 255))
            and Path(source).is_file()
        ):
            path = Path(source)
            suffix = path.suffix.lower()
            default_name = profile_name or path.stem

            if suffix == ".zip":
                p_name, items = Mo2ProfileImporter.parse_zip(path, default_name=default_name)
                states, matched, unmatched = match_imported_items(items, local_mods, game_name)
                return ImportResult(
                    profile_name=profile_name or p_name,
                    source_format="mo2_archive",
                    states=states,
                    matched_count=matched,
                    unmatched_mods=unmatched,
                    total_items=len(states),
                )

            if suffix == ".json":
                with open(path, "rb") as f:
                    raw = f.read(MAX_PROFILE_INPUT + 1)
                _check_input_size(len(raw))
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("JSON profile must be an object")
                return cls._parse_json_dict(data, default_name, game_name, local_mods, profile_name)

            try:
                with open(path, "rb") as f:
                    raw = f.read(MAX_PROFILE_INPUT + 1)
                _check_input_size(len(raw))
                text_content = raw.decode("utf-8", errors="replace")
                if text_content.lstrip().startswith(("{", "[")):
                    data = json.loads(text_content)
                    if not isinstance(data, dict):
                        raise ValueError("JSON profile must be an object")
                    return cls._parse_json_dict(
                        data, default_name, game_name, local_mods, profile_name
                    )
                return cls.parse_text(
                    text_content, game_name, local_mods, profile_name=default_name
                )
            except Exception as e:
                raise ValueError(f"Could not read profile file {path}: {e}") from e

        if isinstance(source, str):
            text = source.strip()

            if text.startswith(("{", "[")):
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise ValueError("JSON profile must be an object")
                return cls._parse_json_dict(
                    data, profile_name or "Imported Profile", game_name, local_mods, profile_name
                )

            return cls.parse_text(
                text, game_name, local_mods, profile_name=profile_name or "Imported Profile"
            )

        if isinstance(source, bytes):
            bio = BytesIO(source)
            p_name, items = Mo2ProfileImporter.parse_zip(
                bio, default_name=profile_name or "Imported Archive"
            )
            states, matched, unmatched = match_imported_items(items, local_mods, game_name)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="mo2_archive",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(states),
            )

        raise ValueError("Unsupported source format for profile translation")

    @classmethod
    def _parse_json_dict(
        cls,
        data: Any,
        default_name: str,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Helper to validate and parse a JSON dictionary into ImportResult."""
        if not isinstance(data, dict):
            raise ValueError("JSON profile must be an object")
        for key in (
            "states",
            "modState",
            "mods",
            "deploy_orders",
            "plugin_load_orders",
            "overwrites",
            "recipes",
        ):
            value = data.get(key)
            if isinstance(value, (list, dict)):
                _check_items(len(value))

        target_domain = get_game_domain(game_name)
        if DmmProfileImporter.can_import(data):
            declared = DmmProfileImporter.declared_game(data)
            _validate_declared_game(declared, target_domain, "Profile")
            p_name, items = DmmProfileImporter.parse(data, default_name=default_name)
            deploy_orders = _validate_native_deploy_orders(data)
            plugin_load_orders = _validate_native_plugin_load_orders(data)
            overwrites = _validate_native_overwrites(data)
            recipes = _validate_native_recipes(data)
            reconciled = (
                _require_strict_int(
                    data["reconciled_from_active_count"], "reconciled_from_active_count"
                )
                if "reconciled_from_active_count" in data
                and data["reconciled_from_active_count"] is not None
                else 0
            )
            states, matched, unmatched = match_imported_items(items, local_mods, target_domain)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="dmm",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(states),
                deploy_orders=deploy_orders,
                plugin_load_orders=plugin_load_orders,
                overwrites=overwrites,
                recipes=recipes,
                reconciled_from_active_count=reconciled,
            )

        if VortexProfileImporter.can_import(data):
            declared = VortexProfileImporter.declared_game(data)
            _validate_declared_game(declared, target_domain, "Vortex profile")
            p_name, items = VortexProfileImporter.parse(data, default_name=default_name)
            fmt = "vortex_collection" if "info" in data else "vortex_profile"
            states, matched, unmatched = match_imported_items(items, local_mods, target_domain)
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format=fmt,
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(states),
            )

        raise ValueError("Unrecognized JSON profile schema (not DMM or Vortex)")

    @classmethod
    def parse_text(
        cls,
        text: str,
        game_name: str,
        local_mods: list[dict[str, Any]],
        profile_name: str | None = None,
    ) -> ImportResult:
        """Parse text which can be an MO2 modlist or a list of URLs/freeform text."""
        _check_input_size(len(text.encode("utf-8")))
        target_domain = get_game_domain(game_name)
        all_lines = [line.strip() for line in text.splitlines() if line.strip()]
        _check_items(len(all_lines))
        content_lines = [line for line in all_lines if not line.startswith("#")]
        if not content_lines:
            raise ValueError("Profile input contains no mod entries")

        mo2_mod_lines = [
            line
            for line in content_lines
            if len(line) > 1
            and line[0] in ("+", "-")
            and line[1:].strip()
            and ("://" not in line or not parse_mod_links(line, filter_game=None))
        ]
        mo2_separator_lines = [line for line in content_lines if line.startswith("*")]
        parsed_links = parse_mod_links(text, filter_game=None, max_matches=MAX_PROFILE_ITEMS)

        if mo2_mod_lines and parsed_links:
            raise ValueError(
                "Mixed MO2 modlist entries and mod URLs detected; "
                "import them separately or choose a single format"
            )

        if mo2_mod_lines:
            unconsumed = [
                line
                for line in content_lines
                if not (
                    (len(line) > 1 and line[0] in ("+", "-") and line[1:].strip())
                    or line.startswith("*")
                )
            ]
            p_name, items = Mo2ProfileImporter.parse_modlist_text(
                text, default_name=profile_name or "MO2 Profile"
            )
            states, matched, unmatched = match_imported_items(items, local_mods, target_domain)
            warnings: list[str] = []
            if unconsumed:
                warnings.append(f"Ignored {len(unconsumed)} unrecognized line(s)")
            return ImportResult(
                profile_name=profile_name or p_name,
                source_format="mo2_modlist",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(states),
                warnings=warnings,
                unconsumed_lines=unconsumed,
            )

        if parsed_links:
            matching_items: list[ImportedModItem] = []
            skipped_lines: list[str] = []
            for link in parsed_links:
                link_domain = get_game_domain(link.game_domain) if link.game_domain else ""
                if (
                    link.source == ModSourceType.NEXUS
                    and link_domain
                    and link_domain != target_domain
                ):
                    skipped_lines.append(link.original_url)
                    continue
                name = link.title_hint or f"{link.source.value}: {link.provider_mod_id}"
                matching_items.append(
                    ImportedModItem(
                        name=name,
                        provider_mod_id=link.provider_mod_id,
                        file_id=link.file_id or "",
                        enabled=True,
                        source=link.source.value,
                        game_domain=(
                            target_domain if link.source != ModSourceType.NEXUS else link_domain
                        ),
                        url=link.original_url,
                        version=link.version or "",
                    )
                )
            if not matching_items:
                raise ValueError(
                    f"No mod links belong to game '{target_domain}' "
                    f"({len(skipped_lines)} skipped for other games)"
                )
            states, matched, unmatched = match_imported_items(
                matching_items, local_mods, target_domain
            )
            warnings = []
            if skipped_lines:
                warnings.append(f"Skipped {len(skipped_lines)} link(s) belonging to other games")
            return ImportResult(
                profile_name=profile_name or "Imported Links",
                source_format="url_list",
                states=states,
                matched_count=matched,
                unmatched_mods=unmatched,
                total_items=len(states),
                warnings=warnings,
                unconsumed_lines=skipped_lines,
            )

        if mo2_separator_lines and len(mo2_separator_lines) == len(content_lines):
            raise ValueError("MO2 modlist contains only separators and no mod entries")

        raise ValueError(
            "Unrecognized profile text format: no supported MO2 entries or mod links found"
        )
