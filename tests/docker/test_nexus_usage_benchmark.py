"""The request-count fixture fails closed and retains downloadable archive content."""

import io
import json
import tarfile
import zipfile
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
import requests

from docker.scenarios.benchmark_nexus_usage import (
    Provider,
    client_pacing_override,
    main,
    metadata,
    source_digest,
)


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


def test_combined_response_preserves_metadata_requirements_and_identities():
    provider = Provider("requirements")
    request = requests.Request(
        "POST",
        "https://api.nexusmods.com/v2/graphql",
        json={
            "query": "query GetModDownloadInfoBatch { updatedAt modRequirements }",
            "variables": {"gameId": "42", "modId0": "1", "modId1": "2"},
        },
    ).prepare()
    data = provider.send(request).json()["data"]
    assert set(data) == {"mod_0", "mod_1"}
    for index, mod in enumerate(data.values(), 1):
        assert mod["modId"] == index and mod["gameId"] == 42
        assert mod["name"] == f"Test Mod {index}"
        assert mod["version"] == "1.0" and mod["updatedAt"]
        assert len(mod["modRequirements"]["nexusRequirements"]["nodes"]) == 2
        assert len(mod["modRequirements"]["dlcRequirements"]) == 1
    assert provider.counts == {"graphql_combined": 1}


def test_archive_gate_allows_information_requests_before_publication():
    provider = Provider("empty")
    provider.archive_gate.clear()
    started, finished = Event(), Event()

    def download():
        started.set()
        provider.send(requests.Request("GET", "https://files.nexusmods.com/test.zip").prepare())
        finished.set()

    thread = Thread(target=download)
    thread.start()
    try:
        assert started.wait(2)
        request = requests.Request(
            "GET", "https://api.nexusmods.com/v1/games/test_game/mods/1.json"
        ).prepare()
        assert provider.send(request).json()["name"] == "Test Mod 1"
        assert not finished.is_set()
        assert provider.counts == {"metadata_v1": 1}
    finally:
        provider.archive_gate.set()
        thread.join(timeout=2)
    assert finished.is_set()
    assert provider.counts["archive"] == 1


def test_source_digest_identifies_uncommitted_contents_and_paths(tmp_path):
    source = tmp_path / "src"
    source.mkdir()
    path = source / "module.py"
    path.write_text("original")
    initial = source_digest(source)
    assert initial == source_digest(source)
    path.write_text("changed")
    edited = source_digest(source)
    assert edited != initial
    path.rename(source / "renamed.py")
    assert source_digest(source) != edited


def test_unpaced_counting_retains_network_retry_and_restores_pacing(monkeypatch):
    from dunamodmanager.core import api
    from dunamodmanager.core.api import transport
    from dunamodmanager.core.api.client import NexusAPIClient

    monkeypatch.setattr("dunamodmanager.core.api.endpoints.mods.V1_BASE_URL", "http://127.0.0.1/v1")
    monkeypatch.setattr(api, "get_api_key", lambda: "fixture-key")
    monkeypatch.setattr(api, "get_oauth_tokens", lambda: None)
    paced = []
    monkeypatch.setattr(
        NexusAPIClient, "_apply_client_rate_limiting", lambda _self: paced.append(1)
    )
    waits, calls = [], []
    monkeypatch.setattr(transport.time, "sleep", waits.append)
    monkeypatch.setattr(transport.random, "uniform", lambda *_: 0.5)

    def send(_session, request, **kwargs):
        calls.append(request.url)
        if len(calls) == 1:
            raise requests.ConnectionError("synthetic dropped connection")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(metadata(1)).encode()
        response.url = request.url
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    with NexusAPIClient() as client:
        monkeypatch.setattr(client, "_get_dev_delegate", lambda: None)
        with client_pacing_override(NexusAPIClient, disabled=True):
            assert client.get_mod("test_game", "1")["name"] == "Test Mod 1"
        assert len(calls) == 2
        assert waits == [1.5] and not paced
        client._apply_client_rate_limiting()
        assert paced == [1]


@pytest.mark.parametrize("unpaced", [False, True])
def test_selected_profile_and_pacing_are_forwarded_to_every_revision(
    monkeypatch, tmp_path, unpaced
):
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "src"
    source.mkdir()
    (source / "module.py").write_text("synthetic production snapshot")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        tar.add(source, arcname="src")
    calls = []

    def check_output(argv, **kwargs):
        return archive.getvalue() if argv[1] == "archive" else "a" * 40

    def run(argv, **kwargs):
        calls.append(argv)
        copied = Path(argv[argv.index("--source") + 1]) / "src" / "module.py"
        assert copied.read_text() == "synthetic production snapshot"
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr("subprocess.check_output", check_output)
    monkeypatch.setattr("subprocess.run", run)
    output = tmp_path / "result.json"
    monkeypatch.setattr(
        "sys.argv",
        [
            "benchmark_nexus_usage",
            "--output",
            str(output),
            "--current",
            "working-tree",
            "--profile",
            "requirements",
            "--queue-modes",
            "immediate",
            "paused",
            "--trials",
            "1",
            *(["--no-client-pacing"] if unpaced else []),
        ],
    )
    main()
    assert len(calls) == 3  # baseline immediate, current immediate and paused
    assert all(argv[argv.index("--profile") + 1] == "requirements" for argv in calls)
    assert all(("--no-client-pacing" in argv) == unpaced for argv in calls)
    result = json.loads(output.read_text())
    assert result["client_pacing"] is not unpaced
    assert {item["profile"] for item in result["results"]} == {"requirements"}
    assert len(result["working_tree_src_sha256"]) == 64


@pytest.mark.parametrize("args", [["--trials", "0"], ["--source", "/tmp/source"]])
def test_cli_rejects_incomplete_benchmark_configuration(monkeypatch, tmp_path, args):
    monkeypatch.setenv("DMM_DEV_CONTAINER", "1")
    output = tmp_path / "result.json"
    monkeypatch.setattr("sys.argv", ["benchmark_nexus_usage", "--output", str(output), *args])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert not output.exists()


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
