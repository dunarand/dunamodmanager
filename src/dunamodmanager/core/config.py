"""Application configuration and user preference persistence.

Complies with XDG Base Directory specification:
- User preferences live in ~/.config/dunamodmanager/settings.json (sparse delta only).
- Dynamic runtime state lives in ~/.local/state/dunamodmanager/state.json via StateManager.
- Sane defaults are bundled with the application in src/dunamodmanager/configs/settings.json.
"""

import copy
import gc
import json
import logging
import os
import stat
import threading
import weakref
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.constants.app import APP_NAME
from dunamodmanager.core.constants.paths import (
    DATABASE_FILENAME,
    DOWNLOADS_DIR_NAME,
    IMAGES_DIR_NAME,
    LOGS_DIR_NAME,
    SETTINGS_FILENAME,
    STAGING_DIR_NAME,
)
from dunamodmanager.core.i18n import set_locale, translate
from dunamodmanager.core.state import StateManager
from dunamodmanager.core.utils.atomic_io import atomic_write_json
from dunamodmanager.core.utils.dict_overlay import (
    clean_empty_structures,
    deep_merge,
    sparse_delta_diff,
)
from dunamodmanager.core.utils.persistence_queue import JsonPersistenceQueue
from dunamodmanager.core.utils.xdg import (
    xdg_cache_home,
    xdg_config_home,
    xdg_data_home,
    xdg_state_home,
)

if TYPE_CHECKING:
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import GamePluginRegistry

logger = logging.getLogger(__name__)
_status_locks_guard = threading.Lock()
_status_locks: weakref.WeakKeyDictionary["AppConfig", threading.Lock] = weakref.WeakKeyDictionary()
_listener_states: weakref.WeakKeyDictionary[
    "AppConfig", tuple[threading.Lock, list[Callable[[], None]]]
] = weakref.WeakKeyDictionary()


def _get_status_lock(cfg: "AppConfig") -> threading.Lock:
    """Return the leaf lock shared with the persistence worker for cfg."""
    with _status_locks_guard:
        lock = _status_locks.get(cfg)
        if lock is None:
            lock = threading.Lock()
            _status_locks[cfg] = lock
        return lock


def _get_listener_state(
    cfg: "AppConfig",
) -> tuple[threading.Lock, list[Callable[[], None]]]:
    """Return the lock and listener list associated with cfg."""
    with _status_locks_guard:
        entry = _listener_states.get(cfg)
        if entry is None:
            entry = (threading.Lock(), [])
            _listener_states[cfg] = entry
        return entry


def _is_single_path_segment(name: str) -> bool:
    """Return True when name is a single non-traversal directory segment."""
    return (
        bool(name)
        and name not in (".", "..")
        and "/" not in name
        and "\\" not in name
        and "\x00" not in name
    )


def paths_overlap(path_a: Path | str, path_b: Path | str) -> bool:
    """Return True when two paths resolve to the same directory or one contains the other."""
    res_a = Path(path_a).resolve()
    res_b = Path(path_b).resolve()
    return res_a == res_b or res_a.is_relative_to(res_b) or res_b.is_relative_to(res_a)


def _is_equal_or_ancestor(candidate: Path, target: Path) -> bool:
    res_cand = candidate.resolve()
    res_target = target.resolve()
    return res_cand == res_target or res_target.is_relative_to(res_cand)


def validate_library_roots(
    downloaded_mods_root: Path,
    staging_root: Path,
    *,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
    plugins: Iterable["BaseGamePlugin"] = (),
) -> None:
    """Validate that global download and staging roots are absolute and disjoint."""
    if not downloaded_mods_root.is_absolute():
        raise ValueError(
            translate(
                "ui.preferences.general.directories.validation.downloads_not_absolute",
                path=downloaded_mods_root,
            )
        )
    if not staging_root.is_absolute():
        raise ValueError(
            translate(
                "ui.preferences.general.directories.validation.staging_not_absolute",
                path=staging_root,
            )
        )
    if paths_overlap(downloaded_mods_root, staging_root):
        raise ValueError(
            translate("ui.preferences.general.directories.validation.downloads_staging_overlap")
        )
    if config_dir is not None:
        if paths_overlap(downloaded_mods_root, config_dir):
            raise ValueError(
                translate("ui.preferences.general.directories.validation.downloads_config_overlap")
            )
        if paths_overlap(staging_root, config_dir):
            raise ValueError(
                translate("ui.preferences.general.directories.validation.staging_config_overlap")
            )
    if data_dir is not None:
        if _is_equal_or_ancestor(downloaded_mods_root, data_dir):
            raise ValueError(
                translate("ui.preferences.general.directories.validation.downloads_data_overlap")
            )
        if _is_equal_or_ancestor(staging_root, data_dir):
            raise ValueError(
                translate("ui.preferences.general.directories.validation.staging_data_overlap")
            )
    for plugin in plugins:
        if plugin.deployment_root is not None:
            if paths_overlap(downloaded_mods_root, plugin.deployment_root):
                raise ValueError(
                    translate(
                        "ui.preferences.general.directories.validation.downloads_game_deployment_overlap",
                        game=plugin.display_name,
                    )
                )
            if paths_overlap(staging_root, plugin.deployment_root):
                raise ValueError(
                    translate(
                        "ui.preferences.general.directories.validation.staging_game_deployment_overlap",
                        game=plugin.display_name,
                    )
                )
        if plugin.staging_root is not None:
            if paths_overlap(downloaded_mods_root, plugin.staging_root):
                raise ValueError(
                    translate(
                        "ui.preferences.general.directories.validation.downloads_game_staging_overlap",
                        game=plugin.display_name,
                    )
                )
            if _is_equal_or_ancestor(plugin.staging_root, staging_root):
                raise ValueError(
                    translate(
                        "ui.preferences.general.directories.validation.staging_game_staging_overlap",
                        game=plugin.display_name,
                    )
                )


