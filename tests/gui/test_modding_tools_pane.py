"""Game-owned tool loading, navigation, registration and failure behavior."""

import json
import threading
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from gi.repository import Adw, GLib, Gtk

from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModStatus, ToolDeploymentStrategy, ToolRunnerType
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader
from dunamodmanager.gui.library_pane.tools_section import ToolsSection
from dunamodmanager.gui.views.modding_tools_pane import ModdingToolsPane
from tests.async_helpers import wait_until, widget_markup_label


class Deferred:
    """Separate dispatch, worker execution and main-loop delivery deterministically."""

    def __init__(self):
        self.jobs = []

    def __call__(self, task, on_success=None, on_error=None):
        self.jobs.append((task, on_success, on_error))

    def finish(self, index=0):
        task, success, error = self.jobs.pop(index)
        try:
            value = task()
        except Exception as exc:
            assert error is not None
            error(exc)
        else:
            if success:
                success(value)

    def drain(self):
        while self.jobs:
            self.finish()


@pytest.fixture
def tools(tmp_path, monkeypatch, isolated_db, test_plugin):
    bundled = tmp_path / "bundled"
    directory = bundled / test_plugin.game_id
    directory.mkdir(parents=True)
    (directory / "tools.yaml").write_text(
        json.dumps(
            {
                "tools": [
                    {
                        "id": "editor",
                        "name": "Test Editor",
                        "match": {"mod_ids": ["100"]},
                        "config": {"executable_path": "bin/editor.exe"},
                    }
                ]
            }
        )
    )
    manager = ModManager(db=isolated_db)
    manager.tool_discovery_service.config_loader = ToolConfigLoader(
        bundled_dir=bundled, user_dir=tmp_path / "overlays"
    )
    monkeypatch.setattr(
        manager,
        "check_tool_system_health",
        lambda game: {"protontricks_available": True, "flatpak_steam": False},
    )
    monkeypatch.setattr(
        manager, "discover_candidate_tools_in_directory", lambda game, directory: []
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.components.tools.tool_config_view.run_in_background",
        lambda task, on_success=None, on_error=None, *, heavy=False: (
            on_success(task()) if on_success else task()
        ),
    )
    messages = []
    stack = Gtk.Stack()
    stack.add_named(Gtk.Box(), "modding_tools")
    window = SimpleNamespace(
        current_game=test_plugin.game_id, stack=stack, show_toast=messages.append
    )
    pane = ModdingToolsPane(window, manager)
    deferred = Deferred()
    monkeypatch.setattr("dunamodmanager.gui.views.modding_tools_pane.run_in_background", deferred)
    try:
        yield pane, manager, test_plugin, deferred, messages
    finally:
        pane._on_destroy(pane)
        deferred.drain()
        manager.tool_runner_service.close(terminate=True)


def test_tools_navigation_activates_callback():
    called = []
    section = ToolsSection(MagicMock(), on_open_modding_tools=lambda: called.append(True))
    section.modding_tools_row._action_cb()
    assert called == [True]


def test_load_and_form_queries_are_deferred_and_manual_scan_stays_explicit(tools, monkeypatch):
    pane, manager, plugin, queue, _ = tools
    scans = []
    monkeypatch.setattr(manager, "discover_all_staged_tools", lambda game: scans.append(game) or [])
    pane.load_tools()
    assert pane.stack.get_visible_child_name() == "pending"
    assert not pane.add_btn.get_sensitive()
    queue.finish()
    assert pane.stack.get_visible_child_name() == "content"
    assert pane.add_btn.get_sensitive()
    assert len(pane._recommended_rows) == 1
    assert scans == []
    pane.load_tools()
    assert pane.stack.get_visible_child_name() == "content"
    queue.finish()
    pane._open_add_dialog()
    assert pane.main_stack.get_visible_child_name() == "list"
    queue.finish()
    assert pane.main_stack.get_visible_child_name() == "form"
    pane._on_form_closed()
    pane._scan_installed_mods()
    assert scans == []
    queue.finish()
    assert scans == [plugin.game_id]


