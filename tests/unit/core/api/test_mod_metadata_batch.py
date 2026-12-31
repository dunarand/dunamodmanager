"""Metadata batching retains complete values, fresh reads, and REST failure handling."""

import errno
import logging
from contextlib import closing
from copy import deepcopy
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.config import config
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.nxm_service import NxmService
from tests.nexus_payloads import nexus_file_update, nexus_files_snapshot


def metadata(mod_id):
    return {
        "gameId": 42,
        "modId": int(mod_id),
        "status": "published",
        "name": f"Test Mod {mod_id}",
        "version": "2.0",
        "author": "Test Author",
        "description": "[b]Raw description[/b]\nA & B <literal>",
        "pictureUrl": "https://example.test/cover.png",
        "adultContent": True,
        "updatedAt": "2023-11-14T22:13:40Z",
        "modCategory": {"gameId": 42, "categoryId": 7},
    }


def rest_metadata(mod_id):
    raw = metadata(mod_id)
    return {
        "name": raw["name"],
        "version": raw["version"],
        "author": raw["author"],
        "description": raw["description"],
        "picture_url": raw["pictureUrl"],
        "contains_adult_content": raw["adultContent"],
        "category_id": 7,
        "updated_timestamp": 1700000020,
    }


def response(payload):
    result = Mock()
    result.json.return_value = payload
    return result


@pytest.fixture
def api(monkeypatch):
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "resolve_numeric_game_id", Mock(return_value="42"))
        yield client


def test_batched_metadata_preserves_every_persisted_provider_field(api, monkeypatch):
    request = Mock(
        return_value=response(
            {
                "data": {
                    "mod_1": metadata("102"),
                    "mod_0": metadata("101"),
                }
            }
        )
    )
    monkeypatch.setattr(api, "_request_with_backoff", request)
    result = api.get_mod_metadata_batch("test_game", [101, "102", "101"])
    assert result == {mid: rest_metadata(mid) for mid in ("101", "102")}
    assert request.call_count == 1
    assert request.call_args.kwargs["read_only_graphql"] is True


@pytest.mark.parametrize("date", ["2023-11-15T01:13:40+03:00", "2023-11-14T22:13:40.999Z"])
def test_metadata_timestamp_uses_explicit_timezone_and_integer_seconds(api, monkeypatch, date):
    raw = metadata("101")
    raw["updatedAt"] = date
    monkeypatch.setattr(
        api, "_request_with_backoff", Mock(return_value=response({"data": {"mod_0": raw}}))
    )
    assert api.get_mod_metadata_batch("test_game", [101])["101"]["updated_timestamp"] == 1700000020


@pytest.mark.parametrize(
    "field,value",
    [
        ("gameId", 43),
        ("modId", 999),
        ("status", "hidden"),
        ("status", "removed"),
        ("name", None),
        ("author", None),
        ("description", None),
        ("pictureUrl", None),
        ("version", None),
        ("adultContent", None),
        ("adultContent", "false"),
        ("updatedAt", "2023-11-14T22:13:40"),
        ("updatedAt", "invalidZ"),
        ("modCategory", None),
        ("modCategory", {"gameId": 43, "categoryId": 7}),
        ("modCategory", {"gameId": 42, "categoryId": True}),
    ],
)
def test_ambiguous_metadata_is_omitted_for_rest_fallback(api, monkeypatch, field, value):
    bad = metadata("102")
    bad[field] = value
    monkeypatch.setattr(
        api,
        "_request_with_backoff",
        Mock(
            return_value=response(
                {
                    "data": {
                        "mod_0": metadata("101"),
                        "mod_1": bad,
                    }
                }
            )
        ),
    )
    assert api.get_mod_metadata_batch("test_game", [101, 102]) == {"101": rest_metadata("101")}


