"""Manifest synchronization service for tracking dirty state and writing external load orders."""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_portable_path
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.manifest.base import (
    ManifestEntry,
    ManifestSyncError,
    allocate_manifest_generation,
)
from dunamodmanager.core.services.manifest.factory import get_manifest_writer
from dunamodmanager.core.services.manifest.lsx_writer import LSX_CAMPAIGN_UUIDS, LsxManifestWriter
from dunamodmanager.core.services.manifest.metadata import (
    ManifestMetadataBudget,
    extract_all_mod_manifest_metadata,
    load_deployment_manifest,
)
from dunamodmanager.core.staging import (
    RuntimeDeploymentSwitch,
    build_staging_index,
    deployment_transaction,
    get_mod_staging_dir,
)

logger = logging.getLogger(__name__)


class ManifestSyncStatus(StrEnum):
    """Synchronization status of active load order against on-disk manifest."""

    SYNCED = "synced"
    DESYNCED = "desynced"
    MISSING_FILE = "missing_file"
    UNSUPPORTED = "unsupported"
    EXTERNAL_CHANGES = "external_changes"
    EMPTY_DISCOVERY = "empty_discovery"


@dataclass(slots=True)
class ManifestSyncResult:
    """Detailed result of an external manifest synchronization operation."""

    success: bool
    status: ManifestSyncStatus
    target_path: Path | None = None
    entries_written: int = 0
    unmanaged_preserved: int = 0
    external_changes_detected: bool = False
    declined_reason: str | None = None
    error: Exception | None = None

    def __bool__(self) -> bool:
        return self.success


