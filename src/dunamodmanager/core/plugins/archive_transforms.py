"""Validation, ID-aware sparse overlays, guardrails, and builders for archive transforms."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from enum import Enum
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.plugins.models import (
    ArchiveTransformCondition,
    ArchiveTransformMapping,
    ArchiveTransformRule,
)

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

logger = logging.getLogger(__name__)

VALID_ARCHIVE_TRANSFORM_KEYS = frozenset(
    {
        "id",
        "name",
        "description",
        "unwrap_single_folder",
        "enabled",
        "when",
        "route",
    }
)
VALID_ARCHIVE_WHEN_KEYS = frozenset({"has_any", "missing_all"})
VALID_ARCHIVE_ROUTE_KEYS = frozenset({"match", "to", "exclude"})
VALID_ARCHIVE_TRANSFORM_OVERRIDE_KEYS = frozenset({"disabled", "removed", "rules", "order"})
SUPPORTED_ROUTE_TOKENS = frozenset({"mod_uid", "mod_title", "game_domain", "thunderstore_package"})

_RULE_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$")
_TOKEN_RE = re.compile(r"\{([^{}]+)\}")


class ArchiveTransformOrigin(str, Enum):
    """Origin classification for an effective archive transform rule."""

    BUNDLED = "bundled"
    MODIFIED = "modified"
    CUSTOM = "custom"


@dataclass(frozen=True, slots=True)
class ArchiveTransformRuleStatus:
    """Resolved provenance and state of an archive transform rule."""

    origin: ArchiveTransformOrigin
    is_bundled: bool
    is_modified: bool
    enabled: bool
    differs_from_bundled_enabled: bool = False


@dataclass(frozen=True, slots=True)
class ArchiveTransformWarning:
    """Structured non-blocking configuration guardrail warning."""

    rule_id: str
    rule_name: str
    code: str
    params: dict[str, str] = field(default_factory=dict)


def slugify_rule_id(raw: str, existing_ids: Collection[str] = ()) -> str:
    """Generate a valid, unique rule identifier from a human-readable name."""
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw.strip().lower()).strip("_-")
    base = cleaned or "custom_transform"
    if not base[0].isalnum():
        base = f"rule_{base}"
    taken = {str(item).strip().lower() for item in existing_ids if str(item).strip()}
    if base.lower() not in taken:
        return base
    suffix = 2
    while f"{base}_{suffix}".lower() in taken:
        suffix += 1
    return f"{base}_{suffix}"


def validate_route_destination(dest: str) -> str | None:
    """Validate a transform route 'to' target path; return an error string or None."""
    cleaned = dest.strip()
    if not cleaned:
        return "destination path must not be empty"
    if "\x00" in cleaned:
        return "destination path must not contain NUL bytes"
    if "\\" in cleaned:
        return "destination path must use forward slashes ('/')"
    if cleaned == ".":
        return None
    if cleaned.startswith("/") or PurePosixPath(cleaned).is_absolute():
        return "destination path must be relative to the game directory"
    win_path = PureWindowsPath(cleaned)
    if win_path.is_absolute() or win_path.drive:
        return "destination path must not contain a drive letter or absolute root"
    segments = [seg for seg in cleaned.split("/") if seg != ""]
    if any(seg == ".." for seg in segments):
        return "destination path must not contain '..' traversal segments"
    return None


def _validate_string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        return [f"{label} must be a list of non-empty strings"]
    return []


def validate_archive_transform_rule_dict(
    rule: Any,
    index: int,
    *,
    prefix: str = "archive_transforms",
    check_destination_safety: bool = True,
) -> list[str]:
    """Validate a single archive transform rule dictionary against the closed schema."""
    errors: list[str] = []
    label = f"{prefix}[{index}]"
    if not isinstance(rule, dict):
        return [f"{label} must be a dict"]

    for key in rule:
        if key not in VALID_ARCHIVE_TRANSFORM_KEYS:
            hint = ""
            if key in VALID_ARCHIVE_WHEN_KEYS:
                hint = " (Check indentation — did you mean to place this under 'when'?)"
            elif key in VALID_ARCHIVE_ROUTE_KEYS:
                hint = " (Check indentation — did you mean to place this under 'route'?)"
            errors.append(f"{label} contains unknown field '{key}'{hint}")

    for req_key in ("id", "name"):
        val = rule.get(req_key)
        if not val or not isinstance(val, str) or not val.strip():
            errors.append(f"{label} missing or invalid string field '{req_key}'")

    raw_id = rule.get("id")
    if isinstance(raw_id, str) and raw_id.strip() and not _RULE_ID_RE.match(raw_id.strip()):
        errors.append(
            f"{label} field 'id' must start with a letter or digit and use only "
            "letters, digits, '_', or '-'"
        )

    if (
        "description" in rule
        and rule["description"] is not None
        and not isinstance(rule["description"], str)
    ):
        errors.append(f"{label} field 'description' must be a string")

    for bool_key in ("unwrap_single_folder", "enabled"):
        if bool_key in rule and not isinstance(rule[bool_key], bool):
            errors.append(f"{label} field '{bool_key}' must be a boolean")

    when = rule.get("when")
    if when is not None:
        if not isinstance(when, dict):
            errors.append(f"{label} 'when' must be a dict")
        else:
            for wk in when:
                if wk not in VALID_ARCHIVE_WHEN_KEYS:
                    errors.append(f"{label}.when contains unknown field '{wk}'")
                else:
                    patterns = when[wk]
                    if not isinstance(patterns, list) or not all(
                        isinstance(p, str) and p.strip() for p in patterns
                    ):
                        errors.append(f"{label}.when '{wk}' must be a list of non-empty strings")

    routes = rule.get("route")
    if routes is not None:
        if not isinstance(routes, list):
            errors.append(f"{label} 'route' must be a list")
        else:
            for j, route_item in enumerate(routes):
                r_label = f"{label}.route[{j}]"
                if not isinstance(route_item, dict):
                    errors.append(f"{r_label} must be a dict")
                    continue
                for rk in route_item:
                    if rk not in VALID_ARCHIVE_ROUTE_KEYS:
                        errors.append(f"{r_label} contains unknown field '{rk}'")
                if (
                    "match" not in route_item
                    or not isinstance(route_item["match"], str)
                    or not route_item["match"].strip()
                ):
                    errors.append(f"{r_label} missing or invalid 'match'")
                if (
                    "to" not in route_item
                    or not isinstance(route_item["to"], str)
                    or not route_item["to"].strip()
                ):
                    errors.append(f"{r_label} missing or invalid 'to'")
                elif check_destination_safety:
                    dest_err = validate_route_destination(route_item["to"])
                    if dest_err is not None:
                        errors.append(f"{r_label} invalid 'to': {dest_err}")
                if "exclude" in route_item:
                    errors.extend(
                        _validate_string_list(route_item["exclude"], f"{r_label}.exclude")
                    )

    return errors


def validate_archive_transforms(
    rules: Any,
    *,
    source_name: str = "game.yaml",
    prefix: str = "archive_transforms",
    check_duplicate_ids: bool = True,
    check_destination_safety: bool = True,
) -> list[str]:
    """Validate an archive_transforms list of dicts."""
    if not isinstance(rules, list):
        return [f"'{prefix}' in {source_name} must be a list"]

    errors: list[str] = []
    seen_ids: set[str] = set()
    for i, rule in enumerate(rules):
        errors.extend(
            validate_archive_transform_rule_dict(
                rule,
                i,
                prefix=prefix,
                check_destination_safety=check_destination_safety,
            )
        )
        if check_duplicate_ids and isinstance(rule, dict):
            raw_id = rule.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                key = raw_id.strip().lower()
                if key in seen_ids:
                    errors.append(f"{prefix}[{i}] duplicates rule id '{raw_id.strip()}'")
                else:
                    seen_ids.add(key)
    return errors


def validate_archive_transform_rule(
    rule: ArchiveTransformRule,
    *,
    existing_ids: Collection[str] = (),
) -> list[str]:
    """Validate an ArchiveTransformRule dataclass instance for interactive editing."""
    errors = validate_archive_transform_rule_dict(rule.to_dict(), 0, prefix="rule")
    if rule.id.strip():
        taken = {item.strip().lower() for item in existing_ids if item.strip()}
        if rule.id.strip().lower() in taken:
            errors.append(f"Rule ID '{rule.id.strip()}' is already used by another rule")
    return errors


def validate_archive_transform_overrides(raw_overrides: Any) -> list[str]:
    """Validate the ID-aware archive_transform_overrides mapping in a user overlay."""
    if not isinstance(raw_overrides, dict):
        return ["'archive_transform_overrides' must be a mapping"]

    errors: list[str] = []
    for key in raw_overrides:
        if key not in VALID_ARCHIVE_TRANSFORM_OVERRIDE_KEYS:
            errors.append(f"archive_transform_overrides contains unknown field '{key}'")

    for list_key in ("disabled", "removed", "order"):
        if list_key in raw_overrides:
            errors.extend(
                _validate_string_list(
                    raw_overrides[list_key], f"archive_transform_overrides.{list_key}"
                )
            )

    if "rules" in raw_overrides:
        errors.extend(
            validate_archive_transforms(
                raw_overrides["rules"],
                source_name="overlay",
                prefix="archive_transform_overrides.rules",
            )
        )

    return errors


def _has_broad_trigger(rule: ArchiveTransformRule) -> bool:
    if not rule.when.has_any:
        return bool(rule.when.missing_all)
    return any(
        pat.strip().startswith("**/") or pat.strip() in ("*", "**") for pat in rule.when.has_any
    )


def _is_broad_rule(rule: ArchiveTransformRule) -> bool:
    if not _has_broad_trigger(rule):
        return False
    if not rule.when.missing_all:
        return True
    return any(entry.match.strip() == "*" for entry in rule.route)


def _routes_bare_dll(rule: ArchiveTransformRule) -> bool:
    return any(entry.match.strip().lower() in ("*.dll", "**/*.dll") for entry in rule.route)


def analyze_archive_transform_warnings(
    rules: Sequence[ArchiveTransformRule],
) -> list[ArchiveTransformWarning]:
    """Return non-blocking guardrail warnings for a sequence of archive transform rules."""
    warnings: list[ArchiveTransformWarning] = []
    active_indices = [idx for idx, r in enumerate(rules) if r.enabled]
    last_active_idx = active_indices[-1] if active_indices else -1

    for idx, rule in enumerate(rules):
        if not rule.when.has_any and not rule.when.missing_all:
            warnings.append(
                ArchiveTransformWarning(
                    rule_id=rule.id,
                    rule_name=rule.name or rule.id,
                    code="empty_when",
                )
            )
        if not rule.route:
            warnings.append(
                ArchiveTransformWarning(
                    rule_id=rule.id,
                    rule_name=rule.name or rule.id,
                    code="empty_route",
                )
            )

        for entry in rule.route:
            for token in _TOKEN_RE.findall(entry.to):
                if token not in SUPPORTED_ROUTE_TOKENS:
                    warnings.append(
                        ArchiveTransformWarning(
                            rule_id=rule.id,
                            rule_name=rule.name or rule.id,
                            code="unknown_token",
                            params={"token": f"{{{token}}}"},
                        )
                    )

        if not rule.enabled:
            continue

        if idx < last_active_idx and _is_broad_rule(rule):
            warnings.append(
                ArchiveTransformWarning(
                    rule_id=rule.id,
                    rule_name=rule.name or rule.id,
                    code="broad_before_specific",
                )
            )

        if _routes_bare_dll(rule) and not rule.when.missing_all:
            warnings.append(
                ArchiveTransformWarning(
                    rule_id=rule.id,
                    rule_name=rule.name or rule.id,
                    code="bare_dll_unguarded",
                )
            )

    return warnings


def _canonical_rule_dict(raw: dict[str, Any]) -> dict[str, Any]:
    return ArchiveTransformRule.from_dict(raw).to_dict()


def _rule_body_without_enabled(rule_dict: dict[str, Any]) -> dict[str, Any]:
    body = deepcopy(rule_dict)
    body.pop("enabled", None)
    return body


def _rule_key(rule_id: str) -> str:
    return rule_id.strip().lower()


def compute_archive_transform_overrides(
    bundled_rules: Sequence[dict[str, Any]] | None,
    current_rules: Sequence[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Compute minimal ID-aware sparse overlay diff between bundled and current transform rules."""
    bundled_norm = [
        _canonical_rule_dict(item)
        for item in (bundled_rules or [])
        if isinstance(item, dict) and item.get("id")
    ]
    current_norm = [
        _canonical_rule_dict(item)
        for item in (current_rules or [])
        if isinstance(item, dict) and item.get("id")
    ]

    bundled_by_key = {_rule_key(r["id"]): r for r in bundled_norm}
    current_keys = {_rule_key(r["id"]) for r in current_norm}

    disabled: list[str] = []
    removed: list[str] = [r["id"] for r in bundled_norm if _rule_key(r["id"]) not in current_keys]
    rules_override: list[dict[str, Any]] = []
    custom_keys: list[str] = []
    canonical_current_ids: list[str] = []

    for curr in current_norm:
        key = _rule_key(curr["id"])
        if key in bundled_by_key:
            bundled_rule = bundled_by_key[key]
            canonical_id = bundled_rule["id"]
            canonical_current_ids.append(canonical_id)
            curr_canonical = deepcopy(curr)
            curr_canonical["id"] = canonical_id
            curr_enabled = curr_canonical.get("enabled", True)
            bundled_enabled = bundled_rule.get("enabled", True)
            if _rule_body_without_enabled(curr_canonical) == _rule_body_without_enabled(
                bundled_rule
            ):
                if curr_enabled != bundled_enabled:
                    if not curr_enabled:
                        disabled.append(canonical_id)
                    else:
                        rules_override.append(curr_canonical)
            else:
                rules_override.append(curr_canonical)
        else:
            custom_keys.append(key)
            canonical_current_ids.append(curr["id"])
            rules_override.append(deepcopy(curr))

    # Default order when 'order' is omitted: custom rules first, then surviving bundled rules
    surviving_bundled_keys = [
        _rule_key(r["id"]) for r in bundled_norm if _rule_key(r["id"]) in current_keys
    ]
    default_key_order = custom_keys + surviving_bundled_keys
    actual_key_order = [_rule_key(rid) for rid in canonical_current_ids]

    delta: dict[str, Any] = {}
    if disabled:
        delta["disabled"] = disabled
    if removed:
        delta["removed"] = removed
    if rules_override:
        delta["rules"] = rules_override
    if actual_key_order != default_key_order:
        delta["order"] = canonical_current_ids
    return delta


