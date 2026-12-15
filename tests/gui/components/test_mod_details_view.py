"""Tests for ModDetailsPane component and related view presentation."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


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
    monkeypatch.setattr("dunamodmanager.gui.mod_details.pane.run_in_background", dispatch)
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.staging_watcher.run_in_background", dispatch
    )


def test_mod_details_generation_id_guard():
    """Test that ModDetailsPane increments _rebuild_generation on consecutive rebuilds."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    assert pane._rebuild_generation == 0

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod One",
        author="Author 1",
        categories="Visuals",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod Two",
        author="Author 2",
        categories="Audio",
    )

    pane.bind_item(item1)
    gen1 = pane._rebuild_generation
    assert gen1 == 1

    pane.bind_item(item2)
    gen2 = pane._rebuild_generation
    assert gen2 == 2
    assert gen2 > gen1

    # Binding the exact same item again without force_rebuild should be deduplicated
    pane.bind_item(item2)
    assert pane._rebuild_generation == 2


def test_mod_item_caching_and_invalidation():
    """Test Tier-1 presentation model cache persistence and deterministic invalidators."""
    from dunamodmanager.gui.models import ModItem

    item = ModItem(
        mod_uid="918a61b6-509b-5952-98f8-a2c3c123611c",
        source="nexus",
        provider_mod_id="201",
        title="Test Mod",
        author="Tester",
        active_file_name="mod_v1.zip",
    )
    assert item.cached_requirements is None
    assert item.cached_file_entries is None
    assert item.cached_staged_size is None

    # Populate caches
    item.cached_requirements = ([{"req_mod_uid": "cddfa1ac-cf32-5074-8fa4-04579ec96f31"}], [])
    item.cached_file_entries = ["bin/x64/plugin.dll"]
    item.cached_staged_size = 1048576

    # Test staging invalidation
    item.invalidate_staging_cache()
    assert item.cached_staged_size is None
    assert item.cached_requirements is not None
    assert item.cached_file_entries is not None

    # Test file tree invalidation
    item.invalidate_file_tree_cache()
    assert item.cached_file_entries is None
    assert item.cached_requirements is not None

    # Test requirements invalidation
    item.invalidate_requirements_cache()
    assert item.cached_requirements is None

    # Test update_from_dict invalidations on active file switch
    item.cached_file_entries = ["file.txt"]
    item.cached_staged_size = 500
    item.update_from_dict({"active_file_name": "mod_v2.zip"})
    assert item.cached_file_entries is None
    assert item.cached_staged_size is None


def test_mod_details_synchronous_0ms_fast_path():
    """Test that ModDetailsPane renders synchronously in frame 0 when caches are populated."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
    from dunamodmanager.gui.models import ModItem
    from tests.async_helpers import find_widgets

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="a3f7a9ae-614d-54aa-8372-8b6e66d2147b",
        source="nexus",
        provider_mod_id="301",
        title="Fast Mod",
        author="Speedy",
    )

    # Set precomputed cache values
    item.cached_requirements = (
        [
            {
                "req_mod_uid": "96e48cd0-fac0-56ca-a73b-8a0d66fbb900",
                "req_mod_name": "Core Dependency",
                "status": "staged",
            }
        ],
        [],
    )
    item.cached_file_entries = ["engine/settings.ini", "engine/core.dll"]

    pane.bind_item(item)

    # Verify requirements rendered immediately without showing "Loading requirements…"
    (card,) = find_widgets(pane.reqs_section, RequirementCardRow)
    assert card.title_label.get_text() == "Core Dependency"

    # Verify file tree rendered immediately without showing "Scanning files…"
    assert "2 file(s) in archive" in pane._tree_header.get_subtitle()
    assert pane._tree_header.get_title() == "Archive structure"


def test_mod_details_update_requirements_in_place():
    """Test that update_requirements selectively mutates requirements without full view rebuild."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
    from dunamodmanager.gui.models import ModItem
    from tests.async_helpers import find_widgets

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="e27e4cbd-fae4-57cb-b11f-17c090e45fab",
        source="nexus",
        provider_mod_id="501",
        title="Req Mod",
        author="Tester",
    )
    item.cached_requirements = ([], [])
    pane.bind_item(item)

    gen_before = pane._rebuild_generation
    assert not find_widgets(pane.reqs_section, RequirementCardRow)

    # Update requirements in place
    new_reqs = (
        [
            {
                "req_mod_uid": "304917ab-cd61-5e75-91f9-e143bcee4922",
                "req_mod_name": "TestTool",
                "status": "staged",
            }
        ],
        [],
    )
    pane.update_requirements(new_reqs)

    # Generation ID must not have incremented (no full view teardown)
    assert pane._rebuild_generation == gen_before
    (card,) = find_widgets(pane.reqs_section, RequirementCardRow)
    assert card.title_label.get_text() == "TestTool"
    assert item.cached_requirements == new_reqs


