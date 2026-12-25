"""Shared persistence feedback helpers for Preferences pages."""

from collections.abc import Callable
from typing import Any

from dunamodmanager.core.config import config
from dunamodmanager.core.i18n import translate
from dunamodmanager.gui.utils.markup import make_plain_toast


def refresh_persistence_banner(win: Any) -> None:
    """Ask a preferences window to refresh its persistence banner when supported."""
    refresh = getattr(win, "_refresh_persistence_banner", None)
    if callable(refresh):
        refresh()


def _show_save_failed_toast(
    win: Any,
    retry_callback: Callable[[], Any],
) -> None:
    if win is None or getattr(win, "_closed", False) or not hasattr(win, "add_toast"):
        return
    toast = make_plain_toast(translate("ui.preferences.general.save_failed_toast"), timeout=6)
    toast.set_button_label(translate("ui.common.retry"))
    toast.connect("button-clicked", lambda _t: retry_callback())
    win.add_toast(toast)


def save_settings_with_feedback(win: Any) -> bool:
    """Persist settings and show a retryable toast when saving fails or is blocked."""
    saved = config.save_settings()
    refresh_persistence_banner(win)
    if saved is not False:
        return True
    _show_save_failed_toast(win, lambda: save_settings_with_feedback(win))
    return False


def save_ui_state_with_feedback(win: Any) -> bool:
    """Persist UI state and show a retryable toast when saving fails or is blocked."""
    saved = config.save_ui_state()
    refresh_persistence_banner(win)
    if saved is not False:
        return True
    _show_save_failed_toast(win, lambda: save_ui_state_with_feedback(win))
    return False
