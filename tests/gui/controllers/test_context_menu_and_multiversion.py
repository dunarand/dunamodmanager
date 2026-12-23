from typing import Any
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.manager import ModManager  # noqa: E402
from dunamodmanager.gui.main_window import MainWindow  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import wait_until  # noqa: E402


def test_mod_item_multiversion_is_outdated():
    files = [
        {
            "file_name": "mod_v1.0.zip",
            "local_version": "1.0",
            "version": "2.0",
            "status": "Downloaded",
            "is_outdated": True,
            "update_file_id": "999",
        },
        {
            "file_name": "mod_v2.0.zip",
            "local_version": "2.0",
            "version": "2.0",
            "status": "Downloaded",
            "is_outdated": False,
            "update_file_id": "",
        },
    ]

    item = ModItem(
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        source="nexus",
        provider_mod_id="123",
        title="Test Mod",
        active_file_name="mod_v2.0.zip",
        is_outdated=False,
        files=files,
    )

    # Active file is v2.0, so is_outdated must be False
    assert not item.is_outdated

    # Switch active file to v1.0
    item.active_file_name = "mod_v1.0.zip"
    assert item.is_outdated

    # Switch back to v2.0
    item.active_file_name = "mod_v2.0.zip"
    assert not item.is_outdated


def test_manager_delete_other_versions(tmp_path):
    from dunamodmanager.core.db import DatabaseManager
    from tests.integration.identity_helpers import arrange_mod_identity

    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    db_path = tmp_path / "test.db"
    mod_uid = "c1eadddb-e1c2-5adf-9f58-198d45560e11"
    other_uid = "d2fbeddc-f2d3-5bef-af69-2a9e56671f22"
    f1_name = "TestMod-100-1-0-1600000000.zip"
    f2_name = "TestMod-100-2-0-1600000001.zip"
    f3_name = "OtherMod-200-1-0-1600000002.zip"
    f1 = dl_dir / f1_name
    f2 = dl_dir / f2_name
    f3 = dl_dir / f3_name
    f1.write_text("v1")
    f2.write_text("v2")
    f3.write_text("v3")

    db = DatabaseManager(db_path)
    try:
        arrange_mod_identity(db, mod_uid, "test_game", "100")
        arrange_mod_identity(db, other_uid, "test_game", "200")
        db.save_local_file("test_game", mod_uid, f1_name, "Downloaded")
        db.save_local_file("test_game", mod_uid, f2_name, "Downloaded")
        db.save_local_file("test_game", other_uid, f3_name, "Downloaded")

        mgr = ModManager(db=db)
        try:
            mgr.get_local_mods = MagicMock(
                return_value=[
                    {
                        "mod_uid": mod_uid,
                        "title": "Test Mod",
                        "files": [
                            {"file_name": f1_name},
                            {"file_name": f2_name},
                        ],
                    }
                ]
            )
            with patch(
                "dunamodmanager.core.config.config.get_game_download_dir",
                return_value=dl_dir,
            ):
                deleted = mgr.delete_other_versions(
                    game_name="test_game",
                    mod_uid=mod_uid,
                    title="Test Mod",
                    keep_file_name=f2_name,
                )
        finally:
            mgr.close()

        assert deleted == [f1_name]
        assert not f1.exists()
        assert f2.exists()
        assert f3.exists()
        with db.get_connection() as conn:
            rows = {
                row["file_name"]: row["status"]
                for row in conn.execute(
                    "SELECT file_name, status FROM local_files WHERE game_id = ?", ("test_game",)
                )
            }
        assert rows == {f2_name: "Downloaded", f3_name: "Downloaded"}
    finally:
        db.close()