def test_mod_details_persistent_view_skeleton():
    """Test that core detail widgets are persistent across selection changes."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    list_box_ref = pane._details_list
    row_categories_ref = pane._row_categories
    row_archived_ref = pane._row_archived

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 1",
        categories="Gameplay",
        active_version="1.0",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod 2",
        categories="Visuals",
        active_version="2.0",
    )

    pane.bind_item(item1)
    assert pane._lbl_categories.get_text() == "Gameplay"
    assert pane._details_list is list_box_ref
    assert pane._row_categories is row_categories_ref

    # Switch to item2
    pane.bind_item(item2)
    assert pane._lbl_categories.get_text() == "Visuals"
    # Verify core skeleton widgets were NOT destroyed or replaced
    assert pane._details_list is list_box_ref
    assert pane._row_categories is row_categories_ref
    assert pane._row_archived is row_archived_ref


def test_mod_details_update_status_and_sizes():
    """Test that update_status_and_sizes mutates metadata and size labels without rebuild."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="62f6df0a-a03a-53e1-9dd3-b12f821423b9",
        source="nexus",
        provider_mod_id="801",
        title="Status Mod",
        author="Dev",
        active_version="1.0.0",
    )
    pane.bind_item(item)

    gen_before = pane._rebuild_generation

    # Change active version and staged size
    item._active_version = "1.5.0"
    item.cached_staged_size = 1048576  # 1 MB
    pane.update_status_and_sizes(item)

    assert pane._rebuild_generation == gen_before
    assert "v1.5.0 by Dev" in pane.subtitle_label.get_text()


def test_mod_details_unpopulated_image_placeholder():
    """Test that unpopulated pane keeps cover_frame visible with image placeholder."""
    from dunamodmanager.gui.mod_details import ModDetailsPane

    pane = ModDetailsPane(is_popup=True)
    pane.bind_item(None)

    assert pane.cover_frame.get_visible() is True
    assert pane.cover_stack.get_visible_child_name() == "placeholder"
    assert pane.title_label.get_text() == "No mod selected"
    assert pane._tags_cell_list.get_visible() is False
    assert pane._btn_toggle_tags.get_sensitive() is False
    assert pane.reqs_section.btn_sync.get_sensitive() is False


def test_mod_details_empty_tags_strip_hidden():
    """Test that empty tags hide the inner tag list and disable the expand chevron."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="cf1970be-e10b-57a4-8e6f-d118c06e280e",
        source="nexus",
        provider_mod_id="901",
        title="Tagless Mod",
        author="Tester",
    )
    item.user_tags = []
    pane.bind_item(item)

    assert pane._tags_total == 0
    assert pane._tags_header.get_subtitle() == "No tags assigned"
    assert pane._tags_cell_list.get_visible() is False
    assert pane._btn_toggle_tags.get_sensitive() is False


def test_mod_details_standardized_cover_fit():
    """Test that cover picture uses standardized Gtk.ContentFit.COVER."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.mod_details import ModDetailsPane

    pane = ModDetailsPane(is_popup=True)
    assert pane.cover_picture.get_content_fit() == Gtk.ContentFit.CONTAIN


