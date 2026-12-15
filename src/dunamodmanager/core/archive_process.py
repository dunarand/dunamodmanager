"""Run archive helpers with bounded output and process resources."""

import os
import resource
import selectors
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from enum import IntEnum


class ArchiveLimitError(ValueError):
    """An archive operation exceeded a resource budget."""


class ArchiveWorkerExit(IntEnum):
    LIMIT = 22
    VALIDATION = 23
    FORMAT = 24
    MEMBER_MISSING = 25
    IO_ERROR = 26


# Set limits after spawning, before the helper executes. preexec_fn is unsafe
# in the multithreaded application.
_SET_LIMITS = """
import os, resource, sys
def lower_limit(kind, requested):
    _, hard = resource.getrlimit(kind)
    limit = requested if hard == resource.RLIM_INFINITY else min(hard, requested)
    resource.setrlimit(kind, (limit, limit))

memory, cpu = map(int, sys.argv[1:3])
lower_limit(resource.RLIMIT_AS, memory)
lower_limit(resource.RLIMIT_CPU, cpu)
os.execvp(sys.argv[3], sys.argv[3:])
"""


_PRLIMIT_BIN = shutil.which("prlimit")


def _clamped_limit(kind: int, requested: int) -> int:
    _, hard = resource.getrlimit(kind)
    return requested if hard == resource.RLIM_INFINITY else min(hard, requested)


def run_archive_helper(
    command: list[str],
    *,
    max_output: int,
    timeout: float,
    memory: int,
    check_stdout: Callable[[bytes], None] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    deadline = time.monotonic() + timeout
    cpu_seconds = max(1, int(timeout))
    if _PRLIMIT_BIN is not None:
        mem_limit = _clamped_limit(resource.RLIMIT_AS, memory)
        cpu_limit = _clamped_limit(resource.RLIMIT_CPU, cpu_seconds)
        invocation = [
            _PRLIMIT_BIN,
            f"--as={mem_limit}",
            f"--cpu={cpu_limit}",
            "--",
            *command,
        ]
    else:
        invocation = [
            sys.executable,
            "-c",
            _SET_LIMITS,
            str(memory),
            str(cpu_seconds),
            *command,
        ]
    with (
        subprocess.Popen(
            invocation,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process,
        selectors.DefaultSelector() as selector,
    ):
        assert process.stdout is not None and process.stderr is not None
        stdout = bytearray()
        stderr = bytearray()
        try:
            selector.register(process.stdout, selectors.EVENT_READ, stdout)
            selector.register(process.stderr, selectors.EVENT_READ, stderr)
            remaining_bytes = max_output
            while selector.get_map():
                remaining_time = deadline - time.monotonic()
                if remaining_time <= 0:
                    raise ArchiveLimitError("Archive helper exceeded time limit")
                for key, _ in selector.select(remaining_time):
                    chunk = os.read(key.fd, min(64 * 1024, remaining_bytes + 1))
                    if not chunk:
                        selector.unregister(key.fd)
                        continue
                    remaining_bytes -= len(chunk)
                    if remaining_bytes < 0:
                        raise ArchiveLimitError("Archive helper exceeded output limit")
                    if check_stdout is not None and key.data is stdout:
                        check_stdout(chunk)
                    key.data.extend(chunk)
            try:
                result = process.wait(timeout=max(0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as error:
                raise ArchiveLimitError("Archive helper exceeded time limit") from error
            if result in (-signal.SIGKILL, -signal.SIGXCPU, -signal.SIGABRT):
                raise ArchiveLimitError("Archive helper exceeded process limit")
            return subprocess.CompletedProcess(command, result, bytes(stdout), bytes(stderr))
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
