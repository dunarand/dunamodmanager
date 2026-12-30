"""Unit tests for staging recipe transformation planning, validation, and execution parity."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.services.recipe_plan import (
    FolderMappingCollisionError,
    FolderMappingOverlapError,
    InvalidFolderMappingError,
    PlannedTransformation,
    build_transformation_plan,
    normalize_rel_path,
    validate_folder_mappings,
)
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService

TEST_MOD_UID = "11111111-1111-4111-8111-111111111111"


def test_normalize_rel_path_traversal_rejection() -> None:
    """Relative path normalization must reject path traversal and absolute roots."""
    assert normalize_rel_path("foo/bar") == "foo/bar"
    assert normalize_rel_path("foo\\bar\\baz") == "foo/bar/baz"
    assert normalize_rel_path("  foo/bar/  ") == "foo/bar"

    with pytest.raises(InvalidFolderMappingError, match="Path traversal"):
        normalize_rel_path("../escape")

    with pytest.raises(InvalidFolderMappingError, match="Path traversal"):
        normalize_rel_path("nested/../../escape")

    with pytest.raises(InvalidFolderMappingError, match="Absolute paths"):
        normalize_rel_path("/root/abs")


def test_descendant_target_rejected_and_files_preserved(tmp_path: Path) -> None:
    """
    Mapping a source directory into its own descendant must fail validation
    and leave files byte-for-byte untouched on disk without data loss.
    """
    staging_dir = tmp_path / "staging_descendant"
    src_dir = staging_dir / "source"
    src_dir.mkdir(parents=True)
    payload_file = src_dir / "payload.bin"
    payload_content = b"CRITICAL_MOD_DATA_BYTES"
    payload_file.write_bytes(payload_content)

    invalid_mappings = {"source": "source/nested"}

    # Validation alone fails-closed
    with pytest.raises(
        InvalidFolderMappingError, match="destination 'source/nested' is inside source 'source'"
    ):
        validate_folder_mappings(invalid_mappings)

    # Execution service fails-closed upfront without touching files
    service = StagingRecipeService(MagicMock())
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=invalid_mappings,
    )

    with pytest.raises(InvalidFolderMappingError):
        service.apply_recipe_to_staging(staging_dir, recipe)

    # Verify staging payload remains byte-for-byte intact
    assert payload_file.exists()
    assert payload_file.read_bytes() == payload_content
    assert not (staging_dir / "source" / "nested").exists()


def test_mapping_cycles_rejected() -> None:
    """Directed cyclic dependencies (A -> B -> A) must be detected and rejected."""
    # 2-step cycle
    with pytest.raises(FolderMappingOverlapError, match="Mapping cycle detected"):
        validate_folder_mappings({"dir_a": "dir_b", "dir_b": "dir_a"})

    # 3-step cycle
    with pytest.raises(FolderMappingOverlapError, match="Mapping cycle detected"):
        validate_folder_mappings({"dir_a": "dir_b", "dir_b": "dir_c", "dir_c": "dir_a"})


def test_overlapping_sources_rejected() -> None:
    """Overlapping parent/child sources must be detected and rejected."""
    with pytest.raises(FolderMappingOverlapError, match="Overlapping folder mapping sources"):
        validate_folder_mappings({"parent": "out_a", "parent/child": "out_b"})

    with pytest.raises(FolderMappingOverlapError, match="Overlapping folder mapping sources"):
        validate_folder_mappings({"parent/child": "out_b", "parent": "out_a"})


def test_destination_collisions_rejected() -> None:
    """Multiple sources colliding onto the same destination path must be rejected."""
    files = ["src_one/file.bin", "src_two/file.bin"]
    colliding_mappings = {"src_one": "output", "src_two": "output"}

    with pytest.raises(FolderMappingCollisionError, match="Destination collision detected"):
        validate_folder_mappings(colliding_mappings, staged_files=files)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=colliding_mappings,
    )
    with pytest.raises(FolderMappingCollisionError):
        build_transformation_plan(files, recipe)


def test_root_elevation_parity_between_plan_and_disk(tmp_path: Path) -> None:
    """
    Root variant elevation must discard unselected assets consistently
    in both preview transformation plan and actual disk execution.
    """
    staging_dir = tmp_path / "staging_elevation"
    variant_a = staging_dir / "Variant_A" / "mods"
    variant_a.mkdir(parents=True)
    (variant_a / "chosen.bin").write_text("chosen")

    variant_b = staging_dir / "Variant_B" / "mods"
    variant_b.mkdir(parents=True)
    (variant_b / "alternate.bin").write_text("alternate")

    companion_file = staging_dir / "shared_companion.bin"
    companion_file.write_text("companion")

    input_files = [
        "Variant_A/mods/chosen.bin",
        "Variant_B/mods/alternate.bin",
        "shared_companion.bin",
    ]

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        root_subfolder="Variant_A",
    )

    # 1. Preview transformation plan
    plan: PlannedTransformation = build_transformation_plan(input_files, recipe)
    assert plan.resulting_files == ["mods/chosen.bin"]
    assert "shared_companion.bin" in plan.dropped_files
    assert "Variant_B/mods/alternate.bin" in plan.dropped_files

    # 2. Actual disk execution via StagingRecipeService
    service = StagingRecipeService(MagicMock())
    actual_staged_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rel_paths = sorted(p.relative_to(staging_dir).as_posix() for p in actual_staged_paths)

    # 3. Assert 100% parity between preview plan and disk execution
    assert plan.resulting_files == actual_rel_paths == ["mods/chosen.bin"]
    assert not (staging_dir / "shared_companion.bin").exists()
    assert not (staging_dir / "Variant_B").exists()


def test_build_transformation_plan_large_folder_mapping_accuracy() -> None:
    """Large folder-mapping plans preserve source-to-dest mapping, filtering, and collisions."""
    files = [f"wrapper/pack/sub_{i % 10}/item_{i:04d}.bin" for i in range(600)]
    files.extend(["wrapper/.dmm_staged", "wrapper/outside.txt", "unrelated/drop.bin"])

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        root_subfolder="wrapper",
        folder_mappings={"pack": "mapped_out", "outside.txt": "outside.txt"},
        excluded_patterns=["*item_0000.bin"],
    )

    plan = build_transformation_plan(files, recipe)
    assert len(plan.resulting_files) == 600  # 599 kept pack files + outside.txt
    assert "outside.txt" in plan.resulting_files
    assert "mapped_out/sub_0/item_0000.bin" in plan.dropped_files
    assert "unrelated/drop.bin" in plan.dropped_files
    assert ".dmm_staged" not in plan.resulting_files
    assert (
        plan.source_to_dest["wrapper/pack/sub_7/item_0597.bin"] == "mapped_out/sub_7/item_0597.bin"
    )
    assert plan.source_to_dest["wrapper/outside.txt"] == "outside.txt"

    colliding_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings={"a": "merged", "b": "merged"},
    )
    with pytest.raises(FolderMappingCollisionError, match="Destination collision detected"):
        build_transformation_plan(["a/dup.bin", "b/dup.bin"], colliding_recipe)


def test_build_transformation_plan_skips_invalid_targets_and_allows_dot_paths() -> None:
    """Invalid mapping targets are skipped rather than mapped to root, and '.' stays valid."""
    from dunamodmanager.core.services.recipe_plan import (
        InvalidFolderMappingError,
        normalize_rel_path,
    )

    assert normalize_rel_path(".", strict=True) == "."
    assert normalize_rel_path("./data", strict=True) == "./data"
    with pytest.raises(InvalidFolderMappingError):
        normalize_rel_path("../escape", strict=True)
    with pytest.raises(InvalidFolderMappingError):
        normalize_rel_path("sub/../escape", strict=True)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings={
            "pkg": "../escape",
            "other": "/abs/path",
            "valid_src": "valid_dst",
        },
    )
    plan = build_transformation_plan(
        ["dup.bin", "pkg/dup.bin", "other/dup.bin", "valid_src/item.bin"],
        recipe,
    )
    assert sorted(plan.resulting_files) == [
        "dup.bin",
        "other/dup.bin",
        "pkg/dup.bin",
        "valid_dst/item.bin",
    ]
    assert plan.source_to_dest["pkg/dup.bin"] == "pkg/dup.bin"
    assert plan.source_to_dest["other/dup.bin"] == "other/dup.bin"
    assert plan.source_to_dest["valid_src/item.bin"] == "valid_dst/item.bin"


def test_dot_root_target_normalizes_files_and_dirs_in_plan_and_execution(tmp_path: Path) -> None:
    """Mapping files or directories to '.' produces root-relative paths without './' prefixes."""
    staging_dir = tmp_path / "staging_dot_root"
    (staging_dir / "nested").mkdir(parents=True)
    (staging_dir / "nested" / "MyMod.pak").write_bytes(b"pak")
    (staging_dir / "wrapper" / "sub").mkdir(parents=True)
    (staging_dir / "wrapper" / "sub" / "extra.bin").write_bytes(b"bin")
    (staging_dir / "pack").mkdir(parents=True)
    (staging_dir / "pack" / "asset.txt").write_text("asset")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings={
            "nested/MyMod.pak": ".",
            "wrapper": ".",
            "pack": "pack",
        },
    )

    plan = build_transformation_plan(
        ["nested/MyMod.pak", "wrapper/sub/extra.bin", "pack/asset.txt"],
        recipe,
    )
    assert sorted(plan.resulting_files) == [
        "MyMod.pak",
        "pack/asset.txt",
        "sub/extra.bin",
    ]
    assert plan.source_to_dest["nested/MyMod.pak"] == "MyMod.pak"
    assert plan.source_to_dest["wrapper/sub/extra.bin"] == "sub/extra.bin"

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == plan.resulting_files
    assert (staging_dir / "MyMod.pak").read_bytes() == b"pak"
    assert (staging_dir / "sub" / "extra.bin").read_bytes() == b"bin"


@pytest.mark.parametrize(
    "target_dir",
    [
        "mods/Author's HUD & [v2.0] (Fixed)",
        "mods/MyMod v1.2",
        "mods/Author.UI",
    ],
)
def test_dotted_directory_target_routes_multiple_files_without_collision(
    tmp_path: Path, target_dir: str
) -> None:
    """Multiple files routed to a dotted/versioned directory target must stay inside it."""
    staging_dir = tmp_path / "staging_multi_dotted"
    staging_dir.mkdir(parents=True)
    (staging_dir / "init.lua").write_text("return true", encoding="utf-8")
    (staging_dir / "config.json").write_text("{}", encoding="utf-8")

    files = ["init.lua", "config.json"]
    mappings = {
        "init.lua": target_dir,
        "config.json": target_dir,
    }

    validate_folder_mappings(mappings, staged_files=files, strict=True)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=mappings,
    )
    plan = build_transformation_plan(files, recipe)
    expected = sorted([f"{target_dir}/init.lua", f"{target_dir}/config.json"])
    assert plan.resulting_files == expected
    assert plan.source_to_dest == {
        "init.lua": f"{target_dir}/init.lua",
        "config.json": f"{target_dir}/config.json",
    }

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == expected
    assert (staging_dir / target_dir / "init.lua").read_text(encoding="utf-8") == "return true"
    assert (staging_dir / target_dir / "config.json").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize(
    "target_dir",
    [
        "mods/Author's HUD & [v2.0] (Fixed)",
        "mods/MyMod v1.2",
        "mods/MyMod.v2",
    ],
)
def test_dotted_directory_target_routes_single_file_into_directory(
    tmp_path: Path, target_dir: str
) -> None:
    """A single file routed to a dotted/versioned directory must not be silently renamed."""
    staging_dir = tmp_path / "staging_single_dotted"
    staging_dir.mkdir(parents=True)
    (staging_dir / "init.lua").write_text("print('ok')", encoding="utf-8")

    files = ["init.lua"]
    mappings = {"init.lua": target_dir}

    validate_folder_mappings(mappings, staged_files=files, strict=True)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=mappings,
    )
    plan = build_transformation_plan(files, recipe)
    expected_dest = f"{target_dir}/init.lua"
    assert plan.resulting_files == [expected_dest]
    assert plan.source_to_dest == {"init.lua": expected_dest}

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == [expected_dest]
    assert (staging_dir / expected_dest).read_text(encoding="utf-8") == "print('ok')"


def test_file_rename_target_and_trailing_slash_directory_parity(tmp_path: Path) -> None:
    """Same-extension file renames remain supported while trailing slashes force directories."""
    staging_dir = tmp_path / "staging_rename"
    (staging_dir / "Loose").mkdir(parents=True)
    (staging_dir / "Loose" / "old.lua").write_text("renamed", encoding="utf-8")
    (staging_dir / "dir_target.lua").write_text("in_dir", encoding="utf-8")

    files = ["Loose/old.lua", "dir_target.lua"]
    mappings = {
        "Loose/old.lua": "scripts/new.lua",
        "dir_target.lua": "mods/MyMod.lua/",
    }

    validate_folder_mappings(mappings, staged_files=files, strict=True)

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=mappings,
    )
    plan = build_transformation_plan(files, recipe)
    assert plan.resulting_files == ["mods/MyMod.lua/dir_target.lua", "scripts/new.lua"]
    assert plan.source_to_dest == {
        "Loose/old.lua": "scripts/new.lua",
        "dir_target.lua": "mods/MyMod.lua/dir_target.lua",
    }

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == plan.resulting_files
    assert (staging_dir / "scripts" / "new.lua").read_text(encoding="utf-8") == "renamed"
    assert (staging_dir / "mods" / "MyMod.lua" / "dir_target.lua").read_text(
        encoding="utf-8"
    ) == "in_dir"

    # Two distinct files renamed to the exact same file target must still collide
    colliding_renames = {
        "a.lua": "scripts/out.lua",
        "b.lua": "scripts/out.lua",
    }
    with pytest.raises(FolderMappingCollisionError, match="Destination collision detected"):
        validate_folder_mappings(colliding_renames, staged_files=["a.lua", "b.lua"])
    with pytest.raises(FolderMappingCollisionError, match="Destination collision detected"):
        build_transformation_plan(
            ["a.lua", "b.lua"],
            StagingRecipe(
                game_id="test_game",
                mod_uid=TEST_MOD_UID,
                folder_mappings=colliding_renames,
            ),
        )


def test_directory_target_matching_one_file_extension_stays_directory_for_all_siblings(
    tmp_path: Path,
) -> None:
    """When sibling files target the same folder whose name ends like one file's suffix."""
    staging_dir = tmp_path / "staging_shared_ext_dir"
    staging_dir.mkdir(parents=True)
    (staging_dir / "init.lua").write_text("lua", encoding="utf-8")
    (staging_dir / "config.json").write_text("{}", encoding="utf-8")

    files = ["init.lua", "config.json"]
    mappings = {
        "init.lua": "mods/MyMod.lua",
        "config.json": "mods/MyMod.lua",
    }
    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=TEST_MOD_UID,
        folder_mappings=mappings,
    )

    plan = build_transformation_plan(files, recipe)
    expected = ["mods/MyMod.lua/config.json", "mods/MyMod.lua/init.lua"]
    assert plan.resulting_files == expected

    service = StagingRecipeService(MagicMock())
    actual_paths = service.apply_recipe_to_staging(staging_dir, recipe)
    actual_rels = sorted(p.relative_to(staging_dir).as_posix() for p in actual_paths)
    assert actual_rels == expected
