from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, GLib, Gtk  # type: ignore # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.i18n import translate, translate_plural  # noqa: E402
from dunamodmanager.gui.controllers import update_checker  # noqa: E402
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


@pytest.fixture
def update_checker_env(monkeypatch, sync_background):
    """Configure an isolated UpdateCheckController harness using real config and inline jobs."""
    prev_game_id = config.active_game_id
    config.active_game_id = "test_game"
    sync_background(update_checker)

    parse_mock = MagicMock(return_value={})
    log_limits_mock = MagicMock()
    monkeypatch.setattr(
        "dunamodmanager.core.services.mod_metadata_sync.parse_and_fetch_mods", parse_mock
    )
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client.log_api_limits", log_limits_mock)

    presented_dialogs: list[Adw.MessageDialog] = []
    created_dialogs: list[Adw.MessageDialog] = []
    real_message_dialog = Adw.MessageDialog

    def _create_dialog(*args, transient_for=None, **kwargs):
        real_parent = transient_for if isinstance(transient_for, Gtk.Window) else None
        dialog = real_message_dialog(*args, transient_for=real_parent, **kwargs)
        created_dialogs.append(dialog)
        return dialog

    monkeypatch.setattr(
        update_checker,
        "Adw",
        SimpleNamespace(
            MessageDialog=_create_dialog,
            ResponseAppearance=Adw.ResponseAppearance,
        ),
    )
    monkeypatch.setattr(
        real_message_dialog,
        "present",
        lambda self: presented_dialogs.append(self),
    )

    win = _create_mock_window()
    controller = UpdateCheckController(window=win)
    try:
        yield SimpleNamespace(
            cfg=config,
            win=win,
            controller=controller,
            parse_and_fetch_mods=parse_mock,
            log_api_limits=log_limits_mock,
            presented_dialogs=presented_dialogs,
        )
    finally:
        for dialog in created_dialogs:
            dialog.destroy()
        config.active_game_id = prev_game_id


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("manual", [False, True])
def test_application_update_preference_preserves_manual_checks(
    enabled, manual, update_checker_env, monkeypatch
):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    env = update_checker_env
    env.cfg.auto_check_app_updates = enabled
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True)
    env.win.manager.check_for_dmm_updates.return_value = release

    dialog = MagicMock()
    monkeypatch.setattr("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog", dialog)
    _check_application_updates(env.controller, manual=manual)

    if manual:
        env.win.manager.check_for_dmm_updates.assert_called_once_with(force=True)
        dialog.return_value.present.assert_called_once()
    elif enabled:
        env.win.manager.check_for_dmm_updates.assert_called_once_with(force=False)
        env.win.toast_overlay.add_toast.assert_called_once()
    else:
        env.win.manager.check_for_dmm_updates.assert_not_called()
        env.win.toast_overlay.add_toast.assert_not_called()
        dialog.assert_not_called()


@pytest.mark.parametrize("simulated", [False, True])
def test_application_update_result_after_disable_is_suppressed(
    simulated, update_checker_env, queued_background, monkeypatch
):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    env = update_checker_env
    env.cfg.auto_check_app_updates = True
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True, is_simulated=simulated)
    env.win.manager.check_for_dmm_updates.return_value = release
    queue = queued_background(update_checker)

    dialog = MagicMock()
    monkeypatch.setattr("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog", dialog)

    _check_application_updates(env.controller)
    job = queue.jobs.pop()
    result = job.task()
    env.cfg.auto_check_app_updates = False
    job.on_success(result)
    env.win.toast_overlay.add_toast.assert_not_called()
    dialog.assert_not_called()

    env.cfg.auto_check_app_updates = True
    _check_application_updates(env.controller)
    queue.run_next()
    assert env.win.manager.check_for_dmm_updates.call_count == 2
    if simulated:
        dialog.return_value.present.assert_called_once()
    else:
        env.win.toast_overlay.add_toast.assert_called_once()


