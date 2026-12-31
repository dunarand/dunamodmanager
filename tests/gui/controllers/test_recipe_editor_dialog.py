"""Tests for RecipeEditorDialog, component-grouped file selection, and lifecycle integration."""

from __future__ import annotations

import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from gi.repository import Gtk, Pango  # type: ignore

from dunamodmanager.core import archive
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.models import DeploymentRule, TargetRootConfig
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.main_window import MainWindow
from dunamodmanager.gui.models import ModItem
from dunamodmanager.gui.recipe_editor_dialog import RecipeEditorDialog
from tests.async_helpers import find_widgets


@pytest.fixture(autouse=True)
def sync_bg_run():
    """Ensure run_in_background runs synchronously by default in controller tests."""

    def _sync(task, on_success=None, on_error=None):
        try:
            res = task()
            if on_success:
                on_success(res)
        except Exception as e:
            if on_error:
                on_error(e)
            else:
                raise

    with patch("dunamodmanager.gui.recipe_editor_dialog.run_in_background", side_effect=_sync):
        yield


def test_recipe_editor_refuses_an_oversized_archive_and_keeps_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staged = tmp_path / "staging"
    staged.mkdir()
    prior = staged / "payload.bin"
    prior.write_bytes(b"prior")
    path = tmp_path / "mod.zip"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("first.bin", b"x")
        package.writestr("second.bin", b"y")
    monkeypatch.setattr(archive, "MAX_FILES", 1)
    monkeypatch.setattr(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir", lambda *a, **kw: staged
    )
    manager = MagicMock()
    manager.get_active_profile.return_value = {"profile_id": "fixture"}
    manager.resolve_staging_recipe.return_value = None
    manager.config.get_game_download_dir.return_value = tmp_path
    parent = Gtk.Window()
    item = ModItem(
        mod_uid="11111111-1111-4111-8111-111111111111",
        title="Fixture",
        active_file_name=path.name,
    )
    dialog = RecipeEditorDialog(
        parent=parent, manager=manager, game_name="test_game", mod_item=item
    )
    try:
        assert dialog._main_stack.get_visible_child_name() == "error"
        assert not dialog._btn_save_recipe.get_sensitive()
        assert prior.read_bytes() == b"prior"
    finally:
        dialog.destroy()
        parent.destroy()


