"""Unit tests for Nexus Mods OAuth 2.0 PKCE authentication and account integration."""

import errno
import hashlib
import json
import logging
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from keyring.errors import NoKeyringError, PasswordDeleteError

from dunamodmanager.core.api import auth as auth_module
from dunamodmanager.core.api.auth import (
    _get_dev_keyring_file,
    clear_cached_credentials,
    clear_oauth_tokens,
    delete_api_key,
    delete_github_token,
    derive_credential_scope,
    get_api_key,
    get_github_token,
    get_oauth_tokens,
    has_valid_credentials,
    set_api_key,
    set_github_token,
    set_oauth_tokens,
    store_refreshed_oauth_tokens,
)
from dunamodmanager.core.api.oauth import (
    OAUTH_TOKEN_URL,
    NexusOAuthService,
    OAuthAuthenticationError,
    OAuthNotConfiguredError,
    generate_code_challenge,
    generate_code_verifier,
)
from dunamodmanager.core.api.transport import TransportHandler
from dunamodmanager.core.constants import USER_AGENT
from dunamodmanager.core.constants.network import (
    DEFAULT_CONNECT_TIMEOUT_SEC,
    DEFAULT_READ_TIMEOUT_SEC,
)
from dunamodmanager.core.downloader import DownloadManager


def test_pkce_verifier_and_challenge_generation() -> None:
    """PKCE verifier is URL-safe and challenge produces unpadded base64url SHA256."""
    verifier = generate_code_verifier(64)
    assert len(verifier) == 64
    assert "=" not in verifier

    challenge = generate_code_challenge(verifier)
    assert len(challenge) > 0
    assert "=" not in challenge


def test_oauth_service_unconfigured_error() -> None:
    """Attempting login without a configured client ID raises OAuthNotConfiguredError."""
    service = NexusOAuthService(client_id="")
    assert not service.is_configured

    with pytest.raises(OAuthNotConfiguredError):
        service.login(open_browser_fn=lambda _url: None)


def test_oauth_service_build_authorize_url() -> None:
    """Authorize URL correctly encodes PKCE parameters and client ID."""
    service = NexusOAuthService(client_id="dunamodmanager_app")
    assert service.is_configured

    url = service.build_authorize_url(
        code_challenge="xyzChallenge",
        state="state123",
        redirect_uri="http://127.0.0.1:28635/callback",
    )
    assert "https://users.nexusmods.com/oauth/authorize" in url
    assert "client_id=dunamodmanager_app" in url
    assert "code_challenge=xyzChallenge" in url
    assert "code_challenge_method=S256" in url
    assert "state=state123" in url


def test_oauth_service_exchange_code_success() -> None:
    """Exchange authorization code returns tokens dict."""
    service = NexusOAuthService(client_id="dunamodmanager_app")
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "access_token": "mock_access_token",
        "refresh_token": "mock_refresh_token",
        "expires_in": 3600,
        "token_type": "Bearer",
    }

    with patch("requests.post", return_value=mock_response) as mock_post:
        tokens = service.exchange_code_for_tokens(
            code="test_code",
            verifier="test_verifier",
            redirect_uri="http://127.0.0.1:28635/callback",
        )
        assert tokens["access_token"] == "mock_access_token"
        assert tokens["refresh_token"] == "mock_refresh_token"
        assert tokens["expires_in"] == 3600
        mock_post.assert_called_once_with(
            OAUTH_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": "dunamodmanager_app",
                "redirect_uri": "http://127.0.0.1:28635/callback",
                "code": "test_code",
                "code_verifier": "test_verifier",
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            },
            timeout=(DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC),
            allow_redirects=False,
        )


