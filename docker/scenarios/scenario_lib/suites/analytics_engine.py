"""Duna Mod Manager — Modlist Analytics Engine Benchmark Suite.

Executes performance benchmarks across core analytics aggregation:
- Staging Manifest Scanning & Extension Extraction
- Category & Mod Distribution Aggregation
- Outlier Leaderboards & Superlatives Resolution
- Adaptive Histogram & Timeline Generation
- End-to-End Game Report Aggregation
"""

from __future__ import annotations

import logging
import time
from typing import Any

from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment
from docker.scenarios.scenario_lib.benchmark_results import (
    describe_workload,
    measure_environment,
    operation_throughput,
)
from docker.scenarios.scenario_lib.stress_generator import generate_stress_catalog
from dunamodmanager.core.analytics.collector import AnalyticsCollector
from dunamodmanager.core.config import config
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.utils.timing import SubsystemMeasurement

logger = logging.getLogger(__name__)


def run_analytics_benchmark(
    count: int = 100,
    game_id: str | None = None,
    extract_mode: str = "mock",
) -> dict[str, dict[str, Any]]:
    """Execute analytical aggregation benchmarks and return standardized metrics."""
    metrics: dict[str, dict[str, Any]] = {}
    lifecycle_timing = {}
    setup_started = time.perf_counter()

    target_game = game_id or "benchgame"

    with measure_environment(benchmark_environment(game_id=target_game), lifecycle_timing) as env:
        # Validate that the requested game matches the environment plugin
        plugin = plugin_registry.find_plugin(target_game)
        if plugin is None:
            raise ValueError(f"Game '{target_game}' is not registered in plugin registry")
        game_domain = plugin.domain_name

        # 1. Populate Game Categories using production repository API
        categories = [
            {"category_id": 1, "name": "Core Frameworks"},
            {"category_id": 2, "name": "Equipment & Outfits"},
            {"category_id": 3, "name": "Gameplay Scripts"},
            {"category_id": 4, "name": "Textures & Overhauls"},
            {"category_id": 5, "name": "Configurable Packages"},
        ]
        env.db.save_categories(game_domain, categories)

        # 2. Generate Synthetic Stress Catalog & prepare real staging/archives
        catalog = generate_stress_catalog(count=count, game_domain=game_domain, seed=1337)
        env.prepare(count=count, extract_mode=extract_mode, catalog=catalog)
        env.stage()
        env.enable()
        test_mods = catalog.mods[:count]

        # 3. Enrich metadata with category distribution, timestamps, and realistic status diversity
        with env.db.get_connection() as conn:
            for idx, (uid, _title, _file_name) in enumerate(env.items):
                cat_id = (idx % len(categories)) + 1
                updated_ts = 1600000000 + (idx * 86400 * 30)
                conn.execute(
                    "UPDATE mod_metadata SET category_id = ?, updated_timestamp = ? "
                    "WHERE game_id = ? AND mod_uid = ?",
                    (cat_id, updated_ts, game_domain, uid),
                )
                # 10% disabled for realistic status partitioning
                if idx % 10 == 0:
                    conn.execute(
                        "UPDATE local_files SET status = ? WHERE game_id = ? AND mod_uid = ?",
                        ("Disabled", game_domain, uid),
                    )

        collector = AnalyticsCollector(env.db.conn_mgr)
        staging_game_dir = config.staging_root / game_domain

        # Time individual report steps before measuring the complete report separately.
        # -------------------------------------------------------------
        # Benchmark 1: Staging Manifest Scanning & File-Type Parsing
        # -------------------------------------------------------------
        fixture_setup_wall_s = time.perf_counter() - setup_started
        with SubsystemMeasurement() as resources_t_scan:
            t0_scan = time.perf_counter()
            _raw_c, _man_c, ext_c = collector._scan_staging_manifests([staging_game_dir])
            t_scan = time.perf_counter() - t0_scan

        if len(ext_c) == 0:
            raise RuntimeError(f"Nonvacuous check failed: no file types scanned for {game_domain}")

        metrics["Analytics Manifest Scan"] = {
            "count": len(test_mods),
            "unit": f"mods ({len(ext_c)} types)",
            "fs_s": t_scan,
            "db_s": None,
            "elapsed_s": t_scan,
            "throughput": operation_throughput(len(test_mods), t_scan),
            **resources_t_scan.as_metrics(),
        }

        # -------------------------------------------------------------
        # Benchmark 2: Category & Status SQL Aggregations
        # -------------------------------------------------------------
        with SubsystemMeasurement() as resources_t_cat:
            t0_cat = time.perf_counter()
            _totals = collector._get_mod_totals(game_domain)
            cat_dist = collector._get_category_distribution(game_domain)
            t_cat = time.perf_counter() - t0_cat

        if len(cat_dist) == 0:
            raise RuntimeError(
                f"Nonvacuous check failed: category distribution empty for {game_domain}"
            )

        metrics["Analytics Category Aggregation"] = {
            "count": len(test_mods),
            "unit": f"mods ({len(cat_dist)} categories)",
            "fs_s": None,
            "db_s": t_cat,
            "elapsed_s": t_cat,
            "throughput": operation_throughput(len(test_mods), t_cat),
            **resources_t_cat.as_metrics(),
        }

        # -------------------------------------------------------------
        # Benchmark 3: Outlier Superlatives & Leaderboard Ranking
        # -------------------------------------------------------------
        with SubsystemMeasurement() as resources_t_rank:
            t0_rank = time.perf_counter()
            _sups = collector._get_superlatives(game_domain)
            _boards = collector._get_leaderboards(game_domain, staging_path=staging_game_dir)
            t_rank = time.perf_counter() - t0_rank

        metrics["Analytics Leaderboards Ranking"] = {
            "count": len(test_mods),
            "unit": "mods (top 10 rankings)",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": t_rank,
            "throughput": operation_throughput(len(test_mods), t_rank),
            **resources_t_rank.as_metrics(),
        }

        # -------------------------------------------------------------
        # Benchmark 4: Adaptive Histogram & Timeline Bins Generation
        # -------------------------------------------------------------
        with SubsystemMeasurement() as resources_t_bins:
            t0_bins = time.perf_counter()
            raw_counts = collector._get_raw_file_counts(game_domain, staging_path=staging_game_dir)
            hist_bins = collector.calculate_adaptive_file_bins(raw_counts)
            time_bins = collector._get_timeline_distribution(game_domain)
            t_bins = time.perf_counter() - t0_bins

        if len(time_bins) == 0:
            raise RuntimeError(
                f"Nonvacuous check failed: timeline distribution empty for {game_domain}"
            )

        metrics["Analytics Adaptive Histograms"] = {
            "count": len(test_mods),
            "unit": f"mods ({len(hist_bins)} file bins, {len(time_bins)} time bins)",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": t_bins,
            "throughput": operation_throughput(len(test_mods), t_bins),
            **resources_t_bins.as_metrics(),
        }

        # -------------------------------------------------------------
        # Benchmark 5: End-to-End Game Report Aggregation
        # -------------------------------------------------------------
        with SubsystemMeasurement() as resources_t_full:
            t0_full = time.perf_counter()
            report = collector.collect_game_report(game_domain)
            t_full = time.perf_counter() - t0_full

        # Truth verification: assert report domain, total count and expected distributions
        if report.game_domain != game_domain:
            raise RuntimeError(
                f"Report domain mismatch: expected {game_domain}, got {report.game_domain}"
            )
        if report.total_mods != len(test_mods):
            raise RuntimeError(
                f"Report count mismatch: expected {len(test_mods)}, got {report.total_mods}"
            )
        if not report.categories:
            raise RuntimeError(f"Report category distribution empty for {game_domain}")
        if not report.file_types:
            raise RuntimeError(f"Report file types distribution empty for {game_domain}")
        if not report.timeline_bins:
            raise RuntimeError(f"Report timeline distribution empty for {game_domain}")

        metrics["Analytics Game Report Full"] = {
            "count": len(test_mods),
            "unit": f"mods ({report.total_mods} indexed, {report.enabled_mods} active)",
            "fs_s": None,
            "db_s": None,
            "elapsed_s": t_full,
            "throughput": operation_throughput(len(test_mods), t_full),
            "composite": True,
            **resources_t_full.as_metrics(),
        }

        metrics["_meta"] = {
            "count": len(test_mods),
            "scope": "engine_analytics",
            "game_domain": game_domain,
            "total_mods": report.total_mods,
            "enabled_mods": report.enabled_mods,
            "categories": len(report.categories),
            "file_types": len(report.file_types),
            "timeline_bins": len(report.timeline_bins),
            **describe_workload(env, extract_mode, "engine_analytics", seed=1337),
        }

    metrics["_meta"]["setup_wall_s"] = fixture_setup_wall_s
    metrics["_meta"]["setup_scope"] = "environment/fixture enrichment through first operation"
    metrics["_meta"]["lifecycle_timing"] = lifecycle_timing
    metrics["_meta"]["dimensions"].update(
        category_population={row.category_name: row.mod_count for row in report.categories},
        timeline_population={row.bin_name: row.frequency for row in report.timeline_bins},
    )
    return metrics
