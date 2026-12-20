from unittest.mock import MagicMock, patch

import pytest
import requests

from dunamodmanager.core.api import (
    NexusAPIClient,
    RateLimitError,
)
from tests.nexus_payloads import nexus_metadata


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_get_mod_success(mock_get_key: MagicMock, request) -> None:
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_response = MagicMock(spec=requests.Response)
    mock_response.status_code = 200
    mock_response.json.return_value = nexus_metadata()
    mock_response.headers = {
        "X-RL-Daily-Remaining": "9999",
        "X-RL-Hourly-Remaining": "99",
    }

    with patch.object(client.session, "request", return_value=mock_response) as mock_request:
        mod = client.get_mod("test_game", "123")
        assert mod["name"] == "Test Mod"
        assert client.daily_remaining == 9999
        assert client.hourly_remaining == 99

        mock_request.assert_called_once_with(
            "GET",
            "https://api.nexusmods.com/v1/games/test_game/mods/123.json",
            headers={"apikey": "fake_key"},
            timeout=(10.0, 30.0),
            allow_redirects=False,
        )


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
@patch("time.sleep", return_value=None)
def test_rate_limit_backoff(mock_sleep: MagicMock, mock_get_key: MagicMock, request) -> None:
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_429 = MagicMock(spec=requests.Response)
    mock_429.status_code = 429
    mock_429.headers = {}

    mock_200 = MagicMock(spec=requests.Response)
    mock_200.status_code = 200
    mock_200.json.return_value = nexus_metadata()
    mock_200.headers = {}

    # 3 failures then 1 success
    with patch.object(
        client.session,
        "request",
        side_effect=[mock_429, mock_429, mock_429, mock_200],
    ):
        mod = client.get_mod("test_game", "123")
        assert mod["name"] == "Test Mod"
        assert mock_sleep.call_count == 3


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
@patch("time.sleep", return_value=None)
def test_rate_limit_exceeded(mock_sleep: MagicMock, mock_get_key: MagicMock, request) -> None:
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_429 = MagicMock(spec=requests.Response)
    mock_429.status_code = 429
    mock_429.headers = {}

    with patch.object(client.session, "request", return_value=mock_429):
        with pytest.raises(RateLimitError, match="rate limited"):
            client.get_mod("test_game", "123")


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_check_api_limits(mock_get_key: MagicMock, request) -> None:
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_response = MagicMock(spec=requests.Response)
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "user_id": 12345,
        "name": "TestUser",
        "is_premium": True,
    }
    mock_response.headers = {
        "X-RL-Daily-Remaining": "9950",
        "X-RL-Daily-Limit": "10000",
        "X-RL-Hourly-Remaining": "95",
        "X-RL-Hourly-Limit": "100",
    }

    with patch.object(client.session, "request", return_value=mock_response):
        limits = client.check_api_limits()
        assert limits["user_id"] == 12345
        assert limits["name"] == "TestUser"
        assert limits["is_premium"] is True
        assert limits["daily_remaining"] == 9950
        assert limits["daily_limit"] == 10000
        assert limits["hourly_remaining"] == 95
        assert limits["hourly_limit"] == 100


def test_nexus_api_client_close_and_context_manager() -> None:
    mock_session = MagicMock()
    with NexusAPIClient(session=mock_session) as client:
        assert client.session is mock_session
    mock_session.close.assert_called_once()


def test_token_bucket_burst_no_sleep(request):
    """Token bucket allows immediate burst of requests up to capacity without sleeping."""
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    client.transport._tokens = 5.0
    client.hourly_remaining = 200
    client.daily_remaining = 5000

    with (
        patch("time.monotonic", return_value=client.transport._last_token_time),
        patch("time.sleep") as mock_sleep,
    ):
        for _ in range(5):
            client._apply_client_rate_limiting()
        mock_sleep.assert_not_called()
        assert pytest.approx(client.transport._tokens, abs=0.05) == 0.0


def test_token_bucket_low_quota_throttles(request):
    """Low quota overrides token bucket and enforces safe throttling."""
    client = NexusAPIClient()
    request.addfinalizer(client.close)
    client.transport._tokens = 10.0
    client.hourly_remaining = 15  # Low hourly quota (<20)
    client.transport._last_request_time = 100.0

    with patch("time.monotonic", return_value=100.2), patch("time.sleep") as mock_sleep:
        client._apply_client_rate_limiting()
        # Should sleep 0.8s to meet the 1.0s interval
        mock_sleep.assert_called_once()
        args, _ = mock_sleep.call_args
        assert pytest.approx(args[0], 0.01) == 0.8