def test_oauth_service_exchange_code_failure() -> None:
    """Exchange authorization code failure raises OAuthAuthenticationError."""
    service = NexusOAuthService(client_id="dunamodmanager_app")
    mock_response = MagicMock()
    mock_response.status_code = 400
    mock_response.text = "invalid_grant"

    with patch("requests.post", return_value=mock_response) as mock_post:
        with pytest.raises(OAuthAuthenticationError):
            service.exchange_code_for_tokens(
                code="bad_code",
                verifier="verifier",
                redirect_uri="http://127.0.0.1:28635/callback",
            )
        mock_post.assert_called_once_with(
            OAUTH_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "client_id": "dunamodmanager_app",
                "redirect_uri": "http://127.0.0.1:28635/callback",
                "code": "bad_code",
                "code_verifier": "verifier",
            },
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": USER_AGENT,
            },
            timeout=(DEFAULT_CONNECT_TIMEOUT_SEC, DEFAULT_READ_TIMEOUT_SEC),
            allow_redirects=False,
        )


@pytest.fixture
def os_keyring(monkeypatch):
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "0")
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    clear_cached_credentials()
    try:
        yield
    finally:
        clear_cached_credentials()


@pytest.mark.usefixtures("os_keyring")
def test_oauth_keyring_storage() -> None:
    """Test storing, retrieving, and clearing OAuth tokens in keyring."""
    fake_keyring: dict[tuple[str, str], str] = {}

    def mock_get(service: str, username: str) -> str | None:
        return fake_keyring.get((service, username))

    def mock_set(service: str, username: str, password: str) -> None:
        fake_keyring[(service, username)] = password

    def mock_del(service: str, username: str) -> None:
        fake_keyring.pop((service, username), None)

    with (
        patch("keyring.get_password", side_effect=mock_get) as read,
        patch("keyring.set_password", side_effect=mock_set) as write,
        patch("keyring.delete_password", side_effect=mock_del) as delete,
    ):
        assert get_oauth_tokens() is None
        assert not has_valid_credentials()

        set_oauth_tokens("access_123", "refresh_456")
        assert set(fake_keyring.values()) >= {"access_123", "refresh_456"}
        tokens = get_oauth_tokens()
        assert tokens is not None
        assert tokens["access_token"] == "access_123"
        assert tokens["refresh_token"] == "refresh_456"
        assert has_valid_credentials()

        clear_oauth_tokens()
        assert not fake_keyring
        assert get_oauth_tokens() is None
        assert not has_valid_credentials()

        set_api_key("api_key_789")
        assert list(fake_keyring.values()) == ["api_key_789"]
        assert get_api_key() == "api_key_789"
        assert has_valid_credentials()

        delete_api_key()
        assert not fake_keyring
        assert get_api_key() is None
        assert not has_valid_credentials()
        read.assert_called()
        write.assert_called()
        delete.assert_called()


def test_transport_bearer_token_precedence() -> None:
    """TransportHandler prioritizes OAuth Bearer token over API key."""
    handler = TransportHandler()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"X-RL-Daily-Limit": "10000", "X-RL-Hourly-Limit": "100"}
    mock_resp.content = b'{"status": "ok"}'

    with (
        patch(
            "dunamodmanager.core.api.get_oauth_tokens",
            return_value={"access_token": "token_abc"},
        ),
        patch("dunamodmanager.core.api.get_api_key", return_value="key_xyz"),
        patch.object(handler.session, "request", return_value=mock_resp) as mock_req,
    ):
        handler._request_with_backoff("GET", "/test/path")
        call_kwargs = mock_req.call_args[1]
        assert call_kwargs["headers"].get("Authorization") == "Bearer token_abc"
        assert "apikey" not in call_kwargs["headers"]


def test_transport_api_key_fallback() -> None:
    """TransportHandler uses API key when OAuth token is absent."""
    handler = TransportHandler()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"X-RL-Daily-Limit": "10000", "X-RL-Hourly-Limit": "100"}
    mock_resp.content = b'{"status": "ok"}'

    with (
        patch("dunamodmanager.core.api.get_oauth_tokens", return_value=None),
        patch("dunamodmanager.core.api.get_api_key", return_value="key_xyz"),
        patch.object(handler.session, "request", return_value=mock_resp) as mock_req,
    ):
        handler._request_with_backoff("GET", "/test/path")
        call_kwargs = mock_req.call_args[1]
        assert call_kwargs["headers"].get("apikey") == "key_xyz"
        assert "Authorization" not in call_kwargs["headers"]


