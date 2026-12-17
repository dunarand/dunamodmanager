import logging
import os
import resource
import sys
import threading
import tracemalloc
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from dunamodmanager.core.config import config
from dunamodmanager.core.services.logging.sanitizing import DiagnosticLogFilter
from dunamodmanager.core.utils.formatting import format_bytes

logger = logging.getLogger("dunamodmanager.core.logger")

_in_rss_probe = False


def _get_process_rss_bytes() -> int:
    """Returns resident set size in bytes on Linux."""
    global _in_rss_probe
    try:
        with open("/proc/self/statm", "r") as f:
            fields = f.read().split()
            # fields[1] is resident pages
            return int(fields[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception as e:
        if not _in_rss_probe:
            _in_rss_probe = True
            try:
                logger.debug("Failed reading /proc/self/statm, falling back to getrusage: %s", e)
            finally:
                _in_rss_probe = False
        try:
            # ru_maxrss is in KiB on Linux
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
        except Exception as e2:
            if not _in_rss_probe:
                _in_rss_probe = True
                try:
                    logger.debug("getrusage memory tracking failed: %s", e2)
                finally:
                    _in_rss_probe = False
            return 0


def _format_delta(delta_bytes: int) -> str:
    """Format delta with explicit sign."""
    sign = "+" if delta_bytes >= 0 else ""
    return f"{sign}{format_bytes(delta_bytes)}"


class MemoryLogFilter(logging.Filter):
    """Attaches memory allocation and delta metrics to LogRecords."""

    def __init__(self) -> None:
        super().__init__()
        self._last_rss: int | None = None
        self._last_heap: int | None = None
        self._lock = threading.RLock()

    def reset(self) -> None:
        with self._lock:
            self._last_rss = None
            self._last_heap = None

    def filter(self, record: logging.LogRecord) -> bool:
        with self._lock:
            rss = _get_process_rss_bytes()
            heap = tracemalloc.get_traced_memory()[0] if tracemalloc.is_tracing() else 0

            delta_rss = 0 if self._last_rss is None else (rss - self._last_rss)
            delta_heap = 0 if self._last_heap is None else (heap - self._last_heap)

            self._last_rss = rss
            self._last_heap = heap

            rss_str = format_bytes(rss)
            delta_rss_str = _format_delta(delta_rss)
            heap_str = format_bytes(heap)
            delta_heap_str = _format_delta(delta_heap)

            record.mem_info = (
                f"[RSS: {rss_str} (Δ{delta_rss_str}) | Heap: {heap_str} (Δ{delta_heap_str})]"
            )
        return True


class MemoryLogFormatter(logging.Formatter):
    """Log formatter that ensures mem_info is populated for all log records."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        include_memory: bool = False,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.include_memory = include_memory

    def format(self, record: logging.LogRecord) -> str:
        if self.include_memory and not hasattr(record, "mem_info"):
            memory_filter.filter(record)
        elif not hasattr(record, "mem_info"):
            record.mem_info = ""
        return super().format(record)


# Global instances
memory_filter = MemoryLogFilter()


class GUILogHandler(logging.Handler):
    """
    A custom logging handler that routes log messages
    to registered callbacks (like GTK widgets).
    """

    def __init__(self) -> None:
        super().__init__()
        self.callbacks: list[Callable[[str], None]] = []
        self._callbacks_lock = threading.Lock()

    def register_callback(self, callback: Callable[[str], None]) -> None:
        """Register a log callback without duplicating existing registrations."""
        with self._callbacks_lock:
            if callback not in self.callbacks:
                self.callbacks.append(callback)

    def unregister_callback(self, callback: Callable[[str], None]) -> None:
        """Unregister a previously registered log callback idempotently."""
        with self._callbacks_lock:
            if callback in self.callbacks:
                self.callbacks.remove(callback)

    def clear_callbacks(self) -> None:
        """Remove all registered log callbacks."""
        with self._callbacks_lock:
            self.callbacks.clear()

    def emit(self, record: logging.LogRecord) -> None:
        msg = self.format(record)
        with self._callbacks_lock:
            callbacks = tuple(self.callbacks)
        for cb in callbacks:
            cb(msg)


# Global instance for the GUI to register callbacks
gui_handler = GUILogHandler()
current_log_file: Path | None = None


def get_current_log_file() -> Path | None:
    """Returns the path to the current session's log file, if initialized."""
    return current_log_file


def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    err_logger = logging.getLogger("dunamodmanager")
    err_logger.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))