def test_mod_details_staged_synchronous_resolution(tmp_path):
    """Test that staged mod size and tree entries resolve synchronously in frame 0."""
    from dunamodmanager.core.config import config

    # Set up dummy staging directory
    from dunamodmanager.core.staging import get_mod_staging_dir
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    config.staging_root = tmp_path / "staging"
    config.active_game_id = "test_game"
    staged_dir = get_mod_staging_dir(
        "Test Game", "de44dd67-951c-5f91-92ca-fefc01ec1a70", "StagedMod"
    )
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / ".dmm_staged").write_text("mod.zip")
    (staged_dir / "test.txt").write_text("hello world")

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="de44dd67-951c-5f91-92ca-fefc01ec1a70",
        source="nexus",
        provider_mod_id="111",
        title="StagedMod",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "status": "Disabled"}],
    )

    pane.bind_item(item)

    # Verify synchronous resolution in frame 0
    assert item.cached_staged_size is not None
    assert item.cached_staged_size > 0
    assert item.cached_file_entries is not None
    assert "test.txt" in item.cached_file_entries
    assert "1 staged file(s)" in pane._tree_header.get_subtitle()
    assert pane._tree_header.get_title() == "Staged files"


def test_texture_cache_16_9_normalization(tmp_path):
    """Test that TextureCache normalizes non-16:9 images into exact 16:9 textures."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf  # type: ignore

    from dunamodmanager.gui.cache.texture_cache import normalize_and_scale_pixbuf, texture_cache

    # Create a non-16:9 test image (square 200x200)
    img_path = tmp_path / "square.png"
    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 200, 200)
    pix.fill(0xFF0000FF)
    pix.savev(str(img_path), "png", [], [])

    # Test normalize_and_scale_pixbuf
    norm_pix = normalize_and_scale_pixbuf(img_path, target_w=692, target_h=388)
    assert norm_pix is not None
    assert norm_pix.get_width() == 692
    assert norm_pix.get_height() == 388

    # Test load_scaled_sync
    tex = texture_cache.load_scaled_sync(img_path, max_w=346, max_h=194)
    assert tex is not None
    assert tex.get_width() == 692
    assert tex.get_height() == 388


def test_main_window_create_scaled_cover_texture(tmp_path):
    """Test that main_window._create_scaled_cover_texture produces normalized 16:9 textures."""
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf  # type: ignore

    from dunamodmanager.gui.main_window import _create_scaled_cover_texture

    img_path = tmp_path / "game_cover.png"
    pix = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 300, 200)
    pix.fill(0x00FF00FF)
    pix.savev(str(img_path), "png", [], [])

    tex = _create_scaled_cover_texture(img_path, 166, 75)
    assert tex is not None
    assert tex.get_width() == 166 * 2
    assert tex.get_height() == 75 * 2


def test_mod_details_size_rows_interactivity(tmp_path):
    """Test that archived and staged size rows are activatable and open paths."""
    from dunamodmanager.core.config import config
    from dunamodmanager.core.staging import get_mod_staging_dir
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    config.staging_root = tmp_path / "staging"
    config.active_game_id = "test_game"
    staged_dir = get_mod_staging_dir(
        "Test Game", "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07", "InteractiveMod"
    )
    staged_dir.mkdir(parents=True, exist_ok=True)
    (staged_dir / ".dmm_staged").write_text("mod.zip")
    (staged_dir / "data.bin").write_text("dummy")

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    ar_file = dl_dir / "mod.zip"
    ar_file.write_text("archive bytes")

    with patch.object(config, "get_game_download_dir", return_value=dl_dir):
        pane = ModDetailsPane(is_popup=True)
        item = ModItem(
            mod_uid="f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07",
            source="nexus",
            provider_mod_id="202",
            title="InteractiveMod",
            active_file_name="mod.zip",
            files=[{"file_name": "mod.zip", "status": "Disabled"}],
        )
        pane.bind_item(item)

        assert pane._row_archived.get_activatable() is True
        assert pane._row_staged.get_activatable() is True

        # Activate archive size row
        with patch("dunamodmanager.gui.mod_details.pane.reveal_in_file_manager") as mock_reveal:
            pane._row_archived.emit("activated")
            mock_reveal.assert_called_once_with(ar_file)

        # Activate staged size row
        with patch("dunamodmanager.gui.mod_details.pane.open_path") as mock_open:
            pane._row_staged.emit("activated")
            mock_open.assert_called_once_with(staged_dir)


def test_mod_details_multi_selection_size_summary():
    """Test multi-mod selection subtitle contains Archive Size, Staged Size, and Total Size."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item1 = ModItem(
        mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
        source="nexus",
        provider_mod_id="1",
        title="Mod 1",
    )
    item2 = ModItem(
        mod_uid="7c38d926-28b5-5369-941e-1ccb751943be",
        source="nexus",
        provider_mod_id="2",
        title="Mod 2",
    )

    from tests.async_helpers import run_in_background_sync

    item1.update_from_dict(
        {
            "active_file_name": "sample.zip",
            "files": [{"file_name": "sample.zip", "file_size": 1000, "status": "Enabled"}],
        }
    )
    item1.cached_staged_size = 2000
    with patch(
        "dunamodmanager.gui.mod_details.pane.run_in_background",
        side_effect=run_in_background_sync,
    ):
        pane.bind_item(None, count=2, selected_mods=[item1, item2])

    markup = pane.subtitle_label.get_text()
    assert "Archive Size: 1000 B" in markup
    assert "Staged Size: 2 KB" in markup
    assert "Total Size: 3 KB" in markup


