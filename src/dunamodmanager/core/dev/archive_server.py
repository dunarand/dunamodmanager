"""Lightweight loopback HTTP server for scenario archive delivery."""

from __future__ import annotations

import logging
import threading
from http import HTTPStatus
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

logger = logging.getLogger(__name__)

# Minimal valid 1x1 PNG image for synthetic cover delivery
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\x0bIDATx\x9cc`\x00"
    b"\x02\x00\x00\x05\x00\x01z^\xab?\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _guess_content_type(path: Path) -> str:
    """Determine MIME Content-Type based on file extension."""
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext in (".jpg", ".jpeg"):
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    return "application/zip"


def build_archive_url(
    host: str,
    port: int,
    mod_id: int | str,
    file_id: int | str,
    file_name: str,
) -> str:
    """Generate download URL for a specific archive with properly quoted path segments."""
    q_mod = quote(str(mod_id), safe="")
    q_file = quote(str(file_id), safe="")
    q_name = quote(str(file_name), safe="")
    return f"http://{host}:{port}/archives/{q_mod}/{q_file}/{q_name}"


def parse_byte_range(range_header: str, file_size: int) -> tuple[int, int] | None | str:
    """
    Parse an HTTP Range header value according to RFC 9110 / RFC 7233.

    Returns:
      - (start, end): inclusive byte bounds if valid.
      - None: if the header is not a bytes range or syntactically invalid
        (should be ignored, serve 200).
      - "unsatisfiable": if recognized byte range cannot be satisfied (serve 416).
    """
    if not range_header.startswith("bytes="):
        return None

    range_spec = range_header[6:].strip()
    if not range_spec:
        return None

    # Mod manager clients request a single range; take the first range if comma-delimited
    if "," in range_spec:
        range_spec = range_spec.split(",", 1)[0].strip()

    if "-" not in range_spec:
        return None

    first_str, last_str = range_spec.split("-", 1)
    first_str = first_str.strip()
    last_str = last_str.strip()

    if not first_str and not last_str:
        return None

    try:
        if not first_str:
            # Suffix byte range: bytes=-suffix
            suffix = int(last_str)
            if suffix <= 0 or file_size == 0:
                return "unsatisfiable"
            start = max(0, file_size - suffix)
            end = file_size - 1
            return (start, end)

        start = int(first_str)
        if start < 0:
            return None

        if not last_str:
            # Prefix byte range: bytes=start-
            if file_size == 0 or start >= file_size:
                return "unsatisfiable"
            return (start, file_size - 1)

        end = int(last_str)
        if end < start:
            return "unsatisfiable"

        if file_size == 0 or start >= file_size:
            return "unsatisfiable"

        end = min(end, file_size - 1)
        return (start, end)
    except ValueError:
        return None


class SafeArchiveHandler(SimpleHTTPRequestHandler):
    """HTTP request handler strictly isolated to the configured root directory."""

    @property
    def server_root(self) -> Path:
        """Resolve current server root dynamically from the parent HTTPServer."""
        srv = getattr(self, "server", None)
        if srv is not None:
            archive_srv = getattr(srv, "archive_server", None)
            if archive_srv is not None and hasattr(archive_srv, "root_dir"):
                return getattr(archive_srv, "root_dir")
            if hasattr(srv, "root_dir"):
                return getattr(srv, "root_dir")
        return getattr(self, "_server_root", getattr(self.__class__, "server_root", Path.cwd()))

    @server_root.setter
    def server_root(self, val: Path) -> None:
        self._server_root = val

    def translate_path(self, path: str) -> str:
        """Map request path to filesystem path with strict path traversal prevention."""
        clean_path = path.split("?", 1)[0].split("#", 1)[0]
        # Strip leading /archives prefix if present
        if clean_path.startswith("/archives/"):
            rel_part = clean_path[len("/archives/") :]
        elif clean_path == "/archives":
            rel_part = ""
        else:
            rel_part = clean_path.lstrip("/")

        decoded_rel = unquote(rel_part)

        # Embedded null bytes are strictly forbidden
        if "\x00" in decoded_rel:
            logger.warning("Forbidden null byte in request path: %s", path)
            return ""

        stripped = decoded_rel.lstrip("/\\")

        try:
            target = (self.server_root / stripped).resolve()
            root_resolved = self.server_root.resolve()
        except (ValueError, OSError) as e:
            logger.warning("Invalid path resolution for %s: %s", path, e)
            return ""

        if not target.is_relative_to(root_resolved):
            logger.warning("Forbidden path traversal attempt blocked: %s", path)
            return ""

        # Disallow access to hidden files or internal metadata (e.g. .fingerprint sidecars)
        if target.name.startswith("."):
            logger.warning("Forbidden access to hidden or internal file: %s", path)
            return ""

        return str(target)

    def do_HEAD(self) -> None:
        """Serve headers for HEAD requests."""
        self._serve_archive(send_body=False)

    def do_GET(self) -> None:
        """Serve files with strict path validation and range support."""
        self._serve_archive(send_body=True)

    def _serve_archive(self, send_body: bool) -> None:
        fs_path_str = self.translate_path(self.path)
        if not fs_path_str:
            self.send_error(HTTPStatus.FORBIDDEN, "Access denied")
            return

        fs_path = Path(fs_path_str)
        # If a cover image was requested, synthesize and save it so it never 404s,
        # and repair it if an invalid/corrupted cover was already present in development caches.
        if fs_path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") and (
            "images" in fs_path.parts or self.path.startswith("/images/")
        ):
            from dunamodmanager.core.image_cache import is_valid_image

            if not fs_path.is_file() or not is_valid_image(fs_path):
                try:
                    fs_path.parent.mkdir(parents=True, exist_ok=True)
                    fs_path.write_bytes(TINY_PNG)
                except Exception as e:
                    logger.debug("Failed saving synthesized cover image to %s: %s", fs_path, e)
        if not fs_path.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Archive not found")
            return

        try:
            file_size = fs_path.stat().st_size
            content_type = _guess_content_type(fs_path)
            range_header = self.headers.get("Range")
            parsed_range = parse_byte_range(range_header, file_size) if range_header else None

            if parsed_range == "unsatisfiable":
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.send_header("Content-Length", "0")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                return

            if isinstance(parsed_range, tuple):
                start, end = parsed_range
                content_length = end - start + 1
                self.send_response(HTTPStatus.PARTIAL_CONTENT)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(content_length))
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

                if send_body:
                    with open(fs_path, "rb") as f:
                        f.seek(start)
                        remaining = content_length
                        while remaining > 0:
                            chunk = f.read(min(65536, remaining))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            remaining -= len(chunk)
                return

            # Full 200 OK delivery
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(file_size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()

            if send_body:
                with open(fs_path, "rb") as f:
                    while chunk := f.read(65536):
                        self.wfile.write(chunk)
        except BrokenPipeError, ConnectionResetError:
            logger.debug("Client disconnected during archive transfer: %s", self.path)
        except Exception as e:
            logger.error("Error serving archive %s: %s", self.path, e)

    def address_string(self) -> str:
        return str(self.client_address[0])

    def log_message(self, format: str, *args: Any) -> None:
        """Silence standard stderr access logs unless in debug mode."""
        logger.debug("%s - %s", self.address_string(), format % args)


class ArchiveServer:
    """Threaded HTTP server running on 127.0.0.1 delivering synthetic archives."""

    def __init__(self, root_dir: Path, host: str = "127.0.0.1", port: int = 8765) -> None:
        self.root_dir = root_dir.resolve()
        self.host = host
        self.port = port
        self._httpd: HTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def set_root_dir(self, new_root: Path) -> None:
        """Dynamically update root directory without restarting server."""
        with self._lock:
            self.root_dir = new_root.resolve()
            self.root_dir.mkdir(parents=True, exist_ok=True)
            if self._httpd is not None:
                setattr(self._httpd, "root_dir", self.root_dir)
            logger.info("ArchiveServer root updated to %s", self.root_dir)

    def start(self) -> None:
        """Start archive server in a background daemon thread."""
        with self._lock:
            if self.is_running:
                return

            self.root_dir.mkdir(parents=True, exist_ok=True)

            # Handler subclass bound to this server
            class BoundHandler(SafeArchiveHandler):
                pass

            # Allow port reuse in tests / quick re-runs
            class ReusableHTTPServer(HTTPServer):
                allow_reuse_address = True

            try:
                self._httpd = ReusableHTTPServer((self.host, self.port), BoundHandler)
            except OSError as e:
                # If specific port is busy, find an ephemeral free port if testing
                if self.port == 0:
                    raise
                logger.warning("Port %s busy (%s), falling back to ephemeral port 0", self.port, e)
                self._httpd = ReusableHTTPServer((self.host, 0), BoundHandler)
                self.port = self._httpd.server_port

            # Capture actual bound port (important if port was 0)
            self.port = self._httpd.server_port
            setattr(self._httpd, "archive_server", self)
            setattr(self._httpd, "root_dir", self.root_dir)

            self._thread = threading.Thread(
                target=self._httpd.serve_forever,
                kwargs={"poll_interval": 0.01},
                name=f"ArchiveServer-{self.port}",
                daemon=True,
            )
            self._thread.start()
            logger.info(
                "ArchiveServer listening on http://%s:%s serving %s",
                self.host,
                self.port,
                self.root_dir,
            )

    def stop(self) -> None:
        """Gracefully stop background server."""
        with self._lock:
            if self._httpd:
                self._httpd.shutdown()
                self._httpd.server_close()
                self._httpd = None
            if self._thread:
                self._thread.join(timeout=2.0)
                self._thread = None
            logger.info("ArchiveServer stopped")

    def get_url(self, mod_id: int | str, file_id: int | str, file_name: str) -> str:
        """Generate download URL for a specific archive with properly quoted path segments."""
        return build_archive_url(self.host, self.port, mod_id, file_id, file_name)

    def __enter__(self) -> ArchiveServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.stop()