def test_main_window_context_menu_actions(monkeypatch):
    Adw.init()
    win = MainWindow()
    try:
        with patch("subprocess.Popen") as mock_popen:
            item = ModItem(
                mod_uid="c1eadddb-e1c2-5adf-9f58-198d45560e11",
                source="nexus",
                provider_mod_id="100",
                title="Test Mod",
                author="ModAuthor",
                category_id=12,
                active_file_name="test.zip",
            )
            monkeypatch.setattr(win, "_get_mod_item_by_id", lambda _: item)

            # Open Author Page
            win.on_open_author_page(None, GLib.Variant.new_string("100_Test Mod"))
            assert mock_popen.called
            url_called = mock_popen.call_args[0][0][1]
            assert "ModAuthor" in url_called

            # Open Category Page
            mock_popen.reset_mock()
            win.on_open_category_page(None, GLib.Variant.new_string("100_Test Mod"))
            assert mock_popen.called
            url_called = mock_popen.call_args[0][0][1]
            assert "/categories/12/" in url_called

            # Dependency Actions verification
            with patch(
                "dunamodmanager.gui.dependency_graph.DependencyGraphWindow.open"
            ) as mock_graph_open:
                win.on_view_dependency_graph(None, GLib.Variant.new_string("100_Test Mod"))
                mock_graph_open.assert_called_once()
                assert mock_graph_open.call_args.kwargs["focus_mod_uid"] == item.mod_uid
                assert mock_graph_open.call_args.kwargs["parent_window"] is win

            with patch(
                "dunamodmanager.gui.mod_details.ModPropertiesWindow.open"
            ) as mock_props_open:
                win.on_edit_dependencies_mod(None, GLib.Variant.new_string("100_Test Mod"))
                assert mock_props_open.called
                assert mock_props_open.call_args[1].get("default_tab") == "dependencies"
    finally:
        win.destroy()


def test_dependency_graph_window_singleton(monkeypatch):
    from gi.repository import WebKit

    from dunamodmanager.gui.dependency_graph import DependencyGraphWindow
    from dunamodmanager.gui.dependency_graph import window as graph_window
    from dunamodmanager.gui.dependency_graph.sandbox import (
        SandboxPreflightResult,
        SandboxPreflightStatus,
    )

    cls = DependencyGraphWindow
    cls._take_pending_request()
    monkeypatch.setattr(cls, "_instance", None)
    monkeypatch.setattr(cls, "_preflight_in_progress", False)
    monkeypatch.setattr(cls, "_sandbox_verified", False)
    monkeypatch.delenv("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS", raising=False)
    monkeypatch.delenv("DMM_DISABLE_DEPENDENCY_GRAPH", raising=False)
    monkeypatch.setattr(
        graph_window,
        "check_webkit_sandbox",
        lambda: SandboxPreflightResult(SandboxPreflightStatus.AVAILABLE),
    )
    monkeypatch.setattr(WebKit.WebView, "load_uri", lambda *_args: None)

    Adw.init()
    mock_mgr = MagicMock()
    mock_mgr.get_library_dependency_graph.return_value = {
        "nodes": [],
        "edges": [],
    }

    try:
        assert cls.open("test_game", mock_mgr) is None
        wait_until(lambda: cls._instance is not None)
        win1 = cls._instance
        win2 = cls.open("test_game", mock_mgr, focus_mod_uid="test_mod")
        assert win2 is win1
        assert win1.focus_mod_uid == "test_mod"
        win1.close()
        assert cls._instance is None
    finally:
        if cls._instance is not None:
            cls._instance.close()
        cls._take_pending_request()


def test_active_filter_chip():
    from dunamodmanager.gui import symbolic_icons as icons
    from dunamodmanager.gui.components.active_filter_chip import ActiveFilterChip

    dismissed = False

    def _on_dismiss():
        nonlocal dismissed
        dismissed = True

    chip = ActiveFilterChip(
        label="Test Script Extender",
        icon_name=icons.GENERIC_LINK,
        on_dismiss=_on_dismiss,
        max_chars=10,
    )
    assert chip.label_widget.get_text() == "Test Script Extender"
    assert "Test Script Extender" in chip.get_tooltip_text()

    chip.set_filter("Test Engine Extender", icon_name=icons.GENERIC_LINK)
    assert chip.label_widget.get_text() == "Test Engine Extender"
    assert "Test Engine Extender" in chip.get_tooltip_text()
    assert chip.get_visible() is True

    chip.clear()
    assert chip.get_visible() is False
    assert dismissed is True


