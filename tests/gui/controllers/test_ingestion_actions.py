from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("GLib", "2.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, GLib  # type: ignore # noqa: E402

from dunamodmanager.gui.controllers.mod_actions import ModActionsController  # noqa: E402
from dunamodmanager.gui.views.mod_column_view import ModColumnView  # noqa: E402
from tests.gui.controllers.helpers import create_mock_window  # noqa: E402


def _create_mock_window(active_game="test_game"):
    win = create_mock_window(active_game=active_game, immediate_load_mods=True)
    win.mod_actions = None
    return win


def test_on_add_mod_archive_unsupported_file_picker():
    win = _create_mock_window()
    controller = ModActionsController(window=win)

    with patch("dunamodmanager.gui.controllers.mod_actions.ingestion.getattr", return_value=None):
        controller.on_add_mod_archive()

    win.show_toast.assert_called_once()
    assert "not supported" in win.show_toast.call_args[0][0].lower()


def test_on_add_mod_archive_success(tmp_path: Path):
    win = _create_mock_window()
    controller = ModActionsController(window=win)

    dummy_archive = tmp_path / "mod_test.zip"
    dummy_archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)

    mock_fd = MagicMock()
    mock_gfile = MagicMock()
    mock_gfile.get_path.return_value = str(dummy_archive)

    mock_gfiles = MagicMock()
    mock_gfiles.get_n_items.return_value = 1
    mock_gfiles.get_item.return_value = mock_gfile

    mock_fd.open_multiple_finish.return_value = mock_gfiles

    def fake_open_multiple(parent, cancellable, callback):
        callback(mock_fd, MagicMock())

    mock_fd.open_multiple.side_effect = fake_open_multiple

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.Gtk.FileDialog.new",
        return_value=mock_fd,
    ):
        with patch.object(controller, "ingest_paths_in_background") as mock_ingest:
            controller.on_add_mod_archive()
            mock_ingest.assert_called_once_with([dummy_archive])


def test_on_add_mod_folder_success(tmp_path: Path):
    win = _create_mock_window()
    controller = ModActionsController(window=win)

    dummy_folder = tmp_path / "MyModFolder"
    dummy_folder.mkdir()

    mock_fd = MagicMock()
    mock_gfile = MagicMock()
    mock_gfile.get_path.return_value = str(dummy_folder)
    mock_fd.select_folder_finish.return_value = mock_gfile

    def fake_select_folder(parent, cancellable, callback):
        callback(mock_fd, MagicMock())

    mock_fd.select_folder.side_effect = fake_select_folder

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.Gtk.FileDialog.new",
        return_value=mock_fd,
    ):
        with patch.object(controller, "ingest_paths_in_background") as mock_ingest:
            controller.on_add_mod_folder()
            mock_ingest.assert_called_once_with([dummy_folder])


def test_ingest_paths_in_background_no_valid_items(tmp_path: Path):
    win = _create_mock_window()
    controller = ModActionsController(window=win)

    non_existent = tmp_path / "missing.zip"
    controller.ingest_paths_in_background([non_existent])

    win.show_toast.assert_called_once()
    assert "no valid" in win.show_toast.call_args[0][0].lower()
    win.manager.ingest_offsite_mod.assert_not_called()


def test_ingest_paths_in_background_no_game_selected(tmp_path: Path):
    win = _create_mock_window(active_game="")
    controller = ModActionsController(window=win)

    test_file = tmp_path / "mod.zip"
    test_file.write_bytes(b"content")

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.get_active_game_id", return_value=""
    ):
        controller.ingest_paths_in_background([test_file])

    win.show_toast.assert_called_once()
    win.manager.ingest_offsite_mod.assert_not_called()


def test_ingest_paths_in_background_game_not_configured(tmp_path: Path):
    win = _create_mock_window()
    controller = ModActionsController(window=win)

    test_file = tmp_path / "mod.zip"
    test_file.write_bytes(b"content")

    mock_plugin = MagicMock()
    mock_plugin.is_configured = False

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.plugin_registry.find_plugin",
        return_value=mock_plugin,
    ):
        controller.ingest_paths_in_background([test_file])

    win.show_toast.assert_called_once()
    win.manager.ingest_offsite_mod.assert_not_called()


