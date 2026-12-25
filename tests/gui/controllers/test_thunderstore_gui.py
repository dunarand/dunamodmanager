from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gi
import pytest

from tests.async_helpers import run_in_background_sync

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gio", "2.0")
from gi.repository import GLib  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.services.thunderstore_service import (  # noqa: E402
    ThunderstorePackageSummary,
)
from dunamodmanager.gui.dialogs.provider_mod_dialog import (  # noqa: E402
    AddThunderstoreModDialog,
)
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402
from dunamodmanager.gui.menus.mod_context_menu import (  # noqa: E402
    _build_dependencies_section,
    _build_links_menu,
)
from dunamodmanager.gui.mod_details.requirements_section import (  # noqa: E402
    ModRequirementsSection,
)
from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.preferences.window import PreferencesWindow  # noqa: E402


def test_mod_item_thunderstore_properties() -> None:
    """Verify ModItem recognizes Thunderstore IDs and unavailable status."""
    item_ts = ModItem(
        mod_uid="4e444f38-d3b0-53f1-8298-b58bca08cb77",
        source="thunderstore",
        provider_mod_id="TestTeam/TestPackage",
        title="Test Package",
        description="Unavailable on Thunderstore - archived upstream",
    )
    assert item_ts.is_thunderstore is True
    assert item_ts.is_github is False
    assert item_ts.is_offsite is False
    assert item_ts.is_nexus is False
    assert item_ts.source_type == "thunderstore"
    assert item_ts.is_unavailable is True

    item_other = ModItem(
        mod_uid="0ac1a93e-5ca7-5688-ada8-f16e72c9ddc1",
        source="nexus",
        provider_mod_id="12345",
        title="Nexus Mod",
    )
    assert item_other.is_thunderstore is False


def test_add_thunderstore_mod_dialog_lifecycle(tmp_path: Path) -> None:
    """Verify AddThunderstoreModDialog fetch, summary population, and confirm actions."""
    mock_ctrl = MagicMock()
    mock_manager = MagicMock()
    mock_manager.db.identities.get_by_provider.return_value = None
    mock_manager.get_mod_browser_url.return_value = (
        "https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/"
    )
    mock_manager.db.get_mod_files_all.return_value = []
    mock_ctrl.manager = mock_manager
    mock_ctrl.window = MagicMock(current_game="test_game")

    dlg = AddThunderstoreModDialog(controller=mock_ctrl, game_id="test_game")
    try:
        # Invalid input initially disables confirm
        dlg.url_row.set_text("not_a_valid_package")
        assert dlg.confirm_btn.get_sensitive() is False

        # Valid slug
        dlg.url_row.set_text("TestTeam/TestPackage")
        assert dlg.confirm_btn.get_sensitive() is True

        # Apply summary
        mock_summary = ThunderstorePackageSummary(
            namespace="TestTeam",
            name="TestPackage",
            full_name="TestTeam-TestPackage",
            display_name="Test Package",
            author="TestTeam",
            description="Markdown description",
            short_description="TestFramework pack",
            package_url="https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
            website_url="https://github.com/TestTeam/TestFramework",
            donation_link=None,
            picture_url="https://ccdn.thunderstore.io/icon.png",
            community="test_game",
            versions=[
                SimpleNamespace(
                    version_number="5.4.2351",
                    version="5.4.2351",
                    full_name="TestTeam-TestPackage-5.4.2351",
                    description="",
                    icon=None,
                    download_url="",
                ),
                SimpleNamespace(
                    version_number="5.4.2200",
                    version="5.4.2200",
                    full_name="TestTeam-TestPackage-5.4.2200",
                    description="",
                    icon=None,
                    download_url="",
                ),
            ],
            latest_version="5.4.2351",
        )
        dlg.apply_fetched_summary(mock_summary)
        assert dlg.summary_group.get_visible() is True
        assert dlg.name_row.get_text() == "Test Package"
        assert dlg.get_selected_version() == "5.4.2351"

        # Check direct download dispatch
        with patch(
            "dunamodmanager.gui.dialogs.provider_mod_dialog.run_in_background",
            side_effect=run_in_background_sync,
        ):
            dlg._on_confirm_clicked(dlg.confirm_btn)
            mock_manager.download_thunderstore_package.assert_called_once()

        # Check local path association on a newly opened dialog.
        dlg.destroy()
        dlg = AddThunderstoreModDialog(controller=mock_ctrl, game_id="test_game")
        dlg.url_row.set_text("TestTeam/TestPackage")
        dlg.apply_fetched_summary(mock_summary)
        test_archive = tmp_path / "TestTeam-TestPackage-5.4.2351.zip"
        test_archive.write_bytes(b"dummy_zip")
        dlg.set_local_path(test_archive)
        assert dlg.confirm_btn.get_label() == translate(
            "ui.dialogs.add_thunderstore_mod.add_local_btn"
        )

        with patch(
            "dunamodmanager.gui.dialogs.provider_mod_dialog.run_in_background",
            side_effect=run_in_background_sync,
        ):
            dlg._on_confirm_clicked(dlg.confirm_btn)
            mock_manager.ingest_thunderstore_mod_from_path.assert_called_once()
    finally:
        dlg.close()
        dlg.destroy()


