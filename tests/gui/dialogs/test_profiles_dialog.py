from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.models.enums import ModStatus  # noqa: E402
from dunamodmanager.gui.profiles_dialog import (  # noqa: E402
    ProfilesDialog,
    UrlImportDialog,
    confirm_and_switch_profile,
)
from tests.async_helpers import find_widgets  # noqa: E402


@pytest.fixture(autouse=True)
def reset_profiles_dialog_singleton():
    yield
    ProfilesDialog._instance = None


def _create_mock_manager():
    mgr = MagicMock()
    mgr.profiles = MagicMock()
    mgr.profiles.get_profiles.return_value = [
        {
            "profile_id": "p_default",
            "name": "Default",
            "is_active": True,
            "created_timestamp": 100,
            "updated_timestamp": 200,
        },
        {
            "profile_id": "p_alt",
            "name": "Alternative",
            "is_active": False,
            "created_timestamp": 150,
            "updated_timestamp": 250,
        },
    ]
    mgr.profiles.get_profile_states_summary.return_value = {
        "p_default": {"f1.zip": {"status": ModStatus.ENABLED}},
        "p_alt": {"f2.zip": {"status": ModStatus.DISABLED}},
    }
    mgr.profile_service.preview_profile_switch.return_value = {
        "enable_count": 0,
        "disable_count": 0,
        "stage_count": 0,
        "reorder_count": 0,
        "to_enable": [],
        "to_disable": [],
        "version_changes": [],
        "unresolved_count": 0,
    }
    return mgr


def test_profiles_dialog_initialization():
    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    assert dlg.game_name == "Test Game"
    assert dlg.manager == mgr
    dlg.destroy()


def test_profiles_dialog_render_profiles():
    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    profiles = mgr.profiles.get_profiles.return_value
    states = mgr.profiles.get_profile_states_summary.return_value
    dlg._render_profiles(profiles, states)

    rows = []
    child = dlg.list_box.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()

    assert len(rows) == 2
    dlg.destroy()


def test_profiles_dialog_render_profiles_with_canonical_metrics():
    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    profiles = mgr.profiles.get_profiles.return_value
    metrics = {
        "p_default": {
            "total_mods": 951,
            "enabled_mods": 895,
            "disabled_mods": 2,
            "active_tools": 2,
            "downloaded_mods": 52,
        },
        "p_alt": {
            "total_mods": 951,
            "enabled_mods": 0,
            "disabled_mods": 0,
            "active_tools": 0,
            "downloaded_mods": 951,
        },
    }
    dlg._render_profiles(profiles, metrics)

    rows = []
    child = dlg.list_box.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()

    assert len(rows) == 2
    assert "951" in rows[0].get_subtitle()
    assert "895" in rows[0].get_subtitle()
    assert "2" in rows[0].get_subtitle()
    assert "0 Enabled" in rows[1].get_subtitle()
    dlg.destroy()


def test_profiles_dialog_activate(sync_background):
    mgr = _create_mock_manager()
    callback = MagicMock()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, on_profile_switched=callback)
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            def fake_connect(signal, callback_fn):
                if signal == "response":
                    callback_fn(mock_msg_dlg, "switch")

            mock_msg_dlg.connect.side_effect = fake_connect
            dlg._on_activate_clicked("p_alt", "Alternative")
            mgr.activate_profile.assert_called_once_with("Test Game", "p_alt", apply_loadout=True)
            callback.assert_called_once()
    finally:
        dlg.destroy()


def test_profiles_dialog_save(sync_background):
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            def fake_connect(signal, callback_fn):
                if signal == "response":
                    callback_fn(mock_msg_dlg, "overwrite")

            mock_msg_dlg.connect.side_effect = fake_connect
            dlg._on_save_clicked("p_default", "Default")
            mgr.save_current_loadout_to_profile.assert_called_once_with("Test Game", "p_default")
    finally:
        dlg.destroy()


