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
from dunamodmanager.gui.components.troubleshooting.resolution_step_view import (  # noqa: E402
    ResolutionStepView,
)
from tests.async_helpers import find_widgets  # noqa: E402


@pytest.mark.parametrize(
    "action_type", [ResolutionActionType.NAVIGATE_VIEW, ResolutionActionType.OPEN_URL]
)
def test_navigation_action_opens_destination(action_type: ResolutionActionType) -> None:
    action = ResolutionAction(type=action_type, label="Open destination", target="test_view")
    execute = Mock()
    view = ResolutionStepView("Advice", TroubleshootSeverity.INFO, "", [action], execute)

    buttons = find_widgets(view.action_rows[0], Gtk.Button)
    assert len(buttons) == 1
    assert buttons[0].get_label() == translate("ui.troubleshooting.resolution.open")
    buttons[0].emit("clicked")
    execute.assert_called_once_with(action)