@pytest.mark.parametrize(
    ("json_result", "match"),
    [
        (ValueError("Expecting value"), "not valid JSON"),
        (["not-a-dict"], "access token"),
        ({"access_token": "   "}, "access token"),
        ({"access_token": "tok", "refresh_token": 123}, "refresh token"),
        ({"access_token": "tok", "expires_in": "not-an-int"}, "expiration"),
        ({"access_token": "tok", "expires_in": 0}, "expiration"),
        ({"access_token": "tok", "expires_in": -10}, "expiration"),
    ],
)
def test_request_tokens_rejects_malformed_200_payloads(json_result: object, match: str) -> None:
    """HTTP 200 responses with bad JSON or invalid token fields raise OAuthAuthenticationError."""
    from dunamodmanager.core.api.oauth import NexusOAuthService, OAuthAuthenticationError

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    if isinstance(json_result, Exception):
        mock_resp.json.side_effect = json_result
    else:
        mock_resp.json.return_value = json_result

    with (
        patch("dunamodmanager.core.api.oauth.requests.post", return_value=mock_resp),
        pytest.raises(OAuthAuthenticationError, match=match),
    ):
        NexusOAuthService._request_tokens({"grant_type": "authorization_code"}, read_timeout=5.0)


def test_transport_validate_user_fields() -> None:
    """TransportHandler.validate_user returns parsed profile and membership fields."""
    handler = TransportHandler()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"X-RL-Daily-Limit": "20000", "X-RL-Hourly-Limit": "500"}
    mock_resp.json.return_value = {
        "user_id": 12345,
        "name": "TestUser",
        "is_premium": True,
        "is_supporter": True,
        "email": "user@example.com",
        "profile_url": "https://nexusmods.com/users/12345",
    }
    mock_resp.content = b"{}"

    with (
        patch("dunamodmanager.core.api.get_oauth_tokens", return_value=None),
        patch("dunamodmanager.core.api.get_api_key", return_value="key_xyz"),
        patch.object(handler.session, "request", return_value=mock_resp),
    ):
        profile = handler.validate_user()
        assert profile["user_id"] == 12345
        assert profile["name"] == "TestUser"
        assert profile["is_premium"] is True
        assert profile["is_supporter"] is True
        assert profile["email"] == "user@example.com"
        assert profile["daily_limit"] == 20000


def test_downloader_premium_job_flag(monkeypatch) -> None:
    """DownloadManager properly sets is_premium flag on queued DownloadJob."""
    monkeypatch.setattr(DownloadManager, "_process_queue", lambda _: None)
    dm = DownloadManager()
    job = dm.queue_download(
        game_domain="test_game",
        mod_uid="00000000-0000-4000-8000-000000000100",
        file_id="200",
        url="https://example.com/mod.zip",
        title="Test Mod",
        is_premium=True,
    )
    assert job.is_premium is True

    standard_job = dm.queue_download(
        game_domain="test_game",
        mod_uid="00000000-0000-4000-8000-000000000101",
        file_id="201",
        url="https://example.com/mod2.zip",
        title="Test Mod 2",
    )
    assert standard_job.is_premium is False
    dm.shutdown()


@pytest.mark.usefixtures("os_keyring")
@pytest.mark.parametrize("error", [RuntimeError, NoKeyringError])
@pytest.mark.parametrize("read", [get_api_key, get_github_token, get_oauth_tokens])
def test_keyring_lookup_handles_backend_failure(read, error) -> None:
    with patch("keyring.get_password", side_effect=error("backend unavailable")) as lookup:
        assert read() is None
    lookup.assert_called_once()


