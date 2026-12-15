from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from dunamodmanager.core import config as config_module
from dunamodmanager.gui.utils import async_helpers

if TYPE_CHECKING:
    from dunamodmanager.core.manager import ModManager
    from dunamodmanager.gui.main_window import MainWindow
    from dunamodmanager.gui.models import ModItem

logger = logging.getLogger(__name__)


def get_config() -> Any:
    """Return the active application configuration."""
    return config_module.config


def get_active_game_id(default: str = "") -> str:
    """Return the currently active game identifier."""
    cfg = get_config()
    if hasattr(cfg, "get_active_game_id") and callable(cfg.get_active_game_id):
        res = cfg.get_active_game_id(default)
        if isinstance(res, str) and res:
            return res
    attr = getattr(cfg, "active_game_id", None)
    if isinstance(attr, str) and attr:
        return attr
    return default


def run_in_background(*args: Any, **kwargs: Any) -> Any:
    """Run an asynchronous task via the shared GUI background runner."""
    return async_helpers.run_in_background(*args, **kwargs)


def begin_window_busy(window: Any) -> None:
    """Hold the window's header spinner visible while an operation runs."""
    if window is None or getattr(window, "_subscriptions_cleaned", False) is True:
        return
    if hasattr(window, "begin_busy"):
        window.begin_busy()
    elif hasattr(window, "spinner") and window.spinner is not None:
        window.spinner.start()


def end_window_busy(window: Any) -> None:
    """Release one operation's reference to the window's header spinner."""
    if window is None or getattr(window, "_subscriptions_cleaned", False) is True:
        return
    if hasattr(window, "end_busy"):
        window.end_busy()
    elif hasattr(window, "spinner") and window.spinner is not None:
        window.spinner.stop()


class ControllerAccessMixin:
    """Zero-init-safe shared controller accessors for BaseController and action mixins."""

    window: MainWindow

    @property
    def manager(self) -> ModManager:
        cached = getattr(self, "_manager", None)
        if cached is not None:
            return cached
        return self.window.manager

    @manager.setter
    def manager(self, value: ModManager) -> None:
        self._manager = value

    @property
    def db(self) -> Any:
        return self.manager.db

    def _begin_busy(self) -> None:
        begin_window_busy(getattr(self, "window", None))

    def _end_busy(self) -> None:
        end_window_busy(getattr(self, "window", None))

    def show_toast(self, message: str) -> None:
        self.window.show_toast(message)

    def _get_selected_mods(self) -> list[ModItem]:
        return self.window._get_selected_mods()

    def _get_mod_item_by_id(self, target_id: str) -> ModItem | None:
        return self.window._get_mod_item_by_id(target_id)

    def get_mod_item_by_id(self, mod_uid: str) -> ModItem | None:
        return self.window.get_mod_item_by_id(mod_uid)

    def _resolve_target_items(self, target_id: str) -> list[ModItem]:
        if target_id == "BATCH":
            return [item for item in self.window._get_selected_mods() if item is not None]
        item = self.window._get_mod_item_by_id(target_id)
        return [item] if item is not None else []


class BaseController(ControllerAccessMixin):
    """Base controller with typed window reference and helper shortcuts."""

    def __init__(self, window: MainWindow) -> None:
        self.window = window
        self._manager: ModManager | None = None
