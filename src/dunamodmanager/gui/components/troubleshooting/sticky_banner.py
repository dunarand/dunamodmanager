"""Sticky banner notifying user of an active troubleshooting session across all views."""

from __future__ import annotations

import logging
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # type: ignore

from dunamodmanager.core.i18n import translate, translate_markup

logger = logging.getLogger(__name__)


class TroubleshootingStickyBanner(Gtk.Box):
    """
    Global sticky banner attached to MainWindow.
    Remains visible across all tabs during an active troubleshooting session.
    """

    def __init__(
        self,
        on_return_to_wizard: Callable[[], None] | None = None,
        on_revert_and_exit: Callable[[], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, **kwargs)
        self.on_return_to_wizard = on_return_to_wizard
        self.on_revert_and_exit = on_revert_and_exit

        self.banner = Adw.Banner()
        self.banner.set_button_label(translate("ui.troubleshooting.sticky_banner.return_btn"))
        self.banner.set_revealed(False)
        self.banner.set_use_markup(True)
        self.banner.connect("button-clicked", self._on_button_clicked)
        self.append(self.banner)

    def _on_button_clicked(self, *_: Any) -> None:
        """Return to the active Troubleshooting Assistant session."""
        if self.on_return_to_wizard:
            try:
                self.on_return_to_wizard()
            except Exception as e:
                logger.error("Error returning to wizard: %s", e)

    def show_session(self, step_summary: str) -> None:
        """Display banner with updated session progress."""
        self.banner.set_title(
            translate_markup("ui.troubleshooting.sticky_banner.title", summary=step_summary)
        )
        self.banner.set_revealed(True)

    def hide_session(self) -> None:
        """Hide banner when troubleshooting is inactive."""
        self.banner.set_revealed(False)

    def get_revealed(self) -> bool:
        """Return whether the banner is currently revealed."""
        return self.banner.get_revealed()

    def get_button_label(self) -> str | None:
        """Return button label."""
        return self.banner.get_button_label()

    def get_title(self) -> str | None:
        """Return title markup."""
        return self.banner.get_title()

    def get_use_markup(self) -> bool:
        """Return whether markup is enabled."""
        return self.banner.get_use_markup()