@pytest.mark.usefixtures("os_keyring")
@pytest.mark.parametrize("error", [RuntimeError, NoKeyringError])
@pytest.mark.parametrize("write", [set_api_key, set_github_token, set_oauth_tokens])
def test_keyring_write_reports_backend_failure(write, error) -> None:
    with (
        patch("keyring.get_password", return_value=None),
        patch("keyring.set_password", side_effect=error("backend unavailable")) as store,
        pytest.raises(error),
    ):
        write("new-secret")
    store.assert_called_once()


@pytest.mark.usefixtures("os_keyring")
@pytest.mark.parametrize(
    ("delete", "attempts"),
    [(delete_api_key, 1), (delete_github_token, 1), (clear_oauth_tokens, 3)],
)
def test_keyring_delete_ignores_missing_entry(delete, attempts) -> None:
    with patch("keyring.delete_password", side_effect=PasswordDeleteError("missing")) as remove:
        delete()
    assert remove.call_count == attempts


@pytest.mark.usefixtures("os_keyring")
@pytest.mark.parametrize("error", [RuntimeError, NoKeyringError])
@pytest.mark.parametrize(
    ("delete", "attempts"),
    [(delete_api_key, 1), (delete_github_token, 1), (clear_oauth_tokens, 3)],
)
def test_keyring_delete_propagates_backend_failure(delete, attempts, error) -> None:
    with (
        patch("keyring.delete_password", side_effect=error("KeyringLocked")) as remove,
        pytest.raises(error, match="KeyringLocked"),
    ):
        delete()
    assert remove.call_count == attempts


def test_dev_keyring_lock_rejects_symlink_and_fifo(tmp_path: Path, monkeypatch) -> None:
    xdg_config = tmp_path / "config"
    app_dir = xdg_config / "dunamodmanager"
    app_dir.mkdir(parents=True)
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))

    victim = tmp_path / "victim.txt"
    victim.write_text("do not touch")
    victim.chmod(0o644)
    lock_file = app_dir / ".dev_keyring.json.lock"
    lock_file.symlink_to(victim)

    with pytest.raises(OSError) as exc_info:
        set_api_key("MY_DEV_KEY")
    assert exc_info.value.errno == errno.ELOOP
    assert (victim.stat().st_mode & 0o777) == 0o644
    assert not (app_dir / ".dev_keyring.json").exists()

    lock_file.unlink()
    os.mkfifo(lock_file)
    with pytest.raises(OSError) as fifo_exc:
        set_api_key("MY_DEV_KEY")
    assert fifo_exc.value.errno == errno.EINVAL
    assert not (app_dir / ".dev_keyring.json").exists()


@pytest.mark.usefixtures("os_keyring")
def test_store_refreshed_oauth_tokens_bypasses_stale_cache() -> None:
    from dunamodmanager.core.api.auth import _KEYRING_OAUTH_METADATA
    from dunamodmanager.core.api.constants import (
        KEYRING_OAUTH_ACCESS_TOKEN,
        KEYRING_OAUTH_REFRESH_TOKEN,
        KEYRING_SERVICE,
    )

    backing_store: dict[tuple[str, str], str] = {
        (KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN): "tok_v1",
        (KEYRING_SERVICE, KEYRING_OAUTH_REFRESH_TOKEN): "ref_v1",
        (KEYRING_SERVICE, _KEYRING_OAUTH_METADATA): json.dumps(
            {"expires_at": 1000, "client_id": "cid"}
        ),
    }

    with (
        patch("keyring.get_password", side_effect=lambda s, u: backing_store.get((s, u))),
        patch(
            "keyring.set_password",
            side_effect=lambda s, u, p: backing_store.__setitem__((s, u), p),
        ),
        patch("keyring.delete_password", side_effect=lambda s, u: backing_store.pop((s, u), None)),
    ):
        # Populate Process A's credential cache with v1
        previous = get_oauth_tokens()
        assert previous is not None and previous["access_token"] == "tok_v1"

        # Simulate Process B rotating credentials directly in the OS keyring
        backing_store[(KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN)] = "tok_v2_other_proc"
        backing_store[(KEYRING_SERVICE, KEYRING_OAUTH_REFRESH_TOKEN)] = "ref_v2_other_proc"
        backing_store[(KEYRING_SERVICE, _KEYRING_OAUTH_METADATA)] = json.dumps(
            {"expires_at": 2000, "client_id": "cid"}
        )

        # Process A attempts compare-and-swap with its stale refresh result
        result = store_refreshed_oauth_tokens(
            previous,
            {
                "access_token": "tok_v1_stale_a",
                "refresh_token": "ref_v1_stale_a",
                "expires_at": 1500,
            },
            "cid",
        )
        assert result is not None
        assert result["access_token"] == "tok_v2_other_proc"
        assert backing_store[(KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN)] == "tok_v2_other_proc"
        assert backing_store[(KEYRING_SERVICE, KEYRING_OAUTH_REFRESH_TOKEN)] == "ref_v2_other_proc"


