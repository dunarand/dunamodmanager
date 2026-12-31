"""Download lookups share HTTP work while retaining independently complete portions."""

from copy import deepcopy
from threading import Event
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.transport import RateLimitError
from tests.nexus_payloads import graphql_metadata as metadata
from tests.nexus_payloads import requirement_node as requirement
from tests.nexus_payloads import requirements_mod_result as mod_result
from tests.nexus_payloads import rest_metadata


def complete(mid):
    return dict(metadata(mid), **mod_result(mid))


@pytest.fixture
def api(monkeypatch):
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "resolve_numeric_game_id", Mock(return_value="42"))
        yield client


def respond(monkeypatch, api, *payloads):
    responses = []
    for payload in payloads:
        response = Mock(status_code=200)
        response.json.return_value = payload
        responses.append(response)
    request = Mock(side_effect=responses)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    return request


def test_combined_batch_matches_separate_complete_lookups(api, monkeypatch):
    first, second = complete("101"), complete("102")
    first["modRequirements"]["dlcRequirements"] = [
        {"notes": "Required", "gameExpansion": {"id": "7", "name": "Test DLC"}}
    ]
    second["modRequirements"]["nexusRequirements"]["nodes"][0].update(
        gameId="84", modId="900", url="https://example.test/dependency"
    )
    second["modRequirements"]["modsRequiringThisMod"] = {
        "totalCount": 1,
        "nodes": [requirement(901)],
    }
    request = respond(
        monkeypatch,
        api,
        {"data": {"mod_0": first, "mod_1": second}},
        {"data": {"mod_0": first, "mod_1": second}},
        {"data": {"mod_0": first, "mod_1": second}},
    )
    combined = api.get_mod_download_info_batch("test_game", [101, "102", "101"])
    assert request.call_count == 1
    meta = api.get_mod_metadata_batch("test_game", ["101", "102"])
    req = api.get_mod_requirements_batch("test_game", ["101", "102"])
    assert combined == {mid: {"metadata": meta[mid], "requirements": req[mid]} for mid in meta}
    assert combined["102"]["requirements"]["nexus_requirements"][0]["game_id"] == "84"
    assert request.call_count == 3


@pytest.mark.parametrize(
    ("path", "retained"),
    [
        (["modRequirements"], "metadata"),
        (["author"], "requirements"),
        (["modCategory", "categoryId"], "requirements"),
        (["legacyModRequirementsEnabled"], "metadata"),
    ],
)
def test_nested_error_only_rejects_affected_portion(api, monkeypatch, path, retained):
    respond(
        monkeypatch,
        api,
        {
            "data": {"mod_0": complete("101"), "mod_1": complete("102")},
            "errors": [{"path": ["mod_0", *path], "message": "Unavailable"}],
        },
    )
    result = api.get_mod_download_info_batch("test_game", ["101", "102"])
    assert set(result["101"]) == {retained}
    assert set(result["102"]) == {"metadata", "requirements"}


@pytest.mark.parametrize("path", [[], ["modId"], ["name"], ["gameId"]])
def test_identity_or_parent_error_rejects_both_portions(api, monkeypatch, path):
    respond(
        monkeypatch,
        api,
        {
            "data": {"mod_0": complete("101")},
            "errors": [{"path": ["mod_0", *path], "message": "Unavailable"}],
        },
    )
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {}


@pytest.mark.parametrize(
    "payload", [None, [], {}, {"data": None}, {"data": {"mod_0": complete("101")}, "errors": [{}]}]
)
def test_invalid_response_is_not_empty_success(api, monkeypatch, payload):
    respond(monkeypatch, api, payload)
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {}


@pytest.mark.parametrize("field", ["gameId", "modId"])
def test_wrong_identity_does_not_contaminate_either_portion(api, monkeypatch, field):
    data = complete("101")
    data[field] = 999
    respond(monkeypatch, api, {"data": {"mod_0": data}})
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {}


def test_malformed_requirements_preserve_valid_metadata(api, monkeypatch):
    data = complete("101")
    del data["modRequirements"]["dlcRequirements"]
    respond(monkeypatch, api, {"data": {"mod_0": data}})
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {
        "101": {"metadata": rest_metadata("101")}
    }


