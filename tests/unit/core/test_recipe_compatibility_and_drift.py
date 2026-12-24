"""Unit tests for mod recipe compatibility, candidate-archive drift evaluation,
and profile precedence.

Covers:
- Candidate-archive update drift evaluation, profile context, and fail-closed blocking.
- Valid empty FOMOD selections persistence, replay, required file install, unselected cleanup.
- Numeric filename variant isolation (body_1 vs body_2) and explicit update lineage.
- Scope precedence prioritizing compatible profile overrides over exact global fallbacks,
  with deliberate incompatible lineage rejection.
"""

from __future__ import annotations

import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.db.connection import ConnectionManager
from dunamodmanager.core.db.repositories.recipes_repo import StagingRecipeRepository
from dunamodmanager.core.db.schema import init_schema
from dunamodmanager.core.events import ModVersionSwitched, event_bus
from dunamodmanager.core.fomod import (
    FOMODConfig,
    FOMODGroup,
    FOMODPlugin,
    FOMODStep,
)
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.services.post_download_service import PostDownloadScheduler
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

TEST_GAME = "test_game"
TEST_UID = "6dcf3a00-ca67-5330-b45d-a0288305979e"


def _init_repo(cm: ConnectionManager) -> StagingRecipeRepository:
    init_schema(cm)
    with cm.get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO mod_identities "
            "(mod_uid, game_domain, source, provider_mod_id) VALUES (?, ?, ?, ?)",
            (TEST_UID, TEST_GAME, "nexus", "12345"),
        )
    return StagingRecipeRepository(cm)


# -------------------------------------------------------------------------
# Numeric Filename Variant Isolation & Update Lineage
# -------------------------------------------------------------------------


def test_numbered_filename_variants_isolated():
    """body_1.zip and body_2.zip must remain isolated; numeric variants do not share recipes."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_variant_") as tmpdir:
        cm = ConnectionManager(Path(tmpdir) / "test.sqlite")
        repo = _init_repo(cm)

        # Stems must isolate numeric suffixes without version prefix
        stem1 = repo._clean_archive_stem("body_1.zip")
        stem2 = repo._clean_archive_stem("body_2.zip")
        assert stem1 == "body1"
        assert stem2 == "body2"
        assert stem1 != stem2

        # Save recipe specifically for body_1.zip
        rec = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=TEST_UID,
            variant_key=StagingRecipe.make_variant_key("Example", "body_1.zip"),
            source_archive_name="body_1.zip",
            root_subfolder="Refit_1",
        )
        repo.save_recipe(rec)

        # Resolving for body_2.zip must NOT inherit body_1.zip's recipe
        resolved = repo.resolve_active_recipe(
            TEST_GAME, TEST_UID, title="Example", file_name="body_2.zip"
        )
        assert resolved is None


def test_known_version_updates_inherit_recipe():
    """Archives with semantic version suffixes inherit recipes across updates."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_ver_") as tmpdir:
        cm = ConnectionManager(Path(tmpdir) / "test.sqlite")
        repo = _init_repo(cm)

        # Both mod-v1.zip and mod-v2.zip normalize to "mod"
        assert repo._clean_archive_stem("mod-v1.zip") == "mod"
        assert repo._clean_archive_stem("mod-v2.zip") == "mod"
        assert repo._clean_archive_stem("mod-1.0.0.zip") == "mod"
        assert repo._clean_archive_stem("mod-1.1.0.zip") == "mod"

        rec = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=TEST_UID,
            variant_key=StagingRecipe.make_variant_key("Example", "mod-v1.zip"),
            source_archive_name="mod-v1.zip",
            excluded_patterns=["optional/*"],
        )
        repo.save_recipe(rec)

        # Resolving for mod-v2.zip inherits mod-v1.zip's recipe
        resolved = repo.resolve_active_recipe(
            TEST_GAME, TEST_UID, title="Example", file_name="mod-v2.zip"
        )
        assert resolved is not None
        assert resolved.excluded_patterns == ["optional/*"]


def test_explicit_provider_update_lineage_preferred():
    """Explicit update records in mod_file_updates link distinct archive names."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_lineage_") as tmpdir:
        cm = ConnectionManager(Path(tmpdir) / "test.sqlite")
        repo = _init_repo(cm)
        with cm.get_connection() as conn:
            conn.execute(
                """INSERT INTO mod_file_updates
                   (game_id, mod_uid, old_file_id, new_file_id, old_file_name, new_file_name)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (TEST_GAME, TEST_UID, "10", "20", "legacy_package.zip", "modern_suite.zip"),
            )

        rec = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=TEST_UID,
            variant_key=StagingRecipe.make_variant_key("Example", "legacy_package.zip"),
            source_archive_name="legacy_package.zip",
            folder_mappings={"OldSrc": "NewTgt"},
        )
        repo.save_recipe(rec)

        resolved = repo.resolve_active_recipe(
            TEST_GAME, TEST_UID, title="Example", file_name="modern_suite.zip"
        )
        assert resolved is not None
        assert resolved.folder_mappings == {"OldSrc": "NewTgt"}


