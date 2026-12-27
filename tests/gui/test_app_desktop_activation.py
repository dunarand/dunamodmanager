"""Desktop activation delivers URLs through the GApplication Open contract."""

from unittest.mock import Mock

import pytest
from gi.repository import Gio

from dunamodmanager.gui.app import DunaModManagerApp


@pytest.mark.parametrize("renderer", [None, "vulkan"])
def test_gui_import_preserves_renderer_selection(renderer, monkeypatch):
    import subprocess
    import sys

    if renderer is None:
        monkeypatch.delenv("GSK_RENDERER", raising=False)
    else:
        monkeypatch.setenv("GSK_RENDERER", renderer)

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os; import dunamodmanager.gui.app; "
            f"assert os.environ.get('GSK_RENDERER') == {renderer!r}",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("service", [False, True])
def test_application_supports_desktop_open_and_service_startup(service):
    app = DunaModManagerApp(gapplication_service=service)
    flags = app.get_flags()
    assert flags & Gio.ApplicationFlags.HANDLES_OPEN
    assert flags & Gio.ApplicationFlags.HANDLES_COMMAND_LINE
    assert bool(flags & Gio.ApplicationFlags.IS_SERVICE) == service


def test_desktop_open_activates_then_delivers_protocol_urls():
    app = Mock()
    app.win = None
    window = Mock(_subscriptions_cleaned=False)
    app.activate.side_effect = lambda: setattr(app, "win", window)
    urls = ["nxm://test_game/mods/1/files/2", "ror2mm://v1/install/test_author/test_mod/1.0.0"]
    files = [Gio.File.new_for_uri(url) for url in urls]

    DunaModManagerApp.do_open(app, files, len(files), "")

    app.activate.assert_called_once_with()
    assert [call.args[0] for call in window.handle_protocol_url.call_args_list] == urls


def test_desktop_open_without_a_window_does_not_dispatch():
    app = Mock(win=None)
    file = Gio.File.new_for_uri("nxm://test_game/mods/1/files/2")
    DunaModManagerApp.do_open(app, [file], 1, "")
    app.activate.assert_called_once_with()
    assert app.win is None


@pytest.mark.parametrize(
    "protocol_url",
    ["nxm://test_game/mods/1/files/2", "ror2mm://v1/install/test_author/test_mod/1.0.0"],
)
def test_shared_launch_preserves_protocol_url_and_logs_it(protocol_url, monkeypatch, caplog):
    from dunamodmanager.gui import app as app_module

    application = Mock()
    application.get_is_remote.return_value = False
    application.run.return_value = 0
    monkeypatch.setattr(app_module, "DunaModManagerApp", Mock(return_value=application))
    monkeypatch.setattr("sys.argv", ["dmm"])
    monkeypatch.setattr("dunamodmanager.core.logger.setup_logging", Mock())
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.set_gui_process_identity", Mock()
    )
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.register_application_scope", Mock()
    )

    with caplog.at_level("INFO", logger="dunamodmanager"):
        assert app_module.main(protocol_url=protocol_url) == 0

    application.run.assert_called_once_with(["dmm", protocol_url])
    assert f"Received protocol URL: {protocol_url}" in caplog.text


def test_shared_launch_sanitizes_secret_query_tokens(monkeypatch, caplog):
    from dunamodmanager.gui import app as app_module

    application = Mock()
    application.get_is_remote.return_value = False
    application.run.return_value = 0
    monkeypatch.setattr(app_module, "DunaModManagerApp", Mock(return_value=application))
    monkeypatch.setattr("sys.argv", ["dmm"])
    monkeypatch.setattr("dunamodmanager.core.logger.setup_logging", Mock())
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.set_gui_process_identity", Mock()
    )
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.register_application_scope", Mock()
    )

    with caplog.at_level("INFO", logger="dunamodmanager"):
        assert (
            app_module.main(protocol_url="nxm://test_game/mods/1/files/2?key=supersecrettoken123")
            == 0
        )

    assert "supersecrettoken123" not in caplog.text
    assert "nxm://test_game/mods/1/files/2?[REDACTED]" in caplog.text


