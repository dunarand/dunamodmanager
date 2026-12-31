"""Fault injection at the Nexus transport, credential, and requirement boundaries."""

import json
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api import auth, oauth
from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.constants import V2_GRAPHQL_URL
from dunamodmanager.core.api.transport import RateLimitError, TransportHandler
from dunamodmanager.core.config import config
from dunamodmanager.core.constants.app import APP_VERSION
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
)
from dunamodmanager.core.downloader import DownloadJob
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
from dunamodmanager.core.services.nxm_service import NxmService
from tests.integration.identity_helpers import local_mod_identity
from tests.nexus_payloads import nexus_file as mod_file
from tests.nexus_payloads import nexus_metadata as mod_metadata


def response(status, payload=None, headers=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(payload).encode()
    result._content_consumed = True
    result.headers.update(headers or {})
    return result


@pytest.mark.parametrize("use_oauth", [False, True])
@pytest.mark.parametrize("status", [200, 403])
def test_nexus_requests_identify_application_with_either_credential(monkeypatch, use_oauth, status):
    monkeypatch.setattr(
        "dunamodmanager.core.api.endpoints.mods.V1_BASE_URL", "https://127.0.0.1/v1"
    )
    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: "inert-api-key")
    monkeypatch.setattr(
        "dunamodmanager.core.api.get_oauth_tokens",
        lambda: {"access_token": "inert-access-token"} if use_oauth else None,
    )

    def send(request, **_kwargs):
        result = response(status, mod_metadata())
        result.request = request
        result.url = request.url
        return result

    adapter = Mock(side_effect=send)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", adapter)
    with NexusAPIClient() as client:
        if status == 403:
            with pytest.raises(requests.HTTPError):
                client.get_mod("test_game", "123")
        else:
            assert client.get_mod("test_game", "123")["name"] == "Test Mod"

    adapter.assert_called_once()
    sent_request = adapter.call_args.args[0]
    assert sent_request.headers["Application-Name"] == "dunamodmanager"
    assert sent_request.headers["Application-Version"] == APP_VERSION
    if use_oauth:
        assert sent_request.headers["Authorization"] == "Bearer inert-access-token"
        assert "apikey" not in sent_request.headers
    else:
        assert sent_request.headers["apikey"] == "inert-api-key"


@pytest.fixture
def redirecting_adapter(monkeypatch):
    def send(request, **_kwargs):
        result = response(307, headers={"Location": "https://other-origin.invalid/"})
        result.request = request
        result.url = request.url
        return result

    adapter = Mock(side_effect=send)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", adapter)
    return adapter


def test_nexus_api_rejects_redirect_before_sending_key_to_another_origin(
    monkeypatch, redirecting_adapter
):
    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: "inert-api-key")
    monkeypatch.setattr("dunamodmanager.core.api.get_oauth_tokens", lambda: None)
    base_url = "https://127.0.0.1"

    with NexusAPIClient() as client, pytest.raises(requests.HTTPError, match="redirect.*307"):
        client._request_with_backoff("GET", "/example", base_url=base_url, allow_redirects=True)

    redirecting_adapter.assert_called_once()
    request = redirecting_adapter.call_args.args[0]
    assert request.url == f"{base_url}/example"
    assert request.headers["apikey"] == "inert-api-key"


@pytest.mark.parametrize("grant", ["authorization_code", "refresh_token"])
def test_oauth_rejects_redirect_without_replaying_token_request(
    grant, redirecting_adapter, monkeypatch
):
    monkeypatch.setattr(oauth, "OAUTH_TOKEN_URL", "https://127.0.0.1/token")
    service = oauth.NexusOAuthService(client_id="inert-client")
    with pytest.raises(oauth.OAuthAuthenticationError, match="HTTP 307"):
        if grant == "authorization_code":
            service.exchange_code_for_tokens(
                "inert-code", "inert-verifier", "http://127.0.0.1:28635/callback"
            )
        else:
            service.refresh_access_token("inert-refresh-token")

    redirecting_adapter.assert_called_once()
    request = redirecting_adapter.call_args.args[0]
    assert request.url == oauth.OAUTH_TOKEN_URL
    assert request.method == "POST"
    assert f"grant_type={grant}" in request.body
    if grant == "authorization_code":
        assert "code_verifier=inert-verifier" in request.body
    else:
        assert "refresh_token=inert-refresh-token" in request.body


