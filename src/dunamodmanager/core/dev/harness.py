"""Centralized development and simulation harness for Duna Mod Manager.

Provides typed flags, synthetic scenario generators, and simulation runners.
When no development flags are active, this subsystem is completely inert with
zero production footprint.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from dunamodmanager.core.dev.fixtures import (
    TEST_UNMANAGED_NXM_URI,
    create_fake_activity_feed,
    create_fake_download_jobs,
    create_synthetic_conflict_report,
    create_synthetic_mod_library,
    create_synthetic_troubleshoot_findings,
    get_test_nxm_uri,
    get_test_ror2mm_uri,
)
from dunamodmanager.core.models.enums import DownloadStatus

if TYPE_CHECKING:
    from dunamodmanager.core.dev.catalog import ScenarioCatalog
    from dunamodmanager.core.downloader import DownloadJob, DownloadManager

logger = logging.getLogger(__name__)


def _is_truthy(val: str | None) -> bool:
    """Evaluate whether an environment variable string represents a truthy flag."""
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _is_falsy(val: str | None) -> bool:
    """Evaluate whether an environment variable string represents an explicit falsy flag."""
    if val is None:
        return False
    return val.strip().lower() in ("0", "false", "no", "off")


def _ensure_catalog_cover_images(
    catalog: Any,
    images_dir: Path,
    stop_check: Callable[[], bool] | None = None,
) -> None:
    """Pre-seed minimal valid PNG files for all picture_urls defined in scenario catalog."""
    from urllib.parse import urlparse

    from dunamodmanager.core.dev.archive_server import TINY_PNG
    from dunamodmanager.core.image_cache import is_valid_image

    images_dir.mkdir(parents=True, exist_ok=True)
    for mod in catalog.mods:
        if stop_check and stop_check():
            return
        for rev in mod.revisions.values():
            if stop_check and stop_check():
                return
            if rev.picture_url:
                parsed = urlparse(rev.picture_url)
                file_name = Path(parsed.path).name
                if file_name and file_name.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
                    target = images_dir / file_name
                    if not target.exists() or not is_valid_image(target):
                        try:
                            target.write_bytes(TINY_PNG)
                        except Exception as e:
                            logger.debug("Failed pre-seeding cover image %s: %s", target, e)

    # Sweep and heal any preexisting invalid covers in this development images directory
    try:
        for existing in images_dir.iterdir():
            if stop_check and stop_check():
                return
            if existing.is_file() and existing.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                if not is_valid_image(existing):
                    logger.info(
                        "Repairing corrupted cover image in development cache: %s", existing
                    )
                    existing.write_bytes(TINY_PNG)
    except Exception as e:
        logger.debug("Failed sweeping images_dir for invalid covers: %s", e)


def repair_scenario_cover_caches(
    root_cache_dir: Path | None = None,
    stop_check: Callable[[], bool] | None = None,
) -> int:
    """Find and heal any invalid cover images across development scenario caches."""
    from dunamodmanager.core.dev.archive_server import TINY_PNG
    from dunamodmanager.core.image_cache import is_valid_image

    if root_cache_dir is None:
        root_cache_dir = Path.home() / ".cache" / "dmm-dev" / "scenarios"

    if not root_cache_dir.exists():
        return 0

    repaired = 0
    try:
        for img_path in root_cache_dir.glob("**/images/*"):
            if stop_check and stop_check():
                return repaired
            if img_path.is_file() and img_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
                if not is_valid_image(img_path):
                    logger.info("Repairing invalid cover in development cache: %s", img_path)
                    img_path.write_bytes(TINY_PNG)
                    repaired += 1
    except Exception as e:
        logger.debug("Error while repairing scenario cover caches: %s", e)
    return repaired


class DevHarness:
    """Singleton harness managing developer flags and simulated scenarios."""

    def __init__(self) -> None:
        self._overrides: dict[str, Any] = {}
        self._simulation_running = False
        self._stop_event = threading.Event()
        self._simulation_thread: threading.Thread | None = None
        self._simulated_jobs: list[DownloadJob] = []
        self._fake_api_client: Any = None
        self._fake_thunderstore_client: Any = None
        self._mock_proton_prefix: Path | None = None
        self.captured_slow_io_events: list[dict[str, Any]] = []
        self._dismissed_activity_ids: set[str] = set()
        self._scenario_catalog_snapshot: tuple[ScenarioCatalog | None, str] = (None, "installed")
        self._scenario_active = False
        self._scenario_runtime_enabled = False
        self._scenario_initializing = False
        self._scenario_ready_event = threading.Event()
        self._scenario_init_stop = threading.Event()
        self._scenario_init_thread: threading.Thread | None = None
        self._scenario_init_error: Exception | None = None
        self._scenario_on_ready_callbacks: list[Callable[[], None]] = []
        self._scenario_on_error_callbacks: list[Callable[[Exception], None]] = []
        self._archive_server: Any = None
        self._archive_server_port: int | None = None
        self._active_catalog_path: Path | None = None
        self._active_catalog_mtime: float = 0.0
        self._active_scenario_name: str | None = None
        self._active_phase: str = "installed"
        self._scenario_lock = threading.RLock()
        self._scenario_monitor_thread: threading.Thread | None = None
        self._scenario_monitor_stop = threading.Event()

    @property
    def fake_downloads(self) -> bool:
        """Check if synthetic download queue injection is enabled."""
        if "fake_downloads" in self._overrides:
            return bool(self._overrides["fake_downloads"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_DOWNLOADS"))

    @property
    def unmanaged_nxm(self) -> bool:
        """Check if synthetic unmanaged game NXM link dispatch is enabled."""
        if "unmanaged_nxm" in self._overrides:
            return bool(self._overrides["unmanaged_nxm"])
        return _is_truthy(os.environ.get("DMM_DEV_TEST_NXM"))

    @property
    def fake_activity(self) -> bool:
        """Check if synthetic activity feed injection is enabled."""
        if "fake_activity" in self._overrides:
            return bool(self._overrides["fake_activity"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_ACTIVITY"))

    @property
    def fake_update_active(self) -> bool:
        """Check if synthetic application update notification is enabled."""
        if "fake_update" in self._overrides:
            return bool(self._overrides["fake_update"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_UPDATE")) or _is_truthy(
            os.environ.get("DMM_FAKE_UPDATE")
        )

    @property
    def fake_update(self) -> bool:
        """Alias for fake_update_active for unified flag registry."""
        return self.fake_update_active

    @property
    def is_scenario_initializing(self) -> bool:
        """Check if asynchronous scenario runtime initialization is in flight."""
        return self._scenario_initializing and self._scenario_runtime_enabled

    @property
    def scenario_init_error(self) -> Exception | None:
        """Observable exception captured during scenario initialization, if any failed."""
        return self._scenario_init_error

    @property
    def fake_api(self) -> bool:
        """Check if synthetic Nexus Mods API simulation is enabled."""
        if "fake_api" in self._overrides:
            return bool(self._overrides["fake_api"])
        # Explicit opt-out always wins
        if _is_falsy(os.environ.get("DMM_DEV_FAKE_API")):
            return False
        if _is_truthy(os.environ.get("DMM_DEV_FAKE_API")):
            return True
        if self._scenario_active:
            return True
        if self._scenario_runtime_enabled and self._scenario_initializing:
            if threading.current_thread() is not threading.main_thread():
                self.wait_for_scenario_runtime(timeout=10.0)
                return self._scenario_active
            return False
        return False

    def wait_for_scenario_runtime(self, timeout: float = 10.0) -> bool:
        """Wait for asynchronous scenario initialization to complete.

        Returns True if scenario runtime is active.
        """
        if self._scenario_initializing and self._scenario_runtime_enabled:
            self._scenario_ready_event.wait(timeout=timeout)
        return self._scenario_active

    def _fire_scenario_ready_callbacks(self) -> None:
        callbacks = list(self._scenario_on_ready_callbacks)
        self._scenario_on_ready_callbacks.clear()
        cancel = self._scenario_init_stop
        for cb in callbacks:
            if cancel.is_set() or cancel is not self._scenario_init_stop:
                break
            try:
                cb()
            except Exception as e:
                logger.debug("Scenario on_ready callback error: %s", e)

    def _fire_scenario_error_callbacks(self, exc: Exception) -> None:
        callbacks = list(self._scenario_on_error_callbacks)
        self._scenario_on_error_callbacks.clear()
        cancel = self._scenario_init_stop
        for cb in callbacks:
            if cancel.is_set() or cancel is not self._scenario_init_stop:
                break
            try:
                cb(exc)
            except Exception as e:
                logger.debug("Scenario on_error callback error: %s", e)

    @property
    def scenario_catalog_snapshot(self) -> tuple[ScenarioCatalog | None, str]:
        """Last catalog/phase published by runtime workers; safe for main-loop reads."""
        return self._scenario_catalog_snapshot

    @property
    def archive_server_port(self) -> int:
        """Active bound archive server port, or configured default."""
        if self._archive_server_port is not None:
            return self._archive_server_port
        if self._archive_server is not None and getattr(self._archive_server, "is_running", False):
            return self._archive_server.port
        return int(os.environ.get("DMM_DEV_ARCHIVE_PORT", 8765))

    def is_archive_download_origin(self, authority: str) -> bool:
        """Match the archive server currently owned by the active development session."""
        server = self._archive_server
        return bool(
            server
            and server.is_running
            and authority == f"127.0.0.1:{server.port}"
            and self.fake_api
        )

    def _is_dev_environment_allowed(self, explicit_cat: Path | None = None) -> bool:
        """Evaluate whether development environment or flags allow scenario runtime to activate."""
        if _is_falsy(os.environ.get("DMM_DEV_FAKE_API")):
            return False
        if "fake_api" in self._overrides and not self._overrides["fake_api"]:
            return False
        if "fake_api" in self._overrides and self._overrides["fake_api"]:
            return True
        if explicit_cat is not None:
            return True
        if _is_truthy(os.environ.get("DMM_DEV_CONTAINER")):
            return True
        if _is_truthy(os.environ.get("DMM_DEV_ALLOW_HOST")):
            return True
        if _is_truthy(os.environ.get("DMM_DEV_FAKE_API")):
            return True
        if bool(os.environ.get("DMM_DEV_SCENARIO")):
            return True
        return False

    def _start_scenario_monitor(self) -> None:
        """Start background scenario state monitor if not already active."""
        if self._scenario_monitor_thread is not None:
            if self._scenario_monitor_thread.is_alive():
                if not self._scenario_monitor_stop.is_set():
                    return
            self._scenario_monitor_thread = None

        stop_event = threading.Event()
        self._scenario_monitor_stop = stop_event
        self._scenario_monitor_thread = threading.Thread(
            target=self._scenario_monitor_loop,
            args=(stop_event,),
            name="DMM-ScenarioMonitor",
            daemon=True,
        )
        self._scenario_monitor_thread.start()

    def _stop_scenario_monitor(self, timeout: float = 1.0) -> None:
        """Stop background scenario state monitor thread."""
        self._scenario_monitor_stop.set()
        thread = self._scenario_monitor_thread
        if thread is not None:
            if thread is not threading.current_thread() and thread.is_alive():
                thread.join(timeout=timeout)
            if not thread.is_alive():
                self._scenario_monitor_thread = None

    def _scenario_monitor_loop(self, stop_event: threading.Event | None = None) -> None:
        """Periodic background monitor loop checking for scenario changes across processes."""
        local_stop = stop_event if stop_event is not None else self._scenario_monitor_stop
        try:
            while not local_stop.wait(0.01):
                if local_stop.is_set() or not self._scenario_runtime_enabled:
                    break
                try:
                    self.sync_scenario_runtime()
                except Exception as e:
                    logger.debug("Scenario monitor error: %s", e)
        finally:
            with self._scenario_lock:
                if self._scenario_monitor_thread is threading.current_thread():
                    self._scenario_monitor_thread = None

    def _apply_scenario_catalog(
        self, cat_path: Path, cancel: threading.Event | None = None
    ) -> bool:
        """Apply or switch scenario catalog, managing archive server and synthetic cover images."""
        from dunamodmanager.core.dev.catalog import load_scenario_catalog

        cancel = cancel if cancel is not None else self._scenario_init_stop

        def cancelled() -> bool:
            return (
                cancel.is_set()
                or cancel is not self._scenario_init_stop
                or not self._scenario_runtime_enabled
            )

        catalog = load_scenario_catalog(cat_path)
        curr_mtime = cat_path.stat().st_mtime
        if cancelled():
            return False

        cache_base = (
            Path.home() / ".cache" / "dmm-dev" / "scenarios" / catalog.scenario / "archives"
        )
        cache_base.mkdir(parents=True, exist_ok=True)

        images_dir = cache_base / "images"
        _ensure_catalog_cover_images(
            catalog,
            images_dir,
            stop_check=cancelled,
        )

        if cancelled():
            return False

        with self._scenario_lock:
            if cancelled():
                return False

            if self._archive_server is not None and getattr(
                self._archive_server, "is_running", False
            ):
                self._archive_server.set_root_dir(cache_base)
            else:
                from dunamodmanager.core.dev.archive_server import ArchiveServer

                requested_port = int(os.environ.get("DMM_DEV_ARCHIVE_PORT", 8765))
                server = ArchiveServer(root_dir=cache_base, host="127.0.0.1", port=requested_port)
                server.start()
                self._archive_server = server
                self._archive_server_port = server.port

            self._scenario_catalog_snapshot = (catalog, self._active_phase)
            self._active_catalog_path = cat_path.resolve()
            self._active_catalog_mtime = curr_mtime
            self._active_scenario_name = catalog.scenario
            self._scenario_active = True
            return True

    def setup_scenario_runtime_async(
        self,
        cat_path: Path | None = None,
        on_ready: Callable[[], None] | None = None,
        on_error: Callable[[Exception], None] | None = None,
    ) -> threading.Thread | None:
        """Initialize scenario runtime asynchronously on a background worker thread.

        Eliminates blocking disk I/O and cover repairs on GTK's main loop.
        Idempotent across separate startup paths (CLI launcher and application do_startup).
        """
        if self._scenario_monitor_thread is not None and self._scenario_monitor_stop.is_set():
            self._stop_scenario_monitor()

        with self._scenario_lock:
            if on_ready is not None and on_ready not in self._scenario_on_ready_callbacks:
                self._scenario_on_ready_callbacks.append(on_ready)
            if on_error is not None and on_error not in self._scenario_on_error_callbacks:
                self._scenario_on_error_callbacks.append(on_error)

            if not self._is_dev_environment_allowed(cat_path):
                self._scenario_runtime_enabled = False
                self._stop_scenario_runtime_internal()
                return None

            if self._scenario_active and self._archive_server is not None:
                self._fire_scenario_ready_callbacks()
                return None

            if self._scenario_runtime_enabled and self._scenario_initializing:
                return self._scenario_init_thread

            # Each run owns its cancellation and completion events. Never clear an
            # old token: its worker may still be unwinding after a bounded stop.
            self._scenario_init_stop = threading.Event()
            self._scenario_ready_event = threading.Event()
            self._scenario_runtime_enabled = True
            self._scenario_initializing = True
            self._scenario_init_error = None

            thread = threading.Thread(
                target=self._run_scenario_initialization,
                args=(cat_path, self._scenario_init_stop, self._scenario_ready_event),
                name="DMM-ScenarioInit",
                daemon=True,
            )
            self._scenario_init_thread = thread
            thread.start()
            return thread

    def _run_scenario_initialization(
        self, cat_path: Path | None, cancel: threading.Event, ready: threading.Event
    ) -> None:
        """Prepare off-lock; publish results only while this run still owns runtime."""

        def cancelled() -> bool:
            return cancel.is_set() or cancel is not self._scenario_init_stop

        try:
            if cancelled():
                return
            if cat_path is None:
                from dunamodmanager.core.dev.catalog import get_scenario_state

                cat_path, phase = get_scenario_state()
                with self._scenario_lock:
                    if cancelled():
                        return
                    self._active_phase = phase
            if cancelled():
                return
            if cat_path is not None and cat_path.exists():
                if not self._apply_scenario_catalog(cat_path, cancel):
                    return
            with self._scenario_lock:
                if cancelled():
                    return
                self._start_scenario_monitor()
                self._scenario_on_error_callbacks.clear()
                self._fire_scenario_ready_callbacks()
        except Exception as exc:
            with self._scenario_lock:
                if not cancelled():
                    logger.warning("Scenario runtime initialization failed: %s", exc)
                    self._scenario_init_error = exc
                    self._scenario_initializing = False
                    ready.set()
                    self._stop_scenario_runtime_internal()
                    self._scenario_on_ready_callbacks.clear()
                    self._fire_scenario_error_callbacks(exc)
        finally:
            with self._scenario_lock:
                ready.set()
                if cancel is self._scenario_init_stop:
                    self._scenario_initializing = False
                if self._scenario_init_thread is threading.current_thread():
                    self._scenario_init_thread = None

    def setup_scenario_runtime(self, cat_path: Path | None = None) -> Any:
        """Initialize and manage scenario runtime resources for interactive application sessions.

        Owns archive and media delivery for the application's entire lifetime.
        Resolves bound ports, enables scenario routing, and ensures synthetic images exist.
        """
        # If an existing monitor thread was stopping, finish stopping outside the lock
        if self._scenario_monitor_thread is not None and self._scenario_monitor_stop.is_set():
            self._stop_scenario_monitor()

        # If an existing async initialization is in flight:
        if self._scenario_init_thread is not None and self._scenario_init_thread.is_alive():
            if self._scenario_init_stop.is_set():
                self._scenario_init_thread.join(timeout=1.0)
            else:
                self._scenario_ready_event.wait(timeout=10.0)
                if self._scenario_active and (
                    cat_path is None or self._active_catalog_path == cat_path.resolve()
                ):
                    return self._archive_server

        with self._scenario_lock:
            # Gate activation before any filesystem or server work
            if not self._is_dev_environment_allowed(cat_path):
                self._scenario_runtime_enabled = False
                self._stop_scenario_runtime_internal()
                return None

            self._scenario_runtime_enabled = True
            self._scenario_init_stop.set()
            self._scenario_init_stop = threading.Event()
            self._scenario_ready_event = threading.Event()
            self._scenario_init_error = None

            # Resolve scenario catalog
            if cat_path is None:
                from dunamodmanager.core.dev.catalog import get_scenario_state

                cat_path, self._active_phase = get_scenario_state()

            if cat_path is None or not cat_path.exists():
                self._start_scenario_monitor()
                return None

            success = self._apply_scenario_catalog(cat_path)
            if success:
                self._start_scenario_monitor()
                return self._archive_server
            return None

    def sync_scenario_runtime(self) -> bool:
        """Synchronize scenario runtime with state on disk across separate processes.

        Handles same-catalog phase changes, catalog A->B switches, resets, and reactivations
        without hot flag disk I/O.
        """
        if self._scenario_monitor_stop.is_set() or not self._scenario_runtime_enabled:
            return False

        if self._scenario_initializing:
            return False

        with self._scenario_lock:
            if self._scenario_monitor_stop.is_set() or not self._scenario_runtime_enabled:
                return False

            if not self._is_dev_environment_allowed():
                if self._scenario_active or self._archive_server is not None:
                    self._stop_scenario_runtime_internal()
                return False

            from dunamodmanager.core.dev.catalog import get_scenario_state

            cat_path, phase = get_scenario_state()
            if cat_path is None or not cat_path.exists():
                if self._scenario_active or self._archive_server is not None:
                    self._stop_scenario_runtime_internal()
                return False

            curr_mtime = cat_path.stat().st_mtime
            needs_update = (
                not self._scenario_active
                or self._archive_server is None
                or not getattr(self._archive_server, "is_running", False)
                or self._active_catalog_path != cat_path.resolve()
                or self._active_catalog_mtime != curr_mtime
            )

            if needs_update:
                self._active_phase = phase
                return self._apply_scenario_catalog(cat_path)

            self._active_phase = phase
            self._scenario_catalog_snapshot = (self._scenario_catalog_snapshot[0], phase)
            return True

    def _stop_scenario_runtime_internal(self) -> None:
        """Stop owned scenario servers and deactivate runtime state without stopping monitor."""
        if self._archive_server is not None:
            try:
                self._archive_server.stop()
            except Exception as e:
                logger.debug("Error stopping scenario archive server: %s", e)
            self._archive_server = None
        self._archive_server_port = None
        self._scenario_catalog_snapshot = (None, "installed")
        self._scenario_active = False
        self._active_catalog_path = None
        self._active_catalog_mtime = 0.0
        self._active_scenario_name = None
        self._active_phase = "installed"
        if self._fake_api_client is not None:
            if hasattr(self._fake_api_client, "_scenario_catalog"):
                self._fake_api_client._scenario_catalog = None
                self._fake_api_client._scenario_path = None
                self._fake_api_client._scenario_mtime = 0.0

    def stop_scenario_runtime(self) -> None:
        """Stop owned scenario servers, deactivate runtime, and terminate background threads."""
        with self._scenario_lock:
            self._scenario_runtime_enabled = False
            self._scenario_init_stop.set()
            self._scenario_ready_event.set()
            self._scenario_on_ready_callbacks.clear()
            self._scenario_on_error_callbacks.clear()

        # Stop init thread outside the lock
        init_thread = self._scenario_init_thread
        if init_thread is not None:
            if init_thread is not threading.current_thread() and init_thread.is_alive():
                init_thread.join(timeout=1.0)
            if not init_thread.is_alive():
                self._scenario_init_thread = None

        self._stop_scenario_monitor()
        with self._scenario_lock:
            self._stop_scenario_runtime_internal()
            self._overrides.pop("fake_api", None)
            self._scenario_initializing = False
            self._scenario_init_error = None
            self._scenario_on_ready_callbacks.clear()
            self._scenario_on_error_callbacks.clear()

    @property
    def fake_archives(self) -> bool:
        """Check if synthetic archive and FOMOD generation is enabled."""
        if "fake_archives" in self._overrides:
            return bool(self._overrides["fake_archives"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_ARCHIVES"))

    @property
    def stress_mods(self) -> int:
        """Check if mod library stress simulation is enabled (returns mod count)."""
        if "stress_mods" in self._overrides:
            return int(self._overrides["stress_mods"])
        val = os.environ.get("DMM_DEV_STRESS_MODS")
        if val:
            try:
                return max(0, int(val.strip()))
            except ValueError as e:
                logger.debug("Non-numeric DMM_DEV_STRESS_MODS %r, falling back to 0: %s", val, e)
                return 0
        return 0

    @property
    def fake_conflicts(self) -> bool:
        """Check if synthetic conflict topology simulation is enabled."""
        if "fake_conflicts" in self._overrides:
            return bool(self._overrides["fake_conflicts"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_CONFLICTS"))

    @property
    def mock_proton(self) -> bool:
        """Check if synthetic Steam and Proton prefix simulation is enabled."""
        if "mock_proton" in self._overrides:
            return bool(self._overrides["mock_proton"])
        return _is_truthy(os.environ.get("DMM_DEV_MOCK_PROTON"))

    @property
    def fake_troubleshoot(self) -> bool:
        """Check if synthetic troubleshooter diagnostics simulation is enabled."""
        if "fake_troubleshoot" in self._overrides:
            return bool(self._overrides["fake_troubleshoot"])
        return _is_truthy(os.environ.get("DMM_DEV_FAKE_TROUBLESHOOT"))

    @property
    def slow_io_threshold_ms(self) -> int:
        """Threshold in milliseconds for warning on blocking main-thread I/O (0 disables)."""
        if "slow_io_threshold_ms" in self._overrides:
            return int(self._overrides["slow_io_threshold_ms"])
        val = os.environ.get("DMM_DEV_SLOW_IO_MS")
        if val:
            try:
                return max(0, int(val.strip()))
            except ValueError as e:
                logger.debug("Non-numeric DMM_DEV_SLOW_IO_MS %r, falling back to 0: %s", val, e)
                return 0
        return 0

    @property
    def is_active(self) -> bool:
        """Check if any development or simulation flag is active."""
        return (
            self.fake_downloads
            or self.unmanaged_nxm
            or self.fake_activity
            or self.fake_update_active
            or self.fake_api
            or self.fake_archives
            or self.stress_mods > 0
            or self.fake_conflicts
            or self.mock_proton
            or self.fake_troubleshoot
            or self.slow_io_threshold_ms > 0
        )

    # ── Test & Runtime Control ────────────────────────────────────────────────

    def set_override(self, flag_name: str, value: Any) -> None:
        """Set a runtime flag override. Passing None removes the override."""
        normalized = "fake_update" if flag_name == "fake_update_active" else flag_name
        if value is None:
            self._overrides.pop(normalized, None)
        elif normalized in ("stress_mods", "slow_io_threshold_ms"):
            try:
                self._overrides[normalized] = max(0, int(value))
            except (ValueError, TypeError) as e:
                logger.debug(
                    "Invalid numeric override %r for %s, falling back to 0: %s",
                    value,
                    normalized,
                    e,
                )
                self._overrides[normalized] = 0
        else:
            self._overrides[normalized] = bool(value)

    def clear_override(self, flag_name: str) -> None:
        """Remove a runtime flag override."""
        self.set_override(flag_name, None)

    def reset(self) -> None:
        """Reset all runtime overrides and stop running simulation threads."""
        self.stop_scenario_runtime()
        self.stop_simulation()
        self._overrides.clear()
        self._simulated_jobs.clear()
        self._fake_api_client = None
        self._fake_thunderstore_client = None
        self._mock_proton_prefix = None
        self.captured_slow_io_events.clear()
        self._dismissed_activity_ids.clear()
        self._scenario_init_error = None
        self._scenario_on_ready_callbacks.clear()
        self._scenario_on_error_callbacks.clear()

    def get_fake_api_client(self) -> Any:
        """Get or lazily instantiate the synthetic Nexus Mods API client."""
        if self._fake_api_client is None:
            from dunamodmanager.core.dev.fake_api import FakeNexusClient

            self._fake_api_client = FakeNexusClient()
        return self._fake_api_client

    def get_fake_thunderstore_client(self) -> Any:
        """Get or lazily instantiate the synthetic Thunderstore API client."""
        if self._fake_thunderstore_client is None:
            from dunamodmanager.core.dev.fake_api import FakeThunderstoreClient

            self._fake_thunderstore_client = FakeThunderstoreClient()
        return self._fake_thunderstore_client

    # ── Fixtures & Scenarios ──────────────────────────────────────────────────

    @staticmethod
    def get_test_nxm_uri(
        game_domain: str = "unmanaged_game",
        mod_id: str = "999",
        file_id: str = "1001",
    ) -> str:
        """Return a synthetic NXM URI for unmanaged game testing."""
        return get_test_nxm_uri(game_domain, mod_id, file_id)

    @property
    def test_nxm_uri(self) -> str:
        """Default synthetic NXM URI for unmanaged game testing."""
        return TEST_UNMANAGED_NXM_URI

    @staticmethod
    def get_test_ror2mm_uri(
        namespace: str = "denikson",
        name: str = "BepInExPack_Valheim",
        version: str = "5.4.2351",
    ) -> str:
        """Return a synthetic ror2mm:// URI for Thunderstore testing."""
        return get_test_ror2mm_uri(namespace, name, version)

    def get_fake_activity_feed(
        self, game_id: str = "test_game", limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Return realistic activity feed records for simulation."""
        feed = create_fake_activity_feed(game_id)
        filtered = [a for a in feed if str(a["activity_uid"]) not in self._dismissed_activity_ids]
        if limit is None:
            from dunamodmanager.core.config import config

            effective_limit: int = int(getattr(config, "activity_feed_history_limit", 500))
        else:
            effective_limit = limit

        if effective_limit > 0:
            return filtered[:effective_limit]
        return filtered

    def dismiss_fake_activity(self, activity_uid: str) -> bool:
        """Mark a synthetic activity item as dismissed."""
        self._dismissed_activity_ids.add(str(activity_uid))
        return True

    def dismiss_all_fake_activities(self, game_id: str = "test_game") -> int:
        """Mark all synthetic activity items as dismissed."""
        feed = create_fake_activity_feed(game_id)
        count = 0
        for a in feed:
            fid = str(a["activity_uid"])
            if fid not in self._dismissed_activity_ids:
                self._dismissed_activity_ids.add(fid)
                count += 1
        return count

    def get_synthetic_mod_library(
        self, count: int, game_id: str = "test_game"
    ) -> list[dict[str, Any]]:
        """Generate N synthetic mod records for library stress testing."""
        return create_synthetic_mod_library(count, game_id)

    def get_synthetic_conflict_report(
        self,
        game_id: str = "test_game",
        profile_id: str = "default",
        conflict_service: Any | None = None,
    ) -> Any:
        """Generate synthetic DeploymentHealthReport with intentional collisions."""
        return create_synthetic_conflict_report(
            game_id, profile_id, conflict_service=conflict_service
        )

    def get_mock_proton_prefix(self, app_id: str = "1091500") -> Path:
        """Return or lazily create a synthetic Proton prefix directory hierarchy."""
        if self._mock_proton_prefix is None or not self._mock_proton_prefix.is_dir():
            import tempfile

            base_dir = Path(tempfile.gettempdir()) / f"dmm_dev_proton_{app_id}"
            pfx = base_dir / "pfx"
            pfx_drive_c = pfx / "drive_c"
            (pfx_drive_c / "windows" / "system32").mkdir(parents=True, exist_ok=True)
            (pfx_drive_c / "users" / "steamuser" / "AppData" / "Local").mkdir(
                parents=True, exist_ok=True
            )
            (pfx / "version").write_text("Proton Experimental\n", encoding="utf-8")
            self._mock_proton_prefix = pfx
        return self._mock_proton_prefix

    def get_synthetic_troubleshoot_findings(self) -> dict[str, dict[str, Any]]:
        """Return pre-configured diagnostic issue states for troubleshooter preflights."""
        return create_synthetic_troubleshoot_findings()

    def record_io_event(self, operation_name: str, duration_s: float) -> None:
        """Record and log warnings for blocking operations executed on the GTK main loop."""
        if self.slow_io_threshold_ms <= 0:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        duration_ms = duration_s * 1000.0
        if duration_ms >= self.slow_io_threshold_ms:
            logger.warning(
                "[DEV_HARNESS MAIN-THREAD I/O] Blocking operation '%s' took %.2fms on GTK "
                "main loop (threshold: %dms)",
                operation_name,
                duration_ms,
                self.slow_io_threshold_ms,
            )
            self.captured_slow_io_events.append(
                {
                    "operation": operation_name,
                    "duration_ms": duration_ms,
                    "threshold_ms": self.slow_io_threshold_ms,
                }
            )

    # ── Download Simulation Runner ────────────────────────────────────────────

    def inject_fake_downloads(
        self, downloader: DownloadManager, tick_interval: float = 0.5
    ) -> list[DownloadJob]:
        """Inject synthetic multi-gigabyte downloads into the active queue and start simulation."""
        if self._simulated_jobs:
            return list(self._simulated_jobs)

        jobs = create_fake_download_jobs()
        with downloader._lock:
            for job in jobs:
                downloader.jobs.append(job)
        self._simulated_jobs = list(jobs)

        self._start_download_simulation(downloader, tick_interval)
        return list(jobs)

    def tick_simulation(self, downloader: DownloadManager, tick_interval: float = 0.5) -> bool:
        """Execute a single simulation step for all fake download jobs.

        Returns True if all jobs have completed or cancelled, False otherwise.
        """
        all_done = True
        with downloader._lock:
            for job in self._simulated_jobs:
                if job.cancelled:
                    job.status = DownloadStatus.CANCELLED
                    job.speed_bytes_per_sec = 0.0
                    if job.on_progress:
                        job.on_progress(job)
                    continue

                if job.paused:
                    job.status = DownloadStatus.PAUSED
                    job.speed_bytes_per_sec = 0.0
                    if job.on_progress:
                        job.on_progress(job)
                    all_done = False
                    continue

                if job.status == DownloadStatus.COMPLETED:
                    continue

                all_done = False
                job.status = DownloadStatus.DOWNLOADING
                speed = 28.5 * 1024 * 1024  # 28.5 MB/s
                job.speed_bytes_per_sec = speed
                chunk = int(speed * tick_interval)
                job.downloaded_bytes = min(job.total_bytes, job.downloaded_bytes + chunk)

                if job.downloaded_bytes >= job.total_bytes:
                    job.status = DownloadStatus.COMPLETED
                    job.speed_bytes_per_sec = 0.0
                    if job.on_complete:
                        job.on_complete(job)
                elif job.on_progress:
                    job.on_progress(job)

        return all_done

    def _start_download_simulation(self, downloader: DownloadManager, tick_interval: float) -> None:
        """Start a background daemon thread ticking fake downloads."""
        if self._simulation_running:
            return

        self._simulation_running = True
        self._stop_event.clear()

        def _worker() -> None:
            while self._simulation_running and not self._stop_event.wait(tick_interval):
                if self.tick_simulation(downloader, tick_interval):
                    break

            self._simulation_running = False

        self._simulation_thread = threading.Thread(
            target=_worker,
            name="dmm-dev-download-simulator",
            daemon=True,
        )
        self._simulation_thread.start()

    def stop_simulation(self) -> None:
        """Stop any active background download simulation."""
        self._simulation_running = False
        self._stop_event.set()
        if self._simulation_thread and self._simulation_thread.is_alive():
            self._simulation_thread.join(timeout=1.0)
        self._simulation_thread = None


dev_harness: DevHarness = DevHarness()