def test_recipe_editor_dialog_categories_and_custom_mapping(tmp_path: Path) -> None:
    """Verify RecipeEditorDialog handles multi-category packs, loose mappings, and preview."""
    staging_dir = tmp_path / "staging_sample"
    staging_dir.mkdir(parents=True)

    # 1. Category: Exterior color (options Blue & Red with deployable structure)
    blue_dir = staging_dir / "Exterior color" / "Blue" / "archive" / "pc" / "mod"
    blue_dir.mkdir(parents=True)
    (blue_dir / "sample_blue.archive").write_text("blue")

    red_dir = staging_dir / "Exterior color" / "Red" / "archive" / "pc" / "mod"
    red_dir.mkdir(parents=True)
    (red_dir / "sample_red.archive").write_text("red")

    # 2. Category: Wheel color (option Orange with loose file, no game parent)
    orange_dir = staging_dir / "Wheel color" / "Orange"
    orange_dir.mkdir(parents=True)
    (orange_dir / "orange_wheel.archive").write_text("orange")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["archive/pc/mod"]

    mod_item = ModItem(
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        source="nexus",
        provider_mod_id="123",
        title="Sample Vehicle ColorPack",
        active_file_name="sample.zip",
        files=[{"file_name": "sample.zip", "status": ModStatus.STAGED}],
    )
    parent_win = Gtk.Window()
    applied_recipes: list[StagingRecipe] = []

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="Test Game",
            mod_item=mod_item,
            on_applied_callback=lambda r: applied_recipes.append(r),
        )

        try:
            # Verify category discovery:
            # Exterior color has proper game-path structure → registered as a category.
            # Wheel color has a loose .archive directly in the option dir (no archive/pc/mod
            # subdir) → correctly excluded from the auto-category section; handled via
            # custom mappings instead.
            assert "Exterior color" in dlg._discovered_categories
            assert "Wheel color" not in dlg._discovered_categories
            assert dlg._discovered_categories["Exterior color"] == ["Blue", "Red"]

            # Initially no selection is made, so nothing deployable
            simulated, is_ready = dlg._calculate_simulated_files()
            assert is_ready is False
            assert dlg._btn_save_and_deploy.get_sensitive() is False

            # Select Exterior color -> Blue (index 1)
            ext_combo = dlg._category_combos["Exterior color"]
            ext_combo.set_selected(1)  # 0 is None, 1 is Blue
            dlg._on_category_choice_changed(ext_combo, None, "Exterior color", ["Blue", "Red"])

            # Now blue.archive is simulated under archive/pc/mod
            simulated, is_ready = dlg._calculate_simulated_files()
            assert is_ready is True
            assert any(dest == "archive/pc/mod/sample_blue.archive" for _, dest, _ in simulated)
            # Red should be cleaned/excluded
            assert not any("sample_red" in dest for _, dest, _ in simulated)

            # Add custom mapping for loose wheel file via direct attribute (expander radio
            # selection is a UI interaction; setting _selected_source_item directly is the
            # appropriate integration-test boundary).
            dlg._selected_source_item = "Wheel color/Orange/orange_wheel.archive"
            dlg._target_combo.set_selected(0)  # archive/pc/mod
            dlg._on_add_mapping_clicked(MagicMock())

            assert "Wheel color/Orange/orange_wheel.archive" in dlg._folder_mappings
            assert (
                dlg._folder_mappings["Wheel color/Orange/orange_wheel.archive"] == "archive/pc/mod"
            )

            # Check updated simulation
            simulated, is_ready = dlg._calculate_simulated_files()
            assert is_ready is True
            assert any(dest == "archive/pc/mod/orange_wheel.archive" for _, dest, _ in simulated)

            # Apply and Deploy
            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=True)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert mock_manager.apply_and_save_recipe.call_args.kwargs["deploy"] is True
            assert saved_recipe.recipe_type == RecipeType.FOLDER_MAP
            assert "Exterior color/Blue" in saved_recipe.folder_mappings
            assert "Wheel color/Orange/orange_wheel.archive" in saved_recipe.folder_mappings
            assert "Exterior color" in saved_recipe.excluded_patterns
            assert "Wheel color" in saved_recipe.excluded_patterns
            assert dlg._status_icon.get_icon_name() == icons.BADGE_CHECK
            assert len(applied_recipes) == 1
            assert mod_item.active_status == ModStatus.ENABLED
            assert mod_item.files[0]["status"] == ModStatus.ENABLED
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_mod_configuration_section_component_grouped_selection(tmp_path: Path, monkeypatch) -> None:
    """Verify unified Details Pane file tree hides dir markers and wires Apply File Changes."""
    from dunamodmanager.gui.mod_details.pane import ModDetailsPane

    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.configuration_section.run_in_background",
        lambda task, on_success, on_error: on_success(task()),
    )
    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid="2ce0bb96-676f-55d4-9761-cded72bb9d14",
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["Option_B/mesh3.mesh"],
    )
    mock_manager.detect_variant_folders.return_value = []

    item = ModItem(
        mod_uid="2ce0bb96-676f-55d4-9761-cded72bb9d14",
        source="nexus",
        provider_mod_id="456",
        title="Component Mod",
        active_file_name="comp.zip",
    )
    # Staging only has active files (Option_B/mesh3.mesh was deleted by previous exclusion);
    # unified tree must still surface Option_B/mesh3.mesh as unchecked so it can be re-enabled.
    staged_entries = [
        "Option_A/",
        "Option_A/mesh1.mesh",
        "Option_A/mesh2.mesh",
        "loose.txt",
    ]
    item.cached_staged_entries = list(staged_entries)

    root_win = Gtk.Window()
    root_win.mod_actions = MagicMock()
    pane = ModDetailsPane(manager=mock_manager, is_popup=True, window=root_win)

    try:
        staging_dir = tmp_path / "staging_456"
        staging_dir.mkdir(parents=True)
        with patch(
            "dunamodmanager.gui.mod_details.configuration_section.get_mod_staging_dir",
            return_value=staging_dir,
        ):
            pane.current_item = item
            pane.view_stack.set_visible_child_name("files")
            pane._render_file_tree(item, staged_entries, is_staged=True)
            pane.config_section.bind_item(item, "test_game")

            # Dedicated Recipe Editor button row check
            assert pane.config_section._recipe_editor_btn_row.get_visible() is True
            assert isinstance(pane.config_section._recipe_editor_btn_row, Gtk.ListBoxRow)
            assert pane.config_section._btn_open_recipe_editor.get_parent() is not None

            # Unified tree shows 4 total files (3 staged + 1 previously excluded), no dir markers
            assert pane._file_widget is not None
            assert set(pane._file_widget._file_checks) == {
                "Option_A/mesh1.mesh",
                "Option_A/mesh2.mesh",
                "Option_B/mesh3.mesh",
                "loose.txt",
            }
            assert "Option_A/" not in pane._file_widget._file_checks
            # Previously excluded file is visible and unchecked
            ex_check, _ = pane._file_widget._file_checks["Option_B/mesh3.mesh"]
            assert ex_check.get_active() is False
            assert pane._tree_header.get_subtitle() == "3 of 4 files active"
            assert pane._btn_apply_files.get_sensitive() is False

            # Deselect All & Select All
            pane._on_deselect_all_files(MagicMock())
            assert len(pane._tree_pending_exclusions) == 4
            assert pane._btn_apply_files.get_sensitive() is True

            pane._on_select_all_files(MagicMock())
            assert len(pane._tree_pending_exclusions) == 0
            assert pane._btn_apply_files.get_sensitive() is True

            # Clicking Apply File Changes disables button immediately and calls mod_actions
            pane._on_apply_files_clicked(MagicMock())
            assert pane._btn_apply_files.get_sensitive() is False
            root_win.mod_actions.apply_file_filter_selection.assert_called_once()
            _, kwargs = root_win.mod_actions.apply_file_filter_selection.call_args
            assert kwargs["excluded_patterns"] == []
    finally:
        pane.cleanup()
        root_win.destroy()


