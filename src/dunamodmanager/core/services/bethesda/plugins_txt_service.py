"""Bethesda plugins.txt and loadorder.txt synchronization service."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import CancelledError
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.config import config
from dunamodmanager.core.deployment_lock import resolve_deployment_lock
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest
from dunamodmanager.core.plugins.paths import find_proton_prefix, resolve_portable_path
from dunamodmanager.core.services.bethesda.header_parser import BethesdaHeaderParser
from dunamodmanager.core.services.bethesda.models import (
    BethesdaLoadOrderState,
    BethesdaPluginHeader,
    LoadOrderDependencyConfirmation,
    LoadOrderValidationError,
    LoadOrderValidationReport,
)
from dunamodmanager.core.staging import build_staging_index, get_mod_staging_dir
from dunamodmanager.core.utils.atomic_io import (
    atomic_write_text,
    fsync_directory,
    restore_file_backups,
    rotate_file_backups,
    snapshot_file_backups,
)
from dunamodmanager.core.utils.fs import atomic_write_bytes

if TYPE_CHECKING:
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

logger = logging.getLogger(__name__)


@dataclass
class _ListFilePlan:
    path: Path
    content: str
    retention: int
    staged_path: Path | None = None
    existed_originally: bool = False
    original_bytes: bytes | None = None
    original_backups: dict[Path, bytes] = field(default_factory=dict)
    committed: bool = False


def _read_plugin_entries(path: Path, prefix_asterisk: bool) -> list[tuple[str, bool]]:
    entries: list[tuple[str, bool]] = []
    for line in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        name = line.strip()
        if not name or name.startswith(("#", ";")):
            continue
        marked_active = name.startswith("*")
        if marked_active:
            name = name[1:].strip()
        if name:
            entries.append((name, marked_active or not prefix_asterisk))
    return entries


def _index_data_paths(data_dir: Path) -> dict[str, Path]:
    try:
        return {path.name.lower(): path for path in data_dir.iterdir()}
    except FileNotFoundError:
        return {}
    except OSError as error:
        logger.debug("Could not index plugin directory %s: %s", data_dir, error)
        return {}


def _resolve_data_plugin(path: Path, paths_by_name: dict[str, Path]) -> Path | None:
    if path.is_file():
        return path
    alternate = paths_by_name.get(path.name.lower())
    return (
        alternate if alternate is not None and alternate != path and alternate.is_file() else None
    )


class PluginsTxtSyncService:
    """Manages Creation Engine / Gamebryo plugin load ordering and serialization."""

    def __init__(
        self,
        db: Any,
        deploy_order_service: DeployOrderService | None = None,
        header_parser: BethesdaHeaderParser | None = None,
    ) -> None:
        self._db = db
        self._deploy_order_service = deploy_order_service
        self.header_parser = header_parser or BethesdaHeaderParser()

    def _get_deploy_order_service(self) -> DeployOrderService:
        if self._deploy_order_service is not None:
            return self._deploy_order_service
        from dunamodmanager.core.services.deploy_order_service import DeployOrderService

        self._deploy_order_service = DeployOrderService(db=self._db)
        return self._deploy_order_service

    @staticmethod
    def _resolve_list_path(plugin: BaseGamePlugin, token: str | None) -> Path | None:
        if not token:
            return None
        prefix_dir = find_proton_prefix(plugin)
        if prefix_dir and not (prefix_dir / "drive_c").is_dir():
            prefix_dir = None
        return resolve_portable_path(
            token, prefix_dir=prefix_dir, deployment_root=plugin.deployment_root
        )

    @classmethod
    def get_plugins_txt_path(cls, plugin: BaseGamePlugin) -> Path | None:
        """Resolve absolute path to plugins.txt within Proton prefix or deployment root."""
        return cls._resolve_list_path(plugin, plugin.deploy_order.plugins_txt_path)

    def get_loadorder_txt_path(self, plugin: BaseGamePlugin) -> Path | None:
        """Resolve absolute path to loadorder.txt within Proton prefix or deployment root."""
        return self._resolve_list_path(plugin, plugin.deploy_order.loadorder_txt_path)

    @staticmethod
    def get_ccc_file_path(plugin: BaseGamePlugin) -> Path | None:
        """Resolve absolute path to Creation Club .ccc file."""
        token = plugin.deploy_order.ccc_file_path
        if token:
            prefix_dir = find_proton_prefix(plugin)
            resolved = resolve_portable_path(
                token, prefix_dir=prefix_dir, deployment_root=plugin.deployment_root
            )
            if resolved and resolved.is_file():
                return resolved

        # Fallback check in deployment_root (e.g. Skyrim.ccc)
        dep_root = plugin.deployment_root
        if not dep_root:
            return None
        game_id = plugin.domain_name or plugin.game_id
        candidate = dep_root / f"{game_id}.ccc"
        if candidate.is_file():
            return candidate
        # Standard names (e.g. Skyrim.ccc)
        for cand_name in ("Skyrim.ccc", "Fallout4.ccc", "Starfield.ccc"):
            cand_path = dep_root / cand_name
            if cand_path.is_file():
                return cand_path
        return None

    @staticmethod
    def get_data_dir(plugin: BaseGamePlugin) -> Path:
        """Return the game plugin data subdirectory (typically Data/)."""
        subdir = plugin.deploy_order.data_subdir or "Data"
        dep_root = plugin.deployment_root or Path()
        return dep_root / subdir

    @classmethod
    def _read_installed_creations(
        cls, plugin: BaseGamePlugin, paths_by_name: dict[str, Path] | None = None
    ) -> list[Path]:
        """Resolve installed .ccc entries in list order, matching filenames case-insensitively."""
        try:
            ccc_path = cls.get_ccc_file_path(plugin)
            if ccc_path is None:
                return []
            entries = _read_plugin_entries(ccc_path, False)
            data_dir = cls.get_data_dir(plugin)
            if not entries:
                return []

            if paths_by_name is None:
                paths_by_name = _index_data_paths(data_dir)
            installed = []
            for name, _ in entries:
                if name.lower() not in paths_by_name:
                    continue
                path = _resolve_data_plugin(data_dir / name, paths_by_name)
                if path is not None:
                    installed.append(path)
            return installed
        except OSError as error:
            logger.debug("Could not resolve installed Creation Club plugins: %s", error)
            return []

    @classmethod
    def _read_activation_entries(
        cls, plugin: BaseGamePlugin
    ) -> tuple[list[tuple[str, bool]] | None, list[str]]:
        """Read explicit activation and preserve engine implicit-master order."""
        optional = plugin.deploy_order.optional_masters
        optional_lower = {name.casefold() for name in optional}
        implicit = [
            name.strip().casefold()
            for name in plugin.deploy_order.hardcoded_masters
            if name.casefold() not in optional_lower
        ]
        paths = _index_data_paths(cls.get_data_dir(plugin)) if optional else None
        if paths is not None:
            implicit.extend(
                name.casefold()
                for name in optional
                if _resolve_data_plugin(cls.get_data_dir(plugin) / name, paths) is not None
            )
        implicit.extend(
            path.name.casefold() for path in cls._read_installed_creations(plugin, paths)
        )
        explicit = None
        try:
            plugins_path = cls.get_plugins_txt_path(plugin)
            if plugins_path:
                explicit = _read_plugin_entries(
                    plugins_path, plugin.deploy_order.prefix_active_asterisk
                )
        except OSError as error:
            logger.debug("Could not read plugin activation list: %s", error)
        return explicit, list(dict.fromkeys(implicit))

    @classmethod
    def read_plugin_activation(cls, plugin: BaseGamePlugin) -> tuple[set[str] | None, set[str]]:
        """Read explicit activation without treating unlisted disk files as enabled."""
        entries, implicit = cls._read_activation_entries(plugin)
        return (
            {name.lower() for name, enabled in entries if enabled} if entries is not None else None
        ), set(implicit)

    @staticmethod
    def _plugin_file_version(path: Path | None) -> tuple[int, int, int, int, int] | None:
        if path is None:
            return None
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def capture_deployment_state(
        self,
        plugin: BaseGamePlugin,
        activating_mod_uids: frozenset[str],
        profile_id: str | None = None,
    ) -> BethesdaLoadOrderState:
        """Read the published plugin set; never walk unrelated staging payloads."""
        paths = _index_data_paths(self.get_data_dir(plugin))
        paths = {
            name: path
            for name, path in paths.items()
            if path.suffix.lower() in (".esm", ".esp", ".esl")
        }
        entries, implicit_order = self._read_activation_entries(plugin)
        implicit = set(implicit_order)
        active = (
            {name.lower() for name, enabled in entries if enabled} if entries is not None else None
        )
        saved = (
            self._db.deploy_order.get_plugin_load_orders(
                plugin.domain_name, profile_id or self._get_active_profile_id(plugin.domain_name)
            )
            if hasattr(self._db, "deploy_order")
            else []
        )
        saved_by_name = {str(row["plugin_name"]).lower(): dict(row) for row in saved}
        names = list(implicit_order)
        seen_names = set(names)
        for source in ((name.casefold() for name, _ in entries or ()), paths):
            for name in source:
                if name not in seen_names:
                    seen_names.add(name)
                    names.append(name)
        order_path = self.get_loadorder_txt_path(plugin)
        try:
            order_entries = _read_plugin_entries(order_path, False) if order_path else []
        except FileNotFoundError:
            order_entries = []
        positions = {name.lower(): idx for idx, (name, _) in enumerate(order_entries)}
        records = []
        for idx, lower in enumerate(names):
            path = paths.get(lower, self.get_data_dir(plugin) / lower)
            row = saved_by_name.get(lower, {})
            enabled = lower in implicit or (
                lower in active
                if active is not None
                else bool(row.get("enabled", 1)) and row.get("tier") != "OMITTED"
            )
            header, error = (
                self.header_parser.parse_header_with_error(
                    path, header_format=plugin.deploy_order.bethesda_header_format
                )
                if enabled
                else (None, None)
            )
            records.append(
                {
                    "filename": path.name,
                    "file_path": path,
                    "enabled": enabled,
                    "header": header,
                    "header_error": error,
                    "is_master": bool(header.is_master)
                    if header
                    else path.suffix.lower() in (".esm", ".esl"),
                    "is_light": bool(header.is_light) if header else path.suffix.lower() == ".esl",
                    "is_medium": bool(header.is_medium) if header else False,
                    "position": positions.get(lower, row.get("load_index", idx)),
                    "implicit": lower in implicit,
                }
            )
        records.sort(
            key=lambda item: (
                0 if item["implicit"] else 1 if item["is_master"] else 2,
                item["position"],
            )
        )
        report = self.validate_load_order(plugin, plugins=records, profile_id=profile_id)
        malformed = {name.casefold() for name in report.malformed_headers}
        return BethesdaLoadOrderState(
            report,
            frozenset(active) if active is not None else None,
            frozenset(implicit),
            activating_mod_uids,
            tuple(record["filename"].casefold() for record in records),
            {
                record["filename"].casefold(): frozenset(
                    master.casefold() for master in record["header"].masters
                )
                for record in records
                if record["enabled"] and record["header"] is not None
            },
            {
                record["filename"].casefold(): self._plugin_file_version(record["file_path"])
                for record in records
                if record["filename"].casefold() in malformed
            },
            self.header_parser,
        )

    def _get_active_profile_id(self, game_id: str) -> str:
        if hasattr(self._db, "profiles"):
            active = self._db.profiles.get_active_profile(game_id)
            if active and "profile_id" in active:
                return str(active["profile_id"])
        elif hasattr(self._db, "profile"):
            active = self._db.profile.get_active_profile(game_id)
            if active and "profile_id" in active:
                return str(active["profile_id"])
        return "default"

    @staticmethod
    def _is_physical_winner(src_file: Path, dest_path: Path) -> bool:
        """Verify whether dest_path on disk physically belongs to src_file."""
        from dunamodmanager.core.utils.fs import is_physical_winner

        return is_physical_winner(src_file, dest_path)

    def discover_active_plugins(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        activation: tuple[frozenset[str] | None, frozenset[str]] | None = None,
        activating_mod_uids: frozenset[str] | None = None,
        published_order: tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        """Discover all active plugins in load-order sequence."""
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)
        data_dir = self.get_data_dir(plugin)
        data_subdir = plugin.deploy_order.data_subdir or "Data"
        header_format = plugin.deploy_order.bethesda_header_format

        known_plugins: dict[str, dict[str, Any]] = {}

        # 1. Required base masters and installed optional masters
        optional = plugin.deploy_order.optional_masters
        optional_lower = {name.lower() for name in optional}
        implicit_names = [*plugin.deploy_order.hardcoded_masters, *optional]
        paths_by_name = _index_data_paths(data_dir) if implicit_names else None
        hardcoded_lower: set[str] = set()
        for name in implicit_names:
            lower = name.lower()
            if lower in hardcoded_lower:
                continue
            expected_path = data_dir / name
            file_path = _resolve_data_plugin(expected_path, paths_by_name or {})
            if file_path is None and lower in optional_lower:
                continue
            hdr, hdr_err = (
                self.header_parser.parse_header_with_error(file_path, header_format=header_format)
                if file_path is not None
                else (None, f"File does not exist: {expected_path}")
            )
            hardcoded_lower.add(lower)
            known_plugins[lower] = {
                "filename": file_path.name if file_path is not None else name,
                "mod_uid": None,
                "header": hdr,
                "header_error": hdr_err,
                "is_master": True,
                "is_light": False,
                "is_medium": bool(hdr.is_medium) if hdr else False,
                "is_hardcoded": True,
                "is_ccc": False,
                "is_unmanaged": True,
                "enabled": True,
                "is_enabled": True,
                "order_index": 0,
                "tier": "HEAD",
                "file_path": file_path,
                "deployed_path": file_path,
                "intra_mod_index": 0,
            }

        # 2. Installed Creation Club (.ccc) plugins
        for file_path in self._read_installed_creations(plugin, paths_by_name):
            pname = file_path.name
            lower = pname.lower()
            if lower in known_plugins:
                continue
            hdr, hdr_err = self.header_parser.parse_header_with_error(
                file_path, header_format=header_format
            )
            suffix = file_path.suffix.lower()
            is_master = suffix in (".esm", ".esl") or (hdr.is_master if hdr else True)
            is_light = hdr.is_light if hdr else suffix == ".esl"
            is_medium = bool(hdr.is_medium) if hdr else False
            known_plugins[lower] = {
                "filename": pname,
                "mod_uid": None,
                "header": hdr,
                "header_error": hdr_err,
                "is_master": is_master,
                "is_light": is_light,
                "is_medium": is_medium,
                "is_hardcoded": False,
                "is_ccc": True,
                "is_unmanaged": True,
                "enabled": True,
                "is_enabled": True,
                "order_index": 0,
                "tier": "HEAD",
                "file_path": file_path,
                "deployed_path": file_path,
                "intra_mod_index": 0,
            }

        # 3. Active DMM Managed Mods
        deploy_svc = self._get_deploy_order_service()
        ordered_mods = deploy_svc.get_ordered_mods(
            domain, profile_id=prof_id, populate_missing=True
        )

        st_index = build_staging_index(domain)
        mod_plugins: list[dict[str, Any]] = []
        for mod in ordered_mods:
            mid = str(mod.get("mod_uid", ""))
            if not mid:
                continue

            raw_ord = mod.get("order_index")
            order_idx = int(raw_ord) if raw_ord is not None else 1000
            tier = str(mod.get("tier", "BODY"))
            title = str(mod.get("title") or mod.get("name") or mid)

            is_mod_enabled = bool(mod.get("enabled", True)) and bool(mod.get("is_enabled", True))
            staging_dirs: list[Path] = []
            if hasattr(deploy_svc, "get_enabled_staging_dirs"):
                try:
                    res = deploy_svc.get_enabled_staging_dirs(
                        domain, mid, prof_id, staging_index=st_index, mod_title=title
                    )
                    if isinstance(res, list):
                        if res:
                            staging_dirs = res
                        else:
                            is_mod_enabled = False
                except Exception as err:
                    logger.debug("Failed getting enabled staging dirs for %s: %s", mid, err)

            if not staging_dirs:
                staging_dir = get_mod_staging_dir(domain, mid, title, staging_index=st_index)
                if staging_dir and staging_dir.is_dir():
                    staging_dirs = [staging_dir]
                else:
                    staging_root = getattr(plugin, "staging_root", None)
                    if staging_root:
                        cand = Path(staging_root) / mid
                        if cand.is_dir():
                            staging_dirs = [cand]
                        else:
                            cand_title = Path(staging_root) / f"{mid}_{title}"
                            if cand_title.is_dir():
                                staging_dirs = [cand_title]

            if not staging_dirs:
                continue

            discovered_in_mod: list[tuple[Path, Path | None]] = []
            has_patterns = bool(getattr(plugin.deploy_order, "target_patterns", None))
            data_sub_lower = data_subdir.strip("/\\").lower() if data_subdir else ""

            for staging_dir in staging_dirs:
                if not staging_dir or not staging_dir.is_dir():
                    continue

                dir_items: list[tuple[Path, Path | None]] = []
                manifest_path = staging_dir / ".dmm_manifest.json"
                manifest = None
                if manifest_path.is_file():
                    try:
                        manifest = DeploymentManifest.load(manifest_path)
                    except ValueError as err:
                        logger.warning("Invalid deployment manifest %s: %s", manifest_path, err)
                    if manifest is None:
                        logger.warning(
                            "Scanning staging without a readable manifest at %s", manifest_path
                        )

                if manifest is None:
                    for root, _dirs, files in os.walk(staging_dir):
                        for f in files:
                            ext = Path(f).suffix.lower()
                            if ext not in (".esm", ".esp", ".esl"):
                                continue
                            full_p = Path(root) / f
                            rel_p = full_p.relative_to(staging_dir)
                            rel_str = rel_p.as_posix()
                            if has_patterns and plugin.deploy_order.is_orderable_path(rel_str):
                                deployed_cand = data_dir / f
                                dir_items.append((full_p, deployed_cand))
                            elif not has_patterns:
                                parts = rel_p.parts
                                if len(parts) == 1 or (
                                    len(parts) == 2
                                    and data_sub_lower
                                    and parts[0].lower() == data_sub_lower
                                ):
                                    deployed_cand = data_dir / f
                                    dir_items.append((full_p, deployed_cand))

                else:
                    for rec in manifest.deployed_files:
                        if rec.strategy == "superseded":
                            continue
                        dest = Path(rec.rel_path)
                        if dest.suffix.lower() in (".esm", ".esp", ".esl"):
                            candidate = staging_dir / (rec.source_rel_path or rec.rel_path)
                            deployed_candidate = data_dir / dest.name
                            if (
                                candidate.is_file()
                                or deployed_candidate.is_symlink()
                                or deployed_candidate.exists()
                            ):
                                dir_items.append((candidate, deployed_candidate))

                discovered_in_mod.extend(dir_items)

            if not discovered_in_mod:
                continue

            # Parse headers for intra-mod plugins and check physical winner
            mod_items: list[dict[str, Any]] = []
            for p, deployed_cand in discovered_in_mod:
                lower = p.name.lower()
                if lower in known_plugins and known_plugins[lower]["is_hardcoded"]:
                    continue

                if deployed_cand and (deployed_cand.is_symlink() or deployed_cand.exists()):
                    if not self._is_physical_winner(p, deployed_cand):
                        continue
                    active_path = deployed_cand
                else:
                    active_path = p

                hdr, hdr_err = self.header_parser.parse_header_with_error(
                    p, header_format=header_format
                )
                suffix = p.suffix.lower()
                is_master = suffix in (".esm", ".esl") or (hdr.is_master if hdr else False)
                is_light = hdr.is_light if hdr else suffix == ".esl"
                is_medium = bool(hdr.is_medium) if hdr else False

                item = {
                    "filename": p.name,
                    "mod_uid": mid,
                    "header": hdr,
                    "header_error": hdr_err,
                    "is_master": is_master,
                    "is_light": is_light,
                    "is_medium": is_medium,
                    "is_hardcoded": False,
                    "is_ccc": False,
                    "is_unmanaged": False,
                    "enabled": is_mod_enabled,
                    "is_enabled": is_mod_enabled,
                    "order_index": order_idx,
                    "tier": tier,
                    "file_path": active_path,
                    "deployed_path": deployed_cand
                    if (deployed_cand and (deployed_cand.is_symlink() or deployed_cand.exists()))
                    else None,
                    "intra_mod_index": 0,
                }
                mod_items.append(item)

            if not mod_items:
                continue

            # Intra-mod topological sort using MAST
            sorted_mod_items = self._sort_intra_mod_plugins(mod_items)
            for intra_idx, item in enumerate(sorted_mod_items):
                item["intra_mod_index"] = intra_idx
                known_plugins[item["filename"].lower()] = item
                mod_plugins.append(item)

        # 4. Unmanaged Plugins in Data/
        if data_dir.is_dir():
            st_root = getattr(plugin, "staging_root", None)
            staging_root_path = Path(st_root).resolve() if st_root is not None else None
            game_staging_dir = config.get_game_staging_dir(domain).resolve()

            try:
                for entry in data_dir.iterdir():
                    if not entry.is_file() and not entry.is_symlink():
                        continue
                    suffix = entry.suffix.lower()
                    if suffix not in (".esm", ".esp", ".esl"):
                        continue
                    lower = entry.name.lower()
                    if lower in known_plugins:
                        continue
                    # Skip managed symlinks pointing to DMM staging
                    if entry.is_symlink():
                        try:
                            target = entry.resolve()
                            if staging_root_path and (
                                staging_root_path in target.parents or target == staging_root_path
                            ):
                                continue
                            if game_staging_dir and (
                                game_staging_dir in target.parents or target == game_staging_dir
                            ):
                                continue
                            target_str = str(target).lower()
                            if "/staging/" in target_str or "/.dmm/" in target_str:
                                continue
                        except OSError as e:
                            logger.debug("Failed resolving symlink %s: %s", entry, e)

                    # Also skip managed hardlinks or files deployed from DMM staging
                    if entry.is_file() and not entry.is_symlink():
                        try:
                            is_managed_file = False
                            if entry.stat().st_nlink > 1 and st_index.all_dirs:
                                for s_dir in st_index.all_dirs:
                                    cand_s_file = s_dir / entry.name
                                    if cand_s_file.is_file() and os.path.samefile(
                                        entry, cand_s_file
                                    ):
                                        is_managed_file = True
                                        break
                                    cand_data_file = s_dir / "Data" / entry.name
                                    if cand_data_file.is_file() and os.path.samefile(
                                        entry, cand_data_file
                                    ):
                                        is_managed_file = True
                                        break
                            if is_managed_file:
                                continue
                        except OSError as e:
                            logger.debug("Failed checking hardlink ownership for %s: %s", entry, e)

                    hdr, hdr_err = self.header_parser.parse_header_with_error(
                        entry, header_format=header_format
                    )
                    is_master = suffix in (".esm", ".esl") or (hdr.is_master if hdr else False)
                    is_light = hdr.is_light if hdr else suffix == ".esl"
                    is_medium = bool(hdr.is_medium) if hdr else False

                    item = {
                        "filename": entry.name,
                        "mod_uid": None,
                        "header": hdr,
                        "header_error": hdr_err,
                        "is_master": is_master,
                        "is_light": is_light,
                        "is_medium": is_medium,
                        "is_hardcoded": False,
                        "is_ccc": False,
                        "is_unmanaged": True,
                        "enabled": True,
                        "is_enabled": True,
                        "order_index": 500 if is_master else 5000,
                        "tier": "HEAD" if is_master else "BODY",
                        "file_path": entry,
                        "deployed_path": entry if (entry.is_symlink() or entry.exists()) else None,
                        "intra_mod_index": 0,
                    }
                    known_plugins[lower] = item
            except OSError as err:
                logger.debug("Failed scanning unmanaged plugins in %s: %s", data_dir, err)

        # 5. Check plugin_load_order table overrides
        saved_plugins: dict[str, dict[str, Any]] = {}
        if hasattr(self._db, "deploy_order"):
            try:
                if hasattr(self._db.deploy_order, "get_plugin_load_orders"):
                    rows = self._db.deploy_order.get_plugin_load_orders(domain, prof_id)
                    for r in rows:
                        saved_plugins[str(r["plugin_name"]).lower()] = dict(r)
                elif hasattr(self._db.deploy_order, "get_plugin_order_map"):
                    order_map = self._db.deploy_order.get_plugin_order_map(domain, prof_id)
                    for k, v in order_map.items():
                        saved_plugins[k.lower()] = {
                            "load_index": v,
                            "order_index": v,
                            "enabled": 1,
                        }
            except Exception as e:
                logger.debug("Failed querying plugin_load_order: %s", e)

        # Check if saved plugin load_index is consistent with current mod_deploy_order
        # within each master/regular partition. If consistent, preserve per-plugin
        # load_index (allowing multi-ESP cross-mod interleaving from LOOT imports);
        # if mods were reordered in mod_deploy_order, mod_deploy_order takes precedence.
        partition_mod_min_saved: dict[bool, dict[str, int]] = {True: {}, False: {}}
        mod_current_order: dict[str, int] = {}
        all_managed_in_saved = True
        has_managed = False

        for lower, item in known_plugins.items():
            mid = item.get("mod_uid")
            if mid is None:
                continue
            has_managed = True
            mod_current_order[mid] = int(item.get("order_index", 1000))
            rec = saved_plugins.get(lower)
            load_idx = rec.get("load_index", rec.get("order_index")) if rec else None
            if load_idx is None:
                all_managed_in_saved = False
            else:
                is_m = bool(item.get("is_master", False))
                idx_val = int(load_idx)
                part_map = partition_mod_min_saved[is_m]
                if mid not in part_map or idx_val < part_map[mid]:
                    part_map[mid] = idx_val

        use_saved_managed_order = all_managed_in_saved and has_managed
        if use_saved_managed_order:
            for is_m in (True, False):
                part_map = partition_mod_min_saved[is_m]
                if len(part_map) > 1:
                    sorted_mids = sorted(
                        part_map.keys(), key=lambda m: (mod_current_order.get(m, 1000), m)
                    )
                    prev_saved = -1
                    for m in sorted_mids:
                        cur_saved = part_map[m]
                        if cur_saved < prev_saved:
                            use_saved_managed_order = False
                            break
                        prev_saved = cur_saved

        for lower, item in known_plugins.items():
            rec = saved_plugins.get(lower)
            if rec:
                load_idx = rec.get("load_index", rec.get("order_index"))
                is_en = bool(rec.get("enabled", rec.get("is_enabled", 1)))
                rec_tier = str(rec.get("tier", "BODY"))
                is_omitted = rec_tier == "OMITTED"
                if item.get("mod_uid") is None or use_saved_managed_order:
                    if load_idx is not None:
                        item["order_index"] = int(load_idx)
                if item.get("is_hardcoded", False) or lower in hardcoded_lower:
                    item["enabled"] = True
                    item["is_enabled"] = True
                    item["is_omitted"] = False
                else:
                    en_val = is_en and bool(item.get("enabled", True))
                    item["enabled"] = en_val
                    item["is_enabled"] = en_val
                    item["is_omitted"] = is_omitted

        # Retain external activation choices for unrelated plugins. A newly
        # enabled managed package can activate its own files, never its neighbors.
        explicit, implicit = activation if activation is not None else (None, set())
        if explicit is not None:
            for name, item in known_plugins.items():
                if name in implicit or item.get("is_hardcoded") or item.get("is_ccc"):
                    continue
                mid = item.get("mod_uid")
                if mid is None or (
                    activating_mod_uids is not None and mid not in activating_mod_uids
                ):
                    enabled = bool(item.get("enabled", True)) and name in explicit
                    item["enabled"] = item["is_enabled"] = enabled

        # 6. Engine Master Hoisting & Partitioning
        # Partition 1: Pinned Base Masters (hardcoded + .ccc)
        # Partition 2: Master-flagged (.esm, .esl, 0x01)
        # Partition 3: Regular plugins (.esp)
        base_masters: list[dict[str, Any]] = []
        master_plugins: list[dict[str, Any]] = []
        regular_plugins: list[dict[str, Any]] = []

        # Keep the configured implicit order.
        base_masters.extend(item for item in known_plugins.values() if item.get("is_hardcoded"))

        # Then .ccc in their original file order
        for item in known_plugins.values():
            if item.get("is_ccc") and item not in base_masters:
                base_masters.append(item)

        for item in known_plugins.values():
            if item in base_masters:
                continue
            if item["is_master"]:
                master_plugins.append(item)
            else:
                regular_plugins.append(item)

        master_plugins.sort(
            key=lambda x: (x["order_index"], x.get("intra_mod_index", 0), x["filename"].lower())
        )
        regular_plugins.sort(
            key=lambda x: (x["order_index"], x.get("intra_mod_index", 0), x["filename"].lower())
        )

        if published_order is not None:
            positions = {name: idx for idx, name in enumerate(published_order)}
            for partition in (master_plugins, regular_plugins):
                slots = [
                    idx
                    for idx, item in enumerate(partition)
                    if item["filename"].casefold() in positions
                    and item.get("mod_uid") not in (activating_mod_uids or ())
                ]
                previous_items = sorted(
                    (partition[idx] for idx in slots),
                    key=lambda item: positions[item["filename"].casefold()],
                )
                for idx, item in zip(slots, previous_items, strict=True):
                    partition[idx] = item

        combined = base_masters + master_plugins + regular_plugins
        # Re-assign sequential load_index
        for idx, p in enumerate(combined):
            p["load_index"] = idx

        return combined

    def _sort_intra_mod_plugins(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Sort multiple plugins within the same mod topologically using MAST dependencies."""
        if len(items) <= 1:
            return items

        name_to_item = {item["filename"].lower(): item for item in items}
        adj: dict[str, list[str]] = defaultdict(list)
        in_degree: dict[str, int] = {k: 0 for k in name_to_item}

        for item in items:
            pname = item["filename"].lower()
            hdr: BethesdaPluginHeader | None = item.get("header")
            if hdr and hdr.masters:
                for m in hdr.masters:
                    m_lower = m.lower()
                    if m_lower in name_to_item and m_lower != pname:
                        adj[m_lower].append(pname)
                        in_degree[pname] += 1

        queue = deque([k for k, deg in in_degree.items() if deg == 0])
        sorted_keys: list[str] = []
        while queue:
            node = queue.popleft()
            sorted_keys.append(node)
            for neighbor in adj[node]:
                in_degree[neighbor] -= 1
                if in_degree[neighbor] == 0:
                    queue.append(neighbor)

        # Fallback for cycles: append any remaining
        if len(sorted_keys) < len(items):
            for k in name_to_item:
                if k not in sorted_keys:
                    sorted_keys.append(k)

        return [name_to_item[k] for k in sorted_keys]

    def _detect_dependency_cycles(self, active_plugins: list[dict[str, Any]]) -> list[list[str]]:
        """Detect directed dependency cycles across the full active plugin set."""
        graph: dict[str, list[str]] = {}
        display_names: dict[str, str] = {}
        for p in active_plugins:
            u = p["filename"].lower()
            display_names[u] = p["filename"]
            masters: list[str] = []
            hdr: BethesdaPluginHeader | None = p.get("header")
            if hdr and hdr.masters:
                for m in hdr.masters:
                    masters.append(m.lower())
            graph[u] = masters

        # 3-color DFS: 0 = unvisited, 1 = visiting (in active path), 2 = visited
        state: dict[str, int] = {u: 0 for u in graph}
        path: list[str] = []
        cycles: list[list[str]] = []
        seen_cycle_sets: set[frozenset[str]] = set()

        def dfs(node: str) -> None:
            state[node] = 1
            path.append(node)
            for dep in graph.get(node, []):
                if dep not in graph:
                    continue
                if state[dep] == 1:
                    cycle_start = path.index(dep)
                    cycle_nodes = path[cycle_start:] + [dep]
                    cycle_set = frozenset(cycle_nodes)
                    if cycle_set not in seen_cycle_sets:
                        seen_cycle_sets.add(cycle_set)
                        cycles.append([display_names.get(n, n) for n in cycle_nodes])
                elif state[dep] == 0:
                    dfs(dep)
            path.pop()
            state[node] = 2

        for node in graph:
            if state[node] == 0:
                dfs(node)

        return cycles

    def validate_load_order(
        self,
        plugin: BaseGamePlugin,
        plugins: list[dict[str, Any]] | None = None,
        profile_id: str | None = None,
    ) -> LoadOrderValidationReport:
        """Validate plugin quotas, physical deployment availability, and master dependencies."""
        if plugins is None:
            plugins = self.discover_active_plugins(plugin, profile_id=profile_id)

        full_limit = getattr(plugin.deploy_order, "full_plugin_limit", 254)
        light_limit = getattr(plugin.deploy_order, "light_plugin_limit", 4096)
        medium_limit = getattr(plugin.deploy_order, "medium_plugin_limit", 256)
        supports_light = getattr(plugin.deploy_order, "light_plugins_supported", True)
        supports_medium = getattr(plugin.deploy_order, "medium_plugins_supported", False)

        all_known_by_name: dict[str, dict[str, Any]] = {}
        active_plugins: list[dict[str, Any]] = []
        active_name_to_index: dict[str, int] = {}

        for p in plugins:
            lower = p["filename"].lower()
            all_known_by_name[lower] = p
            is_enabled = bool(p.get("enabled", True)) and bool(p.get("is_enabled", True))
            is_omitted = bool(p.get("is_omitted", False))
            if is_enabled and not is_omitted:
                active_name_to_index[lower] = len(active_plugins)
                active_plugins.append(p)

        full_count = 0
        light_count = 0
        medium_count = 0
        missing_masters: dict[str, list[str]] = {}
        disabled_masters: dict[str, list[str]] = {}
        out_of_order_masters: dict[str, list[str]] = {}
        malformed_headers: dict[str, str] = {}
        advisory_warnings: list[str] = []

        # 1. Quota counts, physical existence, and header integrity
        for p in active_plugins:
            fname = p["filename"]
            fpath = p.get("file_path")
            fpath_obj = Path(fpath) if fpath else None

            # Physical deployment verification
            if fpath_obj is None or not fpath_obj.is_file():
                malformed_headers[fname] = f"Plugin file missing or not deployed on disk: {fpath}"
            elif p.get("header_error"):
                malformed_headers[fname] = str(p["header_error"])
            elif p.get("header") is None:
                malformed_headers[fname] = "Corrupt or invalid TES4 header (unparseable)"

            hdr: BethesdaPluginHeader | None = p.get("header")
            is_light = bool(p.get("is_light", False)) or (bool(hdr.is_light) if hdr else False)
            is_medium = bool(p.get("is_medium", False)) or (bool(hdr.is_medium) if hdr else False)

            if supports_light and is_light:
                light_count += 1
            elif supports_medium and is_medium:
                medium_count += 1
            else:
                full_count += 1
                if is_medium and not supports_medium:
                    advisory_warnings.append(
                        f"Plugin '{fname}' has a medium flag but the engine does not support "
                        "medium plugins; counted towards full plugin quota."
                    )

        # 2. Dependency validation (missing, disabled, out-of-order)
        for idx, p in enumerate(active_plugins):
            fname = p["filename"]
            hdr: BethesdaPluginHeader | None = p.get("header")
            if not hdr or not hdr.masters:
                continue

            for m in hdr.masters:
                m_lower = m.lower()
                if m_lower in active_name_to_index:
                    m_idx = active_name_to_index[m_lower]
                    master_item = active_plugins[m_idx]
                    m_path = master_item.get("file_path")
                    m_path_obj = Path(m_path) if m_path else None
                    if m_path_obj is None or not m_path_obj.is_file():
                        missing_masters.setdefault(fname, []).append(m)
                    elif m_idx > idx:
                        out_of_order_masters.setdefault(fname, []).append(m)
                elif m_lower in all_known_by_name:
                    disabled_masters.setdefault(fname, []).append(m)
                else:
                    missing_masters.setdefault(fname, []).append(m)

        # 3. Directed cycle detection across full active plugin set
        cycles = self._detect_dependency_cycles(active_plugins)

        return LoadOrderValidationReport(
            full_plugin_count=full_count,
            full_plugin_limit=full_limit,
            light_plugin_count=light_count,
            light_plugin_limit=light_limit,
            medium_plugin_count=medium_count,
            medium_plugin_limit=medium_limit,
            light_plugins_supported=supports_light,
            medium_plugins_supported=supports_medium,
            missing_masters=missing_masters,
            disabled_masters=disabled_masters,
            out_of_order_masters=out_of_order_masters,
            cycles=cycles,
            malformed_headers=malformed_headers,
            advisory_warnings=advisory_warnings,
        )

    def sync_plugins_txt(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        allow_invalid: bool = False,
        confirm_dependencies: LoadOrderDependencyConfirmation | None = None,
        previous_state: BethesdaLoadOrderState | None = None,
    ) -> LoadOrderValidationReport:
        """Publish active plugins atomically after validating the final load order.

        A dependency confirmation callback makes a nonblocking decision under the
        deployment lock. To ask a user, it must raise so the caller can roll back
        and release the transaction before presenting a dialog.
        """
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)

        with resolve_deployment_lock(domain, db=self._db):
            txt_path = self.get_plugins_txt_path(plugin)
            loadorder_path = self.get_loadorder_txt_path(plugin)
            order_config = plugin.deploy_order
            for token, path in (
                (order_config.plugins_txt_path, txt_path),
                (order_config.loadorder_txt_path, loadorder_path),
            ):
                if token and path is None:
                    raise FileNotFoundError(
                        translate("ui.deploy_order.bethesda_output_unresolved", path=token)
                    )
            if previous_state is None:
                plugins = self.discover_active_plugins(plugin, profile_id=prof_id)
            else:
                plugins = self.discover_active_plugins(
                    plugin,
                    profile_id=prof_id,
                    activation=(previous_state.active_plugins, previous_state.implicit_plugins),
                    activating_mod_uids=previous_state.activating_mod_uids,
                    published_order=previous_state.plugin_order,
                )
            report = self.validate_load_order(plugin, plugins=plugins, profile_id=prof_id)
            if previous_state is None:
                issues = report
            else:
                changed_corrupt = frozenset(
                    item["filename"].casefold()
                    for item in plugins
                    if item["filename"].casefold() in previous_state.malformed_plugin_versions
                    and self._plugin_file_version(item.get("file_path"))
                    != previous_state.malformed_plugin_versions[item["filename"].casefold()]
                )
                related: set[str] = set()
                if report.has_fatal_errors:
                    active_dependencies = {
                        item["filename"].casefold(): frozenset(
                            master.casefold() for master in item["header"].masters
                        )
                        for item in plugins
                        if item.get("enabled", True)
                        and item.get("is_enabled", True)
                        and not item.get("is_omitted", False)
                        and item.get("header") is not None
                    }
                    pending_dependencies = [
                        item["filename"].casefold()
                        for item in plugins
                        if item.get("mod_uid") in previous_state.activating_mod_uids
                        and item["filename"].casefold() in active_dependencies
                        and previous_state.plugin_dependencies.get(item["filename"].casefold())
                        != active_dependencies[item["filename"].casefold()]
                    ]
                    while pending_dependencies:
                        name = pending_dependencies.pop()
                        if name not in related:
                            related.add(name)
                            pending_dependencies.extend(active_dependencies.get(name, ()))
                issues = report.new_errors_since(
                    previous_state.report,
                    changed_plugins=changed_corrupt,
                    related_plugins=frozenset(related),
                )

            if issues.has_fatal_errors and not allow_invalid:
                summary = issues.format_error_summary()
                if issues.has_only_dependency_errors and confirm_dependencies is not None:
                    try:
                        confirmed = confirm_dependencies(issues)
                    except Exception:
                        logger.warning(
                            "Load order dependencies need attention for %s (%s): %s",
                            domain,
                            prof_id,
                            summary,
                        )
                        raise
                    if not confirmed:
                        raise CancelledError("Load order dependency confirmation cancelled")
                    logger.warning(
                        "Deploying with unresolved load order dependencies for %s (%s) "
                        "after confirmation: %s",
                        domain,
                        prof_id,
                        summary,
                    )
                else:
                    logger.error(
                        "Bethesda load order validation failed for %s (%s); aborting sync: %s",
                        domain,
                        prof_id,
                        summary,
                    )
                    raise LoadOrderValidationError(
                        f"Bethesda load order validation failed for '{domain}': {summary}",
                        report=issues,
                    )

            # 1. Prepare list file publication plans
            plans: list[_ListFilePlan] = []

            if txt_path:
                retention = getattr(plugin.deploy_order, "backup_retention", 5)
                prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)
                lines: list[str] = []
                for p in plugins:
                    is_en = bool(p.get("enabled", True))
                    is_omitted = bool(p.get("is_omitted", False))
                    if is_omitted:
                        continue
                    if not is_en:
                        if prefix_asterisk:
                            lines.append(p["filename"])
                        continue
                    # In modern SSE/FO4/Starfield, all active plugins in plugins.txt get '*'
                    prefix = "*" if prefix_asterisk else ""
                    lines.append(f"{prefix}{p['filename']}")

                content = "\r\n".join(lines) + ("\r\n" if lines else "")
                plans.append(_ListFilePlan(path=txt_path, content=content, retention=retention))

            if loadorder_path:
                retention = getattr(plugin.deploy_order, "backup_retention", 5)
                lines = [p["filename"] for p in plugins if p.get("enabled", True)]
                content = "\r\n".join(lines) + ("\r\n" if lines else "")
                plans.append(
                    _ListFilePlan(path=loadorder_path, content=content, retention=retention)
                )

            # 2. Stage new contents to sibling temporary files before mutating live files
            try:
                for plan in plans:
                    plan.path.parent.mkdir(parents=True, exist_ok=True)
                    if plan.path.is_file():
                        plan.existed_originally = True
                        plan.original_bytes = plan.path.read_bytes()

                    if plan.existed_originally and plan.retention > 0:
                        plan.original_backups = snapshot_file_backups(plan.path)

                    # Write staged content to sibling temp file with fsync
                    fd, tmp_name = tempfile.mkstemp(
                        dir=plan.path.parent,
                        prefix=f"{plan.path.name}.dmm_new.",
                        suffix=".tmp",
                    )
                    try:
                        with os.fdopen(fd, "wb") as f_tmp:
                            f_tmp.write(plan.content.encode("utf-8"))
                            f_tmp.flush()
                            os.fsync(f_tmp.fileno())
                    except Exception:
                        if os.path.exists(tmp_name):
                            try:
                                os.unlink(tmp_name)
                            except OSError as unlink_err:
                                logger.debug(
                                    "Failed unlinking temporary file %s: %s",
                                    tmp_name,
                                    unlink_err,
                                )
                        raise
                    plan.staged_path = Path(tmp_name)
            except Exception:
                for plan in plans:
                    if plan.staged_path and plan.staged_path.exists():
                        try:
                            plan.staged_path.unlink(missing_ok=True)
                        except OSError as unlink_err:
                            logger.debug(
                                "Failed cleaning up staged file %s: %s",
                                plan.staged_path,
                                unlink_err,
                            )
                raise

            # 3. Snapshot DB and execute commit with full transactional rollback
            applied_timestamps: list[tuple[Path, float, float]] = []
            db_snapshot: dict[str, Any] | None = None
            if hasattr(self._db, "deploy_order"):
                if hasattr(self._db.deploy_order, "snapshot_plugin_load_orders"):
                    try:
                        db_snapshot = self._db.deploy_order.snapshot_plugin_load_orders(
                            domain, prof_id
                        )
                    except Exception as err:
                        logger.debug("Failed capturing plugin_load_order snapshot: %s", err)

            try:
                # A. Commit list files (rotate backups without removing live files, then replace)
                for plan in plans:
                    if plan.existed_originally and plan.retention > 0:
                        rotate_file_backups(plan.path, plan.retention)
                    if plan.staged_path:
                        os.replace(plan.staged_path, plan.path)
                        plan.committed = True
                        plan.staged_path = None
                        fsync_directory(plan.path.parent)

                # B. Commit legacy timestamps
                if getattr(plugin.deploy_order, "sync_file_timestamps", False):
                    applied_timestamps = self._sync_file_timestamps(plugin, plugins)

                # C. Commit DB records
                if hasattr(self._db, "deploy_order"):
                    entries: list[tuple[str, int, int, str | None, str]] = []
                    for idx, p in enumerate(plugins):
                        is_en = bool(p.get("enabled", True))
                        is_omitted = bool(p.get("is_omitted", False))
                        entries.append(
                            (
                                p["filename"],
                                idx,
                                1 if is_en else 0,
                                p.get("mod_uid"),
                                "OMITTED" if is_omitted else str(p.get("tier", "BODY")),
                            )
                        )
                    self._db.deploy_order.set_plugin_load_orders(
                        domain, prof_id, entries, replace=True
                    )

            except Exception as exc:
                # Rollback DB
                if db_snapshot is not None and hasattr(
                    self._db.deploy_order, "restore_plugin_load_orders"
                ):
                    try:
                        self._db.deploy_order.restore_plugin_load_orders(
                            domain, prof_id, db_snapshot
                        )
                    except Exception as db_err:
                        logger.error(
                            "Failed rolling back DB plugin_load_order for %s (%s): %s",
                            domain,
                            prof_id,
                            db_err,
                        )

                # Rollback timestamps
                for ts_path, orig_atime, orig_mtime in reversed(applied_timestamps):
                    try:
                        os.utime(ts_path, (orig_atime, orig_mtime))
                    except Exception as ts_err:
                        logger.error("Failed rolling back timestamp for %s: %s", ts_path, ts_err)

                # Rollback list files and backups
                failed_rollbacks: list[tuple[Path, Exception]] = []
                for plan in plans:
                    try:
                        self._rollback_list_plan(plan)
                    except Exception as file_err:
                        logger.error("Failed rolling back list file %s: %s", plan.path, file_err)
                        failed_rollbacks.append((plan.path, file_err))

                # Clean up leftover staged files
                for plan in plans:
                    if plan.staged_path and plan.staged_path.exists():
                        try:
                            plan.staged_path.unlink(missing_ok=True)
                        except OSError as unlink_err:
                            logger.debug(
                                "Failed unlinking staged file %s during rollback: %s",
                                plan.staged_path,
                                unlink_err,
                            )

                if failed_rollbacks:
                    recovery_dir = plans[0].path.parent if plans else Path.cwd()
                    op_id = uuid.uuid4().hex[:8]
                    recovery_ledger_path = recovery_dir / f".dmm_bethesda_recovery_{op_id}.json"
                    try:
                        ledger_data = {
                            "op_id": op_id,
                            "domain": domain,
                            "profile_id": prof_id,
                            "timestamp": int(time.time()),
                            "failed_targets": [str(p) for p, _ in failed_rollbacks],
                            "errors": [str(err) for _, err in failed_rollbacks],
                        }
                        self._write_recovery_ledger(
                            recovery_ledger_path, json.dumps(ledger_data, indent=2)
                        )
                    except OSError as rec_err:
                        logger.error("Failed persisting recovery ledger: %s", rec_err)
                        raise RuntimeError(
                            f"Bethesda publication rollback failed for '{domain}'; "
                            f"could not persist recovery ledger at {recovery_ledger_path}"
                        ) from exc

                    raise RuntimeError(
                        f"Bethesda publication rollback failed for '{domain}'; "
                        f"recovery ledger retained at {recovery_ledger_path}"
                    ) from exc

                raise exc

            return report

    @staticmethod
    def _write_recovery_ledger(path: Path, content: str) -> None:
        try:
            atomic_write_text(path, content)
        except OSError as atomic_err:
            logger.warning("Atomic recovery ledger write failed at %s: %s", path, atomic_err)
            # The ledger is new and uniquely named. Never truncate an existing file.
            stream = path.open("x", encoding="utf-8")
            try:
                with stream:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            except OSError:
                try:
                    path.unlink(missing_ok=True)
                except OSError as err:
                    logger.warning("Could not remove incomplete recovery ledger %s: %s", path, err)
                raise
            fsync_directory(path.parent)

    def _rollback_list_plan(self, plan: _ListFilePlan) -> None:
        """Roll back a single list file target to its pre-commit content and backups."""
        if plan.committed:
            if plan.existed_originally and plan.original_bytes is not None:
                atomic_write_bytes(plan.path, plan.original_bytes)
            else:
                plan.path.unlink(missing_ok=True)
                fsync_directory(plan.path.parent)

        if not plan.existed_originally or plan.retention <= 0:
            return

        # A failure preparing the replacement backup leaves the existing files usable.
        # Avoid rewriting those files when the underlying error may still be present.
        restore_file_backups(plan.path, plan.original_backups)

    def _sync_file_timestamps(
        self,
        plugin_or_plugins: BaseGamePlugin | list[dict[str, Any]],
        plugins: list[dict[str, Any]] | None = None,
    ) -> list[tuple[Path, float, float]]:
        """Apply monotonic modification times to plugin files for legacy engines."""
        if isinstance(plugin_or_plugins, BaseGamePlugin):
            plugin = plugin_or_plugins
            plugin_list = plugins or []
        else:
            plugin = None
            plugin_list = plugin_or_plugins

        data_dir = self.get_data_dir(plugin) if plugin else None

        active_plugins = [
            p
            for p in plugin_list
            if bool(p.get("enabled", True)) and not bool(p.get("is_omitted", False))
        ]
        if not active_plugins:
            return []

        target_entries: list[tuple[dict[str, Any], Path]] = []
        for p in active_plugins:
            fname = p["filename"]
            target_path: Path | None = None
            if data_dir is not None:
                cand_data = data_dir / fname
                if cand_data.is_symlink() or cand_data.exists():
                    target_path = cand_data
            if target_path is None:
                cand_dep = p.get("deployed_path")
                if cand_dep and (Path(cand_dep).is_symlink() or Path(cand_dep).exists()):
                    target_path = Path(cand_dep)
            if target_path is None:
                cand_fp = p.get("file_path")
                if cand_fp and (Path(cand_fp).is_symlink() or Path(cand_fp).exists()):
                    target_path = Path(cand_fp)
            if target_path is not None:
                target_entries.append((p, target_path))

        base_time = int(time.time()) - (len(target_entries) * 60)
        file_snapshots: list[tuple[Path, float, float, int]] = []
        for idx, (_p, target_path) in enumerate(target_entries):
            st = target_path.stat()
            target_time = base_time + (idx * 60)
            file_snapshots.append((target_path, st.st_atime, st.st_mtime, target_time))

        applied_timestamps: list[tuple[Path, float, float]] = []
        try:
            for target_path, orig_atime, orig_mtime, target_time in file_snapshots:
                os.utime(target_path, (target_time, target_time))
                applied_timestamps.append((target_path, orig_atime, orig_mtime))
        except OSError:
            for prev_path, prev_atime, prev_mtime in reversed(applied_timestamps):
                try:
                    os.utime(prev_path, (prev_atime, prev_mtime))
                except OSError as rb_err:
                    logger.debug(
                        "Failed restoring timestamp on %s during rollback: %s",
                        prev_path,
                        rb_err,
                    )
            raise

        return applied_timestamps

    def check_external_modification(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> bool:
        """Check if on-disk plugins.txt differs from currently known active plugins."""
        txt_path = self.get_plugins_txt_path(plugin)
        if not txt_path or not txt_path.is_file():
            return False
        try:
            prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)
            hardcoded = [
                h.strip() for h in (plugin.deploy_order.hardcoded_masters or []) if h.strip()
            ]
            hardcoded_lower = {h.lower() for h in hardcoded}

            disk_entries: list[tuple[str, bool]] = []
            for name, is_en in _read_plugin_entries(txt_path, prefix_asterisk):
                lower = name.lower()
                if lower in hardcoded_lower:
                    is_en = True
                disk_entries.append((lower, is_en))

            active = self.discover_active_plugins(plugin, profile_id=profile_id)
            dmm_entries: list[tuple[str, bool]] = []
            for p in active:
                is_en = bool(p.get("enabled", True))
                is_omitted = bool(p.get("is_omitted", False))
                if is_omitted:
                    continue
                if not is_en and not prefix_asterisk:
                    continue
                dmm_entries.append((p["filename"].lower(), is_en))

            return disk_entries != dmm_entries
        except Exception as e:
            logger.debug("Failed checking external modification for %s: %s", txt_path, e)
            return False

    def import_from_plugins_txt(self, plugin: BaseGamePlugin, profile_id: str | None = None) -> int:
        """Import load order from on-disk plugins.txt into SQLite (e.g. after LOOT run)."""
        txt_path = self.get_plugins_txt_path(plugin)
        if not txt_path or not txt_path.is_file():
            raise FileNotFoundError(f"Bethesda plugins file not found: {txt_path}")

        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)

        with resolve_deployment_lock(domain, db=self._db):
            prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)
            hardcoded = [
                h.strip() for h in (plugin.deploy_order.hardcoded_masters or []) if h.strip()
            ]
            hardcoded_lower = {h.lower(): h for h in hardcoded}

            parsed_entries: list[tuple[str, bool]] = []
            seen_names_lower: set[str] = set()

            for name, is_en in _read_plugin_entries(txt_path, prefix_asterisk):
                lower = name.lower()
                if lower in hardcoded_lower:
                    is_en = True

                if lower not in seen_names_lower:
                    seen_names_lower.add(lower)
                    parsed_entries.append((name, is_en))

            # Discover known plugins in DMM
            known_active_plugins = self.discover_active_plugins(plugin, profile_id=prof_id)
            name_to_info = {p["filename"].lower(): p for p in known_active_plugins}

            step = getattr(plugin.deploy_order, "step_size", 10) or 10
            entries: list[tuple[str, int, int, str | None, str]] = []
            mod_order_updates: dict[str, int] = {}
            current_order = step

            # 1. Any mandatory hardcoded masters omitted from plugins.txt stay at the top (HEAD)
            for h_name in hardcoded:
                h_lower = h_name.lower()
                if h_lower not in seen_names_lower and h_lower in name_to_info:
                    entries.append((h_name, current_order, 1, None, "HEAD"))
                    seen_names_lower.add(h_lower)
                    current_order += step

            # 2. Add parsed entries in exact listed sequence
            for name, is_en in parsed_entries:
                lower = name.lower()
                info = name_to_info.get(lower)
                mod_uid = info.get("mod_uid") if info else None
                tier = info.get("tier", "BODY") if info else "BODY"

                order_idx = current_order
                current_order += step

                entries.append((name, order_idx, 1 if is_en else 0, mod_uid, str(tier)))

                if mod_uid and mod_uid not in mod_order_updates:
                    mod_order_updates[mod_uid] = order_idx

            # 3. Reconcile known plugins omitted from plugins.txt
            for lower, p_info in name_to_info.items():
                if lower not in seen_names_lower:
                    name = p_info["filename"]
                    is_en = lower in hardcoded_lower or bool(p_info.get("is_hardcoded", False))
                    mod_uid = p_info.get("mod_uid")

                    order_idx = current_order
                    current_order += step

                    entries.append(
                        (
                            name,
                            order_idx,
                            1 if is_en else 0,
                            mod_uid,
                            "HEAD" if is_en else "OMITTED",
                        )
                    )

            # 4. Prepare batch orders for parent mods
            batch_orders: list[tuple[str, str, int, int]] = []
            if mod_order_updates:
                batch_orders = [
                    (mid, "BODY", idx, m_order)
                    for idx, (mid, m_order) in enumerate(mod_order_updates.items(), start=1)
                ]

            # 5. Atomically persist to database
            if hasattr(self._db, "deploy_order"):
                self._db.deploy_order.persist_imported_plugin_orders(
                    domain, prof_id, entries, batch_orders, replace=True
                )

            return len(parsed_entries)


__all__ = ["PluginsTxtSyncService"]