def test_update_checker_thunderstore_direct_and_browser() -> None:
    """Verify UpdateCheckerMixin respects open_thunderstore_updates_in_browser preference."""
    ts_item = ModItem(
        mod_uid="4e444f38-d3b0-53f1-8298-b58bca08cb77",
        source="thunderstore",
        provider_mod_id="TestTeam/TestPackage",
        title="Test Package",
        url="https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        custom_url="https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        latest_version="5.4.2351",
        update_file_id="ts_file_2351",
        is_outdated=True,
    )
    assert ts_item.is_thunderstore is True

    mock_manager = MagicMock()
    mock_manager.db.identities.get_by_provider.return_value = None
    mock_manager.get_mod_browser_url.return_value = (
        "https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/"
    )
    mock_manager.db.get_mod_files_all.return_value = []
    mock_manager.get_known_games.return_value = ["test_game"]
    with patch("dunamodmanager.gui.main_window.ModManager", return_value=mock_manager):
        win = MainWindow()
        try:
            old_pref = config.open_thunderstore_updates_in_browser
            try:
                # 1. Browser mode
                config.open_thunderstore_updates_in_browser = True
                with patch(
                    "dunamodmanager.gui.controllers.update_checker.open_url"
                ) as mock_open_url:
                    win.update_checker._open_update_urls([ts_item])
                    mock_open_url.assert_called_once_with(
                        "https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/"
                    )

                # 2. Direct download mode (default)
                config.open_thunderstore_updates_in_browser = False
                with patch(
                    "dunamodmanager.gui.controllers.update_checker.run_in_background",
                    side_effect=lambda task, ok, err: ok(task()) if ok else task(),
                ):
                    win.update_checker._open_update_urls([ts_item])
                    mock_manager.download_thunderstore_package.assert_called_once()
            finally:
                config.open_thunderstore_updates_in_browser = old_pref
        finally:
            win.destroy()