@pytest.fixture
def keyring_store(monkeypatch):
    store = {}

    def set_password(_service, name, value):
        store[name] = value

    def delete_password(_service, name):
        store.pop(name, None)

    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "0")
    monkeypatch.setattr(auth.keyring, "get_password", lambda _service, name: store.get(name))
    monkeypatch.setattr(auth.keyring, "set_password", set_password)
    monkeypatch.setattr(auth.keyring, "delete_password", delete_password)
    return store


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (response(429), RateLimitError),
        (response(503), requests.HTTPError),
        (requests.ConnectionError("offline"), requests.ConnectionError),
    ],
)
def test_write_request_is_never_retried(monkeypatch, keyring_store, failure, expected):
    auth.set_api_key("test-api-key")
    send = Mock(side_effect=[failure])
    delay = Mock()
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", delay)
    with NexusAPIClient() as client:
        monkeypatch.setattr(client.session, "request", send)
        with pytest.raises(expected):
            client._request_with_backoff("POST", "/example")
    send.assert_called_once()
    delay.assert_not_called()


@pytest.mark.parametrize(
    ("method", "base_url", "status", "retry_after", "expected_delay"),
    [
        ("GET", None, 429, "3", 3.0),
        ("HEAD", None, 503, formatdate(1_700_000_010, usegmt=True), 10.0),
        ("POST", V2_GRAPHQL_URL, 502, "0", 0.5),
        ("GET", None, 504, formatdate(1_699_999_980, usegmt=True), 0.5),
    ],
)
def test_read_requests_retry_with_bounded_delays(
    monkeypatch, keyring_store, method, base_url, status, retry_after, expected_delay
):
    auth.set_api_key("test-api-key")
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.time", lambda: 1_700_000_000)
    clock = [100.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: clock[0])
    delay = Mock(side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", delay)
    ok = response(200)
    send = Mock(side_effect=[response(status, headers={"Retry-After": retry_after}), ok])
    with NexusAPIClient() as client:
        monkeypatch.setattr(client.session, "request", send)
        options = {}
        if base_url is not None:
            options = {
                "base_url": base_url,
                "read_only_graphql": True,
                "json": {"query": "query { example }"},
            }
        assert client._request_with_backoff(method, "/example", **options) is ok
    assert send.call_count == 2
    assert send.call_args.kwargs["timeout"] == (
        DEFAULT_CONNECT_TIMEOUT_SEC,
        DEFAULT_READ_TIMEOUT_SEC,
    )
    delay.assert_called_once_with(expected_delay)


def test_graphql_mutation_is_never_retried(monkeypatch, keyring_store):
    auth.set_api_key("test-api-key")
    send = Mock(return_value=response(503))
    with NexusAPIClient() as client:
        monkeypatch.setattr(client.session, "request", send)
        with pytest.raises(requests.HTTPError):
            client._request_with_backoff(
                "POST", "", base_url=V2_GRAPHQL_URL, json={"query": "mutation { example }"}
            )
    send.assert_called_once()


def test_nxm_resumes_file_resolution_after_quota_reset(monkeypatch, keyring_store, isolated_db):
    auth.set_api_key("test-api-key")
    now = 1_700_000_000
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.time", lambda: now)
    headers = {
        "X-RL-Hourly-Remaining": "0",
        "X-RL-Hourly-Reset": datetime.fromtimestamp(now + 10, timezone.utc).isoformat(),
        "X-RL-Daily-Remaining": "0",
        "X-RL-Daily-Reset": formatdate(now + 20, usegmt=True),
    }
    with NexusAPIClient() as client:
        monkeypatch.setattr(
            client.session, "request", Mock(return_value=response(200, headers=headers))
        )
        client._request_with_backoff("GET", "/example")
        get_files = Mock(return_value={"files": [], "file_updates": []})
        monkeypatch.setattr(client, "get_mod_files", get_files)
        monkeypatch.setattr(client, "log_api_limits", Mock())
        notify = Mock()
        with closing(NxmService(isolated_db, api=client)) as nxm:
            url = "nxm://test_game/mods/100/files/300"
            for advance in (0,):
                now += advance
                nxm.handle_nxm_url(url, on_error=notify)
                notify.assert_called_with("API rate limit exceeded.")
            get_files.assert_not_called()

            now += 20
            nxm.handle_nxm_url(url, on_error=notify)
            get_files.assert_called_once_with("test_game", "100")
            assert "Could not find a file matching 300" in notify.call_args.args[0]


def test_nxm_close_drains_requirements_and_ignores_late_download_callbacks(
    monkeypatch, isolated_db
):
    monkeypatch.setattr(config, "auto_fetch_requirements_on_download", True)
    api = SimpleNamespace(
        get_mod_files=lambda *_: {
            "files": [mod_file(file_id=3, file_name="mod.zip")],
            "file_updates": [],
        },
        get_mod=lambda *_: mod_metadata(),
        get_download_link=lambda *_, **__: [{"URI": "https://files.nexus-cdn.com/mod.zip"}],
    )
    queue = Mock()
    fetch = Mock()
    on_complete = Mock()
    service = NxmService(isolated_db, api=api, downloader=queue, fetch_requirements_fn=fetch)

    try:
        service.handle_nxm_url("nxm://test_game/mods/100/files/3", on_complete=on_complete)
        _, mod_uid, *_ = queue.queue_download.call_args.args
        completed = queue.queue_download.call_args.kwargs["on_complete"]
        job = DownloadJob(
            "test_game",
            mod_uid,
            "3",
            "https://files.nexus-cdn.com/mod.zip",
            file_path=Path("mod.zip"),
            status="Completed",
        )
        completed(job)
    finally:
        service.close()

    fetch.assert_called_once_with("test_game", mod_uid)
    completed(job)
    assert on_complete.call_count == 2
    fetch.assert_called_once_with("test_game", mod_uid)


def test_oauth_login_saves_expiry_and_replaces_previous_account(monkeypatch, keyring_store):
    auth.set_oauth_tokens("old-access", "old-refresh")
    tokens = {"access_token": "new-access", "expires_at": 1_800_000_000.0}
    monkeypatch.setattr(oauth.NexusOAuthService, "login", Mock(return_value=tokens))
    with NexusAPIClient() as client:
        client.login_oauth(lambda _: None, client_id="test-client")
    auth.clear_cached_credentials()
    assert auth.get_oauth_tokens() == {**tokens, "client_id": "test-client", "refresh_token": ""}


@pytest.mark.parametrize("trigger", ["expiry", "unauthorized"])
@pytest.mark.parametrize("failure", [None, "network", "server"])
def test_concurrent_oauth_requests_share_one_refresh(monkeypatch, keyring_store, trigger, failure):
    expires_at = 1.0 if trigger == "expiry" else 4_000_000_000.0
    auth.set_oauth_tokens(
        "old-access", "old-refresh", expires_at=expires_at, client_id="test-client"
    )
    before = auth.get_oauth_tokens()
    started, follower_waiting, release = threading.Event(), threading.Event(), threading.Event()

    class ObservedFuture(Future):
        def result(self, timeout=None):
            follower_waiting.set()
            return super().result(timeout)

    def post(*_args, **kwargs):
        assert kwargs["data"] == {
            "grant_type": "refresh_token",
            "client_id": "test-client",
            "refresh_token": "old-refresh",
        }
        started.set()
        assert release.wait(5)
        if failure == "network":
            raise requests.ConnectionError("offline")
        if failure == "server":
            return response(503)
        return response(200, {"access_token": "new-access", "expires_in": 3600})

    def request(_method, _url, *, headers, **_kwargs):
        if headers["Authorization"] == "Bearer old-access":
            assert trigger == "unauthorized"
            return response(401)
        assert headers["Authorization"] == "Bearer new-access"
        return response(200)

    post_mock = Mock(side_effect=post)
    monkeypatch.setattr(oauth, "Future", ObservedFuture)
    monkeypatch.setattr(oauth.requests, "post", post_mock)
    handlers = [TransportHandler(), TransportHandler()]
    for handler in handlers:
        monkeypatch.setattr(handler.session, "request", request)
    try:
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(handlers[0]._request_with_backoff, "GET", "/one")
            try:
                assert started.wait(5)
                second = workers.submit(handlers[1]._request_with_backoff, "GET", "/two")
                assert follower_waiting.wait(5)
            finally:
                release.set()
            for future in (first, second):
                if failure:
                    expected = (
                        requests.ConnectionError
                        if failure == "network"
                        else oauth.OAuthAuthenticationError
                    )
                    with pytest.raises(expected):
                        future.result(timeout=5)
                else:
                    assert future.result(timeout=5).status_code == 200
    finally:
        for handler in handlers:
            handler.close()

    post_mock.assert_called_once()
    auth.clear_cached_credentials()
    after = auth.get_oauth_tokens()
    if failure:
        assert after == before
    else:
        assert after["access_token"] == "new-access"
        assert after["refresh_token"] == "old-refresh"
        assert after["expires_at"] > oauth.time.time()
        assert after["client_id"] == "test-client"


@pytest.mark.parametrize("refresh_result", ["new-token-still-401", "none", "unchanged"])
def test_transport_401_does_not_loop_refresh_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch, keyring_store, refresh_result: str
) -> None:
    """401 refreshes at most once and fails closed when refresh returns None/unchanged or 401."""
    auth.set_oauth_tokens(
        "old-access", "old-refresh", expires_at=4_000_000_000.0, client_id="test-client"
    )
    refresh_calls: list[dict[str, object]] = []
    request_headers: list[str | None] = []

    def fake_refresh(tokens):
        refresh_calls.append(dict(tokens))
        if refresh_result == "none":
            return None
        if refresh_result == "unchanged":
            return dict(tokens)
        return {**tokens, "access_token": "rotated-access"}

    def fake_request(_method, _url, *, headers, **_kwargs):
        request_headers.append(headers.get("Authorization"))
        return response(401)

    monkeypatch.setattr(
        "dunamodmanager.core.api.transport.refresh_oauth_tokens",
        fake_refresh,
    )
    handler = TransportHandler()
    monkeypatch.setattr(handler.session, "request", fake_request)
    try:
        with pytest.raises(requests.HTTPError):
            handler._request_with_backoff("GET", "/protected")
    finally:
        handler.close()

    assert len(refresh_calls) == 1
    if refresh_result == "new-token-still-401":
        assert request_headers == ["Bearer old-access", "Bearer rotated-access"]
    else:
        assert request_headers == ["Bearer old-access"]


