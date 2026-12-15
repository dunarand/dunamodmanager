#!/usr/bin/env python3
"""Duna Mod Manager — Mod Recipes Decision Inspector & Stress Profiler.

Executes and introspects mod staging recipes in the Docker dev environment:
- Analyzes candidate variant folder detection decisions (detect_variant_folders)
- Introspects recipe transformations (root elevation, folder mapping, FOMOD selection, exclusions)
- Inspects target deployment safety (.archive and .xl landing in destination paths)
- Audits discarded unselected options and pruned files
- Verifies unmanaged user tweak preservation
- Examines update drift evaluation across version upgrades
- Benchmarks end-to-end unstaged-to-deployed recipe speed and throughput
- Evaluates SQLite persistence (auto-commit vs batch transactions)

Usage:
  python docker/scenarios/inspect_recipes.py [--catalog recipes] [--benchmark] [--stress] [--json]
"""

from __future__ import annotations

# ruff: noqa: E402
import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

# Add project root and src to sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

logger = logging.getLogger("inspect_recipes")


def check_container_environment() -> None:
    """Ensure execution is strictly inside Docker container or explicitly permitted."""
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        sys.stderr.write(
            "\n[FATAL] Host Environment Protection Guard:\n"
            "inspect_recipes.py performs staging unpacking and simulation.\n"
            "Run via container CLI: ./docker/run.sh recipe-inspect\n"
            "To override this check for sandboxed host testing, set DMM_DEV_ALLOW_HOST=1.\n\n"
        )
        sys.exit(1)


def print_summary_table(outcomes: list[Any]) -> None:
    """Render a structured ASCII table with aligned columns."""
    c_id = 8
    c_name = 32
    c_type = 13
    c_vars = 15
    c_arch = 9
    c_xl = 6
    c_disc = 10
    c_undep = 9
    c_ret = 10
    c_drift = 16

    header = (
        f"{'Mod ID':<{c_id}} "
        f"{'Mod Name':<{c_name}} "
        f"{'Recipe Type':<{c_type}} "
        f"{'Variants':<{c_vars}} "
        f"{'.archive':>{c_arch}} "
        f"{'.xl':>{c_xl}} "
        f"{'Discarded':>{c_disc}} "
        f"{'Loose':>{c_undep}} "
        f"{'Retained':<{c_ret}} "
        f"{'Update Drift':<{c_drift}}"
    )
    border = "=" * len(header)
    divider = "-" * len(header)

    print("\n" + border)
    print(" Duna Mod Manager — Mod Recipe Decision Inspection Matrix")
    print(border)
    print(header)
    print(divider)

    for o in outcomes:
        file_tag = f" [F:{o.file_id}]" if getattr(o, "is_multi_file", False) and o.file_id else ""
        full_label = f"{o.name}{file_tag}"
        name_trunc = (full_label[: c_name - 3] + "...") if len(full_label) > c_name else full_label

        excl_vars = getattr(o, "excluded_variants", [])
        if excl_vars:
            vars_str = f"{len(o.detected_variants)} ({len(excl_vars)} excl)"
        elif o.detected_variants:
            vars_str = f"{len(o.detected_variants)} found"
        else:
            vars_str = "none"

        rec_ret = getattr(o, "recipe_retained", None)
        retained_str = "retained" if rec_ret else ("n/a" if rec_ret is None else "mismatch")

        if o.drift_result:
            drift_str = "DRIFT DETECTED" if o.drift_result.get("has_drift") else "CLEAN (no drift)"
        else:
            drift_str = "n/a"

        row = (
            f"{str(o.provider_mod_id):<{c_id}} "
            f"{name_trunc:<{c_name}} "
            f"{o.recipe_type:<{c_type}} "
            f"{vars_str:<{c_vars}} "
            f"{len(o.deployable_archive_files):>{c_arch}} "
            f"{len(o.deployable_xl_files):>{c_xl}} "
            f"{o.discarded_files_count:>{c_disc}} "
            f"{len(o.undeployable_files):>{c_undep}} "
            f"{retained_str:<{c_ret}} "
            f"{drift_str:<{c_drift}}"
        )
        print(row)

    print(border)


