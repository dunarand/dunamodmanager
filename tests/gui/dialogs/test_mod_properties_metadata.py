"""Tests for ModPropertiesWindow Metadata & Origin Tab and Offsite Mod metadata editing."""

import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gi
import pytest
import requests

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")

from gi.repository import Gdk, Gtk  # noqa: E402

from dunamodmanager.core.api import NexusAPIClient  # noqa: E402
from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.dev.archive_server import TINY_PNG  # noqa: E402
from dunamodmanager.core.image_cache import save_local_cover_image  # noqa: E402
from dunamodmanager.core.manager import ModManager  # noqa: E402
from dunamodmanager.core.models import ModSourceType  # noqa: E402
from dunamodmanager.gui.mod_details.properties_window import ModPropertiesWindow  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import find_widgets, run_in_background_sync  # noqa: E402


@pytest.fixture(autouse=True)
def cleanup_properties_window_singleton():
    """Reset ModPropertiesWindow singleton before and after each test."""
    ModPropertiesWindow._instance = None
    yield
    ModPropertiesWindow._instance = None


def test_mod_item_offsite_properties():
    """Test that ModItem identifies offsite mods and exposes description and setters."""
    offsite_item = ModItem(
        mod_uid="9512d1ce-65ed-5044-8592-7273ef949158",
        title="Custom Mod",
        author="Modder",
        description="Detailed description of custom mod",
    )
    assert offsite_item.is_offsite is True
    assert offsite_item.description == "Detailed description of custom mod"

    nexus_item = ModItem(
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        source="nexus",
        provider_mod_id="12345",
        title="Nexus Mod",
        author="Nexus Author",
    )
    assert nexus_item.is_offsite is False
    assert nexus_item.description == ""

    # Test update_from_dict
    offsite_item.update_from_dict(
        {
            "title": "Updated Custom Mod",
            "author": "New Author",
            "url": "https://example.com/mod",
            "picture_url": "file:///path/to/pic.png",
            "description": "New description",
            "category_id": 5,
            "categories": "Gameplay",
        }
    )
    assert offsite_item.title == "Updated Custom Mod"
    assert offsite_item.author == "New Author"
    assert offsite_item.url == "https://example.com/mod"
    assert offsite_item.picture_url == "file:///path/to/pic.png"
    assert offsite_item.description == "New description"
    assert offsite_item.category_id == 5
    assert offsite_item.categories == "Gameplay"


def test_image_cache_save_local_cover_image(tmp_path: Path):
    """Test saving a local cover image into the image cache."""
    cache_dir = tmp_path / "img_cache"
    cache_dir.mkdir()

    source_img = tmp_path / "source_banner.png"
    source_img.write_bytes(TINY_PNG)

    with patch.object(config, "image_cache_dir", cache_dir):
        saved_path = save_local_cover_image("dd9a4664-6bd8-47ca-98d3-e5bb69b54750", source_img)
        assert saved_path.exists()
        assert saved_path.read_bytes() == TINY_PNG
        assert "dd9a4664-6bd8-47ca-98d3-e5bb69b54750" in saved_path.name
        assert saved_path.suffix == ".png"