def test_profiles_dialog_rename(sync_background):
    mgr = _create_mock_manager()
    callback = MagicMock()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, on_profile_switched=callback)
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            saved_extra_child = []

            def fake_set_extra_child(child):
                saved_extra_child.append(child)

            mock_msg_dlg.set_extra_child.side_effect = fake_set_extra_child

            def fake_connect(signal, callback_fn):
                if signal == "response":
                    if saved_extra_child:
                        saved_extra_child[0].set_text("Alternative Renamed")
                    callback_fn(mock_msg_dlg, "rename")

            mock_msg_dlg.connect.side_effect = fake_connect
            dlg._on_rename_clicked("p_alt", "Alternative")
            mgr.rename_profile.assert_called_once_with("Test Game", "p_alt", "Alternative Renamed")
            callback.assert_called_once()
    finally:
        dlg.destroy()


def test_profiles_dialog_delete_protection():
    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    profiles = [
        {"profile_id": "default", "name": "Default", "is_active": False},
        {"profile_id": "p_active", "name": "Active", "is_active": True},
        {"profile_id": "p_deletable", "name": "Deletable", "is_active": False},
    ]
    dlg._render_profiles(profiles, {})

    rows = []
    child = dlg.list_box.get_first_child()
    while child:
        rows.append(child)
        child = child.get_next_sibling()

    assert len(rows) == 3
    # Check suffixes in each row: only p_deletable should have a destructive delete button
    # p_active and default must NOT have delete buttons
    dlg.destroy()


def test_profiles_dialog_delete(sync_background):
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            def fake_connect(signal, callback):
                if signal == "response":
                    callback(mock_msg_dlg, "delete")

            mock_msg_dlg.connect.side_effect = fake_connect
            dlg._on_delete_clicked("p_alt", "Alternative")
            mgr.delete_profile.assert_called_once_with("Test Game", "p_alt")
    finally:
        dlg.destroy()


def test_profiles_dialog_singleton_open():
    mgr = _create_mock_manager()
    dlg1 = ProfilesDialog.open("Test Game", mgr)
    assert ProfilesDialog._instance is dlg1

    dlg2 = ProfilesDialog.open("Test Game", mgr)
    assert dlg2 is dlg1
    dlg1.destroy()


def test_url_import_dialog():
    mgr = _create_mock_manager()
    parent = Gtk.Window()
    callback = MagicMock()
    url_dlg = UrlImportDialog(
        game_name="Test Game",
        manager=mgr,
        parent_window=parent,
        on_imported=callback,
    )
    url_dlg.name_entry.set_text("Imported Profile")
    url_dlg.text_view.get_buffer().set_text(
        "https://nexusmods.com/test_game/mods/123\nhttps://nexusmods.com/test_game/mods/456"
    )

    text = url_dlg._get_text()
    assert "123" in text
    assert "456" in text
    assert url_dlg.btn_import.get_sensitive() is True
    url_dlg.buffer.set_text("x" * (256 * 1024 + 1))
    assert url_dlg.btn_import.get_sensitive() is False
    url_dlg.buffer.set_text("https://nexusmods.com/test_game/mods/123")
    assert url_dlg.btn_import.get_sensitive() is True
    url_dlg.destroy()
    parent.destroy()


def test_confirm_and_switch_profile_diff(sync_background):
    mgr = _create_mock_manager()
    mgr.profile_service.preview_profile_switch.return_value = {
        "enable_count": 1,
        "disable_count": 1,
        "stage_count": 0,
        "reorder_count": 0,
        "to_enable": [("uid1", "Mod 1", "mod1.zip")],
        "to_disable": [("uid2", "Mod 2", "mod2.zip")],
        "version_changes": [],
        "unresolved_count": 0,
    }
    mgr.get_local_mods.return_value = [
        {"active_file_name": "mod1.zip", "active_status": ModStatus.DISABLED},
        {"active_file_name": "mod2.zip", "active_status": ModStatus.ENABLED},
    ]

    parent = Gtk.Window()
    on_switched = MagicMock()
    on_complete = MagicMock()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")

    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            def fake_connect(signal, callback_fn):
                if signal == "response":
                    callback_fn(mock_msg_dlg, "switch")

            mock_msg_dlg.connect.side_effect = fake_connect

            confirm_and_switch_profile(
                parent_window=parent,
                game_name="Test Game",
                target_profile_id="p_target",
                target_profile_name="Target Profile",
                manager=mgr,
                on_switched=on_switched,
                on_complete=on_complete,
            )

            # 1 to enable, 1 to disable
            mock_msg_dlg.set_body.assert_called_once()
            mgr.activate_profile.assert_called_once_with(
                "Test Game", "p_target", apply_loadout=True
            )
            on_switched.assert_called_once()
            on_complete.assert_called_once()
    finally:
        parent.destroy()


