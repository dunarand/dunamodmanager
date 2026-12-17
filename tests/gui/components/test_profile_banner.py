"""Unit tests for ProfileViewingBanner."""

from unittest.mock import MagicMock

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402  # type: ignore

from dunamodmanager.gui.components.profile_banner import ProfileViewingBanner  # noqa: E402


def test_profile_viewing_banner_callbacks() -> None:
    """Test clicking Activate & Deploy and Return triggers registered callbacks."""
    on_activate = MagicMock()
    on_return = MagicMock()

    banner = ProfileViewingBanner(on_activate=on_activate, on_return=on_return)
    assert isinstance(banner, Gtk.Box)
    assert not banner.revealer.get_reveal_child()

    # Show banner
    banner.show_banner("test_p1", "Speedrun", "Default")
    assert banner.revealer.get_reveal_child()
    assert banner.get_visible()
    assert "Speedrun" in banner.lbl_info.get_text()

    # Trigger clicks
    banner.btn_activate.emit("clicked")
    on_activate.assert_called_once()

    banner.btn_return.emit("clicked")
    on_return.assert_called_once()

    # Hide banner collapses revealer and hides once child-revealed settles (no wall-clock timers)
    banner.hide_banner()
    assert not banner.revealer.get_reveal_child()
    assert banner._hide_timeout_id == 0
    assert not banner.get_visible()
    banner.cleanup()


def test_profile_viewing_banner_does_not_double_escape_special_characters() -> None:
    """Profile names containing apostrophes and ampersands render verbatim without entity leaks."""
    banner = ProfileViewingBanner()
    banner.show_banner("p_special", "Bob's & Alice's", "Main & Default", dirty_count=0)
    rendered = banner.lbl_info.get_text()
    assert "Bob's & Alice's" in rendered
    assert "Main & Default" in rendered
    assert "&amp;" not in rendered
    assert "&apos;" not in rendered

    banner.update_dirty_status(3)
    rendered_dirty = banner.lbl_info.get_text()
    assert "Bob's & Alice's" in rendered_dirty
    assert "&amp;" not in rendered_dirty
    assert "&apos;" not in rendered_dirty

    banner.hide_banner()
    assert not banner.revealer.get_reveal_child()
    assert not banner.get_visible()
    # Re-showing restores visibility cleanly
    banner.show_banner("p_special", "Bob's & Alice's", "Main & Default", dirty_count=0)
    assert banner.get_visible()
    assert banner.revealer.get_reveal_child()
    banner.cleanup()
