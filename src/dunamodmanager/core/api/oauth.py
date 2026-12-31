"""Nexus Mods OAuth 2.0 PKCE authentication service.

Implements RFC 7636 Proof Key for Code Exchange (PKCE) with a local loopback
HTTP server for desktop mod manager authentication.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import logging
import secrets
import socket
import socketserver
import threading
import time
import urllib.parse
from concurrent.futures import Future
from contextlib import suppress
from html import escape
from typing import Any, Callable, cast

import requests

from dunamodmanager.core.api.auth import get_oauth_tokens, store_refreshed_oauth_tokens
from dunamodmanager.core.constants import USER_AGENT
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
    NEXUS_OAUTH_CLIENT_ID,
)
from dunamodmanager.core.i18n import translate

logger = logging.getLogger(__name__)

OAUTH_AUTHORIZE_URL = "https://users.nexusmods.com/oauth/authorize"
OAUTH_TOKEN_URL = "https://users.nexusmods.com/oauth/token"
DEFAULT_REDIRECT_PORT = 28635
DEFAULT_REDIRECT_PATH = "/callback"
_CALLBACK_SOCKET_TIMEOUT_SEC = 2.0
_refresh_lock = threading.Lock()
_refreshes: dict[str, Future[dict[str, Any] | None]] = {}


class OAuthNotConfiguredError(Exception):
    """Raised when an OAuth operation is initiated without a registered client_id."""


class OAuthAuthenticationError(Exception):
    """Raised when OAuth flow fails, is denied, or times out."""


def generate_code_verifier(length: int = 64) -> str:
    """Generate a cryptographically secure random PKCE code verifier."""
    # RFC 7636 Section 4.1: [A-Z] / [a-z] / [0-9] / "-" / "." / "_" / "~"
    token = secrets.token_urlsafe(length)
    return token[:length]


def generate_code_challenge(verifier: str) -> str:
    """Generate a base64url-encoded SHA256 PKCE code challenge."""
    # RFC 7636 Section 4.2
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _make_callback_html(title: str, message: str, is_success: bool) -> str:
    """Generate a styled HTML response page for the user's browser."""
    title, message = escape(title), escape(message)
    bg_color = "#1e1e2e"
    card_bg = "#252538"
    accent = "#da702c" if is_success else "#e01b24"
    text_color = "#ffffff"
    muted = "#a6adc8"
    icon = "✓" if is_success else "✗"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>{title}</title>
    <style>
        body {{
            font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
            background-color: {bg_color};
            color: {text_color};
            display: flex;
            align-items: center;
            justify-content: center;
            min-height: 100vh;
            margin: 0;
            padding: 20px;
            box-sizing: border-box;
        }}
        .card {{
            background-color: {card_bg};
            padding: 40px;
            border-radius: 12px;
            box-shadow: 0 8px 30px rgba(0, 0, 0, 0.4);
            max-width: 440px;
            text-align: center;
            border: 1px solid rgba(255, 255, 255, 0.1);
        }}
        .icon-circle {{
            width: 64px;
            height: 64px;
            border-radius: 50%;
            background-color: {accent};
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 32px;
            margin: 0 auto 20px auto;
            color: #ffffff;
            font-weight: bold;
        }}
        h1 {{
            font-size: 24px;
            margin: 0 0 12px 0;
        }}
        p {{
            color: {muted};
            font-size: 15px;
            line-height: 1.5;
            margin: 0 0 24px 0;
        }}
        .badge {{
            display: inline-block;
            background: rgba(218, 112, 44, 0.15);
            color: #da702c;
            padding: 6px 12px;
            border-radius: 6px;
            font-size: 13px;
            font-weight: 600;
        }}
    </style>
</head>
<body>
    <div class="card">
        <div class="icon-circle">{icon}</div>
        <h1>{title}</h1>
        <p>{message}</p>
        <span class="badge">Duna Mod Manager</span>
    </div>
