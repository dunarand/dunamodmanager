"""Bethesda plugin models and validation structures."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from dunamodmanager.core.services.bethesda.header_parser import BethesdaHeaderParser


@dataclass(frozen=True)
class BethesdaPluginHeader:
    """Parsed binary header metadata from a TES4 record."""

    filename: str
    is_master: bool  # True if .esm, .esl, or flags & 0x0001
    is_light: bool  # Light or small plugin in the selected game format
    is_medium: bool  # Medium plugin in the selected game format
    header_flags: int  # Raw uint32 TES4 record flags
    masters: tuple[str, ...]  # Ordered MAST subrecord filenames
    author: str = ""
    description: str = ""


@dataclass
class LoadOrderValidationReport:
    """Slot quota usage and master dependency validation summary."""

    full_plugin_count: int = 0
    full_plugin_limit: int = 254
    light_plugin_count: int = 0
    light_plugin_limit: int = 4096
    medium_plugin_count: int = 0
    medium_plugin_limit: int = 256
    light_plugins_supported: bool = True
    medium_plugins_supported: bool = False
    missing_masters: dict[str, list[str]] = field(
        default_factory=dict
    )  # plugin -> [missing_master, ...]
    disabled_masters: dict[str, list[str]] = field(
        default_factory=dict
    )  # plugin -> [disabled_master, ...]
    out_of_order_masters: dict[str, list[str]] = field(
        default_factory=dict
    )  # plugin -> [master_loaded_below, ...]
    cycles: list[list[str]] = field(
        default_factory=list
    )  # Elementary cycles detected among active plugins
    malformed_headers: dict[str, str] = field(default_factory=dict)  # plugin -> error reason
    advisory_warnings: list[str] = field(default_factory=list)  # Non-fatal advisory notices

    baseline_full_plugin_count: int | None = None
    baseline_light_plugin_count: int | None = None
    baseline_medium_plugin_count: int | None = None

    @property
    def is_over_full_limit(self) -> bool:
        """Whether full plugin count exceeds limit."""
        return self.full_plugin_count > self.full_plugin_limit and (
            self.baseline_full_plugin_count is None
            or self.full_plugin_count > self.baseline_full_plugin_count
        )

    @property
    def is_over_light_limit(self) -> bool:
        """Whether light plugin count exceeds limit."""
        return (
            self.light_plugins_supported
            and self.light_plugin_count > self.light_plugin_limit
            and (
                self.baseline_light_plugin_count is None
                or self.light_plugin_count > self.baseline_light_plugin_count
            )
        )

    @property
    def is_over_medium_limit(self) -> bool:
        """Whether medium plugin count exceeds limit."""
        return (
            self.medium_plugins_supported
            and self.medium_plugin_count > self.medium_plugin_limit
            and (
                self.baseline_medium_plugin_count is None
                or self.medium_plugin_count > self.baseline_medium_plugin_count
            )
        )

    @property
    def has_fatal_errors(self) -> bool:
        """Whether the load order contains fatal errors preventing publication or launch."""
        return bool(
            self.is_over_full_limit
            or self.is_over_light_limit
            or self.is_over_medium_limit
            or self.missing_masters
            or self.disabled_masters
            or self.out_of_order_masters
            or self.cycles
            or self.malformed_headers
        )

    @property
    def has_only_dependency_errors(self) -> bool:
        """Whether missing, disabled or misordered masters are the only fatal issues."""
        return bool(
            (self.missing_masters or self.disabled_masters or self.out_of_order_masters)
            and not (
                self.is_over_full_limit
                or self.is_over_light_limit
                or self.is_over_medium_limit
                or self.cycles
                or self.malformed_headers
            )
        )

    @property
    def is_valid(self) -> bool:
        """Whether the load order is free of fatal validation errors."""
        return not self.has_fatal_errors

    def new_errors_since(
        self,
        previous: LoadOrderValidationReport,
        *,
        changed_plugins: frozenset[str] = frozenset(),
        related_plugins: frozenset[str] = frozenset(),
    ) -> LoadOrderValidationReport:
        """Keep new dependency/header findings and worsening slot overflows.

        Missing and disabled masters represent the same unavailable dependency;
        discovering its staged files alone must not turn an old issue into a new one.
        """
        unavailable = {
            (parent.casefold(), required.casefold())
            for mapping in (previous.missing_masters, previous.disabled_masters)
            for parent, requirements in mapping.items()
            for required in requirements
        }

        def difference(
            current: dict[str, list[str]], old: set[tuple[str, str]]
        ) -> dict[str, list[str]]:
            return {
                parent: remaining
                for parent, requirements in current.items()
                if (
                    remaining := [
                        req
                        for req in requirements
                        if (parent.casefold(), req.casefold()) not in old
                        or parent.casefold() in related_plugins
                    ]
                )
            }

        old_order = {
            (parent.casefold(), req.casefold())
            for parent, requirements in previous.out_of_order_masters.items()
            for req in requirements
        }
        old_cycles = {frozenset(name.casefold() for name in cycle) for cycle in previous.cycles}
        old_headers = {name.casefold() for name in previous.malformed_headers}
        return replace(
            self,
            missing_masters=difference(self.missing_masters, unavailable),
            disabled_masters=difference(self.disabled_masters, unavailable),
            out_of_order_masters=difference(self.out_of_order_masters, old_order),
            cycles=[
                cycle
                for cycle in self.cycles
                if frozenset(name.casefold() for name in cycle) not in old_cycles
                or any(name.casefold() in related_plugins for name in cycle)
            ],
            malformed_headers={
                name: error
                for name, error in self.malformed_headers.items()
                if name.casefold() not in old_headers
                or name.casefold() in changed_plugins
                or name.casefold() in related_plugins
            },
            baseline_full_plugin_count=(
                previous.full_plugin_count
                if previous.is_over_full_limit
                and previous.full_plugin_limit == self.full_plugin_limit
                else None
            ),
            baseline_light_plugin_count=(
                previous.light_plugin_count
                if previous.is_over_light_limit
                and previous.light_plugin_limit == self.light_plugin_limit
                else None
            ),
            baseline_medium_plugin_count=(
                previous.medium_plugin_count
                if previous.is_over_medium_limit
                and previous.medium_plugin_limit == self.medium_plugin_limit
                else None
            ),
        )

    def format_error_summary(self) -> str:
        """Format a human-readable summary of fatal errors and quota issues."""
        errors: list[str] = []
        if self.is_over_full_limit:
            errors.append(
                f"Full plugin limit exceeded ({self.full_plugin_count}/{self.full_plugin_limit})"
            )
        if self.is_over_light_limit:
            errors.append(
                f"Light plugin limit exceeded ({self.light_plugin_count}/{self.light_plugin_limit})"
            )
        if self.is_over_medium_limit:
            errors.append(
                f"Medium limit exceeded ({self.medium_plugin_count}/{self.medium_plugin_limit})"
            )
        for p, ms in self.missing_masters.items():
            errors.append(f"{p} missing required master(s): {', '.join(ms)}")
        for p, ms in self.disabled_masters.items():
            errors.append(f"{p} requires master(s) currently disabled: {', '.join(ms)}")
        for p, ms in self.out_of_order_masters.items():
            errors.append(f"{p} loads before master(s): {', '.join(ms)}")
        for cycle in self.cycles:
            errors.append(f"Dependency cycle detected: {' -> '.join(cycle)}")
        for p, err in self.malformed_headers.items():
            errors.append(f"Malformed header for {p}: {err}")
        return "; ".join(errors) if errors else "No errors"


@dataclass(frozen=True)
class BethesdaLoadOrderState:
    """Operation-local state of the published load order before deployment."""

    report: LoadOrderValidationReport
    active_plugins: frozenset[str] | None
    implicit_plugins: frozenset[str]
    activating_mod_uids: frozenset[str]
    plugin_order: tuple[str, ...]
    plugin_dependencies: dict[str, frozenset[str]]
    malformed_plugin_versions: dict[str, tuple[int, int, int, int, int] | None]
    header_parser: BethesdaHeaderParser


LoadOrderDependencyConfirmation = Callable[[LoadOrderValidationReport], bool]


class LoadOrderValidationError(RuntimeError):
    """Raised when Bethesda load order contains fatal errors preventing publication or launch."""

    def __init__(self, message: str, report: LoadOrderValidationReport) -> None:
        super().__init__(message)
        self.report = report


class IncompletePluginDiscoveryError(RuntimeError):
    """Raised when plugin directory enumeration is incomplete, denied, or missing."""


class PluginDecodingError(ValueError):
    """Raised when a plugin list file contains invalid character encoding."""


class PluginStateReadError(RuntimeError):
    """Raised when saved activation state or explicit activation files cannot be read reliably."""


class PendingRecoveryError(RuntimeError):
    """Raised when an unresolved recovery ledger or diverged journal blocks publication."""

    def __init__(self, message: str, ledger_paths: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.ledger_paths = ledger_paths


__all__ = [
    "BethesdaPluginHeader",
    "IncompletePluginDiscoveryError",
    "LoadOrderValidationError",
    "LoadOrderValidationReport",
    "PendingRecoveryError",
    "PluginDecodingError",
    "PluginStateReadError",
]
