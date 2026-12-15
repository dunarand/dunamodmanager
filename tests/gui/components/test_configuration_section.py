# pyright: reportAttributeAccessIssue=false
"""Unit tests for ModConfigurationSection in ModDetailsPane."""

from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe  # noqa: E402
from dunamodmanager.gui.mod_details.configuration_section import (  # noqa: E402
    ModConfigurationSection,
)
from dunamodmanager.gui.models import ModItem  # noqa: E402


@pytest.fixture
def mock_window():
    win = Gtk.Window()
    win.mod_actions = MagicMock()
    yield win
    win.destroy()


@pytest.fixture
def mock_manager():
    mgr = MagicMock()
    mgr.get_active_profile.return_value = {"id": "prof_1", "name": "Profile 1"}
    mgr.resolve_staging_recipe.return_value = None
    mgr.detect_variant_folders.return_value = []
    return mgr


@pytest.fixture(autouse=True)
def synchronous_inspection(monkeypatch):
    def dispatch(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error is None:
                raise
            on_error(error)
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.configuration_section.run_in_background", dispatch
    )


def test_configuration_section_empty(mock_manager, mock_window):
    current_item = None
    applied_cb = MagicMock()

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
        on_recipe_applied=applied_cb,
    )

    section.bind_item(None, "test_game")
    assert not section.get_visible()


def test_configuration_section_fomod(mock_manager, mock_window):
    item = ModItem(
        mod_uid="918a61b6-509b-5952-98f8-a2c3c123611c",
        source="nexus",
        provider_mod_id="201",
        title="FOMOD Mod",
    )
    item.cached_issues = {"is_fomod": True}
    current_item = item

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="918a61b6-509b-5952-98f8-a2c3c123611c",
        profile_id="",
        recipe_type=RecipeType.FOMOD,
        fomod_selections={"Step 1": ["Option A", "Option B"]},
    )
    mock_manager.resolve_staging_recipe.return_value = recipe

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    assert section.get_visible()
    assert section._fomod_row.get_visible()
    assert section._fomod_btn_row.get_visible()
    assert section._btn_reset.get_visible()

    # Click re-run installer
    section._btn_rerun_fomod.emit("clicked")
    mock_window.mod_actions.rerun_fomod_installer.assert_called_once_with("test_game", item)


def test_configuration_section_variants(mock_manager, mock_window):
    item = ModItem(
        mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
        source="nexus",
        provider_mod_id="202",
        title="Body Mod",
    )
    item.cached_issues = {}
    current_item = item

    mock_manager.detect_variant_folders.return_value = ["Vanilla", "Hyst", "Solo"]

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    assert section.get_visible()
    assert section._variant_row.get_visible()

    # Select variant 2 ("Hyst", index 2 because 0 is "No variant / Root")
    section._variant_row.set_selected(2)

    mock_window.mod_actions.apply_variant_selection.assert_called_once()
    args, kwargs = mock_window.mod_actions.apply_variant_selection.call_args
    assert args[0] == "test_game"
    assert args[1] == item
    assert args[2] == "Hyst"


def test_unified_file_tree_compression_toggles_and_excluded_visibility(
    mock_manager, mock_window, tmp_path
):
    """Unified FileStructureWidget compresses chains, toggles items, and keeps excluded visible."""
    from dunamodmanager.gui.mod_details.file_structure import FileStructureWidget

    changed_events: list[set[str]] = []
    widget = FileStructureWidget()
    paths = [
        "assets/",
        "assets/packs/",
        "assets/packs/body.pak",
        "assets/packs/left_arm.pak",
        "assets/packs/right_arm.pak",
    ]
    widget.set_paths(
        paths,
        selectable=True,
        excluded_paths={"assets/packs/right_arm.pak"},
        on_exclusions_changed=lambda ex: changed_events.append(set(ex)),
    )

    try:
        # Single-child chain assets -> packs compresses into one folder key "assets/packs"
        assert "assets/packs" in widget._folder_checks
        folder_check, count_lbl, descendants = widget._folder_checks["assets/packs"]
        assert descendants == [
            "assets/packs/body.pak",
            "assets/packs/left_arm.pak",
            "assets/packs/right_arm.pak",
        ]
        # 2 of 3 active -> indeterminate folder checkbox
        assert folder_check.get_inconsistent() is True
        assert count_lbl.get_text() == "2/3"

        # Leaf labels display filenames only (full path in tooltip), excluded file stays visible
        right_check, right_lbl = widget._file_checks["assets/packs/right_arm.pak"]
        assert right_check.get_active() is False
        assert right_lbl.get_text() == "right_arm.pak"
        assert right_lbl.has_css_class("dim-label")
        assert "assets/packs/right_arm.pak" in (right_lbl.get_tooltip_text() or "")

        # Re-enabling excluded file updates folder state to checked (3/3)
        right_check.set_active(True)
        assert changed_events == [set()]
        assert folder_check.get_inconsistent() is False
        assert folder_check.get_active() is True
        assert count_lbl.get_text() == "3/3"
        assert not right_lbl.has_css_class("dim-label")

        # Deselect all / folder toggle / select all update all files cleanly
        widget.deselect_all()
        assert widget.get_file_counts() == (0, 3)
        assert folder_check.get_active() is False
        assert count_lbl.get_text() == "0/3"

        folder_check.set_active(True)
        assert widget.get_file_counts() == (3, 3)
        assert len(changed_events) >= 3
    finally:
        widget.cleanup()


