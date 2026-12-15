"""Lazy service exports keep parser/checker imports free of writable runtimes."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.services.dependency.constants import (
        _EXACT_ENGINE_TITLES,
        _FRAMEWORK_KEYWORDS,
        _OPTIONAL_KEYWORDS,
    )
    from dunamodmanager.core.services.dependency.facade import DependencyService
    from dunamodmanager.core.services.dependency.graph_builder import GraphBuilder
    from dunamodmanager.core.services.dependency.requirement_checker import (
        RequirementChecker,
        _extract_local_mod_status,
        _is_mod_installed_and_enabled,
    )
    from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
    from dunamodmanager.core.services.dependency.tier_classifier import (
        TierClassifier,
        is_core_engine,
        is_notes_matching_optional,
    )

_EXPORTS = {
    "DependencyService": "facade",
    "GraphBuilder": "graph_builder",
    "RequirementChecker": "requirement_checker",
    "_extract_local_mod_status": "requirement_checker",
    "_is_mod_installed_and_enabled": "requirement_checker",
    "RequirementsSyncService": "sync_service",
    "TierClassifier": "tier_classifier",
    "is_core_engine": "tier_classifier",
    "is_notes_matching_optional": "tier_classifier",
    "_EXACT_ENGINE_TITLES": "constants",
    "_FRAMEWORK_KEYWORDS": "constants",
    "_OPTIONAL_KEYWORDS": "constants",
}

__all__ = [
    "DependencyService",
    "GraphBuilder",
    "RequirementChecker",
    "_extract_local_mod_status",
    "_is_mod_installed_and_enabled",
    "RequirementsSyncService",
    "TierClassifier",
    "is_core_engine",
    "is_notes_matching_optional",
    "_EXACT_ENGINE_TITLES",
    "_FRAMEWORK_KEYWORDS",
    "_OPTIONAL_KEYWORDS",
]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(f"{__name__}.{_EXPORTS[name]}"), name)
    globals()[name] = value
    return value