# -------------------------------------------------------------------------
# Scope Precedence & Profile Overrides
# -------------------------------------------------------------------------


def test_compatible_profile_override_prioritized_over_exact_global_fallback():
    """A compatible profile override takes precedence over an exact global candidate."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_override_") as tmpdir:
        cm = ConnectionManager(Path(tmpdir) / "test.sqlite")
        repo = _init_repo(cm)

        # Profile A has an override for v1
        repo.save_recipe(
            StagingRecipe(
                game_id=TEST_GAME,
                mod_uid=TEST_UID,
                profile_id="profile_a",
                variant_key=StagingRecipe.make_variant_key("Example", "mod-v1.zip"),
                source_archive_name="mod-v1.zip",
                excluded_patterns=["profile_a_only/*"],
            )
        )

        # Global scope has an exact recipe for v2
        repo.save_recipe(
            StagingRecipe(
                game_id=TEST_GAME,
                mod_uid=TEST_UID,
                variant_key=StagingRecipe.make_variant_key("Example", "mod-v2.zip"),
                source_archive_name="mod-v2.zip",
                excluded_patterns=["global_default/*"],
            )
        )

        # Resolving for profile_a with file mod-v2.zip must resolve profile_a's compatible override
        resolved = repo.resolve_active_recipe(
            TEST_GAME, TEST_UID, profile_id="profile_a", title="Example", file_name="mod-v2.zip"
        )
        assert resolved is not None
        assert resolved.profile_id == "profile_a"
        assert resolved.excluded_patterns == ["profile_a_only/*"]


def test_incompatible_profile_recipe_rejected_falling_back_to_global():
    """An incompatible recipe in profile scope is rejected and falls back to global scope."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_incomp_") as tmpdir:
        cm = ConnectionManager(Path(tmpdir) / "test.sqlite")
        repo = _init_repo(cm)

        # Profile A has a recipe for an unrelated mod archive
        repo.save_recipe(
            StagingRecipe(
                game_id=TEST_GAME,
                mod_uid=TEST_UID,
                profile_id="profile_a",
                variant_key=StagingRecipe.make_variant_key("Example", "unrelated_pkg.zip"),
                source_archive_name="unrelated_pkg.zip",
                excluded_patterns=["unrelated/*"],
            )
        )

        # Global has exact recipe for mod-v2.zip
        repo.save_recipe(
            StagingRecipe(
                game_id=TEST_GAME,
                mod_uid=TEST_UID,
                variant_key=StagingRecipe.make_variant_key("Example", "mod-v2.zip"),
                source_archive_name="mod-v2.zip",
                excluded_patterns=["global_v2/*"],
            )
        )

        # Querying for mod-v2.zip under profile_a rejects unrelated_pkg.zip and resolves global
        resolved = repo.resolve_active_recipe(
            TEST_GAME, TEST_UID, profile_id="profile_a", title="Example", file_name="mod-v2.zip"
        )
        assert resolved is not None
        assert resolved.profile_id == ""
        assert resolved.excluded_patterns == ["global_v2/*"]


# -------------------------------------------------------------------------
# Empty FOMOD Selections Persistence & Replay
# -------------------------------------------------------------------------


def test_empty_fomod_selections_replays_required_files():
    """An empty FOMOD selection {} replays required files and prunes unselected components."""
    with tempfile.TemporaryDirectory(prefix="dmm_test_fomod_replay_") as tmpdir:
        staging_dir = Path(tmpdir) / "staging"
        fomod_dir = staging_dir / "fomod"
        variants_dir = staging_dir / "variants"
        variants_dir.mkdir(parents=True)
        fomod_dir.mkdir(parents=True)

        (variants_dir / "required.bin").write_text("required_payload", encoding="utf-8")
        (variants_dir / "unselected.bin").write_text("unselected_payload", encoding="utf-8")
        (fomod_dir / "ModuleConfig.xml").write_text(
            """<config>
  <moduleName>Test Module</moduleName>
  <requiredInstallFiles>
    <file source="variants/required.bin" destination="data/required.bin" />
  </requiredInstallFiles>
</config>""",
            encoding="utf-8",
        )

        svc = StagingRecipeService(None)
        recipe = StagingRecipe(
            game_id=TEST_GAME,
            mod_uid=TEST_UID,
            recipe_type=RecipeType.FOMOD,
            fomod_selections={},
        )

        remaining = svc.apply_recipe_to_staging(staging_dir, recipe)
        rel_paths = sorted(p.relative_to(staging_dir).as_posix() for p in remaining)
        assert rel_paths == ["data/required.bin"]
        assert (staging_dir / "data" / "required.bin").read_text(
            encoding="utf-8"
        ) == "required_payload"
        assert not (staging_dir / "variants" / "unselected.bin").exists()
        assert (staging_dir / ".dmm_fomod" / "ModuleConfig.xml").exists()


