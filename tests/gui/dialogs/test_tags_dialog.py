from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.tags_dialog import TagsDialog
from tests.async_helpers import find_widgets


@pytest.fixture(autouse=True)
def reset_tags_dialog_singleton():
    yield
    TagsDialog._instance = None


def _create_mock_manager():
    mgr = MagicMock()
    mgr.tags = MagicMock()
    mgr.tags.get_tags_for_game.return_value = [
        {
            "tag_id": "tag_1",
            "name": "Essential",
            "color": "#ff0000",
            "description": "Core mod",
            "is_system": False,
            "is_internal": False,
        },
        {
            "tag_id": "tag_2",
            "name": "Visuals",
            "color": "#00ff00",
            "description": "Graphics",
            "is_system": False,
            "is_internal": False,
        },
    ]
    mgr.tags.get_tags_for_mod.return_value = [
        {"tag_id": "tag_1", "name": "Essential", "color": "#ff0000"}
    ]
    mgr.get_game_tags.return_value = mgr.tags.get_tags_for_game.return_value
    mgr.get_mod_tags.return_value = mgr.tags.get_tags_for_mod.return_value
    return mgr


def test_tags_dialog_initialization():
    mgr = _create_mock_manager()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    assert dlg.game_name == "Test Game"
    assert dlg.mod_uid == "2f0abcc2-fde1-5c63-9702-ba12f8faa684"
    assert dlg.mod_title == "Test Mod"
    dlg.destroy()


def test_tags_dialog_render_tags():
    mgr = _create_mock_manager()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    tags = mgr.tags.get_tags_for_game.return_value
    assigned = {"tag_1"}
    dlg._render_tags(tags, assigned)

    assert "tag_1" in dlg._rows_by_tag_id
    assert "tag_2" in dlg._rows_by_tag_id
    assert dlg._rows_by_tag_id["tag_1"]["name"] == "Essential"
    dlg.destroy()


def test_tags_dialog_quick_create(sync_background):
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.tags_dialog.run_in_background")
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    try:
        dlg.tag_name_entry.set_text("NewTag")
        dlg._on_quick_create()
        mgr.create_tag.assert_called_once()
        assert mgr.create_tag.call_args[0][0] == "Test Game"
        assert mgr.create_tag.call_args[0][1] == "NewTag"
    finally:
        dlg.destroy()


def test_tags_dialog_tag_toggle(sync_background):
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.tags_dialog.run_in_background")
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    try:
        # Toggle active
        dlg._on_tag_toggled(True, "tag_2", "Visuals")
        mgr.add_mod_tags_batch.assert_called_once_with(
            "Test Game", ["2f0abcc2-fde1-5c63-9702-ba12f8faa684"], "tag_2"
        )

        # Toggle inactive
        dlg._on_tag_toggled(False, "tag_1", "Essential")
        mgr.remove_mod_tags_batch.assert_called_once_with(
            "Test Game", ["2f0abcc2-fde1-5c63-9702-ba12f8faa684"], "tag_1"
        )
    finally:
        dlg.destroy()


def test_tags_dialog_delete_tag(sync_background):
    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.tags_dialog.run_in_background")
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
    )
    try:
        dlg._on_delete_tag("tag_1", "Essential")
        mgr.delete_tag.assert_called_once_with("Test Game", "tag_1")
    finally:
        dlg.destroy()


def test_tags_dialog_singleton_open():
    mgr = _create_mock_manager()
    dlg1 = TagsDialog.open(
        "Test Game", mgr, mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684", mod_title="Mod A"
    )
    assert TagsDialog._instance is dlg1

    # Second open reuses instance
    dlg2 = TagsDialog.open(
        "Test Game", mgr, mod_uid="2ce0bb96-676f-55d4-9761-cded72bb9d14", mod_title="Mod B"
    )
    assert dlg2 is dlg1
    assert dlg1.mod_uid == "2ce0bb96-676f-55d4-9761-cded72bb9d14"
    dlg1.destroy()