@pytest.mark.parametrize("manual", [False, True])
def test_application_update_network_failure(manual, update_checker_env):
    env = update_checker_env
    env.cfg.auto_check_app_updates = not manual
    env.win.manager.check_for_dmm_updates.side_effect = OSError("connection dropped")

    _check_application_updates(env.controller, manual=manual)
    env.win.manager.check_for_dmm_updates.assert_called_once_with(force=manual)
    assert env.win.show_toast.call_count == int(manual)
    env.win.toast_overlay.add_toast.assert_not_called()


def test_manual_application_update_distinguishes_check_failure_from_up_to_date(update_checker_env):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    env = update_checker_env
    env.cfg.auto_check_app_updates = False

    env.win.manager.check_for_dmm_updates.return_value = None
    _check_application_updates(env.controller, manual=True)
    env.win.show_toast.assert_called_once_with(
        translate(
            "ui.dmm_update.toast_check_failed",
            error=translate("cli.update.check_failed"),
        )
    )
    env.win.toast_overlay.add_toast.assert_not_called()

    env.win.reset_mock()
    env.win.manager.check_for_dmm_updates.return_value = DmmReleaseInfo(
        "1.0.0", "v1.0.0", "", "", is_newer=False
    )
    _check_application_updates(env.controller, manual=True)
    env.win.show_toast.assert_not_called()
    env.win.toast_overlay.add_toast.assert_called_once()


def test_application_update_check_deduplicates_overlapping_requests_and_dialogs(
    update_checker_env, queued_background, monkeypatch
):
    from dunamodmanager.core.services.dmm_update_service import DmmReleaseInfo

    env = update_checker_env
    env.cfg.auto_check_app_updates = True
    release = DmmReleaseInfo("99.0.0", "v99.0.0", "", "", is_newer=True)
    env.win.manager.check_for_dmm_updates.return_value = release
    queue = queued_background(update_checker)

    dialog_cls = MagicMock()
    dialog_instance = dialog_cls.return_value
    dialog_instance._closed = False
    monkeypatch.setattr("dunamodmanager.gui.dmm_update_dialog.DmmUpdateDialog", dialog_cls)

    _check_application_updates(env.controller, manual=True)
    _check_application_updates(env.controller, manual=True)
    assert len(queue) == 1

    queue.run_next()
    dialog_cls.assert_called_once()
    dialog_instance.present.assert_called_once()

    _check_application_updates(env.controller, manual=True)
    assert len(queue) == 0
    assert dialog_instance.present.call_count == 2


def test_cleanup_removes_source(update_checker_env, monkeypatch):
    controller = update_checker_env.controller
    controller._scheduled_update_source_id = 42

    mock_remove = MagicMock()
    monkeypatch.setattr(update_checker.GLib, "source_remove", mock_remove)
    controller.cleanup()
    mock_remove.assert_called_once_with(42)
    assert controller._scheduled_update_source_id is None

    # Calling again when None is safe no-op
    mock_remove.reset_mock()
    controller.cleanup()
    mock_remove.assert_not_called()


def test_setup_scheduled_updates_disabled(update_checker_env, monkeypatch):
    env = update_checker_env
    env.controller._scheduled_update_source_id = 99
    env.cfg.smart_update_scheduled_enabled = False

    mock_remove = MagicMock()
    monkeypatch.setattr(update_checker.GLib, "source_remove", mock_remove)
    env.controller._setup_scheduled_updates()
    mock_remove.assert_called_once_with(99)
    assert env.controller._scheduled_update_source_id is None


def test_setup_scheduled_updates_enabled(update_checker_env, monkeypatch):
    env = update_checker_env
    env.cfg.smart_update_scheduled_enabled = True
    env.cfg.smart_update_schedule_interval_hours = 6
    env.cfg.last_update_check_timestamp = 0

    mock_timeout = MagicMock(return_value=123)
    monkeypatch.setattr(update_checker.GLib, "timeout_add_seconds", mock_timeout)
    env.controller._setup_scheduled_updates()
    mock_timeout.assert_called_once()
    assert env.controller._scheduled_update_source_id == 123


