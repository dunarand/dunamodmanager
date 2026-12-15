"""Own an entire UI benchmark process, including non-cancellable thread work.

The parent enforces deadlines without depending on GTK dispatch. Its scratch
directory encloses the existing benchmark environment's temporary directory.
"""

from __future__ import annotations

import importlib
import json
import math
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import ExitStack, contextmanager
from pathlib import Path

_CONTROL_FD = "DMM_BENCHMARK_CONTROL_FD"


@contextmanager
def cancellation_signals():
    """Unwind owned resources on termination as well as keyboard interruption."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.getsignal(signal.SIGTERM)

    def terminate(signum, _frame):
        raise KeyboardInterrupt(f"Benchmark interrupted by {signal.Signals(signum).name}")

    signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


@contextmanager
def owned_display(root: Path, env: dict[str, str], timeout_s: float = 5.0):
    """Keep Broadway outside the killable worker group and reap it ourselves.

    Private Unix endpoints need neither a TCP port nor global process discovery.
    Native display requests retain their supplied environment.
    """
    backend = env.get("GDK_BACKEND")
    if backend not in (None, "broadway") or (
        backend is None and (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    ):
        yield
        return
    runtime = root / "runtime"
    runtime.mkdir(mode=0o700)
    env.update(XDG_RUNTIME_DIR=str(runtime), GDK_BACKEND="broadway", BROADWAY_DISPLAY=":1")
    env.pop("DISPLAY", None)
    env.pop("WAYLAND_DISPLAY", None)
    with (root / "display.stderr").open("w+") as stderr:
        process = subprocess.Popen(
            ["gtk4-broadwayd", "--unixsocket", str(runtime / "http.socket"), ":1"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=stderr,
        )
        try:
            deadline = time.monotonic() + min(5.0, timeout_s)
            while not any(runtime.glob("broadway*.socket")):
                if process.poll() is not None:
                    stderr.seek(0)
                    raise RuntimeError(f"Benchmark display failed: {stderr.read()}")
                if time.monotonic() >= deadline:
                    raise TimeoutError("Benchmark display exceeded its bounded deadline")
                threading.Event().wait(0.01)
            yield
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def is_owned_process() -> bool:
    return _CONTROL_FD in os.environ


@contextmanager
def operation_deadline(timeout_s: float):
    """Arm the external supervisor until operation callbacks/sampling finish."""
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("Operation deadline must be positive")
    descriptor = os.environ.get(_CONTROL_FD)
    if descriptor is None:
        yield
        return
    fd = int(descriptor)
    os.write(fd, (json.dumps({"deadline": time.monotonic() + timeout_s}) + "\n").encode())
    try:
        yield
    finally:
        os.write(fd, (json.dumps({"deadline": None, "finished": time.monotonic()}) + "\n").encode())


def run_isolated(
    module: str,
    function: str,
    arguments: dict,
    *,
    timeout_s: float = 600.0,
    display: bool = False,
) -> dict:
    """Run an importable JSON-in/JSON-out function in an owned process group.

    No live manager, SQLite connection, GTK object or executor crosses this
    boundary. A failed deadline kills and reaps the group before scratch cleanup.
    """
    if os.environ.get("DMM_DEV_CONTAINER") != "1" and os.environ.get("DMM_DEV_ALLOW_HOST") != "1":
        raise RuntimeError("Benchmark process requires the container or explicit sandbox override")
    if is_owned_process():
        raise RuntimeError("Benchmark sessions cannot create nested ownership boundaries")
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("Session deadline must be positive")
    session_deadline = time.monotonic() + timeout_s
    print(
        "[benchmark] "
        + json.dumps({"event": "session_start", "function": function, "timeout_s": timeout_s}),
        file=sys.stderr,
        flush=True,
    )
    with cancellation_signals(), ExitStack() as stack:
        directory = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="dmm-benchmark-session-")
        )
        root = Path(directory)
        request = root / "request.json"
        response = root / "response.json"
        request.write_text(json.dumps([module, function, arguments, str(response)]))
        read_fd, write_fd = os.pipe()
        env = dict(os.environ, TMPDIR=directory)
        env[_CONTROL_FD] = str(write_fd)
        # Standalone execution and pytest use the same source lookup paths.
        env["PYTHONPATH"] = os.pathsep.join(str(p) for p in sys.path if p)
        try:
            if display:
                stack.enter_context(owned_display(root, env, session_deadline - time.monotonic()))
            with (root / "stdout").open("w+") as stdout, (root / "stderr").open("w+") as stderr:
                process = subprocess.Popen(
                    [sys.executable, "-m", __name__, str(request)],
                    env=env,
                    pass_fds=(write_fd,),
                    start_new_session=True,
                    stdout=stdout,
                    stderr=stderr,
                )
                os.close(write_fd)
                write_fd = -1
                last_progress = None
                try:
                    deadlines: list[float] = []
                    pending = b""
                    while True:
                        deadline = min([session_deadline, *deadlines])
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Benchmark process exceeded its bounded deadline")
                        ready, _, _ = select.select([read_fd], [], [], remaining)
                        if not ready:
                            raise TimeoutError("Benchmark process exceeded its bounded deadline")
                        chunk = os.read(read_fd, 65536)
                        if not chunk:
                            break
                        pending += chunk
                        while b"\n" in pending:
                            line, pending = pending.split(b"\n", 1)
                            message = json.loads(line)
                            if "progress" in message:
                                last_progress = message["progress"]
                                print(
                                    "[benchmark] " + json.dumps(last_progress),
                                    file=sys.stderr,
                                    flush=True,
                                )
                                continue
                            value = message["deadline"]
                            if value is None:
                                if message["finished"] >= deadlines.pop():
                                    raise TimeoutError("Operation exceeded its bounded deadline")
                            else:
                                deadlines.append(value)
                    process.wait(timeout=max(0.001, session_deadline - time.monotonic()))
                    if process.returncode or not response.exists():
                        stderr.seek(0)
                        raise RuntimeError(f"Benchmark child failed: {stderr.read()}")
                    result = json.loads(response.read_text())
                    if "error" in result:
                        raise RuntimeError(result["error"])
                    return result["result"]
                except TimeoutError as exc:
                    stderr.seek(0)
                    raise TimeoutError(
                        f"{exc}; last progress: {last_progress}; "
                        f"child stderr tail:\n{stderr.read()[-8000:]}"
                    ) from exc
                finally:
                    # Includes archive subprocesses. Broadway is owned by this parent.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait()
        finally:
            os.close(read_fd)
            if write_fd != -1:
                os.close(write_fd)


def main() -> None:
    from docker.scenarios.scenario_lib.benchmark_phases import capture_phases

    module, function, arguments, output = json.loads(Path(sys.argv[1]).read_text())
    try:
        with capture_phases() as recorder:
            result = getattr(importlib.import_module(module), function)(**arguments)
        if "driver" in result and "timing" in result:
            result["phase_ledger"] = recorder.summary()
        response = {"result": result}
    except Exception:
        response = {"error": traceback.format_exc()}
    Path(output).write_text(json.dumps(response))


if __name__ == "__main__":
    main()