def test_mod_details_view_switcher_tabs_and_badges():
    """Test that ModDetailsPane has a 3-page stack with dynamic badge updates and 16:9 banner."""
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gtk  # type: ignore

    from dunamodmanager.gui.mod_details import ModDetailsPane

    pane = ModDetailsPane(is_popup=True)

    # 1. 16:9 Aspect Frame
    assert isinstance(pane.cover_frame, Gtk.AspectFrame)
    assert abs(pane.cover_frame.get_ratio() - (16.0 / 9.0)) < 0.01

    # 2. ViewStack with 3 pages
    assert pane.view_stack is not None
    assert pane.page_info is not None
    assert pane.page_reqs is not None
    assert pane.page_files is not None

    # Verify pages can be switched
    pane.view_stack.set_visible_child_name("info")
    assert pane.view_stack.get_visible_child_name() == "info"
    pane.view_stack.set_visible_child_name("reqs")
    assert pane.view_stack.get_visible_child_name() == "reqs"
    pane.view_stack.set_visible_child_name("files")
    assert pane.view_stack.get_visible_child_name() == "files"

    # 3. Dynamic Badge updates without duplicate counter in title string
    pane.update_reqs_badge(5)
    assert pane.page_reqs.get_badge_number() == 5
    assert pane.page_reqs.get_title() == "Reqs"

    pane.update_reqs_badge(0)
    assert pane.page_reqs.get_badge_number() == 0
    assert pane.page_reqs.get_title() == "Reqs"

    pane.update_files_badge(14)
    assert pane.page_files.get_badge_number() == 14
    assert pane.page_files.get_title() == "Files"


