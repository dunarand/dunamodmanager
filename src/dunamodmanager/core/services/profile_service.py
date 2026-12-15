"""Profile service for managing mod loadout profiles and state snapshots."""

import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.game_domain import get_game_domain
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.recipe import StagingRecipe, recipe_content_fingerprint
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.batch_mod_service import BatchModService
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.load_order_sync import (
    sync_deployment_load_order,
    sync_order_manifest_files,
)
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.utils.atomic_io import atomic_write_json

logger = logging.getLogger(__name__)


@dataclass
class _LoadoutSnapshot:
    domain: str
    profile_id: str
    current_pid: str
    prior_active_pid: str | None
    has_order_snapshots: bool
    current_order_snapshot: Any
    target_order_snapshot: Any
    current_profile_existed: bool
    current_profile_states_snapshot: list[dict[str, Any]] | None
    current_orders_map: dict[str, tuple[str, int]]
    target_orders_map: dict[str, tuple[str, int]]


@dataclass
class _LoadoutDelta:
    to_disable: list[tuple[str, str, str]] = field(default_factory=list)
    to_stage: list[tuple[str, str, str]] = field(default_factory=list)
    to_enable: list[tuple[str, str, str]] = field(default_factory=list)
    to_reorder: list[tuple[str, str, str]] = field(default_factory=list)
    previously_enabled: set[tuple[str, str, str]] = field(default_factory=set)

    @property
    def total_steps(self) -> int:
        return (
            len(self.to_disable) + len(self.to_enable) + len(self.to_reorder) + len(self.to_stage)
        )


@dataclass
class _AppliedLoadoutChanges:
    disables: list[tuple[str, str, str]] = field(default_factory=list)
    stages: list[tuple[str, str, str]] = field(default_factory=list)
    enables: list[tuple[str, str, str]] = field(default_factory=list)
    reorders: list[tuple[str, str, str]] = field(default_factory=list)
    sequential_relinked: bool = False
    manifest_sync_attempted: bool = False
    results: dict[str, Any] = field(
        default_factory=lambda: {
            "enabled": 0,
            "staged": 0,
            "disabled": 0,
            "reordered": 0,
            "errors": [],
        }
    )


