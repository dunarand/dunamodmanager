from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.gui.controllers.update_checker import UpdateCheckController  # noqa: E402
from dunamodmanager.gui.library_pane.batch_progress import BatchProgressWidget  # noqa: E402
from dunamodmanager.gui.models import ModItem  # noqa: E402
from tests.async_helpers import wait_until  # noqa: E402
from tests.gui.controllers.helpers import create_mock_window  # noqa: E402

# Preserve the real entry point before the GUI fixture disables startup checks.
_check_application_updates = UpdateCheckController.check_for_dmm_updates_async


def _create_mock_window(selected_mods=None, mod_item=None):
    return create_mock_window(
        selected_mods=selected_mods,
        mod_item=mod_item,
        immediate_load_mods=True,
    )


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("manual", [False, True])
def test_application_update_preference_preserves_manual_checks(enabled, manual):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    win = _create_mock_window()
    controller = UpdateCheckController(win)
    cfg = SimpleNamespace(auto_check_app_updates=enabled)
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True)
    win.manager.check_for_dmm_updates.return_value = release

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch("dunamodmanager.gui.controllers.update_checker.run_in_background", dispatch),
        patch("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog") as dialog,
    ):
        _check_application_updates(controller, manual=manual)
        if manual:
            win.manager.check_for_dmm_updates.assert_called_once_with(force=True)
            dialog.return_value.present.assert_called_once()
        elif enabled:
            win.manager.check_for_dmm_updates.assert_called_once_with(force=False)
            win.toast_overlay.add_toast.assert_called_once()
        else:
            win.manager.check_for_dmm_updates.assert_not_called()
            win.toast_overlay.add_toast.assert_not_called()
            dialog.assert_not_called()


@pytest.mark.parametrize("simulated", [False, True])
def test_application_update_result_after_disable_is_suppressed(simulated):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    win = _create_mock_window()
    controller = UpdateCheckController(win)
    cfg = SimpleNamespace(auto_check_app_updates=True)
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True, is_simulated=simulated)
    win.manager.check_for_dmm_updates.return_value = release
    pending = []

    def dispatch(task, on_success, on_error):
        pending.append((task(), on_success))

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch("dunamodmanager.gui.controllers.update_checker.run_in_background", dispatch),
        patch("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog") as dialog,
    ):
        _check_application_updates(controller)
        cfg.auto_check_app_updates = False
        result, complete = pending.pop()
        complete(result)
        win.toast_overlay.add_toast.assert_not_called()
        dialog.assert_not_called()
        cfg.auto_check_app_updates = True
        _check_application_updates(controller)
        result, complete = pending.pop()
        complete(result)
        assert win.manager.check_for_dmm_updates.call_count == 2
        if simulated:
            dialog.return_value.present.assert_called_once()
        else:
            win.toast_overlay.add_toast.assert_called_once()


@pytest.mark.parametrize("manual", [False, True])
def test_application_update_network_failure(manual):
    win = _create_mock_window()
    controller = UpdateCheckController(win)
    cfg = SimpleNamespace(auto_check_app_updates=not manual)
    win.manager.check_for_dmm_updates.side_effect = OSError("connection dropped")

    def dispatch(task, on_success, on_error):
        try:
            result = task()
        except OSError as err:
            on_error(err)
        else:
            on_success(result)

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch("dunamodmanager.gui.controllers.update_checker.run_in_background", dispatch),
    ):
        _check_application_updates(controller, manual=manual)
    win.manager.check_for_dmm_updates.assert_called_once_with(force=manual)
    assert win.show_toast.call_count == int(manual)
    win.toast_overlay.add_toast.assert_not_called()


