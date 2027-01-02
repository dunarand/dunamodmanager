import gc
import logging
import os
import sys
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

logger = logging.getLogger(__name__)

# Let GTK select its renderer for the installed toolkit and display backend.
# In GTK 4.18+, "gl" no longer selects the legacy renderer. Explicit
# GSK_RENDERER overrides remain available for driver troubleshooting.

from dunamodmanager.core.config import configure_native_allocator

configure_native_allocator()

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk

from dunamodmanager.core.constants.app import APP_DISPLAY_NAME, APP_ID
from dunamodmanager.gui.dpi_compat import DpiCompatibility

if TYPE_CHECKING:
    from dunamodmanager.core.db import DatabaseManager
    from dunamodmanager.core.services.download_progress_server import (
        DownloadProgressSocketServer,
    )
    from dunamodmanager.core.services.download_progress_service import (
        DownloadProgressService,
    )
    from dunamodmanager.gui.appearance import AppearanceController
    from dunamodmanager.gui.main_window import MainWindow
from dunamodmanager.gui.styles import apply_app_css
from dunamodmanager.gui.symbolic_icons import register_symbolic_icons


def _build_restart_argv(orig_argv: Sequence[str], executable: str) -> list[str]:
    """Build execv argv for an interactive GUI restart, stripping service/one-shot args."""
    if len(orig_argv) <= 1:
        return [executable, "-m", "dunamodmanager.cli"]

    args: list[str] = [executable]
    skip_next = False
    for token in orig_argv[1:]:
        if skip_next:
            skip_next = False
            continue
        if token == "--gapplication-service":
            continue
        if token == "--focus":
            skip_next = True
            continue
        if token.startswith("--focus="):
            continue
        if token.startswith(("nxm://", "ror2mm://")):
            continue
        args.append(token)
    return args


def _is_inside_backup_tree(cwd: Path, app_root: Path) -> bool:
    """Return True if ``cwd`` sits at or beneath a moved ``<app>.backup.*/<app>`` tree."""
    try:
        rel = cwd.relative_to(app_root.parent)
    except ValueError:
        return False
    return (
        len(rel.parts) >= 2
        and rel.parts[0].startswith(f"{app_root.name}.backup.")
        and rel.parts[1] == app_root.name
    )


def _refresh_restart_cwd(executable: str) -> None:
    """Avoid keeping the restarted process's working directory inside a moved update backup."""
    exe_path = Path(executable)
    if exe_path.parent.name != "bin" or exe_path.parent.parent.name != ".venv":
        return
    app_root = exe_path.parent.parent.parent
    if not app_root.is_dir():
        return
    try:
        cwd = Path.cwd()
    except OSError:
        cwd = None
    if cwd is None or _is_inside_backup_tree(cwd, app_root):
        try:
            os.chdir(app_root)
        except OSError:
            logger.debug("Could not switch working directory to %s before restart", app_root)


