"""Local mod scanning and status resolution service."""

import logging
import shutil
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import MOD_PACKAGE_EXTENSIONS
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.enums import (
    ModSourceType,
    ModStatus,
    format_aggregate_mod_status,
)
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.tool import Tool, ToolDeploymentStrategy
from dunamodmanager.core.parser import (
    extract_mod_info,
    get_game_domain,
    is_unavailable_mod_description,
    is_version_strictly_newer,
)
from dunamodmanager.core.plugins import plugin_registry
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.core.staging import (
    StagingIndex,
    build_staging_index,
    disable_mod,
    extract_mod_uid_from_staging_dir_name,
    get_mod_staging_dir,
    get_staged_file_name,
)
from dunamodmanager.core.utils.strings import (
    calculate_name_similarity,
    canonicalize_mod_title,
    clean_title_for_grouping,
    parse_thunderstore_package_url,
)

logger = logging.getLogger(__name__)


@dataclass
class _ScanContext:
    game_domain: str
    download_dir: Path
    cached_metadata: dict[str, dict[str, Any]]
    mod_files_by_id: dict[str, list[dict[str, Any]]]
    local_status_map: dict[str, str]
    archive_file_id_map: dict[str, str]
    archive_mod_uid_map: dict[str, str]
    cat_map: dict[int, str]
    updates_adj: dict[tuple[str, str], list[dict[str, Any]]]
    user_options: dict[str, Any]
    ignored_updates_map: Any
    all_tags_map: dict[str, list[dict[str, Any]]]
    target_ids: set[str] | None
    staging_index: StagingIndex | None = None
    registered_tools_map: dict[str, list[Tool]] = field(default_factory=dict)