def test_manual_application_update_distinguishes_check_failure_from_up_to_date():
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    win = _create_mock_window()
    controller = UpdateCheckController(win)
    cfg = SimpleNamespace(auto_check_app_updates=False)

    def dispatch(task, on_success, on_error):
        on_success(task())

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch("dunamodmanager.gui.controllers.update_checker.run_in_background", dispatch),
    ):
        win.manager.check_for_dmm_updates.return_value = None
        _check_application_updates(controller, manual=True)
        win.show_toast.assert_called_once()
        assert "failed" in win.show_toast.call_args.args[0].lower()
        win.toast_overlay.add_toast.assert_not_called()

        win.reset_mock()
        win.manager.check_for_dmm_updates.return_value = DmmReleaseInfo(
            "1.0.0", "v1.0.0", "", "", is_newer=False
        )
        _check_application_updates(controller, manual=True)
        win.show_toast.assert_not_called()
        win.toast_overlay.add_toast.assert_called_once()


def test_application_update_check_deduplicates_overlapping_requests_and_dialogs():
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    win = _create_mock_window()
    controller = UpdateCheckController(win)
    cfg = SimpleNamespace(auto_check_app_updates=True)
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True)
    win.manager.check_for_dmm_updates.return_value = release
    pending = []

    def dispatch(task, on_success, on_error):
        pending.append((task, on_success))

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch("dunamodmanager.gui.controllers.update_checker.run_in_background", dispatch),
        patch("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog") as dialog_cls,
    ):
        dialog_instance = dialog_cls.return_value
        dialog_instance._closed = False

        _check_application_updates(controller, manual=True)
        _check_application_updates(controller, manual=True)
        assert len(pending) == 1

        task, on_success = pending.pop()
        on_success(task())
        dialog_cls.assert_called_once()
        dialog_instance.present.assert_called_once()

        _check_application_updates(controller, manual=True)
        assert len(pending) == 0
        assert dialog_instance.present.call_count == 2


def test_cleanup_removes_source():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)
    controller._scheduled_update_source_id = 42

    with patch("dunamodmanager.gui.controllers.update_checker.GLib.source_remove") as mock_remove:
        controller.cleanup()
        mock_remove.assert_called_once_with(42)
        assert controller._scheduled_update_source_id is None

    # Calling again when None is safe no-op
    with patch("dunamodmanager.gui.controllers.update_checker.GLib.source_remove") as mock_remove:
        controller.cleanup()
        mock_remove.assert_not_called()


def test_setup_scheduled_updates_disabled():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)
    controller._scheduled_update_source_id = 99

    mock_cfg = MagicMock()
    mock_cfg.smart_update_scheduled_enabled = False

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch("dunamodmanager.gui.controllers.update_checker.GLib.source_remove") as mock_remove,
    ):
        controller._setup_scheduled_updates()
        mock_remove.assert_called_once_with(99)
        assert controller._scheduled_update_source_id is None


def test_setup_scheduled_updates_enabled():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.smart_update_scheduled_enabled = True
    mock_cfg.smart_update_schedule_interval_hours = 6
    mock_cfg.last_update_check_timestamp = 0

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.GLib.timeout_add_seconds",
            return_value=123,
        ) as mock_timeout,
    ):
        controller._setup_scheduled_updates()
        mock_timeout.assert_called_once()
        assert controller._scheduled_update_source_id == 123


def test_check_for_updates_async_manual_success_counts():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "test_game"

    # Test 0 updates
    win.manager.get_local_mods.return_value = [{"is_outdated": False}]
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False)
        win.begin_busy.assert_not_called()
        win.end_busy.assert_not_called()
        win.show_toast.assert_any_call("Update check completed: No updates available.")
        win.finish_batch_task.assert_called_once_with("updates", "All mods up to date")

    # Test 1 update
    win.reset_mock()
    win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False)
        win.show_toast.assert_any_call("Update check completed: 1 update available.")
        win.finish_batch_task.assert_called_once_with("updates", "1 update available")

    # Test N updates
    win.reset_mock()
    win.manager.get_local_mods.return_value = [{"is_outdated": True}, {"is_outdated": True}]
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False)
        win.show_toast.assert_any_call("Update check completed: 2 updates available.")
        win.finish_batch_task.assert_called_once_with("updates", "2 updates available")