def test_keyring_rolls_back_when_refresh_token_write_fails(monkeypatch, keyring_store):
    auth.set_oauth_tokens("old-access", "old-refresh", expires_at=1.0)
    before = auth.get_oauth_tokens()
    write = auth.keyring.set_password

    def fail_refresh(service, name, value):
        if name == auth.KEYRING_OAUTH_REFRESH_TOKEN:
            raise OSError("backend rejected write")
        write(service, name, value)

    monkeypatch.setattr(auth.keyring, "set_password", fail_refresh)
    with pytest.raises(OSError):
        auth.set_oauth_tokens("new-access", "new-refresh", expires_at=2.0)
    auth.clear_cached_credentials()
    assert auth.get_oauth_tokens() == before


def test_missing_api_key_can_appear_after_first_lookup(keyring_store):
    assert auth.get_api_key() is None
    keyring_store[auth.KEYRING_USERNAME] = "added-by-keyring"
    assert auth.get_api_key() == "added-by-keyring"


@pytest.mark.parametrize("failure", ["permission", "malformed"])
def test_dev_keyring_update_preserves_unreadable_contents(monkeypatch, failure):
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    target = auth._get_dev_keyring_file()
    raw = b'{"github_token": "keep"}' if failure == "permission" else b'{"github_token": '
    target.write_bytes(raw)
    if failure == "permission":
        read_text = type(target).read_text

        def unreadable(path, *args, **kwargs):
            if path == target:
                raise PermissionError("read denied")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(type(target), "read_text", unreadable)
    expected = PermissionError if failure == "permission" else ValueError
    with pytest.raises(expected):
        auth.set_api_key("replacement")
    assert target.read_bytes() == raw