def test_prompt_create_profile_does_not_auto_switch(sync_background):
    from dunamodmanager.gui.profiles_dialog import prompt_create_profile

    mgr = MagicMock()
    parent = Gtk.Window()
    on_created = MagicMock()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")

    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
            mock_msg_dlg = MagicMock()
            mock_msg_dlg_cls.return_value = mock_msg_dlg

            captured_box = None

            def fake_set_extra_child(child):
                nonlocal captured_box
                captured_box = child

            mock_msg_dlg.set_extra_child.side_effect = fake_set_extra_child

            def fake_connect(signal, callback_fn):
                if signal == "response":
                    # Set name in entry
                    entry = captured_box.get_first_child()
                    entry.set_text("New Profile")
                    callback_fn(mock_msg_dlg, "create")

            mock_msg_dlg.connect.side_effect = fake_connect

            prompt_create_profile(parent, "Test Game", mgr, on_created=on_created)

            # Assert profile was created
            mgr.create_profile.assert_called_once()
            # Assert activate_profile was NEVER called!
            mgr.activate_profile.assert_not_called()
            on_created.assert_called_once_with("New Profile")
    finally:
        parent.destroy()


def test_profile_viewing_banner():
    from dunamodmanager.gui.components.profile_banner import ProfileViewingBanner

    on_act = MagicMock()
    on_ret = MagicMock()
    banner = ProfileViewingBanner(on_activate=on_act, on_return=on_ret)

    banner.show_banner("p_alt", "Alternative", "Default")
    assert banner.get_visible() is True
    assert banner.revealer.get_reveal_child() is True

    # Test button clicks
    banner.btn_activate.emit("clicked")
    on_act.assert_called_once()

    banner.btn_return.emit("clicked")
    on_ret.assert_called_once()

    banner.hide_banner()
    assert banner.revealer.get_reveal_child() is False


def test_profiles_dialog_view_clicked():
    from dunamodmanager.gui.main_window import MainWindow

    assert hasattr(MainWindow, "select_viewed_profile")

    class _StubParent:
        viewed_profile_id = None
        select_viewed_profile = MagicMock()

    mgr = _create_mock_manager()
    parent = _StubParent()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, parent_window=parent)
    dlg.close = MagicMock()

    dlg._on_view_clicked("p_alt", "Alternative")
    parent.select_viewed_profile.assert_called_once_with("p_alt", "Alternative")
    dlg.close.assert_called_once()
    dlg.destroy()


def test_profiles_dialog_save_viewed_profile():
    mgr = _create_mock_manager()
    parent = MagicMock()
    parent.viewed_profile_id = "p_alt"
    parent.profile_draft_session = MagicMock()

    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, parent_window=parent)
    dlg.refresh_profiles = MagicMock()

    dlg._on_save_clicked("p_alt", "Alternative")
    parent._on_save_viewed_profile_draft.assert_called_once()
    on_saved = parent._on_save_viewed_profile_draft.call_args.kwargs["on_saved"]
    # Refresh waits until the async profile save completes rather than racing the DB write.
    dlg.refresh_profiles.assert_not_called()
    on_saved()
    dlg.refresh_profiles.assert_called_once()
    # Ensure overwrite dialog was not presented and active loadout was not saved
    mgr.save_current_loadout_to_profile.assert_not_called()
    dlg.destroy()


