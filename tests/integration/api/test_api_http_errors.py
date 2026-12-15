"""Exercise Nexus client error handling over a local HTTP connection."""

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import pytest
import requests

from dunamodmanager.core import api
from dunamodmanager.core.api import NexusAPIClient, transport
from dunamodmanager.core.api.endpoints import mods

MOD_ENDPOINT = "/games/test_game/mods/42.json"


@pytest.fixture
def loopback_api(monkeypatch):
    requests_seen: list[tuple[str, str | None]] = []
    release_response = threading.Event()
    reply = {"status": 200, "body": b"{}", "stall": False}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests_seen.append((self.path, self.headers.get("apikey")))
            if reply["stall"]:
                release_response.wait(timeout=5.0)
                return
            if self.path != MOD_ENDPOINT:
                self.send_error(404)
                return

            body = reply["body"]
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if reply["status"] == 302:
                self.send_header("Location", "/redirected")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    class Server(ThreadingHTTPServer):
        daemon_threads = False

    with Server(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setattr(mods, "V1_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setattr(api, "get_api_key", lambda: "test-key")
        monkeypatch.setattr(api, "get_oauth_tokens", lambda: None)

        worker = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.005}, daemon=True
        )
        worker.start()
        try:
            with NexusAPIClient() as client:
                client.session.trust_env = False
                yield client, reply, requests_seen
        finally:
            release_response.set()
            server.shutdown()
            worker.join(timeout=5.0)
            assert not worker.is_alive()


@pytest.mark.parametrize(("status", "attempts"), [(401, 1), (403, 1), (404, 1), (500, 1), (503, 4)])
def test_http_error_preserves_status_and_retries_transient_responses(
    loopback_api, status, attempts
):
    client, reply, requests_seen = loopback_api
    reply["status"] = status

    with patch.object(transport.time, "sleep") as backoff:
        with pytest.raises(requests.HTTPError) as error:
            client.get_mod("test_game", "42")

    assert error.value.response.status_code == status
    assert requests_seen == [(MOD_ENDPOINT, "test-key")] * attempts
    assert backoff.call_count == attempts - 1


def test_invalid_json_raises_decode_error(loopback_api):
    client, reply, requests_seen = loopback_api
    reply["body"] = b"{"

    with pytest.raises(requests.exceptions.JSONDecodeError):
        client.get_mod("test_game", "42")

    assert requests_seen == [(MOD_ENDPOINT, "test-key")]


def test_redirect_is_refused_before_requesting_destination(loopback_api):
    client, reply, requests_seen = loopback_api
    reply["status"] = 302

    with pytest.raises(requests.HTTPError, match="unexpected redirect") as error:
        client.get_mod("test_game", "42")

    assert error.value.response.status_code == 302
    assert requests_seen == [(MOD_ENDPOINT, "test-key")]


def test_read_timeout_retries_then_raises(loopback_api, monkeypatch):
    client, reply, requests_seen = loopback_api
    reply["stall"] = True
    monkeypatch.setattr(transport, "DEFAULT_READ_TIMEOUT_SEC", 0.05)

    with patch.object(transport.time, "sleep") as backoff:
        with pytest.raises(requests.ReadTimeout):
            client.get_mod("test_game", "42")

    assert requests_seen == [(MOD_ENDPOINT, "test-key")] * 4
    assert backoff.call_count == 3