def test_non_deployable_dialog_offers_edit_recipe() -> None:
    """Verify non-deployable warning dialog presents edit_recipe and triggers recipe editor."""
    mock_manager = MagicMock()
    mock_manager.get_known_games.return_value = ["Test Game"]
    mock_manager.discover_candidate_tools_for_mod.return_value = []

    item_bad = ModItem(
        mod_uid="cddfa1ac-cf32-5074-8fa4-04579ec96f31",
        source="nexus",
        provider_mod_id="999",
        title="Non-Deployable Mod",
        active_file_name="bad.zip",
    )

    with (
        patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.Adw.AlertDialog.new"
        ) as mock_dlg_new,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.get_active_game_id",
            return_value="Test Game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, **_kw: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        mock_dlg = MagicMock()
        mock_dlg_new.return_value = mock_dlg

        win = MainWindow()
        try:
            win.mod_actions._open_recipe_editor_and_resume = MagicMock()

            win.mod_actions._handle_no_deployable_mods(
                "Test Game", [item_bad], [(item_bad, ["some_file"])]
            )

            # Dialog should have added "edit_recipe" response
            responses = [call[0][0] for call in mock_dlg.add_response.call_args_list]
            assert "edit_recipe" in responses

            # Invoke response handler with "edit_recipe"
            response_handler = mock_dlg.connect.call_args[0][1]
            response_handler(mock_dlg, "edit_recipe")

            win.mod_actions._open_recipe_editor_and_resume.assert_called_once_with(
                "Test Game", [item_bad], item_bad
            )
        finally:
            win.destroy()