def test_blocked_backend_does_not_block_main_loop(tools, monkeypatch):
    from dunamodmanager.gui.utils.async_helpers import run_in_background

    pane, manager, _, _, _ = tools
    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    original = manager.get_registered_tools
    threads = []

    def blocked(game):
        threads.append(threading.get_ident())
        started.set()
        assert release.wait(5)
        return original(game)

    monkeypatch.setattr(manager, "get_registered_tools", blocked)
    monkeypatch.setattr(
        "dunamodmanager.gui.views.modding_tools_pane.run_in_background", run_in_background
    )
    original_submit = pane._submit

    def submit(channel, task, done, error=None):
        def completed(value):
            done(value)
            finished.set()

        def failed(exc):
            if error:
                error(exc)
            finished.set()

        original_submit(channel, task, completed, failed)

    monkeypatch.setattr(pane, "_submit", submit)
    pane.load_tools()
    try:
        assert started.wait(5)
        progressed = []
        GLib.idle_add(lambda: progressed.append(True) and False)
        wait_until(lambda: bool(progressed))
        wait_until(lambda: pane.stack.get_visible_child_name() == "loading")
        assert all(thread != main_thread for thread in threads)
    finally:
        release.set()
    wait_until(finished.is_set)
    assert pane.stack.get_visible_child_name() == "content"


def test_errors_are_visible_and_retry_recovers(tools, monkeypatch):
    pane, manager, _, queue, _ = tools
    original = manager.get_registered_tools

    def denied(game):
        raise PermissionError("library unavailable")

    monkeypatch.setattr(manager, "get_registered_tools", denied)
    pane.load_tools()
    queue.finish()
    assert pane.stack.get_visible_child_name() == "error"
    assert pane.feedback_banner.get_revealed()
    monkeypatch.setattr(manager, "get_registered_tools", original)
    pane.load_tools()
    queue.finish()
    assert pane.stack.get_visible_child_name() == "content"
    assert not pane.feedback_banner.get_revealed()
    monkeypatch.setattr(manager, "discover_all_staged_tools", denied)
    pane._scan_installed_mods()
    queue.finish()
    assert pane.feedback_banner.get_revealed()
    assert pane.scan_btn.get_sensitive()


@pytest.mark.parametrize("hidden", [False, True])
def test_old_game_load_scan_and_form_cannot_publish_after_game_change(tools, monkeypatch, hidden):
    pane, manager, plugin, queue, _ = tools
    dispatched = []
    candidate = Tool("old", plugin.game_id, "Old Tool", "/tmp/editor")
    monkeypatch.setattr(
        manager, "discover_all_staged_tools", lambda game: dispatched.append(game) or [candidate]
    )
    pane._scan_installed_mods()
    pane._open_add_dialog()
    pane.load_tools()
    pane.on_game_changed("other_game", reload=not hidden)
    queue.drain()
    assert dispatched == [plugin.game_id]
    assert pane.current_game == "other_game"
    assert not pane._discovered_rows
    assert pane.main_stack.get_visible_child_name() == "list"
    if hidden:
        assert pane.stack.get_visible_child_name() == "pending"
    else:
        assert pane.stack.get_visible_child_name() != "content"


def test_destroyed_pane_ignores_queued_completions_and_errors(tools, monkeypatch):
    pane, manager, _, queue, messages = tools
    pane.load_tools()
    pane._open_add_dialog()
    pane._scan_installed_mods()
    pane._on_destroy(pane)
    state = pane.stack.get_visible_child_name()
    monkeypatch.setattr(
        manager,
        "discover_all_staged_tools",
        lambda game: (_ for _ in ()).throw(OSError("scan failed")),
    )
    queue.drain()
    assert pane.stack.get_visible_child_name() == state
    assert pane.main_stack.get_visible_child_name() == "list"
    assert messages == []
    assert pane._unsub_game is None


