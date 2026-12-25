"""Tool editing, discovery ownership, and unsaved process feedback behavior."""

import threading
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.events import ToolProcessChanged, event_bus
from dunamodmanager.core.i18n import translate
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import (
    ModSourceType,
    ModStatus,
    ToolDeploymentStrategy,
    ToolRunnerType,
)
from dunamodmanager.core.models.process_execution import ProcessSnapshot, ProcessState
from dunamodmanager.core.models.tool import Tool
from dunamodmanager.core.services.tool_runner_service import ToolRunnerService
from dunamodmanager.gui import symbolic_icons as icons
from dunamodmanager.gui.components.tools.tool_config_dialog import ToolConfigDialog
from dunamodmanager.gui.components.tools.tool_config_view import ToolConfigView
from dunamodmanager.gui.utils.mod_display import mod_source_label
from tests.async_helpers import find_widgets, wait_until


class QueuedTasks:
    def __init__(self):
        self.tasks = []

    def __call__(self, task, on_success=None, on_error=None):
        self.tasks.append((task, on_success, on_error))

    def complete(self, index=0):
        task, success, failure = self.tasks.pop(index)
        try:
            result = task()
        except Exception as exc:
            assert failure is not None
            failure(exc)
        else:
            if success:
                success(result)


@pytest.fixture
def queued(monkeypatch):
    queue = QueuedTasks()
    monkeypatch.setattr(
        "dunamodmanager.gui.components.tools.tool_config_view.run_in_background", queue
    )
    monkeypatch.setattr(
        "dunamodmanager.gui.components.tools.tool_operations.run_in_background", queue
    )
    return queue


@pytest.fixture
def tool():
    return Tool(
        "test_tool",
        "test_game",
        "Saved Tool",
        "/opt/test/editor",
        description="Preserved details",
        icon_name="test-icon",
        working_dir="/opt/test/custom",
        command_args="wrapper %exe% --saved",
        runner_type=ToolRunnerType.CUSTOM,
        deployment_strategy=ToolDeploymentStrategy.GAME_DIRECTORY,
        is_pre_launch=True,
        is_post_launch=True,
        auto_register=True,
        created_timestamp=1234,
        updated_timestamp=2345,
    )


def drain_main_loop():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def test_edit_scan_preserves_execution_settings_until_candidate_selected(queued, tool):
    alternative = replace(
        tool,
        tool_id="candidate",
        working_dir="/opt/test/default",
        command_args="--default",
        runner_type=ToolRunnerType.NATIVE,
        deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        is_pre_launch=False,
        is_post_launch=False,
    )
    manager = SimpleNamespace(
        discover_candidate_tools_in_directory=lambda game, path: [alternative]
    )
    saved = []
    view = ToolConfigView(manager, on_save_cb=saved.append)
    try:
        view.setup_edit_tool(tool, [])
        assert view._collect_tool() == tool
        queued.complete()
        view.name_row.set_text("Renamed Tool")
        view._on_save()
        assert asdict(saved[-1]) == asdict(replace(tool, name="Renamed Tool"))
        view.detected_binary_combo.set_selected(0)
        changed = view._collect_tool()
        assert changed.working_dir == alternative.working_dir
        assert changed.command_args == alternative.command_args
        assert changed.runner_type == ToolRunnerType.NATIVE
        assert changed.deployment_strategy == ToolDeploymentStrategy.ISOLATED
        assert not changed.is_pre_launch and not changed.is_post_launch
        assert changed.description == tool.description
        assert changed.created_timestamp == tool.created_timestamp
    finally:
        view.dispose()


