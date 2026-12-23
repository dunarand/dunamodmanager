"""Domain service for detecting, logging, and surfacing upstream mod file activity."""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.events import ActivityFeedUpdated, event_bus
from dunamodmanager.core.game_domain import get_game_domain, is_version_strictly_newer
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.parser import extract_mod_info
from dunamodmanager.core.utils.strings import (
    calculate_name_similarity,
    clean_title_for_grouping,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db.manager import DatabaseManager

logger = logging.getLogger(__name__)

_pending_notifications: ContextVar[dict[tuple[DatabaseManager, str], ActivityService] | None] = (
    ContextVar("activity_notifications", default=None)
)


def _is_reachable(graph: dict[str, set[str]], src: str, dst: str) -> bool:
    """Check if dst is reachable from src in the directed update graph."""
    if not src or not dst or src == dst:
        return False
    visited = set()
    queue = [src]
    while queue:
        curr = queue.pop(0)
        for nxt in graph.get(curr, ()):
            if nxt == dst:
                return True
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _is_main_file_activity(
    act: dict[str, Any],
    installed_records: list[dict[str, Any]] | None = None,
    updates_graph: dict[str, set[str]] | None = None,
) -> bool:
    """Check if an activity represents the main file of a mod."""
    cat = str(act.get("category_name") or "").upper()
    if "OPTIONAL" in cat or "MISCELLANEOUS" in cat:
        return False

    name = str(act.get("file_name") or "")
    clean = clean_title_for_grouping(name)
    fid = str(act.get("file_id") or "")
    raw_fid = fid.removeprefix("archived_").removeprefix("demoted_")

    if installed_records:
        for inst in installed_records:
            if not inst.get("is_main"):
                inst_clean = inst.get("clean_name")
                inst_fid = str(inst.get("file_id") or "")
                if (clean and inst_clean and clean == inst_clean) or (
                    raw_fid and inst_fid and raw_fid == inst_fid
                ):
                    return False
                if (
                    raw_fid
                    and inst_fid
                    and updates_graph
                    and _is_reachable(updates_graph, inst_fid, raw_fid)
                ):
                    return False

        for inst in installed_records:
            if inst.get("is_main"):
                inst_clean = inst.get("clean_name")
                inst_fid = str(inst.get("file_id") or "")
                if (clean and inst_clean and clean == inst_clean) or (
                    raw_fid and inst_fid and raw_fid == inst_fid
                ):
                    return True
                if (
                    raw_fid
                    and inst_fid
                    and updates_graph
                    and _is_reachable(updates_graph, inst_fid, raw_fid)
                ):
                    return True

    if "MAIN" in cat or "BRANCH" in cat:
        return True

    if fid.startswith("archived_") or fid.startswith("demoted_"):
        if installed_records:
            for inst in installed_records:
                if raw_fid == str(inst.get("file_id") or "") or clean == inst.get("clean_name"):
                    return bool(inst.get("is_main"))
        return True

    if installed_records and all(r.get("is_main") for r in installed_records):
        return True

    return False


def _is_same_mod_file(
    left_activity: dict[str, Any],
    right_activity: dict[str, Any],
    updates_graph: dict[str, set[str]] | None = None,
) -> bool:
    """Determine whether two activity cards represent the exact same mod file lineage."""
    if str(left_activity.get("mod_uid")) != str(right_activity.get("mod_uid")):
        return False

    left_file_id = str(left_activity.get("file_id") or "")
    right_file_id = str(right_activity.get("file_id") or "")
    if left_file_id and right_file_id and left_file_id == right_file_id:
        return True

    left_source_file_id = left_file_id.removeprefix("archived_").removeprefix("demoted_")
    right_source_file_id = right_file_id.removeprefix("archived_").removeprefix("demoted_")
    if left_source_file_id and right_source_file_id and left_source_file_id == right_source_file_id:
        return True

    if left_source_file_id and right_source_file_id and updates_graph:
        if _is_reachable(updates_graph, left_source_file_id, right_source_file_id) or _is_reachable(
            updates_graph, right_source_file_id, left_source_file_id
        ):
            return True

    left_file_name = str(left_activity.get("file_name") or "")
    right_file_name = str(right_activity.get("file_name") or "")
    left_title_key = clean_title_for_grouping(left_file_name)
    right_title_key = clean_title_for_grouping(right_file_name)
    if left_title_key and right_title_key and left_title_key == right_title_key:
        return True

    return False


def _shares_file_update_lineage(
    left_activity: dict[str, Any],
    right_activity: dict[str, Any],
    updates_graph: dict[str, set[str]] | None = None,
    installed_records: list[dict[str, Any]] | None = None,
) -> bool:
    """Determine whether two activity cards represent the same mod file / update lineage."""
    if str(left_activity.get("mod_uid")) != str(right_activity.get("mod_uid")):
        return False

    left_file_id = str(left_activity.get("file_id") or "")
    right_file_id = str(right_activity.get("file_id") or "")
    if left_file_id and right_file_id and left_file_id == right_file_id:
        return True

    left_source_file_id = left_file_id.removeprefix("archived_").removeprefix("demoted_")
    right_source_file_id = right_file_id.removeprefix("archived_").removeprefix("demoted_")

    # 1. Direct or transitive reachability in update chain
    if left_source_file_id and right_source_file_id and updates_graph:
        if _is_reachable(updates_graph, left_source_file_id, right_source_file_id) or _is_reachable(
            updates_graph, right_source_file_id, left_source_file_id
        ):
            return True

        if installed_records:
            for installed_record in installed_records:
                installed_file_id = str(installed_record.get("file_id") or "")
                if installed_file_id:
                    left_descends_from_installed = (
                        left_source_file_id == installed_file_id
                        or _is_reachable(updates_graph, installed_file_id, left_source_file_id)
                    )
                    right_descends_from_installed = (
                        right_source_file_id == installed_file_id
                        or _is_reachable(updates_graph, installed_file_id, right_source_file_id)
                    )
                    if left_descends_from_installed and right_descends_from_installed:
                        return True

    left_file_name = str(left_activity.get("file_name") or "")
    right_file_name = str(right_activity.get("file_name") or "")
    left_title_key = clean_title_for_grouping(left_file_name)
    right_title_key = clean_title_for_grouping(right_file_name)

    left_category = str(left_activity.get("category_name") or "").upper()
    right_category = str(right_activity.get("category_name") or "").upper()

    # Never cross-match MOD_DELETED or MOD_DEPRECATED
    if any(c in left_category or c in right_category for c in ("MOD_DELETED", "MOD_DEPRECATED")):
        return False

    # 2. Strict clean title equality (preserves distinct variants like pack numbers)
    if left_title_key and right_title_key and left_title_key == right_title_key:
        return True

    # 3. Main file succession for mods with a single main file
    installed_main_count = sum(1 for r in (installed_records or []) if r.get("is_main"))
    if installed_main_count <= 1:
        if _is_main_file_activity(
            left_activity, installed_records, updates_graph
        ) and _is_main_file_activity(right_activity, installed_records, updates_graph):
            return True

    # 4. Archived/demoted file reference matching
    if (
        left_file_id.startswith("archived_") or left_file_id.startswith("demoted_")
    ) and left_source_file_id:
        if left_source_file_id == right_source_file_id or (
            left_title_key and right_title_key and left_title_key == right_title_key
        ):
            return True

    if (
        right_file_id.startswith("archived_") or right_file_id.startswith("demoted_")
    ) and right_source_file_id:
        if left_source_file_id == right_source_file_id or (
            left_title_key and right_title_key and left_title_key == right_title_key
        ):
            return True

    return False


def _is_newer_activity(
    newer_act: dict[str, Any],
    older_act: dict[str, Any],
    updates_graph: dict[str, set[str]] | None = None,
) -> bool:
    """Check if newer_act is strictly newer than older_act."""
    older_source_file_id = (
        str(older_act.get("file_id") or "").removeprefix("archived_").removeprefix("demoted_")
    )
    newer_source_file_id = (
        str(newer_act.get("file_id") or "").removeprefix("archived_").removeprefix("demoted_")
    )

    if (
        updates_graph
        and older_source_file_id
        and newer_source_file_id
        and _is_reachable(updates_graph, older_source_file_id, newer_source_file_id)
    ):
        return True

    newer_timestamp = int(newer_act.get("uploaded_timestamp") or 0)
    older_timestamp = int(older_act.get("uploaded_timestamp") or 0)

    if newer_timestamp > older_timestamp:
        return True
    if newer_timestamp < older_timestamp and newer_timestamp > 0 and older_timestamp > 0:
        return False

    newer_version = str(newer_act.get("version") or "")
    older_version = str(older_act.get("version") or "")
    if newer_version and older_version:
        if is_version_strictly_newer(newer_version, older_version):
            return True
        if is_version_strictly_newer(older_version, newer_version):
            return False

    older_category = str(older_act.get("category_name") or "").upper()
    newer_category = str(newer_act.get("category_name") or "").upper()
    if older_category in ("FILE_ARCHIVED", "FILE_DEMOTED") and newer_category in (
        "UPDATE",
        "NEW_MAIN_BRANCH",
        "MAIN",
    ):
        return True

    return False


class ActivityService:
    """Evaluates upstream mod file updates, manages the activity feed, and notifies UI."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    @contextmanager
    def batch_notifications(self) -> Iterator[None]:
        """Publish one final unread count per database/game after a metadata batch."""
        if _pending_notifications.get() is not None:
            yield
            return
        pending: dict[tuple[DatabaseManager, str], ActivityService] = {}
        token = _pending_notifications.set(pending)
        try:
            yield
        finally:
            _pending_notifications.reset(token)
            # Persisted activities still need notification if a later fetch fails.
            for (_, domain), service in pending.items():
                service._notify_feed_updated(domain)

    def _notify_feed_updated(self, domain: str) -> None:
        pending = _pending_notifications.get()
        if pending is not None:
            pending[(self.db, domain)] = self
            return
        unread = self.get_unread_count(domain)
        event_bus.publish(ActivityFeedUpdated(game_id=domain, unread_count=unread))

    def evaluate_mod_files_activity(
        self,
        game_domain: str,
        mod_uid: str,
        mod_title: str,
        online_files: list[dict[str, Any]],
        existing_fids: set[str] | None = None,
        local_file_names: set[str] | None = None,
        file_updates: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Identify new upstream files, updates, and archived/demoted status from online files."""
        if existing_fids is not None and not isinstance(existing_fids, set):
            raise TypeError("existing_fids must be a set of file IDs")
        if local_file_names is not None and not isinstance(local_file_names, set):
            raise TypeError("local_file_names must be a set of file names")

        if not online_files:
            return []

        domain = get_game_domain(game_domain)
        identity = self.db.identities.get(mod_uid)
        if identity is None or identity.game_domain != domain:
            raise ValueError("Activity mod does not belong to this game")
        if identity.source == ModSourceType.OFFSITE:
            return []
        # 1. Fetch DB metadata & build local installed records
        (
            resolved_existing_fids,
            known_mf,
            installed_records,
            db_update_rows,
        ) = self._build_installed_records(
            domain,
            game_domain,
            mod_uid,
            online_files,
            existing_fids,
            local_file_names,
        )
        existing_fids = resolved_existing_fids

        installed_fids = {r["file_id"] for r in installed_records if r["file_id"]}
        installed_fnames = {r["file_name"] for r in installed_records} | {
            r["name"] for r in installed_records
        }

        # 2. Build update chains graph
        updates_graph, all_update_chain_fids = self._build_update_chains_graph(
            db_update_rows, file_updates, installed_fids
        )

        # 3. Detect upstream demotions & archivals for installed files
        demoted_inst_records, archived_inst_records = self._identify_demoted_and_archived(
            installed_records, online_files, known_mf, set(updates_graph.keys())
        )

        # 4. Evaluate online files for additions & updates
        new_activities: list[dict[str, Any]] = []
        for f in online_files:
            act = self._classify_online_file(
                f,
                installed_records,
                installed_fnames,
                installed_fids,
                all_update_chain_fids,
                demoted_inst_records,
                archived_inst_records,
                existing_fids,
                domain,
                mod_uid,
                mod_title,
                online_files,
            )
            if act:
                new_activities.append(act)

        # 5. Emit activities for installed files demoted or archived upstream
        new_activities.extend(
            self._generate_status_change_activities(
                demoted_inst_records, archived_inst_records, domain, mod_uid, mod_title
            )
        )

        # 6. Deduplicate intra-batch, auto-discard older active cards in DB, and persist
        return self._deduplicate_and_persist_activities(
            domain, game_domain, mod_uid, new_activities, updates_graph, installed_records
        )

    def _build_installed_records(
        self,
        domain: str,
        game_domain: str,
        mod_uid: str,
        online_files: list[dict[str, Any]],
        existing_fids: set[str] | None,
        local_file_names: set[str] | None,
    ) -> tuple[set[str], dict[str, Any], list[dict[str, Any]], list[Any]]:
        with self.db.get_connection() as conn:
            if existing_fids is None:
                cur = conn.execute(
                    "SELECT file_id FROM mod_files "
                    "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ?",
                    (domain, game_domain, str(mod_uid)),
                )
                existing_fids = {str(r[0]) for r in cur.fetchall()}

            # Known mod files metadata previously stored
            cur = conn.execute(
                "SELECT file_id, name, version, category_id, category_name, uploaded_timestamp "
                "FROM mod_files "
                "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ?",
                (domain, game_domain, str(mod_uid)),
            )
            known_mf = {str(r["file_id"]): dict(r) for r in cur.fetchall()}

            # Fetch local installed files and downloaded archives
            cur = conn.execute(
                "SELECT file_name, status FROM local_files "
                "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ?",
                (domain, game_domain, str(mod_uid)),
            )
            local_rows = cur.fetchall()

            cur = conn.execute(
                "SELECT file_id, file_name, downloaded_timestamp FROM downloaded_archives "
                "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ?",
                (domain, game_domain, str(mod_uid)),
            )
            arc_rows = cur.fetchall()
            arc_by_name = {str(r["file_name"]): r for r in arc_rows if r["file_name"]}

            # Check update chains stored in database
            cur = conn.execute(
                "SELECT old_file_id, new_file_id FROM mod_file_updates "
                "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ?",
                (domain, game_domain, str(mod_uid)),
            )
            db_update_rows = cur.fetchall()

        # Build list of installed files to evaluate against
        installed_fnames_raw = (
            set(local_file_names)
            if local_file_names is not None
            else (
                {str(r["file_name"]) for r in local_rows if r["file_name"]}
                | {str(r["file_name"]) for r in arc_rows if r["file_name"]}
            )
        )
        installed_records: list[dict[str, Any]] = []
        for fn in installed_fnames_raw:
            arc = arc_by_name.get(fn)
            fid = str(arc["file_id"]) if arc and arc["file_id"] else ""
            if fid and fid in known_mf:
                km = known_mf[fid]
                m_name = str(km["name"] or fn)
                c_id = int(km["category_id"] or 1)
                c_name = str(km["category_name"] or "MAIN").upper()
                installed_records.append(
                    {
                        "file_id": fid,
                        "file_name": fn,
                        "name": m_name,
                        "clean_name": clean_title_for_grouping(m_name),
                        "version": str(km["version"] or ""),
                        "category_id": c_id,
                        "category_name": c_name,
                        "uploaded_timestamp": int(km["uploaded_timestamp"] or 0),
                        "is_main": c_id == 1 or "MAIN" in c_name,
                    }
                )
            else:
                installed_records.append(
                    self._match_unindexed_installed_file(fn, fid, known_mf, online_files)
                )

        # Ensure at least one installed record is designated as main if none are explicitly main
        if installed_records and not any(r.get("is_main") for r in installed_records):
            for r in installed_records:
                if r.get("category_id") not in (3, 5) and not any(
                    opt in str(r.get("category_name", "")).upper()
                    for opt in ("OPTIONAL", "MISCELLANEOUS")
                ):
                    r["is_main"] = True

        return existing_fids, known_mf, installed_records, db_update_rows

    def _match_unindexed_installed_file(
        self,
        fn: str,
        fid: str,
        known_mf: dict[str, Any],
        online_files: list[dict[str, Any]],
    ) -> dict[str, Any]:
        info = extract_mod_info(fn)
        m_name = info.get("name") or fn if info else fn
        clean_cand = clean_title_for_grouping(m_name)
        info_ver = str(info.get("raw_version") or "").strip() if info else ""
        info_ts = int(info.get("timestamp") or 0) if info else 0

        best_candidate = None
        best_score = -1000
        seen_cands: set[str] = set()

        for mf in list(known_mf.values()) + online_files:
            c_fid = str(mf.get("file_id") or "")
            if c_fid and c_fid in seen_cands:
                continue
            if c_fid:
                seen_cands.add(c_fid)

            if fid and c_fid and str(c_fid) == str(fid):
                best_candidate = mf
                best_score = 1000
                break

            if fid:
                continue

            cand_name = str(mf.get("name") or "")
            cand_clean = clean_title_for_grouping(cand_name)
            cand_ver = str(mf.get("version") or "").strip()
            cand_cat_id = int(mf.get("category_id") or 1)
            cand_cat_name = str(mf.get("category_name") or "MAIN").upper()
            cand_ts = int(mf.get("uploaded_timestamp") or 0)

            # Basic name affinity
            score = 0
            if cand_clean and clean_cand and cand_clean == clean_cand:
                score += 100
            elif (
                len(cand_clean) >= 4
                and len(clean_cand) >= 4
                and (cand_clean in clean_cand or clean_cand in cand_clean)
            ):
                score += 50
            elif calculate_name_similarity(m_name, cand_name) >= 0.6:
                score += 40
            else:
                continue

            # Version matching (strong affinity signal)
            if info_ver and cand_ver:
                if info_ver == cand_ver:
                    score += 250
                elif is_version_strictly_newer(info_ver, cand_ver) or is_version_strictly_newer(
                    cand_ver, info_ver
                ):
                    score -= 50
                elif info_ver in cand_ver or cand_ver in info_ver:
                    score += 80

            # Category preference: penalize archived/old_version unless version matched
            if cand_cat_id == 7 or "ARCHIVED" in cand_cat_name:
                score -= 200
            elif cand_cat_id in (4, 6) or any(
                c in cand_cat_name for c in ("OLD_VERSION", "DELETED")
            ):
                score -= 100
            elif cand_cat_id == 1 or "MAIN" in cand_cat_name:
                score += 50
            elif cand_cat_id == 2 or "UPDATE" in cand_cat_name:
                score += 30

            # Timestamp proximity
            if info_ts > 0 and cand_ts > 0:
                diff = abs(info_ts - cand_ts)
                if diff < 86400 * 7:
                    score += 40
                elif diff < 86400 * 30:
                    score += 20

            if score > best_score:
                best_score = score
                best_candidate = mf

        matched_online = best_candidate if best_score > 0 else None
        if matched_online:
            c_id = int(matched_online.get("category_id") or 1)
            c_name = str(matched_online.get("category_name") or "MAIN").upper()
            online_name = str(matched_online.get("name") or m_name)
            return {
                "file_id": str(matched_online.get("file_id") or fid),
                "file_name": fn,
                "name": online_name,
                "clean_name": clean_title_for_grouping(online_name) or clean_cand,
                "version": str(
                    matched_online.get("version") or (info.get("raw_version") if info else "") or ""
                ),
                "category_id": c_id,
                "category_name": c_name,
                "uploaded_timestamp": int(
                    matched_online.get("uploaded_timestamp")
                    or (info.get("timestamp") if info else 0)
                    or 0
                ),
                "is_main": c_id == 1 or "MAIN" in c_name,
            }

        return {
            "file_id": fid,
            "file_name": fn,
            "name": m_name,
            "clean_name": clean_cand,
            "version": str(info.get("raw_version") or "") if info else "",
            "category_id": 1,
            "category_name": "MAIN",
            "uploaded_timestamp": int(info.get("timestamp") or 0) if info else 0,
            "is_main": True,
        }

    def _build_update_chains_graph(
        self,
        db_update_rows: list[Any],
        file_updates: list[dict[str, Any]] | None,
        installed_fids: set[str],
    ) -> tuple[dict[str, set[str]], set[str]]:
        updates_graph: dict[str, set[str]] = defaultdict(set)
        for r in db_update_rows:
            old_fid = str(r["old_file_id"])
            new_fid = str(r["new_file_id"])
            if old_fid and new_fid and old_fid != new_fid:
                updates_graph[old_fid].add(new_fid)

        if file_updates:
            for u in file_updates:
                old_fid = str(u.get("old_file_id") or "")
                new_fid = str(u.get("new_file_id") or "")
                if old_fid and new_fid and old_fid != new_fid:
                    updates_graph[old_fid].add(new_fid)

        # Transitive reachable update IDs for all installed files
        all_update_chain_fids: set[str] = set()
        for start_fid in installed_fids:
            visited = set()
            queue = [start_fid]
            while queue:
                curr = queue.pop(0)
                for nxt in updates_graph.get(curr, ()):
                    if nxt not in visited:
                        visited.add(nxt)
                        all_update_chain_fids.add(nxt)
                        queue.append(nxt)

        return updates_graph, all_update_chain_fids

    def _has_active_successor(
        self,
        inst: dict[str, Any],
        online_fid: str,
        online_files: list[dict[str, Any]],
        installed_records: list[dict[str, Any]],
    ) -> bool:
        inst_clean = inst["clean_name"]
        inst_ver = inst["version"]
        inst_ts = inst["uploaded_timestamp"]
        inst_is_main = inst.get("is_main", False)
        num_mains = sum(1 for r in installed_records if r.get("is_main"))

        for cand in online_files:
            cand_cat_id = int(cand.get("category_id") or 1)
            cand_cat_name = str(cand.get("category_name") or "MAIN").upper()
            if cand_cat_id in (4, 6, 7) or any(
                c in cand_cat_name for c in ("ARCHIVED", "OLD_VERSION", "DELETED")
            ):
                continue

            cand_fid = str(cand.get("file_id") or "")
            if cand_fid == online_fid:
                continue

            cand_name = str(cand.get("name") or "")
            cand_clean = clean_title_for_grouping(cand_name)
            cand_ver = str(cand.get("version") or "")
            cand_ts = int(cand.get("uploaded_timestamp") or 0)
            cand_is_main = cand_cat_id == 1 or "MAIN" in cand_cat_name

            # Clean title match with newer version or timestamp
            if cand_clean and inst_clean and cand_clean == inst_clean:
                if (
                    is_version_strictly_newer(cand_ver, inst_ver)
                    or cand_ts >= inst_ts
                    or cand_fid != online_fid
                ):
                    return True

            # Main replacement when mod has a single main file
            if inst_is_main and cand_is_main and num_mains <= 1:
                if (
                    cand_ts >= inst_ts
                    or is_version_strictly_newer(cand_ver, inst_ver)
                    or cand_fid != online_fid
                ):
                    return True

            # Name similarity >= 0.6
            if calculate_name_similarity(inst["name"], cand_name) >= 0.6:
                if is_version_strictly_newer(cand_ver, inst_ver) or cand_ts >= inst_ts:
                    return True

        return False

    def _identify_demoted_and_archived(
        self,
        installed_records: list[dict[str, Any]],
        online_files: list[dict[str, Any]],
        known_mf: dict[str, Any],
        has_update_chain: set[str],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        demoted_inst_records: list[dict[str, Any]] = []
        archived_inst_records: list[dict[str, Any]] = []

        for inst in installed_records:
            inst_fid = inst["file_id"]
            inst_fname = inst["name"]
            matching_online = None
            if inst_fid:
                matching_online = next(
                    (f for f in online_files if str(f.get("file_id")) == inst_fid),
                    None,
                )
            if not matching_online:
                matching_online = next(
                    (f for f in online_files if f.get("name") == inst_fname),
                    None,
                )

            if matching_online:
                m_cat_id = int(matching_online.get("category_id") or 0)
                m_cat_name = str(matching_online.get("category_name") or "").upper()
                online_fid = str(matching_online.get("file_id") or inst_fid)

                if online_fid not in has_update_chain:
                    if m_cat_id == 7 or "ARCHIVED" in m_cat_name:
                        if not self._has_active_successor(
                            inst, online_fid, online_files, installed_records
                        ):
                            archived_inst_records.append(
                                {"inst": inst, "online": matching_online, "fid": online_fid}
                            )
                    else:
                        was_main = inst.get("is_main", False)
                        km = known_mf.get(inst_fid) if inst_fid else None
                        if km:
                            km_cat_id = int(km.get("category_id") or 0)
                            km_cat_name = str(km.get("category_name") or "").upper()
                            if km_cat_id == 1 or "MAIN" in km_cat_name:
                                was_main = True

                        if m_cat_id in (3, 5) or any(
                            c in m_cat_name for c in ("OPTIONAL", "MISCELLANEOUS")
                        ):
                            if was_main or (
                                m_cat_id == 5
                                and len(installed_records) == 1
                                and any(int(f.get("category_id") or 0) == 1 for f in online_files)
                            ):
                                demoted_inst_records.append(
                                    {"inst": inst, "online": matching_online, "fid": online_fid}
                                )

        return demoted_inst_records, archived_inst_records

    def _classify_online_file(
        self,
        f: dict[str, Any],
        installed_records: list[dict[str, Any]],
        installed_fnames: set[str],
        installed_fids: set[str],
        all_update_chain_fids: set[str],
        demoted_inst_records: list[dict[str, Any]],
        archived_inst_records: list[dict[str, Any]],
        existing_fids: set[str],
        domain: str,
        mod_uid: str,
        mod_title: str,
        online_files: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        fid_str = str(f.get("file_id", ""))
        fname = str(f.get("name", ""))
        raw_cat_name = str(f.get("category_name") or "").upper()
        raw_cat_id = f.get("category_id")
        if raw_cat_id is None:
            cat_map = {
                "MAIN": 1,
                "UPDATE": 2,
                "OPTIONAL": 3,
                "OLD_VERSION": 4,
                "MISCELLANEOUS": 5,
                "DELETED": 6,
                "ARCHIVED": 7,
            }
            raw_cat_id = cat_map.get(raw_cat_name, 1)
        else:
            raw_cat_id = int(raw_cat_id)

        clean_f = clean_title_for_grouping(fname)
        f_ver = str(f.get("version", ""))
        f_ts = int(f.get("uploaded_timestamp") or 0)

        # Never report upstream archived, old_version, or deleted files as new file additions
        if raw_cat_id in (4, 6, 7) or any(
            c in raw_cat_name for c in ("ARCHIVED", "OLD_VERSION", "DELETED")
        ):
            return None

        is_cand_optional = (
            raw_cat_id in (3, 5) or "OPTIONAL" in raw_cat_name or "MISCELLANEOUS" in raw_cat_name
        )
        is_cand_main = not is_cand_optional and (raw_cat_id == 1 or "MAIN" in raw_cat_name)
        is_cand_update = raw_cat_id == 2 or "UPDATE" in raw_cat_name

        # Delta condition: newly discovered file ID and not installed locally
        is_already_installed_fname = fname in installed_fnames and not (
            fid_str in all_update_chain_fids
            or is_cand_update
            or demoted_inst_records
            or archived_inst_records
            or any(
                is_version_strictly_newer(f_ver, inst["version"])
                or (f_ts > inst["uploaded_timestamp"] and inst["file_id"] != fid_str)
                for inst in installed_records
                if inst["name"] == fname or inst["clean_name"] == clean_f
            )
        )
        if not (
            fid_str
            and fid_str not in existing_fids
            and not is_already_installed_fname
            and fid_str not in installed_fids
        ):
            return None

        size_bytes = 0
        if f.get("size_in_bytes"):
            size_bytes = int(f["size_in_bytes"])
        elif f.get("size_kb"):
            size_bytes = int(f["size_kb"]) * 1024

        # Determine if this file is an update to an existing installed file
        is_update = False
        is_new_main_branch = False

        # 1. Direct or chained update link
        if fid_str in all_update_chain_fids:
            is_update = True
        # 2. Category explicitly tagged as UPDATE
        elif is_cand_update:
            is_update = True
        elif installed_records:
            if is_cand_main and demoted_inst_records:
                # User has installed files demoted upstream, and a new main file appeared
                is_new_main_branch = True
            else:
                has_exact_installed_match = False
                for inst in installed_records:
                    inst_clean = inst["clean_name"]
                    inst_ver = inst["version"]
                    inst_ts = inst["uploaded_timestamp"]
                    inst_is_main = inst["is_main"]

                    exact_match = bool(inst_clean and clean_f and inst_clean == clean_f)
                    if exact_match:
                        if is_cand_optional:
                            if not inst_is_main:
                                if is_version_strictly_newer(f_ver, inst_ver) or (
                                    f_ts >= inst_ts
                                    and (not inst_ver or not f_ver or f_ver == inst_ver)
                                ):
                                    is_update = True
                                    has_exact_installed_match = True
                                    break
                        elif is_cand_main or not is_cand_optional:
                            if (
                                is_version_strictly_newer(f_ver, inst_ver)
                                or f_ts >= inst_ts
                                or inst["file_id"] != fid_str
                            ):
                                is_update = True
                                has_exact_installed_match = True
                                break

                if not has_exact_installed_match:
                    if is_cand_main and (
                        archived_inst_records
                        or (
                            len([r for r in installed_records if r.get("is_main")]) == 1
                            and not any(
                                clean_title_for_grouping(f.get("name"))
                                == clean_title_for_grouping(r.get("name"))
                                for r in online_files
                                if str(r.get("file_id")) != fid_str
                                and int(r.get("category_id") or 1) == 1
                            )
                        )
                    ):
                        # User has installed files archived or single main file replaced
                        is_new_main_branch = True
                    else:
                        for inst in installed_records:
                            inst_clean = inst["clean_name"]
                            inst_ver = inst["version"]
                            inst_ts = inst["uploaded_timestamp"]
                            inst_is_main = inst["is_main"]

                            exact_match = bool(inst_clean and clean_f and inst_clean == clean_f)
                            has_affinity = exact_match
                            if not has_affinity and len(inst_clean) >= 4 and len(clean_f) >= 4:
                                if inst_clean in clean_f or clean_f in inst_clean:
                                    has_affinity = True
                                elif calculate_name_similarity(inst["name"], fname) >= 0.6:
                                    has_affinity = True

                            # An optional file cannot replace a main file, and can only
                            # update an installed optional file if exact clean name matches.
                            if is_cand_optional:
                                if not inst_is_main and exact_match:
                                    if is_version_strictly_newer(f_ver, inst_ver) or (
                                        f_ts > inst_ts
                                        and (not inst_ver or not f_ver or f_ver == inst_ver)
                                    ):
                                        is_update = True
                                        break
                                continue

                            # For main candidates:
                            if has_affinity:
                                if exact_match:
                                    if is_version_strictly_newer(f_ver, inst_ver):
                                        is_update = True
                                        break
                                    elif f_ts > inst_ts and (
                                        not inst_ver or not f_ver or f_ver == inst_ver
                                    ):
                                        is_update = True
                                        break
                                else:
                                    # Name has variant difference (e.g. "CET version")
                                    # Flag as new main branch instead of silent update
                                    is_new_main_branch = True
                                    break

                            # Main file replacement when exact match or single main
                            if inst_is_main and is_cand_main:
                                num_main = sum(1 for r in installed_records if r["is_main"])
                                if num_main == 1 and exact_match:
                                    if is_version_strictly_newer(f_ver, inst_ver) or f_ts > inst_ts:
                                        is_update = True
                                        break

                        # Fallback for mods with a single installed file and exact match
                        if not is_update and not is_new_main_branch and len(installed_records) == 1:
                            single_inst = installed_records[0]
                            if not is_cand_optional and (is_cand_main or is_cand_update):
                                single_clean = single_inst["clean_name"]
                                if single_clean and clean_f and single_clean == clean_f:
                                    if (
                                        is_version_strictly_newer(f_ver, single_inst["version"])
                                        or f_ts > single_inst["uploaded_timestamp"]
                                    ):
                                        is_update = True
                                elif is_cand_main:
                                    is_new_main_branch = True

        if is_update:
            act_category = "UPDATE"
            act_cat_id = 2
        elif is_new_main_branch:
            act_category = "NEW_MAIN_BRANCH"
            act_cat_id = 10
        else:
            act_category = f.get("category_name") or ("MAIN" if is_cand_main else "OPTIONAL")
            act_cat_id = raw_cat_id

        return {
            "file_id": fid_str,
            "mod_uid": str(mod_uid),
            "game_id": domain,
            "mod_title": mod_title or f"Mod {mod_uid}",
            "file_name": fname,
            "version": f_ver,
            "category_name": act_category,
            "category_id": act_cat_id,
            "file_size": size_bytes,
            "description": str(f.get("description") or ""),
            "uploaded_timestamp": f_ts,
        }

    def _generate_status_change_activities(
        self,
        demoted_inst_records: list[dict[str, Any]],
        archived_inst_records: list[dict[str, Any]],
        domain: str,
        mod_uid: str,
        mod_title: str,
    ) -> list[dict[str, Any]]:
        status_activities: list[dict[str, Any]] = []

        for arch in archived_inst_records:
            inst = arch["inst"]
            online = arch["online"]
            online_fid = arch["fid"]
            status_activities.append(
                {
                    "file_id": f"archived_{online_fid or inst['file_name']}",
                    "mod_uid": str(mod_uid),
                    "game_id": domain,
                    "mod_title": mod_title or f"Mod {mod_uid}",
                    "file_name": online.get("name") or inst["name"],
                    "version": str(online.get("version") or inst["version"]),
                    "category_name": "FILE_ARCHIVED",
                    "category_id": 8,
                    "file_size": 0,
                    "description": (
                        "This installed file has been archived upstream by the "
                        "author without a direct update chain."
                    ),
                    "uploaded_timestamp": int(online.get("uploaded_timestamp") or time.time()),
                }
            )

        for dem in demoted_inst_records:
            inst = dem["inst"]
            online = dem["online"]
            online_fid = dem["fid"]
            m_cat_id = int(online.get("category_id") or 0)
            raw_cat_str = str(online.get("category_name") or "")
            if m_cat_id == 5 or "MISCELLANEOUS" in raw_cat_str.upper():
                dest_cat = "Miscellaneous"
            elif m_cat_id == 3 or "OPTIONAL" in raw_cat_str.upper():
                dest_cat = "Optional"
            else:
                dest_cat = raw_cat_str.title() or "Miscellaneous"
            status_activities.append(
                {
                    "file_id": f"demoted_{online_fid or inst['file_name']}",
                    "mod_uid": str(mod_uid),
                    "game_id": domain,
                    "mod_title": mod_title or f"Mod {mod_uid}",
                    "file_name": online.get("name") or inst["name"],
                    "version": str(online.get("version") or inst["version"]),
                    "category_name": "FILE_DEMOTED",
                    "category_id": 9,
                    "file_size": 0,
                    "description": (
                        f"This installed file was moved to {dest_cat} upstream "
                        "without a direct update chain."
                    ),
                    "uploaded_timestamp": int(online.get("uploaded_timestamp") or time.time()),
                }
            )

        return status_activities

    def _deduplicate_and_persist_activities(
        self,
        domain: str,
        game_domain: str,
        mod_uid: str,
        new_activities: list[dict[str, Any]],
        updates_graph: dict[str, set[str]],
        installed_records: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        # 1. Deduplicate intra-batch: keep only the newest card per unique mod file
        if len(new_activities) > 1:
            deduped_new: list[dict[str, Any]] = []
            for act in sorted(
                new_activities,
                key=lambda a: int(a.get("uploaded_timestamp") or 0),
                reverse=True,
            ):
                if not any(
                    _is_same_mod_file(existing_act, act, updates_graph)
                    for existing_act in deduped_new
                ):
                    deduped_new.append(act)
            new_activities = deduped_new

        # 2. Atomically supersede older active cards and persist replacements in one transaction
        inserted = 0
        to_discard_activity_uids: set[str] = set()
        with self.db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "SELECT activity_uid, file_id, mod_uid, game_id, mod_title, file_name, "
                "version, category_name, category_id, file_size, "
                "description, uploaded_timestamp, created_at, is_dismissed "
                "FROM mod_activity_feed "
                "WHERE (game_id = ? OR game_id = ?) AND mod_uid = ? AND is_dismissed = 0",
                (domain, game_domain, str(mod_uid)),
            )
            existing_active_rows = [dict(r) for r in cur.fetchall()]

            for new_act in new_activities:
                new_fid = str(new_act.get("file_id") or "")
                for old_act in existing_active_rows:
                    old_fid = str(old_act.get("file_id") or "")
                    if old_fid == new_fid:
                        continue
                    # If exact same mod file: incoming always supersedes previous active card
                    if _is_same_mod_file(old_act, new_act, updates_graph):
                        to_discard_activity_uids.add(str(old_act["activity_uid"]))
                    elif _shares_file_update_lineage(
                        old_act, new_act, updates_graph, installed_records
                    ):
                        if _is_newer_activity(new_act, old_act, updates_graph):
                            to_discard_activity_uids.add(str(old_act["activity_uid"]))

            if to_discard_activity_uids:
                self.db.delete_activities(to_discard_activity_uids)
                logger.debug(
                    "Auto-discarded and dropped %d older activity card(s) for mod %s: %s",
                    len(to_discard_activity_uids),
                    mod_uid,
                    to_discard_activity_uids,
                )

            if new_activities:
                inserted = self.db.record_activities(new_activities)
                if inserted > 0 or to_discard_activity_uids:
                    logger.debug("Recorded %d upstream activities for mod %s", inserted, mod_uid)

        if inserted > 0 or to_discard_activity_uids:
            self._notify_feed_updated(domain)

        return new_activities

    def record_mod_unavailable(
        self,
        game_domain: str,
        mod_uid: str,
        mod_title: str,
        status_code: int | str = "not_found",
        reason: str | None = None,
    ) -> bool:
        """Record an alert that a tracked mod is deleted or unavailable upstream."""
        domain = get_game_domain(game_domain)
        identity = self.db.identities.get(mod_uid)
        if identity is None or identity.game_domain != domain:
            raise ValueError("Activity mod does not belong to this game")
        if identity.source == ModSourceType.OFFSITE:
            return False
        raw_status = reason if (status_code == "not_found" and reason) else status_code
        status_str = str(raw_status).strip()
        if status_str.isdigit():
            file_name = f"Mod unavailable (HTTP {status_str})"
            detail = reason or f"HTTP {status_str}"
        else:
            clean_status = status_str.replace("_", " ").capitalize()
            file_name = f"Mod unavailable ({clean_status})"
            detail = reason or clean_status

        source_label = {
            ModSourceType.GITHUB: "GitHub",
            ModSourceType.THUNDERSTORE: "Thunderstore",
            ModSourceType.NEXUS: "Nexus Mods",
        }[identity.source]
        activity = {
            "file_id": f"deleted_{domain}_{mod_uid}",
            "mod_uid": str(mod_uid),
            "game_id": domain,
            "mod_title": mod_title or f"Mod {mod_uid}",
            "file_name": file_name,
            "version": "",
            "category_name": "MOD_DELETED",
            "category_id": 0,
            "file_size": 0,
            "description": f"This mod is no longer available on {source_label} ({detail}).",
            "uploaded_timestamp": int(time.time()),
        }
        inserted = self.db.record_activities([activity])
        if inserted > 0:
            self._notify_feed_updated(domain)
            return True
        return False

    def record_mod_deprecated(
        self,
        game_domain: str,
        mod_uid: str,
        mod_title: str,
        version: str = "",
        reason: str | None = None,
    ) -> bool:
        """Record an alert that a tracked mod has been marked as deprecated upstream."""
        domain = get_game_domain(game_domain)
        identity = self.db.identities.get(mod_uid)
        if identity is None or identity.game_domain != domain:
            raise ValueError("Activity mod does not belong to this game")
        if identity.source == ModSourceType.OFFSITE:
            return False
        source_label = {
            ModSourceType.GITHUB: "GitHub",
            ModSourceType.THUNDERSTORE: "Thunderstore",
            ModSourceType.NEXUS: "Nexus Mods",
        }[identity.source]

        desc = reason or (
            f"This mod has been marked as deprecated on {source_label} and may no longer "
            "work or receive updates."
        )
        activity = {
            "file_id": f"deprecated_{domain}_{mod_uid}",
            "mod_uid": str(mod_uid),
            "game_id": domain,
            "mod_title": mod_title or f"Mod {mod_uid}",
            "file_name": "Mod deprecated upstream",
            "version": str(version or ""),
            "category_name": "MOD_DEPRECATED",
            "category_id": 11,
            "file_size": 0,
            "description": desc,
            "uploaded_timestamp": int(time.time()),
        }
        inserted = self.db.record_activities([activity])
        if inserted > 0:
            self._notify_feed_updated(domain)
            return True
        return False

    def get_feed(self, game_id: str, limit: int | None = None) -> list[dict[str, Any]]:
        """Return active, un-dismissed activities for the game."""
        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_activity:
            return dev_harness.get_fake_activity_feed(game_id, limit)
        domain = get_game_domain(game_id)
        rows = self.db.get_activity_feed(domain, limit)
        if rows:
            with self.db.get_connection() as conn:
                identities = {
                    row["mod_uid"]: dict(row)
                    for row in conn.execute(
                        "SELECT mod_uid, source, provider_mod_id FROM mod_identities "
                        "WHERE game_domain = ?",
                        (domain,),
                    )
                }
            for row in rows:
                identity = identities.get(row["mod_uid"])
                if identity is None:
                    raise ValueError("Activity references an unbound library mod")
                row.update(identity)
        return rows

    def get_unread_count(self, game_id: str) -> int:
        """Return count of unread/active activities for the game."""
        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_activity:
            return len(dev_harness.get_fake_activity_feed(game_id))
        return self.db.get_activity_unread_count(game_id)

    def get_known_activity_keys(self, game_id: str) -> set[tuple[str, str]]:
        """Return UUID/file identity pairs currently in this game's history."""
        return self.db.get_known_activity_keys(get_game_domain(game_id))

    def dismiss_activity(self, game_id: str, activity_uid: str) -> bool:
        """Dismiss an activity item and notify observers."""
        domain = get_game_domain(game_id)
        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_activity:
            dev_harness.dismiss_fake_activity(activity_uid)
            unread = self.get_unread_count(domain)
            event_bus.publish(
                ActivityFeedUpdated(
                    game_id=domain, unread_count=unread, dismissed_activity_uid=activity_uid
                )
            )
            return True

        with self.db.get_connection() as conn:
            activity = conn.execute(
                "SELECT 1 FROM mod_activity_feed WHERE activity_uid = ? AND game_id = ?",
                (activity_uid, domain),
            ).fetchone()
        if activity is None:
            return False
        result = self.db.dismiss_activity(activity_uid)
        if result:
            unread = self.get_unread_count(domain)
            event_bus.publish(
                ActivityFeedUpdated(
                    game_id=domain, unread_count=unread, dismissed_activity_uid=activity_uid
                )
            )
        return result

    def dismiss_all(self, game_id: str) -> int:
        """Dismiss all active activities for the game and notify observers."""
        domain = get_game_domain(game_id)
        from dunamodmanager.core.dev import dev_harness

        if dev_harness.fake_activity:
            count = dev_harness.dismiss_all_fake_activities(domain)
            event_bus.publish(ActivityFeedUpdated(game_id=domain, unread_count=0))
            return count

        count = self.db.dismiss_all_activities(domain)
        if count > 0:
            event_bus.publish(ActivityFeedUpdated(game_id=domain, unread_count=0))
        return count