def test_recipe_editor_dialog_root_variant_selection(tmp_path: Path) -> None:
    """
    Verify RecipeEditorDialog discovers root variants, reflects in preview, and saves
    root_subfolder.
    """
    staging_dir = tmp_path / "staging_body_refit"
    staging_dir.mkdir(parents=True)

    # 2 root variants with deployable structure
    opt_a = staging_dir / "Angel" / "archive" / "pc" / "mod"
    opt_a.mkdir(parents=True)
    (opt_a / "angel.archive").write_text("angel")

    opt_b = staging_dir / "Hyst" / "archive" / "pc" / "mod"
    opt_b.mkdir(parents=True)
    (opt_b / "hyst.archive").write_text("hyst")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["archive/pc/mod"]
    mock_manager.detect_variant_folders.return_value = ["Angel", "Hyst"]

    mod_item = ModItem(
        mod_uid="2ce0bb96-676f-55d4-9761-cded72bb9d14",
        source="nexus",
        provider_mod_id="456",
        title="Body Refit Pack",
        active_file_name="refit.zip",
    )
    parent_win = Gtk.Window()
    applied_recipes: list[StagingRecipe] = []

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="Test Game",
            mod_item=mod_item,
            on_applied_callback=lambda r: applied_recipes.append(r),
        )

        try:
            assert dlg._variant_combo is not None
            assert dlg._root_variants == ["Angel", "Hyst"]

            # Initially Default / Root (index 0)
            assert dlg._variant_combo.get_selected() == 0

            # Select Angel (index 1)
            dlg._variant_combo.set_selected(1)
            dlg._on_root_variant_changed(dlg._variant_combo, None)
            assert dlg._selected_root_variant == "Angel"

            # Check preview: angel.archive is elevated to root archive/pc/mod
            simulated, is_ready = dlg._calculate_simulated_files()
            assert is_ready is True
            assert any(dest == "archive/pc/mod/angel.archive" for _, dest, _ in simulated)
            # Hyst must be excluded from elevated deployment
            assert not any("hyst.archive" in dest for _, dest, _ in simulated)

            # Apply and Save
            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=False)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert saved_recipe.root_subfolder == "Angel"
            assert saved_recipe.recipe_type == RecipeType.FILE_FILTER
            assert len(applied_recipes) == 1
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_dialog_custom_variant_mappings_and_clean_unselected(tmp_path: Path) -> None:
    """Verify RecipeEditorDialog excludes unmapped variant options from top-level folders."""
    staging_dir = tmp_path / "staging_audi_r8"
    staging_dir.mkdir(parents=True)

    r8_dir = staging_dir / "R8 optional"
    (r8_dir / "ducktale").mkdir(parents=True)
    (r8_dir / "ducktale" / "ducktale.archive").write_text("ducktale")
    (r8_dir / "spoiler lbw").mkdir(parents=True)
    (r8_dir / "spoiler lbw" / "spoiler.archive").write_text("spoiler")
    (r8_dir / "front rotiform aerodisc").mkdir(parents=True)
    (r8_dir / "front rotiform aerodisc" / "aerodisc.archive").write_text("aerodisc")
    (r8_dir / "lbw stickers").mkdir(parents=True)
    (r8_dir / "lbw stickers" / "stickers.archive").write_text("stickers")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["archive/pc/mod"]

    mod_item = ModItem(
        mod_uid="953c4996-aa56-5fa5-83a5-73bd5d04797e",
        source="nexus",
        provider_mod_id="8827",
        title="Audi R8 Liberty Walk",
        active_file_name="r8.zip",
    )
    parent_win = Gtk.Window()
    applied_recipes: list[StagingRecipe] = []

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="Test Game",
            mod_item=mod_item,
            on_applied_callback=lambda r: applied_recipes.append(r),
        )
        try:
            assert "R8 optional" in dlg._all_top_level_subdirs
            assert "R8 optional" not in dlg._discovered_categories
            assert "archive/pc/mod" in dlg._suggested_targets

            # Map ducktale and spoiler lbw to archive/pc/mod
            dlg._selected_source_item = "R8 optional/ducktale"
            dlg._target_combo.set_selected(0)
            dlg._on_add_mapping_clicked(MagicMock())

            dlg._selected_source_item = "R8 optional/spoiler lbw"
            dlg._target_combo.set_selected(0)
            dlg._on_add_mapping_clicked(MagicMock())

            # Verify simulation contains only the 2 mapped files
            simulated, is_ready = dlg._calculate_simulated_files()
            assert is_ready is True
            assert len(simulated) == 2
            assert any(dest == "archive/pc/mod/ducktale.archive" for _, dest, _ in simulated)
            assert any(dest == "archive/pc/mod/spoiler.archive" for _, dest, _ in simulated)
            assert dlg._status_icon.get_icon_name() == icons.BADGE_CHECK

            # Apply recipe
            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=True)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert "R8 optional/ducktale" in saved_recipe.folder_mappings
            assert "R8 optional/spoiler lbw" in saved_recipe.folder_mappings
            assert "R8 optional" in saved_recipe.excluded_patterns
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_save_recipe_only_does_not_resume_enablement() -> None:
    """Verify that saving recipe only (deploy=False) does not trigger mod enablement."""
    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Custom Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()

    resumed_items: list[str] = []

    def on_recipe_applied(_recipe: StagingRecipe, deploy: bool = True) -> None:
        if deploy:
            resumed_items.append("resumed")

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=Path("/tmp/fake_dir"),
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="Test Game",
            mod_item=item,
            on_applied_callback=on_recipe_applied,
        )

        try:
            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=False)

            assert len(resumed_items) == 0
            assert item.status != ModStatus.ENABLED

            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=True)

            assert len(resumed_items) == 1
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_save_promotes_auto_transformed_recipe_to_explicit_user_recipe(
    tmp_path: Path,
) -> None:
    """Verify that editing and saving an auto-transformed recipe removes auto_transform_id."""
    staging_dir = tmp_path / "staging_102"
    staging_dir.mkdir(parents=True)
    (staging_dir / "file.txt").write_text("content")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    existing_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        auto_transform_id="auto_rule_xyz",
        recipe_type=RecipeType.FOLDER_MAP,
    )
    mock_manager.resolve_staging_recipe.return_value = existing_recipe

    item = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Auto Transformed Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )

        try:
            with patch(
                "dunamodmanager.gui.recipe_editor_dialog.run_in_background",
                side_effect=lambda task, on_success, on_error: on_success(task()),
            ):
                dlg._on_apply(deploy=True)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert saved_recipe.auto_transform_id is None
            assert saved_recipe.is_auto_transformed is False
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_scan_staging_dir_ignores_disk_folders_absent_from_archive_members(
    tmp_path: Path,
) -> None:
    """Verify that target folders on disk created by mappings are not parsed as categories."""
    staging_dir = tmp_path / "staging_103"
    staging_dir.mkdir(parents=True)

    # Disk has target folder "archive" created by prior transform
    disk_target_dir = staging_dir / "archive" / "pc" / "mod"
    disk_target_dir.mkdir(parents=True)
    (disk_target_dir / "mod.archive").write_text("data")

    # Disk also has a variant folder
    variant_dir = staging_dir / "Variant Option" / "SubOption"
    variant_dir.mkdir(parents=True)
    (variant_dir / "option.txt").write_text("opt")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["archive/pc/mod"]

    download_dir = tmp_path / "downloads"
    download_dir.mkdir(parents=True)
    archive_file = download_dir / "mod.zip"
    archive_file.write_bytes(b"dummy")

    mock_manager.config = MagicMock()
    mock_manager.config.get_game_download_dir.return_value = download_dir

    item = ModItem(
        mod_uid="78f2f25b-9833-5654-b6f6-50294bc54538",
        source="nexus",
        provider_mod_id="103",
        title="Transformed Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()

    # Pristine archive member does not include "archive" top-level folder
    archive_members = [
        "mod.archive",
        "Variant Option/SubOption/option.txt",
    ]

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        with patch(
            "dunamodmanager.core.archive.get_archive_file_list",
            return_value=archive_members,
        ):
            dlg = RecipeEditorDialog(
                parent=parent_win,
                manager=mock_manager,
                game_name="test_game",
                mod_item=item,
            )

            try:
                # "archive" directory created on disk should NOT be treated as a variant category
                assert "archive" not in dlg._discovered_categories
                assert "archive" not in dlg._all_top_level_subdirs
            finally:
                dlg.destroy()
                parent_win.destroy()


def test_recipe_editor_dialog_async_loading_and_responsive_cancel(tmp_path: Path) -> None:
    """
    RecipeEditorDialog must display a loading spinner while background scan is in flight,
    keep save buttons insensitive, support responsive cancellation, and protect destroyed widgets.
    """
    staging_dir = tmp_path / "staging_async_test"
    staging_dir.mkdir(parents=True)
    (staging_dir / "mod.bin").write_text("content")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]

    item = ModItem(
        mod_uid="22222222-2222-4222-8222-222222222222",
        source="nexus",
        provider_mod_id="202",
        title="Async Test Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()
    cancel_called = []

    scan_task_holder = []
    scan_success_holder = []

    def _manual_bg(task, on_success=None, on_error=None):
        scan_task_holder.append(task)
        scan_success_holder.append(on_success)

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir", return_value=staging_dir
    ):
        with patch(
            "dunamodmanager.gui.recipe_editor_dialog.run_in_background", side_effect=_manual_bg
        ):
            dlg = RecipeEditorDialog(
                parent=parent_win,
                manager=mock_manager,
                game_name="test_game",
                mod_item=item,
                on_cancel_callback=lambda: cancel_called.append(True),
            )

            try:
                # 1. While task is in flight: stack shows "loading" and action buttons are disabled
                assert dlg._main_stack.get_visible_child_name() == "loading"
                assert dlg._btn_save_recipe.get_sensitive() is False
                assert dlg._btn_save_and_deploy.get_sensitive() is False

                # 2. Responsive cancellation
                dlg._on_cancel(None)
                assert cancel_called == [True]
                assert dlg._is_destroyed is True

                # 3. Teardown protection: delayed result arrival does not mutate destroyed widgets
                result = scan_task_holder[0]()
                scan_success_holder[0](result)
                # Still destroyed, no crash
                assert dlg._is_destroyed is True
            finally:
                dlg.destroy()
                parent_win.destroy()


