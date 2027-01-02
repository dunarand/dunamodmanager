"""Strict, non-mutating input loading shared by observation runtimes."""

import json
import os
import stat
from pathlib import Path
from typing import Any

MAX_MAPPING_BYTES = 4 * 1024 * 1024  # 4 MiB cap


class TerminationError(BaseException):
    """Raised when an operation is cancelled or terminated by signal."""


class ObservationError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _load_yaml_text(path: Path, text: str) -> Any:
    import yaml

    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        return yaml.load(text, Loader=loader)
    except yaml.YAMLError as exc:
        from dunamodmanager.core.i18n import translate

        raise ObservationError(
            "invalid_configuration",
            translate("cli.inspect.invalid_configuration"),
            {"path": str(path)},
        ) from exc


def load_mapping(path: Path, *, missing_ok: bool = False) -> dict[str, Any]:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("expected a regular file")
            if info.st_size > MAX_MAPPING_BYTES:
                raise ValueError("mapping exceeds maximum allowed size")
            with open(descriptor, "rb", closefd=False) as stream:
                raw_bytes = stream.read(MAX_MAPPING_BYTES + 1)
            if len(raw_bytes) > MAX_MAPPING_BYTES:
                raise ValueError("mapping exceeds maximum allowed size")
        finally:
            os.close(descriptor)

        text = raw_bytes.decode("utf-8")
        value = (
            _load_yaml_text(path, text) if path.suffix in (".yaml", ".yml") else json.loads(text)
        )
        if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
            raise ValueError("root must be a mapping with string keys")
        return value
    except ObservationError:
        raise
    except PermissionError:
        raise
    except FileNotFoundError:
        if missing_ok and not path.is_symlink():
            return {}
        raise
    except (ValueError, UnicodeError, OSError) as exc:
        from dunamodmanager.core.i18n import translate

        raise ObservationError(
            "invalid_configuration",
            translate("cli.inspect.invalid_configuration"),
            {"path": str(path)},
        ) from exc