def test_configuration_section_profile_scope(mock_manager, mock_window):
    item = ModItem(
        mod_uid="22427e40-c450-54bc-a221-a48659616f29",
        source="nexus",
        provider_mod_id="204",
        title="Scoped Mod",
    )
    item.cached_issues = {}
    item.cached_staged_entries = ["file1.pak", "file2.pak"]
    current_item = item

    # Without an active recipe, toggling profile scope holds preference without a no-op DB call
    mock_manager.resolve_staging_recipe.return_value = None
    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )
    section.bind_item(item, "test_game")
    assert section._profile_row.get_visible()
    section._profile_row.set_active(True)
    assert section.is_profile_specific is True
    mock_window.mod_actions.toggle_recipe_profile_scope.assert_not_called()

    # With an active recipe, toggling profile scope migrates the persisted recipe immediately
    mock_manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid=item.mod_uid,
        recipe_type=RecipeType.FILE_FILTER,
        excluded_patterns=["file2.pak"],
    )
    section.bind_item(item, "test_game")
    assert section._profile_row.get_visible()
    section._profile_row.set_active(True)
    mock_window.mod_actions.toggle_recipe_profile_scope.assert_called_once()
    args, _ = mock_window.mod_actions.toggle_recipe_profile_scope.call_args
    assert args[0] == "test_game"
    assert args[1] == item
    assert args[2] is True


def test_configuration_section_recipe_summary_and_button_rows(mock_manager, mock_window, tmp_path):
    item = ModItem(
        mod_uid="f14a07c2-4662-5c4a-8f8b-5cd644066426",
        source="nexus",
        provider_mod_id="205",
        title="File Mod",
    )
    item.cached_issues = {}
    item.cached_staged_entries = ["fileA.pak", "fileB.pak"]
    current_item = item

    staging_dir = tmp_path / "staging_205"
    staging_dir.mkdir()
    mock_manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid=item.mod_uid,
        recipe_type=RecipeType.FOLDER_MAP,
        folder_mappings={"src": "mods"},
        excluded_patterns=["fileB.pak"],
    )

    with patch(
        "dunamodmanager.gui.mod_details.configuration_section.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        section = ModConfigurationSection(
            manager=mock_manager,
            get_current_item=lambda: current_item,
            get_root_window=lambda: mock_window,
        )
        section.bind_item(item, "test_game")

        assert isinstance(section._recipe_editor_btn_row, Gtk.ListBoxRow)
        assert isinstance(section._fomod_btn_row, Gtk.ListBoxRow)
        assert section._recipe_editor_row.get_visible() is True
        summary = section._recipe_editor_row.get_subtitle() or ""
        assert "1 folder mapping" in summary
        assert "1 excluded file" in summary


def test_configuration_section_variants_hidden_for_deployable_mod(
    mock_manager, mock_window, test_plugin
):
    from dunamodmanager.core.plugins.models import DeploymentRule

    test_plugin.deployment_rules = [
        DeploymentRule("archive/**", "symlink"),
        DeploymentRule("r6/**", "symlink"),
    ]
    item = ModItem(
        mod_uid="503ad1db-c40e-5135-84a6-dafdd5bc7a9d",
        source="nexus",
        provider_mod_id="206",
        title="Standard Mod",
    )
    item.cached_issues = {"has_deployable_files": True}
    current_item = item
    mock_manager.detect_variant_folders.return_value = ["archive", "r6"]

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    # Correctly packed mod must NEVER display variant row
    assert section._variant_row.get_visible() is False