def test_batch_assign_requirements_dialog_init():
    from dunamodmanager.gui.batch_requirements_dialog import BatchAssignRequirementsDialog

    parent = Gtk.Window()
    mgr = MagicMock()
    called = False

    def _on_done():
        nonlocal called
        called = True

    dlg = BatchAssignRequirementsDialog(
        parent=parent,
        game_name="Test Game",
        target_mods=[{"mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25", "title": "Mod 101"}],
        manager=mgr,
        on_assigned=_on_done,
    )
    assert dlg.on_applied is not None
    dlg.on_applied()
    assert called is True
    dlg.close()


def test_add_custom_mod_requirement_kwargs(tmp_path):
    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(tmp_path / "test.sqlite")
    from tests.gui.identity_data import seed_parents

    seed_parents(
        db,
        [
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "2f0abcc2-fde1-5c63-9702-ba12f8faa684",
            "69ef0155-d7ae-5917-91a6-5575e802eac4",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            "a1d6edb1-d0b1-55c5-8ff8-0c74557859e1",
            "c1eadddb-e1c2-5adf-9f58-198d45560e11",
            "d74493a7-3b31-5c0c-a5c9-3c1a8f9480d2",
            "e3403256-841b-5e3b-a5a1-e327bb90849a",
        ],
    )
    mgr = ModManager(db=db)
    mgr.add_custom_mod_requirement(
        "Test Game",
        "c1eadddb-e1c2-5adf-9f58-198d45560e11",
        "69ef0155-d7ae-5917-91a6-5575e802eac4",
        req_name="Custom Prerequisite",
        is_optional=True,
    )
    reqs = mgr.get_custom_mod_requirements("Test Game", "c1eadddb-e1c2-5adf-9f58-198d45560e11")
    assert len(reqs) == 1
    assert reqs[0]["req_mod_uid"] == "69ef0155-d7ae-5917-91a6-5575e802eac4"
    assert reqs[0]["req_mod_name"] == "Custom Prerequisite"
    assert reqs[0]["is_optional"] == 1


def test_build_game_context_menu():
    from dunamodmanager.gui.menus import build_game_context_menu

    Adw.init()
    win = MagicMock()
    # Test with coords
    popover = build_game_context_menu(win, "Test Game", (10.0, 20.0))
    assert isinstance(popover, Gtk.PopoverMenu)
    menu_model = popover.get_menu_model()
    assert menu_model is not None
    assert menu_model.get_n_items() > 0

    # Test with relative_to and without coords (as in GameCard)
    card_widget = Gtk.Box()
    popover_relative = build_game_context_menu(win, "Test Game", relative_to=card_widget)
    assert isinstance(popover_relative, Gtk.PopoverMenu)
    assert popover_relative.get_parent() == card_widget


def test_confirm_toggle_tier_parameters():
    from dunamodmanager.core.models.enums import ModTier
    from dunamodmanager.gui.dependency_graph.dialogs.confirmations import confirm_toggle_tier

    Adw.init()
    parent = MagicMock()
    confirmed = False

    def _on_confirmed():
        nonlocal confirmed
        confirmed = True

    # Test enable parameter
    with patch("gi.repository.Adw.AlertDialog.new") as mock_alert:
        mock_dlg = MagicMock()
        mock_alert.return_value = mock_dlg
        confirm_toggle_tier(
            parent=parent,
            mod_name="Test Mod",
            tier=ModTier.ENGINE,
            enable=True,
            on_confirmed=_on_confirmed,
        )
        assert mock_alert.called

    # Test will_be parameter (backward compatibility)
    with patch("gi.repository.Adw.AlertDialog.new") as mock_alert:
        mock_dlg = MagicMock()
        mock_alert.return_value = mock_dlg
        confirm_toggle_tier(
            parent=parent,
            mod_name="Test Mod",
            tier=ModTier.UTILITY,
            will_be=False,
            on_confirmed=_on_confirmed,
        )
        assert mock_alert.called