@pytest.mark.parametrize(
    "payload", [None, [], {}, {"data": None}, {"data": {}, "errors": [{"message": "Query limit"}]}]
)
def test_rejected_metadata_batch_is_not_interpreted_as_empty_metadata(api, monkeypatch, payload):
    monkeypatch.setattr(api, "_request_with_backoff", Mock(return_value=response(payload)))
    assert api.get_mod_metadata_batch("test_game", [101, 102]) == {}


def test_nested_graphql_error_retries_only_affected_mod(api, monkeypatch):
    payload = {
        "data": {"mod_0": metadata("101"), "mod_1": metadata("102")},
        "errors": [{"message": "Description unavailable", "path": ["mod_1", "description"]}],
    }
    monkeypatch.setattr(api, "_request_with_backoff", Mock(return_value=response(payload)))
    assert set(api.get_mod_metadata_batch("test_game", [101, 102])) == {"101"}


def test_metadata_requests_are_bounded_and_deduplicated(api, monkeypatch):
    request = Mock(
        side_effect=[
            response({"data": {f"mod_{i}": metadata(str(101 + i)) for i in range(4)}}),
            response({"data": {"mod_0": metadata("105")}}),
        ]
    )
    monkeypatch.setattr(api, "_request_with_backoff", request)
    assert set(api.get_mod_metadata_batch("test_game", [101, 102, 103, 104, 105, 101])) == {
        str(mid) for mid in range(101, 106)
    }
    assert request.call_count == 2


def candidates(db, count=4, *, cached=True):
    items, identities = [], {}
    for mid in range(101, 101 + count):
        identity = db.identities.get_or_create(
            ProviderModReference("test_game", ModSourceType.NEXUS, str(mid))
        )
        identities[identity.mod_uid] = identity
        old = (
            dict(rest_metadata(str(mid)), version="1.0", updated_timestamp=1700000000)
            if cached
            else None
        )
        files = (
            [
                {
                    "file_id": "1",
                    "name": "Main",
                    "category_name": "MAIN",
                    "original_category": "MAIN",
                    "uploaded_timestamp": 1700000000,
                }
            ]
            if cached
            else None
        )
        items.append((identity.mod_uid, False, True, old, files))
    return items, identities


