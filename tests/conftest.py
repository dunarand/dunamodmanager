"""Global pytest fixtures and test isolation setup."""

import copy
import gc
import http.client
import os
import pickle
import sys
import tempfile
import threading
import time
import tracemalloc
import urllib.error
import urllib.request
from collections.abc import ItemsView, Iterator, Mapping, MutableMapping, ValuesView
from concurrent.futures import FIRST_COMPLETED, wait
from contextlib import ExitStack
from pathlib import Path
from typing import TYPE_CHECKING, Any, Generator
from unittest.mock import Mock
from urllib.parse import urlsplit

# 1. Isolate XDG directories immediately at process level before ANY project import
# This ensures module-level evaluation in dunamodmanager.core.config never binds to host user paths.
_GLOBAL_TEST_DIR = tempfile.TemporaryDirectory()
_global_test_path = Path(_GLOBAL_TEST_DIR.name)
(_global_test_path / "config").mkdir(parents=True, exist_ok=True)
(_global_test_path / "data").mkdir(parents=True, exist_ok=True)
(_global_test_path / "cache").mkdir(parents=True, exist_ok=True)
(_global_test_path / "state").mkdir(parents=True, exist_ok=True)

os.environ["XDG_CONFIG_HOME"] = str(_global_test_path / "config")
os.environ["XDG_DATA_HOME"] = str(_global_test_path / "data")
os.environ["XDG_CACHE_HOME"] = str(_global_test_path / "cache")
os.environ["XDG_STATE_HOME"] = str(_global_test_path / "state")

