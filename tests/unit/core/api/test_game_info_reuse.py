"""Game-info requests share stable IDs while keeping category fetches fresh."""

from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.services.nexus_service import NexusService


def test_category_fetch_supplies_game_id_for_batch_lookup(monkeypatch):
    info = {"id": 42, "categories": [{"category_id": 17, "name": "Gameplay"}]}
    game_response = Mock()
    game_response.json.return_value = info
    composite_id = str((42 << 32) | 123)
    batch_response = Mock()
    batch_response.json.return_value = {
        "data": {"mods": [{"id": composite_id, "name": "Test Mod"}]}
    }
    request = Mock(side_effect=[game_response, batch_response])
    db = Mock()
    db.get_game_categories.return_value = []

    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "_request_with_backoff", request)
        NexusService(db, client).ensure_game_categories("test_game")
        mods = client.get_mods_batch("test_game", [123])

    db.save_categories.assert_called_once_with("test_game", info["categories"])
    assert mods[0]["mod_id"] == "123"
    assert request.call_count == 2
    assert request.call_args.kwargs["json"] == {"mod_ids": [composite_id]}


def test_explicit_game_info_fetch_still_refreshes_categories(monkeypatch):
    first = {"id": 42, "categories": [{"category_id": 17, "name": "Gameplay"}]}
    updated = {"id": 42, "categories": [{"category_id": 17, "name": "Updated"}]}
    responses = [Mock(), Mock()]
    for response, info in zip(responses, [first, updated], strict=True):
        response.json.return_value = info
    request = Mock(side_effect=responses)
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "_request_with_backoff", request)
        assert client.get_game_info("test_game") == first
        assert client.resolve_numeric_game_id("test_game") == "42"
        assert client.get_game_info("test_game") == updated
        assert client.resolve_numeric_game_id("test_game") == "42"
    assert request.call_count == 2


@pytest.mark.parametrize("invalid_id", [None, "", "invalid", True, 0, -1, "²", {}])
def test_invalid_game_id_does_not_poison_later_resolution(monkeypatch, invalid_id):
    invalid_response = Mock()
    invalid_response.json.return_value = {"id": invalid_id, "categories": []}
    valid_response = Mock()
    valid_response.json.return_value = {"id": 42}
    request = Mock(side_effect=[invalid_response, valid_response])
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "_request_with_backoff", request)
        assert client.get_game_info("test_game")["id"] == invalid_id
        assert client.resolve_numeric_game_id("test_game") == "42"
        assert client.resolve_numeric_game_id("test_game") == "42"
    assert request.call_count == 2


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("disconnected"), ValueError("bad JSON")]
)
def test_failed_game_info_fetch_can_be_retried(monkeypatch, error):
    response = Mock()
    response.json.return_value = {"id": 42}
    request = Mock(side_effect=[error, response])
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "_request_with_backoff", request)
        with pytest.raises(type(error)):
            client.get_game_info("test_game")
        assert client.resolve_numeric_game_id("test_game") == "42"
    assert request.call_count == 2


def test_game_id_reuse_is_scoped_to_game_and_client(monkeypatch):
    response = Mock()
    response.json.side_effect = [{"id": 42}, {"id": 43}, {"id": 44}]
    request = Mock(return_value=response)
    with NexusAPIClient() as first, NexusAPIClient() as second:
        monkeypatch.setattr(first, "_request_with_backoff", request)
        monkeypatch.setattr(second, "_request_with_backoff", request)
        first.get_game_info("test_game")
        assert first.resolve_numeric_game_id("test_game") == "42"
        assert first.resolve_numeric_game_id("other_game") == "43"
        assert second.resolve_numeric_game_id("test_game") == "44"
    assert request.call_count == 3
