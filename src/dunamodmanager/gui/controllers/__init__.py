"""GUI controllers package with lazy submodule exports."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.gui.controllers.base import BaseController
    from dunamodmanager.gui.controllers.game_launcher import GameLauncher
    from dunamodmanager.gui.controllers.keybinds import KeybindsController
    from dunamodmanager.gui.controllers.mod_actions import ModActionsController
    from dunamodmanager.gui.controllers.mod_sync import ModSyncController
    from dunamodmanager.gui.controllers.navigation import NavigationController
    from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

_EXPORTS: dict[str, tuple[str, str]] = {
    "BaseController": ("dunamodmanager.gui.controllers.base", "BaseController"),
    "GameLauncher": ("dunamodmanager.gui.controllers.game_launcher", "GameLauncher"),
    "KeybindsController": ("dunamodmanager.gui.controllers.keybinds", "KeybindsController"),
    "ModActionsController": ("dunamodmanager.gui.controllers.mod_actions", "ModActionsController"),
    "ModSyncController": ("dunamodmanager.gui.controllers.mod_sync", "ModSyncController"),
    "NavigationController": ("dunamodmanager.gui.controllers.navigation", "NavigationController"),
    "UpdateCheckController": (
        "dunamodmanager.gui.controllers.update_checker",
        "UpdateCheckController",
    ),
}

__all__ = [
    "BaseController",
    "GameLauncher",
    "KeybindsController",
    "ModActionsController",
    "ModSyncController",
    "NavigationController",
    "UpdateCheckController",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__})