def test_store_refreshed_oauth_tokens_dev_keyring_cas(tmp_path: Path, monkeypatch) -> None:
    xdg_config = tmp_path / "config"
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_config))
    set_oauth_tokens("tok_v1", "ref_v1", expires_at=1000, client_id="cid")
    previous = get_oauth_tokens()
    assert previous is not None

    # Simulate another process updating .dev_keyring.json before this CAS acquires the lock
    keyring_file = _get_dev_keyring_file()
    set_oauth_tokens("tok_v2_other_proc", "ref_v2_other_proc", expires_at=2000, client_id="cid")
    before_bytes = keyring_file.read_bytes()

    result = store_refreshed_oauth_tokens(
        previous,
        {"access_token": "tok_v1_stale", "refresh_token": "ref_v1_stale", "expires_at": 1500},
        "cid",
    )
    assert result is not None and result["access_token"] == "tok_v2_other_proc"
    assert keyring_file.read_bytes() == before_bytes

    # When current matches previous, CAS updates the file atomically
    updated = store_refreshed_oauth_tokens(
        result,
        {"access_token": "tok_v3_fresh", "refresh_token": "ref_v3_fresh", "expires_at": 3000},
        "cid",
    )
    assert updated is not None and updated["access_token"] == "tok_v3_fresh"
    persisted = json.loads(keyring_file.read_text(encoding="utf-8"))
    assert persisted["oauth_access_token"] == "tok_v3_fresh"
    assert persisted["oauth_refresh_token"] == "ref_v3_fresh"