def test_portion_masks_only_fetch_requested_information(api, monkeypatch):
    request = respond(
        monkeypatch, api, {"data": {"mod_0": complete("101"), "mod_1": complete("102")}}
    )
    result = api.get_mod_download_info_batch(
        "test_game", ["101", "102", "103"], metadata_ids={"101"}, requirement_ids={"102"}
    )
    assert set(result["101"]) == {"metadata"}
    assert set(result["102"]) == {"requirements"}
    assert set(result) == {"101", "102"}
    body = request.call_args.kwargs["json"]
    assert set(body["variables"].values()) == {"42", "101", "102"}
    first_query, second_query = body["query"].split("mod_1:")
    assert "modRequirements" not in first_query
    assert "adultContent" not in second_query


def test_no_portions_and_pre_cancelled_work_make_no_request(api, monkeypatch):
    request = respond(monkeypatch, api)
    assert (
        api.get_mod_download_info_batch(
            "test_game", ["101"], metadata_ids=set(), requirement_ids=set()
        )
        == {}
    )
    token = Event()
    token.set()
    assert api.get_mod_download_info_batch("test_game", ["101"], cancel_token=token) == {}
    request.assert_not_called()
    api.resolve_numeric_game_id.assert_not_called()


def test_batches_are_bounded_and_deduplicated(api, monkeypatch):
    ids = [str(mid) for mid in range(101, 110)]
    request = respond(
        monkeypatch,
        api,
        *[
            {"data": {f"mod_{i}": complete(mid) for i, mid in enumerate(ids[start : start + 4])}}
            for start in range(0, len(ids), 4)
        ],
    )
    result = api.get_mod_download_info_batch("test_game", [*ids, *ids])
    assert set(result) == set(ids)
    assert request.call_count == 3
    for call in request.call_args_list:
        assert len(call.kwargs["json"]["variables"]) <= 5
        assert call.kwargs["read_only_graphql"] is True


def test_complete_empty_requirements_keep_v3_fallback(api, monkeypatch):
    data = complete("101")
    data["modRequirements"]["nexusRequirements"] = {"totalCount": 0, "nodes": []}
    respond(monkeypatch, api, {"data": {"mod_0": data}})
    fallback = Mock(return_value={"nexus_requirements": [], "dlc_requirements": []})
    monkeypatch.setattr(api, "_fetch_v3_mod_requirements", fallback)
    result = api.get_mod_download_info_batch("test_game", ["101"])
    assert result["101"]["requirements"]["nexus_requirements"] == []
    fallback.assert_called_once_with("test_game", "101")


@pytest.mark.parametrize(
    "error", [requests.ConnectionError("Disconnected"), RateLimitError("Wait")]
)
def test_operational_requirement_failure_retains_metadata_without_semantic_miss(
    api, monkeypatch, error
):
    data = complete("101")
    data["modRequirements"]["nexusRequirements"] = {"totalCount": 0, "nodes": []}
    request = respond(monkeypatch, api, {"data": {"mod_0": data}})
    monkeypatch.setattr(api, "_fetch_v3_mod_requirements", Mock(side_effect=error))
    result = api.get_mod_download_info_batch("test_game", ["101"])
    assert result["101"]["metadata"] == rest_metadata("101")
    assert result["101"]["errors"] == {"requirements": error}
    assert "requirements" not in result["101"]
    assert request.call_count == 1


def test_forward_and_reverse_pages_are_complete_before_success(api, monkeypatch):
    data = complete("101")
    data["modRequirements"]["nexusRequirements"]["totalCount"] = 2
    data["modRequirements"]["modsRequiringThisMod"] = {"totalCount": 2, "nodes": [requirement(901)]}
    page = deepcopy(data)
    page["modRequirements"]["nexusRequirements"]["nodes"] = [requirement(902)]
    page["modRequirements"]["modsRequiringThisMod"]["nodes"] = [requirement(903)]
    request = respond(monkeypatch, api, {"data": {"mod_0": data}}, {"data": {"mod": page}})
    result = api.get_mod_download_info_batch("test_game", ["101"])["101"]["requirements"]
    assert [row["mod_id"] for row in result["nexus_requirements"]] == ["900", "902"]
    assert [row["mod_id"] for row in result["mods_requiring_this_mod"]] == ["901", "903"]
    assert request.call_count == 2