def test_tags_dialog_header_ellipsized_and_delete_requires_confirmation(sync_background):
    """Verify header title ellipsizes and tag deletion prompts before deleting."""
    from gi.repository import Gtk, Pango

    mgr = _create_mock_manager()
    sync_background("dunamodmanager.gui.tags_dialog.run_in_background")
    long_title = "Very Long Mod Title " * 8
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title=long_title,
    )
    try:
        assert dlg.sub_lbl.get_ellipsize() == Pango.EllipsizeMode.END

        tags = mgr.tags.get_tags_for_game.return_value
        dlg._render_tags(tags, {"tag_1"})

        row = dlg._rows_by_tag_id["tag_1"]["row"]
        buttons = find_widgets(row, Gtk.Button)
        checks = find_widgets(row, Gtk.CheckButton)
        assert len(checks) == 1
        assert checks[0].get_tooltip_text()
        del_btn = next(b for b in buttons if b.has_css_class("destructive-action"))

        with patch("dunamodmanager.gui.tags_dialog.Adw.AlertDialog") as mock_alert_cls:
            mock_alert = MagicMock()
            mock_alert_cls.new.return_value = mock_alert
            callbacks = {}

            def _fake_connect(sig, fn):
                callbacks[sig] = fn

            mock_alert.connect.side_effect = _fake_connect

            del_btn.emit("clicked")
            mock_alert_cls.new.assert_called_once()
            mock_alert.set_default_response.assert_called_once_with("cancel")
            mock_alert.set_close_response.assert_called_once_with("cancel")
            mgr.delete_tag.assert_not_called()

            # Cancel does not delete
            callbacks["response"](mock_alert, "cancel")
            mgr.delete_tag.assert_not_called()

            # Confirming delete removes the tag
            callbacks["response"](mock_alert, "delete")
            mgr.delete_tag.assert_called_once_with("Test Game", "tag_1")
    finally:
        dlg.destroy()


def test_tags_dialog_checkbox_and_buttons_have_accessible_labels():
    """Verify standalone checkboxes and icon buttons expose AT-SPI accessible labels."""
    import os
    import subprocess
    import sys

    if os.environ.get("GTK_A11Y") == "test":
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gtk

        Adw.init()
        mgr = MagicMock()
        dlg = TagsDialog(
            game_name="Test Game",
            manager=mgr,
            mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
            mod_title="Test Mod",
        )
        try:
            dlg._render_tags(
                [
                    {
                        "tag_id": "t1",
                        "name": "Core",
                        "color": "#3584e4",
                        "description": "",
                        "is_system": False,
                    }
                ],
                set(),
            )
            row = dlg._rows_by_tag_id["t1"]["row"]
            checks = find_widgets(row, Gtk.CheckButton)
            assert len(checks) == 1
            assert Gtk.test_accessible_has_property(checks[0], Gtk.AccessibleProperty.LABEL)
            hide_btn = dlg._rows_by_tag_id["t1"]["btn_hide"]
            assert Gtk.test_accessible_has_property(hide_btn, Gtk.AccessibleProperty.LABEL)
        finally:
            dlg.destroy()
        return

    script = """
import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from unittest.mock import MagicMock
from gi.repository import Adw, Gtk
from dunamodmanager.gui.tags_dialog import TagsDialog
from tests.async_helpers import find_widgets

Adw.init()
mgr = MagicMock()
dlg = TagsDialog(
    game_name="Test Game",
    manager=mgr,
    mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
    mod_title="Test Mod",
)
dlg._render_tags(
    [{"tag_id": "t1", "name": "Core", "color": "#3584e4", "description": "", "is_system": False}],
    set(),
)
row = dlg._rows_by_tag_id["t1"]["row"]
checks = find_widgets(row, Gtk.CheckButton)
assert len(checks) == 1
assert Gtk.test_accessible_has_property(checks[0], Gtk.AccessibleProperty.LABEL)
hide_btn = dlg._rows_by_tag_id["t1"]["btn_hide"]
assert Gtk.test_accessible_has_property(hide_btn, Gtk.AccessibleProperty.LABEL)
dlg.destroy()
"""
    env = os.environ.copy()
    env["GTK_A11Y"] = "test"
    res = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=15
    )
    assert res.returncode == 0, res.stderr


