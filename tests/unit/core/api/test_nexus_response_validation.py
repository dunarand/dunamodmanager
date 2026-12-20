"""Untrusted Nexus snapshots cannot replace last-known-good library records."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.api.endpoints.requirements import RequirementsEndpoint
from dunamodmanager.core.api.validation import validate_mod_files, validate_mod_metadata
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
from tests.nexus_payloads import nexus_file, nexus_files_snapshot, nexus_metadata


def identity(db, mod_id):
    return db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, mod_id)
    )


@pytest.mark.parametrize("field", list(nexus_metadata()))
def test_missing_metadata_field_does_not_replace_repair_candidate(isolated_db, field):
    mod = identity(isolated_db, "101")
    cached = nexus_metadata(category_id=None)
    isolated_db.save_mod_metadata("test_game", mod.mod_uid, cached)
    bad = nexus_metadata(name="Partial")
    del bad[field]
    client = SimpleNamespace(get_mod=lambda *_: bad)
    result = mod_metadata_sync._fetch_single_mod_metadata(
        "test_game", client, (mod.mod_uid, True, False, cached, [nexus_file()]), mod
    )
    assert isinstance(result[-1], ValueError)
    assert (
        mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
        == mod_metadata_sync.ModCheckStatus.FAILED
    )
    assert (
        dict(isolated_db.get_mod_metadata("test_game", mod.mod_uid))["description"]
        == cached["description"]
    )
    assert isolated_db.get_mod_metadata("test_game", mod.mod_uid)["name"] == cached["name"]


@pytest.mark.parametrize("field", [field for field in nexus_file() if field != "file_name"])
def test_partial_file_snapshot_cannot_replace_cached_files_or_chain(isolated_db, field):
    mod = identity(isolated_db, "101")
    cached = nexus_metadata()
    files = nexus_files_snapshot([nexus_file(file_id=2)], [{"old_file_id": 1, "new_file_id": 2}])
    isolated_db.save_mod_metadata("test_game", mod.mod_uid, cached)
    isolated_db.save_mod_files("test_game", mod.mod_uid, files["files"], files["file_updates"])
    bad = deepcopy(files)
    del bad["files"][0][field]
    before = [dict(row) for row in isolated_db.get_mod_files_all("test_game", mod.mod_uid)]
    client = SimpleNamespace(get_mod_files=lambda *_: bad)
    result = mod_metadata_sync._fetch_single_mod_metadata(
        "test_game", client, (mod.mod_uid, False, True, cached, files["files"]), mod
    )
    assert isinstance(result[-1], ValueError)
    mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
    assert [dict(row) for row in isolated_db.get_mod_files_all("test_game", mod.mod_uid)] == before
    assert isolated_db.get_latest_file_in_update_chain("test_game", mod.mod_uid, "1") == "2"


@pytest.mark.parametrize(
    "bad",
    [
        {"files": [nexus_file()]},
        {"files": [{}], "file_updates": []},
        {"files": [nexus_file(), nexus_file()], "file_updates": []},
        nexus_files_snapshot([{"file_id": True}]),
        {"files": [nexus_file()], "file_updates": [{"old_file_id": 1, "new_file_id": 2}]},
        {"files": [nexus_file()], "file_updates": None},
    ],
)
def test_invalid_file_collections_are_rejected(bad):
    with pytest.raises(ValueError):
        validate_mod_files(bad)


def test_explicit_nullable_metadata_fields_are_retained_and_identity_is_checked():
    payload = nexus_metadata(
        author=None,
        description=None,
        picture_url=None,
        version=None,
        category_id=None,
        updated_timestamp=None,
        mod_id=101,
        domain_name="test_game",
    )
    assert validate_mod_metadata(payload, game_domain="test_game", mod_id="101") == payload
    for change in (
        {"mod_id": 102},
        {"domain_name": "other_game"},
        {"contains_adult_content": "false"},
    ):
        with pytest.raises(ValueError):
            validate_mod_metadata({**payload, **change}, game_domain="test_game", mod_id="101")


def v3_responses():
    return [
        {"data": {"mod_files": [{"id": "file-1", "is_active": True, "versions_count": 1}]}},
        {"data": {"versions": [{"id": "version-1", "category": "main", "is_primary": True}]}},
        {
            "dependency_definitions": [
                {
                    "id": "definition-1",
                    "ranges": [
                        {
                            "target_mod_file": {
                                "mod": {
                                    "game_scoped_id": "900",
                                    "name": "Dependency",
                                    "game": {"id": "42", "domain_name": "test_game"},
                                }
                            }
                        }
                    ],
                }
            ],
            "dlc_dependency_definitions": [
                {"id": "dlc-definition-1", "dlc_targets": [{"dlc_id": "7", "name": "Expansion"}]}
            ],
        },
    ]


@pytest.mark.parametrize(
    "failure",
    [
        "files_data",
        "files",
        "active",
        "versions_data",
        "versions",
        "count",
        "definitions",
        "ranges",
        "target",
        "target_game",
        "dlc_definitions",
        "dlc_targets",
        "dlc_name",
    ],
)
def test_incomplete_v3_fallback_retains_cached_dependencies(isolated_db, failure):
    parent, dep = identity(isolated_db, "101"), identity(isolated_db, "900")
    isolated_db.save_mod_requirements(
        "test_game",
        parent.mod_uid,
        [{"req_mod_uid": dep.mod_uid}],
        [{"dlc_id": "8", "dlc_name": "Old Expansion"}],
    )
    payloads = v3_responses()
    if failure == "files_data":
        payloads[0] = {}
    elif failure == "files":
        del payloads[0]["data"]["mod_files"]
    elif failure == "active":
        del payloads[0]["data"]["mod_files"][0]["is_active"]
    elif failure == "versions_data":
        payloads[1] = {}
    elif failure == "versions":
        del payloads[1]["data"]["versions"]
    elif failure == "count":
        payloads[1]["data"]["versions"] = []
    elif failure == "definitions":
        del payloads[2]["dependency_definitions"]
    elif failure == "ranges":
        del payloads[2]["dependency_definitions"][0]["ranges"]
    elif failure == "target":
        del payloads[2]["dependency_definitions"][0]["ranges"][0]["target_mod_file"]
    elif failure == "target_game":
        del payloads[2]["dependency_definitions"][0]["ranges"][0]["target_mod_file"]["mod"]["game"]
    elif failure == "dlc_definitions":
        del payloads[2]["dlc_dependency_definitions"]
    elif failure == "dlc_targets":
        del payloads[2]["dlc_dependency_definitions"][0]["dlc_targets"]
    else:
        del payloads[2]["dlc_dependency_definitions"][0]["dlc_targets"][0]["name"]
    client = SimpleNamespace(resolve_numeric_game_id=lambda _: "42")
    client._request_with_backoff = Mock(
        side_effect=[
            SimpleNamespace(status_code=200, json=lambda value=value: value) for value in payloads
        ]
    )
    endpoint = RequirementsEndpoint(client)
    client.get_mod_requirements = lambda *_args, **_kwargs: endpoint._fetch_v3_mod_requirements(
        "test_game", "101"
    )
    result = RequirementsSyncService(db=isolated_db, api=client).fetch_and_store_mod_requirements(
        "test_game", parent.mod_uid
    )
    assert result.get("error")
    assert (
        isolated_db.get_mod_requirements("test_game", parent.mod_uid)[0]["req_mod_uid"]
        == dep.mod_uid
    )
    assert isolated_db.get_mod_dlc_requirements("test_game", parent.mod_uid)[0]["dlc_id"] == "8"


def test_v3_fallback_preserves_current_dlc_schema_and_foreign_game():
    payloads = v3_responses()
    payloads[2]["dependency_definitions"][0]["ranges"][0]["target_mod_file"]["mod"]["game"] = {
        "id": "43",
        "domain_name": "other_game",
    }
    client = SimpleNamespace(
        resolve_numeric_game_id=lambda _: "42",
        _request_with_backoff=Mock(
            side_effect=[
                SimpleNamespace(status_code=200, json=lambda value=value: value)
                for value in payloads
            ]
        ),
    )
    data = RequirementsEndpoint(client)._fetch_v3_mod_requirements("test_game", "101")
    assert data["nexus_requirements"][0]["game_id"] == "43"
    assert data["nexus_requirements"][0]["url"] == "https://www.nexusmods.com/other_game/mods/900"
    assert data["dlc_requirements"] == [{"dlc_id": "7", "dlc_name": "Expansion", "notes": ""}]


def test_foreign_requirement_without_url_stays_unresolved_and_stable(isolated_db):
    parent, local = identity(isolated_db, "101"), identity(isolated_db, "900")
    data = {
        "game_id": "42",
        "nexus_requirements": [
            {
                "mod_id": "900",
                "game_id": "43",
                "mod_name": "Foreign Dependency",
                "url": "",
                "notes": "Required",
                "is_external": False,
            }
        ],
        "dlc_requirements": [],
    }
    service = RequirementsSyncService(db=isolated_db, api=SimpleNamespace())
    first = service.fetch_and_store_mod_requirements(
        "test_game", parent.mod_uid, requirements_data=data
    )
    assert "error" not in first
    saved = isolated_db.get_mod_requirements("test_game", parent.mod_uid)[0]
    assert saved["req_mod_uid"] != local.mod_uid and saved["is_external"]
    assert saved["req_mod_name"] == "Foreign Dependency" and saved["notes"] == "Required"
    second = service.fetch_and_store_mod_requirements(
        "test_game", parent.mod_uid, requirements_data=data
    )
    assert second["requirements"][0]["req_mod_uid"] == saved["req_mod_uid"]


def test_requirement_query_omits_unused_display_fields(monkeypatch):
    mod = {
        "modId": "101",
        "name": "Mod",
        "legacyModRequirementsEnabled": True,
        "modRequirements": {
            "nexusRequirements": {"totalCount": 0, "nodes": []},
            "modsRequiringThisMod": {"totalCount": 0, "nodes": []},
            "dlcRequirements": [],
        },
    }
    with NexusAPIClient() as api:
        monkeypatch.setattr(api, "resolve_numeric_game_id", lambda _: "42")
        request = Mock(
            return_value=SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "data": {"mod_0": mod},
                    "errors": [{"path": ["mod_0", "summary"], "message": "Unused field"}],
                },
            )
        )
        monkeypatch.setattr(api, "_request_with_backoff", request)
        result = api.get_mod_requirements_batch("test_game", ["101"], allow_v3_fallback=False)
        assert result["101"]["nexus_requirements"] == []
        query = request.call_args.kwargs["json"]["query"]
        assert "summary" not in query and "version" not in query
        assert request.call_count == 1


def test_valid_empty_nexus_file_snapshot_clears_old_provider_records(isolated_db):
    mod = identity(isolated_db, "101")
    cached = nexus_metadata()
    isolated_db.save_mod_metadata("test_game", mod.mod_uid, cached)
    isolated_db.save_mod_files("test_game", mod.mod_uid, [nexus_file()], [])
    client = SimpleNamespace(get_mod_files=lambda *_: {"files": [], "file_updates": []})
    result = mod_metadata_sync._fetch_single_mod_metadata(
        "test_game",
        client,
        (
            mod.mod_uid,
            False,
            True,
            cached,
            [dict(row) for row in isolated_db.get_mod_files_all("test_game", mod.mod_uid)],
        ),
        mod,
    )
    assert result[-1] is None
    assert (
        mod_metadata_sync._persist_fetched_mod_result("test_game", isolated_db, *result)
        == mod_metadata_sync.ModCheckStatus.CHECKED
    )
    assert isolated_db.get_mod_files_all("test_game", mod.mod_uid) == []


def test_v3_legacy_shapes_and_mod_lookup_are_validated_and_retained():
    payloads = v3_responses()
    payloads.insert(0, {"data": {"id": "global-1"}})
    payloads[2]["data"]["mod_file_versions"] = payloads[2]["data"].pop("versions")
    payloads[3]["dlc_dependency_definitions"] = [
        {"id": "definition-1", "targets": [{"dlc": {"id": "7", "name": "Legacy Expansion"}}]}
    ]
    client = SimpleNamespace(
        resolve_numeric_game_id=lambda _: "test_game",
        _request_with_backoff=Mock(
            side_effect=[
                SimpleNamespace(status_code=200, json=lambda value=value: value)
                for value in payloads
            ]
        ),
    )
    result = RequirementsEndpoint(client)._fetch_v3_mod_requirements("test_game", "101")
    assert result["nexus_requirements"][0]["mod_id"] == "900"
    assert result["dlc_requirements"][0]["dlc_name"] == "Legacy Expansion"
    assert client._request_with_backoff.call_args_list[0].args[1] == "/games/test_game/mods/101"


def test_foreign_requirement_with_conflicting_local_url_retains_old_snapshot(isolated_db):
    parent, local = identity(isolated_db, "101"), identity(isolated_db, "900")
    isolated_db.save_mod_requirements(
        "test_game", parent.mod_uid, [{"req_mod_uid": local.mod_uid}], []
    )
    data = {
        "game_id": "42",
        "nexus_requirements": [
            {
                "mod_id": "900",
                "game_id": "43",
                "mod_name": "Foreign Dependency",
                "url": "https://www.nexusmods.com/test_game/mods/900",
                "is_external": False,
            }
        ],
        "dlc_requirements": [],
    }
    result = RequirementsSyncService(
        db=isolated_db, api=SimpleNamespace()
    ).fetch_and_store_mod_requirements("test_game", parent.mod_uid, requirements_data=data)
    assert result.get("error")
    assert (
        isolated_db.get_mod_requirements("test_game", parent.mod_uid)[0]["req_mod_uid"]
        == local.mod_uid
    )
