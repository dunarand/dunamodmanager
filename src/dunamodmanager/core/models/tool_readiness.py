"""Filesystem readiness for tool entry points; runtime compatibility is checked at launch."""

from __future__ import annotations

import os
import shlex
import shutil
from enum import StrEnum
from pathlib import Path

from dunamodmanager.core.models.enums import ToolRunnerType


class ExecutionReadiness(StrEnum):
    """Reasons an entry point can or cannot be directly dispatched."""

    READY = "ready"
    MISSING_EXECUTABLE = "missing_executable"
    NOT_EXECUTABLE = "not_executable"
    MISSING_SHEBANG = "missing_shebang"
    MISSING_INTERPRETER = "missing_interpreter"
    INVALID_BINARY = "invalid_binary"
    UNREADABLE = "unreadable"
    UNSUPPORTED_RUNNER = "unsupported_runner"


def inspect_executable(path: Path, runner: ToolRunnerType) -> ExecutionReadiness:
    """Inspect without launching or changing permissions. READY does not verify Wine/Steam."""
    try:
        if not path.is_file():
            return ExecutionReadiness.MISSING_EXECUTABLE
        with path.open("rb") as stream:
            header = stream.read(4096)
    except FileNotFoundError:
        return ExecutionReadiness.MISSING_EXECUTABLE
    except OSError:
        return ExecutionReadiness.UNREADABLE
    if runner == ToolRunnerType.PROTON:
        return (
            ExecutionReadiness.READY
            if header.startswith(b"MZ")
            else ExecutionReadiness.INVALID_BINARY
        )
    if runner != ToolRunnerType.NATIVE:
        return ExecutionReadiness.UNSUPPORTED_RUNNER
    if not os.access(path, os.X_OK):
        return ExecutionReadiness.NOT_EXECUTABLE
    if header.startswith(b"\x7fELF"):
        return ExecutionReadiness.READY
    if not header.startswith(b"#!"):
        return ExecutionReadiness.MISSING_SHEBANG
    try:
        line = header.split(b"\n", 1)[0][2:].decode("utf-8")
        if "\r" in line:
            return ExecutionReadiness.MISSING_INTERPRETER
        # Linux passes the optional shebang argument as one string. Only env -S
        # splits that string into a command and its arguments.
        command = line.strip().split(maxsplit=1)
    except UnicodeError:
        return ExecutionReadiness.MISSING_INTERPRETER
    if (
        not command
        or not Path(command[0]).is_absolute()
        or not Path(command[0]).is_file()
        or not os.access(command[0], os.X_OK)
    ):
        return ExecutionReadiness.MISSING_INTERPRETER
    if Path(command[0]).name == "env":
        argument = command[1] if len(command) == 2 else ""
        if argument.startswith("-S "):
            try:
                args = shlex.split(argument[3:])
            except ValueError:
                return ExecutionReadiness.MISSING_INTERPRETER
            executable = args[0] if args else ""
        else:
            executable = argument
        if not executable or executable.startswith("-") or shutil.which(executable) is None:
            return ExecutionReadiness.MISSING_INTERPRETER
    return ExecutionReadiness.READY