@pytest.mark.parametrize("raw_xdg", ["", "relative/config"])
def test_dev_keyring_file_ignores_empty_or_relative_xdg_config_home(
    tmp_path: Path, monkeypatch, raw_xdg: str
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("XDG_CONFIG_HOME", raw_xdg)

    target = _get_dev_keyring_file()
    assert target == fake_home / ".config" / "dunamodmanager" / ".dev_keyring.json"
    assert target.is_absolute()


def test_derive_credential_scope_isolates_credentials_and_clears_memoized_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_a = "sample-credential-alpha-é"
    secret_b = "sample-credential-beta"
    real_scrypt = hashlib.scrypt
    scrypt_calls: list[dict[str, object]] = []

    def _spy_scrypt(password: bytes, *, salt: bytes, n: int, r: int, p: int, dklen: int) -> bytes:
        scrypt_calls.append({"salt": salt, "n": n, "r": r, "p": p, "dklen": dklen})
        return real_scrypt(password, salt=salt, n=n, r=r, p=p, dklen=dklen)

    monkeypatch.setattr(auth_module.hashlib, "scrypt", _spy_scrypt)
    try:
        clear_cached_credentials()
        assert derive_credential_scope("test_ns", None) == "test_ns:anonymous"
        assert derive_credential_scope("test_ns", "") == "test_ns:anonymous"
        assert not scrypt_calls

        scope_a1 = derive_credential_scope("test_ns", secret_a)
        scope_a2 = derive_credential_scope("test_ns", secret_a)
        assert len(scrypt_calls) == 1
        assert scrypt_calls[0]["n"] == auth_module._SCOPE_KDF_N
        assert scrypt_calls[0]["r"] == auth_module._SCOPE_KDF_R
        assert scrypt_calls[0]["p"] == auth_module._SCOPE_KDF_P
        assert scrypt_calls[0]["dklen"] == auth_module._SCOPE_DKLEN

        scope_b = derive_credential_scope("test_ns", secret_b)
        scope_other_ns = derive_credential_scope("other_ns", secret_a)
        scope_salt_1 = derive_credential_scope("test_ns", secret_a, salt=b"explicit-salt-1")
        scope_salt_2 = derive_credential_scope("test_ns", secret_a, salt=b"explicit-salt-2")

        assert scope_a1 == scope_a2
        assert scope_a1 != scope_b
        assert scope_a1 != scope_other_ns
        assert scope_salt_1 != scope_salt_2
        assert scope_a1 != scope_salt_1
        assert secret_a not in scope_a1
        assert len(scope_a1.split(":", 1)[1]) == 64

        clear_cached_credentials()
        assert not auth_module._scope_cache
        assert derive_credential_scope("test_ns", secret_a) == scope_a1
        assert len(scrypt_calls) == 6
    finally:
        clear_cached_credentials()


def test_derive_credential_scope_does_not_cache_secret_invalidated_mid_derivation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_cached_credentials()
    real_scrypt = hashlib.scrypt

    def _scrypt_with_concurrent_clear(*args, **kwargs):
        digest = real_scrypt(*args, **kwargs)
        clear_cached_credentials()
        return digest

    monkeypatch.setattr(auth_module.hashlib, "scrypt", _scrypt_with_concurrent_clear)
    scope = derive_credential_scope("race_ns", "revoked-secret")
    assert scope.startswith("race_ns:")
    assert not auth_module._scope_cache


@pytest.mark.usefixtures("os_keyring")
def test_set_oauth_tokens_rollback_error_log_uses_non_sensitive_entry_label(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from dunamodmanager.core.api.auth import _KEYRING_OAUTH_METADATA
    from dunamodmanager.core.api.constants import (
        KEYRING_OAUTH_ACCESS_TOKEN,
        KEYRING_OAUTH_REFRESH_TOKEN,
        KEYRING_SERVICE,
    )

    caplog.set_level(logging.ERROR, logger="dunamodmanager.core.api.auth")
    rollback_secret = "rollback-backend-secret-detail"
    backing_store: dict[tuple[str, str], str] = {
        (KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN): "old_access",
        (KEYRING_SERVICE, _KEYRING_OAUTH_METADATA): "old_meta",
        (KEYRING_SERVICE, KEYRING_OAUTH_REFRESH_TOKEN): "old_refresh",
    }
    rollback_raised = False

    def _flaky_set(service: str, username: str, value: str) -> None:
        nonlocal rollback_raised
        if username == KEYRING_OAUTH_ACCESS_TOKEN and value == "new_access":
            backing_store[(service, username)] = value
            return
        if username == _KEYRING_OAUTH_METADATA:
            raise RuntimeError("write failed")
        if username == KEYRING_OAUTH_ACCESS_TOKEN and value == "old_access":
            rollback_raised = True
            raise RuntimeError(rollback_secret)
        raise AssertionError(f"Unexpected set_password call for {username!r}")

    with (
        patch("keyring.get_password", side_effect=lambda s, u: backing_store.get((s, u))),
        patch("keyring.set_password", side_effect=_flaky_set),
    ):
        with pytest.raises(RuntimeError, match="write failed"):
            set_oauth_tokens("new_access", "new_refresh")

    assert rollback_raised is True
    assert len(caplog.records) == 1
    message = caplog.records[0].getMessage()
    assert "access" in message
    assert "RuntimeError" in message
    assert KEYRING_OAUTH_ACCESS_TOKEN not in message
    assert KEYRING_OAUTH_REFRESH_TOKEN not in message
    assert _KEYRING_OAUTH_METADATA not in message
    assert rollback_secret not in message


@pytest.mark.usefixtures("os_keyring")
def test_set_oauth_tokens_rollback_restores_previous_entries_and_deletes_new_ones() -> None:
    from dunamodmanager.core.api.auth import _KEYRING_OAUTH_METADATA
    from dunamodmanager.core.api.constants import (
        KEYRING_OAUTH_ACCESS_TOKEN,
        KEYRING_OAUTH_REFRESH_TOKEN,
        KEYRING_SERVICE,
    )

    backing_store: dict[tuple[str, str], str] = {
        (KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN): "old_access",
    }

    def _set_password(service: str, username: str, value: str) -> None:
        if username == KEYRING_OAUTH_REFRESH_TOKEN:
            raise RuntimeError("refresh write failed")
        backing_store[(service, username)] = value

    with (
        patch("keyring.get_password", side_effect=lambda s, u: backing_store.get((s, u))),
        patch("keyring.set_password", side_effect=_set_password),
        patch("keyring.delete_password", side_effect=lambda s, u: backing_store.pop((s, u), None)),
    ):
        assert get_oauth_tokens() == {"access_token": "old_access", "refresh_token": ""}
        with pytest.raises(RuntimeError, match="refresh write failed"):
            set_oauth_tokens("new_access", "new_refresh", expires_at=2000, client_id="cid")
        assert get_oauth_tokens() == {"access_token": "old_access", "refresh_token": ""}

    assert backing_store == {(KEYRING_SERVICE, KEYRING_OAUTH_ACCESS_TOKEN): "old_access"}
    assert (KEYRING_SERVICE, _KEYRING_OAUTH_METADATA) not in backing_store
    assert (KEYRING_SERVICE, KEYRING_OAUTH_REFRESH_TOKEN) not in backing_store


@pytest.mark.usefixtures("os_keyring")
def test_keyring_error_debug_logs_omit_raw_backend_messages(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG, logger="dunamodmanager.core.api.auth")
    secret_marker = "unexpected-backend-secret-value"

    with patch("keyring.get_password", side_effect=RuntimeError(secret_marker)):
        assert get_api_key() is None
        assert get_github_token() is None
        assert get_oauth_tokens() is None

    with patch("keyring.delete_password", side_effect=PasswordDeleteError(secret_marker)):
        delete_api_key()
        delete_github_token()

    with patch("keyring.get_password", side_effect=["tok", "ref", "{not-json-" + secret_marker]):
        tokens = get_oauth_tokens()
        assert tokens == {"access_token": "tok", "refresh_token": "ref"}

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in messages
    assert "PasswordDeleteError" in messages
    assert "JSONDecodeError" in messages
    assert secret_marker not in messages


@pytest.mark.usefixtures("os_keyring")
def test_clear_oauth_tokens_debug_logs_omit_keyring_slot_names_and_backend_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from dunamodmanager.core.api.constants import (
        KEYRING_OAUTH_ACCESS_TOKEN,
        KEYRING_OAUTH_REFRESH_TOKEN,
    )

    caplog.set_level(logging.DEBUG, logger="dunamodmanager.core.api.auth")
    secret_marker = "unexpected-backend-secret-value"

    with patch(
        "keyring.delete_password",
        side_effect=[
            PasswordDeleteError(secret_marker),
            RuntimeError(secret_marker),
            PasswordDeleteError(secret_marker),
        ],
    ):
        with pytest.raises(RuntimeError):
            clear_oauth_tokens()

    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "access" in messages
    assert "refresh" in messages
    assert "metadata" in messages
    assert "PasswordDeleteError" in messages
    assert "RuntimeError" in messages
    assert KEYRING_OAUTH_ACCESS_TOKEN not in messages
    assert KEYRING_OAUTH_REFRESH_TOKEN not in messages
    assert secret_marker not in messages
