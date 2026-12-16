"""In-memory draft session for isolated mod profile viewing and editing."""

from typing import Any

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.models.mod_identity import normalize_mod_uid


class ProfileDraftSession:
    """Manages uncommitted, in-memory mod status changes when previewing an inactive profile.

    Decouples UI browsing and draft state configuration from physical disk deployment
    and persistent database writes until explicitly saved or deployed.
    """

    def __init__(
        self,
        game_id: str,
        profile_id: str,
        profile_name: str,
        initial_states: dict[str, dict[str, Any] | str] | None = None,
    ) -> None:
        self.game_id = game_id
        self.profile_id = profile_id
        self.profile_name = profile_name

        # Normalize initial states: file_name -> status string
        self.original_states: dict[str, str] = {}
        self.mod_uid_map: dict[str, str] = {}
        if initial_states:
            for fn, val in initial_states.items():
                if isinstance(val, dict):
                    self.original_states[fn] = str(val.get("status") or ModStatus.DOWNLOADED)
                    if "mod_uid" in val and val["mod_uid"]:
                        self.mod_uid_map[fn] = normalize_mod_uid(val["mod_uid"])
                else:
                    self.original_states[fn] = str(val)

        self.draft_states: dict[str, str] = dict(self.original_states)

    def record_mod_uid(self, file_name: str, mod_uid: str) -> None:
        """Associate a mod_uid with a file_name for database export."""
        if file_name and mod_uid:
            self.mod_uid_map[file_name] = normalize_mod_uid(mod_uid)

    def get_status(self, file_name: str, fallback: str = ModStatus.DOWNLOADED) -> str:
        """Get the current draft status of a mod file."""
        return self.draft_states.get(file_name, self.original_states.get(file_name, fallback))

    def set_status(self, file_name: str, status: str, mod_uid: str | None = None) -> None:
        """Explicitly set draft status for a mod file."""
        if mod_uid:
            self.record_mod_uid(file_name, mod_uid)
        self.draft_states[file_name] = str(status)

    def toggle_mod(
        self, file_name: str, mod_uid: str | None = None, current_status: str | None = None
    ) -> str:
        """Toggle mod between Enabled and Disabled in memory without disk or DB operations."""
        current = current_status or self.get_status(file_name)
        new_status = (
            ModStatus.DISABLED
            if current in (ModStatus.ENABLED, ModStatus.ACTIVE_TOOL)
            else ModStatus.ENABLED
        )
        if mod_uid:
            self.record_mod_uid(file_name, mod_uid)
        self.draft_states[file_name] = str(new_status)
        return str(new_status)

    @property
    def is_dirty(self) -> bool:
        """Check if draft states differ from original states."""
        return self.dirty_count > 0

    @property
    def dirty_count(self) -> int:
        """Count the number of files with uncommitted status changes."""
        count = 0
        all_keys = set(self.original_states.keys()) | set(self.draft_states.keys())
        for k in all_keys:
            orig = self.original_states.get(k, ModStatus.DOWNLOADED)
            draft = self.draft_states.get(k, ModStatus.DOWNLOADED)
            if orig != draft:
                count += 1
        return count

    def reset(self) -> None:
        """Discard all in-memory changes and restore original states."""
        self.draft_states = dict(self.original_states)

    def mark_saved(self, saved_states: dict[str, str] | None = None) -> None:
        """Mark persisted draft states as the new baseline after saving to DB."""
        if saved_states is None:
            self.original_states = dict(self.draft_states)
        else:
            self.original_states = dict(saved_states)

    def export_states_for_db(self) -> list[dict[str, str]]:
        """Export draft states as rows for mod_profile_states table."""
        rows = []
        for file_name, status in self.draft_states.items():
            mod_uid = self.mod_uid_map[file_name]
            rows.append(
                {
                    "mod_uid": mod_uid,
                    "file_name": file_name,
                    "status": status,
                }
            )
        return rows
