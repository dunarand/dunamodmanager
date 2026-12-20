"""Tests for Nexus API rate limiting, deduplication, anti-abuse guards, and capabilities."""

import json
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests

from dunamodmanager.core.api import (
    AntiAbuseCooldownTracker,
    NexusAPIClient,
)
from tests.nexus_payloads import nexus_metadata


def test_cooldown_tracker():
    tracker = AntiAbuseCooldownTracker()
    key = "test:op:1"
    assert tracker.is_action_allowed(key, cooldown_seconds=60.0) is True
    assert tracker.get_cooldown_remaining(key, cooldown_seconds=60.0) == 0.0

    tracker.record_action(key)
    assert tracker.is_action_allowed(key, cooldown_seconds=60.0) is False
    assert tracker.get_cooldown_remaining(key, cooldown_seconds=60.0) > 0.0

    tracker.clear()
    assert tracker.is_action_allowed(key, cooldown_seconds=60.0) is True


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_in_flight_request_coalescing(mock_get_key: MagicMock, request):
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_response = MagicMock(spec=requests.Response)
    mock_response.status_code = 200
    payload = nexus_metadata(name="Coalesced Mod", version="1.0")
    mock_response.content = json.dumps(payload).encode()
    mock_response.json.return_value = payload
    mock_response.headers = {}

    call_barrier = threading.Barrier(2)
    t2_reached = threading.Event()
    request_call_count = 0

    class InFlightDict(dict):
        def __contains__(self, key: object) -> bool:
            found = super().__contains__(key)
            if found:
                t2_reached.set()
            return found

    client.transport._in_flight = InFlightDict()

    def slow_request(*args, **kwargs):
        nonlocal request_call_count
        request_call_count += 1
        assert t2_reached.wait(timeout=5.0)
        return mock_response

    results = []

    def worker():
        try:
            call_barrier.wait(timeout=5.0)
            res = client.get_mod("test_game", "999")
            results.append(res)
        except Exception as e:
            results.append(e)

    with patch.object(client.session, "request", side_effect=slow_request):
        t1 = threading.Thread(target=worker, daemon=True)
        t2 = threading.Thread(target=worker, daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)
        assert not t1.is_alive()
        assert not t2.is_alive()

    # Two concurrent requests were made, but due to deduplication,
    # session.request is called only once
    assert results == [payload] * 2
    assert request_call_count == 1


@pytest.mark.parametrize("adult", [True, False, 1, 0])
@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_adult_content_normalization(mock_get_key: MagicMock, request, adult):
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_v1 = MagicMock(spec=requests.Response)
    mock_v1.status_code = 200
    payload = nexus_metadata(name="Adult Mod", contains_adult_content=adult)
    mock_v1.content = json.dumps(payload).encode()
    mock_v1.json.return_value = payload
    mock_v1.headers = {}

    with patch.object(client.session, "request", return_value=mock_v1):
        mod_v1 = client.get_mod("test_game", "100")
        assert mod_v1["contains_adult_content"] is bool(adult)

    mock_v3 = MagicMock(spec=requests.Response)
    mock_v3.status_code = 200
    mock_v3.content = b'{"data": {"name": "Adult Mod v3", "adult_content": true}}'
    mock_v3.json.return_value = {"data": {"name": "Adult Mod v3", "adult_content": True}}
    mock_v3.headers = {}

    with patch.object(client.session, "request", return_value=mock_v3):
        mod_v3 = client.get_mod_v3("test_game", "101")
        assert mod_v3["contains_adult_content"] is True


@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_endorse_and_track_endpoints(mock_get_key: MagicMock, request):
    client = NexusAPIClient()
    request.addfinalizer(client.close)

    mock_resp = MagicMock(spec=requests.Response)
    mock_resp.status_code = 200
    mock_resp.content = b'{"status": "success"}'
    mock_resp.json.return_value = {"status": "success"}
    mock_resp.headers = {}

    with patch.object(client.session, "request", return_value=mock_resp) as mock_req:
        # Endorse
        client.endorse_mod("test_game", "123", version="1.0")
        mock_req.assert_called_with(
            "POST",
            "https://api.nexusmods.com/v1/games/test_game/mods/123/endorse.json",
            headers={"apikey": "fake_key"},
            timeout=(10.0, 30.0),
            params={"version": "1.0"},
            allow_redirects=False,
        )

        # Abstain
        client.abstain_mod("test_game", "123")
        mock_req.assert_called_with(
            "POST",
            "https://api.nexusmods.com/v1/games/test_game/mods/123/abstain.json",
            headers={"apikey": "fake_key"},
            timeout=(10.0, 30.0),
            params={},
            allow_redirects=False,
        )

        # Track
        client.track_mod("test_game", "123")
        mock_req.assert_called_with(
            "POST",
            "https://api.nexusmods.com/v1/user/tracked_mods.json?domain_name=test_game",
            headers={"apikey": "fake_key"},
            timeout=(10.0, 30.0),
            data={"mod_id": "123"},
            allow_redirects=False,
        )

        # Untrack
        client.untrack_mod("test_game", "123")
        mock_req.assert_called_with(
            "DELETE",
            "https://api.nexusmods.com/v1/user/tracked_mods.json?domain_name=test_game",
            headers={"apikey": "fake_key"},
            timeout=(10.0, 30.0),
            data={"mod_id": "123"},
            allow_redirects=False,
        )


@pytest.mark.parametrize("adult", [None, "false", "true", "0", "1", 2, -1, [], {}])
@patch("dunamodmanager.core.api.get_api_key", return_value="fake_key")
def test_ambiguous_adult_flags_are_rejected(mock_get_key: MagicMock, adult):
    payload = nexus_metadata(contains_adult_content=adult)
    response = MagicMock(spec=requests.Response)
    response.status_code = 200
    response.headers = {}
    response.json.return_value = payload
    response.content = json.dumps(payload).encode()
    with NexusAPIClient() as client, patch.object(client.session, "request", return_value=response):
        with pytest.raises(ValueError):
            client.get_mod("test_game", "100")