def test_tags_dialog_error_recovery_surfaces_toasts(sync_background):
    """Errors during create, toggle, hide, edit, and delete surface error toasts cleanly."""
    from gi.repository import Adw, Gtk

    mgr = _create_mock_manager()
    mgr.get_tags.return_value = mgr.tags.get_tags_for_game.return_value
    mgr.get_all_mod_tags.return_value = {}
    sync_background("dunamodmanager.gui.tags_dialog.run_in_background")

    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    dlg.show_toast = MagicMock()
    try:
        # Quick create error
        mgr.create_tag.side_effect = RuntimeError("duplicate")
        dlg.tag_name_entry.set_text("BadTag")
        dlg._on_quick_create()
        dlg.show_toast.assert_called_with(
            translate("ui.tags.toasts.create_failed", error="duplicate")
        )

        # Toggle error
        mgr.add_mod_tags_batch.side_effect = RuntimeError("db locked")
        dlg._on_tag_toggled(True, "tag_2", "Visuals")
        dlg.show_toast.assert_called_with(
            translate("ui.tags.toasts.update_failed", error="db locked")
        )

        # Hide toggle error keeps previous hidden state intact
        mgr.update_tag.side_effect = RuntimeError("write denied")
        dlg._rows_by_tag_id["tag_1"]["btn_hide"].emit("clicked")
        assert dlg._rows_by_tag_id["tag_1"]["is_hidden"] is False
        dlg.show_toast.assert_called_with(
            translate("ui.tags.toasts.update_failed", error="write denied")
        )

        # Delete error keeps tag row in place
        mgr.delete_tag.side_effect = RuntimeError("constraint")
        dlg._on_delete_tag("tag_1", "Essential")
        assert "tag_1" in dlg._rows_by_tag_id
        dlg.show_toast.assert_called_with(
            translate("ui.tags.toasts.delete_failed", error="constraint")
        )

        # Edit/rename error surfaces update_failed toast
        captured_wins: list[Adw.Window] = []
        orig_present = Adw.Window.present

        def _capture_present(self):
            captured_wins.append(self)

        with patch.object(Adw.Window, "present", _capture_present):
            dlg._on_edit_tag_clicked("tag_1")
        assert len(captured_wins) == 1
        edit_win = captured_wins[0]
        try:
            name_entries = find_widgets(edit_win, Adw.EntryRow)
            name_entries[0].set_text("Renamed Tag")
            save_btn = next(
                b
                for b in find_widgets(edit_win, Gtk.Button)
                if b.get_label() == translate("ui.common.save")
            )
            save_btn.emit("clicked")
            dlg.show_toast.assert_called_with(
                translate("ui.tags.toasts.update_failed", error="write denied")
            )
        finally:
            edit_win.destroy()
            assert Adw.Window.present is orig_present

        # Refresh/load error surfaces load_error toast
        mgr.get_tags.side_effect = RuntimeError("load boom")
        dlg.refresh_tags()
        dlg.show_toast.assert_called_with(translate("ui.tags.toasts.load_error", error="load boom"))
    finally:
        dlg.destroy()


@pytest.mark.parametrize("fail_tasks", [False, True])
def test_tags_dialog_late_callbacks_after_destroy_are_safe(queued_background, fail_tasks: bool):
    """Late tag operation callbacks completing after destroy do not crash or mutate state."""
    mgr = _create_mock_manager()
    if fail_tasks:
        mgr.get_tags.side_effect = RuntimeError("closed")
        mgr.create_tag.side_effect = RuntimeError("closed")
        mgr.add_mod_tags_batch.side_effect = RuntimeError("closed")
        mgr.delete_tag.side_effect = RuntimeError("closed")

    queue = queued_background("dunamodmanager.gui.tags_dialog.run_in_background")
    on_updated = MagicMock()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
        on_tags_updated=on_updated,
    )
    dlg.show_toast = MagicMock()
    try:
        dlg.tag_name_entry.set_text("PendingTag")
        dlg._on_quick_create()
        dlg._on_tag_toggled(True, "tag_2", "Visuals")
        dlg._on_delete_tag("tag_1", "Essential")
        assert len(queue) == 4

        dlg.emit("close-request")
        assert dlg._closed is True
        on_updated.reset_mock()
        dlg.destroy()
        queue.drain()

        dlg.show_toast.assert_not_called()
        on_updated.assert_not_called()
    finally:
        dlg.destroy()


pytestmark = pytest.mark.usefixtures("test_plugin")