def test_requirements_section_thunderstore_1click_install() -> None:
    """Verify ModRequirementsSection provides 1-Click install for missing dependencies."""
    mock_manager = MagicMock()
    mock_manager.db.identities.get_by_provider.return_value = None
    mock_manager.get_mod_browser_url.return_value = (
        "https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/"
    )
    mock_manager.db.get_mod_files_all.return_value = []
    mod_item = ModItem(
        mod_uid="578b3d3f-7db8-546e-8d6d-1153227272b8",
        title="User Mod",
    )
    mock_win = MagicMock()
    mock_win.manager = mock_manager

    sec = ModRequirementsSection(
        manager=mock_manager,
        get_current_item=lambda: mod_item,
        get_root_window=lambda: mock_win,
    )
    try:
        missing_req = {
            "req_mod_uid": "4e444f38-d3b0-53f1-8298-b58bca08cb77",
            "req_mod_name": "Test Package",
            "notes": "Requires v5.4.2351 or newer",
            "url": "https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
            "is_installed": False,
            "status": "missing",
            "is_external": False,
            "version": "5.4.2351",
        }

        card = sec._create_requirement_card(missing_req, mod_item, "test_game")
        assert hasattr(card, "btn_install_ts")
        assert card.btn_install_ts is not None

        with patch(
            "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
            side_effect=run_in_background_sync,
        ):
            card.btn_install_ts.emit("clicked")
            mock_manager.download_thunderstore_package.assert_called_once()
    finally:
        pass


@pytest.mark.parametrize(
    "spoofed_url",
    [
        "https://evil.example/thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        "https://evil.example/?ref=thunderstore.io",
        "https://not-thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        "https://thunderstore.io.evil.example/c/test_game/p/TestTeam/TestPackage/",
        "https://thunderstore.io@evil.example/c/test_game/p/TestTeam/TestPackage/",
        "https://evil.example\\.thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        "https://thunderstore.io:badport/c/test_game/p/TestTeam/TestPackage/",
        "javascript://thunderstore.io/%0aalert(1)",
    ],
)
def test_requirements_section_rejects_spoofed_thunderstore_urls(spoofed_url: str) -> None:
    """Only genuine thunderstore.io hosts expose Thunderstore install and link metadata."""
    mock_manager = MagicMock()
    mock_manager.db.identities.get_by_provider.return_value = None
    mock_manager.db.get_mod_files_all.return_value = []
    mod_item = ModItem(
        mod_uid="578b3d3f-7db8-546e-8d6d-1153227272b8",
        title="User Mod",
    )
    mock_win = MagicMock()
    mock_win.manager = mock_manager

    sec = ModRequirementsSection(
        manager=mock_manager,
        get_current_item=lambda: mod_item,
        get_root_window=lambda: mock_win,
    )
    try:
        untrusted_req = {
            "req_mod_uid": "4e444f38-d3b0-53f1-8298-b58bca08cb77",
            "req_mod_name": "External Requirement",
            "notes": "",
            "url": spoofed_url,
            "is_installed": False,
            "status": "missing",
            "is_external": True,
        }
        card = sec._create_requirement_card(untrusted_req, mod_item, "test_game")
        assert getattr(card, "btn_install_ts", None) is None
        assert card.btn_link is not None
        assert card.btn_link.get_tooltip_text() != translate(
            "ui.mod_details.description_window.open_on_thunderstore"
        )
    finally:
        sec.cleanup()


def test_mod_context_menu_thunderstore() -> None:
    """Verify ModContextMenu presents Thunderstore-specific actions."""
    ts_item = ModItem(
        mod_uid="4e444f38-d3b0-53f1-8298-b58bca08cb77",
        source="thunderstore",
        provider_mod_id="TestTeam/TestPackage",
        title="Test Package",
        url="https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
        custom_url="https://thunderstore.io/c/test_game/p/TestTeam/TestPackage/",
    )
    variant = GLib.Variant.new_string(ts_item.mod_uid)

    # Dependencies section: fetch requirements is shown when unsynced, remove when synced
    dep_sec = _build_dependencies_section([ts_item], True, ts_item, variant, variant)
    dep_actions = [
        dep_sec.get_item_attribute_value(i, "action", GLib.VariantType.new("s")).get_string()
        for i in range(dep_sec.get_n_items())
        if dep_sec.get_item_attribute_value(i, "action", GLib.VariantType.new("s")) is not None
    ]
    assert "win.fetch_requirements_mod" in dep_actions

    ts_item.has_requirements_synced = True
    dep_sec_synced = _build_dependencies_section([ts_item], True, ts_item, variant, variant)
    dep_actions_synced = [
        dep_sec_synced.get_item_attribute_value(i, "action", GLib.VariantType.new("s")).get_string()
        for i in range(dep_sec_synced.get_n_items())
        if dep_sec_synced.get_item_attribute_value(i, "action", GLib.VariantType.new("s"))
        is not None
    ]
    assert "win.fetch_requirements_mod" not in dep_actions_synced
    assert "win.remove_requirements_mod" in dep_actions_synced

    # Bottom section: open on Thunderstore and author page
    bot_sec = _build_links_menu([ts_item], True, ts_item, variant, variant)
    bot_labels = [
        bot_sec.get_item_attribute_value(i, "label", GLib.VariantType.new("s")).get_string()
        for i in range(bot_sec.get_n_items())
        if bot_sec.get_item_attribute_value(i, "label", GLib.VariantType.new("s")) is not None
    ]
    assert translate("ui.menus.mod.open_on_thunderstore") in bot_labels
    assert translate("ui.menus.mod.author_on_thunderstore") in bot_labels


