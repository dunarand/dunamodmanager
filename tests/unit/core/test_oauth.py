"""Unit tests for Nexus Mods OAuth 2.0 PKCE authentication and account integration."""

from unittest.mock import MagicMock, patch

import pytest
from keyring.errors import NoKeyringError

from dunamodmanager.core.api.auth import (
    clear_cached_credentials,
    clear_oauth_tokens,
    delete_api_key,
    delete_github_token,
    get_api_key,
    get_github_token,
    get_oauth_tokens,
    has_valid_credentials,
    set_api_key,
    set_github_token,
    set_oauth_tokens,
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
@pytest.mark.parametrize("error", [RuntimeError, NoKeyringError])
@pytest.mark.parametrize(
    ("delete", "attempts"),
    [(delete_api_key, 1), (delete_github_token, 1), (clear_oauth_tokens, 3)],
)
def test_keyring_delete_handles_backend_failure(delete, attempts, error) -> None:
    with patch("keyring.delete_password", side_effect=error("backend unavailable")) as remove:
        delete()
    assert remove.call_count == attempts