def test_configuration_section_variants_visible_for_mod_with_variants_and_deployable_files(
    mock_manager, mock_window, tmp_path
):
    item = ModItem(
        mod_uid="ac537cc1-a0ea-5423-ad6d-aeea4e273001",
        source="nexus",
        provider_mod_id="207",
        title="Mod with Deployable Base and Variants",
    )
    item.cached_issues = {"has_deployable_files": True}
    current_item = item
    mock_manager.detect_variant_folders.return_value = ["X-Body", "Y-Body"]

    staging_dir = tmp_path / "staging_207"
    staging_dir.mkdir()

    with patch(
        "dunamodmanager.gui.mod_details.configuration_section.get_mod_staging_dir",
        return_value=staging_dir,
    ):
        section = ModConfigurationSection(
            manager=mock_manager,
            get_current_item=lambda: current_item,
            get_root_window=lambda: mock_window,
        )

        section.bind_item(item, "test_game")
        # Mod with genuine variants MUST display variant row even if has_deployable_files is True
        assert section._variant_row.get_visible() is True


def test_configuration_section_variants_hidden_for_enabled_mod(mock_manager, mock_window):
    item = ModItem(
        mod_uid="ac537cc1-a0ea-5423-ad6d-aeea4e273001",
        source="nexus",
        provider_mod_id="207",
        title="Enabled Mod",
        files=[{"file_name": "mod.zip", "status": ModStatus.ENABLED}],
        active_file_name="mod.zip",
    )
    item.cached_issues = {"has_deployable_files": False}
    current_item = item
    mock_manager.detect_variant_folders.return_value = ["Variant1", "Variant2"]

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    # Mod that is already enabled must NOT allow variant selection
    assert section._variant_row.get_visible() is False


def test_configuration_section_variants_hidden_for_fomod_mod(mock_manager, mock_window):
    item = ModItem(
        mod_uid="d484c2fd-3c6c-5869-8b03-1b0e19dc42f9",
        source="nexus",
        provider_mod_id="208",
        title="FOMOD Mod",
    )
    item.cached_issues = {"is_fomod": True, "has_deployable_files": False}
    current_item = item
    mock_manager.detect_variant_folders.return_value = ["Variant1", "Variant2"]

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    # FOMOD mods have dedicated installer choices, variant row must be hidden
    assert section._variant_row.get_visible() is False


def test_configuration_section_auto_structured_active_subtitle_and_tooltip(
    mock_manager, mock_window
):
    item = ModItem(
        mod_uid="2252ffa0-b26d-5efa-9fc2-d539aeadf3ec",
        source="nexus",
        provider_mod_id="209",
        title="Auto Structured Mod",
    )
    item.cached_issues = {}
    current_item = item

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="2252ffa0-b26d-5efa-9fc2-d539aeadf3ec",
        recipe_type=RecipeType.FOLDER_MAP,
        auto_transform_id="auto_rule_1",
    )
    mock_manager.resolve_staging_recipe.return_value = recipe

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    assert section.get_visible()
    assert section._btn_reset.get_visible()
    subtitle = section._header_row.get_subtitle()
    assert subtitle == translate("ui.mod_details.configuration.auto_structured_active")
    tooltip = section._btn_reset.get_tooltip_text()
    assert tooltip == translate("ui.mod_details.configuration.revert_auto_structure_tooltip")


def test_configuration_section_auto_structure_disabled_subtitle_and_tooltip(
    mock_manager, mock_window
):
    item = ModItem(
        mod_uid="ca9599b6-4f47-5f79-90a0-ef3f892e374f",
        source="nexus",
        provider_mod_id="210",
        title="Opt Out Mod",
    )
    item.cached_issues = {}
    current_item = item

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="ca9599b6-4f47-5f79-90a0-ef3f892e374f",
        recipe_type=RecipeType.FILE_FILTER,
        auto_transform_id=StagingRecipe.AUTO_TRANSFORM_DISABLED,
    )
    mock_manager.resolve_staging_recipe.return_value = recipe

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")
    assert section.get_visible()
    assert section._btn_reset.get_visible()
    subtitle = section._header_row.get_subtitle()
    assert subtitle == translate("ui.mod_details.configuration.auto_structure_disabled")
    tooltip = section._btn_reset.get_tooltip_text()
    assert tooltip == translate("ui.mod_details.configuration.enable_auto_structure_tooltip")