def test_check_for_updates_async_scheduled_and_error():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "test_game"

    # Scheduled doesn't start or stop spinner
    win.manager.get_local_mods.return_value = []
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=True)
        win.begin_busy.assert_not_called()
        win.end_busy.assert_not_called()
        win.show_toast.assert_called_once_with("Scheduled update check: No updates available.")

    # Error case
    win.reset_mock()
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: on_error(
                RuntimeError("network down")
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False)
        win.finish_batch_task.assert_called_once_with("updates", "Update check failed")
        win.on_fetch_error.assert_called_once()


def test_on_check_updates_clicked():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    controller.on_check_updates_clicked(MagicMock())
    win.check_for_updates_async.assert_called_once_with(is_scheduled=False, is_manual_button=True)


@pytest.mark.parametrize("target_is_active", [True, False], ids=["active", "inactive"])
def test_on_check_game_updates_target(target_is_active):
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "other_game" if target_is_active else "test_game"
    win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    win.manager.get_known_activity_keys.return_value = set()
    activity = {"mod_uid": "test-mod", "file_id": "17", "category_name": "FILE_DEMOTED"}
    win.manager.get_activity_feed.return_value = [activity]
    win.manager.get_activity_unread_count.return_value = 1

    param = GLib.Variant.new_string("other_game")

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
        patch.object(controller, "_show_activity_alert_dialog") as alert,
    ):
        controller.on_check_game_updates_target(None, param)
        win.end_busy.assert_not_called()
        win.manager.get_local_mods.assert_called_once_with("other_game")
        if target_is_active:
            win.load_mods_from_db.assert_called_once_with(immediate=True)
            alert.assert_called_once_with([activity])
        else:
            win.load_mods_from_db.assert_not_called()
            alert.assert_not_called()
        win.show_toast.assert_any_call("Update check completed for other_game: 1 update available.")
        win.finish_batch_task.assert_called_once_with("updates", "1 update available")

    # Error path
    win.reset_mock()
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: on_error(
                RuntimeError("API error")
            ),
        ),
    ):
        controller.on_check_game_updates_target(None, param)
        win.end_busy.assert_not_called()
        win.finish_batch_task.assert_called_once_with("updates", "Update check failed")
        win.show_toast.assert_any_call("Failed to check updates for other_game: API error")
        win.load_mods_from_db.assert_not_called()


