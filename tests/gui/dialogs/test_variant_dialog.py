# pyright: reportAttributeAccessIssue=false
"""Unit tests for VariantSelectorDialog."""

from unittest.mock import MagicMock

import gi
import pytest

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.gui.models import ModItem  # noqa: E402
from dunamodmanager.gui.variant_dialog import VariantSelectorDialog  # noqa: E402


@pytest.fixture
def mock_parent_window():
    win = Gtk.Window()
    yield win
    win.destroy()


def test_variant_dialog_initialization(mock_parent_window):
    item = ModItem(
        mod_uid="08a14791-9e48-57c1-98f4-efb2b6df2c25",
        source="nexus",
        provider_mod_id="101",
        title="Test Body Mod",
    )
    variants = ["Hyst Body", "Vanilla Body", "Solo Body"]

    applied_variant = None
    applied_profile = None

    def on_apply(v, p):
        nonlocal applied_variant, applied_profile
        applied_variant = v
        applied_profile = p

    dialog = VariantSelectorDialog(
        parent=mock_parent_window,
        mod_item=item,
        variants=variants,
        current_variant="Vanilla Body",
        on_apply_callback=on_apply,
        is_profile_specific=True,
        active_profile_name="Profile A",
    )

    assert dialog._selected_variant == "Vanilla Body"
    assert dialog._profile_switch.get_active() is True
    assert "Profile A" in dialog._profile_switch.get_subtitle()

    # Apply
    dialog._btn_apply.emit("clicked")
    assert applied_variant == "Vanilla Body"
    assert applied_profile is True
    dialog.destroy()


def test_variant_dialog_selection_switch(mock_parent_window):
    item = ModItem(
        mod_uid="7de77ab8-a9ad-530a-a2d0-6818cd9293c6",
        source="nexus",
        provider_mod_id="102",
        title="Test Armor",
    )
    variants = ["Red Variant", "Blue Variant", "Green Variant"]

    applied_variant = None
    applied_profile = None

    def on_apply(v, p):
        nonlocal applied_variant, applied_profile
        applied_variant = v
        applied_profile = p

    dialog = VariantSelectorDialog(
        parent=mock_parent_window,
        mod_item=item,
        variants=variants,
        current_variant="Red Variant",
        on_apply_callback=on_apply,
        is_profile_specific=False,
    )

    # Click on "Green Variant"
    green_check = dialog._check_buttons["Green Variant"]
    green_check.set_active(True)

    assert dialog._selected_variant == "Green Variant"

    # Toggle profile switch
    dialog._profile_switch.set_active(True)

    dialog._btn_apply.emit("clicked")
    assert applied_variant == "Green Variant"
    assert applied_profile is True
    dialog.destroy()


def test_variant_dialog_cancel(mock_parent_window):
    item = ModItem(
        mod_uid="78f2f25b-9833-5654-b6f6-50294bc54538",
        source="nexus",
        provider_mod_id="103",
        title="Test Mod",
    )
    on_cancel = MagicMock()

    dialog = VariantSelectorDialog(
        parent=mock_parent_window,
        mod_item=item,
        variants=["V1", "V2"],
        on_cancel_callback=on_cancel,
    )

    dialog._on_cancel(MagicMock())
    on_cancel.assert_called_once()
    dialog.destroy()