# Isolate session D-Bus address so tests never connect to host D-Bus daemon
# or auto-activate host services. Subprocesses running dbus-run-session set their own.
os.environ["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={_global_test_path / 'isolated_bus.sock'}"

# Ensure headless test execution never prompts host desktop keyring for authentication
os.environ["DMM_DEV_PLAINTEXT_KEYRING"] = "1"

# Isolate from host packaging environments (e.g., running pytest from an AppImage/Flatpak/Snap IDE)
for _packaging_var in (
    "APPIMAGE",
    "APPDIR",
    "OWD",
    "DMM_APPIMAGE",
    "FLATPAK_ID",
    "SNAP",
    "SNAP_NAME",
):
    os.environ.pop(_packaging_var, None)

# Force software rendering and test accessibility backend to avoid host GPU & AT-SPI contention
os.environ.setdefault("GSK_RENDERER", "cairo")
os.environ.setdefault("GTK_A11Y", "test")

# Lower process priority so headless tests do not preempt desktop compositor or UI threads
try:
    if hasattr(os, "nice"):
        _current_nice = os.nice(0)
        if _current_nice <= 0:
            os.nice(10 - _current_nice)
except OSError, AttributeError:
    pass

import pytest  # noqa: E402

from dunamodmanager.core.config import config  # noqa: E402
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader  # noqa: E402
from dunamodmanager.core.plugins.registry import (  # noqa: E402
    GamePluginRegistry,
    plugin_registry,
)

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager

# Snapshot pristine default plugins to eliminate redundant disk YAML reloads across tests.
# Must use an empty temporary directory for user overlays so host user configurations
# in ~/.config/dunamodmanager/plugins/ cannot pollute the test suite.
with tempfile.TemporaryDirectory() as _tmp_user_dir:
    _clean_overlay_loader = PluginOverlayLoader(user_dir=Path(_tmp_user_dir))
    _clean_registry = GamePluginRegistry(overlay_loader=_clean_overlay_loader, eager=True)
    _pristine_plugins_snapshot: dict[str, Any] = copy.deepcopy(_clean_registry._plugins)

_alias_lists: dict[int, list[str]] = {}
_pristine_pickles: dict[int, bytes] = {}
_pristine_key_to_pid: dict[str, int] = {}
for _key, _plugin in _pristine_plugins_snapshot.items():
    _pid = id(_plugin)
    _pristine_key_to_pid[_key] = _pid
    if _pid not in _alias_lists:
        _alias_lists[_pid] = []
        _pristine_pickles[_pid] = pickle.dumps(_plugin, protocol=pickle.HIGHEST_PROTOCOL)
    _alias_lists[_pid].append(_key)

_pristine_aliases: dict[int, tuple[str, ...]] = {
    pid: tuple(keys) for pid, keys in _alias_lists.items()
}
_pristine_full_pickle: bytes = pickle.dumps(
    _pristine_plugins_snapshot, protocol=pickle.HIGHEST_PROTOCOL
)
del _alias_lists


class _IsolatedPluginMapping(MutableMapping[str, Any]):
    """Copy-on-access mapping isolating pristine plugin objects per test without full deepcopy."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._materialized: dict[str, Any] = {}
        self._lazy_pids: dict[str, int] = dict(_pristine_key_to_pid)

    def _materialize_key(self, key: str) -> None:
        with self._lock:
            pid = self._lazy_pids.get(key)
            if pid is None:
                return
            clone = pickle.loads(_pristine_pickles[pid])
            for alias in _pristine_aliases[pid]:
                if self._lazy_pids.pop(alias, None) is not None:
                    self._materialized[alias] = clone

    def _materialize_all(self) -> None:
        with self._lock:
            if not self._lazy_pids:
                return
            if not self._materialized and len(self._lazy_pids) == len(_pristine_key_to_pid):
                self._lazy_pids.clear()
                self._materialized = pickle.loads(_pristine_full_pickle)
                return
            for key in list(self._lazy_pids):
                self._materialize_key(key)

    def __getitem__(self, key: str) -> Any:
        with self._lock:
            if key in self._lazy_pids:
                self._materialize_key(key)
            return self._materialized[key]

    def __setitem__(self, key: str, value: Any) -> None:
        with self._lock:
            self._lazy_pids.pop(key, None)
            self._materialized[key] = value

    def __delitem__(self, key: str) -> None:
        with self._lock:
            if self._lazy_pids.pop(key, None) is None and key not in self._materialized:
                raise KeyError(key)
            self._materialized.pop(key, None)

    def __iter__(self) -> Iterator[str]:
        with self._lock:
            return iter([*self._materialized, *self._lazy_pids])

    def __len__(self) -> int:
        with self._lock:
            return len(self._materialized) + len(self._lazy_pids)

    def __contains__(self, key: object) -> bool:
        with self._lock:
            return key in self._materialized or key in self._lazy_pids

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            if key in self._lazy_pids:
                self._materialize_key(key)
            return self._materialized.get(key, default)

    def clear(self) -> None:
        with self._lock:
            self._lazy_pids.clear()
            self._materialized.clear()

    def copy(self) -> dict[str, Any]:
        with self._lock:
            self._materialize_all()
            return dict(self._materialized)

    def values(self) -> ValuesView[Any]:
        with self._lock:
            self._materialize_all()
            return self._materialized.values()

    def items(self) -> ItemsView[str, Any]:
        with self._lock:
            self._materialize_all()
            return self._materialized.items()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Mapping):
            return NotImplemented
        with self._lock:
            if len(self) != len(other):
                return False
            self._materialize_all()
            if isinstance(other, _IsolatedPluginMapping):
                other._materialize_all()
                return self._materialized == other._materialized
            return self._materialized == (other if isinstance(other, dict) else dict(other))

    def __repr__(self) -> str:
        with self._lock:
            self._materialize_all()
            return repr(self._materialized)


def _install_isolated_plugin_snapshot() -> None:
    with plugin_registry._lock:
        plugin_registry._plugins_map = _IsolatedPluginMapping()  # type: ignore[assignment]
        plugin_registry._all_loaded = True
        plugin_registry._reload_generation += 1


_install_isolated_plugin_snapshot()


_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_EXTERNAL_HTTP_DISABLED = "External network access is disabled in tests"


@pytest.fixture(scope="session", autouse=True)
def block_external_network() -> Generator[None, None, None]:
    """Allow local HTTP servers while rejecting external requests and connections."""
    import requests
    from urllib3.util import connection as urllib3_connection

    request = requests.sessions.Session.request
    send = requests.sessions.Session.send
    opener_open = urllib.request.OpenerDirector.open
    create_connection = urllib3_connection.create_connection

    def guarded_request(session, method, url, *args, **kwargs):
        url_text = url.decode("utf-8") if isinstance(url, bytes) else str(url)
        if urlsplit(url_text).hostname not in _LOOPBACK_HOSTS:
            raise requests.ConnectionError(_EXTERNAL_HTTP_DISABLED)
        return request(session, method, url, *args, **kwargs)

    def guarded_send(session, prepared_request, **kwargs):
        # Redirects can send a new request without going through Session.request.
        if urlsplit(prepared_request.url).hostname not in _LOOPBACK_HOSTS:
            raise requests.ConnectionError(_EXTERNAL_HTTP_DISABLED)
        return send(session, prepared_request, **kwargs)

    def guarded_open(opener, fullurl, *args, **kwargs):
        url = fullurl.full_url if isinstance(fullurl, urllib.request.Request) else fullurl
        parsed = urlsplit(url)
        if parsed.hostname not in _LOOPBACK_HOSTS and not (
            parsed.scheme in {"file", "data"} and not parsed.netloc
        ):
            raise urllib.error.URLError(_EXTERNAL_HTTP_DISABLED)
        return opener_open(opener, fullurl, *args, **kwargs)

    def guard_connect(connect):
        def guarded_connect(connection):
            if connection.host.lower() not in _LOOPBACK_HOSTS or (
                connection._tunnel_host and connection._tunnel_host.lower() not in _LOOPBACK_HOSTS
            ):
                raise ConnectionError(_EXTERNAL_HTTP_DISABLED)
            return connect(connection)

        return guarded_connect

    def guarded_create_connection(address, *args, **kwargs):
        # urllib3 overrides http.client's connect method and can use a proxy.
        if address[0].lower() not in _LOOPBACK_HOSTS:
            raise ConnectionError(_EXTERNAL_HTTP_DISABLED)
        return create_connection(address, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(requests.sessions.Session, "request", guarded_request)
        patch.setattr(requests.sessions.Session, "send", guarded_send)
        patch.setattr(urllib.request.OpenerDirector, "open", guarded_open)
        for connection_class in (http.client.HTTPConnection, http.client.HTTPSConnection):
            patch.setattr(connection_class, "connect", guard_connect(connection_class.connect))
        patch.setattr(urllib3_connection, "create_connection", guarded_create_connection)
        yield


def _noop_trim_memory() -> None:
    """No-op replacement for trim_memory during tests."""


@pytest.fixture(scope="session", autouse=True)
def disable_trim_memory() -> Generator[None, None, None]:
    """Skip expensive full-heap gc.collect() and malloc_trim() calls during test runs."""
    import dunamodmanager.core.config as config_module

    orig_trim_memory = config_module.trim_memory
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config_module, "trim_memory", _noop_trim_memory)
        for module_name, module in list(sys.modules.items()):
            if (
                module is not None
                and module_name.startswith("dunamodmanager.")
                and getattr(module, "trim_memory", None) is orig_trim_memory
            ):
                patch.setattr(module, "trim_memory", _noop_trim_memory)
        yield


@pytest.fixture(autouse=True)
def reset_plugin_registry() -> Generator[None, None, None]:
    """Restore pristine in-memory snapshot of game plugins before each test."""
    from dunamodmanager.core.parser import clear_game_domain_cache

    _install_isolated_plugin_snapshot()
    clear_game_domain_cache()
    try:
        yield
    finally:
        _install_isolated_plugin_snapshot()
        clear_game_domain_cache()


@pytest.fixture(autouse=True)
def isolate_test_environment(
    tmp_path: Path, reset_plugin_registry: None
) -> Generator[None, None, None]:
    """
    Ensure all tests run with completely isolated temporary configuration,
    plugins, and data directories so real user config files are never touched.
    """
    from dunamodmanager.core.api.auth import clear_cached_credentials
    from dunamodmanager.core.events import event_bus
    from dunamodmanager.core.i18n import set_locale

    state = config.state
    # Preserve references to shared services and locks while copying mutable settings.
    orig_config = copy.deepcopy(
        vars(config),
        {
            id(value): value
            for value in (state, config._registry, config._save_lock, config._appearance_save_lock)
        },
    )
    orig_state = copy.deepcopy(
        vars(state),
        {id(value): value for value in (state._lock, state.persistence_queue)},
    )
    orig_plugins_dir = plugin_registry.plugins_dir
    orig_overlay = plugin_registry.overlay_loader
    orig_user_dir = orig_overlay.user_dir
    test_config_dir = tmp_path / "test_config"
    test_data_dir = tmp_path / "test_data"
    test_cache_dir = tmp_path / "test_cache"
    test_state_dir = tmp_path / "test_state"
    test_plugins_dir = test_config_dir / "dunamodmanager" / "plugins"
    was_tracing = tracemalloc.is_tracing()

    # Keep the environment patched until after test-local monkeypatches are undone.
    with pytest.MonkeyPatch.context() as patch:
        for name, directory in (
            ("CONFIG", test_config_dir),
            ("DATA", test_data_dir),
            ("CACHE", test_cache_dir),
            ("STATE", test_state_dir),
        ):
            directory.mkdir()
            patch.setenv(f"XDG_{name}_HOME", str(directory))
        test_plugins_dir.mkdir(parents=True)

        try:
            clear_cached_credentials()
            config.config_dir = test_config_dir / "dunamodmanager"
            config.data_dir = test_data_dir / "dunamodmanager"
            config.cache_dir = test_cache_dir / "dunamodmanager"
            config.settings_path = config.config_dir / "settings.json"
            config.db_path = config.data_dir / "app.db"
            config.staging_root = config.data_dir / "staging"
            config.downloaded_mods_root = config.data_dir / "downloads"
            config.logs_dir = config.data_dir / "logs"
            config.image_cache_dir = config.cache_dir / "images"

            state.state_dir = test_state_dir / "dunamodmanager"
            state.state_path = state.state_dir / "state.json"
            state.persistence_queue = None
            state.load_state()
            plugin_registry.plugins_dir = test_plugins_dir
            orig_overlay.user_dir = test_plugins_dir
            _reset_process_caches(config.cache_dir / "storage")

            texture_module = sys.modules.get("dunamodmanager.gui.cache.texture_cache")
            if texture_module is not None:
                texture_module.texture_cache.connect_events()

            yield
        finally:
            try:
                with ExitStack() as cleanup:
                    cleanup.callback(set_locale, "en-US")
                    cleanup.callback(clear_cached_credentials)
                    cleanup.callback(event_bus.clear)
                    cleanup.callback(config.flush_background_persistence)
                    cleanup.callback(_reset_gui_singletons)
                    dev_module = sys.modules.get("dunamodmanager.core.dev.harness")
                    if dev_module is not None:
                        cleanup.callback(dev_module.dev_harness.reset)
                    logger_module = sys.modules.get("dunamodmanager.core.logger")
                    if logger_module is not None:
                        cleanup.callback(logger_module.gui_handler.clear_callbacks)
                        cleanup.callback(logger_module.gui_handler.clear_buffer)
                    cleanup.callback(_reset_background_services)
                    _drain_background_work()
                    image_cache = sys.modules.get("dunamodmanager.core.image_cache")
                    if image_cache is not None:
                        with image_cache._lock:
                            image_cache._validated_covers.clear()
                            with image_cache._revision_lock:
                                image_cache._revisions.clear()
            finally:
                if not was_tracing and tracemalloc.is_tracing():
                    tracemalloc.stop()
                vars(state).clear()
                vars(state).update(orig_state)
                vars(config).clear()
                vars(config).update(orig_config)
                _reset_process_caches(config.cache_dir / "storage")
                plugin_registry.plugins_dir = orig_plugins_dir
                plugin_registry.overlay_loader = orig_overlay
                orig_overlay.user_dir = orig_user_dir


_DISPLAY_STACK = pytest.StashKey[ExitStack]()
_DISPLAY_ERROR = pytest.StashKey[str]()
_MAX_GLIB_DRAIN = 256
_BACKGROUND_DRAIN_TIMEOUT = 5.0


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    """Provision a dedicated controller-owned Xvfb display for each xdist worker process."""
    from scripts.test_display import parent_namespaced_xvfb, spawn_namespaced_xvfb

    if (spec := parent_namespaced_xvfb()) is None:
        return
    node_config = getattr(node, "config", None)
    if node_config is not None and node_config.getoption("markexpr").split() == ["not", "gui"]:
        return
    host_tmp, host_network, _controller_display = spec
    stack = node_config.stash.get(_DISPLAY_STACK, None) if node_config is not None else None
    if stack is None:
        node.workerinput["dmm_parent_xvfb"] = spec
        return
    worker_display = stack.enter_context(spawn_namespaced_xvfb())
    node.workerinput["dmm_parent_xvfb"] = (host_tmp, host_network, worker_display)


def pytest_sessionstart(session: pytest.Session) -> None:
    """Prepare for GTK imports during collection without reaching the host display."""
    stack = ExitStack()
    session.config.stash[_DISPLAY_STACK] = stack
    session.config.add_cleanup(stack.close)
    environment = stack.enter_context(pytest.MonkeyPatch.context())
    environment.setenv("GDK_BACKEND", "x11")  # DISPLAY is required for an X11 connection.
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROADWAY_DISPLAY"):
        environment.delenv(name, raising=False)

    # Directory, keyword and cached-failure selections can include marked GUI tests.
    if session.config.getoption("markexpr").split() == ["not", "gui"]:
        return

    from scripts.test_display import (
        headless_display,
        parent_namespaced_xvfb,
        use_parent_namespaced_xvfb,
    )

    try:
        workerinput = getattr(session.config, "workerinput", None)
        if isinstance(workerinput, dict) and (spec := workerinput.get("dmm_parent_xvfb")):
            use_parent_namespaced_xvfb(*spec)
        if os.environ.get("DMM_PYTEST_REQUIRE_XVFB") == "1" and parent_namespaced_xvfb() is None:
            raise RuntimeError(
                "Use python -m scripts.pytest_xvfb to run Xvfb in private namespaces."
            )
        stack.enter_context(headless_display())
    except (OSError, RuntimeError) as exc:
        session.config.stash[_DISPLAY_ERROR] = str(exc)


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Make GUI directory selections available through the gui marker too."""
    test_root = Path(__file__).parent
    for item in items:
        if item.path.is_relative_to(test_root) and "gui" in item.path.relative_to(test_root).parts:
            item.add_marker(pytest.mark.gui)


def pytest_collection_finish(session: pytest.Session) -> None:
    """Check the private display once, after pytest has applied all selections."""
    if session.config.getoption("collectonly") or not any(
        item.get_closest_marker("gui") is not None for item in session.items
    ):
        return
    error = session.config.stash.get(_DISPLAY_ERROR, None)
    if error:
        pytest.exit(f"GTK display unavailable: {error}", returncode=4)

    try:
        import gi

        gi.require_version("Gtk", "4.0")
        gi.require_version("Adw", "1")
        from gi.repository import Adw, Gdk
    except ImportError, ValueError:
        return

    Adw.init()
    if Gdk.Display.get_default() is None:
        pytest.exit(
            "GTK display unavailable: GTK could not connect to the private display. "
            "Check the test environment's Unix socket permissions.",
            returncode=4,
        )


def _reset_process_caches(disk_cache_dir: Path) -> None:
    """Clear process-global caches and rebind DiskCache to the isolated test directory."""
    disk_cache_module = sys.modules.get("dunamodmanager.core.cache.disk_cache")
    if disk_cache_module is not None:
        dc = getattr(disk_cache_module, "disk_cache", None)
        if dc is not None:
            with dc._lock:
                dc.base_dir = disk_cache_dir
                dc._total_size = None
                dc._dir_mtimes = None

    memory_cache_module = sys.modules.get("dunamodmanager.core.cache.memory_cache")
    if memory_cache_module is not None:
        mc = getattr(memory_cache_module, "memory_cache", None)
        if mc is not None:
            mc.clear()

    github_module = sys.modules.get("dunamodmanager.core.services.github_service")
    if github_module is not None:
        with github_module._metadata_cache_lock:
            github_module._metadata_cache.clear()
            github_module._disk_cache_salts.clear()
        with github_module._cooldown_lock:
            github_module._credential_cooldowns.clear()

    api_client_module = sys.modules.get("dunamodmanager.core.api.client")
    if api_client_module is not None:
        client = getattr(api_client_module, "nexus_client", None)
        if client is not None:
            with client._numeric_game_id_cache_lock:
                client._numeric_game_id_cache.clear()
            transport = getattr(client, "transport", None)
            cooldowns = getattr(transport, "cooldown_tracker", None)
            if cooldowns is not None and hasattr(cooldowns, "_cooldowns"):
                with cooldowns._lock:
                    cooldowns._cooldowns.clear()

    mod_details_utils = sys.modules.get("dunamodmanager.gui.mod_details.utils")
    if mod_details_utils is not None:
        get_archive_contents = getattr(mod_details_utils, "get_archive_contents", None)
        if get_archive_contents is not None and hasattr(get_archive_contents, "cache_clear"):
            get_archive_contents.cache_clear()


def _reset_background_services() -> None:
    downloader = sys.modules.get("dunamodmanager.core.downloader")
    if downloader is not None:
        downloader.downloader.reset()
    scheduler = sys.modules.get("dunamodmanager.core.services.post_download_service")
    if scheduler is not None:
        scheduler.reset_post_download_scheduler()
        with scheduler._scheduler_lock:
            scheduler._default_manager_factory = None


def _drain_background_work() -> None:
    """Wait for workers and follow-up dispatch before restoring the test's paths."""
    glib = sys.modules.get("gi.repository.GLib")
    context = None
    if glib is not None:
        try:
            context = glib.MainContext.default()
        except ImportError:
            context = None
    deadline = time.monotonic() + _BACKGROUND_DRAIN_TIMEOUT
    drain_count = 0
    while True:
        while context is not None and drain_count < _MAX_GLIB_DRAIN and context.pending():
            context.iteration(False)
            drain_count += 1

        pending = set()
        async_helpers = sys.modules.get("dunamodmanager.gui.utils.async_helpers")
        if async_helpers is not None:
            with async_helpers._task_lock:
                pending.update(
                    future for future in async_helpers._pending_tasks if not future.done()
                )
        image_cache = sys.modules.get("dunamodmanager.core.image_cache")
        if image_cache is not None:
            with image_cache._cover_condition:
                pending.update(future for future in image_cache._cover_futures if not future.done())

        if not pending:
            if context is None or drain_count == _MAX_GLIB_DRAIN or not context.pending():
                return
            continue
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            pytest.fail(f"{len(pending)} background tasks did not finish during test teardown")
        wait(pending, timeout=min(0.01, remaining), return_when=FIRST_COMPLETED)


def _reset_gui_singletons() -> None:
    """Release GTK singleton state without importing any GUI modules."""
    for module_name, class_name, attribute in (
        ("dependency_graph.window", "DependencyGraphWindow", "_instance"),
        ("help_window", "HelpWindow", "_instance"),
        ("mod_details.properties_window", "ModPropertiesWindow", "_instance"),
        ("preferences.window", "PreferencesWindow", "_instance"),
        ("profiles_dialog", "ProfilesDialog", "_instance"),
        ("tags_dialog", "TagsDialog", "_instance"),
        ("wiki_help_window", "WikiHelpWindow", "_instance"),
        ("views.mod_column_view", "ModColumnView", "_active_mod_popover"),
    ):
        mod = sys.modules.get(f"dunamodmanager.gui.{module_name}")
        if mod is not None:
            cls = getattr(mod, class_name, None)
            if cls is not None:
                setattr(cls, attribute, None)

    texture_module = sys.modules.get("dunamodmanager.gui.cache.texture_cache")
    if texture_module is not None:
        texture_module.texture_cache.close()


@pytest.fixture
def active_gui_game(test_plugin: Any) -> None:
    """Select the synthetic game for GUI test directories."""
    config.state.active_game_id = test_plugin.game_id


def _release_destroyed_window_refs(windows: list[Any]) -> None:
    """Break Python-to-widget cycles on destroyed test windows so mocks do not bloat gen-2."""
    from gi.repository import Gtk

    for win in windows:
        owned: list[Any] = []
        seen: set[int] = set()
        stack: list[Any] = [win]
        while stack:
            obj = stack.pop()
            oid = id(obj)
            if oid in seen:
                continue
            seen.add(oid)
            is_dmm = type(obj).__module__.startswith("dunamodmanager.")
            if (
                obj is not win
                and is_dmm
                and (isinstance(obj, Gtk.Widget) or getattr(obj, "window", None) is win)
            ):
                owned.append(obj)
            if isinstance(obj, Gtk.Widget):
                try:
                    child = obj.get_first_child()
                    while child is not None:
                        stack.append(child)
                        child = child.get_next_sibling()
                except Exception:
                    pass
            if is_dmm and hasattr(obj, "__dict__"):
                for val in list(obj.__dict__.values()):
                    if isinstance(val, Gtk.Widget) or (
                        type(val).__module__.startswith("dunamodmanager.")
                        and getattr(val, "window", None) is win
                    ):
                        stack.append(val)
        for setter_name in ("set_content", "set_child"):
            setter = getattr(win, setter_name, None)
            if callable(setter):
                try:
                    setter(None)
                    break
                except Exception:
                    pass
        for obj in owned:
            try:
                obj.__dict__.clear()
            except Exception:
                pass
        try:
            win.__dict__.clear()
        except Exception:
            pass


_ACTIVE_GTK_WINDOW_TRACKER: list[Any] | None = None


def untrack_gtk_windows(*windows: Any) -> None:
    """Release test-created GTK windows from the session cleanup tracker for GC tests."""
    tracker = _ACTIVE_GTK_WINDOW_TRACKER
    if tracker is None:
        return
    for win in windows:
        while win in tracker:
            tracker.remove(win)


@pytest.fixture(autouse=True)
def cleanup_gtk_windows(
    request: pytest.FixtureRequest, isolate_test_environment: None
) -> Generator[None, None, None]:
    global _ACTIVE_GTK_WINDOW_TRACKER
    # Backend tests must never initialize GTK merely because this fixture is autouse.
    relative = request.node.path.relative_to(Path(__file__).parent)
    in_gui_directory = "gui" in relative.parts
    if not in_gui_directory and request.node.get_closest_marker("gui") is None:
        yield
        return

    if in_gui_directory:
        request.getfixturevalue("active_gui_game")
    created: list[Any] = []
    _ACTIVE_GTK_WINDOW_TRACKER = created
    orig_init = None
    orig_present = None
    orig_set_visible = None
    orig_file_open = None
    orig_file_save = None
    orig_check_dmm = None
    gtk_mod = None
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gtk  # type: ignore

        gtk_mod = Gtk
        orig_init = Gtk.Window.__init__
        orig_present = Gtk.Window.present
        orig_set_visible = Gtk.Window.set_visible
        orig_file_open = getattr(Gtk.FileDialog, "open", None)
        orig_file_save = getattr(Gtk.FileDialog, "save", None)

        from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

        orig_check_dmm = UpdateCheckController.check_for_dmm_updates_async
        UpdateCheckController.check_for_dmm_updates_async = lambda self, manual=False: None  # type: ignore[assignment]

        def wrapped_init(self: Any, *args: Any, **kwargs: Any) -> None:
            if orig_init is not None:
                orig_init(self, *args, **kwargs)
            created.append(self)

        Gtk.Window.__init__ = wrapped_init  # type: ignore[method-assign]
        Gtk.Window.present = lambda self: None  # type: ignore[method-assign]
        Gtk.Window.set_visible = lambda self, visible=True: None  # type: ignore[method-assign]
        Gtk.FileDialog.open = lambda self, *args, **kwargs: None  # type: ignore[method-assign]
        Gtk.FileDialog.save = lambda self, *args, **kwargs: None  # type: ignore[method-assign]
    except ImportError, ValueError:
        pass

    # Keep cyclic GC off background worker threads while GTK widgets are live,
    # then collect cyclic GTK garbage deterministically on the main thread below.
    was_gc_enabled = gc.isenabled()
    gc.disable()
    _, before_gen1, before_gen2 = gc.get_count()
    try:
        yield
    finally:
        _ACTIVE_GTK_WINDOW_TRACKER = None
        try:
            if orig_init is not None and gtk_mod is not None:
                gtk_mod.Window.__init__ = orig_init  # type: ignore[method-assign]
            if orig_present is not None and gtk_mod is not None:
                gtk_mod.Window.present = orig_present  # type: ignore[method-assign]
            if orig_set_visible is not None and gtk_mod is not None:
                gtk_mod.Window.set_visible = orig_set_visible  # type: ignore[method-assign]
            if orig_file_open is not None and gtk_mod is not None:
                gtk_mod.FileDialog.open = orig_file_open  # type: ignore[method-assign]
            if orig_file_save is not None and gtk_mod is not None:
                gtk_mod.FileDialog.save = orig_file_save  # type: ignore[method-assign]
            if orig_check_dmm is not None:
                UpdateCheckController.check_for_dmm_updates_async = orig_check_dmm

            with ExitStack() as managers:
                seen_managers = set()
                destroyed = list(reversed(created))
                had_windows = bool(destroyed)
                for win in destroyed:
                    manager = getattr(win, "manager", None)
                    if manager is not None and not isinstance(manager, Mock):
                        close = getattr(manager, "close", None)
                        if callable(close) and id(manager) not in seen_managers:
                            seen_managers.add(id(manager))
                            managers.callback(close)
                    try:
                        win.destroy()
                    except Exception:
                        pass
                created.clear()
                if had_windows:
                    _drain_background_work()
                    _release_destroyed_window_refs(destroyed)
                destroyed.clear()
            if had_windows:
                _, thresh1, thresh2 = gc.get_threshold()
                _, after_gen1, after_gen2 = gc.get_count()
                if after_gen2 > before_gen2 or after_gen2 >= thresh2:
                    gc.collect(2)
                elif after_gen1 > before_gen1 or after_gen1 >= thresh1:
                    gc.collect(1)
                else:
                    gc.collect(0)
                _drain_background_work()
            else:
                gc.collect(0)
        finally:
            if was_gc_enabled:
                gc.enable()


@pytest.fixture
def isolated_db(tmp_path: Path) -> Generator["DatabaseManager", None, None]:
    """Provides a fresh, fully-migrated SQLite database in isolated temp storage."""
    from dunamodmanager.core.db import DatabaseManager

    db = DatabaseManager(tmp_path / "test_dmm.sqlite")
    try:
        yield db
    finally:
        db.close()


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    session.config._custom_exitstatus = exitstatus  # type: ignore[attr-defined]
    stack = session.config.stash.get(_DISPLAY_STACK, None)
    if stack is not None:
        stack.close()


def pytest_unconfigure(config: pytest.Config) -> None:
    """
    Allow an explicitly requested toolkit-teardown workaround, never a default.
    Normal runs must finish plugin/interpreter cleanup so lifecycle failures remain visible.
    """
    if os.environ.get("DMM_TEST_FORCE_EXIT") == "1":
        os.write(2, b"DMM_TEST_FORCE_EXIT=1: bypassing normal interpreter finalization.\n")
        exitstatus = getattr(config, "_custom_exitstatus", 1)
        os._exit(exitstatus)


@pytest.hookimpl(hookwrapper=True)
def pytest_report_teststatus(
    report: pytest.TestReport, config: pytest.Config
) -> Generator[None, Any, None]:
    """Suppress individual progress dot characters when QA compact mode is active."""
    outcome = yield
    if os.environ.get("DMM_QA_COMPACT") == "1":
        res = outcome.get_result()
        if res is not None:
            category, letter, word = res
            outcome.force_result((category, "", word))


@pytest.fixture
def test_plugin(tmp_path: Path) -> Any:
    """A synthetic configured game for behavior tests, independent of bundled YAML."""
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.models import DeploymentRule

    deployment = tmp_path / "test_game_root"
    deployment.mkdir(exist_ok=True)
    plugin = BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=deployment,
        domains={"nexus": "test_game", "thunderstore": None},
        deployment_rules=[DeploymentRule("**", "symlink")],
    )
    for key in (plugin.game_id, plugin.display_name.lower(), plugin.domain_name):
        plugin_registry._plugins[key] = plugin
    from dunamodmanager.core.parser import clear_game_domain_cache

    clear_game_domain_cache()
    return plugin