def set_debug_memory_enabled(enabled: bool) -> None:
    """Enable or disable memory allocation logging dynamically."""
    root_logger = logging.getLogger()

    if enabled:
        if not tracemalloc.is_tracing():
            try:
                tracemalloc.start()
            except Exception as e:
                logger.debug("tracemalloc start failed: %s", e)
        memory_filter.reset()
        if memory_filter not in root_logger.filters:
            root_logger.addFilter(memory_filter)
        fmt_str = "%(asctime)s [%(levelname)s] %(mem_info)s %(name)s: %(message)s"
    else:
        if memory_filter in root_logger.filters:
            root_logger.removeFilter(memory_filter)
        if tracemalloc.is_tracing():
            try:
                tracemalloc.stop()
            except Exception as e:
                logger.debug("tracemalloc stop failed: %s", e)
        fmt_str = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

    formatter = MemoryLogFormatter(fmt_str, datefmt="%Y-%m-%d %H:%M:%S", include_memory=enabled)
    for handler in root_logger.handlers:
        if enabled:
            if memory_filter not in handler.filters:
                handler.addFilter(memory_filter)
        else:
            if memory_filter in handler.filters:
                handler.removeFilter(memory_filter)
        handler.setFormatter(formatter)


def setup_logging(verbose: bool, file_logging: bool = True) -> None:
    """Sets up root logging with console, file, and GUI handlers."""
    global current_log_file

    level = logging.DEBUG if verbose else logging.INFO

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Clear existing handlers and filters to prevent duplicates
    root_logger.handlers.clear()
    root_logger.filters.clear()

    # 1. Console Handler
    ch = logging.StreamHandler()
    ch.setLevel(level)
    root_logger.addHandler(ch)

    # 2. Session File Handler (dmm_YYYY-MM-DD_HH-MM-SS.log)
    if file_logging:
        from logging.handlers import RotatingFileHandler

        config.logs_dir.mkdir(parents=True, exist_ok=True)
        timestamp_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        log_file = config.logs_dir / f"dmm_{timestamp_str}.log"
        current_log_file = log_file

        fh = RotatingFileHandler(
            log_file, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
        )
        fh.setLevel(level)
        root_logger.addHandler(fh)
        prune_old_logs()

    # 3. GUI Handler
    gui_handler.setLevel(level)
    root_logger.addHandler(gui_handler)

    for handler in root_logger.handlers:
        if not any(isinstance(f, DiagnosticLogFilter) for f in handler.filters):
            handler.addFilter(DiagnosticLogFilter())

    # Configure formatters and memory filter based on config
    set_debug_memory_enabled(config.debug_memory or os.environ.get("DMM_DEBUG_MEMORY") == "1")

    # Route all unhandled exceptions to our logger
    sys.excepthook = handle_exception


def clear_all_logs() -> int:
    """Deletes all session log files in logs_dir, returning the count of deleted files."""
    deleted_count = 0
    if config.logs_dir.exists():
        for f in config.logs_dir.glob("*.log"):
            try:
                os.remove(f)
                deleted_count += 1
            except OSError as e:
                logger.debug("Failed removing log file '%s' during clear_all_logs: %s", f, e)
    return deleted_count


def prune_old_logs(retention: int | str | None = None) -> int:
    """Prunes older session log files based on retention policy.

    Keeps the N newest log files (default 5, or configured value).
    If retention is 'all', 0, or negative, no files are pruned.
    Returns the count of deleted files.
    """
    val = config.log_retention if retention is None else retention

    if val is None:
        limit = 5
    elif isinstance(val, str) and val.lower() == "all":
        return 0
    else:
        try:
            limit = int(val)
        except (ValueError, TypeError) as e:
            logger.debug("Invalid log retention value '%s', falling back to default 5: %s", val, e)
            limit = 5

    if limit <= 0:
        return 0

    if not config.logs_dir.exists():
        return 0

    log_files = sorted(
        config.logs_dir.glob("dmm_*.log"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    if len(log_files) <= limit:
        return 0

    files_to_delete = log_files[limit:]
    deleted_count = 0
    for f in files_to_delete:
        if current_log_file and f.resolve() == current_log_file.resolve():
            continue
        try:
            os.remove(f)
            deleted_count += 1
        except OSError as e:
            logger.debug("Failed removing old log file '%s' during prune: %s", f, e)
    return deleted_count


def delete_logs_if_requested() -> None:
    """Deletes all log files if user preference is set, otherwise prunes older logs."""
    if config.ui_state.get("delete_logs_on_exit", False):
        clear_all_logs()
    else:
        prune_old_logs()
