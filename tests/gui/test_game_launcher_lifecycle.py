"""Game launch callback ownership without launching games."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.gui.controllers.game_launcher import GameLauncher


def test_multiple_game_launches_keep_lifetimes_and_close_suppresses_callbacks(monkeypatch):
    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    controller = GameLauncher(window)
    callbacks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.run_in_background",
        lambda *args: callbacks.append(args),
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.get_active_game_id", lambda: "test_game"
    )
    controller._do_launch_game("test_game")
    callbacks[0][0]()
    first = window.manager.launch_game.call_args.kwargs["cancel_event"]
    controller._do_launch_game("other_game")
    callbacks[1][0]()
    assert not first.is_set()
    result = SimpleNamespace(target=SimpleNamespace(name="Test target"))
    callbacks[0][1](result)
    window.show_toast.assert_not_called()
    callbacks[1][1](result)
    window.show_toast.assert_called_once()
    controller.close()
    window.manager.launcher_service.close.assert_called_once()
    window.show_toast.reset_mock()
    callbacks[1][1](result)
    callbacks[1][2](RuntimeError("late failure"))
    window.show_toast.assert_not_called()


def test_switching_game_rejects_stale_launch_feedback(monkeypatch: pytest.MonkeyPatch):
    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    controller = GameLauncher(window)
    callbacks = []
    active = ["test_game"]
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.run_in_background",
        lambda *args: callbacks.append(args),
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.get_active_game_id", lambda: active[0]
    )
    controller._do_launch_game("test_game")
    active[0] = "other_game"
    callbacks[0][1](SimpleNamespace(target=SimpleNamespace(name="Test target")))
    callbacks[0][2](RuntimeError("stale failure"))
    window.show_toast.assert_not_called()
    controller.close()


def test_prelaunch_warning_dialogs_default_and_close_to_cancel(monkeypatch: pytest.MonkeyPatch):
    from gi.repository import Adw

    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    controller = GameLauncher(window)
    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: shown_alerts.append(dlg)
    )
    launch_calls: list[str] = []
    monkeypatch.setattr(
        controller,
        "_do_launch_game",
        lambda target_game, target_id=None: launch_calls.append(target_game),
    )

    missing_eval = SimpleNamespace(rule=SimpleNamespace(name="Script Hook", target_dll="hook.dll"))
    controller._prompt_missing_overrides_before_launch("test_game", [missing_eval], MagicMock())
    controller._prompt_unmanaged_dlls_before_launch("test_game", ["native.dll"])

    assert len(shown_alerts) == 2
    for alert in shown_alerts:
        assert alert.get_default_response() == "cancel"
        assert alert.get_close_response() == "cancel"
        assert alert.get_response_appearance("proceed") == Adw.ResponseAppearance.DESTRUCTIVE
        alert.emit("response", "cancel")

    assert launch_calls == []
    controller.close()


def test_verify_non_active_game_target_runs_without_mutating_active_ui(
    monkeypatch: pytest.MonkeyPatch,
):
    from gi.repository import GLib

    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    controller = GameLauncher(window)
    callbacks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.run_in_background",
        lambda *args: callbacks.append(args),
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.get_active_game_id", lambda: "game_a"
    )
    report = SimpleNamespace(
        issues_by_mod={"mod-1": ["missing"]},
        healthy_count=1,
        total_enabled=2,
        has_issues=True,
    )
    window.manager.verify_game_deployment.return_value = report

    controller.on_verify_game_target(None, GLib.Variant.new_string("game_b"))
    assert len(callbacks) == 1
    task, on_success, _ = callbacks.pop()
    result = task()
    window.manager.verify_game_deployment.assert_called_once()
    assert window.manager.verify_game_deployment.call_args.args[0] == "game_b"
    window.start_batch_task.assert_called_once_with(
        "verification",
        "Verifying deployments...",
        0,
        cancel_token=window.manager.verify_game_deployment.call_args.kwargs["cancel_token"],
    )

    on_success(result)
    window.finish_batch_task.assert_called_once_with("verification", "Verified: 1/2 healthy")
    window.begin_busy.assert_not_called()
    window.end_busy.assert_not_called()
    # Active game's list_store and deployment_health_pane must NOT be mutated for non-active game_b
    window.list_store.get_n_items.assert_not_called()
    window.deployment_health_pane.run_scan.assert_not_called()
    window.stack.set_visible_child_name.assert_not_called()

    # After close, verify and scan targets are no-ops
    controller.close()
    controller.on_verify_game_target(None, GLib.Variant.new_string("game_b"))
    controller.on_scan_game_target(None, GLib.Variant.new_string("game_b"))
    assert callbacks == []


def test_on_select_launch_target_offloads_save_and_rolls_back_on_error(
    monkeypatch: pytest.MonkeyPatch,
):
    from gi.repository import GLib

    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    controller = GameLauncher(window)
    callbacks = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.run_in_background",
        lambda *args: callbacks.append(args),
    )

    plugin = SimpleNamespace(
        active_launch_target="default",
        get_effective_launch_targets=lambda: [SimpleNamespace(id="custom", name="Custom Target")],
    )
    save_plugin = MagicMock()
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.plugin_registry.find_plugin",
        lambda _gid: plugin,
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.game_launcher.plugin_registry.save_plugin",
        save_plugin,
    )

    controller.on_select_launch_target(None, GLib.Variant("(ss)", ("test_game", "custom")))
    # Must not save synchronously on main thread
    save_plugin.assert_not_called()
    assert len(callbacks) == 1

    task, on_success, on_error = callbacks.pop()
    task()
    save_plugin.assert_called_once_with(plugin)
    on_success(None)
    window._rebuild_launch_target_menu.assert_called_once_with("test_game")
    window.show_toast.assert_called_once()

    # Error path rolls back active_launch_target
    window._rebuild_launch_target_menu.reset_mock()
    save_plugin.side_effect = OSError("read-only filesystem")
    controller.on_select_launch_target(None, GLib.Variant("(ss)", ("test_game", "other")))
    task, _, on_error = callbacks.pop()
    with pytest.raises(OSError):
        task()
    on_error(OSError("read-only filesystem"))
    assert plugin.active_launch_target == "custom"
    window._rebuild_launch_target_menu.assert_called_once_with("test_game")
    controller.close()


def test_on_game_preferences_target_opens_game_config_view():
    from gi.repository import GLib

    window = MagicMock()
    window.begin_busy.side_effect = window.spinner.start
    window.end_busy.side_effect = window.spinner.stop
    window.stack.get_visible_child_name.return_value = "list"
    controller = GameLauncher(window)

    controller.on_game_preferences_target(None, GLib.Variant.new_string("test_game"))
    window.stack.set_visible_child_name.assert_called_once_with("game_switcher")
    window.game_switcher_pane.open_game_config.assert_called_once_with(
        "test_game",
        return_to_view="list",
    )
    controller.close()