class DunaModManagerApp(Adw.Application):
    """Main application class for dunamodmanager."""

    def __init__(
        self, *, gapplication_service: bool = False, verbose: bool = False, **kwargs
    ) -> None:
        if GLib.get_prgname() != APP_ID:
            GLib.set_prgname(APP_ID)
        if GLib.get_application_name() != APP_DISPLAY_NAME:
            GLib.set_application_name(APP_DISPLAY_NAME)
        flags = Gio.ApplicationFlags.HANDLES_COMMAND_LINE | Gio.ApplicationFlags.HANDLES_OPEN
        if gapplication_service:
            flags |= Gio.ApplicationFlags.IS_SERVICE
        super().__init__(
            application_id=APP_ID,
            flags=flags,
            **kwargs,
        )
        self.win: MainWindow | None = None
        self.appearance: AppearanceController | None = None
        self._dpi_compat: DpiCompatibility | None = None
        self.exit_code: int = 0
        self._scenario_init_error: Exception | None = None
        self._gapplication_service: bool = gapplication_service
        self._verbose = verbose
        self.startup_ready = False
        self._runtime_started = False
        self._runtime_stopped = False
        self._restart_requested = False
        self._restart_digest: str | None = None
        self._restart_blocked = False
        self._abort_source = 0
        self._cleanup_stop = threading.Event()
        self._cleanup_done = threading.Event()
        self._cleanup_thread: threading.Thread | None = None
        self._cleanup_db: DatabaseManager | None = None
        self._download_progress_service: DownloadProgressService | None = None
        self._download_progress_server: DownloadProgressSocketServer | None = None
        self._download_progress_source: int = 0
        self._ipc_sources: set[int] = set()
        self._gc_source: int = 0
        self._unsubscribe_roots_changed: Callable[[], None] | None = None
        self._gc_was_enabled: bool = False
        self._scenario_callback_lock = threading.Lock()
        self._scenario_sources: set[int] = set()

    def _dispatch_scenario_result(self, error: Exception | None = None) -> None:
        """Marshal harness callbacks to GTK and retain sources until teardown."""
        with self._scenario_callback_lock:
            # Preserve errors before stop_scenario_runtime clears harness state,
            # even if shutdown overtakes the queued main-loop notification.
            if error is not None:
                self._scenario_init_error = error
            if self._runtime_stopped:
                return

            def settled() -> bool:
                with self._scenario_callback_lock:
                    self._scenario_sources.discard(source)
                return self._scenario_settled(error)

            source = GLib.idle_add(settled)
            self._scenario_sources.add(source)

    def run(self, argv: list[str] | None = None) -> int:
        """Preserve late failures and release resources even if Gio skips shutdown."""
        try:
            status = Adw.Application.run(self, argv)
        finally:
            if self._runtime_started:
                self._teardown_runtime()
        if self._restart_requested:
            if not status and not self._restart_blocked:
                if self.exit_code:
                    logger.warning(
                        "Proceeding with requested restart despite non-fatal shutdown warning "
                        "(exit_code=%s)",
                        self.exit_code,
                    )
                try:
                    if self._restart_digest:
                        # GTK has exited. AppRun owns the unmodified host environment.
                        with Path(os.environ["DMM_RESTART_FILE"]).open(
                            "x", encoding="ascii"
                        ) as ticket:
                            ticket.write(self._restart_digest + "\n")
                        # main() also consults exit_code. A nonfatal warning must
                        # not suppress AppRun's successful handoff.
                        self.exit_code = 0
                        return 0
                    _refresh_restart_cwd(sys.executable)
                    os.execv(sys.executable, _build_restart_argv(sys.orig_argv, sys.executable))
                except OSError, KeyError:
                    logger.exception("Failed to restart application automatically")
                    self.exit_code = 1
            else:
                logger.error(
                    "Automatic restart aborted due to shutdown failure (status=%s, exit_code=%s); "
                    "please restart Duna Mod Manager manually.",
                    status,
                    self.exit_code,
                )
        return status or self.exit_code

    def request_restart(self, image_digest: str | None = None) -> None:
        """Leave the GTK loop so the runtime can be drained before process replacement."""
        if self.win is not None:
            self.win._capture_window_state()
        self._restart_digest = image_digest
        self._restart_requested = True
        self.quit()

    def _schedule_abort(self) -> None:
        # register() emits startup before run(). Calling quit() here would poison
        # Gio's must_quit_now flag. An idle also terminates IS_SERVICE lifetimes.
        if not self._runtime_stopped and not self._abort_source:
            self._abort_source = GLib.idle_add(self._abort_runtime)

    def _abort_runtime(self) -> bool:
        self._abort_source = 0
        if not self._runtime_stopped:
            self.quit()
        return GLib.SOURCE_REMOVE

    def _scenario_settled(self, error: Exception | None = None) -> bool:
        if self._runtime_stopped:
            return GLib.SOURCE_REMOVE
        if error is not None:
            self._scenario_init_error = error
            self.exit_code = 1
            logger.critical("Scenario runtime initialization error: %s", error)
            self._schedule_abort()
        elif not self.exit_code:
            self.startup_ready = True
        return GLib.SOURCE_REMOVE

    def _dispatch_ipc(self, win: "MainWindow", callback: Callable[[], object]) -> None:
        if self._runtime_stopped or getattr(win, "_subscriptions_cleaned", False):
            return

        def _apply() -> bool:
            self._ipc_sources.discard(source)
            if (
                not self._runtime_stopped
                and self.win is win
                and not getattr(win, "_subscriptions_cleaned", False)
            ):
                callback()
            return GLib.SOURCE_REMOVE

        source = GLib.idle_add(_apply)
        self._ipc_sources.add(source)

    def do_command_line(self, command_line: Gio.ApplicationCommandLine) -> int:
        """Called when the application receives a command line argument."""
        if self.exit_code != 0:
            return self.exit_code

        args = command_line.get_arguments()

        self.hold()  # Keep app alive while processing
        try:
            # Check if a focus command was passed
            if len(args) > 1 and (args[1].startswith("focus:") or args[1] in ("focus", "--focus")):
                target = (
                    args[1].split(":", 1)[1]
                    if args[1].startswith("focus:")
                    else (args[2] if len(args) > 2 else "")
                )
                if target and self.win:
                    from dunamodmanager.core.config import get_active_game_id

                    game_name = get_active_game_id()
                    win = self.win
                    self._dispatch_ipc(win, lambda: win.switch_to_mods_list(game_name, target))
                    self._dispatch_ipc(win, win.present)

            # Check if an NXM or ROR2MM URL was passed as an argument
            elif any(arg.startswith(("nxm://", "ror2mm://")) for arg in args[1:]):
                url = next(arg for arg in args[1:] if arg.startswith(("nxm://", "ror2mm://")))

                from dunamodmanager.core.services.logging.sanitizing import sanitize_text

                logger.info("Primary GUI instance received URL via IPC: %s", sanitize_text(url))

                self.activate()
                win = self.win
                if win:
                    self._dispatch_ipc(win, lambda: win.handle_protocol_url(url))

            self.activate()  # Ensure the window is focused
        finally:
            self.release()

        if self.exit_code != 0:
            return self.exit_code
        if not self.win and not self._gapplication_service:
            logger.critical("Application activated without an initialized main window")
            self.exit_code = 1
            return 1
        return 0

    def do_open(self, files: Sequence[Gio.File], n_files: int, hint: str) -> None:
        """Handle protocol URLs delivered by a D-Bus desktop launcher."""
        self.activate()
        if self.win and not getattr(self.win, "_subscriptions_cleaned", False):
            for file in files:
                self.win.handle_protocol_url(file.get_uri())

    def _collect_cyclic_garbage(self) -> bool:
        """Run cyclic GC and return freed heap pages strictly on the GTK main thread."""
        if self._runtime_stopped:
            self._gc_source = 0
            return GLib.SOURCE_REMOVE
        gc.collect()
        from dunamodmanager.core.config import trim_native_heap

        trim_native_heap()
        return GLib.SOURCE_CONTINUE

    def do_startup(self) -> None:
        """Called once at application startup before any window is shown."""
        from dunamodmanager.core.logger import setup_logging

        setup_logging(self._verbose, file_logging=True)
        self._runtime_started = True
        if not self._gc_source and gc.isenabled():
            self._gc_was_enabled = True
            gc.disable()
            self._gc_source = GLib.timeout_add_seconds(
                5, self._collect_cyclic_garbage, priority=GLib.PRIORITY_LOW
            )
        Adw.Application.do_startup(self)
        settings = Gtk.Settings.get_default()
        if settings is not None:
            self._dpi_compat = DpiCompatibility(settings)
        register_symbolic_icons()
        Gtk.Window.set_default_icon_name(APP_ID)
        try:
            apply_app_css()
        except Exception as e:
            logger.critical("Failed to apply application CSS: %s", e)
            self.exit_code = 1
            self._schedule_abort()
            return

        # Enforce libadwaita color scheme management
        style_mgr = Adw.StyleManager.get_default()
        if style_mgr:
            style_mgr.set_color_scheme(Adw.ColorScheme.DEFAULT)

        # Ensure scenario runtime is active if a scenario state is configured
        try:
            from dunamodmanager.core.dev import dev_harness

            self._scenario_init_error = None
            dev_harness.setup_scenario_runtime_async(
                on_ready=self._dispatch_scenario_result,
                on_error=self._dispatch_scenario_result,
            )
            # Outside the dev environment the harness returns without callbacks.
            if not dev_harness.is_scenario_initializing:
                self._scenario_settled(dev_harness.scenario_init_error)
        except Exception as e:
            logger.critical("Failed initializing scenario runtime during startup: %s", e)
            self.exit_code = 1
            self._schedule_abort()
            return

        # Register post-launch cleanup sequence without blocking window presentation
        try:
            from dunamodmanager.core.config import config
            from dunamodmanager.core.db import DatabaseManager

            self._cleanup_db = DatabaseManager(config.db_path)

            def _deferred_cleanup_worker() -> None:
                try:
                    if self._cleanup_stop.wait(2.0):
                        return
                    from dunamodmanager.core.cleanup import run_deferred_cleanup_pipeline

                    run_deferred_cleanup_pipeline(self._cleanup_db, full_sweep=True)
                except Exception as exc:
                    logger.error("Error in asynchronous cleanup pipeline: %s", exc)
                finally:
                    self._cleanup_done.set()

            self._cleanup_thread = threading.Thread(
                target=_deferred_cleanup_worker,
                name="DMM-DeferredCleanup",
                daemon=True,
            )
            self._cleanup_thread.start()
        except Exception as e:
            logger.critical("Startup database initialization failed: %s", e)
            self.exit_code = 1
            self._schedule_abort()
            return

        # Defer local download progress streaming socket past initial window presentation
        if not self._download_progress_source:
            self._download_progress_source = GLib.idle_add(
                self._start_download_progress_server,
                priority=GLib.PRIORITY_LOW,
            )

    def _start_download_progress_server(self) -> bool:
        """Start the local download progress streaming socket after window presentation."""
        self._download_progress_source = 0
        if self._runtime_stopped or self._download_progress_server is not None:
            return GLib.SOURCE_REMOVE
        try:
            from dunamodmanager.core.downloader import downloader
            from dunamodmanager.core.services.download_progress_server import (
                DownloadProgressSocketServer,
            )
            from dunamodmanager.core.services.download_progress_service import (
                DownloadProgressService,
            )

            self._download_progress_service = DownloadProgressService(downloader)
            self._download_progress_server = DownloadProgressSocketServer(
                self._download_progress_service
            )
            if not self._download_progress_server.start():
                self._download_progress_service.close()
                self._download_progress_service = None
                self._download_progress_server = None
        except OSError as e:
            logger.warning("Download progress streaming socket unavailable: %s", e)
            if self._download_progress_service is not None:
                self._download_progress_service.close()
                self._download_progress_service = None
            self._download_progress_server = None
        return GLib.SOURCE_REMOVE

    def do_activate(self) -> None:
        """Called when the application is activated."""
        if self._runtime_stopped:
            return
        if self.exit_code != 0:
            self._schedule_abort()
            return

        if not self.win:
            from dunamodmanager.core.config import config
            from dunamodmanager.core.watcher import DirectoryWatcher
            from dunamodmanager.gui.appearance import AppearanceController
            from dunamodmanager.gui.main_window import MainWindow

            try:
                config.enable_background_persistence()
                self.appearance = AppearanceController(config)
                self.win = MainWindow(
                    application=self, appearance=self.appearance, db=self._cleanup_db
                )
            except Exception as e:
                logger.critical("Failed to create main window: %s", e)
                self.exit_code = 1
                self.win = None
                self.quit()
                return

            try:

                def _on_watcher_changed():
                    if self.win and not self.win._subscriptions_cleaned:
                        self.win.load_mods_from_db()

                mgr = self.win.manager
                self.watcher = DirectoryWatcher(mgr.db, on_changed=_on_watcher_changed, manager=mgr)
                self.watcher.start()

                from dunamodmanager.core.events import LibraryRootsChanged, event_bus

                def _on_library_roots_changed(_event: LibraryRootsChanged) -> None:
                    if self._runtime_stopped or not hasattr(self, "watcher"):
                        return
                    self.watcher.start()

                self._unsubscribe_roots_changed = event_bus.subscribe(
                    LibraryRootsChanged, _on_library_roots_changed, dispatch_to_ui=True
                )
            except Exception as e:
                logger.critical("Failed to initialize directory watcher: %s", e)
                self.exit_code = 1
                self.quit()
                return

        if not self.win._subscriptions_cleaned:
            self.win.present()

    def do_shutdown(self) -> None:
        """Called when the application shuts down."""
        try:
            self._teardown_runtime()
        except Exception:
            logger.exception("Failed releasing application runtime")
            self.exit_code = 1
        finally:
            Adw.Application.do_shutdown(self)

    def _teardown_runtime(self) -> None:
        """Release primary-instance resources once, including partial startup."""
        if self._runtime_stopped:
            return
        with self._scenario_callback_lock:
            self._runtime_stopped = True
            for source in self._scenario_sources:
                GLib.source_remove(source)
            self._scenario_sources.clear()
        self.startup_ready = False
        if self._dpi_compat is not None:
            self._dpi_compat.close()
            self._dpi_compat = None
        if self._abort_source:
            GLib.source_remove(self._abort_source)
            self._abort_source = 0
        if self._gc_source:
            GLib.source_remove(self._gc_source)
            self._gc_source = 0
        if self._download_progress_source:
            GLib.source_remove(self._download_progress_source)
            self._download_progress_source = 0
        for source in self._ipc_sources:
            GLib.source_remove(source)
        self._ipc_sources.clear()
        self._cleanup_stop.set()
        cleanup_drained = True
        if self._cleanup_thread is not None:
            self._cleanup_thread.join(timeout=1.0)
            cleanup_drained = not self._cleanup_thread.is_alive()
            if not cleanup_drained:
                logger.error("Startup cleanup worker is still running")
        from dunamodmanager.core.api import nexus_client
        from dunamodmanager.core.config import config
        from dunamodmanager.core.dev import dev_harness
        from dunamodmanager.core.downloader import downloader
        from dunamodmanager.core.image_cache import shutdown_cover_executor
        from dunamodmanager.core.logger import delete_logs_if_requested
        from dunamodmanager.gui.utils.async_helpers import shutdown_background_tasks

        def _shutdown_step(
            label: str,
            action: Callable[[], object],
            *,
            failure_message: str = "%s did not finish before the shutdown deadline",
        ) -> bool:
            try:
                if action() is not False:
                    return True
                logger.error(failure_message, label)
            except Exception:
                logger.exception("%s failed during shutdown", label)
            self.exit_code = 1
            return False

        # Keep the main window even when GTK has removed it from get_windows().
        window = self.win
        manager = window.manager if window is not None else None
        if window is not None:
            _shutdown_step("Window subscriptions", window._cleanup_subscriptions)
            _shutdown_step("Window sources", window._cleanup_sources)
        if self.appearance is not None:
            _shutdown_step("Appearance", self.appearance.close)
            self.appearance = None
        unsub_roots = self._unsubscribe_roots_changed
        if unsub_roots is not None:
            _shutdown_step("Library roots subscription", unsub_roots)
            self._unsubscribe_roots_changed = None
        watcher_drained = not hasattr(self, "watcher") or _shutdown_step(
            "Directory watcher", self.watcher.stop
        )
        scheduler_drained = True
        if manager is not None:
            scheduler_drained = _shutdown_step(
                "Nexus download fetch queue", manager.stop_nexus_fetch_queue
            )
            scheduler = (
                manager.active_post_download_scheduler
                if hasattr(manager, "active_post_download_scheduler")
                else getattr(manager, "post_download_scheduler", None)
            )
            if scheduler is not None:
                _shutdown_step("Post-download scheduler shutdown", scheduler.shutdown)
                scheduler_drained = (
                    _shutdown_step("Post-download scheduler drain", scheduler.stop)
                    and scheduler_drained
                )
                if scheduler._worker_thread.is_alive():
                    logger.error("Post-download scheduler worker is still running")
                    scheduler_drained = False
        tasks_drained = _shutdown_step("GUI background tasks", shutdown_background_tasks)

        def _stop_downloader() -> bool:
            downloader.stop()
            # The stop API has bounded joins and does not report a timeout.
            with downloader._lock:
                return not (downloader._worker_thread.is_alive() or downloader._workers)

        downloads_drained = _shutdown_step("Downloader", _stop_downloader)
        progress_server = self._download_progress_server
        self._download_progress_server = None
        progress_service = self._download_progress_service
        self._download_progress_service = None
        if progress_service is not None:
            _shutdown_step("Download progress service", progress_service.close)
        progress_stream_drained = progress_server is None or _shutdown_step(
            "Download progress socket server", progress_server.stop
        )
        covers_drained = _shutdown_step("Cover executor", shutdown_cover_executor)
        drained = (
            cleanup_drained
            and watcher_drained
            and scheduler_drained
            and tasks_drained
            and downloads_drained
            and progress_stream_drained
            and covers_drained
        )
        if not drained:
            self.exit_code = 1
            self._restart_blocked = True

        if drained and window is not None:
            _shutdown_step("Troubleshooting session", window._flush_troubleshooting_session)
        flush_ok = _shutdown_step("Background persistence", config.flush_background_persistence)
        if not flush_ok:
            self._restart_blocked = True

        if self._scenario_init_error is not None or dev_harness.scenario_init_error is not None:
            self.exit_code = 1
            self._restart_blocked = True
        if not config.read_only:
            if window is not None and not _shutdown_step(
                "Window state",
                config.save_ui_state,
                failure_message="%s failed to save during shutdown",
            ):
                self._restart_blocked = True
            if drained and (
                not self.exit_code or not flush_ok or config.settings_dirty or config.state_dirty
            ):
                if not _shutdown_step(
                    "Settings",
                    config.save_settings,
                    failure_message="%s failed to save during shutdown",
                ):
                    self._restart_blocked = True

        _shutdown_step("Scenario runtime", dev_harness.stop_scenario_runtime)
        if self._scenario_init_error is not None:
            self.exit_code = 1
        for open_window in list(self.get_windows()):
            _shutdown_step("Window destruction", open_window.destroy)
        self.win = None
        _shutdown_step("Log cleanup", delete_logs_if_requested)
        if drained:
            if manager is not None:
                _shutdown_step("Mod manager", manager.close)
            if self._cleanup_db is not None:
                _shutdown_step("Startup cleanup database", self._cleanup_db.close)
                self._cleanup_db = None
            _shutdown_step("Nexus client", nexus_client.close)
        elif cleanup_drained and manager is None and self._cleanup_db is not None:
            _shutdown_step("Startup cleanup database", self._cleanup_db.close)
            self._cleanup_db = None
        if self._gc_was_enabled:
            self._gc_was_enabled = False
            gc.collect()
            gc.enable()