def test_properties_window_metadata_tab_offsite():
    """Test that ModPropertiesWindow renders editable controls for offsite mods."""
    item = ModItem(
        mod_uid="0db8fdfc-d939-5cee-9b99-5746a19dc192",
        title="Offsite Awesome Mod",
        author="Independent Modder",
        url="https://github.com/example/mod",
        description="Great offsite mod [b]with tags[/b]",
        active_file_name="awesome.zip",
        categories="Visuals",
        files=[{"file_name": "awesome.zip", "local_version": "1.2.0", "status": "Installed"}],
    )

    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(1, "Gameplay"), (2, "Visuals")]

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")

        # Check that page "metadata" exists in view stack and is visible
        assert win.metadata_page.get_visible() is True
        assert win.view_stack.get_visible_child_name() == "metadata"

        # Verify no banner for offsite mod
        assert win.meta_banner is None

        # Verify controls are present and editable
        assert win.meta_title_row is not None
        assert win.meta_author_row is not None
        assert win.meta_version_row is not None
        assert win.meta_url_row is not None
        assert win.meta_cat_row is not None
        assert win.meta_choose_img_btn is not None
        assert win.meta_desc_view is not None

        assert win.meta_title_row.get_editable() is True
        assert win.meta_author_row.get_editable() is True
        assert win.meta_version_row.get_editable() is True
        assert win.meta_url_row.get_editable() is True
        assert win.meta_cat_row.get_sensitive() is True
        # Category should be matched by categories name "Visuals" -> index 2
        assert win.meta_cat_row.get_selected() == 2

        assert win.meta_choose_img_btn.get_sensitive() is True
        assert win.meta_desc_view.get_editable() is True
        assert win.meta_preview_view is not None

        # Verify save action button is present
        assert win.meta_save_btn is not None
        assert win.meta_save_btn.has_css_class("suggested-action")


def test_properties_window_metadata_tab_nexus():
    """Test that ModPropertiesWindow hides metadata tab for Nexus-managed mods."""
    item = ModItem(
        mod_uid="93c248b5-2c6a-58f3-9db4-f66834d14743",
        source="nexus",
        provider_mod_id="99999",
        title="Nexus Managed Mod",
        author="Nexus Creator",
        url="https://nexusmods.com/test_game/mods/99999",
        description="Official nexus mod",
    )

    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(1, "Gameplay")]

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")

        # Metadata page should be hidden for Nexus-managed mods
        assert win.metadata_page.get_visible() is False

        # Active tab should fall back to description
        assert win.view_stack.get_visible_child_name() == "description"

        # Default size should be 700x680
        assert win.get_default_size() == (700, 680)

        # No Save button
        assert win.meta_save_btn is None

        # Verify dynamic visibility on set_item
        offsite_item = ModItem(
            mod_uid="52b0ae83-2845-5c13-850f-62d34cf7ea2a",
            title="Offsite Item",
            is_offsite=True,
        )
        win.set_item(offsite_item)
        assert win.metadata_page.get_visible() is True

        # Switching back hides it again
        win.set_item(item)
        assert win.metadata_page.get_visible() is False


def test_properties_window_description_tab():
    """Test that ModPropertiesWindow provides a dedicated description reader tab."""
    item = ModItem(
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        source="nexus",
        provider_mod_id="12345",
        title="Epic Quest Mod",
        author="QuestMaker",
        description=(
            "[b]Welcome[/b] to the epic quest mod!\n\nFeatures:\n- New quests\n- New weapons"
        ),
        url="https://nexusmods.com/test_game/mods/12345",
    )

    mock_manager = MagicMock()
    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item)

        # Default tab is description
        assert win.view_stack.get_visible_child_name() == "description"
        assert win.reader_container is not None

        # 16:9 banner frame
        assert win.banner_frame is not None
        assert abs(win.banner_frame.get_ratio() - (16.0 / 9.0)) < 0.01

        # Title and info row
        assert win.desc_title_label.get_text() == "Epic Quest Mod"
        assert "QuestMaker" in win.desc_subtitle_label.get_text()
        assert "12345" in win.desc_subtitle_label.get_text()

        # Origin button sensitivity
        assert win.btn_origin.get_sensitive() is True


