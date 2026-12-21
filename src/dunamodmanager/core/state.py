"""Application runtime state management.

Complies with XDG Base Directory specification (XDG_STATE_HOME):
Persists dynamic runtime state in ~/.local/state/dunamodmanager/state.json,
keeping user configuration files (~/.config/dunamodmanager/) strictly uncontaminated.
"""

import copy
import json
import logging
import math
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.paths import STATE_FILENAME
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue

logger = logging.getLogger(__name__)

XDG_STATE_HOME = Path(os.getenv("XDG_STATE_HOME", Path.home() / ".local" / "state"))


def get_xdg_state_home() -> Path:
    return Path(os.getenv("XDG_STATE_HOME", XDG_STATE_HOME))


class StateManager:
    """Manages dynamic application runtime state and session state persistence."""

    def __init__(self, state_dir: Path | None = None, *, read_only: bool = False) -> None:
        self.read_only = read_only
        self.state_dir = state_dir or (get_xdg_state_home() / APP_NAME)
        self.state_path = self.state_dir / STATE_FILENAME

        self.active_game_id: str | None = None
        self.last_update_check_timestamp: float = 0.0
        self.ui_state: dict[str, Any] = {}
        self._extra_state: dict[str, Any] = {}
        self._state_load_failed = False
        self.persistence_queue: JsonPersistenceQueue | None = None

        self._lock = threading.RLock()
        if not read_only:
            self._ensure_dirs()
        self.load_state()

    def _ensure_dirs(self) -> None:
        """Ensure state directory exists."""
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def load_state(self) -> None:
        """Load state; a failed load blocks writes until a successful reload."""
        if self.read_only:
            from dunamodmanager.core.i18n import translate
            from dunamodmanager.core.observation import ObservationError, load_mapping

            data = load_mapping(self.state_path, missing_ok=True)
            active = data.get("active_game_id")
            timestamp = data.get("last_update_check_timestamp", 0.0)
            ui = data.get("ui_state", {})
            if (
                (active is not None and not isinstance(active, str))
                or isinstance(timestamp, bool)
                or not isinstance(timestamp, (int, float))
                or not math.isfinite(timestamp)
                or not isinstance(ui, dict)
            ):
                raise ObservationError(
                    "invalid_configuration",
                    translate("cli.inspect.invalid_configuration"),
                    {"path": str(self.state_path)},
                )
            self.active_game_id = active
            self.last_update_check_timestamp = float(timestamp)
            self.ui_state = ui
            self._extra_state = {
                k: v
                for k, v in data.items()
                if k not in {"active_game_id", "last_update_check_timestamp", "ui_state"}
            }
            return
        with self._lock:
            if self.persistence_queue is not None:
                self.persistence_queue.flush()
            self._state_load_failed = True
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("expected a state object")

                raw_timestamp = data.get("last_update_check_timestamp", 0.0)
                if isinstance(raw_timestamp, bool):
                    raise TypeError("boolean timestamp is not valid")
                timestamp = float(raw_timestamp)
                if not math.isfinite(timestamp):
                    raise ValueError("non-finite last_update_check_timestamp")
                self.active_game_id = data.get("active_game_id")
                self.last_update_check_timestamp = timestamp
                self.ui_state = data.get("ui_state", {})
                if not isinstance(self.ui_state, dict):
                    self.ui_state = {}

                # Preserve any extra dynamic state fields
                known_keys = {"active_game_id", "last_update_check_timestamp", "ui_state"}
                self._extra_state = {k: v for k, v in data.items() if k not in known_keys}
                self._state_load_failed = False
            except FileNotFoundError:
                self.active_game_id = None
                self.last_update_check_timestamp = 0.0
                self.ui_state = {}
                self._extra_state = {}
                self._state_load_failed = False
            except (OSError, ValueError, TypeError) as e:
                logger.error("Failed to load state from %s: %s", self.state_path, e, exc_info=True)

    def save_state(self) -> None:
        """Persist dynamic runtime state atomically to state.json."""
        if self.read_only:
            raise PermissionError("read-only state")
        with self._lock:
            if self._state_load_failed:
                logger.error(
                    "Refusing to overwrite state after a failed load from %s; "
                    "repair the file and reload state before saving",
                    self.state_path,
                )
                return
            data = dict(self._extra_state)
            data.update(
                {
                    "active_game_id": self.active_game_id,
                    "last_update_check_timestamp": self.last_update_check_timestamp,
                    "ui_state": self.ui_state,
                }
            )
            try:
                if self.persistence_queue is not None:
                    self.persistence_queue.submit(self.state_path, data)
                else:
                    atomic_write_json(self.state_path, data, indent=4, lock=self._lock)
            except OSError as e:
                logger.error("Failed to save state to %s: %s", self.state_path, e, exc_info=True)

    def flush_background_persistence(self) -> None:
        """Drain pending writes before releasing the writer, serializing new saves."""
        with self._lock:
            if self.persistence_queue is not None:
                try:
                    self.persistence_queue.close()
                finally:
                    self.persistence_queue = None

    def get_active_game_id(self, default: str = "") -> str:
        """Return active game ID from state or fallback default."""
        with self._lock:
            return self.active_game_id if self.active_game_id is not None else default

    def get_runtime_section(self, key: str) -> dict[str, Any] | None:
        """Read detached service state without exposing the shared state mapping."""
        with self._lock:
            value = self._extra_state.get(key)
            if value is not None and not isinstance(value, dict):
                raise ValueError(f"Invalid runtime section: {key}")
            return copy.deepcopy(value)

    def save_runtime_section(self, key: str, value: dict[str, Any]) -> None:
        """Persist a service journal from its worker, reporting write failures."""
        if self.read_only:
            raise PermissionError("read-only state")
        copied_value = copy.deepcopy(value)
        json.dumps(copied_value)
        confirmation = None
        sentinel = object()
        previous: Any = sentinel
        with self._lock:
            if self._state_load_failed:
                raise ValueError("Cannot overwrite state after a failed load")
            previous = self._extra_state.get(key, sentinel)
            self._extra_state[key] = copied_value
            data = copy.deepcopy(self._extra_state)
            data.update(
                active_game_id=self.active_game_id,
                last_update_check_timestamp=self.last_update_check_timestamp,
                ui_state=copy.deepcopy(self.ui_state),
            )
            try:
                if self.persistence_queue is not None:
                    confirmation = self.persistence_queue.submit(
                        self.state_path, data, confirm=True
                    )
                    assert confirmation is not None
                else:
                    atomic_write_json(self.state_path, data, indent=4, lock=self._lock)
            except Exception:
                if previous is sentinel:
                    self._extra_state.pop(key, None)
                else:
                    self._extra_state[key] = previous
                raise
        if confirmation is not None:
            try:
                confirmation.result()
            except Exception:
                with self._lock:
                    if self._extra_state.get(key) is copied_value:
                        if previous is sentinel:
                            self._extra_state.pop(key, None)
                        else:
                            self._extra_state[key] = previous
                raise

    def set_active_game_id(self, game_id: str | None, auto_save: bool = True) -> None:
        """Update active game ID and optionally persist immediately."""
        if self.read_only:
            raise PermissionError("read-only state")
        with self._lock:
            self.active_game_id = game_id
            if auto_save:
                self.save_state()

    def set_last_update_check_timestamp(self, timestamp: float, auto_save: bool = True) -> None:
        """Update last update check timestamp."""
        if self.read_only:
            raise PermissionError("read-only state")
        with self._lock:
            self.last_update_check_timestamp = timestamp
            if auto_save:
                self.save_state()

    def get_ui_state(self, key: str, default: Any = None) -> Any:
        """Retrieve a specific UI state preference."""
        with self._lock:
            return self.ui_state.get(key, default)

    def set_ui_state(self, key: str, value: Any, auto_save: bool = True) -> None:
        """Set a specific UI state preference."""
        if self.read_only:
            raise PermissionError("read-only state")
        with self._lock:
            self.ui_state[key] = value
            if auto_save:
                self.save_state()

    def update_ui_state(self, updates: dict[str, Any], auto_save: bool = True) -> None:
        """Batch update multiple UI state preferences."""
        if self.read_only:
            raise PermissionError("read-only state")
        with self._lock:
            self.ui_state.update(updates)
            if auto_save:
                self.save_state()


if TYPE_CHECKING:
    state: StateManager

_state_lock = threading.RLock()


def __getattr__(name: str) -> StateManager:
    if name != "state":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _state_lock:
        value = globals().get(name)
        if value is None:
            value = StateManager()
            globals()[name] = value
        return value
