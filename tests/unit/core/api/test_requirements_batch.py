"""Grouped requirement requests retain complete results and provider fallbacks."""

import errno
from copy import deepcopy
from threading import Event
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.transport import RateLimitError


def requirement(mod_id):
    return {
        "modId": mod_id,
        "modName": f"Dependency {mod_id}",
        "notes": "Required",
        "url": "",
        "externalRequirement": False,
    }


def mod_result(mod_id, *, dependencies=None, legacy=True):
    nodes = [requirement(900)] if dependencies is None else dependencies
    return {
        "modId": int(mod_id),
        "name": f"Test Mod {mod_id}",
        "legacyModRequirementsEnabled": legacy,
        "modRequirements": {
            "nexusRequirements": {"totalCount": len(nodes), "nodes": nodes},
            "dlcRequirements": [],
            "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
        },
    }


@pytest.fixture
def api(monkeypatch):
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "resolve_numeric_game_id", Mock(return_value="42"))
        yield client


def respond(monkeypatch, api, *payloads):
    responses = []
    for payload in payloads:
        response = Mock(status_code=200)
        response.status_code = 200
        response.json.return_value = payload
        responses.append(response)
    request = Mock(side_effect=responses)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    return request


def test_batch_matches_individual_results_in_one_request(api, monkeypatch):
    first, second = mod_result("101"), mod_result("102")
    first["modRequirements"]["dlcRequirements"] = [
        {"notes": "Expansion needed", "gameExpansion": {"id": "7", "name": "Test DLC"}}
    ]
    first["modRequirements"]["modsRequiringThisMod"] = {
        "totalCount": 1,
        "nodes": [requirement(901)],
    }
    second["modRequirements"]["nexusRequirements"]["nodes"][0].update(
        modId=None,
        modName="External Tool",
        url="https://example.test/tool",
        externalRequirement=True,
    )
    request = respond(
        monkeypatch,
        api,
        {"data": {"mod_1": second, "mod_0": first}},
        {"data": {"mod": first}},
        {"data": {"mod": second}},
    )
    batch = api.get_mod_requirements_batch("test_game", ["101", "102", "101"])
    assert request.call_count == 1
    assert request.call_args.kwargs["read_only_graphql"] is True
    assert batch == {
        "101": api.get_mod_requirements("test_game", "101"),
        "102": api.get_mod_requirements("test_game", "102"),
    }
    assert len(batch["101"]["dlc_requirements"]) == 1
    assert len(batch["101"]["mods_requiring_this_mod"]) == 1
    assert batch["102"]["nexus_requirements"][0]["is_external"] is True


@pytest.mark.parametrize("kind", ["missing", "null", "wrong_id", "truncated_shape", "error"])
def test_partial_batch_does_not_accept_incomplete_alias(api, monkeypatch, kind):
    good, bad = mod_result("101"), mod_result("102")
    payload = {"data": {"mod_0": good, "mod_1": bad}}
    if kind == "missing":
        del payload["data"]["mod_1"]
    elif kind == "null":
        payload["data"]["mod_1"] = None
    elif kind == "wrong_id":
        bad["modId"] = 103
    elif kind == "truncated_shape":
        del bad["modRequirements"]["dlcRequirements"]
    else:
        payload["errors"] = [{"message": "Unavailable", "path": ["mod_1", "modRequirements"]}]
    respond(monkeypatch, api, payload)
    assert set(api.get_mod_requirements_batch("test_game", ["101", "102"])) == {"101"}


@pytest.mark.parametrize(
    "payload", [None, [], {}, {"data": None}, {"data": {}, "errors": [{"message": "Limit"}]}]
)
def test_rejected_batch_requires_individual_fallback(api, monkeypatch, payload):
    respond(monkeypatch, api, payload)
    assert api.get_mod_requirements_batch("test_game", ["101", "102"]) == {}