def test_recipe_editor_dialog_validation_error_banner_and_save_guard(tmp_path: Path) -> None:
    """
    Invalid folder mappings (such as descendant targets) must trigger the invalid status
    banner in preview, disable saving, and block mutation execution fail-closed.
    """
    staging_dir = tmp_path / "staging_validation_test"
    staging_dir.mkdir(parents=True)
    mods_dir = staging_dir / "source_folder"
    mods_dir.mkdir(parents=True)
    (mods_dir / "mod.bin").write_text("data")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["source_folder/nested"]

    item = ModItem(
        mod_uid="33333333-3333-4333-8333-333333333333",
        source="nexus",
        provider_mod_id="303",
        title="Validation Test Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()
    parent_win.show_toast = MagicMock()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir", return_value=staging_dir
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )

        try:
            # Initially valid
            assert dlg._validation_error is None
            assert dlg._main_stack.get_visible_child_name() == "editor"

            # Pre-add validation blocks adding an invalid descendant mapping:
            # "source_folder" -> "source_folder/nested"
            dlg._select_source_item("source_folder")
            dlg._target_combo.set_selected(0)
            assert dlg._btn_add_mapping.get_sensitive() is False
            assert dlg._candidate_hint_box.get_visible() is True
            dlg._on_add_mapping_clicked(MagicMock())
            assert "source_folder" not in dlg._folder_mappings

            # If an invalid mapping is already present (e.g. from persisted state),
            # preview recalculation must flag the error, disable saving, and fail closed.
            dlg._folder_mappings["source_folder"] = "source_folder/nested"
            dlg._update_preview()
            assert dlg._validation_error is not None
            assert "is inside source" in dlg._validation_error
            assert dlg._btn_save_recipe.get_sensitive() is False
            assert dlg._btn_save_and_deploy.get_sensitive() is False

            # Calling _on_apply must fail-closed without dispatching background mutation
            with patch("dunamodmanager.gui.recipe_editor_dialog.run_in_background") as mock_bg:
                dlg._on_apply(deploy=False)
                mock_bg.assert_not_called()
                parent_win.show_toast.assert_called_once()
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_dialog_canonical_profile_id_resolution_and_profile_scope_save(
    tmp_path: Path,
) -> None:
    """
    Verify RecipeEditorDialog resolves an existing profile-scoped recipe when
    get_active_profile returns canonical {'profile_id': 'p1'}, and toggling
    profile switch ON commits under profile_id='p1' rather than ''.
    """
    staging_dir = tmp_path / "staging_profile_test"
    staging_dir.mkdir(parents=True)
    (staging_dir / "mod.bin").write_text("data")

    mod_uid = "44444444-4444-4444-8444-444444444444"
    scoped_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=mod_uid,
        profile_id="p1",
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["optional.txt"],
    )

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}

    def _resolve_recipe(game_name, uid, profile_id="", **_kwargs):
        return scoped_recipe if profile_id == "p1" else None

    mock_manager.resolve_staging_recipe.side_effect = _resolve_recipe
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]

    item = ModItem(
        mod_uid=mod_uid,
        source="nexus",
        provider_mod_id="404",
        title="Profile Scoped Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir", return_value=staging_dir
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )

        try:
            assert dlg.active_profile_id == "p1"
            assert dlg._existing_recipe is scoped_recipe
            assert dlg._is_profile_specific is True
            assert dlg._profile_switch.get_active() is True

            # Ensure toggling profile switch ON commits with profile_id="p1"
            dlg._profile_switch.set_active(True)
            dlg._on_apply(deploy=False)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert saved_recipe.profile_id == "p1"
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_dialog_save_non_fomod_existing_recipe_with_none_selections(
    tmp_path: Path,
) -> None:
    """
    Verify saving a non-FOMOD existing recipe with fomod_selections=None does not
    raise TypeError and preserves fomod_selections=None and fomod_flags={}.
    """
    staging_dir = tmp_path / "staging_non_fomod_test"
    staging_dir.mkdir(parents=True)
    (staging_dir / "mod.bin").write_text("data")

    mod_uid = "55555555-5555-4555-8555-555555555555"
    existing_recipe = StagingRecipe(
        game_id="test_game",
        mod_uid=mod_uid,
        recipe_type=RecipeType.FILE_FILTER,
        fomod_selections=None,
        fomod_flags={},
        excluded_patterns=["readme.txt"],
    )

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = existing_recipe
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]

    item = ModItem(
        mod_uid=mod_uid,
        source="nexus",
        provider_mod_id="505",
        title="Non-FOMOD Mod",
        active_file_name="mod.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir", return_value=staging_dir
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )

        try:
            dlg._on_apply(deploy=False)

            mock_manager.apply_and_save_recipe.assert_called_once()
            saved_recipe = mock_manager.apply_and_save_recipe.call_args.args[0]
            assert saved_recipe.fomod_selections is None
            assert saved_recipe.fomod_flags == {}
            assert saved_recipe.recipe_type == RecipeType.FILE_FILTER
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_dialog_markup_safety_and_shrinkable_panes(tmp_path: Path) -> None:
    """RecipeEditorDialog escapes PreferencesGroup/row markup and uses shrinkable split panes."""
    staging_dir = tmp_path / "staging_markup"
    opt_dir = staging_dir / "Pack & <Colors>" / "Red & <Gold>" / "mods"
    opt_dir.mkdir(parents=True)
    (opt_dir / "pack & <1>.archive").write_text("data")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Bob & <Team>"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]

    item = ModItem(
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        source="nexus",
        provider_mod_id="999",
        title="Test & <Pack>",
        active_file_name="pack.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )
        try:
            from tests.async_helpers import widget_markup_label

            assert dlg._categories_group is not None
            _, _, parsed_title, _ = Pango.parse_markup(
                widget_markup_label(dlg._categories_group, "title"), -1, "\0"
            )
            assert parsed_title == "Variant Options & Categories"

            Pango.parse_markup(widget_markup_label(dlg._overview_group, "title"), -1, "\0")
            Pango.parse_markup(widget_markup_label(dlg._mappings_group, "title"), -1, "\0")

            # Add a mapping containing XML-special characters and verify rows parse safely
            dlg._selected_source_item = "Pack & <Colors>/Red & <Gold>/mods/pack & <1>.archive"
            dlg._target_combo.set_selected(0)
            dlg._on_add_mapping_clicked(MagicMock())

            assert dlg._mapping_rows
            for row in dlg._mapping_rows:
                Pango.parse_markup(widget_markup_label(row, "title"), -1, "\0")
                if row.get_subtitle():
                    Pango.parse_markup(widget_markup_label(row, "subtitle"), -1, "\0")
                assert row.get_tooltip_text()

            # Panes inside editor stack page allow shrinking
            editor_paned = dlg._main_stack.get_child_by_name("editor")
            assert isinstance(editor_paned, Gtk.Paned)
            assert editor_paned.get_shrink_start_child() is True
            assert editor_paned.get_shrink_end_child() is True
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_deploy_updates_mod_item_and_emits_notifications(tmp_path: Path) -> None:
    """Deploying from RecipeEditorDialog updates ModItem files, sort order, and GObject signals."""
    staging_dir = tmp_path / "staging_notify"
    staging_dir.mkdir(parents=True)
    (staging_dir / "payload.bin").write_text("data")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]

    item = ModItem(
        mod_uid="66666666-6666-4666-8666-666666666666",
        source="nexus",
        provider_mod_id="606",
        title="Notify Test Mod",
        active_file_name="notify.zip",
        files=[{"file_name": "notify.zip", "status": ModStatus.STAGED}],
    )
    assert item.status_sort_order == 2

    notified: list[str] = []
    item.connect("notify::status", lambda _obj, _pspec: notified.append("status"))
    item.connect("notify::active-status", lambda _obj, _pspec: notified.append("active-status"))
    item.connect(
        "notify::status-sort-order", lambda _obj, _pspec: notified.append("status-sort-order")
    )

    parent_win = Gtk.Window()
    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )
        try:
            dlg._on_apply(deploy=True)
            assert item.files[0]["status"] == ModStatus.ENABLED
            assert item.active_status == ModStatus.ENABLED
            assert item.status_sort_order == 0
            assert "status" in notified
            assert "active-status" in notified
            assert "status-sort-order" in notified
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_apply_rolls_back_atomically_on_save_failure(
    tmp_path: Path, test_plugin, monkeypatch
) -> None:
    """Failing recipe persistence in RecipeEditorDialog rolls back staging, links, and DB."""
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from dunamodmanager.core.staging import get_mod_staging_dir

    db = DatabaseManager(tmp_path / "dmm.db")
    manager = ModManager(db=db)
    parent_win = Gtk.Window()
    parent_win.show_toast = MagicMock()
    try:
        game = test_plugin.game_id
        mod_uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, "707")
        ).mod_uid
        dl_dir = manager.config.get_game_download_dir(game)
        dl_dir.mkdir(parents=True, exist_ok=True)
        archive_path = dl_dir / "pack.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("Alt/data.bin", b"new-payload")

        staging_dir = get_mod_staging_dir(game, mod_uid, "Rollback Mod", file_name="pack.zip")
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / ".dmm_staged").write_text("pack.zip", encoding="utf-8")
        (staging_dir / "data.bin").write_bytes(b"old-payload")
        deployed_file = test_plugin.deployment_root / "data.bin"

        db.save_local_file(game, mod_uid, "pack.zip", status=ModStatus.STAGED)
        manager.enable_mod(game, mod_uid, "Rollback Mod", "pack.zip")
        assert deployed_file.read_bytes() == b"old-payload"

        item = ModItem(
            mod_uid=mod_uid,
            source="nexus",
            provider_mod_id="707",
            title="Rollback Mod",
            active_file_name="pack.zip",
            files=[{"file_name": "pack.zip", "status": ModStatus.ENABLED}],
        )

        monkeypatch.setattr(
            manager.staging_recipe_service,
            "save_recipe",
            MagicMock(side_effect=OSError("disk full")),
        )

        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=manager,
            game_name=game,
            mod_item=item,
        )
        try:
            dlg._selected_root_variant = "Alt"
            dlg._on_apply(deploy=True)
            assert (staging_dir / "data.bin").read_bytes() == b"old-payload"
            assert deployed_file.read_bytes() == b"old-payload"
            assert db.get_local_file_status(game, "pack.zip") == ModStatus.ENABLED
            assert parent_win.show_toast.called
        finally:
            dlg.destroy()
    finally:
        parent_win.destroy()
        manager.close()
        db.close()


