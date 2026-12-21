"""Composite facade for dependency resolution, tier classification, and graph services."""

import logging
import threading
from collections.abc import Mapping
from typing import Any

from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.dependency.graph_builder import GraphBuilder
from dunamodmanager.core.services.dependency.requirement_checker import (
    RequirementChecker,
    _extract_local_mod_status,
    _is_mod_installed_and_enabled,
)
from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
from dunamodmanager.core.services.dependency.tier_classifier import (
    TierClassifier,
)

logger = logging.getLogger(__name__)


class DependencyService:
    """Handles dependency resolution, score-based framework classification, and graph models."""

    _extract_local_mod_status = staticmethod(_extract_local_mod_status)
    _is_mod_installed_and_enabled = staticmethod(_is_mod_installed_and_enabled)

    def __init__(
        self,
        db: DatabaseManager,
        api: NexusAPIClient | None = None,
        manager: Any = None,
        get_local_mods_fn: Any = None,
    ) -> None:
        self._db = db
        self._api = api
        self._manager = manager
        self.__get_local_mods_fn = get_local_mods_fn

        self.tier_classifier = TierClassifier(db=db)
        self.requirement_checker = RequirementChecker(
            db=db, get_local_mods_fn=self._get_local_mods, manager=manager
        )
        self.graph_builder = GraphBuilder(
            db=db,
            get_local_mods_fn=self._get_local_mods,
            manager=manager,
            tier_classifier=self.tier_classifier,
        )
        self.sync_service = RequirementsSyncService(
            db=db,
            api=api,
            manager=manager,
            get_local_mods_fn=self._get_local_mods,
        )

    # -------------------------------------------------------------------------
    # Synchronized Property Accessors
    # -------------------------------------------------------------------------
    @property
    def db(self) -> Any:
        return self._db

    @db.setter
    def db(self, val: Any) -> None:
        self._db = val
        if hasattr(self, "tier_classifier") and self.tier_classifier:
            self.tier_classifier.db = val
        if hasattr(self, "requirement_checker") and self.requirement_checker:
            self.requirement_checker.db = val
        if hasattr(self, "graph_builder") and self.graph_builder:
            self.graph_builder.db = val
        if hasattr(self, "sync_service") and self.sync_service:
            self.sync_service.db = val

    @property
    def api(self) -> Any:
        return self._api

    @api.setter
    def api(self, val: Any) -> None:
        self._api = val
        if hasattr(self, "sync_service") and self.sync_service:
            self.sync_service.api = val

    @property
    def manager(self) -> Any:
        return self._manager

    @manager.setter
    def manager(self, val: Any) -> None:
        self._manager = val
        if hasattr(self, "requirement_checker") and self.requirement_checker:
            self.requirement_checker.manager = val
        if hasattr(self, "graph_builder") and self.graph_builder:
            self.graph_builder.manager = val
        if hasattr(self, "sync_service") and self.sync_service:
            self.sync_service.manager = val

    @property
    def _get_local_mods_fn(self) -> Any:
        return self.__get_local_mods_fn

    @_get_local_mods_fn.setter
    def _get_local_mods_fn(self, val: Any) -> None:
        self.__get_local_mods_fn = val

    def _get_local_mods(self, game_name: str) -> list[dict[str, Any]]:
        from dunamodmanager.core.services.local_mods_resolver import resolve_local_mods

        return resolve_local_mods(
            self._manager,
            self.__get_local_mods_fn,
            game_name,
            prefer_provider=False,
        )

    # -------------------------------------------------------------------------
    # TierClassifier Delegations
    # -------------------------------------------------------------------------
    def is_notes_matching_optional(self, notes: str | None) -> bool:
        """Check if notes indicate an optional / recommended dependency."""
        return self.tier_classifier.is_notes_matching_optional(notes)

    def is_core_engine(self, title: str = "") -> bool:
        """Check if title matches Core/Engine binary/script extender frameworks."""
        return self.tier_classifier.is_core_engine(title)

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
        """Calculate a multi-factor score for framework/core mod classification."""
        return self.tier_classifier.calculate_framework_score(
            game_name=game_name,
            mod_uid=mod_uid,
            title=title,
            category_name=category_name,
            in_degree=in_degree,
            out_degree=out_degree,
            framework_overrides=framework_overrides,
        )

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
    ) -> str:
        """Classify mod into one of 3 tiers."""
        return self.tier_classifier.classify_mod_tier(
            game_name=game_name,
            mod_uid=mod_uid,
            title=title,
            category_name=category_name,
            in_degree=in_degree,
            out_degree=out_degree,
            score=score,
            framework_overrides=framework_overrides,
        )

    def classify_mod_tiers(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> dict[str, str]:
        """Classify all local mods for a game into their respective tiers."""
        return self.tier_classifier.classify_mod_tiers(game_name, local_mods=local_mods)

    def get_core_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Core / Engine mods."""
        return self.tier_classifier.get_core_mod_uids(game_name, local_mods=local_mods)

    def get_utility_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as Shared Utility mods."""
        return self.tier_classifier.get_utility_mod_uids(game_name, local_mods=local_mods)

    def get_framework_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods classified as frameworks/core dependencies."""
        return self.tier_classifier.get_framework_mod_uids(game_name, local_mods=local_mods)

    # -------------------------------------------------------------------------
    # RequirementChecker Delegations
    # -------------------------------------------------------------------------
    def get_dependency_status(
        self,
        game_name: str,
        mod_uid: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Evaluate detailed dependency statuses for a mod against local library state."""
        return self.requirement_checker.get_dependency_status(
            game_name, mod_uid, local_mods=local_mods
        )

    def get_dependency_statuses_batch(
        self,
        game_name: str,
        mod_uids: list[str] | set[str],
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch evaluate dependency statuses for multiple mods against local library state."""
        return self.requirement_checker.get_dependency_statuses_batch(
            game_name, mod_uids, local_mods=local_mods
        )

    def get_unsatisfied_mod_uids(
        self,
        game_name: str,
        local_mods: Any = None,
    ) -> set[str]:
        """Identify local mods with unsatisfied hard requirements."""
        return self.requirement_checker.get_unsatisfied_mod_uids(game_name, local_mods=local_mods)

    def find_missing_dependencies(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Analyze all requirements across installed mods and return detailed missing
        dependency groups.
        """
        return self.requirement_checker.find_missing_dependencies(game_name, local_mods=local_mods)

    def find_dependency_cycles(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Detect circular dependency loops among installed/enabled mods."""
        return self.requirement_checker.find_dependency_cycles(game_name, local_mods=local_mods)

    def find_dependency_conflicts(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Identify dependency conflicts including circular dependency chains."""
        return self.requirement_checker.find_dependency_conflicts(game_name, local_mods=local_mods)

    def find_dependencies_overview(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        Comprehensive dependency inspection combining missing dependencies,
        dependency conflicts/cycles, active aliases, and active ignored overrides.
        """
        game_domain = get_game_domain(game_name)
        missing_data = self.find_missing_dependencies(game_name, local_mods=local_mods)
        conflicts = self.find_dependency_conflicts(game_name, local_mods=local_mods)
        aliases = self.get_dependency_aliases(game_name)

        if self._db and aliases:
            all_reqs = self._db.get_all_requirements_for_game(game_domain)
            req_names = {
                str(r.get("req_mod_uid")): str(r.get("req_mod_name"))
                for r in all_reqs
                if r.get("req_mod_uid") and r.get("req_mod_name")
            }
            local_names = {
                str(m.get("mod_uid")): str(m.get("title") or m.get("name") or "")
                for m in (local_mods or [])
                if m.get("mod_uid")
            }
            enriched = []
            for al in aliases:
                src_id = str(al.get("source_mod_uid", ""))
                src_name = (
                    req_names.get(src_id)
                    or local_names.get(src_id)
                    or str(al.get("source_mod_name") or "")
                )
                if not src_name and hasattr(self._db, "get_mod_metadata"):
                    meta = self._db.get_mod_metadata(game_domain, src_id)
                    if meta:
                        try:
                            src_name = str(meta["name"] or "")
                        except (KeyError, IndexError) as e:
                            logger.debug(
                                "Failed reading name from mod metadata for %s: %s", src_id, e
                            )
                            src_name = ""
                enriched.append({**al, "source_mod_name": src_name})
            aliases = enriched

        ignored = self.get_ignored_dependencies_summary(game_name)

        return {
            **missing_data,
            "conflicts": conflicts,
            "conflicts_count": len(conflicts),
            "aliases": aliases,
            "aliases_count": len(aliases),
            "ignored_rules": ignored,
            "ignored_rules_count": len(ignored),
        }

    def validate_deployment_dependencies(
        self, game_name: str, staged_only: bool = True
    ) -> list[dict[str, Any]]:
        """Validate dependencies for deployment."""
        return self.requirement_checker.validate_deployment_dependencies(
            game_name, staged_only=staged_only
        )

    # -------------------------------------------------------------------------
    # GraphBuilder Delegations
    # -------------------------------------------------------------------------
    def get_dependents_for_mod(self, game_name: str, req_mod_uid: str) -> list[dict[str, Any]]:
        """Get all mods in the active game that require req_mod_uid."""
        return self.graph_builder.get_dependents_for_mod(game_name, req_mod_uid)

    def get_dependents_for_mods_batch(
        self, game_name: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Group dependents by effective requirement target, including aliases."""
        return self.graph_builder.get_dependents_for_mods_batch(game_name, req_mod_uids)

    def get_active_dependents_for_mods(
        self, game_name: str, mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Check if any currently enabled/staged mods depend on the given mod_uids."""
        return self.graph_builder.get_active_dependents_for_mods(game_name, mod_uids)

    def get_deactivation_impact(
        self,
        game_name: str,
        target_file_names: set[str] | list[str],
        target_mod_uids: set[str] | list[str],
    ) -> dict[str, list[dict[str, Any]]]:
        """Check if active dependents lose satisfaction if target files are deactivated."""
        return self.graph_builder.get_deactivation_impact(
            game_name, set(target_file_names), set(target_mod_uids)
        )

    def get_library_dependency_graph(
        self, game_name: str, focus_mod_uid: str | None = None
    ) -> dict[str, Any]:
        """Builds a directed dependency graph for the local library."""
        return self.graph_builder.get_library_dependency_graph(
            game_name, focus_mod_uid=focus_mod_uid
        )

    # -------------------------------------------------------------------------
    # RequirementsSyncService Delegations
    # -------------------------------------------------------------------------
    def _fetch_single_mod_requirements(self, game_name: str, mod_uid: str) -> dict[str, Any]:
        return self.sync_service._fetch_single_mod_requirements(game_name, mod_uid)

    def fetch_and_store_mod_requirements(
        self,
        game_name: str,
        mod_uid: str,
        overwrite_overrides: bool = False,
        bypass_cooldown: bool = False,
        allow_v3_fallback: bool = True,
        requirements_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch requirements from upstream providers and cache them in DB with throttling."""
        return self.sync_service.fetch_and_store_mod_requirements(
            game_name=game_name,
            mod_uid=mod_uid,
            overwrite_overrides=overwrite_overrides,
            bypass_cooldown=bypass_cooldown,
            allow_v3_fallback=allow_v3_fallback,
            requirements_data=requirements_data,
        )

    def fetch_missing_requirements(
        self,
        game_name: str,
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        """Fetch requirements only for local mods that have not yet been synced."""
        return self.sync_service.fetch_missing_requirements(
            game_name=game_name,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
        )

    def fetch_all_requirements(
        self,
        game_name: str,
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        """Fetch / refresh requirements for all local mods concurrently."""
        return self.sync_service.fetch_all_requirements(
            game_name=game_name,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
        )

    def _run_parallel_requirements_sync(
        self,
        game_name: str,
        mods_to_sync: list[dict[str, Any]],
        progress_cb: Any = None,
        max_workers: int = 4,
        cancel_token: threading.Event | None = None,
    ) -> tuple[int, int, list[str]]:
        return self.sync_service._run_parallel_requirements_sync(
            game_name=game_name,
            mods_to_sync=mods_to_sync,
            progress_cb=progress_cb,
            max_workers=max_workers,
            cancel_token=cancel_token,
        )

    # -------------------------------------------------------------------------
    # Database Requirement CRUD & Override Management
    # -------------------------------------------------------------------------
    def clear_mod_requirement_overrides(self, game_name: str, mod_uid: str) -> None:
        """Clear all requirement overrides and custom requirements for a specific mod."""
        game_domain = get_game_domain(game_name)
        if self._db:
            self._db.clear_mod_requirement_overrides(game_domain, str(mod_uid))

    def has_mod_requirements_synced(self, game_name: str, mod_uid: str) -> bool:
        """Check if requirements for a mod have been synced/recorded in the DB."""
        game_domain = get_game_domain(game_name)
        return (
            self._db.has_mod_requirements_synced(game_domain, str(mod_uid)) if self._db else False
        )

    def get_synced_mod_uids(self, game_name: str, mod_uids: list[str] | None = None) -> set[str]:
        """Get set of mod IDs whose requirements have been synced from Nexus."""
        if not self._db:
            return set()
        game_domain = get_game_domain(game_name)
        str_ids = [str(mid) for mid in mod_uids] if mod_uids is not None else None
        return self._db.get_synced_mod_uids(game_domain, str_ids)

    def delete_mod_requirements(self, game_name: str, mod_uid: str) -> None:
        """Permanently delete all requirement records and sync markers for a mod."""
        game_domain = get_game_domain(game_name)
        if self._db:
            self._db.delete_mod_requirements(game_domain, str(mod_uid))

    def delete_mod_requirements_batch(self, game_name: str, mod_uids: list[str]) -> None:
        """Permanently delete all requirement records for multiple mods."""
        game_domain = get_game_domain(game_name)
        if self._db:
            self._db.delete_mod_requirements_batch(game_domain, [str(m) for m in mod_uids])

    def revert_to_default_requirements(self, game_name: str, mod_uid: str) -> dict[str, Any]:
        """Revert requirements for a mod back to upstream defaults and clear overrides."""
        m_id_str = str(mod_uid)
        if self._manager and hasattr(self._manager, "fetch_and_store_mod_requirements"):
            return self._manager.fetch_and_store_mod_requirements(
                game_name, m_id_str, overwrite_overrides=True, bypass_cooldown=True
            )
        return self.fetch_and_store_mod_requirements(
            game_name, m_id_str, overwrite_overrides=True, bypass_cooldown=True
        )

    def get_mod_requirements(self, game_name: str, mod_uid: str) -> list[dict[str, Any]]:
        """Get requirements (Nexus + Custom) for a mod from DB."""
        if not self._db:
            return []
        game_domain = get_game_domain(game_name)
        m_id = str(mod_uid)
        nexus_reqs = self._db.get_mod_requirements(game_domain, m_id)
        custom_reqs = self._db.get_custom_mod_requirements(game_domain, m_id)
        return nexus_reqs + custom_reqs

    def get_mod_dlc_requirements(self, game_name: str, mod_uid: str) -> list[dict[str, Any]]:
        """Get DLC requirements for a mod from DB."""
        game_domain = get_game_domain(game_name)
        return self._db.get_mod_dlc_requirements(game_domain, str(mod_uid)) if self._db else []

    def set_requirement_override(
        self,
        game_name: str,
        mod_uid: str,
        req_mod_uid: str,
        is_ignored: bool = False,
        is_optional: bool | None = None,
        replacement_mod_uid: str | None = None,
        replacement_mod_name: str | None = None,
    ) -> None:
        """Set user override flags (ignored/optional/replacement)."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Setting requirement override for Mod #%s -> Req #%s in '%s' "
            "(ignored=%s, optional=%s, replacement=%s)",
            mod_uid,
            req_mod_uid,
            game_name,
            is_ignored,
            is_optional,
            replacement_mod_uid,
        )
        if self._db:
            self._db.set_requirement_override(
                game_domain,
                str(mod_uid),
                str(req_mod_uid),
                is_ignored,
                is_optional,
                replacement_mod_uid,
                replacement_mod_name,
            )

    def set_dependency_alias(
        self,
        game_name: str,
        source_mod_uid: str,
        target_mod_uid: str,
        target_mod_name: str = "",
        is_global: bool = True,
        scoped_mod_uid: str = "",
        notes: str = "",
    ) -> None:
        """Set a dependency alias (source satisfied by replacement)."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Setting dependency alias in '%s': Source #%s -> Target #%s ('%s', global=%s)",
            game_name,
            source_mod_uid,
            target_mod_uid,
            target_mod_name,
            is_global,
        )
        if self._db:
            self._db.set_dependency_alias(
                game_domain,
                str(source_mod_uid),
                str(target_mod_uid),
                target_mod_name,
                is_global,
                scoped_mod_uid,
                notes,
            )

    def get_dependency_aliases(
        self, game_name: str, scoped_mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve global and/or mod-scoped dependency aliases."""
        game_domain = get_game_domain(game_name)
        return self._db.get_dependency_aliases(game_domain, scoped_mod_uid) if self._db else []

    def remove_dependency_alias(
        self,
        game_name: str,
        source_mod_uid: str,
        is_global: bool = True,
        scoped_mod_uid: str = "",
        target_mod_uid: str | None = None,
    ) -> None:
        """Remove a dependency alias."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Removing dependency alias for Source #%s (target=%s) in '%s' (global=%s)",
            source_mod_uid,
            target_mod_uid,
            game_name,
            is_global,
        )
        if self._db:
            self._db.remove_dependency_alias(
                game_domain,
                str(source_mod_uid),
                is_global,
                scoped_mod_uid,
                str(target_mod_uid) if target_mod_uid else None,
            )

    def get_aliases_for_target(self, game_name: str, target_mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all alias records where target_mod_uid acts as replacement."""
        game_domain = get_game_domain(game_name)
        return self._db.get_aliases_for_target(game_domain, str(target_mod_uid)) if self._db else []

    def add_custom_mod_requirement(
        self,
        game_name: str,
        mod_uid: str,
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
        **kwargs: Any,
    ) -> None:
        """Add a custom user-defined requirement link."""
        if not req_mod_name and "req_name" in kwargs:
            req_mod_name = str(kwargs["req_name"] or "")
        game_domain = get_game_domain(game_name)
        logger.info(
            "Adding custom requirement in '%s': Mod #%s -> Req #%s ('%s', optional=%s)",
            game_name,
            mod_uid,
            req_mod_uid,
            req_mod_name,
            is_optional,
        )
        if self._db:
            self._db.add_custom_mod_requirement(
                game_domain,
                str(mod_uid),
                str(req_mod_uid),
                req_mod_name,
                notes,
                url,
                is_optional,
            )

    def add_custom_requirements_batch(
        self,
        game_name: str,
        target_mod_uids: list[str],
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        """Atomically assign a custom requirement to multiple mods simultaneously."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Batch adding custom requirement in '%s': %d mod(s) -> Req #%s ('%s')",
            game_name,
            len(target_mod_uids),
            req_mod_uid,
            req_mod_name,
        )
        if self._db:
            self._db.add_custom_mod_requirements_batch(
                game_domain,
                target_mod_uids,
                str(req_mod_uid),
                req_mod_name,
                notes,
                url,
                is_optional,
            )

    def get_unresolved_external_requirements(self, game_name: str) -> list[dict[str, Any]]:
        """Retrieve unresolved external requirement candidates across the library."""
        game_domain = get_game_domain(game_name)
        return self._db.get_all_unresolved_external_requirements(game_domain) if self._db else []

    def remove_custom_mod_requirement(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Remove a custom user-defined requirement link."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Removing custom requirement in '%s': Mod #%s -> Req #%s",
            game_name,
            mod_uid,
            req_mod_uid,
        )
        if self._db:
            self._db.remove_custom_mod_requirement(game_domain, str(mod_uid), str(req_mod_uid))

    def get_custom_mod_requirements(
        self, game_name: str, mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve custom mod requirements."""
        game_domain = get_game_domain(game_name)
        return self._db.get_custom_mod_requirements(game_domain, mod_uid) if self._db else []

    def set_framework_override(self, game_name: str, mod_uid: str, tier: bool | int | str) -> None:
        """
        Explicitly override a mod's Core / Utility tier status (2=Core, 1=Utility, 0=Standard).
        """
        game_domain = get_game_domain(game_name)
        logger.info(
            "Setting mod tier override in '%s': Mod #%s -> %s",
            game_name,
            mod_uid,
            tier,
        )
        if self._db:
            self._db.set_framework_override(game_domain, str(mod_uid), tier)

    def get_framework_overrides(self, game_name: str) -> dict[str, int]:
        """Retrieve explicit tier overrides for a game (mod_uid -> int)."""
        game_domain = get_game_domain(game_name)
        return self._db.get_framework_overrides(game_domain) if self._db else {}

    def remove_framework_override(self, game_name: str, mod_uid: str) -> None:
        """Remove a manual tier override."""
        game_domain = get_game_domain(game_name)
        logger.info(
            "Removing mod tier override in '%s': Mod #%s",
            game_name,
            mod_uid,
        )
        if self._db:
            self._db.remove_framework_override(game_domain, str(mod_uid))

    def delete_mod_requirement(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Permanently delete/suppress a requirement link for a mod."""
        game_domain = get_game_domain(game_name)
        if self._db:
            self._db.delete_requirement(game_domain, mod_uid, req_mod_uid)
        logger.info(
            "Deleted requirement #%s for Mod #%s in '%s'",
            req_mod_uid,
            mod_uid,
            game_name,
        )

    def get_ignored_dependencies(self, game_name: str) -> list[dict[str, Any]]:
        """Return all requirement links currently marked as ignored."""
        game_domain = get_game_domain(game_name)
        all_reqs = self._db.get_all_requirements_for_game(game_domain) if self._db else []
        local_mods = self._db.get_installed_mod_summaries(game_domain) if self._db else []
        local_title_map = {
            str(m.get("mod_uid")): str(m.get("title") or "") for m in local_mods if m.get("mod_uid")
        }

        results: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for r in all_reqs:
            if r.get("is_ignored"):
                parent_id = str(r.get("mod_uid", ""))
                req_id = str(r.get("req_mod_uid", ""))
                key = (parent_id, req_id)
                if key not in seen and parent_id and req_id:
                    seen.add(key)
                    results.append(
                        {
                            "mod_uid": parent_id,
                            "req_mod_uid": req_id,
                            "req_mod_name": (r.get("req_mod_name") or f"Mod #{req_id}"),
                            "parent_mod_title": local_title_map.get(parent_id, f"Mod #{parent_id}"),
                        }
                    )
        return results

    def get_ignored_dependencies_summary(self, game_name: str) -> list[dict[str, Any]]:
        """Return a consolidated summary of ignored dependencies."""
        game_domain = get_game_domain(game_name)
        all_reqs = self._db.get_all_requirements_for_game(game_domain) if self._db else []
        local_mods = self._db.get_installed_mod_summaries(game_domain) if self._db else []
        local_title_map = {
            str(m.get("mod_uid")): str(m.get("title") or "") for m in local_mods if m.get("mod_uid")
        }

        parents_by_target: dict[str, list[str]] = {}
        ignored_parents_by_target: dict[str, list[str]] = {}
        name_by_target: dict[str, str] = {}

        for r in all_reqs:
            parent_id = str(r.get("mod_uid", ""))
            req_id = str(r.get("req_mod_uid", ""))
            if not req_id or not parent_id:
                continue
            if req_id not in parents_by_target:
                parents_by_target[req_id] = []
            if parent_id not in parents_by_target[req_id]:
                parents_by_target[req_id].append(parent_id)
            if req_id not in name_by_target:
                name_by_target[req_id] = (
                    r.get("req_mod_name") or local_title_map.get(req_id) or f"Mod #{req_id}"
                )
            if req_id not in ignored_parents_by_target:
                ignored_parents_by_target[req_id] = []
            if r.get("is_ignored") and parent_id not in ignored_parents_by_target[req_id]:
                ignored_parents_by_target[req_id].append(parent_id)

        summary: list[dict[str, Any]] = []
        for req_id, ignored_pids in ignored_parents_by_target.items():
            if not ignored_pids:
                continue
            all_pids = parents_by_target.get(req_id, [])
            is_altogether = len(all_pids) > 0 and len(ignored_pids) >= len(all_pids)

            identity = self._db.identities.get(req_id) if self._db else None
            req_provider_id = identity.provider_mod_id if identity else None

            all_parents_meta = [
                {
                    "id": pid,
                    "title": local_title_map.get(pid, f"Mod #{pid}"),
                    "is_ignored": pid in ignored_pids,
                }
                for pid in all_pids
            ]

            ignored_parents_meta = [
                {
                    "id": pid,
                    "title": local_title_map.get(pid, f"Mod #{pid}"),
                }
                for pid in ignored_pids
            ]

            summary.append(
                {
                    "req_mod_uid": req_id,
                    "provider_mod_id": req_provider_id,
                    "req_mod_name": name_by_target.get(req_id, f"Mod #{req_provider_id or req_id}"),
                    "is_altogether": is_altogether,
                    "total_dependents": len(all_pids),
                    "ignored_parents": ignored_parents_meta,
                    "all_parents": all_parents_meta,
                }
            )

        summary.sort(key=lambda x: str(x["req_mod_name"]).lower())
        return summary

    def set_ignored_dependency_for_all(
        self, game_name: str, req_mod_uid: str, is_ignored: bool
    ) -> None:
        """Ignore or un-ignore a target mod across all parent mods."""
        game_domain = get_game_domain(game_name)
        all_reqs = self._db.get_all_requirements_for_game(game_domain) if self._db else []
        matched_parents: set[str] = {
            str(r.get("mod_uid", ""))
            for r in all_reqs
            if str(r.get("req_mod_uid", "")) == str(req_mod_uid) and r.get("mod_uid")
        }
        if matched_parents:
            for pid in matched_parents:
                self.set_requirement_override(game_name, pid, req_mod_uid, is_ignored=is_ignored)
        else:
            self.set_requirement_override(
                game_name, req_mod_uid, req_mod_uid, is_ignored=is_ignored
            )

    def set_ignored_dependency_selective(
        self,
        game_name: str,
        req_mod_uid: str,
        ignored_parent_ids: list[str],
        all_parent_ids: list[str],
    ) -> None:
        """Set requirement is_ignored selectively for specific parent mods."""
        ign_set = set(str(p) for p in ignored_parent_ids)
        for pid in all_parent_ids:
            pid_str = str(pid)
            self.set_requirement_override(
                game_name,
                pid_str,
                str(req_mod_uid),
                is_ignored=(pid_str in ign_set),
            )

    def set_optional_dependency_for_all(
        self, game_name: str, req_mod_uid: str, is_optional: bool = True
    ) -> None:
        """Mark or unmark a target mod as optional across all parent mods."""
        game_domain = get_game_domain(game_name)
        all_reqs = self._db.get_all_requirements_for_game(game_domain) if self._db else []
        matched_links: list[tuple[str, str]] = [
            (str(r.get("mod_uid", "")), str(r.get("req_mod_uid", "")))
            for r in all_reqs
            if (
                str(r.get("req_mod_uid", "")) == str(req_mod_uid)
                or str(r.get("mod_uid", "")) == str(req_mod_uid)
            )
            and r.get("mod_uid")
            and r.get("req_mod_uid")
        ]
        if matched_links:
            for pid, rid in matched_links:
                self.set_requirement_override(game_name, pid, rid, is_optional=is_optional)
        else:
            self.set_requirement_override(
                game_name,
                str(req_mod_uid),
                str(req_mod_uid),
                is_optional=is_optional,
            )

    def remove_ignored_dependency(self, game_name: str, mod_uid: str, req_mod_uid: str) -> None:
        """Un-ignore a requirement override."""
        self.set_requirement_override(game_name, mod_uid, req_mod_uid, is_ignored=False)

    def cleanup_zombie_records(self, game_name: str) -> dict[str, int]:
        """Clean up orphaned dependency and override records for a game."""
        game_domain = get_game_domain(game_name)
        return self._db.cleanup_zombie_records(game_domain) if self._db else {}