def test_check_for_updates_async_manual_success_counts(update_checker_env):
    env = update_checker_env

    # Test 0 updates
    env.win.manager.get_local_mods.return_value = [{"is_outdated": False}]
    env.controller.check_for_updates_async(is_scheduled=False)
    env.win.begin_busy.assert_not_called()
    env.win.end_busy.assert_not_called()
    env.win.show_toast.assert_any_call(
        translate("ui.controllers.update_checker.completed_no_updates")
    )
    env.win.finish_batch_task.assert_called_once_with(
        "updates", translate("ui.controllers.update_checker.all_mods_up_to_date")
    )

    # Test 1 update
    env.win.reset_mock()
    env.win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    env.controller.check_for_updates_async(is_scheduled=False)
    env.win.show_toast.assert_any_call(
        translate_plural("ui.controllers.update_checker.completed_updates_available", 1)
    )
    env.win.finish_batch_task.assert_called_once_with(
        "updates",
        translate_plural("ui.controllers.update_checker.updates_available_summary", 1),
    )

    # Test N updates
    env.win.reset_mock()
    env.win.manager.get_local_mods.return_value = [{"is_outdated": True}, {"is_outdated": True}]
    env.controller.check_for_updates_async(is_scheduled=False)
    env.win.show_toast.assert_any_call(
        translate_plural("ui.controllers.update_checker.completed_updates_available", 2)
    )
    env.win.finish_batch_task.assert_called_once_with(
        "updates",
        translate_plural("ui.controllers.update_checker.updates_available_summary", 2),
    )


def test_check_for_updates_async_scheduled_and_error(update_checker_env):
    env = update_checker_env

    # Scheduled doesn't start or stop spinner
    env.win.manager.get_local_mods.return_value = []
    env.controller.check_for_updates_async(is_scheduled=True)
    env.win.begin_busy.assert_not_called()
    env.win.end_busy.assert_not_called()
    env.win.show_toast.assert_called_once_with(
        translate("ui.controllers.update_checker.scheduled_no_updates")
    )

    # Error case
    env.win.reset_mock()
    env.parse_and_fetch_mods.side_effect = RuntimeError("network down")
    env.controller.check_for_updates_async(is_scheduled=False)
    env.win.finish_batch_task.assert_called_once_with(
        "updates", translate("ui.controllers.update_checker.update_failed")
    )
    env.win.on_fetch_error.assert_called_once()


def test_on_check_updates_clicked(update_checker_env):
    update_checker_env.controller.on_check_updates_clicked(MagicMock())
    update_checker_env.win.check_for_updates_async.assert_called_once_with(
        is_scheduled=False, is_manual_button=True
    )


@pytest.mark.parametrize("target_is_active", [True, False], ids=["active", "inactive"])
def test_on_check_game_updates_target(target_is_active, update_checker_env):
    env = update_checker_env
    env.cfg.active_game_id = "other_game" if target_is_active else "test_game"
    env.win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    env.win.manager.get_known_activity_keys.return_value = set()
    activity = {
        "mod_uid": "test-mod",
        "file_id": "17",
        "mod_title": "Test Mod",
        "category_name": "FILE_DEMOTED",
        "file_name": "demoted.zip",
    }
    env.win.manager.get_activity_feed.return_value = [activity]
    env.win.manager.get_activity_unread_count.return_value = 1

    param = GLib.Variant.new_string("other_game")
    env.controller.on_check_game_updates_target(None, param)
    env.win.end_busy.assert_not_called()
    env.win.manager.get_local_mods.assert_called_once_with("other_game")
    if target_is_active:
        env.win.load_mods_from_db.assert_called_once_with(immediate=True)
        assert len(env.presented_dialogs) == 1
        assert "demoted.zip" in env.presented_dialogs[0].get_property("body")
    else:
        env.win.load_mods_from_db.assert_not_called()
        assert env.presented_dialogs == []
    env.win.show_toast.assert_any_call(
        translate_plural(
            "ui.controllers.update_checker.completed_game_updates_available",
            1,
            game="other_game",
        )
    )
    env.win.finish_batch_task.assert_called_once_with(
        "updates",
        translate_plural("ui.controllers.update_checker.updates_available_summary", 1),
    )

    # Error path
    env.win.reset_mock()
    env.presented_dialogs.clear()
    env.parse_and_fetch_mods.side_effect = RuntimeError("API error")
    env.controller.on_check_game_updates_target(None, param)
    env.win.end_busy.assert_not_called()
    env.win.finish_batch_task.assert_called_once_with(
        "updates", translate("ui.controllers.update_checker.update_failed")
    )
    env.win.show_toast.assert_any_call(
        translate(
            "ui.controllers.update_checker.check_failed_for_game",
            game="other_game",
            error="API error",
        )
    )
    env.win.load_mods_from_db.assert_not_called()