def test_on_check_update_mod_single_and_batch():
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
    win = _create_mock_window(selected_mods=[item1, item2], mod_item=item1)
    controller = UpdateCheckController(window=win)

    # Empty guard
    win._get_mod_item_by_id.return_value = None
    param_missing = GLib.Variant.new_string("missing")
    controller.on_check_update_mod(None, param_missing)
    win.begin_busy.assert_not_called()

    # Single mod check success
    win._get_mod_item_by_id.return_value = item1
    win.manager.get_local_mods.return_value = [
        {
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "title": item1.title,
            "is_outdated": False,
        }
    ]
    param_single = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")

    with (
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.on_check_update_mod(None, param_single)
        win.begin_busy.assert_not_called()
        win.end_busy.assert_not_called()
        win.manager.get_local_mods.assert_called_once_with(
            "test_game", mod_uids=["08a14791-9e48-57c1-98f4-efb2b6df2c25"]
        )
        win.show_toast.assert_any_call("Update check completed: No updates available.")

    # Batch check
    win.reset_mock()
    win.manager.get_local_mods.return_value = [
        {
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "title": item1.title,
            "is_outdated": True,
        },
        {
            "mod_uid": "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            "title": item2.title,
            "is_outdated": True,
        },
    ]
    param_batch = GLib.Variant.new_string("BATCH")

    with (
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.on_check_update_mod(None, param_batch)
        win.manager.get_local_mods.assert_called_once_with(
            "test_game",
            mod_uids=[
                "08a14791-9e48-57c1-98f4-efb2b6df2c25",
                "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
            ],
        )
        win.show_toast.assert_any_call("Update check completed: 2 updates available.")

    # Error path
    win.reset_mock()
    with (
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: on_error(
                RuntimeError("mod fetch failed")
            ),
        ),
    ):
        controller.on_check_update_mod(None, param_single)
        win.end_busy.assert_not_called()
        win.on_fetch_error.assert_called_once()


@pytest.mark.parametrize("close_before_refetch", [False, True])
def test_single_mod_update_refreshes_item_and_queues_cancellable_requirements(
    monkeypatch, close_before_refetch
):
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": False}],
    )
    win._get_mod_item_by_id.return_value = item1
    win._get_selected_mods.return_value = [item1]

    sorter = MagicMock()
    win.column_view.get_sorter.return_value = sorter

    mock_db_mods = [
        {
            "mod_uid": "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "title": "Mod 101",
            "active_file_name": "mod.zip",
            "files": [
                {
                    "file_name": "mod.zip",
                    "is_outdated": True,
                    "local_version": "1.0",
                    "version": "2.0",
                }
            ],
            "is_outdated": True,
            "latest_version": "2.0",
        }
    ]
    win.manager.get_local_mods.return_value = mock_db_mods

    mock_cfg = MagicMock()
    mock_cfg.refetch_requirements_on_update = True

    from dunamodmanager.gui.controllers import update_checker

    dispatch = MagicMock()
    monkeypatch.setattr(update_checker, "get_config", lambda: mock_cfg)
    monkeypatch.setattr(update_checker, "get_active_game_id", lambda: "test_game")
    monkeypatch.setattr(update_checker, "parse_and_fetch_mods", MagicMock(return_value={}))
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client.log_api_limits", MagicMock())
    monkeypatch.setattr(update_checker, "run_in_background", dispatch)

    controller.on_check_update_mod(None, GLib.Variant.new_string(item1.mod_uid))
    job = dispatch.call_args.kwargs
    job["on_success"](job["task"]())
    assert item1.is_outdated is True
    assert item1.active_upstream_version == "2.0"
    sorter.changed.assert_called_once()
    win.details_pane.update_metadata.assert_called_once_with(item1)

    fetch_requirements = win.manager.fetch_and_store_mod_requirements
    fetch_requirements.assert_not_called()
    if close_before_refetch:
        controller.cleanup()
    dispatch.call_args.args[0]()
    if close_before_refetch:
        fetch_requirements.assert_not_called()
    else:
        fetch_requirements.assert_called_once_with("test_game", item1.mod_uid)


def test_on_update_mod_single_and_batch():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    # No outdated items guard
    item_not_outdated = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": False}],
    )
    win._get_mod_item_by_id.return_value = item_not_outdated
    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    controller.on_update_mod(None, param)
    win.show_toast.assert_called_once_with("No updates available for selected mod(s).")

    # Single outdated item
    win.reset_mock()
    item_outdated = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": True, "update_file_id": "123"}],
    )
    win._get_mod_item_by_id.return_value = item_outdated
    controller.on_update_mod(None, param)
    win._open_update_urls.assert_called_once_with([item_outdated])

    # Batch outdated items opens dialog
    win.reset_mock()
    item2_outdated = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        active_file_name="mod2.zip",
        files=[{"file_name": "mod2.zip", "is_outdated": True, "update_file_id": "456"}],
    )
    win._get_selected_mods.return_value = [item_outdated, item2_outdated]
    param_batch = GLib.Variant.new_string("BATCH")

    dialog_instances = []

    def mock_dialog_init(*args, **kwargs):
        dlg = MagicMock()
        dialog_instances.append(dlg)
        return dlg

    with patch(
        "dunamodmanager.gui.controllers.update_checker.Adw.MessageDialog",
        side_effect=mock_dialog_init,
    ):
        controller.on_update_mod(None, param_batch)
        assert len(dialog_instances) == 1
        dlg = dialog_instances[0]
        dlg.present.assert_called_once()

        # Simulate clicking continue
        _, callback = dlg.connect.call_args[0]
        callback(dlg, "continue")
        win._open_update_urls.assert_called_once_with([item_outdated, item2_outdated])


def test_open_update_urls():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        url="https://nexusmods.com/test_game/mods/101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": True, "update_file_id": "999"}],
    )

    win.manager.get_mod_browser_url.return_value = "https://nexusmods.com/test_game/mods/101"
    win.manager.db.get_mod_files_all.return_value = []
    with (
        patch("dunamodmanager.gui.controllers.update_checker.open_url") as mock_open,
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, success=None, error=None, *, heavy=False: (
                success(task()) if success else task()
            ),
        ),
    ):
        controller.open_update_urls([item])
        mock_open.assert_called_once_with(
            "https://nexusmods.com/test_game/mods/101?tab=files&file_id=999&nmm=1"
        )


