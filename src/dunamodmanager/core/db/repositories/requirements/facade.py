"""Composite facade coordinating requirements submodules."""

from typing import Any

from dunamodmanager.core.db.connection import ConnectionSource
from dunamodmanager.core.db.repositories.requirements.core_repo import CoreRequirementsRepo
from dunamodmanager.core.db.repositories.requirements.custom_repo import CustomRequirementsRepo
from dunamodmanager.core.db.repositories.requirements.overrides_repo import OverridesRepo
from dunamodmanager.core.db.repositories.requirements.queries import (
    RequirementsQueryService,
    invalidate_requirements_cache,
)


class RequirementsRepository:
    """Handles CRUD and cached queries for mod dependencies, aliases, and overrides."""

    def __init__(self, connection_mgr: ConnectionSource) -> None:
        self.conn_mgr = connection_mgr
        self.core = CoreRequirementsRepo(connection_mgr)
        self.overrides = OverridesRepo(connection_mgr)
        self.custom = CustomRequirementsRepo(connection_mgr)
        self.queries = RequirementsQueryService(connection_mgr)

    @classmethod
    def invalidate_cache(
        cls,
        connection_mgr: ConnectionSource,
        game_id: str | None = None,
        mod_uid: str | None = None,
        *,
        publish_event: bool = True,
    ) -> None:
        """Invalidate scoped requirements caches and optionally publish updates after commit."""
        invalidate_requirements_cache(connection_mgr, game_id, mod_uid, publish_event=publish_event)

    def clear_cache(self) -> None:
        """Clear this repository's scoped requirements cache."""
        self.queries.clear_cache()

    # Core Requirements & DLC CRUD
    def save_mod_requirements(
        self,
        game_id: str,
        mod_uid: str,
        requirements: list[dict[str, Any]],
        dlc_reqs: list[dict[str, Any]] | None = None,
        *,
        clear_overrides: bool = False,
    ) -> None:
        """Save requirements for a mod, replacing previous records."""
        self.core.save_mod_requirements(
            game_id, mod_uid, requirements, dlc_reqs, clear_overrides=clear_overrides
        )

    def has_mod_requirements_synced(self, game_id: str, mod_uid: str) -> bool:
        """Check if requirements for a mod have been synced from Nexus."""
        return self.core.has_mod_requirements_synced(game_id, mod_uid)

    def get_synced_mod_uids(self, game_id: str, mod_uids: list[str] | None = None) -> set[str]:
        """Get set of mod IDs whose requirements have been synced from Nexus."""
        return self.core.get_synced_mod_uids(game_id, mod_uids)

    def get_mod_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve requirements for a mod combined with user overrides."""
        return self.core.get_mod_requirements(game_id, mod_uid)

    def get_mod_dlc_requirements(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve DLC requirements for a mod."""
        return self.core.get_mod_dlc_requirements(game_id, mod_uid)

    def delete_mod_requirements(self, game_id: str, mod_uid: str) -> None:
        """Permanently delete all requirement records and overrides for a mod."""
        self.core.delete_mod_requirements(game_id, mod_uid)

    def delete_mod_requirements_batch(self, game_id: str, mod_uids: list[str]) -> None:
        """Permanently delete all requirement records for a batch of mods."""
        self.core.delete_mod_requirements_batch(game_id, mod_uids)

    def reset_dependency_db(self, game_id: str | None = None) -> None:
        """Reset all tables related to dependencies and requirements."""
        self.core.reset_dependency_db(game_id)

    # Overrides, Aliases & Framework Tier
    def set_requirement_override(
        self,
        game_id: str,
        mod_uid: str,
        req_mod_uid: str,
        is_ignored: bool = False,
        is_optional: bool | None = None,
        replacement_mod_uid: str | None = None,
        replacement_mod_name: str | None = None,
    ) -> None:
        """Set user override flags (ignored/optional/replacement)."""
        self.overrides.set_requirement_override(
            game_id,
            mod_uid,
            req_mod_uid,
            is_ignored=is_ignored,
            is_optional=is_optional,
            replacement_mod_uid=replacement_mod_uid,
            replacement_mod_name=replacement_mod_name,
        )

    def delete_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        """Permanently delete a requirement link for a mod."""
        self.overrides.delete_requirement(game_id, mod_uid, req_mod_uid)

    def get_requirement_overrides(self, game_id: str, mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all requirement overrides for a mod."""
        return self.overrides.get_requirement_overrides(game_id, mod_uid)

    def get_all_requirement_overrides_for_game(
        self, game_id: str
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Get all requirement overrides as a map: (mod_uid, req_id) -> data."""
        return self.overrides.get_all_requirement_overrides_for_game(game_id)

    def clear_mod_requirement_overrides(self, game_id: str, mod_uid: str) -> None:
        """Clear all requirement overrides and custom requirements for a specific mod."""
        self.overrides.clear_mod_requirement_overrides(game_id, mod_uid)

    def set_framework_override(self, game_id: str, mod_uid: str, tier: bool | int | str) -> None:
        """Explicitly override a mod's Core / Utility tier status.

        Values: 2=Core, 1=Utility, 0=Standard.
        """
        self.overrides.set_framework_override(game_id, mod_uid, tier)

    def get_framework_overrides(self, game_id: str) -> dict[str, int]:
        """Retrieve explicit tier overrides for a game (mod_uid->int)."""
        return self.overrides.get_framework_overrides(game_id)

    def remove_framework_override(self, game_id: str, mod_uid: str) -> None:
        """Remove a manual framework override."""
        self.overrides.remove_framework_override(game_id, mod_uid)

    def set_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        target_mod_uid: str,
        target_mod_name: str = "",
        is_global: bool = True,
        scoped_mod_uid: str | None = None,
        notes: str = "",
    ) -> None:
        """Set a dependency alias (source mod satisfied by target mod)."""
        self.overrides.set_dependency_alias(
            game_id,
            source_mod_uid,
            target_mod_uid,
            target_mod_name=target_mod_name,
            is_global=is_global,
            scoped_mod_uid=scoped_mod_uid,
            notes=notes,
        )

    def get_dependency_aliases(
        self, game_id: str, scoped_mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve global and/or mod-scoped dependency aliases."""
        return self.overrides.get_dependency_aliases(game_id, scoped_mod_uid)

    def remove_dependency_alias(
        self,
        game_id: str,
        source_mod_uid: str,
        is_global: bool = True,
        scoped_mod_uid: str | None = None,
        target_mod_uid: str | None = None,
    ) -> None:
        """Remove a dependency alias mapping."""
        self.overrides.remove_dependency_alias(
            game_id,
            source_mod_uid,
            is_global=is_global,
            scoped_mod_uid=scoped_mod_uid,
            target_mod_uid=target_mod_uid,
        )

    def get_aliases_for_target(self, game_id: str, target_mod_uid: str) -> list[dict[str, Any]]:
        """Retrieve all alias records where target_mod_uid acts as the replacement."""
        return self.overrides.get_aliases_for_target(game_id, target_mod_uid)

    # Custom Requirements
    def add_custom_mod_requirement(
        self,
        game_id: str,
        mod_uid: str,
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        """Add a user-defined custom requirement link between two mods."""
        self.custom.add_custom_mod_requirement(
            game_id,
            mod_uid,
            req_mod_uid,
            req_mod_name=req_mod_name,
            notes=notes,
            url=url,
            is_optional=is_optional,
        )

    def add_custom_mod_requirements_batch(
        self,
        game_id: str,
        mod_uids: list[str],
        req_mod_uid: str,
        req_mod_name: str = "",
        notes: str = "",
        url: str = "",
        is_optional: bool = False,
    ) -> None:
        """Atomically add a custom requirement link to multiple mods."""
        self.custom.add_custom_mod_requirements_batch(
            game_id,
            mod_uids,
            req_mod_uid,
            req_mod_name=req_mod_name,
            notes=notes,
            url=url,
            is_optional=is_optional,
        )

    def remove_custom_mod_requirement(self, game_id: str, mod_uid: str, req_mod_uid: str) -> None:
        """Remove a user-defined custom requirement link."""
        self.custom.remove_custom_mod_requirement(game_id, mod_uid, req_mod_uid)

    def get_custom_mod_requirements(
        self, game_id: str, mod_uid: str | None = None
    ) -> list[dict[str, Any]]:
        """Retrieve custom user-defined mod requirements."""
        return self.custom.get_custom_mod_requirements(game_id, mod_uid)

    def get_all_unresolved_external_requirements(self, game_id: str) -> list[dict[str, Any]]:
        """Retrieve all distinct prerequisite mods across the library that are required

        by installed mods but are not installed locally.
        """
        return self.custom.get_all_unresolved_external_requirements(game_id)

    # Complex Query Service
    def get_dependents_for_mod(self, game_id: str, req_mod_uid: str) -> list[dict[str, Any]]:
        """Get all mods in a game that declare a dependency on req_mod_uid (Nexus + Custom)."""
        return self.queries.get_dependents_for_mod(game_id, req_mod_uid)

    def get_dependents_for_mods_batch(
        self, game_id: str, req_mod_uids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Get mapping of req_mod_uid -> list of dependent mod dicts in a single query."""
        return self.queries.get_dependents_for_mods_batch(game_id, req_mod_uids)

    def get_all_requirements_for_game(self, game_id: str) -> list[dict[str, Any]]:
        """Get all requirements (Nexus + Custom) stored for a game."""
        return self.queries.get_all_requirements_for_game(game_id)

    def cleanup_zombie_records(self, game_id: str) -> dict[str, int]:
        """Clean up orphaned / zombie dependency, alias, and override records for a game."""
        return self.queries.cleanup_zombie_records(game_id)
