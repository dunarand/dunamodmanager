"""Exercise real entrypoint process ownership without a host display or Docker daemon."""

from __future__ import annotations

import os
import selectors
import signal
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("backend", ["broadway", "native"])
@pytest.mark.parametrize("exit_code", [None, 0, 42])
def test_gui_session_shutdown(tmp_path, backend, exit_code):
    """TERM reaches GUI descendants; ordinary exits retain status and stop Broadway."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Both executables use real processes and signals, plus a loopback readiness socket.
    program = f"#!{sys.executable}\n" + textwrap.dedent("""\
        import os
        import signal
        import socket
        import subprocess
        import sys
        from pathlib import Path

        name = Path(sys.argv[0]).name
        worker = len(sys.argv) > 1 and sys.argv[1] == 'worker'
        label = 'WORKER' if worker else ('BROADWAY' if name == 'gtk4-broadwayd' else 'DMM')
        def stopped(sig, frame):
            print(label + '_STOPPED', flush=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, stopped)
        if name == 'gtk4-broadwayd':
            sock = socket.socket()
            sock.bind(('127.0.0.1', int(sys.argv[sys.argv.index('--port') + 1])))
            sock.listen()
            while True:
                connection, _ = sock.accept()
                connection.close()
        elif worker:
            print('WORKER_READY', flush=True)
            signal.pause()
        else:
            child = subprocess.Popen(
                [sys.executable, __file__, 'worker'], stdout=subprocess.PIPE, text=True
            )
            assert child.stdout.readline().strip() == 'WORKER_READY'
            # Let communicate() observe the descendant's shutdown as well.
            def stop_child_output(sig, frame):
                child.wait(timeout=3)
                print(child.stdout.read(), end='', flush=True)
                stopped(sig, frame)
            signal.signal(signal.SIGTERM, stop_child_output)
            print('DMM_READY', flush=True)
            if os.environ['GUI_EXIT'] != 'signal':
                child.terminate()
                child.wait(timeout=3)
                sys.exit(int(os.environ['GUI_EXIT']))
            signal.pause()
        """)
    for name in ("dmm", "gtk4-broadwayd"):
        executable = bin_dir / name
        executable.write_text(program)
        executable.chmod(0o755)

    env = os.environ.copy()
    env.update(
        HOME=str(tmp_path),
        PATH=f"{bin_dir}:{env['PATH']}",
        WORKSPACE_DIR=str(tmp_path / "workspace"),
        VENV_DIR=str(tmp_path / "venv"),
        GDK_BACKEND=backend,
        GUI_EXIT="signal" if exit_code is None else str(exit_code),
    )
    for name in ("WAYLAND_DISPLAY", "XDG_RUNTIME_DIR"):
        env.pop(name, None)
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        env["BROADWAY_PORT"] = str(reservation.getsockname()[1])

    proc = subprocess.Popen(
        ["bash", str(REPO_ROOT / "docker/entrypoint.sh"), "gui"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    output = b""
    try:
        assert proc.stdout is not None
        if exit_code is None:
            deadline = time.monotonic() + 10
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while b"DMM_READY\n" not in output:
                    assert selector.select(max(0, deadline - time.monotonic())), output.decode()
                    chunk = os.read(proc.stdout.fileno(), 4096)
                    assert chunk, output.decode()
                    output += chunk
            proc.send_signal(signal.SIGTERM)
        remaining, _ = proc.communicate(timeout=5)
        output += remaining
        assert proc.returncode == (143 if exit_code is None else exit_code), output.decode()
        if exit_code is None:
            assert b"DMM_STOPPED" in output
            assert b"WORKER_STOPPED" in output
        if backend == "broadway":
            assert b"Stopping Broadway daemon" in output
            assert b"BROADWAY_STOPPED" in output
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