def test_edit_tool_picker_keeps_prefill_closed_and_selects_overflow_by_keyboard(queued, tool):
    mods = [
        {
            "mod_uid": f"00000000-0000-0000-0000-{i:012d}",
            "title": f"Library Example {i // 2 if i < 2 else i}",
            "provider_mod_id": str(i) if i != 1 else "test/repository",
            "status": ModStatus.ENABLED if i == 0 else ModStatus.DOWNLOADED,
            "source": ModSourceType.GITHUB if i == 1 else ModSourceType.NEXUS,
        }
        for i in range(6)
    ]
    view = ToolConfigView(
        SimpleNamespace(discover_candidate_tools_for_mod=lambda *_: []),
    )
    picker = view.mod_picker_row
    layout = Gtk.Fixed()
    layout.put(view, 0, 0)
    view.set_size_request(680, 700)
    window = Gtk.Window(child=layout, default_width=680, default_height=700)
    searches = []
    picker.search_entry.connect("search-changed", lambda entry: searches.append(entry.get_text()))
    try:
        view.setup_edit_tool(
            replace(tool, mod_uid=mods[-2]["mod_uid"], executable_path="editor"), mods
        )
        queued.complete()
        Gtk.Widget.set_visible(window, True)
        wait_until(lambda: mods[-2]["title"] in searches)
        assert not picker.scrolled.get_visible()

        picker.search_entry.set_text("no matching mod")
        wait_until(lambda: "no matching mod" in searches)
        assert not picker.scrolled.get_visible()

        picker.search_entry.set_text("Library Example 2")
        wait_until(lambda: picker.scrolled.get_visible())
        adjustment = picker.scrolled.get_vadjustment()
        wait_until(lambda: adjustment.get_upper() == adjustment.get_page_size() > 0)
        single_page = adjustment.get_page_size()
        assert not picker.suggestions_list.get_row_at_index(0).get_subtitle()

        picker.search_entry.set_text("Library")
        wait_until(lambda: adjustment.get_upper() > adjustment.get_page_size() > single_page)
        rows = [picker.suggestions_list.get_row_at_index(i) for i in range(len(mods))]
        last_height = rows[-1].measure(Gtk.Orientation.VERTICAL, rows[-1].get_width()).natural
        assert adjustment.get_upper() - adjustment.get_page_size() == pytest.approx(last_height)
        assert rows[0].get_subtitle() == mod_source_label(ModSourceType.NEXUS)
        assert rows[1].get_subtitle() == mod_source_label(ModSourceType.GITHUB)
        status_icon = next(
            image for image in find_widgets(rows[0], Gtk.Image) if image.get_tooltip_text()
        )
        assert status_icon.get_icon_name() == icons.ENABLED
        assert status_icon.get_tooltip_text() == translate(
            "ui.common.status_tooltip", status=translate("ui.common.mod_status.enabled")
        )

        # Constrain the form directly so backend window sizing cannot skip a breakpoint.
        view.set_size_request(680, 490)
        wait_until(lambda: adjustment.get_upper() - adjustment.get_page_size() > last_height)
        hidden_height = sum(
            row.measure(Gtk.Orientation.VERTICAL, row.get_width()).natural for row in rows[3:]
        )
        assert adjustment.get_upper() - adjustment.get_page_size() == pytest.approx(hidden_height)

        picker.search_entry.grab_focus()
        assert any(
            controller.emit("key-pressed", Gdk.KEY_Down, 0, Gdk.ModifierType(0))
            for controller in picker.search_entry.observe_controllers()
            if isinstance(controller, Gtk.EventControllerKey)
        )
        assert window.get_focus() == rows[0]
        picker.suggestions_list.emit("move-cursor", Gtk.MovementStep.BUFFER_ENDS, 1, False, False)
        wait_until(lambda: adjustment.get_value() > 0)
        searches.clear()
        picker.suggestions_list.emit("activate-cursor-row")
        wait_until(lambda: mods[-1]["title"] in searches)
        assert view._collect_tool().mod_uid == mods[-1]["mod_uid"]
        assert picker.search_entry.get_text() == mods[-1]["title"]
        assert not picker.scrolled.get_visible()
    finally:
        window.destroy()
        view.dispose()


@pytest.mark.parametrize("invalidate", ["source", "game", "destroy"])
def test_delayed_scan_cannot_apply_to_replaced_form(queued, tool, invalidate):
    calls = []

    def discover(game, directory):
        calls.append((game, directory))
        return [replace(tool, executable_path="/opt/test/obsolete")]

    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_in_directory=discover))
    try:
        view.setup_edit_tool(tool, [])
        if invalidate == "source":
            view.source_combo.set_selected(0)
        elif invalidate == "game":
            view.setup_new_tool("other_game", [])
        else:
            view.dispose()
        path = view.exe_row.get_text()
        feedback = view.banner.get_title()
        queued.complete()
        assert calls == [(tool.game_id, "/opt/test")]
        assert view.exe_row.get_text() == path
        assert view.banner.get_title() == feedback
        assert not view.detected_binary_combo.get_visible()
    finally:
        view.dispose()