def test_cancellation_after_response_stops_next_batch_and_application(api, monkeypatch):
    token = Event()
    request = respond(monkeypatch, api, {"data": {"mod_0": complete("101")}})
    response = request.side_effect.__next__()

    def cancelled_response(*args, **kwargs):
        token.set()
        return response

    request.side_effect = cancelled_response
    assert (
        api.get_mod_download_info_batch(
            "test_game", [str(mid) for mid in range(101, 110)], cancel_token=token
        )
        == {}
    )
    assert request.call_count == 1


def test_transport_exhaustion_preserves_prior_chunks_and_stops_unsent_work(api, monkeypatch):
    ids = [str(mid) for mid in range(101, 110)]
    response = Mock(status_code=200)
    response.json.return_value = {
        "data": {f"mod_{i}": complete(mid) for i, mid in enumerate(ids[:4])}
    }
    error = requests.ConnectionError("Disconnected")
    request = Mock(side_effect=[response, error])
    monkeypatch.setattr(api, "_request_with_backoff", request)
    result = api.get_mod_download_info_batch("test_game", ids)
    assert all(set(result[mid]) == {"metadata", "requirements"} for mid in ids[:4])
    assert all(
        result[mid] == {"errors": {"metadata": error, "requirements": error}} for mid in ids[4:]
    )
    assert request.call_count == 2


@pytest.mark.parametrize("status", [400, 413, 422])
def test_rejected_combined_shape_preserves_completed_chunks_and_marks_unsent_ids(
    api, monkeypatch, status
):
    ids = [str(mid) for mid in range(101, 110)]
    successful = Mock(status_code=200)
    successful.json.return_value = {
        "data": {f"mod_{index}": complete(mid) for index, mid in enumerate(ids[:4])}
    }
    rejected = requests.Response()
    rejected.status_code = status
    request = Mock(side_effect=[successful, rejected])
    monkeypatch.setattr(api, "_request_with_backoff", request)
    result = api.get_mod_download_info_batch("test_game", ids)
    assert all(set(result[mid]) == {"metadata", "requirements"} for mid in ids[:4])
    assert all(result[mid] == {"unsupported": True} for mid in ids[4:])
    assert request.call_count == 2


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_auth_quota_and_server_failures_do_not_select_compatibility_mode(api, monkeypatch, status):
    response = requests.Response()
    response.status_code = status
    request = Mock(return_value=response)
    monkeypatch.setattr(api, "_request_with_backoff", request)
    result = api.get_mod_download_info_batch("test_game", ["101", "102"])
    assert set(result) == {"101", "102"}
    for portions in result.values():
        assert "unsupported" not in portions
        assert set(portions["errors"]) == {"metadata", "requirements"}
        assert portions["errors"]["metadata"].response.status_code == status
    request.assert_called_once()


def test_explicit_graphql_validation_failure_marks_entire_remaining_collection_unsupported(
    api, monkeypatch
):
    ids = [str(mid) for mid in range(101, 110)]
    request = respond(
        monkeypatch,
        api,
        {
            "errors": [
                {"message": "Shape rejected", "extensions": {"code": "GRAPHQL_VALIDATION_FAILED"}}
            ]
        },
    )
    assert api.get_mod_download_info_batch("test_game", ids) == {
        mid: {"unsupported": True} for mid in ids
    }
    request.assert_called_once()


@pytest.mark.parametrize("extensions", [{}, {"code": "UNKNOWN"}, {"code": "UNAUTHENTICATED"}, None])
def test_root_error_messages_alone_do_not_classify_shape_as_unsupported(
    api, monkeypatch, extensions
):
    respond(
        monkeypatch, api, {"errors": [{"message": "Validation failed", "extensions": extensions}]}
    )
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {}