def test_legacy_empty_is_authoritative_without_website_request(api, monkeypatch):
    request = respond(monkeypatch, api, {"data": {"mod": mod_result("101", dependencies=[])}})
    website = Mock(side_effect=AssertionError("Website request"))
    monkeypatch.setattr(api.session, "get", website)
    result = api.get_mod_requirements("test_game", "101", allow_v3_fallback=False)
    assert result["nexus_requirements"] == []
    assert result["dlc_requirements"] == []
    assert request.call_count == 1
    website.assert_not_called()


def test_batch_preserves_v3_fallback_without_website_request(api, monkeypatch):
    v3 = Mock(
        side_effect=[
            {"nexus_requirements": [requirement(910)], "dlc_requirements": []},
            {"nexus_requirements": [], "dlc_requirements": []},
        ]
    )
    website = Mock(side_effect=AssertionError("Website request"))
    monkeypatch.setattr(api, "_fetch_v3_mod_requirements", v3)
    monkeypatch.setattr(api.session, "get", website)
    respond(
        monkeypatch,
        api,
        {
            "data": {
                "mod_0": mod_result("101", dependencies=[], legacy=False),
                "mod_1": mod_result("102", dependencies=[], legacy=True),
            }
        },
    )
    results = api.get_mod_requirements_batch("test_game", ["101", "102"])
    assert results["101"]["nexus_requirements"] == [requirement(910)]
    assert results["102"]["nexus_requirements"] == []
    assert v3.call_count == 2
    website.assert_not_called()


def test_forward_and_reverse_requirements_are_fully_paginated(api, monkeypatch):
    first, page = mod_result("101"), mod_result("101", dependencies=[requirement(902)])
    for data, reverse in ((first, 903), (page, 904)):
        data["modRequirements"]["nexusRequirements"]["totalCount"] = 2
        data["modRequirements"]["modsRequiringThisMod"] = {
            "totalCount": 2,
            "nodes": [requirement(reverse)],
        }
    request = respond(monkeypatch, api, {"data": {"mod_0": first}}, {"data": {"mod": page}})
    results = api.get_mod_requirements_batch("test_game", ["101"])
    assert [r["mod_id"] for r in results["101"]["nexus_requirements"]] == ["900", "902"]
    assert [r["mod_id"] for r in results["101"]["mods_requiring_this_mod"]] == ["903", "904"]
    assert request.call_count == 2
    assert "nexusRequirements(offset: 1, count: 100)" in request.call_args.kwargs["json"]["query"]


@pytest.mark.parametrize("failure", ["repeat", "empty", "changed_total", "error", "network"])
def test_failed_pagination_does_not_return_partial_requirements(api, monkeypatch, failure):
    first = mod_result("101")
    first["modRequirements"]["nexusRequirements"]["totalCount"] = 2
    page = deepcopy(first)
    if failure == "empty":
        page["modRequirements"]["nexusRequirements"]["nodes"] = []
    elif failure == "changed_total":
        page["modRequirements"]["nexusRequirements"]["totalCount"] = 3
    payload = {"data": {"mod": page}}
    if failure == "error":
        payload["errors"] = [{"message": "Unavailable"}]
    request = respond(monkeypatch, api, {"data": {"mod_0": first}}, payload)
    if failure == "network":
        first_response = Mock(status_code=200)
        first_response.json.return_value = {"data": {"mod_0": first}}
        request.side_effect = [first_response, requests.ConnectionError("disconnected")]
    assert api.get_mod_requirements_batch("test_game", ["101"]) == {}


def test_batch_is_bounded_and_cancellation_stops_next_request(api, monkeypatch):
    token = Event()
    response = Mock(status_code=200)

    def finish_first():
        token.set()
        return {"data": {}}

    response.json.side_effect = finish_first
    request = Mock(return_value=response)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    assert (
        api.get_mod_requirements_batch("test_game", list(range(101, 110)), cancel_token=token) == {}
    )
    assert request.call_count == 1
    assert len(request.call_args.kwargs["json"]["variables"]) == 5


def test_batch_chunks_requests_without_dropping_mods(api, monkeypatch):
    request = respond(
        monkeypatch,
        api,
        {"data": {f"mod_{index}": mod_result(str(101 + index)) for index in range(4)}},
        {"data": {"mod_0": mod_result("105")}},
    )
    results = api.get_mod_requirements_batch("test_game", list(range(101, 106)))
    assert set(results) == {str(mid) for mid in range(101, 106)}
    assert request.call_count == 2