@pytest.mark.parametrize("service", [False, True])
@pytest.mark.parametrize("failure", ["css", "database"])
def test_registered_startup_failure_shuts_down_with_logged_error(
    service, failure, tmp_path, monkeypatch
):
    import os
    import subprocess
    import sys

    # A fresh process exercises Gio's register/run state machine, identity defaults, and vfuncs.
    monkeypatch.setenv("HOME", str(tmp_path))
    source = f"""
from unittest.mock import patch
from gi.repository import GLib, Gtk
from dunamodmanager.core.constants.app import APP_ID
from dunamodmanager.gui.app import DunaModManagerApp
from dunamodmanager.core.dev import dev_harness
from dunamodmanager.core.logger import get_current_log_file
app = DunaModManagerApp(gapplication_service={service!r})
assert GLib.get_prgname() == APP_ID
shutdown = []
app.connect_after("shutdown", lambda *_: shutdown.append(True))
target = {{"css": "dunamodmanager.gui.app.apply_app_css",
          "database": "dunamodmanager.core.db.DatabaseManager"}}[{failure!r}]
with patch(target, side_effect=OSError("startup fault")):
    app.register(None)
    assert Gtk.Window.get_default_icon_name() == APP_ID
    assert app.run(["dmm"]) == 1
assert shutdown == [True]
assert not dev_harness.is_scenario_initializing
assert "startup fault" in get_current_log_file().read_text()
"""
    result = subprocess.run(
        [sys.executable, "-c", source],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "must_quit_now" not in result.stderr
    assert "did not chain up" not in result.stderr


@pytest.mark.parametrize("read_only", [False, True])
def test_watcher_startup_abort_releases_window_listeners(read_only, tmp_path, monkeypatch):
    import os
    import subprocess
    import sys

    monkeypatch.setenv("HOME", str(tmp_path))
    source = f"""
import threading
from unittest.mock import patch
from dunamodmanager.core.config import config
from dunamodmanager.core.events import event_bus
from dunamodmanager.core.watcher import DirectoryWatcher
from dunamodmanager.gui.app import main
config.read_only = {read_only!r}
with patch.object(DirectoryWatcher, "start", side_effect=OSError("watcher fault")):
    assert main() == 1
assert not any(event_bus._subscribers.values()), event_bus._subscribers
assert not any(t.name == "DMM-DeferredCleanup" for t in threading.enumerate())
"""
    result = subprocess.run(
        [sys.executable, "-c", source],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "did not chain up" not in result.stderr


def test_post_launch_cleanup_can_be_cancelled_before_disk_work():
    import threading
    from unittest.mock import patch

    from dunamodmanager.core.cleanup import register_post_launch_cleanup

    stop = threading.Event()
    done = threading.Event()
    with patch("dunamodmanager.core.cleanup.run_deferred_cleanup_pipeline") as cleanup:
        worker = register_post_launch_cleanup(delay_seconds=60, stop_event=stop, done_event=done)
        stop.set()
        assert done.wait(timeout=5)
        worker.join()
    assert not worker.is_alive()
    cleanup.assert_not_called()


def test_refresh_restart_cwd_escapes_backup_root_and_nested_subdirectories(tmp_path, monkeypatch):
    from dunamodmanager.gui.app import _refresh_restart_cwd

    app_root = tmp_path / "install" / "app"
    exe = app_root / ".venv" / "bin" / "python"
    exe.parent.mkdir(parents=True)
    exe.touch()

    backup_app = tmp_path / "install" / "app.backup.abc123" / "app"
    nested = backup_app / "share"
    nested.mkdir(parents=True)

    for start in (backup_app, nested):
        monkeypatch.chdir(start)
        _refresh_restart_cwd(str(exe))
        assert start.cwd() == app_root


def test_restart_proceeds_on_nonfatal_exit_code_but_blocks_on_fatal_flag(monkeypatch):
    from dunamodmanager.gui import app as app_module

    app = DunaModManagerApp()
    app._restart_requested = True
    app._runtime_started = False
    app.exit_code = 1
    app._restart_blocked = False
    exec_calls = []
    monkeypatch.setattr(app_module.Adw.Application, "run", lambda _self, _argv: 0)
    monkeypatch.setattr(app_module, "_refresh_restart_cwd", lambda _exe: None)
    monkeypatch.setattr(app_module.os, "execv", lambda exe, argv: exec_calls.append((exe, argv)))
    app.run([])
    assert len(exec_calls) == 1

    exec_calls.clear()
    app._restart_blocked = True
    assert app.run([]) == 1
    assert exec_calls == []


@pytest.mark.parametrize("portable", [False, True])
def test_only_source_launch_invokes_startup_swap_recovery(monkeypatch, portable):
    if portable:
        monkeypatch.setenv("DMM_APPIMAGE", "1")
    else:
        for key in ("APPIMAGE", "DMM_APPIMAGE", "APPDIR"):
            monkeypatch.delenv(key, raising=False)
    from dunamodmanager.gui import app as app_module

    application = Mock()
    application.get_is_remote.return_value = False
    application.run.return_value = 0
    recovery = Mock(return_value=False)
    monkeypatch.setattr(app_module, "DunaModManagerApp", Mock(return_value=application))
    monkeypatch.setattr("sys.argv", ["dmm"])
    monkeypatch.setattr("dunamodmanager.core.logger.setup_logging", Mock())
    monkeypatch.setattr(
        "dunamodmanager.core.services.dmm_update_service.recover_interrupted_swap_on_startup",
        recovery,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.game_removal.recover_game_removal_on_startup", Mock()
    )
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.set_gui_process_identity", Mock()
    )
    monkeypatch.setattr(
        "dunamodmanager.core.utils.process_identity.register_application_scope", Mock()
    )
    assert app_module.main() == 0
    assert recovery.call_count == (0 if portable else 1)


def test_appimage_restart_requires_successful_shutdown(tmp_path, monkeypatch):
    from dunamodmanager.gui import app as app_module

    ticket = tmp_path / "restart"
    monkeypatch.setenv("DMM_RESTART_FILE", str(ticket))
    monkeypatch.setattr(app_module.Adw.Application, "run", lambda _self, _argv: 0)
    monkeypatch.setattr(app_module.os, "execv", lambda *_: pytest.fail("launched old interpreter"))
    app = DunaModManagerApp()
    app.request_restart("b" * 64)
    app._restart_blocked = True
    app.run([])
    assert not ticket.exists()
    app._restart_blocked = False
    app.exit_code = 1
    assert app.run([]) == 0
    assert app.exit_code == 0
    assert ticket.read_text() == "b" * 64 + "\n"