def test_scan_error_keeps_saved_fields_and_allows_manual_edit(queued, tool):
    def discover(game, directory):
        raise PermissionError("test scan denied")

    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_in_directory=discover))
    try:
        view.setup_edit_tool(tool, [])
        queued.complete()
        assert view.banner.get_revealed()
        assert "test scan denied" in view.banner.get_title()
        assert view._collect_tool() == tool
        view.exe_row.set_text("/opt/test/manual")
        assert view._collect_tool().executable_path == "/opt/test/manual"
    finally:
        view.dispose()


def test_mod_scan_keeps_captured_source_and_ignores_earlier_completion(queued):
    calls = []

    def discover(game, mod_uid, mod_title):
        calls.append((game, mod_uid, mod_title))
        return [Tool(mod_title, game, mod_title, f"{mod_title}.exe", mod_uid=mod_uid)]

    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_for_mod=discover))
    first = {"mod_uid": "00000000-0000-0000-0000-000000000001", "title": "First"}
    second = {"mod_uid": "00000000-0000-0000-0000-000000000002", "title": "Second"}
    try:
        view.setup_new_tool("test_game", [first, second])
        view._on_mod_selected(first)
        view._on_mod_selected(second)
        queued.complete(1)
        view.detected_binary_combo.set_selected(0)
        assert view._collect_tool().executable_path == "Second.exe"
        queued.complete()
        collected = view._collect_tool()
        assert collected.mod_uid == second["mod_uid"]
        assert collected.executable_path == "Second.exe"
        assert calls == [
            ("test_game", second["mod_uid"], "Second"),
            ("test_game", first["mod_uid"], "First"),
        ]
    finally:
        view.dispose()


def test_scan_backend_block_does_not_stop_main_loop(tool):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    worker_threads = []

    def discover(game, directory):
        worker_threads.append(threading.current_thread())
        entered.set()
        try:
            assert release.wait(5)
            return [tool]
        finally:
            finished.set()

    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_in_directory=discover))
    try:
        view.setup_edit_tool(tool, [])
        assert entered.wait(5)
        progressed = []

        def idle():
            progressed.append(True)
            return False

        GLib.idle_add(idle)
        wait_until(lambda: bool(progressed))
        assert not release.is_set()
        assert worker_threads[0] is not threading.main_thread()
        release.set()
        assert finished.wait(5)
        wait_until(lambda: view.detected_binary_combo.get_visible())
        assert view._collect_tool() == tool
    finally:
        release.set()
        finished.wait(5)
        view.dispose()
        drain_main_loop()


def test_unsaved_launch_uses_real_facade_and_reports_nonzero_exit(
    tmp_path, test_plugin, monkeypatch
):
    script = tmp_path / "temporary tool.sh"
    script.write_text("#!/bin/sh\nprintf 'failure evidence'\nexit 17\n")
    script.chmod(0o755)
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    manager = ModManager(db=DatabaseManager(tmp_path / "library.sqlite"))
    view = ToolConfigView(manager)
    states = []
    unsubscribe = event_bus.subscribe(
        ToolProcessChanged, lambda event: states.append(event.snapshot)
    )
    try:
        view.setup_new_tool(test_plugin.game_id, [])
        view.source_combo.set_selected(1)
        view.name_row.set_text("Unsaved Native Tool")
        view.exe_row.set_text(str(script))
        view.runner_combo.set_selected(1)
        tool = view._collect_tool()
        assert manager.get_registered_tools(test_plugin.game_id) == []
        view._on_test_launch()
        assert not view.test_btn.get_sensitive()
        wait_until(lambda: view.test_btn.get_sensitive())
        result = manager.tool_runner_service.wait_for_tool(test_plugin.game_id, tool.tool_id, 5)
        assert result.state == ProcessState.FAILED and result.returncode == 17
        assert [state.state for state in states] == [
            ProcessState.DISPATCHED,
            ProcessState.RUNNING,
            ProcessState.FAILED,
        ]
        assert view.banner.get_revealed()
        assert "17" in view.banner.get_title()
        assert "failure evidence" in result.log_path.read_text()
        assert manager.get_registered_tools(test_plugin.game_id) == []
    finally:
        view.dispose()
        unsubscribe()
        manager.tool_runner_service.close(terminate=True)
        manager.close()
        manager.db.close()
        drain_main_loop()


