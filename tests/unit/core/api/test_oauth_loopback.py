"""Unit tests for OAuth loopback server, request handling, and error boundaries."""

from __future__ import annotations

import io
import socket
import threading
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from dunamodmanager.core.api.oauth import (
    DEFAULT_REDIRECT_PORT,
    NexusOAuthService,
    OAuthAuthenticationError,
    _CallbackHandler,
    _CallbackServer,
)


def _create_mock_server(expected_state: str = "expected_state_xyz") -> MagicMock:
    """Create a mock _CallbackServer with threading event and state tracking."""
    server = MagicMock(spec=_CallbackServer)
    server.expected_state = expected_state
    server.redirect_path = "/callback"
    server.server_address = ("127.0.0.1", DEFAULT_REDIRECT_PORT)
    server.callback_event = threading.Event()
    server.result_lock = threading.Lock()
    server.authorization_code = None
    server.oauth_error = None
    return server


def _create_handler(
    path: str,
    server: Any,
) -> tuple[_CallbackHandler, io.BytesIO]:
    """Create a _CallbackHandler instance with mock socket buffers."""
    handler = _CallbackHandler.__new__(_CallbackHandler)
    handler.server = server
    handler.requestline = f"GET {path} HTTP/1.1"
    handler.path = path
    wfile = io.BytesIO()
    handler.wfile = wfile
    handler.rfile = io.BytesIO()
    handler.request_version = "HTTP/1.1"
    handler.close_connection = False
    return handler, wfile


def test_callback_handler_success_response() -> None:
    """Successful callback returns HTTP 200, sets authorization code, and signals event."""
    server = _create_mock_server(expected_state="state_valid")
    handler, wfile = _create_handler(
        "/callback?code=auth_code_123&state=state_valid",
        server,
    )

    handler.do_GET()

    assert server.authorization_code == "auth_code_123"
    assert server.oauth_error is None
    assert server.callback_event.is_set()

    response_text = wfile.getvalue().decode("utf-8")
    assert "HTTP/1.0 200 OK" in response_text
    assert "Authorization Successful" in response_text
    assert "Content-Type: text/html; charset=utf-8" in response_text


def test_callback_request_log_omits_request_target(caplog) -> None:
    import logging

    handler, _ = _create_handler(
        "/callback?code=CALLBACK_MARKER&state=STATE_MARKER", _create_mock_server()
    )
    with caplog.at_level(logging.DEBUG):
        handler.log_request(400)
        handler.log_message("Bad request: %s", handler.path)
    assert "CALLBACK_MARKER" not in caplog.text
    assert "STATE_MARKER" not in caplog.text
    assert "400" in caplog.text and "/callback" in caplog.text


def test_favicon_does_not_interrupt_login() -> None:
    server = _create_mock_server(expected_state="state_valid")
    server.redirect_path = "/oauth/done"
    favicon, output = _create_handler("/favicon.ico", server)
    favicon.do_GET()
    assert b"404" in output.getvalue()
    assert not server.callback_event.is_set()
    assert server.oauth_error is None

    callback, _ = _create_handler("/oauth/done?code=auth_code&state=state_valid", server)
    callback.do_GET()
    assert server.callback_event.is_set()
    assert server.authorization_code == "auth_code"


@pytest.mark.parametrize(
    "query",
    [
        "code=auth_code&state=wrong",
        "state=state_valid",
        "error=access_denied",
        "error=access_denied&state=wrong",
        "error=access_denied&state=state_valid&state=",
        "error=access_denied&state=%C3%A9",
        "error=access_denied&code=auth_code&state=state_valid",
    ],
)
def test_invalid_callback_leaves_login_pending(query: str) -> None:
    server = _create_mock_server(expected_state="state_valid")
    handler, wfile = _create_handler(f"/callback?{query}", server)

    handler.do_GET()

    assert server.authorization_code is None
    assert server.oauth_error is None
    assert not server.callback_event.is_set()

    response_text = wfile.getvalue().decode("utf-8")
    assert "HTTP/1.0 400" in response_text
    assert "Authentication Failed" in response_text


def test_valid_cancellation_ignores_provider_markup_and_completes_once() -> None:
    server = _create_mock_server()
    description = "<b>inert callback text</b>"
    query = urlencode(
        {
            "state": server.expected_state,
            "error": "access_denied",
            "error_description": description,
        }
    )
    handler, wfile = _create_handler(
        f"/callback?{query}",
        server,
    )

    handler.do_GET()

    assert server.authorization_code is None
    assert server.oauth_error == "Nexus Mods did not authorize this sign-in."
    assert server.callback_event.is_set()

    response_text = wfile.getvalue().decode("utf-8")
    assert "HTTP/1.0 400" in response_text
    assert "Authentication Cancelled" in response_text
    assert "inert callback text" not in response_text

    late_callback, output = _create_handler(
        f"/callback?code=auth_code&state={server.expected_state}", server
    )
    late_callback.do_GET()
    assert b"HTTP/1.0 409" in output.getvalue()
    assert server.authorization_code is None
    assert server.oauth_error == "Nexus Mods did not authorize this sign-in."


