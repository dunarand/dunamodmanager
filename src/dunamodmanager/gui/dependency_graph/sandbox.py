"""Preflight checks for WebKitGTK Bubblewrap sandbox availability."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from enum import StrEnum

REQUIRED_SANDBOX_TOOLS: tuple[str, ...] = ("/usr/bin/bwrap", "/usr/bin/xdg-dbus-proxy")
_WEBKIT_PROBE_TIMEOUT_SECONDS = 15


class SandboxPreflightStatus(StrEnum):
    """Outcome of checking whether WebKitGTK's Bubblewrap sandbox can run."""

    AVAILABLE = "available"
    MISSING_TOOLS = "missing_tools"
    STARTUP_FAILED = "startup_failed"
    CHECK_FAILED = "check_failed"


@dataclass(frozen=True, slots=True)
class SandboxPreflightResult:
    """Result of the WebKitGTK sandbox preflight check."""

    status: SandboxPreflightStatus
    detail: str = ""

    @property
    def is_available(self) -> bool:
        return self.status is SandboxPreflightStatus.AVAILABLE


def check_webkit_sandbox() -> SandboxPreflightResult:
    """Exercise WebKit startup in a child so native sandbox failures are contained."""
    if os.environ.get("WEBKIT_DISABLE_SANDBOX_THIS_IS_DANGEROUS") == "1":
        return SandboxPreflightResult(SandboxPreflightStatus.AVAILABLE)

    missing = [tool for tool in REQUIRED_SANDBOX_TOOLS if not os.access(tool, os.X_OK)]
    if missing:
        return SandboxPreflightResult(
            SandboxPreflightStatus.MISSING_TOOLS,
            detail=", ".join(missing),
        )

    try:
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "from dunamodmanager.gui.dependency_graph.sandbox import run_webkit_probe; "
                "raise SystemExit(run_webkit_probe())",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=_WEBKIT_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return SandboxPreflightResult(
            SandboxPreflightStatus.CHECK_FAILED,
            detail=str(exc),
        )

    if completed.returncode == 0:
        return SandboxPreflightResult(SandboxPreflightStatus.AVAILABLE)

    detail = (completed.stderr or f"WebKit probe exited with status {completed.returncode}").strip()
    return SandboxPreflightResult(
        SandboxPreflightStatus.STARTUP_FAILED,
        detail=detail[-4096:],
    )


def run_webkit_probe() -> int:
    """Load a local page using the same runtime and sandbox paths as the graph."""
    import resource

    # Failed native launches must not leave core dumps behind.
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("WebKit", "6.0")
    from gi.repository import GLib, Gtk, WebKit

    from dunamodmanager.gui.dependency_graph.view import _ensure_appimage_sandbox_path

    Gtk.init()
    _ensure_appimage_sandbox_path()
    loop = GLib.MainLoop()
    succeeded = False
    failed = False
    view = WebKit.WebView()

    def _loaded(_view: WebKit.WebView, event: WebKit.LoadEvent) -> None:
        nonlocal succeeded
        if event == WebKit.LoadEvent.FINISHED:
            succeeded = not failed
            loop.quit()

    def _failed(*_args: object) -> bool:
        nonlocal failed
        failed = True
        loop.quit()
        return False

    view.connect("load-changed", _loaded)
    view.connect("load-failed", _failed)
    view.connect("web-process-terminated", _failed)
    view.load_html("<!doctype html><html><body></body></html>", "file:///")
    deadline = GLib.timeout_add_seconds(10, _failed)
    try:
        loop.run()
    finally:
        if GLib.MainContext.default().find_source_by_id(deadline) is not None:
            GLib.source_remove(deadline)
        view.stop_loading()
    return 0 if succeeded else 1