def print_benchmark_table(bench: dict[str, Any]) -> None:
    """Render a structured ASCII table of end-to-end recipe deployment throughput."""
    header = f"{'Pipeline Phase':<25} {'Volume':<24} {'Phase Time':>12} {'Throughput':>18}"
    border = "=" * len(header)
    divider = "-" * len(header)

    print("\n" + border)
    print(" Duna Mod Manager — Unstaged-to-Deployed Recipe Pipeline Benchmark")
    print(border)
    print(header)
    print(divider)

    total_mods = bench["total_mods"]
    ext_s = f"{bench['extract_s']:.4f}s"
    rec_s = f"{bench['recipe_s']:.4f}s"
    sym_s = f"{bench['symlink_s']:.4f}s"
    tot_s = f"{bench['total_elapsed_s']:.4f}s"

    vol_ext = f"{total_mods} archives"
    vol_rec = f"{total_mods} mods ({bench['discarded_files']} pruned)"
    vol_sym = f"{bench['deployed_links']} symlinks"
    vol_tot = f"{total_mods} mods ({bench['deployed_links']} links)"

    ext_tput = f"{total_mods / max(bench['extract_s'], 0.0001):.1f} archives/s"
    rec_tput = f"{total_mods / max(bench['recipe_s'], 0.0001):.1f} mods/s"
    sym_tput = f"{bench['deployed_links'] / max(bench['symlink_s'], 0.0001):.1f} links/s"
    tot_tput = f"{bench['throughput_mods_per_s']:.1f} mods/s"

    print(f"{'1. Archive Unpack':<25} {vol_ext:<24} {ext_s:>12} {ext_tput:>18}")
    print(f"{'2. Recipe Transformation':<25} {vol_rec:<24} {rec_s:>12} {rec_tput:>18}")
    print(f"{'3. Symlink Deployment':<25} {vol_sym:<24} {sym_s:>12} {sym_tput:>18}")
    print(divider)
    print(f"{'Total End-to-End Pipeline':<25} {vol_tot:<24} {tot_s:>12} {tot_tput:>18}")
    print(border)