def test_on_toggle_ignore_updates_mod_single_and_batch():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        update_ignored=False,
    )
    win._get_mod_item_by_id.return_value = item
    win.manager.toggle_mod_update_ignored.return_value = True

    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")

    with (
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.on_toggle_ignore_updates_mod(None, param)
        win.manager.toggle_mod_update_ignored.assert_called_once_with(
            "test_game", "08a14791-9e48-57c1-98f4-efb2b6df2c25"
        )
        assert item.update_ignored is True
        win.show_toast.assert_called_once_with("Ignored updates for 'Mod 101'")
        win.filter.changed.assert_called_once()

    # Batch toggle
    win.reset_mock()
    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        update_ignored=False,
    )
    item2 = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Mod 102",
        update_ignored=False,
    )
    win._get_selected_mods.return_value = [item1, item2]
    param_batch = GLib.Variant.new_string("BATCH")

    with (
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.on_toggle_ignore_updates_mod(None, param_batch)
        assert win.manager.set_mod_update_ignored.call_count == 2
        assert item1.update_ignored is True
        assert item2.update_ignored is True
        win.show_toast.assert_called_once_with("Ignored updates for 2 mods")


def test_check_for_updates_shows_activity_alert_dialog_and_history_aware():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "test_game"
    mock_cfg.auto_filter_updates_on_check = False

    win.manager.get_local_mods.return_value = [{"is_outdated": False}]
    # Initially no known activity IDs in history
    win.manager.get_known_activity_keys.return_value = {
        ("455d63da-cae3-4521-8060-773263288c42", "old_fid_1")
    }

    # Online check yields a demoted file and a new main branch
    new_activities = [
        {
            "mod_uid": "455d63da-cae3-4521-8060-773263288c42",
            "file_id": "old_fid_1",
            "mod_title": "Old Mod",
            "category_name": "FILE_DEMOTED",
            "file_name": "old.zip",
        },
        {
            "mod_uid": "699ce921-a247-40f9-a6cd-e2c0a357d094",
            "file_id": "demoted_999",
            "mod_title": "Minimap Mod",
            "category_name": "FILE_DEMOTED",
            "file_name": "sample_framework.zip",
        },
        {
            "mod_uid": "699ce921-a247-40f9-a6cd-e2c0a357d094",
            "file_id": "branch_1000",
            "mod_title": "Minimap Mod",
            "category_name": "NEW_MAIN_BRANCH",
            "file_name": "minimap_test_script.zip",
        },
    ]
    win.manager.get_activity_feed.return_value = new_activities

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
        patch.object(controller, "_show_activity_alert_dialog") as mock_show_dlg,
    ):
        controller.check_for_updates_async(is_scheduled=False)
        # Should be called with ONLY newly detected activities not in known_activity_ids
        mock_show_dlg.assert_called_once()
        called_activities = mock_show_dlg.call_args[0][0]
        assert len(called_activities) == 2
        fids = {a["file_id"] for a in called_activities}
        assert fids == {"demoted_999", "branch_1000"}

    # Subsequent check when activities are now in history: MUST NOT PROMPT
    win.reset_mock()
    mock_show_dlg.reset_mock()
    win.manager.get_known_activity_keys.return_value = {
        ("455d63da-cae3-4521-8060-773263288c42", "old_fid_1"),
        ("699ce921-a247-40f9-a6cd-e2c0a357d094", "demoted_999"),
        ("699ce921-a247-40f9-a6cd-e2c0a357d094", "branch_1000"),
    }
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
        patch.object(controller, "_show_activity_alert_dialog") as mock_show_dlg_2,
    ):
        controller.check_for_updates_async(is_scheduled=False)
        mock_show_dlg_2.assert_not_called()


