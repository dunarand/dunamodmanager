"""Tier classifier and framework scoring engine for mods."""

import logging
import re
from collections.abc import Mapping
from typing import Any

from dunamodmanager.core.models.enums import ModSourceType, ModTier
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.dependency.constants import (
    _CORE_PROVIDER_PACKAGES,
    _EXACT_ENGINE_TITLES,
    _FRAMEWORK_KEYWORDS,
    _LIBRARY_CATEGORIES,
    _OPTIONAL_KEYWORDS,
    _SETTINGS_FRAMEWORK_TITLES,
)
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService

logger = logging.getLogger(__name__)
_FRAMEWORK_TITLE_PATTERN = re.compile(r"\b(?:" + "|".join(sorted(_FRAMEWORK_KEYWORDS)) + r")\b")
_FRAMEWORK_CATEGORY_WORDS = ("utility", "utilities", "core", "engine", "framework")


def _normalize_core_title(title: str) -> str:
    return re.sub(r"[\s_-]+", " ", title.casefold()).strip()


def is_notes_matching_optional(notes: str | None) -> bool:
    """Check if notes indicate an optional / recommended dependency."""
    if not notes:
        return False
    clean_notes = notes.lower().strip()
    return any(kw in clean_notes for kw in _OPTIONAL_KEYWORDS)


def is_core_engine(title: str = "") -> bool:
    """Check if title matches Core/Engine binary/script extender frameworks."""
    return _normalize_core_title(title) in _EXACT_ENGINE_TITLES