def test_build_mod_context_menu_single():
    from dunamodmanager.gui.menus import build_mod_context_menu

    Adw.init()
    win = MagicMock()
    win.manager = MagicMock()

    files = [
        {
            "file_name": "v1.zip",
            "local_version": "1.0",
            "status": "Enabled",
        },
        {
            "file_name": "v2.zip",
            "local_version": "2.0",
            "status": "Downloaded",
        },
    ]
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Context Mod",
        active_file_name="v1.zip",
        files=files,
    )

    popover = build_mod_context_menu(
        window=win,
        selected_mods=[item],
        active_item=item,
        game_name="test_game",
        coords=(50.0, 100.0),
    )
    assert isinstance(popover, Gtk.PopoverMenu)
    assert (popover.get_flags() & Gtk.PopoverMenuFlags.NESTED) != 0
    menu_model = popover.get_menu_model()
    assert menu_model is not None

    # Verify zero database queries during context menu creation
    win.manager.is_mod_update_ignored.assert_not_called()
    win.manager.has_mod_requirements_synced.assert_not_called()
    win.manager.get_synced_mod_uids.assert_not_called()

    labels = _extract_all_menu_labels(menu_model)
    from dunamodmanager.core.i18n import translate

    # Verify zero duplicate Properties entries in context menu
    assert labels.count(translate("ui.menus.mod.properties")) == 1

    # Verify menu structure and labels remain consistent regardless of mod title length
    long_item = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="This Is A Very Long Mod Name That Should Not Affect Context Menu Size",
    )
    long_popover = build_mod_context_menu(
        window=win,
        selected_mods=[long_item],
        active_item=long_item,
        game_name="test_game",
        coords=(0.0, 0.0),
    )
    long_labels = _extract_all_menu_labels(long_popover.get_menu_model())
    assert (
        "This Is A Very Long Mod Name That Should Not Affect Context Menu Size" not in long_labels
    )


def test_build_mod_context_menu_batch():
    from dunamodmanager.gui.menus import build_mod_context_menu

    Adw.init()
    win = MagicMock()
    win.manager = MagicMock()

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod One",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod Two",
    )

    popover = build_mod_context_menu(
        window=win,
        selected_mods=[item1, item2],
        active_item=item1,
        game_name="test_game",
        coords=(0.0, 0.0),
    )
    assert isinstance(popover, Gtk.PopoverMenu)
    menu_model = popover.get_menu_model()
    assert menu_model is not None
    assert menu_model.get_n_items() >= 4

    # Verify zero database queries during context menu creation
    win.manager.is_mod_update_ignored.assert_not_called()
    win.manager.has_mod_requirements_synced.assert_not_called()
    win.manager.get_synced_mod_uids.assert_not_called()


def _extract_all_menu_labels(menu_model: Any) -> list[str]:
    labels = []
    for i in range(menu_model.get_n_items()):
        lbl = menu_model.get_item_attribute_value(i, "label", None)
        if lbl:
            labels.append(lbl.get_string())
        sub = menu_model.get_item_link(i, "submenu")
        if sub:
            labels.extend(_extract_all_menu_labels(sub))
        sec = menu_model.get_item_link(i, "section")
        if sec:
            labels.extend(_extract_all_menu_labels(sec))
    return labels


def test_build_mod_context_menu_offsite_with_url():
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.menus import build_mod_context_menu

    Adw.init()
    win = MagicMock()
    win.manager = MagicMock()
    win.manager.is_mod_update_ignored.return_value = False
    win.manager.has_mod_requirements_synced.return_value = True

    item = ModItem(
        mod_uid="e3403256-841b-5e3b-a5a1-e327bb90849a",
        title="Offsite Mod",
        url="https://example.com/mod",
    )

    popover = build_mod_context_menu(
        window=win,
        selected_mods=[item],
        active_item=item,
        game_name="test_game",
        coords=(0.0, 0.0),
    )
    labels = _extract_all_menu_labels(popover.get_menu_model())
    assert translate("ui.menus.mod.open_mod_page") in labels
    assert translate("ui.menus.mod.open_on_nexus") not in labels
    assert translate("ui.menus.mod.nexus_mods") not in labels


def test_build_mod_context_menu_offsite_without_url():
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.menus import build_mod_context_menu

    Adw.init()
    win = MagicMock()
    win.manager = MagicMock()
    win.manager.is_mod_update_ignored.return_value = False
    win.manager.has_mod_requirements_synced.return_value = True

    item = ModItem(
        mod_uid="a1d6edb1-d0b1-55c5-8ff8-0c74557859e1",
        title="Offsite Mod Without URL",
        url="",
    )

    popover = build_mod_context_menu(
        window=win,
        selected_mods=[item],
        active_item=item,
        game_name="test_game",
        coords=(0.0, 0.0),
    )
    labels = _extract_all_menu_labels(popover.get_menu_model())
    assert translate("ui.menus.mod.open_mod_page") not in labels
    assert translate("ui.menus.mod.open_on_nexus") not in labels
    assert translate("ui.menus.mod.nexus_mods") not in labels