def test_single_lookup_also_fetches_remaining_requirement_pages(api, monkeypatch):
    first, second = mod_result("101"), mod_result("101", dependencies=[requirement(902)])
    for data in (first, second):
        data["modRequirements"]["nexusRequirements"]["totalCount"] = 2
    request = respond(monkeypatch, api, {"data": {"mod": first}}, {"data": {"mod": second}})
    results = api.get_mod_requirements("test_game", "101")
    assert [item["mod_id"] for item in results["nexus_requirements"]] == ["900", "902"]
    assert request.call_count == 2


def test_pagination_distinguishes_identical_requirements_by_record_id(api, monkeypatch):
    first, second = mod_result("101"), mod_result("101")
    for data, record_id in ((first, "first"), (second, "second")):
        page = data["modRequirements"]["nexusRequirements"]
        page["totalCount"] = 2
        page["nodes"][0]["id"] = record_id
    respond(monkeypatch, api, {"data": {"mod_0": first}}, {"data": {"mod": second}})
    assert (
        len(api.get_mod_requirements_batch("test_game", ["101"])["101"]["nexus_requirements"]) == 2
    )


@pytest.mark.parametrize("error", [requests.ConnectionError("drop"), RateLimitError("quota")])
def test_transport_failures_remain_available_to_caller_fallback(api, monkeypatch, error):
    monkeypatch.setattr(api, "_request_with_backoff", Mock(side_effect=error))
    with pytest.raises(type(error)):
        api.get_mod_requirements_batch("test_game", ["101", "102"])


def sync_service(db, api, count=2):
    from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
    from tests.integration.identity_helpers import mod_identity

    mods = [
        {"mod_uid": mod_identity(db, "test_game", str(mid)), "title": f"Test Mod {mid}"}
        for mid in range(101, 101 + count)
    ]
    return RequirementsSyncService(db=db, api=api, get_local_mods_fn=lambda _: mods), mods


def test_bulk_sync_saves_both_mods_with_one_request(api, monkeypatch, isolated_db):
    service, mods = sync_service(isolated_db, api)
    request = respond(
        monkeypatch,
        api,
        {
            "data": {
                "mod_0": mod_result("101"),
                "mod_1": mod_result("102"),
            }
        },
    )
    progress = Mock()
    assert service.fetch_all_requirements("test_game", progress_cb=progress) == (2, 0, [])
    assert request.call_count == 1
    assert progress.call_count == 2
    for mod in mods:
        rows = isolated_db.get_mod_requirements("test_game", mod["mod_uid"])
        assert len(rows) == 1
        assert rows[0]["req_mod_name"] == "Dependency 900"
        assert isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"])


