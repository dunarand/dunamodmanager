"""Linux desktop identity for resource monitors, independent of the launcher."""

import sys

from setproctitle import setproctitle, setthreadtitle

from dunamodmanager.core.constants.app import APP_ID, APP_NAME


def set_gui_process_identity() -> None:
    """Match the desktop file ID in procfs without changing Python's sys.argv.

    Monitors such as Resources match argv[0] against desktop IDs. A Python
    console script otherwise exposes the interpreter there, even when comm
    has been renamed. Use only the ID so protocol URLs aren't exposed in ps.
    """
    if sys.platform.startswith("linux"):
        setproctitle(APP_ID)
        setthreadtitle(APP_NAME)


def _is_in_application_scope() -> bool:
    """Return True when the process is already inside a dedicated application scope."""
    from pathlib import Path

    try:
        content = Path("/proc/self/cgroup").read_text()
    except OSError:
        return False
    marker = f"app-{APP_ID}"
    return any(marker in line for line in content.splitlines())


def register_application_scope() -> None:
    """Move the GUI out of its launcher's cgroup before starting worker threads.

    Desktop monitors prefer a cgroup match over executable identity. Inheriting
    a terminal's scope would otherwise attribute the GUI to the terminal. A
    session without a systemd user manager can still match the process title.
    Call before constructing the application, while no GTK loop is running.
    """
    import logging
    import os

    if _is_in_application_scope():
        return

    from gi.repository import Gio, GLib

    from dunamodmanager.core.constants.app import APP_DISPLAY_NAME

    properties = [
        ("PIDs", GLib.Variant("au", [os.getpid()])),
        ("Description", GLib.Variant("s", APP_DISPLAY_NAME)),
        ("Slice", GLib.Variant("s", "app.slice")),
        ("CollectMode", GLib.Variant("s", "inactive-or-failed")),
    ]
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        connection.call_sync(
            "org.freedesktop.systemd1",
            "/org/freedesktop/systemd1",
            "org.freedesktop.systemd1.Manager",
            "StartTransientUnit",
            GLib.Variant(
                "(ssa(sv)a(sa(sv)))",
                (f"app-{APP_ID}-{os.getpid()}.scope", "fail", properties, []),
            ),
            GLib.VariantType.new("(o)"),
            Gio.DBusCallFlags.NO_AUTO_START,
            3000,
            None,
        )
        # Starting a scope is asynchronous. Do not expose the GUI until the
        # process has moved, or a monitor can cache its terminal association.
        if not _wait_for_application_scope(f"app-{APP_ID}-{os.getpid()}.scope"):
            logging.getLogger(__name__).debug("Application scope did not become active")
    except (GLib.Error, OSError) as error:
        logging.getLogger(__name__).debug(
            "Application scope unavailable; using executable desktop identity: %s", error
        )


def _wait_for_application_scope(scope: str) -> bool:
    """Bounded condition polling during startup, before any GTK loop exists."""
    import time
    from pathlib import Path

    cgroup_path = Path("/proc/self/cgroup")
    deadline = time.monotonic() + 3.0
    suffix = "/" + scope
    delay = 0.001
    while True:
        try:
            if any(line.endswith(suffix) for line in cgroup_path.read_text().splitlines()):
                return True
        except OSError:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(delay)
        delay = min(0.01, delay * 2.0)