def test_group_fetches_metadata_after_file_changes_and_retains_chains(
    api, monkeypatch, isolated_db
):
    items, identities = candidates(isolated_db)
    files_seen = []

    def request(method, endpoint, **kwargs):
        if method == "GET":
            files_seen.append(endpoint)
            return response(
                nexus_files_snapshot(
                    [{"file_id": 2, "name": "Updated", "uploaded_timestamp": 1700000010}],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            )
        assert len(files_seen) == 4
        variables = kwargs["json"]["variables"]
        return response({"data": {f"mod_{i}": metadata(variables[f"modId{i}"]) for i in range(4)}})

    calls = Mock(side_effect=request)
    monkeypatch.setattr(api, "_request_with_backoff", calls)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert calls.call_count == 5
    assert len(results) == 4
    for result in results:
        assert result[1]["updated_timestamp"] == 1700000020
        assert result[3] == [nexus_file_update()]
        assert result[-1] is None


def test_unchanged_mods_do_not_add_metadata_calls(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db)
    request = Mock(return_value=response(nexus_files_snapshot(deepcopy(items[0][4]), [])))
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    assert request.call_count == 4
    assert all(call.args[0] == "GET" for call in request.call_args_list)
    assert all(result[1] is None and result[-1] is None for result in results)


def test_only_one_refresh_uses_rest_without_an_extra_batch(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db)

    def fetch(method, endpoint, **kwargs):
        if endpoint == "/games/test_game/mods/104.json":
            return response(rest_metadata("104"))
        if endpoint == "/games/test_game/mods/104/files.json":
            return response(nexus_files_snapshot([{"file_id": 2, "name": "New"}]))
        return response(nexus_files_snapshot(deepcopy(items[0][4])))

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert request.call_count == 5
    assert all(call.args[0] == "GET" for call in request.call_args_list)
    assert [result[1] is not None for result in results] == [False, False, False, True]


@pytest.mark.parametrize("failure", [requests.ConnectionError("drop"), ValueError("bad JSON")])
def test_failed_metadata_batch_uses_individual_rest_fallback(
    api, monkeypatch, isolated_db, failure
):
    items, identities = candidates(isolated_db)
    files = nexus_files_snapshot([{"file_id": "2", "name": "Main"}], [])
    request = Mock(
        side_effect=[
            *[response(files) for _ in items],
            failure,
            *[response(rest_metadata(str(mid))) for mid in range(101, 105)],
        ]
    )
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    assert request.call_count == 9
    assert all(result[1]["version"] == "2.0" and result[-1] is None for result in results)


def test_missing_alias_only_uses_rest_for_that_mod(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db, count=2)
    request = Mock(
        side_effect=[
            response(nexus_files_snapshot([{"file_id": "2", "name": "New"}])),
            response(nexus_files_snapshot([{"file_id": "2", "name": "New"}])),
            response({"data": {"mod_0": metadata("101"), "mod_1": None}}),
            response(rest_metadata("102")),
        ]
    )
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    assert request.call_count == 4
    assert request.call_args.args[1] == "/games/test_game/mods/102.json"
    assert all(result[-1] is None for result in results)


@pytest.mark.parametrize("cached", [False, True])
def test_rest_failure_keeps_existing_best_effort_behavior(api, monkeypatch, isolated_db, cached):
    items, identities = candidates(isolated_db, count=2, cached=cached)

    def fetch(method, endpoint, **kwargs):
        if endpoint.endswith("/files.json"):
            return response(nexus_files_snapshot([{"file_id": "2", "name": "New"}]))
        if method == "POST":
            return response({"data": {}})
        raise requests.ConnectionError("drop")

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    for uid, data, files, updates, existing, error in results:
        assert data is None
        assert (files is not None) is cached
        assert (error is None) is cached
        assert existing == next(item[3] for item in items if item[0] == uid)
    assert request.call_count == (5 if cached else 2)


def test_initial_metadata_retains_rest_order_and_adult_tagging(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db, count=2, cached=False)

    def fetch(method, endpoint, **kwargs):
        assert method == "GET"
        if endpoint.endswith("/files.json"):
            return response(nexus_files_snapshot([{"file_id": "2", "name": "Main"}]))
        return response(rest_metadata(endpoint.split("/")[-1].removesuffix(".json")))

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    monkeypatch.setattr(mod_metadata_sync.config, "auto_tag_adult_content", True)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    paths = [call.args[1] for call in request.call_args_list]
    assert len(paths) == 4
    for mid in (101, 102):
        assert paths.index(f"/games/test_game/mods/{mid}.json") < paths.index(
            f"/games/test_game/mods/{mid}/files.json"
        )
    for result in results:
        assert (
            mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
            == mod_metadata_sync.ModCheckStatus.CHECKED
        )
        assert isolated_db.get_mod_metadata("test_game", result[0])["contains_adult_content"] == 1
        assert any(
            tag["tag_id"] == "system_adult"
            for tag in isolated_db.get_tags_for_mod("test_game", result[0])
        )


def test_cancelled_metadata_group_sends_no_requests(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db)
    token = Event()
    token.set()
    request = Mock()
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities, token)
    )
    assert len(results) == len(items)
    request.assert_not_called()
    assert all(isinstance(result[-1], InterruptedError) for result in results)


def test_cancellation_during_file_read_prevents_metadata_fetch(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db)
    token = Event()

    def cancel_on_first_file(*args, **kwargs):
        token.set()
        return response(nexus_files_snapshot([{"file_id": "2"}]))

    request = Mock(side_effect=cancel_on_first_file)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities, token)
    )
    assert len(results) == len(items)
    assert 1 <= request.call_count <= 4
    assert all(call.args[0] == "GET" for call in request.call_args_list)
    assert all(isinstance(result[-1], InterruptedError) for result in results)


