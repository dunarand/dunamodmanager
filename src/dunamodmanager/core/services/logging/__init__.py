"""Lazy service exports keep parser/checker imports free of writable runtimes."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.services.logging.diagnostic import LogDiagnosticService
    from dunamodmanager.core.services.logging.discovery import LogDiscoveryService
    from dunamodmanager.core.services.logging.parser import LogParserEngine

_EXPORTS = {
    "LogDiagnosticService": "diagnostic",
    "LogDiscoveryService": "discovery",
    "LogParserEngine": "parser",
}

__all__ = ["LogDiagnosticService", "LogDiscoveryService", "LogParserEngine"]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
    globals()[name] = value
    return value
