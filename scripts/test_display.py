"""Private display ownership for pytest."""

from __future__ import annotations

import os
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import IO, Iterator

_STARTUP_TIMEOUT = 10.0
_STOP_TIMEOUT = 2.0
_STDERR_TAIL = 4096
_XVFB_NAMESPACED = False
_PARENT_XVFB_DISPLAY: str | None = None
_PARENT_XVFB_NAMESPACES: tuple[str, str] | None = None


def display_namespace_ids() -> tuple[str, str]:
    tmp = os.stat("/tmp")
    network = os.stat("/proc/self/ns/net")
    return f"{tmp.st_dev}:{tmp.st_ino}", str(network.st_ino)


def _verify_private_namespaces(host_tmp: str, host_network: str) -> None:
    tmp, network = display_namespace_ids()
    if tmp == host_tmp or network == host_network:
        raise RuntimeError("Xvfb requires a private /tmp and network namespace")


def enable_namespaced_xvfb(host_tmp: str, host_network: str) -> None:
    """Enable Xvfb only after the launcher has isolated both socket namespaces."""
    _verify_private_namespaces(host_tmp, host_network)
    global _XVFB_NAMESPACED, _PARENT_XVFB_DISPLAY, _PARENT_XVFB_NAMESPACES
    _PARENT_XVFB_DISPLAY = None
    _PARENT_XVFB_NAMESPACES = None
    _XVFB_NAMESPACED = True


def use_parent_namespaced_xvfb(host_tmp: str, host_network: str, display: str) -> None:
    """Attach to an Xvfb owned by the parent supervisor so Xvfb outlives GTK teardown."""
    _verify_private_namespaces(host_tmp, host_network)
    number = display[1:] if display.startswith(":") else ""
    if not number.isdigit() or len(number) > 10:
        raise RuntimeError("invalid Xvfb display number")
    global _XVFB_NAMESPACED, _PARENT_XVFB_DISPLAY, _PARENT_XVFB_NAMESPACES
    _XVFB_NAMESPACED = True
    _PARENT_XVFB_DISPLAY = display
    _PARENT_XVFB_NAMESPACES = (host_tmp, host_network)


def parent_namespaced_xvfb() -> tuple[str, str, str] | None:
    """Return the active parent-owned Xvfb handoff tuple for xdist worker processes."""
    if _PARENT_XVFB_DISPLAY is None or _PARENT_XVFB_NAMESPACES is None:
        return None
    return (*_PARENT_XVFB_NAMESPACES, _PARENT_XVFB_DISPLAY)


def _reap(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=_STOP_TIMEOUT)


def _xvfb_display(process: subprocess.Popen[bytes], fd: int, deadline: float) -> str:
    display = b""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while (remaining := deadline - time.monotonic()) > 0:
            if process.poll() is not None:
                raise RuntimeError(f"exited before readiness with code {process.returncode}")
            if not selector.select(min(0.05, remaining)):
                continue
            chunk = os.read(fd, 64)
            if not chunk:
                raise RuntimeError("exited before readiness or closed its readiness pipe")
            display += chunk
            number, newline, _ = display.partition(b"\n")
            if newline and number.isdigit() and len(number) <= 10:
                return ":" + number.decode("ascii")
            if newline or len(display) > 10:
                raise RuntimeError("sent an invalid display number")
    raise RuntimeError("display readiness timed out")


def _wait_for_broadway(process: subprocess.Popen[bytes], runtime: Path, deadline: float) -> None:
    ready = threading.Event()
    while (remaining := deadline - time.monotonic()) > 0:
        if process.poll() is not None:
            raise RuntimeError(f"exited before readiness with code {process.returncode}")
        if (runtime / "broadway2.socket").is_socket() and (runtime / "http.socket").is_socket():
            return
        ready.wait(min(0.01, remaining))
    raise RuntimeError("display readiness timed out")