def test_activity_alert_dialog_navigation():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    activities = [
        {
            "file_id": "demoted_123",
            "mod_title": "Sample Mod",
            "category_name": "FILE_DEMOTED",
            "file_name": "sample.zip",
        }
    ]

    mock_dialog = MagicMock()
    with patch(
        "dunamodmanager.gui.controllers.update_checker.Adw.MessageDialog",
        return_value=mock_dialog,
    ):
        controller._show_activity_alert_dialog(activities)
        mock_dialog.present.assert_called_once()
        # Find response handler and simulate clicking 'view'
        handler = next(
            call[0][1] for call in mock_dialog.connect.call_args_list if call[0][0] == "response"
        )
        handler(mock_dialog, "view")
        win.navigation.switch_to_activity_feed.assert_called_once_with(
            filter_category="FILE_DEMOTED"
        )

        win.navigation.switch_to_activity_feed.reset_mock()
        mock_dialog_branch = MagicMock()
        branch_activities = [
            {
                "file_id": "branch_123",
                "mod_title": "Sample Mod",
                "category_name": "NEW_MAIN_BRANCH",
                "file_name": "branch.zip",
            }
        ]
        with patch(
            "dunamodmanager.gui.controllers.update_checker.Adw.MessageDialog",
            return_value=mock_dialog_branch,
        ):
            controller._show_activity_alert_dialog(branch_activities)
            handler_branch = next(
                call[0][1]
                for call in mock_dialog_branch.connect.call_args_list
                if call[0][0] == "response"
            )
            handler_branch(mock_dialog_branch, "view")
            win.navigation.switch_to_activity_feed.assert_called_once_with(
                filter_category="NEW_MAIN_BRANCH"
            )


def test_check_for_updates_auto_filter_updates_preference():
    win = _create_mock_window()
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "test_game"
    mock_cfg.auto_filter_updates_on_check = True

    # 1. Manual middle island button with updates > 0 and setting enabled: applies filter
    win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False, is_manual_button=True)
        win.filter_panel.apply_updates_available_filter.assert_called_once()

    # 2. RMB / scheduled check (is_manual_button=False): does NOT apply filter
    win.reset_mock()
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False, is_manual_button=False)
        win.filter_panel.apply_updates_available_filter.assert_not_called()

    # 3. Setting disabled: does NOT apply filter
    win.reset_mock()
    mock_cfg.auto_filter_updates_on_check = False
    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            return_value="test_game",
        ),
        patch("dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods"),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=lambda task, on_success=None, on_error=None, *, heavy=False: (
                on_success(task()) if on_success else task()
            ),
        ),
    ):
        controller.check_for_updates_async(is_scheduled=False, is_manual_button=True)
        win.filter_panel.apply_updates_available_filter.assert_not_called()


@pytest.fixture
def batch_progress():
    widget = BatchProgressWidget()
    try:
        yield widget
    finally:
        widget.remove_task("updates")
        widget.emit("destroy")