class TierClassifier:
    """
    Classifies mods into tiers (engine, utility, standard) using multi-factor
    scoring and overrides.
    """

    def __init__(self, db: Any = None) -> None:
        self.db = db

    def is_notes_matching_optional(self, notes: str | None) -> bool:
        """Check if notes indicate an optional / recommended dependency."""
        return is_notes_matching_optional(notes)

    def is_core_engine(self, title: str = "") -> bool:
        """Check if title matches Core/Engine binary/script extender frameworks."""
        return is_core_engine(title)

    def _known_core_mods(self, game_domain: str) -> tuple[set[str], set[str]]:
        """Resolve known loader titles and exact upstream packages for this game."""
        titles = set(_EXACT_ENGINE_TITLES)
        if not game_domain:
            return titles, set()

        references = {
            ProviderModReference(game_domain, source, provider_mod_id)
            for source, provider_mod_id in _CORE_PROVIDER_PACKAGES
        }
        mod_uids: set[str] = set()
        plugin = plugin_registry.find_plugin(game_domain)
        onboarding_rule = plugin.framework_onboarding.rule_id if plugin is not None else None
        for rule in plugin.proxy_overrides if plugin is not None else ():
            name = _normalize_core_title(rule.name)
            # Some proxy rules are for standalone mods such as graphics injectors.
            if rule.id != onboarding_rule and not (
                name in _EXACT_ENGINE_TITLES or name.endswith(" script extender")
            ):
                continue
            if name:
                titles.add(name)
            try:
                reference = ProviderIdentityService.reference_from_url(game_domain, rule.url)
            except ValueError:
                logger.warning("Invalid provider URL for loader %s in %s", rule.id, game_domain)
                continue
            if reference is None:
                continue
            if reference.source == ModSourceType.THUNDERSTORE:
                titles.add(_normalize_core_title(reference.provider_mod_id.split("/", 1)[1]))
            references.add(reference)

        if self.db:
            for reference in references:
                identity = self.db.identities.get_by_provider(reference)
                if identity is not None:
                    mod_uids.add(identity.mod_uid)

        return titles, mod_uids

    def calculate_framework_score(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        category_name: str = "",
        in_degree: int = 0,
        out_degree: int = 0,
        framework_overrides: Mapping[str, Any] | None = None,
    ) -> float:
        """
        Calculate a multi-factor score for framework/core mod classification:
        - Engine/Script extender keywords (+60.0)
        - General framework/utility keywords (+25.0)
        - Category keywords (+15.0)
        - In-degree centrality (weighted by framework context)
        - Out-degree penalty
        """
        from dunamodmanager.core.parser import get_game_domain

        game_domain = get_game_domain(game_name)
        overrides = (
            framework_overrides
            if framework_overrides is not None
            else (self.db.get_framework_overrides(game_domain) if self.db else {})
        )
        if str(mod_uid) in overrides:
            return 1000.0 if overrides[str(mod_uid)] else -1000.0

        score = 0.0
        title_lower = title.lower()
        has_extender = self.is_core_engine(title)
        has_general_kw = bool(_FRAMEWORK_TITLE_PATTERN.search(title_lower))

        if has_extender:
            score += 60.0

        if has_general_kw:
            score += 25.0

        # Category keyword heuristics
        cat_lower = category_name.lower()
        if any(w in cat_lower for w in _FRAMEWORK_CATEGORY_WORDS):
            score += 15.0
            has_general_kw = True

        # In-degree weight: +10 for engine/general frameworks, +4 for plain mods
        in_weight = 10.0 if (has_extender or has_general_kw) else 4.0
        score += in_degree * in_weight

        # Out-degree penalty: -6 per own requirement
        score -= out_degree * 6.0

        return score

    def classify_mod_tier(
        self,
        game_name: str,
        mod_uid: str,
        title: str = "",
        category_name: str = "",
        in_degree: int = 0,
        out_degree: int = 0,
        score: float | None = None,
        framework_overrides: Mapping[str, Any] | None = None,
        *,
        known_core_mods: tuple[set[str], set[str]] | None = None,
    ) -> str:
        """
        Classify mod into one of 3 tiers:
        - 'engine': Native binary / script extenders (CET, RED4ext, SKSE, UE4SS, etc.)
        - 'utility': Shared helper libraries, UI frameworks, high-in-degree shared utilities
        - 'standard': Regular standalone mods
        """
        from dunamodmanager.core.parser import get_game_domain

        game_domain = get_game_domain(game_name)

        # Respect explicit framework overrides first
        if framework_overrides is None:
            framework_overrides = self.db.get_framework_overrides(game_domain) if self.db else {}

        if framework_overrides and str(mod_uid) in framework_overrides:
            override_val = framework_overrides[str(mod_uid)]
            if override_val in (0, "0", ModTier.STANDARD, "regular", False) or not override_val:
                return ModTier.STANDARD
            if override_val in (2, "2", ModTier.ENGINE, "core"):
                return ModTier.ENGINE
            return ModTier.UTILITY

        core_titles, core_uids = (
            known_core_mods if known_core_mods is not None else self._known_core_mods(game_domain)
        )
        if str(mod_uid) in core_uids or _normalize_core_title(title) in core_titles:
            return ModTier.ENGINE

        if in_degree == 0:
            return ModTier.STANDARD

        category = category_name.strip().casefold()
        if (
            category in _LIBRARY_CATEGORIES
            or (category == "modders resources" and in_degree >= 2)
            or _normalize_core_title(title) in _SETTINGS_FRAMEWORK_TITLES
        ):
            return ModTier.UTILITY

        has_framework_hint = _FRAMEWORK_TITLE_PATTERN.search(title.casefold()) or any(
            word in category for word in _FRAMEWORK_CATEGORY_WORDS
        )
        if not has_framework_hint:
            return ModTier.STANDARD

        calc_score = (
            score
            if score is not None
            else self.calculate_framework_score(
                game_domain,
                mod_uid,
                title=title,
                category_name=category_name,
                in_degree=in_degree,
                out_degree=out_degree,
                framework_overrides=framework_overrides,
            )
        )

        if (
            calc_score >= 18.0
            or in_degree >= 2
            or any(w in category for w in ("utility", "utilities", "core"))
        ):
            return ModTier.UTILITY
        return ModTier.STANDARD

    def classify_mod_tiers(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> dict[str, str]:
        """
        Classify all local mods for a game into their respective tiers:
        - 'engine': Core / binary engine & script extenders
        - 'utility': Shared helper libraries and high-dependent utilities
        - 'standard': Regular standalone mods
        Returns a dict mapping mod_uid -> tier.
        """
        from dunamodmanager.core.parser import get_game_domain

        game_domain = get_game_domain(game_name)
        if local_mods is None:
            local_mods = self.db.get_installed_mod_summaries(game_domain) if self.db else []

        local_ids: set[str] = set()
        local_map: dict[str, dict[str, Any]] = {}

        if isinstance(local_mods, (set, frozenset)):
            local_ids = {str(x) for x in local_mods if x is not None}
        elif local_mods:
            for m in local_mods:
                if isinstance(m, dict):
                    mid = m.get("mod_uid")
                    if mid is not None:
                        mid_str = str(mid)
                        local_ids.add(mid_str)
                        local_map[mid_str] = m
                elif hasattr(m, "mod_uid"):
                    mid_str = str(getattr(m, "mod_uid", ""))
                    if mid_str:
                        local_ids.add(mid_str)
                        local_map[mid_str] = {
                            "mod_uid": mid_str,
                            "title": getattr(m, "title", ""),
                            "category_name": getattr(m, "categories", ""),
                        }
                else:
                    local_ids.add(str(m))

        # If local_map is missing titles for any IDs, backfill from DB summaries
        missing_titles = {
            mid for mid in local_ids if mid not in local_map or not local_map[mid].get("title")
        }
        if missing_titles and self.db:
            db_summaries = self.db.get_installed_mod_summaries(game_domain)
            for m in db_summaries:
                mid_str = str(m.get("mod_uid", ""))
                if mid_str in missing_titles:
                    if mid_str not in local_map:
                        local_map[mid_str] = dict(m)
                    else:
                        local_map[mid_str]["title"] = m.get("title", "")
                        if not local_map[mid_str].get("category_name"):
                            local_map[mid_str]["category_name"] = m.get("category_name", "")

        framework_overrides = self.db.get_framework_overrides(game_domain) if self.db else {}
        all_reqs = self.db.get_all_requirements_for_game(game_domain) if self.db else []
        aliases = self.db.get_dependency_aliases(game_domain) if self.db else []

        # Build alias maps (global and scoped)
        global_alias_map: dict[str, str] = {
            str(a["source_mod_uid"]): str(a["target_mod_uid"])
            for a in aliases
            if a.get("is_global")
        }
        scoped_alias_map: dict[tuple[str, str], str] = {
            (str(a.get("scoped_mod_uid", "")), str(a["source_mod_uid"])): str(a["target_mod_uid"])
            for a in aliases
            if not a.get("is_global") and a.get("scoped_mod_uid")
        }

        in_degrees: dict[str, int] = {}
        out_degrees: dict[str, int] = {}
        counted: set[tuple[str, str]] = set()

        for r in all_reqs:
            optional = r.get("is_optional_override")
            if optional is None:
                optional = r.get("is_optional") or self.is_notes_matching_optional(r.get("notes"))
            if r.get("is_ignored") or r.get("is_external") or optional:
                continue

            parent_id = str(r.get("mod_uid", ""))
            raw_tgt = str(r.get("req_mod_uid", ""))
            replacement_id = r.get("replacement_mod_uid")
            if replacement_id:
                effective_target = str(replacement_id)
            elif (parent_id, raw_tgt) in scoped_alias_map:
                effective_target = scoped_alias_map[(parent_id, raw_tgt)]
            elif raw_tgt in global_alias_map:
                effective_target = global_alias_map[raw_tgt]
            else:
                effective_target = raw_tgt

            edge = (parent_id, effective_target)
            if (
                not parent_id
                or not effective_target
                or parent_id == effective_target
                or edge in counted
            ):
                continue

            counted.add(edge)
            out_degrees[parent_id] = out_degrees.get(parent_id, 0) + 1
            in_degrees[effective_target] = in_degrees.get(effective_target, 0) + 1

        tiers: dict[str, str] = {}
        known_core_mods = self._known_core_mods(game_domain) if local_ids else None
        for mid in local_ids:
            m_data = local_map.get(mid, {})
            title = str(m_data.get("title") or "")
            cat = str(m_data.get("category_name", "") or m_data.get("categories", ""))
            tier = self.classify_mod_tier(
                game_name=game_domain,
                mod_uid=mid,
                title=title,
                category_name=cat,
                in_degree=in_degrees.get(mid, 0),
                out_degree=out_degrees.get(mid, 0),
                framework_overrides=framework_overrides,
                known_core_mods=known_core_mods,
            )
            tiers[mid] = tier

        return tiers

    def get_core_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Core / Engine mods."""
        tiers = self.classify_mod_tiers(game_name, local_mods=local_mods)
        return {mid for mid, tier in tiers.items() if tier == ModTier.ENGINE}

    def get_utility_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Shared Utility mods."""
        tiers = self.classify_mod_tiers(game_name, local_mods=local_mods)
        return {mid for mid, tier in tiers.items() if tier == ModTier.UTILITY}

    def get_framework_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """
        Identify local mods classified as frameworks/core dependencies
        (Core / Engine or Shared Utility).
        """
        tiers = self.classify_mod_tiers(game_name, local_mods=local_mods)
        return {mid for mid, tier in tiers.items() if tier in (ModTier.ENGINE, ModTier.UTILITY)}