def test_bulk_sync_retries_only_missing_alias(api, monkeypatch, isolated_db):
    service, mods = sync_service(isolated_db, api)
    request = respond(
        monkeypatch,
        api,
        {"data": {"mod_0": mod_result("101"), "mod_1": None}},
        {"data": {"mod": mod_result("102")}},
    )
    assert service.fetch_missing_requirements("test_game") == (2, 0, [])
    assert request.call_count == 2
    assert request.call_args.kwargs["json"]["variables"]["modId"] == "102"
    assert all(isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"]) for mod in mods)


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("drop"), ValueError("bad JSON"), RateLimitError("quota")]
)
def test_bulk_sync_falls_back_after_batch_failure(api, monkeypatch, isolated_db, error):
    service, mods = sync_service(isolated_db, api)
    responses = [Mock(status_code=200), Mock(status_code=200)]
    for response, mid in zip(responses, ["101", "102"], strict=True):
        response.json.return_value = {"data": {"mod": mod_result(mid)}}
    request = Mock(side_effect=[error, *responses])
    monkeypatch.setattr(api, "_request_with_backoff", request)
    assert service.fetch_all_requirements("test_game") == (2, 0, [])
    assert request.call_count == 3
    assert all(isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"]) for mod in mods)


def test_failed_individual_fallback_preserves_saved_requirements(api, monkeypatch, isolated_db):
    from tests.integration.identity_helpers import mod_identity

    service, mods = sync_service(isolated_db, api)
    uid = mods[1]["mod_uid"]
    isolated_db.save_mod_requirements(
        "test_game",
        uid,
        [
            {
                "req_mod_uid": mod_identity(isolated_db, "test_game", "950"),
                "req_mod_name": "Saved dependency",
                "url": "https://example.test/saved",
            }
        ],
        [],
    )
    first_response = Mock(status_code=200)
    first_response.json.return_value = {"data": {"mod_0": mod_result("101")}}
    monkeypatch.setattr(
        api,
        "_request_with_backoff",
        Mock(side_effect=[first_response, requests.ConnectionError("drop")]),
    )
    assert service.fetch_all_requirements("test_game") == (1, 1, ["Test Mod 102"])
    assert (
        isolated_db.get_mod_requirements("test_game", uid)[0]["req_mod_name"] == "Saved dependency"
    )


def test_cooldown_skips_network_work_and_existing_data_survives(api, monkeypatch, isolated_db):
    service, mods = sync_service(isolated_db, api)
    uid = mods[0]["mod_uid"]
    isolated_db.save_mod_requirements("test_game", uid, [], [])
    api.record_action(f"req_fetch:test_game:{uid}")
    request = respond(monkeypatch, api, {"data": {"mod": mod_result("102")}})
    assert service.fetch_all_requirements("test_game") == (2, 0, [])
    assert request.call_count == 1
    assert isolated_db.get_mod_requirements("test_game", uid) == []


def test_cancelled_bulk_sync_does_not_fetch_or_store(api, monkeypatch, isolated_db):
    service, mods = sync_service(isolated_db, api)
    token = Event()
    token.set()
    request = respond(monkeypatch, api)
    assert service.fetch_all_requirements("test_game", cancel_token=token) == (0, 0, [])
    request.assert_not_called()
    assert not any(
        isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"]) for mod in mods
    )


@pytest.mark.parametrize("error_number", [errno.ENOSPC, errno.EACCES])
def test_bulk_storage_failure_does_not_mark_mods_synced(
    api, monkeypatch, isolated_db, error_number
):
    service, mods = sync_service(isolated_db, api)
    respond(
        monkeypatch,
        api,
        {
            "data": {
                "mod_0": mod_result("101"),
                "mod_1": mod_result("102"),
            }
        },
    )
    monkeypatch.setattr(
        isolated_db, "save_mod_requirements", Mock(side_effect=OSError(error_number, "failed"))
    )
    successful, failed, names = service.fetch_all_requirements("test_game")
    assert (successful, failed) == (0, 2)
    assert set(names) == {mod["title"] for mod in mods}
    assert not any(
        isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"]) for mod in mods
    )
    assert all(api.is_action_allowed(f"req_fetch:test_game:{mod['mod_uid']}") for mod in mods)


def test_unknown_identity_does_not_abort_other_mods(api, monkeypatch, isolated_db):
    from uuid import uuid4

    service, mods = sync_service(isolated_db, api)
    orphan = {"mod_uid": str(uuid4()), "title": "Unknown Mod"}
    respond(
        monkeypatch,
        api,
        {
            "data": {
                "mod_0": mod_result("101"),
                "mod_1": mod_result("102"),
            }
        },
    )
    assert service._run_parallel_requirements_sync("test_game", [orphan, *mods]) == (
        2,
        1,
        ["Unknown Mod"],
    )
    assert all(isolated_db.has_mod_requirements_synced("test_game", mod["mod_uid"]) for mod in mods)


@pytest.mark.parametrize(
    "failure", ["partial_error", "missing_count", "missing_name", "missing_dlc", "duplicate_ids"]
)
def test_individual_batch_fallback_does_not_overwrite_requirements_with_partial_data(
    api, monkeypatch, isolated_db, failure
):
    from tests.integration.identity_helpers import mod_identity

    service, mods = sync_service(isolated_db, api)
    uid = mods[1]["mod_uid"]
    required_uid = mod_identity(isolated_db, "test_game", "950")
    isolated_db.save_mod_requirements(
        "test_game", uid, [{"req_mod_uid": required_uid, "req_mod_name": "Saved"}], []
    )
    with isolated_db.get_connection() as conn:
        conn.execute("UPDATE mod_requirements_sync SET synced_timestamp = 1")
    bad = mod_result("102")
    payload = {"data": {"mod": bad}}
    if failure == "partial_error":
        payload["errors"] = [
            {"message": "Incomplete list", "path": ["mod", "modRequirements", "nexusRequirements"]}
        ]
    elif failure == "missing_count":
        del bad["modRequirements"]["nexusRequirements"]["totalCount"]
    elif failure == "missing_name":
        bad["name"] = None
        bad["modRequirements"]["nexusRequirements"]["totalCount"] = 2
    elif failure == "missing_dlc":
        del bad["modRequirements"]["dlcRequirements"]
    else:
        bad["modRequirements"]["nexusRequirements"] = {
            "totalCount": 2,
            "nodes": [
                dict(requirement(900), id="duplicate"),
                dict(requirement(901), id="duplicate"),
            ],
        }
    request = respond(monkeypatch, api, {"data": {"mod_0": mod_result("101")}}, payload)
    assert service.fetch_all_requirements("test_game") == (1, 1, ["Test Mod 102"])
    assert request.call_count == 2
    assert [r["req_mod_uid"] for r in isolated_db.get_mod_requirements("test_game", uid)] == [
        required_uid
    ]
    assert api.is_action_allowed(f"req_fetch:test_game:{uid}")
    with isolated_db.get_connection() as conn:
        assert (
            conn.execute(
                "SELECT synced_timestamp FROM mod_requirements_sync WHERE mod_uid = ?", (uid,)
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("payload", [None, [], {"data": None}, {"data": {"mod": None}}])
def test_individual_requirements_lookup_rejects_absent_data(api, monkeypatch, payload):
    request = respond(monkeypatch, api, payload)
    with pytest.raises(ValueError):
        api.get_mod_requirements("test_game", "101")
    assert request.call_count == 1


def test_error_in_unused_field_preserves_complete_legacy_requirements(api, monkeypatch):
    payload = {
        "data": {"mod": mod_result("101", dependencies=[], legacy=True)},
        "errors": [{"message": "Unavailable summary", "path": ["mod", "summary"]}],
    }
    respond(monkeypatch, api, payload)
    website = Mock(side_effect=AssertionError("Website requested"))
    monkeypatch.setattr(api.session, "get", website)
    result = api.get_mod_requirements("test_game", "101", allow_v3_fallback=False)
    assert result["nexus_requirements"] == []
    website.assert_not_called()


@pytest.mark.parametrize("exceeds_budget", [False, True])
def test_pagination_accepts_complete_final_allowed_page(api, monkeypatch, exceeds_budget):
    from dunamodmanager.core.api.endpoints import requirements

    monkeypatch.setattr(requirements, "_MAX_REQUIREMENT_PAGE_REQUESTS", 2)
    total = 4 if exceeds_budget else 3
    pages = [mod_result("101", dependencies=[requirement(mid)]) for mid in (900, 901, 902)]
    for page in pages:
        page["modRequirements"]["nexusRequirements"]["totalCount"] = total
    request = respond(monkeypatch, api, *({"data": {"mod": page}} for page in pages))
    if exceeds_budget:
        with pytest.raises(ValueError, match="request budget"):
            api.get_mod_requirements("test_game", "101")
    else:
        assert len(api.get_mod_requirements("test_game", "101")["nexus_requirements"]) == 3
    assert request.call_count == 3


def test_progress_cancellation_stops_remaining_group_storage(api, monkeypatch, isolated_db):
    service, mods = sync_service(isolated_db, api, count=4)
    request = respond(
        monkeypatch, api, {"data": {f"mod_{i}": mod_result(str(101 + i)) for i in range(4)}}
    )
    token = Event()
    progress = []

    def cancel_after_first(current, total, title):
        progress.append((current, total, title))
        token.set()

    assert service.fetch_all_requirements(
        "test_game", progress_cb=cancel_after_first, max_workers=1, cancel_token=token
    ) == (1, 0, [])
    assert request.call_count == 1
    assert progress == [(1, 4, "Test Mod 101")]
    assert isolated_db.has_mod_requirements_synced("test_game", mods[0]["mod_uid"])
    assert not any(
        isolated_db.has_mod_requirements_synced("test_game", m["mod_uid"]) for m in mods[1:]
    )


def test_legacy_golden_fields_are_preserved(api, monkeypatch):
    data = mod_result(
        "101",
        dependencies=[
            {
                "id": "record-a",
                "gameId": "72",
                "modId": "902",
                "modName": "工具 & Helper",
                "notes": "Optional <component> & notes",
                "url": "https://www.nexusmods.com/other_test_game/mods/902",
                "externalRequirement": False,
            },
            {
                "id": "record-b",
                "gameId": "42",
                "modId": "903",
                "modName": "工具 & Helper",
                "notes": None,
                "url": "",
                "externalRequirement": False,
            },
        ],
    )
    data["modRequirements"]["dlcRequirements"] = [
        {
            "notes": "Expansion & extras",
            "gameExpansion": {"id": "7", "name": "扩展"},
        }
    ]
    respond(monkeypatch, api, {"data": {"mod": data}})
    result = api.get_mod_requirements("test_game", "101")
    assert result == {
        "game_id": "42",
        "mod_id": "101",
        "mod_name": "Test Mod 101",
        "legacy_enabled": True,
        "nexus_requirements": [
            {
                "record_id": "record-a",
                "game_id": "72",
                "mod_id": "902",
                "mod_name": "工具 & Helper",
                "notes": "Optional <component> & notes",
                "url": "https://www.nexusmods.com/other_test_game/mods/902",
                "is_external": False,
            },
            {
                "record_id": "record-b",
                "game_id": "42",
                "mod_id": "903",
                "mod_name": "工具 & Helper",
                "notes": "",
                "url": "",
                "is_external": False,
            },
        ],
        "dlc_requirements": [{"dlc_id": "7", "dlc_name": "扩展", "notes": "Expansion & extras"}],
        "mods_requiring_this_mod": [],
    }


@pytest.mark.parametrize("failure", ["partial", "errors", "v3_http", "timeout", 401, 403, 429, 500])
def test_unavailable_refresh_preserves_complete_saved_rows(api, monkeypatch, isolated_db, failure):
    service, mods = sync_service(isolated_db, api, count=1)
    uid = mods[0]["mod_uid"]
    data = mod_result("101")
    respond(monkeypatch, api, {"data": {"mod": data}})
    assert "error" not in service.fetch_and_store_mod_requirements(
        "test_game", uid, bypass_cooldown=True
    )
    before = isolated_db.get_mod_requirements("test_game", uid)
    assert before
    payload = {"data": {"mod": deepcopy(data)}}
    if failure == "partial":
        del payload["data"]["mod"]["modRequirements"]["dlcRequirements"]
    elif failure == "errors":
        payload["errors"] = [{"message": "incomplete"}]
    elif failure == "v3_http":
        payload["data"]["mod"] = mod_result("101", dependencies=[], legacy=False)
    if failure == "v3_http":
        gql_resp = Mock(status_code=200)
        gql_resp.json.return_value = payload
        v3_resp = Mock(status_code=500)
        request = Mock(side_effect=[gql_resp, v3_resp])
        monkeypatch.setattr(api, "_request_with_backoff", request)
    else:
        request = respond(monkeypatch, api, payload)
        if failure == "timeout":
            request.side_effect = requests.Timeout("timeout")
        elif isinstance(failure, int):
            request.side_effect = None
            request.return_value = Mock(status_code=failure)
    result = service.fetch_and_store_mod_requirements("test_game", uid, bypass_cooldown=True)
    assert result["error"]
    assert isolated_db.get_mod_requirements("test_game", uid) == before