def validate_game_paths(
    plugin: "BaseGamePlugin",
    *,
    app_config: "AppConfig | None" = None,
    other_plugins: Iterable["BaseGamePlugin"] = (),
) -> None:
    """Validate that a game plugin's deployment and staging roots are absolute and disjoint."""
    dep_root = plugin.deployment_root
    stg_root = plugin.staging_root
    if dep_root is not None and not Path(dep_root).is_absolute():
        raise ValueError(
            translate("ui.game_config.validation.deployment_not_absolute", path=dep_root)
        )
    if stg_root is not None and not Path(stg_root).is_absolute():
        raise ValueError(translate("ui.game_config.validation.staging_not_absolute", path=stg_root))
    if dep_root is not None and stg_root is not None and paths_overlap(dep_root, stg_root):
        raise ValueError(translate("ui.game_config.validation.deployment_staging_overlap"))

    if app_config is not None:
        dl_root = app_config.downloaded_mods_root
        global_stg = app_config.staging_root
        cfg_dir = app_config.config_dir
        data_dir = app_config.data_dir
        if dep_root is not None:
            if isinstance(dl_root, (Path, str)) and paths_overlap(dep_root, dl_root):
                raise ValueError(
                    translate("ui.game_config.validation.deployment_downloads_overlap")
                )
            if isinstance(global_stg, (Path, str)) and paths_overlap(dep_root, global_stg):
                raise ValueError(
                    translate("ui.game_config.validation.deployment_global_staging_overlap")
                )
            if isinstance(cfg_dir, (Path, str)) and paths_overlap(dep_root, cfg_dir):
                raise ValueError(translate("ui.game_config.validation.deployment_config_overlap"))
            if isinstance(data_dir, (Path, str)) and _is_equal_or_ancestor(
                Path(dep_root), Path(data_dir)
            ):
                raise ValueError(translate("ui.game_config.validation.deployment_data_overlap"))
        if stg_root is not None:
            if isinstance(dl_root, (Path, str)) and paths_overlap(stg_root, dl_root):
                raise ValueError(translate("ui.game_config.validation.staging_downloads_overlap"))
            if isinstance(global_stg, (Path, str)) and _is_equal_or_ancestor(
                Path(stg_root), Path(global_stg)
            ):
                raise ValueError(
                    translate("ui.game_config.validation.staging_global_staging_overlap")
                )
            if isinstance(cfg_dir, (Path, str)) and paths_overlap(stg_root, cfg_dir):
                raise ValueError(translate("ui.game_config.validation.staging_config_overlap"))
            if isinstance(data_dir, (Path, str)) and _is_equal_or_ancestor(
                Path(stg_root), Path(data_dir)
            ):
                raise ValueError(translate("ui.game_config.validation.staging_data_overlap"))

    domain_key = plugin.domain_name.strip().lower()
    for other in other_plugins:
        if other.domain_name.strip().lower() == domain_key:
            continue
        if dep_root is not None and other.deployment_root is not None:
            if paths_overlap(dep_root, other.deployment_root):
                raise ValueError(
                    translate(
                        "ui.game_config.validation.deployment_other_game_overlap",
                        game=other.display_name,
                    )
                )
        if dep_root is not None and other.staging_root is not None:
            if paths_overlap(dep_root, other.staging_root):
                raise ValueError(
                    translate(
                        "ui.game_config.validation.deployment_other_staging_overlap",
                        game=other.display_name,
                    )
                )
        if stg_root is not None and other.deployment_root is not None:
            if paths_overlap(stg_root, other.deployment_root):
                raise ValueError(
                    translate(
                        "ui.game_config.validation.staging_other_deployment_overlap",
                        game=other.display_name,
                    )
                )
        if stg_root is not None and other.staging_root is not None:
            if paths_overlap(stg_root, other.staging_root):
                raise ValueError(
                    translate(
                        "ui.game_config.validation.staging_other_staging_overlap",
                        game=other.display_name,
                    )
                )


# XDG Base Directory Specification
XDG_DATA_HOME = xdg_data_home()
XDG_CONFIG_HOME = xdg_config_home()
XDG_CACHE_HOME = xdg_cache_home()
XDG_STATE_HOME = xdg_state_home()

DEFAULT_BUNDLED_SETTINGS_PATH = (
    Path(__file__).resolve().parent.parent / "configs" / SETTINGS_FILENAME
)

# Ignore obsolete overrides on load and discard them on the next successful save.
_RETIRED_SETTINGS = frozenset(
    {"debug_memory", "aggressive_cache_eviction", "api_request_cooldown_seconds", "oauth_client_id"}
)


def parse_settings(
    data: dict[str, Any], defaults: dict[str, Any], data_dir: Path
) -> dict[str, Any]:
    """Validate and normalize settings without applying them or changing locale."""
    settings: dict[str, Any] = {}
    for key, default in defaults.items():
        value = data.get(key, default)
        if key in ("downloaded_mods_root", "staging_root"):
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{key} must be a path string or null")
            default_dir = DOWNLOADS_DIR_NAME if key == "downloaded_mods_root" else STAGING_DIR_NAME
            if value:
                parsed_path = Path(value)
                if not parsed_path.is_absolute():
                    raise ValueError(f"{key} must be an absolute path: '{value}'")
                value = parsed_path
            else:
                value = data_dir / default_dir
        elif key == "log_retention" and str(value).lower() in ("all", "0", "-1"):
            value = "all"
        elif type(default) is int and type(value) in (int, str):
            try:
                value = int(value)
            except ValueError as err:
                raise ValueError(f"{key} must be an integer") from err
        elif type(value) is not type(default) or (
            isinstance(value, list) and not all(isinstance(item, str) for item in value)
        ):
            raise ValueError(f"invalid setting type for {key}")
        if key == "nexus_download_fetch_window_seconds":
            if not isinstance(value, int) or isinstance(value, bool) or not 60 <= value <= 3600:
                raise ValueError("nexus_download_fetch_window_seconds must be between 60 and 3600")
        settings[key] = value.copy() if isinstance(value, list) else value

    return settings


