"""Application runtime state management.

Complies with XDG Base Directory specification (XDG_STATE_HOME):
Persists dynamic runtime state in ~/.local/state/dunamodmanager/state.json,
keeping user configuration files (~/.config/dunamodmanager/) strictly uncontaminated.
"""

import copy
import json
import logging
import math
import threading
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.paths import STATE_FILENAME
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue
from dunamodmanager.core.utils.xdg import xdg_state_home

logger = logging.getLogger(__name__)

_KNOWN_STATE_KEYS = frozenset({"active_game_id", "last_update_check_timestamp", "ui_state"})
_persistence_locks_guard = threading.Lock()
_persistence_locks: weakref.WeakKeyDictionary["StateManager", threading.Lock] = (
    weakref.WeakKeyDictionary()
)
_listener_states: weakref.WeakKeyDictionary[
    "StateManager", tuple[threading.Lock, list[Callable[[], None]]]
] = weakref.WeakKeyDictionary()


def _get_persistence_lock(manager: "StateManager") -> threading.Lock:
    """Return the leaf lock shared with the persistence worker for manager."""
    with _persistence_locks_guard:
        lock = _persistence_locks.get(manager)
        if lock is None:
            lock = threading.Lock()
            _persistence_locks[manager] = lock
        return lock


def _get_listener_state(
    manager: "StateManager",
) -> tuple[threading.Lock, list[Callable[[], None]]]:
    """Return the lock and listener list associated with manager."""
    with _persistence_locks_guard:
        entry = _listener_states.get(manager)
        if entry is None:
            entry = (threading.Lock(), [])
            _listener_states[manager] = entry
        return entry


XDG_STATE_HOME = xdg_state_home()


def get_xdg_state_home() -> Path:
    return xdg_state_home()


def _validate_state_payload(
    data: dict[str, Any],
) -> tuple[str | None, float, dict[str, Any], dict[str, Any]]:
    active = data.get("active_game_id")
    raw_timestamp = data.get("last_update_check_timestamp", 0.0)
    ui = data.get("ui_state", {})
    if active is not None and not isinstance(active, str):
        raise ValueError("active_game_id must be a string or null")
    if isinstance(raw_timestamp, bool) or not isinstance(raw_timestamp, (int, float)):
        raise TypeError("last_update_check_timestamp must be a finite number")
    timestamp = float(raw_timestamp)
    if not math.isfinite(timestamp):
        raise ValueError("non-finite last_update_check_timestamp")
    if not isinstance(ui, dict):
        raise ValueError("ui_state must be a JSON object")
    extra = {k: v for k, v in data.items() if k not in _KNOWN_STATE_KEYS}
    return active, timestamp, ui, extra


