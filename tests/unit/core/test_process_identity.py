"""Verify the procfs identity used by desktop resource monitors."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.constants.app import APP_ID, APP_NAME
from dunamodmanager.core.utils.process_identity import set_gui_process_identity


@pytest.mark.skipif(sys.platform != "linux", reason="Linux procfs contract")
def test_gui_launch_identity(tmp_path):
    # Exercise the CLI dispatch with a lightweight GUI endpoint. It captures
    # procfs after the real launch initialization, without opening host windows.
    probe = tmp_path / "probe.py"
    probe.write_text(
        """
import json
import os
import sys
import types
from pathlib import Path

launchers = sys.argv[1:]
results = {}
for launcher in launchers:
    args = ['--gapplication-service'] if launcher == 'dbus' else ['nxm://test_game/mods/1/files/2']
    sys.argv = [launcher, *args]
    original_argv = sys.argv.copy()
    app = types.ModuleType('dunamodmanager.gui.app')
    observed_run = {}
    def make_main(observed_dict, orig_argv):
        def main(url, **kwargs):
            observed_dict.update({
                'cmdline': Path('/proc/self/cmdline').read_bytes().split(b'\\0')[0].decode(),
                'comm': Path('/proc/self/comm').read_text().strip(),
                'argv': sys.argv,
                'original_argv': orig_argv,
                'url': url,
                'service': kwargs['gapplication_service'],
                'environment': os.environ['DMM_IDENTITY_PROBE'],
            })
            return 0
        return main
    app.main = make_main(observed_run, original_argv)
    sys.modules['dunamodmanager.gui.app'] = app
    import dunamodmanager.cli as cli
    import dunamodmanager.cli.desktop as desktop
    desktop.forward_to_remote_app = lambda url: None
    try:
        cli.main()
    except SystemExit:
        pass
    results[launcher] = observed_run

print(json.dumps(results))
"""
    )
    env = {**os.environ, "DMM_IDENTITY_PROBE": "preserved"}
    launchers = ["dmm", "dunamodmanager", "module", "dbus"]
    result = subprocess.run(
        [sys.executable, str(probe), *launchers],
        capture_output=True,
        text=True,
        check=True,
        env=env,
        timeout=30,
    )
    all_observed = json.loads(result.stdout)
    desktop_file = Path(__file__).parents[3] / "share" / f"{APP_ID}.desktop.in"
    assert desktop_file.is_file()
    for launcher in launchers:
        observed = all_observed[launcher]
        assert observed["cmdline"] == APP_ID
        assert observed["comm"] == APP_NAME
        assert observed["argv"] == observed["original_argv"]
        assert observed["service"] == (launcher == "dbus")
        assert observed["url"] == (None if launcher == "dbus" else "nxm://test_game/mods/1/files/2")
        assert observed["environment"] == "preserved"


def test_identity_failure_is_not_silently_ignored():
    with patch(
        "dunamodmanager.core.utils.process_identity.setproctitle",
        side_effect=OSError("identity unavailable"),
    ):
        with pytest.raises(OSError, match="identity unavailable"):
            set_gui_process_identity()


def test_non_linux_identity_is_unchanged():
    with (
        patch("dunamodmanager.core.utils.process_identity.sys.platform", "other"),
        patch("dunamodmanager.core.utils.process_identity.setproctitle") as set_title,
    ):
        set_gui_process_identity()
    set_title.assert_not_called()


@pytest.mark.gui
@pytest.mark.skipif(sys.platform != "linux", reason="Linux desktop activation")
def test_dbus_service_launch_receives_open(tmp_path):
    probe = tmp_path / "service_probe.py"
    probe.write_text(
        """
import json
from pathlib import Path
from gi.repository import Adw, Gio, GLib
from dunamodmanager.core.constants.app import APP_ID
from dunamodmanager.gui import app as gui

received = []
class Window:
    def handle_protocol_url(self, url):
        received.append(url)
        application.quit()

class Probe(gui.DunaModManagerApp):
    def do_startup(self):
        global application
        application = self
        Adw.Application.do_startup(self)
        GLib.idle_add(send_open)
        self.deadline = GLib.timeout_add_seconds(5, self.quit)
    def do_activate(self):
        self.win = Window()
    def do_shutdown(self):
        GLib.source_remove(self.deadline)
        Adw.Application.do_shutdown(self)

