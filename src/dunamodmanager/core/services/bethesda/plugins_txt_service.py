"""Bethesda plugins.txt and loadorder.txt synchronization service."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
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
    IncompletePluginDiscoveryError,
    LoadOrderDependencyConfirmation,
    LoadOrderValidationError,
    LoadOrderValidationReport,
    PendingRecoveryError,
    PluginDecodingError,
    PluginStateReadError,
)
from dunamodmanager.core.services.manifest.row_utils import _extract_profile_id_from_row
from dunamodmanager.core.staging import build_staging_index, get_mod_staging_dir
from dunamodmanager.core.utils.atomic_io import (
    PendingBackupRotation,
    abort_backup_rotation,
    atomic_write_json,
    atomic_write_text,
    commit_backup_rotation,
    discard_pending_backup_rotation_after_target_rollback,
    fsync_directory,
    pending_backup_journal_path,
    prepare_backup_rotation,
    reconcile_file_backups,
    restore_file_backups,
    snapshot_file_backups,
)
from dunamodmanager.core.utils.fs import atomic_write_bytes, safe_rmtree

if TYPE_CHECKING:
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

logger = logging.getLogger(__name__)

_PLUGIN_EXTENSIONS = (".esm", ".esp", ".esl")
_PUB_JOURNAL_FILENAME = ".dmm_bethesda_publication_journal.json"
_REVISION_SIDECAR_FILENAME = ".dmm_bethesda_revision.json"
_SNAPSHOT_DIR_NAME = ".dmm_bethesda_snapshots"
_RECOVERY_PREFIX = ".dmm_bethesda_recovery_"
_JOURNAL_VERSION = 1


@dataclass
class _ListFilePlan:
    path: Path
    content: str
    retention: int
    staged_path: Path | None = None
    existed_originally: bool = False
    original_bytes: bytes | None = None
    original_stat_id: tuple[int, int] | None = None
    original_sha256: str | None = None
    published_bytes: bytes | None = None
    published_stat_id: tuple[int, int] | None = None
    published_sha256: str | None = None
    original_backups: dict[Path, bytes] = field(default_factory=dict)
    rotation_plan: PendingBackupRotation | None = None
    rotation_committed: bool = False
    committed: bool = False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _lstat_regular_identity(path: Path) -> tuple[bool, tuple[int, int] | None, bool]:
    """Return (exists, (st_dev, st_ino) if regular file, is_symlink) without following links."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return (False, None, False)
    is_link = stat.S_ISLNK(st.st_mode)
    if is_link or not stat.S_ISREG(st.st_mode):
        return (True, None, is_link)
    return (True, (st.st_dev, st.st_ino), False)


def _matches_snapshot(
    path: Path, expected_id: tuple[int, int] | None, expected_sha: str | None
) -> bool:
    """Return True if path is a regular file matching both stat identity and SHA-256 digest."""
    exists, stat_id, is_link = _lstat_regular_identity(path)
    if not exists or is_link or stat_id is None:
        return False
    if expected_id is not None and stat_id != expected_id:
        return False
    if expected_sha is not None:
        try:
            current_sha = _sha256_bytes(path.read_bytes())
        except OSError as err:
            logger.debug("Could not read %s while verifying file ownership: %s", path, err)
            return False
        if current_sha != expected_sha:
            return False
    return True


def _is_absent_or_expected_original(
    path: Path,
    existed_originally: bool,
    original_stat_id: tuple[int, int] | None,
    original_sha256: str | None,
) -> bool:
    exists, stat_id, is_link = _lstat_regular_identity(path)
    if not existed_originally:
        return not exists
    if not exists or is_link or stat_id is None:
        return False
    if original_stat_id is not None and stat_id != original_stat_id:
        return False
    if original_sha256 is not None:
        try:
            return _sha256_bytes(path.read_bytes()) == original_sha256
        except OSError as err:
            logger.debug("Could not hash %s during journal reconciliation: %s", path, err)
            return False
    return True


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as err:
        logger.debug("Failed unlinking %s: %s", path, err)


def _read_plugin_entries(path: Path, prefix_asterisk: bool) -> list[tuple[str, bool]]:
    """Parse plugin entries strictly as UTF-8 (with optional BOM)."""
    raw_bytes = path.read_bytes()
    try:
        text = raw_bytes.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError as err:
        raise PluginDecodingError(
            f"Plugin list file '{path}' contains invalid UTF-8 bytes at position "
            f"{err.start}: {err.reason}"
        ) from err

    entries: list[tuple[str, bool]] = []
    for line in text.splitlines():
        name = line.strip()
        if not name or name.startswith(("#", ";")):
            continue
        marked_active = name.startswith("*")
        if marked_active:
            name = name[1:].strip()
        if name:
            entries.append((name, marked_active or not prefix_asterisk))
    return entries


def _index_data_paths(data_dir: Path, *, strict: bool = False) -> dict[str, Path]:
    """Index entries in data_dir by lowercase filename.

    When strict=True, missing directories and partial/full enumeration errors raise
    IncompletePluginDiscoveryError so callers never publish from incomplete inventory.
    """
    if strict:
        try:
            exists = data_dir.exists()
        except OSError as err:
            raise IncompletePluginDiscoveryError(
                f"Cannot inspect plugin directory '{data_dir}': {err}"
            ) from err
        if not exists or not data_dir.is_dir():
            raise IncompletePluginDiscoveryError(
                f"Plugin data directory is missing or unavailable: '{data_dir}'"
            )
    try:
        entries = list(data_dir.iterdir())
    except FileNotFoundError as err:
        if strict:
            raise IncompletePluginDiscoveryError(
                f"Plugin data directory is missing: '{data_dir}'"
            ) from err
        return {}
    except OSError as err:
        if strict:
            raise IncompletePluginDiscoveryError(
                f"Incomplete scan of plugin directory '{data_dir}': {err}"
            ) from err
        logger.debug("Could not index plugin directory %s: %s", data_dir, err)
        return {}
    return {path.name.lower(): path for path in entries}


def _resolve_data_plugin(path: Path, paths_by_name: dict[str, Path]) -> Path | None:
    if path.is_file():
        return path
    alternate = paths_by_name.get(path.name.lower())
    return (
        alternate if alternate is not None and alternate != path and alternate.is_file() else None
    )


def _canonical_db_rows(rows: list[Any]) -> list[tuple[str, int, int, str | None, str]]:
    """Normalize plugin_load_order rows into a sorted deterministic list of tuples."""
    normalized: list[tuple[str, int, int, str | None, str]] = []
    for r in rows:
        if isinstance(r, (list, tuple)):
            normalized.append(
                (
                    str(r[0]),
                    int(r[1]),
                    int(r[2]),
                    str(r[3]) if r[3] is not None else None,
                    str(r[4] or "BODY"),
                )
            )
        else:
            normalized.append(
                (
                    str(r["plugin_name"]),
                    int(r["load_index"]),
                    int(r["enabled"]),
                    str(r["mod_uid"]) if r["mod_uid"] is not None else None,
                    str(r["tier"] or "BODY"),
                )
            )
    normalized.sort(key=lambda item: (item[1], item[0].casefold()))
    return normalized


def _db_order_digest(rows: list[Any]) -> str:
    payload = [
        [name.casefold(), idx, enabled, tier]
        for name, idx, enabled, _mod_uid, tier in _canonical_db_rows(rows)
    ]
    return _sha256_bytes(json.dumps(payload, separators=(",", ":")).encode("utf-8"))


def _db_rows_match(left: list[Any], right: list[Any]) -> bool:
    norm_left = [(n.casefold(), i, e, m, t) for n, i, e, m, t in _canonical_db_rows(left)]
    norm_right = [(n.casefold(), i, e, m, t) for n, i, e, m, t in _canonical_db_rows(right)]
    return norm_left == norm_right


def _is_same_timestamp(current: float, expected: float, tolerance: float = 0.01) -> bool:
    return abs(current - expected) <= tolerance


def _stat_id_to_json(stat_id: tuple[int, int] | None) -> list[int] | None:
    return [stat_id[0], stat_id[1]] if stat_id is not None else None


def _json_to_stat_id(value: Any) -> tuple[int, int] | None:
    if (
        isinstance(value, list)
        and len(value) == 2
        and isinstance(value[0], int)
        and not isinstance(value[0], bool)
        and isinstance(value[1], int)
        and not isinstance(value[1], bool)
    ):
        return (value[0], value[1])
    return None


def _validate_snapshot_child(snapshot_dir: Path, name: str | None) -> Path | None:
    if not name or not isinstance(name, str):
        return None
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return None
    candidate = snapshot_dir / name
    try:
        resolved = candidate.resolve(strict=False)
        root_resolved = snapshot_dir.resolve(strict=False)
    except (OSError, ValueError) as err:
        logger.debug("Invalid snapshot path %s: %s", candidate, err)
        return None
    if not resolved.is_relative_to(root_resolved):
        return None
    return candidate


def _write_snapshot_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, data)


