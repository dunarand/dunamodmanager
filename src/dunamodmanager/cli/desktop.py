"""Optional desktop IPC, protocol dispatch, and GUI startup."""

import logging
import os
import sys
from argparse import Namespace

logger = logging.getLogger(__name__)


def set_process_name(name: str) -> None:
    """Set the 16-byte Linux thread/process command name in /proc/<pid>/comm."""
    if sys.platform.startswith("linux"):
        try:
            import ctypes

            libc = ctypes.CDLL(None)
            # PR_SET_NAME = 15
            libc.prctl(15, name.encode("utf-8")[:15] + b"\0", 0, 0, 0)
        except (AttributeError, OSError) as e:
            logger.debug("Failed to set process name via prctl: %s", e)


def is_remote_app_active(app_id: str = "com.github.dunarand.dunamodmanager") -> bool:
    """
    Probe whether a remote GUI instance is active on session D-Bus without auto-activating it.
    Uses NO_AUTO_START to prevent launching the D-Bus service as a side effect.
    """
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib  # type: ignore

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        variant = bus.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "NameHasOwner",
            GLib.Variant("(s)", (app_id,)),
            GLib.VariantType("(b)"),
            Gio.DBusCallFlags.NO_AUTO_START,
            -1,
            None,
        )
        return bool(variant.unpack()[0])
    except Exception as exc:
        logger.debug("Non-activating D-Bus owner probe failed: %s", exc)
        return False


def forward_to_remote_app(arg_or_url: str) -> int | None:
    """
    Attempt to forward an argument or NXM URL to an existing GUI instance
    via Gio IPC without importing GTK 4, Libadwaita, or any GUI modules.
    Returns exit code if handled remotely, or None if not active.
    """
    if not is_remote_app_active():
        return None
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio  # type: ignore

        app = Gio.Application.new(
            "com.github.dunarand.dunamodmanager",
            Gio.ApplicationFlags.HANDLES_COMMAND_LINE,
        )
        app.register(None)
        if app.get_is_remote():
            argv = [sys.argv[0], arg_or_url]
            return app.run(argv)
    except Exception as e:
        logger.debug("Failed to forward via Gio IPC: %s", e)
    return None


def _launch_gui(
    protocol_url: str | None = None,
    *,
    verbose: bool = False,
    gapplication_service: bool = False,
) -> int:
    """Launch the GTK 4 / Libadwaita desktop GUI."""
    # Scope WebKit exception to demonstrated need: only enable if explicitly requested
    if os.environ.get("DMM_DISABLE_WEBKIT_SANDBOX") == "1":
        os.environ["WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS"] = "1"

    # Do not export an empty backend:
    # An empty string causes Gdk.Display.get_default() to return None
    if os.environ.get("GDK_BACKEND") == "":
        del os.environ["GDK_BACKEND"]

    from dunamodmanager.core.config import configure_native_allocator
    from dunamodmanager.core.utils.process_identity import set_gui_process_identity

    configure_native_allocator()
    set_gui_process_identity()
    try:
        from dunamodmanager.gui.app import main as gui_main

        return gui_main(
            protocol_url,
            verbose=verbose,
            gapplication_service=gapplication_service,
        )
    except ImportError as e:
        logger.error("Failed to load GUI: %s", e)
        logger.info("Are GTK 4 and libadwaita installed?")
        return 1
    except Exception as e:
        logger.critical("Desktop GUI launch failed: %s", e)
        return 1


def dispatch_protocol_url(
    protocol_url: str,
    *,
    verbose: bool = False,
    gapplication_service: bool = False,
) -> int:
    """Route a desktop protocol URL by forwarding to remote GUI or launching GUI."""
    if is_remote_app_active():
        status = forward_to_remote_app(protocol_url)
        if status is not None:
            return status

    return _launch_gui(
        protocol_url,
        verbose=verbose,
        gapplication_service=gapplication_service,
    )


def launch(args: Namespace) -> int:
    from dunamodmanager.core.constants.app import APP_NAME

    set_process_name(APP_NAME)
    if args.protocol_url:
        return dispatch_protocol_url(
            args.protocol_url,
            verbose=args.verbose,
            gapplication_service=args.gapplication_service,
        )
    if not args.gapplication_service:
        argument = f"focus:{args.focus_mod}" if args.focus_mod else ""
        status = forward_to_remote_app(argument)
        if status is not None:
            return status
    return _launch_gui(
        None,
        verbose=args.verbose,
        gapplication_service=args.gapplication_service,
    )