@pytest.mark.parametrize("lifetime", ["game", "destroy"])
def test_late_launch_callback_cannot_modify_replaced_form(queued, tool, lifetime):
    state = ProcessSnapshot("test-process", ProcessState.RUNNING, Path("/tmp/test-log"), pid=123)
    manager = SimpleNamespace(
        launch_tool=lambda game, tool_id, *, tool_override: SimpleNamespace(pid=123),
        tool_runner_service=SimpleNamespace(get_process_state=lambda game, tool_id: state),
        discover_candidate_tools_in_directory=lambda game, directory: [],
    )
    view = ToolConfigView(manager)
    try:
        view.setup_edit_tool(tool, [])
        queued.complete()
        view._on_test_launch()
        if lifetime == "game":
            view.setup_new_tool("other_game", [])
        else:
            view.dispose()
        old_feedback = view.banner.get_title()
        queued.complete()
        event_bus.publish(
            ToolProcessChanged(
                tool.game_id,
                tool.tool_id,
                replace(state, state=ProcessState.FAILED, error="old failure"),
            )
        )
        drain_main_loop()
        assert view.banner.get_title() == old_feedback
        assert view.test_btn.get_sensitive()
    finally:
        view.dispose()


def test_launch_feedback_rejects_previous_execution_and_tracks_current(queued, tool):
    state = ProcessSnapshot("test-process", ProcessState.RUNNING, Path("/tmp/test-log"), pid=123)
    manager = SimpleNamespace(
        launch_tool=lambda game, tool_id, *, tool_override: SimpleNamespace(pid=123),
        tool_runner_service=SimpleNamespace(get_process_state=lambda game, tool_id: state),
        discover_candidate_tools_in_directory=lambda game, directory: [],
    )
    view = ToolConfigView(manager)
    try:
        view.setup_edit_tool(tool, [])
        queued.complete()
        view._on_test_launch()
        queued.complete()
        assert not view.test_btn.get_sensitive()
        running_feedback = view.banner.get_title()
        event_bus.publish(
            ToolProcessChanged(
                tool.game_id,
                tool.tool_id,
                replace(
                    state, execution_id="obsolete", state=ProcessState.FAILED, error="old failure"
                ),
            )
        )
        drain_main_loop()
        assert view.banner.get_title() == running_feedback
        assert not view.test_btn.get_sensitive()
        event_bus.publish(
            ToolProcessChanged(
                tool.game_id, tool.tool_id, replace(state, state=ProcessState.EXITED, returncode=0)
            )
        )
        drain_main_loop()
        assert view.test_btn.get_sensitive()
        assert view.banner.get_title() == translate(
            "ui.tool_config.process_exited", name=tool.name, code=0
        )
    finally:
        view.dispose()


def test_dialog_edit_preserves_unexposed_execution_fields(tool):
    dialog = ToolConfigDialog(game_id=tool.game_id, existing_tool=tool)
    try:
        dialog.name_entry.set_text("Renamed Tool")
        assert asdict(dialog._collect_tool_from_ui()) == asdict(replace(tool, name="Renamed Tool"))
    finally:
        dialog.destroy()


def test_unsaved_launch_preparation_error_preserves_form_and_database(
    tmp_path, test_plugin, monkeypatch
):
    clock = SimpleNamespace(now=1234)
    monkeypatch.setattr(
        "dunamodmanager.core.models.tool.time", SimpleNamespace(time=lambda: clock.now)
    )
    monkeypatch.setattr(ToolRunnerService, "get_tool_log_dir", lambda: tmp_path / "logs")
    manager = ModManager(db=DatabaseManager(tmp_path / "library.sqlite"))
    view = ToolConfigView(manager)
    try:
        view.setup_new_tool(test_plugin.game_id, [])
        view.source_combo.set_selected(1)
        view.name_row.set_text("Missing Native Tool")
        view.exe_row.set_text(str(tmp_path / "missing-script"))
        view.runner_combo.set_selected(1)
        before = view._collect_tool()
        assert before is not None
        clock.now += 1
        view._on_test_launch()
        assert not view.test_btn.get_sensitive()
        wait_until(lambda: view.test_btn.get_sensitive())
        after = view._collect_tool()
        assert after is not None
        # Unsaved snapshots get collection-time timestamps, independent of form edits.
        assert (
            replace(
                after,
                created_timestamp=before.created_timestamp,
                updated_timestamp=before.updated_timestamp,
            )
            == before
        )
        assert view.banner.get_revealed()
        assert str(tmp_path / "missing-script") in view.banner.get_title()
        assert manager.get_registered_tools(test_plugin.game_id) == []
    finally:
        view.dispose()
        manager.tool_runner_service.close(terminate=True)
        manager.close()
        manager.db.close()
        drain_main_loop()