class ProfileService:
    """Service handling profile creation, switching, exporting, and state snapshots."""

    def __init__(self, db: DatabaseManager, manager: Any | None = None) -> None:
        self.db = db
        self._manager = manager

    def get_profiles(self, game_name: str) -> list[dict[str, Any]]:
        """Get all profiles defined for a game."""
        rows = self.db.profiles.get_profiles(get_game_domain(game_name))
        return [dict(r) for r in rows]

    def get_all_profile_metrics(self, game_name: str) -> dict[str, dict[str, int]]:
        """Get canonical metrics for all profiles of a game."""
        return self.db.profiles.get_all_profile_metrics(get_game_domain(game_name))

    def get_profile_metrics(self, game_name: str, profile_id: str) -> dict[str, int]:
        """Get canonical metrics for a specific profile."""
        return self.db.profiles.get_profile_metrics(get_game_domain(game_name), profile_id)

    def get_profile_states(self, game_name: str, profile_id: str) -> dict[str, Any]:
        """Get dictionary mapping file_name to saved state."""
        rows = self.db.profiles.get_profile_states(get_game_domain(game_name), profile_id)
        return {r["file_name"]: dict(r) for r in rows if "file_name" in r.keys()}

    def get_active_profile(self, game_name: str) -> dict[str, Any] | None:
        """Get the currently active profile for a game."""
        row = self.db.profiles.get_active_profile(get_game_domain(game_name))
        return dict(row) if row else None

    def create_profile(self, game_name: str, profile_id: str, name: str) -> None:
        """Create a new profile."""
        self.db.profiles.create_profile(get_game_domain(game_name), profile_id, name)

    def activate_profile(self, game_name: str, profile_id: str) -> None:
        """Activate a profile and broadcast event (via repository)."""
        self.db.profiles.set_active_profile(get_game_domain(game_name), profile_id)

    def rename_profile(self, game_name: str, profile_id: str, new_name: str) -> None:
        """Rename an existing profile."""
        self.db.profiles.rename_profile(get_game_domain(game_name), profile_id, new_name)

    def delete_profile(self, game_name: str, profile_id: str) -> None:
        """Delete a profile."""
        self.db.profiles.delete_profile(get_game_domain(game_name), profile_id)

    def update_profile_mod_state(
        self,
        game_name: str,
        profile_id: str,
        mod_uid: str,
        file_name: str,
        status: str,
    ) -> None:
        """Update or insert a single mod state mapping in a profile."""
        self.db.profiles.update_single_profile_state(
            get_game_domain(game_name), profile_id, mod_uid, file_name, status
        )

    def save_current_loadout_to_profile(
        self, game_name: str, profile_id: str, local_mods: list[dict[str, Any]]
    ) -> None:
        """Capture the current enabled/staged status of all local mods into a profile."""
        states = []
        for mod in local_mods:
            mod_uid = str(mod.get("mod_uid", ""))
            active_file = str(mod.get("active_file_name") or mod.get("file_name", ""))
            status = str(mod.get("active_status") or mod.get("status") or "Downloaded")
            if active_file:
                states.append(
                    {
                        "mod_uid": mod_uid,
                        "file_name": active_file,
                        "status": status,
                    }
                )
        self.db.profiles.save_profile_state(get_game_domain(game_name), profile_id, states)

    def duplicate_profile(self, game_name: str, profile_id: str, new_name: str) -> str:
        """Duplicate an existing profile with a new name and return the new profile_id."""
        domain = get_game_domain(game_name)
        new_profile_id = str(uuid.uuid4())[:8]
        with self.db.get_connection():
            self.db.profiles.create_profile(domain, new_profile_id, new_name.strip())

            raw_states = self.db.profiles.get_profile_states(domain, profile_id)
            states = [
                {
                    "mod_uid": str(r["mod_uid"]),
                    "file_name": str(r["file_name"]),
                    "status": str(r["status"]),
                }
                for r in raw_states
            ]
            if states:
                self.db.profiles.save_profile_state(domain, new_profile_id, states)

            raw_orders = self.db.deploy_order.get_ordered_mods(domain, profile_id)
            if raw_orders:
                orders = [
                    (
                        str(r["mod_uid"]),
                        str(r["tier"]) if "tier" in r.keys() and r["tier"] else "BODY",
                        int(r["tier_index"])
                        if "tier_index" in r.keys() and r["tier_index"] is not None
                        else 0,
                        int(r["order_index"]),
                    )
                    for r in raw_orders
                ]
                self.db.deploy_order.set_batch_mod_orders(domain, new_profile_id, orders)

            if hasattr(self.db.deploy_order, "get_plugin_load_orders") and hasattr(
                self.db.deploy_order, "set_plugin_load_orders"
            ):
                raw_plugin_orders = self.db.deploy_order.get_plugin_load_orders(domain, profile_id)
                if raw_plugin_orders:
                    plugin_entries = [
                        (
                            str(r["plugin_name"]),
                            int(r["load_index"]),
                            int(r["enabled"]),
                            str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                            str(r["tier"]) if r["tier"] else "BODY",
                        )
                        for r in raw_plugin_orders
                    ]
                    self.db.deploy_order.set_plugin_load_orders(
                        domain, new_profile_id, plugin_entries
                    )

            # Clone profile-scoped staging recipes
            if hasattr(self.db, "recipes"):
                game_recipes = self.db.recipes.list_recipes_for_game(domain)
                for recipe in game_recipes:
                    if recipe.profile_id == profile_id:
                        cloned_recipe = replace(recipe, profile_id=new_profile_id)
                        self.db.recipes.save_recipe(cloned_recipe)

            # Clone profile-scoped overwrites
            if hasattr(self.db, "overwrites"):
                raw_overwrites = self.db.overwrites.get_mod_overwrites(domain, profile_id)
                for rule in raw_overwrites:
                    self.db.overwrites.set_mod_overwrite(
                        domain,
                        new_profile_id,
                        str(rule["dominant_mod_uid"]),
                        str(rule["subordinate_mod_uid"]),
                        dominant_component=str(rule["dominant_component"]),
                        subordinate_component=str(rule["subordinate_component"]),
                    )

        logger.info(f"Duplicated profile '{profile_id}' to '{new_profile_id}' ({new_name})")
        return new_profile_id

    def export_profile(self, game_name: str, profile_id: str, file_path: str | Any) -> None:
        """Export a profile and its mod state mappings to a JSON file."""
        profiles = self.get_profiles(game_name)
        target_profile = next(
            (p for p in profiles if str(p.get("profile_id")) == str(profile_id)), None
        )
        profile_name = target_profile["name"] if target_profile else f"Profile-{profile_id}"

        raw_states = self.db.profiles.get_profile_states(get_game_domain(game_name), profile_id)
        states = [
            {
                "mod_uid": str(r["mod_uid"]),
                "file_name": str(r["file_name"]),
                "status": str(r["status"]),
            }
            for r in raw_states
        ]

        payload = {
            "schema_version": 1,
            "game_id": game_name,
            "profile_id": profile_id,
            "profile_name": profile_name,
            "exported_timestamp": int(time.time()),
            "states": states,
        }

        path = Path(file_path)
        atomic_write_json(path, payload, indent=2)
        logger.info("Exported profile '%s' (%d mods) to %s", profile_name, len(states), path)

    def _enrich_import_candidates(self, game_name: str, local_mods: list[dict[str, Any]]) -> None:
        for mod in local_mods:
            identity = ProviderIdentityService(self.db).require(game_name, mod["mod_uid"])
            mod["source"] = identity.source.value
            mod["provider_mod_id"] = identity.provider_mod_id

    def _resolve_imported_states(self, game_name: str, states: list[dict[str, Any]]) -> None:
        identity_svc = ProviderIdentityService(self.db)
        for state in states:
            mod_uid = state.get("mod_uid")
            if mod_uid:
                try:
                    identity_svc.require(game_name, mod_uid)
                    continue
                except KeyError, LookupError, ValueError:
                    state["mod_uid"] = None
            if state.get("provider_mod_id"):
                state["mod_uid"] = self.db.identities.get_or_create(
                    ProviderModReference(
                        game_name, ModSourceType(state["source"]), state["provider_mod_id"]
                    )
                ).mod_uid
            else:
                state["mod_uid"] = self.db.identities.get_or_create_offsite_reference(
                    game_name, json.dumps(["profile_item", state.get("source"), state["name"]])
                ).mod_uid

    def import_profile(self, game_name: str, file_path: str | Any) -> str:
        """Import a profile from a JSON, MO2, or archive file and return the imported profile_id."""
        new_profile_id, _ = self.import_profile_detailed(game_name, file_path)
        return new_profile_id

    def import_profile_detailed(
        self,
        game_name: str,
        file_path: str | Any,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> tuple[str, Any]:
        """Import a profile from any supported format and return (profile_id, ImportResult)."""
        from dunamodmanager.core.services.profile_importers import ProfileTranslationEngine

        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Profile file not found: {path}")

        game_name = get_game_domain(game_name)
        with self.db.get_connection():
            if local_mods is None:
                local_mods = self.db.mods.get_installed_mod_summaries(game_name)
            self._enrich_import_candidates(game_name, local_mods)
            result = ProfileTranslationEngine.detect_and_parse(path, game_name, local_mods)
            self._resolve_imported_states(game_name, result.states)

            # Check existing profiles to prevent exact name collision
            existing_names = {p["name"] for p in self.get_profiles(game_name)}
            final_name = result.profile_name
            counter = 1
            while final_name in existing_names:
                final_name = f"{result.profile_name} ({counter})"
                counter += 1

            new_profile_id = str(uuid.uuid4())[:8]
            self.create_profile(game_name, new_profile_id, final_name)

            if result.states:
                self.db.profiles.save_profile_state(
                    get_game_domain(game_name), new_profile_id, result.states
                )

        logger.info(
            "Imported profile '%s' (%s) [%s] with %d states (%d matched, %d missing) from %s",
            final_name,
            new_profile_id,
            result.source_format,
            len(result.states),
            result.matched_count,
            len(result.unmatched_mods),
            path,
        )
        return new_profile_id, result

    def import_profile_from_text(
        self,
        game_name: str,
        text: str,
        profile_name: str | None = None,
        local_mods: list[dict[str, Any]] | None = None,
    ) -> tuple[str, Any]:
        """Import a profile from raw text (MO2 modlist, URL list, or mixed text)."""
        from dunamodmanager.core.services.profile_importers import ProfileTranslationEngine

        game_name = get_game_domain(game_name)
        with self.db.get_connection():
            if local_mods is None:
                local_mods = self.db.mods.get_installed_mod_summaries(game_name)
            self._enrich_import_candidates(game_name, local_mods)
            result = ProfileTranslationEngine.detect_and_parse(
                text, game_name, local_mods, profile_name=profile_name
            )
            self._resolve_imported_states(game_name, result.states)

            existing_names = {p["name"] for p in self.get_profiles(game_name)}
            final_name = result.profile_name
            counter = 1
            while final_name in existing_names:
                final_name = f"{result.profile_name} ({counter})"
                counter += 1

            new_profile_id = str(uuid.uuid4())[:8]
            self.create_profile(game_name, new_profile_id, final_name)

            if result.states:
                self.db.profiles.save_profile_state(
                    get_game_domain(game_name), new_profile_id, result.states
                )

        logger.info(
            "Imported profile '%s' (%s) [%s] from text with %d states (%d matched, %d missing)",
            final_name,
            new_profile_id,
            result.source_format,
            len(result.states),
            result.matched_count,
            len(result.unmatched_mods),
        )
        return new_profile_id, result

    def apply_profile_loadout(
        self,
        game_name: str,
        profile_id: str,
        mod_manager: Any,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Applies a saved profile loadout to disk using differential deployment.

        Computes delta between current deployment and target profile states,
        avoiding redundant unlinking/relinking of unmodified mods and preserving
        extraction caches in staging/ without destructive unstaging.
        """
        domain = get_game_domain(game_name)
        mgr = getattr(self, "_manager", None) or mod_manager
        with hold_deployment_lock(domain, manager=mgr, db=self.db):
            return self._apply_profile_loadout_locked(
                game_name,
                profile_id,
                mod_manager,
                progress_callback=progress_callback,
                cancel_token=cancel_token,
            )

    def _load_profile_order_map(
        self,
        domain: str,
        game_name: str,
        profile_id: str,
        plugin: Any,
        deploy_svc: Any,
    ) -> dict[str, tuple[str, int]]:
        """Fetch (tier, order_index) mappings for a profile, populating missing entries."""
        rows = (
            self.db.deploy_order.get_ordered_mods(domain, profile_id)
            if hasattr(self.db, "deploy_order")
            else []
        )
        if not rows and hasattr(self.db, "deploy_order") and domain != game_name:
            rows = self.db.deploy_order.get_ordered_mods(game_name, profile_id)

        orders_map = {
            str(r["mod_uid"]): (
                str(r["tier"]) if "tier" in r.keys() and r["tier"] else "BODY",
                int(r["order_index"]),
            )
            for r in rows
        }
        if (
            not orders_map
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
        ):
            try:
                items = deploy_svc.get_ordered_mods(
                    domain, profile_id=profile_id, populate_missing=True
                )
                for it in items:
                    if it.get("order_index") is not None:
                        orders_map[str(it["mod_uid"])] = (
                            str(it.get("tier") or "BODY"),
                            int(it["order_index"]),
                        )
            except Exception as err:
                logger.debug("Failed resolving ordered mods for profile '%s': %s", profile_id, err)
        return orders_map

    def _capture_loadout_snapshot(
        self,
        domain: str,
        game_name: str,
        profile_id: str,
        plugin: Any,
        deploy_svc: Any,
    ) -> _LoadoutSnapshot:
        """Capture pre-switch DB state and order maps for execution and rollback."""
        active_prof = self.get_active_profile(domain)
        prior_active_pid: str | None = (
            str(active_prof.get("profile_id") or active_prof.get("id")) if active_prof else None
        )
        current_pid = prior_active_pid or "default"

        has_order_snapshots = hasattr(self.db, "deploy_order") and hasattr(
            self.db.deploy_order, "snapshot_profile_orders"
        )
        current_order_snapshot = (
            self.db.deploy_order.snapshot_profile_orders(domain, current_pid)
            if has_order_snapshots
            else None
        )
        target_order_snapshot = (
            self.db.deploy_order.snapshot_profile_orders(domain, profile_id)
            if has_order_snapshots and str(profile_id) != current_pid
            else None
        )

        current_profile_existed = False
        current_profile_states_snapshot: list[dict[str, Any]] | None = None
        if hasattr(self.db, "profiles") and hasattr(self.db.profiles, "get_profile_states"):
            existing_profs = self.db.profiles.get_profiles(domain)
            if isinstance(existing_profs, list):
                current_profile_existed = any(
                    str(p["profile_id"]) == current_pid for p in existing_profs
                )
                if current_profile_existed:
                    raw_states = self.db.profiles.get_profile_states(domain, current_pid)
                    if isinstance(raw_states, list):
                        current_profile_states_snapshot = [
                            {
                                "mod_uid": str(r["mod_uid"]),
                                "file_name": str(r["file_name"]),
                                "status": str(r["status"]),
                            }
                            for r in raw_states
                        ]

        target_orders_map = self._load_profile_order_map(
            domain, game_name, profile_id, plugin, deploy_svc
        )
        current_orders_map = self._load_profile_order_map(
            domain, game_name, current_pid, plugin, deploy_svc
        )

        return _LoadoutSnapshot(
            domain=domain,
            profile_id=profile_id,
            current_pid=current_pid,
            prior_active_pid=prior_active_pid,
            has_order_snapshots=has_order_snapshots,
            current_order_snapshot=current_order_snapshot,
            target_order_snapshot=target_order_snapshot,
            current_profile_existed=current_profile_existed,
            current_profile_states_snapshot=current_profile_states_snapshot,
            current_orders_map=current_orders_map,
            target_orders_map=target_orders_map,
        )

    def _compute_loadout_delta(
        self,
        domain: str,
        profile_id: str,
        current_pid: str,
        profile_states: dict[str, Any],
        local_mods: list[dict[str, Any]],
        plugin: Any,
        deploy_svc: Any,
        current_orders_map: dict[str, tuple[str, int]],
        target_orders_map: dict[str, tuple[str, int]],
    ) -> _LoadoutDelta:
        """Compute differential disable, stage, enable, and reorder lists."""
        delta = _LoadoutDelta()
        recipes_by_mod: dict[str, list[StagingRecipe]] = {}
        for recipe in self.db.recipes.list_recipes_for_game(domain):
            recipes_by_mod.setdefault(recipe.mod_uid, []).append(recipe)

        def _get_effective_recipe(
            pid: str, mid: str, m_title: str, m_file: str
        ) -> StagingRecipe | None:
            return self.db.recipes.resolve_from_candidates(
                recipes_by_mod.get(mid, ()), profile_id=pid, title=m_title, file_name=m_file
            )

        def _mod_is_orderable(mid: str, mod_title: str) -> bool:
            if hasattr(deploy_svc, "has_orderable_files"):
                st_dir = get_mod_staging_dir(domain, str(mid), mod_title)
                if st_dir and st_dir.is_dir():
                    return bool(
                        deploy_svc.has_orderable_files(
                            domain, str(mid), title=mod_title, staging_dir=st_dir
                        )
                    )
            return True

        for group in local_mods:
            mod_uid = str(group.get("mod_uid", ""))
            title = str(group.get("title", ""))
            active_file = str(group.get("active_file_name") or "")
            target_file = active_file

            state_entry = profile_states.get(active_file)
            target_status = (
                state_entry.get("status", ModStatus.DOWNLOADED)
                if state_entry
                else ModStatus.DOWNLOADED
            )
            if target_status == ModStatus.DOWNLOADED:
                best_entry: dict[str, Any] | None = None
                best_file = ""
                for f_item in group.get("files", []):
                    cand_fn = str(f_item.get("file_name") or "")
                    if not cand_fn or cand_fn == active_file:
                        continue
                    cand_state = profile_states.get(cand_fn)
                    if not cand_state:
                        continue
                    cand_status = cand_state.get("status", ModStatus.DOWNLOADED)
                    if cand_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL):
                        best_entry = cand_state
                        best_file = cand_fn
                        break
                    if best_entry is None and cand_status in (ModStatus.DISABLED, ModStatus.STAGED):
                        best_entry = cand_state
                        best_file = cand_fn
                if best_entry is not None and best_file:
                    state_entry = best_entry
                    target_file = best_file
                    target_status = state_entry.get("status", ModStatus.DOWNLOADED)

            current_status = str(group.get("active_status") or ModStatus.DOWNLOADED)
            current_active = current_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            target_active = target_status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            version_changed = bool(target_file and target_file != active_file)
            if current_active:
                delta.previously_enabled.add((mod_uid, title, active_file))

            rec_curr = _get_effective_recipe(current_pid, mod_uid, title, active_file)
            rec_target = _get_effective_recipe(profile_id, mod_uid, title, target_file)
            recipe_changed = recipe_content_fingerprint(rec_curr) != recipe_content_fingerprint(
                rec_target
            )

            if target_active and not current_active:
                if recipe_changed:
                    delta.to_stage.append((mod_uid, title, target_file))
                delta.to_enable.append((mod_uid, title, target_file))
            elif current_active and not target_active:
                delta.to_disable.append((mod_uid, title, active_file))
                if target_status in (ModStatus.DISABLED, ModStatus.STAGED) and (
                    recipe_changed or version_changed
                ):
                    delta.to_stage.append((mod_uid, title, target_file))
            elif current_active and target_active:
                if version_changed:
                    delta.to_disable.append((mod_uid, title, active_file))
                    delta.to_enable.append((mod_uid, title, target_file))
                elif recipe_changed:
                    delta.to_stage.append((mod_uid, title, target_file))
                    delta.to_enable.append((mod_uid, title, target_file))
                elif (
                    plugin and getattr(plugin, "deploy_order", None) and plugin.deploy_order.enabled
                ):
                    if current_orders_map.get(str(mod_uid)) != target_orders_map.get(str(mod_uid)):
                        if not _mod_is_orderable(mod_uid, title):
                            continue
                        if plugin.deploy_order.uses_prefix_rename and not getattr(
                            plugin.deploy_order, "is_sequential_strategy", False
                        ):
                            old_order = current_orders_map.get(str(mod_uid))
                            new_order = target_orders_map.get(str(mod_uid))
                            old_t = old_order[0] if old_order else None
                            old_i = old_order[1] if old_order else None
                            new_t = new_order[0] if new_order else None
                            new_i = new_order[1] if new_order else None
                            old_pfx = (
                                plugin.deploy_order.format_tier_prefix(old_t, old_i)
                                if old_i is not None
                                else ""
                            )
                            new_pfx = (
                                plugin.deploy_order.format_tier_prefix(new_t, new_i)
                                if new_i is not None
                                else ""
                            )
                            if old_pfx != new_pfx:
                                delta.to_reorder.append((mod_uid, title, target_file))
                        else:
                            delta.to_reorder.append((mod_uid, title, target_file))
            elif (
                target_status in (ModStatus.DISABLED, ModStatus.STAGED)
                and current_status == ModStatus.DOWNLOADED
            ):
                delta.to_stage.append((mod_uid, title, target_file))
            elif target_status in (ModStatus.DISABLED, ModStatus.STAGED) and (
                recipe_changed or version_changed
            ):
                delta.to_stage.append((mod_uid, title, target_file))

        return delta

    def _sync_post_switch_load_order(
        self,
        plugin: Any,
        domain: str,
        profile_id: str,
        mgr: Any,
        deploy_svc: Any,
        applied: _AppliedLoadoutChanges,
    ) -> None:
        """Publish sequential, Bethesda, or manifest load order after applying delta."""
        if not (plugin and getattr(plugin, "deploy_order", None) and plugin.deploy_order.enabled):
            return
        if getattr(plugin.deploy_order, "is_sequential_strategy", False):
            if not applied.sequential_relinked:
                sync_deployment_load_order(
                    plugin,
                    domain,
                    self.db,
                    mgr,
                    profile_id,
                    deploy_order_service=deploy_svc,
                )
                applied.sequential_relinked = True
        elif getattr(plugin.deploy_order, "is_bethesda_strategy", False) or getattr(
            plugin.deploy_order, "is_manifest_strategy", False
        ):
            applied.manifest_sync_attempted = True
            sync_order_manifest_files(
                plugin,
                domain,
                self.db,
                profile_id,
                manager=mgr,
                deploy_order_service=deploy_svc,
            )

    def _apply_loadout_delta(
        self,
        game_name: str,
        domain: str,
        profile_id: str,
        mod_manager: Any,
        mgr: Any,
        plugin: Any,
        deploy_svc: Any,
        snapshot: _LoadoutSnapshot,
        delta: _LoadoutDelta,
        applied: _AppliedLoadoutChanges,
        use_batch: bool,
        use_batch_relink: bool,
        progress_callback: Callable[[int, int, str], None] | None,
        cancel_token: threading.Event | None,
    ) -> None:
        """Execute differential disable, stage, enable, reorder, and post-switch sync."""
        total_steps = delta.total_steps
        current_step = 0

        def _step_progress(_completed: int, _sub_total: int, title: str) -> None:
            nonlocal current_step
            current_step += 1
            if progress_callback:
                try:
                    progress_callback(min(current_step, total_steps), total_steps, title)
                except Exception as pe:
                    logger.debug("Progress callback error in apply_profile_loadout: %s", pe)

        if cancel_token and cancel_token.is_set():
            raise RuntimeError("Profile deployment cancelled by user")

        if total_steps > 0:
            # 1. Disables
            if delta.to_disable:
                if use_batch:
                    batch_res = mod_manager.disable_mods_batch(
                        game_name,
                        delta.to_disable,
                        profile_id=snapshot.current_pid,
                        sync_profile_states=False,
                        progress_callback=_step_progress,
                        cancel_token=cancel_token,
                    )
                    for item in batch_res.successful:
                        triple = BatchModService.extract_mod_triple(item)
                        applied.disables.append(triple)
                        applied.results["disabled"] += 1
                    if batch_res.failed:
                        raise RuntimeError(
                            f"Failed to disable mods during profile switch: {batch_res.failed}"
                        )
                else:
                    for mod_uid, title, active_file in delta.to_disable:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        mod_manager.disable_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            sync_profile_states=False,
                        )
                        applied.disables.append((mod_uid, title, active_file))
                        applied.results["disabled"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 2. Stages (Pre-extract if transitioning from Downloaded to Disabled/Staged)
            if delta.to_stage:
                if use_batch and hasattr(mod_manager, "stage_mods_batch"):
                    batch_res = mod_manager.stage_mods_batch(
                        game_name,
                        delta.to_stage,
                        sync_profile_id=profile_id,
                        sync_profile_states=False,
                        progress_callback=_step_progress,
                        cancel_token=cancel_token,
                    )
                    for item in batch_res.successful:
                        triple = BatchModService.extract_mod_triple(item)
                        applied.stages.append(triple)
                    applied.results["staged"] += len(batch_res.successful)
                    if batch_res.failed:
                        raise RuntimeError(
                            f"Failed to stage mods during profile switch: {batch_res.failed}"
                        )
                else:
                    for mod_uid, title, active_file in delta.to_stage:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        mod_manager.stage_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=profile_id,
                            sync_profile_states=False,
                        )
                        applied.stages.append((mod_uid, title, active_file))
                        applied.results["staged"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 3. Enables (Deploy with target profile's prefix and deploy order)
            if delta.to_enable:
                if use_batch:
                    batch_res = mod_manager.enable_mods_batch(
                        game_name,
                        delta.to_enable,
                        profile_id=profile_id,
                        deploy_order_map=snapshot.target_orders_map,
                        sync_profile_states=False,
                        progress_callback=_step_progress,
                        cancel_token=cancel_token,
                    )
                    for item in batch_res.successful:
                        triple = BatchModService.extract_mod_triple(item)
                        applied.enables.append(triple)
                        applied.results["enabled"] += 1
                    if batch_res.failed:
                        raise RuntimeError(
                            f"Failed to enable mods during profile switch: {batch_res.failed}"
                        )
                else:
                    for mod_uid, title, active_file in delta.to_enable:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        mod_manager.enable_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=profile_id,
                            deploy_order_map=snapshot.target_orders_map,
                            sync_profile_states=False,
                        )
                        applied.enables.append((mod_uid, title, active_file))
                        applied.results["enabled"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

            # 4. Reorders (Surgical relinking of orderable files)
            if delta.to_reorder:
                if cancel_token and cancel_token.is_set():
                    raise RuntimeError("Profile deployment cancelled by user")
                if (
                    plugin
                    and getattr(plugin, "deploy_order", None)
                    and plugin.deploy_order.enabled
                    and getattr(plugin.deploy_order, "is_sequential_strategy", False)
                ):
                    deploy_svc.relink_all_orders(game_name, profile_id=profile_id)
                    applied.sequential_relinked = True
                    for mod_uid, title, active_file in delta.to_reorder:
                        applied.reorders.append((mod_uid, title, active_file))
                        applied.results["reordered"] += 1
                        _step_progress(1, 1, title)
                elif (
                    plugin
                    and getattr(plugin, "deploy_order", None)
                    and plugin.deploy_order.enabled
                    and plugin.deploy_order.uses_prefix_rename
                ):
                    if use_batch_relink:
                        title_map = {str(m[0]): str(m[1]) for m in delta.to_reorder}
                        deploy_svc.relink_mods(
                            game_name,
                            [str(m[0]) for m in delta.to_reorder],
                            title_map=title_map,
                            profile_id=profile_id,
                        )
                        for mod_uid, title, active_file in delta.to_reorder:
                            applied.reorders.append((mod_uid, title, active_file))
                            applied.results["reordered"] += 1
                            _step_progress(1, 1, title)
                    else:
                        for mod_uid, title, active_file in delta.to_reorder:
                            if cancel_token and cancel_token.is_set():
                                raise RuntimeError("Profile deployment cancelled by user")
                            deploy_svc.relink_mod(game_name, str(mod_uid), profile_id=profile_id)
                            applied.reorders.append((mod_uid, title, active_file))
                            applied.results["reordered"] += 1
                            _step_progress(1, 1, title)
                else:
                    # For bethesda and manifest strategies, orders are synced post-switch.
                    for mod_uid, title, active_file in delta.to_reorder:
                        if cancel_token and cancel_token.is_set():
                            raise RuntimeError("Profile deployment cancelled by user")
                        applied.reorders.append((mod_uid, title, active_file))
                        applied.results["reordered"] += 1
                        _step_progress(1, 1, title)

            if cancel_token and cancel_token.is_set():
                raise RuntimeError("Profile deployment cancelled by user")

        self._sync_post_switch_load_order(plugin, domain, profile_id, mgr, deploy_svc, applied)
        self.activate_profile(domain, profile_id)

    def _restore_loadout_db_snapshots(
        self, snapshot: _LoadoutSnapshot, rollback_errors: list[str]
    ) -> None:
        """Restore pre-switch DB order maps, profile state rows, and active profile pointer."""
        if snapshot.has_order_snapshots:
            if snapshot.target_order_snapshot is not None:
                try:
                    self.db.deploy_order.restore_profile_orders(
                        snapshot.domain, snapshot.profile_id, snapshot.target_order_snapshot
                    )
                except Exception as restore_err:
                    rollback_errors.append(f"Database restore failed: {restore_err}")
                    logger.error(
                        "Failed restoring target profile '%s' deploy orders: %s",
                        snapshot.profile_id,
                        restore_err,
                    )
            if snapshot.current_order_snapshot is not None:
                try:
                    self.db.deploy_order.restore_profile_orders(
                        snapshot.domain, snapshot.current_pid, snapshot.current_order_snapshot
                    )
                except Exception as restore_err:
                    rollback_errors.append(f"Database restore failed: {restore_err}")
                    logger.error(
                        "Failed restoring current profile '%s' deploy orders: %s",
                        snapshot.current_pid,
                        restore_err,
                    )
        if (
            snapshot.current_profile_existed
            and snapshot.current_profile_states_snapshot is not None
            and hasattr(self.db, "profiles")
            and hasattr(self.db.profiles, "save_profile_state")
        ):
            try:
                self.db.profiles.save_profile_state(
                    snapshot.domain, snapshot.current_pid, snapshot.current_profile_states_snapshot
                )
            except Exception as restore_err:
                rollback_errors.append(f"Database restore failed: {restore_err}")
                logger.error(
                    "Failed restoring current profile '%s' saved states: %s",
                    snapshot.current_pid,
                    restore_err,
                )
        if hasattr(self.db, "profiles") and hasattr(self.db.profiles, "restore_active_profile"):
            try:
                self.db.profiles.restore_active_profile(snapshot.domain, snapshot.prior_active_pid)
            except Exception as restore_err:
                rollback_errors.append(f"Database restore failed: {restore_err}")
                logger.error(
                    "Failed restoring active profile '%s': %s",
                    snapshot.prior_active_pid,
                    restore_err,
                )

    def _rollback_loadout_delta(
        self,
        game_name: str,
        domain: str,
        profile_id: str,
        mod_manager: Any,
        mgr: Any,
        plugin: Any,
        deploy_svc: Any,
        snapshot: _LoadoutSnapshot,
        delta: _LoadoutDelta,
        applied: _AppliedLoadoutChanges,
        use_batch_relink: bool,
        exc: Exception,
    ) -> RuntimeError:
        """Revert partially applied profile switch operations and return the error to raise."""
        logger.error(
            "Error during differential profile switch to '%s': %s. Rolling back...",
            profile_id,
            exc,
        )
        rollback_errors: list[str] = []
        current_pid = snapshot.current_pid
        current_orders_map = snapshot.current_orders_map

        self._restore_loadout_db_snapshots(snapshot, rollback_errors)

        for mod_uid, title, active_file in applied.enables:
            try:
                if (mod_uid, title, active_file) in delta.previously_enabled:
                    try:
                        mod_manager.stage_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=current_pid,
                        )
                    except Exception as re:
                        rollback_errors.append(f"Rollback operation failed: {re}")
                        logger.error("Rollback restage failed for %s: %s", mod_uid, re)
                    mod_manager.enable_mod(
                        game_name,
                        mod_uid,
                        title,
                        active_file,
                        profile_id=current_pid,
                        deploy_order_map=current_orders_map,
                    )
                else:
                    mod_manager.disable_mod(game_name, mod_uid, title, active_file)
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback enable/disable failed for %s: %s", mod_uid, re)

        applied_enable_triples = {m[:3] for m in applied.enables}
        applied_disable_triples = {m[:3] for m in applied.disables}
        for mod_uid, title, active_file in applied.stages:
            triple = (mod_uid, title, active_file)
            if triple not in applied_enable_triples:
                try:
                    mod_manager.stage_mod(
                        game_name,
                        mod_uid,
                        title,
                        active_file,
                        profile_id=current_pid,
                    )
                    if triple in delta.previously_enabled and triple not in applied_disable_triples:
                        mod_manager.enable_mod(
                            game_name,
                            mod_uid,
                            title,
                            active_file,
                            profile_id=current_pid,
                            deploy_order_map=current_orders_map,
                        )
                except Exception as re:
                    rollback_errors.append(f"Rollback operation failed: {re}")
                    logger.error("Rollback stage revert failed for %s: %s", mod_uid, re)

        if (
            applied.reorders
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and plugin.deploy_order.uses_prefix_rename
            and not getattr(plugin.deploy_order, "is_sequential_strategy", False)
        ):
            if use_batch_relink:
                try:
                    rollback_titles = {str(m[0]): str(m[1]) for m in applied.reorders}
                    deploy_svc.relink_mods(
                        game_name,
                        [str(m[0]) for m in applied.reorders],
                        title_map=rollback_titles,
                        profile_id=current_pid,
                    )
                except Exception as re:
                    rollback_errors.append(f"Rollback operation failed: {re}")
                    logger.error("Rollback batch reorder relink failed: %s", re)
            else:
                for mod_uid, _title, _active_file in applied.reorders:
                    try:
                        deploy_svc.relink_mod(game_name, str(mod_uid), profile_id=current_pid)
                    except Exception as re:
                        rollback_errors.append(f"Rollback operation failed: {re}")
                        logger.error("Rollback reorder relink failed for %s: %s", mod_uid, re)

        for mod_uid, title, active_file in applied.disables:
            try:
                mod_manager.enable_mod(
                    game_name,
                    mod_uid,
                    title,
                    active_file,
                    profile_id=current_pid,
                    deploy_order_map=current_orders_map,
                )
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback re-enable failed for %s: %s", mod_uid, re)

        self._restore_loadout_db_snapshots(snapshot, rollback_errors)

        if (
            (applied.enables or applied.disables or applied.reorders or applied.sequential_relinked)
            and plugin
            and getattr(plugin, "deploy_order", None)
            and plugin.deploy_order.enabled
            and getattr(plugin.deploy_order, "is_sequential_strategy", False)
        ):
            try:
                deploy_svc.relink_all_orders(game_name, profile_id=current_pid)
            except Exception as re:
                rollback_errors.append(f"Rollback operation failed: {re}")
                logger.error("Rollback sequential relink failed: %s", re)

        if applied.manifest_sync_attempted and plugin and plugin.deploy_order:
            try:
                sync_order_manifest_files(
                    plugin,
                    domain,
                    self.db,
                    current_pid,
                    manager=mgr,
                    deploy_order_service=deploy_svc,
                )
            except Exception as restore_err:
                rollback_errors.append(f"Load-order file restore failed: {restore_err}")
                logger.error("Rollback load-order sync failed: %s", restore_err)

        if rollback_errors:
            detail = "; ".join(rollback_errors)
            return RuntimeError(
                f"Failed switching to profile '{profile_id}': {exc}. "
                f"Rollback incomplete; restore the previous loadout manually: {detail}"
            )
        return RuntimeError(
            f"Failed switching to profile '{profile_id}': {exc}. Rollback completed."
        )

    def _apply_profile_loadout_locked(
        self,
        game_name: str,
        profile_id: str,
        mod_manager: Any,
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> dict[str, Any]:
        domain = get_game_domain(game_name)
        if str(profile_id) != "default" and hasattr(self.db, "profiles"):
            existing_profiles = self.db.profiles.get_profiles(domain)
            if isinstance(existing_profiles, list) and not any(
                str(p["profile_id"]) == str(profile_id) for p in existing_profiles
            ):
                raise ValueError(f"Profile '{profile_id}' does not exist for game '{domain}'.")

        mgr = getattr(self, "_manager", None) or mod_manager
        deploy_svc = getattr(mod_manager, "deploy_order_service", None) or DeployOrderService(
            self.db, mgr
        )
        if "recover_game_interrupted_relinks" in dir(type(deploy_svc)):
            deploy_svc.recover_game_interrupted_relinks(game_name)

        plugin = plugin_registry.find_plugin(domain)
        snapshot = self._capture_loadout_snapshot(domain, game_name, profile_id, plugin, deploy_svc)
        profile_states = self.get_profile_states(domain, profile_id)
        local_mods = mod_manager.get_local_mods(domain)
        delta = self._compute_loadout_delta(
            domain,
            profile_id,
            snapshot.current_pid,
            profile_states,
            local_mods,
            plugin,
            deploy_svc,
            snapshot.current_orders_map,
            snapshot.target_orders_map,
        )

        applied = _AppliedLoadoutChanges()
        use_batch = "enable_mods_batch" in dir(type(mod_manager)) and "disable_mods_batch" in dir(
            type(mod_manager)
        )
        use_batch_relink = "relink_mods" in dir(type(deploy_svc))

        try:
            self._apply_loadout_delta(
                game_name,
                domain,
                profile_id,
                mod_manager,
                mgr,
                plugin,
                deploy_svc,
                snapshot,
                delta,
                applied,
                use_batch,
                use_batch_relink,
                progress_callback,
                cancel_token,
            )
        except Exception as exc:
            raise self._rollback_loadout_delta(
                game_name,
                domain,
                profile_id,
                mod_manager,
                mgr,
                plugin,
                deploy_svc,
                snapshot,
                delta,
                applied,
                use_batch_relink,
                exc,
            ) from exc

        return applied.results