def test_show_description_rebinds_and_escape_closes_the_properties_window(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.properties_window.run_in_background",
        run_in_background_sync,
    )
    first = ModItem(
        mod_uid="de44dd67-951c-5f91-92ca-fefc01ec1a70",
        source=ModSourceType.NEXUS,
        provider_mod_id="111",
        title="First Mod",
        description="First description",
    )
    second = ModItem(
        mod_uid="363ce011-63e1-5889-98d6-1196feb838e3",
        title="Second <Mod>\x00 Edition",
        author="Author & Co <dev>",
        description="Second description\x00ending",
    )
    win = ModPropertiesWindow.open(first, default_tab="description", manager=MagicMock())
    reopened = None
    try:
        assert win.desc_title_label.get_text() == first.title
        assert not win.metadata_page.get_visible()

        rebound = ModPropertiesWindow.open(second, default_tab="description")
        assert rebound is win
        assert rebound.view_stack.get_visible_child_name() == "description"
        assert rebound.desc_title_label.get_text() == "Second <Mod>\ufffd Edition"
        assert second.author in rebound.desc_subtitle_label.get_text()
        assert rebound.metadata_page.get_visible()
        buffers = [
            block.get_buffer()
            for block in find_widgets(rebound.reader_container.content_box, Gtk.TextView)
        ]
        rendered = [buffer.get_text(*buffer.get_bounds(), True) for buffer in buffers]
        assert any("Second description\ufffdending" in text for text in rendered)
        assert all("First description" not in text for text in rendered)
        editable_buffer = rebound.meta_desc_view.get_buffer()
        assert editable_buffer.get_text(*editable_buffer.get_bounds(), True) == (
            "Second description\ufffdending"
        )
        assert second.description == "Second description\x00ending"

        controllers = rebound.observe_controllers()
        assert any(
            controller.emit("key-pressed", Gdk.KEY_Escape, 0, Gdk.ModifierType(0))
            for controller in controllers
            if isinstance(controller, Gtk.EventControllerKey)
        )
        reopened = ModPropertiesWindow.open(first, default_tab="description", manager=MagicMock())
        assert reopened is not rebound
    finally:
        if reopened is not None:
            reopened.close()
            reopened.destroy()
        win.close()
        win.destroy()


def test_properties_window_releases_owned_manager_subscribers(monkeypatch):
    from dunamodmanager.core.events import ProfileActivated, event_bus
    from dunamodmanager.core.manager import ModManager

    monkeypatch.setattr(
        "dunamodmanager.gui.mod_details.properties_window.run_in_background",
        run_in_background_sync,
    )
    item = ModItem(
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        source=ModSourceType.NEXUS,
        provider_mod_id="12345",
        title="Sample Mod",
    )

    def subscriber_count() -> int:
        return len(event_bus._subscribers.get(ProfileActivated, []))

    parent = Gtk.Window()
    shared_manager = ModManager()
    parent.manager = shared_manager
    try:
        for transient_for in (parent, None):
            before_open = subscriber_count()
            for _ in range(2):
                win = ModPropertiesWindow.open(
                    item, transient_for=transient_for, default_tab="description"
                )
                try:
                    if transient_for is parent:
                        assert win.manager is shared_manager
                        assert subscriber_count() == before_open
                    else:
                        # Trigger a lazy service with an event-bus subscription to verify teardown.
                        _ = win.manager.conflict_service
                        assert subscriber_count() > before_open
                finally:
                    win.close()
                    win.destroy()
                assert subscriber_count() == before_open
    finally:
        shared_manager.conflict_service.close()
        parent.destroy()