def test_on_check_update_mod_single_and_batch(update_checker_env):
    env = update_checker_env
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
    controller.on_check_update_mod(None, param_single)
    win.begin_busy.assert_not_called()
    win.end_busy.assert_not_called()
    win.manager.get_local_mods.assert_called_once_with(
        "test_game", mod_uids=["08a14791-9e48-57c1-98f4-efb2b6df2c25"]
    )
    win.show_toast.assert_any_call(translate("ui.controllers.update_checker.completed_no_updates"))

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
    controller.on_check_update_mod(None, param_batch)
    win.manager.get_local_mods.assert_called_once_with(
        "test_game",
        mod_uids=[
            "08a14791-9e48-57c1-98f4-efb2b6df2c25",
            "7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        ],
    )
    win.show_toast.assert_any_call(
        translate_plural("ui.controllers.update_checker.completed_updates_available", 2)
    )

    # Error path
    win.reset_mock()
    env.parse_and_fetch_mods.side_effect = RuntimeError("mod fetch failed")
    controller.on_check_update_mod(None, param_single)
    win.end_busy.assert_not_called()
    win.on_fetch_error.assert_called_once()


@pytest.mark.parametrize("close_before_refetch", [False, True])
def test_single_mod_update_refreshes_item_and_queues_cancellable_requirements(
    close_before_refetch, update_checker_env, queued_background
):
    env = update_checker_env
    env.cfg.refetch_requirements_on_update = True
    queue = queued_background(update_checker)

    item1 = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": False}],
    )
    env.win._get_mod_item_by_id.return_value = item1
    env.win._get_selected_mods.return_value = [item1]

    sorter = MagicMock()
    env.win.column_view.get_sorter.return_value = sorter

    env.win.manager.get_local_mods.return_value = [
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

    env.controller.on_check_update_mod(None, GLib.Variant.new_string(item1.mod_uid))
    queue.run_next()
    assert item1.is_outdated is True
    assert item1.active_upstream_version == "2.0"
    sorter.changed.assert_called_once()
    env.win.details_pane.update_metadata.assert_called_once_with(item1)

    fetch_requirements = env.win.manager.fetch_and_store_mod_requirements
    fetch_requirements.assert_not_called()
    if close_before_refetch:
        env.controller.cleanup()
    queue.run_next()
    if close_before_refetch:
        fetch_requirements.assert_not_called()
    else:
        fetch_requirements.assert_called_once_with("test_game", item1.mod_uid)


def test_on_update_mod_single_and_batch(update_checker_env):
    env = update_checker_env

    # No outdated items guard
    item_not_outdated = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": False}],
    )
    env.win._get_mod_item_by_id.return_value = item_not_outdated
    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    env.controller.on_update_mod(None, param)
    env.win.show_toast.assert_called_once_with(
        translate("ui.controllers.update_checker.no_updates_available")
    )

    # Single outdated item
    env.win.reset_mock()
    item_outdated = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": True, "update_file_id": "123"}],
    )
    env.win._get_mod_item_by_id.return_value = item_outdated
    env.controller.on_update_mod(None, param)
    env.win._open_update_urls.assert_called_once_with([item_outdated])

    # Batch outdated items opens dialog
    env.win.reset_mock()
    item2_outdated = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        active_file_name="mod2.zip",
        files=[{"file_name": "mod2.zip", "is_outdated": True, "update_file_id": "456"}],
    )
    env.win._get_selected_mods.return_value = [item_outdated, item2_outdated]
    param_batch = GLib.Variant.new_string("BATCH")

    env.controller.on_update_mod(None, param_batch)
    assert len(env.presented_dialogs) == 1
    dlg = env.presented_dialogs[0]
    dlg.emit("response", "continue")
    env.win._open_update_urls.assert_called_once_with([item_outdated, item2_outdated])


