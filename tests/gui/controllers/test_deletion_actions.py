from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import GLib  # type: ignore # noqa: E402

from dunamodmanager.core.i18n import translate, translate_plural  # noqa: E402
from dunamodmanager.core.services import BatchResult  # noqa: E402
from dunamodmanager.gui.controllers.mod_actions import ModActionsController  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import run_in_background_sync  # noqa: E402
from tests.gui.controllers.helpers import create_mock_window  # noqa: E402


def _create_mock_window(selected_mods=None, mod_item=None):
    return create_mock_window(
        selected_mods=selected_mods,
        mod_item=mod_item,
        confirm_dependents_passthrough=True,
    )


def test_on_delete_mod_not_found():
    win = _create_mock_window(mod_item=None)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_string("missing_mod")
    controller.on_delete_mod(None, param)

    win.spinner.start.assert_not_called()
    win.manager.delete_mods_batch.assert_not_called()


def test_on_delete_mod_cancel():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
        side_effect=mock_dialog_init,
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_mod(None, param)

        assert len(dialog_instances) == 1
        dlg = dialog_instances[0]
        dlg.set_default_response.assert_called_once_with("cancel")
        dlg.set_close_response.assert_called_once_with("cancel")
        dlg.present.assert_called_once_with(win)

        # Connect callback was registered
        args, _ = dlg.connect.call_args
        signal_name, callback = args
        assert signal_name == "response"

        # Simulate user clicking cancel
        callback(dlg, "cancel")
        win.manager.delete_mods_batch.assert_not_called()


def test_on_delete_mod_single_success():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ) as mock_new,
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=run_in_background_sync,
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_mod(None, param)

        # Single-item confirmation names the target mod
        assert "Mod 101" in mock_new.call_args[0][1]

        win.manager.delete_mods_batch.return_value = BatchResult([item], [])

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.spinner.start.assert_called_once()
        win.selection_model.unselect_all.assert_called_once()
        win.details_pane.bind_item.assert_called_once_with(None)
        win.col_scroll.grab_focus.assert_called_once()
        win.manager.delete_mods_batch.assert_called_once_with("test_game", [item])
        win.spinner.stop.assert_called_once()
        win.load_mods_from_db.assert_called_once_with(immediate=True)
        win.show_toast.assert_called_once_with(
            translate_plural("ui.controllers.mod_actions.deletion.deleted_count", 1)
        )


def test_on_delete_mod_single_error():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=lambda task, on_success, on_error: on_error(
                RuntimeError("disk write failure")
            ),
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_mod(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.spinner.stop.assert_called_once()
        win.show_toast.assert_called_once_with(
            translate(
                "ui.controllers.mod_actions.deletion.failed_delete",
                error="disk write failure",
            )
        )


def test_on_delete_mod_batch():
    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod 102",
    )
    win = _create_mock_window(selected_mods=[item1, item2])
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=run_in_background_sync,
        ),
    ):
        param = GLib.Variant.new_string("BATCH")
        controller.on_delete_mod(None, param)

        win.manager.delete_mods_batch.return_value = BatchResult([item1, item2], [])

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.manager.delete_mods_batch.assert_called_once_with("test_game", [item1, item2])
        win.show_toast.assert_called_once_with(
            translate_plural("ui.controllers.mod_actions.deletion.deleted_count", 2)
        )


def test_on_delete_file_empty_guard():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    controller.on_delete_file(None, param)

    win.manager.delete_local_file.assert_not_called()


def test_on_delete_file_cancel():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="active.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
        side_effect=mock_dialog_init,
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_file(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "cancel")

        win.manager.delete_local_file.assert_not_called()


def test_on_delete_file_success_and_error():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="active.zip",
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    # Success case
    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=run_in_background_sync,
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_file(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.manager.delete_local_file.assert_called_once_with(
            "test_game", "active.zip", "08a14791-9e48-57c1-98f4-efb2b6df2c25", "Mod 101"
        )
        win.show_toast.assert_called_once_with(
            translate_plural("ui.controllers.mod_actions.deletion.deleted_file_count", 1)
        )

    # Error case
    win.reset_mock()
    dialog_instances.clear()

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=lambda task, on_success, on_error: on_error(RuntimeError("lock error")),
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_file(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.spinner.stop.assert_called_once()
        win.show_toast.assert_called_once_with(
            translate(
                "ui.controllers.mod_actions.deletion.failed_delete_files",
                error="lock error",
            )
        )


def test_on_delete_other_versions_no_other():
    # Only 1 file -> no other versions to delete
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="v1.zip",
        files=[{"file_name": "v1.zip"}],
    )
    win = _create_mock_window(mod_item=item)
    controller = ModActionsController(window=win)

    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    controller.on_delete_other_versions(None, param)

    win.show_toast.assert_called_once_with(
        translate("ui.controllers.mod_actions.deletion.no_other_versions")
    )
    win.manager.delete_other_versions.assert_not_called()


def test_on_delete_other_versions_success_and_error():
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="v2.zip",
        files=[{"file_name": "v1.zip"}, {"file_name": "v2.zip"}],
    )
    win = _create_mock_window(mod_item=item)
    win.manager.delete_other_versions.return_value = ["v1.zip"]
    controller = ModActionsController(window=win)

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    # Cancel test
    with patch(
        "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
        side_effect=mock_dialog_init,
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_other_versions(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "cancel")
        win.manager.delete_other_versions.assert_not_called()

    # Success test
    dialog_instances.clear()
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=run_in_background_sync,
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_other_versions(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.manager.delete_other_versions.assert_called_once_with(
            "test_game", "08a14791-9e48-57c1-98f4-efb2b6df2c25", "Mod 101", "v2.zip"
        )
        win.show_toast.assert_called_once_with(
            translate_plural("ui.controllers.mod_actions.deletion.deleted_other_versions_count", 1)
        )

    # Error test
    win.reset_mock()
    dialog_instances.clear()
    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.Adw.AlertDialog.new",
            side_effect=mock_dialog_init,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.deletion.run_in_background",
            side_effect=lambda task, on_success, on_error: on_error(
                RuntimeError("permission denied")
            ),
        ),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_delete_other_versions(None, param)

        dlg = dialog_instances[0]
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "delete")

        win.spinner.stop.assert_called_once()
        win.load_mods_from_db.assert_called_once_with(immediate=True)
        win.show_toast.assert_called_once_with(
            translate(
                "ui.controllers.mod_actions.deletion.failed_delete_other_versions",
                error="permission denied",
            )
        )


pytestmark = pytest.mark.usefixtures("test_plugin")