@pytest.mark.parametrize("description_edit", ["Updated Offsite Description", None])
def test_properties_window_save_metadata_action(description_edit):
    """Test editing fields and clicking save in ModPropertiesWindow."""
    original_description = "Initial\x00Description"
    item = ModItem(
        mod_uid="d4615454-e407-5226-8701-2a31ef7d0442",
        title="Initial Title",
        author="Initial Author",
        description=original_description,
        url="https://example.com/original",
        active_file_name="mod.zip",
        files=[
            {"file_name": "mod.zip", "local_version": "1.0.0", "status": "Installed"},
            {"file_name": "other.zip", "local_version": "0.9", "status": "Downloaded"},
        ],
    )

    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(10, "Armor"), (20, "Weapons")]
    mock_manager.update_offsite_metadata.return_value = None

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")

        # Edit entries
        assert win.meta_title_row is not None
        assert win.meta_author_row is not None
        assert win.meta_version_row is not None
        assert win.meta_url_row is not None
        assert win.meta_desc_view is not None

        win.meta_title_row.set_text("Updated Offsite Title")
        win.meta_author_row.set_text("Updated Offsite Author")
        win.meta_version_row.set_text("2.5.0")
        win.meta_url_row.set_text("https://example.com/updated")
        description_buffer = win.meta_desc_view.get_buffer()
        assert description_buffer.get_text(*description_buffer.get_bounds(), False) == (
            "Initial\ufffdDescription"
        )
        if description_edit is not None:
            description_buffer.set_text(description_edit)
        expected_description = (
            original_description if description_edit is None else description_edit
        )

        # Click save
        assert win.meta_save_btn is not None
        win.meta_save_btn.emit("clicked")

        # Assert manager.update_offsite_metadata was called
        assert mock_manager.update_offsite_metadata.called
        call_kwargs = mock_manager.update_offsite_metadata.call_args[1]
        assert call_kwargs["name"] == "Updated Offsite Title"
        assert call_kwargs["author"] == "Updated Offsite Author"
        assert call_kwargs["version"] == "2.5.0"
        assert call_kwargs["file_name"] == "mod.zip"
        assert item.files[1]["local_version"] == "0.9"
        assert call_kwargs["custom_url"] == "https://example.com/updated"
        assert call_kwargs["description"] == expected_description

        # Assert ModItem was updated in-place
        assert item.title == "Updated Offsite Title"
        assert item.author == "Updated Offsite Author"
        assert item.active_version == "2.5.0"
        assert item.url == "https://example.com/updated"
        assert item.description == expected_description


@pytest.mark.parametrize(
    "filename", ["Upstream Mod-12345-1-2-0-1700000000.zip", "Local Mod-v1.2.0.zip"]
)
def test_linking_local_nexus_archive_fetches_metadata_and_can_retry(
    test_plugin, isolated_db, tmp_path, monkeypatch, filename
):
    game = test_plugin.domain_name
    monkeypatch.setattr(config, "get_active_game_id", lambda: game)
    archive = tmp_path / filename
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("data.txt", "local mod contents")

    url = f"https://www.nexusmods.com/{game}/mods/12345?tab=files"
    upstream = {
        "name": "Upstream Mod",
        "author": "Upstream Author",
        "version": "2.4.0",
        "description": "Upstream description",
        "picture_url": "https://example.com/upstream.png",
        "category_id": 7,
        "updated_timestamp": 1_700_000_000,
    }
    fetch = MagicMock(side_effect=[requests.ConnectionError("Connection lost"), upstream])
    monkeypatch.setattr(NexusAPIClient, "get_mod", fetch)
    manager = ModManager(db=isolated_db)
    try:
        mod_uid = manager.ingest_offsite_mod(game, archive)
        (local_mod,) = manager.get_local_mods(game)
        item = ModItem(**local_mod)
        old_metadata = dict(isolated_db.get_mod_metadata(game, mod_uid))
        file_id = isolated_db.get_file_id_by_filename(game, mod_uid, archive.name)
        assert file_id

        with patch("dunamodmanager.gui.mod_details.properties_window.texture_cache") as images:
            win = ModPropertiesWindow(item=item, default_tab="metadata", manager=manager)
            try:
                win.meta_url_row.set_text(url)
                win.meta_save_btn.emit("clicked")

                assert item.is_offsite
                assert win.view_stack.get_visible_child_name() == "metadata"
                assert win.meta_url_row.get_text() == url
                assert win.meta_save_btn.get_sensitive()
                assert isolated_db.identities.get(mod_uid).source == ModSourceType.OFFSITE
                assert dict(isolated_db.get_mod_metadata(game, mod_uid)) == old_metadata

                win.meta_save_btn.emit("clicked")

                assert item.is_nexus
                assert item.mod_uid == mod_uid
                assert item.provider_mod_id == "12345"
                assert item.author == upstream["author"]
                assert item.description == upstream["description"]
                assert item.picture_url == upstream["picture_url"]
                assert item.active_upstream_version == upstream["version"]
                assert item.active_version == local_mod["files"][0]["local_version"]
                assert win.view_stack.get_visible_child_name() == "description"
                assert not win.metadata_page.get_visible()
                assert upstream["author"] in win.desc_subtitle_label.get_text()
                assert images.load_cover_async.call_args.args[:2] == (mod_uid, item.picture_url)
            finally:
                win.close()
                win.destroy()

        assert fetch.call_count == 2
        fetch.assert_called_with(game, "12345")
        assert isolated_db.identities.get(mod_uid).source == ModSourceType.NEXUS
        assert (
            isolated_db.get_file_id_by_filename(game, mod_uid, archive.name) == f"local:{file_id}"
        )
        (reloaded,) = manager.get_local_mods(game, mod_uids=[mod_uid])
        assert reloaded["author"] == upstream["author"]
        assert reloaded["files"][0]["version"] == upstream["version"]
        assert reloaded["files"][0]["local_version"] == "1.2.0"
    finally:
        manager.close()