def test_delayed_file_picker_cannot_change_reopened_form(queued, tool):
    view = ToolConfigView(
        SimpleNamespace(discover_candidate_tools_in_directory=lambda game, directory: [])
    )
    try:
        view.setup_edit_tool(tool, [])
        generation = view._generation
        view.setup_new_tool("other_game", [])
        before = view.exe_row.get_text()
        source = SimpleNamespace(
            open_finish=lambda result: SimpleNamespace(get_path=lambda: "/opt/test/old-picker")
        )
        view._on_file_selected(source, object(), generation)
        assert view.exe_row.get_text() == before
        assert view.current_game == "other_game"
    finally:
        view.dispose()


def test_launch_feedback_anchors_accepted_run_after_newer_state_replaces_snapshot(queued, tool):
    state = ProcessSnapshot("test-process", ProcessState.RUNNING, Path("/tmp/test-log"), pid=999)
    manager = SimpleNamespace(
        launch_tool=lambda game, tool_id, *, tool_override: SimpleNamespace(pid=123),
        tool_runner_service=SimpleNamespace(get_process_state=lambda game, tool_id: state),
        discover_candidate_tools_in_directory=lambda game, directory: [],
    )
    view = ToolConfigView(manager)
    try:
        view.setup_edit_tool(tool, [])
        queued.complete()
        view._on_test_launch()
        queued.complete()
        assert not view.test_btn.get_sensitive()
        event_bus.publish(
            ToolProcessChanged(
                tool.game_id,
                tool.tool_id,
                replace(
                    state,
                    pid=123,
                    execution_id="accepted-run",
                    state=ProcessState.FAILED,
                    returncode=17,
                    error="accepted failure",
                ),
            )
        )
        drain_main_loop()
        assert view.test_btn.get_sensitive()
        assert "accepted failure" in view.banner.get_title()
        previous_feedback = view.banner.get_title()
        event_bus.publish(
            ToolProcessChanged(
                tool.game_id,
                tool.tool_id,
                replace(state, state=ProcessState.EXITED, returncode=0),
            )
        )
        drain_main_loop()
        assert view.banner.get_title() == previous_feedback
    finally:
        view.dispose()


@pytest.mark.parametrize("kind", ["file", "folder", "dialog"])
def test_newer_picker_owns_selection_even_if_old_callback_is_delivered(queued, monkeypatch, kind):
    from gi.repository import Gio, Gtk

    callbacks = []

    def opened(dialog, parent, cancellable, callback):
        callbacks.append((cancellable, callback))

    monkeypatch.setattr(Gtk.FileDialog, "open", opened)
    monkeypatch.setattr(Gtk.FileDialog, "select_folder", opened)
    manager = SimpleNamespace(discover_candidate_tools_in_directory=lambda game, path: [])
    if kind == "dialog":
        owner = ToolConfigDialog(game_id="test_game", manager=manager)

        def browse():
            owner._on_browse_exe(None)

        value = owner.exe_entry.get_text
    else:
        owner = ToolConfigView(manager)
        owner.setup_new_tool("test_game", [])
        owner.source_combo.set_selected(1)
        browse = (
            (lambda: owner._on_browse_folder_clicked(None))
            if kind == "folder"
            else (lambda: owner._on_browse_exe_file(None))
        )
        value = (lambda: owner.selected_folder_path) if kind == "folder" else owner.exe_row.get_text
    try:
        browse()
        browse()
        assert len(callbacks) == 2
        assert callbacks[0][0].is_cancelled()
        source = SimpleNamespace(
            open_finish=lambda result: Gio.File.new_for_path(result),
            select_folder_finish=lambda result: Gio.File.new_for_path(result),
        )
        callbacks[1][1](source, "/tmp/new-tool")
        callbacks[0][1](source, "/tmp/old-tool")
        assert value() == "/tmp/new-tool"
    finally:
        owner.dispose()
        if kind == "dialog":
            owner.destroy()


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_file_dialog_passes_parent_window_when_rooted(queued, monkeypatch, kind):
    """Verify ToolConfigView passes its Gtk.Window root to Gtk.FileDialog."""
    from gi.repository import Gtk

    parents = []

    def opened(dialog, parent, cancellable, callback):
        parents.append(parent)

    monkeypatch.setattr(Gtk.FileDialog, "open", opened)
    monkeypatch.setattr(Gtk.FileDialog, "select_folder", opened)

    win = Gtk.Window()
    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_in_directory=lambda g, p: []))
    win.set_child(view)
    try:
        view.setup_new_tool("test_game", [])
        if kind == "folder":
            view._on_browse_folder_clicked(None)
        else:
            view._on_browse_exe_file(None)
        assert parents == [win]
    finally:
        view.dispose()
        win.destroy()