def _validate_json_serializable(value: Any) -> None:
    json.dumps(value, allow_nan=False)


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
        self._state_dirty = False
        self._last_save_error: Exception | None = None
        self._save_generation = 0
        self.persistence_queue: JsonPersistenceQueue | None = None

        self._lock = threading.RLock()
        if not read_only:
            self._ensure_dirs()
        self.load_state()

    @property
    def load_failed(self) -> bool:
        """Return True when the last load failed and writes are blocked."""
        with self._lock:
            return self._state_load_failed

    @property
    def is_dirty(self) -> bool:
        """Return True when in-memory state has not yet been durably saved."""
        with _get_persistence_lock(self):
            return self._state_dirty

    @property
    def last_save_error(self) -> Exception | None:
        """Return the last unresolved persistence error for state.json, if any."""
        with _get_persistence_lock(self):
            return self._last_save_error

    def _ensure_dirs(self) -> None:
        """Ensure state directory exists."""
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def _build_snapshot(
        self,
        active_game_id: str | None,
        last_update_check_timestamp: float,
        ui_state: dict[str, Any],
        *,
        section_override: tuple[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with _get_persistence_lock(self):
            data = copy.deepcopy(self._extra_state)
        if section_override is not None:
            section_key, section_value = section_override
            data[section_key] = copy.deepcopy(section_value)
        data["active_game_id"] = active_game_id
        data["last_update_check_timestamp"] = last_update_check_timestamp
        data["ui_state"] = copy.deepcopy(ui_state)
        return data

    def add_persistence_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener invoked after persistence error, recovery, or reload changes."""
        lock, listeners = _get_listener_state(self)
        with lock:
            if callback not in listeners:
                listeners.append(callback)
        return lambda: self.remove_persistence_listener(callback)

    def remove_persistence_listener(self, callback: Callable[[], None]) -> None:
        """Unregister a previously registered persistence listener."""
        lock, listeners = _get_listener_state(self)
        with lock:
            try:
                listeners.remove(callback)
            except ValueError:
                return

    def _notify_persistence_listeners(self) -> None:
        """Invoke registered persistence listeners outside state and persistence locks."""
        lock, listeners = _get_listener_state(self)
        with lock:
            snapshot = list(listeners)
        for callback in snapshot:
            try:
                callback()
            except Exception as err:
                logger.error("State persistence listener failed: %s", err, exc_info=True)

    def _write_state_sync(self, data: dict[str, Any], *, notify: bool = True) -> bool:
        try:
            atomic_write_json(self.state_path, data, indent=4, lock=self._lock)
        except OSError as e:
            logger.error("Failed to save state to %s: %s", self.state_path, e, exc_info=True)
            with _get_persistence_lock(self):
                changed = (not self._state_dirty) or (self._last_save_error is not e)
                self._state_dirty = True
                self._last_save_error = e
            if notify and changed:
                self._notify_persistence_listeners()
            return False
        with _get_persistence_lock(self):
            changed = self._state_dirty or (self._last_save_error is not None)
            self._state_dirty = False
            self._last_save_error = None
        if notify and changed:
            self._notify_persistence_listeners()
        return True

    def load_state(self) -> None:
        """Load state; a failed load blocks writes until a successful reload."""
        if self.read_only:
            from dunamodmanager.core.i18n import translate
            from dunamodmanager.core.observation import ObservationError, load_mapping

            data = load_mapping(self.state_path, missing_ok=True)
            try:
                active, timestamp, ui, extra = _validate_state_payload(data)
            except (ValueError, TypeError) as err:
                raise ObservationError(
                    "invalid_configuration",
                    translate("cli.inspect.invalid_configuration"),
                    {"path": str(self.state_path)},
                ) from err
            self.active_game_id = active
            self.last_update_check_timestamp = timestamp
            self.ui_state = ui
            self._extra_state = extra
            return
        should_notify = False
        with self._lock:
            prev_load_failed = self._state_load_failed
            with _get_persistence_lock(self):
                prev_dirty = self._state_dirty
                prev_error = self._last_save_error
            if self.persistence_queue is not None:
                try:
                    self.persistence_queue.flush()
                except Exception as err:
                    logger.warning(
                        "Background persistence flush failed before reloading state from %s: %s",
                        self.state_path,
                        err,
                    )
            self._state_load_failed = True
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict):
                    raise ValueError("expected a state object")
                active, timestamp, ui, extra = _validate_state_payload(data)
                self.active_game_id = active
                self.last_update_check_timestamp = timestamp
                self.ui_state = ui
                with _get_persistence_lock(self):
                    self._extra_state = extra
                    self._state_dirty = False
                    self._last_save_error = None
                    self._save_generation += 1
                self._state_load_failed = False
                if self.persistence_queue is not None:
                    self.persistence_queue.clear_error(self.state_path)
            except FileNotFoundError:
                self.active_game_id = None
                self.last_update_check_timestamp = 0.0
                self.ui_state = {}
                with _get_persistence_lock(self):
                    self._extra_state = {}
                    self._state_dirty = False
                    self._last_save_error = None
                    self._save_generation += 1
                self._state_load_failed = False
                if self.persistence_queue is not None:
                    self.persistence_queue.clear_error(self.state_path)
            except (OSError, ValueError, TypeError) as e:
                with _get_persistence_lock(self):
                    self._last_save_error = e
                logger.error("Failed to load state from %s: %s", self.state_path, e, exc_info=True)
            with _get_persistence_lock(self):
                new_dirty = self._state_dirty
                new_error = self._last_save_error
            should_notify = (
                new_dirty != prev_dirty
                or new_error is not prev_error
                or self._state_load_failed != prev_load_failed
            )
        if should_notify:
            self._notify_persistence_listeners()

    def _save_state_impl(self, *, confirm: bool = False) -> bool:
        if self.read_only:
            raise PermissionError("read-only state")
        should_notify = False
        result = True
        confirmation = None
        with self._lock:
            if self._state_load_failed:
                with _get_persistence_lock(self):
                    prev_dirty = self._state_dirty
                    prev_error = self._last_save_error
                    self._state_dirty = True
                    if self._last_save_error is None:
                        self._last_save_error = ValueError(
                            "Cannot overwrite state after a failed load"
                        )
                    should_notify = (not prev_dirty) or (self._last_save_error is not prev_error)
                logger.error(
                    "Refusing to overwrite state after a failed load from %s; "
                    "repair the file and reload state before saving",
                    self.state_path,
                )
                result = False
            else:
                active_snapshot = self.active_game_id
                timestamp_snapshot = self.last_update_check_timestamp
                ui_snapshot = copy.deepcopy(self.ui_state)
                data = self._build_snapshot(active_snapshot, timestamp_snapshot, ui_snapshot)
                _validate_json_serializable(data)
                with _get_persistence_lock(self):
                    prev_dirty = self._state_dirty
                    prev_error = self._last_save_error
                    self._save_generation += 1
                    gen = self._save_generation
                    self._state_dirty = True
                queue = self.persistence_queue
                if queue is None:
                    result = self._write_state_sync(data, notify=False)
                    with _get_persistence_lock(self):
                        should_notify = (
                            self._state_dirty != prev_dirty
                            or self._last_save_error is not prev_error
                        )
                else:

                    def _on_success() -> None:
                        changed = False
                        with _get_persistence_lock(self):
                            if gen == self._save_generation:
                                changed = self._state_dirty or (self._last_save_error is not None)
                                self._state_dirty = False
                                self._last_save_error = None
                        if changed:
                            self._notify_persistence_listeners()

                    def _on_error(err: Exception) -> None:
                        changed = False
                        with _get_persistence_lock(self):
                            if gen == self._save_generation:
                                changed = (not self._state_dirty) or (
                                    self._last_save_error is not err
                                )
                                self._state_dirty = True
                                self._last_save_error = err
                        if changed:
                            self._notify_persistence_listeners()

                    try:
                        confirmation = queue.submit(
                            self.state_path,
                            build_snapshot=lambda: self._build_snapshot(
                                active_snapshot, timestamp_snapshot, ui_snapshot
                            ),
                            on_success=_on_success,
                            on_error=_on_error,
                            confirm=confirm,
                            coalesce=True,
                        )
                    except RuntimeError as e:
                        if queue.closed:
                            logger.warning(
                                "Persistence queue is closed; saving state synchronously to %s",
                                self.state_path,
                            )
                            result = self._write_state_sync(data, notify=False)
                            with _get_persistence_lock(self):
                                should_notify = (
                                    self._state_dirty != prev_dirty
                                    or self._last_save_error is not prev_error
                                )
                        else:
                            logger.error(
                                "Failed to save state to %s: %s", self.state_path, e, exc_info=True
                            )
                            with _get_persistence_lock(self):
                                should_notify = self._last_save_error is not e
                                self._last_save_error = e
                            result = False
                    except OSError as e:
                        logger.error(
                            "Failed to save state to %s: %s", self.state_path, e, exc_info=True
                        )
                        with _get_persistence_lock(self):
                            should_notify = self._last_save_error is not e
                            self._last_save_error = e
                        result = False
        if should_notify:
            self._notify_persistence_listeners()
        if confirm and confirmation is not None:
            try:
                confirmation.result()
            except Exception as err:
                logger.error("Retry save for state %s failed: %s", self.state_path, err)
                return False
        return result

    def save_state(self) -> bool:
        """Persist dynamic runtime state atomically to state.json."""
        return self._save_state_impl(confirm=False)

    def retry_save(self) -> bool:
        """Retry saving runtime state and wait for durable confirmation when queued."""
        return self._save_state_impl(confirm=True)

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
        with _get_persistence_lock(self):
            value = self._extra_state.get(key)
            if value is not None and not isinstance(value, dict):
                raise ValueError(f"Invalid runtime section: {key}")
            return copy.deepcopy(value)

    def save_runtime_section(self, key: str, value: dict[str, Any]) -> None:
        """Persist a service journal from its worker, publishing only after durable write."""
        if self.read_only:
            raise PermissionError("read-only state")
        copied_value = copy.deepcopy(value)
        _validate_json_serializable(copied_value)
        confirmation = None
        with self._lock:
            if self._state_load_failed:
                raise ValueError("Cannot overwrite state after a failed load")
            active_snapshot = self.active_game_id
            timestamp_snapshot = self.last_update_check_timestamp
            ui_snapshot = copy.deepcopy(self.ui_state)
            queue = self.persistence_queue
            if queue is None:
                data = self._build_snapshot(
                    active_snapshot,
                    timestamp_snapshot,
                    ui_snapshot,
                    section_override=(key, copied_value),
                )
                atomic_write_json(self.state_path, data, indent=4, lock=self._lock)
                with _get_persistence_lock(self):
                    self._extra_state[key] = copied_value
                return

            def _commit_section() -> None:
                with _get_persistence_lock(self):
                    self._extra_state[key] = copied_value

            try:
                confirmation = queue.submit(
                    self.state_path,
                    build_snapshot=lambda: self._build_snapshot(
                        active_snapshot,
                        timestamp_snapshot,
                        ui_snapshot,
                        section_override=(key, copied_value),
                    ),
                    on_success=_commit_section,
                    confirm=True,
                    coalesce=False,
                )
                assert confirmation is not None
            except RuntimeError:
                if queue.closed:
                    logger.warning(
                        "Persistence queue is closed; saving runtime section %s synchronously",
                        key,
                    )
                    data = self._build_snapshot(
                        active_snapshot,
                        timestamp_snapshot,
                        ui_snapshot,
                        section_override=(key, copied_value),
                    )
                    atomic_write_json(self.state_path, data, indent=4, lock=self._lock)
                    with _get_persistence_lock(self):
                        self._extra_state[key] = copied_value
                    return
                raise
        confirmation.result()

    def set_active_game_id(self, game_id: str | None, auto_save: bool = True) -> None:
        """Update active game ID and optionally persist immediately."""
        if self.read_only:
            raise PermissionError("read-only state")
        _validate_json_serializable(game_id)
        with self._lock:
            self.active_game_id = game_id
            with _get_persistence_lock(self):
                self._save_generation += 1
                self._state_dirty = True
            if auto_save:
                self.save_state()

    def set_last_update_check_timestamp(self, timestamp: float, auto_save: bool = True) -> None:
        """Update last update check timestamp."""
        if self.read_only:
            raise PermissionError("read-only state")
        if isinstance(timestamp, bool):
            raise TypeError("last_update_check_timestamp must be a finite number")
        _validate_json_serializable(timestamp)
        with self._lock:
            self.last_update_check_timestamp = timestamp
            with _get_persistence_lock(self):
                self._save_generation += 1
                self._state_dirty = True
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
        _validate_json_serializable(value)
        with self._lock:
            self.ui_state[key] = value
            with _get_persistence_lock(self):
                self._save_generation += 1
                self._state_dirty = True
            if auto_save:
                self.save_state()

    def update_ui_state(self, updates: dict[str, Any], auto_save: bool = True) -> None:
        """Batch update multiple UI state preferences."""
        if self.read_only:
            raise PermissionError("read-only state")
        _validate_json_serializable(updates)
        with self._lock:
            self.ui_state.update(updates)
            with _get_persistence_lock(self):
                self._save_generation += 1
                self._state_dirty = True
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