def test_plugin_target_discovery_excludes_file_literals_and_tracks_subfolder_routes() -> None:
    """Target discovery must exclude literal filenames and surface archive-transform subdirs."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import (
        ArchiveTransformCondition,
        ArchiveTransformMapping,
        ArchiveTransformRule,
        DeploymentRule,
    )

    plugin = BaseGamePlugin(
        game_id="Synthetic Game",
        domain_name="synthetic_game",
        display_name="Synthetic Game",
        deployment_rules=[
            DeploymentRule(pattern="assets/packs/*.pak", strategy="hardlink"),
            DeploymentRule(pattern="bin/plugins/scripting/**", strategy="hardlink"),
            DeploymentRule(pattern="bin/Preset.ini", strategy="hardlink"),
            DeploymentRule(pattern="loader.dll", strategy="hardlink"),
            DeploymentRule(pattern="docs/**", strategy="ignore"),
        ],
        archive_transforms=[
            ArchiveTransformRule(
                id="script_mod_route",
                name="Script Mod Route",
                when=ArchiveTransformCondition(has_any=["init.lua"]),
                route=[
                    ArchiveTransformMapping(match="*", to="bin/plugins/scripting/mods/{mod_title}"),
                    ArchiveTransformMapping(match="*.cfg", to="config/tweaks/{mod_title}"),
                ],
            )
        ],
        allowed_custom_folders=["custom_dir"],
    )

    targets = plugin.get_suggested_deployment_targets()
    subfolder_prefs = plugin.get_subfolder_preferred_targets()

    assert "assets/packs" in targets
    assert "bin/plugins/scripting" in targets
    assert "bin/plugins/scripting/mods" in targets
    assert "config/tweaks" in targets
    assert "bin" in targets
    assert "custom_dir" in targets
    # Exact file rules must never appear as directory targets
    assert "bin/Preset.ini" not in targets
    assert "loader.dll" not in targets
    assert not any("{" in t for t in targets)
    # Placeholder routes identify directories expecting per-mod subfolders
    assert subfolder_prefs == {"bin/plugins/scripting/mods", "config/tweaks"}


def test_recipe_editor_subfolder_wrapping_inline_validation_and_edit_roundtrip(
    tmp_path: Path,
) -> None:
    """Option A subfolder wrapping auto-enables on preferred targets, validates paths, and edits."""
    staging_dir = tmp_path / "staging_sub"
    (staging_dir / "MyScriptMod").mkdir(parents=True)
    (staging_dir / "MyScriptMod" / "init.lua").write_text("return true")
    (staging_dir / "assets" / "packs").mkdir(parents=True)
    (staging_dir / "assets" / "packs" / "base.pak").write_text("pak")

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = [
        "assets/packs",
        "plugins/scripting/mods",
    ]
    mock_manager.get_subfolder_preferred_targets.return_value = {"plugins/scripting/mods"}

    item = ModItem(
        mod_uid="88888888-8888-4888-8888-888888888888",
        source="nexus",
        provider_mod_id="808",
        title="Fancy Script Mod",
        active_file_name="script.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )
        try:
            # Canonical ancestors ("assets", "assets/packs") hidden by default in source picker
            visible_paths = [e.path for e in dlg._visible_source_entries]
            assert "assets" not in visible_paths
            assert "assets/packs" not in visible_paths
            assert "MyScriptMod" in visible_paths
            assert "assets/packs/base.pak" in visible_paths

            # Toggling "Show game directories" reveals canonical directories
            dlg._show_standard_dirs_check.set_active(True)
            assert "assets/packs" in [e.path for e in dlg._visible_source_entries]

            # Selecting a no-op mapping (assets/packs -> assets/packs) is blocked inline
            dlg._select_source_item("assets/packs")
            dlg._target_combo.set_selected(0)  # assets/packs
            assert dlg._btn_add_mapping.get_sensitive() is False
            assert dlg._candidate_hint_box.get_visible() is True

            # Selecting subfolder-preferred target auto-enables wrap & uses source folder name
            dlg._select_source_item("MyScriptMod")
            dlg._target_combo.set_selected(1)  # plugins/scripting/mods
            assert dlg._wrap_subfolder_switch.get_active() is True
            assert dlg._subfolder_entry.get_visible() is True
            assert dlg._subfolder_entry.get_text() == "MyScriptMod"
            assert dlg._btn_add_mapping.get_sensitive() is True

            # Path traversal in subfolder entry is rejected inline
            dlg._subfolder_entry.set_text("../escape")
            assert dlg._btn_add_mapping.get_sensitive() is False

            # Valid nested subfolder path succeeds and maps into plugins/scripting/mods/...
            dlg._subfolder_entry.set_text("CustomSub/v2")
            assert dlg._btn_add_mapping.get_sensitive() is True
            dlg._on_add_mapping_clicked(MagicMock())
            assert dlg._folder_mappings["MyScriptMod"] == "plugins/scripting/mods/CustomSub/v2"

            # Editing the mapping loads base target + subfolder back into creator
            dlg._load_mapping_into_creator("MyScriptMod", "plugins/scripting/mods/CustomSub/v2")
            assert dlg._selected_source_item == "MyScriptMod"
            assert dlg._target_combo.get_selected() == 1
            assert dlg._wrap_subfolder_switch.get_active() is True
            assert dlg._subfolder_entry.get_text() == "CustomSub/v2"
            assert dlg._btn_save_recipe.get_sensitive() is True
        finally:
            dlg.destroy()
            parent_win.destroy()


def test_recipe_editor_hides_clean_switch_when_no_variants_and_truncates_large_preview(
    tmp_path: Path,
    test_plugin,
) -> None:
    """The full preview retains file icons and target badges for both deployment roots."""
    staging_dir = tmp_path / "staging_many"
    mod_dir = staging_dir / "mods"
    mod_dir.mkdir(parents=True)
    script_name = "first.script"
    last_name = "last & <payload>.bin"
    (mod_dir / script_name).write_text("x")
    for idx in range(53):
        (mod_dir / f"item_{idx:03d}.bin").write_text("x")
    (mod_dir / last_name).write_text("x")
    test_plugin.target_roots = {
        "game_root": TargetRootConfig(id="game_root", label="Game Files", default=True),
        "documents_mods": TargetRootConfig(id="documents_mods", label="User Documents"),
    }
    test_plugin.deployment_rules = [
        DeploymentRule("mods/*.script", "symlink", target_root="documents_mods"),
        DeploymentRule("**", "symlink"),
    ]

    mock_manager = MagicMock()
    mock_manager.get_active_profile.return_value = {"profile_id": "p1", "name": "Default"}
    mock_manager.resolve_staging_recipe.return_value = None
    mock_manager.get_suggested_deployment_targets.return_value = ["mods"]
    mock_manager.get_subfolder_preferred_targets.return_value = set()

    item = ModItem(
        mod_uid="99999999-9999-4999-8999-999999999999",
        source="nexus",
        provider_mod_id="909",
        title="Many Files Mod",
        active_file_name="many.zip",
    )
    parent_win = Gtk.Window()

    with patch(
        "dunamodmanager.gui.recipe_editor_dialog.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        dlg = RecipeEditorDialog(
            parent=parent_win,
            manager=mock_manager,
            game_name="test_game",
            mod_item=item,
        )
        try:
            # No non-canonical top-level subdirs or categories -> clean switch not attached
            assert dlg._clean_switch_parent is None
            # No edits made -> Save Recipe Only stays insensitive
            assert dlg._btn_save_recipe.get_sensitive() is False
            # 50 rows + 1 explicit "Show 5 more files…" row
            assert len(dlg._preview_rows) == 51
            # Parent dir shown as subtitle (not repeating filename)
            assert dlg._preview_rows[0].get_subtitle() == "mods"

            from tests.async_helpers import widget_markup_label

            def preview_by_name():
                return {
                    Pango.parse_markup(widget_markup_label(row, "title"), -1, "\0")[2]: row
                    for row in dlg._preview_rows
                }

            def assert_file_row(row, target: str, icon_name: str) -> None:
                badge = next(
                    label
                    for label in find_widgets(row, Gtk.Label)
                    if label.get_text() == f"[{target}]"
                )
                assert badge.get_tooltip_text() == translate(
                    "ui.dialogs.staged_files.target_tooltip", target=target
                )
                assert any(
                    image.get_icon_name() == icon_name for image in find_widgets(row, Gtk.Image)
                )

            preview_rows = preview_by_name()
            assert_file_row(preview_rows[script_name], "User Documents", icons.FILE)
            assert last_name not in preview_rows

            # Expanding shows all 55 files
            dlg._preview_rows[-1].emit("activated")
            preview_rows = preview_by_name()
            assert len(preview_rows) == 55
            assert_file_row(preview_rows[script_name], "User Documents", icons.FILE)
            assert_file_row(preview_rows[last_name], "Game Files", icons.BINARY_FILE)
        finally:
            dlg.destroy()
            parent_win.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