def apply_archive_transform_overrides(
    bundled_rules: Sequence[dict[str, Any]] | None,
    raw_overrides: Any,
) -> list[dict[str, Any]]:
    """Merge an ID-aware archive_transform_overrides block over bundled archive_transforms."""
    bundled_norm = [
        _canonical_rule_dict(item)
        for item in (bundled_rules or [])
        if isinstance(item, dict) and item.get("id")
    ]
    if not isinstance(raw_overrides, dict):
        if raw_overrides is not None:
            logger.warning("Ignoring invalid archive_transform_overrides: expected mapping")
        return bundled_norm

    raw_disabled = raw_overrides.get("disabled")
    disabled_keys = (
        {_rule_key(item) for item in raw_disabled if isinstance(item, str) and item.strip()}
        if isinstance(raw_disabled, list)
        else set()
    )
    raw_removed = raw_overrides.get("removed")
    removed_keys = (
        {_rule_key(item) for item in raw_removed if isinstance(item, str) and item.strip()}
        if isinstance(raw_removed, list)
        else set()
    )

    effective_by_key: dict[str, dict[str, Any]] = {}
    surviving_bundled_keys: list[str] = []
    for b_rule in bundled_norm:
        key = _rule_key(b_rule["id"])
        if key in removed_keys:
            continue
        copy_rule = deepcopy(b_rule)
        if key in disabled_keys:
            copy_rule["enabled"] = False
        effective_by_key[key] = copy_rule
        surviving_bundled_keys.append(key)

    custom_keys: list[str] = []
    raw_rules = raw_overrides.get("rules")
    if isinstance(raw_rules, list):
        for raw_rule in raw_rules:
            if not isinstance(raw_rule, dict) or not raw_rule.get("id"):
                continue
            norm = _canonical_rule_dict(raw_rule)
            if not norm["id"]:
                continue
            key = _rule_key(norm["id"])
            if key in removed_keys:
                continue
            if key in effective_by_key:
                # Preserve bundled canonical ID casing when overriding a bundled rule
                norm["id"] = effective_by_key[key]["id"]
            if key in disabled_keys and "enabled" not in raw_rule:
                norm["enabled"] = False
            if key not in effective_by_key:
                custom_keys.append(key)
            effective_by_key[key] = norm

    default_sequence = custom_keys + surviving_bundled_keys

    raw_order = raw_overrides.get("order")
    if isinstance(raw_order, list) and raw_order:
        ordered_keys: list[str] = []
        seen: set[str] = set()
        for item in raw_order:
            if isinstance(item, str) and item.strip():
                key = _rule_key(item)
                if key in effective_by_key and key not in seen:
                    ordered_keys.append(key)
                    seen.add(key)
        for key in default_sequence:
            if key not in seen:
                ordered_keys.append(key)
                seen.add(key)
    else:
        ordered_keys = default_sequence

    return [effective_by_key[key] for key in ordered_keys]