def test_source_aware_scan_and_repeat_registration_reconcile_rows(
    tools, monkeypatch, register_test_mod
):
    pane, manager, plugin, queue, _ = tools
    uid_a = register_test_mod(manager.db, "100")
    uid_b = register_test_mod(manager.db, "101")
    first = Tool("first", plugin.game_id, "First", "tool.exe", mod_uid=uid_a)
    second = replace(first, tool_id="second", mod_uid=uid_b, name="Second")
    manager.save_tool(first)
    monkeypatch.setattr(manager, "discover_all_staged_tools", lambda game: [first, second, second])
    pane.load_tools()
    queue.finish()
    pane._scan_installed_mods()
    queue.finish()
    assert len(pane._discovered_rows) == 1
    pane._register_candidate(second)
    pane._register_candidate(second)
    assert len(queue.jobs) == 1
    queue.drain()
    assert not pane._discovered_rows
    assert len(manager.get_registered_tools(plugin.game_id)) == 2
    pane._delete_tool(second)
    queue.drain()
    assert len(manager.get_registered_tools(plugin.game_id)) == 1
    assert len(pane._discovered_rows) == 1


def test_late_scan_cannot_reintroduce_saved_candidate(tools, monkeypatch):
    pane, manager, plugin, queue, _ = tools
    tool = Tool("standalone", plugin.game_id, "Standalone", "/tmp/editor")
    monkeypatch.setattr(manager, "discover_all_staged_tools", lambda game: [tool])
    pane._scan_installed_mods()
    pane._register_candidate(tool)
    queue.finish(1)
    queue.finish(0)
    queue.drain()
    assert manager.get_registered_tools(plugin.game_id)[0].tool_id == tool.tool_id
    assert not pane._discovered_rows


def test_save_failure_keeps_form_and_does_not_persist(tools, monkeypatch):
    pane, manager, plugin, queue, _ = tools
    tool = Tool("new", plugin.game_id, "New", "/tmp/editor")
    pane._open_edit_dialog(tool)
    queue.finish()

    def full(tool):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(manager, "save_tool", full)
    pane._on_tool_saved(tool)
    queue.finish()
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view.save_btn.get_sensitive()
    assert pane.tool_config_view.banner.get_revealed()
    assert manager.get_registered_tools(plugin.game_id) == []


def test_downloaded_and_builtin_unregistered_presets_stay_configurable(
    tools, monkeypatch, register_test_mod
):
    pane, manager, plugin, queue, _ = tools
    uid = register_test_mod(manager.db, "100")
    monkeypatch.setattr(
        manager.db,
        "get_installed_mod_summaries",
        lambda game: [
            {"mod_uid": uid, "title": "Test Editor", "provider_mod_id": "100", "source": "nexus"}
        ],
    )
    pane.load_tools()
    queue.finish()
    assert len(pane._recommended_rows) == 1
    pane._recommended_rows[0].config_btn.emit("clicked")
    queue.finish()
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view.exe_row.get_text() == "bin/editor.exe"
    pane._on_form_closed()
    binary = plugin.deployment_root / "bin/editor.exe"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"MZ" + bytes(128))
    pane.load_tools()
    queue.finish()
    assert len(pane._recommended_rows) == 1
    pane._recommended_rows[0].config_btn.emit("clicked")
    queue.finish()
    collected = pane.tool_config_view._collect_tool()
    assert collected is not None and collected.mod_uid is None
    assert collected.executable_path == str(binary)
    pane._on_tool_saved(collected)
    queue.drain()
    assert not pane._recommended_rows
    assert len(pane._registered_rows) == 1


