from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from dunamodmanager.gui.controllers.base import BaseController
from dunamodmanager.gui.controllers.mod_actions.deletion import DeletionActionsMixin
from dunamodmanager.gui.controllers.mod_actions.dependencies import DependencyActionsMixin
from dunamodmanager.gui.controllers.mod_actions.ingestion import IngestionActionsMixin
from dunamodmanager.gui.controllers.mod_actions.lifecycle import LifecycleActionsMixin
from dunamodmanager.gui.controllers.mod_actions.navigation import NavigationActionsMixin
from dunamodmanager.gui.controllers.mod_actions.nexus import NexusActionsMixin
from dunamodmanager.gui.controllers.mod_actions.tags import TagsActionsMixin
from dunamodmanager.gui.controllers.mod_actions.versioning import VersionActionsMixin

if TYPE_CHECKING:
    from dunamodmanager.gui.main_window import MainWindow

logger = logging.getLogger(__name__)


class ModActionsController(
    BaseController,
    LifecycleActionsMixin,
    DeletionActionsMixin,
    VersionActionsMixin,
    TagsActionsMixin,
    NexusActionsMixin,
    DependencyActionsMixin,
    NavigationActionsMixin,
    IngestionActionsMixin,
):
    """Unified controller extracting mod lifecycle, deletion, versioning, tags,
    nexus actions, dependencies, and external navigation into specialized mixins.
    """

    def __init__(self, window: MainWindow) -> None:
        super().__init__(window)

    def cleanup(self) -> None:
        """Cancel pending debounce and timer sources."""
        for confirmation in tuple(getattr(self, "_bethesda_confirmations", ())):
            confirmation.cancel()
        if hasattr(self, "_bethesda_confirmations"):
            self._bethesda_confirmations.clear()
        if getattr(self, "_collision_debounce_source_id", 0) != 0:
            try:
                from gi.repository import GLib

                GLib.source_remove(self._collision_debounce_source_id)
            except Exception as e:
                logger.debug("GLib source remove failed during cleanup: %s", e)
            self._collision_debounce_source_id = 0


__all__ = [
    "DeletionActionsMixin",
    "DependencyActionsMixin",
    "LifecycleActionsMixin",
    "ModActionsController",
    "NavigationActionsMixin",
    "NexusActionsMixin",
    "TagsActionsMixin",
    "VersionActionsMixin",
]