def classify_transform_rule(
    rule: ArchiveTransformRule,
    bundled_by_id: dict[str, ArchiveTransformRule],
) -> ArchiveTransformRuleStatus:
    """Classify a rule against bundled defaults for UI origin badging and reset controls."""
    bundled = bundled_by_id.get(rule.id)
    if bundled is None:
        target_key = _rule_key(rule.id)
        bundled = next(
            (item for k, item in bundled_by_id.items() if _rule_key(k) == target_key),
            None,
        )
    if bundled is None:
        return ArchiveTransformRuleStatus(
            origin=ArchiveTransformOrigin.CUSTOM,
            is_bundled=False,
            is_modified=False,
            enabled=rule.enabled,
            differs_from_bundled_enabled=False,
        )
    is_modified = _rule_body_without_enabled(rule.to_dict()) != _rule_body_without_enabled(
        bundled.to_dict()
    )
    return ArchiveTransformRuleStatus(
        origin=(ArchiveTransformOrigin.MODIFIED if is_modified else ArchiveTransformOrigin.BUNDLED),
        is_bundled=True,
        is_modified=is_modified,
        enabled=rule.enabled,
        differs_from_bundled_enabled=rule.enabled != bundled.enabled,
    )


def _infer_primary_canonical_root(plugin: BaseGamePlugin | None) -> str:
    """Infer a sensible default destination root from plugin deployment rules."""
    if plugin is not None:
        for rule in getattr(plugin, "deployment_rules", []):
            if getattr(rule, "strategy", "") == "ignore":
                continue
            pattern = str(getattr(rule, "pattern", "")).strip()
            if not pattern or pattern in ("*", "**"):
                continue
            cleaned = pattern.removesuffix("/**").rstrip("/")
            if cleaned and not cleaned.startswith(("*", ".")):
                return cleaned
    return "Mods"