def print_stress_table(stress: dict[str, Any]) -> None:
    """Render a structured ASCII table of recipe system stress & persistence throughput."""
    header = f"{'Stress Operation':<26} {'Volume':<24} {'Duration':>12} {'Throughput':>18}"
    border = "=" * len(header)
    divider = "-" * len(header)

    print("\n" + border)
    print(" Duna Mod Manager — Realistic Modlist Deployment & Scalability Profile")
    print(border)
    print(header)
    print(divider)

    # 1. Realistic Deployment Pipeline (if present)
    if "real_count" in stress:
        real_cnt = stress["real_count"]
        ext_vol = f"{stress.get('real_raw_files', 0)} files ({real_cnt} mods)"
        ext_s = f"{stress.get('real_extract_s', 0.0):.4f}s"
        ext_tput = f"{stress.get('real_extract_mods_s', 0.0):.1f} mods/s"

        rec_vol = f"{real_cnt} mods ({stress.get('real_discarded_files', 0)} pruned)"
        rec_s = f"{stress.get('real_recipe_s', 0.0):.4f}s"
        rec_tput = f"{stress.get('real_recipe_mods_s', 0.0):.1f} mods/s"

        dep_vol = f"{stress.get('real_deployed_files', 0)} symlinks"
        dep_s = f"{stress.get('real_deploy_s', 0.0):.4f}s"
        dep_tput = f"{stress.get('real_deploy_links_s', 0.0):.1f} links/s"

        tot_vol = f"{real_cnt} mods ({stress.get('real_deployed_files', 0)} links)"
        tot_s = f"{stress.get('real_total_s', 0.0):.4f}s"
        tot_tput = f"{stress.get('real_total_mods_s', 0.0):.1f} mods/s"

        print(f"{'1. Archive Extraction':<26} {ext_vol:<24} {ext_s:>12} {ext_tput:>18}")
        print(f"{'2. Recipe Transformation':<26} {rec_vol:<24} {rec_s:>12} {rec_tput:>18}")
        print(f"{'3. REDengine Symlinking':<26} {dep_vol:<24} {dep_s:>12} {dep_tput:>18}")
        print(divider)
        print(f"{'Total End-to-End Pipeline':<26} {tot_vol:<24} {tot_s:>12} {tot_tput:>18}")
        print(
            f"\nArtifact Volume: {stress.get('real_deployed_files', 0)} deployed files "
            f"({stress.get('real_avg_files_per_mod', 0.0):.2f} avg/mod) | "
            f"{stress.get('real_discarded_files', 0)} discarded/pruned files across "
            f"{stress.get('real_raw_files', 0)} archive files."
        )
        print(divider)

    # 2. Auto-commit
    auto_cnt = stress.get("db_autocommit_count", 0)
    auto_s = f"{stress.get('db_autocommit_s', 0.0):.4f}s"
    auto_tput = f"{stress.get('db_autocommit_ops_s', 0.0):.1f} saves/s"
    print(
        f"{'DB Auto-Commit (1/txn)':<26} "
        f"{f'{auto_cnt} single saves':<24} "
        f"{auto_s:>12} "
        f"{auto_tput:>18}"
    )

    # 3. Batch Transaction
    batch_cnt = stress.get("db_batch_count", 0)
    batch_s = f"{stress.get('db_batch_s', 0.0):.4f}s"
    batch_tput = f"{stress.get('db_batch_ops_s', 0.0):.1f} saves/s"
    print(
        f"{'DB Batch Transaction':<26} "
        f"{f'{batch_cnt} bulk saves':<24} "
        f"{batch_s:>12} "
        f"{batch_tput:>18}"
    )

    # 4. Drift Evaluation
    drift_cnt = stress.get("drift_eval_count", 0)
    drift_s = f"{stress.get('drift_eval_s', 0.0):.4f}s"
    drift_tput = f"{stress.get('drift_eval_ops_s', 0.0):.1f} checks/s"
    print(
        f"{'Update Drift Evaluation':<26} "
        f"{f'{drift_cnt} checks':<24} "
        f"{drift_s:>12} "
        f"{drift_tput:>18}"
    )

    # 5. Multi-File Recipe Resolution & Retention
    if "multi_file_resolution_ops_s" in stress:
        m_cnt = stress.get("multi_file_lookup_count", 0)
        m_s = f"{stress.get('multi_file_resolution_s', 0.0):.4f}s"
        m_tput = f"{stress.get('multi_file_resolution_ops_s', 0.0):.1f} lookups/s"
        hits = stress.get("multi_file_resolution_hits", 0)
        print(
            f"{'Multi-File Recipe Retention':<26} "
            f"{f'{m_cnt} lookups ({hits} hits)':<24} "
            f"{m_s:>12} "
            f"{m_tput:>18}"
        )
    print(border)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mod Recipes Decision Inspector")
    parser.add_argument(
        "--catalog",
        default="recipes",
        help="Scenario catalog name or path (default: recipes)",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Benchmark end-to-end recipe deployment speed from unstaged state",
    )
    parser.add_argument(
        "--stress",
        action="store_true",
        help="Run high-throughput stress profiling",
    )
    parser.add_argument(
        "--count",
        type=int,
        default=500,
        help="Number of iterations for stress profile (default: 500)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output raw machine-readable JSON",
    )
    args = parser.parse_args(argv)

    check_container_environment()

    from docker.scenarios.scenario_lib.recipe_inspector import RecipeInspector
    from docker.scenarios.seed_modlist import resolve_catalog_path
    from dunamodmanager.core.config import config
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.manager import ModManager

    cat_path = resolve_catalog_path(args.catalog)

    with tempfile.TemporaryDirectory() as td:
        temp_root = Path(td)
        cache_dir = temp_root / "cache"
        cache_dir.mkdir(parents=True)

        db_path = temp_root / "inspect.sqlite"
        db = DatabaseManager(db_path)
        manager = ModManager(db=db)

        old_staging = config.staging_root
        config.staging_root = temp_root / "staging"
        config.staging_root.mkdir(parents=True)

        try:
            log_cb = None if args.json else print
            inspector = RecipeInspector(
                manager=manager,
                game_id="cyberpunk2077",
                log_callback=log_cb,
                staging_root=config.staging_root,
            )

            outcomes = inspector.run_catalog_inspection(cat_path, cache_base=cache_dir)

            bench_data = {}
            if args.benchmark:
                bench_data = inspector.benchmark_unstaged_deployment(
                    cat_path, cache_base=cache_dir, iterations=10
                )

            stress_data = {}
            if args.stress:
                stress_data = inspector.run_stress_profile(count=args.count)

            if args.json:
                data = {
                    "catalog": str(cat_path),
                    "outcomes": [
                        {
                            "provider_mod_id": o.provider_mod_id,
                            "mod_uid": o.mod_uid,
                            "name": o.name,
                            "recipe_type": o.recipe_type,
                            "detected_variants": o.detected_variants,
                            "applied_recipe": o.applied_recipe,
                            "initial_archive_files": o.initial_archive_files,
                            "discarded_files_count": o.discarded_files_count,
                            "staged_files": o.staged_files,
                            "deployable_archive_files": o.deployable_archive_files,
                            "deployable_xl_files": o.deployable_xl_files,
                            "undeployable_files": o.undeployable_files,
                            "file_id": o.file_id,
                            "file_name": o.file_name,
                            "is_multi_file": o.is_multi_file,
                            "recipe_retained": o.recipe_retained,
                            "excluded_variants": o.excluded_variants,
                            "user_tweaks_preserved": o.user_tweaks_preserved,
                            "drift_result": o.drift_result,
                            "elapsed_ms": o.elapsed_ms,
                            "decisions_summary": o.decisions_summary,
                        }
                        for o in outcomes
                    ],
                    "benchmark": bench_data,
                    "stress": stress_data,
                }
                print(json.dumps(data, indent=2))
            else:
                print_summary_table(outcomes)
                if bench_data:
                    print_benchmark_table(bench_data)
                if stress_data:
                    print_stress_table(stress_data)

        finally:
            config.staging_root = old_staging

    return 0


if __name__ == "__main__":
    sys.exit(main())
