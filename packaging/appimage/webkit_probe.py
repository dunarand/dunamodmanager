#!/usr/bin/env python3
"""Minimal WebKitGTK 6.0 diagnostic probe for AppImage prototyping."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("WebKit", "6.0")
gi.require_version("JavaScriptCore", "6.0")
from gi.repository import GLib, Gtk, WebKit


def _print_diagnostics(probe_dir: Path, html_path: Path) -> None:
    bundle = Path(os.environ.get("APPDIR") or probe_dir.parents[3])
    print("=== DMM WebKitGTK AppImage Probe ===", flush=True)
    print(f"Python: {sys.executable} ({sys.version.split()[0]})", flush=True)
    print(f"CWD: {os.getcwd()}", flush=True)
    print(f"Bundle: {bundle}", flush=True)
    print(f"Probe HTML: {html_path} (exists={html_path.exists()})", flush=True)
    print(
        f"WebKitGTK version: {WebKit.get_major_version()}.{WebKit.get_minor_version()}.{WebKit.get_micro_version()}",
        flush=True,
    )
    env_keys = (
        "APPIMAGE",
        "APPDIR",
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "XDG_SESSION_TYPE",
        "GSK_RENDERER",
        "GI_TYPELIB_PATH",
        "DMM_DISABLE_DEPENDENCY_GRAPH",
        "WEBKIT_EXEC_PATH",
        "WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS",
        "WEBKIT_DISABLE_DMABUF_RENDERER",
        "WEBKIT_DISABLE_COMPOSITING_MODE",
    )
    for key in env_keys:
        if key in os.environ:
            print(f"ENV {key}={os.environ[key]}", flush=True)

    for tool in ("bwrap", "xdg-dbus-proxy"):
        which_path = shutil.which(tool)
        usr_bin = Path("/usr/bin") / tool
        print(
            f"Tool {tool}: which={which_path!r}, /usr/bin/{tool} exists={usr_bin.exists()}",
            flush=True,
        )

    host_webkit_dirs = (
        Path("/usr/lib/x86_64-linux-gnu/webkitgtk-6.0"),
        Path("/usr/libexec/webkitgtk-6.0"),
        Path("/usr/lib64/webkitgtk-6.0"),
        Path("/usr/lib/webkitgtk-6.0"),
    )
    for path in host_webkit_dirs:
        print(f"Host WebKit dir {path}: exists={path.exists()}", flush=True)

    bundled_webkit = bundle / "usr/lib/webkitgtk-6.0"
    print(
        f"Bundled WebKit dir {bundled_webkit}: exists={bundled_webkit.exists()}",
        flush=True,
    )
    print("====================================", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Minimal WebKitGTK 6.0 AppImage probe")
    parser.add_argument(
        "--timeout",
        type=int,
        default=15,
        help="Seconds to wait for the JS-to-Python round trip (default: 15)",
    )
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Keep the window open after receiving the probe message",
    )
    parser.add_argument(
        "--add-sandbox-paths",
        action="store_true",
        help="Call WebContext.add_path_to_sandbox() for the bundle directory before creating WebView",
    )
    args = parser.parse_args(argv)

    probe_dir = Path(__file__).resolve().parent
    html_path = probe_dir / "webkit_probe.html"
    bundle = Path(os.environ.get("APPDIR") or probe_dir.parents[3])
    _print_diagnostics(probe_dir, html_path)

    result: dict[str, object] = {
        "exit_code": 1,
        "last_load_event": None,
        "terminated_reason": None,
        "load_failed": None,
        "message": None,
    }

    app = Gtk.Application(application_id="com.github.dunarand.dunamodmanager.webkitprobe")

    def _finish(code: int, summary: str) -> None:
        result["exit_code"] = code
        print(summary, flush=True)
        if not args.keep_open:
            app.quit()

    def _on_activate(application: Gtk.Application) -> None:
        win = Gtk.ApplicationWindow(application=application, title="DMM WebKitGTK Probe")
        win.set_default_size(480, 260)

        if args.add_sandbox_paths:
            ctx = WebKit.WebContext.get_default()
            print(f"Adding bundle path to WebKit sandbox (read-only): {bundle}", flush=True)
            ctx.add_path_to_sandbox(str(bundle), True)

        webview = WebKit.WebView()
        webview.set_hexpand(True)
        webview.set_vexpand(True)

        settings = webview.get_settings()
        settings.set_allow_file_access_from_file_urls(True)
        settings.set_allow_universal_access_from_file_urls(True)

        ucm = webview.get_user_content_manager()
        ucm.register_script_message_handler("probe", None)

        def _on_script_message(_ucm: WebKit.UserContentManager, js_result: object) -> None:
            raw = js_result.to_string() if hasattr(js_result, "to_string") else str(js_result)
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = raw
            result["message"] = parsed
            _finish(0, f"PROBE_RESULT: PASS message={parsed}")

        def _on_load_changed(_view: WebKit.WebView, event: WebKit.LoadEvent) -> None:
            result["last_load_event"] = event.value_nick
            print(f"EVENT load-changed: {event.value_nick}", flush=True)

        def _on_load_failed(
            _view: WebKit.WebView,
            event: WebKit.LoadEvent,
            uri: str,
            error: GLib.Error,
        ) -> bool:
            result["load_failed"] = f"{event.value_nick}: {error.message}"
            print(f"EVENT load-failed ({event.value_nick}) uri={uri}: {error.message}", flush=True)
            return False

        def _on_web_process_terminated(
            _view: WebKit.WebView,
            reason: WebKit.WebProcessTerminationReason,
        ) -> None:
            result["terminated_reason"] = reason.value_nick
            _finish(2, f"PROBE_RESULT: FAIL web-process-terminated reason={reason.value_nick}")

        ucm.connect("script-message-received::probe", _on_script_message)
        webview.connect("load-changed", _on_load_changed)
        webview.connect("load-failed", _on_load_failed)
        webview.connect("web-process-terminated", _on_web_process_terminated)

        def _on_timeout() -> bool:
            if result["message"] is None and result["terminated_reason"] is None:
                _finish(
                    3,
                    "PROBE_RESULT: TIMEOUT "
                    f"last_load_event={result['last_load_event']} "
                    f"load_failed={result['load_failed']}",
                )
            return GLib.SOURCE_REMOVE

        GLib.timeout_add_seconds(args.timeout, _on_timeout)

        win.set_child(webview)
        win.present()
        uri = f"file://{html_path.resolve()}"
        print(f"Loading URI: {uri}", flush=True)
        webview.load_uri(uri)

    app.connect("activate", _on_activate)
    app.run([])
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