def _canonical_guard_patterns(plugin: BaseGamePlugin | None, fallback_dest: str) -> list[str]:
    guards: list[str] = []
    seen: set[str] = set()
    if plugin is not None:
        for rule in getattr(plugin, "deployment_rules", []):
            if getattr(rule, "strategy", "") == "ignore":
                continue
            pattern = str(getattr(rule, "pattern", "")).strip()
            if not pattern or pattern in ("*", "**"):
                continue
            top = PurePosixPath(pattern).parts[0] if PurePosixPath(pattern).parts else ""
            if top and not top.startswith(("*", ".")):
                guard = f"{top}/**"
                if guard.lower() not in seen:
                    guards.append(guard)
                    seen.add(guard.lower())
    if not guards and fallback_dest and fallback_dest != ".":
        top = PurePosixPath(fallback_dest).parts[0]
        if top:
            guards.append(f"{top}/**")
    return guards[:6]


def build_rule_from_template(
    template_id: str,
    existing_ids: Collection[str],
    plugin: BaseGamePlugin | None = None,
) -> ArchiveTransformRule:
    """Build a starter ArchiveTransformRule from a named UI template."""
    dest_root = _infer_primary_canonical_root(plugin)
    guards = _canonical_guard_patterns(plugin, dest_root)

    if template_id == "route_extension":
        return ArchiveTransformRule(
            id=slugify_rule_id("route_loose_files", existing_ids),
            name="Route Loose Files by Extension",
            description="Routes loose archive files directly into the target mod folder.",
            unwrap_single_folder=True,
            enabled=True,
            when=ArchiveTransformCondition(
                has_any=["*.pak"],
                missing_all=guards,
            ),
            route=[
                ArchiveTransformMapping(match="*.pak", to=dest_root),
            ],
        )

    if template_id == "remap_subfolder":
        return ArchiveTransformRule(
            id=slugify_rule_id("remap_subfolder", existing_ids),
            name="Remap Non-Standard Subfolder",
            description="Relocates a non-standard mod subfolder into the expected game directory.",
            unwrap_single_folder=True,
            enabled=True,
            when=ArchiveTransformCondition(
                has_any=["mods/**"],
                missing_all=guards,
            ),
            route=[
                ArchiveTransformMapping(match="mods/**", to=dest_root),
            ],
        )

    if template_id == "wrap_loose_files":
        return ArchiveTransformRule(
            id=slugify_rule_id("wrap_loose_mod_files", existing_ids),
            name="Wrap Loose Root Files into Mod Folder",
            description="Places loose root files into an isolated subfolder named after the mod.",
            unwrap_single_folder=True,
            enabled=True,
            when=ArchiveTransformCondition(
                has_any=["*"],
                missing_all=guards,
            ),
            route=[
                ArchiveTransformMapping(match="*", to=f"{dest_root}/{{mod_title}}"),
            ],
        )

    return ArchiveTransformRule(
        id=slugify_rule_id("custom_transform", existing_ids),
        name="",
        description="",
        unwrap_single_folder=True,
        enabled=True,
        when=ArchiveTransformCondition(),
        route=[],
    )