def test_derive_recipe_type_preserves_fomod_for_empty_selections():
    """derive_recipe_type retains FOMOD/HYBRID when initialized with empty selections."""
    fomod_rec = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FOMOD,
        fomod_selections={},
    )
    assert fomod_rec.derive_recipe_type() == RecipeType.FOMOD
    assert StagingRecipe.from_json(fomod_rec.to_json()).fomod_selections == {}

    hybrid_rec = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FILE_FILTER,
        fomod_selections={},
        root_subfolder="VariantA",
    )
    assert hybrid_rec.derive_recipe_type() == RecipeType.HYBRID

    filter_rec = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["junk/*"],
    )
    assert filter_rec.fomod_selections is None
    assert filter_rec.derive_recipe_type() == RecipeType.FILE_FILTER
    assert filter_rec.to_dict()["fomod_selections"] is None
    restored_filter = StagingRecipe.from_json(filter_rec.to_json())
    assert restored_filter.fomod_selections is None
    assert restored_filter.derive_recipe_type() == RecipeType.FILE_FILTER

    folder_map_rec = StagingRecipe.from_dict(
        {
            "game_id": TEST_GAME,
            "mod_uid": TEST_UID,
            "folder_mappings": {"src": "dst"},
        }
    )
    assert folder_map_rec.fomod_selections is None
    assert folder_map_rec.derive_recipe_type() == RecipeType.FOLDER_MAP


@pytest.mark.gui
def test_lifecycle_actions_succeed_when_existing_fomod_selections_is_none(
    tmp_path: Path,
) -> None:
    """Variant and file-filter actions succeed when existing fomod_selections is None."""
    from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)
    archive = dl_dir / "mod.zip"
    archive.write_bytes(b"dummy")

    existing_recipe = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="InitialVariant",
        excluded_patterns=["old.txt"],
        fomod_selections=None,
        source_archive_name="mod.zip",
    )
    assert existing_recipe.fomod_selections is None

    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "p1"}
    manager.resolve_staging_recipe.return_value = existing_recipe

    ctrl = SimpleNamespace(
        manager=manager,
        window=MagicMock(),
        show_toast=MagicMock(),
    )
    mod_item = SimpleNamespace(
        mod_uid=TEST_UID,
        title="Test Mod",
        active_file_name="mod.zip",
        active_status=ModStatus.STAGED,
    )

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_config",
            return_value=SimpleNamespace(get_game_download_dir=lambda _: dl_dir),
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_mod_staging_dir",
            return_value=staging_dir,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, *_, heavy=False: task(),
        ),
    ):
        LifecycleActionsMixin.apply_variant_selection(ctrl, TEST_GAME, mod_item, "VariantB")
        variant_saved = manager.apply_and_save_recipe.call_args.args[0]
        assert variant_saved.root_subfolder == "VariantB"
        assert variant_saved.fomod_selections is None
        assert variant_saved.recipe_type == RecipeType.FILE_FILTER
        assert variant_saved.to_dict()["fomod_selections"] is None

        manager.apply_and_save_recipe.reset_mock()
        LifecycleActionsMixin.apply_file_filter_selection(
            ctrl, TEST_GAME, mod_item, ["new_excl.txt"]
        )
        filter_saved = manager.apply_and_save_recipe.call_args.args[0]
        assert filter_saved.excluded_patterns == ["literal:new_excl.txt"]
        assert filter_saved.root_subfolder == "InitialVariant"
        assert filter_saved.fomod_selections is None
        assert filter_saved.recipe_type == RecipeType.FILE_FILTER
        assert filter_saved.to_dict()["fomod_selections"] is None


# -------------------------------------------------------------------------
# Candidate-Archive Drift Evaluation & Fail-Closed Auto-Switch
# -------------------------------------------------------------------------