def test_group_file_reads_remain_concurrent(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db)
    ready = Barrier(4)

    def fetch(method, endpoint, **kwargs):
        if method == "GET":
            ready.wait(timeout=5)
            return response(nexus_files_snapshot([{"file_id": 2, "name": "New"}]))
        return response({"data": {f"mod_{i}": metadata(str(101 + i)) for i in range(4)}})

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    assert request.call_count == 5
    assert all(result[1]["version"] == "2.0" and result[-1] is None for result in results)


def test_cancellation_after_batch_prevents_rest_fallback_and_persistence(
    api, monkeypatch, isolated_db
):
    items, identities = candidates(isolated_db)
    token = Event()

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            token.set()
            return response({"data": {f"mod_{i}": metadata(str(101 + i)) for i in range(4)}})
        return response(nexus_files_snapshot([{"file_id": 2, "name": "New"}]))

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities, token)
    )
    assert len(results) == len(items)
    assert request.call_count == 5
    assert all(isinstance(result[-1], InterruptedError) for result in results)
    assert all(isolated_db.get_mod_metadata("test_game", result[0]) is None for result in results)


def test_update_check_batches_only_fresh_metadata_and_persists_results(
    api, monkeypatch, isolated_db, tmp_path
):
    directory = tmp_path / "downloads"
    directory.mkdir()
    settings = SimpleNamespace(
        db_path=isolated_db.db_path,
        get_game_download_dir=lambda _: directory,
        smart_update_enabled=False,
        smart_update_skip_unstaged=False,
        smart_update_skip_older_versions=False,
        auto_tag_adult_content=True,
    )
    monkeypatch.setattr(mod_metadata_sync, "config", settings)
    monkeypatch.setattr(mod_metadata_sync, "NexusAPIClient", lambda: api)
    items, _ = candidates(isolated_db)
    for item, mid in zip(items, range(101, 105), strict=True):
        isolated_db.save_mod_metadata("test_game", item[0], item[3])
        isolated_db.save_mod_files("test_game", item[0], item[4], [])
        (directory / f"Test-{mid}-1-0-1700000000.zip").write_bytes(b"archive")
    files_seen = []

    def fetch(method, endpoint, **kwargs):
        if endpoint == "/games/test_game.json":
            return response({"id": 42, "categories": [{"category_id": 7, "name": "Gameplay"}]})
        if endpoint == "/mods/batch":
            return response(
                {
                    "data": {
                        "mods": [
                            {"id": cid, "status": "published"} for cid in kwargs["json"]["mod_ids"]
                        ]
                    }
                }
            )
        if endpoint.endswith("/files.json"):
            files_seen.append(endpoint)
            return response(
                nexus_files_snapshot(
                    [
                        {
                            "file_id": 2,
                            "name": "Updated Main",
                            "version": "2.0",
                            "category_id": 1,
                            "category_name": "MAIN",
                            "uploaded_timestamp": 1700000010,
                        }
                    ],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            )
        assert method == "POST" and len(files_seen) == 4
        variables = kwargs["json"]["variables"]
        return response({"data": {f"mod_{i}": metadata(variables[f"modId{i}"]) for i in range(4)}})

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    outcomes = mod_metadata_sync.parse_and_fetch_mods("test_game", force_fetch=True)
    assert outcomes == {item[0]: mod_metadata_sync.ModCheckStatus.CHECKED for item in items}
    assert request.call_count == 7
    for item in items:
        saved = isolated_db.get_mod_metadata("test_game", item[0])
        assert saved["version"] == "2.0" and saved["updated_timestamp"] == 1700000020
        assert isolated_db.get_latest_file_in_update_chain("test_game", item[0], "1") == "2"


def test_persisted_batch_metadata_preserves_user_fields_and_update_chains(
    api, monkeypatch, isolated_db
):
    items, identities = candidates(isolated_db, count=2)
    for item in items:
        old = item[3]
        old.update(
            contains_adult_content=False,
            picture_url="file:///chosen.png",
            custom_url="https://example.test/chosen",
        )
        isolated_db.save_mod_metadata("test_game", item[0], old)
        isolated_db.save_mod_files("test_game", item[0], item[4], [])
    request = Mock(
        side_effect=[
            response(
                nexus_files_snapshot(
                    [{"file_id": 2, "name": "Main", "version": "2.0"}],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            ),
            response(
                nexus_files_snapshot(
                    [{"file_id": 2, "name": "Main", "version": "2.0"}],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            ),
            response({"data": {"mod_0": metadata("101"), "mod_1": metadata("102")}}),
        ]
    )
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    for result in results:
        assert (
            mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
            == mod_metadata_sync.ModCheckStatus.CHECKED
        )
        saved = isolated_db.get_mod_metadata("test_game", result[0])
        assert saved["version"] == "2.0"
        assert saved["description"] == metadata("101")["description"]
        assert saved["author"] == "Test Author"
        assert saved["category_id"] == 7
        assert saved["updated_timestamp"] == 1700000020
        assert saved["contains_adult_content"] == 0
        assert saved["picture_url"] == "file:///chosen.png"
        assert saved["custom_url"] == "https://example.test/chosen"
        assert isolated_db.get_latest_file_in_update_chain("test_game", result[0], "1") == "2"


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_storage_failure_keeps_old_metadata(isolated_db, monkeypatch, error_number):
    items, _ = candidates(isolated_db, count=1)
    uid, _, _, old, _ = items[0]
    isolated_db.save_mod_metadata("test_game", uid, old)
    monkeypatch.setattr(
        isolated_db, "save_mod_metadata", Mock(side_effect=OSError(error_number, "failed"))
    )
    with pytest.raises(OSError):
        mod_metadata_sync._persist_fetched_mod_result(
            "test_game", isolated_db, uid, rest_metadata("101"), [], [], old, None
        )
    assert isolated_db.get_mod_metadata("test_game", uid)["version"] == "1.0"


def test_requirements_are_read_after_download_publication(isolated_db, monkeypatch, tmp_path):
    api = Mock()
    api.get_mod_files.return_value = nexus_files_snapshot([{"file_id": 1, "file_name": "test.zip"}])
    api.get_mod.return_value = rest_metadata("101")
    api.get_download_link.return_value = [{"URI": "https://example.test/test.zip"}]
    isolated_db.save_categories("test_game", [{"category_id": 7, "name": "Gameplay"}])
    monkeypatch.setattr(config, "get_game_download_dir", lambda _: tmp_path)
    monkeypatch.setattr(config, "auto_fetch_requirements_on_download", True)
    state = {"requirements": ["before"]}
    received = []
    api.get_mod_requirements.side_effect = lambda *_: list(state["requirements"])

    def fetch_requirements(game, uid):
        received.append(api.get_mod_requirements(game, "101"))

    queued = {}
    monkeypatch.setattr(
        "dunamodmanager.core.services.provider_download.queue_provider_download",
        lambda _, **kwargs: queued.update(kwargs),
    )
    with closing(
        NxmService(
            isolated_db, api=api, downloader=Mock(), fetch_requirements_fn=fetch_requirements
        )
    ) as service:
        service.handle_nxm_url("nxm://test_game/mods/101/files/1")
        assert queued
        api.get_mod_requirements.assert_not_called()
        state["requirements"] = ["after publication"]
        queued["on_after_publish"](SimpleNamespace(file_path=tmp_path / "test.zip"))
    assert received == [["after publication"]]
    api.get_mod_metadata_batch.assert_not_called()


@pytest.mark.parametrize("group_size", [1, 2])
@pytest.mark.parametrize("failure", ["null", "list", "partial", "bad_time", "bad_category"])
def test_malformed_rest_refresh_keeps_cached_metadata(
    api, monkeypatch, isolated_db, group_size, failure
):
    items, identities = candidates(isolated_db, count=group_size)
    for item in items:
        isolated_db.save_mod_metadata("test_game", item[0], item[3])
        isolated_db.save_mod_files("test_game", item[0], item[4], [])
    bad = rest_metadata("101")
    if failure == "null":
        bad = None
    elif failure == "list":
        bad = ["malformed"]
    elif failure == "partial":
        bad = {"name": "Partial Mod"}
    elif failure == "bad_time":
        bad["updated_timestamp"] = "not a timestamp"
    else:
        bad["category_id"] = True

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            return response({"data": {}})
        if endpoint.endswith("/files.json"):
            return response(
                nexus_files_snapshot([{"file_id": 2, "name": "Main", "version": "2.0"}])
            )
        return response(deepcopy(bad))

    request = Mock(side_effect=fetch)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    for result in results:
        assert result[1] is None and result[-1] is None
        assert (
            mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
            == mod_metadata_sync.ModCheckStatus.CHECKED
        )
        saved = isolated_db.get_mod_metadata("test_game", result[0])
        for field in ("name", "version", "author", "description", "category_id", "picture_url"):
            assert saved[field] == result[4][field]
        assert isolated_db.get_mod_files_all("test_game", result[0])[0]["file_id"] == "2"


def test_explicit_nullable_rest_fields_are_preserved(api, monkeypatch, isolated_db):
    items, identities = candidates(isolated_db, count=2)
    for item in items:
        isolated_db.save_mod_metadata("test_game", item[0], item[3])

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            return response({"data": {}})
        if endpoint.endswith("/files.json"):
            return response(nexus_files_snapshot([{"file_id": 2, "name": "Main"}]))
        raw = rest_metadata(endpoint.split("/")[-1].removesuffix(".json"))
        raw.update(author=None, description=None, picture_url=None, category_id=None)
        return response(raw)

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    results = list(
        mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
    )
    assert len(results) == len(items)
    for result in results:
        assert result[1]["version"] == "2.0"
        assert (
            mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
            == mod_metadata_sync.ModCheckStatus.CHECKED
        )
        saved = isolated_db.get_mod_metadata("test_game", result[0])
        assert saved["version"] == "2.0"
        assert all(
            saved[key] is None for key in ("author", "description", "picture_url", "category_id")
        )


@pytest.mark.parametrize("fallback", ["none", "missing_alias", "batch_drop", "rest_drop"])
def test_scattered_refreshes_pack_across_check_with_equivalent_complete_results(
    api, monkeypatch, isolated_db, fallback
):
    items, identities = candidates(isolated_db, count=30)
    eligible = {str(mid) for mid in range(101, 131, 3)}
    packs = []

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            variables = kwargs["json"]["variables"]
            mids = [variables[f"modId{i}"] for i in range(len(variables) - 1)]
            packs.append(mids)
            if fallback == "batch_drop":
                raise requests.ConnectionError("batch dropped")
            return response(
                {
                    "data": {
                        f"mod_{i}": metadata(mid)
                        for i, mid in enumerate(mids)
                        if fallback == "none" or i != 0
                    }
                }
            )
        if endpoint.endswith("/files.json"):
            mid = endpoint.split("/")[-2]
            if mid == "130":
                return response({"files": "corrupt"})
            if mid in eligible:
                return response(
                    nexus_files_snapshot(
                        [
                            {
                                "file_id": 2,
                                "name": "Main",
                                "version": "2.0",
                                "uploaded_timestamp": 1700000010,
                            }
                        ],
                        [{"old_file_id": 1, "new_file_id": 2}],
                    )
                )
            return response(nexus_files_snapshot(deepcopy(items[0][4]), []))
        mid = endpoint.split("/")[-1].removesuffix(".json")
        if fallback == "rest_drop":
            raise requests.ConnectionError("REST dropped")
        return response(rest_metadata(mid))

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    actual = list(mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities))
    assert [len(pack) for pack in packs] == [4, 4, 2]
    assert {mid for pack in packs for mid in pack} == eligible
    expected = [
        mod_metadata_sync._fetch_single_mod_metadata("test_game", api, item, identities[item[0]])
        for item in items
    ]
    expected_by_uid = {result[0]: result for result in expected}
    assert len(actual) == len(items)
    for result in actual:
        reference = expected_by_uid[result[0]]
        if result[-1] is not None:
            assert type(result[-1]) is type(reference[-1])
            assert result[:-1] == reference[:-1]
        elif fallback == "rest_drop" and result[1] is not None:
            assert result[1] == rest_metadata(identities[result[0]].provider_mod_id)
            assert result[2:] == reference[2:]
        else:
            assert result == reference


def test_pending_refresh_cancellation_keeps_ready_results_and_old_snapshot(
    api, monkeypatch, isolated_db
):
    items, identities = candidates(isolated_db, count=12)
    token = Event()
    for item in items:
        isolated_db.save_mod_metadata("test_game", item[0], item[3])
    calls = []

    def fetch(method, endpoint, **kwargs):
        calls.append((method, endpoint))
        assert method == "GET" and endpoint.endswith("/files.json")
        mid = endpoint.split("/")[-2]
        files = [{"file_id": 2, "name": "New"}] if mid == "101" else deepcopy(items[0][4])
        return response(nexus_files_snapshot(files, []))

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    results = mod_metadata_sync._iter_mod_metadata_results(
        "test_game", api, items, identities, token
    )
    ready = next(results)
    assert ready[0] == items[1][0] and ready[-1] is None
    token.set()
    remaining = list(results)
    assert len(remaining) == 11
    assert all(isinstance(result[-1], InterruptedError) for result in remaining)
    assert all(
        isolated_db.get_mod_metadata("test_game", item[0])["version"] == "1.0" for item in items
    )
    assert all(method == "GET" for method, _ in calls)


def test_unchanged_file_updates_history_does_not_trigger_metadata_refresh(
    api, monkeypatch, isolated_db, tmp_path
):
    items, _ = candidates(isolated_db, count=2)
    existing_file = [
        {
            "file_id": 2,
            "name": "Main",
            "version": "2.0",
            "category_id": 1,
            "category_name": "MAIN",
            "uploaded_timestamp": 1700000010,
        }
    ]
    existing_updates = [nexus_file_update(old_file_id=1, new_file_id=2)]
    for index, item in enumerate(items, start=101):
        (tmp_path / f"Mod-{index}-2-0-1700000010.zip").write_text("archive")
        updated_meta = dict(item[3], version="2.0", updated_timestamp=1700000020)
        isolated_db.save_mod_metadata("test_game", item[0], updated_meta)
        isolated_db.save_mod_files("test_game", item[0], existing_file, existing_updates)
    settings = SimpleNamespace(
        db_path=isolated_db.db_path,
        get_game_download_dir=lambda _: tmp_path,
        smart_update_enabled=False,
        smart_update_skip_unstaged=False,
        smart_update_skip_older_versions=False,
        auto_tag_adult_content=True,
    )
    monkeypatch.setattr(mod_metadata_sync, "config", settings)

    endpoints_called: list[tuple[str, str]] = []

    def fetch(method, endpoint, **kwargs):
        endpoints_called.append((method, endpoint))
        if endpoint == "/games/test_game.json":
            return response({"id": 42, "categories": [{"category_id": 7, "name": "Gameplay"}]})
        if endpoint == "/mods/batch":
            return response(
                {
                    "data": {
                        "mods": [
                            {"id": cid, "status": "published"} for cid in kwargs["json"]["mod_ids"]
                        ]
                    }
                }
            )
        if endpoint.endswith("/files.json"):
            return response(nexus_files_snapshot(existing_file, existing_updates))
        pytest.fail(f"Unexpected metadata refresh request: {method} {endpoint}")

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    outcomes = mod_metadata_sync.parse_and_fetch_mods(
        "test_game", force_fetch=True, nexus_client=api
    )
    assert outcomes == {item[0]: mod_metadata_sync.ModCheckStatus.CHECKED for item in items}
    assert len(endpoints_called) == 4


def test_rate_limited_metadata_batch_skips_rest_fallbacks_and_preserves_files(
    api, monkeypatch, isolated_db, caplog
):
    items, identities = candidates(isolated_db, count=4)
    rest_calls: list[str] = []

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            raise RateLimitError("Nexus API requires a later retry.")
        if endpoint.endswith("/files.json"):
            return response(
                nexus_files_snapshot(
                    [{"file_id": 2, "name": "Main", "version": "2.0"}],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            )
        rest_calls.append(endpoint)
        return response(rest_metadata(endpoint.split("/")[-1].removesuffix(".json")))

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    with caplog.at_level(logging.WARNING, logger="dunamodmanager.core.services.mod_metadata_sync"):
        results = list(
            mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
        )
    assert rest_calls == []
    assert any("rate limited" in record.getMessage().lower() for record in caplog.records)
    assert len(results) == 4
    for result in results:
        assert result[1] is None
        assert result[2] and result[2][0]["file_id"] == 2
        assert result[-1] is None


def test_rate_limited_rest_fallback_stops_remaining_pack_lookups(
    api, monkeypatch, isolated_db, caplog
):
    items, identities = candidates(isolated_db, count=4)
    rest_calls: list[str] = []

    def fetch(method, endpoint, **kwargs):
        if method == "POST":
            return response({"data": {}})
        if endpoint.endswith("/files.json"):
            return response(
                nexus_files_snapshot(
                    [{"file_id": 2, "name": "Main", "version": "2.0"}],
                    [{"old_file_id": 1, "new_file_id": 2}],
                )
            )
        rest_calls.append(endpoint)
        raise RateLimitError("Nexus API requires a later retry.")

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    with caplog.at_level(logging.WARNING, logger="dunamodmanager.core.services.mod_metadata_sync"):
        results = list(
            mod_metadata_sync._iter_mod_metadata_results("test_game", api, items, identities)
        )
    assert len(rest_calls) == 1
    assert any("rate limited" in record.getMessage().lower() for record in caplog.records)
    assert len(results) == 4
    assert all(result[1] is None and result[-1] is None for result in results)


def test_parse_and_fetch_mods_reuses_passed_nexus_client_without_closing(
    api, monkeypatch, isolated_db, tmp_path
):
    items, _ = candidates(isolated_db, count=1)
    (tmp_path / "Mod-101-1-0-1700000000.zip").write_text("archive")
    isolated_db.save_mod_metadata("test_game", items[0][0], items[0][3])
    isolated_db.save_mod_files("test_game", items[0][0], items[0][4], [])
    settings = SimpleNamespace(
        db_path=isolated_db.db_path,
        get_game_download_dir=lambda _: tmp_path,
        smart_update_enabled=False,
        smart_update_skip_unstaged=False,
        smart_update_skip_older_versions=False,
        auto_tag_adult_content=True,
    )
    monkeypatch.setattr(mod_metadata_sync, "config", settings)
    monkeypatch.setattr(
        mod_metadata_sync,
        "NexusAPIClient",
        Mock(side_effect=AssertionError("Should reuse provided client")),
    )
    close_spy = Mock()
    monkeypatch.setattr(api, "close", close_spy)

    def fetch(method, endpoint, **kwargs):
        if endpoint == "/games/test_game.json":
            return response({"id": 42, "categories": [{"category_id": 7, "name": "Gameplay"}]})
        if endpoint == "/mods/batch":
            return response(
                {"data": {"mods": [{"id": str((42 << 32) | 101), "status": "published"}]}}
            )
        if endpoint.endswith("/files.json"):
            return response(nexus_files_snapshot(items[0][4], []))
        pytest.fail(f"Unexpected request: {method} {endpoint}")

    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=fetch))
    outcomes = mod_metadata_sync.parse_and_fetch_mods(
        "test_game", force_fetch=True, nexus_client=api
    )
    assert outcomes == {items[0][0]: mod_metadata_sync.ModCheckStatus.CHECKED}
    close_spy.assert_not_called()
