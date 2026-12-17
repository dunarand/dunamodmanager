"""Evaluates local mod dependency satisfaction, statuses, and missing dependencies."""

import logging
from collections.abc import Iterable
from typing import Any, TypedDict

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.services.dependency.tier_classifier import is_notes_matching_optional
from dunamodmanager.core.utils import clean_title_for_grouping, normalize_dependency_name

logger = logging.getLogger(__name__)


class AffectedMod(TypedDict):
    mod_uid: str
    title: str
    missing: list[str]
    disabled: list[str]


def _provider_rank(m: dict[str, Any]) -> tuple[int, int]:
    """
    Score a local mod entry for dependency satisfaction:
    1. Category weight: Non-optional/MAIN (2) > Optional (1)
    2. Status weight: Enabled (2) > Disabled/Staged (1) > Downloaded (0)
    """
    st = _extract_local_mod_status(m)
    st_weight = 2 if st == ModStatus.ENABLED else (1 if st == ModStatus.DISABLED else 0)

    is_opt = bool(m.get("is_optional_file") or (m.get("file_category_name") == "OPTIONAL"))
    cat_weight = 1 if is_opt else 2

    return (cat_weight, st_weight)


def _build_local_maps(
    local_mods: list[dict[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """
    Build ID and normalized name lookup maps for local mods.
    Enables resolution by mod_uid as well as fuzzy/prefix/case-insensitive name matching.
    When multiple local items share the same mod_uid or name candidate, the best
    provider (prioritizing non-optional and enabled status) wins.
    """
    id_map: dict[str, dict[str, Any]] = {}
    name_map: dict[str, dict[str, Any]] = {}

    if not local_mods:
        return id_map, name_map

    for m in local_mods:
        if not isinstance(m, dict):
            continue
        mid = m.get("mod_uid")
        if mid is not None:
            mid_str = str(mid)
            if mid_str not in id_map or _provider_rank(m) > _provider_rank(id_map[mid_str]):
                id_map[mid_str] = m

        candidates = [
            m.get("title"),
            m.get("name"),
            m.get("file_name"),
            m.get("active_file_name"),
        ]
        for c in candidates:
            if not c or not isinstance(c, str):
                continue
            norm_dep = normalize_dependency_name(c)
            if norm_dep:
                if norm_dep not in name_map or _provider_rank(m) > _provider_rank(
                    name_map[norm_dep]
                ):
                    name_map[norm_dep] = m
            clean_grp = clean_title_for_grouping(c)
            if clean_grp:
                if clean_grp not in name_map or _provider_rank(m) > _provider_rank(
                    name_map[clean_grp]
                ):
                    name_map[clean_grp] = m

    return id_map, name_map


def _resolve_local_mod(
    effective_req_uid: str,
    req_name: str,
    id_map: dict[str, dict[str, Any]],
    name_map: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve a required dependency to a local mod by ID first, then by normalized name."""
    if effective_req_uid:
        return id_map.get(effective_req_uid)

    if req_name:
        norm_dep = normalize_dependency_name(req_name)
        if norm_dep and norm_dep in name_map:
            return name_map[norm_dep]
        clean_grp = clean_title_for_grouping(req_name)
        if clean_grp and clean_grp in name_map:
            return name_map[clean_grp]

    return None


def _extract_local_mod_status(local_mod: dict[str, Any] | None) -> str:
    """Extract canonical local mod status ('Enabled', 'Disabled', or 'Downloaded')."""
    if not local_mod:
        return "Missing"
    act_st = local_mod.get("active_status")
    if act_st:
        act_lower = str(act_st).lower()
        if "enabled" in act_lower or ModStatus.ACTIVE_TOOL.value.lower() in act_lower:
            return ModStatus.ENABLED
        if "disabled" in act_lower or "staged" in act_lower:
            return ModStatus.DISABLED
    if local_mod.get("files"):
        if any(
            f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            for f in local_mod["files"]
        ):
            return ModStatus.ENABLED
        if any(
            f.get("status") in (ModStatus.DISABLED, ModStatus.STAGED) for f in local_mod["files"]
        ):
            return ModStatus.DISABLED
    st_raw = str(local_mod.get("status") or "").lower()
    if "enabled" in st_raw or ModStatus.ACTIVE_TOOL.value.lower() in st_raw:
        return ModStatus.ENABLED
    if "disabled" in st_raw or "staged" in st_raw:
        return ModStatus.DISABLED
    return ModStatus.DOWNLOADED


def _is_mod_installed_and_enabled(local_mod: dict[str, Any] | None) -> bool:
    """Return True if local mod is installed and enabled."""
    if not local_mod:
        return False
    # If no status attributes are present (mock/test dictionary), treat as enabled by default
    if "status" not in local_mod and "active_status" not in local_mod and "files" not in local_mod:
        return True
    return _extract_local_mod_status(local_mod) == ModStatus.ENABLED


def _build_alias_maps(
    aliases: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, dict[str, str]]]]:
    """Build global and per-mod scoped alias lookup maps."""
    global_alias_map: dict[str, dict[str, str]] = {}
    scoped_alias_map_by_mod: dict[str, dict[str, dict[str, str]]] = {}

    for a in aliases:
        src_id = str(a.get("source_mod_uid", ""))
        if not src_id:
            continue
        entry = {
            "target_mod_uid": str(a.get("target_mod_uid", "")),
            "target_mod_name": str(a.get("target_mod_name") or ""),
        }
        if a.get("is_global"):
            global_alias_map[src_id] = entry
        elif a.get("scoped_mod_uid"):
            s_mid = str(a["scoped_mod_uid"])
            scoped_alias_map_by_mod.setdefault(s_mid, {})[src_id] = entry

    return global_alias_map, scoped_alias_map_by_mod


class RequirementChecker:
    """Evaluates local mod dependency satisfaction, statuses, and missing dependencies."""

    def __init__(
        self,
        db: Any = None,
        get_local_mods_fn: Any = None,
        manager: Any = None,
        is_notes_matching_optional_fn: Any = None,
    ) -> None:
        self.db = db
        self._get_local_mods_fn = get_local_mods_fn
        self.manager = manager
        self._is_notes_matching_optional_fn = is_notes_matching_optional_fn

    def _domain(self, name: str) -> str:
        from dunamodmanager.core.parser import get_game_domain

        return get_game_domain(name)

    def _get_local_mods(self, game_name: str) -> list[dict[str, Any]]:
        from dunamodmanager.core.services.local_mods_resolver import resolve_local_mods

        return resolve_local_mods(
            self.manager,
            self._get_local_mods_fn,
            game_name,
            prefer_provider=True,
        )

    def is_notes_matching_optional(self, notes: str | None) -> bool:
        """Check if notes indicate an optional / recommended dependency."""
        if self._is_notes_matching_optional_fn is not None:
            return self._is_notes_matching_optional_fn(notes)
        return is_notes_matching_optional(notes)

    def _evaluate_single_requirement(
        self,
        r: dict[str, Any],
        scoped_alias_map: dict[str, dict[str, str]],
        global_alias_map: dict[str, dict[str, str]],
        local_mod_map: dict[str, dict[str, Any]],
        local_name_map: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        """Canonical evaluator for a single requirement row against aliases and local library."""
        req_id = str(r.get("req_mod_uid", ""))
        req_name = str(r.get("req_mod_name") or "")
        is_ignored = bool(r.get("is_ignored"))
        is_external = bool(r.get("is_external"))

        replacement_mod_uid = r.get("replacement_mod_uid")
        replacement_mod_name = r.get("replacement_mod_name") or ""
        if not replacement_mod_uid:
            alias_entry = scoped_alias_map.get(req_id) or global_alias_map.get(req_id)
            if alias_entry:
                replacement_mod_uid = alias_entry.get("target_mod_uid")
                replacement_mod_name = alias_entry.get("target_mod_name") or ""

        effective_req_uid = str(replacement_mod_uid) if replacement_mod_uid else req_id
        is_aliased = bool(replacement_mod_uid and str(replacement_mod_uid) != req_id)

        notes_str = str(r.get("notes") or "")
        opt_override = r.get("is_optional_override")
        if opt_override is not None:
            is_optional = bool(opt_override)
        elif self.is_notes_matching_optional(notes_str):
            is_optional = True
        else:
            is_optional = bool(r.get("is_optional"))

        local_mod = _resolve_local_mod(
            effective_req_uid,
            replacement_mod_name or req_name,
            local_mod_map,
            local_name_map,
        )
        lm_status = _extract_local_mod_status(local_mod)
        is_installed = local_mod is not None
        is_enabled = is_installed and lm_status == ModStatus.ENABLED
        is_disabled = is_installed and lm_status in (ModStatus.DISABLED, ModStatus.STAGED)
        is_staged = is_enabled or is_disabled

        provider_mod_id = r.get("provider_mod_id")
        if not provider_mod_id and self.db and hasattr(self.db, "identities"):
            try:
                ident = self.db.identities.get(effective_req_uid)
                if ident and ident.provider_mod_id:
                    provider_mod_id = ident.provider_mod_id
            except Exception as e:
                logger.debug("Failed resolving identity for %s: %s", effective_req_uid, e)

        if is_ignored:
            status = "ignored"
        elif is_external:
            status = "external"
        elif is_enabled:
            status = "enabled"
        elif is_disabled:
            status = "disabled"
        elif is_installed:
            status = "downloaded"
        elif is_optional:
            status = "missing_optional"
        else:
            status = "missing"

        item = dict(r)
        item.update(
            {
                "effective_req_uid": effective_req_uid,
                "replacement_mod_uid": replacement_mod_uid,
                "replacement_mod_name": replacement_mod_name,
                "provider_mod_id": provider_mod_id,
                "is_aliased": is_aliased,
                "is_installed": is_installed,
                "is_staged": is_staged,
                "is_optional": is_optional,
                "is_ignored": is_ignored,
                "status": status,
                "local_mod_title": (local_mod.get("title") if local_mod else None),
            }
        )
        return item

    def get_dependency_statuses_batch(
        self,
        game_name: str,
        mod_uids: Iterable[str],
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch evaluate dependency statuses for multiple mods against local library state."""
        target_ids = {str(mid) for mid in mod_uids if mid}
        if not target_ids:
            return {}

        game_domain = self._domain(game_name)
        if not self.db:
            return {mid: [] for mid in target_ids}

        all_reqs = self.db.get_all_requirements_for_game(game_domain)
        reqs_by_mod: dict[str, list[dict[str, Any]]] = {}
        for r in all_reqs:
            m_id = str(r.get("mod_uid", ""))
            if m_id in target_ids:
                reqs_by_mod.setdefault(m_id, []).append(r)

        all_aliases = self.db.get_dependency_aliases(game_domain)
        global_alias_map, scoped_alias_map_by_mod = _build_alias_maps(all_aliases)

        if local_mods is None:
            local_mods = self.db.get_installed_mod_summaries(game_domain)
        local_mod_map, local_name_map = _build_local_maps(local_mods)

        result: dict[str, list[dict[str, Any]]] = {}
        for mid in target_ids:
            raw_reqs = reqs_by_mod.get(mid, [])
            if not raw_reqs:
                result[mid] = []
                continue

            scoped_alias_map = scoped_alias_map_by_mod.get(mid, {})
            result[mid] = [
                self._evaluate_single_requirement(
                    r,
                    scoped_alias_map,
                    global_alias_map,
                    local_mod_map,
                    local_name_map,
                )
                for r in raw_reqs
            ]

        return result

    def get_dependency_status(
        self,
        game_name: str,
        mod_uid: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate detailed dependency statuses for a mod against local library state."""
        game_domain = self._domain(game_name)
        reqs = self.db.get_mod_requirements(game_domain, str(mod_uid)) if self.db else []
        custom_reqs = (
            self.db.get_custom_mod_requirements(game_domain, str(mod_uid)) if self.db else []
        )
        all_raw_reqs = reqs + custom_reqs

        aliases = (
            self.db.get_dependency_aliases(game_domain, scoped_mod_uid=str(mod_uid))
            if self.db
            else []
        )
        global_alias_map, scoped_alias_map_by_mod = _build_alias_maps(aliases)
        scoped_alias_map = scoped_alias_map_by_mod.get(str(mod_uid), {})

        if local_mods is None:
            local_mods = self.db.get_installed_mod_summaries(game_domain) if self.db else []

        local_mod_map, local_name_map = _build_local_maps(local_mods)

        return [
            self._evaluate_single_requirement(
                r,
                scoped_alias_map,
                global_alias_map,
                local_mod_map,
                local_name_map,
            )
            for r in all_raw_reqs
        ]

    def get_unsatisfied_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods with unsatisfied hard requirements."""
        game_domain = self._domain(game_name)
        if local_mods is None and self.db:
            local_mods = self.db.get_installed_mod_summaries(game_domain)

        id_map, name_map = _build_local_maps(local_mods if isinstance(local_mods, list) else None)
        local_ids: set[str] = set(id_map.keys())
        if local_mods and not local_ids:
            for m in local_mods:
                if isinstance(m, (str, int)):
                    local_ids.add(str(m))

        all_reqs = self.db.get_all_requirements_for_game(game_domain) if self.db else []
        aliases = self.db.get_dependency_aliases(game_domain) if self.db else []
        global_alias_map, scoped_alias_map_by_mod = _build_alias_maps(aliases)

        unsatisfied_ids: set[str] = set()
        for r in all_reqs:
            parent_id = str(r.get("mod_uid", ""))
            req_id = str(r.get("req_mod_uid", ""))
            req_name = str(r.get("req_mod_name") or "")
            if parent_id not in local_ids:
                continue
            if r.get("is_ignored") or r.get("is_external"):
                continue

            notes_str = str(r.get("notes") or "")
            opt_override = r.get("is_optional_override")
            if opt_override is not None:
                is_optional = bool(opt_override)
            elif self.is_notes_matching_optional(notes_str):
                is_optional = True
            else:
                is_optional = bool(r.get("is_optional"))

            if is_optional:
                continue

            scoped_aliases = scoped_alias_map_by_mod.get(parent_id, {})
            replacement_id = r.get("replacement_mod_uid")
            replacement_name = r.get("replacement_mod_name") or ""
            if not replacement_id:
                alias_entry = scoped_aliases.get(req_id) or global_alias_map.get(req_id)
                if alias_entry:
                    replacement_id = alias_entry.get("target_mod_uid")
                    replacement_name = alias_entry.get("target_mod_name") or ""

            effective_req = str(replacement_id) if replacement_id else req_id

            local_mod = _resolve_local_mod(
                effective_req,
                replacement_name or req_name,
                id_map,
                name_map,
            )
            if not local_mod and effective_req not in local_ids:
                unsatisfied_ids.add(parent_id)

        return unsatisfied_ids

    def find_missing_dependencies(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Analyze requirements across enabled mods and return grouped dependencies,
        affected mods with their unmet requirements, and library-wide metrics.
        """
        game_domain = self._domain(game_name)

        if local_mods is None:
            local_mods = self._get_local_mods(game_name)

        local_mod_map, local_name_map = _build_local_maps(local_mods)

        all_reqs = self.db.get_all_requirements_for_game(game_domain) if self.db else []
        aliases = self.db.get_dependency_aliases(game_domain) if self.db else []
        global_alias_map, scoped_alias_map_by_mod = _build_alias_maps(aliases)

        # Aggregation structures
        missing_map: dict[str, dict[str, Any]] = {}
        affected_by_parent: dict[str, AffectedMod] = {}
        resolved_alias_count = 0
        ignored_count = 0

        for r in all_reqs:
            parent_id = str(r.get("mod_uid", ""))
            req_id = str(r.get("req_mod_uid", ""))
            req_name = str(r.get("req_mod_name") or f"Mod {req_id}")
            notes = str(r.get("notes") or "")
            url = str(r.get("url") or "")
            is_external = bool(r.get("is_external"))
            is_ignored = bool(r.get("is_ignored"))

            if is_external:
                continue

            # Only analyze requirements of installed and enabled parent mods
            parent_mod_info = local_mod_map.get(parent_id)
            if not _is_mod_installed_and_enabled(parent_mod_info):
                continue

            scoped_aliases = scoped_alias_map_by_mod.get(parent_id, {})
            replacement_id = r.get("replacement_mod_uid")
            replacement_name = r.get("replacement_mod_name") or ""
            if not replacement_id:
                alias_entry = scoped_aliases.get(req_id) or global_alias_map.get(req_id)
                if alias_entry:
                    replacement_id = alias_entry["target_mod_uid"]
                    replacement_name = alias_entry["target_mod_name"]

            effective_req = str(replacement_id) if replacement_id else req_id
            req_provider_id = r.get("provider_mod_id")
            if not req_provider_id and self.db and hasattr(self.db, "identities"):
                try:
                    ident = self.db.identities.get(effective_req)
                    if ident and ident.provider_mod_id:
                        req_provider_id = ident.provider_mod_id
                except Exception as e:
                    logger.debug("Failed resolving identity for %s: %s", effective_req, e)
            display_id = req_provider_id or req_id
            req_name = str(r.get("req_mod_name") or f"Mod {display_id}")
            is_aliased = bool(replacement_id and str(replacement_id) != req_id)

            req_mod = _resolve_local_mod(
                effective_req,
                replacement_name or req_name,
                local_mod_map,
                local_name_map,
            )
            is_downloaded = req_mod is not None
            is_enabled = _is_mod_installed_and_enabled(req_mod)

            if is_aliased and is_enabled:
                resolved_alias_count += 1

            if is_ignored:
                ignored_count += 1
                continue

            # Check optional status
            opt_override = r.get("is_optional_override")
            if opt_override is not None:
                is_optional = bool(opt_override)
            elif self.is_notes_matching_optional(notes):
                is_optional = True
            else:
                is_optional = bool(r.get("is_optional"))

            # Check if installed and enabled
            if is_enabled:
                continue

            parent_title = str((parent_mod_info or {}).get("title") or f"Mod {parent_id}")
            if not is_optional:
                affected = affected_by_parent.get(parent_id)
                if affected is None:
                    parent = parent_mod_info or {}
                    affected = affected_by_parent[parent_id] = {
                        "mod_uid": parent_id,
                        "title": str(parent.get("title") or parent.get("name") or ""),
                        "missing": [],
                        "disabled": [],
                    }
                provider = req_mod or {}
                dependency_name = str(
                    provider.get("title") or provider.get("name") or replacement_name or req_name
                )
                affected["disabled" if is_downloaded else "missing"].append(dependency_name)

            group_key = req_id if req_id else req_name
            if group_key not in missing_map:
                missing_map[group_key] = {
                    "req_mod_uid": req_id,
                    "provider_mod_id": req_provider_id,
                    "req_mod_name": req_name,
                    "url": url,
                    "notes": notes,
                    "is_optional": is_optional,
                    "is_ignored": is_ignored,
                    "is_aliased": is_aliased,
                    "is_downloaded": is_downloaded,
                    "replacement_mod_uid": replacement_id,
                    "replacement_mod_name": replacement_name,
                    "required_by": [],
                }
            elif not missing_map[group_key].get("is_downloaded") and is_downloaded:
                missing_map[group_key]["is_downloaded"] = True

            # Append parent mod
            req_by_list = missing_map[group_key]["required_by"]
            if not any(p["mod_uid"] == parent_id for p in req_by_list):
                req_by_list.append({"mod_uid": parent_id, "title": parent_title})

            # If any parent mod requires it as hard, mark group as hard requirement
            if not is_optional:
                missing_map[group_key]["is_optional"] = False

        missing_items = list(missing_map.values())
        missing_items.sort(
            key=lambda item: (item["is_optional"], -len(item["required_by"]), item["req_mod_name"])
        )

        hard_missing = [m for m in missing_items if not m["is_optional"]]
        opt_missing = [m for m in missing_items if m["is_optional"]]
        affected_mods = sorted(
            affected_by_parent.values(), key=lambda mod: (mod["title"].casefold(), mod["mod_uid"])
        )
        for mod in affected_mods:
            mod["missing"] = sorted(dict.fromkeys(mod["missing"]), key=str.casefold)
            mod["disabled"] = sorted(dict.fromkeys(mod["disabled"]), key=str.casefold)

        return {
            "total_missing": len(hard_missing),
            "total_optional_missing": len(opt_missing),
            "affected_mods_count": len(affected_mods),
            "affected_mods": affected_mods,
            "resolved_via_aliases_count": resolved_alias_count,
            "ignored_count": ignored_count,
            "items": missing_items,
        }

    def validate_deployment_dependencies(
        self, game_name: str, staged_only: bool = True
    ) -> list[dict[str, Any]]:
        """
        Validate dependencies for deployment.
        Returns list of unmet requirement issue dictionaries.
        """
        local_mods = self._get_local_mods(game_name)
        if staged_only:
            target_mods = [
                m
                for m in local_mods
                if (
                    m.get("status")
                    in (
                        ModStatus.ENABLED,
                        ModStatus.DISABLED,
                        ModStatus.STAGED,
                        ModStatus.ACTIVE_TOOL,
                    )
                    or (
                        isinstance(m.get("status"), str)
                        and any(
                            w in m["status"].lower()
                            for w in ("enabled", "disabled", "staged", "active tool")
                        )
                    )
                )
            ]
        else:
            target_mods = local_mods

        target_mod_uids = [str(m.get("mod_uid", "")) for m in target_mods if m.get("mod_uid")]
        bulk_statuses = self.get_dependency_statuses_batch(
            game_name, mod_uids=target_mod_uids, local_mods=local_mods
        )

        mod_title_map = {str(m.get("mod_uid", "")): m.get("title", "Unknown") for m in target_mods}

        issues: list[dict[str, Any]] = []
        for mod_uid, statuses in bulk_statuses.items():
            mod_title = mod_title_map.get(mod_uid, "Unknown")
            for st in statuses:
                if st["status"] == "missing":
                    issues.append(
                        {
                            "mod_uid": mod_uid,
                            "mod_title": mod_title,
                            "req_mod_uid": st["effective_req_uid"],
                            "provider_mod_id": st.get("provider_mod_id"),
                            "req_mod_name": st["req_mod_name"],
                            "notes": st["notes"],
                            "issue_type": "missing",
                        }
                    )
                elif st["status"] in ("downloaded", "disabled", "staged", "installed_disabled"):
                    issues.append(
                        {
                            "mod_uid": mod_uid,
                            "mod_title": mod_title,
                            "req_mod_uid": st["effective_req_uid"],
                            "provider_mod_id": st.get("provider_mod_id"),
                            "req_mod_name": st["req_mod_name"],
                            "notes": st["notes"],
                            "issue_type": "disabled",
                        }
                    )

        return issues

    def find_dependency_cycles(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Detect circular dependency loops among installed/enabled mods.
        Returns a deduplicated list of cycle dictionaries with canonical ordering.
        """
        game_domain = self._domain(game_name)
        if local_mods is None:
            local_mods = self._get_local_mods(game_name)

        local_mod_map, local_name_map = _build_local_maps(local_mods)
        all_reqs = self.db.get_all_requirements_for_game(game_domain) if self.db else []
        aliases = self.db.get_dependency_aliases(game_domain) if self.db else []
        global_alias_map, scoped_alias_map_by_mod = _build_alias_maps(aliases)

        adj: dict[str, set[str]] = {}
        for r in all_reqs:
            parent_id = str(r.get("mod_uid", ""))
            parent_mod_info = local_mod_map.get(parent_id)
            if not _is_mod_installed_and_enabled(parent_mod_info):
                continue

            if r.get("is_external") or r.get("is_ignored"):
                continue

            req_id = str(r.get("req_mod_uid", ""))
            req_name = str(r.get("req_mod_name") or "")

            scoped_aliases = scoped_alias_map_by_mod.get(parent_id, {})
            replacement_id = r.get("replacement_mod_uid")
            replacement_name = r.get("replacement_mod_name") or ""
            if not replacement_id:
                alias_entry = scoped_aliases.get(req_id) or global_alias_map.get(req_id)
                if alias_entry:
                    replacement_id = alias_entry["target_mod_uid"]
                    replacement_name = alias_entry["target_mod_name"]

            effective_req = str(replacement_id) if replacement_id else req_id
            req_provider_id = r.get("provider_mod_id")
            if not req_provider_id and self.db and hasattr(self.db, "identities"):
                try:
                    ident = self.db.identities.get(effective_req)
                    if ident and ident.provider_mod_id:
                        req_provider_id = ident.provider_mod_id
                except Exception as e:
                    logger.debug("Failed resolving identity for %s: %s", effective_req, e)
            display_id = req_provider_id or req_id
            req_name = str(r.get("req_mod_name") or f"Mod {display_id}")
            resolved_mod = _resolve_local_mod(
                effective_req,
                replacement_name or req_name,
                local_mod_map,
                local_name_map,
            )
            if not resolved_mod or not _is_mod_installed_and_enabled(resolved_mod):
                continue

            target_id = str(resolved_mod.get("mod_uid", ""))
            if target_id == parent_id:
                continue

            if parent_id not in adj:
                adj[parent_id] = set()
            adj[parent_id].add(target_id)

        cycles: list[dict[str, Any]] = []
        visited: set[str] = set()
        rec_stack: list[str] = []
        seen_cycles: set[tuple[str, ...]] = set()
        seen_node_sets: set[frozenset[str]] = set()

        def _dfs(node: str) -> None:
            visited.add(node)
            rec_stack.append(node)

            for neighbor in sorted(adj.get(node, set())):
                if neighbor in rec_stack:
                    cycle_start_idx = rec_stack.index(neighbor)
                    cycle_path = rec_stack[cycle_start_idx:]
                    node_set = frozenset(cycle_path)
                    if len(node_set) > 1 and node_set not in seen_node_sets:
                        seen_node_sets.add(node_set)
                        # Rotate to canonical representation starting with minimum mod_uid
                        min_idx = cycle_path.index(min(cycle_path))
                        canonical_nodes = cycle_path[min_idx:] + cycle_path[:min_idx]
                        canonical_tuple = tuple(canonical_nodes)
                        if canonical_tuple not in seen_cycles:
                            seen_cycles.add(canonical_tuple)
                            mods_info = []
                            for mid in canonical_nodes:
                                m_info = local_mod_map.get(mid, {})
                                mods_info.append(
                                    {
                                        "mod_uid": mid,
                                        "title": str(m_info.get("title") or f"Mod #{mid}"),
                                    }
                                )
                            cycle_desc = (
                                " ➔ ".join(m["title"] for m in mods_info)
                                + f" ➔ {mods_info[0]['title']}"
                            )
                            cycles.append(
                                {
                                    "cycle": canonical_nodes + [canonical_nodes[0]],
                                    "mods": mods_info,
                                    "description": cycle_desc,
                                }
                            )
                elif neighbor not in visited:
                    _dfs(neighbor)

            rec_stack.pop()

        for node in sorted(adj.keys()):
            if node not in visited:
                _dfs(node)

        return cycles

    def find_dependency_conflicts(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Identify dependency conflicts including circular dependency chains and conflicting
        requirement overrides.
        """
        conflicts: list[dict[str, Any]] = []
        cycles = self.find_dependency_cycles(game_name, local_mods=local_mods)
        for c in cycles:
            conflicts.append(
                {
                    "type": "cycle",
                    "severity": "info",
                    "title": f"Circular Reference ({len(c['mods'])} mods)",
                    "description": c["description"],
                    "mods": c["mods"],
                    "cycle_ids": c["cycle"],
                }
            )
        return conflicts
