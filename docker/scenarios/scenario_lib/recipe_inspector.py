"""Automated mod staging recipe execution, decision inspector, and stress profiler.

Designed for the Docker dev environment to:
1. Load and stage synthetic catalog packages (.archive, .xl, FOMOD).
2. Inspect algorithm decisions under the hood:
   - Variant folder discovery (detect_variant_folders)
   - Recipe synthesis & resolution
   - Staging transformation (root elevation, folder mapping, FOMOD selection, file exclusions)
   - Deployability verification (.archive and .xl targets landing in game deploy root)
   - Discarded file metrics (unselected variants, loose junk, excluded patterns pruned)
   - Unmanaged user tweak preservation
   - Update drift evaluation (same structure vs renamed/removed options)
3. Profile and benchmark execution metrics:
   - End-to-end unstaged-to-deployed recipe pipeline latency & throughput
   - SQLite recipe persistence throughput (individual auto-commit vs batch transaction)
   - Update drift evaluation throughput
"""

from __future__ import annotations

import logging
import os
import random
import re
import shutil
import tempfile
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from docker.scenarios.scenario_lib.benchmark_results import operation_throughput
from docker.scenarios.scenario_lib.identities import scenario_local_mod_uid, scenario_mod_uid
from dunamodmanager.core.archive import extract_archive
from dunamodmanager.core.dev.archive_builder import build_catalog_archives
from dunamodmanager.core.dev.catalog import ScenarioMod, load_scenario_catalog
from dunamodmanager.core.fomod import parse_fomod
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.services.conflict_service import ConflictService

if TYPE_CHECKING:
    from docker.scenarios.scenario_lib.benchmark_environment import BenchmarkEnvironment
    from dunamodmanager.core.manager import ModManager


