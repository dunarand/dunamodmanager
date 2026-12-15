from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import GLib  # type: ignore # noqa: E402

from dunamodmanager.core.events import ModVersionSwitched  # noqa: E402
from dunamodmanager.gui.controllers.mod_actions import ModActionsController  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.gui.controllers.helpers import create_mock_window  # noqa: E402


def _create_mock_window(mod_item=None):
    return create_mock_window(mod_item=mod_item)


def test_on_set_active_version_item_not_found():
    win = _create_mock_window(mod_item=None)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_tuple(
        GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25"),
        GLib.Variant.new_string("mod_v2.zip"),
    )
    controller.on_set_active_version(None, param)
    win.on_version_changed.assert_not_called()


def test_on_set_active_version_already_active():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v2.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_tuple(
        GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25"),
        GLib.Variant.new_string("mod_v2.zip"),
    )
    controller.on_set_active_version(None, param)
    win.on_version_changed.assert_not_called()


def test_on_set_active_version_switches():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v1.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_tuple(
        GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25"),
        GLib.Variant.new_string("mod_v2.zip"),
    )
    controller.on_set_active_version(None, param)
    win.on_version_changed.assert_called_once_with(item, "mod_v2.zip")


def test_on_version_changed_guards():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v1.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    # Empty file_name guard
    controller.on_version_changed(item, "")
    win.spinner.start.assert_not_called()

    # Same file_name guard
    controller.on_version_changed(item, "mod_v1.zip")
    win.spinner.start.assert_not_called()


def test_on_version_changed_success_dict():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v1.zip",
        files=[
            {"file_name": "mod_v1.zip", "status": "Enabled"},
            {"file_name": "mod_v2.zip", "status": "Downloaded"},
        ],
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    res_dict = {
        "previous_file": "mod_v1.zip",
        "previous_status": "Downloaded",
        "active_file": "mod_v2.zip",
        "status": "Enabled",
        "replaced_files": ["archive/old.archive"],
    }
    win.manager.set_active_version.return_value = res_dict

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.run_in_background",
            side_effect=lambda task, on_success, on_error: on_success(task()),
        ),
    ):
        controller.on_version_changed(item, "mod_v2.zip")

        win.spinner.start.assert_called_once()
        win.manager.set_active_version.assert_called_once_with(
            "test_game",
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "Mod 101",
            "mod_v2.zip",
            previous_status="Enabled",
            previous_file="mod_v1.zip",
        )
        win.spinner.stop.assert_called_once()
        win._refresh_item_inplace.assert_called_once_with(
            item,
            new_file_name="mod_v2.zip",
            new_status="Enabled",
            replaced_files=["archive/old.archive"],
        )


def test_on_version_changed_success_non_dict():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v1.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    win.manager.set_active_version.return_value = True

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.run_in_background",
            side_effect=lambda task, on_success, on_error: on_success(task()),
        ),
    ):
        controller.on_version_changed(item, "mod_v2.zip")

        win.spinner.start.assert_called_once()
        win.spinner.stop.assert_called_once()
        win._refresh_item_inplace.assert_called_once_with(item, new_file_name="mod_v2.zip")


def test_on_version_changed_error():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod_v1.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.run_in_background",
            side_effect=lambda task, on_success, on_error: on_error(RuntimeError("staging failed")),
        ),
    ):
        controller.on_version_changed(item, "mod_v2.zip")

        win.spinner.stop.assert_called_once()
        win.show_toast.assert_called_once_with("Failed to change version: staging failed")


def test_on_mod_version_switched_success_same_game():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    win = _create_mock_window(mod_item=item)
    win.details_pane.current_item = item
    controller = ModActionsController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "test_game"

    ev = ModVersionSwitched(
        game_id="test_game",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        title="Mod 101",
        new_file_name="mod_v2.zip",
        previous_file_name="mod_v1.zip",
        status="Enabled",
        success=True,
    )

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_game_domain",
            side_effect=lambda g: g,
        ),
    ):
        controller._on_mod_version_switched(ev)

        win.show_toast.assert_called_once_with("Auto-switched 'Mod 101' to mod_v2.zip (Enabled)")
        win.reload_mod_item.assert_called_once_with("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        win.details_pane.bind_item.assert_called_once_with(item)


def test_on_mod_version_switched_success_item_not_in_store():
    win = _create_mock_window(mod_item=None)
    win.details_pane.current_item = None
    controller = ModActionsController(window=win)

    ev = ModVersionSwitched(
        game_id="test_game",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        title="Mod 101",
        new_file_name="mod_v2.zip",
        previous_file_name="mod_v1.zip",
        status="Enabled",
        success=True,
    )

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_game_domain",
            side_effect=lambda g: g,
        ),
    ):
        controller._on_mod_version_switched(ev)

        win.show_toast.assert_called_once_with("Auto-switched 'Mod 101' to mod_v2.zip (Enabled)")
        win.load_mods_from_db.assert_called_once()
        win.reload_mod_item.assert_not_called()


def test_on_mod_version_switched_success_different_game():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    ev = ModVersionSwitched(
        game_id="test_game",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        title="Mod 101",
        new_file_name="mod_v2.zip",
        previous_file_name="mod_v1.zip",
        status="Enabled",
        success=True,
    )

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_active_game_id",
            return_value="other_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.versioning.get_game_domain",
            side_effect=lambda g: g,
        ),
    ):
        controller._on_mod_version_switched(ev)

        win.show_toast.assert_called_once_with("Auto-switched 'Mod 101' to mod_v2.zip (Enabled)")
        win.reload_mod_item.assert_not_called()
        win.load_mods_from_db.assert_not_called()


def test_on_mod_version_switched_failure():
    win = _create_mock_window(mod_item=None)
    controller = ModActionsController(window=win)

    ev_with_reason = ModVersionSwitched(
        game_id="test_game",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        title="Mod 101",
        new_file_name="",
        previous_file_name=None,
        status="",
        success=False,
        reason="No compatible archive found",
    )
    controller._on_mod_version_switched(ev_with_reason)
    win.show_toast.assert_called_once_with("Update for 'Mod 101': No compatible archive found")

    win.show_toast.reset_mock()
    ev_no_reason = ModVersionSwitched(
        game_id="test_game",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        title="Mod 101",
        new_file_name="",
        previous_file_name=None,
        status="",
        success=False,
        reason="",
    )
    controller._on_mod_version_switched(ev_no_reason)
    win.show_toast.assert_not_called()


pytestmark = pytest.mark.usefixtures("test_plugin")