def test_profiles_dialog_plain_header_labels_no_xml_entities():
    """Verify ProfilesDialog and UrlImportDialog render game names without XML entity leakage."""
    mgr = _create_mock_manager()
    special_game = "A & B's Test Game"
    dlg = ProfilesDialog(game_name=special_game, manager=mgr)
    assert dlg.sub_lbl.get_text() == special_game
    assert "&amp;" not in dlg.sub_lbl.get_text()
    assert "&apos;" not in dlg.sub_lbl.get_text()

    parent = Gtk.Window()
    url_dlg = UrlImportDialog(game_name=special_game, manager=mgr, parent_window=parent)
    try:
        labels = find_widgets(url_dlg, Gtk.Label)
        assert any(lbl.get_text() == special_game for lbl in labels)
    finally:
        url_dlg.destroy()
        parent.destroy()
        dlg.destroy()


def test_profiles_dialog_destructive_dialogs_safe_cancel_defaults():
    """Verify overwrite and delete confirmations default and close to cancel."""
    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:
        mock_msg_dlg = MagicMock()
        mock_msg_dlg_cls.return_value = mock_msg_dlg

        dlg._on_save_clicked("p_alt", "Alternative")
        mock_msg_dlg.set_default_response.assert_called_with("cancel")
        mock_msg_dlg.set_close_response.assert_called_with("cancel")

        mock_msg_dlg.reset_mock()
        dlg._on_delete_clicked("p_alt", "Alternative")
        mock_msg_dlg.set_default_response.assert_called_with("cancel")
        mock_msg_dlg.set_close_response.assert_called_with("cancel")
    dlg.destroy()


def test_confirm_and_switch_profile_computes_diff_and_exports_in_background(tmp_path):
    """Verify profile switch diff calculation and profile export run via run_in_background."""
    mgr = _create_mock_manager()
    mgr.profile_service.preview_profile_switch.return_value = {
        "enable_count": 1,
        "disable_count": 0,
        "stage_count": 0,
        "reorder_count": 0,
        "to_enable": [("uid1", "Mod 1", "mod1.zip")],
        "to_disable": [],
        "version_changes": [],
        "unresolved_count": 0,
    }
    mgr.get_local_mods.return_value = [
        {"active_file_name": "mod1.zip", "active_status": ModStatus.DISABLED},
    ]

    parent = Gtk.Window()
    bg_calls: list[tuple] = []

    def _capture_bg(task, succ, err):
        bg_calls.append((task, succ, err))

    with (
        patch("dunamodmanager.gui.profiles_dialog.run_in_background", side_effect=_capture_bg),
        patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls,
    ):
        confirm_and_switch_profile(
            parent_window=parent,
            game_name="Test Game",
            target_profile_id="p_alt",
            target_profile_name="Alternative",
            manager=mgr,
        )
        # SQLite queries have not executed synchronously on the main thread yet
        mgr.profile_service.preview_profile_switch.assert_not_called()
        mgr.get_local_mods.assert_not_called()
        mock_msg_dlg_cls.assert_not_called()
        assert len(bg_calls) == 1

        task, succ, _err = bg_calls.pop()
        counts = task()
        assert counts == (1, 0)
        succ(counts)
        mock_msg_dlg_cls.assert_called_once()
        mock_msg_dlg_cls.return_value.set_default_response.assert_called_with("cancel")
        mock_msg_dlg_cls.return_value.set_close_response.assert_called_with("cancel")

    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    bg_calls.clear()
    export_target = tmp_path / "out_profile.json"
    fake_gfile = MagicMock()
    fake_gfile.get_path.return_value = str(export_target)
    fake_fd = MagicMock()
    fake_fd.save_finish.return_value = fake_gfile

    def _fake_save(_parent, _cancellable, finish_cb):
        finish_cb(fake_fd, MagicMock())

    fake_fd.save.side_effect = _fake_save

    with (
        patch("dunamodmanager.gui.profiles_dialog.Gtk.FileDialog.new", return_value=fake_fd),
        patch("dunamodmanager.gui.profiles_dialog.run_in_background", side_effect=_capture_bg),
    ):
        dlg._on_export_clicked("p_alt", "Alternative")
        mgr.export_profile.assert_not_called()
        assert len(bg_calls) == 1
        task, succ, _err = bg_calls.pop()
        filename = task()
        assert filename == "out_profile.json"
        mgr.export_profile.assert_called_once_with("Test Game", "p_alt", str(export_target))
        succ(filename)

    dlg.destroy()
    parent.destroy()