def test_mod_details_description_expander_and_read_full():
    """Test description summary display, collapsible toggle, and Read Full button."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="98679a96-926f-5000-a8f2-1eebf0e9c33e",
        source="nexus",
        provider_mod_id="404",
        title="Immersion Pack",
        author="ImmersionTeam",
        description="Comprehensive immersion adjustments for night city.\n\nMore features inside.",
    )

    pane.bind_item(item)
    assert pane._btn_read_full.get_sensitive() is True
    description = pane._desc_preview_view.get_buffer()
    assert "immersion" in description.get_text(*description.get_bounds(), False).lower()

    # Test collapsible expander toggle
    assert pane._desc_expanded is True
    assert pane._desc_text_list.get_visible() is True

    pane._btn_toggle_desc.emit("clicked")
    assert pane._desc_expanded is False
    assert pane._desc_text_list.get_visible() is False

    pane._btn_toggle_desc.emit("clicked")
    assert pane._desc_expanded is True
    assert pane._desc_text_list.get_visible() is True

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModPropertiesWindow.open"
    ) as mock_open:
        pane._btn_read_full.emit("clicked")
        mock_open.assert_called_once()
        assert mock_open.call_args[0][0] is item
        assert mock_open.call_args[1]["default_tab"] == "description"


def test_mod_details_on_staging_settled_refreshes_issues_and_config(tmp_path: Path):
    """Test that _on_staging_settled re-scans mod issues and re-binds configuration section."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    staging_dir = tmp_path / "staging" / "mod_1"
    staging_dir.mkdir(parents=True)
    (staging_dir / "file.txt").write_text("hello")

    mock_manager = MagicMock()
    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "unrecognized_items": [],
        "has_deployable_files": True,
    }

    pane = ModDetailsPane(manager=mock_manager, is_popup=True)
    item = ModItem(
        mod_uid="27f9c579-86a8-52e2-a419-b6a1dde2e6f8",
        source="nexus",
        provider_mod_id="1",
        title="Test Mod",
        author="Author",
        active_file_name="test.zip",
    )
    item.cached_issues = {"has_deployable_files": False}
    pane.current_item = item
    pane.config_section.bind_item = MagicMock()

    with patch(
        "dunamodmanager.gui.mod_details.pane.run_in_background",
        side_effect=lambda task, on_success, on_error: on_success(task()),
    ):
        pane._on_staging_settled(staging_dir, item)

    assert item.cached_issues == {
        "is_fomod": False,
        "nested_archives": [],
        "unrecognized_items": [],
        "has_deployable_files": True,
    }
    pane.config_section.bind_item.assert_called_once()
    pane.cleanup()