def test_properties_window_origin_click_resolves_registry_url(monkeypatch):
    """Test that clicking origin resolves live URL from registry in worker."""
    item = ModItem(
        mod_uid="d4615454-e407-5226-8701-2a31ef7d0442",
        title="Test Mod",
        author="Author",
        url="https://stale.invalid/cached",
    )
    mock_manager = MagicMock()
    mock_manager.get_mod_browser_url.return_value = "https://current.example/resolved"
    opened = []
    monkeypatch.setattr("dunamodmanager.gui.mod_details.properties_window.open_url", opened.append)

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item)
        win._on_origin_clicked(win.btn_origin)

        mock_manager.get_mod_browser_url.assert_called_once_with(win.game_name, item.mod_uid)
        assert opened == ["https://current.example/resolved"]

        # Generation guard: stale callback after generation increment is dropped
        opened.clear()
        pending = []
        monkeypatch.setattr(
            "dunamodmanager.gui.mod_details.properties_window.run_in_background",
            lambda *args: pending.append(args),
        )
        win._on_origin_clicked(win.btn_origin)
        task, success, _ = pending.pop()
        res_url = task()
        win._load_generation += 1
        success(res_url)
        assert len(opened) == 0


@pytest.mark.parametrize("source", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE])
def test_properties_window_metadata_refresh_uses_registry_and_retains_mod_uid(monkeypatch, source):
    """Test metadata refresh validates provider source in registry and saves with mod_uid."""
    item = ModItem(
        mod_uid="d4615454-e407-5226-8701-2a31ef7d0442",
        title="Test Mod",
        source=source,
    )
    summary = SimpleNamespace(description="Updated description", picture_url="")
    mock_manager = MagicMock()
    mock_manager.get_mod_identity.return_value = SimpleNamespace(source=source)
    mock_manager.get_mod_browser_url.return_value = "https://example.com/repo"
    mock_manager.fetch_github_repo_summary.return_value = summary
    mock_manager.fetch_thunderstore_package_summary.return_value = summary

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")
        win._on_refresh_github_metadata_clicked()

        mock_manager.get_mod_identity.assert_called_once_with(win.game_name, item.mod_uid)
        mock_manager.get_mod_browser_url.assert_called_once_with(win.game_name, item.mod_uid)
        service = (
            mock_manager.github_service
            if source == ModSourceType.GITHUB
            else mock_manager.thunderstore_service
        )
        assert service.save_summary_to_db.called
        save_kwargs = service.save_summary_to_db.call_args.kwargs
        assert save_kwargs["mod_uid"] == item.mod_uid
        assert save_kwargs["custom_name"] == "Test Mod"