def test_open_update_urls(update_checker_env, monkeypatch):
    env = update_checker_env
    env.cfg.open_nexus_updates_in_browser = True

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        url="https://nexusmods.com/test_game/mods/101",
        active_file_name="mod.zip",
        files=[{"file_name": "mod.zip", "is_outdated": True, "update_file_id": "999"}],
    )

    env.win.manager.get_mod_browser_url.return_value = "https://nexusmods.com/test_game/mods/101"
    env.win.manager.db.get_mod_files_all.return_value = []
    mock_open = MagicMock()
    monkeypatch.setattr(update_checker, "open_url", mock_open)
    env.controller.open_update_urls([item])
    mock_open.assert_called_once_with(
        "https://nexusmods.com/test_game/mods/101?tab=files&file_id=999&nmm=1"
    )


def test_on_toggle_ignore_updates_mod_single_and_batch(update_checker_env):
    env = update_checker_env

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Mod 101",
        update_ignored=False,
    )
    env.win._get_mod_item_by_id.return_value = item
    env.win.manager.toggle_mod_update_ignored.return_value = True

    param = GLib.Variant.new_string("08a14791-9e48-57c1-98f4-efb2b6df2c25")
    env.controller.on_toggle_ignore_updates_mod(None, param)
    env.win.manager.toggle_mod_update_ignored.assert_called_once_with(
        "test_game", "08a14791-9e48-57c1-98f4-efb2b6df2c25"
    )
    assert item.update_ignored is True
    env.win.show_toast.assert_called_once_with(
        translate("ui.controllers.update_checker.ignored_updates_single", name="Mod 101")
    )
    env.win.filter.changed.assert_called_once()

    # Batch toggle
    env.win.reset_mock()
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
    env.win._get_selected_mods.return_value = [item1, item2]
    param_batch = GLib.Variant.new_string("BATCH")
    env.controller.on_toggle_ignore_updates_mod(None, param_batch)
    assert env.win.manager.set_mod_update_ignored.call_count == 2
    assert item1.update_ignored is True
    assert item2.update_ignored is True
    env.win.show_toast.assert_called_once_with(
        translate_plural("ui.controllers.update_checker.ignored_updates_mods", 2)
    )


def test_check_for_updates_shows_activity_alert_dialog_and_history_aware(update_checker_env):
    env = update_checker_env
    env.cfg.auto_filter_updates_on_check = False

    env.win.manager.get_local_mods.return_value = [{"is_outdated": False}]
    env.win.manager.get_known_activity_keys.return_value = {
        ("455d63da-cae3-4521-8060-773263288c42", "old_fid_1")
    }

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
    env.win.manager.get_activity_feed.return_value = new_activities

    env.controller.check_for_updates_async(is_scheduled=False)
    assert len(env.presented_dialogs) == 1
    body = env.presented_dialogs[0].get_property("body")
    assert "Minimap Mod" in body
    assert "sample_framework.zip" in body
    assert "minimap_test_script.zip" in body
    assert "Old Mod" not in body
    assert "old.zip" not in body

    # Subsequent check when activities are now in history: must not present dialog
    env.win.reset_mock()
    env.presented_dialogs.clear()
    env.win.manager.get_known_activity_keys.return_value = {
        ("455d63da-cae3-4521-8060-773263288c42", "old_fid_1"),
        ("699ce921-a247-40f9-a6cd-e2c0a357d094", "demoted_999"),
        ("699ce921-a247-40f9-a6cd-e2c0a357d094", "branch_1000"),
    }
    env.controller.check_for_updates_async(is_scheduled=False)
    assert env.presented_dialogs == []