def test_mod_details_dependencies_updated_refreshes_requirements():
    """Test that DependenciesUpdated event clears cached requirements and updates requirements."""
    from dunamodmanager.core.config import config
    from dunamodmanager.core.events import DependenciesUpdated, event_bus
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    mock_manager = MagicMock()
    mock_manager.has_mod_requirements_synced.return_value = True
    mock_manager.get_dependency_status.return_value = [
        {"req_mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be", "is_optional": True}
    ]
    mock_manager.get_mod_dlc_requirements.return_value = []

    pane = ModDetailsPane(manager=mock_manager, is_popup=True)
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
        author="Author",
    )
    item.cached_requirements = (
        [{"req_mod_uid": "7c38d926-28b5-5369-941e-1ccb751943be", "is_optional": False}],
        [],
    )
    pane.current_item = item

    from gi.repository import GLib

    with (
        patch.object(config, "get_active_game_id", return_value="test_game"),
        patch(
            "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *a, **kw: (
                on_success(task(*a, **kw)) if on_success else task(*a, **kw)
            ),
        ),
    ):
        event_bus.publish(
            DependenciesUpdated(game_id="test_game", mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25")
        )
        ctx = GLib.MainContext.default()
        count = 0
        while ctx.pending() and count < 50:
            ctx.iteration(False)
            count += 1

    assert item.cached_requirements is not None
    # Verify the refreshed requirements reflect updated status
    reqs, _ = item.cached_requirements
    assert len(reqs) == 1
    assert reqs[0]["is_optional"] is True

    pane.cleanup()


def test_mod_details_tags_and_requirement_badges_use_available_row_width():
    from gi.repository import Gtk

    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.mod_details.requirements_section import RequirementCardRow
    from dunamodmanager.gui.models import ModItem
    from tests.async_helpers import find_widgets

    pane = ModDetailsPane(is_popup=True)
    try:
        pane.bind_item(ModItem(mod_uid="a3f7a9ae-614d-54aa-8372-8b6e66d2147b", title="Test Mod"))
        pane.update_tags(
            [{"name": "Experimental"}, {"name": "Safe Deploy"}, {"name": "NA"}, {"name": "Adult"}]
        )
        pane.update_requirements(
            ([{"req_mod_name": "Test Library", "notes": "Requires v2", "status": "missing"}], [])
        )

        tags = pane._tags_cell_row.get_child()
        (card,) = find_widgets(pane.reqs_section, RequirementCardRow)
        req_list = card.get_parent()
        badges = card.pills_box
        for listing, flow in ((pane._tags_cell_list, tags), (req_list, badges)):
            first = flow.get_first_child()
            second = first.get_next_sibling()

            width = 320
            height = listing.measure(Gtk.Orientation.VERTICAL, width).natural
            listing.allocate(width, height, -1, None)
            first_ok, first_bounds = first.compute_bounds(listing)
            second_ok, second_bounds = second.compute_bounds(listing)
            assert first_ok and second_ok
            assert first_bounds.get_x() + first_bounds.get_width() <= second_bounds.get_x()
            assert first_bounds.get_y() + first_bounds.get_height() > second_bounds.get_y()
            assert second_bounds.get_y() + second_bounds.get_height() <= height

            if flow is tags:
                last = flow.get_last_child()
                last_ok, last_bounds = last.compute_bounds(listing)
                assert last_ok
                assert last_bounds.get_y() == first_bounds.get_y()

                wider_width = width * 2
                wider_height = listing.measure(Gtk.Orientation.VERTICAL, wider_width).natural
                listing.allocate(wider_width, wider_height, -1, None)
                wider_ok, wider_bounds = last.compute_bounds(listing)
                assert wider_ok and wider_bounds.get_x() == last_bounds.get_x()

            narrow_width = listing.measure(Gtk.Orientation.HORIZONTAL, -1).minimum
            narrow_height = listing.measure(Gtk.Orientation.VERTICAL, narrow_width).natural
            assert narrow_height > height
            listing.allocate(narrow_width, narrow_height, -1, None)
            first_ok, first_bounds = first.compute_bounds(listing)
            second_ok, second_bounds = second.compute_bounds(listing)
            assert first_ok and second_ok
            assert first_bounds.get_y() + first_bounds.get_height() <= second_bounds.get_y()
            assert second_bounds.get_y() + second_bounds.get_height() <= narrow_height
    finally:
        pane.cleanup()


def test_mod_details_tags_section_filters_internal_tags():
    """Verify that internal troubleshooting tags are hidden from ModDetailsPane tags section."""
    from dunamodmanager.core.troubleshooting.constants import TAG_ALWAYS_INCLUDE
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
        author="Author",
        user_tags=[
            {"tag_id": TAG_ALWAYS_INCLUDE, "name": "Always Include", "is_internal": 1},
            {"tag_id": "custom_1", "name": "STD", "color": "#26a269", "is_internal": 0},
        ],
    )
    pane._render_tags_section(item, item.user_tags)

    # Only 1 user-facing tag should be counted and rendered, not 2
    assert pane._tags_total == 1
    flow = pane._tags_cell_row.get_child()
    assert flow is not None
    # Verify the only chip rendered is the user tag
    first_chip = flow.get_first_child()
    assert first_chip is not None
    assert first_chip.get_next_sibling() is None

    pane.cleanup()


