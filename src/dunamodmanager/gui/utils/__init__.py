"""GUI utilities for asynchronous tasks, debouncing, and desktop integration."""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dunamodmanager.gui.utils.async_helpers import (
        DebounceTimer,
        run_in_background,
    )
    from dunamodmanager.gui.utils.desktop import (
        launch_game_process,
        open_path,
        open_url,
        reveal_in_file_manager,
        show_in_file_manager,
    )
    from dunamodmanager.gui.utils.keybindings import bind_escape_to_close
    from dunamodmanager.gui.utils.markup import (
        safe_markup,
        safe_markup_escape,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "run_in_background": "dunamodmanager.gui.utils.async_helpers",
    "DebounceTimer": "dunamodmanager.gui.utils.async_helpers",
    "open_url": "dunamodmanager.gui.utils.desktop",
    "open_path": "dunamodmanager.gui.utils.desktop",
    "reveal_in_file_manager": "dunamodmanager.gui.utils.desktop",
    "show_in_file_manager": "dunamodmanager.gui.utils.desktop",
    "launch_game_process": "dunamodmanager.gui.utils.desktop",
    "safe_markup": "dunamodmanager.gui.utils.markup",
    "safe_markup_escape": "dunamodmanager.gui.utils.markup",
    "bind_escape_to_close": "dunamodmanager.gui.utils.keybindings",
}


def __getattr__(name: str) -> Any:
    if name in _LAZY_EXPORTS:
        module = importlib.import_module(_LAZY_EXPORTS[name])
        val = getattr(module, name)
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


__all__ = [
    "run_in_background",
    "DebounceTimer",
    "open_url",
    "open_path",
    "reveal_in_file_manager",
    "show_in_file_manager",
    "launch_game_process",
    "safe_markup",
    "safe_markup_escape",
    "bind_escape_to_close",
]