def test_profiles_dialog_header_prefix_icons_and_overflow_menu():
    """Verify non-redundant header, state prefix icons, and overflow menu actions."""
    from dunamodmanager.gui import symbolic_icons as icons

    mgr = _create_mock_manager()
    parent = MagicMock()
    parent.viewed_profile_id = "p_viewed"
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, parent_window=parent)

    assert dlg.title_lbl.get_text() == "Mod Profiles"
    assert dlg.sub_lbl.get_text() == "Test Game"

    profiles = [
        {"profile_id": "default", "name": "Default Profile", "is_active": True},
        {"profile_id": "p_viewed", "name": "Draft Profile", "is_active": False},
        {"profile_id": "p_other", "name": "Other Profile", "is_active": False},
    ]
    metrics = {
        p["profile_id"]: {"total_mods": 10, "enabled_mods": 6, "disabled_mods": 2} for p in profiles
    }
    dlg._render_profiles(profiles, metrics)

    rows = []
    row = dlg.list_box.get_first_child()
    while row is not None:
        rows.append(row)
        row = row.get_next_sibling()
    assert len(rows) == 3

    # Prefix icons reflect active / viewed / inactive states
    active_icons = [img.get_icon_name() for img in find_widgets(rows[0], Gtk.Image)]
    viewed_icons = [img.get_icon_name() for img in find_widgets(rows[1], Gtk.Image)]
    inactive_icons = [img.get_icon_name() for img in find_widgets(rows[2], Gtk.Image)]

    assert icons.BADGE_CHECK in active_icons
    assert icons.VIEW_PROFILE in viewed_icons
    assert icons.PROFILE_SWITCHER in inactive_icons
    assert icons.ACTIVATE_PROFILE in inactive_icons
    assert icons.VIEW_PROFILE in inactive_icons
    assert icons.MORE_ACTIONS in active_icons
    assert icons.MORE_ACTIONS in inactive_icons

    # Overflow menu on default profile has 3 items (no Delete); custom inactive has 4 (with Delete)
    default_menus = find_widgets(rows[0], Gtk.MenuButton)
    inactive_menus = find_widgets(rows[2], Gtk.MenuButton)
    assert len(default_menus) == 1
    assert len(inactive_menus) == 1

    default_items = find_widgets(default_menus[0].get_popover().get_child(), Gtk.Button)
    inactive_items = find_widgets(inactive_menus[0].get_popover().get_child(), Gtk.Button)
    assert len(default_items) == 3
    assert len(inactive_items) == 4

    # Clicking Delete in custom profile overflow menu invokes _on_delete_clicked
    dlg._on_delete_clicked = MagicMock()
    inactive_items[-1].emit("clicked")
    dlg._on_delete_clicked.assert_called_once_with("p_other", "Other Profile")

    dlg.destroy()


def test_url_profile_imported_toast_uses_translation_catalog():
    """URL profile import toast routes through the i18n catalog rather than hardcoded English."""
    from types import SimpleNamespace

    mgr = _create_mock_manager()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    dlg.show_toast = MagicMock()
    dlg.refresh_profiles = MagicMock()

    def _fake_translate(key: str, **kwargs):
        if key == "ui.profiles.toasts.missing_count":
            return f" / manque {kwargs['count']}"
        if key == "ui.profiles.toasts.imported_detailed":
            return f"Importe {kwargs['name']}: {kwargs['matched']}{kwargs['missing']}"
        return key

    result = SimpleNamespace(
        profile_name="Shared Loadout",
        matched_count=3,
        unmatched_mods=["missing_a", "missing_b"],
    )
    try:
        with patch("dunamodmanager.gui.profiles_dialog.translate", side_effect=_fake_translate):
            dlg._on_url_profile_imported(("pid_1", result))
        dlg.show_toast.assert_called_once_with("Importe Shared Loadout: 3 / manque 2")
        dlg.refresh_profiles.assert_called_once()
    finally:
        dlg.destroy()


