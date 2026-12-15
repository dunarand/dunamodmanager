"""Lazily resolved public exports; importing a submodule has no runtime initialization."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import (
        DeploymentManifest,
        DeploymentRecord,
        DeploymentRule,
        DeployOrderConfig,
        LaunchResult,
        LaunchTarget,
        TargetRootConfig,
        match_glob_pattern,
    )
    from dunamodmanager.core.plugins.paths import (
        find_proton_prefix,
        get_resolved_game_logs,
        get_xdg_directory,
        resolve_portable_path,
        to_portable_plugin_path,
    )
    from dunamodmanager.core.plugins.registry import (
        GamePluginRegistry,
        plugin_registry,
    )
    from dunamodmanager.core.plugins.strategies import (
        CopyStrategy,
        DeploymentStrategy,
        SymlinkStrategy,
    )

_EXPORTS = {
    "BaseGamePlugin": ("dunamodmanager.core.plugins.base", "BaseGamePlugin"),
    "DeploymentManifest": ("dunamodmanager.core.plugins.models", "DeploymentManifest"),
    "DeploymentRecord": ("dunamodmanager.core.plugins.models", "DeploymentRecord"),
    "DeploymentRule": ("dunamodmanager.core.plugins.models", "DeploymentRule"),
    "DeployOrderConfig": ("dunamodmanager.core.plugins.models", "DeployOrderConfig"),
    "LaunchResult": ("dunamodmanager.core.plugins.models", "LaunchResult"),
    "LaunchTarget": ("dunamodmanager.core.plugins.models", "LaunchTarget"),
    "TargetRootConfig": ("dunamodmanager.core.plugins.models", "TargetRootConfig"),
    "match_glob_pattern": ("dunamodmanager.core.plugins.models", "match_glob_pattern"),
    "find_proton_prefix": ("dunamodmanager.core.plugins.paths", "find_proton_prefix"),
    "get_resolved_game_logs": ("dunamodmanager.core.plugins.paths", "get_resolved_game_logs"),
    "get_xdg_directory": ("dunamodmanager.core.plugins.paths", "get_xdg_directory"),
    "resolve_portable_path": ("dunamodmanager.core.plugins.paths", "resolve_portable_path"),
    "to_portable_plugin_path": ("dunamodmanager.core.plugins.paths", "to_portable_plugin_path"),
    "GamePluginRegistry": ("dunamodmanager.core.plugins.registry", "GamePluginRegistry"),
    "plugin_registry": ("dunamodmanager.core.plugins.registry", "plugin_registry"),
    "CopyStrategy": ("dunamodmanager.core.plugins.strategies", "CopyStrategy"),
    "DeploymentStrategy": ("dunamodmanager.core.plugins.strategies", "DeploymentStrategy"),
    "SymlinkStrategy": ("dunamodmanager.core.plugins.strategies", "SymlinkStrategy"),
}

__all__ = [
    "BaseGamePlugin",
    "DeploymentManifest",
    "DeploymentRecord",
    "DeploymentRule",
    "DeployOrderConfig",
    "LaunchResult",
    "LaunchTarget",
    "TargetRootConfig",
    "match_glob_pattern",
    "find_proton_prefix",
    "get_resolved_game_logs",
    "get_xdg_directory",
    "resolve_portable_path",
    "to_portable_plugin_path",
    "GamePluginRegistry",
    "plugin_registry",
    "CopyStrategy",
    "DeploymentStrategy",
    "SymlinkStrategy",
]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = _EXPORTS[name]
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value
