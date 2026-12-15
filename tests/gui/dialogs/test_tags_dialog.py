from unittest.mock import MagicMock, patch

import pytest

from dunamodmanager.gui.tags_dialog import TagsDialog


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


def test_tags_dialog_quick_create():
    mgr = _create_mock_manager()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    dlg.tag_name_entry.set_text("NewTag")
    with patch(
        "dunamodmanager.gui.tags_dialog.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        dlg._on_quick_create()
        mgr.create_tag.assert_called_once()
        assert mgr.create_tag.call_args[0][0] == "Test Game"
        assert mgr.create_tag.call_args[0][1] == "NewTag"
    dlg.destroy()


def test_tags_dialog_tag_toggle():
    mgr = _create_mock_manager()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title="Test Mod",
    )
    with patch(
        "dunamodmanager.gui.tags_dialog.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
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
    dlg.destroy()


def test_tags_dialog_delete_tag():
    mgr = _create_mock_manager()
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
    )
    with patch(
        "dunamodmanager.gui.tags_dialog.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        dlg._on_delete_tag("tag_1", "Essential")
        mgr.delete_tag.assert_called_once_with("Test Game", "tag_1")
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


def test_tags_dialog_header_ellipsized_and_delete_requires_confirmation():
    """Verify header title ellipsizes and tag deletion prompts before deleting."""
    from gi.repository import Gtk, Pango

    mgr = _create_mock_manager()
    long_title = "Very Long Mod Title " * 8
    dlg = TagsDialog(
        game_name="Test Game",
        manager=mgr,
        mod_uid="2f0abcc2-fde1-5c63-9702-ba12f8faa684",
        mod_title=long_title,
    )
    assert dlg.sub_lbl.get_ellipsize() == Pango.EllipsizeMode.END

    tags = mgr.tags.get_tags_for_game.return_value
    dlg._render_tags(tags, {"tag_1"})

    row = dlg._rows_by_tag_id["tag_1"]["row"]
    buttons: list[Gtk.Button] = []
    checks: list[Gtk.CheckButton] = []

    def _collect(w):
        if isinstance(w, Gtk.CheckButton):
            checks.append(w)
        elif isinstance(w, Gtk.Button):
            buttons.append(w)
        ch = w.get_first_child()
        while ch:
            _collect(ch)
            ch = ch.get_next_sibling()

    _collect(row)
    assert len(checks) == 1
    assert checks[0].get_tooltip_text()
    del_btn = next(b for b in buttons if b.has_css_class("destructive-action"))

    with (
        patch("dunamodmanager.gui.tags_dialog.Adw.AlertDialog") as mock_alert_cls,
        patch(
            "dunamodmanager.gui.tags_dialog.run_in_background",
            side_effect=lambda task, succ, err: succ(task()),
        ),
    ):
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
            checks: list[Gtk.CheckButton] = []

            def _find(w):
                if isinstance(w, Gtk.CheckButton):
                    checks.append(w)
                c = w.get_first_child()
                while c:
                    _find(c)
                    c = c.get_next_sibling()

            _find(row)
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
checks = []
def _find(w):
    if isinstance(w, Gtk.CheckButton):
        checks.append(w)
    c = w.get_first_child()
    while c:
        _find(c)
        c = c.get_next_sibling()
_find(row)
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


pytestmark = pytest.mark.usefixtures("test_plugin")