@pytest.mark.parametrize("failure", ["graphql", "http", "network", "v3_http", "partial"])
def test_requirement_fetch_error_preserves_cached_requirements(isolated_db, monkeypatch, failure):
    db = isolated_db
    parent = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    required = local_mod_identity(db, "test_game")
    db.save_mod_requirements("test_game", parent.mod_uid, [{"req_mod_uid": required.mod_uid}])
    with db.get_connection() as conn:
        conn.execute("UPDATE mod_requirements_sync SET synced_timestamp = 1")

    with NexusAPIClient() as client:
        mod = {
            "modId": 100,
            "name": "Test Mod",
            "legacyModRequirementsEnabled": failure != "v3_http",
            "modRequirements": {
                "nexusRequirements": {"totalCount": 0, "nodes": []},
                "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
                "dlcRequirements": [],
            },
        }
        payload = {"data": {"mod": mod}}
        if failure == "graphql":
            payload["errors"] = [{"message": "Try again later"}]
        elif failure == "partial":
            del mod["modRequirements"]["dlcRequirements"]
        if failure == "v3_http":
            request = Mock(side_effect=[response(200, payload), response(503)])
        else:
            request = Mock(return_value=response(503 if failure == "http" else 200, payload))
        if failure == "network":
            request.side_effect = requests.ConnectionError("offline")
        website = Mock(side_effect=AssertionError("Website requested"))
        monkeypatch.setattr(client, "resolve_numeric_game_id", lambda _: "1")
        monkeypatch.setattr(client, "_request_with_backoff", request)
        monkeypatch.setattr(client.session, "get", website)
        sync = RequirementsSyncService(db, client)
        result = sync.fetch_and_store_mod_requirements(
            "test_game", parent.mod_uid, allow_v3_fallback=failure == "v3_http"
        )
        assert result.get("error")
        assert client.is_action_allowed(f"req_fetch:test_game:{parent.mod_uid}")
        website.assert_not_called()
        assert request.call_count == (2 if failure == "v3_http" else 1)

    requirements = db.get_mod_requirements("test_game", parent.mod_uid)
    assert [row["req_mod_uid"] for row in requirements] == [required.mod_uid]
    with db.get_connection() as conn:
        assert conn.execute("SELECT synced_timestamp FROM mod_requirements_sync").fetchone()[0] == 1


