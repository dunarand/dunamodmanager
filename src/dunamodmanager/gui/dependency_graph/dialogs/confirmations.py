from typing import Any

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk

from dunamodmanager.core.i18n import translate
from dunamodmanager.core.models import ModTier


def confirm_toggle_tier(
    parent: Gtk.Window,
    mod_name: str,
    tier: str | ModTier,
    enable: bool | None = None,
    on_confirmed: Any = None,
    on_cancelled: Any = None,
    *,
    will_be: bool | None = None,
) -> None:
    """Prompt user before toggling Core / Engine or Shared Utility tier status."""
    is_enabled = enable if enable is not None else (will_be if will_be is not None else False)
    tier_name = (
        translate("ui.dependency_graph.actions.toasts.status_core_engine")
        if tier == ModTier.ENGINE
        else translate("ui.dependency_graph.actions.toasts.status_shared_utility")
    )
    if is_enabled:
        heading = translate(
            "ui.dependency_graph.confirm_tier.mark_heading",
            name=mod_name,
            tier=tier_name,
        )
        body = translate(
            "ui.dependency_graph.confirm_tier.mark_body",
            name=mod_name,
            tier=tier_name,
            tier_lower=tier_name.lower(),
        )
        confirm_label = translate(
            "ui.dependency_graph.confirm_tier.mark_button",
            tier=tier_name,
        )
        appearance = Adw.ResponseAppearance.SUGGESTED
    else:
        heading = translate(
            "ui.dependency_graph.confirm_tier.demote_heading",
            name=mod_name,
            tier=tier_name,
        )
        body = translate(
            "ui.dependency_graph.confirm_tier.demote_body",
            name=mod_name,
            tier=tier_name,
        )
        confirm_label = translate("ui.dependency_graph.confirm_tier.demote_button")
        appearance = Adw.ResponseAppearance.DESTRUCTIVE

    dialog = Adw.AlertDialog.new(
        heading,
        body,
    )
    dialog.add_response("cancel", translate("ui.common.cancel"))
    dialog.add_response("confirm", confirm_label)
    dialog.set_response_appearance("confirm", appearance)
    dialog.set_default_response("cancel")
    dialog.set_close_response("cancel")

    def _on_response(_dlg: Any, response: str) -> None:
        if response == "confirm":
            if on_confirmed:
                on_confirmed()
        elif on_cancelled:
            on_cancelled()

    dialog.connect("response", _on_response)
    dialog.present(parent)