def test_activity_alert_dialog_navigation(update_checker_env):
    env = update_checker_env

    activities = [
        {
            "file_id": "demoted_123",
            "mod_title": "Sample Mod",
            "category_name": "FILE_DEMOTED",
            "file_name": "sample.zip",
        }
    ]
    env.controller._show_activity_alert_dialog(activities)
    assert len(env.presented_dialogs) == 1
    env.presented_dialogs[0].emit("response", "view")
    env.win.navigation.switch_to_activity_feed.assert_called_once_with(
        filter_category="FILE_DEMOTED"
    )

    env.win.navigation.switch_to_activity_feed.reset_mock()
    env.presented_dialogs.clear()
    branch_activities = [
        {
            "file_id": "branch_123",
            "mod_title": "Sample Mod",
            "category_name": "NEW_MAIN_BRANCH",
            "file_name": "branch.zip",
        }
    ]
    env.controller._show_activity_alert_dialog(branch_activities)
    assert len(env.presented_dialogs) == 1
    env.presented_dialogs[0].emit("response", "view")
    env.win.navigation.switch_to_activity_feed.assert_called_once_with(
        filter_category="NEW_MAIN_BRANCH"
    )


def test_check_for_updates_auto_filter_updates_preference(update_checker_env):
    env = update_checker_env
    env.cfg.auto_filter_updates_on_check = True

    # 1. Manual middle island button with updates > 0 and setting enabled: applies filter
    env.win.manager.get_local_mods.return_value = [{"is_outdated": True}]
    env.controller.check_for_updates_async(is_scheduled=False, is_manual_button=True)
    env.win.filter_panel.apply_updates_available_filter.assert_called_once()

    # 2. RMB / scheduled check (is_manual_button=False): does NOT apply filter
    env.win.reset_mock()
    env.controller.check_for_updates_async(is_scheduled=False, is_manual_button=False)
    env.win.filter_panel.apply_updates_available_filter.assert_not_called()

    # 3. Setting disabled: does NOT apply filter
    env.win.reset_mock()
    env.cfg.auto_filter_updates_on_check = False
    env.controller.check_for_updates_async(is_scheduled=False, is_manual_button=True)
    env.win.filter_panel.apply_updates_available_filter.assert_not_called()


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
    check_kind, failed, batch_progress, update_checker_env, queued_background
) -> None:
    env = update_checker_env
    env.cfg.active_game_id = "game_alpha"
    env.cfg.auto_filter_updates_on_check = True
    queue = queued_background(update_checker)

    item = ModItem(mod_uid="uid-1", source="nexus", provider_mod_id="1", title="Alpha Mod")
    win = _create_mock_window(mod_item=item)
    win._subscriptions_cleaned = False
    win.spinner = Gtk.Spinner()
    win.begin_busy.side_effect = win.spinner.start
    win.end_busy.side_effect = win.spinner.stop
    win.start_batch_task.side_effect = batch_progress.start_task
    win.remove_batch_task.side_effect = batch_progress.remove_task
    controller = UpdateCheckController(window=win)

    progress_callbacks: list = []

    def _fake_parse(game_name, *, progress_callback=None, **_kwargs):
        if progress_callback:
            progress_callbacks.append(progress_callback)
        return {}

    env.parse_and_fetch_mods.side_effect = _fake_parse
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

    with patch.object(controller, "_apply_mods_snapshot") as apply_snapshot:
        if check_kind == "single_mod":
            controller.on_check_update_mod(None, GLib.Variant.new_string(item.mod_uid))
        else:
            controller.check_for_updates_async(
                is_scheduled=check_kind == "scheduled", is_manual_button=check_kind == "manual"
            )
        win.show_toast.reset_mock()
        wait_until(batch_progress.get_reveal_child)
        assert not win.spinner.get_spinning()

        job = queue.jobs.pop()
        result = job.task()

        # Switch active game before completion and progress callbacks fire
        env.cfg.active_game_id = "game_beta"

        assert progress_callbacks
        progress_callbacks[0](1, 2, "Alpha Mod")
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        win.update_batch_task.assert_not_called()

        if failed:
            job.on_error(RuntimeError("late stale error"))
        else:
            job.on_success(result)

        win.show_toast.assert_not_called()
        assert not win.spinner.get_spinning()
        assert not batch_progress.get_reveal_child()
        win.load_mods_from_db.assert_not_called()
        win.on_fetch_error.assert_not_called()
        assert env.presented_dialogs == []
        apply_snapshot.assert_not_called()