def test_mod_actions_lifecycle_warning_offers_tool_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test candidate tools offer registration when mod has no deployable files."""
    from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin
    from dunamodmanager.gui.models import ModItem

    mock_manager: Any = MagicMock()

    class DummyWindow(LifecycleActionsMixin):
        def __init__(self) -> None:
            self.manager: Any = mock_manager
            self.window = self
            self.toasts: list[str] = []
            self.opened_tools = False

        def show_toast(self, message: str) -> None:
            self.toasts.append(message)

        def _on_open_modding_tools(self) -> None:
            self.opened_tools = True

        def reload_mod_item(self, mod_uid: str) -> None:
            pass

    win = DummyWindow()
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Tool",
        active_status=ModStatus.DISABLED,
        status="Disabled",
        active_file_name="test_tool.zip",
        files=[{"file_name": "test_tool.zip", "status": ModStatus.DISABLED}],
    )

    mock_manager.get_mod_issues.return_value = {
        "is_fomod": False,
        "nested_archives": [],
        "has_deployable_files": False,
        "unrecognized_items": [],
    }

    tool = Tool(
        tool_id="101_cat",
        game_id="testgame",
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        name="Test Tool",
        executable_path="TestTool.exe",
        runner_type=ToolRunnerType.PROTON,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
    )
    mock_manager.discover_candidate_tools_for_mod.return_value = [tool]

    captured_dialog = []
    captured_callback = []

    def mock_connect(dlg: Any, sig: str, cb: Any) -> None:
        captured_callback.append(cb)

    monkeypatch.setattr(Adw.AlertDialog, "connect", mock_connect)
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: captured_dialog.append(dlg)
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.mod_actions.lifecycle.run_in_background",
        lambda task, on_success=None, on_error=None, *, heavy=False: (
            on_success(task()) if on_success else task()
        ),
    )

    win._check_structure_and_enable("Test Game", [item])

    assert len(captured_dialog) == 1
    dlg = captured_dialog[0]
    assert "Executable Modding Tool Detected" in dlg.get_heading()
    assert "Test Tool" in dlg.get_body()
    assert dlg.get_default_response() == "cancel"
    assert dlg.get_close_response() == "cancel"

    # Simulate user clicking "register_tool"
    assert len(captured_callback) == 1
    captured_callback[0](dlg, "register_tool")

    mock_manager.save_tool.assert_called_with(tool)
    assert item.active_status == ModStatus.ACTIVE_TOOL
    assert win.opened_tools is True
    assert any("Registered" in t for t in win.toasts)


@pytest.mark.parametrize("failure", [False, True])
def test_old_save_cannot_close_or_change_replacement_form(tools, monkeypatch, failure):
    pane, manager, plugin, queue, _ = tools
    first = Tool("first", plugin.game_id, "First", "/tmp/first")
    second = replace(first, tool_id="second", name="Second", executable_path="/tmp/second")
    pane._open_edit_dialog(first)
    queue.finish()
    if failure:

        def denied(tool):
            raise PermissionError("save denied")

        monkeypatch.setattr(manager, "save_tool", denied)
    pane._on_tool_saved(first)
    assert not pane.tool_config_view.save_btn.get_sensitive()
    pane._on_form_closed()
    pane._open_edit_dialog(second)
    queue.finish(1)
    assert pane.tool_config_view.save_btn.get_sensitive()
    queue.finish(0)
    queue.drain()
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view._collect_tool().tool_id == second.tool_id
    assert not pane.tool_config_view.banner.get_revealed()
    assert pane.tool_config_view.save_btn.get_sensitive()


def test_new_game_form_is_saveable_after_previous_game_save(tools):
    pane, _, plugin, queue, _ = tools
    first = Tool("first", plugin.game_id, "First", "/tmp/first")
    pane._open_edit_dialog(first)
    queue.finish()
    pane._on_tool_saved(first)
    pane.on_game_changed("other_game", reload=False)
    pane._open_add_dialog()
    queue.finish(1)
    assert pane.tool_config_view.save_btn.get_sensitive()
    queue.finish()
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view.current_game == "other_game"


def test_reopened_registration_cannot_overlap_save_or_delete(tools):
    pane, manager, plugin, queue, _ = tools
    first = Tool("editor", plugin.game_id, "First settings", "/opt/test/first")
    newer = replace(first, name="New settings", executable_path="/opt/test/second")
    manager.save_tool(first)
    pane._open_edit_dialog(first)
    queue.finish()
    pane._on_tool_saved(first)
    pane._on_form_closed()
    pane._open_edit_dialog(first)
    queue.finish(1)
    pane.tool_config_view.name_row.set_text(newer.name)
    pane.tool_config_view.exe_row.set_text(newer.executable_path)
    pane._on_tool_saved(pane.tool_config_view._collect_tool())
    pane._delete_tool(first)
    assert len(queue.jobs) == 1
    queue.finish()
    queue.drain()
    assert manager.get_tool(plugin.game_id, first.tool_id).executable_path == first.executable_path
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view.save_btn.get_sensitive()

    pane._on_tool_saved(pane.tool_config_view._collect_tool())
    queue.drain()
    saved = manager.get_tool(plugin.game_id, first.tool_id)
    assert saved.name == newer.name
    assert saved.executable_path == newer.executable_path


@pytest.mark.parametrize("failure", [False, True])
def test_navigation_keeps_mutation_exclusion_until_stale_completion(tools, monkeypatch, failure):
    pane, manager, plugin, queue, _ = tools
    first = Tool("editor", plugin.game_id, "First settings", "/opt/test/first")
    newer = replace(first, name="New settings", executable_path="/opt/test/second")
    manager.save_tool(first)
    save = manager.save_tool
    if failure:

        def denied(tool):
            raise PermissionError("save denied")

        monkeypatch.setattr(manager, "save_tool", denied)
    pane._on_tool_saved(first)
    pane.on_game_changed("other_game", reload=False)
    pane.on_game_changed(plugin.game_id, reload=False)
    pane._on_tool_saved(newer)
    pane._delete_tool(first)
    assert len(queue.jobs) == 1
    queue.finish()
    assert manager.get_tool(plugin.game_id, first.tool_id).name == first.name

    monkeypatch.setattr(manager, "save_tool", save)
    pane._on_tool_saved(newer)
    queue.drain()
    assert manager.get_tool(plugin.game_id, first.tool_id).executable_path == newer.executable_path


def test_pending_delete_prevents_save_from_resurrecting_registration(tools):
    pane, manager, plugin, queue, _ = tools
    first = Tool("editor", plugin.game_id, "Saved settings", "/opt/test/editor")
    manager.save_tool(first)
    pane._delete_tool(first)
    pane._on_tool_saved(replace(first, executable_path="/opt/test/replacement"))
    assert len(queue.jobs) == 1
    queue.drain()
    assert manager.get_tool(plugin.game_id, first.tool_id) is None


def test_reload_cannot_replace_newer_scan_results(tools, monkeypatch):
    pane, manager, plugin, queue, _ = tools
    tool = Tool("scanned", plugin.game_id, "Scanned", "/tmp/scanned")
    monkeypatch.setattr(manager, "discover_all_staged_tools", lambda game: [tool])
    pane._scan_installed_mods()
    pane.load_tools()
    queue.finish(0)
    assert len(pane._discovered_rows) == 1
    queue.finish(0)
    assert len(pane._discovered_rows) == 1
    pane._register_candidate(tool)
    queue.drain()
    assert not pane._discovered_rows


def test_repeated_launch_retains_observer_until_failure(tools, monkeypatch):
    from pathlib import Path

    from dunamodmanager.core.events import ToolProcessChanged, event_bus
    from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState

    pane, manager, plugin, queue, _ = tools
    tool = Tool("run", plugin.game_id, "Run", "/tmp/run")
    manager.save_tool(tool)
    pane.load_tools()
    queue.finish()
    row = pane._registered_rows[0]
    state = ProcessSnapshot("run", ProcessState.RUNNING, Path("/tmp/log"), pid=321)
    monkeypatch.setattr(
        "dunamodmanager.gui.components.tools.tool_operations.run_in_background", queue
    )
    monkeypatch.setattr(manager, "launch_tool", lambda game, tool_id: SimpleNamespace(pid=321))
    monkeypatch.setattr(
        manager.tool_runner_service, "get_process_state", lambda game, tool_id: state
    )
    pane._launch_tool(tool)
    pane._launch_tool(tool)
    assert len(queue.jobs) == 1
    assert not row.launch_btn.get_sensitive()
    queue.finish()
    event_bus.publish(
        ToolProcessChanged(
            plugin.game_id,
            tool.tool_id,
            replace(state, state=ProcessState.FAILED, returncode=17, error="tool exited 17"),
        )
    )
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)
    assert row.launch_btn.get_sensitive()
    assert "tool exited 17" in pane.feedback_banner.get_title()
    pane.on_game_changed("other_game", reload=False)
    previous = pane.feedback_banner.get_title()
    event_bus.publish(
        ToolProcessChanged(
            plugin.game_id, tool.tool_id, replace(state, state=ProcessState.EXITED, returncode=0)
        )
    )
    while context.pending():
        context.iteration(False)
    assert pane.feedback_banner.get_title() == previous


def test_tool_delete_button_requires_confirmation_dialog(tools, monkeypatch):
    pane, manager, plugin, queue, _ = tools
    tool = Tool("confirm_del", plugin.game_id, "Confirm Tool", "/tmp/confirm_tool")
    manager.save_tool(tool)
    pane.load_tools()
    queue.finish()

    assert len(pane._registered_rows) == 1
    row = pane._registered_rows[0]

    shown_alerts: list[Adw.AlertDialog] = []
    monkeypatch.setattr(
        Adw.AlertDialog, "present", lambda dlg, _parent=None: shown_alerts.append(dlg)
    )

    row.del_btn.emit("clicked")
    assert len(shown_alerts) == 1
    alert = shown_alerts[0]
    assert alert.get_default_response() == "cancel"
    assert alert.get_close_response() == "cancel"
    assert alert.get_response_appearance("delete") == Adw.ResponseAppearance.DESTRUCTIVE
    assert "Confirm Tool" in alert.get_body()

    # Cancelling preserves tool registration
    alert.emit("response", "cancel")
    assert len(queue.jobs) == 0
    assert manager.get_tool(plugin.game_id, tool.tool_id) is not None

    # Confirming deletes tool registration
    row.del_btn.emit("clicked")
    assert len(shown_alerts) == 2
    shown_alerts[1].emit("response", "delete")
    queue.drain()
    assert manager.get_tool(plugin.game_id, tool.tool_id) is None


def test_load_error_escapes_markup(tools, monkeypatch):
    pane, _manager, _plugin, dispatcher, _messages = tools
    monkeypatch.setattr(
        pane.manager, "get_registered_tools", lambda *_: (_ for _ in ()).throw(ValueError("<>&"))
    )
    pane.load_tools()
    dispatcher.drain()
    assert pane.stack.get_visible_child_name() == "error"
    assert any(
        "&lt;&gt;&amp;" in (label.get_label() or "") for label in _iter_labels(pane.error_status)
    )


def test_view_tool_log_uses_tool_game_id(tools, tmp_path, monkeypatch):
    pane, _manager, _plugin, dispatcher, _messages = tools
    requested: list[tuple[str, str]] = []
    log_file = tmp_path / "tool_specific.log"
    log_file.write_text("ok", encoding="utf-8")

    def fake_get_log_path(game_id: str, tool_id: str):
        requested.append((game_id, tool_id))
        return log_file

    opened: list[str] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.views.modding_tools_pane.ToolRunnerService.get_tool_log_path",
        fake_get_log_path,
    )
    monkeypatch.setattr("dunamodmanager.gui.views.modding_tools_pane.open_path", opened.append)

    pane.current_game = "different_game"
    tool = Tool(
        tool_id="editor",
        game_id="tool_owner_game",
        name="Editor",
        executable_path=str(tmp_path / "editor"),
        runner_type=ToolRunnerType.NATIVE,
    )
    pane._view_tool_log(tool)
    dispatcher.drain()

    assert requested == [("tool_owner_game", "editor")]
    assert opened == [str(log_file)]


def test_language_refresh_supersedes_pending_load_without_discarding_form(tools):
    pane, _, _, queue, _ = tools
    pane.load_tools()
    queue.finish()
    pane._open_add_dialog()
    queue.finish()
    pane.tool_config_view.name_row.set_text("Uncommitted")
    pane.load_tools()
    _, _, late_failure = queue.jobs.pop()
    pane.refresh_language()
    queue.finish()
    late_failure(OSError("obsolete"))
    assert pane.stack.get_visible_child_name() == "content"
    assert pane.main_stack.get_visible_child_name() == "form"
    assert pane.tool_config_view.name_row.get_text() == "Uncommitted"


def _iter_labels(widget: Gtk.Widget) -> list[Gtk.Label]:
    labels: list[Gtk.Label] = []
    stack = [widget]
    while stack:
        current = stack.pop()
        if isinstance(current, Gtk.Label):
            labels.append(current)
        child = current.get_first_child()
        while child is not None:
            stack.append(child)
            child = child.get_next_sibling()
    return labels


def test_tool_config_refresh_language_escapes_group_titles(tools):
    pane, _, _, _, _ = tools
    view = pane.tool_config_view
    view.refresh_language()
    title = widget_markup_label(view.group_exec, "title")
    assert "Execution" in title
    assert "Deployment" in title
    assert "&amp;" in title
    rendered_texts = [label.get_text() for label in _iter_labels(view.group_exec)]
    assert any("Execution & Deployment" in text for text in rendered_texts)
    assert view.group_identity.get_title()
    assert view.group_runtime.get_title()
    for row in (
        view.name_row,
        view.exe_row,
        view.working_dir_row,
        view.args_row,
        view.pre_launch_row,
        view.post_launch_row,
        view.standalone_folder_row,
    ):
        assert not row.get_use_markup()


def test_save_and_delete_do_not_refresh_tool_config_language(tools, monkeypatch):
    pane, _, plugin, queue, _ = tools
    refresh_calls: list[bool] = []
    monkeypatch.setattr(
        pane.tool_config_view,
        "refresh_language",
        lambda: refresh_calls.append(True),
    )
    tool = Tool("sample_tool", plugin.game_id, "Sample Tool", "/tmp/sample_tool")
    pane._on_tool_saved(tool)
    queue.drain()
    assert refresh_calls == []
    pane._delete_tool(tool)
    queue.drain()
    assert refresh_calls == []


def test_load_error_renders_single_escaped_description_and_plain_banner(tools, monkeypatch):
    pane, manager, _, queue, _ = tools
    message = "a & b < c"
    monkeypatch.setattr(
        manager,
        "get_registered_tools",
        lambda *_: (_ for _ in ()).throw(ValueError(message)),
    )
    pane.load_tools()
    queue.drain()
    assert pane.stack.get_visible_child_name() == "error"
    description = widget_markup_label(pane.error_status, "description")
    assert description == "a &amp; b &lt; c"
    assert "&amp;amp;" not in description
    assert "&amp;lt;" not in description
    rendered_texts = [label.get_text() for label in _iter_labels(pane.error_status)]
    assert any(message in text for text in rendered_texts)
    assert message in pane.feedback_banner.get_title()
