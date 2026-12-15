"""Unit tests for multi-file staging recipes, variant exclusion, and recipe inspection profiler."""

from __future__ import annotations

# ruff: noqa: E402
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from uuid import uuid4

import pytest

from docker.scenarios.inspect_recipes import (
    check_container_environment,
    print_benchmark_table,
    print_stress_table,
    print_summary_table,
)
from docker.scenarios.scenario_lib.identities import scenario_mod_uid
from docker.scenarios.scenario_lib.recipe_inspector import (
    InspectionOutcome,
    RecipeInspector,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.dev.catalog import ScenarioMod
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe


def test_scenario_mod_multi_file_recipes() -> None:
    """Verify ScenarioMod parses per-file recipes and get_recipe_for_file falls back properly."""
    data = {
        "mod_id": 900509,
        "name": "Multi Mod",
        "install": [5012, 5013],
        "recipe": {"recipe_type": "default_filter"},
        "recipes": {
            "5012": {"recipe_type": "file_filter", "root_subfolder": "Black"},
            5013: {"recipe_type": "folder_map", "folder_mappings": {"A": "archive/pc/mod"}},
        },
    }
    mod = ScenarioMod.from_dict(data)
    assert 5012 in mod.recipes
    assert 5013 in mod.recipes
    assert mod.get_recipe_for_file(5012) == {
        "recipe_type": "file_filter",
        "root_subfolder": "Black",
    }
    assert mod.get_recipe_for_file(5013) == {
        "recipe_type": "folder_map",
        "folder_mappings": {"A": "archive/pc/mod"},
    }
    # Unmatched file falls back to mod.recipe
    assert mod.get_recipe_for_file(9999) == {"recipe_type": "default_filter"}

    exported = mod.to_dict()
    assert "recipes" in exported
    assert 5012 in exported["recipes"]


def test_inspect_mod_recipe_multi_file_and_variant_exclusion(tmp_path: Path) -> None:
    """Verify multi-file recipe inspection, automatic variant exclusion, and retention."""
    db_path = tmp_path / "test.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    with RecipeInspector(manager=mgr, game_id="test_game") as inspector:
        # Build synthetic zip for File 5012
        zip_path = tmp_path / "REC09_Core_Body_v1.0.0.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr(
                "Color_Matte_Black/archive/pc/mod/core_body_matte.archive", b"archive_content"
            )
            zf.writestr("Color_Matte_Black/archive/pc/mod/core_body_matte.xl", b"xl_content")
            zf.writestr(
                "Color_Gloss_White/archive/pc/mod/core_body_gloss.archive", b"archive_content"
            )
            zf.writestr("Color_Gloss_White/archive/pc/mod/core_body_gloss.xl", b"xl_content")
            zf.writestr("README.txt", b"instructions")

        mod_data = {
            "mod_id": 900509,
            "name": "REC09 Multi-File",
            "install": [5012, 5013],
            "recipes": {
                5012: {
                    "recipe_type": "file_filter",
                    "root_subfolder": "Color_Matte_Black",
                    "source_archive_name": "REC09_Core_Body_v1.0.0.zip",
                }
            },
            "revisions": {
                "installed": {
                    "version": "1.0.0",
                    "files": [
                        {
                            "file_id": 5012,
                            "file_name": "REC09_Core_Body_v1.0.0.zip",
                            "category": "MAIN",
                        }
                    ],
                }
            },
        }
        mod = ScenarioMod.from_dict(mod_data)

        outcome = inspector.inspect_mod_recipe(
            mod=mod,
            archive_path=zip_path,
            target_file_id=5012,
            target_file_name="REC09_Core_Body_v1.0.0.zip",
            is_multi_file=True,
        )

        assert outcome.provider_mod_id == 900509
        assert outcome.file_id == 5012
        assert outcome.is_multi_file is True
        assert outcome.recipe_retained is True
        assert len(outcome.deployable_archive_files) == 1
        assert len(outcome.deployable_xl_files) == 1
        assert "Color_Gloss_White" in outcome.excluded_variants
        assert outcome.discarded_files_count == 3  # Gloss White (2) + README (1)


def test_multi_file_cross_file_isolation_and_update_retention(tmp_path: Path) -> None:
    """Verify recipes for different files of the same mod remain isolated and survive updates."""
    db_path = tmp_path / "isolation.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    with RecipeInspector(manager=mgr, game_id="test_game") as inspector:
        mod_uid = scenario_mod_uid(db, "test_game", 900509)
        title = "MultiMod"

        r1 = StagingRecipe(
            game_id="test_game",
            mod_uid=mod_uid,
            variant_key=StagingRecipe.make_variant_key(title, "Part_1_v1.0.0.zip"),
            recipe_type=RecipeType.FILE_FILTER,
            root_subfolder="Matte",
            source_archive_name="Part_1_v1.0.0.zip",
        )
        r2 = StagingRecipe(
            game_id="test_game",
            mod_uid=mod_uid,
            variant_key=StagingRecipe.make_variant_key(title, "Part_2_v1.0.0.zip"),
            recipe_type=RecipeType.FOLDER_MAP,
            folder_mappings={"Blades": "archive/pc/mod"},
            source_archive_name="Part_2_v1.0.0.zip",
        )
        inspector.recipe_service.save_recipe(r1)
        inspector.recipe_service.save_recipe(r2)

        # 1. Exact resolution test
        res1 = inspector.recipe_service.resolve_recipe(
            "test_game", mod_uid, title=title, file_name="Part_1_v1.0.0.zip"
        )
        res2 = inspector.recipe_service.resolve_recipe(
            "test_game", mod_uid, title=title, file_name="Part_2_v1.0.0.zip"
        )
        assert res1 is not None and res1.recipe_type == RecipeType.FILE_FILTER
        assert res2 is not None and res2.recipe_type == RecipeType.FOLDER_MAP
        assert res1.source_archive_name != res2.source_archive_name

        # 2. Update retention test via stem matching (Part 2 updates to v1.1.0)
        res2_update = inspector.recipe_service.resolve_recipe(
            "test_game", mod_uid, title=title, file_name="Part_2_v1.1.0.zip"
        )
        assert res2_update is not None
        assert res2_update.recipe_type == RecipeType.FOLDER_MAP
        assert res2_update.folder_mappings == {"Blades": "archive/pc/mod"}

        # 3. Isolation check: Part 1 update does NOT match Part 2
        res1_update = inspector.recipe_service.resolve_recipe(
            "test_game", mod_uid, title=title, file_name="Part_1_v2.0.0.zip"
        )
        assert res1_update is not None
        assert res1_update.recipe_type == RecipeType.FILE_FILTER
        assert res1_update.root_subfolder == "Matte"


