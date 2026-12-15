from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("GLib", "2.0")
from gi.repository import GLib  # type: ignore # noqa: E402

from dunamodmanager.gui.controllers.mod_actions import ModActionsController  # noqa: E402
from tests.gui.controllers.helpers import create_mock_window  # noqa: E402


def _create_mock_window(selected_mods=None, mod_item=None):
    return create_mock_window(
        selected_mods=selected_mods,
        mod_item=mod_item,
        nexus_action_result=(1, 0, None),
    )


def test_on_endorse_mod_single():
    mod_item = MagicMock()
    mod_item.mod_uid = "2f0abcc2-fde1-5c63-9702-ba12f8faa684"
    mod_item.title = "Test Mod"
    win = _create_mock_window(mod_item=mod_item)
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        param = GLib.Variant.new_string("2f0abcc2-fde1-5c63-9702-ba12f8faa684")
        controller.on_endorse_mod(None, param)

        win.manager.batch_nexus_action.assert_called_once()
        assert win.manager.batch_nexus_action.call_args[1]["action_type"] == "endorse"
        assert win.manager.batch_nexus_action.call_args[1]["mod_uids"] == [
            "2f0abcc2-fde1-5c63-9702-ba12f8faa684"
        ]


def test_on_abstain_mod_single():
    mod_item = MagicMock()
    mod_item.mod_uid = "2ce0bb96-676f-55d4-9761-cded72bb9d14"
    mod_item.title = "Test Mod 2"
    win = _create_mock_window(mod_item=mod_item)
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        param = GLib.Variant.new_string("2ce0bb96-676f-55d4-9761-cded72bb9d14")
        controller.on_abstain_mod(None, param)

        win.manager.batch_nexus_action.assert_called_once()
        assert win.manager.batch_nexus_action.call_args[1]["action_type"] == "abstain"
        assert win.manager.batch_nexus_action.call_args[1]["mod_uids"] == [
            "2ce0bb96-676f-55d4-9761-cded72bb9d14"
        ]


def test_on_track_mod_single():
    mod_item = MagicMock()
    mod_item.mod_uid = "2cb3faeb-4285-52df-90ad-0687a99d247d"
    mod_item.title = "Test Mod 3"
    win = _create_mock_window(mod_item=mod_item)
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        param = GLib.Variant.new_string("2cb3faeb-4285-52df-90ad-0687a99d247d")
        controller.on_track_mod(None, param)

        win.manager.batch_nexus_action.assert_called_once()
        assert win.manager.batch_nexus_action.call_args[1]["action_type"] == "track"
        assert win.manager.batch_nexus_action.call_args[1]["mod_uids"] == [
            "2cb3faeb-4285-52df-90ad-0687a99d247d"
        ]


def test_on_untrack_mod_single():
    mod_item = MagicMock()
    mod_item.mod_uid = "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    mod_item.title = "Test Mod 4"
    win = _create_mock_window(mod_item=mod_item)
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
        controller.on_untrack_mod(None, param)

        win.manager.batch_nexus_action.assert_called_once()
        assert win.manager.batch_nexus_action.call_args[1]["action_type"] == "untrack"
        assert win.manager.batch_nexus_action.call_args[1]["mod_uids"] == [
            "08a14791-9e48-57c1-98f4-efb2b6df2c25"
        ]


def test_run_nexus_action_batch():
    mod_item = MagicMock()
    mod_item.mod_uid = "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"
    mod_item.title = "Selected Mod"
    win = _create_mock_window(selected_mods=[mod_item], mod_item=mod_item)
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
        side_effect=lambda task, succ, err: succ(task()),
    ):
        param = GLib.Variant.new_string("BATCH")
        controller.on_endorse_mod(None, param)

        win.manager.batch_nexus_action.assert_called_once()
        assert win.manager.batch_nexus_action.call_args[1]["action_type"] == "endorse"
        assert win.manager.batch_nexus_action.call_args[1]["mod_uids"] == [
            "f91bd76e-ebf1-52d2-b4a3-6e16cdd22b07"
        ]


@pytest.mark.parametrize(
    ("method_name", "expected_token", "translated_verb"),
    [
        ("on_endorse_mod", "endorse", "approuver"),
        ("on_abstain_mod", "abstain", "sabstenir"),
        ("on_track_mod", "track", "suivre"),
        ("on_untrack_mod", "untrack", "arreter_de_suivre"),
    ],
)
def test_nexus_actions_send_canonical_token_under_non_english_locale(
    method_name: str, expected_token: str, translated_verb: str
) -> None:
    """Translated display labels never leak into NexusService action_type tokens."""
    mod_item = MagicMock()
    mod_item.mod_uid = "2f0abcc2-fde1-5c63-9702-ba12f8faa684"
    mod_item.title = "Localized Mod"
    mod_item.is_nexus = True
    win = _create_mock_window(mod_item=mod_item)
    win.manager.batch_nexus_action.return_value = (0, 1, "HTTP 500")
    controller = ModActionsController(window=win)

    def _fake_translate(key: str, **kwargs):
        if key.endswith(".name"):
            return translated_verb
        if key.endswith(".present"):
            return f"En cours: {translated_verb}"
        if key.endswith(".past"):
            return f"Fait: {translated_verb}"
        if key == "ui.controllers.mod_actions.nexus.action_failed":
            return f"Echec {kwargs['action']}{kwargs['error']}"
        return key

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.nexus.translate",
            side_effect=_fake_translate,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.nexus.run_in_background",
            side_effect=lambda task, succ, err: succ(task()),
        ),
    ):
        param = GLib.Variant.new_string(mod_item.mod_uid)
        getattr(controller, method_name)(None, param)

    win.manager.batch_nexus_action.assert_called_once()
    assert win.manager.batch_nexus_action.call_args.kwargs["action_type"] == expected_token
    # Failure toast uses the localized label rather than the raw protocol token
    assert len(win.show_toast.call_args_list) == 2
    failure_toast = str(win.show_toast.call_args_list[-1].args[0])
    assert failure_toast == f"Echec {translated_verb}: HTTP 500"
    assert expected_token not in failure_toast


pytestmark = pytest.mark.usefixtures("test_plugin")
