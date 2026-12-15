"""Tests for resolution action presentation and execution."""

from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "4.0")
from gi.repository import Gtk  # noqa: E402

from dunamodmanager.core.i18n import translate  # noqa: E402
from dunamodmanager.core.troubleshooting.models import (  # noqa: E402
    ResolutionAction,
    ResolutionActionType,
    TroubleshootSeverity,
)
from dunamodmanager.gui import symbolic_icons as icons  # noqa: E402
from dunamodmanager.gui.components.troubleshooting.resolution_step_view import (  # noqa: E402
    ResolutionStepView,
)


def _descendants(widget: Gtk.Widget) -> list[Gtk.Widget]:
    children = []
    child = widget.get_first_child()
    while child is not None:
        children.append(child)
        children.extend(_descendants(child))
        child = child.get_next_sibling()
    return children


@pytest.mark.parametrize(
    "action_type", [ResolutionActionType.NAVIGATE_VIEW, ResolutionActionType.OPEN_URL]
)
def test_navigation_action_opens_destination(action_type: ResolutionActionType) -> None:
    action = ResolutionAction(type=action_type, label="Open destination", target="test_view")
    execute = Mock()
    view = ResolutionStepView("Advice", TroubleshootSeverity.INFO, "", [action], execute)

    buttons = [w for w in _descendants(view.action_rows[0]) if isinstance(w, Gtk.Button)]
    assert len(buttons) == 1
    assert buttons[0].get_label() == translate("ui.troubleshooting.resolution.open")
    buttons[0].emit("clicked")
    execute.assert_called_once_with(action)


def test_informational_diagnosis_does_not_imply_success() -> None:
    view = ResolutionStepView("Advice", TroubleshootSeverity.INFO, "", [], Mock())
    images = [w for w in _descendants(view) if isinstance(w, Gtk.Image)]
    assert len(images) == 1
    assert images[0].get_icon_name() == icons.INFORMATION
    assert not images[0].has_css_class("success")