def test_preferences_thunderstore_switch() -> None:
    """Verify PreferencesWindow contains the Thunderstore browser update switch."""
    from tests.preferences_helpers import select_preferences_tab

    orig = config.open_thunderstore_updates_in_browser
    pref_win = PreferencesWindow()
    try:
        select_preferences_tab(pref_win, "behavior")
        assert pref_win.open_thunderstore_updates_in_browser_switch.get_active() is False

        pref_win.open_thunderstore_updates_in_browser_switch.set_active(True)
        assert config.open_thunderstore_updates_in_browser is True
        pref_win.open_thunderstore_updates_in_browser_switch.set_active(False)
        assert config.open_thunderstore_updates_in_browser is False
    finally:
        config.open_thunderstore_updates_in_browser = orig
        pref_win.close()
        pref_win.destroy()


def test_requirements_section_thunderstore_sync_enabled_and_dispatches(monkeypatch) -> None:
    """Verify unsynced Thunderstore mods expose and dispatch upstream requirements sync."""
    mock_manager = MagicMock()
    mock_manager.has_mod_requirements_synced.return_value = True
    mock_manager.get_dependency_status.return_value = []
    mock_manager.get_mod_dlc_requirements.return_value = []

    ts_item = ModItem(
        mod_uid="6c339c9b-7f95-5a4c-a6bb-312345678901",
        source="thunderstore",
        provider_mod_id="TestTeam/TestPackage",
        title="Test Package",
    )
    mock_win = MagicMock()
    mock_win.manager = mock_manager

    sec = ModRequirementsSection(
        manager=mock_manager,
        get_current_item=lambda: ts_item,
        get_root_window=lambda: mock_win,
    )
    try:
        sec.populate_requirements(([], []), ts_item, "test_game", has_synced=False)
        assert sec.btn_sync.get_visible() is True
        assert sec.btn_sync.get_sensitive() is True

        monkeypatch.setattr(
            "dunamodmanager.gui.mod_details.requirements_section.run_in_background",
            lambda task, on_success=None, on_error=None: (
                on_success(task()) if on_success else task()
            ),
        )
        sec._on_sync_requirements_clicked(sec.btn_sync)
        mock_manager.fetch_and_store_mod_requirements.assert_called_once_with(
            config.get_active_game_id(), ts_item.mod_uid
        )
    finally:
        sec.cleanup()


pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture(autouse=True)
def provider_workers(monkeypatch):
    from dunamodmanager.gui.controllers import update_checker
    from dunamodmanager.gui.controllers.mod_actions import ingestion
    from dunamodmanager.gui.dialogs import provider_mod_dialog

    def run(task, on_success=None, on_error=None):
        result = task()
        if on_success:
            on_success(result)

    monkeypatch.setattr(ingestion, "run_in_background", run)
    monkeypatch.setattr(provider_mod_dialog, "run_in_background", run)
    monkeypatch.setattr(update_checker, "run_in_background", run)
