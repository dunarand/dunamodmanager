"""Read-only SQLite query engine and filesystem metric aggregator for modlist analytics."""

from __future__ import annotations

import json
import logging
import math
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from dunamodmanager.core.analytics.models import (
    CategoryStat,
    FileTypeDistribution,
    GameSummaryMetric,
    HistogramBin,
    LeaderboardEntry,
    ModlistAnalyticsReport,
    ModSourceStat,
    OutlierLeaderboards,
    StorageStats,
    Superlatives,
)
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.archive import TEMP_DOWNLOAD_SUFFIXES
from dunamodmanager.core.db.repositories.mods.local_files_repo import LocalFilesRepo
from dunamodmanager.core.i18n import translate, translate_plural
from dunamodmanager.core.models.enums import ModSourceType
from dunamodmanager.core.models.mod_identity import normalize_mod_uid
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.formatting import format_size
from dunamodmanager.core.utils.timing import timed

if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionManager

logger = logging.getLogger(__name__)


class AnalyticsCollector:
    """Performs high-performance, strictly read-only analytical queries against SQLite."""

    def __init__(self, connection_mgr: ConnectionManager) -> None:
        self.connection_mgr = connection_mgr
        self.local_files_repo = LocalFilesRepo(connection_mgr)

    def collect_game_report(self, game_id: str) -> ModlistAnalyticsReport:
        """
        Aggregate full metrics for a single game domain using indexed SQLite queries.
        Never executes write transactions.
        """
        plugin = plugin_registry.get_plugin(game_id)
        display_name = plugin.display_name if plugin else game_id
        game_domain = plugin.domain_name if plugin else game_id

        target_dir = self._resolve_staging_dir(game_domain, plugin)
        staging_dirs = [target_dir] if target_dir and target_dir.is_dir() else []
        raw_counts, manifest_counts, ext_counts = self._scan_staging_manifests(staging_dirs)
        mod_totals, mod_names, single_largest = self._scan_mod_archive_sizes([game_domain])

        categories = self._get_category_distribution(game_domain)
        if not raw_counts:
            raw_counts = self._get_raw_file_counts(game_domain, staging_path=target_dir)
        file_bins = self.calculate_adaptive_file_bins(raw_counts)
        timeline_bins = self._get_timeline_distribution(game_domain)
        storage = self._get_storage_stats(game_domain, plugin, staging_path=target_dir)
        superlatives = self._get_superlatives(
            game_domain, precomputed_largest_archive=single_largest
        )
        leaderboards = self._get_leaderboards(
            game_domain,
            staging_path=target_dir,
            precomputed_manifest_counts=manifest_counts,
            precomputed_mod_archive_sizes=(mod_totals, mod_names) if mod_totals else None,
        )
        file_types = self._get_file_type_distribution(
            game_domain,
            staging_path=target_dir,
            precomputed_ext_counts=ext_counts,
        )
        source_composition = self._get_source_composition(game_domain)
        totals = self._get_mod_totals(game_domain)

        total_mods = totals["total_mods"]
        enabled_mods = totals["enabled_mods"]
        disabled_mods = totals["disabled_mods"]

        return ModlistAnalyticsReport(
            game_domain=game_domain,
            game_display_name=display_name,
            total_mods=total_mods,
            enabled_mods=enabled_mods,
            disabled_mods=disabled_mods,
            categories=categories,
            file_bins=file_bins,
            timeline_bins=timeline_bins,
            storage=storage,
            superlatives=superlatives,
            raw_file_counts=raw_counts,
            leaderboards=leaderboards,
            file_types=file_types,
            source_composition=source_composition,
        )

    def collect_library_report(self) -> ModlistAnalyticsReport:
        """Aggregate cross-game metrics for all managed games in the library."""
        known_games = plugin_registry.get_all_plugins()
        active_plugins = [p for p in known_games if getattr(p, "is_configured", False)]
        if not active_plugins:
            active_id = config.get_active_game_id()
            if active_id:
                p = plugin_registry.get_plugin(active_id)
                active_plugins = [p] if p else []

        active_domains = [p.domain_name for p in active_plugins]

        total_mods = 0
        enabled_mods = 0
        disabled_mods = 0
        all_categories_map: dict[str, CategoryStat] = {}
        all_timeline_bins_map: dict[str, HistogramBin] = {}
        total_archive_bytes = 0
        total_archives = 0
        largest_archive = 0
        staged_bytes = 0
        dedup_saved = 0
        library_summaries: list[GameSummaryMetric] = []
        staging_dirs: list[Path] = []

        for p in active_plugins:
            gid = p.game_id
            gdomain = p.domain_name
            s_dir = self._resolve_staging_dir(gdomain, p)
            if s_dir and s_dir.is_dir():
                staging_dirs.append(s_dir)

            totals = self._get_mod_totals(gdomain)
            t_mods = totals["total_mods"]
            total_mods += t_mods
            enabled_mods += totals["enabled_mods"]
            disabled_mods += totals["disabled_mods"]

            storage = self._get_storage_stats(gdomain, p, staging_path=s_dir)
            total_archive_bytes += storage.total_archive_bytes
            total_archives += storage.total_archives
            largest_archive = max(largest_archive, storage.largest_archive_bytes)
            staged_bytes += storage.staged_bytes
            dedup_saved += storage.dedup_saved_bytes

            total_disk = storage.total_archive_bytes + storage.staged_bytes
            avg_bytes = total_disk // t_mods if t_mods > 0 else 0
            library_summaries.append(
                GameSummaryMetric(
                    game_id=gid,
                    display_name=p.display_name,
                    total_mods=t_mods,
                    enabled_mods=totals["enabled_mods"],
                    disabled_mods=totals["disabled_mods"],
                    archive_bytes=storage.total_archive_bytes,
                    staged_bytes=storage.staged_bytes,
                    total_disk_bytes=total_disk,
                    average_mod_bytes=avg_bytes,
                )
            )

            for cat in self._get_category_distribution(gdomain):
                if cat.category_name in all_categories_map:
                    existing = all_categories_map[cat.category_name]
                    all_categories_map[cat.category_name] = CategoryStat(
                        category_name=cat.category_name,
                        mod_count=existing.mod_count + cat.mod_count,
                        active_files=existing.active_files + cat.active_files,
                    )
                else:
                    all_categories_map[cat.category_name] = CategoryStat(
                        category_name=cat.category_name,
                        mod_count=cat.mod_count,
                        active_files=cat.active_files,
                    )

            for tb in self._get_timeline_distribution(gdomain):
                if tb.bin_name in all_timeline_bins_map:
                    all_timeline_bins_map[tb.bin_name].frequency += tb.frequency
                else:
                    all_timeline_bins_map[tb.bin_name] = HistogramBin(
                        bin_name=tb.bin_name,
                        sort_order=tb.sort_order,
                        frequency=tb.frequency,
                    )

        library_summaries.sort(key=lambda s: s.total_mods, reverse=True)

        # Recalculate percentage distribution
        combined_categories = list(all_categories_map.values())
        combined_categories.sort(key=lambda c: c.mod_count, reverse=True)
        if total_mods > 0:
            for c in combined_categories:
                c.percentage = round((c.mod_count / total_mods) * 100.0, 1)

        # Single-pass manifest scan across all managed games
        raw_counts, manifest_counts, ext_counts = self._scan_staging_manifests(staging_dirs)
        combined_bins = self.calculate_adaptive_file_bins(raw_counts)
        combined_timeline = [all_timeline_bins_map[k] for k in sorted(all_timeline_bins_map.keys())]

        if active_domains:
            mod_totals, mod_names, single_largest = self._scan_mod_archive_sizes(active_domains)
            superlatives = self._get_superlatives(
                active_domains, precomputed_largest_archive=single_largest
            )
            leaderboards = self._get_leaderboards(
                active_domains,
                precomputed_manifest_counts=manifest_counts,
                precomputed_mod_archive_sizes=(mod_totals, mod_names) if mod_totals else None,
                is_library_scope=True,
            )
            file_types = self._get_file_type_distribution(
                active_domains, precomputed_ext_counts=ext_counts
            )
            source_composition = self._get_source_composition(active_domains)
        else:
            superlatives = Superlatives()
            leaderboards = OutlierLeaderboards()
            file_types = []
            source_composition = []

        return ModlistAnalyticsReport(
            game_domain="all_games",
            game_display_name=translate("ui.analytics.card.library_title"),
            total_mods=total_mods,
            enabled_mods=enabled_mods,
            disabled_mods=disabled_mods,
            categories=combined_categories,
            file_bins=combined_bins,
            timeline_bins=combined_timeline,
            raw_file_counts=raw_counts,
            storage=StorageStats(
                total_archive_bytes=total_archive_bytes,
                total_archives=total_archives,
                largest_archive_bytes=largest_archive,
                staged_bytes=staged_bytes,
                dedup_saved_bytes=dedup_saved,
            ),
            superlatives=superlatives,
            library_summaries=library_summaries,
            leaderboards=leaderboards,
            file_types=file_types,
            source_composition=source_composition,
        )

    # ── Internal Query Implementations ────────────────────────────────────────

    def _get_mod_totals(self, game_domain: str) -> dict[str, int]:
        """Fetch total, enabled, and disabled distinct mod counts."""
        metrics = self.local_files_repo.get_game_loadout_metrics(game_domain)
        return {
            "total_mods": metrics["total_mods"],
            "enabled_mods": metrics["enabled_mods"],
            "disabled_mods": metrics["disabled_mods"],
        }

    def _get_category_distribution(self, game_domain: str) -> list[CategoryStat]:
        """Aggregate mods and active files per category."""
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT
                    COALESCE(gc.name, 'Uncategorized') AS category_name,
                    COUNT(DISTINCT lf.mod_uid) AS mod_count,
                    SUM(CASE WHEN lf.status = 'Enabled' THEN 1 ELSE 0 END) AS active_files
                FROM local_files lf
                LEFT JOIN mod_metadata mm
                    ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                LEFT JOIN game_categories gc
                    ON mm.game_id = gc.game_id AND mm.category_id = gc.category_id
                WHERE lf.game_id = ? AND lf.mod_uid != ''
                GROUP BY category_name
                ORDER BY mod_count DESC
            """
            cursor.execute(query, (game_domain,))
            rows = cursor.fetchall()

            total_mods = sum(r[1] for r in rows) if rows else 0
            results: list[CategoryStat] = []
            for r in rows:
                c_name, count, active = r[0], r[1], r[2] or 0
                pct = round((count / total_mods) * 100.0, 1) if total_mods > 0 else 0.0
                results.append(
                    CategoryStat(
                        category_name=c_name,
                        mod_count=count,
                        active_files=active,
                        percentage=pct,
                    )
                )
            return results

    @staticmethod
    def calculate_adaptive_file_bins(
        counts: list[int], target_bins: int | None = None
    ) -> list[HistogramBin]:
        """
        Dynamically calculate histogram bins using adaptive partition boundaries.
        Isolates single-file mods when dominant, adapts to scale, and merges zero-frequency
        intervals so no empty bins are ever rendered.
        """
        if not counts:
            return []

        counts = sorted(counts)
        n = len(counts)
        min_val = counts[0]
        max_val = counts[-1]

        if min_val == max_val:
            label = f"{min_val} file" if min_val == 1 else f"{min_val} files"
            return [HistogramBin(bin_name=label, sort_order=1, frequency=n)]

        c = Counter(counts)
        unique_vals = sorted(c.keys())

        if len(unique_vals) <= 4:
            return [
                HistogramBin(
                    bin_name=f"{val} file" if val == 1 else f"{val} files",
                    sort_order=idx,
                    frequency=c[val],
                )
                for idx, val in enumerate(unique_vals, start=1)
            ]

        # Target bins for visual density and readable column widths
        k = (
            target_bins
            if (target_bins is not None and target_bins >= 2)
            else (4 if max_val <= 30 else 5)
        )

        remaining = [x for x in counts if x > 1]
        # Isolate '1 file' as its own dedicated bin when single-file mods dominate
        if min_val == 1 and c[1] >= 0.20 * n and remaining:
            rem_min = remaining[0]
            rem_max = remaining[-1]
            rem_k = max(2, k - 1)
            if rem_max / rem_min >= 8:
                log_min = math.log10(rem_min)
                log_max = math.log10(rem_max)
                step = (log_max - log_min) / rem_k
                edges = [1, rem_min]
                for i in range(1, rem_k):
                    edges.append(int(round(10 ** (log_min + i * step))))
                edges.append(rem_max)
            else:
                step = (rem_max - rem_min) / rem_k
                edges = [1] + [int(round(rem_min + i * step)) for i in range(rem_k + 1)]
        else:
            if max_val / max(1, min_val) >= 8 and max_val > 15:
                log_min = math.log10(max(1, min_val))
                log_max = math.log10(max_val)
                step = (log_max - log_min) / k
                edges = [min_val]
                for i in range(1, k):
                    edges.append(int(round(10 ** (log_min + i * step))))
                edges.append(max_val)
            else:
                step = (max_val - min_val) / k
                edges = [int(round(min_val + i * step)) for i in range(k + 1)]

        # Eliminate duplicate boundary edges to maintain strictly increasing partitions
        clean_edges = [edges[0]]
        for e in edges[1:]:
            if e > clean_edges[-1]:
                clean_edges.append(e)

        raw_bins: list[list[int]] = []
        for idx in range(len(clean_edges) - 1):
            low = clean_edges[idx]
            high = clean_edges[idx + 1]
            if idx > 0 and low <= clean_edges[idx - 1]:
                low = clean_edges[idx - 1] + 1

            if idx == len(clean_edges) - 2:
                freq = sum(1 for v in counts if low <= v <= high)
            else:
                freq = sum(1 for v in counts if low <= v < high)
                high = high - 1

            if low <= high:
                raw_bins.append([low, high, freq])

        # Merge empty bins into adjacent populated bins so no 0-frequency bin is displayed
        merged: list[list[int]] = []
        for low, high, freq in raw_bins:
            if freq == 0 and merged:
                merged[-1][1] = high
            else:
                merged.append([low, high, freq])

        if merged and merged[0][2] == 0 and len(merged) > 1:
            merged[1][0] = merged[0][0]
            merged.pop(0)

        final_bins: list[HistogramBin] = []
        for idx, (low, high, freq) in enumerate(merged, start=1):
            if low == high:
                lbl = f"{low} file" if low == 1 else f"{low} files"
            else:
                lbl = f"{low}-{high} files"
            final_bins.append(HistogramBin(bin_name=lbl, sort_order=idx, frequency=freq))

        return final_bins

    @staticmethod
    def _resolve_staging_dir(game_domain: str, plugin: object | None = None) -> Path | None:
        """Resolve staging directory path for a game domain."""
        configured_dir = config.get_game_staging_dir(game_domain, create=False)
        if configured_dir:
            return Path(configured_dir)
        if plugin:
            s_folder = getattr(plugin, "staging_folder", None)
            if s_folder:
                return Path(s_folder)
        return None

    @staticmethod
    @timed("fs")
    def _scan_staging_manifests(
        staging_dirs: list[Path],
    ) -> tuple[list[int], list[tuple[str, str, int, str]], Counter[str]]:
        """
        Scan staging manifests across target directories in a single pass.
        Returns:
            (raw_counts, manifest_counts, ext_counts)
        """
        raw_counts: list[int] = []
        manifest_counts: list[tuple[str, str, int, str]] = []
        ext_counts: Counter[str] = Counter()

        for target_dir in staging_dirs:
            if not (target_dir and target_dir.is_dir()):
                continue
            try:
                for manifest_path in target_dir.glob("*/.dmm_manifest.json"):
                    try:
                        data = json.loads(manifest_path.read_text(encoding="utf-8"))
                        deployed = data.get("deployed_files", [])
                        n_deployed = len(deployed)
                        if n_deployed > 0:
                            raw_counts.append(n_deployed)
                            folder_title = manifest_path.parent.name
                            mid = normalize_mod_uid(data["mod_uid"])
                            manifest_counts.append((mid, folder_title, n_deployed, target_dir.name))
                            for rec in deployed:
                                rel_p = rec.get("rel_path") or rec.get("source_rel_path") or ""
                                if rel_p:
                                    suffix = Path(rel_p).suffix.lower()
                                    ext_label = suffix if suffix else "(no ext)"
                                    ext_counts[ext_label] += 1
                    except Exception as e:
                        logger.debug("Failed reading manifest %s: %s", manifest_path, e)
                        continue
            except Exception as e:
                logger.debug("Failed scanning staging manifests in %s: %s", target_dir, e)

        return raw_counts, manifest_counts, ext_counts

    @timed("fs")
    def _scan_mod_archive_sizes(
        self,
        game_domains: list[str],
    ) -> tuple[dict[tuple[str, str], int], dict[tuple[str, str], str], tuple[str, int] | None]:
        """
        Scan download directory archives mapped to local_files.
        Returns:
            (mod_totals, mod_names, single_largest_archive)
            where:
                mod_totals: {(game_id, mod_uid): total_bytes}
                mod_names: {(game_id, mod_uid): display_name}
                single_largest_archive: (mod_name, bytes) or None
        """
        mod_totals: dict[tuple[str, str], int] = defaultdict(int)
        mod_names: dict[tuple[str, str], str] = {}
        single_largest_name: str | None = None
        single_largest_bytes: int = 0
        disk_files_found = False

        if not game_domains:
            return {}, {}, None

        placeholders = ",".join(["?"] * len(game_domains))
        rows: list[tuple[str, str, str, str]] = []
        try:
            with self.connection_mgr.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    f"""
                    SELECT lf.game_id, lf.mod_uid, lf.file_name,
                           COALESCE(mm.name, lf.file_name, lf.mod_uid) AS mod_name
                    FROM local_files lf
                    LEFT JOIN mod_metadata mm ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                    WHERE lf.game_id IN ({placeholders}) AND lf.mod_uid != ''
                    """,
                    game_domains,
                )
                rows = cursor.fetchall()
        except Exception as e:
            logger.debug("Failed querying local_files for archive sizes: %s", e)
            return {}, {}, None

        if not rows:
            return {}, {}, None

        rows_by_game: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        for gid, mid, fname, mname in rows:
            rows_by_game[str(gid)].append((str(mid), str(fname), str(mname)))

        for gid, files in rows_by_game.items():
            dl_dir_str = config.get_game_download_dir(gid, create=False)
            dl_dir = Path(dl_dir_str) if dl_dir_str else None
            if not (dl_dir and dl_dir.is_dir()):
                continue

            for mid, fname, mname in files:
                key = (gid, mid)
                if key not in mod_names or (mod_names[key] == mid and mname != mid):
                    mod_names[key] = mname

                if fname.lower().endswith(TEMP_DOWNLOAD_SUFFIXES):
                    continue

                fpath = dl_dir / fname
                try:
                    st = fpath.stat()
                    size = st.st_size
                    if size > 0:
                        disk_files_found = True
                        mod_totals[key] += size
                        if size > single_largest_bytes:
                            single_largest_bytes = size
                            single_largest_name = mname
                except OSError as e:
                    logger.debug("Failed stating archive file %s: %s", fpath, e)
                    continue

        if not disk_files_found:
            return {}, {}, None

        single_largest = (
            (single_largest_name, single_largest_bytes)
            if single_largest_name and single_largest_bytes > 0
            else None
        )
        return mod_totals, mod_names, single_largest

    def _get_raw_file_counts(
        self,
        game_domain: str,
        staging_path: Path | None = None,
        precomputed_counts: list[int] | None = None,
    ) -> list[int]:
        """
        Extract deployed file counts per mod.
        Prioritizes actual extracted file counts from staging deployment manifests
        (.dmm_manifest.json) when available, falling back to local_files package archive counts.
        """
        if precomputed_counts is not None and len(precomputed_counts) > 0:
            return list(precomputed_counts)

        counts: list[int] = []
        target_dir = staging_path
        if target_dir is None:
            target_dir = self._resolve_staging_dir(game_domain)

        if target_dir and target_dir.is_dir():
            raw_c, _, _ = self._scan_staging_manifests([target_dir])
            counts = raw_c

        # Fall back to local_files when staging manifests are absent on disk
        if not counts:
            with self.connection_mgr.get_connection() as conn:
                cursor = conn.cursor()
                query = """
                    SELECT COUNT(*) AS file_count
                    FROM local_files
                    WHERE game_id = ? AND mod_uid != ''
                    GROUP BY mod_uid
                """
                cursor.execute(query, (game_domain,))
                counts = [row[0] for row in cursor.fetchall() if row[0] is not None]

        return counts

    def _get_timeline_distribution(self, game_domain: str) -> list[HistogramBin]:
        """Bin mods by upload/update year for release timeline histogram."""
        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT
                    strftime('%Y', datetime(updated_timestamp, 'unixepoch')) AS yr,
                    COUNT(*) AS frequency
                FROM mod_metadata
                WHERE game_id = ? AND updated_timestamp > 0
                GROUP BY yr
                ORDER BY yr ASC
            """
            cursor.execute(query, (game_domain,))
            rows = cursor.fetchall()
            return [
                HistogramBin(
                    bin_name=str(r[0]),
                    sort_order=int(r[0]) if str(r[0]).isdigit() else idx,
                    frequency=r[1],
                )
                for idx, r in enumerate(rows)
            ]

    def _get_storage_stats(
        self,
        game_domain: str,
        plugin: object | None,
        staging_path: Path | None = None,
    ) -> StorageStats:
        """Calculate archive space, staged directory size, and deduplication efficiency."""
        # Measure download folder for total archive footprint on disk
        dl_dir_str = config.get_game_download_dir(game_domain, create=False)
        dl_dir = Path(dl_dir_str) if dl_dir_str else None
        disk_archive_bytes = 0
        disk_archive_count = 0
        disk_largest_archive = 0

        if dl_dir and dl_dir.is_dir():
            try:
                with os.scandir(dl_dir) as it:
                    for entry in it:
                        try:
                            if entry.is_file(follow_symlinks=False):
                                name_lower = entry.name.lower()
                                if not name_lower.endswith(TEMP_DOWNLOAD_SUFFIXES):
                                    st = entry.stat(follow_symlinks=False)
                                    disk_archive_bytes += st.st_size
                                    disk_archive_count += 1
                                    if st.st_size > disk_largest_archive:
                                        disk_largest_archive = st.st_size
                        except OSError as e:
                            logger.debug("Failed reading download entry %s: %s", entry.path, e)
                            continue
            except OSError as e:
                logger.debug("Failed scanning downloads folder for %s: %s", game_domain, e)

        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()
            query = """
                SELECT
                    COALESCE(SUM(file_size), 0) AS total_archive_bytes,
                    COUNT(*) AS total_archives,
                    COALESCE(MAX(file_size), 0) AS largest_archive_bytes
                FROM downloaded_archives
                WHERE game_id = ?
            """
            cursor.execute(query, (game_domain,))
            row = cursor.fetchone()
            db_archive_bytes = row[0] if row else 0
            db_archive_count = row[1] if row else 0
            db_largest_archive = row[2] if row else 0

        if disk_archive_count > 0:
            archive_bytes = disk_archive_bytes
            archive_count = disk_archive_count
            largest_archive = disk_largest_archive
        else:
            archive_bytes = db_archive_bytes
            archive_count = db_archive_count
            largest_archive = db_largest_archive

        # Calculate actual staged bytes and hardlink deduplication savings
        staged_bytes = 0
        dedup_saved = 0
        target_dir = staging_path
        if target_dir is None:
            target_dir = self._resolve_staging_dir(game_domain, plugin)

        if target_dir and target_dir.is_dir():
            try:
                seen_inodes: set[tuple[int, int]] = set()
                stack: list[Path] = [target_dir]
                while stack:
                    curr = stack.pop()
                    try:
                        with os.scandir(curr) as it:
                            for entry in it:
                                try:
                                    if entry.is_file(follow_symlinks=False):
                                        st = entry.stat(follow_symlinks=False)
                                        inode = (st.st_dev, st.st_ino)
                                        if inode not in seen_inodes:
                                            seen_inodes.add(inode)
                                            staged_bytes += st.st_size
                                            if st.st_nlink > 1:
                                                dedup_saved += st.st_size
                                    elif entry.is_dir(follow_symlinks=False):
                                        stack.append(Path(entry.path))
                                except OSError as e:
                                    logger.debug("Failed stating entry %s: %s", entry.path, e)
                                    continue
                    except OSError as e:
                        logger.debug("Failed scanning directory %s: %s", curr, e)
                        continue
            except Exception as e:
                logger.debug("Failed computing staging directory size for %s: %s", game_domain, e)

        return StorageStats(
            total_archive_bytes=archive_bytes,
            total_archives=archive_count,
            largest_archive_bytes=largest_archive,
            staged_bytes=staged_bytes,
            dedup_saved_bytes=dedup_saved,
        )

    def _get_superlatives(
        self,
        game_domain: str | list[str],
        precomputed_largest_archive: tuple[str, int] | None = None,
    ) -> Superlatives:
        """Find superlative outliers (keystone mod, veteran mod, top creator)."""
        game_domains = [game_domain] if isinstance(game_domain, str) else list(game_domain)
        if not game_domains:
            return Superlatives()
        placeholders = ",".join(["?"] * len(game_domains))

        keystone_id = None
        keystone_name = None
        keystone_count = 0

        veteran_id = None
        veteran_name = None
        veteran_ts = 0

        top_creator = None
        top_creator_count = 0

        # 4. Disk Devourer (Largest mod archive on disk)
        largest_mod_name = None
        largest_mod_bytes = 0
        if precomputed_largest_archive is not None:
            largest_mod_name, largest_mod_bytes = precomputed_largest_archive
        else:
            _, _, single_largest = self._scan_mod_archive_sizes(game_domains)
            if single_largest:
                largest_mod_name, largest_mod_bytes = single_largest

        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()

            # 1. Keystone Mod (highest in-degree dependents)
            try:
                k_query = (
                    "SELECT mr.req_mod_uid, "
                    "COALESCE(mm.name, mr.req_mod_name, mr.req_mod_uid) AS mod_name, "
                    "COUNT(DISTINCT mr.mod_uid) AS dependent_count "
                    "FROM mod_requirements mr "
                    "LEFT JOIN mod_metadata mm "
                    "ON mr.game_id = mm.game_id AND mr.req_mod_uid = mm.mod_uid "
                    f"WHERE mr.game_id IN ({placeholders}) "
                    "AND mr.is_external = 0 AND mr.req_mod_uid != '' "
                    "GROUP BY mr.game_id, mr.req_mod_uid "
                    "ORDER BY dependent_count DESC "
                    "LIMIT 1"
                )
                cursor.execute(k_query, game_domains)
                k_row = cursor.fetchone()
                if k_row:
                    keystone_id, keystone_name, keystone_count = k_row[0], k_row[1], k_row[2]
            except Exception as e:
                logger.debug("Keystone superlative query error: %s", e)

            # 2. Veteran Mod (earliest upload / update timestamp)
            try:
                v_query = f"""
                    SELECT mod_uid, COALESCE(name, mod_uid), updated_timestamp
                    FROM mod_metadata
                    WHERE game_id IN ({placeholders}) AND updated_timestamp > 0
                    ORDER BY updated_timestamp ASC
                    LIMIT 1
                """
                cursor.execute(v_query, game_domains)
                v_row = cursor.fetchone()
                if v_row:
                    veteran_id, veteran_name, veteran_ts = v_row[0], v_row[1], v_row[2]
            except Exception as e:
                logger.debug("Veteran superlative query error: %s", e)

            # 3. Top Creator (author with highest mod count)
            try:
                c_query = f"""
                    SELECT author, COUNT(*) AS count
                    FROM mod_metadata
                    WHERE game_id IN ({placeholders}) AND author != '' AND author IS NOT NULL
                    GROUP BY author
                    ORDER BY count DESC
                    LIMIT 1
                """
                cursor.execute(c_query, game_domains)
                c_row = cursor.fetchone()
                if c_row:
                    top_creator, top_creator_count = c_row[0], c_row[1]
            except Exception as e:
                logger.debug("Top creator superlative query error: %s", e)

            # 4.b Fall back to downloaded_archives metadata when archives are absent on disk
            if not largest_mod_name:
                try:
                    d_query = f"""
                        SELECT COALESCE(mm.name, da.file_name), da.file_size
                        FROM downloaded_archives da
                        LEFT JOIN mod_metadata mm
                        ON da.game_id = mm.game_id AND da.mod_uid = mm.mod_uid
                        WHERE da.game_id IN ({placeholders})
                        ORDER BY da.file_size DESC
                        LIMIT 1
                    """
                    cursor.execute(d_query, game_domains)
                    d_row = cursor.fetchone()
                    if d_row:
                        largest_mod_name, largest_mod_bytes = d_row[0], d_row[1] or 0
                except Exception as e:
                    logger.debug("Disk devourer query error: %s", e)

        return Superlatives(
            keystone_mod_uid=keystone_id,
            keystone_mod_name=keystone_name,
            keystone_dependent_count=keystone_count,
            veteran_mod_uid=veteran_id,
            veteran_mod_name=veteran_name,
            veteran_updated_timestamp=veteran_ts,
            top_creator_name=top_creator,
            top_creator_mod_count=top_creator_count,
            largest_mod_name=largest_mod_name,
            largest_mod_bytes=largest_mod_bytes,
        )

    def _get_leaderboards(
        self,
        game_domain: str | list[str],
        staging_path: Path | None = None,
        precomputed_manifest_counts: list[tuple[str, str, int]]
        | list[tuple[str, str, int, str]]
        | None = None,
        precomputed_mod_archive_sizes: tuple[dict[tuple[str, str], int], dict[tuple[str, str], str]]
        | None = None,
        is_library_scope: bool = False,
    ) -> OutlierLeaderboards:
        """Query top 10 outlier rankings across deep metrics."""
        game_domains = [game_domain] if isinstance(game_domain, str) else list(game_domain)
        if not game_domains:
            return OutlierLeaderboards()
        placeholders = ",".join(["?"] * len(game_domains))

        is_library = is_library_scope or len(game_domains) > 1
        game_display_map: dict[str, str] = {}
        if is_library:
            for p in plugin_registry.get_all_plugins():
                disp = (
                    getattr(p, "display_name", None) or getattr(p, "domain_name", None) or p.game_id
                )
                game_display_map[p.domain_name] = disp
                game_display_map[p.game_id] = disp

        top_disk: list[LeaderboardEntry] = []
        top_deployed: list[LeaderboardEntry] = []
        top_deps: list[LeaderboardEntry] = []
        top_depended: list[LeaderboardEntry] = []
        top_creators: list[LeaderboardEntry] = []
        oldest_mods: list[LeaderboardEntry] = []

        # 1. Highest Disk Footprint (sum of mod archive bytes on disk)
        if precomputed_mod_archive_sizes is not None:
            mod_totals, mod_names = precomputed_mod_archive_sizes
        else:
            mod_totals, mod_names, _ = self._scan_mod_archive_sizes(game_domains)

        if mod_totals:
            sorted_mods = sorted(mod_totals.items(), key=lambda x: x[1], reverse=True)[:10]
            for rank, ((_gid, mid), val) in enumerate(sorted_mods, start=1):
                mname = mod_names.get((_gid, mid), mid)
                gname = game_display_map.get(_gid, _gid) if is_library else None
                top_disk.append(
                    LeaderboardEntry(
                        rank=rank,
                        mod_uid=mid,
                        mod_name=mname,
                        metric_value=val,
                        formatted_value=format_size(val),
                        game_name=gname,
                    )
                )

        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()

            # 1.b Fall back to downloaded_archives metadata when archives are absent on disk
            if not top_disk:
                try:
                    disk_query = f"""
                        SELECT da.game_id, da.mod_uid,
                               COALESCE(mm.name, da.file_name, da.mod_uid) AS mod_name,
                               SUM(da.file_size) AS total_size
                        FROM downloaded_archives da
                        LEFT JOIN mod_metadata mm
                        ON da.game_id = mm.game_id AND da.mod_uid = mm.mod_uid
                        WHERE da.game_id IN ({placeholders})
                        GROUP BY da.game_id, da.mod_uid
                        ORDER BY total_size DESC
                        LIMIT 10
                    """
                    cursor.execute(disk_query, game_domains)
                    for rank, row in enumerate(cursor.fetchall(), start=1):
                        gid = str(row[0])
                        mid = str(row[1])
                        mname = str(row[2])
                        val = int(row[3] or 0)
                        gname = game_display_map.get(gid, gid) if is_library else None
                        top_disk.append(
                            LeaderboardEntry(
                                rank=rank,
                                mod_uid=mid,
                                mod_name=mname,
                                metric_value=val,
                                formatted_value=format_size(val),
                                game_name=gname,
                            )
                        )
                except Exception as e:
                    logger.debug("Leaderboard disk query error: %s", e)

            # 2. Highest Dependency Count (Out-Degree: prerequisites needed)
            try:
                dep_query = f"""
                    SELECT mr.game_id, mr.mod_uid, COALESCE(mm.name, mr.mod_uid) AS mod_name,
                           COUNT(*) AS req_count
                    FROM mod_requirements mr
                    LEFT JOIN mod_metadata mm
                    ON mr.game_id = mm.game_id AND mr.mod_uid = mm.mod_uid
                    WHERE mr.game_id IN ({placeholders}) AND mr.req_mod_uid != ''
                    GROUP BY mr.game_id, mr.mod_uid
                    ORDER BY req_count DESC
                    LIMIT 10
                """
                cursor.execute(dep_query, game_domains)
                for rank, row in enumerate(cursor.fetchall(), start=1):
                    gid = str(row[0])
                    mid = str(row[1])
                    mname = str(row[2])
                    val = int(row[3] or 0)
                    gname = game_display_map.get(gid, gid) if is_library else None
                    top_deps.append(
                        LeaderboardEntry(
                            rank=rank,
                            mod_uid=mid,
                            mod_name=mname,
                            metric_value=val,
                            formatted_value=translate(
                                "ui.analytics.leaderboard.dependencies_format", count=val
                            ),
                            game_name=gname,
                        )
                    )
            except Exception as e:
                logger.debug("Leaderboard dependencies query error: %s", e)

            # 3. Most Depended Upon (In-Degree: keystones other mods depend upon)
            try:
                depended_query = f"""
                    SELECT mr.game_id, mr.req_mod_uid,
                           COALESCE(mm.name, mr.req_mod_name, mr.req_mod_uid) AS mod_name,
                           COUNT(DISTINCT mr.mod_uid) AS in_degree
                    FROM mod_requirements mr
                    LEFT JOIN mod_metadata mm
                    ON mr.game_id = mm.game_id AND mr.req_mod_uid = mm.mod_uid
                    WHERE mr.game_id IN ({placeholders})
                    AND mr.is_external = 0 AND mr.req_mod_uid != ''
                    GROUP BY mr.game_id, mr.req_mod_uid
                    ORDER BY in_degree DESC
                    LIMIT 10
                """
                cursor.execute(depended_query, game_domains)
                for rank, row in enumerate(cursor.fetchall(), start=1):
                    gid = str(row[0])
                    mid = str(row[1])
                    mname = str(row[2])
                    val = int(row[3] or 0)
                    gname = game_display_map.get(gid, gid) if is_library else None
                    top_depended.append(
                        LeaderboardEntry(
                            rank=rank,
                            mod_uid=mid,
                            mod_name=mname,
                            metric_value=val,
                            formatted_value=translate(
                                "ui.analytics.leaderboard.dependents_format", count=val
                            ),
                            game_name=gname,
                        )
                    )
            except Exception as e:
                logger.debug("Leaderboard depended upon query error: %s", e)

            # 3.b Top Mod Creators (authors by mod count)
            try:
                creators_query = f"""
                    SELECT author, COUNT(*) AS mod_count
                    FROM mod_metadata
                    WHERE game_id IN ({placeholders})
                    AND author IS NOT NULL AND TRIM(author) != ''
                    GROUP BY author
                    ORDER BY mod_count DESC, author ASC
                    LIMIT 10
                """
                cursor.execute(creators_query, game_domains)
                for rank, row in enumerate(cursor.fetchall(), start=1):
                    author_name = str(row[0]).strip()
                    val = int(row[1] or 0)
                    top_creators.append(
                        LeaderboardEntry(
                            rank=rank,
                            mod_uid=author_name,
                            mod_name=author_name,
                            metric_value=val,
                            formatted_value=translate_plural(
                                "ui.analytics.leaderboard.creator_mods_format", val
                            ),
                        )
                    )
            except Exception as e:
                logger.debug("Leaderboard top creators query error: %s", e)

            # 3.c Oldest / Veteran Mods (earliest recorded update timestamp)
            try:
                oldest_query = f"""
                    SELECT game_id, mod_uid, COALESCE(name, mod_uid) AS mod_name,
                           updated_timestamp
                    FROM mod_metadata
                    WHERE game_id IN ({placeholders}) AND updated_timestamp > 0
                    ORDER BY updated_timestamp ASC
                    LIMIT 10
                """
                cursor.execute(oldest_query, game_domains)
                for rank, row in enumerate(cursor.fetchall(), start=1):
                    gid = str(row[0])
                    mid = str(row[1])
                    mname = str(row[2])
                    ts = int(row[3] or 0)
                    gname = game_display_map.get(gid, gid) if is_library else None
                    date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %Y")
                    oldest_mods.append(
                        LeaderboardEntry(
                            rank=rank,
                            mod_uid=mid,
                            mod_name=mname,
                            metric_value=ts,
                            formatted_value=date_str,
                            game_name=gname,
                        )
                    )
            except Exception as e:
                logger.debug("Leaderboard oldest mods query error: %s", e)

        # 4. Highest Deployed File Count (extracted files in staging manifest)
        if precomputed_manifest_counts is not None:
            manifest_counts = list(precomputed_manifest_counts)
        else:
            staging_dirs: list[Path] = []
            if staging_path is not None:
                staging_dirs.append(staging_path)
            else:
                for gid in game_domains:
                    s_dir = self._resolve_staging_dir(gid)
                    if s_dir:
                        staging_dirs.append(s_dir)
            _, manifest_counts, _ = self._scan_staging_manifests(staging_dirs)

        if manifest_counts:
            # Resolve actual mod metadata names from DB if possible
            mod_uids = {m[0] for m in manifest_counts if m[0]}
            name_map: dict[str, str] = {}
            if mod_uids:
                mid_placeholders = ",".join(["?"] * len(mod_uids))
                with self.connection_mgr.get_connection() as conn:
                    cursor = conn.cursor()
                    q = (
                        f"SELECT mod_uid, name FROM mod_metadata "
                        f"WHERE game_id IN ({placeholders}) AND mod_uid IN ({mid_placeholders})"
                    )
                    try:
                        cursor.execute(q, [*game_domains, *list(mod_uids)])
                        name_map = {str(r[0]): str(r[1]) for r in cursor.fetchall() if r[1]}
                    except Exception as e:
                        logger.debug("Leaderboard name resolution error: %s", e)

            manifest_counts.sort(key=lambda x: x[2], reverse=True)
            for rank, item in enumerate(manifest_counts[:10], start=1):
                mid = item[0]
                folder_title = item[1]
                count = item[2]
                gid = item[3] if len(item) > 3 else (game_domains[0] if game_domains else "")
                display_name = name_map.get(mid, folder_title)
                gname = game_display_map.get(gid, gid) if is_library else None
                top_deployed.append(
                    LeaderboardEntry(
                        rank=rank,
                        mod_uid=mid,
                        mod_name=display_name,
                        metric_value=count,
                        formatted_value=translate(
                            "ui.analytics.leaderboard.deployed_files_format", count=count
                        ),
                        game_name=gname,
                    )
                )
        else:
            # Fallback to local_files table
            try:
                with self.connection_mgr.get_connection() as conn:
                    cursor = conn.cursor()
                    lf_query = f"""
                        SELECT lf.game_id, lf.mod_uid,
                               COALESCE(mm.name, lf.mod_uid) AS mod_name,
                               COUNT(*) AS file_count
                        FROM local_files lf
                        LEFT JOIN mod_metadata mm
                        ON lf.game_id = mm.game_id AND lf.mod_uid = mm.mod_uid
                        WHERE lf.game_id IN ({placeholders}) AND lf.mod_uid != ''
                        GROUP BY lf.game_id, lf.mod_uid
                        ORDER BY file_count DESC
                        LIMIT 10
                    """
                    cursor.execute(lf_query, game_domains)
                    for rank, row in enumerate(cursor.fetchall(), start=1):
                        gid = str(row[0])
                        mid = str(row[1])
                        mname = str(row[2])
                        val = int(row[3] or 0)
                        gname = game_display_map.get(gid, gid) if is_library else None
                        top_deployed.append(
                            LeaderboardEntry(
                                rank=rank,
                                mod_uid=mid,
                                mod_name=mname,
                                metric_value=val,
                                formatted_value=translate(
                                    "ui.analytics.leaderboard.deployed_files_format", count=val
                                ),
                                game_name=gname,
                            )
                        )
            except Exception as e:
                logger.debug("Leaderboard local files fallback query error: %s", e)

        return OutlierLeaderboards(
            top_disk_footprint=top_disk,
            top_deployed_files=top_deployed,
            top_dependencies=top_deps,
            top_depended_upon=top_depended,
            top_creators=top_creators,
            oldest_mods=oldest_mods,
        )

    def _get_file_type_distribution(
        self,
        game_domain: str | list[str],
        staging_path: Path | None = None,
        precomputed_ext_counts: Counter[str] | None = None,
    ) -> list[FileTypeDistribution]:
        """Aggregate breakdown of deployed files by file extension/type."""
        game_domains = [game_domain] if isinstance(game_domain, str) else list(game_domain)
        if not game_domains:
            return []
        placeholders = ",".join(["?"] * len(game_domains))

        if precomputed_ext_counts is not None:
            ext_counts = Counter(precomputed_ext_counts)
        else:
            staging_dirs: list[Path] = []
            if staging_path is not None:
                staging_dirs.append(staging_path)
            else:
                for gid in game_domains:
                    s_dir = self._resolve_staging_dir(gid)
                    if s_dir:
                        staging_dirs.append(s_dir)

            _, _, ext_counts = self._scan_staging_manifests(staging_dirs)

        # 2. Fallback to local_files table if no manifest files were found
        if not ext_counts:
            try:
                with self.connection_mgr.get_connection() as conn:
                    cursor = conn.cursor()
                    q = (
                        f"SELECT file_name FROM local_files "
                        f"WHERE game_id IN ({placeholders}) AND file_name IS NOT NULL"
                    )
                    cursor.execute(q, game_domains)
                    for row in cursor.fetchall():
                        fname = str(row[0])
                        suffix = Path(fname).suffix.lower()
                        ext_label = suffix if suffix else "(no ext)"
                        ext_counts[ext_label] += 1
            except Exception as e:
                logger.debug("Local files fallback error for file types: %s", e)

        total_files = sum(ext_counts.values())
        if total_files == 0:
            return []

        sorted_exts = ext_counts.most_common()
        top_exts = sorted_exts[:7]
        other_count = sum(c for _, c in sorted_exts[7:])

        result: list[FileTypeDistribution] = []
        for ext, count in top_exts:
            pct = round((count / total_files) * 100.0, 1)
            result.append(FileTypeDistribution(extension=ext, file_count=count, percentage=pct))

        if other_count > 0:
            pct = round((other_count / total_files) * 100.0, 1)
            result.append(
                FileTypeDistribution(
                    extension=translate("ui.analytics.tech.file_type_other"),
                    file_count=other_count,
                    percentage=pct,
                )
            )

        return result

    def _get_source_composition(self, game_domain: str | list[str]) -> list[ModSourceStat]:
        """
        Calculate installed mod distribution across origin sources (Nexus, GitHub, Offsite/Local).
        """
        game_domains = [game_domain] if isinstance(game_domain, str) else list(game_domain)
        if not game_domains:
            return []
        placeholders = ",".join(["?"] * len(game_domains))

        nexus_count = 0
        github_count = 0
        thunderstore_count = 0
        offsite_count = 0

        with self.connection_mgr.get_connection() as conn:
            cursor = conn.cursor()
            query = f"""
                SELECT DISTINCT lf.mod_uid, mi.source
                FROM local_files lf
                JOIN mod_identities mi ON mi.mod_uid = lf.mod_uid AND mi.game_domain = lf.game_id
                WHERE lf.game_id IN ({placeholders}) AND lf.mod_uid != ''
            """
            try:
                cursor.execute(query, game_domains)
                rows = cursor.fetchall()
                for r in rows:
                    st = ModSourceType(r[1])
                    if st == ModSourceType.NEXUS:
                        nexus_count += 1
                    elif st == ModSourceType.GITHUB:
                        github_count += 1
                    elif st == ModSourceType.THUNDERSTORE:
                        thunderstore_count += 1
                    else:
                        offsite_count += 1
            except Exception as e:
                logger.debug("Source composition query error: %s", e)

        total = nexus_count + github_count + thunderstore_count + offsite_count
        pct_nexus = round((nexus_count / total) * 100.0, 1) if total > 0 else 0.0
        pct_github = round((github_count / total) * 100.0, 1) if total > 0 else 0.0
        pct_ts = round((thunderstore_count / total) * 100.0, 1) if total > 0 else 0.0
        pct_offsite = round((offsite_count / total) * 100.0, 1) if total > 0 else 0.0

        return [
            ModSourceStat(
                source_type=ModSourceType.NEXUS,
                display_name=translate("ui.analytics.source.nexus"),
                mod_count=nexus_count,
                percentage=pct_nexus,
            ),
            ModSourceStat(
                source_type=ModSourceType.THUNDERSTORE,
                display_name=translate("ui.analytics.source.thunderstore"),
                mod_count=thunderstore_count,
                percentage=pct_ts,
            ),
            ModSourceStat(
                source_type=ModSourceType.GITHUB,
                display_name=translate("ui.analytics.source.github"),
                mod_count=github_count,
                percentage=pct_github,
            ),
            ModSourceStat(
                source_type=ModSourceType.OFFSITE,
                display_name=translate("ui.analytics.source.offsite"),
                mod_count=offsite_count,
                percentage=pct_offsite,
            ),
        ]