def test_removed_root_subfolder_blocks_auto_switch():
    """When a new version candidate omits a recipe's root_subfolder, auto-switch blocks."""
    mgr = MagicMock()
    mgr.resolve_staging_recipe.return_value = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FILE_FILTER,
        root_subfolder="OldVariant",
    )
    mgr.staging_recipe_service = StagingRecipeService(MagicMock())
    scheduler = PostDownloadScheduler(mgr)

    events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: events.append(e))

    try:
        # Candidate archive files do not contain OldVariant
        with tempfile.TemporaryDirectory(prefix="dmm_test_drift_root_") as tmpdir:
            archive_path = Path(tmpdir) / "mod-v2.zip"
            with zipfile.ZipFile(archive_path, "w") as zf:
                zf.writestr("NewVariant/payload.bin", "content")

            result = scheduler._execute_version_switch(
                TEST_GAME,
                TEST_UID,
                "Example",
                "mod-v1.zip",
                "mod-v2.zip",
                "Enabled",
                [],
                archive_path=archive_path,
            )
            assert result is False
            assert mgr.stage_mod.call_count == 0
            assert len(events) == 1
            assert events[0].success is False
            assert events[0].recipe_drift is True
            assert "OldVariant" in events[0].drift_reason
    finally:
        unsub()
        scheduler.shutdown()


def test_missing_folder_mapping_source_blocks_auto_switch():
    """Missing folder_mappings source in new candidate archive blocks auto-switch."""
    mgr = MagicMock()
    mgr.resolve_staging_recipe.return_value = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"MissingFolder": "archive/pc/mod"},
    )
    mgr.staging_recipe_service = StagingRecipeService(MagicMock())
    scheduler = PostDownloadScheduler(mgr)

    events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, events.append)
    try:
        with tempfile.TemporaryDirectory(prefix="dmm_test_drift_map_") as tmpdir:
            archive_path = Path(tmpdir) / "mod-v2.zip"
            with zipfile.ZipFile(archive_path, "w") as zf:
                zf.writestr("OtherFolder/payload.bin", "content")

            result = scheduler._execute_version_switch(
                TEST_GAME,
                TEST_UID,
                "Example",
                "mod-v1.zip",
                "mod-v2.zip",
                "Enabled",
                [],
                archive_path=archive_path,
            )
            assert result is False
            assert mgr.stage_mod.call_count == 0
            assert len(events) == 1 and events[0].recipe_drift
            assert "MissingFolder" in events[0].drift_reason
    finally:
        unsub()
        scheduler.shutdown()


def test_newly_required_fomod_group_constraint_blocks_auto_switch():
    """A required FOMOD group constraint without user selection blocks auto-switch."""
    svc = StagingRecipeService(MagicMock())
    recipe = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Step 1": []},
    )

    group = FOMODGroup(
        name="Body Type",
        group_type="SelectExactlyOne",
        plugins=[FOMODPlugin(name="Slim"), FOMODPlugin(name="Muscular")],
    )
    step = FOMODStep(name="Step 1", groups=[group])
    new_fomod_config = FOMODConfig(module_name="Test", steps=[step])

    drift_result = svc.evaluate_update_drift(
        recipe,
        ["fomod/ModuleConfig.xml", "Slim/file.bin", "Muscular/file.bin"],
        new_fomod_config,
    )
    assert drift_result.has_drift is True
    assert drift_result.is_applicable is False
    assert any("SelectExactlyOne" in note for note in drift_result.notes)


def test_evaluation_failure_blocks_auto_switch_fail_closed():
    """Exceptions during drift evaluation block auto-switch without deploying or advancing state."""
    mgr = MagicMock()
    mgr.resolve_staging_recipe.return_value = StagingRecipe(
        game_id=TEST_GAME,
        mod_uid=TEST_UID,
        recipe_type=RecipeType.FILE_FILTER,
    )
    mock_svc = MagicMock()
    mock_svc.evaluate_recipe_drift.side_effect = RuntimeError("Disk I/O failure during inspection")
    mgr.staging_recipe_service = mock_svc
    scheduler = PostDownloadScheduler(mgr)

    events: list[ModVersionSwitched] = []
    unsub = event_bus.subscribe(ModVersionSwitched, lambda e: events.append(e))

    try:
        result = scheduler._execute_version_switch(
            TEST_GAME, TEST_UID, "Example", "mod-v1.zip", "mod-v2.zip", "Enabled", []
        )
        assert result is False
        assert mgr.stage_mod.call_count == 0
        assert len(events) == 1
        assert events[0].success is False
        assert "Recipe drift evaluation failed" in events[0].reason
    finally:
        unsub()
        scheduler.shutdown()
