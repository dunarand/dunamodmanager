"""Finite command results and stable, versioned machine output."""

import json
import sys
from dataclasses import dataclass, field
from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    FAILURE = 1
    USAGE = 2
    REFUSED = 3
    INTERRUPTED = 130
    TERMINATED = 143


@dataclass
class CommandResult:
    data: dict[str, object] = field(default_factory=dict)
    text: str = ""
    status: int = ExitCode.OK
    error_code: str | None = None
    details: dict[str, object] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def render(command: str, result: CommandResult, *, structured: bool) -> int:
    if command == "" or command.startswith("log"):
        from dunamodmanager.core.services.logging.sanitizing import sanitize, sanitize_text

        result.data = sanitize(result.data)
        result.details = sanitize(result.details)
        result.text = sanitize_text(result.text)
        result.warnings = sanitize(result.warnings)
    if structured:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "command": command,
                    "success": result.error_code is None,
                    "data": result.data,
                    "warnings": result.warnings,
                    "error": None
                    if result.error_code is None
                    else {
                        "code": result.error_code,
                        "message": result.text,
                        "details": result.details,
                    },
                },
                ensure_ascii=False,
                allow_nan=False,
            )
        )
    elif result.text:
        print(result.text, file=sys.stderr if result.error_code else sys.stdout)
    return result.status


def failure(code: str, message: str, status: int = ExitCode.FAILURE) -> CommandResult:
    return CommandResult(text=message, status=status, error_code=code)