def test_quota_reset_accepts_utc_suffix_and_preserves_remaining_on_bad_reset(monkeypatch):
    from dunamodmanager.core.api.transport import TransportHandler

    handler = TransportHandler(session=Mock())
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.time", lambda: 1_700_000_000.0)
    resp = response(
        200,
        headers={
            "X-RL-Hourly-Remaining": " 0 ",
            "X-RL-Hourly-Reset": " 2023-11-14 23:00:00 UTC ",
            "X-RL-Daily-Remaining": "5",
            "X-RL-Daily-Reset": "not-a-timestamp",
        },
    )
    handler._update_quotas(resp)
    assert handler.hourly_remaining == 0
    assert handler.daily_remaining == 5

    monkeypatch.setattr("dunamodmanager.core.api.transport.time.time", lambda: 1_700_006_000.0)
    assert handler.hourly_remaining == -1


def test_oauth_401_refresh_retries_mutating_post_once(monkeypatch):
    from dunamodmanager.core.api.transport import TransportHandler

    session = Mock()
    session.headers = {}
    session.request.side_effect = [response(401), response(200, {"ok": True})]
    handler = TransportHandler(session=session)
    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: None)
    monkeypatch.setattr(
        "dunamodmanager.core.api.get_oauth_tokens",
        lambda: {"access_token": "expired", "refresh_token": "rt"},
    )
    monkeypatch.setattr(
        "dunamodmanager.core.api.transport.refresh_oauth_tokens",
        lambda _tokens: {"access_token": "fresh", "refresh_token": "rt"},
    )

    resp = handler._request_with_backoff("POST", "/endorse")
    assert resp.status_code == 200
    assert session.request.call_count == 2
    assert session.request.call_args_list[1].kwargs["headers"]["Authorization"] == "Bearer fresh"