def build_transform_rule_from_recipe(
    folder_mappings: dict[str, str],
    root_subfolder: str | None,
    plugin: BaseGamePlugin,
    existing_ids: Collection[str],
    *,
    staged_dirs: Collection[str] = (),
    mod_title: str = "",
) -> ArchiveTransformRule:
    """Synthesize a reusable ArchiveTransformRule from a per-mod recipe's folder mappings."""
    dir_set = {d.strip("/").lower() for d in staged_dirs if d.strip("/")}
    has_any: list[str] = []
    has_any_seen: set[str] = set()
    missing_all: list[str] = []
    missing_seen: set[str] = set()
    routes: list[ArchiveTransformMapping] = []
    route_seen: set[tuple[str, str]] = set()

    def _add_has_any(pat: str) -> None:
        if pat.lower() not in has_any_seen:
            has_any.append(pat)
            has_any_seen.add(pat.lower())

    def _add_missing_all(pat: str) -> None:
        if pat.lower() not in missing_seen:
            missing_all.append(pat)
            missing_seen.add(pat.lower())

    rel_sources: list[str] = []
    dests: list[str] = []

    for raw_src, raw_dest in folder_mappings.items():
        src = raw_src.strip().strip("/")
        dest = raw_dest.strip().strip("/") or "."
        if not src:
            continue

        # Strip selected root_subfolder prefix if present so the rule operates cleanly after unwrap
        rel_src = src
        if root_subfolder:
            prefix = f"{root_subfolder.strip('/')}/"
            if rel_src.lower().startswith(prefix.lower()):
                rel_src = rel_src[len(prefix) :]

        rel_sources.append(rel_src)
        dests.append(dest)

        src_path = PurePosixPath(rel_src)
        is_dir = rel_src.lower() in dir_set or src.lower() in dir_set or not src_path.suffix

        if is_dir:
            match_pat = f"{rel_src}/**"
            _add_has_any(match_pat)
            key = (match_pat.lower(), dest.lower())
            if key not in route_seen:
                routes.append(ArchiveTransformMapping(match=match_pat, to=dest))
                route_seen.add(key)
        else:
            ext = src_path.suffix
            if len(src_path.parts) == 1 and ext:
                match_pat = f"*{ext}"
            elif ext:
                parent_str = src_path.parent.as_posix()
                match_pat = f"{parent_str}/*{ext}"
            else:
                match_pat = rel_src
            _add_has_any(match_pat)
            key = (match_pat.lower(), dest.lower())
            if key not in route_seen:
                routes.append(ArchiveTransformMapping(match=match_pat, to=dest))
                route_seen.add(key)

    rel_sources_lower = [rs.lower() for rs in rel_sources]
    src_tops = {PurePosixPath(rs).parts[0].lower() for rs in rel_sources if PurePosixPath(rs).parts}

    for dest in dests:
        if dest == ".":
            continue
        dest_parts = PurePosixPath(dest).parts
        if not dest_parts:
            continue
        dest_top = dest_parts[0]
        if dest_top.lower() not in src_tops:
            if not dest_top.startswith(("*", ".")):
                _add_missing_all(f"{dest_top}/**")
        else:
            dest_lower = dest.lower()
            encloses_src = any(
                rs_lower == dest_lower or rs_lower.startswith(f"{dest_lower}/")
                for rs_lower in rel_sources_lower
            )
            if not encloses_src and not dest.startswith(("*", ".")):
                _add_missing_all(f"{dest}/**")

    if not missing_all:
        for guard in _canonical_guard_patterns(plugin, _infer_primary_canonical_root(plugin)):
            guard_parts = PurePosixPath(guard).parts
            guard_top = guard_parts[0].lower() if guard_parts else ""
            if guard_top and guard_top in src_tops:
                continue
            _add_missing_all(guard)

    # If user only set root_subfolder without folder_mappings, provide a starter skeleton
    if not routes and root_subfolder:
        dest_root = _infer_primary_canonical_root(plugin)
        _add_has_any("*")
        routes.append(ArchiveTransformMapping(match="*", to=dest_root))

    name_hint = (
        f"Custom Rule ({mod_title.strip()})" if mod_title.strip() else "Custom Archive Transform"
    )
    return ArchiveTransformRule(
        id=slugify_rule_id(mod_title or "custom_transform", existing_ids),
        name=name_hint,
        description="Created from a mod's Install Configuration.",
        unwrap_single_folder=True,
        enabled=True,
        when=ArchiveTransformCondition(has_any=has_any, missing_all=missing_all),
        route=routes,
    )
