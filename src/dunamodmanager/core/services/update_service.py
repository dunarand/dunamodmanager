"""Service for checking mod updates, tracking versions, and managing update ignore rules."""

from dunamodmanager.core.api import NexusAPIClient
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.parser import get_game_domain


class UpdateService:
    """Handles update detection, version checks, and update ignore filters."""

    def __init__(self, db: DatabaseManager, api: NexusAPIClient) -> None:
        self.db = db
        self.api = api

    def is_update_ignored(
        self, game_name: str, mod_uid: str, candidate_version: str | None = None
    ) -> bool:
        """Check if updates are ignored for a mod."""
        return self.db.updates.is_mod_update_ignored(
            get_game_domain(game_name), mod_uid, candidate_version
        )

    def set_update_ignored(
        self,
        game_name: str,
        mod_uid: str,
        ignored_version: str = "",
        ignored: bool = True,
    ) -> None:
        """Mark or unmark mod updates as ignored."""
        self.db.updates.set_mod_update_ignored(
            get_game_domain(game_name), mod_uid, ignored_version, ignored
        )

    def get_all_ignored_updates(self, game_name: str) -> dict[str, str]:
        """Get mapping of mod_uid -> ignored_version."""
        return self.db.updates.get_all_ignored_updates(get_game_domain(game_name))