def test_short_server_cooldown_waits_for_reads_and_fails_writes_or_long_cooldowns(
    monkeypatch, keyring_store
):
    from dunamodmanager.core.api.transport import _credential_scope

    auth.set_api_key("test-api-key")
    clock = [100.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: clock[0])
    sleeps: list[float] = []

    def advance_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", advance_sleep)
    with NexusAPIClient() as client:
        scope = _credential_scope()
        client.transport._short_retry_cooldowns[scope] = 105.0
        ok = response(200)
        monkeypatch.setattr(client.session, "request", Mock(return_value=ok))

        # Mutating POST fails fast even during a short cooldown.
        with pytest.raises(RateLimitError, match="cooldown is still active"):
            client._request_with_backoff("POST", "/endorse")
        assert sleeps == []

        # Read-only GET waits out the short 5s cooldown and succeeds.
        assert client._request_with_backoff("GET", "/example") is ok
        assert sleeps == [5.0]

        # Hard server cooldown fails fast even for read-only GET.
        client.transport._server_cooldowns[scope] = clock[0] + 120.0
        with pytest.raises(RateLimitError, match="cooldown is still active"):
            client._request_with_backoff("GET", "/example")


def test_429_without_retry_after_records_shared_server_cooldown(monkeypatch, keyring_store):
    from dunamodmanager.core.api.transport import _credential_scope

    auth.set_api_key("test-api-key")
    clock = [100.0]
    monkeypatch.setattr("dunamodmanager.core.api.transport.time.monotonic", lambda: clock[0])
    monkeypatch.setattr("dunamodmanager.core.api.transport.random.uniform", lambda _a, _b: 0.5)
    recorded_cooldowns: list[float] = []

    with NexusAPIClient() as client:
        scope = _credential_scope()

        def capture_sleep(seconds: float) -> None:
            recorded_cooldowns.append(
                client.transport._short_retry_cooldowns.get(scope, 0.0) - clock[0]
            )
            clock[0] += seconds

        monkeypatch.setattr("dunamodmanager.core.api.transport.time.sleep", capture_sleep)
        ok = response(200)
        send = Mock(side_effect=[response(429), ok])
        monkeypatch.setattr(client.session, "request", send)

        assert client._request_with_backoff("GET", "/example") is ok
        assert send.call_count == 2
        assert recorded_cooldowns == [1.5]


def test_credential_scope_isolates_auth_modes_without_raw_or_unsalted_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import secrets

    from dunamodmanager.core.api.transport import _scope_for_credentials

    api_key = "example-api-key-123"
    oauth_tokens = {"access_token": "example-access-123", "refresh_token": "example-refresh-123"}
    access_only_tokens = {"access_token": "example-access-only-789"}

    try:
        anon_scope = _scope_for_credentials(None, None)
        key_scope = _scope_for_credentials(None, api_key)
        oauth_scope = _scope_for_credentials(oauth_tokens, api_key)
        same_refresh_scope = _scope_for_credentials(
            {"access_token": "rotated-access-456", "refresh_token": "example-refresh-123"},
            api_key,
        )
        access_only_scope = _scope_for_credentials(access_only_tokens, api_key)

        assert anon_scope == "nexus_api_key:anonymous"
        assert key_scope.startswith("nexus_api_key:")
        assert oauth_scope.startswith("nexus_oauth:")
        assert access_only_scope.startswith("nexus_oauth:")
        assert len(key_scope.split(":", 1)[1]) == 64
        assert len(oauth_scope.split(":", 1)[1]) == 64
        assert key_scope != anon_scope
        assert oauth_scope != key_scope
        assert oauth_scope == same_refresh_scope
        assert access_only_scope != oauth_scope
        assert api_key not in key_scope
        assert "example-refresh-123" not in oauth_scope
        assert "example-access-only-789" not in access_only_scope

        # Rotating the process salt must change derived scopes, proving derivation is salted.
        auth.clear_cached_credentials()
        monkeypatch.setattr(auth, "_PROCESS_SCOPE_SALT", secrets.token_bytes(32))
        assert _scope_for_credentials(None, api_key) != key_scope
        assert _scope_for_credentials(oauth_tokens, api_key) != oauth_scope
        assert _scope_for_credentials(access_only_tokens, api_key) != access_only_scope
    finally:
        auth.clear_cached_credentials()
