"""Unit tests for TroubleshootingStickyBanner."""

from unittest.mock import MagicMock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402  # type: ignore

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.gui.components.troubleshooting.sticky_banner import (  # noqa: E402
    TroubleshootingStickyBanner,
)


def test_sticky_banner_initialization() -> None:
    """Test initial hidden state and button label of sticky banner."""
    on_return = MagicMock()
    banner = TroubleshootingStickyBanner(on_return_to_wizard=on_return)

    assert isinstance(banner, Gtk.Box)
    assert isinstance(banner.banner, Adw.Banner)
    assert not banner.get_revealed()
    assert banner.get_button_label() == translate("ui.troubleshooting.sticky_banner.return_btn")
    assert banner.get_use_markup() is True


def test_sticky_banner_show_and_hide() -> None:
    """Test showing and hiding banner with markup."""
    banner = TroubleshootingStickyBanner()

    banner.show_session("Stage: Bisection & Validation")
    assert banner.get_revealed() is True
    title = banner.get_title()
    assert title is not None
    assert "Troubleshooting Active:" in title
    assert "Stage: Bisection &amp; Validation" in title  # Escaped Pango markup

    banner.hide_session()
    assert banner.get_revealed() is False


def test_sticky_banner_button_click() -> None:
    """Test clicking banner button calls on_return_to_wizard callback."""
    on_return = MagicMock()
    banner = TroubleshootingStickyBanner(on_return_to_wizard=on_return)

    banner._on_button_clicked()
    on_return.assert_called_once()