def test_login_accepts_valid_callback_after_invalid_one() -> None:
    service = NexusOAuthService(client_id="test-client")
    server = _create_mock_server()

    def open_browser(auth_url: str) -> None:
        auth_params = parse_qs(urlsplit(auth_url).query)
        redirect = urlsplit(auth_params["redirect_uri"][0])
        invalid, rejected = _create_handler(
            f"{redirect.path}?error=access_denied&state=wrong", server
        )
        invalid.do_GET()
        assert b"HTTP/1.0 400" in rejected.getvalue()
        assert not server.callback_event.is_set()

        query = urlencode({"code": "test-code", "state": auth_params["state"][0]})
        valid, accepted = _create_handler(f"{redirect.path}?{query}", server)
        valid.do_GET()
        assert b"HTTP/1.0 200" in accepted.getvalue()

    def exchange_code(**kwargs: str) -> dict[str, str]:
        server.shutdown.assert_called_once()
        server.server_close.assert_called_once()
        assert kwargs["code"] == "test-code"
        return {"access_token": "test-token"}

    with (
        patch("dunamodmanager.core.api.oauth._CallbackServer", return_value=server),
        patch.object(service, "exchange_code_for_tokens", side_effect=exchange_code) as exchange,
    ):
        assert service.login(open_browser, timeout=0) == {"access_token": "test-token"}
        exchange.assert_called_once()


def test_callback_server_shutdown_interrupts_unfinished_request() -> None:
    listener = MagicMock(spec=socket.socket)
    peer = MagicMock(spec=socket.socket)
    address = ("127.0.0.1", DEFAULT_REDIRECT_PORT)
    listener.getsockname.return_value = address
    listener.accept.return_value = (peer, address)
    with patch("socket.socket", return_value=listener):
        server = _CallbackServer(address, _CallbackHandler)

    assert server.get_request() == (peer, address)
    server.server_close()

    listener.close.assert_called_once()
    peer.shutdown.assert_called_once_with(socket.SHUT_RDWR)


def test_login_timeout_raises_authentication_error() -> None:
    """OAuth login raises OAuthAuthenticationError when browser callback wait expires."""
    service = NexusOAuthService(client_id="dunamodmanager_test_client")

    server = _create_mock_server()
    with (
        patch("dunamodmanager.core.api.oauth._CallbackServer", return_value=server),
        pytest.raises(OAuthAuthenticationError, match="timed out"),
    ):
        service.login(open_browser_fn=lambda _url: None, timeout=0)
    server.server_close.assert_called_once()


def test_login_fallback_to_ephemeral_port_on_occupied_port() -> None:
    """OAuth login falls back to ephemeral port 0 when default redirect port is occupied."""
    service = NexusOAuthService(client_id="dunamodmanager_test_client")
    attempted_addresses: list[tuple[str, int]] = []
    server = _create_mock_server()
    server.server_address = ("127.0.0.1", 19000)

    def mock_server_factory(addr: tuple[str, int], _handler_cls: type) -> MagicMock:
        attempted_addresses.append(addr)
        if len(attempted_addresses) == 1:
            raise OSError("Address already in use")
        return server

    captured_url: list[str] = []

    with patch("dunamodmanager.core.api.oauth._CallbackServer", side_effect=mock_server_factory):
        with pytest.raises(OAuthAuthenticationError):
            service.login(
                open_browser_fn=lambda url: captured_url.append(url),
                timeout=0,
            )

    assert len(attempted_addresses) == 2
    assert attempted_addresses[0] == ("127.0.0.1", DEFAULT_REDIRECT_PORT)
    assert attempted_addresses[1] == ("127.0.0.1", 0)

    assert len(captured_url) == 1
    assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A19000" in captured_url[0]


def test_login_propagates_loopback_oauth_error() -> None:
    """OAuth login raises OAuthAuthenticationError with server.oauth_error message."""
    service = NexusOAuthService(client_id="dunamodmanager_test_client")
    server = _create_mock_server()
    server.oauth_error = "User denied authorization request"

    with (
        patch("dunamodmanager.core.api.oauth._CallbackServer", return_value=server),
        pytest.raises(OAuthAuthenticationError, match="User denied authorization request"),
    ):
        service.login(open_browser_fn=lambda _url: server.callback_event.set(), timeout=0)


def test_login_missing_authorization_code_raises_error() -> None:
    """OAuth login raises error when event signaled but no authorization code present."""
    service = NexusOAuthService(client_id="dunamodmanager_test_client")
    server = _create_mock_server()

    with (
        patch("dunamodmanager.core.api.oauth._CallbackServer", return_value=server),
        pytest.raises(OAuthAuthenticationError, match="No authorization code received"),
    ):
        service.login(open_browser_fn=lambda _url: server.callback_event.set(), timeout=0)


def test_login_real_loopback_socket_rejects_state_mismatch_then_accepts_valid_callback() -> None:
    """Real localhost loopback server ignores mismatched state and completes on valid callback."""
    import threading
    import urllib.error
    import urllib.parse
    import urllib.request

    service = NexusOAuthService(client_id="dunamodmanager_test_client", redirect_port=0)
    statuses: list[int] = []

    def fake_browser(auth_url: str) -> None:
        parsed = urllib.parse.urlparse(auth_url)
        params = urllib.parse.parse_qs(parsed.query)
        redirect_uri = params["redirect_uri"][0]
        state = params["state"][0]

        def send_callbacks() -> None:
            bad_url = f"{redirect_uri}?code=wrong&state=mismatched-state"
            try:
                urllib.request.urlopen(bad_url, timeout=5)
            except urllib.error.HTTPError as err:
                statuses.append(err.code)

            good_url = f"{redirect_uri}?code=real-auth-code&state={state}"
            with urllib.request.urlopen(good_url, timeout=5) as resp:
                statuses.append(resp.status)

        threading.Thread(target=send_callbacks, daemon=True).start()

    with patch.object(
        service,
        "exchange_code_for_tokens",
        return_value={"access_token": "live-tok", "refresh_token": "live-ref"},
    ) as exchange:
        tokens = service.login(open_browser_fn=fake_browser, timeout=5)

    assert tokens == {"access_token": "live-tok", "refresh_token": "live-ref"}
    assert statuses == [400, 200]
    exchange.assert_called_once()
    assert exchange.call_args.kwargs["code"] == "real-auth-code"