def test_ingest_paths_in_background_single_success(tmp_path: Path):
    win = _create_mock_window(active_game="test_game")
    controller = ModActionsController(window=win)

    test_file = tmp_path / "cool_car.zip"
    test_file.write_bytes(b"dummy")

    mock_plugin = MagicMock()
    mock_plugin.is_configured = True

    win.manager.ingest_offsite_mod.return_value = "offsite_cool_car_12345678"

    # Synchronous run_in_background to execute task and success callbacks immediately
    def sync_run_in_background(task, on_success, on_error):
        try:
            res = task()
            on_success(res)
        except Exception as e:
            on_error(e)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.run_in_background",
            side_effect=sync_run_in_background,
        ),
    ):
        controller.ingest_paths_in_background([test_file])

    win.spinner.start.assert_called_once()
    win.spinner.stop.assert_called_once()
    win.manager.ingest_offsite_mod.assert_called_once_with("test_game", test_file)
    win.load_mods_from_db.assert_called_once()
    win.navigation.switch_to_mods_list.assert_called_once_with(
        "test_game", "offsite_cool_car_12345678"
    )


def test_ingest_paths_in_background_multiple_success(tmp_path: Path):
    win = _create_mock_window(active_game="test_game")
    controller = ModActionsController(window=win)

    file1 = tmp_path / "mod1.zip"
    file1.write_bytes(b"1")
    file2 = tmp_path / "mod2.zip"
    file2.write_bytes(b"2")

    mock_plugin = MagicMock()
    mock_plugin.is_configured = True

    win.manager.ingest_offsite_mod.side_effect = ["offsite_mod1_111", "offsite_mod2_222"]

    def sync_run_in_background(task, on_success, on_error):
        res = task()
        on_success(res)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.run_in_background",
            side_effect=sync_run_in_background,
        ),
    ):
        controller.ingest_paths_in_background([file1, file2])

    assert win.manager.ingest_offsite_mod.call_count == 2
    win.load_mods_from_db.assert_called_once()


def test_ingest_paths_in_background_failure(tmp_path: Path):
    win = _create_mock_window(active_game="test_game")
    controller = ModActionsController(window=win)

    test_file = tmp_path / "broken.zip"
    test_file.write_bytes(b"broken")

    mock_plugin = MagicMock()
    mock_plugin.is_configured = True

    win.manager.ingest_offsite_mod.side_effect = RuntimeError("Extraction error")

    def sync_run_in_background(task, on_success, on_error):
        res = task()
        on_success(res)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.plugin_registry.find_plugin",
            return_value=mock_plugin,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.run_in_background",
            side_effect=sync_run_in_background,
        ),
    ):
        controller.ingest_paths_in_background([test_file])

    win.spinner.stop.assert_called_once()
    # At least one toast reporting error
    err_toasts = [
        call[0][0] for call in win.show_toast.call_args_list if "failed" in call[0][0].lower()
    ]
    assert len(err_toasts) > 0


def test_mod_column_view_drag_and_drop(tmp_path: Path):
    win = _create_mock_window()
    win.mod_actions = MagicMock()

    col_view = ModColumnView(window=win)

    # Test drag enter
    action = col_view._on_drag_enter(None, 0.0, 0.0)
    assert action == Gdk.DragAction.COPY
    assert col_view.has_css_class("mod-drop-highlight")

    # Test drag leave
    col_view._on_drag_leave(None)
    assert not col_view.has_css_class("mod-drop-highlight")

    # Test drag drop empty
    col_view.add_css_class("mod-drop-highlight")
    ret = col_view._on_drag_drop(None, None, 0.0, 0.0)
    assert ret is False
    assert not col_view.has_css_class("mod-drop-highlight")

    # Test drag drop with files
    dummy_file = tmp_path / "dropped_mod.zip"
    dummy_file.write_bytes(b"content")

    mock_gfile = MagicMock()
    mock_gfile.get_path.return_value = str(dummy_file)

    mock_file_list = MagicMock()
    mock_file_list.get_files.return_value = [mock_gfile]

    col_view.add_css_class("mod-drop-highlight")
    ret = col_view._on_drag_drop(None, mock_file_list, 10.0, 20.0)
    assert ret is True
    assert not col_view.has_css_class("mod-drop-highlight")
    win.mod_actions.ingest_paths_in_background.assert_called_once_with([dummy_file])