def test_stale_update_check_keeps_new_games_progress(update_checker_env, queued_background) -> None:
    env = update_checker_env
    env.cfg.active_game_id = "game_alpha"
    queue = queued_background(update_checker)

    env.controller.check_for_updates_async()
    old_job = queue.jobs[-1]
    old_token = env.win.start_batch_task.call_args.kwargs["cancel_token"]
    env.cfg.active_game_id = "game_beta"
    env.controller.check_for_updates_async()
    new_job = queue.jobs[-1]
    assert old_token.is_set()

    old_job.on_success(({}, [], [], 0))
    env.win.end_busy.assert_not_called()
    env.win.remove_batch_task.assert_not_called()
    env.win.finish_batch_task.assert_not_called()

    new_job.on_success(({}, [], [], 0))
    env.win.end_busy.assert_not_called()
    env.win.finish_batch_task.assert_called_once()


def test_cleanup_cancels_update_worker_before_it_starts(
    update_checker_env, queued_background
) -> None:
    env = update_checker_env
    queue = queued_background(update_checker)

    env.controller.check_for_updates_async()
    token = env.win.start_batch_task.call_args.kwargs["cancel_token"]
    env.controller.cleanup()
    queue.run_next()

    assert token.is_set()
    env.win.end_busy.assert_not_called()
    env.win.manager.get_known_activity_keys.assert_not_called()
    env.win.finish_batch_task.assert_not_called()


def test_update_download_toasts_emit_only_after_enqueue_and_report_failures(
    update_checker_env, queued_background, monkeypatch
) -> None:
    """GitHub and Thunderstore update downloads toast queued only on success and report failures."""
    env = update_checker_env
    env.win._subscriptions_cleaned = False
    env.cfg.open_github_updates_in_browser = False
    env.cfg.open_thunderstore_updates_in_browser = False
    env.cfg.focus_downloads_on_start = True
    queue = queued_background(update_checker)
    mock_open_url = MagicMock()
    monkeypatch.setattr(update_checker, "open_url", mock_open_url)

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

    env.controller._open_update_urls_resolved([gh_item, ts_item], "test_game", provider_data)

    # Neither toast nor view switch may happen before background enqueue completes
    env.win.show_toast.assert_not_called()
    env.win.switch_to_downloads.assert_not_called()
    assert len(queue) == 2

    # GitHub succeeds -> emits queued toast and switches to downloads
    queue.run_next(0)
    env.win.show_toast.assert_called_once_with(
        translate("ui.controllers.update_checker.github_download_queued", name="GH Mod")
    )
    env.win.switch_to_downloads.assert_called_once()

    # Thunderstore fails -> emits error toast and opens fallback browser URL
    env.win.show_toast.reset_mock()
    env.win.switch_to_downloads.reset_mock()
    ts_job = queue.jobs.pop(0)
    ts_job.on_error(RuntimeError("rate limited"))
    env.win.show_toast.assert_called_once_with(
        translate("ui.dialogs.add_thunderstore_mod.download_failed_toast", error="rate limited")
    )
    env.win.switch_to_downloads.assert_not_called()
    mock_open_url.assert_called_once_with("https://thunderstore.io/c/test/p/ns/pkg/")


@pytest.mark.parametrize("provider", ["github", "thunderstore", "nexus"])
def test_update_download_failure_after_window_close_skips_browser(
    provider, update_checker_env, queued_background, monkeypatch
) -> None:
    env = update_checker_env
    env.cfg.open_github_updates_in_browser = False
    env.cfg.open_thunderstore_updates_in_browser = False
    env.cfg.open_nexus_updates_in_browser = False
    queue = queued_background(update_checker)
    open_url = MagicMock()
    monkeypatch.setattr(update_checker, "open_url", open_url)

    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source=provider,
        provider_mod_id="17",
        update_file_id="42",
    )

    env.controller._open_update_urls_resolved(
        [item], "test_game", {item.mod_uid: {"url": "https://example.test/mod", "files": []}}
    )
    assert len(queue) == 1
    job = queue.jobs.pop()

    env.win._subscriptions_cleaned = True
    job.on_error(RuntimeError("download failed"))

    open_url.assert_not_called()
    env.win.show_toast.assert_not_called()


pytestmark = pytest.mark.usefixtures("test_plugin")