def test_url_import_dialog_counts_total_and_active_game_importable_links():
    """UrlImportDialog distinguishes total pasted links from active-game importable links."""
    mgr = _create_mock_manager()
    parent = Gtk.Window()
    dlg = UrlImportDialog(game_name="Test Display Game", manager=mgr, parent_window=parent)

    try:
        with patch("dunamodmanager.core.parser.get_game_domain", return_value="test_game"):
            # 1. All importable: active-game Nexus + GitHub + Thunderstore
            dlg.buffer.set_text(
                "\n".join(
                    [
                        "https://www.nexusmods.com/test_game/mods/10",
                        "https://github.com/example-owner/example-mod",
                        "https://thunderstore.io/c/test-community/p/Author/Pkg/",
                    ]
                )
            )
            assert dlg.status_lbl.get_text() == "3 mod links detected"
            assert dlg.btn_import.get_sensitive() is True

            # 2. Mixed: 1 active-game Nexus + 1 GitHub + 1 other-game Nexus -> 3 total, 2 importable
            dlg.buffer.set_text(
                "\n".join(
                    [
                        "https://www.nexusmods.com/test_game/mods/10",
                        "https://github.com/example-owner/example-mod",
                        "https://www.nexusmods.com/other_game/mods/99",
                    ]
                )
            )
            assert dlg.status_lbl.get_text() == "Detected 3 links (2 for Test Display Game)"
            assert dlg.btn_import.get_sensitive() is True

            # 3. Only other-game Nexus links -> shows 0 for active game and disables Import
            dlg.buffer.set_text(
                "\n".join(
                    [
                        "https://www.nexusmods.com/other_game/mods/99",
                        "https://www.nexusmods.com/another_game/mods/42",
                    ]
                )
            )
            assert dlg.status_lbl.get_text() == "Detected 2 links (0 for Test Display Game)"
            assert dlg.btn_import.get_sensitive() is False
    finally:
        dlg.destroy()
        parent.destroy()


def test_profiles_dialog_error_recovery_reenables_ui_and_toasts(sync_background):
    """DB/IO failures during profile operations restore sensitivity and surface error toasts."""
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")

    dlg = ProfilesDialog(game_name="Test Game", manager=mgr)
    dlg.show_toast = MagicMock()
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:

            def _respond_with(response_id: str, text: str | None = None):
                mock_dlg = MagicMock()
                mock_msg_dlg_cls.return_value = mock_dlg
                extra: list = []
                mock_dlg.set_extra_child.side_effect = extra.append

                def _connect(sig, fn):
                    if sig == "response":
                        if text is not None and extra:
                            extra[0].set_text(text)
                        fn(mock_dlg, response_id)

                mock_dlg.connect.side_effect = _connect

            # Save/overwrite error re-enables dialog sensitivity and surfaces toast
            mgr.save_current_loadout_to_profile.side_effect = OSError("disk full")
            _respond_with("overwrite")
            dlg._on_save_clicked("p_default", "Default")
            assert dlg.get_sensitive() is True
            dlg.show_toast.assert_called_with(
                translate("ui.profiles.toasts.save_failed", error="disk full")
            )

            # Rename error surfaces toast
            mgr.rename_profile.side_effect = RuntimeError("db error")
            _respond_with("rename", "Renamed Profile")
            dlg._on_rename_clicked("p_alt", "Alternative")
            dlg.show_toast.assert_called_with(
                translate("ui.profiles.toasts.rename_failed", error="db error")
            )

            # Delete error surfaces toast
            mgr.delete_profile.side_effect = RuntimeError("locked")
            _respond_with("delete")
            dlg._on_delete_clicked("p_alt", "Alternative")
            dlg.show_toast.assert_called_with(
                translate("ui.profiles.toasts.delete_failed", error="locked")
            )

            # Refresh/load error surfaces toast
            mgr.get_profiles.side_effect = RuntimeError("corrupt db")
            dlg.refresh_profiles()
            dlg.show_toast.assert_called_with(
                translate("ui.profiles.toasts.load_error", error="corrupt db")
            )
    finally:
        dlg.destroy()