@pytest.fixture
def register_test_mod() -> Any:
    """Allocate explicit test identities; never adapt old production ID inputs."""
    from dunamodmanager.core.models import ModSourceType, ProviderModReference
    from tests.integration.identity_helpers import local_mod_identity

    def register(db: Any, raw: str = "100", *, game: str = "test_game", source: Any = None) -> str:
        if source == ModSourceType.OFFSITE:
            return local_mod_identity(db, game).mod_uid
        return db.identities.get_or_create(
            ProviderModReference(game, source or ModSourceType.NEXUS, raw)
        ).mod_uid

    return register


_GI_STATIC_DUMMY_MODULES = frozenset({"gobject", "glib", "gio", "gtk", "gtk.gdk"})


def pytest_configure(config: pytest.Config) -> None:
    """Prevent pytest-xdist from crashing when unserializing PyGObject C warnings.

    PyGObject C warning types report legacy module names (such as ``gobject``)
    while ``gi`` replaces those entries in ``sys.modules`` with dummy modules
    that raise ``AttributeError`` on attribute lookup.
    """
    if hasattr(config, "workerinput"):
        return
    try:
        import xdist.workermanage as workermanage
    except ImportError:
        return
    original = workermanage.unserialize_warning_message
    if getattr(original, "_dmm_gi_warning_safe", False):
        return

    def _safe_unserialize_warning_message(data: dict[str, Any]) -> Any:
        patched = data
        if (
            data.get("message_module") in _GI_STATIC_DUMMY_MODULES
            or data.get("category_module") in _GI_STATIC_DUMMY_MODULES
        ):
            patched = dict(data)
            if patched.get("message_module") in _GI_STATIC_DUMMY_MODULES:
                patched["message_module"] = "builtins"
                patched["message_class_name"] = "Warning"
            if patched.get("category_module") in _GI_STATIC_DUMMY_MODULES:
                patched["category_module"] = "builtins"
                patched["category_class_name"] = "Warning"
        return original(patched)

    _safe_unserialize_warning_message._dmm_gi_warning_safe = True  # type: ignore[attr-defined]
    workermanage.unserialize_warning_message = _safe_unserialize_warning_message