def test_ingest_paths_in_background_real_base_game_plugin(tmp_path: Path):
    """Verify ingest_paths_in_background correctly checks is_configured on real BaseGamePlugin."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    win = _create_mock_window()
    controller = ModActionsController(window=win)

    test_file = tmp_path / "mod.zip"
    test_file.write_bytes(b"content")

    game_dir = tmp_path / "game_dir"
    game_dir.mkdir()

    real_plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
    )

    def sync_run_in_background(task, on_success, on_error):
        try:
            res = task()
            on_success(res)
        except Exception as e:
            on_error(e)

    with (
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.plugin_registry.find_plugin",
            return_value=real_plugin,
        ),
        patch(
            "dunamodmanager.gui.controllers.mod_actions.ingestion.run_in_background",
            side_effect=sync_run_in_background,
        ),
    ):
        controller.ingest_paths_in_background([test_file])

    win.manager.ingest_offsite_mod.assert_called_once_with("test_game", test_file)


def test_ingestion_reads_window_current_game_not_active_game(tmp_path: Path):
    """Ingestion actions resolve game from window.current_game."""
    from types import SimpleNamespace

    from dunamodmanager.core.events import DownloadCompleted

    win = SimpleNamespace(
        current_game="test_game",
        _subscriptions_cleaned=False,
        reload_mod_item=MagicMock(),
        downloads_pane=MagicMock(),
        manager=MagicMock(),
        spinner=MagicMock(),
        show_toast=MagicMock(),
    )
    controller = ModActionsController(window=win)

    with patch(
        "dunamodmanager.gui.controllers.mod_actions.ingestion.get_active_game_id",
        return_value="different_game",
    ):
        controller._on_download_completed(
            DownloadCompleted(
                game_domain="test_game",
                mod_uid="mod-123",
                file_id="42",
                file_name="a.zip",
                file_path=tmp_path / "a.zip",
            )
        )

    win.reload_mod_item.assert_called_once_with("mod-123")


pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.mark.parametrize(
    "folder, outcome",
    [(True, "added"), (False, "duplicate"), (False, "cancel"), (False, "stale"), (False, "failed")],
)
def test_add_local_version_confirmation(tmp_path, monkeypatch, folder, outcome):
    from dunamodmanager.gui.controllers.mod_actions import ingestion

    win = _create_mock_window()
    win.get_mod_item_by_id.return_value = MagicMock(
        is_offsite=True, mod_uid="local", title="Sample"
    )
    controller = ModActionsController(window=win)
    source = tmp_path / ("sample_v2.0" if folder else "sample_v2.0.zip")
    picker = MagicMock()
    finish = picker.select_folder_finish if folder else picker.open_finish
    finish.return_value.get_path.return_value = str(source)
    choose = picker.select_folder if folder else picker.open
    choose.side_effect = lambda parent, cancellable, callback: callback(picker, MagicMock())
    prompts = []
    monkeypatch.setattr(ingestion.Gtk.FileDialog, "new", lambda: picker)
    monkeypatch.setattr(Adw.AlertDialog, "present", lambda dialog, parent: prompts.append(dialog))
    tasks = []
    monkeypatch.setattr(ingestion, "run_in_background", lambda *args, **kwargs: tasks.append(args))
    controller.on_add_local_version(None, GLib.Variant("(sb)", ("group", folder)))
    (prompt,) = prompts
    entry = prompt.get_extra_child()
    assert entry.get_text() == "2.0"
    entry.set_text("custom")
    prompt.emit("response", "cancel" if outcome == "cancel" else "add")
    if outcome == "cancel":
        assert not tasks
        win.manager.add_offsite_version.assert_not_called()
        return
    ((task, success, failure),) = tasks
    win.manager.add_offsite_version.return_value = ("saved.zip", outcome != "duplicate")
    result = task()
    win.manager.add_offsite_version.assert_called_once_with("test_game", "local", source, "custom")
    if outcome == "stale":
        win.current_game = "other_game"
    if outcome == "failed":
        failure(PermissionError("denied"))
    else:
        success(result)
    win.end_busy.assert_called_once()
    if outcome == "added":
        win.reload_mod_item.assert_called_once_with("local")
    else:
        win.reload_mod_item.assert_not_called()
    if outcome == "stale":
        win.show_toast.assert_not_called()
    else:
        win.show_toast.assert_called_once()
        assert ("denied" if outcome == "failed" else "saved.zip") in win.show_toast.call_args.args[
            0
        ]