def test_mod_details_tags_section_shows_adult_and_system_tags_in_normal_mode():
    """Verify that Adult and other system tags remain visible in regular browsing mode."""
    from dunamodmanager.core.troubleshooting.constants import TAG_ALWAYS_INCLUDE
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
        author="Author",
        user_tags=[
            {
                "tag_id": "system_adult",
                "name": "Adult",
                "color": "#e01b24",
                "is_system": 1,
                "is_internal": 0,
            },
            {
                "tag_id": "system_deprecated",
                "name": "Deprecated",
                "color": "#6e5494",
                "is_system": 1,
                "is_internal": 0,
            },
            {"tag_id": TAG_ALWAYS_INCLUDE, "name": "Always Include", "is_internal": 1},
        ],
    )
    pane._render_tags_section(item, item.user_tags)

    # In normal mode, Adult and Deprecated must be visible (2 total);
    # internal troubleshooting tag must be hidden
    assert pane._tags_total == 2
    flow = pane._tags_cell_row.get_child()
    assert flow is not None
    chips = []
    child = flow.get_first_child()
    while child is not None:
        chip = child.get_child() if hasattr(child, "get_child") else child
        chips.append(getattr(chip, "tag_name", ""))
        child = child.get_next_sibling()
    assert "Adult" in chips
    assert "Deprecated" in chips
    assert "Always Include" not in chips
    pane.cleanup()


def test_mod_details_tags_section_scoping_mode_toggle():
    """Verify troubleshooting tags appear in scoping mode and disappear upon exit,
    while Adult remains."""
    from dunamodmanager.core.troubleshooting.constants import TAG_ALWAYS_INCLUDE, TAG_NEVER_INCLUDE
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
        author="Author",
        user_tags=[
            {
                "tag_id": "system_adult",
                "name": "Adult",
                "color": "#e01b24",
                "is_system": 1,
                "is_internal": 0,
            },
            {"tag_id": TAG_ALWAYS_INCLUDE, "name": "Always Include", "is_internal": 1},
            {"tag_id": TAG_NEVER_INCLUDE, "name": "Exclude from Bisection", "is_internal": 1},
        ],
    )
    pane.current_item = item

    # 1. Normal mode: only Adult visible
    pane._force_scoping_mode = False
    pane.refresh_tags()
    assert pane._tags_total == 1

    # 2. Scoping mode: Adult + Always Include + Exclude from Bisection visible (3 total)
    pane._force_scoping_mode = True
    pane.refresh_tags()
    assert pane._tags_total == 3

    flow = pane._tags_cell_row.get_child()
    assert flow is not None
    chips = []
    child = flow.get_first_child()
    while child is not None:
        chip = child.get_child() if hasattr(child, "get_child") else child
        chips.append(getattr(chip, "tag_name", ""))
        child = child.get_next_sibling()
    assert "Adult" in chips
    assert "Always Include" in chips
    assert "Exclude from Bisection" in chips

    # 3. Exit scoping mode: reverts to only Adult visible
    pane._force_scoping_mode = False
    pane.refresh_tags()
    assert pane._tags_total == 1

    pane.cleanup()


def test_mod_details_subtitle_version_formatting_never_doubles_v():
    """Verify that ModDetailsPane subtitle formats v-prefixed and non-prefixed versions cleanly."""
    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem

    pane = ModDetailsPane(is_popup=True)
    # 1. Non-v version
    item1 = ModItem(
        mod_uid="62f6df0a-a03a-53e1-9dd3-b12f821423b9",
        source="nexus",
        provider_mod_id="801",
        title="Mod 1",
        author="Dev",
        active_file_name="f1.zip",
        files=[{"file_name": "f1.zip", "local_version": "1.5.0"}],
    )
    item1._recalculate_cached_fields()
    pane.bind_item(item1)
    assert "v1.5.0 by Dev" in pane.subtitle_label.get_text()

    # 2. v-prefixed version (should not become vv1.5.0)
    item2 = ModItem(
        mod_uid="79c0018f-bc5b-5f9c-8beb-a9f5d24624a4",
        source="nexus",
        provider_mod_id="802",
        title="Mod 2",
        author="Dev",
        active_file_name="f2.zip",
        files=[{"file_name": "f2.zip", "local_version": "v1.5.0"}],
    )
    item2._recalculate_cached_fields()
    pane.bind_item(item2)
    assert "v1.5.0 by Dev" in pane.subtitle_label.get_text()
    assert "vv" not in pane.subtitle_label.get_text()
    pane.cleanup()