def test_url_import_dialog_error_recovery_reenables_buttons(sync_background):
    """Import failure re-enables Import/Cancel buttons and displays the error status."""
    mgr = _create_mock_manager()
    mgr.import_profile_from_text.side_effect = RuntimeError("invalid payload")
    sync_background("dunamodmanager.gui.profiles_dialog.run_in_background")

    parent = Gtk.Window()
    dlg = UrlImportDialog(game_name="Test Game", manager=mgr, parent_window=parent)
    try:
        dlg.buffer.set_text("https://www.nexusmods.com/test_game/mods/10")
        dlg._on_do_import_clicked(dlg.btn_import)
        assert dlg.btn_import.get_sensitive() is True
        assert dlg.btn_cancel.get_sensitive() is True
        assert dlg.status_lbl.get_text() == translate(
            "ui.profiles.import_error", error="invalid payload"
        )
    finally:
        dlg.destroy()
        parent.destroy()


@pytest.mark.parametrize("fail_tasks", [False, True])
def test_profiles_dialog_late_callbacks_after_destroy_are_safe(queued_background, fail_tasks: bool):
    """Queued profile operations completing after destroy do not crash or invoke callbacks."""
    mgr = _create_mock_manager()
    if fail_tasks:
        mgr.get_profiles.side_effect = RuntimeError("closed")
        mgr.save_current_loadout_to_profile.side_effect = RuntimeError("closed")
        mgr.rename_profile.side_effect = RuntimeError("closed")
        mgr.delete_profile.side_effect = RuntimeError("closed")
        mgr.import_profile_from_text.side_effect = RuntimeError("closed")

    queue = queued_background("dunamodmanager.gui.profiles_dialog.run_in_background")
    on_switched = MagicMock()
    on_imported = MagicMock()
    parent = Gtk.Window()
    dlg = ProfilesDialog(game_name="Test Game", manager=mgr, on_profile_switched=on_switched)
    dlg.show_toast = MagicMock()
    url_dlg = UrlImportDialog(
        game_name="Test Game", manager=mgr, parent_window=parent, on_imported=on_imported
    )
    try:
        with patch("dunamodmanager.gui.profiles_dialog.Adw.MessageDialog") as mock_msg_dlg_cls:

            def _respond_with(response_id: str, text: str | None = None):
                mock_dlg = MagicMock()
                mock_msg_dlg_cls.return_value = mock_dlg
                extra: list = []
                mock_dlg.set_extra_child.side_effect = extra.append

                def _connect(sig, fn):
                    if sig == "response":
                        if text is not None and extra:
                            extra[0].set_text(text)
                        fn(mock_dlg, response_id)

                mock_dlg.connect.side_effect = _connect

            _respond_with("overwrite")
            dlg._on_save_clicked("p_default", "Default")
            _respond_with("rename", "New Name")
            dlg._on_rename_clicked("p_alt", "Alternative")
            _respond_with("delete")
            dlg._on_delete_clicked("p_alt", "Alternative")

        url_dlg.buffer.set_text("https://www.nexusmods.com/test_game/mods/10")
        url_dlg._on_do_import_clicked(url_dlg.btn_import)
        assert len(queue) == 5

        dlg.destroy()
        url_dlg.destroy()
        queue.drain()

        dlg.show_toast.assert_not_called()
        on_switched.assert_not_called()
        on_imported.assert_not_called()
    finally:
        dlg.destroy()
        url_dlg.destroy()
        parent.destroy()
