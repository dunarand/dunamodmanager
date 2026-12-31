"""Session state manager and mod snapshot/restore engine."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from dunamodmanager.core.models.enums import (
    DeployOrderTier,
    ModStatus,
    ToolDeploymentStrategy,
    get_mod_active_file_name,
    is_mod_dict_enabled,
)
from dunamodmanager.core.models.mod_identity import normalize_mod_uid

logger = logging.getLogger(__name__)


@dataclass
class ModSnapshotEntry:
    """Snapshot record for a single mod."""

    mod_uid: str
    title: str
    file_name: str
    is_enabled: bool
    status: str
    enabled_files: list[tuple[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.mod_uid = normalize_mod_uid(self.mod_uid)

    def to_dict(self) -> dict[str, Any]:
        """Serialize entry to dictionary."""
        return {
            "mod_uid": self.mod_uid,
            "title": self.title,
            "file_name": self.file_name,
            "is_enabled": self.is_enabled,
            "status": self.status,
            "enabled_files": [list(item) for item in self.enabled_files],
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModSnapshotEntry:
        """Deserialize entry from dictionary."""
        raw_files = d.get("enabled_files", [])
        if not isinstance(d.get("is_enabled"), bool) or not isinstance(raw_files, list):
            raise ValueError("Invalid enabled state in mod snapshot")
        if any(
            not isinstance(item, (list, tuple))
            or len(item) != 2
            or not all(isinstance(part, str) for part in item)
            for item in raw_files
        ):
            raise ValueError("Invalid enabled file in mod snapshot")
        enabled_files = [(title, file_name) for title, file_name in raw_files]
        return cls(
            mod_uid=str(d.get("mod_uid", "")),
            title=str(d.get("title", "")),
            file_name=str(d.get("file_name", "")),
            is_enabled=bool(d.get("is_enabled", False)),
            status=str(d.get("status", "")),
            enabled_files=enabled_files,
        )


def get_active_profile_id(manager: Any, game_id: str) -> str | None:
    """Return the active profile ID for a game when backed by a profile store."""
    if not manager or not game_id:
        return None
    db = getattr(manager, "db", None)
    profiles = getattr(db, "profiles", None) if db is not None else None
    getter = getattr(profiles, "get_active_profile", None) if profiles is not None else None
    if not callable(getter):
        return None
    try:
        from dunamodmanager.core.game_domain import get_game_domain

        domain = get_game_domain(game_id)
        row = getter(domain)
    except Exception as err:
        logger.debug("Could not resolve active profile for %s: %s", game_id, err)
        return None
    if row is None:
        return None
    if isinstance(row, dict):
        pid = row.get("profile_id")
    else:
        try:
            row_mapping: Any = row
            pid = row_mapping["profile_id"]
        except (KeyError, IndexError, TypeError) as err:
            logger.debug("Active profile record for %s has no profile_id: %s", game_id, err)
            return None
    return pid if isinstance(pid, str) and pid else None


def _has_profile_store(manager: Any) -> bool:
    """Return True when manager exposes a callable profile lookup."""
    db = getattr(manager, "db", None)
    profiles = getattr(db, "profiles", None) if db is not None else None
    return (
        callable(getattr(profiles, "get_active_profile", None)) if profiles is not None else False
    )


def collect_live_mod_state(
    game_id: str,
    manager: Any,
    staging_index: Any | None = None,
) -> tuple[dict[str, dict[str, str]], set[str]]:
    """Collect currently enabled files per mod UID and any unresolved enabled mod UIDs."""
    current_mods = manager.get_local_mods(game_id)
    enabled_files_by_mod: dict[str, dict[str, str]] = {}
    unresolved_mods: set[str] = set()
    rows_by_mod: dict[str, list[dict[str, Any]]] = {}
    for mod in current_mods:
        mid = str(mod.get("mod_uid") or "")
        if not mid:
            continue
        rows_by_mod.setdefault(mid, []).append(mod)

    for mod_uid, rows in rows_by_mod.items():
        current_enabled_files: dict[str, str] = {}
        for curr in rows:
            title = str(curr.get("title") or curr.get("name") or mod_uid)
            if is_mod_dict_enabled(curr):
                fn = get_mod_active_file_name(curr)
                if not fn and staging_index is not None:
                    try:
                        from dunamodmanager.core.staging import get_mod_staging_dir

                        component_dir = get_mod_staging_dir(game_id, mod_uid, title, staging_index)
                        fn = staging_index.staged_files.get(component_dir)
                    except (ValueError, OSError) as err:
                        logger.debug(
                            "Could not resolve staged file for mod %s in %s: %s",
                            mod_uid,
                            game_id,
                            err,
                        )
                if fn:
                    current_enabled_files[fn] = title
            if curr.get("files"):
                for f in curr["files"]:
                    if (
                        isinstance(f, dict)
                        and f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                        and f.get("file_name")
                    ):
                        current_enabled_files[str(f["file_name"])] = str(f.get("title") or title)
        if current_enabled_files:
            enabled_files_by_mod[mod_uid] = current_enabled_files
        elif any(is_mod_dict_enabled(row) for row in rows):
            unresolved_mods.add(mod_uid)
    return enabled_files_by_mod, unresolved_mods


def _resolve_target_roots(plugin: Any, deployment_root: Path) -> dict[str, Path]:
    resolved_roots: dict[str, Path] = {"game_root": deployment_root.resolve()}
    resolver = getattr(plugin, "resolve_target_roots", None)
    if callable(resolver):
        try:
            extra = resolver(deployment_root=deployment_root, read_only=True)
            if isinstance(extra, dict):
                for root_id, path in extra.items():
                    if isinstance(path, Path):
                        resolved_roots[str(root_id)] = path.resolve()
        except Exception as err:
            logger.debug("Could not resolve extra target roots: %s", err)
    return resolved_roots


def verify_expected_deployed_files(
    game_id: str,
    manager: Any,
    expected_enabled: list[tuple[str, str, str]],
    staging_index: Any | None = None,
) -> tuple[list[tuple[str, str, str, str]], list[tuple[str, str]]]:
    """Verify deployed files on disk for expected enabled mods.

    Returns ``(repairable, discrepancies)`` where ``repairable`` holds
    ``(mod_uid, title, file_name, reason)`` entries safe to re-deploy from staging
    and ``discrepancies`` holds ``(mod_uid, message)`` entries that must NOT be
    overwritten (such as external file replacements or missing staging data).
    """
    if not expected_enabled:
        return [], []
    from dunamodmanager.core.plugins import plugin_registry

    plugin = plugin_registry.find_plugin(game_id)
    deployment_root = getattr(plugin, "deployment_root", None) if plugin is not None else None
    if plugin is None or not isinstance(deployment_root, Path):
        return [], []

    has_real_db = _has_profile_store(manager)
    if not has_real_db and not deployment_root.exists():
        return [], []

    from dunamodmanager.core.plugins.models import DeploymentManifest
    from dunamodmanager.core.staging import _owns_deployed_file, get_mod_staging_dir

    target_roots = _resolve_target_roots(plugin, deployment_root)
    repairable: list[tuple[str, str, str, str]] = []
    discrepancies: list[tuple[str, str]] = []

    for mod_uid, title, file_name in expected_enabled:
        try:
            mod_dir = get_mod_staging_dir(
                game_id, mod_uid, title, staging_index=staging_index, file_name=file_name
            )
        except Exception as err:
            logger.warning(
                "Could not resolve staging directory for %s (%s): %s", title, file_name, err
            )
            discrepancies.append((mod_uid, f"Could not resolve staging directory: {err}"))
            continue

        if not mod_dir.is_dir():
            if has_real_db:
                discrepancies.append(
                    (mod_uid, f"Staging directory is missing for {title} ({file_name})")
                )
            continue

        manifest_path = mod_dir / ".dmm_manifest.json"
        if not manifest_path.is_file():
            repairable.append((mod_uid, title, file_name, "Missing deployment manifest"))
            continue

        try:
            manifest = DeploymentManifest.from_json(manifest_path.read_text(encoding="utf-8"))
        except Exception as err:
            logger.warning(
                "Deployment manifest is unreadable for %s (%s): %s", title, file_name, err
            )
            discrepancies.append(
                (mod_uid, f"Deployment manifest is unreadable for {title} ({file_name}): {err}")
            )
            continue

        mod_missing = False
        mod_external = False
        for record in manifest.deployed_files:
            if record.strategy == "superseded":
                continue
            target_root_id = record.target_root or "game_root"
            root = target_roots.get(target_root_id)
            if root is None:
                mod_external = True
                discrepancies.append(
                    (
                        mod_uid,
                        f"Deployment target root '{target_root_id}' is unavailable for {title}",
                    )
                )
                continue
            dest_path = root / record.rel_path
            try:
                if not dest_path.parent.resolve().is_relative_to(root):
                    mod_external = True
                    discrepancies.append(
                        (
                            mod_uid,
                            f"Deployed path '{record.rel_path}' escapes target root for {title}",
                        )
                    )
                    continue
            except (OSError, ValueError) as err:
                mod_external = True
                discrepancies.append(
                    (mod_uid, f"Could not validate path '{record.rel_path}' for {title}: {err}")
                )
                continue
            src_path = mod_dir / (record.source_rel_path or record.rel_path)
            if not os.path.lexists(dest_path):
                mod_missing = True
                continue
            if not _owns_deployed_file(record, dest_path, src_path, expected_root=root):
                mod_external = True
                discrepancies.append(
                    (
                        mod_uid,
                        f"Deployed file '{record.rel_path}' for {title} was replaced externally; "
                        "preserved without overwriting",
                    )
                )
        if mod_missing and not mod_external:
            repairable.append((mod_uid, title, file_name, "Missing deployed file(s)"))

    return repairable, discrepancies


def validate_checkpoint_consistency(
    session: TroubleshootingSessionManager,
    bisector_state: Any | None,
) -> list[str]:
    """Validate that session snapshot data agrees with bisector engine state."""
    issues: list[str] = []
    if bisector_state is None:
        return issues

    raw_initial = getattr(bisector_state, "initial_active_ids", ())
    raw_deployed = getattr(bisector_state, "currently_deployed_ids", ())
    if not isinstance(raw_initial, (set, frozenset, list, tuple)):
        return issues
    if not isinstance(raw_deployed, (set, frozenset, list, tuple)):
        return issues
    initial_active = set(raw_initial)
    currently_deployed = set(raw_deployed)
    raw_stage = getattr(bisector_state, "stage", None)
    stage_value = str(getattr(raw_stage, "value", raw_stage) or "")
    is_deploying = session.state.get("deployment_in_progress") is True
    snap = session.snapshot

    if snap is not None:
        snap_active = snap.active_mod_uids
        missing_initial = sorted(initial_active - snap_active)
        if missing_initial:
            issues.append(
                "Saved snapshot is missing initially active mod(s) recorded by the bisector: "
                + ", ".join(missing_initial)
            )
        missing_deployed = sorted(currently_deployed - snap_active)
        if missing_deployed:
            issues.append(
                "Saved snapshot does not include mod(s) recorded as deployed by the bisector: "
                + ", ".join(missing_deployed)
            )
        engine_profile = getattr(bisector_state, "profile_id", None)
        if snap.profile_id and engine_profile and snap.profile_id != engine_profile:
            issues.append(
                f"Snapshot profile '{snap.profile_id}' does not match "
                f"bisector profile '{engine_profile}'"
            )
    else:
        if is_deploying:
            issues.append("Snapshot is missing while an interrupted deployment is in progress")
        elif stage_value not in ("", "complete", "aborted"):
            has_trial_mutations = bool(
                getattr(bisector_state, "is_step_deployed", False)
                or getattr(bisector_state, "history_frames", None)
                or (initial_active and currently_deployed != initial_active)
            )
            if has_trial_mutations:
                issues.append(
                    "Snapshot is missing for an active bisection trial that may have modified mods"
                )
    return issues


@dataclass
class ModSnapshot:
    """Immutable baseline snapshot of all installed mods for a game."""

    game_id: str
    timestamp: float = field(default_factory=time.time)
    mods: dict[str, ModSnapshotEntry] = field(default_factory=dict)
    profile_id: str | None = None

    @property
    def active_mod_uids(self) -> set[str]:
        """Return the set of mod IDs that are enabled in this snapshot."""
        return {k for k, v in self.mods.items() if v.is_enabled}

    def can_restore_game(self, game_id: str) -> bool:
        """Check that the baseline identifies every enabled mod's files for this game."""
        return self.game_id == game_id and all(
            not entry.is_enabled or entry.file_name or any(name for _, name in entry.enabled_files)
            for entry in self.mods.values()
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize snapshot to dictionary."""
        return {
            "game_id": self.game_id,
            "timestamp": self.timestamp,
            "profile_id": self.profile_id,
            "mods": {k: v.to_dict() for k, v in self.mods.items()},
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> ModSnapshot:
        """Deserialize snapshot from dictionary."""
        raw_mods = d.get("mods")
        if not isinstance(raw_mods, dict) or not all(
            isinstance(v, dict) for v in raw_mods.values()
        ):
            raise ValueError("Invalid mod entries in snapshot")
        raw_profile_id = d.get("profile_id")
        if raw_profile_id is not None and not isinstance(raw_profile_id, str):
            raise ValueError("Invalid profile_id in snapshot")
        mods_dict = {str(k): ModSnapshotEntry.from_dict(v) for k, v in raw_mods.items()}
        if any(key != entry.mod_uid for key, entry in mods_dict.items()):
            raise ValueError("Snapshot keys must match their parent mod UUIDs")
        return cls(
            game_id=str(d.get("game_id", "")),
            timestamp=float(d.get("timestamp", time.time())),
            mods=mods_dict,
            profile_id=raw_profile_id or None,
        )


@dataclass
class RestoreResult:
    """Result of restoring a mod snapshot."""

    restored_count: int
    error_count: int
    failed_items: list[tuple[str, str]] = field(default_factory=list)
    conflict_reason: str | None = None
    cleanup_pending: bool = False
    remaining_count: int = 0


class TroubleshootingSessionManager:
    """Manages active troubleshooting state, navigation history, and 1-click snapshots."""

    def __init__(self) -> None:
        self.game_id: str | None = None
        self.is_active: bool = False
        self.snapshot: ModSnapshot | None = None
        self.history_stack: list[str] = []
        self.state: dict[str, Any] = {}
        # Invalidate deferred persistence when recovery is explicitly finalized.
        self.persistence_revision = 0

    def start_session(
        self,
        game_id: str,
        manager: Any,
        entry_step: str = "select_symptom",
        capture_snapshot: bool = True,
    ) -> ModSnapshot | None:
        """Begin an active troubleshooting session and optionally capture initial mod loadout."""
        self.game_id = game_id
        self.is_active = True
        self.state.clear()
        self.history_stack = [entry_step]
        if capture_snapshot and manager:
            self.snapshot = self.capture_snapshot(game_id, manager)
            if self.snapshot is not None:
                logger.info(
                    "Started troubleshooting session for %s with %d mod(s) in snapshot",
                    game_id,
                    len(self.snapshot.mods),
                )
            else:
                logger.warning(
                    "Failed capturing initial snapshot for %s; baseline remains retryable",
                    game_id,
                )
        else:
            self.snapshot = None
            logger.info("Started troubleshooting session for %s (snapshot deferred)", game_id)
        return self.snapshot

    def capture_session_snapshot(self, manager: Any | None = None) -> ModSnapshot | None:
        """Explicitly capture and record snapshot for the active session if not already captured."""
        if not self.game_id or not manager:
            return None
        if self.snapshot is None:
            if self.state.get("restore_pending"):
                return None
            snap = self.capture_snapshot(self.game_id, manager)
            if snap is not None:
                self.snapshot = snap
                logger.info(
                    "Captured mod snapshot for %s with %d mod(s)",
                    self.game_id,
                    len(self.snapshot.mods),
                )
            else:
                logger.warning(
                    "Failed capturing mod snapshot for %s; baseline remains retryable",
                    self.game_id,
                )
        return self.snapshot

    def require_snapshot(self, game_id: str, manager: Any, *, capture: bool = True) -> ModSnapshot:
        """Require the original baseline before changing a game's loadout."""
        snapshot = self.snapshot
        if snapshot is None and capture and self.game_id == game_id:
            snapshot = self.capture_session_snapshot(manager)
        if not isinstance(snapshot, ModSnapshot) or not snapshot.can_restore_game(game_id):
            raise RuntimeError("The original mod loadout snapshot is unavailable")
        return snapshot

    @staticmethod
    def capture_snapshot(game_id: str, manager: Any) -> ModSnapshot | None:
        """Capture current state of all installed mods."""
        if not manager or not hasattr(manager, "get_local_mods"):
            return None

        try:
            local_mods = manager.get_local_mods(game_id)
        except Exception as e:
            logger.error("Failed capturing mod snapshot for %s: %s", game_id, e, exc_info=True)
            return None

        staging_index = None
        try:
            from dunamodmanager.core.staging import build_staging_index

            staging_index = build_staging_index(game_id)
        except Exception as e:
            logger.debug("Failed building staging index in capture_snapshot: %s", e)

        snapshot_entries: dict[str, ModSnapshotEntry] = {}
        for m in local_mods:
            mod_uid = str(m.get("mod_uid") or "")
            if not mod_uid:
                continue
            title = str(m.get("title") or m.get("name") or mod_uid)
            file_name = get_mod_active_file_name(m)
            if not file_name and staging_index:
                from dunamodmanager.core.staging import get_mod_staging_dir

                component_dir = get_mod_staging_dir(game_id, mod_uid, title, staging_index)
                file_name = staging_index.staged_files.get(component_dir, "")

            status = str(m.get("status") or "")
            is_enabled = is_mod_dict_enabled(m)

            if mod_uid not in snapshot_entries:
                snapshot_entries[mod_uid] = ModSnapshotEntry(
                    mod_uid=mod_uid,
                    title=title,
                    file_name=file_name,
                    is_enabled=is_enabled,
                    status=status,
                    enabled_files=[(title, file_name)] if is_enabled and file_name else [],
                )
            else:
                entry = snapshot_entries[mod_uid]
                if is_enabled:
                    entry.is_enabled = True
                    if file_name and (title, file_name) not in entry.enabled_files:
                        entry.enabled_files.append((title, file_name))
                    if file_name and (
                        not entry.file_name or entry.status != ModStatus.ENABLED.value
                    ):
                        entry.file_name = file_name
                        entry.title = title
                        entry.status = status

            if m.get("files"):
                entry = snapshot_entries[mod_uid]
                for f in m["files"]:
                    if (
                        isinstance(f, dict)
                        and f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                        and f.get("file_name")
                    ):
                        f_title = str(f.get("title") or title)
                        f_fn = str(f["file_name"])
                        entry.is_enabled = True
                        if (f_title, f_fn) not in entry.enabled_files:
                            entry.enabled_files.append((f_title, f_fn))

        snapshot = ModSnapshot(
            game_id=game_id,
            mods=snapshot_entries,
            profile_id=get_active_profile_id(manager, game_id),
        )
        if not snapshot.can_restore_game(game_id):
            logger.error(
                "Cannot capture mod snapshot for %s: enabled files are unidentified", game_id
            )
            return None
        return snapshot

    def push_step(self, step_id: str) -> None:
        """Push step onto navigation stack."""
        if not self.history_stack or self.history_stack[-1] != step_id:
            self.history_stack.append(step_id)

    def pop_step(self) -> str | None:
        """Pop current step from navigation stack and return previous step."""
        if len(self.history_stack) > 1:
            self.history_stack.pop()
            return self.history_stack[-1]
        return None

    def can_go_back(self) -> bool:
        """Check if back navigation is available."""
        return len(self.history_stack) > 1

    def get_current_step(self) -> str | None:
        """Return the current active step."""
        return self.history_stack[-1] if self.history_stack else None

    def _collect_expected_trial_uids(self, engine: Any | None) -> set[str]:
        """Return mod UIDs known to be part of the active troubleshooting trial."""
        allowed: set[str] = set()
        if engine is not None:
            for attr in ("currently_deployed_ids", "current_test_group"):
                raw = getattr(engine, attr, ())
                if isinstance(raw, (set, frozenset, list, tuple)):
                    allowed.update(str(x) for x in raw)
            if self.state.get("restore_pending") or self.state.get("deployment_in_progress"):
                raw_init = getattr(engine, "initial_active_ids", ())
                if isinstance(raw_init, (set, frozenset, list, tuple)):
                    allowed.update(str(x) for x in raw_init)
        raw_expected = self.state.get("expected_trial_files")
        if isinstance(raw_expected, dict):
            allowed.update(str(k) for k in raw_expected.keys())
        return allowed

    def _record_expected_trial_files(self, engine: Any | None) -> None:
        if engine is None:
            return
        expected: dict[str, list[str]] = {}
        mod_active_items = getattr(engine, "mod_active_items", {}) or {}
        mod_metadata = getattr(engine, "mod_metadata", {}) or {}
        raw_deployed = getattr(engine, "currently_deployed_ids", ())
        if not isinstance(raw_deployed, (set, frozenset, list, tuple)):
            return
        for uid in sorted(raw_deployed):
            if not isinstance(uid, str):
                continue
            files: list[str] = []
            items = mod_active_items.get(uid, ()) if isinstance(mod_active_items, dict) else ()
            for item in items:
                if (
                    isinstance(item, (tuple, list))
                    and len(item) >= 3
                    and isinstance(item[2], str)
                    and item[2]
                ):
                    files.append(item[2])
            if not files and isinstance(mod_metadata, dict) and uid in mod_metadata:
                meta = mod_metadata[uid]
                if (
                    isinstance(meta, (tuple, list))
                    and len(meta) >= 3
                    and isinstance(meta[2], str)
                    and meta[2]
                ):
                    files.append(meta[2])
            expected[uid] = files
        self.state["expected_trial_files"] = expected

    def _check_profile_binding(
        self, manager: Any, game_id: str, expected_profile: str | None
    ) -> RestoreResult | None:
        if not isinstance(expected_profile, str) or not expected_profile:
            return None
        current_profile = get_active_profile_id(manager, game_id)
        if current_profile is None:
            if not _has_profile_store(manager):
                return None
            msg = (
                f"Cannot verify active profile against checkpoint profile '{expected_profile}'. "
                "No profiles were modified."
            )
            self.state["restore_conflict"] = {
                "reason": "profile_mismatch",
                "expected_profile_id": expected_profile,
                "current_profile_id": None,
            }
            return RestoreResult(0, 1, [("profile", msg)], conflict_reason="profile_mismatch")
        if current_profile != expected_profile:
            msg = (
                f"Active profile '{current_profile}' does not match checkpoint profile "
                f"'{expected_profile}'. Both profiles were preserved without modification."
            )
            self.state["restore_conflict"] = {
                "reason": "profile_mismatch",
                "expected_profile_id": expected_profile,
                "current_profile_id": current_profile,
            }
            return RestoreResult(0, 1, [("profile", msg)], conflict_reason="profile_mismatch")
        return None

    def _check_loadout_drift(
        self,
        manager: Any,
        game_id: str,
        *,
        engine: Any | None = None,
    ) -> RestoreResult | None:
        if self.snapshot is None:
            return None
        try:
            enabled_map, unresolved = collect_live_mod_state(game_id, manager)
        except Exception as err:
            logger.debug("Deferring pre-restore drift check due to read error: %s", err)
            return None
        live_uids = set(enabled_map.keys()) | unresolved
        in_recovery = (
            self.state.get("restore_pending") is True
            or self.state.get("deployment_in_progress") is True
        )
        allowed_uids = self._collect_expected_trial_uids(engine)
        if in_recovery:
            allowed_uids.update(self.snapshot.active_mod_uids)
        snap_active = self.snapshot.active_mod_uids
        unexpected = sorted(
            uid for uid in live_uids if uid not in snap_active and uid not in allowed_uids
        )
        if not unexpected:
            return None
        msg = (
            "Unexpected mod(s) are enabled outside the troubleshooting trial "
            "and were preserved without modification"
        )
        self.state["restore_conflict"] = {
            "reason": "loadout_drift",
            "unexpected_mods": unexpected,
        }
        return RestoreResult(
            0,
            len(unexpected),
            [(uid, msg) for uid in unexpected],
            conflict_reason="loadout_drift",
        )

    def _check_engine_only_drift(
        self,
        manager: Any,
        game_id: str,
        engine: Any,
    ) -> RestoreResult | None:
        try:
            enabled_map, unresolved = collect_live_mod_state(game_id, manager)
        except Exception as err:
            logger.error("Failed reading live mods before abort recovery: %s", err)
            return RestoreResult(0, 1, [("system", str(err))])
        live_uids = set(enabled_map.keys()) | unresolved
        raw_init = getattr(engine, "initial_active_ids", ())
        init_ids = set(raw_init) if isinstance(raw_init, (set, frozenset, list, tuple)) else set()
        allowed_uids = self._collect_expected_trial_uids(engine) | init_ids
        unexpected = sorted(live_uids - allowed_uids)
        if not unexpected:
            return None
        msg = "Unexpected mod(s) are enabled outside the troubleshooting trial: " + ", ".join(
            unexpected
        )
        self.state["restore_conflict"] = {
            "reason": "loadout_drift",
            "unexpected_mods": unexpected,
        }
        return RestoreResult(
            0,
            len(unexpected),
            [(uid, msg) for uid in unexpected],
            conflict_reason="loadout_drift",
        )

    def _reconcile_batch_exception(
        self,
        game_id: str,
        manager: Any,
        items: list[tuple[str, str, str]],
        *,
        action: str,
        exc: Exception,
        staging_index: Any | None,
    ) -> tuple[int, list[tuple[str, str]]]:
        """Determine which items in a failed batch actually committed before the error."""
        try:
            enabled_map, unresolved = collect_live_mod_state(game_id, manager, staging_index)
        except Exception as query_err:
            logger.error(
                "Could not reconcile live mod state after batch %s error: %s", action, query_err
            )
            return 0, [(mod_uid, str(exc)) for mod_uid, _, _ in items]

        committed_items: list[tuple[str, str, str]] = []
        remaining_failed: list[tuple[str, str]] = []
        for mod_uid, title, file_name in items:
            active_files = enabled_map.get(mod_uid, {})
            if action == "enable":
                is_committed = (
                    (file_name in active_files)
                    if file_name
                    else (mod_uid in enabled_map or mod_uid in unresolved)
                )
            else:
                is_committed = (
                    (file_name not in active_files)
                    if file_name
                    else (mod_uid not in enabled_map and mod_uid not in unresolved)
                )
            if is_committed:
                committed_items.append((mod_uid, title, file_name))
            else:
                remaining_failed.append((mod_uid, str(exc)))

        if action == "enable" and committed_items:
            repairable, discrepancies = verify_expected_deployed_files(
                game_id, manager, committed_items, staging_index
            )
            unverified_uids = {uid for uid, _, _, _ in repairable} | {
                uid for uid, _ in discrepancies
            }
            if unverified_uids:
                still_committed = [
                    item for item in committed_items if item[0] not in unverified_uids
                ]
                for mod_uid, _, _ in committed_items:
                    if mod_uid in unverified_uids:
                        remaining_failed.append((mod_uid, str(exc)))
                committed_items = still_committed

        return len(committed_items), remaining_failed

    def restore_snapshot(
        self,
        manager: Any,
        progress_cb: Callable[[int, int, str], None] | None = None,
        staging_index: Any | None = None,
        *,
        engine: Any | None = None,
        verify_drift: bool | None = None,
        verify_physical: bool = True,
    ) -> RestoreResult:
        """
        Revert mod states to the initial captured snapshot.
        Re-enables mods that were disabled, and disables mods that were enabled.
        """
        if not self.snapshot or not manager:
            return RestoreResult(
                0, 1, [("system", "The original mod loadout snapshot is unavailable")]
            )

        if not self.game_id and self.snapshot and self.snapshot.game_id:
            self.game_id = self.snapshot.game_id

        if not self.game_id or self.snapshot.game_id != self.game_id:
            return RestoreResult(0, 1, [("system", "The snapshot belongs to a different game")])

        if engine is not None:
            consistency_issues = validate_checkpoint_consistency(self, engine)
            if consistency_issues:
                self.state["reconciliation_required"] = True
                self.state["consistency_issues"] = consistency_issues
                return RestoreResult(
                    0,
                    len(consistency_issues),
                    [("checkpoint", msg) for msg in consistency_issues],
                    conflict_reason="checkpoint_inconsistent",
                )

        game_id = self.game_id
        profile_conflict = self._check_profile_binding(manager, game_id, self.snapshot.profile_id)
        if profile_conflict is not None:
            return profile_conflict

        try:
            current_mods = manager.get_local_mods(game_id)
        except Exception as e:
            logger.error("Failed reading current mods during snapshot restore: %s", e)
            return RestoreResult(0, 1, [("system", str(e))])

        if staging_index is None:
            try:
                from dunamodmanager.core.staging import build_staging_index

                staging_index = build_staging_index(game_id)
            except Exception as e:
                logger.debug("Failed building staging index in restore_snapshot: %s", e)

        current_map: dict[str, list[dict[str, Any]]] = {}
        for m in current_mods:
            mid = str(m.get("mod_uid") or "")
            if mid:
                if mid not in current_map:
                    current_map[mid] = []
                current_map[mid].append(m)

        to_enable: list[tuple[str, str, str]] = []
        to_disable: list[tuple[str, str, str]] = []
        expected_enabled_all: list[tuple[str, str, str]] = []

        unresolved: list[tuple[str, str]] = []
        # A process interruption can leave deployment files out of sync with the scanner.
        reapply_enabled = self.state.get("deployment_in_progress") is True
        for mod_uid in sorted(self.snapshot.mods.keys() | current_map.keys()):
            snap = self.snapshot.mods.get(mod_uid)
            curr_entries = current_map.get(mod_uid, [])

            current_enabled_files: dict[str, str] = {}
            for curr in curr_entries:
                title = str(curr.get("title") or curr.get("name") or mod_uid)
                if is_mod_dict_enabled(curr):
                    fn = get_mod_active_file_name(curr)
                    if not fn and staging_index is not None:
                        from dunamodmanager.core.staging import get_mod_staging_dir

                        component_dir = get_mod_staging_dir(game_id, mod_uid, title, staging_index)
                        fn = staging_index.staged_files.get(component_dir)
                    if fn:
                        current_enabled_files[fn] = title
                if curr.get("files"):
                    for f in curr["files"]:
                        if (
                            isinstance(f, dict)
                            and f.get("status") in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
                            and f.get("file_name")
                        ):
                            current_enabled_files[str(f["file_name"])] = str(
                                f.get("title") or title
                            )

            snap_enabled_files: list[tuple[str, str]] = []
            if snap is not None and snap.is_enabled:
                snap_enabled_files = list(snap.enabled_files)
                if not snap_enabled_files and snap.file_name:
                    snap_enabled_files = [(snap.title, snap.file_name)]
                if not snap_enabled_files and staging_index:
                    from dunamodmanager.core.staging import get_mod_staging_dir

                    component_dir = get_mod_staging_dir(game_id, mod_uid, snap.title, staging_index)
                    fn = staging_index.staged_files.get(component_dir)
                    if fn:
                        snap_enabled_files = [(snap.title, fn)]

                if not snap_enabled_files:
                    unresolved.append((mod_uid, "No staged file identified in the baseline"))

            if not current_enabled_files and any(is_mod_dict_enabled(row) for row in curr_entries):
                unresolved.append((mod_uid, "No staged file identified for the enabled mod"))

            snap_enabled_filenames = {fn for _, fn in snap_enabled_files}

            for title, fn in snap_enabled_files:
                expected_enabled_all.append((mod_uid, title, fn))
                if reapply_enabled or fn not in current_enabled_files:
                    to_enable.append((mod_uid, title, fn))

            for fn, title in current_enabled_files.items():
                if fn not in snap_enabled_filenames:
                    to_disable.append((mod_uid, title, fn))

        if unresolved:
            logger.warning("Cannot restore snapshot with unidentified files: %s", unresolved)
            return RestoreResult(0, len(unresolved), unresolved)

        should_verify_drift = (
            verify_drift
            if verify_drift is not None
            else (engine is not None or self.state.get("trial_active") is True)
        )
        if should_verify_drift and to_disable:
            in_recovery = (
                self.state.get("restore_pending") is True
                or self.state.get("deployment_in_progress") is True
            )
            allowed_trial_uids = self._collect_expected_trial_uids(engine)
            if in_recovery:
                allowed_trial_uids.update(self.snapshot.active_mod_uids)
            drift_items = [
                (
                    mod_uid,
                    f"Mod '{title}' ({file_name}) was enabled outside the troubleshooting trial "
                    "and was preserved without modification",
                )
                for mod_uid, title, file_name in to_disable
                if mod_uid not in allowed_trial_uids
            ]
            if drift_items:
                logger.warning(
                    "Refusing automatic snapshot restore due to out-of-band mod edits: %s",
                    drift_items,
                )
                self.state["restore_conflict"] = {
                    "reason": "loadout_drift",
                    "unexpected_mods": [uid for uid, _ in drift_items],
                }
                return RestoreResult(
                    0,
                    len(drift_items),
                    drift_items,
                    conflict_reason="loadout_drift",
                    remaining_count=len(to_enable) + len(to_disable),
                )

        restored = 0
        errors = 0
        failed: list[tuple[str, str]] = []
        remaining_count = 0

        batch_kwargs: dict[str, Any] = {"batch_db_update": True}
        if staging_index is not None:
            batch_kwargs["staging_index"] = staging_index
        if progress_cb is not None:
            batch_kwargs["progress_callback"] = progress_cb

        total_ops = len(to_enable) + len(to_disable)
        if total_ops > 0:
            logger.info(
                "Restoring snapshot: enabling %d mod(s), disabling %d mod(s)",
                len(to_enable),
                len(to_disable),
            )

        if to_disable:
            try:
                res_dis = manager.disable_mods_batch(game_id, to_disable, **batch_kwargs)
                restored += len(res_dis.successful)
                errors += len(res_dis.failed)
                remaining_count += len(res_dis.failed)
                for item, exc in res_dis.failed:
                    mod_uid = item[0] if isinstance(item, tuple) else str(item)
                    failed.append((mod_uid, str(exc)))
            except Exception as e:
                logger.error("Error during batch disable restore: %s", e)
                committed, batch_failed = self._reconcile_batch_exception(
                    game_id,
                    manager,
                    to_disable,
                    action="disable",
                    exc=e,
                    staging_index=staging_index,
                )
                restored += committed
                errors += len(batch_failed)
                remaining_count += len(batch_failed)
                failed.extend(batch_failed)
            if errors:
                remaining_count += len(to_enable)
                return RestoreResult(restored, errors, failed, remaining_count=remaining_count)

        if to_enable:
            try:
                res_en = manager.enable_mods_batch(game_id, to_enable, **batch_kwargs)
                restored += len(res_en.successful)
                errors += len(res_en.failed)
                for item, exc in res_en.failed:
                    mod_uid = item[0] if isinstance(item, tuple) else str(item)
                    title = item[1] if isinstance(item, tuple) and len(item) > 1 else mod_uid
                    file_name = item[2] if isinstance(item, tuple) and len(item) > 2 else ""

                    try:
                        _restore_from_staging(
                            manager, game_id, mod_uid, title, file_name, staging_index
                        )
                    except Exception as fb_err:
                        logger.warning(
                            "Fallback staging recovery failed for mod %s: %s", mod_uid, fb_err
                        )
                        failed.append((mod_uid, f"{exc}. Staging recovery failed: {fb_err}"))
                        remaining_count += 1
                    else:
                        restored += 1
                        errors -= 1
            except Exception as e:
                logger.error("Error during batch enable restore: %s", e)
                committed, batch_failed = self._reconcile_batch_exception(
                    game_id,
                    manager,
                    to_enable,
                    action="enable",
                    exc=e,
                    staging_index=staging_index,
                )
                restored += committed
                errors += len(batch_failed)
                remaining_count += len(batch_failed)
                failed.extend(batch_failed)

        if errors:
            return RestoreResult(restored, errors, failed, remaining_count=remaining_count)

        if verify_physical and expected_enabled_all:
            repairable, discrepancies = verify_expected_deployed_files(
                game_id, manager, expected_enabled_all, staging_index
            )
            for mod_uid, msg in discrepancies:
                errors += 1
                failed.append((mod_uid, msg))
            repaired_items: list[tuple[str, str, str]] = []
            for mod_uid, title, file_name, reason in repairable:
                logger.warning(
                    "Repairing missing/incomplete deployed file(s) for %s (%s): %s",
                    title,
                    file_name,
                    reason,
                )
                try:
                    _restore_from_staging(
                        manager, game_id, mod_uid, title, file_name, staging_index
                    )
                except Exception as repair_err:
                    logger.error(
                        "Failed repairing deployed files for %s (%s): %s",
                        title,
                        file_name,
                        repair_err,
                    )
                    errors += 1
                    remaining_count += 1
                    failed.append((mod_uid, f"Failed repairing deployed files: {repair_err}"))
                else:
                    restored += 1
                    repaired_items.append((mod_uid, title, file_name))

            if repaired_items:
                post_repair, post_discrepancies = verify_expected_deployed_files(
                    game_id, manager, repaired_items, staging_index
                )
                for mod_uid, _, _, reason in post_repair:
                    errors += 1
                    remaining_count += 1
                    failed.append((mod_uid, f"Post-repair verification failed: {reason}"))
                for mod_uid, msg in post_discrepancies:
                    errors += 1
                    failed.append((mod_uid, msg))

        if total_ops == 0 and errors == 0:
            logger.info("Snapshot restore: mod states and deployed files verified")

        return RestoreResult(restored, errors, failed, remaining_count=remaining_count)

    def end_session(
        self,
        restore: bool = False,
        manager: Any | None = None,
    ) -> RestoreResult | None:
        """Terminate the active troubleshooting session, optionally restoring the snapshot."""
        restore_result: RestoreResult | None = None
        if restore and manager:
            try:
                restore_result = self.restore_snapshot(manager)
            except Exception as e:
                logger.error("Exception during restore_snapshot in end_session: %s", e)
                restore_result = RestoreResult(0, 1, [("system", str(e))])

            if restore_result and restore_result.error_count > 0:
                logger.warning(
                    "Restoration completed with %d error(s). "
                    "Retaining snapshot and session for retry.",
                    restore_result.error_count,
                )
                self.state["last_restore_errors"] = restore_result.failed_items
                self.state["restore_pending"] = True
                return restore_result

        self.is_active = False
        self.snapshot = None
        self.history_stack.clear()
        self.state.clear()
        logger.info("Troubleshooting session ended")
        return restore_result

    def to_dict(self) -> dict[str, Any]:
        """Serialize session manager state to dictionary."""
        return {
            "game_id": self.game_id,
            "is_active": self.is_active,
            "snapshot": self.snapshot.to_dict() if self.snapshot else None,
            "history_stack": list(self.history_stack),
            "state": dict(self.state),
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> TroubleshootingSessionManager:
        """Deserialize session manager state from dictionary."""
        if not isinstance(d, dict):
            raise ValueError("Invalid troubleshooting session")
        history = d.get("history_stack", [])
        state = d.get("state", {})
        snap_data = d.get("snapshot")
        if (
            not isinstance(history, list)
            or any(not isinstance(step, str) for step in history)
            or not isinstance(state, dict)
            or any(
                flag in state and not isinstance(state[flag], bool)
                for flag in (
                    "restore_pending",
                    "deployment_in_progress",
                    "cleanup_pending",
                    "reconciliation_required",
                )
            )
            or (snap_data is not None and not isinstance(snap_data, dict))
        ):
            raise ValueError("Invalid troubleshooting session state")
        mgr = cls()
        mgr.game_id = d.get("game_id")
        mgr.is_active = bool(d.get("is_active", False))
        mgr.history_stack = list(history)
        mgr.state = dict(state)
        if isinstance(snap_data, dict):
            mgr.snapshot = ModSnapshot.from_dict(snap_data)
        return mgr

    def run_checkpointed_bisection(
        self,
        engine: Any,
        manager: Any,
        game_id: str,
        operation: Callable[[], Any],
        *,
        starting: bool = False,
    ) -> Any:
        """Persist pre- and post-step recovery checkpoints around a bisection operation."""
        from dunamodmanager.core.troubleshooting.persistence import save_troubleshooting_session

        if not self.is_active:
            raise RuntimeError("The troubleshooting session is no longer active")
        can_capture_baseline = (
            starting and not engine.state.history_frames and not engine.state.currently_deployed_ids
        )
        snapshot = self.require_snapshot(game_id, manager, capture=can_capture_baseline)
        if getattr(engine, "profile_id", None) is None and snapshot.profile_id is not None:
            engine.profile_id = snapshot.profile_id
        was_pending = self.state.get("restore_pending", False)
        was_deploying = self.state.get("deployment_in_progress", False)
        self.state["trial_active"] = True
        self.state["restore_pending"] = True
        self.state["deployment_in_progress"] = True
        try:
            save_troubleshooting_session(self, engine)
        except Exception:
            if not was_pending:
                self.state.pop("restore_pending", None)
            if not was_deploying:
                self.state.pop("deployment_in_progress", None)
            raise

        step = operation()
        if not engine.state.deployment_failed:
            self.state.pop("deployment_in_progress", None)
            self._record_expected_trial_files(engine)
            if not step.is_terminal:
                self.state.pop("restore_pending", None)
        try:
            save_troubleshooting_session(self, engine)
        except Exception:
            self.state["restore_pending"] = True
            self.state["deployment_in_progress"] = True
            raise
        return step

    def restore_checkpoint(
        self,
        engine: Any | None,
        manager: Any,
        game_id: str | None,
    ) -> RestoreResult:
        """Restore the pre-bisection snapshot or abort bisection and update continuity state."""
        from dunamodmanager.core.troubleshooting.bisector import BisectorStage
        from dunamodmanager.core.troubleshooting.persistence import (
            clear_troubleshooting_session,
            save_troubleshooting_session,
        )

        if not game_id:
            raise ValueError("Cannot restore a troubleshooting session without a game")
        if self.snapshot is None and engine is None:
            return RestoreResult(0, 1, [("system", "No troubleshooting baseline")])

        consistency_issues = validate_checkpoint_consistency(self, engine)
        if consistency_issues:
            self.state["reconciliation_required"] = True
            self.state["consistency_issues"] = consistency_issues
            return RestoreResult(
                0,
                len(consistency_issues),
                [("checkpoint", msg) for msg in consistency_issues],
                conflict_reason="checkpoint_inconsistent",
            )

        expected_profile = (
            self.snapshot.profile_id
            if self.snapshot is not None
            else getattr(engine, "profile_id", None)
        )
        profile_conflict = self._check_profile_binding(manager, game_id, expected_profile)
        if profile_conflict is not None:
            return profile_conflict

        was_cleanup_pending = self.state.get("cleanup_pending") is True
        if self.snapshot is not None:
            pre_conflict = self._check_loadout_drift(manager, game_id, engine=engine)
            if pre_conflict is not None:
                return pre_conflict
        elif engine is not None:
            pre_conflict = self._check_engine_only_drift(manager, game_id, engine)
            if pre_conflict is not None:
                return pre_conflict

        self.state["restore_pending"] = True
        if engine is not None and not was_cleanup_pending:
            engine.is_step_deployed = False
        save_troubleshooting_session(self, engine)

        if self.snapshot is not None:
            result = self.restore_snapshot(
                manager,
                engine=engine,
                verify_drift=True,
                verify_physical=True,
            )
        else:
            assert engine is not None
            success = engine.abort_bisection(game_id)
            failed = [(str(item), str(error)) for item, error in engine.deployer.last_failed_items]
            result = RestoreResult(0, 0 if success else max(1, len(failed)), failed)

        if result.error_count == 0:
            if engine is not None and engine.stage != BisectorStage.COMPLETE:
                engine.stage = BisectorStage.ABORTED
            try:
                clear_troubleshooting_session(game_id, session=self)
            except OSError as cleanup_err:
                logger.warning(
                    "Restored mods for %s, but checkpoint cleanup failed: %s",
                    game_id,
                    cleanup_err,
                )
                self.state.pop("restore_pending", None)
                self.state.pop("deployment_in_progress", None)
                self.state.pop("restore_conflict", None)
                self.state.pop("last_restore_errors", None)
                self.state["cleanup_pending"] = True
                try:
                    save_troubleshooting_session(self, engine)
                except OSError as save_err:
                    logger.warning(
                        "Could not persist cleanup_pending marker for %s: %s", game_id, save_err
                    )
                return RestoreResult(
                    result.restored_count,
                    1,
                    [
                        (
                            "checkpoint",
                            f"Mods were restored, but could not remove recovery checkpoint: "
                            f"{cleanup_err}",
                        )
                    ],
                    cleanup_pending=True,
                )
            self.snapshot = None
            self.state.pop("cleanup_pending", None)
            self.state.pop("restore_pending", None)
            self.state.pop("deployment_in_progress", None)
            self.state.pop("restore_conflict", None)
            self.state.pop("last_restore_errors", None)
        else:
            self.state["last_restore_errors"] = result.failed_items
            if result.conflict_reason is None:
                self.state.pop("restore_conflict", None)
                self._record_expected_trial_files(engine)
            if was_cleanup_pending:
                self.state.pop("restore_pending", None)
                self.state["cleanup_pending"] = True
            save_troubleshooting_session(self, engine)
        return result


def _restore_from_staging(
    manager: Any,
    game_id: str,
    mod_uid: str,
    title: str,
    file_name: str,
    staging_index: Any,
) -> None:
    from dunamodmanager.core.deployment_lock import hold_deployment_lock
    from dunamodmanager.core.game_domain import get_game_domain
    from dunamodmanager.core.plugins import plugin_registry
    from dunamodmanager.core.staging import (
        deployment_transaction,
        get_mod_staging_dir,
        get_staged_file_name,
        stage_mod,
    )

    plugin = plugin_registry.get_plugin(game_id)
    if not plugin.deployment_root:
        raise ValueError(f"No deployment root configured for {game_id}")
    game_domain = get_game_domain(game_id)
    db = manager.db
    with hold_deployment_lock(game_domain, manager=manager, db=db):
        mod_dir = get_mod_staging_dir(
            game_id, mod_uid, title, staging_index=staging_index, file_name=file_name
        )
        if (
            not mod_dir.is_dir()
            or get_staged_file_name(game_id, mod_uid, title, staging_dir=mod_dir) != file_name
        ):
            raise FileNotFoundError(f"No matching staged files for {title} ({file_name})")
        active_profile = db.profiles.get_active_profile(game_domain)
        profile_id = str(active_profile["profile_id"]) if active_profile else "default"
        order = (
            db.deploy_order.get_mod_tier_info(game_domain, profile_id, mod_uid)
            if plugin.deploy_order.enabled
            else None
        )
        tools = db.tools.get_tools_for_mod(game_domain, mod_uid)
        is_isolated = bool(tools) and all(
            tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED for tool in tools
        )
        with deployment_transaction(), db.get_connection():
            stage_mod(
                mod_dir,
                plugin.deployment_root,
                plugin=plugin,
                order_index=order["order_index"] if order else None,
                tier=(order.get("tier") or DeployOrderTier.BODY)
                if order
                else DeployOrderTier.UNORDERED,
                is_isolated_tool=is_isolated,
                conflict_service=manager.conflict_service,
                game_id=game_domain,
                profile_id=profile_id,
            )
            db.update_local_file_status(
                game_domain, file_name, ModStatus.ACTIVE_TOOL if tools else ModStatus.ENABLED
            )
            db.set_active_file(game_domain, mod_uid, title, file_name)

            if is_isolated or not plugin.deploy_order.enabled:
                return
            from dunamodmanager.core.services.load_order_sync import sync_deployment_load_order

            sync_deployment_load_order(plugin, game_domain, db, manager, profile_id)


def restore_saved_troubleshooting_session(
    session_data: dict[str, Any],
    bisector_data: dict[str, Any] | None,
    game_id: str,
    manager: Any,
    *,
    live_session: TroubleshootingSessionManager | None = None,
) -> RestoreResult:
    """Restore a persisted troubleshooting checkpoint and end matching live session state."""
    from dunamodmanager.core.troubleshooting.bisector import BisectorEngine

    mgr = TroubleshootingSessionManager.from_dict(session_data)
    mgr.game_id = game_id
    engine = (
        BisectorEngine.from_dict(bisector_data, manager=manager)
        if isinstance(bisector_data, dict) and bisector_data
        else None
    )
    res = mgr.restore_checkpoint(engine, manager, game_id)
    if res and getattr(res, "error_count", 0) == 0 and live_session is not None:
        live_session.end_session(restore=False)
    return res
