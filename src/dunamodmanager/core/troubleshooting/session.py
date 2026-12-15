"""Session state manager and mod snapshot/restore engine."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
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


@dataclass
class ModSnapshot:
    """Immutable baseline snapshot of all installed mods for a game."""

    game_id: str
    timestamp: float = field(default_factory=time.time)
    mods: dict[str, ModSnapshotEntry] = field(default_factory=dict)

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
        mods_dict = {str(k): ModSnapshotEntry.from_dict(v) for k, v in raw_mods.items()}
        if any(key != entry.mod_uid for key, entry in mods_dict.items()):
            raise ValueError("Snapshot keys must match their parent mod UUIDs")
        return cls(
            game_id=str(d.get("game_id", "")),
            timestamp=float(d.get("timestamp", time.time())),
            mods=mods_dict,
        )


@dataclass
class RestoreResult:
    """Result of restoring a mod snapshot."""

    restored_count: int
    error_count: int
    failed_items: list[tuple[str, str]] = field(default_factory=list)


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

        snapshot = ModSnapshot(game_id=game_id, mods=snapshot_entries)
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

    def restore_snapshot(
        self,
        manager: Any,
        progress_cb: Callable[[int, int, str], None] | None = None,
        staging_index: Any | None = None,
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

        game_id = self.game_id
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
                if reapply_enabled or fn not in current_enabled_files:
                    to_enable.append((mod_uid, title, fn))

            for fn, title in current_enabled_files.items():
                if fn not in snap_enabled_filenames:
                    to_disable.append((mod_uid, title, fn))

        if unresolved:
            logger.warning("Cannot restore snapshot with unidentified files: %s", unresolved)
            return RestoreResult(0, len(unresolved), unresolved)

        total_ops = len(to_enable) + len(to_disable)
        if total_ops == 0:
            logger.info("Snapshot restore: mod states already match snapshot")
            return RestoreResult(0, 0)

        logger.info(
            "Restoring snapshot: enabling %d mod(s), disabling %d mod(s)",
            len(to_enable),
            len(to_disable),
        )

        restored = 0
        errors = 0
        failed: list[tuple[str, str]] = []

        batch_kwargs: dict[str, Any] = {"batch_db_update": True}
        if staging_index is not None:
            batch_kwargs["staging_index"] = staging_index
        if progress_cb is not None:
            batch_kwargs["progress_callback"] = progress_cb

        if to_disable:
            try:
                res_dis = manager.disable_mods_batch(game_id, to_disable, **batch_kwargs)
                restored += len(res_dis.successful)
                errors += len(res_dis.failed)
                for item, exc in res_dis.failed:
                    mod_uid = item[0] if isinstance(item, tuple) else str(item)
                    failed.append((mod_uid, str(exc)))
            except Exception as e:
                logger.error("Error during batch disable restore: %s", e)
                errors += len(to_disable)
                failed.extend((mod_uid, str(e)) for mod_uid, _, _ in to_disable)
            if errors:
                return RestoreResult(restored, errors, failed)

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
                    else:
                        restored += 1
                        errors -= 1
            except Exception as e:
                logger.error("Error during batch enable restore: %s", e)
                errors += len(to_enable)
                failed.extend((mod_uid, str(e)) for mod_uid, _, _ in to_enable)

        return RestoreResult(restored, errors, failed)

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
                for flag in ("restore_pending", "deployment_in_progress")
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
        self.require_snapshot(game_id, manager, capture=can_capture_baseline)
        was_pending = self.state.get("restore_pending", False)
        was_deploying = self.state.get("deployment_in_progress", False)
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
        self.state["restore_pending"] = True
        save_troubleshooting_session(self, engine)
        if self.snapshot is not None:
            result = self.restore_snapshot(manager)
        else:
            assert engine is not None
            success = engine.abort_bisection(game_id)
            failed = [(str(item), str(error)) for item, error in engine.deployer.last_failed_items]
            result = RestoreResult(0, 0 if success else max(1, len(failed)), failed)
        if result.error_count == 0:
            if engine is not None and engine.stage != BisectorStage.COMPLETE:
                engine.stage = BisectorStage.ABORTED
            clear_troubleshooting_session(game_id, session=self)
            self.snapshot = None
        else:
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
