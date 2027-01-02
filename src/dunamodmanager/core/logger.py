import logging
import os
import re
import resource
import stat
import sys
import threading
import tracemalloc
from collections import deque
from collections.abc import Callable
from datetime import datetime
from io import TextIOWrapper
from logging.handlers import RotatingFileHandler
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
    A custom logging handler that routes log messages to registered callbacks
    while retaining a bounded session ring buffer for lazy-loaded log views.
    """

    DEFAULT_BUFFER_LINES = 5000

    def __init__(self, *, max_buffer_lines: int = DEFAULT_BUFFER_LINES) -> None:
        super().__init__()
        self.callbacks: list[Callable[[str], None]] = []
        self._callbacks_lock = threading.Lock()
        self._buffer: deque[str] = deque(maxlen=max_buffer_lines)

    def register_callback(self, callback: Callable[[str], None]) -> None:
        """Register a log callback without duplicating existing registrations."""
        with self._callbacks_lock:
            if callback not in self.callbacks:
                self.callbacks.append(callback)

    def register_callback_with_history(self, callback: Callable[[str], None]) -> list[str]:
        """Register a log callback and return buffered history atomically."""
        with self._callbacks_lock:
            if callback not in self.callbacks:
                self.callbacks.append(callback)
            return list(self._buffer)

    def get_buffered_messages(self) -> list[str]:
        """Return a snapshot of buffered session log messages."""
        with self._callbacks_lock:
            return list(self._buffer)

    def clear_buffer(self) -> None:
        """Clear buffered session log messages."""
        with self._callbacks_lock:
            self._buffer.clear()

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
            self._buffer.append(msg)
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


_ROTATED_SESSION_LOG_RE = re.compile(r"^(dmm_.+\.log)\..+$")


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that creates and reopens log files with 0600 permissions."""

    def _open(self) -> TextIOWrapper:
        fd = os.open(
            self.baseFilename,
            os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
        )
        owned = True
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError as err:
                sys.stderr.write(
                    f"Failed to restrict permissions on log file '{self.baseFilename}': {err}\n"
                )
            stream = os.fdopen(
                fd,
                self.mode,
                encoding=self.encoding,
                errors=self.errors,
            )
            owned = False
            return stream  # type: ignore[return-value]
        finally:
            if owned:
                os.close(fd)


def _session_log_base_name(filename: str) -> str | None:
    """Return the base session log filename for a session log or rotated backup."""
    if filename.startswith("dmm_") and filename.endswith(".log"):
        return filename
    match = _ROTATED_SESSION_LOG_RE.match(filename)
    if match:
        return match.group(1)
    return None


def setup_logging(verbose: bool, file_logging: bool = True) -> None:
    """Sets up root logging with console, file, and GUI handlers."""
    global current_log_file

    level = logging.DEBUG if verbose else logging.INFO

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Clear existing handlers first, then attach console handler before closing old ones
    # so close failures are logged without touching broken handlers or colliding on reopen.
    old_handlers = list(root_logger.handlers)
    root_logger.handlers.clear()
    root_logger.filters.clear()

    # 1. Console Handler
    ch = logging.StreamHandler()
    ch.setLevel(level)
    root_logger.addHandler(ch)

    for handler in old_handlers:
        if handler is not gui_handler:
            try:
                handler.close()
            except Exception as err:
                logger.debug("Failed to close previous log handler %r: %s", handler, err)

    # 2. Session File Handler (dmm_YYYY-MM-DD_HH-MM-SS_<pid>.log)
    if file_logging:
        config.logs_dir.mkdir(parents=True, exist_ok=True)
        timestamp_str = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        log_file = config.logs_dir / f"dmm_{timestamp_str}_{os.getpid()}.log"
        current_log_file = log_file

        fh = _PrivateRotatingFileHandler(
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

    set_debug_memory_enabled(os.environ.get("DMM_DEBUG_MEMORY") == "1")

    # Route all unhandled exceptions to our logger
    sys.excepthook = handle_exception


def clear_all_logs() -> int:
    """Deletes all session log files and rotated backups in logs_dir."""
    deleted_count = 0
    if config.logs_dir.is_dir():
        for f in config.logs_dir.iterdir():
            if not (f.name.endswith(".log") or (f.name.startswith("dmm_") and ".log." in f.name)):
                continue
            if f.is_dir() and not f.is_symlink():
                continue
            try:
                os.remove(f)
                deleted_count += 1
            except OSError as e:
                logger.debug("Failed removing log file '%s' during clear_all_logs: %s", f, e)
    return deleted_count


def prune_old_logs(retention: int | str | None = None) -> int:
    """Prunes older session log files and their rotated backups based on retention policy.

    Keeps the N newest session logs (default 5, or configured value) along with
    their rotated backup siblings. If retention is 'all', 0, or negative, no
    files are pruned. Returns the count of deleted files.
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

    if not config.logs_dir.is_dir():
        return 0

    session_groups: dict[str, list[tuple[Path, float]]] = {}
    for entry in config.logs_dir.iterdir():
        base_name = _session_log_base_name(entry.name)
        if base_name is None or entry.is_symlink():
            continue
        try:
            entry_stat = entry.stat()
        except OSError as e:
            logger.debug("Skipping unreadable log entry '%s' during prune: %s", entry, e)
            continue
        if not stat.S_ISREG(entry_stat.st_mode):
            continue
        session_groups.setdefault(base_name, []).append((entry, entry_stat.st_mtime))

    if len(session_groups) <= limit:
        return 0

    sorted_groups = sorted(
        session_groups.items(),
        key=lambda item: (max(mtime for _, mtime in item[1]), item[0]),
        reverse=True,
    )

    current_resolved: Path | None = None
    if current_log_file is not None:
        try:
            current_resolved = current_log_file.resolve()
        except OSError:
            current_resolved = None

    deleted_count = 0
    for base_name, members in sorted_groups[limit:]:
        if current_resolved is not None:
            try:
                if (config.logs_dir / base_name).resolve() == current_resolved:
                    continue
            except OSError as e:
                logger.debug("Failed resolving session log '%s' during prune: %s", base_name, e)
        for f, _ in members:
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