def test_run_catalog_inspection_with_recipes_catalog(tmp_path: Path) -> None:
    """Verify run_catalog_inspection processes all recipes including REC09 multi-file entries."""
    catalog_path = REPO_ROOT / "docker" / "scenarios" / "catalogs" / "recipes.yaml"
    assert catalog_path.is_file()

    db_path = tmp_path / "inspect.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    with RecipeInspector(manager=mgr, game_id="test_game") as inspector:
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True)

        outcomes = inspector.run_catalog_inspection(catalog_path, cache_base=cache_dir)
        assert len(outcomes) >= 10  # 8 single-file mods + 1 multi-file mod with 2 files

        rec09_outcomes = [o for o in outcomes if o.provider_mod_id == 900509]
        assert len(rec09_outcomes) == 2
        assert {o.file_id for o in rec09_outcomes} == {5012, 5013}
        assert all(o.recipe_retained is True for o in rec09_outcomes)
        assert all(o.is_multi_file is True for o in rec09_outcomes)


def test_benchmark_unstaged_deployment_multi_file(tmp_path: Path) -> None:
    """Verify benchmark_unstaged_deployment processes multi-file catalog recipes cleanly."""
    catalog_path = REPO_ROOT / "docker" / "scenarios" / "catalogs" / "recipes.yaml"
    db_path = tmp_path / "bench.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    with RecipeInspector(manager=mgr, game_id="test_game") as inspector:
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(parents=True)

        bench = inspector.benchmark_unstaged_deployment(
            catalog_path, cache_base=cache_dir, iterations=1
        )
        assert bench["total_mods"] >= 10
        assert bench["deployed_links"] > 0
        assert bench["throughput_mods_per_s"] > 0


@pytest.mark.usefixtures("allow_host_dev_scripts")
def test_run_stress_profile_multi_file_retention_section(tmp_path: Path) -> None:
    """Verify run_stress_profile computes Section 5 multi-file recipe retention metrics."""
    db_path = tmp_path / "stress.db"
    db = DatabaseManager(db_path)
    mgr = ModManager(db=db)
    with RecipeInspector(manager=mgr, game_id="test_game") as inspector:
        stress = inspector.run_stress_profile(count=20)
        assert "multi_file_resolution_ops_s" in stress
        assert stress["multi_file_lookup_count"] == 100
        assert stress["multi_file_resolution_hits"] == 100
        assert stress["multi_file_resolution_ops_s"] > 0


def test_inspect_recipes_cli_tables_and_guard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify CLI formatting functions print structured tables including retention column."""
    monkeypatch.setenv("DMM_DEV_ALLOW_HOST", "1")
    check_container_environment()

    sample_outcomes = [
        InspectionOutcome(
            provider_mod_id=900509,
            mod_uid=str(uuid4()),
            name="REC09 Multi-File",
            recipe_type="file_filter",
            detected_variants=["Matte", "Gloss"],
            applied_recipe={},
            initial_archive_files=5,
            discarded_files_count=3,
            staged_files=["archive/pc/mod/test.archive"],
            deployable_archive_files=["archive/pc/mod/test.archive"],
            deployable_xl_files=["archive/pc/mod/test.xl"],
            undeployable_files=[],
            file_id=5012,
            file_name="part1.zip",
            is_multi_file=True,
            recipe_retained=True,
            excluded_variants=["Gloss"],
        )
    ]
    print_summary_table(sample_outcomes)
    captured = capsys.readouterr().out
    assert "Retained" in captured
    assert "900509" in captured
    assert "retained" in captured

    bench_sample = {
        "total_mods": 10,
        "extract_s": 0.05,
        "recipe_s": 0.05,
        "symlink_s": 0.05,
        "total_elapsed_s": 0.15,
        "discarded_files": 20,
        "deployed_links": 30,
        "throughput_mods_per_s": 66.7,
        "throughput_links_per_s": 200.0,
    }
    print_benchmark_table(bench_sample)
    captured_bench = capsys.readouterr().out
    assert "Unstaged-to-Deployed Recipe Pipeline Benchmark" in captured_bench

    stress_sample = {
        "db_autocommit_count": 10,
        "db_autocommit_s": 0.01,
        "db_autocommit_ops_s": 1000.0,
        "db_batch_count": 10,
        "db_batch_s": 0.001,
        "db_batch_ops_s": 10000.0,
        "drift_eval_count": 50,
        "drift_eval_s": 0.001,
        "drift_eval_ops_s": 50000.0,
        "multi_file_lookup_count": 50,
        "multi_file_resolution_hits": 50,
        "multi_file_resolution_s": 0.05,
        "multi_file_resolution_ops_s": 1000.0,
    }
    print_stress_table(stress_sample)
    captured_stress = capsys.readouterr().out
    assert "Multi-File Recipe Retention" in captured_stress
