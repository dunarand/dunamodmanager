"""Constructs directed dependency graph models and dependent hierarchies."""

import logging
from collections import defaultdict
from typing import Any

from dunamodmanager.core.models.enums import ModSourceType, ModStatus, ModTier
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.dependency.tier_classifier import TierClassifier
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)


class GraphBuilder:
    """Constructs directed dependency graph models and dependent hierarchies."""

    def __init__(
        self,
        db: Any = None,
        get_local_mods_fn: Any = None,
        manager: Any = None,
        tier_classifier: TierClassifier | None = None,
    ) -> None:
        self.db = db
        self._get_local_mods_fn = get_local_mods_fn
        self.manager = manager
        self.tier_classifier = tier_classifier or TierClassifier(db=db)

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
        return self.tier_classifier.is_notes_matching_optional(notes)

    def get_dependents_for_mod(self, game_name: str, req_mod_uid: str) -> list[dict[str, Any]]:
        """Get all mods in the active game that require req_mod_uid."""
        game_domain = get_game_domain(game_name)
        return self.db.get_dependents_for_mod(game_domain, req_mod_uid) if self.db else []

    def get_dependents_for_mods_batch(
        self, game_name: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Group dependents by the target that satisfies each requirement."""
        dependents: dict[str, list[dict[str, Any]]] = {str(uid): [] for uid in req_mod_uids if uid}
        if not self.db or not dependents:
            return {}
        game_domain = get_game_domain(game_name)
        requirements, _, _ = self._resolve_effective_requirements(
            self.db.get_all_requirements_for_game(game_domain),
            self.db.get_dependency_aliases(game_domain),
        )
        for requirement in requirements:
            target = requirement["effective_tgt"]
            if target in dependents:
                dependents[target].append(requirement)
        return dependents

    def get_active_dependents_for_mods(
        self, game_name: str, mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Check if any currently enabled/staged mods depend on the given mod_uids.
        Returns a mapping of {mod_uid: [list of dependent mod dicts]} for those
        with active dependents.
        """
        target_ids_set = {str(mid) for mid in mod_uids if mid}
        if not target_ids_set:
            return {}

        game_domain = get_game_domain(game_name)
        local_mods = self._get_local_mods(game_name)
        active_mods_map = {
            str(m.get("mod_uid")): m
            for m in local_mods
            if m.get("mod_uid")
            and (
                m.get("status") in (ModStatus.ENABLED, ModStatus.STAGED, ModStatus.ACTIVE_TOOL)
                or m.get("active_status")
                in (ModStatus.ENABLED, ModStatus.STAGED, ModStatus.ACTIVE_TOOL)
                or (
                    isinstance(m.get("status"), str)
                    and any(w in m["status"].lower() for w in ("enabled", "active tool"))
                )
                or (
                    isinstance(m.get("active_status"), str)
                    and any(w in m["active_status"].lower() for w in ("enabled", "active tool"))
                )
            )
        }

        deps_by_mod = None
        if self.db and hasattr(self.db, "get_dependents_for_mods_batch"):
            try:
                res = self.db.get_dependents_for_mods_batch(game_domain, list(target_ids_set))
                if isinstance(res, dict):
                    deps_by_mod = res
            except Exception as e:
                logger.debug("Failed calling get_dependents_for_mods_batch: %s", e)

        if deps_by_mod is None:
            deps_by_mod = {
                mid: self.db.get_dependents_for_mod(game_domain, mid) if self.db else []
                for mid in target_ids_set
            }

        active_dependents: dict[str, list[dict[str, Any]]] = {}
        for mid_str in target_ids_set:
            all_deps = deps_by_mod.get(mid_str, [])
            active_for_this = []
            for d in all_deps:
                dep_id = str(d.get("mod_uid"))
                if dep_id in active_mods_map and dep_id not in target_ids_set:
                    dep_item = dict(d)
                    mod_info = active_mods_map[dep_id]
                    dep_pid = mod_info.get("provider_mod_id")
                    dep_item["provider_mod_id"] = dep_pid
                    dep_disp = dep_pid or dep_id
                    dep_item["name"] = (
                        mod_info.get("title") or mod_info.get("name") or f"Mod #{dep_disp}"
                    )
                    active_for_this.append(dep_item)
            if active_for_this:
                active_dependents[mid_str] = active_for_this

        return active_dependents

    def get_deactivation_impact(
        self,
        game_name: str,
        target_file_names: set[str] | list[str],
        target_mod_uids: set[str] | list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """
        Check which active dependent mods will genuinely lose requirement satisfaction
        if the specified target_file_names are deactivated (disabled, unstaged, or deleted).
        """
        target_ids_set = {str(mid) for mid in target_mod_uids if mid}
        if not target_ids_set:
            return {}

        target_files_set = set(target_file_names)
        local_mods = self._get_local_mods(game_name)
        broken_mod_uids: set[str] = set()

        for mid in target_ids_set:
            mods_for_mid = [m for m in local_mods if str(m.get("mod_uid")) == mid]
            if not mods_for_mid:
                broken_mod_uids.add(mid)
                continue

            remaining_active = [
                m
                for m in mods_for_mid
                if (m.get("active_file_name") or m.get("file_name")) not in target_files_set
                and self._is_mod_active(m)
            ]

            has_primary_remaining = any(
                not (m.get("is_optional_file") or m.get("file_category_name") == "OPTIONAL")
                for m in remaining_active
            )
            has_any_primary_overall = any(
                not (m.get("is_optional_file") or m.get("file_category_name") == "OPTIONAL")
                for m in mods_for_mid
            )

            # If a primary provider remains active, or if the mod has no primary files overall
            # but at least one remaining active optional file, the dependency is still satisfied.
            if has_primary_remaining or (not has_any_primary_overall and remaining_active):
                continue

            broken_mod_uids.add(mid)

        if not broken_mod_uids:
            return {}

        return self.get_active_dependents_for_mods(game_name, list(broken_mod_uids))

    @staticmethod
    def _is_mod_active(mod_dict_or_item: Any) -> bool:
        if not mod_dict_or_item:
            return False
        st = (
            getattr(mod_dict_or_item, "active_status", None)
            or (mod_dict_or_item.get("status") if isinstance(mod_dict_or_item, dict) else None)
            or ""
        )
        if isinstance(st, str):
            st_lower = st.lower()
            if any(w in st_lower for w in ("enabled", "staged", "active")):
                return True
        files = getattr(mod_dict_or_item, "files", None) or (
            mod_dict_or_item.get("files") if isinstance(mod_dict_or_item, dict) else None
        )
        if files:
            for f in files:
                f_st = getattr(f, "status", None) or (
                    f.get("status") if isinstance(f, dict) else ""
                )
                if isinstance(f_st, str) and any(
                    w in f_st.lower() for w in ("enabled", "staged", "active")
                ):
                    return True
        return False

    @staticmethod
    def _build_local_mod_indexes(
        local_mods: list[dict[str, Any]],
    ) -> tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, dict[str, Any]],
    ]:
        local_mods_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for m in local_mods:
            mid_val = m.get("mod_uid")
            if mid_val is not None:
                local_mods_by_id[str(mid_val)].append(m)

        local_map: dict[str, dict[str, Any]] = {}
        for mid_str, items in local_mods_by_id.items():
            primary = items[0]
            for it in items:
                t = it.get("title", "")
                if " · " not in t:
                    primary = it
                    break
            local_map[mid_str] = primary

        return local_mods_by_id, local_map

    def _resolve_effective_requirements(
        self,
        all_reqs: list[dict[str, Any]],
        aliases: list[dict[str, Any]],
    ) -> tuple[
        list[dict[str, Any]],
        dict[str, list[bool]],
        dict[str, list[bool]],
    ]:
        global_alias_map: dict[str, dict[str, Any]] = {
            str(a["source_mod_uid"]): {
                "target_mod_uid": str(a["target_mod_uid"]),
                "target_mod_name": a.get("target_mod_name") or "",
            }
            for a in aliases
            if a.get("is_global")
        }
        scoped_alias_map: dict[tuple[str, str], dict[str, Any]] = {
            (str(a.get("scoped_mod_uid", "")), str(a["source_mod_uid"])): {
                "target_mod_uid": str(a["target_mod_uid"]),
                "target_mod_name": a.get("target_mod_name") or "",
            }
            for a in aliases
            if not a.get("is_global") and a.get("scoped_mod_uid")
        }

        effective_reqs: list[dict[str, Any]] = []
        incoming_opt_flags: dict[str, list[bool]] = defaultdict(list)
        incoming_ign_flags: dict[str, list[bool]] = defaultdict(list)

        for r in all_reqs:
            src = str(r.get("mod_uid", ""))
            raw_tgt = str(r.get("req_mod_uid", ""))

            rep_id = r.get("replacement_mod_uid")
            rep_name = r.get("replacement_mod_name") or None
            if not rep_id:
                scoped_alias = scoped_alias_map.get((src, raw_tgt))
                if scoped_alias:
                    rep_id = scoped_alias["target_mod_uid"]
                    rep_name = scoped_alias["target_mod_name"]
                elif raw_tgt in global_alias_map:
                    rep_id = global_alias_map[raw_tgt]["target_mod_uid"]
                    rep_name = global_alias_map[raw_tgt]["target_mod_name"]

            effective_tgt = str(rep_id) if rep_id else raw_tgt
            is_aliased = bool(rep_id and str(rep_id) != raw_tgt)
            is_ignored = bool(r.get("is_ignored"))

            notes_str = str(r.get("notes") or "")
            opt_override = r.get("is_optional_override")
            if opt_override is not None:
                is_optional = bool(opt_override)
            elif self.is_notes_matching_optional(notes_str):
                is_optional = True
            else:
                is_optional = bool(r.get("is_optional"))

            if effective_tgt:
                incoming_opt_flags[effective_tgt].append(is_optional)
                incoming_ign_flags[effective_tgt].append(is_ignored)

            req_item = dict(r)
            req_item["src"] = src
            req_item["raw_tgt"] = raw_tgt
            req_item["effective_tgt"] = effective_tgt
            req_item["replacement_mod_uid"] = rep_id
            req_item["replacement_mod_name"] = rep_name
            req_item["is_aliased"] = is_aliased
            req_item["is_optional"] = is_optional
            req_item["is_ignored"] = is_ignored
            effective_reqs.append(req_item)

        return effective_reqs, incoming_opt_flags, incoming_ign_flags

    @staticmethod
    def _find_relevant_mod_uids(
        effective_reqs: list[dict[str, Any]],
        local_map: dict[str, dict[str, Any]],
        focus_mod_uid: str | None,
    ) -> set[str]:
        adj_forward: dict[str, list[dict[str, Any]]] = defaultdict(list)
        adj_backward: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in effective_reqs:
            src = r["src"]
            tgt = r["effective_tgt"]
            if src:
                adj_forward[src].append(r)
            if tgt:
                adj_backward[tgt].append(r)

        relevant_mod_uids: set[str] = set()
        if focus_mod_uid is not None:
            focus_str = str(focus_mod_uid)
            relevant_mod_uids.add(focus_str)
            frontier = [focus_str]
            visited = set(frontier)
            while frontier:
                curr = frontier.pop(0)
                for req in adj_forward.get(curr, []):
                    t = req["effective_tgt"]
                    if t and t not in visited:
                        visited.add(t)
                        relevant_mod_uids.add(t)
                        frontier.append(t)
            frontier = [focus_str]
            visited = set(frontier)
            while frontier:
                curr = frontier.pop(0)
                for req in adj_backward.get(curr, []):
                    s = req["src"]
                    if s and s not in visited:
                        visited.add(s)
                        relevant_mod_uids.add(s)
                        frontier.append(s)
        else:
            relevant_mod_uids = set(local_map.keys())
            for r in effective_reqs:
                src = r["src"]
                tgt = r["effective_tgt"]
                if src in local_map and tgt:
                    relevant_mod_uids.add(tgt)

        return relevant_mod_uids

    @staticmethod
    def _build_graph_edges(
        effective_reqs: list[dict[str, Any]],
        relevant_mod_uids: set[str],
    ) -> list[dict[str, Any]]:
        edges: list[dict[str, Any]] = []
        for r in effective_reqs:
            src = r["src"]
            tgt = r["effective_tgt"]
            if src in relevant_mod_uids and tgt in relevant_mod_uids and src != tgt:
                is_ignored = bool(r.get("is_ignored"))
                is_optional = bool(r.get("is_optional"))

                edges.append(
                    {
                        "source": src,
                        "target": tgt,
                        "is_optional": is_optional,
                        "is_ignored": is_ignored,
                        "is_custom": bool(r.get("is_custom")),
                        "is_aliased": bool(r.get("is_aliased")),
                        "original_req_uid": r.get("raw_tgt"),
                        "replacement_mod_uid": r.get("replacement_mod_uid"),
                        "replacement_mod_name": r.get("replacement_mod_name"),
                        "notes": r.get("notes", ""),
                    }
                )
        return edges

    def _build_graph_nodes(
        self,
        relevant_mod_uids: set[str],
        local_map: dict[str, dict[str, Any]],
        local_mods_by_id: dict[str, list[dict[str, Any]]],
        effective_reqs: list[dict[str, Any]],
        edges: list[dict[str, Any]],
        incoming_opt_flags: dict[str, list[bool]],
        incoming_ign_flags: dict[str, list[bool]],
        focus_mod_uid: str | None,
        game_domain: str,
        installed_tiers: dict[str, str],
        framework_overrides: dict[str, Any],
        all_mod_tags: dict[str, Any],
    ) -> list[dict[str, Any]]:
        connected_ids = {e["source"] for e in edges} | {e["target"] for e in edges}
        if focus_mod_uid is not None:
            connected_ids.add(str(focus_mod_uid))

        in_deg_map: dict[str, int] = {}
        out_deg_map: dict[str, int] = {}
        required_edges = {
            (e["source"], e["target"]) for e in edges if not (e["is_optional"] or e["is_ignored"])
        }
        for source, target in required_edges:
            out_deg_map[source] = out_deg_map.get(source, 0) + 1
            in_deg_map[target] = in_deg_map.get(target, 0) + 1

        nodes: list[dict[str, Any]] = []
        for mid in relevant_mod_uids:
            lm = local_map.get(mid)
            items = local_mods_by_id.get(str(mid), [lm] if lm else [])
            is_installed = lm is not None
            is_staged = is_installed and any(self._is_mod_active(it) for it in items)

            if not is_installed and mid not in connected_ids:
                continue

            identity = self.db.identities.get(mid) if self.db else None
            if identity is not None and identity.game_domain != game_domain:
                raise ValueError("Dependency UUID belongs to a different game")

            name = None
            if lm:
                name = lm.get("title")
            if not name:
                for r in effective_reqs:
                    if r.get("effective_tgt") == mid and r.get("replacement_mod_name"):
                        name = r.get("replacement_mod_name")
                        break
                    if r.get("raw_tgt") == mid and r.get("req_mod_name"):
                        name = r.get("req_mod_name")
                        break
            if not name:
                p_id = identity.provider_mod_id if identity else None
                name = f"Mod {p_id or mid}"

            opt_flags = incoming_opt_flags.get(mid, [])
            is_node_optional = bool(opt_flags and all(opt_flags))

            ign_flags = incoming_ign_flags.get(mid, [])
            is_node_ignored = bool(ign_flags and all(ign_flags))

            if not is_node_ignored or not is_node_optional:
                for r in effective_reqs:
                    if str(r.get("src")) == str(mid) and str(r.get("effective_tgt")) == str(mid):
                        if not is_node_ignored and r.get("is_ignored"):
                            is_node_ignored = True
                        if not is_node_optional and (
                            r.get("is_optional") or r.get("is_optional_override")
                        ):
                            is_node_optional = True

            lm_status = ModStatus.DOWNLOADED
            if items:
                has_enabled = any(
                    it.get("active_status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                    or (
                        it.get("status")
                        and any(
                            w in str(it.get("status", "")).lower()
                            for w in ("enabled", "active tool")
                        )
                    )
                    or any(
                        f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                        for f in it.get("files", [])
                    )
                    for it in items
                )
                has_disabled = any(
                    it.get("active_status") in (ModStatus.DISABLED, ModStatus.STAGED)
                    or (
                        it.get("status")
                        and any(
                            w in str(it.get("status", "")).lower() for w in ("disabled", "staged")
                        )
                    )
                    or any(
                        f.get("status") in (ModStatus.DISABLED, ModStatus.STAGED)
                        for f in it.get("files", [])
                    )
                    for it in items
                )
                if has_enabled:
                    lm_status = ModStatus.ENABLED
                elif has_disabled:
                    lm_status = ModStatus.DISABLED

            if is_installed:
                if lm_status == ModStatus.ENABLED:
                    node_status = "enabled"
                elif lm_status in (ModStatus.DISABLED, ModStatus.STAGED):
                    node_status = "disabled"
                else:
                    node_status = "downloaded"
            elif is_node_ignored:
                node_status = "ignored"
            elif is_node_optional:
                node_status = "missing_optional"
            else:
                node_status = "missing"

            tier = installed_tiers.get(mid)
            if tier is None:
                tier = self.tier_classifier.classify_mod_tier(
                    game_domain,
                    mid,
                    name,
                    in_degree=in_deg_map.get(mid, 0),
                    out_degree=out_deg_map.get(mid, 0),
                    framework_overrides=framework_overrides,
                )

            matching_tags: list[dict[str, Any]] = list(all_mod_tags.get(str(mid), []))
            for it in items:
                for t in it.get("user_tags", []):
                    matching_tags.append(t)
                for f in it.get("files", []):
                    for t in f.get("user_tags", []):
                        matching_tags.append(t)

            has_hidden_tag = any(
                bool(t.get("is_hidden")) or str(t.get("is_hidden")) in ("1", "True", "true")
                for t in matching_tags
            )

            src_type = identity.source if identity is not None else ModSourceType.OFFSITE
            upstream_url = (
                ProviderIdentityService(self.db).browser_url(game_domain, mid)
                if identity is not None
                else None
            ) or ""

            nodes.append(
                {
                    "id": mid,
                    "mod_uid": mid,
                    "provider_mod_id": identity.provider_mod_id if identity else None,
                    "name": name,
                    "is_installed": is_installed,
                    "is_staged": is_staged,
                    "is_enabled": is_installed and lm_status == ModStatus.ENABLED,
                    "is_disabled": is_installed
                    and lm_status in (ModStatus.DISABLED, ModStatus.STAGED),
                    "is_framework": tier in (ModTier.ENGINE, ModTier.UTILITY),
                    "is_extender": tier == ModTier.ENGINE,
                    "tier": tier,
                    "is_optional": is_node_optional,
                    "is_ignored": is_node_ignored,
                    "status": node_status,
                    "has_hidden_tag": has_hidden_tag,
                    "source_type": str(src_type),
                    "upstream_url": upstream_url,
                }
            )

        return nodes

    def get_library_dependency_graph(
        self, game_name: str, focus_mod_uid: str | None = None
    ) -> dict[str, Any]:
        """
        Builds a directed dependency graph for the local library.
        Returns {'nodes': [...], 'edges': [...]}.
        """
        game_domain = get_game_domain(game_name)
        local_mods = self._get_local_mods(game_name)

        # 1. Build local mod indexes
        local_mods_by_id, local_map = self._build_local_mod_indexes(local_mods)

        # 2. Query dependencies, aliases, tags, and overrides
        installed_tiers = self.tier_classifier.classify_mod_tiers(game_name, local_mods=local_mods)
        framework_overrides = self.db.get_framework_overrides(game_domain) if self.db else {}
        all_reqs = self.db.get_all_requirements_for_game(game_domain) if self.db else []
        aliases = self.db.get_dependency_aliases(game_domain) if self.db else []
        all_mod_tags = self.db.get_all_mod_tags_for_game(game_domain) if self.db else {}

        # 3. Resolve effective requirements and incoming flags
        effective_reqs, incoming_opt_flags, incoming_ign_flags = (
            self._resolve_effective_requirements(all_reqs, aliases)
        )

        # 4. Extract relevant mod IDs for subgraph or library
        relevant_mod_uids = self._find_relevant_mod_uids(effective_reqs, local_map, focus_mod_uid)

        # 5. Build directed edges
        edges = self._build_graph_edges(effective_reqs, relevant_mod_uids)

        # 6. Build graph nodes with statuses, tiers, and tags
        nodes = self._build_graph_nodes(
            relevant_mod_uids=relevant_mod_uids,
            local_map=local_map,
            local_mods_by_id=local_mods_by_id,
            effective_reqs=effective_reqs,
            edges=edges,
            incoming_opt_flags=incoming_opt_flags,
            incoming_ign_flags=incoming_ign_flags,
            focus_mod_uid=focus_mod_uid,
            game_domain=game_domain,
            installed_tiers=installed_tiers,
            framework_overrides=framework_overrides,
            all_mod_tags=all_mod_tags,
        )

        return {"nodes": nodes, "edges": edges}