@contextmanager
def _apply_display_environment(settings: dict[str, str | None]) -> Iterator[None]:
    saved = {key: os.environ.get(key) for key in settings}
    try:
        for key, value in settings.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _start_xvfb(executable: str, resources: ExitStack, server: ExitStack, stderr: IO[bytes]) -> str:
    with ExitStack() as pipe:
        read_fd, write_fd = os.pipe()
        resources.callback(os.close, read_fd)
        pipe.callback(os.close, write_fd)
        process = subprocess.Popen(
            [
                executable,
                "-displayfd",
                str(write_fd),
                "-screen",
                "0",
                "1280x1024x24",
                "-nolisten",
                "tcp",
            ],
            pass_fds=(write_fd,),
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        server.callback(_reap, process)
    return _xvfb_display(process, read_fd, time.monotonic() + _STARTUP_TIMEOUT)


def _format_server_error(name: str, exc: Exception, stderr: IO[bytes]) -> RuntimeError:
    size = stderr.seek(0, os.SEEK_END)
    stderr.seek(max(0, size - _STDERR_TAIL))
    diagnostic = stderr.read().decode(errors="replace").strip()
    message = f"{name} failed to start: {exc}"
    if diagnostic:
        message += f". Server stderr (tail): {diagnostic!r}"
    return RuntimeError(message)


@contextmanager
def spawn_namespaced_xvfb() -> Iterator[str]:
    """Start a dedicated Xvfb in verified private namespaces and yield its DISPLAY."""
    if not _XVFB_NAMESPACED or _PARENT_XVFB_NAMESPACES is None:
        raise RuntimeError("Use python -m scripts.pytest_xvfb to run Xvfb in private namespaces.")
    _verify_private_namespaces(*_PARENT_XVFB_NAMESPACES)
    executable = shutil.which("Xvfb")
    if not executable:
        raise RuntimeError("GUI tests require Xvfb on PATH")

    with tempfile.TemporaryFile() as stderr, ExitStack() as resources, ExitStack() as server:
        try:
            display = _start_xvfb(executable, resources, server, stderr)
        except (RuntimeError, OSError) as exc:
            server.close()
            raise _format_server_error("Xvfb", exc, stderr) from exc
        yield display


@contextmanager
def headless_display() -> Iterator[None]:
    """Expose a private display only once ready and reap the server on exit."""
    if _PARENT_XVFB_DISPLAY is not None:
        with _apply_display_environment(
            {
                "GDK_BACKEND": "x11",
                "GSK_RENDERER": "cairo",
                "DISPLAY": _PARENT_XVFB_DISPLAY,
                "WAYLAND_DISPLAY": None,
                "BROADWAY_DISPLAY": None,
            }
        ):
            yield
        return

    backend = "xvfb" if _XVFB_NAMESPACED else os.environ.get("DMM_TEST_DISPLAY", "auto")
    if backend == "xvfb" and not _XVFB_NAMESPACED:
        raise RuntimeError("Use python -m scripts.pytest_xvfb to run Xvfb in private namespaces.")
    if backend not in {"auto", "broadway", "xvfb"}:
        raise RuntimeError("DMM_TEST_DISPLAY must be auto or broadway")
    name = "Xvfb" if backend == "xvfb" else "gtk4-broadwayd"
    executable = shutil.which(name)
    if not executable:
        raise RuntimeError(f"GUI tests require {name} on PATH")

    settings: dict[str, str | None] = {
        "GDK_BACKEND": "x11" if backend == "xvfb" else "broadway",
        "GSK_RENDERER": "cairo",
        "DISPLAY": None,
        "WAYLAND_DISPLAY": None,
        "BROADWAY_DISPLAY": None,
    }
    with tempfile.TemporaryFile() as stderr, ExitStack() as resources, ExitStack() as server:
        try:
            if backend == "xvfb":
                settings["DISPLAY"] = _start_xvfb(executable, resources, server, stderr)
            else:
                directory = resources.enter_context(
                    tempfile.TemporaryDirectory(prefix="dmm-test-display-")
                )
                runtime = Path(directory)
                process = subprocess.Popen(
                    [executable, "--unixsocket", str(runtime / "http.socket"), ":1"],
                    env={**os.environ, "XDG_RUNTIME_DIR": directory},
                    stdout=subprocess.DEVNULL,
                    stderr=stderr,
                )
                server.callback(_reap, process)
                _wait_for_broadway(process, runtime, time.monotonic() + _STARTUP_TIMEOUT)
                settings.update(XDG_RUNTIME_DIR=directory, BROADWAY_DISPLAY=":1")
        except (RuntimeError, OSError) as exc:
            server.close()
            raise _format_server_error(name, exc, stderr) from exc

        with _apply_display_environment(settings):
            yield