def test_properties_window_metadata_refresh_aborts_on_provider_mismatch():
    """Test metadata refresh fails cleanly when provider identity doesn't match."""
    item = ModItem(
        mod_uid="d4615454-e407-5226-8701-2a31ef7d0442",
        title="Test Mod",
        is_thunderstore=False,
    )
    mock_manager = MagicMock()
    mock_manager.get_mod_identity.return_value = SimpleNamespace(source=ModSourceType.OFFSITE)

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")
        win._on_refresh_github_metadata_clicked()
        assert not mock_manager.github_service.save_summary_to_db.called
        assert win.btn_refresh_meta.get_sensitive() is True


def test_properties_window_guards_unsaved_metadata_on_close_and_escape():
    """Verify unsaved metadata edits prompt before closing on Escape or close-request."""
    item = ModItem(
        mod_uid="0db8fdfc-d939-5cee-9b99-5746a19dc192",
        title="Offsite Mod",
        author="Author",
        description="Original description",
    )
    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(1, "Gameplay")]
    mock_manager.update_offsite_metadata.return_value = None

    with (
        patch(
            "dunamodmanager.gui.mod_details.properties_window.ModManager",
            return_value=mock_manager,
        ),
        patch("dunamodmanager.gui.mod_details.properties_window.Adw.AlertDialog") as mock_alert_cls,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")
        assert win.meta_title_row is not None
        assert win.meta_save_btn is not None

        mock_alert = MagicMock()
        mock_alert_cls.new.return_value = mock_alert
        callbacks = {}

        def _fake_connect(sig, fn):
            callbacks[sig] = fn

        mock_alert.connect.side_effect = _fake_connect

        # Dirty the title field
        win.meta_title_row.set_text("Edited Unsaved Title")
        assert win._has_unsaved_metadata() is True

        # close-request (X button) blocks close and shows prompt
        blocked = win._on_properties_close(win)
        assert blocked is True
        assert win._closed is False
        mock_alert_cls.new.assert_called_once()
        mock_alert.set_default_response.assert_called_with("cancel")
        mock_alert.set_close_response.assert_called_with("cancel")

        # Canceling keeps window open and preserves edits
        callbacks["response"](mock_alert, "cancel")
        assert win._closed is False
        assert win.meta_title_row.get_text() == "Edited Unsaved Title"

        # Escape / win.close() also guards unsaved edits
        win.close()
        assert win._closed is False
        assert mock_alert_cls.new.call_count == 2

        # Confirming discard closes the window
        callbacks["response"](mock_alert, "discard")
        assert win._closed is True

    # Saving changes clears dirty state so subsequent close succeeds immediately
    item2 = ModItem(
        mod_uid="52b0ae83-2845-5c13-850f-62d34cf7ea2a",
        title="Second Offsite Mod",
        author="Author",
    )
    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win2 = ModPropertiesWindow(item=item2, default_tab="metadata")
        assert win2.meta_title_row is not None
        assert win2.meta_save_btn is not None
        win2.meta_title_row.set_text("Saved Title")
        win2.meta_save_btn.emit("clicked")
        assert win2._has_unsaved_metadata() is False
        win2.close()
        assert win2._closed is True


def test_properties_window_category_load_dispatched_to_background(monkeypatch):
    """Verify metadata category SQLite lookup runs via run_in_background."""
    from dunamodmanager.gui.mod_details import properties_window

    bg_tasks = []
    monkeypatch.setattr(
        properties_window,
        "run_in_background",
        lambda task, succ=None, err=None: bg_tasks.append((task, succ, err)),
    )
    item = ModItem(
        mod_uid="0db8fdfc-d939-5cee-9b99-5746a19dc192",
        title="Offsite Mod",
        categories="Visuals",
    )
    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = [(1, "Gameplay"), (2, "Visuals")]

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")
        mock_manager.db.get_game_categories.assert_not_called()
        assert len(bg_tasks) >= 1
        while bg_tasks:
            task, succ, _err = bg_tasks.pop(0)
            cats = task()
            succ(cats)
        assert mock_manager.db.get_game_categories.called
        assert win.meta_cat_row is not None
        assert win.meta_cat_row.get_selected() == 2
        win.close()


def test_metadata_preview_uses_rich_text_container_and_renders_block_widgets():
    """Metadata preview reuses RichTextContainer so tables and code render as full blocks."""
    from dunamodmanager.gui.components.rich_text_viewer import (
        CodeBlockWidget,
        RichTextContainer,
        TableBlockWidget,
    )

    markdown_desc = (
        "## Platform compatibility chart\n\n"
        "| Platform | Windows | Linux |\n"
        "| --- | --- | --- |\n"
        "| Unity Mono | Yes | Yes |\n"
        "| Unity IL2CPP | Yes | Experimental |\n\n"
        "```bash\n./run.sh\n```\n"
    )
    item = ModItem(
        mod_uid="0db8fdfc-d939-5cee-9b99-5746a19dc192",
        title="Markdown Mod",
        author="Author",
        description=markdown_desc,
    )
    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = []

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item, default_tab="metadata")
        try:
            assert isinstance(win.meta_preview_view, RichTextContainer)
            assert type(win.meta_preview_view) is type(win.reader_container)

            block_children: list[object] = []
            child = win.meta_preview_view.content_box.get_first_child()
            while child is not None:
                block_children.append(child)
                child = child.get_next_sibling()

            assert any(isinstance(w, TableBlockWidget) for w in block_children)
            assert any(isinstance(w, CodeBlockWidget) for w in block_children)
        finally:
            win.close()