def test_build_mod_context_menu_offsite_unsynced_no_fetch_reqs():
    from dunamodmanager.core.i18n import translate
    from dunamodmanager.gui.menus import build_mod_context_menu

    Adw.init()
    win = MagicMock()
    win.manager = MagicMock()
    win.manager.is_mod_update_ignored.return_value = False
    win.manager.has_mod_requirements_synced.return_value = False

    item = ModItem(
        mod_uid="d74493a7-3b31-5c0c-a5c9-3c1a8f9480d2",
        title="Offsite Mod Unsynced",
        url="",
    )

    popover = build_mod_context_menu(
        window=win,
        selected_mods=[item],
        active_item=item,
        game_name="test_game",
        coords=(0.0, 0.0),
    )
    labels = _extract_all_menu_labels(popover.get_menu_model())
    assert translate("ui.menus.mod.fetch_requirements") not in labels


def test_mod_column_view_resolve_list_item_and_right_click():
    from dunamodmanager.gui.views.mod_column_view import ModColumnView

    Adw.init()
    win = MagicMock()
    win._get_selected_mods.return_value = []
    col_view_box = ModColumnView(window=win)

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Mod",
    )
    col_view_box.populate_items([item], progressive=False)

    # Verify unified right-click gesture exists on column_view
    controllers = [
        col_view_box.column_view.observe_controllers().get_item(i)
        for i in range(col_view_box.column_view.observe_controllers().get_n_items())
    ]
    assert any(isinstance(c, Gtk.GestureClick) and c.get_button() == 3 for c in controllers)

    # Verify _resolve_list_item resolution on mock child
    mock_li = MagicMock(spec=Gtk.ListItem)
    mock_widget = Gtk.Box()
    mock_widget._list_item = mock_li
    assert col_view_box._resolve_list_item(mock_widget) == mock_li

    # Verify _resolve_list_item resolution on nested child
    parent_box = Gtk.Box()
    parent_box.append(mock_widget)
    assert col_view_box._resolve_list_item(parent_box) == mock_li

    # Verify _dismiss_context_menu does not fail when no popover is active
    col_view_box._dismiss_context_menu()


@pytest.mark.parametrize(
    ("domains", "expected_actions"),
    [
        ({"nexus": "test_nexus"}, ["win.open_game_nexus"]),
        ({"thunderstore": "test-ts"}, ["win.open_game_thunderstore"]),
        (
            {"nexus": "test_nexus", "thunderstore": "test-ts"},
            ["win.open_game_nexus", "win.open_game_thunderstore"],
        ),
        ({}, []),
    ],
)
def test_build_game_context_menu_storefront_items(
    domains: dict[str, str | None], expected_actions: list[str]
) -> None:
    """Game context menu dynamically shows storefront items matching plugin.domains."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.gui.menus import build_game_context_menu

    Adw.init()
    plugin = BaseGamePlugin(
        game_id="storefront_ctx_game",
        domain_name="storefront_ctx_game",
        display_name="Storefront Context Game",
        domains=domains,
    )
    plugin_registry.register(plugin)

    def _collect_actions(menu_model: Any) -> list[str]:
        found: list[str] = []
        for idx in range(menu_model.get_n_items()):
            action = menu_model.get_item_attribute_value(idx, "action", None)
            if action is not None:
                found.append(action.get_string())
            section = menu_model.get_item_link(idx, "section")
            if section is not None:
                found.extend(_collect_actions(section))
        return found

    win = MagicMock()
    popover = build_game_context_menu(win, plugin.game_id, (10.0, 20.0))
    menu_model = popover.get_menu_model()
    assert menu_model is not None
    actions = _collect_actions(menu_model)
    storefront_actions = [
        a for a in actions if a in ("win.open_game_nexus", "win.open_game_thunderstore")
    ]
    assert storefront_actions == expected_actions


pytestmark = pytest.mark.usefixtures("test_plugin")