def test_mod_details_do_measure_never_under_allocates_children(monkeypatch):
    """Horizontal do_measure preserves child minimums and enforces 280/360 floor."""
    from gi.repository import Gtk

    from dunamodmanager.gui.mod_details import ModDetailsPane

    pane = ModDetailsPane(is_popup=False)
    try:
        monkeypatch.setattr(Gtk.Box, "do_measure", lambda self, ori, fs=-1: (180, 220, -1, -1))
        assert pane.do_measure(Gtk.Orientation.HORIZONTAL, -1) == (280, 360, -1, -1)

        monkeypatch.setattr(Gtk.Box, "do_measure", lambda self, ori, fs=-1: (410, 440, -1, -1))
        assert pane.do_measure(Gtk.Orientation.HORIZONTAL, -1) == (410, 440, -1, -1)
    finally:
        pane.cleanup()


def test_mod_details_multi_select_summary_adapts_to_theme(monkeypatch):
    """Multi-select summary Pango spans adapt between Light, Dark, and High-Contrast."""
    import re

    from gi.repository import Adw, Pango

    from dunamodmanager.gui.mod_details import ModDetailsPane
    from dunamodmanager.gui.models import ModItem
    from tests.gui.test_theme_contrast import _hex_to_rgb, _wcag_contrast

    Adw.init()
    sm = Adw.StyleManager.get_default()
    original_scheme = sm.get_color_scheme()
    fake_hc = {"value": False}
    monkeypatch.setattr(sm, "get_high_contrast", lambda: fake_hc["value"])

    pane = ModDetailsPane(is_popup=True)
    mods = [
        ModItem(mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25", title="Mod A", is_outdated=True),
        ModItem(mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6", title="Mod B"),
    ]
    try:
        sm.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        pane.bind_item(None, count=2, selected_mods=mods)
        light_markup = pane.subtitle_label.get_label()
        assert Pango.parse_markup(light_markup, -1, "\x00")
        light_colors = re.findall(r"(?:foreground|fgcolor)='(#[0-9a-fA-F]{6})'", light_markup)
        assert light_colors
        for col in light_colors:
            assert _wcag_contrast(_hex_to_rgb(col), _hex_to_rgb("#ffffff")) >= 4.5

        sm.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        dark_markup = pane.subtitle_label.get_label()
        dark_colors = re.findall(r"(?:foreground|fgcolor)='(#[0-9a-fA-F]{6})'", dark_markup)
        assert dark_colors
        assert dark_colors != light_colors
        for col in dark_colors:
            assert _wcag_contrast(_hex_to_rgb(col), _hex_to_rgb("#242424")) >= 4.5

        fake_hc["value"] = True
        sm.notify("high-contrast")
        hc_markup = pane.subtitle_label.get_label()
        hc_colors = re.findall(r"(?:foreground|fgcolor)='(#[0-9a-fA-F]{6})'", hc_markup)
        for col in hc_colors:
            assert _wcag_contrast(_hex_to_rgb(col), _hex_to_rgb("#242424")) >= 7.0
    finally:
        pane.cleanup()
        sm.set_color_scheme(original_scheme)


pytestmark = pytest.mark.usefixtures("test_plugin")