@pytest.mark.parametrize("check_kind", ["manual", "scheduled", "single_mod"])
@pytest.mark.parametrize("failed", [False, True], ids=["success", "failure"])
def test_cross_game_update_check_clears_progress_and_discards_stale_results(
    check_kind, failed, batch_progress
) -> None:
    item = ModItem(mod_uid="uid-1", source="nexus", provider_mod_id="1", title="Alpha Mod")
    win = _create_mock_window(mod_item=item)
    win._subscriptions_cleaned = False
    win.spinner = Gtk.Spinner()
    win.begin_busy.side_effect = win.spinner.start
    win.end_busy.side_effect = win.spinner.stop
    win.start_batch_task.side_effect = batch_progress.start_task
    win.remove_batch_task.side_effect = batch_progress.remove_task
    controller = UpdateCheckController(window=win)

    mock_cfg = MagicMock()
    mock_cfg.active_game_id = "game_alpha"
    mock_cfg.auto_filter_updates_on_check = True

    deferred: list[tuple] = []
    progress_callbacks: list = []

    def _capture_bg(task, on_success=None, on_error=None, *, heavy=False):
        deferred.append((task, on_success, on_error))

    def _fake_parse(game_name, *, progress_callback=None, **_kwargs):
        if progress_callback:
            progress_callbacks.append(progress_callback)
        return {}

    win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    win.manager.get_known_activity_keys.return_value = set()
    win.manager.get_activity_feed.return_value = [
        {
            "mod_uid": "uid-1",
            "file_id": "f-1",
            "mod_title": "Alpha Mod",
            "category_name": "FILE_DEMOTED",
            "file_name": "alpha.zip",
        }
    ]
    win.manager.get_activity_unread_count.return_value = 1

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=mock_cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.get_active_game_id",
            side_effect=lambda: mock_cfg.active_game_id,
        ),
        patch(
            "dunamodmanager.gui.controllers.update_checker.parse_and_fetch_mods",
            side_effect=_fake_parse,
        ),
        patch("dunamodmanager.core.api.nexus_client.log_api_limits"),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=_capture_bg,
        ),
        patch.object(controller, "_show_activity_alert_dialog") as mock_alert,
        patch.object(controller, "_apply_mods_snapshot") as apply_snapshot,
    ):
        if check_kind == "single_mod":
            controller.on_check_update_mod(None, GLib.Variant.new_string(item.mod_uid))
        else:
            controller.check_for_updates_async(
                is_scheduled=check_kind == "scheduled", is_manual_button=check_kind == "manual"
            )
        win.show_toast.reset_mock()
        wait_until(batch_progress.get_reveal_child)
        assert not win.spinner.get_spinning()

        task, on_success, on_error = deferred.pop()
        result = task()

        # Switch active game before completion and progress callbacks fire
        mock_cfg.active_game_id = "game_beta"

        assert progress_callbacks
        progress_callbacks[0](1, 2, "Alpha Mod")
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        win.update_batch_task.assert_not_called()

        if failed:
            on_error(RuntimeError("late stale error"))
        else:
            on_success(result)

        win.show_toast.assert_not_called()
        assert not win.spinner.get_spinning()
        assert not batch_progress.get_reveal_child()
        win.load_mods_from_db.assert_not_called()
        win.on_fetch_error.assert_not_called()
        mock_alert.assert_not_called()
        apply_snapshot.assert_not_called()


def test_stale_update_check_keeps_new_games_progress(monkeypatch) -> None:
    from dunamodmanager.gui.controllers import update_checker

    win = _create_mock_window()
    controller = UpdateCheckController(window=win)
    config = MagicMock(active_game_id="game_alpha")
    monkeypatch.setattr(update_checker, "get_config", lambda: config)
    monkeypatch.setattr(update_checker, "get_active_game_id", lambda: config.active_game_id)
    dispatch = MagicMock()
    monkeypatch.setattr(update_checker, "run_in_background", dispatch)

    controller.check_for_updates_async()
    old_completion = dispatch.call_args.kwargs["on_success"]
    old_token = win.start_batch_task.call_args.kwargs["cancel_token"]
    config.active_game_id = "game_beta"
    controller.check_for_updates_async()
    new_completion = dispatch.call_args.kwargs["on_success"]
    assert old_token.is_set()

    old_completion(({}, [], [], 0))
    win.end_busy.assert_not_called()
    win.remove_batch_task.assert_not_called()
    win.finish_batch_task.assert_not_called()

    new_completion(({}, [], [], 0))
    win.end_busy.assert_not_called()
    win.finish_batch_task.assert_called_once()


def test_cleanup_cancels_update_worker_before_it_starts(monkeypatch) -> None:
    from dunamodmanager.gui.controllers import update_checker

    win = _create_mock_window()
    controller = UpdateCheckController(win)
    dispatch = MagicMock()
    monkeypatch.setattr(update_checker, "run_in_background", dispatch)

    controller.check_for_updates_async()
    token = win.start_batch_task.call_args.kwargs["cancel_token"]
    controller.cleanup()
    job = dispatch.call_args.kwargs
    job["on_success"](job["task"]())

    assert token.is_set()
    win.end_busy.assert_not_called()
    win.manager.get_known_activity_keys.assert_not_called()
    win.finish_batch_task.assert_not_called()