def main(
    protocol_url: str | None = None,
    verbose: bool = False,
    gapplication_service: bool = False,
) -> int:
    """Initialize and run the GTK application."""
    import logging
    import sys

    from dunamodmanager.core.config import config
    from dunamodmanager.core.logger import setup_logging
    from dunamodmanager.core.services.game_removal import recover_game_removal_on_startup
    from dunamodmanager.core.utils.process_identity import (
        register_application_scope,
        set_gui_process_identity,
    )

    set_gui_process_identity()
    register_application_scope()

    setup_logging(verbose, file_logging=False)
    is_appimage = bool(
        os.environ.get("DMM_APPIMAGE") or os.environ.get("APPIMAGE") or os.environ.get("APPDIR")
    )
    if not is_appimage:
        from dunamodmanager.core.services.dmm_update_service import (
            recover_interrupted_swap_on_startup,
        )

        recover_interrupted_swap_on_startup()
    recover_game_removal_on_startup()
    app = DunaModManagerApp(gapplication_service=gapplication_service, verbose=verbose)
    try:
        app.register(None)
    except Exception:
        if app._runtime_started:
            app._teardown_runtime()
        raise

    is_remote = app.get_is_remote()

    # Only primary instance writes to session log file.
    # Secondary forwarding processes only write to stderr/console if verbose.

    if not is_remote:
        logger = logging.getLogger("dunamodmanager")
        logger.debug("Using config dir: %s", config.config_dir)
        logger.debug("Using data dir: %s", config.data_dir)
        if protocol_url:
            from dunamodmanager.core.services.logging.sanitizing import sanitize_text

            logger.info("Received protocol URL: %s", sanitize_text(protocol_url))
        logger.info("Starting dunamodmanager GUI...")

    # Pass arguments down to GTK so it can route them to the primary instance
    argv = [sys.argv[0]]
    if protocol_url and not gapplication_service:
        argv.append(protocol_url)

    exit_code = app.run(argv)
    app_exit_code = getattr(app, "exit_code", 0)
    if exit_code == 0 and isinstance(app_exit_code, int) and app_exit_code != 0:
        exit_code = app_exit_code
    return exit_code