def send_open():
    connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    connection.call(
        APP_ID, '/' + APP_ID.replace('.', '/'), 'org.freedesktop.Application',
        'Open', GLib.Variant('(asa{sv})', (['nxm://test_game/mods/1/files/2'], {})),
        None, Gio.DBusCallFlags.NONE, 3000, None, None, None,
    )
    return False

gui.DunaModManagerApp = Probe
status = gui.main(gapplication_service=True)
Path(__file__).with_suffix('.json').write_text(json.dumps({'status': status, 'received': received,
                  'identity': Path('/proc/self/cmdline').read_bytes().split(b'\\0')[0].decode()}))
"""
    )
    result = subprocess.run(
        ["dbus-run-session", "--", sys.executable, str(probe)],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    report = probe.with_suffix(".json")
    assert report.exists(), (result.stdout, result.stderr)
    observed = json.loads(report.read_text())
    assert observed["status"] == 0, (result.stdout, result.stderr)
    assert observed == {
        "status": 0,
        "received": ["nxm://test_game/mods/1/files/2"],
        "identity": APP_ID,
    }


def test_application_scope_detaches_gui_from_terminal():
    from gi.repository import GLib

    from dunamodmanager.core.utils.process_identity import register_application_scope

    with (
        patch("gi.repository.Gio.bus_get_sync") as get_bus,
        patch(
            "dunamodmanager.core.utils.process_identity._wait_for_application_scope",
            return_value=True,
        ),
    ):
        register_application_scope()
    args = get_bus.return_value.call_sync.call_args.args
    assert args[0] == "org.freedesktop.systemd1"
    assert args[3] == "StartTransientUnit"
    scope, mode, properties, auxiliaries = args[4].unpack()
    assert scope == f"app-{APP_ID}-{os.getpid()}.scope"
    assert mode == "fail"
    assert dict(properties)["PIDs"] == [os.getpid()]
    assert dict(properties)["Slice"] == "app.slice"
    assert auxiliaries == []
    assert args[5].equal(GLib.VariantType.new("(o)"))


def test_application_scope_without_user_manager_keeps_running(caplog):
    from gi.repository import GLib

    from dunamodmanager.core.utils.process_identity import register_application_scope

    with (
        patch("gi.repository.Gio.bus_get_sync", side_effect=GLib.Error("No user manager")),
        caplog.at_level("DEBUG"),
    ):
        register_application_scope()
    assert "using executable desktop identity" in caplog.text


def test_application_scope_permission_failure_keeps_running(caplog):
    from gi.repository import GLib

    from dunamodmanager.core.utils.process_identity import register_application_scope

    with (
        patch("gi.repository.Gio.bus_get_sync") as get_bus,
        caplog.at_level("DEBUG"),
    ):
        get_bus.return_value.call_sync.side_effect = GLib.Error("AccessDenied")
        register_application_scope()
    assert "AccessDenied" in caplog.text


def test_scope_wait_observes_completed_move():
    from dunamodmanager.core.utils.process_identity import _wait_for_application_scope

    with (
        patch("pathlib.Path.read_text", return_value="0::/app.slice/app-test.scope\n"),
        patch("time.sleep") as wait,
    ):
        assert _wait_for_application_scope("app-test.scope")
    wait.assert_not_called()


def test_scope_wait_is_bounded_when_manager_does_not_move_process():
    from dunamodmanager.core.utils.process_identity import _wait_for_application_scope

    with (
        patch("pathlib.Path.read_text", return_value="0::/app.slice/app-terminal.scope\n"),
        patch("time.monotonic", side_effect=[0.0, 4.0]),
        patch("time.sleep") as wait,
    ):
        assert not _wait_for_application_scope("app-test.scope")
    wait.assert_not_called()


def test_application_scope_skips_dbus_when_already_in_app_scope():
    from dunamodmanager.core.utils.process_identity import register_application_scope

    with (
        patch("pathlib.Path.read_text", return_value=f"0::/app.slice/app-{APP_ID}-1234.scope\n"),
        patch("gi.repository.Gio.bus_get_sync") as get_bus,
    ):
        register_application_scope()
    get_bus.assert_not_called()