class LocalModScanner:
    """Scans the local download directory, matches with the database, and resolves mod status."""

    def __init__(
        self,
        db: DatabaseManager,
        manager: Any = None,
        extract_mod_info_fn: Any = None,
    ) -> None:
        self.db = db
        self.manager = manager
        self.extract_mod_info_fn = extract_mod_info_fn

    def _resolve_extract_mod_info(self) -> Any:
        if self.extract_mod_info_fn:
            return self.extract_mod_info_fn
        if self.manager and hasattr(self.manager, "extract_mod_info"):
            return self.manager.extract_mod_info
        return extract_mod_info

    def _calculate_name_similarity(self, name1: str, name2: str) -> float:
        return calculate_name_similarity(name1, name2)

    def _clean_title_for_grouping(self, text: str) -> str:
        return clean_title_for_grouping(text)

    def _get_latest_chain_file_id(
        self, updates_adj: dict[tuple[str, str], list[dict[str, Any]]], start_fid: str, mod_uid: str
    ) -> str:
        curr = start_fid
        visited = {curr}
        while (mod_uid, curr) in updates_adj:
            cands = [c for c in updates_adj[(mod_uid, curr)] if c["new_id"] not in visited]
            if not cands:
                break
            cands.sort(key=lambda x: x["timestamp"], reverse=True)
            curr = cands[0]["new_id"]
            visited.add(curr)
        return curr

    def _load_scan_context(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
    ) -> _ScanContext | None:
        game_domain = get_game_domain(game_name)
        cfg = getattr(self.manager, "config", None) or config
        download_dir = cfg.get_game_download_dir(game_domain)

        if not download_dir.exists():
            return None

        resolved_target_ids: set[str] | None = None
        if target_ids is None and mod_uids is not None:
            resolved_target_ids = set(mod_uids)
        elif target_ids is not None:
            resolved_target_ids = set(target_ids) if not isinstance(target_ids, set) else target_ids

        with self.db.get_connection() as conn:
            if resolved_target_ids is not None:
                placeholders = ",".join("?" for _ in resolved_target_ids)
                cur = conn.execute(
                    f"SELECT * FROM mod_metadata WHERE game_id = ? AND mod_uid IN ({placeholders})",
                    (game_domain, *resolved_target_ids),
                )
                cached_metadata = {str(r["mod_uid"]): dict(r) for r in cur.fetchall()}

                cur = conn.execute(
                    f"SELECT * FROM mod_files WHERE game_id = ? AND mod_uid IN ({placeholders})",
                    (game_domain, *resolved_target_ids),
                )
                mod_files_by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for r in cur.fetchall():
                    mod_files_by_id[str(r["mod_uid"])].append(dict(r))

                cur = conn.execute(
                    "SELECT file_name, status, mod_uid FROM local_files "
                    f"WHERE game_id = ? AND mod_uid IN ({placeholders})",
                    (game_domain, *resolved_target_ids),
                )
                local_files_rows = cur.fetchall()
                local_status_map = {r["file_name"]: r["status"] for r in local_files_rows}

                cur = conn.execute(
                    "SELECT file_name, file_id, mod_uid FROM downloaded_archives "
                    f"WHERE game_id = ? AND mod_uid IN ({placeholders}) "
                    "AND COALESCE(status, 'Completed') = 'Completed'",
                    (game_domain, *resolved_target_ids),
                )
                archive_rows = cur.fetchall()
                archive_file_id_map = {r["file_name"]: str(r["file_id"]) for r in archive_rows}
                archive_mod_uid_map = {
                    r["file_name"]: str(r["mod_uid"]) for r in archive_rows if r["mod_uid"]
                }
                for r in local_files_rows:
                    if r["file_name"] not in archive_mod_uid_map and r["mod_uid"]:
                        archive_mod_uid_map[r["file_name"]] = str(r["mod_uid"])
            else:
                cur = conn.execute(
                    "SELECT * FROM mod_metadata WHERE game_id = ?",
                    (game_domain,),
                )
                cached_metadata = {str(r["mod_uid"]): dict(r) for r in cur.fetchall()}

                cur = conn.execute(
                    "SELECT * FROM mod_files WHERE game_id = ?",
                    (game_domain,),
                )
                mod_files_by_id = defaultdict(list)
                for r in cur.fetchall():
                    mod_files_by_id[str(r["mod_uid"])].append(dict(r))

                cur = conn.execute(
                    "SELECT file_name, status, mod_uid FROM local_files WHERE game_id = ?",
                    (game_domain,),
                )
                local_files_rows = cur.fetchall()
                local_status_map = {r["file_name"]: r["status"] for r in local_files_rows}

                cur = conn.execute(
                    "SELECT file_name, file_id, mod_uid FROM downloaded_archives WHERE game_id = ? "
                    "AND COALESCE(status, 'Completed') = 'Completed'",
                    (game_domain,),
                )
                archive_rows = cur.fetchall()
                archive_file_id_map = {r["file_name"]: str(r["file_id"]) for r in archive_rows}
                archive_mod_uid_map = {
                    r["file_name"]: str(r["mod_uid"]) for r in archive_rows if r["mod_uid"]
                }
                for r in local_files_rows:
                    if r["file_name"] not in archive_mod_uid_map and r["mod_uid"]:
                        archive_mod_uid_map[r["file_name"]] = str(r["mod_uid"])
            cur = conn.execute(
                "SELECT category_id, name FROM game_categories WHERE game_id = ?",
                (game_domain,),
            )
            cat_map = {r["category_id"]: r["name"] for r in cur.fetchall()}

            cur = conn.execute(
                "SELECT mod_uid, old_file_id, new_file_id, uploaded_timestamp "
                "FROM mod_file_updates WHERE game_id = ?",
                (game_domain,),
            )
            updates_adj: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in cur.fetchall():
                updates_adj[(str(r["mod_uid"]), str(r["old_file_id"]))].append(
                    {"new_id": str(r["new_file_id"]), "timestamp": r["uploaded_timestamp"] or 0}
                )

        user_options = self.db.get_mod_user_options(game_domain)
        ignored_updates_map = self.db.updates.get_all_ignored_updates(game_domain)
        all_tags_map = self.db.tags.get_all_mod_tags_for_game(game_domain, include_internal=True)
        staging_index = build_staging_index(game_name, mod_uids=resolved_target_ids)
        try:
            tools_list = self.db.tools.list_tools(game_domain)
            registered_tools_map: dict[str, list[Tool]] = defaultdict(list)
            for tool in tools_list:
                if tool.mod_uid:
                    registered_tools_map[tool.mod_uid].append(tool)
        except Exception as e:
            logger.debug("Failed querying registered tools for scan context: %s", e)
            registered_tools_map = {}

        return _ScanContext(
            game_domain=game_domain,
            download_dir=download_dir,
            cached_metadata=cached_metadata,
            mod_files_by_id=mod_files_by_id,
            local_status_map=local_status_map,
            archive_file_id_map=archive_file_id_map,
            archive_mod_uid_map=archive_mod_uid_map,
            cat_map=cat_map,
            updates_adj=updates_adj,
            user_options=user_options,
            ignored_updates_map=ignored_updates_map,
            all_tags_map=all_tags_map,
            target_ids=resolved_target_ids,
            staging_index=staging_index,
            registered_tools_map=registered_tools_map,
        )

    def _match_file_to_nexus_data(
        self,
        all_files: list[dict[str, Any]],
        file_name: str,
        info: dict[str, Any],
        archive_file_id_map: dict[str, str],
    ) -> dict[str, Any] | None:
        exact_file_id = archive_file_id_map.get(file_name)
        if exact_file_id:
            for f in all_files:
                if str(f["file_id"]) == exact_file_id:
                    return f
            # A registered file ID is authoritative even when remote metadata omits it.
            return None
        for f in all_files:
            if f.get("file_name") and f.get("file_name") == file_name:
                return f

        local_ts = info["timestamp"]
        raw_v = info["raw_version"]
        extracted_name = info.get("name") or ""
        clean_extracted = self._clean_title_for_grouping(extracted_name)

        candidates_window = [
            f
            for f in all_files
            if f["uploaded_timestamp"] is not None and abs(f["uploaded_timestamp"] - local_ts) <= 60
        ]

        exact_name_cands = [
            c
            for c in candidates_window
            if (c.get("name") or "").strip().lower() == extracted_name.strip().lower()
            or self._clean_title_for_grouping(c.get("name") or "") == clean_extracted
        ]
        if len(exact_name_cands) == 1:
            return exact_name_cands[0]
        elif len(exact_name_cands) > 1:
            best_cand = None
            best_score = -1.0
            for cand in exact_name_cands:
                v_match = 1.0 if cand["version"] == raw_v else 0.0
                diff = abs((cand["uploaded_timestamp"] or 0) - local_ts)
                time_score = 1.0 - (diff / 120.0)
                score = (v_match * 5.0) + time_score
                if score > best_score:
                    best_score = score
                    best_cand = cand
            return best_cand

        candidates_exact = [f for f in all_files if f["uploaded_timestamp"] == local_ts]
        if candidates_exact:
            best_cand = None
            best_score = -1.0
            for cand in candidates_exact:
                v_match = 1.0 if cand["version"] == raw_v else 0.0
                n_sim = self._calculate_name_similarity(extracted_name, cand["name"] or "")
                score = (v_match * 5.0) + (n_sim * 10.0)
                if score > best_score:
                    best_score = score
                    best_cand = cand
            if best_cand:
                clean_cand = self._clean_title_for_grouping(best_cand["name"] or "")
                n_sim = self._calculate_name_similarity(extracted_name, best_cand["name"] or "")
                if n_sim >= 0.6 or clean_cand in clean_extracted or clean_extracted in clean_cand:
                    return best_cand

        if candidates_window:
            best_cand = None
            best_score = -1.0
            for cand in candidates_window:
                v_match = 1.0 if cand["version"] == raw_v else 0.0
                n_sim = self._calculate_name_similarity(extracted_name, cand["name"] or "")
                diff = abs((cand["uploaded_timestamp"] or 0) - local_ts)
                time_score = 1.0 - (diff / 120.0)
                score = (v_match * 5.0) + (n_sim * 10.0) + (time_score * 0.5)
                if score > best_score:
                    best_score = score
                    best_cand = cand
            if best_cand:
                clean_cand = self._clean_title_for_grouping(best_cand["name"] or "")
                n_sim = self._calculate_name_similarity(extracted_name, best_cand["name"] or "")
                if n_sim >= 0.6 or clean_cand in clean_extracted or clean_extracted in clean_cand:
                    return best_cand

        if extracted_name:
            for f in all_files:
                if f["version"] == raw_v and f["name"] == extracted_name:
                    return f

        matching_version = [f for f in all_files if f["version"] == raw_v]
        if len(matching_version) == 1:
            return matching_version[0]
        elif len(matching_version) > 1 and extracted_name:
            best_cand = None
            best_sim = -1.0
            for cand in matching_version:
                sim = self._calculate_name_similarity(extracted_name, cand["name"] or "")
                if sim > best_sim:
                    best_sim = sim
                    best_cand = cand
            return best_cand

        return None

    def _detect_file_update(
        self,
        matched_file: dict[str, Any] | None,
        active_online_files: list[dict[str, Any]],
        all_mains: list[dict[str, Any]],
        all_files: list[dict[str, Any]],
        raw_v: str,
        file_title: str,
        clean_nexus: str,
        latest_chain_fid: str,
        matched_fid: str,
        meta_v: str | None,
        is_ignored: bool,
    ) -> tuple[str, bool, str, str]:
        if matched_file:
            version = matched_file["version"] or raw_v
            newer_files: list[Any] = []

            if latest_chain_fid and latest_chain_fid != matched_fid:
                for f in active_online_files:
                    if str(f["file_id"]) == latest_chain_fid:
                        cand_ts = f.get("uploaded_timestamp") or 0
                        matched_ts = matched_file.get("uploaded_timestamp") or 0
                        if (
                            is_version_strictly_newer(f.get("version"), version)
                            or cand_ts > matched_ts
                        ):
                            newer_files.append(f)
                        break

            if not newer_files:
                f_name = matched_file["name"]
                f_ts = matched_file["uploaded_timestamp"] or 0
                same_name_newer = [
                    f
                    for f in active_online_files
                    if f["name"] == f_name
                    and str(f["file_id"]) != matched_fid
                    and (f["uploaded_timestamp"] or 0) > f_ts
                    and is_version_strictly_newer(f.get("version"), version)
                ]
                if same_name_newer:
                    same_name_newer.sort(
                        key=lambda x: x["uploaded_timestamp"] or 0,
                        reverse=True,
                    )
                    newer_files.append(same_name_newer[0])

            if not newer_files:
                clean_matched = self._clean_title_for_grouping(matched_file["name"])
                m_cat = matched_file.get("category_id")
                m_cat_name = (matched_file.get("category_name") or "").upper()
                is_optional = m_cat in (2, 3, 5) or m_cat_name in (
                    "OPTIONAL",
                    "UPDATE",
                    "MISCELLANEOUS",
                )
                if not is_optional:
                    if len(all_mains) == 1:
                        main_cand = all_mains[0]
                        is_main_or_old = m_cat in (
                            1,
                            4,
                            7,
                        ) or m_cat_name in (
                            "MAIN",
                            "OLD_VERSION",
                            "ARCHIVED",
                        )
                        clean_main = self._clean_title_for_grouping(main_cand["name"])
                        has_cand_affinity = bool(
                            clean_main == clean_matched
                            or clean_main in clean_matched
                            or clean_matched in clean_main
                            or clean_matched == clean_nexus
                            or latest_chain_fid == str(main_cand["file_id"])
                            or self._calculate_name_similarity(
                                main_cand["name"], matched_file["name"]
                            )
                            >= 0.6
                        )
                        # When the mod has exactly 1 active main file online and 0 optional files,
                        # any archived or old version is the sole predecessor of that main file,
                        # even if the author renamed the mod across major versions (e.g. Mod 30206).
                        is_old_or_archived = m_cat in (4, 7) or m_cat_name in (
                            "OLD_VERSION",
                            "ARCHIVED",
                        )
                        if not has_cand_affinity and is_old_or_archived:
                            has_non_old_options = any(
                                f.get("category_id") in (2, 3, 5)
                                or (f.get("category_name") or "").upper()
                                in ("OPTIONAL", "UPDATE", "MISCELLANEOUS")
                                for f in active_online_files
                            )
                            if not has_non_old_options:
                                has_cand_affinity = True
                        if (
                            str(main_cand["file_id"]) != matched_fid
                            and is_main_or_old
                            and has_cand_affinity
                            and (
                                is_version_strictly_newer(main_cand.get("version"), version)
                                or (
                                    (main_cand.get("uploaded_timestamp") or 0)
                                    > (matched_file.get("uploaded_timestamp") or 0)
                                    and is_version_strictly_newer(main_cand.get("version"), version)
                                )
                            )
                        ):
                            newer_files.append(main_cand)
                    elif len(all_mains) > 1:
                        for main_cand in all_mains:
                            if (
                                str(main_cand["file_id"]) != matched_fid
                                and self._clean_title_for_grouping(main_cand["name"])
                                == clean_matched
                                and is_version_strictly_newer(main_cand.get("version"), version)
                            ):
                                newer_files.append(main_cand)
                                break
                else:
                    opt_cands = [
                        f
                        for f in active_online_files
                        if str(f["file_id"]) != matched_fid
                        and self._clean_title_for_grouping(f["name"]) == clean_matched
                        and is_version_strictly_newer(f.get("version"), version)
                    ]
                    if opt_cands:
                        opt_cands.sort(
                            key=lambda x: x.get("uploaded_timestamp") or 0,
                            reverse=True,
                        )
                        newer_files.append(opt_cands[0])

            is_outdated = len(newer_files) > 0
            upstream_v = newer_files[0]["version"] if is_outdated else version
            update_file_id = str(newer_files[0]["file_id"]) if is_outdated else ""
            local_v = version
        else:
            file_title = file_title.strip()
            local_v = raw_v
            clean_file = self._clean_title_for_grouping(file_title)

            cand_file = None
            if all_mains:
                for main_cand in all_mains:
                    if self._clean_title_for_grouping(
                        main_cand["name"]
                    ) == clean_file and is_version_strictly_newer(main_cand.get("version"), raw_v):
                        cand_file = main_cand
                        break
                if (
                    not cand_file
                    and len(all_mains) == 1
                    and is_version_strictly_newer(all_mains[0].get("version"), raw_v)
                ):
                    clean_main = self._clean_title_for_grouping(all_mains[0]["name"])
                    has_cand_affinity = bool(
                        clean_main == clean_file
                        or clean_main in clean_file
                        or clean_file in clean_main
                        or clean_file == clean_nexus
                        or self._calculate_name_similarity(all_mains[0]["name"], file_title) >= 0.6
                    )
                    if has_cand_affinity:
                        cand_file = all_mains[0]

            if not cand_file:
                for opt_cand in active_online_files:
                    if self._clean_title_for_grouping(
                        opt_cand["name"]
                    ) == clean_file and is_version_strictly_newer(opt_cand.get("version"), raw_v):
                        cand_file = opt_cand
                        break

            if cand_file:
                upstream_v = cand_file.get("version") or meta_v or raw_v
                is_outdated = True
                update_file_id = str(cand_file.get("file_id") or "")
            elif not all_files and is_version_strictly_newer(meta_v, raw_v):
                upstream_v = meta_v or "Unknown"
                is_outdated = True
                update_file_id = ""
            else:
                upstream_v = raw_v
                is_outdated = False
                update_file_id = ""

        if is_ignored:
            is_outdated = False
            update_file_id = ""

        return upstream_v, is_outdated, update_file_id, local_v

    def _resolve_mod_title(
        self,
        matched_file: dict[str, Any] | None,
        nexus_mod_name: str,
        file_title: str,
        all_mains: list[dict[str, Any]],
        all_files: list[dict[str, Any]],
        latest_chain_fid: str,
        matched_fid: str,
    ) -> str:
        clean_nexus = self._clean_title_for_grouping(nexus_mod_name)
        clean_file = self._clean_title_for_grouping(file_title)

        is_main_lineage = False
        if clean_nexus and clean_file and clean_nexus == clean_file:
            is_main_lineage = True
        elif len(all_mains) == 1:
            clean_main = self._clean_title_for_grouping(all_mains[0]["name"])
            m_cat = matched_file.get("category_id") if matched_file else None
            m_cat_name = (matched_file.get("category_name") or "").upper() if matched_file else ""
            is_main_or_old = m_cat in (1, 4, 7) or m_cat_name in (
                "MAIN",
                "OLD_VERSION",
                "ARCHIVED",
            )
            has_affinity = bool(
                clean_file in clean_nexus
                or clean_nexus in clean_file
                or self._calculate_name_similarity(nexus_mod_name, file_title) >= 0.6
            )
            is_main_name_match = bool(clean_file == clean_main)
            if (is_main_or_old or is_main_name_match) and has_affinity:
                is_main_lineage = True
        if is_main_lineage:
            return nexus_mod_name or file_title or "Unknown Mod"

        term_file = None
        if latest_chain_fid and latest_chain_fid != matched_fid:
            term_file = next(
                (f for f in all_files if str(f.get("file_id")) == latest_chain_fid),
                None,
            )
        elif len(all_mains) == 1 and matched_file:
            m_cat = matched_file.get("category_id")
            m_cat_name = (matched_file.get("category_name") or "").upper()
            is_old_or_archived = m_cat in (4, 7) or m_cat_name in (
                "OLD_VERSION",
                "ARCHIVED",
            )
            if is_old_or_archived:
                active_online_files = [
                    f
                    for f in all_files
                    if f.get("category_id") not in (4, 6, 7)
                    and (f.get("category_name") or "").upper()
                    not in ("OLD_VERSION", "ARCHIVED", "DELETED")
                ]
                has_non_old_options = any(
                    f.get("category_id") in (2, 3, 5)
                    or (f.get("category_name") or "").upper()
                    in ("OPTIONAL", "UPDATE", "MISCELLANEOUS")
                    for f in active_online_files
                )
                if not has_non_old_options:
                    term_file = all_mains[0]
        base_comp_name = term_file["name"] if term_file and term_file.get("name") else file_title
        comp_title = canonicalize_mod_title(base_comp_name) or file_title

        if term_file and nexus_mod_name and base_comp_name and len(all_mains) == 1:
            clean_term = self._clean_title_for_grouping(base_comp_name)
            if (
                clean_term == clean_nexus
                or clean_term in clean_nexus
                or clean_nexus in clean_term
                or self._calculate_name_similarity(nexus_mod_name, base_comp_name) >= 0.6
            ):
                return nexus_mod_name

        if nexus_mod_name and comp_title:
            clean_comp = self._clean_title_for_grouping(comp_title)
            if clean_comp == clean_nexus:
                return nexus_mod_name
            elif clean_comp.startswith(clean_nexus):
                return comp_title
            else:
                return f"{nexus_mod_name} · {comp_title}"
        elif nexus_mod_name:
            return nexus_mod_name
        elif comp_title:
            return comp_title
        else:
            return "Unknown Mod"

    def _resolve_staging_and_status(
        self,
        game_name: str,
        game_domain: str,
        mod_uid_str: str,
        title: str,
        file_name: str,
        current_status: str,
        staging_index: StagingIndex | None = None,
        registered_tools: list[Tool] | None = None,
    ) -> str:
        status = current_status or ModStatus.DOWNLOADED
        staging_dir = get_mod_staging_dir(
            game_name, mod_uid_str, title, staging_index=staging_index, file_name=file_name
        )
        if staging_index is not None:
            is_staged_on_disk = staging_dir in staging_index.all_dirs
        else:
            is_staged_on_disk = staging_dir.exists() and staging_dir.is_dir()

        if is_staged_on_disk:
            staged_file = get_staged_file_name(
                game_name,
                mod_uid_str,
                title,
                staging_dir=staging_dir,
                staging_index=staging_index,
                file_name=file_name,
            )
            is_deployed = (staging_dir / ".dmm_manifest.json").exists()
        else:
            staged_file = None
            is_deployed = False

        if is_staged_on_disk and (staged_file == file_name or staged_file is None):
            if registered_tools:
                ready = True
                deployment_root = None
                if any(
                    tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY
                    for tool in registered_tools
                ):
                    deployment_root = plugin_registry.get_plugin(game_domain).deployment_root
                runner = ToolRunnerService()
                for tool in registered_tools:
                    try:
                        executable = runner.resolve_executable_path(
                            tool, deployment_root, staging_dir
                        )
                        if (
                            tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                            and not executable.is_relative_to(staging_dir.absolute())
                        ):
                            ready = False
                    except (OSError, ValueError, RuntimeError) as err:
                        logger.debug(
                            "Tool %s is not ready during library scan: %s", tool.tool_id, err
                        )
                        ready = False
                target_status = (
                    ModStatus.ACTIVE_TOOL if (ready and is_deployed) else ModStatus.DISABLED
                )
                if status != target_status:
                    self.db.update_local_file_status(game_domain, file_name, target_status)
                status = target_status
            else:
                if is_deployed:
                    if status != ModStatus.ENABLED:
                        status = ModStatus.ENABLED
                        self.db.update_local_file_status(game_domain, file_name, ModStatus.ENABLED)
                elif status in (ModStatus.DOWNLOADED, ModStatus.STAGED):
                    status = ModStatus.DISABLED
                    self.db.update_local_file_status(game_domain, file_name, ModStatus.DISABLED)
            if staged_file is None:
                try:
                    (staging_dir / ".dmm_staged").write_text(file_name, encoding="utf-8")
                except OSError as e:
                    logger.debug("Failed to write .dmm_staged marker in %s: %s", staging_dir, e)
        else:
            if status in (
                ModStatus.STAGED,
                ModStatus.ENABLED,
                ModStatus.DISABLED,
                ModStatus.ACTIVE_TOOL,
            ):
                status = ModStatus.DOWNLOADED
                self.db.update_local_file_status(game_domain, file_name, ModStatus.DOWNLOADED)
        return status

    def _finalize_mod_groups(
        self,
        mods_by_id: dict[str, dict[str, Any]],
        game_domain: str,
        all_tags_map: dict[str, list[dict[str, Any]]],
        ignored_updates_map: Any,
    ) -> list[dict[str, Any]]:
        for group in mods_by_id.values():
            gid = f"{group.get('mod_uid')}_{group.get('title')}"
            group["group_id"] = gid
            group["user_tags"] = (
                all_tags_map.get(group["mod_uid"])
                or all_tags_map.get(group.get("group_id", ""))
                or all_tags_map.get(gid)
                or []
            )
            group["update_ignored"] = group["mod_uid"] in ignored_updates_map

            group["is_tool"] = any(f.get("is_tool", False) for f in group["files"])
            group["is_isolated_tool"] = any(
                f.get("is_isolated_tool", False) for f in group["files"]
            )
            group["tool_strategy"] = next(
                (f.get("tool_strategy") for f in group["files"] if f.get("tool_strategy")),
                None,
            )

            active_tools = [f for f in group["files"] if f["status"] == ModStatus.ACTIVE_TOOL]
            enabled = [f for f in group["files"] if f["status"] == ModStatus.ENABLED]
            disabled = [
                f for f in group["files"] if f["status"] in (ModStatus.DISABLED, ModStatus.STAGED)
            ]

            active_file = group.get("active_file_name")
            valid_files = [f["file_name"] for f in group["files"]]

            if not active_file or active_file not in valid_files:
                if active_tools:
                    active_file = active_tools[0]["file_name"]
                elif enabled:
                    active_file = enabled[0]["file_name"]
                elif disabled:
                    active_file = disabled[0]["file_name"]
                else:
                    active_file = group["files"][0]["file_name"]

                self.db.set_active_file(game_domain, group["mod_uid"], group["title"], active_file)
                group["active_file_name"] = active_file

            # Reconcile duplicate enabled or disabled versions within this stacked item
            if len(enabled) > 1:
                latest_enabled = enabled[0]
                for cand in enabled[1:]:
                    if latest_enabled.get("is_outdated") and not cand.get("is_outdated"):
                        latest_enabled = cand
                    elif not latest_enabled.get("is_outdated") and cand.get("is_outdated"):
                        continue
                    elif is_version_strictly_newer(
                        cand.get("local_version"), latest_enabled.get("local_version")
                    ):
                        latest_enabled = cand

                if not active_file or active_file not in [f["file_name"] for f in enabled]:
                    active_file = latest_enabled["file_name"]
                else:
                    active_f_item = next(
                        (f for f in enabled if f["file_name"] == active_file), None
                    )
                    if active_f_item and active_f_item != latest_enabled:
                        if active_f_item.get("is_outdated") and not latest_enabled.get(
                            "is_outdated"
                        ):
                            active_file = latest_enabled["file_name"]
                        elif is_version_strictly_newer(
                            latest_enabled.get("local_version"), active_f_item.get("local_version")
                        ):
                            active_file = latest_enabled["file_name"]

                self.db.set_active_file(game_domain, group["mod_uid"], group["title"], active_file)
                group["active_file_name"] = active_file

                plugin = None
                try:
                    plugin = plugin_registry.get_plugin(game_domain)
                except Exception as e:
                    logger.debug(
                        "get_plugin failed for %s, trying find_plugin: %s",
                        game_domain,
                        e,
                    )
                    try:
                        plugin = plugin_registry.find_plugin(game_domain)
                    except Exception as err:
                        logger.debug("find_plugin failed for %s: %s", game_domain, err)
                deployment_root = plugin.deployment_root if plugin else None
                active_dir = get_mod_staging_dir(
                    game_domain, group["mod_uid"], group["title"], file_name=active_file
                )

                for f in enabled:
                    if f["file_name"] != active_file:
                        dup_fn = f["file_name"]
                        dup_dir = get_mod_staging_dir(
                            game_domain,
                            group["mod_uid"],
                            f.get("title") or group["title"],
                            file_name=dup_fn,
                        )
                        if (
                            dup_dir.exists()
                            and (dup_dir / ".dmm_manifest.json").exists()
                            and deployment_root
                        ):
                            try:
                                disable_mod(dup_dir, deployment_root, plugin=plugin)
                            except Exception as e:
                                logger.warning(
                                    "Failed undeploying duplicate enabled mod version %s: %s",
                                    dup_fn,
                                    e,
                                )
                        if dup_dir.exists() and dup_dir != active_dir:
                            try:
                                shutil.rmtree(dup_dir, ignore_errors=True)
                            except Exception as e:
                                logger.debug(
                                    "Failed removing duplicate staging dir %s: %s",
                                    dup_dir,
                                    e,
                                )
                        self.db.update_local_file_status(game_domain, dup_fn, ModStatus.DOWNLOADED)
                        f["status"] = ModStatus.DOWNLOADED

            if len(disabled) > 1:
                for f in disabled:
                    if f["file_name"] != active_file:
                        dup_fn = f["file_name"]
                        self.db.update_local_file_status(game_domain, dup_fn, ModStatus.DOWNLOADED)
                        f["status"] = ModStatus.DOWNLOADED

            group["status"] = format_aggregate_mod_status(group["files"])

            active_f_dict = next(
                (f for f in group["files"] if f.get("file_name") == active_file),
                None,
            )
            if active_f_dict:
                group["active_status"] = active_f_dict.get("status", ModStatus.DOWNLOADED)
                group["is_outdated"] = active_f_dict.get("is_outdated", False)
                group["update_file_id"] = active_f_dict.get("update_file_id", "")
                group["version"] = active_f_dict.get("version", group.get("version"))
                group["local_version"] = active_f_dict.get("local_version", "")
                group["is_unavailable"] = active_f_dict.get(
                    "is_unavailable", group.get("is_unavailable", False)
                )
                group["file_category_id"] = active_f_dict.get("file_category_id")
                group["file_category_name"] = active_f_dict.get("file_category_name", "")
                group["is_optional_file"] = active_f_dict.get("is_optional_file", False)
            else:
                group["active_status"] = ModStatus.DOWNLOADED
                group["is_outdated"] = False
                group["update_file_id"] = ""
                group["is_unavailable"] = group.get("is_unavailable", False)
                group["file_category_id"] = None
                group["file_category_name"] = ""
                group["is_optional_file"] = False

        return list(mods_by_id.values())

    def scan_local_mods(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Refresh disk-derived statuses under the deployment owner's lock."""
        with hold_deployment_lock(game_name, manager=self.manager, db=self.db):
            return self._scan_local_mods_locked(game_name, mod_uids, target_ids)

    def _scan_local_mods_locked(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Parses the local download directory, matches with the database,
        and returns a list of dictionaries representing installed mods.
        """
        ctx = self._load_scan_context(game_name, mod_uids, target_ids)
        if ctx is None:
            return []

        if ctx.target_ids is not None:
            candidate_filenames = set(ctx.local_status_map.keys()) | set(
                ctx.archive_mod_uid_map.keys()
            )
            candidate_files = [
                ctx.download_dir / fn
                for fn in candidate_filenames
                if (ctx.download_dir / fn).is_file()
            ]
        else:
            candidate_files = [p for p in ctx.download_dir.iterdir() if p.is_file()]

        mods_by_id: dict[str, dict[str, Any]] = {}
        identities_by_uid = {
            identity.mod_uid: identity
            for identity in (
                self.db.identities.list_for_game(ctx.game_domain) if ctx.target_ids is None else []
            )
        }
        staged_file_owners: dict[str, set[str]] = defaultdict(set)
        if ctx.target_ids is None and ctx.staging_index is not None:
            for staging_dir, staged_name in ctx.staging_index.staged_files.items():
                staged_uid = extract_mod_uid_from_staging_dir_name(staging_dir.name)
                if staged_uid and staged_name and staged_uid in identities_by_uid:
                    staged_file_owners[staged_name].add(staged_uid)
        identity_service = ProviderIdentityService(self.db)

        extract_fn = self._resolve_extract_mod_info()
        for file_path in candidate_files:
            info = extract_fn(file_path.name)
            # Registered ownership wins even for filenames resembling another provider's IDs.
            mod_uid_str = ctx.archive_mod_uid_map.get(file_path.name)
            if mod_uid_str is None:
                staged_owners = staged_file_owners.get(file_path.name)
                if staged_owners and len(staged_owners) == 1:
                    mod_uid_str = next(iter(staged_owners))
            if mod_uid_str is None and info:
                reference = ProviderModReference(
                    ctx.game_domain, ModSourceType.NEXUS, info["provider_mod_id"]
                )
                mod_uid_str = self.db.identities.get_or_create(reference).mod_uid
            if mod_uid_str is None:
                if ctx.target_ids is not None or not file_path.name.lower().endswith(
                    MOD_PACKAGE_EXTENSIONS
                ):
                    continue
                from dunamodmanager.core.services.offsite_service import OffsiteModService

                mod_uid_str = OffsiteModService(self.db, manager=self.manager).ingest_from_path(
                    game_id=ctx.game_domain, source_path=file_path
                )
            identity = identities_by_uid.get(mod_uid_str)
            if identity is None:
                identity = identity_service.require(ctx.game_domain, mod_uid_str)
                identities_by_uid[mod_uid_str] = identity
            if mod_uid_str not in ctx.cached_metadata:
                meta = self.db.get_mod_metadata(ctx.game_domain, mod_uid_str)
                if meta:
                    ctx.cached_metadata[mod_uid_str] = dict(meta)
                ctx.mod_files_by_id[mod_uid_str] = [
                    dict(row) for row in self.db.get_mod_files_all(ctx.game_domain, mod_uid_str)
                ]
                fid = self.db.get_file_id_by_filename(ctx.game_domain, mod_uid_str, file_path.name)
                if fid:
                    ctx.archive_file_id_map[file_path.name] = str(fid)
                ctx.all_tags_map[mod_uid_str] = [
                    dict(row)
                    for row in self.db.tags.get_tags_for_mod(
                        ctx.game_domain, mod_uid_str, include_internal=True
                    )
                ]
            meta = ctx.cached_metadata.get(mod_uid_str, {})
            if not info or identity.source != ModSourceType.NEXUS:
                raw_version = meta.get("version") or "1.0"
                is_linked_nexus = identity.source == ModSourceType.NEXUS and meta.get("custom_url")
                if identity.source == ModSourceType.THUNDERSTORE:
                    parsed = parse_thunderstore_package_url(file_path.name)
                    if parsed and parsed[3]:
                        raw_version = parsed[3]
                elif is_linked_nexus or identity.source == ModSourceType.GITHUB:
                    from dunamodmanager.core.services.offsite_service import OffsiteModService

                    _, raw_version = OffsiteModService.parse_archive_name_heuristics(file_path.name)
                info = {
                    "name": meta.get("name") or file_path.stem,
                    "raw_version": raw_version,
                    "timestamp": int(meta.get("updated_timestamp") or file_path.stat().st_mtime),
                }
            if ctx.target_ids is not None and mod_uid_str not in ctx.target_ids:
                continue

            mod_meta = ctx.cached_metadata.get(mod_uid_str)
            if not mod_meta:
                continue

            raw_v = info["raw_version"]
            nexus_mod_name = (mod_meta.get("name") or "").strip()
            clean_nexus = self._clean_title_for_grouping(nexus_mod_name)
            all_files = ctx.mod_files_by_id.get(mod_uid_str, [])

            matched_file = self._match_file_to_nexus_data(
                all_files, file_path.name, info, ctx.archive_file_id_map
            )

            cat_id = mod_meta["category_id"]
            cat_name = ctx.cat_map.get(int(cat_id)) if cat_id else "Unknown"

            active_online_files = [
                f
                for f in all_files
                if f.get("category_id") not in (4, 6, 7)
                and (f.get("category_name") or "").upper()
                not in ("OLD_VERSION", "ARCHIVED", "DELETED")
            ]
            all_mains = [
                f
                for f in active_online_files
                if f.get("category_id") == 1 or (f.get("category_name") or "").upper() == "MAIN"
            ]

            matched_fid = str(matched_file["file_id"]) if matched_file else ""
            file_title = (matched_file["name"] or "") if matched_file else (info.get("name") or "")
            latest_chain_fid = (
                self._get_latest_chain_file_id(ctx.updates_adj, matched_fid, mod_uid_str)
                if matched_fid
                else ""
            )

            is_ignored = mod_uid_str in ctx.ignored_updates_map
            is_offsite = identity.source == ModSourceType.OFFSITE
            if is_offsite:
                upstream_v = mod_meta.get("version") or raw_v or "1.0"
                is_outdated = False
                update_file_id = ""
                local_version = upstream_v
                title = mod_meta.get("name") or info.get("name") or file_path.stem
            else:
                upstream_v, is_outdated, update_file_id, local_version = self._detect_file_update(
                    matched_file=matched_file,
                    active_online_files=active_online_files,
                    all_mains=all_mains,
                    all_files=all_files,
                    raw_v=raw_v,
                    file_title=file_title,
                    clean_nexus=clean_nexus,
                    latest_chain_fid=latest_chain_fid,
                    matched_fid=matched_fid,
                    meta_v=mod_meta.get("version"),
                    is_ignored=is_ignored,
                )

                title = self._resolve_mod_title(
                    matched_file=matched_file,
                    nexus_mod_name=nexus_mod_name,
                    file_title=file_title,
                    all_mains=all_mains,
                    all_files=all_files,
                    latest_chain_fid=latest_chain_fid,
                    matched_fid=matched_fid,
                )

            meta_ts = mod_meta["updated_timestamp"] or 0
            max_file_ts = max((f.get("uploaded_timestamp") or 0 for f in all_files), default=0)
            latest_ts = max(meta_ts, max_file_ts)
            update_str = ""
            if latest_ts:
                dt = datetime.fromtimestamp(latest_ts)
                update_str = dt.isoformat()

            registered_tools = ctx.registered_tools_map.get(mod_uid_str, [])
            if file_path.name not in ctx.local_status_map:
                self.db.save_local_file(
                    ctx.game_domain, mod_uid_str, file_path.name, ModStatus.DOWNLOADED
                )
                ctx.local_status_map[file_path.name] = ModStatus.DOWNLOADED
            raw_status = ctx.local_status_map.get(file_path.name) or ModStatus.DOWNLOADED
            status = self._resolve_staging_and_status(
                game_name=game_name,
                game_domain=ctx.game_domain,
                mod_uid_str=mod_uid_str,
                title=title,
                file_name=file_path.name,
                current_status=raw_status,
                staging_index=ctx.staging_index,
                registered_tools=registered_tools,
            )

            is_tool = bool(registered_tools)
            is_isolated_tool = bool(
                registered_tools
                and all(
                    tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                    for tool in registered_tools
                )
            )
            tool_strategy = (
                ToolDeploymentStrategy.ISOLATED.value
                if is_isolated_tool
                else ToolDeploymentStrategy.GAME_DIRECTORY.value
                if is_tool
                else None
            )

            group_id = f"{mod_uid_str}_{title}"
            db_active_file = ctx.user_options.get(group_id, {}).get("active_file_name")
            db_tags = ctx.user_options.get(group_id, {}).get("tags")
            mod_user_tags = (
                ctx.all_tags_map.get(mod_uid_str) or ctx.all_tags_map.get(group_id) or []
            )
            mod_update_ign = is_ignored

            dl_date = ""
            if file_path.exists():
                dt_mod = datetime.fromtimestamp(file_path.stat().st_mtime)
                dl_date = dt_mod.isoformat()

            is_unavailable = bool(
                is_unavailable_mod_description(mod_meta.get("description"))
                or mod_meta.get("is_unavailable")
            )

            mod_url = identity_service.browser_url_for_identity(
                identity, mod_meta.get("custom_url") or ""
            )
            f_cat_id = matched_file.get("category_id") if matched_file else None
            f_cat_name = (matched_file.get("category_name") or "").upper() if matched_file else ""
            is_optional_file = bool(f_cat_id == 3 or f_cat_name == "OPTIONAL")

            file_dict = {
                "mod_uid": mod_uid_str,
                "source": identity.source.value,
                "provider_mod_id": identity.provider_mod_id,
                "title": title,
                "author": mod_meta["author"] or "Unknown",
                "version": upstream_v,
                "local_version": local_version,
                "categories": cat_name,
                "category_id": cat_id,
                "description": mod_meta.get("description") or "",
                "status": status,
                "publish_date": "",
                "update_date": update_str,
                "download_date": dl_date,
                "url": mod_url,
                "file_name": file_path.name,
                "file_id": matched_fid or ctx.archive_file_id_map.get(file_path.name, ""),
                "picture_url": mod_meta["picture_url"] or "",
                "is_outdated": is_outdated,
                "update_file_id": update_file_id,
                "active_file_name": db_active_file,
                "tags": db_tags,
                "user_tags": mod_user_tags,
                "update_ignored": mod_update_ign,
                "is_unavailable": is_unavailable,
                "is_tool": is_tool,
                "is_isolated_tool": is_isolated_tool,
                "tool_strategy": tool_strategy,
                "file_category_id": f_cat_id,
                "file_category_name": f_cat_name,
                "is_optional_file": is_optional_file,
            }

            if group_id not in mods_by_id:
                group_status = "1 local file" if is_offsite else f"{len(all_files)} online files"
                mods_by_id[group_id] = {
                    "mod_uid": mod_uid_str,
                    "source": identity.source.value,
                    "provider_mod_id": identity.provider_mod_id,
                    "title": title,
                    "author": mod_meta["author"] or "Unknown",
                    "categories": cat_name,
                    "category_id": cat_id,
                    "description": mod_meta.get("description") or "",
                    "status": group_status,
                    "publish_date": "",
                    "update_date": update_str,
                    "download_date": "",
                    "url": mod_url,
                    "picture_url": mod_meta["picture_url"] or "",
                    "is_outdated": False,
                    "update_file_id": "",
                    "active_file_name": db_active_file,
                    "tags": db_tags,
                    "user_tags": mod_user_tags,
                    "update_ignored": mod_update_ign,
                    "is_unavailable": is_unavailable,
                    "is_tool": is_tool,
                    "is_isolated_tool": is_isolated_tool,
                    "tool_strategy": tool_strategy,
                    "file_category_id": f_cat_id,
                    "file_category_name": f_cat_name,
                    "is_optional_file": is_optional_file,
                    "files": [],
                }

            mods_by_id[group_id]["files"].append(file_dict)

        return self._finalize_mod_groups(
            mods_by_id=mods_by_id,
            game_domain=ctx.game_domain,
            all_tags_map=ctx.all_tags_map,
            ignored_updates_map=ctx.ignored_updates_map,
        )

    def get_local_mods(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Alias for scan_local_mods."""
        return self.scan_local_mods(game_name, mod_uids=mod_uids, target_ids=target_ids)
