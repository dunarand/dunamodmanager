"""Repair and integrity verification service for game mod deployments."""

import logging
import threading
from collections.abc import Callable
from contextlib import closing
from typing import Any

from dunamodmanager.core import verifier
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.parser import get_game_domain
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.verifier import GameScanReport

logger = logging.getLogger(__name__)


class RepairService:
    """Service handling mod deployment integrity verification, repairs, and cleanup."""

    def __init__(
        self,
        db: DatabaseManager,
        manager: Any | None = None,
        get_local_mods_fn: Callable[..., list[dict[str, Any]]] | None = None,
    ) -> None:
        self.db = db
        self._manager = manager
        self._get_local_mods_fn = get_local_mods_fn

    def set_local_mods_provider(self, fn: Callable[..., list[dict[str, Any]]]) -> None:
        """Set or update the callable provider for local mods list."""
        self._get_local_mods_fn = fn

    def _get_local_mods(self, game_name: str, **kwargs: Any) -> list[dict[str, Any]]:
        """Retrieve local mods from parent manager facade or custom provider."""
        from dunamodmanager.core.services.local_mods_resolver import resolve_local_mods

        return resolve_local_mods(
            self._manager,
            self._get_local_mods_fn,
            game_name,
            prefer_provider=False,
            required_owner="RepairService",
            **kwargs,
        )

    def verify_game_deployment(
        self,
        game_name: str,
        skip_ignored: bool = True,
        progress_callback: Any = None,
        cancel_token: threading.Event | None = None,
    ) -> Any:
        """Scan and verify deployment integrity for Enabled mods."""
        kwargs: dict[str, Any] = {"skip_ignored": skip_ignored}
        if self._manager is not None:
            kwargs["manager"] = self._manager
        if progress_callback is not None:
            kwargs["progress_callback"] = progress_callback
        if cancel_token is not None:
            kwargs["cancel_token"] = cancel_token
        return verifier.verify_game_deployment(game_name, **kwargs)

    def verify_mods_integrity(
        self,
        game_name: str,
        mod_uids: list[str],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> GameScanReport:
        """Verify integrity for a specific list of mod IDs."""
        game_domain = get_game_domain(game_name)
        local_mods = self._get_local_mods(game_name, mod_uids=mod_uids)
        ignored = self.db.get_ignored_repairs(game_domain)
        report = GameScanReport(game_name=game_name, ignored_mod_uids=ignored)

        mod_uid_set = {str(m) for m in mod_uids}
        total_candidates = [
            m
            for m in local_mods
            if str(m.get("mod_uid", "")) in mod_uid_set
            and (
                next(
                    (
                        f
                        for f in m.get("files", [])
                        if f.get("file_name") == m.get("active_file_name", "")
                    ),
                    None,
                )
                or {}
            ).get("status", m.get("active_status", ""))
            == ModStatus.ENABLED
        ]
        total_count = len(total_candidates)

        with closing(ConflictService(self.db, manager=self._manager)) as conflict_service:
            return self._verify_candidates(
                game_name,
                local_mods,
                mod_uid_set,
                report,
                conflict_service,
                total_count,
                progress_callback,
                cancel_token,
            )

    def _verify_candidates(
        self,
        game_name: str,
        local_mods: list[dict[str, Any]],
        mod_uid_set: set[str],
        report: GameScanReport,
        conflict_service: ConflictService,
        total_count: int,
        progress_callback: Callable[[int, int, str], None] | None,
        cancel_token: threading.Event | None,
    ) -> GameScanReport:
        processed = 0
        for mod in local_mods:
            if cancel_token and cancel_token.is_set():
                logger.info("Integrity check cancelled for %s", game_name)
                break
            m_id = str(mod.get("mod_uid", ""))
            if m_id not in mod_uid_set:
                continue
            fname = mod.get("active_file_name", "")
            files = mod.get("files", [])
            active_f_dict = next(
                (f for f in files if f.get("file_name") == fname),
                None,
            )
            status = active_f_dict.get("status") if active_f_dict else mod.get("active_status", "")
            title = mod.get("title", "Unknown")
            if status != ModStatus.ENABLED:
                continue

            processed += 1
            if progress_callback:
                progress_callback(processed, total_count, title)

            report.total_enabled += 1
            report.mod_titles[m_id] = title
            report.mod_files[m_id] = fname

            issues = verifier.verify_mod_integrity(
                game_name, m_id, title, fname, db=self.db, conflict_service=conflict_service
            )
            if issues:
                report.issues_by_mod[m_id] = issues
            else:
                report.healthy_count += 1

        return report

    def repair_mod(self, game_name: str, mod_uid: str, title: str | None = None) -> bool:
        """Repair deployment for a single mod."""
        target_mod_uid = normalize_mod_uid(mod_uid)
        local_mods = self._get_local_mods(game_name, mod_uids=[target_mod_uid])
        target = None
        if title:
            target = next(
                (
                    m
                    for m in local_mods
                    if str(m.get("mod_uid")) == str(target_mod_uid) and m.get("title") == title
                ),
                None,
            )
        if not target:
            target = next(
                (m for m in local_mods if str(m.get("mod_uid")) == str(target_mod_uid)),
                None,
            )
        if not target:
            raise ValueError(f"Mod with ID {mod_uid} not found locally.")

        mod_uid_val = str(target.get("mod_uid"))
        title_val = target.get("title", "Unknown")
        file_name = target.get("active_file_name", "")
        cs = getattr(self._manager, "conflict_service", None)
        kwargs: dict[str, Any] = {}
        if cs is not None:
            kwargs["conflict_service"] = cs
        return verifier.repair_mod_deployment(
            game_name, mod_uid_val, title_val, file_name, **kwargs
        )

    def repair_mods_batch(
        self,
        game_name: str,
        mod_uids: list[str],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
    ) -> list[str]:
        """Repair deployment for multiple mods. Returns repaired mod IDs."""
        logger.info("Starting batch repair for %d mod(s) in %s...", len(mod_uids), game_name)
        repaired: list[str] = []
        total = len(mod_uids)
        for idx, mid in enumerate(mod_uids):
            if cancel_token and cancel_token.is_set():
                logger.info("Batch repair cancelled for %s", game_name)
                break
            if progress_callback:
                progress_callback(idx + 1, total, mid)
            try:
                if self.repair_mod(game_name, mid):
                    repaired.append(mid)
            except Exception as e:
                logger.error("Failed to repair mod %s: %s", mid, e, exc_info=True)
        logger.info(
            "Batch repair finished for %s: %d/%d mod(s) repaired successfully.",
            game_name,
            len(repaired),
            len(mod_uids),
        )
        return repaired

    def ignore_mod_repair(
        self, game_name: str, mod_uid: str, ignored: bool = True, rel_path: str = "*"
    ) -> None:
        """Mark or unmark a mod repair warning as ignored."""
        logger.info(
            "Set repair ignored=%s for mod %s (path=%s) in %s",
            ignored,
            mod_uid,
            rel_path,
            game_name,
        )
        game_domain = get_game_domain(game_name)
        if ":" in str(mod_uid) and rel_path == "*":
            mid_part, rel_part = str(mod_uid).split(":", 1)
            self.db.set_mod_repair_ignored(game_domain, mid_part, ignored, rel_path=rel_part)
        else:
            self.db.set_mod_repair_ignored(game_domain, str(mod_uid), ignored, rel_path=rel_path)

    def ignore_mods_repair_batch(
        self, game_name: str, mod_uids: list[str], ignored: bool = True
    ) -> None:
        """Mark multiple mods as ignored for repair."""
        logger.info(
            "Batch set repair ignored=%s for %d mod(s) in %s", ignored, len(mod_uids), game_name
        )
        game_domain = get_game_domain(game_name)
        for mid in mod_uids:
            if ":" in str(mid):
                mid_part, rel_part = str(mid).split(":", 1)
                self.db.set_mod_repair_ignored(game_domain, mid_part, ignored, rel_path=rel_part)
            else:
                self.db.set_mod_repair_ignored(game_domain, str(mid), ignored, rel_path="*")

    def cleanup_zombie_records(self, game_name: str) -> dict[str, int]:
        """Clean up orphaned dependency and override records for a game."""
        return self.db.cleanup_zombie_records(get_game_domain(game_name))
