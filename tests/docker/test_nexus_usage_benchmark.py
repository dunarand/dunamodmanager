"""The request-count fixture fails closed and retains downloadable archive content."""

import io
import zipfile

import pytest
import requests

from docker.scenarios.benchmark_nexus_usage import Provider, main


def test_unexpected_transport_destination_fails_closed():
    provider = Provider("mixed")
    request = requests.Request("GET", "https://example.test/unexpected").prepare()
    with pytest.raises(AssertionError, match="Unexpected network destination"):
        provider.send(request)
    assert not provider.counts


def test_unknown_provider_endpoint_does_not_become_an_empty_success():
    provider = Provider("mixed")
    request = requests.Request("GET", "https://api.nexusmods.com/v1/unknown").prepare()
    with pytest.raises(AssertionError, match="Unexpected endpoint"):
        provider.send(request)
    assert not provider.counts


def test_archive_traffic_is_separate_and_contains_complete_payload():
    provider = Provider("history")
    request = requests.Request("GET", "https://files.nexusmods.com/test.zip").prepare()
    response = provider.send(request)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("content/test.txt") == b"synthetic payload"
    assert provider.counts == {"archive": 1}


def test_cli_rejects_host_execution_before_creating_state(monkeypatch, tmp_path):
    monkeypatch.delenv("DMM_DEV_CONTAINER", raising=False)
    output = tmp_path / "result.json"
    monkeypatch.setattr("sys.argv", ["benchmark_nexus_usage", "--output", str(output)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert not output.exists()


def test_scenario_snapshots_retain_history_through_validated_persistence(monkeypatch, isolated_db):
    from dunamodmanager.core.api.validation import validate_mod_files
    from dunamodmanager.core.dev.catalog import (
        FileUpdate,
        ModRevision,
        ScenarioCatalog,
        ScenarioFile,
        ScenarioMod,
    )
    from dunamodmanager.core.dev.fake_api import FakeNexusClient
    from dunamodmanager.core.models import ModSourceType, ProviderModReference

    old = ScenarioFile(1, "1.0", "old.zip")
    new = ScenarioFile(2, "2.0", "new.zip")
    mod = ScenarioMod(
        100,
        "Test Mod",
        revisions={
            "installed": ModRevision("1.0", files=[old]),
            "published": ModRevision("2.0", files=[old, new], file_updates=[FileUpdate(1, 2)]),
        },
    )
    client = FakeNexusClient()
    monkeypatch.setattr(
        client,
        "_sync_scenario_catalog",
        lambda: (ScenarioCatalog("test_workload", "test_game", [mod]), "published"),
    )
    snapshot = validate_mod_files(client.get_mod_files("test_game", "100"))
    identity = isolated_db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    isolated_db.save_mod_files(
        "test_game", identity.mod_uid, snapshot["files"], snapshot["file_updates"]
    )
    assert isolated_db.get_latest_file_in_update_chain("test_game", identity.mod_uid, "1") == "2"
    assert {
        row["name"] for row in isolated_db.get_mod_files_all("test_game", identity.mod_uid)
    } == {"old.zip", "new.zip"}

    edge = isolated_db.get_mod_file_updates("test_game", identity.mod_uid)[0]
    assert (edge["old_file_name"], edge["new_file_name"]) == ("old.zip", "new.zip")
