"""Lazily resolved public exports; importing a submodule has no runtime initialization."""

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.core.db.connection import ConnectionManager
    from dunamodmanager.core.db.manager import DatabaseManager
    from dunamodmanager.core.db.repositories.deploy_order_repo import DeployOrderRepository
    from dunamodmanager.core.db.repositories.mod_identities_repo import (
        ModIdentitiesRepository,
        ModIdentityConflictError,
    )
    from dunamodmanager.core.db.repositories.mods import ModsRepository
    from dunamodmanager.core.db.repositories.overwrite_repo import (
        OverwriteCycleError,
        OverwriteRepository,
    )
    from dunamodmanager.core.db.repositories.profiles_repo import ProfilesRepository
    from dunamodmanager.core.db.repositories.requirements import RequirementsRepository
    from dunamodmanager.core.db.repositories.tags_repo import TagsRepository
    from dunamodmanager.core.db.repositories.tools_repo import ToolsRepository
    from dunamodmanager.core.db.repositories.updates_repo import UpdatesRepository

_EXPORTS = {
    "ConnectionManager": ("dunamodmanager.core.db.connection", "ConnectionManager"),
    "DatabaseManager": ("dunamodmanager.core.db.manager", "DatabaseManager"),
    "DeployOrderRepository": (
        "dunamodmanager.core.db.repositories.deploy_order_repo",
        "DeployOrderRepository",
    ),
    "ModIdentitiesRepository": (
        "dunamodmanager.core.db.repositories.mod_identities_repo",
        "ModIdentitiesRepository",
    ),
    "ModIdentityConflictError": (
        "dunamodmanager.core.db.repositories.mod_identities_repo",
        "ModIdentityConflictError",
    ),
    "ModsRepository": ("dunamodmanager.core.db.repositories.mods", "ModsRepository"),
    "OverwriteCycleError": (
        "dunamodmanager.core.db.repositories.overwrite_repo",
        "OverwriteCycleError",
    ),
    "OverwriteRepository": (
        "dunamodmanager.core.db.repositories.overwrite_repo",
        "OverwriteRepository",
    ),
    "ProfilesRepository": (
        "dunamodmanager.core.db.repositories.profiles_repo",
        "ProfilesRepository",
    ),
    "RequirementsRepository": (
        "dunamodmanager.core.db.repositories.requirements",
        "RequirementsRepository",
    ),
    "TagsRepository": ("dunamodmanager.core.db.repositories.tags_repo", "TagsRepository"),
    "ToolsRepository": ("dunamodmanager.core.db.repositories.tools_repo", "ToolsRepository"),
    "UpdatesRepository": ("dunamodmanager.core.db.repositories.updates_repo", "UpdatesRepository"),
}

__all__ = [
    "ConnectionManager",
    "DatabaseManager",
    "DeployOrderRepository",
    "ModIdentitiesRepository",
    "ModIdentityConflictError",
    "ModsRepository",
    "OverwriteCycleError",
    "OverwriteRepository",
    "ProfilesRepository",
    "RequirementsRepository",
    "TagsRepository",
    "ToolsRepository",
    "UpdatesRepository",
]


def __getattr__(name: str) -> Any:
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = _EXPORTS[name]
    value = getattr(import_module(module_name), attribute)
    globals()[name] = value
    return value
