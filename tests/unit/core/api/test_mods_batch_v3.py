"""Unit tests for ModsEndpoint batch v3 resolution and composite UID handling."""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import MagicMock

import pytest
import requests

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.constants import V3_BASE_URL
from dunamodmanager.core.api.endpoints.mods import ModsEndpoint


def test_numeric_game_id_cache_keeps_first_completed_lookup(monkeypatch):
    first_started = Event()
    release_first = Event()

    def delayed_lookup(game):
        assert game == "test_game"
        first_started.set()
        assert release_first.wait(5)
        return {"id": 41}

    with NexusAPIClient() as client, ThreadPoolExecutor() as workers:
        monkeypatch.setattr(client, "get_game_info", delayed_lookup)
        first = workers.submit(client.resolve_numeric_game_id, "test_game")
        try:
            assert first_started.wait(5)
            current = MagicMock(return_value={"id": 42})
            monkeypatch.setattr(client, "get_game_info", current)
            second = workers.submit(client.resolve_numeric_game_id, "test_game")
            assert second.result(timeout=5) == "42"
        finally:
            release_first.set()
        assert first.result(timeout=5) == "42"
        assert client.resolve_numeric_game_id("test_game") == "42"
        current.assert_called_once_with("test_game")


@pytest.fixture
def mock_client() -> MagicMock:
    """Fixture providing a mock API client for ModsEndpoint."""
    client = MagicMock()
    client.resolve_numeric_game_id.return_value = "42"
    return client


def test_batch_resolve_mods_v3_composite_math(mock_client: MagicMock) -> None:
    """Batch resolution constructs 64-bit composite mod UID via (game_id << 32) | mod_id."""
    endpoint = ModsEndpoint(mock_client)
    mock_response = MagicMock()
    # 42 << 32 | 1234 = 180388627730
    expected_comp_id = str((42 << 32) | 1234)
    mock_response.json.return_value = {
        "data": {
            "mods": [
                {
                    "id": expected_comp_id,
                    "name": "Test Mod Title",
                    "adult_content": False,
                }
            ]
        }
    }
    mock_client._request_with_backoff.return_value = mock_response

    results = endpoint.get_mods_batch("test_game", ["1234"])

    assert len(results) == 1
    assert results[0]["mod_id"] == "1234"
    assert results[0]["name"] == "Test Mod Title"
    assert results[0]["contains_adult_content"] is False

    mock_client._request_with_backoff.assert_called_once_with(
        "POST",
        "/mods/batch",
        base_url=V3_BASE_URL,
        json={"mod_ids": [expected_comp_id]},
    )


def test_batch_resolve_mods_v3_chunking_1000(mock_client: MagicMock) -> None:
    """Input with >1000 mod IDs is split into 1000-element chunks."""
    endpoint = ModsEndpoint(mock_client)

    # 2500 mod IDs -> 3 chunks: 1000, 1000, 500
    mod_ids = [str(i) for i in range(1, 2501)]

    def side_effect(
        method: str, path: str, base_url: str = "", json: dict[str, list[str]] | None = None
    ) -> MagicMock:
        resp = MagicMock()
        requested_ids = (json or {}).get("mod_ids", [])
        mods = [{"id": cid, "name": f"Mod {cid}", "adult_content": False} for cid in requested_ids]
        resp.json.return_value = {"data": {"mods": mods}}
        return resp

    mock_client._request_with_backoff.side_effect = side_effect

    results = endpoint.get_mods_batch("test_game", mod_ids)

    assert mock_client._request_with_backoff.call_count == 3
    assert len(results) == 2500

    # Verify chunk sizes passed to API
    calls = mock_client._request_with_backoff.call_args_list
    assert len(calls[0][1]["json"]["mod_ids"]) == 1000
    assert len(calls[1][1]["json"]["mod_ids"]) == 1000
    assert len(calls[2][1]["json"]["mod_ids"]) == 500