def stage_mod(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for staging to avoid import-time side-effects."""
    from dunamodmanager.core.staging import stage_mod as _real_stage_mod

    return _real_stage_mod(*args, **kwargs)


logger = logging.getLogger("recipe_inspector")


@dataclass
class InspectionOutcome:
    """Detailed report of decisions and outcomes for a single mod recipe."""

    provider_mod_id: int
    mod_uid: str
    name: str
    recipe_type: str
    detected_variants: list[str]
    applied_recipe: dict[str, Any]
    initial_archive_files: int
    discarded_files_count: int
    staged_files: list[str]
    deployable_archive_files: list[str]
    deployable_xl_files: list[str]
    undeployable_files: list[str]
    file_id: int | None = None
    file_name: str = ""
    is_multi_file: bool = False
    recipe_retained: bool | None = None
    excluded_variants: list[str] = field(default_factory=list)
    user_tweaks_preserved: bool | None = None
    drift_result: dict[str, Any] | None = None
    elapsed_ms: float = 0.0
    decisions_summary: list[str] = field(default_factory=list)


class RecipeInspector:
    """Headless driver for inspecting recipe algorithms and decision-making."""

    def __init__(
        self,
        manager: ModManager,
        game_id: str | None = None,
        log_callback: Callable[[str], None] | None = None,
        staging_root: Path | None = None,
    ) -> None:
        self.manager = manager
        if not game_id:
            try:
                from dunamodmanager.core.config import config

                game_id = config.get_active_game_id() or ""
            except Exception as e:
                logger.debug("Failed resolving active game id from config: %s", e)
                game_id = ""
        self.game_id = game_id or ""
        self.db = manager.db
        from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

        self.recipe_service = StagingRecipeService(self.db, manager=manager)
        self.log_callback = log_callback or (lambda msg: None)

        self._temp_staging_dir: tempfile.TemporaryDirectory[str] | None = None
        if staging_root is not None:
            self.staging_root = staging_root
        else:
            self._temp_staging_dir = tempfile.TemporaryDirectory(prefix="dmm_recipe_inspect_")
            self.staging_root = Path(self._temp_staging_dir.name)

    def close(self) -> None:
        """Clean up owned temporary sandbox resources."""
        if self._temp_staging_dir is not None:
            self._temp_staging_dir.cleanup()
            self._temp_staging_dir = None

    def __enter__(self) -> RecipeInspector:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    def _log(self, msg: str) -> None:
        logger.info(msg)
        self.log_callback(msg)

    def inspect_mod_recipe(
        self,
        mod: ScenarioMod,
        archive_path: Path,
        v2_archive_path: Path | None = None,
        test_user_tweaks: bool = True,
        target_file_id: int | None = None,
        target_file_name: str | None = None,
        is_multi_file: bool = False,
    ) -> InspectionOutcome:
        """Execute and inspect recipe decisions for a given scenario mod."""
        mod_uid = scenario_mod_uid(self.db, self.game_id, mod.mod_id)
        start_t = time.perf_counter()
        decisions: list[str] = []

        rev = mod.get_revision("installed")
        if target_file_id is not None:
            target_f = next((f for f in rev.files if f.file_id == target_file_id), None)
            file_name = target_file_name or (target_f.file_name if target_f else archive_path.name)
            file_id = target_file_id
        else:
            target_f = rev.files[0] if rev.files else None
            file_name = target_f.file_name if target_f else archive_path.name
            file_id = target_f.file_id if target_f else None

        safe_name = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", mod.name)
        dir_name = f"{safe_name}_{mod_uid}"
        if is_multi_file and file_name:
            safe_fname = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", file_name)
            dir_name = f"{safe_name}__{safe_fname}_{mod_uid}"
        staging_dir = self.staging_root / (self.game_id or "default") / dir_name
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        # Unpack initial archive via production extraction and count raw payload files
        initial_file_count = 0
        with zipfile.ZipFile(archive_path, "r") as zf:
            initial_file_count = len(
                [f for f in zf.namelist() if not f.endswith("/") and f != "DMM_SCENARIO.txt"]
            )
        extract_archive(archive_path, staging_dir)

        # Decision: Variant Folder Detection
        detected_vars = self.recipe_service.detect_variant_folders(
            staging_dir, game_id=self.game_id
        )
        if detected_vars:
            vars_summary = ", ".join(detected_vars[:4])
            if len(detected_vars) > 4:
                vars_summary += f", ... (+{len(detected_vars) - 4} more)"
            decisions.append(
                f"[Variant Detection] Discovered {len(detected_vars)} variants: [{vars_summary}]"
            )
        else:
            decisions.append(
                "[Variant Detection] No variant subfolders detected (flat/standard layout)"
            )

        # Simulate user tweak file before applying/re-extracting recipe
        user_tweaks_preserved: bool | None = None
        if test_user_tweaks:
            tweak_file = staging_dir / "user_custom_tweaks.ini"
            tweak_file.write_text("[Tweaks]\nrecipe_custom=1\n", encoding="utf-8")

        # Construct Recipe
        recipe_dict_raw = mod.get_recipe_for_file(file_id) if file_id is not None else mod.recipe
        recipe_dict: dict[str, Any] = dict(recipe_dict_raw) if recipe_dict_raw else {}
        recipe_dict.setdefault("game_id", self.game_id)
        recipe_dict["mod_uid"] = mod_uid
        recipe_dict["variant_key"] = (
            StagingRecipe.make_variant_key(mod.name, file_name) if is_multi_file else ""
        )
        recipe_dict.setdefault("source_archive_name", file_name)
        recipe = StagingRecipe.from_dict(recipe_dict) if recipe_dict_raw else None

        # Verify Recipe Persistence & Retention
        recipe_retained: bool | None = None
        if recipe:
            self.recipe_service.save_recipe(recipe)
            resolved = self.recipe_service.resolve_recipe(
                self.game_id,
                scenario_mod_uid(self.db, self.game_id, mod.mod_id),
                title=mod.name,
                file_name=file_name,
            )
            recipe_retained = (
                resolved is not None
                and resolved.recipe_type == recipe.recipe_type
                and (not is_multi_file or resolved.source_archive_name == file_name)
            )
            status_txt = "VERIFIED" if recipe_retained else "MISMATCH"
            decisions.append(
                f"[Recipe Retention] Per-file recipe resolution {status_txt} "
                f"(parent='{mod_uid}', variant='{recipe_dict['variant_key']}', "
                f"type={recipe.recipe_type.value})"
            )

        # Apply Recipe Transformation
        if recipe:
            decisions.append(
                f"[Recipe Engine] Applying recipe type '{recipe.recipe_type.value}' "
                f"(root_subfolder='{recipe.root_subfolder}', mappings={recipe.folder_mappings})"
            )
            if test_user_tweaks and archive_path.is_file():
                self.recipe_service.reextract_and_apply_recipe(
                    staging_dir, archive_path, recipe=recipe
                )
                user_tweaks_preserved = (
                    staging_dir / "user_custom_tweaks.ini"
                ).is_file() and "recipe_custom=1" in (
                    staging_dir / "user_custom_tweaks.ini"
                ).read_text(encoding="utf-8")
                status_txt = "SUCCESS" if user_tweaks_preserved else "FAILED"
                decisions.append(f"[User Safety] Unmanaged user files preservation: {status_txt}")
            else:
                self.recipe_service.apply_recipe_to_staging(staging_dir, recipe)

        # Classify Staged Files & Redengine Deployability
        from dunamodmanager.core.plugins.registry import plugin_registry

        staged_files: list[str] = []
        archives: list[str] = []
        xls: list[str] = []
        undeployable: list[str] = []

        plugin = plugin_registry.find_plugin(self.game_id)
        rules = plugin.deployment_rules if plugin else []

        for root, _, files in os.walk(staging_dir):
            for f in files:
                p = Path(root) / f
                rel = p.relative_to(staging_dir).as_posix()
                if rel.startswith((".dmm_", "user_custom_tweaks")) or rel == "DMM_SCENARIO.txt":
                    continue
                staged_files.append(rel)

                if rel.endswith(".archive"):
                    archives.append(rel)
                elif rel.endswith(".xl"):
                    xls.append(rel)

                # Check if matches REDengine deploy rules (archive/pc/mod, r6/tweaks, etc.)
                is_rule_match = (
                    any(Path(rel).match(r.pattern) and r.strategy != "ignore" for r in rules)
                    if rules
                    else (rel.startswith("archive/pc/mod/") or rel.startswith("r6/"))
                )

                if not is_rule_match:
                    undeployable.append(rel)

        # Determine excluded variants (detected variants pruned from staging)
        excluded_variants: list[str] = []
        if detected_vars:
            for v in detected_vars:
                v_path = staging_dir / v
                if not v_path.exists():
                    excluded_variants.append(v)
            if excluded_variants:
                excl_summary = ", ".join(excluded_variants[:4])
                if len(excluded_variants) > 4:
                    excl_summary += f", ... (+{len(excluded_variants) - 4} more)"
                decisions.append(
                    f"[Variant Exclusion] Pruned {len(excluded_variants)} "
                    f"unselected variants: [{excl_summary}]"
                )

        discarded_count = max(0, initial_file_count - len(staged_files))
        decisions.append(
            f"[Deployability Audit] Deployed: {len(archives)} .archive, {len(xls)} .xl | "
            f"Discarded/Pruned: {discarded_count} files | Undeployable loose: {len(undeployable)}"
        )

        # Evaluate Update Drift (if published v2 archive is supplied)
        drift_data: dict[str, Any] | None = None
        if v2_archive_path and v2_archive_path.is_file() and recipe:
            with zipfile.ZipFile(v2_archive_path, "r") as zf:
                v2_namelist = zf.namelist()

            fomod_v2 = None
            if recipe.recipe_type in (RecipeType.FOMOD, RecipeType.HYBRID):
                with tempfile.TemporaryDirectory() as td:
                    temp_fomod = Path(td)
                    extract_archive(v2_archive_path, temp_fomod)
                    fomod_v2 = parse_fomod(temp_fomod)

            drift_res = self.recipe_service.evaluate_update_drift(recipe, v2_namelist, fomod_v2)
            drift_data = {
                "has_drift": drift_res.has_drift,
                "is_applicable": drift_res.is_applicable,
                "missing_files": drift_res.missing_files,
                "missing_fomod_options": drift_res.missing_fomod_options,
                "notes": drift_res.notes,
            }
            decisions.append(
                f"[Drift Evaluation] has_drift={drift_res.has_drift}, "
                f"missing_fomod={drift_res.missing_fomod_options}, notes={drift_res.notes}"
            )

            if is_multi_file:
                update_resolved = self.recipe_service.resolve_recipe(
                    self.game_id,
                    scenario_mod_uid(self.db, self.game_id, mod.mod_id),
                    title=mod.name,
                    file_name=v2_archive_path.name,
                )
                if update_resolved:
                    stem = self.recipe_service.db.recipes._clean_archive_stem(v2_archive_path.name)
                    decisions.append(
                        f"[Recipe Retention] Upgrade resolution matched '{v2_archive_path.name}' "
                        f"via stem fallback '{stem}'"
                    )

        elapsed = (time.perf_counter() - start_t) * 1000.0

        return InspectionOutcome(
            provider_mod_id=mod.mod_id,
            mod_uid=mod_uid,
            name=mod.name,
            recipe_type=recipe.recipe_type.value if recipe else "none",
            detected_variants=detected_vars,
            applied_recipe=recipe_dict,
            initial_archive_files=initial_file_count,
            discarded_files_count=discarded_count,
            staged_files=sorted(staged_files),
            deployable_archive_files=sorted(archives),
            deployable_xl_files=sorted(xls),
            undeployable_files=sorted(undeployable),
            file_id=file_id,
            file_name=file_name,
            is_multi_file=is_multi_file,
            recipe_retained=recipe_retained,
            excluded_variants=excluded_variants,
            user_tweaks_preserved=user_tweaks_preserved,
            drift_result=drift_data,
            elapsed_ms=elapsed,
            decisions_summary=decisions,
        )

    def run_catalog_inspection(
        self,
        catalog_path: Path,
        cache_base: Path,
    ) -> list[InspectionOutcome]:
        """Inspect all mods defined in a scenario catalog and log algorithm decisions."""
        self._log(f"Loading recipe scenario catalog: {catalog_path}")
        catalog = load_scenario_catalog(catalog_path)

        self._log("Building synthetic scenario archives...")
        built = build_catalog_archives(catalog, base_cache_dir=cache_base)
        self._log(f"Built {len(built)} archives in {cache_base}")

        outcomes: list[InspectionOutcome] = []

        for mod in catalog.mods:
            rev_inst = mod.get_revision("installed")
            rev_pub = mod.get_revision("published")
            is_multi = len(mod.install) > 1 or (bool(mod.recipes) and len(mod.recipes) > 1)

            install_fids = (
                mod.install
                if mod.install
                else ([rev_inst.files[0].file_id] if rev_inst.files else [0])
            )

            for f_id in install_fids:
                target_f = next((f for f in rev_inst.files if f.file_id == f_id), None)
                arc_v1 = built.get((mod.mod_id, f_id))
                if not arc_v1 or not arc_v1.is_file():
                    self._log(f"Archive missing for mod {mod.mod_id} file {f_id}")
                    continue

                # Find corresponding published update if available
                arc_v2 = None
                if rev_pub and rev_pub.files:
                    update_entry = next(
                        (u for u in rev_pub.file_updates if u.old_file_id == f_id), None
                    )
                    if update_entry:
                        arc_v2 = built.get((mod.mod_id, update_entry.new_file_id))
                    elif not is_multi:
                        arc_v2 = built.get((mod.mod_id, rev_pub.files[-1].file_id))

                f_label = f" (File: {target_f.file_name})" if target_f and is_multi else ""
                self._log("\n=======================================================")
                self._log(f"Inspecting [{mod.mod_id}] {mod.name}{f_label}")
                self._log("=======================================================")

                outcome = self.inspect_mod_recipe(
                    mod,
                    archive_path=arc_v1,
                    v2_archive_path=arc_v2,
                    test_user_tweaks=True,
                    target_file_id=f_id,
                    target_file_name=target_f.file_name if target_f else None,
                    is_multi_file=is_multi,
                )

                for dec in outcome.decisions_summary:
                    self._log(f"  -> {dec}")

                self._log(f"  Staged Files ({len(outcome.staged_files)}):")
                for sf in outcome.staged_files[:8]:
                    self._log(f"     • {sf}")
                if len(outcome.staged_files) > 8:
                    self._log(f"     ... and {len(outcome.staged_files) - 8} more")

                outcomes.append(outcome)

            # If multi-file, verify cross-file recipe isolation
            if is_multi and len(install_fids) > 1:
                first_installed_file = next(
                    (f for f in rev_inst.files if f.file_id == install_fids[0]), None
                )
                second_installed_file = next(
                    (f for f in rev_inst.files if f.file_id == install_fids[1]), None
                )
                if first_installed_file and second_installed_file:
                    first_file_recipe = self.recipe_service.resolve_recipe(
                        self.game_id,
                        scenario_mod_uid(self.db, self.game_id, mod.mod_id),
                        title=mod.name,
                        file_name=first_installed_file.file_name,
                    )
                    second_file_recipe = self.recipe_service.resolve_recipe(
                        self.game_id,
                        scenario_mod_uid(self.db, self.game_id, mod.mod_id),
                        title=mod.name,
                        file_name=second_installed_file.file_name,
                    )
                    if (
                        first_file_recipe
                        and second_file_recipe
                        and first_file_recipe.source_archive_name
                        != second_file_recipe.source_archive_name
                    ):
                        self._log(
                            f"  [Multi-File Isolation] Verified isolation: "
                            f"file {first_installed_file.file_id} recipe != "
                            f"file {second_installed_file.file_id} recipe"
                        )

        return outcomes

    def benchmark_unstaged_deployment(
        self,
        catalog_path: Path,
        cache_base: Path,
        iterations: int = 10,
    ) -> dict[str, Any]:
        """Benchmark end-to-end deployment speed from unstaged state to game deploy root."""
        catalog = load_scenario_catalog(catalog_path)
        built = build_catalog_archives(catalog, base_cache_dir=cache_base)

        from dunamodmanager.core.plugins.registry import plugin_registry

        plugin = plugin_registry.find_plugin(self.game_id)
        if plugin is None:
            if not self.game_id:
                plugins = plugin_registry.get_all_plugins()
                if plugins:
                    plugin = plugins[0]
                    self.game_id = plugin.game_id
            else:
                plugin = plugin_registry.get_plugin(self.game_id)
        assert plugin is not None, f"Game plugin not found for {self.game_id}"
        conflict_svc = ConflictService(self.db)

        bench_root = Path(tempfile.mkdtemp(prefix="dmm_bench_deploy_"))
        old_deploy_root = plugin.deployment_root
        try:
            game_root = bench_root / "game"
            game_root.mkdir(parents=True, exist_ok=True)
            plugin.deployment_root = game_root

            mods_to_bench = [m for m in catalog.mods if m.recipe or m.recipes]
            total_mod_ops = 0
            for m in mods_to_bench:
                install_fids = m.install if m.install else ([1] if m.revisions else [1])
                total_mod_ops += len(install_fids) * iterations

            total_extract_s = 0.0
            total_recipe_s = 0.0
            total_symlink_s = 0.0
            total_files_deployed = 0
            total_files_discarded = 0

            for run_idx in range(iterations):
                for mod in mods_to_bench:
                    rev = mod.get_revision("installed")
                    install_fids = (
                        mod.install
                        if mod.install
                        else ([rev.files[0].file_id] if rev.files else [0])
                    )
                    is_multi = len(install_fids) > 1 or bool(mod.recipes)
                    for f_id in install_fids:
                        arc_path = built.get((mod.mod_id, f_id))
                        if not arc_path or not arc_path.is_file():
                            continue

                        parent_uid = scenario_mod_uid(self.db, self.game_id, mod.mod_id)
                        staging_dir = bench_root / f"stage_{run_idx}_{f_id}_{parent_uid}"
                        staging_dir.mkdir(parents=True, exist_ok=True)

                        # Unpack
                        extraction_started_at = time.perf_counter()
                        with zipfile.ZipFile(arc_path, "r") as zf:
                            raw_files = len(zf.namelist())
                        extract_archive(arc_path, staging_dir)
                        total_extract_s += time.perf_counter() - extraction_started_at

                        # Recipe
                        recipe_dict_raw = mod.get_recipe_for_file(f_id)
                        recipe_dict: dict[str, Any] = (
                            dict(recipe_dict_raw) if recipe_dict_raw else {}
                        )
                        recipe_dict.setdefault("game_id", self.game_id)
                        target_f = next((f for f in rev.files if f.file_id == f_id), None)
                        f_name = target_f.file_name if target_f else arc_path.name
                        recipe_dict["mod_uid"] = scenario_mod_uid(self.db, self.game_id, mod.mod_id)
                        recipe_dict["variant_key"] = (
                            StagingRecipe.make_variant_key(mod.name, f_name) if is_multi else ""
                        )
                        recipe_dict.setdefault("source_archive_name", f_name)
                        recipe = StagingRecipe.from_dict(recipe_dict) if recipe_dict_raw else None

                        recipe_started_at = time.perf_counter()
                        retained_staged_files: list[Path] = []
                        if recipe:
                            retained_staged_files = self.recipe_service.apply_recipe_to_staging(
                                staging_dir, recipe
                            )
                        else:
                            retained_staged_files = [
                                p for p in staging_dir.rglob("*") if p.is_file()
                            ]
                        total_recipe_s += time.perf_counter() - recipe_started_at

                        total_files_discarded += max(0, raw_files - len(retained_staged_files))

                        # Symlink Deployment
                        deployment_started_at = time.perf_counter()
                        links = stage_mod(
                            mod_dir=staging_dir,
                            deployment_root=game_root,
                            plugin=plugin,
                            conflict_service=conflict_svc,
                            clear_conflict_cache=False,
                        )
                        total_symlink_s += time.perf_counter() - deployment_started_at
                        total_files_deployed += len(links)

            total_elapsed_s = total_extract_s + total_recipe_s + total_symlink_s
            mods_per_s = operation_throughput(total_mod_ops, total_elapsed_s)
            links_per_s = operation_throughput(total_files_deployed, total_elapsed_s)

            results = {
                "total_mods": total_mod_ops,
                "deployed_links": total_files_deployed,
                "discarded_files": total_files_discarded,
                "extract_s": total_extract_s,
                "recipe_s": total_recipe_s,
                "symlink_s": total_symlink_s,
                "total_elapsed_s": total_elapsed_s,
                "throughput_mods_per_s": mods_per_s,
                "throughput_links_per_s": links_per_s,
            }
            return results

        finally:
            plugin.deployment_root = old_deploy_root
            shutil.rmtree(bench_root, ignore_errors=True)

    @staticmethod
    def _generate_calibrated_mod_spec(
        index: int, rng: random.Random
    ) -> tuple[str, str | None, dict[str, str], list[str], list[str]]:
        """Synthesize bounded mapping fixtures, without an empirical calibration claim.

        Stress profiling uses 128 declared bytes per member in real mode and empty
        layout members in mock mode, plus archive scenario markers. Mapping fixtures
        exercise extraction, recipe transforms and engine enable; not FOMOD parsing.

        Distribution topology:
        - 7% Body refits (file_filter root elevation, 8 variants, ~21 discarded/mod)
        - 3% Multi-pack customization (folder_map, 4 mapped packs, ~7 discarded/mod)
        - 2% Multi-option mapping fixtures (8 mapped, ~22 discarded/mod)
        - 5% Pattern exclusions (file_filter stripping docs, previews, bak files)
        - 23% Direct REDscript frameworks (5-12 scripts/mod)
        - 15% Direct TweakXL configs (3-8 yaml configs/mod)
        - 10% Direct Cyber Engine Tweaks plugins (6-14 scripts/mod)
        - 25% Direct ArchiveXL & REDengine assets (4-9 archives/mod)
        - 10% Mega packs & Atelier stores (28-48 deployed, 4-8 discarded/mod)
        """
        u = rng.random()
        if u < 0.07:  # Body refits (Variant Elevation)
            deployed = [
                f"EBBRB/archive/pc/mod/outfit_{index}.archive",
                f"EBBRB/archive/pc/mod/outfit_{index}.xl",
                f"EBBRB/r6/tweaks/outfit_{index}.yaml",
            ]
            discarded: list[str] = []
            for v in ["EBBnEBBP", "Vanilla", "Booba", "Hyst", "Solo", "Flat", "Lush"]:
                discarded.extend(
                    [
                        f"{v}/archive/pc/mod/outfit_{index}_{v}.archive",
                        f"{v}/archive/pc/mod/outfit_{index}_{v}.xl",
                        f"{v}/r6/tweaks/outfit_{index}_{v}.yaml",
                    ]
                )
            return (
                "file_filter",
                "EBBRB",
                {},
                ["*.txt"],
                deployed + discarded,
            )
        elif u < 0.10:  # Multi-pack customization
            deployed = [
                f"Ext_Red/ext_{index}.archive",
                f"Ext_Red/ext_{index}.xl",
                f"Int_Green/int_{index}.archive",
                f"Wheels_Brown/wh_{index}.archive",
                f"Tires_White/tire_{index}.archive",
            ]
            discarded = (
                [f"Ext_{c}/ext_{index}_{c}.archive" for c in ["Blue", "Black"]]
                + [f"Int_{c}/int_{index}_{c}.archive" for c in ["Red", "Gray"]]
                + [f"Wheels_Silver/wh_{index}.archive", f"Tires_Black/tire_{index}.archive"]
            )
            mappings = {
                "Ext_Red": "archive/pc/mod",
                "Int_Green": "archive/pc/mod",
                "Wheels_Brown": "archive/pc/mod",
                "Tires_White": "archive/pc/mod",
            }
            return "folder_map", None, mappings, discarded, deployed + discarded
        elif u < 0.12:  # Multi-option mapping fixture
            deployed = [
                f"00_Core/archive/pc/mod/core_{index}.archive",
                f"00_Core/archive/pc/mod/core_{index}.xl",
                f"00_Core/r6/tweaks/core_{index}.yaml",
            ] + [f"opt_{k}/file_{index}_{k}.archive" for k in range(8)]
            discarded = [f"unsel_{k}/file_{index}_{k}.archive" for k in range(20)] + [
                "installer/description.txt",
                "installer/options.txt",
            ]
            mappings = {"00_Core": "archive/pc/mod"} | {
                f"opt_{k}": "archive/pc/mod" for k in range(8)
            }
            return "folder_map", None, mappings, discarded, deployed + discarded
        elif u < 0.17:  # Pattern exclusions
            deployed = [f"archive/pc/mod/pack_{index}_{k}.archive" for k in range(4)] + [
                f"r6/tweaks/mod_{index}/item_{k}.yaml" for k in range(3)
            ]
            discarded = [f"doc_{k}.txt" for k in range(3)] + ["preview.png", "backup.bak"]
            return "file_filter", None, {}, ["*.txt", "*.png", "*.bak"], deployed + discarded
        elif u < 0.40:  # Direct REDscripts
            cnt = rng.randint(5, 12)
            files = [f"r6/scripts/mod_{index}/Core_{k}.reds" for k in range(cnt)]
            return "direct", None, {}, [], files
        elif u < 0.55:  # Direct TweakXL
            cnt = rng.randint(3, 8)
            files = [f"r6/tweaks/mod_{index}/item_{k}.yaml" for k in range(cnt)]
            return "direct", None, {}, [], files
        elif u < 0.65:  # Direct CET Plugins
            cnt = rng.randint(6, 14)
            files = [
                f"bin/x64/plugins/cyber_engine_tweaks/mods/mod_{index}/sub_{k}.lua"
                for k in range(cnt)
            ]
            return "direct", None, {}, [], files
        elif u < 0.88:  # Direct ArchiveXL & REDengine assets
            cnt = rng.randint(4, 9)
            files = [f"archive/pc/mod/item_{index}_{k}.archive" for k in range(cnt - 1)] + [
                f"archive/pc/mod/item_{index}.xl"
            ]
            return "direct", None, {}, [], files
        else:  # Mega packs / Atelier Stores
            dep_cnt = rng.randint(28, 48)
            disc_cnt = rng.randint(4, 8)
            deployed = (
                [f"archive/pc/mod/pack_{index}_{k}.archive" for k in range(dep_cnt - 6)]
                + [f"r6/scripts/mod_{index}/s_{k}.reds" for k in range(4)]
                + [f"r6/tweaks/mod_{index}/t_{k}.yaml" for k in range(2)]
            )
            discarded = [f"doc_{k}.txt" for k in range(disc_cnt - 2)] + [
                "preview.png",
                "backup.bak",
            ]
            return "file_filter", None, {}, ["*.txt", "*.png", "*.bak"], deployed + discarded

    def _benchmark_realistic_deployment(
        self, count: int, environment: BenchmarkEnvironment, extract_mode: str
    ) -> dict[str, Any]:
        """Measure production extraction, recipe transformation and manager enable."""
        from docker.scenarios.scenario_lib.benchmark_environment import require_complete
        from dunamodmanager.core.dev.catalog import ModRevision, ScenarioCatalog, ScenarioFile
        from dunamodmanager.core.plugins.models import DeploymentManifest
        from dunamodmanager.core.staging import extract_mod_to_staging

        setup_start = time.perf_counter()
        rng = random.Random(42)
        specs = [self._generate_calibrated_mod_spec(i, rng) for i in range(count)]
        mods = []
        for i, (_, _, _, _, files) in enumerate(specs):
            file = ScenarioFile(
                file_id=i + 1,
                version="1.0",
                file_name=f"Recipe-{i}-1-0.zip",
                layout=dict.fromkeys(files, "<bytes:128>"),
            )
            mods.append(
                ScenarioMod(
                    mod_id=i + 1,
                    name=f"Recipe {i}",
                    install=[file.file_id],
                    revisions={"installed": ModRevision("1.0", files=[file])},
                )
            )
        catalog = ScenarioCatalog("recipe_mapping_workload", self.game_id, mods)
        environment.prepare(catalog=catalog, extract_mode=extract_mode)
        recipes = []
        for mod, (rtype, root, mappings, exclusions, _) in zip(mods, specs, strict=True):
            recipe = (
                None
                if rtype == "direct"
                else StagingRecipe(
                    game_id=self.game_id,
                    mod_uid=environment.identities[mod.mod_id],
                    recipe_type=RecipeType(rtype),
                    root_subfolder=root,
                    folder_mappings=mappings,
                    excluded_patterns=exclusions,
                    source_archive_name=mod.get_revision("installed").files[0].file_name,
                )
            )
            recipes.append(recipe)
            if recipe:
                self.recipe_service.save_recipe(recipe)

        setup_s = time.perf_counter() - setup_start
        from dunamodmanager.core.utils.timing import SubsystemMeasurement

        t_extract = t_recipe = 0.0
        resources_extract = SubsystemMeasurement()
        resources_recipe = SubsystemMeasurement()
        discarded = deployed = 0
        for mod, (uid, title, name), recipe, spec in zip(
            mods, environment.items, recipes, specs, strict=True
        ):
            archive = environment.archives[mod.mod_id, mod.install[0]]
            with resources_extract:
                t0 = time.perf_counter()
                stage_dir = extract_mod_to_staging(archive, self.game_id, uid, title)
                t_extract += time.perf_counter() - t0
            with resources_recipe:
                t0 = time.perf_counter()
                if recipe:
                    self.recipe_service.apply_recipe_to_staging(stage_dir, recipe)
                t_recipe += time.perf_counter() - t0
            payloads = [
                p
                for p in stage_dir.rglob("*")
                if p.is_file() and not p.name.startswith(".dmm") and p.name != "DMM_SCENARIO.txt"
            ]
            discarded += len(spec[4]) - len(payloads)
            deployed += len(payloads)

        with SubsystemMeasurement() as resources_deploy:
            t0 = time.perf_counter()
            require_complete(
                environment.manager.enable_mods_batch(
                    self.game_id,
                    environment.items,
                    profile_id=environment.profile_id,
                    max_workers=1,
                ),
                count,
            )
            t_deploy = time.perf_counter() - t0
        staged_dirs = environment.staged_dirs
        for mod, (uid, _, name) in zip(mods, environment.items, strict=True):
            manifest = DeploymentManifest.load(staged_dirs[mod.mod_id] / ".dmm_manifest.json")
            if manifest is None or manifest.mod_uid != uid or manifest.file_name != name:
                raise RuntimeError("Recipe deployment did not produce its engine manifest")
        from docker.scenarios.scenario_lib.benchmark_results import describe_workload

        workload = describe_workload(environment, extract_mode, "recipe-mapping", seed=42)
        return {
            "extract_s": t_extract,
            "recipe_s": t_recipe,
            "deploy_s": t_deploy,
            "total_s": t_extract + t_recipe + t_deploy,
            "raw_files": sum(len(spec[4]) for spec in specs),
            "discarded_files": discarded,
            "deployed_files": deployed,
            "avg_files_per_mod": deployed / max(count, 1),
            "game_symlinks": (
                sum(p.is_symlink() for p in environment.plugin.deployment_root.rglob("*"))
                if environment.plugin.deployment_root is not None
                else 0
            ),
            "setup_s": setup_s,
            "workload": workload,
            "subsystem_timings": {
                "extract": resources_extract.as_metrics(),
                "recipe": resources_recipe.as_metrics(),
                "deploy": resources_deploy.as_metrics(),
            },
        }

    def run_stress_profile(
        self,
        count: int = 200,
        extract_mode: str = "mock",
        environment: BenchmarkEnvironment | None = None,
    ) -> dict[str, Any]:
        """Run bounded synthetic engine work in the shared disposable environment."""
        from docker.scenarios.scenario_lib.benchmark_environment import benchmark_environment

        if count < 1:
            raise ValueError("Recipe workload count must be positive")
        if environment is None:
            with benchmark_environment(self.game_id or "benchgame") as env:
                with RecipeInspector(
                    env.manager, env.game_id, staging_root=self.staging_root
                ) as inspector:
                    return inspector.run_stress_profile(count, extract_mode, env)
        from dunamodmanager.core.utils.timing import SubsystemMeasurement

        results: dict[str, Any] = {}
        real_bench = self._benchmark_realistic_deployment(count, environment, extract_mode)
        results.update({f"real_{key}": value for key, value in real_bench.items()})
        results["real_count"] = count
        for phase in ("extract", "recipe", "total"):
            results[f"real_{phase}_mods_s"] = operation_throughput(count, real_bench[f"{phase}_s"])
        results["real_extract_files_s"] = operation_throughput(
            real_bench["raw_files"], real_bench["extract_s"]
        )
        results["real_deploy_links_s"] = operation_throughput(
            real_bench["game_symlinks"], real_bench["deploy_s"]
        )
        results["requested_payload_mode"] = extract_mode
        results["effective_payload_mode"] = (
            "empty-payload-zip" if extract_mode == "mock" else "bounded-synthetic-zip"
        )
        results["fixture_kind"] = "recipe-mapping"

        # DB Persistence Stress: Auto-Commit (1 commit per recipe)
        sample_size = min(count, 100)
        auto_uids = [scenario_local_mod_uid(self.db, self.game_id) for _ in range(sample_size)]
        with SubsystemMeasurement() as resources_db_auto_time:
            t0 = time.perf_counter()
            for i in range(sample_size):
                r = StagingRecipe(
                    game_id=self.game_id,
                    mod_uid=auto_uids[i],
                    recipe_type=RecipeType.FOLDER_MAP,
                    folder_mappings={f"Pack_{i % 5}": "archive/pc/mod"},
                    excluded_patterns=["*.bak", "*.tmp"],
                )
                self.recipe_service.save_recipe(r)
            db_auto_time = time.perf_counter() - t0
        results["db_autocommit_count"] = sample_size
        results["db_autocommit_s"] = db_auto_time
        results["db_autocommit_ops_s"] = operation_throughput(sample_size, db_auto_time)

        # DB Persistence Stress: Transaction Batch
        batch_recipes = [
            StagingRecipe(
                game_id=self.game_id,
                mod_uid=scenario_local_mod_uid(self.db, self.game_id),
                recipe_type=RecipeType.FOLDER_MAP,
            )
            for _ in range(count)
        ]
        with SubsystemMeasurement() as resources_db_batch_time:
            t0_batch = time.perf_counter()
            with self.db.get_connection():
                for recipe in batch_recipes:
                    self.recipe_service.save_recipe(recipe)
            db_batch_time = time.perf_counter() - t0_batch
        results["db_batch_count"] = count
        results["db_batch_s"] = db_batch_time
        results["db_batch_ops_s"] = operation_throughput(count, db_batch_time)

        # Update Drift Evaluation Stress
        rng = random.Random(42)
        test_recipe = StagingRecipe(
            game_id=self.game_id,
            mod_uid=str(uuid.UUID(int=rng.getrandbits(128))),
            recipe_type=RecipeType.FOLDER_MAP,
            folder_mappings={"Variant_A": "archive/pc/mod"},
        )
        sample_files = [f"Variant_A/sub_{j}/file_{j}.archive" for j in range(50)]
        changed_files = ["Variant_B/changed.archive"]
        drift_iterations = count * 5
        sample_files_list = [
            sample_files if i % 2 == 0 else changed_files for i in range(drift_iterations)
        ]
        with SubsystemMeasurement() as resources_drift_time:
            t1 = time.perf_counter()
            drift_results = [
                self.recipe_service.evaluate_update_drift(test_recipe, files)
                for files in sample_files_list
            ]
            drift_time = time.perf_counter() - t1
        for i, outcome in enumerate(drift_results):
            expected_applicable = i % 2 == 0
            if (
                outcome.is_applicable != expected_applicable
                or outcome.has_drift == expected_applicable
            ):
                raise RuntimeError("Unexpected recipe drift decision")
        results["drift_applicable_count"] = sum(r.is_applicable for r in drift_results)
        results["drift_rejected_count"] = sum(r.has_drift for r in drift_results)
        results["drift_eval_count"] = drift_iterations
        results["drift_eval_s"] = drift_time
        results["drift_eval_ops_s"] = operation_throughput(drift_iterations, drift_time)

        # Multi-File Recipe Resolution & Retention Stress
        # Model multi-file mods with 3 files each (isolated recipes in DB)
        with SubsystemMeasurement() as resources_multi_file_setup_s:
            multi_setup_start = time.perf_counter()
            multi_mods_count = min(max(count // 4, 10), 50)
            multi_recipes_total = 0
            multi_uids = [
                scenario_local_mod_uid(self.db, self.game_id) for _ in range(multi_mods_count)
            ]
            for m_idx in range(multi_mods_count):
                for f_idx in range(3):
                    fname = f"Mod_{m_idx}_Part_{f_idx}_v1.0.0.zip"
                    r = StagingRecipe(
                        game_id=self.game_id,
                        mod_uid=multi_uids[m_idx],
                        variant_key=StagingRecipe.make_variant_key("Title", fname),
                        recipe_type=(
                            RecipeType.FOLDER_MAP if f_idx % 2 == 0 else RecipeType.FILE_FILTER
                        ),
                        root_subfolder="Variant_A" if f_idx % 2 != 0 else None,
                        folder_mappings={"Part_A": "archive/pc/mod"} if f_idx % 2 == 0 else {},
                        source_archive_name=fname,
                    )
                    self.recipe_service.save_recipe(r)
                    multi_recipes_total += 1

            results["multi_file_setup_s"] = time.perf_counter() - multi_setup_start
        lookup_ops = count * 5
        lookups: list[tuple[str, str, str]] = []
        for i in range(lookup_ops):
            m_idx = i % multi_mods_count
            f_idx = i % 3
            # Alternate exact and upgraded filenames to exercise stem matching.
            if i % 2 == 0:
                lookup_file = f"Mod_{m_idx}_Part_{f_idx}_v1.0.0.zip"
            else:
                lookup_file = f"Mod_{m_idx}_Part_{f_idx}_v1.2.0.zip"
            expected_source = f"Mod_{m_idx}_Part_{f_idx}_v1.0.0.zip"
            lookups.append((multi_uids[m_idx], lookup_file, expected_source))

        with SubsystemMeasurement() as resources_mres_time:
            t0_mres = time.perf_counter()
            resolved = [
                self.recipe_service.resolve_recipe(
                    self.game_id,
                    mod_uid,
                    title="Title",
                    file_name=lookup_file,
                )
                for mod_uid, lookup_file, _ in lookups
            ]
            mres_time = time.perf_counter() - t0_mres

        resolved_hits = 0
        for res, (_, _, expected_source) in zip(resolved, lookups, strict=True):
            if res is None or res.source_archive_name != expected_source:
                raise RuntimeError("Multi-file recipe resolution selected the wrong file")
            resolved_hits += 1
        results["multi_file_recipes_count"] = multi_recipes_total
        results["multi_file_lookup_count"] = lookup_ops
        results["multi_file_resolution_s"] = mres_time
        results["multi_file_resolution_ops_s"] = operation_throughput(lookup_ops, mres_time)
        results["multi_file_resolution_hits"] = resolved_hits
        results["subsystem_timings"] = {
            "db_auto_time": resources_db_auto_time.as_metrics(),
            "db_batch_time": resources_db_batch_time.as_metrics(),
            "drift_time": resources_drift_time.as_metrics(),
            "multi_file_setup_s": resources_multi_file_setup_s.as_metrics(),
            "mres_time": resources_mres_time.as_metrics(),
        }
        return results
