"""Cached mod state used by menu presentation and lifecycle dispatch."""

from typing import TYPE_CHECKING

from dunamodmanager.core.models import ModStatus

if TYPE_CHECKING:
    from dunamodmanager.gui.models import ModItem


def state_actions_for_mod(item: "ModItem", is_viewing_inactive: bool = False) -> set[str]:
    """Return supported lifecycle actions without querying storage or changing the item."""
    if not item.active_file_name:
        return set()

    status = item.active_status
    active = status in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
    if is_viewing_inactive:
        return {"disable"} if active else {"enable"}

    if item.is_tool and item.is_isolated_tool:
        return {"disable"} if active else {"enable"}

    actions: set[str] = set()
    if active:
        actions.add("disable")
    if status in (ModStatus.DOWNLOADED, ModStatus.STAGED, ModStatus.DISABLED):
        actions.add("enable")
    if status == ModStatus.DOWNLOADED and not item.is_tool:
        actions.add("stage")
    if status in (ModStatus.STAGED, ModStatus.ENABLED, ModStatus.DISABLED, ModStatus.ACTIVE_TOOL):
        actions.add("unstage")
    return actions