def test_batch_resolve_mods_v3_demultiplexing_and_metadata(mock_client: MagicMock) -> None:
    """Composite IDs are demultiplexed back to string mod_id and adult_content is normalized."""
    endpoint = ModsEndpoint(mock_client)
    game_num = 42
    id1, id2 = 101, 102
    comp1 = str((game_num << 32) | id1)
    comp2 = str((game_num << 32) | id2)

    mock_response = MagicMock()
    mock_response.json.return_value = {
        "data": {
            "mods": [
                {"id": comp1, "name": "Mod One", "adult_content": True},
                {"id": comp2, "name": "Mod Two", "adult_content": False},
            ]
        }
    }
    mock_client._request_with_backoff.return_value = mock_response

    results = endpoint.get_mods_batch("test_game", [id1, id2])

    assert len(results) == 2
    assert results[0]["mod_id"] == "101"
    assert results[0]["contains_adult_content"] is True
    assert results[1]["mod_id"] == "102"
    assert results[1]["contains_adult_content"] is False


def test_batch_resolve_mods_v3_exception_logging_boundary(
    mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Network failure on a chunk logs warning and does not crash, returning partial results."""
    endpoint = ModsEndpoint(mock_client)
    mod_ids = [str(i) for i in range(1, 2001)]  # 2 chunks of 1000

    call_index = 0

    def fail_first_chunk(
        method: str, path: str, base_url: str = "", json: dict[str, list[str]] | None = None
    ) -> MagicMock:
        nonlocal call_index
        call_index += 1
        if call_index == 1:
            raise requests.RequestException("Simulated connection timeout")
        resp = MagicMock()
        requested_ids = (json or {}).get("mod_ids", [])
        mods = [{"id": cid, "name": f"Mod {cid}"} for cid in requested_ids]
        resp.json.return_value = {"data": {"mods": mods}}
        return resp

    mock_client._request_with_backoff.side_effect = fail_first_chunk

    with caplog.at_level(logging.WARNING):
        results = endpoint.get_mods_batch("test_game", mod_ids)

    # 1st chunk failed, 2nd chunk succeeded
    assert len(results) == 1000
    assert "Failed to fetch v3 mods batch for game 'test_game'" in caplog.text


def test_batch_resolve_mods_v3_empty_input(mock_client: MagicMock) -> None:
    """Empty mod IDs returns immediately without network request."""
    endpoint = ModsEndpoint(mock_client)
    assert endpoint.get_mods_batch("test_game", []) == []
    mock_client.resolve_numeric_game_id.assert_not_called()
    mock_client._request_with_backoff.assert_not_called()


def test_batch_resolve_mods_v3_unresolvable_game_id(
    mock_client: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """Non-numeric or unresolvable game ID returns empty list and logs warning."""
    mock_client.resolve_numeric_game_id.return_value = None
    endpoint = ModsEndpoint(mock_client)

    with caplog.at_level(logging.WARNING):
        results = endpoint.get_mods_batch("unknown_game", ["100"])

    assert results == []
    assert "Cannot resolve numeric game ID for 'unknown_game'" in caplog.text
    mock_client._request_with_backoff.assert_not_called()


def test_batch_resolve_mods_v3_skips_non_numeric_mod_ids(mock_client: MagicMock) -> None:
    """Non-digit mod IDs are filtered out before sending batch request."""
    endpoint = ModsEndpoint(mock_client)
    mock_response = MagicMock()
    mock_response.json.return_value = {"data": {"mods": []}}
    mock_client._request_with_backoff.return_value = mock_response

    endpoint.get_mods_batch("test_game", ["invalid_id", "456", "non_digit"])

    comp_id = str((42 << 32) | 456)
    mock_client._request_with_backoff.assert_called_once_with(
        "POST",
        "/mods/batch",
        base_url=V3_BASE_URL,
        json={"mod_ids": [comp_id]},
    )
