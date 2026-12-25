"""Manifest synchronization service for tracking dirty state and writing external load orders."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_portable_path
from dunamodmanager.core.services.manifest.base import (
    ManifestEntry,
    ManifestStaleOperationError,
    ManifestSyncError,
    allocate_manifest_generation,
    capture_manifest_snapshot,
)
from dunamodmanager.core.services.manifest.factory import get_manifest_writer
from dunamodmanager.core.services.manifest.lsx_writer import LSX_CAMPAIGN_UUIDS, LsxManifestWriter
from dunamodmanager.core.services.manifest.metadata import (
    ManifestMetadataBudget,
    extract_all_mod_manifest_metadata,
    load_deployment_manifest,
)
from dunamodmanager.core.services.manifest.sync_state import (
    ManifestSyncStateStore,
    resolve_sync_state_path,
)
from dunamodmanager.core.staging import (
    RuntimeDeploymentSwitch,
    build_staging_index,
    deployment_transaction,
    get_mod_staging_dir,
)

logger = logging.getLogger(__name__)

# Resolved lazily in __init__ to break circular import with deploy_order_service -> bethesda,
# while keeping the module attribute patchable.
DeployOrderService: Any = None


class ManifestSyncStatus(StrEnum):
    """Synchronization status of active load order against on-disk manifest."""

    SYNCED = "synced"
    DESYNCED = "desynced"
    MISSING_FILE = "missing_file"
    UNSUPPORTED = "unsupported"
    EXTERNAL_CHANGES = "external_changes"
    CONFLICT = "conflict"
    UNREADABLE = "unreadable"
    INCOMPLETE_DISCOVERY = "incomplete_discovery"
    UNVERIFIED = "unverified"
    EMPTY_DISCOVERY = "empty_discovery"


class ManifestImportStatus(StrEnum):
    """Outcome classification for importing an external manifest order into SQLite."""

    IMPORTED = "imported"
    NO_CHANGES = "no_changes"
    EMPTY = "empty"
    UNREADABLE = "unreadable"
    NO_MATCHES = "no_matches"
    STALE_TARGET = "stale_target"
    UNREPRESENTABLE = "unrepresentable"
    UNSUPPORTED = "unsupported"
    ERROR = "error"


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


@dataclass(slots=True)
class ManifestImportResult:
    """Detailed result of importing an on-disk manifest order."""

    success: bool
    status: ManifestImportStatus
    imported_count: int = 0
    matched_count: int = 0
    reason: str | None = None
    target_path: Path | None = None
    error: Exception | None = None

    def __bool__(self) -> bool:
        return self.success


@dataclass(frozen=True, slots=True)
class ManifestStateReport:
    """Detailed sync inspection distinguishing local, external, conflict, and fault states."""

    status: ManifestSyncStatus
    change_kind: str
    external_changes_detected: bool = False
    incomplete_issues: tuple[str, ...] = ()
    reason: str | None = None
    error: Exception | None = None


def _is_mock_object(obj: Any) -> bool:
    return type(obj).__module__.startswith("unittest.mock")


def _extract_profile_id_from_row(row: Any) -> str | None:
    """Extract profile_id safely from dict, sqlite3.Row, or string values."""
    if row is None or _is_mock_object(row):
        return None
    if isinstance(row, Mapping):
        val = row.get("profile_id")
        if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
            return str(val)
        return None
    if isinstance(row, sqlite3.Row):
        if "profile_id" in row.keys():
            val = row["profile_id"]
            if isinstance(val, (str, int)) and not isinstance(val, bool) and str(val):
                return str(val)
        return None
    if isinstance(row, str) and row:
        return row
    return None


def _entry_identity_key(entry: ManifestEntry) -> str:
    """Return a stable normalized identity string representing a managed entry."""
    if entry.uuid:
        return entry.uuid.strip().lower()
    if entry.package_id:
        return entry.package_id.strip().lower()
    if entry.folder_name:
        return entry.folder_name.strip().lower()
    return entry.mod_uid.strip().lower()


def _tier_rank(tier: str) -> int:
    t = tier.upper()
    if t == "HEAD":
        return 0
    if t == "TAIL":
        return 2
    return 1


def _default_tier_base(tier: str) -> int:
    t = tier.upper()
    if t == "HEAD":
        return 100
    if t == "TAIL":
        return 9000
    return 1000


class ManifestSyncService:
    """Manages comparison and synchronization with external manifest files."""

    def __init__(self, db: Any, deploy_order_service: Any = None) -> None:
        self._db = db
        deploy_order_cls = DeployOrderService
        if deploy_order_cls is None:
            from dunamodmanager.core.services.deploy_order_service import (
                DeployOrderService as _DeployOrderService,
            )

            deploy_order_cls = _DeployOrderService
        if isinstance(deploy_order_cls, type) and isinstance(
            deploy_order_service, deploy_order_cls
        ):
            self._deploy_order_service = deploy_order_service
        elif deploy_order_service is not None and hasattr(deploy_order_service, "get_ordered_mods"):
            self._deploy_order_service = deploy_order_service
        elif (
            deploy_order_service is not None
            and hasattr(deploy_order_service, "deploy_order_service")
            and isinstance(getattr(deploy_order_service, "deploy_order_service"), deploy_order_cls)
        ):
            self._deploy_order_service = deploy_order_service.deploy_order_service
        else:
            self._deploy_order_service = deploy_order_cls(db=db, manager=deploy_order_service)
        self.last_error: Exception | None = None
        self.last_result: ManifestSyncResult | None = None
        self.last_import_result: ManifestImportResult | None = None
        self._last_committed_items: dict[str, list[str]] = {}
        self._state_store = ManifestSyncStateStore(resolve_sync_state_path(db))

    def resolve_active_profile_id(self, domain: str, profile_id: str | None = None) -> str:
        """Public helper returning the active profile ID using keyed row access."""
        return self._resolve_profile_id(domain, profile_id)

    def _resolve_profile_id(self, domain: str, profile_id: str | None = None) -> str:
        """Resolve the active profile ID using keyed sqlite3.Row/dict access."""
        if profile_id:
            return str(profile_id)
        for attr in ("profiles", "profile"):
            repo = getattr(self._db, attr, None)
            if repo is None or _is_mock_object(repo) or not hasattr(repo, "get_active_profile"):
                continue
            try:
                resolved = _extract_profile_id_from_row(repo.get_active_profile(domain))
                if resolved:
                    return resolved
            except Exception as err:
                logger.debug(
                    "Failed resolving active profile via db.%s for %s: %s", attr, domain, err
                )
        if hasattr(self._deploy_order_service, "get_active_profile_id"):
            try:
                resolved = self._deploy_order_service.get_active_profile_id(domain)
                if (
                    isinstance(resolved, (str, int))
                    and not isinstance(resolved, bool)
                    and str(resolved)
                ):
                    return str(resolved)
            except Exception as err:
                logger.debug(
                    "Failed resolving active profile via deploy_order_service for %s: %s",
                    domain,
                    err,
                )
        return "default"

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

    def _collect_builtins_lower(self, plugin: BaseGamePlugin, writer: Any) -> set[str]:
        hardcoded = getattr(plugin.deploy_order, "hardcoded_masters", None) or []
        required = (getattr(plugin.deploy_order, "entry_mapping", {}) or {}).get(
            "required_entries", []
        )
        builtins_lower = {str(b).strip().lower() for b in hardcoded + required if str(b).strip()}
        if isinstance(writer, LsxManifestWriter):
            builtins_lower.update(LSX_CAMPAIGN_UUIDS)
        return builtins_lower

    def _target_cache_key(self, target_path: Path) -> str:
        try:
            return str(target_path.resolve(strict=False))
        except OSError, ValueError:
            return str(target_path)

    def _has_other_enabled_provider(
        self,
        *,
        dest_path: Path,
        current_dir: Path,
        target_root_id: str,
        rel_path: str,
        st_index: Any,
        enabled_mod_uids: set[str],
        metadata_budget: ManifestMetadataBudget,
    ) -> bool:
        """Return True when another enabled staged component physically provides dest_path."""
        rel_fold = rel_path.casefold()
        for other_uid, other_dirs in st_index.mod_uid_dirs.items():
            if other_uid not in enabled_mod_uids:
                continue
            for other_dir in other_dirs:
                if other_dir == current_dir or not other_dir.is_dir() or other_dir.is_symlink():
                    continue
                other_manifest = load_deployment_manifest(other_dir, metadata_budget)
                if not other_manifest or not other_manifest.deployed_files:
                    continue
                for other_rec in other_manifest.deployed_files:
                    if other_rec.strategy == "superseded":
                        continue
                    if (other_rec.target_root or "game_root") != target_root_id:
                        continue
                    if other_rec.rel_path.casefold() != rel_fold:
                        continue
                    other_src_rel = other_rec.source_rel_path or other_rec.rel_path
                    other_src = other_dir / other_src_rel
                    if not other_src.exists():
                        cand_name = other_dir / Path(other_rec.rel_path).name
                        if cand_name.exists():
                            other_src = cand_name
                    if other_src.exists() and self._is_physical_winner(other_src, dest_path):
                        return True
        return False

    def build_manifest_entries(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        include_disabled: bool = False,
        runtime_switch: RuntimeDeploymentSwitch | None = None,
        pending_deployments: dict[Path, None] | None = None,
        incomplete_issues: list[str] | None = None,
    ) -> list[ManifestEntry]:
        """Builds ordered ManifestEntry models from active (and optionally disabled)
        mods in the profile.
        """
        domain = plugin.domain_name or plugin.game_id
        prof_id = self._resolve_profile_id(domain, profile_id)

        read_larian_paks = plugin.deploy_order.strategy == "lsx_manifest"
        reconcile_lsx = read_larian_paks and include_disabled
        if include_disabled:
            ordered_mods = self._deploy_order_service.get_ordered_mods(
                domain, profile_id=prof_id, populate_missing=True, include_disabled=True
            )
        else:
            ordered_mods = self._deploy_order_service.get_ordered_mods(
                domain, profile_id=prof_id, populate_missing=True
            )

        st_index = build_staging_index(domain)
        if incomplete_issues is not None and hasattr(
            self._deploy_order_service, "find_missing_staging_enabled_mods"
        ):
            try:
                missing_staged = self._deploy_order_service.find_missing_staging_enabled_mods(
                    domain, profile_id=prof_id, staging_index=st_index
                )
                if isinstance(missing_staged, list):
                    for item in missing_staged:
                        title = item.get("title") or item.get("mod_uid") or "unknown"
                        incomplete_issues.append(
                            f"Missing staging directory for enabled mod '{title}'"
                        )
            except Exception as err:
                logger.debug("Failed checking missing staging dirs for %s: %s", domain, err)

        entries: list[ManifestEntry] = []
        seen_module_identities: set[str] = set()
        metadata_budget = ManifestMetadataBudget()
        target_roots = plugin.resolve_target_roots(read_only=True) if plugin.target_roots else {}
        enabled_mod_uids = {
            str(m.get("mod_uid", ""))
            for m in ordered_mods
            if m.get("mod_uid") and bool(m.get("enabled", m.get("is_enabled", True)))
        }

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
            if include_disabled:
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
                needs_runtime_move = False
                if manifest and manifest.deployed_files:
                    if (
                        enabled
                        and runtime_switch is not None
                        and runtime_switch.needs_move(plugin, manifest)
                    ):
                        needs_runtime_move = True
                        if pending_deployments is not None:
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
                    missing_for_dir: list[str] = []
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
                        dest_present = dest_path.is_symlink() or dest_path.exists()
                        src_present = src_path.exists()
                        if dest_present and src_present:
                            if not self._is_physical_winner(src_path, dest_path):
                                if self._has_other_enabled_provider(
                                    dest_path=dest_path,
                                    current_dir=st_dir,
                                    target_root_id=rec.target_root or "game_root",
                                    rel_path=rec.rel_path,
                                    st_index=st_index,
                                    enabled_mod_uids=enabled_mod_uids,
                                    metadata_budget=metadata_budget,
                                ):
                                    is_superseded_on_disk = True
                                    break
                                if incomplete_issues is not None:
                                    missing_for_dir.append(
                                        f"Externally modified file '{rec.rel_path}' does not "
                                        f"match enabled mod '{raw_title}'"
                                    )
                        elif incomplete_issues is not None and not needs_runtime_move:
                            if src_present and not dest_present:
                                missing_for_dir.append(
                                    f"Missing deployed file '{rec.rel_path}' "
                                    f"for enabled mod '{raw_title}'"
                                )
                            elif not src_present:
                                missing_for_dir.append(
                                    f"Missing staged file '{src_rel}' for enabled mod '{raw_title}'"
                                )
                    if is_superseded_on_disk:
                        continue
                    if incomplete_issues is not None and missing_for_dir:
                        incomplete_issues.extend(missing_for_dir)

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

    def _classify_against_baseline(
        self,
        *,
        target_path: Path,
        domain: str,
        profile_id: str,
        disk_sha256: str,
        on_disk_items: list[str],
        pure_managed_items: list[str],
        active_entries: list[ManifestEntry],
        pending_deployments: bool,
    ) -> tuple[str, ManifestSyncStatus, bool]:
        """Classify sync state into clean, local_change, external_change, or conflict."""
        current_uids = [e.mod_uid for e in active_entries]
        baseline = self._state_store.get_baseline(target_path, domain, profile_id)
        last_write = self._state_store.get_last_target_write(target_path)

        if baseline is not None:
            local_changed = (
                pending_deployments
                or pure_managed_items != list(baseline.managed_items)
                or current_uids != list(baseline.managed_uids)
            )
            disk_matches_baseline = disk_sha256 == baseline.content_sha256
            if disk_matches_baseline:
                if local_changed:
                    return ("local_change", ManifestSyncStatus.DESYNCED, False)
                return ("clean", ManifestSyncStatus.SYNCED, False)

            if (
                last_write is not None
                and disk_sha256 == last_write.content_sha256
                and (last_write.profile_id != profile_id or last_write.domain != domain)
            ):
                return ("local_change", ManifestSyncStatus.DESYNCED, False)

            if local_changed:
                return ("conflict", ManifestSyncStatus.CONFLICT, True)
            return ("external_change", ManifestSyncStatus.EXTERNAL_CHANGES, True)

        if (
            last_write is not None
            and disk_sha256 == last_write.content_sha256
            and (last_write.profile_id != profile_id or last_write.domain != domain)
        ):
            return ("local_change", ManifestSyncStatus.DESYNCED, False)

        # Fallback when no persisted baseline exists yet: check in-memory commit cache too.
        path_key = self._target_cache_key(target_path)
        if path_key in self._last_committed_items:
            if on_disk_items != self._last_committed_items[path_key]:
                return ("external_change", ManifestSyncStatus.EXTERNAL_CHANGES, True)

        if on_disk_items != pure_managed_items:
            return ("external_change", ManifestSyncStatus.EXTERNAL_CHANGES, True)
        if pending_deployments:
            return ("local_change", ManifestSyncStatus.DESYNCED, False)
        return ("clean", ManifestSyncStatus.SYNCED, False)

    def inspect_sync_state(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> ManifestStateReport:
        """Inspect manifest state, distinguishing local, external, conflict, and fault states."""
        if not plugin.deploy_order.is_manifest_strategy:
            return ManifestStateReport(
                status=ManifestSyncStatus.UNSUPPORTED,
                change_kind="unsupported",
                reason="Plugin deploy order strategy is not a manifest strategy",
            )

        domain = plugin.domain_name or plugin.game_id
        prof_id = self._resolve_profile_id(domain, profile_id)
        native = plugin.uses_native_game_data() if plugin.deploy_order.native_output_file else None
        target_path = self.get_manifest_target_path(plugin, native=native)
        if not target_path:
            return ManifestStateReport(
                status=ManifestSyncStatus.MISSING_FILE,
                change_kind="missing_file",
                reason="Target manifest output file path could not be resolved",
            )

        writer = get_manifest_writer(plugin.deploy_order.strategy, plugin=plugin)
        if writer is None:
            strat = plugin.deploy_order.strategy
            return ManifestStateReport(
                status=ManifestSyncStatus.UNSUPPORTED,
                change_kind="unsupported",
                reason=f"No serializer writer available for strategy '{strat}'",
            )

        try:
            on_disk_content, disk_rev = capture_manifest_snapshot(target_path)
        except (OSError, UnicodeDecodeError, ManifestStaleOperationError) as err:
            logger.warning("Failed reading manifest target %s: %s", target_path, err)
            return ManifestStateReport(
                status=ManifestSyncStatus.UNREADABLE,
                change_kind="unreadable",
                reason=f"Could not read manifest file '{target_path}': {err}",
                error=err,
            )

        if not disk_rev.exists or on_disk_content is None:
            return ManifestStateReport(
                status=ManifestSyncStatus.MISSING_FILE,
                change_kind="missing_file",
                reason=f"Manifest file does not exist at '{target_path}'",
            )

        try:
            incomplete_issues: list[str] = []
            pending_deployments: dict[Path, None] = {}
            all_entries = self.build_manifest_entries(
                plugin,
                profile_id=prof_id,
                include_disabled=True,
                runtime_switch=RuntimeDeploymentSwitch(plugin.get_runtime_target_ids(native=native))
                if plugin.has_runtime_targets
                else None,
                pending_deployments=pending_deployments,
                incomplete_issues=incomplete_issues,
            )
            if incomplete_issues:
                unique_issues = tuple(dict.fromkeys(incomplete_issues))
                return ManifestStateReport(
                    status=ManifestSyncStatus.INCOMPLETE_DISCOVERY,
                    change_kind="incomplete_discovery",
                    incomplete_issues=unique_issues,
                    reason="; ".join(unique_issues[:3]),
                )

            active_entries = [e for e in all_entries if e.enabled]
            on_disk_items = writer.parse_content(on_disk_content, plugin=plugin)
            pure_content = writer.generate_content(all_entries, plugin)
            pure_managed_items = writer.parse_content(pure_content, plugin=plugin)

            change_kind, status, ext_detected = self._classify_against_baseline(
                target_path=target_path,
                domain=domain,
                profile_id=prof_id,
                disk_sha256=disk_rev.sha256,
                on_disk_items=on_disk_items,
                pure_managed_items=pure_managed_items,
                active_entries=active_entries,
                pending_deployments=bool(pending_deployments),
            )

            if status == ManifestSyncStatus.SYNCED:
                return ManifestStateReport(status=status, change_kind=change_kind)

            if status == ManifestSyncStatus.DESYNCED:
                return ManifestStateReport(
                    status=status,
                    change_kind=change_kind,
                    reason="Local load order differs from the last synchronized manifest",
                )

            # Check if reconciled output already matches disk when there is no baseline yet.
            if (
                status == ManifestSyncStatus.EXTERNAL_CHANGES
                and self._state_store.get_baseline(target_path, domain, prof_id) is None
            ):
                reconciled_content = writer.generate_content(
                    all_entries, plugin, existing_content=on_disk_content
                )
                reconciled_items = writer.parse_content(reconciled_content, plugin=plugin)
                if on_disk_items == reconciled_items:
                    return ManifestStateReport(
                        status=ManifestSyncStatus.EXTERNAL_CHANGES,
                        change_kind="external_change",
                        external_changes_detected=True,
                        reason="Manifest contains unmanaged entries or external formatting",
                    )

            return ManifestStateReport(
                status=status,
                change_kind=change_kind,
                external_changes_detected=ext_detected,
                reason="On-disk manifest was modified outside the manager",
            )
        except Exception as e:
            logger.debug("Failed evaluating manifest sync state for %s: %s", plugin.game_id, e)
            return ManifestStateReport(
                status=ManifestSyncStatus.DESYNCED,
                change_kind="desynced",
                reason=str(e),
                error=e,
            )

    def check_sync_state(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> ManifestSyncStatus:
        """Determines whether on-disk manifest matches DMM active load order."""
        return self.inspect_sync_state(plugin, profile_id=profile_id).status

    def check_external_modification(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> bool:
        """Determines whether the on-disk manifest contains external edits or ordering."""
        report = self.inspect_sync_state(plugin, profile_id=profile_id)
        if report.status == ManifestSyncStatus.UNREADABLE:
            return False
        return report.external_changes_detected

    def sync_manifest(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        raise_on_error: bool = False,
        generation: int | None = None,
        allow_empty: bool = False,
        preserve_external: bool = False,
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

        writer = get_manifest_writer(plugin.deploy_order.strategy, plugin=plugin)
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
        prof_id = self._resolve_profile_id(domain, profile_id)

        try:
            with hold_deployment_lock(domain, db=self._db), ExitStack() as writes:
                switch = (
                    RuntimeDeploymentSwitch(plugin.get_runtime_target_ids(native=native))
                    if plugin.has_runtime_targets
                    else None
                )
                incomplete_issues: list[str] = []
                pending_deployments: dict[Path, None] = {}
                all_entries = self.build_manifest_entries(
                    plugin,
                    profile_id=prof_id,
                    include_disabled=True,
                    runtime_switch=switch,
                    pending_deployments=pending_deployments,
                    incomplete_issues=incomplete_issues,
                )

                if incomplete_issues:
                    unique_issues = list(dict.fromkeys(incomplete_issues))
                    reason = (
                        f"Cannot synchronize manifest for '{domain}': incomplete mod discovery "
                        f"({'; '.join(unique_issues[:3])})"
                    )
                    logger.warning(reason)
                    res = ManifestSyncResult(
                        success=False,
                        status=ManifestSyncStatus.INCOMPLETE_DISCOVERY,
                        target_path=target_path,
                        declined_reason=reason,
                    )
                    self.last_result = res
                    if raise_on_error:
                        raise ManifestSyncError(reason, result=res)
                    return res if return_result else False

                existing_text, baseline_rev = capture_manifest_snapshot(target_path)
                existing_items: list[str] = (
                    writer.parse_content(existing_text, plugin=plugin)
                    if existing_text is not None
                    else []
                )

                builtins_lower = self._collect_builtins_lower(plugin, writer)
                non_builtin_existing = [
                    item for item in existing_items if item.strip().lower() not in builtins_lower
                ]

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

                active_entries = [e for e in all_entries if e.enabled]
                pure_content = writer.generate_content(all_entries, plugin)
                pure_managed_items = writer.parse_content(pure_content, plugin=plugin)

                use_preserve_external = False
                if preserve_external and existing_text is not None and baseline_rev.exists:
                    _change_kind, state_status, ext_detected = self._classify_against_baseline(
                        target_path=target_path,
                        domain=domain,
                        profile_id=prof_id,
                        disk_sha256=baseline_rev.sha256,
                        on_disk_items=existing_items,
                        pure_managed_items=pure_managed_items,
                        active_entries=active_entries,
                        pending_deployments=bool(pending_deployments),
                    )
                    if ext_detected:
                        candidate_content = writer.generate_content(
                            all_entries,
                            plugin,
                            existing_content=existing_text,
                            preserve_external_order=True,
                        )
                        candidate_items = writer.parse_content(candidate_content, plugin=plugin)
                        if candidate_items == existing_items:
                            reason = (
                                f"Preserving external edits in '{target_path}' "
                                "instead of overwriting automatically"
                            )
                            logger.warning(reason)
                            res = ManifestSyncResult(
                                success=False,
                                status=state_status,
                                target_path=target_path,
                                external_changes_detected=True,
                                declined_reason=reason,
                            )
                            self.last_result = res
                            return res if return_result else False
                        use_preserve_external = True

                if pending_deployments and switch is not None:
                    writes.enter_context(deployment_transaction())
                    switch.move(pending_deployments, plugin)
                    post_move_issues: list[str] = []
                    all_entries = self.build_manifest_entries(
                        plugin,
                        profile_id=prof_id,
                        include_disabled=True,
                        incomplete_issues=post_move_issues,
                    )
                    if post_move_issues:
                        reason = (
                            f"Cannot synchronize manifest for '{domain}': incomplete mod discovery "
                            f"after runtime switch ({'; '.join(dict.fromkeys(post_move_issues))})"
                        )
                        res = ManifestSyncResult(
                            success=False,
                            status=ManifestSyncStatus.INCOMPLETE_DISCOVERY,
                            target_path=target_path,
                            declined_reason=reason,
                        )
                        self.last_result = res
                        if raise_on_error:
                            raise ManifestSyncError(reason, result=res)
                        return res if return_result else False
                    active_entries = [e for e in all_entries if e.enabled]
                    pure_content = writer.generate_content(all_entries, plugin)
                    pure_managed_items = writer.parse_content(pure_content, plugin=plugin)

                retention = getattr(plugin.deploy_order, "backup_retention", 5)
                receipt = writer.write_checked(
                    all_entries,
                    target_path,
                    plugin,
                    retention=retention,
                    generation=gen,
                    reconcile=True,
                    expected_revision=baseline_rev,
                    preserve_external_order=use_preserve_external,
                )
                expected_items = writer.parse_content(receipt.content, plugin=plugin)

                # Post-write readback verification before recording baseline or claiming synced.
                try:
                    readback_text = target_path.read_text(encoding="utf-8")
                except (OSError, UnicodeDecodeError) as read_err:
                    reason = (
                        f"Manifest was published to {target_path}, but post-write "
                        f"verification failed: {read_err}"
                    )
                    logger.warning(reason)
                    self.last_error = read_err
                    res = ManifestSyncResult(
                        success=False,
                        status=ManifestSyncStatus.UNVERIFIED,
                        target_path=target_path,
                        entries_written=len(active_entries),
                        external_changes_detected=False,
                        declined_reason=reason,
                        error=read_err,
                    )
                    self.last_result = res
                    if raise_on_error:
                        raise ManifestSyncError(reason, result=res) from read_err
                    return res if return_result else False

                readback_items = writer.parse_content(readback_text, plugin=plugin)
                readback_sha = hashlib.sha256(readback_text.encode("utf-8")).hexdigest()
                if readback_text != receipt.content or readback_items != expected_items:
                    reason = (
                        f"Manifest was published to {target_path}, but readback content "
                        "diverged from intended output"
                    )
                    logger.warning(reason)
                    res = ManifestSyncResult(
                        success=False,
                        status=ManifestSyncStatus.UNVERIFIED,
                        target_path=target_path,
                        entries_written=len(active_entries),
                        external_changes_detected=True,
                        declined_reason=reason,
                    )
                    self.last_result = res
                    if raise_on_error:
                        raise ManifestSyncError(reason, result=res)
                    return res if return_result else False

                unmanaged_count = sum(
                    1
                    for item in readback_items
                    if item.lower() not in builtins_lower
                    and not any(e.matches_identifier(item) for e in all_entries)
                )
                ext_changes = (
                    use_preserve_external
                    or any(
                        item.lower() not in builtins_lower
                        and not any(e.matches_identifier(item) for e in all_entries)
                        for item in existing_items
                    )
                    or (existing_items != readback_items)
                )

                if use_preserve_external:
                    self._state_store.record_target_write_only(
                        target_path,
                        domain,
                        prof_id,
                        content_sha256=readback_sha,
                        disk_items=readback_items,
                    )
                    status_out = ManifestSyncStatus.EXTERNAL_CHANGES
                else:
                    self._state_store.record_agreed(
                        target_path,
                        domain,
                        prof_id,
                        content_sha256=readback_sha,
                        disk_items=readback_items,
                        managed_items=pure_managed_items,
                        managed_uids=[e.mod_uid for e in active_entries],
                    )
                    self._last_committed_items[self._target_cache_key(target_path)] = list(
                        readback_items
                    )
                    status_out = ManifestSyncStatus.SYNCED

                res = ManifestSyncResult(
                    success=True,
                    status=status_out,
                    target_path=target_path,
                    entries_written=len(active_entries),
                    unmanaged_preserved=unmanaged_count,
                    external_changes_detected=ext_changes,
                )
                self.last_result = res
                logger.info(
                    "Successfully synchronized %s load order manifest to %s "
                    "(active=%d, unmanaged=%d, status=%s)",
                    plugin.game_id,
                    target_path,
                    len(active_entries),
                    unmanaged_count,
                    status_out,
                )
                return res if return_result else True
        except ManifestStaleOperationError as conflict_err:
            self.last_error = conflict_err
            res = ManifestSyncResult(
                success=False,
                status=ManifestSyncStatus.CONFLICT,
                target_path=target_path,
                external_changes_detected=True,
                error=conflict_err,
                declined_reason=str(conflict_err),
            )
            self.last_result = res
            logger.error(
                "Manifest synchronization conflict for %s at %s: %s",
                plugin.game_id,
                target_path,
                conflict_err,
            )
            if raise_on_error:
                raise
            return res if return_result else False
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

        writer = get_manifest_writer(plugin.deploy_order.strategy, plugin=plugin)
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

        writer = get_manifest_writer(plugin.deploy_order.strategy, plugin=plugin)
        if writer is None:
            return []

        try:
            content = target_path.read_text(encoding="utf-8")
            return writer.parse_content(content, plugin=plugin)
        except Exception as e:
            logger.debug("Failed reading manifest order from %s: %s", target_path, e)
            return []

    def _compute_import_order_updates(
        self,
        *,
        domain: str,
        prof_id: str,
        current_entries: list[ManifestEntry],
        matched_uid_order: list[str],
        step: int,
    ) -> list[tuple[str, str, int, int]]:
        """Compute minimal DB order updates preserving unaffected tiers and priorities."""
        matched_set = set(matched_uid_order)
        current_uid_order = list(
            dict.fromkeys(e.mod_uid for e in current_entries if e.mod_uid in matched_set)
        )
        if current_uid_order == matched_uid_order:
            return []

        existing_rows: dict[str, tuple[str, int, int]] = {}
        try:
            deploy_repo = getattr(self._db, "deploy_order", None)
            if deploy_repo is not None and hasattr(deploy_repo, "get_ordered_mods"):
                raw_rows = deploy_repo.get_ordered_mods(domain, prof_id)
                if isinstance(raw_rows, (list, tuple)):
                    for row in raw_rows:
                        if isinstance(row, (Mapping, sqlite3.Row)):
                            mid = str(row["mod_uid"])
                            tier = str(row["tier"] or "BODY")
                            t_idx = int(row["tier_index"] or 0)
                            o_idx = int(row["order_index"] or 0)
                            existing_rows[mid] = (tier, t_idx, o_idx)
        except Exception as err:
            logger.debug("Failed reading existing deploy order rows for import: %s", err)

        n = len(matched_uid_order)
        prefix = 0
        while prefix < n and current_uid_order[prefix] == matched_uid_order[prefix]:
            prefix += 1
        suffix = 0
        while (
            suffix < (n - prefix)
            and current_uid_order[n - 1 - suffix] == matched_uid_order[n - 1 - suffix]
        ):
            suffix += 1

        mid_uids = matched_uid_order[prefix : n - suffix]
        mid_prev_uids = current_uid_order[prefix : n - suffix]

        # If every displaced mod already shares the same tier, reuse those exact slots.
        mid_prev_rows = [existing_rows[u] for u in mid_prev_uids if u in existing_rows]
        if len(mid_prev_rows) == len(mid_uids) and len({r[0] for r in mid_prev_rows}) == 1:
            sorted_slots = sorted(mid_prev_rows, key=lambda r: (r[2], r[1]))
            return [
                (uid, slot[0], slot[1], slot[2])
                for uid, slot in zip(mid_uids, sorted_slots, strict=True)
            ]

        prefix_last = existing_rows.get(matched_uid_order[prefix - 1]) if prefix > 0 else None
        suffix_first = existing_rows.get(matched_uid_order[n - suffix]) if suffix > 0 else None

        if suffix_first is not None and _tier_rank(suffix_first[0]) == 0:
            target_tier = "HEAD"
        elif prefix_last is not None and _tier_rank(prefix_last[0]) == 2:
            target_tier = "TAIL"
        else:
            target_tier = "BODY"

        base_order = _default_tier_base(target_tier)
        if prefix_last is not None and prefix_last[0].upper() == target_tier:
            base_order = max(base_order, prefix_last[2])

        # Ensure updated indices sit cleanly before any preserved item in the same tier.
        effective_step = step
        if suffix_first is not None and suffix_first[0].upper() == target_tier:
            gap = suffix_first[2] - base_order
            needed = len(mid_uids) + 1
            if gap > needed:
                effective_step = max(1, min(step, gap // needed))
            else:
                # Re-index through the full affected sequence so ordering round-trips.
                return [
                    (uid, target_tier, idx, _default_tier_base(target_tier) + idx * step)
                    for idx, uid in enumerate(matched_uid_order, start=1)
                ]

        return [
            (uid, target_tier, idx, base_order + idx * effective_step)
            for idx, uid in enumerate(mid_uids, start=1)
        ]

    def import_from_manifest(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        return_result: bool = False,
    ) -> bool | ManifestImportResult:
        """Imports externally edited manifest order into the database with validation."""

        def _finish(res: ManifestImportResult) -> bool | ManifestImportResult:
            self.last_import_result = res
            if res.error is not None:
                self.last_error = res.error
            return res if return_result else res.success

        if not plugin.deploy_order.is_manifest_strategy:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.UNSUPPORTED,
                    reason="Plugin deploy order strategy is not a manifest strategy",
                )
            )

        target_path = self.get_manifest_target_path(plugin)
        if not target_path:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.UNREADABLE,
                    reason="Target manifest output file path could not be resolved",
                )
            )

        writer = get_manifest_writer(plugin.deploy_order.strategy, plugin=plugin)
        if writer is None:
            strat = plugin.deploy_order.strategy
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.UNSUPPORTED,
                    target_path=target_path,
                    reason=f"No serializer writer available for strategy '{strat}'",
                )
            )

        try:
            existing_text, baseline_rev = capture_manifest_snapshot(target_path)
        except (OSError, UnicodeDecodeError, ManifestStaleOperationError) as err:
            logger.warning("Failed reading manifest for import from %s: %s", target_path, err)
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.UNREADABLE,
                    target_path=target_path,
                    reason=f"Could not read manifest file: {err}",
                    error=err,
                )
            )

        if not baseline_rev.exists or existing_text is None or not existing_text.strip():
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.EMPTY,
                    target_path=target_path,
                    reason="Manifest file is empty or missing",
                )
            )

        disk_names = writer.parse_content(existing_text, plugin=plugin)
        if not disk_names:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.EMPTY,
                    target_path=target_path,
                    reason="Manifest file contains no readable load-order entries",
                )
            )

        domain = plugin.domain_name or plugin.game_id
        prof_id = self._resolve_profile_id(domain, profile_id)
        entries = self.build_manifest_entries(plugin, profile_id=prof_id)
        if not entries:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.NO_MATCHES,
                    target_path=target_path,
                    reason="No active managed mods available to match against manifest",
                )
            )

        builtins_lower = self._collect_builtins_lower(plugin, writer)
        matched_mod_uids: set[str] = set()
        matched_uid_order: list[str] = []

        for name in disk_names:
            identifier = str(name)
            if identifier.strip().lower() in builtins_lower:
                continue
            for entry in entries:
                if entry.mod_uid in matched_mod_uids:
                    continue
                if entry.matches_identifier(identifier):
                    matched_mod_uids.add(entry.mod_uid)
                    matched_uid_order.append(entry.mod_uid)
                    break

        if not matched_uid_order:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.NO_MATCHES,
                    matched_count=0,
                    target_path=target_path,
                    reason="No entries in the manifest matched any active managed mod",
                )
            )

        # Build full proposed entry sequence (matched in disk order, unmatched preserving order).
        entries_by_uid: dict[str, list[ManifestEntry]] = {}
        for entry in entries:
            entries_by_uid.setdefault(entry.mod_uid, []).append(entry)

        proposed_entries: list[ManifestEntry] = []
        for uid in matched_uid_order:
            proposed_entries.extend(entries_by_uid.get(uid, []))
        for entry in entries:
            if entry.mod_uid not in matched_mod_uids:
                proposed_entries.append(entry)

        # Validate LSX round-trip representability before committing any database change.
        if isinstance(writer, LsxManifestWriter):
            try:
                regenerated_text = writer.generate_content(
                    proposed_entries, plugin, existing_content=existing_text
                )
                regenerated_items = writer.parse_content(regenerated_text, plugin=plugin)
            except Exception as err:
                logger.warning("LSX representability check failed for %s: %s", target_path, err)
                return _finish(
                    ManifestImportResult(
                        success=False,
                        status=ManifestImportStatus.UNREPRESENTABLE,
                        matched_count=len(matched_uid_order),
                        target_path=target_path,
                        reason=f"Cannot validate LSX module ordering: {err}",
                        error=err,
                    )
                )
            actual_managed = [
                item.lower()
                for item in disk_names
                if item.lower() not in builtins_lower
                and any(e.matches_identifier(item) for e in entries)
            ]
            regen_managed = [
                item.lower()
                for item in regenerated_items
                if item.lower() not in builtins_lower
                and any(e.matches_identifier(item) for e in entries)
            ]
            if actual_managed != regen_managed:
                return _finish(
                    ManifestImportResult(
                        success=False,
                        status=ManifestImportStatus.UNREPRESENTABLE,
                        matched_count=len(matched_uid_order),
                        target_path=target_path,
                        reason=(
                            "Manifest interleaves modules from the same mod, which cannot be "
                            "represented by parent-level load ordering"
                        ),
                    )
                )

        step = (
            plugin.deploy_order.step_size
            if (plugin.deploy_order.step_size and plugin.deploy_order.step_size > 0)
            else 10
        )
        new_orders = self._compute_import_order_updates(
            domain=domain,
            prof_id=prof_id,
            current_entries=entries,
            matched_uid_order=matched_uid_order,
            step=step,
        )
        if not new_orders:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.NO_CHANGES,
                    matched_count=len(matched_uid_order),
                    target_path=target_path,
                    reason="Managed mod order in the manifest already matches the saved order",
                )
            )

        # Re-verify target revision immediately before committing imported order to SQLite.
        try:
            _check_text, current_rev = capture_manifest_snapshot(target_path)
        except (OSError, UnicodeDecodeError, ManifestStaleOperationError) as err:
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.STALE_TARGET,
                    matched_count=len(matched_uid_order),
                    target_path=target_path,
                    reason=f"Manifest file changed or became unreadable during import: {err}",
                    error=err,
                )
            )
        if not baseline_rev.matches(current_rev):
            return _finish(
                ManifestImportResult(
                    success=False,
                    status=ManifestImportStatus.STALE_TARGET,
                    matched_count=len(matched_uid_order),
                    target_path=target_path,
                    reason="Manifest file changed on disk while preparing import",
                )
            )

        self._db.deploy_order.set_batch_mod_orders(domain, prof_id, new_orders)

        # Persist the newly agreed baseline for this profile and target.
        try:
            pure_content = writer.generate_content(proposed_entries, plugin)
            pure_managed_items = writer.parse_content(pure_content, plugin=plugin)
            self._state_store.record_agreed(
                target_path,
                domain,
                prof_id,
                content_sha256=current_rev.sha256,
                disk_items=disk_names,
                managed_items=pure_managed_items,
                managed_uids=[e.mod_uid for e in proposed_entries],
            )
            self._last_committed_items[self._target_cache_key(target_path)] = list(disk_names)
        except Exception as err:
            logger.debug("Failed recording post-import manifest baseline: %s", err)

        try:
            from dunamodmanager.core.events import DeployOrderUpdated, event_bus

            event_bus.publish(DeployOrderUpdated(game_id=domain, profile_id=prof_id))
        except Exception as e:
            logger.debug("Failed publishing DeployOrderUpdated event: %s", e)

        return _finish(
            ManifestImportResult(
                success=True,
                status=ManifestImportStatus.IMPORTED,
                imported_count=len(new_orders),
                matched_count=len(matched_uid_order),
                target_path=target_path,
            )
        )