def _atomic_write_journal_or_direct(path: Path, content: str) -> None:
    try:
        atomic_write_text(path, content)
    except OSError as atomic_err:
        logger.warning("Atomic recovery ledger write failed at %s: %s", path, atomic_err)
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

        dep_root = plugin.deployment_root
        if not dep_root:
            return None
        game_id = plugin.domain_name or plugin.game_id
        candidate = dep_root / f"{game_id}.ccc"
        if candidate.is_file():
            return candidate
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
    def _journal_dirs_for_plugin(cls, plugin: BaseGamePlugin) -> list[Path]:
        dirs: list[Path] = []
        txt_path = cls._resolve_list_path(plugin, plugin.deploy_order.plugins_txt_path)
        lo_path = cls._resolve_list_path(plugin, plugin.deploy_order.loadorder_txt_path)
        for p in (txt_path, lo_path):
            if p is not None and p.parent not in dirs:
                dirs.append(p.parent)
        return dirs

    @staticmethod
    def _publication_journal_path(journal_dir: Path) -> Path:
        return journal_dir / _PUB_JOURNAL_FILENAME

    @staticmethod
    def _revision_sidecar_path(journal_dir: Path) -> Path:
        return journal_dir / _REVISION_SIDECAR_FILENAME

    @staticmethod
    def _snapshot_root(journal_dir: Path) -> Path:
        return journal_dir / _SNAPSHOT_DIR_NAME

    @staticmethod
    def _find_recovery_ledgers(journal_dir: Path) -> list[Path]:
        if not journal_dir.is_dir():
            return []
        try:
            return sorted(
                path
                for path in journal_dir.iterdir()
                if path.name.startswith(_RECOVERY_PREFIX)
                and path.name.endswith(".json")
                and path.is_file()
            )
        except OSError as err:
            logger.error("Failed scanning recovery ledgers in %s: %s", journal_dir, err)
            raise PendingRecoveryError(
                f"Cannot inspect recovery ledgers in '{journal_dir}': {err}"
            ) from err

    def get_pending_recovery_ledgers(self, plugin: BaseGamePlugin) -> list[Path]:
        """Return unresolved recovery ledger paths belonging to this plugin's output directories."""
        ledgers: list[Path] = []
        for jdir in self._journal_dirs_for_plugin(plugin):
            for path in self._find_recovery_ledgers(jdir):
                if path not in ledgers:
                    ledgers.append(path)
        return ledgers

    def _load_revision_state(
        self, journal_dir: Path, domain: str, profile_id: str
    ) -> dict[str, Any] | None:
        rev_path = self._revision_sidecar_path(journal_dir)
        if not rev_path.is_file():
            return None
        try:
            data = json.loads(rev_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            logger.debug("Could not read revision sidecar %s: %s", rev_path, err)
            return None
        if not isinstance(data, dict):
            return None
        entries = data.get("profiles")
        if not isinstance(entries, dict):
            return None
        key = f"{domain}:{profile_id}"
        entry = entries.get(key)
        return entry if isinstance(entry, dict) else None

    def _save_revision_state(
        self,
        journal_dir: Path,
        domain: str,
        profile_id: str,
        *,
        revision: str,
        plugins_sha256: str | None,
        loadorder_sha256: str | None,
        db_order_digest: str,
    ) -> None:
        rev_path = self._revision_sidecar_path(journal_dir)
        data: dict[str, Any] = {"version": 1, "profiles": {}}
        if rev_path.is_file():
            try:
                existing = json.loads(rev_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and isinstance(existing.get("profiles"), dict):
                    data = existing
            except (OSError, ValueError) as err:
                logger.debug("Replacing unreadable revision sidecar %s: %s", rev_path, err)
        data["profiles"][f"{domain}:{profile_id}"] = {
            "revision": revision,
            "plugins_sha256": plugins_sha256,
            "loadorder_sha256": loadorder_sha256,
            "db_order_digest": db_order_digest,
            "updated_at": int(time.time()),
        }
        atomic_write_json(rev_path, data, indent=2)

    @classmethod
    def _read_installed_creations(
        cls,
        plugin: BaseGamePlugin,
        paths_by_name: dict[str, Path] | None = None,
        *,
        strict_data_scan: bool = False,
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
                paths_by_name = _index_data_paths(data_dir, strict=strict_data_scan)
            installed = []
            for name, _ in entries:
                if name.lower() not in paths_by_name:
                    continue
                path = _resolve_data_plugin(data_dir / name, paths_by_name)
                if path is not None:
                    installed.append(path)
            return installed
        except PluginDecodingError:
            raise
        except IncompletePluginDiscoveryError:
            raise
        except OSError as error:
            logger.debug("Could not resolve installed Creation Club plugins: %s", error)
            if strict_data_scan:
                raise IncompletePluginDiscoveryError(
                    f"Could not resolve installed Creation Club plugins: {error}"
                ) from error
            return []

    @classmethod
    def _get_implicit_plugins(
        cls,
        plugin: BaseGamePlugin,
        paths_by_name: dict[str, Path] | None = None,
        *,
        strict_data_scan: bool = False,
    ) -> tuple[list[str], set[str], set[str], dict[str, Path]]:
        """Return unified implicit activation state: (ordered_names, hardcoded_set, ccc_set, paths).

        Hardcoded required masters remain implicit even if absent on disk; optional masters
        and Creation Club (.ccc) entries become implicit strictly when physically installed.
        """
        optional = plugin.deploy_order.optional_masters
        optional_lower = {name.strip().casefold() for name in optional}
        data_dir = cls.get_data_dir(plugin)
        needs_paths = bool(optional) or cls.get_ccc_file_path(plugin) is not None
        if paths_by_name is None and needs_paths:
            paths_by_name = _index_data_paths(data_dir, strict=strict_data_scan)
        resolved_paths = paths_by_name or {}

        hardcoded_order: list[str] = []
        hardcoded_set: set[str] = set()
        for name in plugin.deploy_order.hardcoded_masters:
            lower = name.strip().casefold()
            if not lower or lower in optional_lower or lower in hardcoded_set:
                continue
            hardcoded_set.add(lower)
            hardcoded_order.append(lower)

        for name in optional:
            lower = name.strip().casefold()
            if not lower or lower in hardcoded_set:
                continue
            if _resolve_data_plugin(data_dir / name, resolved_paths) is not None:
                hardcoded_set.add(lower)
                hardcoded_order.append(lower)

        ccc_order: list[str] = []
        ccc_set: set[str] = set()
        for path in cls._read_installed_creations(
            plugin, resolved_paths if needs_paths else None, strict_data_scan=strict_data_scan
        ):
            lower = path.name.casefold()
            if lower not in hardcoded_set and lower not in ccc_set:
                ccc_set.add(lower)
                ccc_order.append(lower)

        implicit_order = list(dict.fromkeys([*hardcoded_order, *ccc_order]))
        return implicit_order, hardcoded_set, ccc_set, resolved_paths

    @classmethod
    def _read_activation_entries(
        cls,
        plugin: BaseGamePlugin,
        *,
        paths_by_name: dict[str, Path] | None = None,
        raise_on_error: bool = False,
        strict_data_scan: bool = False,
    ) -> tuple[list[tuple[str, bool]] | None, list[str]]:
        """Read explicit activation and preserve engine implicit-master order."""
        implicit_order, _hardcoded, _ccc, _paths = cls._get_implicit_plugins(
            plugin, paths_by_name=paths_by_name, strict_data_scan=strict_data_scan
        )
        explicit: list[tuple[str, bool]] | None = None
        plugins_path = cls.get_plugins_txt_path(plugin)
        if plugins_path is not None:
            try:
                explicit = _read_plugin_entries(
                    plugins_path, plugin.deploy_order.prefix_active_asterisk
                )
            except FileNotFoundError:
                explicit = None
            except PluginDecodingError:
                raise
            except OSError as error:
                if raise_on_error:
                    raise PluginStateReadError(
                        f"Could not read plugin activation file '{plugins_path}': {error}"
                    ) from error
                logger.debug("Could not read plugin activation list: %s", error)
        return explicit, implicit_order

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

    def _read_saved_plugin_rows(self, domain: str, prof_id: str) -> dict[str, dict[str, Any]]:
        """Read saved plugin_load_order rows, propagating storage failures."""
        saved_plugins: dict[str, dict[str, Any]] = {}
        if not hasattr(self._db, "deploy_order"):
            return saved_plugins
        try:
            if hasattr(self._db.deploy_order, "get_plugin_load_orders"):
                rows = self._db.deploy_order.get_plugin_load_orders(domain, prof_id)
                for r in rows:
                    saved_plugins[str(r["plugin_name"]).lower()] = dict(r)
            elif hasattr(self._db.deploy_order, "get_plugin_order_map"):
                order_map = self._db.deploy_order.get_plugin_order_map(domain, prof_id)
                for k, v in order_map.items():
                    saved_plugins[k.lower()] = {
                        "plugin_name": k,
                        "load_index": v,
                        "order_index": v,
                        "enabled": 1,
                        "mod_uid": None,
                        "tier": "BODY",
                    }
        except Exception as err:
            logger.error(
                "Failed reading saved plugin_load_order for %s (%s): %s", domain, prof_id, err
            )
            raise
        return saved_plugins

    def _read_raw_saved_rows(self, domain: str, prof_id: str) -> list[Any]:
        if not hasattr(self._db, "deploy_order") or not hasattr(
            self._db.deploy_order, "get_plugin_load_orders"
        ):
            return []
        try:
            return list(self._db.deploy_order.get_plugin_load_orders(domain, prof_id))
        except Exception as err:
            logger.error(
                "Failed reading raw plugin_load_order rows for %s (%s): %s", domain, prof_id, err
            )
            raise

    def _capture_db_snapshot(self, domain: str, prof_id: str) -> dict[str, Any] | None:
        if not (
            hasattr(self._db, "deploy_order")
            and hasattr(self._db.deploy_order, "snapshot_plugin_load_orders")
        ):
            return None
        raw = self._db.deploy_order.snapshot_plugin_load_orders(domain, prof_id)
        if not isinstance(raw, dict):
            return None
        raw_rows = raw.get("rows")
        if not isinstance(raw_rows, (list, tuple)):
            return None
        return {"rows": [list(row) for row in raw_rows]}

    def capture_deployment_state(
        self,
        plugin: BaseGamePlugin,
        activating_mod_uids: frozenset[str],
        profile_id: str | None = None,
    ) -> BethesdaLoadOrderState:
        """Read the published plugin set; never walk unrelated staging payloads."""
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)
        saved_rows = self._read_raw_saved_rows(domain, prof_id)
        data_dir = self.get_data_dir(plugin)
        entries, implicit_order = self._read_activation_entries(
            plugin,
            paths_by_name=None,
            raise_on_error=True,
            strict_data_scan=data_dir.exists(),
        )
        has_prior_state = bool(saved_rows or entries or implicit_order)
        paths_all = _index_data_paths(data_dir, strict=has_prior_state or data_dir.exists())
        if data_dir.exists():
            # Refresh implicit plugins against the full strict scan snapshot
            implicit_order, _hc, _cc, _ = self._get_implicit_plugins(
                plugin, paths_by_name=paths_all, strict_data_scan=True
            )
        paths = {
            name: path
            for name, path in paths_all.items()
            if path.suffix.lower() in _PLUGIN_EXTENSIONS
        }
        implicit = set(implicit_order)
        active = (
            {name.lower() for name, enabled in entries if enabled} if entries is not None else None
        )
        saved_by_name = {str(row["plugin_name"]).lower(): dict(row) for row in saved_rows}
        names = list(implicit_order)
        seen_names = set(names)
        for source in ((name.casefold() for name, _ in entries or ()), paths):
            for name in source:
                if name not in seen_names:
                    seen_names.add(name)
                    names.append(name)

        order_path = self.get_loadorder_txt_path(plugin)
        use_companion_positions = True
        order_entries: list[tuple[str, bool]] = []
        if order_path is not None:
            try:
                lo_bytes = order_path.read_bytes()
            except FileNotFoundError:
                lo_bytes = None
            except OSError as err:
                raise PluginStateReadError(
                    f"Could not read companion load order file '{order_path}': {err}"
                ) from err
            if lo_bytes is not None:
                order_entries = _read_plugin_entries(order_path, False)
                journal_dirs = self._journal_dirs_for_plugin(plugin)
                rev_state = (
                    self._load_revision_state(journal_dirs[0], domain, prof_id)
                    if journal_dirs
                    else None
                )
                if rev_state is not None:
                    current_db_digest = _db_order_digest(saved_rows)
                    current_lo_sha = _sha256_bytes(lo_bytes)
                    # If DB advanced past the last common revision while loadorder.txt remained
                    # at the old revision, ignore the stale companion positions.
                    if (
                        rev_state.get("db_order_digest") != current_db_digest
                        and rev_state.get("loadorder_sha256") == current_lo_sha
                    ):
                        use_companion_positions = False

        positions = (
            {name.lower(): idx for idx, (name, _) in enumerate(order_entries)}
            if use_companion_positions
            else {}
        )
        records = []
        for idx, lower in enumerate(names):
            path = paths.get(lower, self.get_data_dir(plugin) / lower)
            row = saved_by_name.get(lower, {})
            if lower in implicit:
                enabled = True
            elif active is not None:
                enabled = lower in active
            else:
                enabled = bool(row.get("enabled", 1)) and row.get("tier") != "OMITTED"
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
                    "is_enabled": enabled,
                    "is_omitted": not enabled
                    and lower not in implicit
                    and row.get("tier") == "OMITTED"
                    and (active is None or lower not in active),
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
        for attr in ("profiles", "profile"):
            repo = getattr(self._db, attr, None)
            if repo is None or not hasattr(repo, "get_active_profile"):
                continue
            resolved = _extract_profile_id_from_row(repo.get_active_profile(game_id))
            if resolved:
                return resolved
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
        strict_discovery: bool = True,
    ) -> list[dict[str, Any]]:
        """Discover all active plugins in load-order sequence."""
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)
        data_dir = self.get_data_dir(plugin)
        data_subdir = plugin.deploy_order.data_subdir or "Data"
        header_format = plugin.deploy_order.bethesda_header_format
        prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)

        known_plugins: dict[str, dict[str, Any]] = {}

        # Scan Data/ directory up front so all steps share a single consistent snapshot.
        data_paths_by_name = _index_data_paths(data_dir, strict=strict_discovery)

        # Unified implicit-activation rule (hardcoded masters, installed optionals, installed .ccc)
        implicit_order, hardcoded_set, ccc_set, _ = self._get_implicit_plugins(
            plugin, paths_by_name=data_paths_by_name, strict_data_scan=strict_discovery
        )
        implicit_set = set(implicit_order)
        optional_lower = {name.strip().casefold() for name in plugin.deploy_order.optional_masters}
        all_implicit_display = {
            name.strip().casefold(): name.strip()
            for name in (
                *plugin.deploy_order.hardcoded_masters,
                *plugin.deploy_order.optional_masters,
            )
            if name.strip()
        }

        # 1. Required base masters and installed optional masters
        for lower in implicit_order:
            if lower in hardcoded_set:
                display_name = all_implicit_display.get(lower, lower)
                expected_path = data_dir / display_name
                file_path = _resolve_data_plugin(expected_path, data_paths_by_name)
                if file_path is None and lower in optional_lower:
                    continue
                hdr, hdr_err = (
                    self.header_parser.parse_header_with_error(
                        file_path, header_format=header_format
                    )
                    if file_path is not None
                    else (None, f"File does not exist: {expected_path}")
                )
                known_plugins[lower] = {
                    "filename": file_path.name if file_path is not None else display_name,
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
                    "is_omitted": False,
                    "order_index": 0,
                    "tier": "HEAD",
                    "file_path": file_path,
                    "deployed_path": file_path,
                    "intra_mod_index": 0,
                }
            elif lower in ccc_set:
                file_path = data_paths_by_name.get(lower)
                if file_path is None or not file_path.is_file():
                    continue
                hdr, hdr_err = self.header_parser.parse_header_with_error(
                    file_path, header_format=header_format
                )
                suffix = file_path.suffix.lower()
                is_master = suffix in (".esm", ".esl") or (hdr.is_master if hdr else True)
                is_light = hdr.is_light if hdr else suffix == ".esl"
                is_medium = bool(hdr.is_medium) if hdr else False
                known_plugins[lower] = {
                    "filename": file_path.name,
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
                    "is_omitted": False,
                    "order_index": 0,
                    "tier": "HEAD",
                    "file_path": file_path,
                    "deployed_path": file_path,
                    "intra_mod_index": 0,
                }

        # 2. Active DMM Managed Mods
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

            discovered_in_mod: list[tuple[Path, Path | None, bool]] = []
            has_patterns = bool(getattr(plugin.deploy_order, "target_patterns", None))
            data_sub_lower = data_subdir.strip("/\\").lower() if data_subdir else ""

            for staging_dir in staging_dirs:
                if not staging_dir or not staging_dir.is_dir():
                    continue

                dir_items: list[tuple[Path, Path | None, bool]] = []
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
                            if ext not in _PLUGIN_EXTENSIONS:
                                continue
                            full_p = Path(root) / f
                            rel_p = full_p.relative_to(staging_dir)
                            rel_str = rel_p.as_posix()
                            if has_patterns and plugin.deploy_order.is_orderable_path(rel_str):
                                deployed_cand = data_dir / f
                                dir_items.append((full_p, deployed_cand, False))
                            elif not has_patterns:
                                parts = rel_p.parts
                                if len(parts) == 1 or (
                                    len(parts) == 2
                                    and data_sub_lower
                                    and parts[0].lower() == data_sub_lower
                                ):
                                    deployed_cand = data_dir / f
                                    dir_items.append((full_p, deployed_cand, False))
                else:
                    for rec in manifest.deployed_files:
                        if rec.strategy == "superseded":
                            continue
                        dest = Path(rec.rel_path)
                        if dest.suffix.lower() in _PLUGIN_EXTENSIONS:
                            candidate = staging_dir / (rec.source_rel_path or rec.rel_path)
                            deployed_candidate = data_dir / dest.name
                            if (
                                candidate.is_file()
                                or deployed_candidate.is_symlink()
                                or deployed_candidate.exists()
                            ):
                                dir_items.append((candidate, deployed_candidate, True))

                discovered_in_mod.extend(dir_items)

            if not discovered_in_mod:
                continue

            mod_items: list[dict[str, Any]] = []
            for p, deployed_cand, has_manifest in discovered_in_mod:
                lower = p.name.lower()
                if lower in known_plugins and known_plugins[lower]["is_hardcoded"]:
                    continue

                deployed_exists = bool(
                    deployed_cand and (deployed_cand.is_symlink() or deployed_cand.exists())
                )
                if deployed_exists and deployed_cand is not None:
                    if not self._is_physical_winner(p, deployed_cand):
                        continue
                    active_path: Path | None = deployed_cand
                elif has_manifest:
                    # A deployed manifest record must exist physically in Data/; staging alone
                    # is not proof that the game can load the plugin.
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
                    "is_ccc": lower in ccc_set,
                    "is_unmanaged": False,
                    "mod_enabled": is_mod_enabled,
                    "enabled": is_mod_enabled,
                    "is_enabled": is_mod_enabled,
                    "is_omitted": False,
                    "order_index": order_idx,
                    "tier": tier,
                    "file_path": active_path,
                    "deployed_path": deployed_cand if deployed_exists else None,
                    "intra_mod_index": 0,
                }
                mod_items.append(item)

            if not mod_items:
                continue

            sorted_mod_items = self._sort_intra_mod_plugins(mod_items)
            for intra_idx, item in enumerate(sorted_mod_items):
                item["intra_mod_index"] = intra_idx
                known_plugins[item["filename"].lower()] = item
                mod_plugins.append(item)

        # 3. Unmanaged Plugins in Data/
        st_root = getattr(plugin, "staging_root", None)
        staging_root_path = Path(st_root).resolve() if st_root is not None else None
        game_staging_dir = config.get_game_staging_dir(domain).resolve()

        for entry in data_paths_by_name.values():
            try:
                if not entry.is_file() and not entry.is_symlink():
                    continue
            except OSError as err:
                if strict_discovery:
                    raise IncompletePluginDiscoveryError(
                        f"Could not inspect plugin entry '{entry}': {err}"
                    ) from err
                logger.debug("Failed inspecting %s: %s", entry, err)
                continue
            suffix = entry.suffix.lower()
            if suffix not in _PLUGIN_EXTENSIONS:
                continue
            lower = entry.name.lower()
            if lower in known_plugins:
                continue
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

            if entry.is_file() and not entry.is_symlink():
                try:
                    is_managed_file = False
                    if entry.stat().st_nlink > 1 and st_index.all_dirs:
                        for s_dir in st_index.all_dirs:
                            cand_s_file = s_dir / entry.name
                            if cand_s_file.is_file() and os.path.samefile(entry, cand_s_file):
                                is_managed_file = True
                                break
                            cand_data_file = s_dir / "Data" / entry.name
                            if cand_data_file.is_file() and os.path.samefile(entry, cand_data_file):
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

            known_plugins[lower] = {
                "filename": entry.name,
                "mod_uid": None,
                "header": hdr,
                "header_error": hdr_err,
                "is_master": is_master,
                "is_light": is_light,
                "is_medium": is_medium,
                "is_hardcoded": False,
                "is_ccc": lower in ccc_set,
                "is_unmanaged": True,
                "mod_enabled": True,
                "enabled": True,
                "is_enabled": True,
                "is_omitted": False,
                "order_index": 500 if is_master else 5000,
                "tier": "HEAD" if is_master else "BODY",
                "file_path": entry,
                "deployed_path": entry if (entry.is_symlink() or entry.exists()) else None,
                "intra_mod_index": 0,
            }

        # 4. Apply saved plugin_load_order overrides (propagate DB read errors!)
        saved_plugins = self._read_saved_plugin_rows(domain, prof_id)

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
                if (item.get("mod_uid") is None or use_saved_managed_order) and (
                    load_idx is not None
                ):
                    item["order_index"] = int(load_idx)
                if lower in implicit_set or item.get("is_hardcoded", False) or item.get("is_ccc"):
                    item["enabled"] = True
                    item["is_enabled"] = True
                    item["is_omitted"] = False
                else:
                    en_val = is_en and bool(item.get("enabled", True))
                    item["enabled"] = en_val
                    item["is_enabled"] = en_val
                    item["is_omitted"] = is_omitted

        # 5. Bidirectional reconciliation of external activation choices for unchanged providers.
        explicit, active_implicit = activation if activation is not None else (None, set())
        combined_implicit = implicit_set | set(active_implicit)
        if explicit is not None:
            for name, item in known_plugins.items():
                if name in combined_implicit or item.get("is_hardcoded") or item.get("is_ccc"):
                    item["enabled"] = item["is_enabled"] = True
                    item["is_omitted"] = False
                    continue
                mid = item.get("mod_uid")
                if mid is None or (
                    activating_mod_uids is not None
                    and mid not in activating_mod_uids
                    and bool(item.get("mod_enabled", True))
                ):
                    if name in explicit:
                        item["enabled"] = item["is_enabled"] = True
                        item["is_omitted"] = False
                    else:
                        item["enabled"] = item["is_enabled"] = False
                        if not prefix_asterisk:
                            item["is_omitted"] = True

        # 6. Engine Master Hoisting & Partitioning
        base_masters: list[dict[str, Any]] = []
        master_plugins: list[dict[str, Any]] = []
        regular_plugins: list[dict[str, Any]] = []

        for lower in implicit_order:
            item = known_plugins.get(lower)
            if item is not None and item not in base_masters:
                base_masters.append(item)

        for item in known_plugins.values():
            if item in base_masters:
                continue
            if item.get("is_hardcoded") or item.get("is_ccc"):
                base_masters.append(item)
            elif item["is_master"]:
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
            is_implicit = bool(p.get("is_hardcoded") or p.get("is_ccc") or p.get("implicit"))
            is_enabled = is_implicit or (
                bool(p.get("enabled", True)) and bool(p.get("is_enabled", True))
            )
            is_omitted = False if is_implicit else bool(p.get("is_omitted", False))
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

        for p in active_plugins:
            fname = p["filename"]
            fpath = p.get("file_path")
            fpath_obj = Path(fpath) if fpath else None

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

    def _check_recovery_gate(self, plugin: BaseGamePlugin, journal_dirs: list[Path]) -> None:
        ledgers: list[Path] = []
        for jdir in journal_dirs:
            for ledger in self._find_recovery_ledgers(jdir):
                if ledger not in ledgers:
                    ledgers.append(ledger)
        if ledgers:
            domain = plugin.domain_name or plugin.game_id
            paths_str = ", ".join(str(p) for p in ledgers)
            raise PendingRecoveryError(
                f"Unresolved Bethesda recovery ledger blocks publication for '{domain}': "
                f"{paths_str}. Reconcile or resolve recovery before retrying.",
                ledger_paths=tuple(str(p) for p in ledgers),
            )

    def _promote_journal_to_recovery(
        self,
        journal_dir: Path,
        journal_path: Path,
        journal_data: dict[str, Any],
        reasons: list[str],
    ) -> Path:
        op_id = str(journal_data.get("op_id") or uuid.uuid4().hex[:8])
        domain = str(journal_data.get("domain") or "")
        prof_id = str(journal_data.get("profile_id") or "default")
        recovery_ledger_path = journal_dir / f"{_RECOVERY_PREFIX}{op_id}.json"
        snap_dir_name = journal_data.get("snapshot_dir")
        pinned_dir = self._snapshot_root(journal_dir) / f"recovery_{op_id}"
        if snap_dir_name:
            src_snap = _validate_snapshot_child(
                self._snapshot_root(journal_dir), str(snap_dir_name)
            )
            if src_snap is not None and src_snap.is_dir() and not pinned_dir.exists():
                try:
                    src_snap.rename(pinned_dir)
                except OSError as err:
                    logger.warning("Could not promote snapshot dir %s: %s", src_snap, err)
                    pinned_dir = src_snap

        ledger_data = {
            "op_id": op_id,
            "domain": domain,
            "profile_id": prof_id,
            "timestamp": int(time.time()),
            "snapshot_dir": str(pinned_dir) if pinned_dir.exists() else None,
            "targets": journal_data.get("targets", []),
            "timestamps": journal_data.get("timestamps", []),
            "db_snapshot": journal_data.get("db_snapshot"),
            "failed_targets": [str(t.get("path")) for t in journal_data.get("targets", [])],
            "errors": reasons,
        }
        _atomic_write_journal_or_direct(recovery_ledger_path, json.dumps(ledger_data, indent=2))
        _safe_unlink(journal_path)
        fsync_directory(journal_dir)
        return recovery_ledger_path

    def reconcile_pending_operations(self, plugin: BaseGamePlugin) -> bool:
        """Reconcile any interrupted multi-target publication journal and backup rotations."""
        reconciled_any = False
        for jdir in self._journal_dirs_for_plugin(plugin):
            journal_path = self._publication_journal_path(jdir)
            if not journal_path.is_file():
                continue

            try:
                journal_data = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as err:
                logger.error("Unreadable publication journal at %s: %s", journal_path, err)
                raise PendingRecoveryError(
                    f"Unreadable Bethesda publication journal at '{journal_path}': {err}"
                ) from err

            if (
                not isinstance(journal_data, dict)
                or journal_data.get("version") != _JOURNAL_VERSION
            ):
                raise PendingRecoveryError(
                    f"Unsupported Bethesda publication journal format at '{journal_path}'"
                )

            domain = str(journal_data.get("domain") or (plugin.domain_name or plugin.game_id))
            prof_id = str(journal_data.get("profile_id") or "default")
            raw_targets = journal_data.get("targets") or []
            snap_dir_name = journal_data.get("snapshot_dir")
            snap_dir = (
                _validate_snapshot_child(self._snapshot_root(jdir), str(snap_dir_name))
                if snap_dir_name
                else None
            )

            target_states: list[tuple[dict[str, Any], str]] = []
            diverged_reasons: list[str] = []
            for entry in raw_targets:
                t_path = Path(str(entry["path"]))
                existed_orig = bool(entry.get("existed_originally"))
                orig_id = _json_to_stat_id(entry.get("original_stat_id"))
                orig_sha = entry.get("original_sha256")
                pub_id = _json_to_stat_id(entry.get("staged_stat_id"))
                pub_sha = entry.get("published_sha256")

                if _is_absent_or_expected_original(t_path, existed_orig, orig_id, orig_sha):
                    target_states.append((entry, "old"))
                elif _matches_snapshot(t_path, pub_id, pub_sha):
                    target_states.append((entry, "new"))
                else:
                    target_states.append((entry, "diverged"))
                    diverged_reasons.append(
                        f"Target '{t_path}' diverged externally after interruption"
                    )

            db_snapshot = journal_data.get("db_snapshot")
            new_db_entries = journal_data.get("new_db_entries")
            db_state = "unknown"
            if (
                hasattr(self._db, "deploy_order")
                and hasattr(self._db.deploy_order, "get_plugin_load_orders")
                and db_snapshot is not None
                and new_db_entries is not None
            ):
                current_rows = list(self._db.deploy_order.get_plugin_load_orders(domain, prof_id))
                old_rows = list(db_snapshot.get("rows") or [])
                if _db_rows_match(current_rows, new_db_entries):
                    db_state = "new"
                elif _db_rows_match(current_rows, old_rows):
                    db_state = "old"
                else:
                    db_state = "diverged"
                    diverged_reasons.append(
                        "Database plugin_load_order diverged after interruption"
                    )

            if diverged_reasons:
                ledger_path = self._promote_journal_to_recovery(
                    jdir, journal_path, journal_data, diverged_reasons
                )
                raise PendingRecoveryError(
                    f"Interrupted publication for '{domain}' cannot be reconciled automatically; "
                    f"recovery ledger saved at '{ledger_path}'",
                    ledger_paths=(str(ledger_path),),
                )

            all_new = all(state == "new" for _, state in target_states) and db_state in (
                "new",
                "unknown",
            )
            if all_new:
                # Commit phase already completed; finalize pending backup rotations and clean up.
                for entry, _ in target_states:
                    t_path = Path(str(entry["path"]))
                    reconcile_file_backups(t_path)
                    staged_str = entry.get("staged_path")
                    if staged_str:
                        staged_p = Path(str(staged_str))
                        staged_id = _json_to_stat_id(entry.get("staged_stat_id"))
                        exists, cur_id, is_link = _lstat_regular_identity(staged_p)
                        if exists and not is_link and (staged_id is None or cur_id == staged_id):
                            _safe_unlink(staged_p)
                _safe_unlink(journal_path)
                if snap_dir is not None and snap_dir.is_dir():
                    safe_rmtree(snap_dir, ignore_errors=True)
                fsync_directory(jdir)
                reconciled_any = True
                continue

            if db_state == "new":
                # DB already committed; refuse to roll back DB behind new state if files are mixed.
                ledger_path = self._promote_journal_to_recovery(
                    jdir,
                    journal_path,
                    journal_data,
                    ["Database committed while output files remained at prior generation"],
                )
                raise PendingRecoveryError(
                    f"Interrupted publication for '{domain}' has committed DB state with prior "
                    f"files; recovery ledger saved at '{ledger_path}'",
                    ledger_paths=(str(ledger_path),),
                )

            # Roll back cleanly to the coherent old generation.
            rollback_failures: list[str] = []
            rolled_back_targets: set[Path] = set()
            for entry, state in target_states:
                t_path = Path(str(entry["path"]))
                existed_orig = bool(entry.get("existed_originally"))
                pub_id = _json_to_stat_id(entry.get("staged_stat_id"))
                pub_sha = entry.get("published_sha256")
                if state == "new":
                    if not _matches_snapshot(t_path, pub_id, pub_sha):
                        rollback_failures.append(
                            f"Target '{t_path}' changed before rollback could restore it"
                        )
                        continue
                    try:
                        if existed_orig:
                            orig_snap_name = entry.get("original_snapshot")
                            orig_snap = (
                                _validate_snapshot_child(snap_dir, str(orig_snap_name))
                                if snap_dir is not None and orig_snap_name
                                else None
                            )
                            if orig_snap is None or not orig_snap.is_file():
                                raise OSError(f"Missing original snapshot for '{t_path}'")
                            atomic_write_bytes(t_path, orig_snap.read_bytes())
                        else:
                            t_path.unlink(missing_ok=True)
                            fsync_directory(t_path.parent)
                        rolled_back_targets.add(t_path)
                    except OSError as err:
                        logger.error(
                            "Failed rolling back %s during journal recovery: %s", t_path, err
                        )
                        rollback_failures.append(f"Failed restoring '{t_path}': {err}")

            # Restore any recorded legacy timestamps
            for ts_entry in reversed(journal_data.get("timestamps") or []):
                ts_path = Path(str(ts_entry["path"]))
                if ts_path.exists():
                    try:
                        os.utime(
                            ts_path, (float(ts_entry["orig_atime"]), float(ts_entry["orig_mtime"]))
                        )
                    except OSError as err:
                        logger.error(
                            "Failed restoring timestamp for %s during recovery: %s", ts_path, err
                        )
                        rollback_failures.append(
                            f"Failed restoring timestamp for '{ts_path}': {err}"
                        )

            # Restore DB if snapshot exists
            if (
                db_snapshot is not None
                and hasattr(self._db, "deploy_order")
                and hasattr(self._db.deploy_order, "restore_plugin_load_orders")
            ):
                try:
                    self._db.deploy_order.restore_plugin_load_orders(domain, prof_id, db_snapshot)
                except Exception as err:
                    logger.error("Failed restoring DB during journal recovery: %s", err)
                    rollback_failures.append(f"Failed restoring plugin_load_order: {err}")

            if rollback_failures:
                ledger_path = self._promote_journal_to_recovery(
                    jdir, journal_path, journal_data, rollback_failures
                )
                raise PendingRecoveryError(
                    f"Incomplete journal recovery for '{domain}'; ledger saved at '{ledger_path}'",
                    ledger_paths=(str(ledger_path),),
                )

            # Clean up owned temporaries and pending backup rotation journals
            for entry, _ in target_states:
                t_path = Path(str(entry["path"]))
                staged_str = entry.get("staged_path")
                if staged_str:
                    staged_p = Path(str(staged_str))
                    staged_id = _json_to_stat_id(entry.get("staged_stat_id"))
                    exists, cur_id, is_link = _lstat_regular_identity(staged_p)
                    if exists and not is_link and (staged_id is None or cur_id == staged_id):
                        _safe_unlink(staged_p)
                if t_path in rolled_back_targets:
                    discard_pending_backup_rotation_after_target_rollback(t_path)
                else:
                    reconcile_file_backups(t_path)

            _safe_unlink(journal_path)
            if snap_dir is not None and snap_dir.is_dir():
                safe_rmtree(snap_dir, ignore_errors=True)
            fsync_directory(jdir)
            reconciled_any = True

        # Also reconcile standalone pending backup rotation journals
        for path in (
            self.get_plugins_txt_path(plugin),
            self.get_loadorder_txt_path(plugin),
        ):
            if path is not None and pending_backup_journal_path(path).is_file():
                reconciled_any = reconcile_file_backups(path) or reconciled_any

        return reconciled_any

    def reconcile_recovery_ledger(
        self,
        plugin: BaseGamePlugin,
        ledger_path: Path,
        *,
        restore_originals: bool = True,
    ) -> bool:
        """Verify and retire an unresolved recovery ledger once recovery succeeds.

        Never overwrites files whose bytes/identity changed after the failed operation.
        """
        domain = plugin.domain_name or plugin.game_id
        with resolve_deployment_lock(domain, db=self._db):
            data = json.loads(ledger_path.read_text(encoding="utf-8"))
            snap_dir_raw = data.get("snapshot_dir")
            snap_dir = Path(str(snap_dir_raw)) if snap_dir_raw else None
            errors: list[str] = []

            if restore_originals:
                for entry in data.get("targets") or []:
                    t_path = Path(str(entry["path"]))
                    existed_orig = bool(entry.get("existed_originally"))
                    orig_id = _json_to_stat_id(entry.get("original_stat_id"))
                    orig_sha = entry.get("original_sha256")
                    pub_id = _json_to_stat_id(
                        entry.get("published_stat_id") or entry.get("staged_stat_id")
                    )
                    pub_sha = entry.get("published_sha256")

                    if _is_absent_or_expected_original(t_path, existed_orig, orig_id, orig_sha):
                        continue
                    # Atomic rollback replaces the inode while preserving original bytes.
                    if (
                        existed_orig
                        and orig_sha is not None
                        and _matches_snapshot(t_path, None, orig_sha)
                    ):
                        continue
                    if not _matches_snapshot(t_path, pub_id, pub_sha):
                        errors.append(
                            f"Target '{t_path}' was edited externally; refusing to overwrite"
                        )
                        continue
                    try:
                        if existed_orig:
                            orig_name = entry.get("original_snapshot")
                            if snap_dir is None or not orig_name:
                                raise OSError(f"No pinned original snapshot for '{t_path}'")
                            orig_file = _validate_snapshot_child(snap_dir, str(orig_name))
                            if orig_file is None or not orig_file.is_file():
                                raise OSError(f"Pinned original snapshot missing for '{t_path}'")
                            atomic_write_bytes(t_path, orig_file.read_bytes())
                        else:
                            t_path.unlink(missing_ok=True)
                            fsync_directory(t_path.parent)
                    except OSError as err:
                        logger.error("Failed restoring %s from recovery ledger: %s", t_path, err)
                        errors.append(f"Failed restoring '{t_path}': {err}")

                for ts_entry in reversed(data.get("timestamps") or []):
                    ts_path = Path(str(ts_entry["path"]))
                    orig_atime = float(ts_entry["orig_atime"])
                    orig_mtime = float(ts_entry["orig_mtime"])
                    if not ts_path.exists():
                        continue
                    try:
                        os.utime(ts_path, (orig_atime, orig_mtime))
                        actual_mtime = ts_path.stat().st_mtime
                        if not _is_same_timestamp(actual_mtime, orig_mtime):
                            errors.append(f"Timestamp mismatch after restoring '{ts_path}'")
                    except OSError as err:
                        logger.error(
                            "Failed restoring timestamp for %s from recovery ledger: %s",
                            ts_path,
                            err,
                        )
                        errors.append(f"Failed restoring timestamp for '{ts_path}': {err}")

            if errors:
                raise PendingRecoveryError(
                    f"Recovery ledger '{ledger_path}' could not be retired: {'; '.join(errors)}",
                    ledger_paths=(str(ledger_path),),
                )

            if restore_originals:
                for entry in data.get("targets") or []:
                    t_path = Path(str(entry["path"]))
                    discard_pending_backup_rotation_after_target_rollback(t_path)

            _safe_unlink(ledger_path)
            if snap_dir is not None and snap_dir.is_dir():
                safe_rmtree(snap_dir, ignore_errors=True)
            fsync_directory(ledger_path.parent)
            return True

    def _pin_recovery_bundle(
        self,
        journal_dir: Path,
        op_id: str,
        domain: str,
        prof_id: str,
        plans: list[_ListFilePlan],
        timestamp_records: list[dict[str, Any]],
        db_snapshot: dict[str, Any] | None,
        failed_targets: list[str],
        errors: list[str],
        ownership_conflicts: list[str],
        timestamp_failures: list[str],
    ) -> Path:
        """Persist exact recovery snapshots outside ordinary rotating backup slots."""
        snap_dir = self._snapshot_root(journal_dir) / f"recovery_{op_id}"
        target_meta: list[dict[str, Any]] = []
        try:
            snap_dir.mkdir(parents=True, exist_ok=True)
            for idx, plan in enumerate(plans):
                orig_name: str | None = None
                pub_name: str | None = None
                if plan.existed_originally and plan.original_bytes is not None:
                    orig_name = f"orig_{idx}_{plan.path.name}"
                    _write_snapshot_bytes(snap_dir / orig_name, plan.original_bytes)
                if plan.published_bytes is not None:
                    pub_name = f"pub_{idx}_{plan.path.name}"
                    _write_snapshot_bytes(snap_dir / pub_name, plan.published_bytes)
                target_meta.append(
                    {
                        "path": str(plan.path),
                        "existed_originally": plan.existed_originally,
                        "original_snapshot": orig_name,
                        "original_stat_id": _stat_id_to_json(plan.original_stat_id),
                        "original_sha256": plan.original_sha256,
                        "published_snapshot": pub_name,
                        "published_stat_id": _stat_id_to_json(plan.published_stat_id),
                        "published_sha256": plan.published_sha256,
                    }
                )
        except OSError as snap_err:
            logger.error(
                "Could not write all pinned recovery snapshots in %s: %s", snap_dir, snap_err
            )
            errors.append(f"Snapshot pinning warning: {snap_err}")

        recovery_ledger_path = journal_dir / f"{_RECOVERY_PREFIX}{op_id}.json"
        ledger_data = {
            "op_id": op_id,
            "domain": domain,
            "profile_id": prof_id,
            "timestamp": int(time.time()),
            "snapshot_dir": str(snap_dir) if snap_dir.is_dir() else None,
            "targets": target_meta,
            "timestamps": timestamp_records,
            "db_snapshot": db_snapshot,
            "failed_targets": failed_targets,
            "ownership_conflicts": ownership_conflicts,
            "timestamp_failures": timestamp_failures,
            "errors": errors,
        }
        _atomic_write_journal_or_direct(recovery_ledger_path, json.dumps(ledger_data, indent=2))
        return recovery_ledger_path

    def _prepare_and_write_journal(
        self,
        journal_dir: Path,
        op_id: str,
        domain: str,
        prof_id: str,
        plans: list[_ListFilePlan],
        timestamp_records: list[dict[str, Any]],
        db_snapshot: dict[str, Any] | None,
        new_db_entries: list[tuple[str, int, int, str | None, str]] | None,
    ) -> tuple[Path, Path]:
        snap_dir_name = f"op_{op_id}"
        snap_dir = self._snapshot_root(journal_dir) / snap_dir_name
        snap_dir.mkdir(parents=True, exist_ok=True)
        targets_payload: list[dict[str, Any]] = []
        for idx, plan in enumerate(plans):
            orig_name: str | None = None
            pub_name: str | None = None
            if plan.existed_originally and plan.original_bytes is not None:
                orig_name = f"orig_{idx}_{plan.path.name}"
                _write_snapshot_bytes(snap_dir / orig_name, plan.original_bytes)
            if plan.published_bytes is not None:
                pub_name = f"pub_{idx}_{plan.path.name}"
                _write_snapshot_bytes(snap_dir / pub_name, plan.published_bytes)
            targets_payload.append(
                {
                    "path": str(plan.path),
                    "existed_originally": plan.existed_originally,
                    "original_snapshot": orig_name,
                    "original_stat_id": _stat_id_to_json(plan.original_stat_id),
                    "original_sha256": plan.original_sha256,
                    "staged_path": str(plan.staged_path) if plan.staged_path else None,
                    "staged_stat_id": _stat_id_to_json(plan.published_stat_id),
                    "published_snapshot": pub_name,
                    "published_sha256": plan.published_sha256,
                    "retention": plan.retention,
                }
            )
        journal_path = self._publication_journal_path(journal_dir)
        journal_payload = {
            "version": _JOURNAL_VERSION,
            "op_id": op_id,
            "domain": domain,
            "profile_id": prof_id,
            "timestamp": int(time.time()),
            "snapshot_dir": snap_dir_name,
            "targets": targets_payload,
            "timestamps": timestamp_records,
            "db_snapshot": db_snapshot,
            "new_db_entries": (
                [list(entry) for entry in new_db_entries] if new_db_entries is not None else None
            ),
        }
        atomic_write_json(journal_path, journal_payload, indent=2)
        return journal_path, snap_dir

    def _stage_list_plans(self, plans: list[_ListFilePlan]) -> None:
        try:
            for plan in plans:
                plan.path.parent.mkdir(parents=True, exist_ok=True)
                reconcile_file_backups(plan.path)
                exists, stat_id, is_link = _lstat_regular_identity(plan.path)
                if exists and not is_link and stat_id is not None:
                    plan.existed_originally = True
                    plan.original_stat_id = stat_id
                    plan.original_bytes = plan.path.read_bytes()
                    plan.original_sha256 = _sha256_bytes(plan.original_bytes)

                if plan.existed_originally and plan.retention > 0:
                    plan.original_backups = snapshot_file_backups(plan.path)

                payload = plan.content.encode("utf-8")
                plan.published_bytes = payload
                plan.published_sha256 = _sha256_bytes(payload)

                fd, tmp_name = tempfile.mkstemp(
                    dir=plan.path.parent,
                    prefix=f"{plan.path.name}.dmm_new.",
                    suffix=".tmp",
                )
                try:
                    with os.fdopen(fd, "wb") as f_tmp:
                        f_tmp.write(payload)
                        f_tmp.flush()
                        os.fsync(f_tmp.fileno())
                except Exception:
                    if os.path.exists(tmp_name):
                        _safe_unlink(Path(tmp_name))
                    raise
                plan.staged_path = Path(tmp_name)
                _exists_s, staged_id, _is_link_s = _lstat_regular_identity(plan.staged_path)
                plan.published_stat_id = staged_id

                if plan.existed_originally and plan.retention > 0:
                    plan.rotation_plan = prepare_backup_rotation(
                        plan.path, plan.staged_path, plan.retention
                    )
                    if (
                        plan.rotation_plan is not None
                        and plan.original_stat_id is not None
                        and plan.rotation_plan.prior_target_id != plan.original_stat_id
                    ):
                        abort_backup_rotation(plan.rotation_plan, restore_target=False)
                        plan.rotation_plan = None
                        raise OSError(
                            f"Target file changed while preparing backup rotation: {plan.path}"
                        )
        except Exception:
            for plan in plans:
                if plan.rotation_plan is not None:
                    try:
                        abort_backup_rotation(plan.rotation_plan, restore_target=False)
                    except OSError as abort_err:
                        logger.debug(
                            "Failed aborting backup rotation for %s: %s", plan.path, abort_err
                        )
                    plan.rotation_plan = None
                if plan.staged_path and plan.staged_path.exists():
                    _safe_unlink(plan.staged_path)
                    plan.staged_path = None
            raise

    def sync_plugins_txt(
        self,
        plugin: BaseGamePlugin,
        profile_id: str | None = None,
        *,
        allow_invalid: bool = False,
        confirm_dependencies: LoadOrderDependencyConfirmation | None = None,
        previous_state: BethesdaLoadOrderState | None = None,
        prune_missing_plugins: bool = False,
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

            journal_dirs = self._journal_dirs_for_plugin(plugin)
            # Reconcile any interrupted publication journals and gate on unresolved recovery.
            self.reconcile_pending_operations(plugin)
            self._check_recovery_gate(plugin, journal_dirs)

            # Read saved rows once to preserve temporarily absent plugin choices.
            saved_rows_raw = self._read_raw_saved_rows(domain, prof_id)

            if previous_state is None:
                plugins = self.discover_active_plugins(
                    plugin, profile_id=prof_id, strict_discovery=True
                )
            else:
                plugins = self.discover_active_plugins(
                    plugin,
                    profile_id=prof_id,
                    activation=(previous_state.active_plugins, previous_state.implicit_plugins),
                    activating_mod_uids=previous_state.activating_mod_uids,
                    published_order=previous_state.plugin_order,
                    strict_discovery=True,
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

            # 1. Build publication plans
            plans: list[_ListFilePlan] = []
            retention = getattr(plugin.deploy_order, "backup_retention", 5)

            if txt_path:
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
                    prefix = "*" if prefix_asterisk else ""
                    lines.append(f"{prefix}{p['filename']}")

                content = "\r\n".join(lines) + ("\r\n" if lines else "")
                plans.append(_ListFilePlan(path=txt_path, content=content, retention=retention))

            if loadorder_path:
                lines = [p["filename"] for p in plugins if p.get("enabled", True)]
                content = "\r\n".join(lines) + ("\r\n" if lines else "")
                plans.append(
                    _ListFilePlan(path=loadorder_path, content=content, retention=retention)
                )

            # Build DB entries, retaining saved choices for temporarily absent plugins
            db_entries: list[tuple[str, int, int, str | None, str]] = []
            present_names: set[str] = set()
            for idx, p in enumerate(plugins):
                is_implicit = bool(p.get("is_hardcoded") or p.get("is_ccc"))
                is_en = is_implicit or bool(p.get("enabled", True))
                is_omitted = False if is_implicit else bool(p.get("is_omitted", False))
                tier_val = (
                    "HEAD"
                    if is_implicit
                    else ("OMITTED" if is_omitted else str(p.get("tier", "BODY")))
                )
                db_entries.append(
                    (
                        p["filename"],
                        idx,
                        1 if is_en else 0,
                        p.get("mod_uid"),
                        tier_val,
                    )
                )
                present_names.add(p["filename"].casefold())

            if not prune_missing_plugins and saved_rows_raw:
                for row in saved_rows_raw:
                    saved_name = str(row["plugin_name"])
                    if saved_name.casefold() in present_names:
                        continue
                    db_entries.append(
                        (
                            saved_name,
                            int(row["load_index"]),
                            int(row["enabled"]),
                            str(row["mod_uid"]) if row["mod_uid"] is not None else None,
                            str(row["tier"] or "BODY"),
                        )
                    )

            # 2. Stage new contents and prepare two-phase backup rotations
            self._stage_list_plans(plans)

            # 3. Capture timestamp snapshots and DB snapshot before mutating any target
            timestamp_plan = (
                self._capture_timestamp_plan(plugin, plugins)
                if getattr(plugin.deploy_order, "sync_file_timestamps", False)
                else []
            )
            timestamp_records = [
                {
                    "path": str(tp),
                    "orig_atime": orig_a,
                    "orig_mtime": orig_m,
                    "target_time": target_t,
                }
                for tp, orig_a, orig_m, target_t in timestamp_plan
            ]

            db_snapshot = self._capture_db_snapshot(domain, prof_id)

            op_id = uuid.uuid4().hex[:12]
            journal_dir = journal_dirs[0] if journal_dirs else Path.cwd()
            journal_path: Path | None = None
            snap_dir: Path | None = None
            if plans:
                try:
                    journal_path, snap_dir = self._prepare_and_write_journal(
                        journal_dir,
                        op_id,
                        domain,
                        prof_id,
                        plans,
                        timestamp_records,
                        db_snapshot,
                        db_entries if hasattr(self._db, "deploy_order") else None,
                    )
                except Exception:
                    self._abort_staged_plans(plans)
                    raise

            # 4. Execute multi-target commit with ownership-checked rollback
            applied_timestamps: list[tuple[Path, float, float]] = []
            try:
                for plan in plans:
                    if plan.staged_path is not None:
                        os.replace(plan.staged_path, plan.path)
                        plan.committed = True
                        plan.staged_path = None
                        fsync_directory(plan.path.parent)

                if timestamp_plan:
                    self._apply_timestamp_plan(timestamp_plan, applied_timestamps)

                if hasattr(self._db, "deploy_order"):
                    self._db.deploy_order.set_plugin_load_orders(
                        domain, prof_id, db_entries, replace=True
                    )

                # Commit two-phase backup rotations only after all targets & DB succeed
                for plan in plans:
                    if plan.rotation_plan is not None:
                        commit_backup_rotation(plan.rotation_plan)
                        plan.rotation_committed = True
                        plan.rotation_plan = None

                # Update common revision sidecar
                if journal_dirs:
                    txt_sha = next(
                        (p.published_sha256 for p in plans if txt_path and p.path == txt_path),
                        None,
                    )
                    lo_sha = next(
                        (
                            p.published_sha256
                            for p in plans
                            if loadorder_path and p.path == loadorder_path
                        ),
                        None,
                    )
                    self._save_revision_state(
                        journal_dir,
                        domain,
                        prof_id,
                        revision=op_id,
                        plugins_sha256=txt_sha,
                        loadorder_sha256=lo_sha,
                        db_order_digest=_db_order_digest(db_entries),
                    )

                # Clear durable publication journal
                if journal_path is not None:
                    _safe_unlink(journal_path)
                    fsync_directory(journal_dir)
                if snap_dir is not None and snap_dir.is_dir():
                    safe_rmtree(snap_dir, ignore_errors=True)

            except Exception as exc:
                logger.error("Bethesda publication failed for %s (%s): %s", domain, prof_id, exc)
                self._handle_publication_failure(
                    exc=exc,
                    domain=domain,
                    prof_id=prof_id,
                    op_id=op_id,
                    journal_dir=journal_dir,
                    journal_path=journal_path,
                    snap_dir=snap_dir,
                    plans=plans,
                    applied_timestamps=applied_timestamps,
                    timestamp_records=timestamp_records,
                    db_snapshot=db_snapshot,
                )

            return report

    def _abort_staged_plans(self, plans: list[_ListFilePlan]) -> None:
        for plan in plans:
            if plan.rotation_plan is not None:
                try:
                    abort_backup_rotation(plan.rotation_plan, restore_target=False)
                except OSError as err:
                    logger.debug("Failed aborting backup rotation for %s: %s", plan.path, err)
                plan.rotation_plan = None
            if plan.staged_path and plan.staged_path.exists():
                _safe_unlink(plan.staged_path)
                plan.staged_path = None

    def _handle_publication_failure(
        self,
        *,
        exc: Exception,
        domain: str,
        prof_id: str,
        op_id: str,
        journal_dir: Path,
        journal_path: Path | None,
        snap_dir: Path | None,
        plans: list[_ListFilePlan],
        applied_timestamps: list[tuple[Path, float, float]],
        timestamp_records: list[dict[str, Any]],
        db_snapshot: dict[str, Any] | None,
    ) -> None:
        failed_targets: list[str] = []
        rollback_errors: list[str] = []
        ownership_conflicts: list[str] = []
        timestamp_failures: list[str] = []

        if db_snapshot is not None and hasattr(self._db.deploy_order, "restore_plugin_load_orders"):
            try:
                self._db.deploy_order.restore_plugin_load_orders(domain, prof_id, db_snapshot)
            except Exception as db_err:
                logger.error(
                    "Failed rolling back DB plugin_load_order for %s (%s): %s",
                    domain,
                    prof_id,
                    db_err,
                )
                rollback_errors.append(f"DB restore failed: {db_err}")

        for ts_path, orig_atime, orig_mtime in reversed(applied_timestamps):
            try:
                os.utime(ts_path, (orig_atime, orig_mtime))
            except OSError as ts_err:
                logger.error("Failed rolling back timestamp for %s: %s", ts_path, ts_err)
                msg = f"Timestamp restore failed for '{ts_path}': {ts_err}"
                timestamp_failures.append(msg)
                failed_targets.append(str(ts_path))
                rollback_errors.append(msg)

        for plan in plans:
            try:
                conflict = self._rollback_list_plan(plan)
                if conflict is not None:
                    ownership_conflicts.append(conflict)
                    failed_targets.append(str(plan.path))
                    rollback_errors.append(conflict)
            except Exception as file_err:
                logger.error("Failed rolling back list file %s: %s", plan.path, file_err)
                failed_targets.append(str(plan.path))
                rollback_errors.append(str(file_err))

        for plan in plans:
            if plan.staged_path and plan.staged_path.exists():
                _safe_unlink(plan.staged_path)

        if rollback_errors:
            try:
                recovery_ledger_path = self._pin_recovery_bundle(
                    journal_dir=journal_dir,
                    op_id=op_id,
                    domain=domain,
                    prof_id=prof_id,
                    plans=plans,
                    timestamp_records=[
                        rec
                        for rec in timestamp_records
                        if any(rec["path"] == str(tp) for tp, _, _ in applied_timestamps)
                    ]
                    or timestamp_records,
                    db_snapshot=db_snapshot,
                    failed_targets=failed_targets,
                    errors=rollback_errors,
                    ownership_conflicts=ownership_conflicts,
                    timestamp_failures=timestamp_failures,
                )
                if journal_path is not None:
                    _safe_unlink(journal_path)
                if snap_dir is not None and snap_dir.is_dir():
                    safe_rmtree(snap_dir, ignore_errors=True)
                fsync_directory(journal_dir)
            except OSError as rec_err:
                logger.error("Failed persisting recovery ledger: %s", rec_err)
                raise RuntimeError(
                    f"Bethesda publication rollback failed for '{domain}'; "
                    f"could not persist recovery ledger in {journal_dir}: {rec_err}"
                ) from exc

            detail = "; ".join(rollback_errors)
            raise RuntimeError(
                f"Bethesda publication rollback failed for '{domain}'; "
                f"incomplete recovery ({detail}); "
                f"recovery ledger retained at {recovery_ledger_path}"
            ) from exc

        if journal_path is not None:
            _safe_unlink(journal_path)
            fsync_directory(journal_dir)
        if snap_dir is not None and snap_dir.is_dir():
            safe_rmtree(snap_dir, ignore_errors=True)

        raise exc

    @staticmethod
    def _write_recovery_ledger(path: Path, content: str) -> None:
        _atomic_write_journal_or_direct(path, content)

    def _rollback_list_plan(self, plan: _ListFilePlan) -> str | None:
        """Roll back a single list file target only if ownership is intact.

        Returns an error description if ownership was lost and the live file was preserved;
        returns None when rollback completed cleanly.
        """
        if plan.committed:
            if not _matches_snapshot(plan.path, plan.published_stat_id, plan.published_sha256):
                if plan.rotation_plan is not None:
                    try:
                        abort_backup_rotation(plan.rotation_plan, restore_target=False)
                    except OSError as abort_err:
                        logger.debug(
                            "Failed aborting backup rotation for %s after ownership loss: %s",
                            plan.path,
                            abort_err,
                        )
                    plan.rotation_plan = None
                if plan.rotation_committed and plan.original_backups is not None:
                    try:
                        restore_file_backups(plan.path, plan.original_backups)
                        plan.rotation_committed = False
                    except OSError as restore_err:
                        logger.warning(
                            "Failed restoring backup history for %s after ownership loss: %s",
                            plan.path,
                            restore_err,
                        )
                return (
                    f"Live file '{plan.path}' changed after publication; preserving newer "
                    "contents instead of rolling back"
                )
            if plan.existed_originally and plan.original_bytes is not None:
                atomic_write_bytes(plan.path, plan.original_bytes)
            else:
                plan.path.unlink(missing_ok=True)
                fsync_directory(plan.path.parent)

        if plan.rotation_plan is not None:
            abort_backup_rotation(plan.rotation_plan, restore_target=False)
            plan.rotation_plan = None
        if plan.rotation_committed and plan.original_backups is not None:
            restore_file_backups(plan.path, plan.original_backups)
            plan.rotation_committed = False
        return None

    def _capture_timestamp_plan(
        self,
        plugin: BaseGamePlugin | None,
        plugin_list: list[dict[str, Any]],
    ) -> list[tuple[Path, float, float, int]]:
        data_dir = self.get_data_dir(plugin) if plugin else None
        active_plugins = [
            p
            for p in plugin_list
            if (bool(p.get("is_hardcoded") or p.get("is_ccc")) or bool(p.get("enabled", True)))
            and not bool(p.get("is_omitted", False))
        ]
        if not active_plugins:
            return []

        target_entries: list[Path] = []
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
                target_entries.append(target_path)

        base_time = int(time.time()) - (len(target_entries) * 60)
        file_snapshots: list[tuple[Path, float, float, int]] = []
        for idx, target_path in enumerate(target_entries):
            st = target_path.stat()
            target_time = base_time + (idx * 60)
            file_snapshots.append((target_path, st.st_atime, st.st_mtime, target_time))
        return file_snapshots

    @staticmethod
    def _apply_timestamp_plan(
        file_snapshots: list[tuple[Path, float, float, int]],
        applied_timestamps: list[tuple[Path, float, float]],
    ) -> None:
        for target_path, orig_atime, orig_mtime, target_time in file_snapshots:
            os.utime(target_path, (target_time, target_time))
            applied_timestamps.append((target_path, orig_atime, orig_mtime))

    def _sync_file_timestamps(
        self,
        plugin_or_plugins: BaseGamePlugin | list[dict[str, Any]],
        plugins: list[dict[str, Any]] | None = None,
    ) -> list[tuple[Path, float, float]]:
        """Apply monotonic modification times to plugin files for legacy engines."""
        if isinstance(plugin_or_plugins, BaseGamePlugin):
            plugin: BaseGamePlugin | None = plugin_or_plugins
            plugin_list = plugins or []
        else:
            plugin = None
            plugin_list = plugin_or_plugins

        file_snapshots = self._capture_timestamp_plan(plugin, plugin_list)
        applied_timestamps: list[tuple[Path, float, float]] = []
        self._apply_timestamp_plan(file_snapshots, applied_timestamps)
        return applied_timestamps

    def check_external_modification(
        self, plugin: BaseGamePlugin, profile_id: str | None = None
    ) -> bool:
        """Check if on-disk plugins.txt or loadorder.txt differs from currently known order."""
        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)
        txt_path = self.get_plugins_txt_path(plugin)
        lo_path = self.get_loadorder_txt_path(plugin)
        has_txt = bool(txt_path and txt_path.is_file())
        has_lo = bool(lo_path and lo_path.is_file())
        if not has_txt and not has_lo:
            return False

        try:
            prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)
            active = self.discover_active_plugins(
                plugin, profile_id=prof_id, strict_discovery=False
            )
            implicit_lower = {
                p["filename"].lower() for p in active if p.get("is_hardcoded") or p.get("is_ccc")
            }

            if has_txt and txt_path is not None:
                disk_entries: list[tuple[str, bool]] = []
                for name, is_en in _read_plugin_entries(txt_path, prefix_asterisk):
                    lower = name.lower()
                    if lower in implicit_lower:
                        is_en = True
                    disk_entries.append((lower, is_en))

                dmm_entries: list[tuple[str, bool]] = []
                for p in active:
                    is_en = bool(p.get("enabled", True))
                    is_omitted = bool(p.get("is_omitted", False))
                    if is_omitted:
                        continue
                    if not is_en and not prefix_asterisk:
                        continue
                    dmm_entries.append((p["filename"].lower(), is_en))

                if disk_entries != dmm_entries:
                    return True

            if has_lo and lo_path is not None:
                disk_lo = [name.lower() for name, _ in _read_plugin_entries(lo_path, False)]
                dmm_lo = [p["filename"].lower() for p in active if bool(p.get("enabled", True))]
                if disk_lo != dmm_lo:
                    return True

            return False
        except PluginDecodingError, PluginStateReadError:
            raise
        except OSError as e:
            logger.warning("Could not check external modification for '%s': %s", domain, e)
            raise PluginStateReadError(
                f"Could not check external modification for '{domain}': {e}"
            ) from e

    def import_from_plugins_txt(self, plugin: BaseGamePlugin, profile_id: str | None = None) -> int:
        """Import load order from on-disk plugins.txt into SQLite and refresh loadorder.txt."""
        txt_path = self.get_plugins_txt_path(plugin)
        if not txt_path or not txt_path.is_file():
            raise FileNotFoundError(f"Bethesda plugins file not found: {txt_path}")

        domain = plugin.domain_name or plugin.game_id
        prof_id = profile_id or self._get_active_profile_id(domain)

        with resolve_deployment_lock(domain, db=self._db):
            journal_dirs = self._journal_dirs_for_plugin(plugin)
            self.reconcile_pending_operations(plugin)
            self._check_recovery_gate(plugin, journal_dirs)

            # Decode strictly BEFORE inspecting or mutating any DB or companion state.
            raw_txt_bytes = txt_path.read_bytes()
            prefix_asterisk = getattr(plugin.deploy_order, "prefix_active_asterisk", True)
            raw_parsed = _read_plugin_entries(txt_path, prefix_asterisk)

            data_dir = self.get_data_dir(plugin)
            data_paths_by_name = _index_data_paths(data_dir, strict=True)
            implicit_order, _hardcoded_set, _ccc_set, _ = self._get_implicit_plugins(
                plugin, paths_by_name=data_paths_by_name, strict_data_scan=True
            )
            implicit_set = set(implicit_order)
            hardcoded_display = {
                h.strip().lower(): h.strip()
                for h in (plugin.deploy_order.hardcoded_masters or [])
                if h.strip()
            }

            parsed_entries: list[tuple[str, bool]] = []
            seen_names_lower: set[str] = set()
            for name, is_en in raw_parsed:
                lower = name.lower()
                if lower in implicit_set:
                    is_en = True
                if lower not in seen_names_lower:
                    seen_names_lower.add(lower)
                    parsed_entries.append((name, is_en))

            known_active_plugins = self.discover_active_plugins(
                plugin, profile_id=prof_id, strict_discovery=True
            )
            name_to_info = {p["filename"].lower(): p for p in known_active_plugins}

            step = getattr(plugin.deploy_order, "step_size", 10) or 10
            entries: list[tuple[str, int, int, str | None, str]] = []
            mod_order_updates: dict[str, int] = {}
            current_order = step

            # 1. Keep any omitted implicit masters (hardcoded or installed .ccc) at HEAD
            for imp_lower in implicit_order:
                if imp_lower not in seen_names_lower and imp_lower in name_to_info:
                    display_name = name_to_info[imp_lower]["filename"]
                    entries.append((display_name, current_order, 1, None, "HEAD"))
                    seen_names_lower.add(imp_lower)
                    current_order += step

            # 2. Add parsed entries in exact listed sequence
            for name, is_en in parsed_entries:
                lower = name.lower()
                info = name_to_info.get(lower)
                mod_uid = info.get("mod_uid") if info else None
                tier = (
                    "HEAD"
                    if lower in implicit_set
                    else (info.get("tier", "BODY") if info else "BODY")
                )

                order_idx = current_order
                current_order += step

                entries.append((name, order_idx, 1 if is_en else 0, mod_uid, str(tier)))

                if mod_uid and mod_uid not in mod_order_updates:
                    mod_order_updates[mod_uid] = order_idx

            # 3. Reconcile known plugins omitted from plugins.txt
            for lower, p_info in name_to_info.items():
                if lower not in seen_names_lower:
                    name = p_info["filename"]
                    is_en = (
                        lower in implicit_set
                        or lower in hardcoded_display
                        or bool(p_info.get("is_hardcoded", False))
                        or bool(p_info.get("is_ccc", False))
                    )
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

            # 4. Preserve unaffected parent priorities and existing tiers for updated parents
            batch_orders: list[tuple[str, str, int, int]] = []
            if mod_order_updates:
                existing_mod_info: dict[str, tuple[str, int]] = {}
                if hasattr(self._db, "deploy_order") and hasattr(
                    self._db.deploy_order, "get_ordered_mods"
                ):
                    for row in self._db.deploy_order.get_ordered_mods(domain, prof_id):
                        existing_mod_info[str(row["mod_uid"])] = (
                            str(row["tier"] or "BODY"),
                            int(row["tier_index"] or 0),
                        )
                for idx, (mid, m_order) in enumerate(mod_order_updates.items(), start=1):
                    prev_tier, prev_tidx = existing_mod_info.get(mid, ("BODY", idx))
                    batch_orders.append((mid, prev_tier, prev_tidx if prev_tidx else idx, m_order))

            # 5. Prepare companion loadorder.txt refresh to share a common revision with DB
            loadorder_path = self.get_loadorder_txt_path(plugin)
            lo_plans: list[_ListFilePlan] = []
            if loadorder_path is not None:
                retention = getattr(plugin.deploy_order, "backup_retention", 5)
                lo_lines = [name for name, _idx, enabled, _mid, _tier in entries if enabled]
                lo_content = "\r\n".join(lo_lines) + ("\r\n" if lo_lines else "")
                lo_plans.append(
                    _ListFilePlan(path=loadorder_path, content=lo_content, retention=retention)
                )
                self._stage_list_plans(lo_plans)

            db_snapshot = self._capture_db_snapshot(domain, prof_id)

            op_id = uuid.uuid4().hex[:12]
            journal_dir = journal_dirs[0] if journal_dirs else Path.cwd()
            journal_path: Path | None = None
            snap_dir: Path | None = None
            if lo_plans:
                try:
                    journal_path, snap_dir = self._prepare_and_write_journal(
                        journal_dir,
                        op_id,
                        domain,
                        prof_id,
                        lo_plans,
                        [],
                        db_snapshot,
                        entries if hasattr(self._db, "deploy_order") else None,
                    )
                except Exception:
                    self._abort_staged_plans(lo_plans)
                    raise

            # 6. Atomically persist DB and refresh companion loadorder.txt together
            try:
                if hasattr(self._db, "deploy_order"):
                    self._db.deploy_order.persist_imported_plugin_orders(
                        domain, prof_id, entries, batch_orders, replace=True
                    )

                for plan in lo_plans:
                    if plan.staged_path is not None:
                        os.replace(plan.staged_path, plan.path)
                        plan.committed = True
                        plan.staged_path = None
                        fsync_directory(plan.path.parent)

                for plan in lo_plans:
                    if plan.rotation_plan is not None:
                        commit_backup_rotation(plan.rotation_plan)
                        plan.rotation_committed = True
                        plan.rotation_plan = None

                if journal_dirs:
                    lo_sha = lo_plans[0].published_sha256 if lo_plans else None
                    self._save_revision_state(
                        journal_dir,
                        domain,
                        prof_id,
                        revision=op_id,
                        plugins_sha256=_sha256_bytes(raw_txt_bytes),
                        loadorder_sha256=lo_sha,
                        db_order_digest=_db_order_digest(entries),
                    )

                if journal_path is not None:
                    _safe_unlink(journal_path)
                    fsync_directory(journal_dir)
                if snap_dir is not None and snap_dir.is_dir():
                    safe_rmtree(snap_dir, ignore_errors=True)
            except Exception as exc:
                logger.error("Bethesda import commit failed for %s (%s): %s", domain, prof_id, exc)
                self._handle_publication_failure(
                    exc=exc,
                    domain=domain,
                    prof_id=prof_id,
                    op_id=op_id,
                    journal_dir=journal_dir,
                    journal_path=journal_path,
                    snap_dir=snap_dir,
                    plans=lo_plans,
                    applied_timestamps=[],
                    timestamp_records=[],
                    db_snapshot=db_snapshot,
                )

            return len(parsed_entries)


__all__ = ["PluginsTxtSyncService"]