@pytest.mark.parametrize(
    "json_error",
    [
        requests.exceptions.JSONDecodeError("Expecting value", "", 0),
        ValueError("Truncated response body"),
    ],
)
def test_malformed_json_on_later_chunk_preserves_prior_chunks_and_records_errors(
    api, monkeypatch, json_error
):
    ids = [str(mid) for mid in range(101, 110)]
    valid_chunk = Mock(status_code=200)
    valid_chunk.json.return_value = {
        "data": {f"mod_{i}": complete(mid) for i, mid in enumerate(ids[:4])}
    }
    broken_chunk = Mock(status_code=200)
    broken_chunk.json.side_effect = json_error
    request = Mock(side_effect=[valid_chunk, broken_chunk])
    monkeypatch.setattr(api, "_request_with_backoff", request)

    result = api.get_mod_download_info_batch("test_game", ids)

    assert all(set(result[mid]) == {"metadata", "requirements"} for mid in ids[:4])
    assert all(
        result[mid] == {"errors": {"metadata": json_error, "requirements": json_error}}
        for mid in ids[4:]
    )
    assert request.call_count == 2


def test_explicit_null_graphql_errors_is_accepted(api, monkeypatch):
    respond(monkeypatch, api, {"data": {"mod_0": complete("101")}, "errors": None})
    result = api.get_mod_download_info_batch("test_game", ["101"])
    assert set(result["101"]) == {"metadata", "requirements"}


@pytest.mark.parametrize("invalid_errors", ["", 123, {}, False])
def test_non_list_graphql_errors_are_rejected(api, monkeypatch, invalid_errors):
    respond(monkeypatch, api, {"data": {"mod_0": complete("101")}, "errors": invalid_errors})
    assert api.get_mod_download_info_batch("test_game", ["101"]) == {}


def _http_error(status: int) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"HTTP {status}", response=response)


@pytest.mark.parametrize(
    "error",
    [
        RateLimitError("Rate limited"),
        _http_error(401),
        _http_error(403),
        _http_error(429),
        _http_error(503),
        requests.ConnectionError("Disconnected"),
    ],
)
def test_global_requirement_pagination_failure_aborts_early_and_preserves_metadata(
    api, monkeypatch, error
):
    ids = [str(mid) for mid in range(101, 107)]
    paginated = complete("102")
    paginated["modRequirements"]["nexusRequirements"]["totalCount"] = 2
    chunk1 = Mock(status_code=200)
    chunk1.json.return_value = {
        "data": {
            "mod_0": complete("101"),
            "mod_1": paginated,
            "mod_2": complete("103"),
            "mod_3": complete("104"),
        }
    }
    request = Mock(side_effect=[chunk1, error])
    monkeypatch.setattr(api, "_request_with_backoff", request)

    result = api.get_mod_download_info_batch(
        "test_game",
        ids,
        metadata_ids={"101", "102", "103", "105"},
        requirement_ids={"101", "102", "104", "105", "106"},
    )

    assert set(result["101"]) == {"metadata", "requirements"}
    assert result["102"]["metadata"] == rest_metadata("102")
    assert result["102"]["errors"] == {"requirements": error}
    assert "requirements" not in result["102"]
    assert result["103"] == {"errors": {"metadata": error}}
    assert result["104"] == {"errors": {"requirements": error}}
    assert result["105"] == {"errors": {"metadata": error, "requirements": error}}
    assert result["106"] == {"errors": {"requirements": error}}
    assert request.call_count == 2


@pytest.mark.parametrize("status", [404, 410])
def test_per_mod_missing_requirement_error_does_not_abort_remaining_mods(api, monkeypatch, status):
    ids = [str(mid) for mid in range(101, 106)]
    first = complete("101")
    first["modRequirements"]["nexusRequirements"] = {"totalCount": 0, "nodes": []}
    chunk1 = {
        "data": {
            "mod_0": first,
            "mod_1": complete("102"),
            "mod_2": complete("103"),
            "mod_3": complete("104"),
        }
    }
    chunk2 = {"data": {"mod_0": complete("105")}}
    request = respond(monkeypatch, api, chunk1, chunk2)
    missing_error = _http_error(status)
    monkeypatch.setattr(api, "_fetch_v3_mod_requirements", Mock(side_effect=missing_error))

    result = api.get_mod_download_info_batch("test_game", ids)

    assert result["101"]["metadata"] == rest_metadata("101")
    assert result["101"]["errors"] == {"requirements": missing_error}
    assert "requirements" not in result["101"]
    assert all(set(result[mid]) == {"metadata", "requirements"} for mid in ids[1:])
    assert request.call_count == 2
