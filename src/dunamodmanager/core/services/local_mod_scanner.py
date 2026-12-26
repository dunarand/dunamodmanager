"""Local mod scanning and status resolution service."""

import logging
import os
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from dunamodmanager.core.archive import (
    InvalidArchiveError,
    is_archive_file_ready,
    validate_archive_integrity,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import MOD_PACKAGE_EXTENSIONS, TEMP_DOWNLOAD_SUFFIXES
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.deployment_lock import hold_deployment_lock
from dunamodmanager.core.models.enums import (
    DownloadStatus,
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
    parse_version,
)
from dunamodmanager.core.plugins import plugin_registry
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentManifestError
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.core.staging import (
    StagingIndex,
    build_staging_index,
    extract_mod_uid_from_staging_dir_name,
    get_mod_staging_dir,
    get_staged_file_name,
    read_staging_marker,
)
from dunamodmanager.core.utils.atomic_io import atomic_write_text
from dunamodmanager.core.utils.fs import compute_file_md5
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
    local_versions: dict[tuple[str, str], str] = field(default_factory=dict)
    archive_meta_map: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    upstream_status_map: dict[str, str] = field(default_factory=dict)
    stat_cache: dict[Path, os.stat_result] = field(default_factory=dict)
    resolved_roots_cache: dict[str, Path] = field(default_factory=dict)


def _is_candidate_version_ignored(ignored_rule: str | None, candidate_version: str | None) -> bool:
    """Return True when an ignore rule suppresses the detected candidate version."""
    if ignored_rule is None:
        return False
    rule = ignored_rule.strip()
    if not rule:
        return True
    return bool(candidate_version and rule == candidate_version.strip())


_INSTALLED_STATUSES = frozenset(
    {
        ModStatus.ENABLED,
        ModStatus.DISABLED,
        ModStatus.STAGED,
        ModStatus.ACTIVE_TOOL,
        ModStatus.NEEDS_REPAIR,
        ModStatus.CORRUPTED,
    }
)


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
        self.last_scan_issues: list[dict[str, str]] = []
        self.last_scan_incomplete: bool = False

    def _record_scan_issue(self, path: Path | str, error: str) -> None:
        self.last_scan_incomplete = True
        self.last_scan_issues.append({"path": str(path), "error": error})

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
        *,
        staging_index: StagingIndex | None = None,
    ) -> _ScanContext | None:
        game_domain = get_game_domain(game_name)
        cfg = getattr(self.manager, "config", None) or config
        download_dir = cfg.get_game_download_dir(game_domain)

        resolved_target_ids: set[str] | None = None
        if target_ids is None and mod_uids is not None:
            resolved_target_ids = set(mod_uids)
        elif target_ids is not None:
            resolved_target_ids = set(target_ids) if not isinstance(target_ids, set) else target_ids

        download_dir_exists = download_dir.exists()
        if staging_index is None:
            staging_index = build_staging_index(game_name, mod_uids=resolved_target_ids)

        if not download_dir_exists and not staging_index.all_dirs and not staging_index.root_errors:
            with self.db.get_connection() as conn:
                if resolved_target_ids is not None and resolved_target_ids:
                    placeholders = ",".join("?" for _ in resolved_target_ids)
                    has_installed = conn.execute(
                        "SELECT 1 FROM local_files "
                        f"WHERE game_id = ? AND mod_uid IN ({placeholders}) "
                        "AND status IN ('Enabled', 'Disabled', 'Staged', 'Active Tool', "
                        "'Needs Repair', 'Corrupted') LIMIT 1",
                        (game_domain, *resolved_target_ids),
                    ).fetchone()
                else:
                    has_installed = conn.execute(
                        "SELECT 1 FROM local_files "
                        "WHERE game_id = ? "
                        "AND status IN ('Enabled', 'Disabled', 'Staged', 'Active Tool', "
                        "'Needs Repair', 'Corrupted') LIMIT 1",
                        (game_domain,),
                    ).fetchone()
            if has_installed is None:
                return None

        archive_meta_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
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
                    "SELECT file_name, status, mod_uid, local_version FROM local_files "
                    f"WHERE game_id = ? AND mod_uid IN ({placeholders})",
                    (game_domain, *resolved_target_ids),
                )
                local_files_rows = cur.fetchall()
                local_status_map = {r["file_name"]: r["status"] for r in local_files_rows}

                cur = conn.execute(
                    "SELECT file_name, file_id, mod_uid, file_size, md5_hash, "
                    "COALESCE(status, 'Completed') AS status FROM downloaded_archives "
                    f"WHERE game_id = ? AND mod_uid IN ({placeholders})",
                    (game_domain, *resolved_target_ids),
                )
                all_archive_rows = cur.fetchall()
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
                    "SELECT file_name, status, mod_uid, local_version FROM local_files "
                    "WHERE game_id = ?",
                    (game_domain,),
                )
                local_files_rows = cur.fetchall()
                local_status_map = {r["file_name"]: r["status"] for r in local_files_rows}

                cur = conn.execute(
                    "SELECT file_name, file_id, mod_uid, file_size, md5_hash, "
                    "COALESCE(status, 'Completed') AS status FROM downloaded_archives "
                    "WHERE game_id = ?",
                    (game_domain,),
                )
                all_archive_rows = cur.fetchall()

            archive_rows = [r for r in all_archive_rows if r["status"] == DownloadStatus.COMPLETED]
            for r in all_archive_rows:
                archive_meta_map[str(r["file_name"])].append(dict(r))
            archive_file_id_map: dict[str, str] = {}
            archive_mod_uid_map: dict[str, str] = {}
            for r in (*archive_rows, *all_archive_rows):
                fn = str(r["file_name"])
                if fn not in archive_file_id_map:
                    archive_file_id_map[fn] = str(r["file_id"])
                if fn not in archive_mod_uid_map and r["mod_uid"]:
                    archive_mod_uid_map[fn] = str(r["mod_uid"])
            for r in local_files_rows:
                if r["file_name"] not in archive_mod_uid_map and r["mod_uid"]:
                    archive_mod_uid_map[r["file_name"]] = str(r["mod_uid"])

            cur = conn.execute(
                "SELECT category_id, name FROM game_categories WHERE game_id = ?",
                (game_domain,),
            )
            cat_map = {r["category_id"]: r["name"] for r in cur.fetchall()}

            if resolved_target_ids is not None and resolved_target_ids:
                update_placeholders = ",".join("?" for _ in resolved_target_ids)
                cur = conn.execute(
                    "SELECT mod_uid, old_file_id, new_file_id, uploaded_timestamp "
                    "FROM mod_file_updates "
                    f"WHERE game_id = ? AND mod_uid IN ({update_placeholders})",
                    (game_domain, *resolved_target_ids),
                )
            elif resolved_target_ids is not None:
                cur = None
            else:
                cur = conn.execute(
                    "SELECT mod_uid, old_file_id, new_file_id, uploaded_timestamp "
                    "FROM mod_file_updates WHERE game_id = ?",
                    (game_domain,),
                )
            updates_adj: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
            for r in cur.fetchall() if cur is not None else ():
                updates_adj[(str(r["mod_uid"]), str(r["old_file_id"]))].append(
                    {"new_id": str(r["new_file_id"]), "timestamp": r["uploaded_timestamp"] or 0}
                )

        if resolved_target_ids is not None and len(resolved_target_ids) == 1:
            user_options = self.db.get_mod_user_options(
                game_domain, mod_uid=next(iter(resolved_target_ids))
            )
        else:
            user_options = self.db.get_mod_user_options(game_domain)
        ignored_updates_map = self.db.updates.get_all_ignored_updates(game_domain)
        all_tags_map = self.db.tags.get_all_mod_tags_for_game(game_domain, include_internal=True)
        upstream_status_map = (
            self.db.mods.metadata.get_upstream_status_map(game_domain)
            if hasattr(self.db, "mods") and hasattr(self.db.mods, "metadata")
            else {}
        )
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
            local_versions={
                (row["mod_uid"], row["file_name"]): row["local_version"]
                for row in local_files_rows
                if row["local_version"]
            },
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
            archive_meta_map=dict(archive_meta_map),
            upstream_status_map=upstream_status_map,
        )

    def _match_file_to_nexus_data(
        self,
        all_files: list[dict[str, Any]],
        file_name: str,
        info: dict[str, Any],
        archive_file_id_map: dict[str, str],
    ) -> dict[str, Any] | None:
        exact_file_id = archive_file_id_map.get(file_name)
        if exact_file_id and not exact_file_id.startswith("local:"):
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
        ignored_version: str | None = None,
    ) -> tuple[str, bool, str, str]:
        if matched_file:
            version = matched_file["version"] or raw_v
            newer_files: list[Any] = []

            if latest_chain_fid and latest_chain_fid != matched_fid:
                for f in active_online_files:
                    if str(f["file_id"]) == latest_chain_fid:
                        cand_ts = f.get("uploaded_timestamp") or 0
                        matched_ts = matched_file.get("uploaded_timestamp") or 0
                        cand_ver = f.get("version")
                        if is_version_strictly_newer(cand_ver, version) or (
                            cand_ts > matched_ts
                            and not is_version_strictly_newer(version, cand_ver)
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
                        matching_mains = [
                            main_cand
                            for main_cand in all_mains
                            if str(main_cand["file_id"]) != matched_fid
                            and self._clean_title_for_grouping(main_cand["name"]) == clean_matched
                            and is_version_strictly_newer(main_cand.get("version"), version)
                        ]
                        if matching_mains:
                            matching_mains.sort(
                                key=lambda x: (
                                    parse_version(x.get("version")),
                                    x.get("uploaded_timestamp") or 0,
                                ),
                                reverse=True,
                            )
                            newer_files.append(matching_mains[0])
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
                matching_mains = [
                    main_cand
                    for main_cand in all_mains
                    if self._clean_title_for_grouping(main_cand["name"]) == clean_file
                    and is_version_strictly_newer(main_cand.get("version"), raw_v)
                ]
                if matching_mains:
                    matching_mains.sort(
                        key=lambda x: (
                            parse_version(x.get("version")),
                            x.get("uploaded_timestamp") or 0,
                        ),
                        reverse=True,
                    )
                    cand_file = matching_mains[0]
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

        if is_ignored and (
            ignored_version is None or _is_candidate_version_ignored(ignored_version, upstream_v)
        ):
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

    def _reconcile_archive_content(
        self, ctx: _ScanContext, file_path: Path, mod_uid_str: str
    ) -> str | None:
        """Compare a present archive against recorded size/MD5 and flag replacements."""
        records = ctx.archive_meta_map.get(file_path.name) or []
        matching_records = [
            rec for rec in records if not rec.get("mod_uid") or str(rec["mod_uid"]) == mod_uid_str
        ]
        if not matching_records:
            return None
        try:
            cached_st = ctx.stat_cache.get(file_path)
            actual_size = cached_st.st_size if cached_st is not None else file_path.stat().st_size
        except OSError as err:
            issue = f"Could not inspect archive '{file_path.name}': {err}"
            self._record_scan_issue(file_path, issue)
            return issue

        actual_md5: str | None = None
        for rec in matching_records:
            rec_status = str(rec.get("status") or DownloadStatus.COMPLETED)
            expected_size = int(rec.get("file_size") or 0)
            expected_md5 = str(rec.get("md5_hash") or "").strip().lower()
            if expected_size <= 0 and not expected_md5:
                if rec_status != DownloadStatus.COMPLETED:
                    return f"Archive '{file_path.name}' is marked {rec_status}"
                continue
            mismatch_reason: str | None = None
            if expected_size > 0 and actual_size != expected_size:
                mismatch_reason = (
                    f"Archive '{file_path.name}' size changed "
                    f"(expected {expected_size} bytes, found {actual_size} bytes)"
                )
            elif expected_md5:
                try:
                    if actual_md5 is None:
                        actual_md5 = compute_file_md5(file_path).lower()
                except OSError as err:
                    issue = f"Could not hash archive '{file_path.name}': {err}"
                    self._record_scan_issue(file_path, issue)
                    return issue
                if actual_md5 != expected_md5:
                    mismatch_reason = (
                        f"Archive '{file_path.name}' content checksum no longer matches "
                        "its registered download record"
                    )
            if mismatch_reason is not None:
                if rec_status == DownloadStatus.COMPLETED:
                    logger.warning("%s; flagging archive record as Error", mismatch_reason)
                    self.db.mods.update_archive_status_by_name(
                        ctx.game_domain,
                        file_path.name,
                        DownloadStatus.ERROR,
                        mod_uid=str(rec["mod_uid"]),
                        file_id=str(rec["file_id"]),
                    )
                    rec["status"] = DownloadStatus.ERROR
                self._record_scan_issue(file_path, mismatch_reason)
                return mismatch_reason
            if rec_status != DownloadStatus.COMPLETED:
                return f"Archive '{file_path.name}' is marked {rec_status}"
        return None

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
        *,
        sibling_file_count: int = 1,
        persist_status: bool = True,
        issues_out: list[str] | None = None,
        plugin_override: Any = None,
        deployment_root_resolved: Path | None = None,
        resolved_roots_cache: dict[str, Path] | None = None,
        conflict_service: Any = None,
    ) -> str:
        status = current_status or ModStatus.DOWNLOADED
        if staging_index is not None and staging_index.root_errors:
            root_err_msg = "; ".join(
                f"{root}: {msg}" for root, msg in sorted(staging_index.root_errors.items())
            )
            if issues_out is not None:
                issues_out.append(f"Staging root unavailable: {root_err_msg}")
            return status

        staging_dir = get_mod_staging_dir(
            game_name, mod_uid_str, title, staging_index=staging_index, file_name=file_name
        )
        if staging_index is not None:
            is_staged_on_disk = staging_dir in staging_index.all_dirs
        else:
            is_staged_on_disk = staging_dir.exists() and staging_dir.is_dir()

        marker_error: str | None = None
        if is_staged_on_disk:
            if staging_index is not None:
                if staging_dir in staging_index.unreadable_markers:
                    staged_file = None
                    marker_error = staging_index.unreadable_markers[staging_dir]
                else:
                    staged_file = staging_index.staged_files.get(staging_dir)
                    if staged_file is None:
                        staged_file = get_staged_file_name(
                            game_name,
                            mod_uid_str,
                            title,
                            staging_dir=staging_dir,
                            staging_index=staging_index,
                            file_name=file_name,
                        )
            else:
                staged_file, marker_error = read_staging_marker(staging_dir)
                if staged_file is None and marker_error is None:
                    staged_file = get_staged_file_name(
                        game_name,
                        mod_uid_str,
                        title,
                        staging_dir=staging_dir,
                        staging_index=staging_index,
                        file_name=file_name,
                    )
        else:
            staged_file = None

        if marker_error is not None:
            msg = f"Staging marker unreadable for '{staging_dir.name}': {marker_error}"
            self._record_scan_issue(staging_dir / ".dmm_staged", msg)
            if issues_out is not None:
                issues_out.append(msg)
            return status

        manifest: DeploymentManifest | None = None
        manifest_error: str | None = None
        if is_staged_on_disk:
            manifest_path = staging_dir / ".dmm_manifest.json"
            try:
                from dunamodmanager.core.services.conflict_service import ConflictService

                loaded = (
                    conflict_service.get_manifest_strict(manifest_path)
                    if isinstance(conflict_service, ConflictService)
                    else DeploymentManifest.load_strict(manifest_path)
                )
                manifest = loaded if isinstance(loaded, DeploymentManifest) else None
            except DeploymentManifestError as err:
                manifest_error = str(err)
                msg = f"Invalid deployment manifest in '{staging_dir.name}': {err}"
                logger.warning("%s", msg)
                self._record_scan_issue(manifest_path, msg)
                if issues_out is not None:
                    issues_out.append(msg)

        plugin = plugin_override
        deployment_root: Path | None = None
        if plugin is not None:
            deployment_root = plugin.deployment_root
        elif registered_tools and any(
            tool.deployment_strategy == ToolDeploymentStrategy.GAME_DIRECTORY
            for tool in registered_tools
        ):
            try:
                plugin = plugin_registry.get_plugin(game_domain)
            except KeyError, LookupError:
                plugin = plugin_registry.find_plugin(game_domain)
            deployment_root = plugin.deployment_root if plugin else None
        elif manifest is not None or registered_tools:
            plugin = plugin_registry.find_plugin(game_domain)
            deployment_root = plugin.deployment_root if plugin else None

        manifest_matches_component = False
        manifest_foreign_reason: str | None = None
        if manifest is not None:
            if manifest.mod_uid and manifest.mod_uid != mod_uid_str:
                manifest_foreign_reason = (
                    f"Deployment manifest belongs to a different mod ('{manifest.mod_uid}')"
                )
            elif manifest.file_name and manifest.file_name != file_name:
                manifest_foreign_reason = (
                    f"Deployment manifest belongs to archive '{manifest.file_name}'"
                )
            elif manifest.deployment_root and deployment_root is not None:
                if resolved_roots_cache is not None and deployment_root_resolved is not None:
                    rec_root = resolved_roots_cache.get(manifest.deployment_root)
                    if rec_root is None:
                        rec_root = Path(manifest.deployment_root).resolve()
                        resolved_roots_cache[manifest.deployment_root] = rec_root
                    root_matches = rec_root == deployment_root_resolved
                else:
                    root_matches = manifest.matches_deployment_root(deployment_root)
                if not root_matches:
                    manifest_foreign_reason = (
                        "Deployment manifest targets a different deployment root "
                        f"('{manifest.deployment_root}')"
                    )
                else:
                    manifest_matches_component = True
            else:
                manifest_matches_component = True

        # Reconcile an unmarked staging directory only on unambiguous evidence.
        can_claim_unmarked = False
        if is_staged_on_disk and staged_file is None:
            if manifest_error is not None:
                can_claim_unmarked = False
            elif manifest is not None and manifest.file_name:
                can_claim_unmarked = manifest_matches_component
            elif sibling_file_count == 1:
                can_claim_unmarked = True
            else:
                msg = (
                    f"Staging directory '{staging_dir.name}' is missing its marker "
                    "and has multiple candidate archives"
                )
                self._record_scan_issue(staging_dir / ".dmm_staged", msg)
                if issues_out is not None:
                    issues_out.append(msg)
                return status

        owns_staging_dir = is_staged_on_disk and (
            staged_file == file_name or (staged_file is None and can_claim_unmarked)
        )
        if owns_staging_dir:
            if manifest_error is not None:
                return status
            if manifest_foreign_reason is not None:
                logger.warning(
                    "Manifest discrepancy for %s (%s): %s",
                    file_name,
                    staging_dir.name,
                    manifest_foreign_reason,
                )
                self._record_scan_issue(staging_dir / ".dmm_manifest.json", manifest_foreign_reason)
                if issues_out is not None:
                    issues_out.append(manifest_foreign_reason)
                return status

            is_deployed = bool(
                manifest is not None and manifest_matches_component and manifest.deployed_files
            )
            if registered_tools:
                ready = True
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
                all_isolated = all(
                    tool.deployment_strategy == ToolDeploymentStrategy.ISOLATED
                    for tool in registered_tools
                )
                is_active = (
                    (ready and (is_deployed or status == ModStatus.ACTIVE_TOOL))
                    if all_isolated
                    else (ready and is_deployed)
                )
                target_status = ModStatus.ACTIVE_TOOL if is_active else ModStatus.DISABLED
                if status != target_status and persist_status:
                    self.db.update_local_file_status(game_domain, file_name, target_status)
                status = target_status
            else:
                if is_deployed:
                    if status != ModStatus.ENABLED:
                        status = ModStatus.ENABLED
                        if persist_status:
                            self.db.update_local_file_status(
                                game_domain, file_name, ModStatus.ENABLED
                            )
                elif status in (ModStatus.DOWNLOADED, ModStatus.STAGED):
                    status = ModStatus.DISABLED
                    if persist_status:
                        self.db.update_local_file_status(game_domain, file_name, ModStatus.DISABLED)

            if staged_file is None and can_claim_unmarked:
                marker_path = staging_dir / ".dmm_staged"
                if not marker_path.is_symlink():
                    try:
                        atomic_write_text(marker_path, file_name)
                        if staging_index is not None:
                            staging_index.register(staging_dir, file_name)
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
                if persist_status:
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
            group["update_ignored"] = (
                not bool(ignored_updates_map[group["mod_uid"]].strip())
                if group["mod_uid"] in ignored_updates_map and isinstance(ignored_updates_map, dict)
                else group["mod_uid"] in ignored_updates_map
            )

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

            persisted_active_file = group.get("active_file_name")
            valid_files = [f["file_name"] for f in group["files"]]

            if not persisted_active_file or persisted_active_file not in valid_files:
                if active_tools:
                    active_file = active_tools[0]["file_name"]
                elif enabled:
                    active_file = enabled[0]["file_name"]
                elif disabled:
                    active_file = disabled[0]["file_name"]
                else:
                    active_file = group["files"][0]["file_name"]

                if not persisted_active_file:
                    self.db.set_active_file(
                        game_domain, group["mod_uid"], group["title"], active_file
                    )
                else:
                    group["persisted_active_file_name"] = persisted_active_file
                    group["selected_file_missing"] = True
                group["active_file_name"] = active_file
            else:
                active_file = persisted_active_file

            group_issues: list[str] = []
            for file_entry in group["files"]:
                for issue in file_entry.get("inventory_issues") or ():
                    if issue not in group_issues:
                        group_issues.append(issue)

            if len(enabled) > 1:
                dup_names = [f["file_name"] for f in enabled]
                group["has_duplicate_enabled"] = True
                group["ambiguous_versions"] = dup_names
                dup_msg = (
                    "Multiple enabled versions detected for this mod; "
                    "resolve explicitly before removing any staged files"
                )
                if dup_msg not in group_issues:
                    group_issues.append(dup_msg)
                self._record_scan_issue(f"{group['mod_uid']}:{group['title']}", dup_msg)

            group["inventory_issues"] = group_issues
            group["needs_repair"] = bool(
                group_issues or any(f.get("needs_repair") for f in group["files"])
            )

            group["status"] = format_aggregate_mod_status(group["files"])

            active_f_dict = next(
                (f for f in group["files"] if f.get("file_name") == active_file),
                None,
            )
            if active_f_dict:
                group["active_status"] = active_f_dict.get("status", ModStatus.DOWNLOADED)
                group["is_outdated"] = active_f_dict.get("is_outdated", False)
                group["update_file_id"] = active_f_dict.get("update_file_id", "")
                group["update_ignored"] = active_f_dict.get("update_ignored", False)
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
        *,
        staging_index: StagingIndex | None = None,
    ) -> list[dict[str, Any]]:
        """Refresh disk-derived statuses under the deployment owner's lock."""
        with hold_deployment_lock(game_name, manager=self.manager, db=self.db):
            return self._scan_local_mods_locked(
                game_name, mod_uids, target_ids, staging_index=staging_index
            )

    def _scan_local_mods_locked(
        self,
        game_name: str,
        mod_uids: list[str] | None = None,
        target_ids: list[str] | set[str] | None = None,
        *,
        staging_index: StagingIndex | None = None,
    ) -> list[dict[str, Any]]:
        """Parses the local download directory, matches with the database,
        and returns a list of dictionaries representing installed mods.
        """
        self.last_scan_issues = []
        self.last_scan_incomplete = False
        ctx = self._load_scan_context(game_name, mod_uids, target_ids, staging_index=staging_index)
        if ctx is None:
            return []

        if ctx.staging_index is not None:
            for root_path, err_msg in sorted(ctx.staging_index.root_errors.items()):
                self._record_scan_issue(root_path, f"Staging root unreadable: {err_msg}")
            for sdir, err_msg in sorted(ctx.staging_index.unreadable_markers.items()):
                self._record_scan_issue(
                    sdir / ".dmm_staged", f"Staging marker unreadable: {err_msg}"
                )

        candidate_entries: list[tuple[Path, bool]] = []
        seen_filenames: set[str] = set()
        if ctx.target_ids is not None:
            candidate_filenames = sorted(
                set(ctx.local_status_map.keys()) | set(ctx.archive_mod_uid_map.keys())
            )
            for fn in candidate_filenames:
                fp = ctx.download_dir / fn
                if fp.is_file():
                    candidate_entries.append((fp, False))
                    seen_filenames.add(fn)
        elif ctx.download_dir.exists():
            try:
                disk_files: list[tuple[Path, os.stat_result | None]] = []
                with os.scandir(ctx.download_dir) as it:
                    for entry in it:
                        try:
                            if not entry.is_file():
                                continue
                            st = entry.stat()
                        except OSError:
                            continue
                        disk_files.append((ctx.download_dir / entry.name, st))
                disk_files.sort(key=lambda item: item[0].name)
            except OSError as err:
                self._record_scan_issue(ctx.download_dir, f"Download directory unreadable: {err}")
                disk_files = []
            for fp, st in disk_files:
                candidate_entries.append((fp, False))
                seen_filenames.add(fp.name)
                if st is not None:
                    ctx.stat_cache[fp] = st

        scan_plugin = plugin_registry.find_plugin(ctx.game_domain)
        scan_deployment_root_resolved = (
            scan_plugin.deployment_root.resolve()
            if scan_plugin is not None and scan_plugin.deployment_root is not None
            else None
        )
        scan_conflict_service = (
            getattr(self.manager, "conflict_service", None) if self.manager is not None else None
        )

        mods_by_id: dict[str, dict[str, Any]] = {}
        identities_by_uid = {
            identity.mod_uid: identity
            for identity in (
                self.db.identities.list_for_game(ctx.game_domain) if ctx.target_ids is None else []
            )
        }
        staged_file_owners: dict[str, set[str]] = defaultdict(set)
        if ctx.staging_index is not None:
            for staging_dir, staged_name in sorted(
                ctx.staging_index.staged_files.items(), key=lambda item: item[0].name
            ):
                staged_uid = extract_mod_uid_from_staging_dir_name(staging_dir.name)
                if not staged_uid or not staged_name:
                    continue
                if ctx.target_ids is not None and staged_uid not in ctx.target_ids:
                    continue
                if ctx.target_ids is None and staged_uid not in identities_by_uid:
                    continue
                staged_file_owners[staged_name].add(staged_uid)

        # Include staged-only and installed missing-source components whose archive is absent.
        for fn, status in sorted(ctx.local_status_map.items()):
            if fn in seen_filenames:
                continue
            if status in _INSTALLED_STATUSES or fn in staged_file_owners:
                candidate_entries.append((ctx.download_dir / fn, True))
                seen_filenames.add(fn)
        for staged_name, owners in sorted(staged_file_owners.items()):
            if staged_name in seen_filenames or len(owners) != 1:
                continue
            candidate_entries.append((ctx.download_dir / staged_name, True))
            seen_filenames.add(staged_name)

        # Precompute candidate file counts per known mod UID so unmarked staging directories
        # are never reassigned when multiple archives could own them.
        known_files_per_uid: dict[str, set[str]] = defaultdict(set)
        for fn, owner_uid in ctx.archive_mod_uid_map.items():
            known_files_per_uid[owner_uid].add(fn)
        for staged_name, owners in staged_file_owners.items():
            if len(owners) == 1:
                known_files_per_uid[next(iter(owners))].add(staged_name)

        identity_service = ProviderIdentityService(self.db)
        extract_fn = self._resolve_extract_mod_info()
        persisted_local_files = set(ctx.local_status_map.keys())
        for file_path, source_missing in candidate_entries:
            try:
                lower_name = file_path.name.lower()
                is_known_file = (
                    file_path.name in ctx.archive_mod_uid_map
                    or file_path.name in ctx.local_status_map
                    or file_path.name in staged_file_owners
                )
                is_supported_pkg = lower_name.endswith(
                    MOD_PACKAGE_EXTENSIONS
                ) and not lower_name.endswith(TEMP_DOWNLOAD_SUFFIXES)

                # Reject unsupported extensions and temporary suffixes before provider inference.
                if not is_supported_pkg and not is_known_file:
                    continue

                info = None
                if is_supported_pkg:
                    try:
                        info = extract_fn(file_path.name)
                    except ValueError as err:
                        msg = f"Malformed archive filename '{file_path.name}': {err}"
                        logger.warning("%s", msg)
                        self._record_scan_issue(file_path, msg)
                        continue

                # Registered ownership wins even for filenames resembling another provider's IDs.
                mod_uid_str = ctx.archive_mod_uid_map.get(file_path.name)
                if mod_uid_str is None:
                    staged_owners = staged_file_owners.get(file_path.name)
                    if staged_owners and len(staged_owners) == 1:
                        mod_uid_str = next(iter(staged_owners))
                if mod_uid_str is None and info and is_supported_pkg:
                    reference = ProviderModReference(
                        ctx.game_domain, ModSourceType.NEXUS, info["provider_mod_id"]
                    )
                    mod_uid_str = self.db.identities.get_or_create(reference).mod_uid
                if mod_uid_str is None:
                    if source_missing or ctx.target_ids is not None or not is_supported_pkg:
                        continue
                    if not is_archive_file_ready(file_path):
                        logger.debug(
                            "Skipping unready archive during library scan: %s", file_path.name
                        )
                        continue
                    try:
                        validate_archive_integrity(
                            file_path, expected_filename=file_path.name, verify_checksums=True
                        )
                    except InvalidArchiveError as err:
                        msg = f"Invalid or incomplete archive '{file_path.name}': {err}"
                        logger.warning("%s", msg)
                        self._record_scan_issue(file_path, msg)
                        continue
                    from dunamodmanager.core.services.offsite_service import OffsiteModService

                    mod_uid_str = OffsiteModService(self.db, manager=self.manager).ingest_from_path(
                        game_id=ctx.game_domain, source_path=file_path
                    )
                    known_files_per_uid[mod_uid_str].add(file_path.name)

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
                    fid = self.db.get_file_id_by_filename(
                        ctx.game_domain, mod_uid_str, file_path.name
                    )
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
                    is_linked_nexus = identity.source == ModSourceType.NEXUS and meta.get(
                        "custom_url"
                    )
                    if identity.source == ModSourceType.THUNDERSTORE:
                        parsed = parse_thunderstore_package_url(file_path.name)
                        if parsed and parsed[3]:
                            raw_version = parsed[3]
                    elif is_linked_nexus or identity.source == ModSourceType.GITHUB:
                        from dunamodmanager.core.services.offsite_service import OffsiteModService

                        _, raw_version = OffsiteModService.parse_archive_name_heuristics(
                            file_path.name
                        )
                    fallback_ts = int(meta.get("updated_timestamp") or 0)
                    if not fallback_ts and not source_missing:
                        cached_st = ctx.stat_cache.get(file_path)
                        if cached_st is not None:
                            fallback_ts = int(cached_st.st_mtime)
                        elif file_path.exists():
                            fallback_ts = int(file_path.stat().st_mtime)
                    info = {
                        "name": meta.get("name") or file_path.stem,
                        "raw_version": raw_version,
                        "timestamp": fallback_ts,
                    }
                if ctx.target_ids is not None and mod_uid_str not in ctx.target_ids:
                    continue

                mod_meta = ctx.cached_metadata.get(mod_uid_str)
                if not mod_meta:
                    continue

                file_issues: list[str] = []
                if not source_missing:
                    content_issue = self._reconcile_archive_content(ctx, file_path, mod_uid_str)
                    if content_issue:
                        file_issues.append(content_issue)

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
                file_title = (
                    (matched_file["name"] or "") if matched_file else (info.get("name") or "")
                )
                latest_chain_fid = (
                    self._get_latest_chain_file_id(ctx.updates_adj, matched_fid, mod_uid_str)
                    if matched_fid
                    else ""
                )

                has_ignore_rule = mod_uid_str in ctx.ignored_updates_map
                ignored_version_rule = (
                    ctx.ignored_updates_map.get(mod_uid_str)
                    if has_ignore_rule and isinstance(ctx.ignored_updates_map, dict)
                    else ("" if has_ignore_rule else None)
                )
                is_offsite = identity.source == ModSourceType.OFFSITE
                if is_offsite:
                    label = ctx.local_versions.get((mod_uid_str, file_path.name))
                    upstream_v = (
                        (label if not file_issues else None)
                        or mod_meta.get("version")
                        or raw_v
                        or "1.0"
                    )
                    is_outdated = False
                    update_file_id = ""
                    local_version = upstream_v
                    title = mod_meta.get("name") or info.get("name") or file_path.stem
                    mod_update_ign = has_ignore_rule and _is_candidate_version_ignored(
                        ignored_version_rule, upstream_v
                    )
                else:
                    upstream_v, is_outdated, update_file_id, local_version = (
                        self._detect_file_update(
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
                            is_ignored=has_ignore_rule,
                            ignored_version=ignored_version_rule,
                        )
                    )
                    mod_update_ign = has_ignore_rule and _is_candidate_version_ignored(
                        ignored_version_rule, upstream_v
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
                    if not source_missing:
                        self.db.save_local_file(
                            ctx.game_domain, mod_uid_str, file_path.name, ModStatus.DOWNLOADED
                        )
                        persisted_local_files.add(file_path.name)
                    ctx.local_status_map[file_path.name] = ModStatus.DOWNLOADED
                raw_status = ctx.local_status_map.get(file_path.name) or ModStatus.DOWNLOADED
                known_files_per_uid[mod_uid_str].add(file_path.name)
                status = self._resolve_staging_and_status(
                    game_name=game_name,
                    game_domain=ctx.game_domain,
                    mod_uid_str=mod_uid_str,
                    title=title,
                    file_name=file_path.name,
                    current_status=raw_status,
                    staging_index=ctx.staging_index,
                    registered_tools=registered_tools,
                    sibling_file_count=len(known_files_per_uid[mod_uid_str]),
                    persist_status=file_path.name in persisted_local_files,
                    issues_out=file_issues,
                    plugin_override=scan_plugin,
                    deployment_root_resolved=scan_deployment_root_resolved,
                    resolved_roots_cache=ctx.resolved_roots_cache,
                    conflict_service=scan_conflict_service,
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

                dl_date = ""
                if not source_missing:
                    cached_st = ctx.stat_cache.get(file_path)
                    if cached_st is not None:
                        dl_date = datetime.fromtimestamp(cached_st.st_mtime).isoformat()
                    elif file_path.exists():
                        dl_date = datetime.fromtimestamp(file_path.stat().st_mtime).isoformat()

                is_unavailable = bool(
                    is_unavailable_mod_description(mod_meta.get("description"))
                    or mod_meta.get("is_unavailable")
                    or ctx.upstream_status_map.get(mod_uid_str)
                )

                mod_url = identity_service.browser_url_for_identity(
                    identity, mod_meta.get("custom_url") or ""
                )
                f_cat_id = matched_file.get("category_id") if matched_file else None
                f_cat_name = (
                    (matched_file.get("category_name") or "").upper() if matched_file else ""
                )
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
                    "source_missing": source_missing,
                    "inventory_issues": file_issues,
                    "needs_repair": bool(file_issues),
                }

                if group_id not in mods_by_id:
                    mods_by_id[group_id] = {
                        "mod_uid": mod_uid_str,
                        "source": identity.source.value,
                        "provider_mod_id": identity.provider_mod_id,
                        "title": title,
                        "author": mod_meta["author"] or "Unknown",
                        "categories": cat_name,
                        "category_id": cat_id,
                        "description": mod_meta.get("description") or "",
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
            except (ValueError, UnicodeDecodeError, OSError, InvalidArchiveError) as err:
                logger.warning("Skipping unreadable library entry %s: %s", file_path, err)
                self._record_scan_issue(file_path, str(err))
                continue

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
        *,
        staging_index: StagingIndex | None = None,
    ) -> list[dict[str, Any]]:
        """Alias for scan_local_mods."""
        return self.scan_local_mods(
            game_name, mod_uids=mod_uids, target_ids=target_ids, staging_index=staging_index
        )