def test_update_download_toasts_emit_only_after_enqueue_and_report_failures() -> None:
    """GitHub and Thunderstore update downloads toast queued only on success and report failures."""
    win = _create_mock_window()
    win._subscriptions_cleaned = False
    controller = UpdateCheckController(window=win)

    cfg = MagicMock()
    cfg.active_game_id = "test_game"
    cfg.open_github_updates_in_browser = False
    cfg.open_thunderstore_updates_in_browser = False
    cfg.focus_downloads_on_start = True

    gh_item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="github",
        provider_mod_id="owner/repo",
        title="GH Mod",
        active_file_name="gh.zip",
        files=[{"file_name": "gh.zip", "is_outdated": True, "update_file_id": "42"}],
    )
    ts_item = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="thunderstore",
        provider_mod_id="ns/pkg",
        title="TS Mod",
        active_file_name="ts.zip",
        files=[{"file_name": "ts.zip", "is_outdated": True, "update_file_id": "1.2.0"}],
    )
    provider_data = {
        gh_item.mod_uid: {"url": "https://github.com/owner/repo", "files": []},
        ts_item.mod_uid: {"url": "https://thunderstore.io/c/test/p/ns/pkg/", "files": []},
    }

    queued_jobs: list[tuple] = []

    def _defer(task, on_success=None, on_error=None, *, heavy=False):
        queued_jobs.append((task, on_success, on_error))

    with (
        patch("dunamodmanager.gui.controllers.update_checker.get_config", return_value=cfg),
        patch(
            "dunamodmanager.gui.controllers.update_checker.run_in_background",
            side_effect=_defer,
        ),
        patch("dunamodmanager.gui.controllers.update_checker.open_url") as mock_open_url,
    ):
        controller._open_update_urls_resolved([gh_item, ts_item], "test_game", provider_data)

        # Neither toast nor view switch may happen before background enqueue completes
        win.show_toast.assert_not_called()
        win.switch_to_downloads.assert_not_called()
        assert len(queued_jobs) == 2

        # GitHub succeeds -> emits queued toast and switches to downloads
        gh_task, gh_ok, gh_err = queued_jobs[0]
        gh_ok(gh_task())
        win.show_toast.assert_called_once()
        assert "GH Mod" in win.show_toast.call_args.args[0]
        win.switch_to_downloads.assert_called_once()

        # Thunderstore fails -> emits error toast and opens fallback browser URL
        win.show_toast.reset_mock()
        win.switch_to_downloads.reset_mock()
        _ts_task, _ts_ok, ts_err = queued_jobs[1]
        ts_err(RuntimeError("rate limited"))
        win.show_toast.assert_called_once()
        assert "rate limited" in win.show_toast.call_args.args[0]
        win.switch_to_downloads.assert_not_called()
        mock_open_url.assert_called_once_with("https://thunderstore.io/c/test/p/ns/pkg/")


@pytest.mark.parametrize("provider", ["github", "thunderstore", "nexus"])
def test_update_download_failure_after_window_close_skips_browser(provider, monkeypatch) -> None:
    from dunamodmanager.gui.controllers import update_checker

    win = _create_mock_window()
    controller = UpdateCheckController(window=win)
    config = MagicMock(
        open_github_updates_in_browser=False,
        open_thunderstore_updates_in_browser=False,
        open_nexus_updates_in_browser=False,
    )
    dispatch = MagicMock()
    open_url = MagicMock()
    monkeypatch.setattr(update_checker, "get_config", lambda: config)
    monkeypatch.setattr(update_checker, "run_in_background", dispatch)
    monkeypatch.setattr(update_checker, "open_url", open_url)
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source=provider,
        provider_mod_id="17",
        update_file_id="42",
    )

    controller._open_update_urls_resolved(
        [item], "test_game", {item.mod_uid: {"url": "https://example.test/mod", "files": []}}
    )
    dispatch.assert_called_once()
    _task, _success, on_error = dispatch.call_args.args

    win._subscriptions_cleaned = True
    on_error(RuntimeError("download failed"))

    open_url.assert_not_called()
    win.show_toast.assert_not_called()


pytestmark = pytest.mark.usefixtures("test_plugin")