class ManifestSyncService:
    """Manages comparison and synchronization with external manifest files."""

    def __init__(self, db: Any, deploy_order_service: Any = None) -> None:
        self._db = db
        if isinstance(DeployOrderService, type) and isinstance(
            deploy_order_service, DeployOrderService
        ):
            self._deploy_order_service = deploy_order_service
        elif deploy_order_service is not None and hasattr(deploy_order_service, "get_ordered_mods"):
            self._deploy_order_service = deploy_order_service
        elif (
            deploy_order_service is not None
            and hasattr(deploy_order_service, "deploy_order_service")
            and isinstance(
                getattr(deploy_order_service, "deploy_order_service"), DeployOrderService
            )
        ):
            self._deploy_order_service = deploy_order_service.deploy_order_service
        else:
            self._deploy_order_service = DeployOrderService(db=db, manager=deploy_order_service)
        self.last_error: Exception | None = None
        self.last_result: ManifestSyncResult | None = None
        self._last_committed_items: dict[str, list[str]] = {}

    def get_manifest_target_path(
        self, plugin: BaseGamePlugin, *, native: bool | None = None
    ) -> Path | None:
        """Resolve the configured output file for the selected game runtime."""
        deploy_order = getattr(plugin, "deploy_order", None)
        if not deploy_order:
            return None
        output_file = getattr(deploy_order, "output_file", None)
        if not output_file and (deploy_order.native_output_file or deploy_order.proton_output_file):
            if not plugin.deployment_root or not plugin.deployment_root.is_dir():
                return None
            if native is None:
                native = plugin.uses_native_game_data()
            output_file = (
                deploy_order.native_output_file if native else deploy_order.proton_output_file
            )
        if not output_file or not isinstance(output_file, str):
            return None

        prefix_dir = find_proton_prefix(plugin)
        return resolve_portable_path(
            output_file,
            prefix_dir=prefix_dir,
            deployment_root=getattr(plugin, "deployment_root", None),
        )

    @staticmethod
    def _is_physical_winner(src_file: Path, dest_path: Path) -> bool:
        """Verify whether dest_path on disk physically belongs to src_file."""
        from dunamodmanager.core.utils.fs import is_physical_winner

        return is_physical_winner(src_file, dest_path)

    def build_manifest_entries(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        include_disabled: bool = False,
        runtime_switch: RuntimeDeploymentSwitch | None = None,
        pending_deployments: dict[Path, None] | None = None,
    ) -> list[ManifestEntry]:
        """Builds ordered ManifestEntry models from active (and optionally disabled)
        mods in the profile.
        """
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id
        if not prof_id:
            if hasattr(self._db, "profiles"):
                act = self._db.profiles.get_active_profile(domain)
                prof_id = str(act["profile_id"]) if act and "profile_id" in act else "default"
            elif hasattr(self._db, "profile"):
                act = self._db.profile.get_active_profile(domain)
                prof_id = str(act["profile_id"]) if act and "profile_id" in act else "default"
            else:
                prof_id = "default"

        read_larian_paks = plugin.deploy_order.strategy == "lsx_manifest"
        reconcile_lsx = read_larian_paks and include_disabled
        if reconcile_lsx:
            ordered_mods = self._deploy_order_service.get_ordered_mods(
                domain, profile_id=prof_id, populate_missing=True, include_disabled=True
            )
        else:
            ordered_mods = self._deploy_order_service.get_ordered_mods(
                domain, profile_id=prof_id, populate_missing=True
            )

        st_index = build_staging_index(domain)
        entries: list[ManifestEntry] = []
        seen_module_identities: set[str] = set()
        metadata_budget = ManifestMetadataBudget()
        target_roots = plugin.resolve_target_roots(read_only=True) if plugin.target_roots else {}

        for mod in ordered_mods:
            mid = str(mod.get("mod_uid", ""))
            if not mid:
                continue

            is_en = bool(mod.get("enabled", mod.get("is_enabled", True)))
            if not is_en and not include_disabled:
                continue

            raw_title = str(mod.get("name") or mod.get("title") or mid)
            raw_order = mod.get("order_index")
            order_idx = int(raw_order) if raw_order is not None else 0

            staging_dirs: list[Path] = []
            deploy_svc = self._deploy_order_service
            if hasattr(deploy_svc, "get_enabled_staging_dirs"):
                try:
                    res = deploy_svc.get_enabled_staging_dirs(
                        domain, mid, prof_id, staging_index=st_index, mod_title=raw_title
                    )
                    if isinstance(res, list):
                        staging_dirs = res
                except Exception as err:
                    logger.debug("Failed getting enabled staging dirs for %s: %s", mid, err)

            if not staging_dirs:
                staging_dir = get_mod_staging_dir(domain, mid, raw_title, staging_index=st_index)
                if staging_dir and staging_dir.is_dir():
                    staging_dirs = [staging_dir]
                else:
                    staging_root = getattr(plugin, "staging_root", None)
                    if staging_root:
                        cand = Path(staging_root) / mid
                        if cand.is_dir():
                            staging_dirs = [cand]
                        else:
                            cand_title = Path(staging_root) / f"{mid}_{raw_title}"
                            if cand_title.is_dir():
                                staging_dirs = [cand_title]

            enabled_dirs = set(staging_dirs) if is_en else set()
            if reconcile_lsx:
                staging_dirs = list(
                    dict.fromkeys([*staging_dirs, *st_index.mod_uid_dirs.get(mid, [])])
                )

            pkg_id = str(mod.get("package_id") or "")
            uuid_str = str(mod.get("uuid") or "")
            folder_str = str(mod.get("folder_name") or mod.get("folder") or raw_title)

            if not staging_dirs:
                metadata_budget.add_record()
                entries.append(
                    ManifestEntry(
                        mod_uid=mid,
                        name=raw_title,
                        package_id=pkg_id,
                        folder_name=folder_str,
                        uuid=uuid_str,
                        version="1",
                        enabled=is_en,
                        order_index=order_idx,
                        metadata={"package_id": pkg_id, "uuid": uuid_str, "folder_name": folder_str}
                        if (pkg_id or uuid_str)
                        else {},
                    )
                )
                continue

            for st_dir in staging_dirs:
                if not st_dir or not st_dir.is_dir():
                    continue
                enabled = st_dir in enabled_dirs

                manifest = load_deployment_manifest(st_dir, metadata_budget)
                if manifest and manifest.deployed_files:
                    if (
                        enabled
                        and runtime_switch is not None
                        and pending_deployments is not None
                        and runtime_switch.needs_move(plugin, manifest)
                    ):
                        pending_deployments[st_dir] = None
                    if enabled and all(r.strategy == "superseded" for r in manifest.deployed_files):
                        continue

                modules_meta = extract_all_mod_manifest_metadata(
                    st_dir,
                    plugin.deploy_order.entry_mapping,
                    budget=metadata_budget,
                    manifest=manifest,
                    read_larian_paks=read_larian_paks,
                )

                if (
                    enabled
                    and plugin.deployment_root
                    and plugin.deployment_root.is_dir()
                    and manifest
                    and manifest.deployed_files
                ):
                    is_superseded_on_disk = False
                    for rec in manifest.deployed_files:
                        if rec.strategy == "superseded":
                            continue
                        root = (
                            plugin.deployment_root
                            if rec.target_root == "game_root"
                            else target_roots.get(rec.target_root)
                        )
                        if root is None:
                            continue
                        dest_path = root / rec.rel_path
                        src_rel = rec.source_rel_path or rec.rel_path
                        src_path = st_dir / src_rel
                        if not src_path.exists():
                            cand_name = st_dir / Path(rec.rel_path).name
                            if cand_name.exists():
                                src_path = cand_name
                        if (dest_path.is_symlink() or dest_path.exists()) and src_path.exists():
                            if not self._is_physical_winner(src_path, dest_path):
                                is_superseded_on_disk = True
                                break
                    if is_superseded_on_disk:
                        continue

                for meta in modules_meta:
                    entry_name = str(meta.get("name") or meta.get("folder") or raw_title)
                    folder_name = str(meta.get("folder") or meta.get("folder_name") or entry_name)
                    uuid_val = str(meta.get("uuid") or "")
                    version_val = str(meta.get("version") or "1")
                    package_id_val = str(meta.get("package_id") or "")

                    id_key = (
                        uuid_val.lower()
                        if uuid_val
                        else (
                            package_id_val.lower()
                            if package_id_val
                            else f"{mid}:{folder_name.lower()}"
                        )
                    )
                    if id_key in seen_module_identities:
                        continue
                    if enabled or not reconcile_lsx:
                        seen_module_identities.add(id_key)

                    entries.append(
                        ManifestEntry(
                            mod_uid=mid,
                            name=entry_name,
                            package_id=package_id_val,
                            folder_name=folder_name,
                            uuid=uuid_val,
                            version=version_val,
                            enabled=enabled,
                            order_index=order_idx,
                            metadata=meta,
                            metadata_error=meta.get("metadata_error") if enabled else None,
                        )
                    )

        return entries

    def check_sync_state(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> ManifestSyncStatus:
        """Determines whether on-disk manifest matches DMM active load order."""
        if not plugin.deploy_order.is_manifest_strategy:
            return ManifestSyncStatus.UNSUPPORTED

        native = plugin.uses_native_game_data() if plugin.deploy_order.native_output_file else None
        target_path = self.get_manifest_target_path(plugin, native=native)
        if not target_path or not target_path.is_file():
            return ManifestSyncStatus.MISSING_FILE

        writer = get_manifest_writer(plugin.deploy_order.strategy)
        if writer is None:
            return ManifestSyncStatus.UNSUPPORTED

        try:
            on_disk_content = target_path.read_text(encoding="utf-8")
            on_disk_items = writer.parse_content(on_disk_content)

            pending_deployments: dict[Path, None] = {}
            all_entries = self.build_manifest_entries(
                plugin,
                profile_id=profile_id,
                include_disabled=True,
                runtime_switch=RuntimeDeploymentSwitch(plugin.get_runtime_target_ids(native=native))
                if plugin.has_runtime_targets
                else None,
                pending_deployments=pending_deployments,
            )
            if pending_deployments:
                return ManifestSyncStatus.DESYNCED
            expected_content = writer.generate_content(
                all_entries, plugin, existing_content=on_disk_content
            )
            expected_items = writer.parse_content(expected_content)

            if on_disk_items == expected_items:
                return ManifestSyncStatus.SYNCED
            return ManifestSyncStatus.DESYNCED
        except Exception as e:
            logger.debug("Failed evaluating manifest sync state for %s: %s", plugin.game_id, e)
            return ManifestSyncStatus.DESYNCED

    def check_external_modification(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> bool:
        """Determines whether the on-disk manifest contains external edits or ordering."""
        if not plugin.deploy_order.is_manifest_strategy:
            return False

        target_path = self.get_manifest_target_path(plugin)
        if not target_path or not target_path.is_file():
            return False

        writer = get_manifest_writer(plugin.deploy_order.strategy)
        if writer is None:
            return False

        try:
            try:
                path_key = str(target_path.resolve())
            except OSError:
                path_key = str(target_path)

            on_disk_content = target_path.read_text(encoding="utf-8")
            on_disk_items = writer.parse_content(on_disk_content)

            if path_key in self._last_committed_items:
                last_committed = self._last_committed_items[path_key]
                if on_disk_items != last_committed:
                    return True

            all_entries = self.build_manifest_entries(
                plugin, profile_id=profile_id, include_disabled=True
            )
            pure_dmm_content = writer.generate_content(all_entries, plugin)
            pure_dmm_items = writer.parse_content(pure_dmm_content)
            return on_disk_items != pure_dmm_items
        except Exception as e:
            logger.debug("Failed checking external modification for %s: %s", plugin.game_id, e)
            return False

    def sync_manifest(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        raise_on_error: bool = False,
        generation: int | None = None,
        allow_empty: bool = False,
        return_result: bool = False,
    ) -> bool | ManifestSyncResult:
        """Writes current active load order to the on-disk manifest file."""
        self.last_error = None
        self.last_result = None

        if not plugin.deploy_order.is_manifest_strategy:
            res = ManifestSyncResult(
                success=False,
                status=ManifestSyncStatus.UNSUPPORTED,
                declined_reason="Plugin deploy order strategy is not a manifest strategy",
            )
            self.last_result = res
            if raise_on_error:
                raise ManifestSyncError(res.declined_reason or "Unsupported strategy", result=res)
            return res if return_result else False

        native = plugin.uses_native_game_data() if plugin.deploy_order.native_output_file else None
        target_path = self.get_manifest_target_path(plugin, native=native)
        if not target_path:
            res = ManifestSyncResult(
                success=False,
                status=ManifestSyncStatus.MISSING_FILE,
                declined_reason="Target manifest output file path could not be resolved",
            )
            self.last_result = res
            if raise_on_error:
                raise ManifestSyncError(res.declined_reason or "Missing target path", result=res)
            return res if return_result else False

        writer = get_manifest_writer(plugin.deploy_order.strategy)
        if writer is None:
            strat = plugin.deploy_order.strategy
            res = ManifestSyncResult(
                success=False,
                status=ManifestSyncStatus.UNSUPPORTED,
                target_path=target_path,
                declined_reason=f"No serializer writer available for strategy '{strat}'",
            )
            self.last_result = res
            if raise_on_error:
                raise ManifestSyncError(res.declined_reason or "Unsupported strategy", result=res)
            return res if return_result else False

        gen = generation if generation is not None else allocate_manifest_generation(target_path)
        domain = plugin.domain_name or plugin.game_id

        try:
            with hold_deployment_lock(domain, db=self._db), ExitStack() as writes:
                switch = (
                    RuntimeDeploymentSwitch(plugin.get_runtime_target_ids(native=native))
                    if plugin.has_runtime_targets
                    else None
                )
                pending_deployments: dict[Path, None] = {}
                all_entries = self.build_manifest_entries(
                    plugin,
                    profile_id=profile_id,
                    include_disabled=True,
                    runtime_switch=switch,
                    pending_deployments=pending_deployments,
                )

                # Check if target file exists and has content
                existing_items: list[str] = []
                if target_path.is_file():
                    existing_text = target_path.read_text(encoding="utf-8")
                    existing_items = writer.parse_content(existing_text)

                hardcoded = getattr(plugin.deploy_order, "hardcoded_masters", None) or []
                required = (getattr(plugin.deploy_order, "entry_mapping", {}) or {}).get(
                    "required_entries", []
                )
                builtins_lower = {str(b).strip().lower() for b in hardcoded + required}
                if isinstance(writer, LsxManifestWriter):
                    builtins_lower.update(LSX_CAMPAIGN_UUIDS)

                non_builtin_existing = [
                    item for item in existing_items if item.strip().lower() not in builtins_lower
                ]

                # Guard against empty discovery silently erasing an external loadout
                # When DMM has zero managed mods at all and non-builtin items exist:
                if not all_entries and non_builtin_existing and not allow_empty:
                    reason = (
                        f"Cannot synchronize manifest for '{domain}': empty discovery would "
                        f"silently erase external loadout ({len(non_builtin_existing)} "
                        f"items in {target_path})"
                    )
                    logger.warning(reason)
                    res = ManifestSyncResult(
                        success=False,
                        status=ManifestSyncStatus.EMPTY_DISCOVERY,
                        target_path=target_path,
                        declined_reason=reason,
                        external_changes_detected=True,
                    )
                    self.last_result = res
                    if raise_on_error:
                        raise ManifestSyncError(reason, result=res)
                    return res if return_result else False

                if pending_deployments and switch is not None:
                    writes.enter_context(deployment_transaction())
                    switch.move(pending_deployments, plugin)
                    all_entries = self.build_manifest_entries(
                        plugin, profile_id=profile_id, include_disabled=True
                    )

                active_entries = [e for e in all_entries if e.enabled]
                retention = getattr(plugin.deploy_order, "backup_retention", 5)
                writer.write(
                    all_entries,
                    target_path,
                    plugin,
                    retention=retention,
                    generation=gen,
                    reconcile=True,
                )

                # Determine post-write stats
                new_items: list[str] = []
                try:
                    new_text = target_path.read_text(encoding="utf-8")
                    new_items = writer.parse_content(new_text)
                except OSError as err:
                    logger.debug("Failed reading post-write items from %s: %s", target_path, err)

                unmanaged_count = sum(
                    1
                    for item in new_items
                    if item.lower() not in builtins_lower
                    and not any(e.matches_identifier(item) for e in all_entries)
                )
                ext_changes = any(
                    item.lower() not in builtins_lower
                    and not any(e.matches_identifier(item) for e in all_entries)
                    for item in existing_items
                ) or (existing_items != new_items)

                try:
                    self._last_committed_items[str(target_path.resolve())] = list(new_items)
                except OSError:
                    self._last_committed_items[str(target_path)] = list(new_items)

                res = ManifestSyncResult(
                    success=True,
                    status=ManifestSyncStatus.SYNCED,
                    target_path=target_path,
                    entries_written=len(active_entries),
                    unmanaged_preserved=unmanaged_count,
                    external_changes_detected=ext_changes,
                )
                self.last_result = res
                logger.info(
                    "Successfully synchronized %s load order manifest to %s "
                    "(active=%d, unmanaged=%d)",
                    plugin.game_id,
                    target_path,
                    len(active_entries),
                    unmanaged_count,
                )
                return res if return_result else True
        except Exception as e:
            self.last_error = e
            res = ManifestSyncResult(
                success=False,
                status=ManifestSyncStatus.DESYNCED,
                target_path=target_path,
                error=e,
                declined_reason=str(e),
            )
            self.last_result = res
            logger.error(
                "Failed synchronizing manifest for %s to %s: %s", plugin.game_id, target_path, e
            )
            if raise_on_error:
                raise
            return res if return_result else False

    def restore_manifest_backup(
        self,
        plugin: BaseGamePlugin,
        backup_path: Path,
        *,
        raise_on_error: bool = False,
        generation: int | None = None,
    ) -> bool:
        """Restores a previous backup file for this plugin's manifest target."""
        self.last_error = None
        if not plugin.deploy_order.is_manifest_strategy:
            return False

        target_path = self.get_manifest_target_path(plugin)
        if not target_path:
            return False

        writer = get_manifest_writer(plugin.deploy_order.strategy)
        if writer is None:
            return False

        domain = plugin.domain_name or plugin.game_id
        try:
            with hold_deployment_lock(domain, db=self._db):
                writer.restore_backup(target_path, backup_path, generation=generation)
                return True
        except Exception as e:
            self.last_error = e
            logger.error(
                "Failed restoring manifest backup for %s from %s: %s",
                plugin.game_id,
                backup_path,
                e,
            )
            if raise_on_error:
                raise
            return False

    def read_manifest_order(self, plugin: BaseGamePlugin) -> list[str]:
        """Reads identifiers from the on-disk manifest file in sequential order."""
        if not plugin.deploy_order.is_manifest_strategy:
            return []

        target_path = self.get_manifest_target_path(plugin)
        if not target_path or not target_path.is_file():
            return []

        writer = get_manifest_writer(plugin.deploy_order.strategy)
        if writer is None:
            return []

        try:
            content = target_path.read_text(encoding="utf-8")
            return writer.parse_content(content)
        except Exception as e:
            logger.debug("Failed reading manifest order from %s: %s", target_path, e)
            return []

    def import_from_manifest(self, plugin: BaseGamePlugin, profile_id: str | None = None) -> bool:
        """Imports externally edited manifest order into the database."""
        disk_names = self.read_manifest_order(plugin)
        if not disk_names:
            return False

        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or (
            self._deploy_order_service.get_active_profile_id(domain)
            if hasattr(self._deploy_order_service, "get_active_profile_id")
            else "default"
        )

        entries = self.build_manifest_entries(plugin, profile_id=prof_id)
        if not entries:
            return False

        matched_mod_uids: set[str] = set()
        ordered_entries: list[ManifestEntry] = []

        for name in disk_names:
            identifier = str(name)
            for entry in entries:
                if entry.mod_uid in matched_mod_uids:
                    continue
                if entry.matches_identifier(identifier):
                    ordered_entries.append(entry)
                    matched_mod_uids.add(entry.mod_uid)
                    break

        # Keep unmatched mods after
        for entry in entries:
            if entry.mod_uid not in matched_mod_uids:
                ordered_entries.append(entry)
                matched_mod_uids.add(entry.mod_uid)

        step = (
            plugin.deploy_order.step_size
            if (plugin.deploy_order.step_size and plugin.deploy_order.step_size > 0)
            else 10
        )
        new_orders: list[tuple[str, str, int, int]] = []
        for idx, entry in enumerate(ordered_entries, start=1):
            order_idx = 1000 + (idx * step)
            new_orders.append((entry.mod_uid, "BODY", idx, order_idx))

        self._db.deploy_order.set_batch_mod_orders(domain, prof_id, new_orders)
        try:
            from dunamodmanager.core.events import DeployOrderUpdated, event_bus

            event_bus.publish(DeployOrderUpdated(game_id=domain, profile_id=prof_id))
        except Exception as e:
            logger.debug("Failed publishing DeployOrderUpdated event: %s", e)

        return True