class AppConfig:
    """Manages application configuration, paths, and environment settings."""

    def __init__(
        self,
        config_dir: Path | None = None,
        state_manager: StateManager | None = None,
        bundled_settings_path: Path | None = None,
        *,
        read_only: bool = False,
        registry: "GamePluginRegistry | None" = None,
    ) -> None:
        self.read_only = read_only
        self._registry = registry
        self.data_dir = (xdg_data_home() if read_only else XDG_DATA_HOME) / APP_NAME
        self.config_dir = config_dir or (
            (xdg_config_home() if read_only else XDG_CONFIG_HOME) / APP_NAME
        )
        self.cache_dir = (xdg_cache_home() if read_only else XDG_CACHE_HOME) / APP_NAME
        if read_only and state_manager is not None and not state_manager.read_only:
            raise ValueError("read-only configuration requires read-only state")
        self.state = state_manager or StateManager(read_only=read_only)

        self.db_path = self.data_dir / DATABASE_FILENAME
        self.image_cache_dir = self.cache_dir / IMAGES_DIR_NAME
        self.logs_dir = self.data_dir / LOGS_DIR_NAME
        self.settings_path = self.config_dir / SETTINGS_FILENAME
        self.bundled_settings_path = bundled_settings_path or DEFAULT_BUNDLED_SETTINGS_PATH
        self._bundled_defaults_cache: tuple[Path, dict[str, Any]] | None = None

        # General user-configurable paths (defaults)
        self.downloaded_mods_root = self.data_dir / DOWNLOADS_DIR_NAME
        self.staging_root = self.data_dir / STAGING_DIR_NAME

        # UI preferences
        self.startup_page: str = "last_game"
        self.appearance_theme: str = "system"
        self.custom_themes: dict[str, object] = {}
        self.locale: str = "en-US"
        self._locale_request: object | None = None
        self.focus_downloads_on_start: bool = True
        self.log_soft_wrap: bool = True
        self.log_retention: int | str = 5
        self.auto_check_app_updates: bool = True

        # Smart update check preferences
        self.smart_update_enabled: bool = True
        self.smart_update_value: int = 2
        self.smart_update_unit: str = "years"
        self.smart_update_scheduled_enabled: bool = False
        self.smart_update_schedule_interval_hours: int = 24
        self.smart_update_skip_older_versions: bool = False
        self.smart_update_skip_unstaged: bool = True
        self.auto_filter_updates_on_check: bool = False
        self.open_nexus_updates_in_browser: bool = True
        self.open_github_updates_in_browser: bool = False
        self.open_thunderstore_updates_in_browser: bool = False
        self.activity_feed_history_limit: int = 500

        # Dependency check preferences ("warn", "strict", "off")
        self.dependency_check_on_deploy: str = "warn"

        # Smart optional classification keywords / regex patterns
        self.optional_dependency_keywords: list[str] = [
            "optional",
            "not required",
            "only required if",
            "recommended",
            "suggested",
            "compat",
            "if using",
            "if you want",
            "not mandatory",
            "for vr",
        ]

        # Multi-version handling preferences
        self.preserve_status_on_version_change: bool = True
        self.unstage_previous_version_on_change: bool = True
        self.auto_switch_version_on_update: bool = False

        # Requirements handling preferences
        self.auto_fetch_requirements_on_download: bool = True
        self.refetch_requirements_on_update: bool = False
        self.nexus_download_fetch_queue_enabled: bool = False
        self.nexus_download_fetch_window_seconds: int = 120
        self.nexus_download_fetch_start_paused: bool = False

        # Steam Library discovery overrides
        self.custom_steam_libraries: list[str] = []
        self.ignored_steam_libraries: list[str] = []

        # Cache & Performance preferences
        self.cache_memory_limit_mb: int = 128
        self.cache_disk_limit_mb: int = 500

        # Adult content preferences
        self.auto_tag_adult_content: bool = True

        self._save_lock = threading.RLock()
        self._appearance_save_lock = threading.Lock()
        self._appearance_saving = False
        self._settings_save_deferred = False
        self._extra_settings: dict[str, Any] = {}
        self._default_settings = self._to_current_settings_dict()
        self._settings_load_failed = False
        self._settings_dirty = False
        self._last_settings_save_error: Exception | None = None
        self._settings_save_generation = 0
        self.state.add_persistence_listener(self._notify_persistence_listeners)

        if not read_only:
            self._ensure_dirs()
        self.load_settings()

    def _ensure_dirs(self) -> None:
        """Create necessary directories if they don't exist."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.image_cache_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.downloaded_mods_root.mkdir(parents=True, exist_ok=True)
        self.staging_root.mkdir(parents=True, exist_ok=True)

    @property
    def active_game_id(self) -> str | None:
        """Currently managed game ID (delegated to StateManager)."""
        return self.state.active_game_id

    @active_game_id.setter
    def active_game_id(self, value: str | None) -> None:
        self.state.set_active_game_id(value)

    @property
    def last_update_check_timestamp(self) -> float:
        """Timestamp of last update check (delegated to StateManager)."""
        return self.state.last_update_check_timestamp

    @last_update_check_timestamp.setter
    def last_update_check_timestamp(self, value: float) -> None:
        self.state.set_last_update_check_timestamp(value)

    @property
    def settings_load_failed(self) -> bool:
        """Return True when the last settings load failed and writes are blocked."""
        with self._save_lock:
            return self._settings_load_failed

    @property
    def settings_dirty(self) -> bool:
        """Return True when settings have an unsaved or failed write."""
        with _get_status_lock(self):
            return self._settings_dirty

    @property
    def last_settings_save_error(self) -> Exception | None:
        """Return the last unresolved persistence error for settings.json, if any."""
        with _get_status_lock(self):
            return self._last_settings_save_error

    @property
    def state_dirty(self) -> bool:
        """Return True when runtime state has an unsaved or failed write."""
        return self.state.is_dirty

    @property
    def last_state_save_error(self) -> Exception | None:
        """Return the last unresolved persistence error for state.json, if any."""
        return self.state.last_save_error

    def add_persistence_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """Register a listener invoked on settings or state persistence changes."""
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
        """Invoke registered persistence listeners outside config and state locks."""
        lock, listeners = _get_listener_state(self)
        with lock:
            snapshot = list(listeners)
        for callback in snapshot:
            try:
                callback()
            except Exception as err:
                logger.error("Configuration persistence listener failed: %s", err, exc_info=True)

    def get_persistence_errors(self) -> dict[Path, Exception]:
        """Return unresolved persistence errors keyed by target file path."""
        errors: dict[Path, Exception] = {}
        with _get_status_lock(self):
            if self._last_settings_save_error is not None:
                errors[self.settings_path] = self._last_settings_save_error
        state_error = self.state.last_save_error
        if state_error is not None:
            errors[self.state.state_path] = state_error
        return errors

    @property
    def ui_state(self) -> dict[str, Any]:
        """UI window geometry and column configuration (delegated to StateManager)."""
        return self.state.ui_state

    @ui_state.setter
    def ui_state(self, value: dict[str, Any]) -> None:
        if self.read_only or self.state.read_only:
            raise PermissionError("read-only state")
        if not isinstance(value, dict):
            raise TypeError("ui_state must be a dict")
        json.dumps(value, allow_nan=False)
        with self.state._lock:
            self.state.ui_state = value
            self.state.save_state()

    def save_ui_state(self) -> bool:
        """Persist dynamic UI runtime state atomically to state.json."""
        return self.state.save_state()

    def enable_background_persistence(self) -> None:
        """Share one serialized writer for GUI settings and runtime state."""
        with self.state._lock:
            if self.state.persistence_queue is None:
                self.state.persistence_queue = JsonPersistenceQueue()

    def flush_background_persistence(self) -> None:
        """Drain GUI writes before the final synchronous shutdown save."""
        with self._appearance_save_lock, self._save_lock:
            self.state.flush_background_persistence()

    def save_state(self) -> bool:
        """Persist dynamic application runtime state atomically to state.json."""
        return self.state.save_state()

    def get_ui_state(self, key: str, default: Any = None) -> Any:
        """Thread-safely retrieve a key from UI state."""
        return self.state.get_ui_state(key, default)

    def set_ui_state(self, key: str, value: Any, auto_save: bool = True) -> None:
        """Thread-safely set a key in UI state."""
        self.state.set_ui_state(key, value, auto_save=auto_save)

    def update_ui_state(self, updates: dict[str, Any], auto_save: bool = True) -> None:
        """Thread-safely update multiple keys in UI state."""
        self.state.update_ui_state(updates, auto_save=auto_save)

    @property
    def downloads_dir(self) -> Path:
        """Alias for downloaded_mods_root."""
        return self.downloaded_mods_root

    @downloads_dir.setter
    def downloads_dir(self, value: Path) -> None:
        self.downloaded_mods_root = value

    def get_active_game_id(self, default: str = "") -> str:
        """Return the active game ID from runtime state or fallback default."""
        return self.state.get_active_game_id(default)

    def _get_registry(self) -> "GamePluginRegistry":
        if self._registry is not None:
            return self._registry
        if self.read_only:
            from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
            from dunamodmanager.core.plugins.registry import GamePluginRegistry

            self._registry = GamePluginRegistry(
                overlay_loader=PluginOverlayLoader(
                    user_dir=self.config_dir / "plugins", read_only=True
                )
            )
        else:
            from dunamodmanager.core.plugins.registry import plugin_registry

            return plugin_registry
        return self._registry

    def _resolve_game_root_dir(self, base_root: Path, game_id: str, *, create: bool = True) -> Path:
        """Resolve directory for a game, checking plugin aliases and prioritizing populated dirs."""
        registry = self._get_registry()
        plugin = registry.find_plugin(game_id)
        if self.read_only:
            domain = plugin.domain_name if plugin else game_id
        else:
            from dunamodmanager.core.parser import get_game_domain

            domain = get_game_domain(game_id)
        plugin = plugin or registry.find_plugin(domain)
        preferred = (
            plugin.game_id if (plugin and getattr(plugin, "game_id", None)) else (domain or game_id)
        )

        pref_path = base_root / preferred
        if _is_single_path_segment(game_id) and _is_single_path_segment(preferred):
            try:
                # A real non-symlink single-segment dir under base_root is strictly contained.
                if stat.S_ISDIR(os.lstat(pref_path).st_mode):
                    return pref_path
            except OSError as exc:
                logger.debug("Falling back to full containment check for %s: %s", pref_path, exc)

        resolved_base: Path | None = None

        def contained(path: Path) -> bool:
            nonlocal resolved_base
            try:
                if resolved_base is None:
                    resolved_base = base_root.resolve()
                return path.resolve().is_relative_to(resolved_base)
            except (OSError, RuntimeError, ValueError) as exc:
                logger.debug("Could not resolve game directory %s: %s", path, exc)
                return False

        if Path(game_id).is_absolute() or ".." in Path(game_id).parts or not contained(pref_path):
            if self.read_only:
                from dunamodmanager.core.i18n import translate
                from dunamodmanager.core.observation import ObservationError

                raise ObservationError("unsafe_path", translate("cli.inspect.unsafe_path"))
            raise ValueError(f"Game directory is outside its configured root: {pref_path}")
        if pref_path.is_dir():
            return pref_path

        candidates: list[str] = []
        for name in (game_id, domain):
            if name and name not in candidates:
                candidates.append(name)

        if plugin:
            for attr in ("game_id", "display_name", "domain_name"):
                val = getattr(plugin, attr, None)
                if val and val not in candidates:
                    candidates.append(val)

        first_existing = None
        for cand_name in candidates:
            cand_path = base_root / cand_name
            if not contained(cand_path) or not cand_path.is_dir():
                continue
            if first_existing is None:
                first_existing = cand_path
            try:
                if any(cand_path.iterdir()):
                    return cand_path
            except OSError as e:
                logger.debug("Failed inspecting contents of %s: %s", cand_path, e)
                return cand_path

        if first_existing is not None:
            return first_existing
        if create and not self.read_only:
            pref_path.mkdir(parents=True, exist_ok=True)
        return pref_path

    def get_game_download_dir(self, game_id: str, *, create: bool = True) -> Path:
        """Get the specific download directory for a game."""
        return self._resolve_game_root_dir(self.downloaded_mods_root, game_id, create=create)

    def get_game_staging_dir(self, game_id: str, *, create: bool = True) -> Path:
        """Get the specific staging directory for a game, checking custom staging_root."""
        plugin = self._get_registry().find_plugin(game_id)
        if plugin and plugin.staging_root:
            custom_staging = Path(plugin.staging_root)
            if custom_staging.resolve() != self.staging_root.resolve():
                if create and not self.read_only:
                    custom_staging.mkdir(parents=True, exist_ok=True)
                return custom_staging

        return self._resolve_game_root_dir(self.staging_root, game_id, create=create)

    def _get_bundled_defaults_raw(self) -> dict[str, Any]:
        """Load bundled default settings."""
        if self._bundled_defaults_cache is not None:
            path, data = self._bundled_defaults_cache
            if path == self.bundled_settings_path:
                return data
        if self.bundled_settings_path.is_file():
            try:
                with open(self.bundled_settings_path, encoding="utf-8") as f:
                    data = json.load(f)
                result = data if isinstance(data, dict) else {}
                self._bundled_defaults_cache = (self.bundled_settings_path, result)
                return result
            except Exception as e:
                logger.warning("Failed to load bundled settings: %s", e)
        return {}

    def load_settings(self) -> None:
        """Load overrides; a failed load blocks writes until a successful reload."""
        should_notify = False
        with self._appearance_save_lock, self._save_lock, self.state._lock:
            prev_load_failed = self._settings_load_failed
            with _get_status_lock(self):
                prev_dirty = self._settings_dirty
                prev_error = self._last_settings_save_error
            if self.state.persistence_queue is not None:
                try:
                    self.state.persistence_queue.flush()
                except Exception as err:
                    logger.warning(
                        "Background persistence flush failed before reloading settings: %s",
                        err,
                    )
            self._bundled_defaults_cache = None
            self._load_settings()
            with _get_status_lock(self):
                should_notify = (
                    self._settings_dirty != prev_dirty
                    or self._last_settings_save_error is not prev_error
                    or self._settings_load_failed != prev_load_failed
                )
        if should_notify:
            self._notify_persistence_listeners()
        self.state.load_state()

    def reload_after_persistence_error(self) -> bool:
        """Reload only the configuration or state files whose last load failed."""
        if self.read_only:
            raise PermissionError("read-only configuration")
        settings_notify = False
        reload_state = False
        with self._appearance_save_lock, self._save_lock, self.state._lock:
            reload_settings = self._settings_load_failed
            reload_state = self.state.load_failed
            if reload_settings:
                prev_load_failed = self._settings_load_failed
                with _get_status_lock(self):
                    prev_dirty = self._settings_dirty
                    prev_error = self._last_settings_save_error
                if self.state.persistence_queue is not None:
                    try:
                        self.state.persistence_queue.flush()
                    except Exception as err:
                        logger.warning(
                            "Background persistence flush failed before reloading settings: %s",
                            err,
                        )
                self._bundled_defaults_cache = None
                self._load_settings()
                with _get_status_lock(self):
                    settings_notify = (
                        self._settings_dirty != prev_dirty
                        or self._last_settings_save_error is not prev_error
                        or self._settings_load_failed != prev_load_failed
                    )
        if settings_notify:
            self._notify_persistence_listeners()
        if reload_state:
            self.state.load_state()
        return (not self.settings_load_failed) and (not self.state.load_failed)

    def _load_settings(self) -> None:
        if self.read_only:
            from dunamodmanager.core.observation import load_mapping

            user_data = load_mapping(self.settings_path, missing_ok=True)
            self._apply_settings(deep_merge(load_mapping(self.bundled_settings_path), user_data))
            return

        bundled = self._get_bundled_defaults_raw()
        self._settings_load_failed = True
        try:
            try:
                with open(self.settings_path, encoding="utf-8") as f:
                    user_data = json.load(f)
            except FileNotFoundError:
                user_data = {}
            if not isinstance(user_data, dict):
                raise ValueError("expected a settings object")
            self._apply_settings(deep_merge(bundled, user_data))
        except (OSError, ValueError, TypeError, KeyError) as err:
            with _get_status_lock(self):
                self._last_settings_save_error = err
            logger.error("Failed to load settings from %s: %s", self.settings_path, err)
            try:
                self._apply_settings(bundled)
            except (OSError, ValueError, TypeError, KeyError) as bundled_err:
                logger.error(
                    "Failed to apply bundled settings from %s: %s",
                    self.bundled_settings_path,
                    bundled_err,
                )
        else:
            self._settings_load_failed = False
            with _get_status_lock(self):
                self._settings_dirty = False
                self._last_settings_save_error = None
                self._settings_save_generation += 1
            if self.state.persistence_queue is not None:
                self.state.persistence_queue.clear_error(self.settings_path)

    def _apply_settings(self, data: dict[str, Any]) -> None:
        """Validate the complete settings snapshot before applying it."""
        settings = parse_settings(data, self._default_settings, self.data_dir)
        set_locale(settings["locale"])
        self.__dict__.update(settings)
        self._extra_settings = {
            key: value
            for key, value in data.items()
            if key not in settings and key not in _RETIRED_SETTINGS
        }

    def _to_current_settings_dict(self) -> dict[str, Any]:
        """Convert current settings to a complete dictionary (excluding dynamic runtime state)."""
        data = dict(self._extra_settings)
        default_dl = self.data_dir / DOWNLOADS_DIR_NAME
        default_st = self.data_dir / STAGING_DIR_NAME

        dl_root_str = (
            str(self.downloaded_mods_root) if self.downloaded_mods_root != default_dl else None
        )
        st_root_str = str(self.staging_root) if self.staging_root != default_st else None

        data.update(
            {
                "downloaded_mods_root": dl_root_str,
                "staging_root": st_root_str,
                "startup_page": self.startup_page,
                "appearance_theme": self.appearance_theme,
                "custom_themes": self.custom_themes,
                "locale": self.locale,
                "focus_downloads_on_start": self.focus_downloads_on_start,
                "log_soft_wrap": self.log_soft_wrap,
                "log_retention": self.log_retention,
                "auto_check_app_updates": self.auto_check_app_updates,
                "smart_update_enabled": self.smart_update_enabled,
                "smart_update_value": self.smart_update_value,
                "smart_update_unit": self.smart_update_unit,
                "smart_update_scheduled_enabled": self.smart_update_scheduled_enabled,
                "smart_update_schedule_interval_hours": (self.smart_update_schedule_interval_hours),
                "smart_update_skip_older_versions": self.smart_update_skip_older_versions,
                "smart_update_skip_unstaged": self.smart_update_skip_unstaged,
                "auto_filter_updates_on_check": self.auto_filter_updates_on_check,
                "open_nexus_updates_in_browser": self.open_nexus_updates_in_browser,
                "open_github_updates_in_browser": self.open_github_updates_in_browser,
                "open_thunderstore_updates_in_browser": (self.open_thunderstore_updates_in_browser),
                "activity_feed_history_limit": self.activity_feed_history_limit,
                "dependency_check_on_deploy": self.dependency_check_on_deploy,
                "optional_dependency_keywords": self.optional_dependency_keywords,
                "preserve_status_on_version_change": self.preserve_status_on_version_change,
                "unstage_previous_version_on_change": self.unstage_previous_version_on_change,
                "auto_switch_version_on_update": self.auto_switch_version_on_update,
                "auto_fetch_requirements_on_download": self.auto_fetch_requirements_on_download,
                "refetch_requirements_on_update": self.refetch_requirements_on_update,
                "nexus_download_fetch_queue_enabled": self.nexus_download_fetch_queue_enabled,
                "nexus_download_fetch_window_seconds": self.nexus_download_fetch_window_seconds,
                "nexus_download_fetch_start_paused": self.nexus_download_fetch_start_paused,
                "custom_steam_libraries": self.custom_steam_libraries,
                "ignored_steam_libraries": self.ignored_steam_libraries,
                "cache_memory_limit_mb": self.cache_memory_limit_mb,
                "cache_disk_limit_mb": self.cache_disk_limit_mb,
                "auto_tag_adult_content": self.auto_tag_adult_content,
            }
        )
        return data

    def _settings_delta(self, settings: dict[str, Any]) -> dict[str, Any]:
        return clean_empty_structures(sparse_delta_diff(self._get_bundled_defaults_raw(), settings))

    def save_appearance(self, theme_id: str, custom_themes: dict[str, object]) -> None:
        """Persist the appearance selection and library together before publishing them."""
        if self.read_only:
            raise PermissionError("read-only configuration")
        with self._appearance_save_lock:
            with self._save_lock, self.state._lock:
                if self._settings_load_failed:
                    raise OSError("settings must be loaded successfully before saving")
                settings = self._to_current_settings_dict()
                settings.update(appearance_theme=theme_id, custom_themes=custom_themes)
                delta = self._settings_delta(settings)
                queue = self.state.persistence_queue
                confirmation = None
                if queue is not None:
                    try:
                        confirmation = queue.submit(self.settings_path, delta, confirm=True)
                    except RuntimeError:
                        if not queue.closed:
                            raise
                        logger.warning(
                            "Persistence queue is closed; saving appearance synchronously to %s",
                            self.settings_path,
                        )
                self._appearance_saving = True
            should_notify = False
            deferred_notify = False
            try:
                if confirmation is None:
                    atomic_write_json(self.settings_path, delta, indent=4, lock=self._save_lock)
                else:
                    confirmation.result()
                with self._save_lock:
                    self.appearance_theme = theme_id
                    self.custom_themes = custom_themes
                    if not self._settings_save_deferred:
                        with _get_status_lock(self):
                            should_notify = self._settings_dirty or (
                                self._last_settings_save_error is not None
                            )
                            self._settings_dirty = False
                            self._last_settings_save_error = None
            except Exception as err:
                with _get_status_lock(self):
                    should_notify = self._last_settings_save_error is not err
                    self._last_settings_save_error = err
                raise
            finally:
                with self._save_lock, self.state._lock:
                    self._appearance_saving = False
                    if self._settings_save_deferred:
                        self._settings_save_deferred = False
                        _, deferred_notify, _ = self._save_settings_snapshot()
                if should_notify or deferred_notify:
                    self._notify_persistence_listeners()

    def _write_settings_sync(self, delta: dict[str, Any], *, notify: bool = True) -> bool:
        try:
            atomic_write_json(self.settings_path, delta, indent=4, lock=self._save_lock)
        except OSError as e:
            logger.error("Failed to save settings to %s: %s", self.settings_path, e, exc_info=True)
            with _get_status_lock(self):
                changed = (not self._settings_dirty) or (self._last_settings_save_error is not e)
                self._settings_dirty = True
                self._last_settings_save_error = e
            if notify and changed:
                self._notify_persistence_listeners()
            return False
        with _get_status_lock(self):
            changed = self._settings_dirty or (self._last_settings_save_error is not None)
            self._settings_dirty = False
            self._last_settings_save_error = None
        if notify and changed:
            self._notify_persistence_listeners()
        return True

    def prepare_locale_save(self, locale: str) -> Callable[[], bool]:
        """Return a worker that applies only the latest published locale.

        Publishing the token never waits for disk I/O. Update the locale under
        the same lock used by settings snapshots so an older worker cannot
        overwrite a more recent selection, even if jobs start out of order.
        """
        token = object()
        self._locale_request = token

        def persist() -> bool:
            with self._save_lock:
                if self._locale_request is not token:
                    return False
                self.locale = locale
            return self.save_settings()

        return persist

    def save_settings(self) -> bool:
        """Save settings to JSON atomically as a sparse delta diff against bundled defaults."""
        if self.read_only:
            raise PermissionError("read-only configuration")
        settings_notify = False
        with self._save_lock, self.state._lock:
            if self._settings_load_failed:
                with _get_status_lock(self):
                    prev_dirty = self._settings_dirty
                    prev_error = self._last_settings_save_error
                    self._settings_dirty = True
                    if self._last_settings_save_error is None:
                        self._last_settings_save_error = OSError(
                            "settings must be loaded successfully before saving"
                        )
                    settings_notify = (not prev_dirty) or (
                        self._last_settings_save_error is not prev_error
                    )
                logger.error(
                    "Refusing to overwrite settings after a failed load from %s; "
                    "repair the file and reload settings before saving",
                    self.settings_path,
                )
                settings_ok = False
            elif self._appearance_saving:
                # A snapshot taken now would risk replacing the pending appearance change.
                self._settings_save_deferred = True
                with _get_status_lock(self):
                    self._settings_dirty = True
                settings_ok = True
            else:
                settings_ok, settings_notify, _ = self._save_settings_snapshot()
        try:
            state_ok = self.state.save_state()
        except OSError as e:
            logger.error("Failed to save state during save_settings: %s", e, exc_info=True)
            state_ok = False
        if settings_notify:
            self._notify_persistence_listeners()
        return settings_ok and state_ok

    def retry_failed_saves(self) -> bool:
        """Retry unresolved settings and state saves, waiting for confirmation when queued."""
        if self.read_only:
            raise PermissionError("read-only configuration")
        settings_ok = True
        settings_notify = False
        settings_confirmation = None
        if self.settings_load_failed:
            settings_ok = False
        elif self.settings_dirty or self.last_settings_save_error is not None:
            with self._appearance_save_lock, self._save_lock, self.state._lock:
                if self._settings_load_failed:
                    settings_ok = False
                else:
                    settings_ok, settings_notify, settings_confirmation = (
                        self._save_settings_snapshot(confirm=True)
                    )
        if settings_notify:
            self._notify_persistence_listeners()
        if settings_confirmation is not None:
            try:
                settings_confirmation.result()
            except Exception as err:
                logger.error("Retry save for settings %s failed: %s", self.settings_path, err)
                settings_ok = False

        if self.state.load_failed:
            state_ok = False
        elif self.state_dirty or self.last_state_save_error is not None:
            state_ok = self.state.retry_save()
        else:
            state_ok = True
        return settings_ok and state_ok

    def _save_settings_snapshot(self, *, confirm: bool = False) -> tuple[bool, bool, Any]:
        """Write ordinary settings with the config and state locks held."""
        delta = self._settings_delta(self._to_current_settings_dict())
        snapshot = copy.deepcopy(delta)
        with _get_status_lock(self):
            prev_dirty = self._settings_dirty
            prev_error = self._last_settings_save_error
            self._settings_save_generation += 1
            gen = self._settings_save_generation
            self._settings_dirty = True
        queue = self.state.persistence_queue
        if queue is None:
            ok = self._write_settings_sync(snapshot, notify=False)
            with _get_status_lock(self):
                notify = (
                    self._settings_dirty != prev_dirty
                    or self._last_settings_save_error is not prev_error
                )
            return ok, notify, None

        def _on_success() -> None:
            changed = False
            with _get_status_lock(self):
                if gen == self._settings_save_generation:
                    changed = self._settings_dirty or (self._last_settings_save_error is not None)
                    self._settings_dirty = False
                    self._last_settings_save_error = None
            if changed:
                self._notify_persistence_listeners()

        def _on_error(err: Exception) -> None:
            changed = False
            with _get_status_lock(self):
                if gen == self._settings_save_generation:
                    changed = (not self._settings_dirty) or (
                        self._last_settings_save_error is not err
                    )
                    self._settings_dirty = True
                    self._last_settings_save_error = err
            if changed:
                self._notify_persistence_listeners()

        try:
            confirmation = queue.submit(
                self.settings_path,
                build_snapshot=lambda: snapshot,
                on_success=_on_success,
                on_error=_on_error,
                confirm=confirm,
                coalesce=True,
            )
        except RuntimeError as e:
            if queue.closed:
                logger.warning(
                    "Persistence queue is closed; saving settings synchronously to %s",
                    self.settings_path,
                )
                ok = self._write_settings_sync(snapshot, notify=False)
                with _get_status_lock(self):
                    notify = (
                        self._settings_dirty != prev_dirty
                        or self._last_settings_save_error is not prev_error
                    )
                return ok, notify, None
            logger.error("Failed to save settings to %s: %s", self.settings_path, e, exc_info=True)
            with _get_status_lock(self):
                notify = self._last_settings_save_error is not e
                self._last_settings_save_error = e
            return False, notify, None
        except OSError as e:
            logger.error("Failed to save settings to %s: %s", self.settings_path, e, exc_info=True)
            with _get_status_lock(self):
                notify = self._last_settings_save_error is not e
                self._last_settings_save_error = e
            return False, notify, None
        return True, False, confirmation


if TYPE_CHECKING:
    config: AppConfig

_config_lock = threading.RLock()


def __getattr__(name: str) -> AppConfig:
    if name != "config":
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _config_lock:
        value = globals().get("config")
        if value is None:
            value = AppConfig()
            globals()["config"] = value
        return value


def get_active_game_id(default: str = "") -> str:
    """Return the active game ID from runtime state or fallback to the provided default."""
    return __getattr__("config").get_active_game_id(default)


_libc_lock = threading.Lock()
_libc_loaded = False
_malloc_trim_fn: Any = None
_allocator_configured = False
_allocator_configured_result = False

# glibc mallopt(3) option constants on Linux.
_M_TRIM_THRESHOLD = -1
_M_MMAP_THRESHOLD = -3
_M_ARENA_MAX = -8
_DEFAULT_NATIVE_ARENA_MAX = 2
_DEFAULT_NATIVE_MMAP_THRESHOLD = 128 * 1024
_DEFAULT_NATIVE_TRIM_THRESHOLD = 128 * 1024


def _parse_glibc_tunables(raw: str) -> set[str]:
    """Return glibc tunable names with non-empty values from GLIBC_TUNABLES."""
    overrides: set[str] = set()
    for entry in raw.split(":"):
        name, sep, value = entry.partition("=")
        if sep and name and value:
            overrides.add(name)
    return overrides


def configure_native_allocator() -> bool:
    """Tune glibc malloc arenas and mmap/trim thresholds for long-lived GUI sessions.

    Bounding arena count avoids multi-thread arena fragmentation across background
    worker pools, and setting an explicit M_MMAP_THRESHOLD disables glibc's dynamic
    threshold inflation (up to 32 MiB) so large temporary allocations return directly
    to the OS on free. Respects explicit user MALLOC_* and GLIBC_TUNABLES overrides.
    """
    global _allocator_configured, _allocator_configured_result
    with _libc_lock:
        if _allocator_configured:
            return _allocator_configured_result
        result = False
        try:
            import ctypes
            import sys

            if sys.platform.startswith("linux"):
                libc = ctypes.CDLL("libc.so.6")
                mallopt_fn = libc.mallopt
                mallopt_fn.argtypes = [ctypes.c_int, ctypes.c_int]
                mallopt_fn.restype = ctypes.c_int
                tunables = _parse_glibc_tunables(os.environ.get("GLIBC_TUNABLES", ""))
                options = (
                    (
                        "MALLOC_ARENA_MAX",
                        "glibc.malloc.arena_max",
                        _M_ARENA_MAX,
                        _DEFAULT_NATIVE_ARENA_MAX,
                    ),
                    (
                        "MALLOC_MMAP_THRESHOLD_",
                        "glibc.malloc.mmap_threshold",
                        _M_MMAP_THRESHOLD,
                        _DEFAULT_NATIVE_MMAP_THRESHOLD,
                    ),
                    (
                        "MALLOC_TRIM_THRESHOLD_",
                        "glibc.malloc.trim_threshold",
                        _M_TRIM_THRESHOLD,
                        _DEFAULT_NATIVE_TRIM_THRESHOLD,
                    ),
                )
                for env_var, tunable_name, option, value in options:
                    if not os.environ.get(env_var) and tunable_name not in tunables:
                        mallopt_fn(option, value)
                result = True
        except (OSError, AttributeError) as e:
            logger.debug("glibc mallopt allocator tuning unavailable: %s", e)
        _allocator_configured_result = result
        _allocator_configured = True
        return result


def trim_native_heap() -> None:
    """Release freed glibc malloc arena pages back to the OS."""
    global _libc_loaded, _malloc_trim_fn
    if not _libc_loaded:
        with _libc_lock:
            if not _libc_loaded:
                try:
                    import ctypes

                    libc = ctypes.CDLL("libc.so.6")
                    trim_fn = libc.malloc_trim
                    trim_fn.argtypes = [ctypes.c_size_t]
                    trim_fn.restype = ctypes.c_int
                    _malloc_trim_fn = trim_fn
                except (OSError, AttributeError) as e:
                    logger.debug("malloc_trim(0) unavailable or failed: %s", e)
                    _malloc_trim_fn = None
                _libc_loaded = True
    if _malloc_trim_fn is not None:
        _malloc_trim_fn(0)


def trim_memory() -> None:
    """Trigger garbage collection and release heap pages back to the OS."""
    gc.collect()
    trim_native_heap()