def test_configuration_section_reset_clicked_calls_reset_mod_configuration(
    mock_manager, mock_window
):
    item = ModItem(
        mod_uid="ebed7445-babc-56fe-aed9-435fda89e37e",
        source="nexus",
        provider_mod_id="211",
        title="Reset Mod",
    )
    item.cached_issues = {}
    current_item = item

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="ebed7445-babc-56fe-aed9-435fda89e37e",
        recipe_type=RecipeType.FOLDER_MAP,
        auto_transform_id="auto_rule_1",
    )
    mock_manager.resolve_staging_recipe.return_value = recipe

    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: current_item,
        get_root_window=lambda: mock_window,
    )

    section.bind_item(item, "test_game")

    with patch(
        "dunamodmanager.gui.mod_details.configuration_section.Adw.AlertDialog.new"
    ) as mock_dialog_new:
        mock_dlg = MagicMock()
        mock_dialog_new.return_value = mock_dlg

        section._btn_reset.emit("clicked")

        mock_dialog_new.assert_called_once()
        args, _kwargs = mock_dialog_new.call_args
        assert args[0] == translate("ui.mod_details.configuration.revert_auto_structure_title")
        mock_dlg.set_default_response.assert_called_once_with("cancel")
        mock_dlg.set_close_response.assert_called_once_with("cancel")
        response_cb = mock_dlg.connect.call_args[0][1]
        response_cb(mock_dlg, "reset")

        mock_window.mod_actions.reset_mod_configuration.assert_called_once()
        assert mock_window.mod_actions.reset_mod_configuration.call_args[0][0] == "test_game"
        assert mock_window.mod_actions.reset_mod_configuration.call_args[0][1] == item


def test_removing_variant_requires_confirmation_and_keeps_selection_on_cancel(
    mock_manager, mock_window, monkeypatch
):
    item = ModItem(mod_uid="08c87cc3-c467-53d3-acfb-8d2901443b74", title="Variant Package")
    mock_manager.resolve_staging_recipe.return_value = StagingRecipe(
        game_id="test_game",
        mod_uid=item.mod_uid,
        recipe_type=RecipeType.FOLDER_MAP,
        root_subfolder="Alternate",
    )
    section = ModConfigurationSection(
        manager=mock_manager,
        get_current_item=lambda: item,
        get_root_window=lambda: mock_window,
    )
    section.bind_item(item, "test_game")
    assert section._variant_row.get_selected() == 1

    dialogs = []
    responses = []

    orig_present = Adw.AlertDialog.present

    def capture_dialog(dialog, parent=None):
        dialogs.append(dialog)
        dialog.connect("response", lambda _dialog, response: responses.append(response))
        orig_present(dialog, parent)

    monkeypatch.setattr(Adw.AlertDialog, "present", capture_dialog)
    from tests.async_helpers import find_widgets

    section._variant_row.set_selected(0)
    assert len(dialogs) == 1
    assert section._variant_row.get_selected() == 1
    mock_window.mod_actions.reset_mod_configuration.assert_not_called()
    mock_window.mod_actions.apply_variant_selection.assert_not_called()
    assert dialogs[0].get_default_response() == "cancel"
    assert dialogs[0].get_close_response() == "cancel"
    cancel_label = dialogs[0].get_response_label("cancel")
    cancel_btn = next(
        btn for btn in find_widgets(dialogs[0], Gtk.Button) if btn.get_label() == cancel_label
    )
    cancel_btn.emit("clicked")
    assert responses == ["cancel"]
    mock_window.mod_actions.reset_mod_configuration.assert_not_called()
    assert section._variant_row.get_selected() == 1

    section._variant_row.set_selected(0)
    assert len(dialogs) == 2
    dialogs[1].emit("response", "reset")
    assert mock_window.mod_actions.reset_mod_configuration.call_args.args == (
        "test_game",
        item,
    )


pytestmark = pytest.mark.usefixtures("test_plugin")