def test_metadata_description_edit_and_preview_share_resizable_height():
    """Edit and Preview modes live in one ResizableBox and preserve height across mod rebinds."""
    from gi.repository import Gtk

    from dunamodmanager.gui.components.resizable_box import ResizableBox

    item1 = ModItem(
        mod_uid="0db8fdfc-d939-5cee-9b99-5746a19dc192",
        title="First Local Mod",
        author="Author",
        description="First description",
    )
    item2 = ModItem(
        mod_uid="52b0ae83-2845-5c13-850f-62d34cf7ea2a",
        title="Second Local Mod",
        author="Author",
        description="Second description",
    )
    mock_manager = MagicMock()
    mock_manager.db.get_game_categories.return_value = []

    with patch(
        "dunamodmanager.gui.mod_details.properties_window.ModManager",
        return_value=mock_manager,
    ):
        win = ModPropertiesWindow(item=item1, default_tab="metadata")
        try:
            assert isinstance(win.meta_desc_resizable_box, ResizableBox)
            assert win.meta_desc_resizable_box.get_content_height() == (
                ResizableBox.DEFAULT_INITIAL_HEIGHT
            )

            # Both Edit and Preview views are hosted inside the same ResizableBox content stack
            stack = win.meta_desc_resizable_box._content
            assert isinstance(stack, Gtk.Stack)
            assert stack.get_child_by_name("edit") is not None
            assert stack.get_child_by_name("preview") is win.meta_preview_view

            # Resizing updates the shared stack height and persists across mod rebinds
            win.meta_desc_resizable_box.set_content_height(380)
            assert win.meta_desc_resizable_box.get_content_height() == 380

            old_box = win.meta_desc_resizable_box
            old_preview = win.meta_preview_view
            win.set_item(item2, default_tab="metadata")

            assert old_box._cleaned_up is True
            assert old_preview is not None and old_preview._cleaned_up is True
            assert win.meta_desc_resizable_box is not None
            assert win.meta_desc_resizable_box.get_content_height() == 380
        finally:
            win.close()
            assert win.meta_desc_resizable_box is None
            assert win.meta_preview_view is None


pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture(autouse=True)
def metadata_workers(monkeypatch):
    from dunamodmanager.gui.mod_details import properties_window

    def run(task, on_success=None, on_error=None):
        try:
            result = task()
        except Exception as error:
            if on_error:
                on_error(error)
            else:
                raise
        else:
            if on_success:
                on_success(result)

    monkeypatch.setattr(properties_window, "run_in_background", run)