</body>
</html>"""


class _CallbackHandler(http.server.BaseHTTPRequestHandler):
    """Temporary HTTP handler to capture the authorization code callback."""

    timeout = _CALLBACK_SOCKET_TIMEOUT_SEC

    @property
    def _cb_server(self) -> _CallbackServer:
        return cast(_CallbackServer, self.server)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        from dunamodmanager.core.services.logging.sanitizing import sanitize_text

        logger.debug("OAuth Loopback: %s", sanitize_text(format % args))

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        logger.debug("OAuth loopback request: status %s", code)

    def do_GET(self) -> None:  # noqa: N802
        server = self._cb_server
        path, _, query = self.path.partition("?")
        if path != server.redirect_path:
            self._respond(404, b"")
            return
        params = urllib.parse.parse_qs(query, keep_blank_values=True)
        states = params.get("state", [])
        codes = params.get("code", [])
        errors = params.get("error", [])
        valid_state = (
            len(states) == 1
            and bool(states[0])
            and secrets.compare_digest(states[0].encode(), server.expected_state.encode())
        )
        has_code = len(codes) == 1 and bool(codes[0]) and not errors
        has_error = len(errors) == 1 and bool(errors[0]) and not codes
        if not valid_state or not (has_code or has_error):
            content = _make_callback_html(
                translate("ui.preferences.general.nexus_api.oauth_callback_invalid_title"),
                translate("ui.preferences.general.nexus_api.oauth_callback_invalid_message"),
                is_success=False,
            ).encode("utf-8")
            self._respond(400, content)
            return

        with server.result_lock:
            already_completed = (
                server.authorization_code is not None or server.oauth_error is not None
            )
            if not already_completed:
                if has_error:
                    server.oauth_error = translate(
                        "ui.preferences.general.nexus_api.oauth_callback_cancelled_message"
                    )
                else:
                    server.authorization_code = codes[0]
        if already_completed:
            self._respond(409, b"")
            return

        try:
            if has_error:
                content = _make_callback_html(
                    translate("ui.preferences.general.nexus_api.oauth_callback_cancelled_title"),
                    server.oauth_error or "",
                    is_success=False,
                ).encode("utf-8")
                self._respond(400, content)
                return
            content = _make_callback_html(
                translate("ui.preferences.general.nexus_api.oauth_callback_success_title"),
                translate("ui.preferences.general.nexus_api.oauth_callback_success_message"),
                is_success=True,
            ).encode("utf-8")
            self._respond(200, content)
        finally:
            server.callback_event.set()

    def _respond(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


class _CallbackServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    # The accept loop can shut down even if a client leaves a request unfinished.
    daemon_threads = True
    authorization_code: str | None = None
    oauth_error: str | None = None
    expected_state: str = ""
    redirect_path: str = DEFAULT_REDIRECT_PATH
    callback_event: threading.Event
    result_lock: threading.Lock

    def __init__(
        self, address: tuple[str, int], handler: type[http.server.BaseHTTPRequestHandler]
    ) -> None:
        self._connections: set[socket.socket] = set()
        self._connections_lock = threading.Lock()
        super().__init__(address, handler)

    def get_request(self) -> tuple[socket.socket, tuple[str, int]]:
        connection, address = super().get_request()
        with self._connections_lock:
            self._connections.add(connection)
        return connection, address

    def shutdown_request(self, request: socket.socket | tuple[bytes, socket.socket]) -> None:
        try:
            super().shutdown_request(request)
        finally:
            if isinstance(request, socket.socket):
                with self._connections_lock:
                    self._connections.discard(request)

    def server_close(self) -> None:
        super().server_close()
        with self._connections_lock:
            active = self._connections.copy()
        # Interrupt unfinished reads and writes even when a client keeps sending bytes.
        for connection in active:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)


class NexusOAuthService:
    """Manages OAuth 2.0 PKCE authentication flow with Nexus Mods."""

    def __init__(
        self,
        client_id: str = "",
        redirect_port: int = DEFAULT_REDIRECT_PORT,
        redirect_path: str = DEFAULT_REDIRECT_PATH,
    ) -> None:
        self.client_id = client_id.strip()
        self.redirect_port = redirect_port
        self.redirect_path = redirect_path

    @property
    def is_configured(self) -> bool:
        """Return True if an official client ID has been registered/configured."""
        return bool(self.client_id)

    def get_redirect_uri(self, port: int) -> str:
        """Construct redirect URI for the local loopback server."""
        return f"http://127.0.0.1:{port}{self.redirect_path}"

    def build_authorize_url(
        self,
        code_challenge: str,
        state: str,
        redirect_uri: str,
        scope: str = "openid profile email",
    ) -> str:
        """Build the Nexus Mods OAuth authorization URL."""
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{OAUTH_AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def login(
        self,
        open_browser_fn: Callable[[str], None],
        timeout: float = 180.0,
    ) -> dict[str, Any]:
        """Run the full interactive PKCE loopback login flow.

        Args:
            open_browser_fn: Callback taking the authorization URL to open in user's browser.
            timeout: Maximum seconds to wait for user to complete the browser authorization.

        Returns:
            Dictionary containing access_token, refresh_token, expires_in, and token_type.
        """
        if not self.is_configured:
            raise OAuthNotConfiguredError(
                "Nexus Mods OAuth client ID is not configured. "
                "Please use an API key until application registration is complete."
            )

        verifier = generate_code_verifier()
        challenge = generate_code_challenge(verifier)
        state = secrets.token_urlsafe(32)

        # Attempt binding to default port; fall back to an ephemeral port if occupied
        server: _CallbackServer | None = None
        port = self.redirect_port
        try:
            server = _CallbackServer(("127.0.0.1", port), _CallbackHandler)
        except OSError:
            logger.info("Default port %d occupied; selecting ephemeral loopback port", port)
            server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)

        port = server.server_address[1]
        server.expected_state = state
        server.redirect_path = self.redirect_path
        server.callback_event = threading.Event()
        server.result_lock = threading.Lock()
        redirect_uri = self.get_redirect_uri(port)
        auth_url = self.build_authorize_url(challenge, state, redirect_uri)

        server_thread = threading.Thread(
            target=self._run_server, args=(server,), name="DMM-OAuthServer", daemon=True
        )
        server_thread.start()

        try:
            logger.info("Opening browser for Nexus Mods OAuth authorization...")
            open_browser_fn(auth_url)

            # Wait for browser redirect callback or timeout
            received = server.callback_event.wait(timeout=timeout)
            if not received:
                raise OAuthAuthenticationError(
                    "Authentication timed out waiting for browser response."
                )

            if server.oauth_error:
                raise OAuthAuthenticationError(server.oauth_error)

            if not server.authorization_code:
                raise OAuthAuthenticationError(
                    "Authorization failed: No authorization code received."
                )

            code = server.authorization_code
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2.0)

        return self.exchange_code_for_tokens(
            code=code, verifier=verifier, redirect_uri=redirect_uri
        )

    @staticmethod
    def _run_server(server: _CallbackServer) -> None:
        """Run the local loopback server until shutdown is requested."""
        try:
            server.serve_forever(poll_interval=0.01)
        except Exception as e:
            logger.debug("OAuth loopback server stopped: %s", e)

    def exchange_code_for_tokens(
        self,
        code: str,
        verifier: str,
        redirect_uri: str,
        timeout: float = DEFAULT_READ_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Exchange the received authorization code for access and refresh tokens."""
        payload = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "code": code,
            "code_verifier": verifier,
        }
        return self._request_tokens(payload, timeout)

    def refresh_access_token(self, refresh_token: str) -> dict[str, Any]:
        """Request a new access token using a stored refresh token."""
        return self._request_tokens(
            {
                "grant_type": "refresh_token",
                "client_id": self.client_id,
                "refresh_token": refresh_token,
            },
            DEFAULT_READ_TIMEOUT_SEC,
        )

    @staticmethod
    def _request_tokens(payload: dict[str, str], read_timeout: float) -> dict[str, Any]:
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": USER_AGENT,
        }

        resp = requests.post(
            OAUTH_TOKEN_URL,
            data=payload,
            headers=headers,
            timeout=(DEFAULT_CONNECT_TIMEOUT_SEC, read_timeout),
            allow_redirects=False,
        )
        if resp.status_code != 200:
            resp.close()
            raise OAuthAuthenticationError(f"Token exchange failed (HTTP {resp.status_code})")

        try:
            data = resp.json()
        except ValueError as err:
            raise OAuthAuthenticationError("Token response was not valid JSON") from err
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str):
            raise OAuthAuthenticationError("Token response did not contain an access token")
        access_token = data["access_token"].strip()
        if not access_token:
            raise OAuthAuthenticationError("Token response did not contain an access token")
        refresh_token = data.get("refresh_token") or ""
        if not isinstance(refresh_token, str):
            raise OAuthAuthenticationError("Token response contained an invalid refresh token")
        raw_expires_in = data.get("expires_in", 3600)
        try:
            expires_in = int(raw_expires_in) if raw_expires_in is not None else 3600
        except (TypeError, ValueError) as err:
            raise OAuthAuthenticationError(
                "Token response contained an invalid expiration"
            ) from err
        if expires_in <= 0:
            raise OAuthAuthenticationError("Token response contained an invalid expiration")
        return {
            "access_token": access_token,
            "refresh_token": refresh_token.strip(),
            "expires_in": expires_in,
            "expires_at": time.time() + expires_in,
            "token_type": data.get("token_type", "Bearer"),
            "scope": data.get("scope", ""),
        }


def refresh_oauth_tokens(tokens: dict[str, Any]) -> dict[str, Any] | None:
    """Share a refresh result across requests using the same stored credentials."""

    refresh_token = tokens.get("refresh_token")
    client_id = tokens.get("client_id") or NEXUS_OAUTH_CLIENT_ID
    if not refresh_token or not client_id:
        return tokens

    with _refresh_lock:
        current = get_oauth_tokens()
        if current != tokens:
            return current
        flight = _refreshes.get(refresh_token)
        leader = flight is None
        if flight is None:
            flight = Future()
            _refreshes[refresh_token] = flight

    if not leader:
        return flight.result()

    try:
        refreshed = NexusOAuthService(client_id).refresh_access_token(refresh_token)
        result = store_refreshed_oauth_tokens(tokens, refreshed, client_id)
        flight.set_result(result)
        return result
    except Exception as error:
        flight.set_exception(error)
        raise
    finally:
        if not flight.done():
            flight.set_exception(OAuthAuthenticationError("OAuth refresh was interrupted"))
        with _refresh_lock:
            _refreshes.pop(refresh_token, None)