def _collect_preferences_groups(root: Gtk.Widget) -> list[Adw.PreferencesGroup]:
    groups: list[Adw.PreferencesGroup] = []
    if isinstance(root, Adw.PreferencesGroup):
        groups.append(root)
    child = root.get_first_child()
    while child is not None:
        groups.extend(_collect_preferences_groups(child))
        child = child.get_next_sibling()
    return groups


def test_tool_config_dialog_group_markup_and_empty_executable_save_feedback():
    """ToolConfigDialog renders all group titles as valid Pango markup and shows validation
    feedback instead of closing silently when Save is clicked with an empty executable."""
    on_save: list = []
    dialog = ToolConfigDialog(game_id="test_game", on_save_cb=on_save.append)
    try:
        from tests.async_helpers import widget_markup_label

        groups = _collect_preferences_groups(dialog.get_content())
        titles = [widget_markup_label(g, "title") for g in groups if g.get_title()]
        assert len(titles) >= 4
        parsed_titles = []
        for title in titles:
            _, _, plain, _ = Pango.parse_markup(title, -1, "\0")
            parsed_titles.append(plain)
        assert translate("ui.tool_config.source_group") in parsed_titles

        # Saving with empty or whitespace-only executable surfaces inline error feedback
        dialog.exe_entry.set_text("   ")
        dialog._on_save_clicked(None)
        assert on_save == []
        assert not dialog._closed
        assert dialog.feedback_row.get_visible() is True
        assert dialog.feedback_row.get_title() == translate("ui.tool_config.error_no_exe")
    finally:
        dialog.destroy()


def test_mod_backed_file_chooser_converts_path_and_preserves_tool_id_across_source_switch(
    queued, tmp_path, monkeypatch
):
    from dunamodmanager.core.config import config

    staging_root = tmp_path / "staging"
    monkeypatch.setattr(config, "staging_root", staging_root)
    mod_uid = "00000000-0000-0000-0000-000000000099"
    mod_dir = staging_root / "test_game" / f"ToolMod_{mod_uid}"
    exe_file = mod_dir / "bin" / "helper.exe"
    exe_file.parent.mkdir(parents=True)
    exe_file.write_bytes(b"bin")
    outside_file = tmp_path / "outside.exe"
    outside_file.write_bytes(b"ext")

    saved_tool = Tool(
        tool_id="stable_tool_id",
        game_id="test_game",
        name="Mod Tool",
        executable_path="bin/old.exe",
        mod_uid=mod_uid,
    )
    mods = [{"mod_uid": mod_uid, "title": "ToolMod"}]
    view = ToolConfigView(SimpleNamespace(discover_candidate_tools_for_mod=lambda *_: []))
    try:
        view.setup_edit_tool(saved_tool, mods)
        # Picking a file inside staging stores a relative path without overwriting working_dir.
        inside_source = SimpleNamespace(
            open_finish=lambda _result: SimpleNamespace(get_path=lambda: str(exe_file))
        )
        view._on_file_selected(inside_source, object())
        assert view.exe_row.get_text() == "bin/helper.exe"
        assert view.working_dir_row.get_text() == ""

        # Picking a file outside staging rejects it and leaves exe_row unchanged.
        outside_source = SimpleNamespace(
            open_finish=lambda _result: SimpleNamespace(get_path=lambda: str(outside_file))
        )
        view._on_file_selected(outside_source, object())
        assert view.exe_row.get_text() == "bin/helper.exe"
        assert view.banner.get_revealed()
        assert view.banner.get_title() == translate("ui.tool_config.error_mod_path_outside_staging")

        # Switching source type clears incompatible relative path and preserves tool_id.
        view.source_combo.set_selected(1)
        assert view.exe_row.get_text() == ""
        view.exe_row.set_text(str(outside_file))
        collected = view._collect_tool()
        assert collected is not None
        assert collected.tool_id == "stable_tool_id"
        assert collected.mod_uid is None
    finally:
        view.dispose()
