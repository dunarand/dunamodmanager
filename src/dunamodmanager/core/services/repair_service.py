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
        ignored = self.db.get_ignored_repairs(game_domain)
        active_profile_id: str | None = None
        try:
            active_prof = self.db.profiles.get_active_profile(game_domain)
            if isinstance(active_prof, dict) and active_prof.get("profile_id"):
                active_profile_id = str(active_prof["profile_id"])
            elif active_prof is not None and hasattr(active_prof, "__getitem__"):
                active_profile_id = str(active_prof["profile_id"])
        except Exception as exc:
            logger.debug(
                "Could not query active profile for %s integrity check: %s", game_domain, exc
            )

        report = GameScanReport(
            game_name=game_name,
            ignored_mod_uids=ignored,
            profile_id=active_profile_id,
        )

        mod_uid_set = {
            normalize_mod_uid(str(m)) if self._is_uuid_like(str(m)) else str(m) for m in mod_uids
        }
        persisted = (
            None
            if (self._manager is None and self._get_local_mods_fn is not None)
            else verifier._load_persisted_enabled_obligations(self.db, game_domain)
        )
        if persisted is not None:
            total_candidates = [
                entry for entry in persisted if str(entry.get("mod_uid", "")) in mod_uid_set
            ]
        else:
            local_mods = self._get_local_mods(game_name, mod_uids=mod_uids)
            total_candidates = []
            for mod in local_mods:
                m_id = str(mod.get("mod_uid", ""))
                if m_id not in mod_uid_set:
                    continue
                files = mod.get("files", [])
                if files:
                    found_any = False
                    for f in files:
                        if f.get("status") == ModStatus.ENABLED:
                            pkg_mod = dict(mod)
                            pkg_mod["active_file_name"] = f.get("file_name", "")
                            pkg_mod["active_status"] = ModStatus.ENABLED
                            total_candidates.append(pkg_mod)
                            found_any = True
                    if not found_any and mod.get("active_status") == ModStatus.ENABLED:
                        total_candidates.append(mod)
                elif mod.get("active_status") == ModStatus.ENABLED:
                    total_candidates.append(mod)

        total_count = len(total_candidates)

        with closing(ConflictService(self.db, manager=self._manager)) as conflict_service:
            return self._verify_candidates(
                game_name,
                total_candidates,
                mod_uid_set,
                report,
                conflict_service,
                total_count,
                progress_callback,
                cancel_token,
                use_locked_verifier=persisted is not None,
            )

    @staticmethod
    def _is_uuid_like(value: str) -> bool:
        try:
            normalize_mod_uid(value)
            return True
        except ValueError:
            return False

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
        *,
        use_locked_verifier: bool = False,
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

            key = verifier._make_component_report_key(
                m_id, title, fname, local_mods, report.mod_titles
            )
            report.total_enabled += 1
            report.mod_titles[key] = title
            report.mod_files[key] = fname
            report.mod_uids[key] = m_id

            degraded_reasons: list[str] = []
            if use_locked_verifier:
                with verifier.hold_deployment_lock(game_name, db=self.db):
                    issues = verifier._verify_mod_locked(
                        game_name,
                        m_id,
                        title,
                        fname,
                        self.db,
                        conflict_service,
                        report.profile_id,
                        degraded_out=degraded_reasons,
                    )
            else:
                issues = verifier.verify_mod_integrity(
                    game_name, m_id, title, fname, db=self.db, conflict_service=conflict_service
                )
            if degraded_reasons:
                report.degraded_keys.add(key)
            if issues:
                report.issues_by_mod[key] = issues
            else:
                report.healthy_count += 1

        return report

    def _resolve_repair_target(
        self,
        game_name: str,
        mod_uid: str,
        title: str | None = None,
        file_name: str | None = None,
    ) -> tuple[str, str, str]:
        """Resolve (normalized_mod_uid, title, file_name) for a repair target."""
        game_domain = get_game_domain(game_name)
        raw = str(mod_uid)
        target_uid: str | None = None
        inferred_file_name = file_name or ""
        try:
            target_uid = normalize_mod_uid(raw)
        except ValueError:
            # Handle compound report keys such as "<uuid>_<title>_<file_name>".
            if "_" in raw:
                prefix = raw.split("_", 1)[0]
                try:
                    target_uid = normalize_mod_uid(prefix)
                except ValueError as err:
                    raise ValueError(f"Mod with ID {mod_uid} not found locally.") from err
                if not inferred_file_name:
                    suffix = raw[len(prefix) + 1 :]
                    # Match against persisted filenames to extract the exact component archive.
                    persisted = (
                        verifier._load_persisted_enabled_obligations(self.db, game_domain) or []
                    )
                    for entry in persisted:
                        if entry["mod_uid"] == target_uid:
                            cand_fn = entry["active_file_name"]
                            if cand_fn and (suffix == cand_fn or suffix.endswith(f"_{cand_fn}")):
                                inferred_file_name = cand_fn
                                title = title or entry["title"]
                                break
            else:
                raise

        if self._manager is not None or self._get_local_mods_fn is None:
            persisted_all = verifier._load_persisted_enabled_obligations(self.db, game_domain)
            if persisted_all is not None:
                if inferred_file_name:
                    matched = next(
                        (
                            entry
                            for entry in persisted_all
                            if entry["mod_uid"] == target_uid
                            and entry["active_file_name"] == inferred_file_name
                        ),
                        None,
                    )
                    if matched is not None:
                        return (
                            str(matched["mod_uid"]),
                            title or str(matched["title"]),
                            inferred_file_name,
                        )
                    local_status, _prof_status = verifier._read_current_file_state(
                        self.db, game_domain, "default", inferred_file_name
                    )
                    if local_status is not None:
                        return (target_uid, title or inferred_file_name, inferred_file_name)
                else:
                    uid_matches = [
                        entry for entry in persisted_all if entry["mod_uid"] == target_uid
                    ]
                    if title:
                        titled = next(
                            (entry for entry in uid_matches if entry["title"] == title),
                            None,
                        )
                        if titled is not None:
                            return (
                                str(titled["mod_uid"]),
                                str(titled["title"]),
                                str(titled["active_file_name"]),
                            )
                    if len(uid_matches) == 1:
                        only = uid_matches[0]
                        return (
                            str(only["mod_uid"]),
                            title or str(only["title"]),
                            str(only["active_file_name"]),
                        )

        local_mods = self._get_local_mods(game_name, mod_uids=[target_uid])
        target = None
        if inferred_file_name:
            target = next(
                (
                    m
                    for m in local_mods
                    if str(m.get("mod_uid")) == target_uid
                    and any(f.get("file_name") == inferred_file_name for f in m.get("files", []))
                ),
                None,
            )
        if not target and title:
            target = next(
                (
                    m
                    for m in local_mods
                    if str(m.get("mod_uid")) == target_uid and m.get("title") == title
                ),
                None,
            )
        if not target:
            target = next(
                (m for m in local_mods if str(m.get("mod_uid")) == target_uid),
                None,
            )
        if not target:
            raise ValueError(f"Mod with ID {mod_uid} not found locally.")

        mod_uid_val = str(target.get("mod_uid"))
        title_val = title or target.get("title", "Unknown")
        resolved_file_name = inferred_file_name or target.get("active_file_name", "")
        return (mod_uid_val, str(title_val), str(resolved_file_name))

    def repair_mod(
        self,
        game_name: str,
        mod_uid: str,
        title: str | None = None,
        *,
        file_name: str | None = None,
        issues: list[verifier.ModVerificationIssue] | None = None,
        expected_profile_id: str | None = None,
        require_enabled: bool = True,
    ) -> bool:
        """Repair deployment for a single mod or component."""
        mod_uid_val, title_val, resolved_file_name = self._resolve_repair_target(
            game_name, mod_uid, title=title, file_name=file_name
        )
        cs = getattr(self._manager, "conflict_service", None)
        kwargs: dict[str, Any] = {}
        if cs is not None:
            kwargs["conflict_service"] = cs
        if issues is not None:
            kwargs["issues"] = issues
        if expected_profile_id is not None:
            kwargs["expected_profile_id"] = expected_profile_id
        if require_enabled:
            kwargs["require_enabled"] = True
        return verifier.repair_mod_deployment(
            game_name, mod_uid_val, title_val, resolved_file_name, **kwargs
        )

    def repair_mods_batch(
        self,
        game_name: str,
        mod_uids: list[str],
        progress_callback: Callable[[int, int, str], None] | None = None,
        cancel_token: threading.Event | None = None,
        *,
        report: GameScanReport | None = None,
    ) -> list[str]:
        """Repair deployment for multiple mods or report keys. Returns repaired keys."""
        logger.info("Starting batch repair for %d mod(s) in %s...", len(mod_uids), game_name)
        repaired: list[str] = []
        total = len(mod_uids)
        expected_profile_id = report.profile_id if report is not None else None
        for idx, mid in enumerate(mod_uids):
            if cancel_token and cancel_token.is_set():
                logger.info("Batch repair cancelled for %s", game_name)
                break
            if progress_callback:
                progress_callback(idx + 1, total, mid)
            try:
                if report is not None and mid in report.mod_uids:
                    target_uid = report.mod_uids[mid]
                    target_title = report.mod_titles.get(mid)
                    target_file = report.mod_files.get(mid, "") or None
                    target_issues = report.issues_by_mod.get(mid)
                    ok = self.repair_mod(
                        game_name,
                        target_uid,
                        title=target_title,
                        file_name=target_file,
                        issues=target_issues,
                        expected_profile_id=expected_profile_id,
                        require_enabled=True,
                    )
                else:
                    ok = self.repair_mod(
                        game_name,
                        mid,
                        expected_profile_id=expected_profile_id,
                        require_enabled=True,
                    )
                if ok:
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
