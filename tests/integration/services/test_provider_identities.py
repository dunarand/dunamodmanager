"""Provider requests use upstream IDs while library persistence uses permanent UUIDs."""

import errno
import json
import sqlite3
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import requests

from dunamodmanager.core.config import config
from dunamodmanager.core.db import DatabaseManager, ModIdentityConflictError
from dunamodmanager.core.downloader import DownloadJob, DownloadManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
from dunamodmanager.core.services.github_service import GitHubModService, GitHubRepoSummary
from dunamodmanager.core.services.nexus_service import NexusService
from dunamodmanager.core.services.nxm_service import NxmService
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.services.thunderstore_service import (
    ThunderstoreModService,
    ThunderstorePackageSummary,
)
from dunamodmanager.core.utils.mod_url_parser import parse_mod_links
from tests.integration.identity_helpers import local_mod_identity
from tests.nexus_payloads import nexus_file as mod_file
from tests.nexus_payloads import nexus_metadata as mod_metadata


def _github() -> GitHubRepoSummary:
    return GitHubRepoSummary(
        owner="TestTeam",
        repo="TestRepo",
        name="Test Mod",
        author="TestTeam",
        description="Description",
        html_url="https://github.com/TestTeam/TestRepo",
        picture_url=None,
        latest_version="1",
        updated_timestamp=1,
        all_files=[
            {
                "file_id": "10",
                "name": "File A",
                "version": "1",
                "file_name": "a.zip",
                "browser_download_url": "https://github.com/TestTeam/TestRepo/releases/download/v1/a.zip",
            },
            {
                "file_id": "11",
                "name": "File B",
                "version": "1",
                "file_name": "b.zip",
                "browser_download_url": "https://github.com/TestTeam/TestRepo/releases/download/v1/b.zip",
            },
        ],
    )


def _thunderstore() -> ThunderstorePackageSummary:
    return ThunderstorePackageSummary(
        namespace="TestTeam",
        name="TestRepo",
        full_name="TestTeam-TestRepo",
        display_name="Test Mod",
        author="TestTeam",
        description="Description",
        short_description="Description",
        package_url="https://thunderstore.io/package/TestTeam/TestRepo/",
        website_url="",
        donation_link=None,
        picture_url=None,
        community="test_community",
        all_files=[
            {
                "file_id": "10",
                "name": "File",
                "version": "1",
                "file_name": "package.zip",
                "browser_download_url": "https://gcdn.thunderstore.io/package.zip",
            }
        ],
    )


class QueueRecorder:
    def __init__(self) -> None:
        self.jobs: list[DownloadJob] = []

    def is_game_blocked(self, _game_domain: str) -> bool:
        return False

    def queue_download(self, game_domain, mod_uid, file_id, url, **kwargs):
        job = DownloadJob(game_domain, mod_uid, file_id, url, **kwargs)
        self.jobs.append(job)
        return job


def _offline(*args, **kwargs):
    raise requests.ConnectionError("offline")


def test_provider_summaries_reuse_parent_uuid_across_files_and_games(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    github, thunderstore = GitHubModService(db), ThunderstoreModService(db)
    first = github.save_summary_to_db("test_game", _github())
    assert UUID(first).version == 4
    assert github.save_summary_to_db("test_game", _github()) == first
    assert {row["file_id"] for row in db.get_mod_files_all("test_game", first)} == {"10", "11"}
    second = thunderstore.save_summary_to_db("test_game", _thunderstore())
    third = github.save_summary_to_db("other_game", _github())
    assert len({first, second, third}) == 3
    assert db.get_mod_metadata("test_game", first)["provider_mod_id"] == "TestTeam/TestRepo"
    assert db.get_mod_metadata("test_game", second)["source"] == ModSourceType.THUNDERSTORE


def test_thunderstore_dependencies_have_stable_uuid_targets(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    service = ThunderstoreModService(db)
    requirements = service.build_requirements(["OtherTeam-RequiredPackage-1.2.0"])
    summary = replace(_thunderstore(), requirements=requirements)
    mod_uid = service.save_summary_to_db("test_game", summary)
    first = db.get_mod_requirements("test_game", mod_uid)
    service.save_summary_to_db("test_game", summary)
    second = db.get_mod_requirements("test_game", mod_uid)
    assert len(first) == len(second) == 1
    assert first[0]["req_mod_uid"] == second[0]["req_mod_uid"]
    identity = db.identities.get(first[0]["req_mod_uid"])
    assert identity is not None and identity.provider_mod_id == "OtherTeam/RequiredPackage"
    assert identity.source == ModSourceType.THUNDERSTORE
    assert db.count_local_files_for_mod("test_game", identity.mod_uid) == 0


def test_thunderstore_refresh_preserves_user_adult_edit(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    service = ThunderstoreModService(db)
    summary = replace(_thunderstore(), has_nsfw_content=True)
    mod_uid = service.save_summary_to_db("test_game", summary)
    assert db.is_mod_adult("test_game", mod_uid)
    db.set_mod_adult_status("test_game", mod_uid, False)
    db.remove_mod_tag("test_game", mod_uid, "system_adult")
    service.save_summary_to_db("test_game", summary)
    assert not db.is_mod_adult("test_game", mod_uid)
    assert not any(
        tag["tag_id"] == "system_adult" for tag in db.get_tags_for_mod("test_game", mod_uid)
    )


def test_external_requirements_reuse_uuid_across_reordering(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    parent = local_mod_identity(db, "test_game")
    service = ProviderIdentityService(db)
    data = [
        {"url": "https://example.invalid/tool#section", "req_mod_name": "Tool"},
        {"req_mod_name": "Named Prerequisite"},
    ]
    first = service.resolve_requirements("test_game", parent.mod_uid, data)
    second = service.resolve_requirements("test_game", parent.mod_uid, list(reversed(data)))
    assert {row["req_mod_uid"] for row in first} == {row["req_mod_uid"] for row in second}
    assert len({row["req_mod_uid"] for row in first}) == 2
    assert all(row["is_external"] for row in first)


def test_external_reference_allocation_is_atomic_under_competing_refreshes(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    barrier = threading.Barrier(4)

    def allocate(_):
        barrier.wait(timeout=10)
        return db.identities.get_or_create_offsite_reference(
            "test_game", "external_reference"
        ).mod_uid

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(allocate, range(4)))
    assert len(set(results)) == 1
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 1


def test_external_binding_failure_rolls_back_new_identity(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    with db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_binding BEFORE INSERT ON mod_reference_bindings "
            "BEGIN SELECT RAISE(ABORT, 'rejected binding'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.identities.get_or_create_offsite_reference("test_game", "external_reference")
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 0


def test_foreign_game_nexus_link_cannot_resolve_to_current_games_same_id(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    requirements = ProviderIdentityService(db).resolve_requirements(
        "test_game",
        parent.mod_uid,
        [
            {
                "source": ModSourceType.NEXUS,
                "provider_mod_id": "100",
                "url": "https://www.nexusmods.com/other_game/mods/100",
                "req_mod_name": "Other Mod",
            }
        ],
    )
    assert len(requirements) == 1 and requirements[0]["req_mod_uid"] != parent.mod_uid
    assert requirements[0]["is_external"]


def test_invalid_requirement_refresh_preserves_graph_and_overrides(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    required = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "200")
    )
    db.save_mod_requirements("test_game", parent.mod_uid, [{"req_mod_uid": required.mod_uid}])
    db.set_requirement_override("test_game", parent.mod_uid, required.mod_uid, is_optional=True)
    with pytest.raises(ValueError):
        ProviderIdentityService(db).resolve_requirements(
            "test_game", parent.mod_uid, [{"url": "javascript:bad"}]
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.save_mod_requirements(
            "test_game", parent.mod_uid, [{"req_mod_uid": str(uuid4())}], clear_overrides=True
        )
    assert (
        db.get_mod_requirements("test_game", parent.mod_uid)[0]["req_mod_uid"] == required.mod_uid
    )
    assert db.get_requirement_overrides("test_game", parent.mod_uid)[0]["is_optional"]


def test_nexus_requirements_calls_use_raw_ids_and_store_uuid_targets(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    parent = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    calls = []

    def get_requirements(game, mod_id, **kwargs):
        calls.append((game, mod_id))
        return {
            "nexus_requirements": [{"mod_id": "200", "mod_name": "Required"}],
            "dlc_requirements": [],
        }

    service = RequirementsSyncService(db, SimpleNamespace(get_mod_requirements=get_requirements))
    result = service.fetch_and_store_mod_requirements("test_game", parent.mod_uid)
    assert calls == [("test_game", 100)]
    assert not result.get("error")
    required = db.identities.get(result["requirements"][0]["req_mod_uid"])
    assert required is not None and required.provider_mod_id == "200"
    assert (
        db.get_mod_requirements("test_game", parent.mod_uid)[0]["req_mod_uid"] == required.mod_uid
    )


def test_failed_requirements_request_keeps_cached_graph(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    parent = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    required = local_mod_identity(db, "test_game")
    db.save_mod_requirements("test_game", parent.mod_uid, [{"req_mod_uid": required.mod_uid}])
    service = RequirementsSyncService(db, SimpleNamespace(get_mod_requirements=_offline))
    assert service.fetch_and_store_mod_requirements("test_game", parent.mod_uid).get("error")
    assert (
        db.get_mod_requirements("test_game", parent.mod_uid)[0]["req_mod_uid"] == required.mod_uid
    )


@pytest.mark.parametrize("provider", ["github", "thunderstore"])
@pytest.mark.parametrize("explicit", [False, True])
def test_provider_download_jobs_carry_uuid_and_explicit_reference(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    explicit: bool,
) -> None:
    db = isolated_db
    queue = QueueRecorder()
    manager = SimpleNamespace(downloader=queue, config=config)
    if provider == "github":
        service = GitHubModService(db, manager)
        monkeypatch.setattr(service, "fetch_repo_summary", lambda *args, **kwargs: _github())
        uid = service.download_release_asset(
            "test_game", "https://github.com/TestTeam/TestRepo", asset_id="11" if explicit else None
        )
        expected_source = ModSourceType.GITHUB
    else:
        service = ThunderstoreModService(db, manager)
        monkeypatch.setattr(
            service, "fetch_package_summary", lambda *args, **kwargs: _thunderstore()
        )
        uid = service.download_package(
            "test_game", "TestTeam/TestRepo", version="v1" if explicit else None
        )
        expected_source = ModSourceType.THUNDERSTORE
    assert len(queue.jobs) == 1
    assert queue.jobs[0].mod_uid == uid and queue.jobs[0].source == expected_source
    assert queue.jobs[0].provider_mod_id == "TestTeam/TestRepo"
    assert queue.jobs[0].file_id == ("11" if provider == "github" and explicit else "10")
    assert db.identities.get(uid) is not None


def test_withdrawn_github_asset_leaves_no_registration_or_job(isolated_db, monkeypatch):
    db = isolated_db
    queue = QueueRecorder()
    service = GitHubModService(db, SimpleNamespace(downloader=queue, config=config))
    preview = _github()
    selected_asset = preview.all_files[1]["file_id"]
    current = replace(preview, all_files=preview.all_files[:1])
    monkeypatch.setattr(service, "fetch_repo_summary", lambda *args, **kwargs: current)

    with pytest.raises(ValueError, match="selected GitHub release asset is unavailable"):
        service.download_release_asset("test_game", preview.html_url, asset_id=selected_asset)

    assert queue.jobs == []
    assert (
        db.identities.get_by_provider(
            ProviderModReference("test_game", ModSourceType.GITHUB, preview.provider_mod_id)
        )
        is None
    )


@pytest.mark.parametrize("version_available", [False, True])
@pytest.mark.parametrize("via_protocol", [False, True])
def test_thunderstore_download_resolves_requested_version(
    isolated_db, monkeypatch, version_available, via_protocol
):
    db = isolated_db
    queue = QueueRecorder()
    service = ThunderstoreModService(db, SimpleNamespace(downloader=queue, config=config))
    latest = {
        "version_number": "2.0.0",
        "description": "Latest release",
        "dependencies": [],
        "date_created": "2026-12-01T00:00:00Z",
    }
    selected = {**latest, "version_number": "1.0.0"}
    requests_made = []

    def get(url, **kwargs):
        requests_made.append(url)
        response = requests.Response()
        if url.endswith("/TestTeam/TestRepo/"):
            response.status_code = 200
            response._content = json.dumps(
                {
                    "namespace": "TestTeam",
                    "name": "TestRepo",
                    "is_deprecated": False,
                    "community_listings": [],
                    "latest": latest,
                }
            ).encode()
        elif url.endswith("/TestTeam/TestRepo/1.0.0/"):
            response.status_code = 200 if version_available else 404
            response._content = json.dumps(selected).encode()
        else:
            response.status_code = 404
        return response

    monkeypatch.setattr(service, "_get", get)
    monkeypatch.setattr(service, "_get_dev_delegate", lambda: None)
    url = (
        "ror2mm://v1/install/thunderstore.io/TestTeam/TestRepo/1.0.0/"
        if via_protocol
        else "TestTeam/TestRepo"
    )
    version = None if via_protocol else "ts_TestTeam_TestRepo_1.0.0"
    if version_available:
        uid = service.download_package("test_game", url, version=version)
        assert len(queue.jobs) == 1
        assert queue.jobs[0].mod_uid == uid
        assert queue.jobs[0].file_id == "ts_TestTeam_TestRepo_1.0.0"
        assert (
            queue.jobs[0].url == "https://thunderstore.io/package/download/TestTeam/TestRepo/1.0.0/"
        )
    else:
        with pytest.raises(
            ValueError, match="selected Thunderstore package version is unavailable"
        ):
            service.download_package("test_game", url, version=version)
        assert queue.jobs == []
        assert (
            db.identities.get_by_provider(
                ProviderModReference("test_game", ModSourceType.THUNDERSTORE, "TestTeam/TestRepo")
            )
            is None
        )
    assert any(url.endswith("/TestTeam/TestRepo/1.0.0/") for url in requests_made)


def test_nxm_requests_use_raw_ids_and_completion_persists_uuid(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    queue = QueueRecorder()
    calls = []

    def files(game, raw_id):
        calls.append(("files", game, raw_id))
        return {
            "files": [mod_file(file_id="42", uid="999", file_name="mod.zip")],
            "file_updates": [],
        }

    def metadata(game, raw_id):
        calls.append(("metadata", game, raw_id))
        return mod_metadata(category_id=1)

    def links(game, raw_id, file_id, **kwargs):
        calls.append(("links", game, raw_id, file_id))
        return [{"URI": "https://files.nexus-cdn.com/mod.zip"}]

    api = SimpleNamespace(get_mod_files=files, get_mod=metadata, get_download_link=links)
    monkeypatch.setattr(config, "auto_fetch_requirements_on_download", False)
    service = NxmService(db, api=api, downloader=queue)
    service.handle_nxm_url("nxm://test_game/mods/100/files/999")
    assert calls == [
        ("files", "test_game", "100"),
        ("metadata", "test_game", "100"),
        ("links", "test_game", "100", "42"),
    ]
    assert len(queue.jobs) == 1
    job = queue.jobs[0]
    assert job.source == ModSourceType.NEXUS and job.provider_mod_id == "100"
    assert UUID(job.mod_uid).version == 4
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mod.dat", b"download")
    response = requests.Response()
    response.status_code = 200
    response._content = buf.getvalue()
    response._content_consumed = True
    monkeypatch.setattr("dunamodmanager.core.downloader.requests.get", lambda *a, **kw: response)
    worker = DownloadManager(max_concurrent=0)
    try:
        worker._download_worker(job)
    finally:
        worker.stop()
    assert job.status == "Completed"
    assert db.get_downloaded_archive_filename("test_game", job.mod_uid, "42") == "mod.zip"
    assert db.count_local_files_for_mod("test_game", job.mod_uid) == 1
    service.handle_nxm_url("nxm://test_game/mods/100/files/999")
    assert len(queue.jobs) == 1


def test_nexus_batch_actions_skip_other_sources_without_sending_uuid(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    nexus = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    github = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.GITHUB, "TestTeam/Repo")
    )
    calls = []
    client = SimpleNamespace(endorse_mod=lambda game, raw_id: calls.append((game, raw_id)))
    assert NexusService(db, client).batch_mod_action(
        "test_game", [nexus.mod_uid, github.mod_uid], "endorse"
    ) == (1, 0, None)
    assert calls == [("test_game", 100)]


def _write_test_zip(path: Path, payload: bytes) -> bytes:
    """Create a valid minimal ZIP archive at path and return its raw bytes."""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mod.txt", payload)
    return path.read_bytes()


def test_offline_github_import_reuses_uuid_for_multiple_files(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    service = GitHubModService(db)
    monkeypatch.setattr(service, "fetch_repo_summary", _offline)
    first, second = tmp_path / "a.zip", tmp_path / "b.zip"
    _write_test_zip(first, b"first archive")
    _write_test_zip(second, b"second archive")
    uid = service.ingest_from_path("test_game", first, "https://github.com/TestTeam/Repo")
    assert service.ingest_from_path("test_game", second, "https://github.com/TestTeam/Repo") == uid
    assert service.ingest_from_path("test_game", first, "https://github.com/TestTeam/Repo") == uid
    assert db.count_local_files_for_mod("test_game", uid) == 2
    assert db.identities.get(uid).provider_mod_id == "TestTeam/Repo"


def test_manual_import_and_later_provider_association_keep_uuid(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    source = tmp_path / "manual.zip"
    _write_test_zip(source, b"archive")
    local = OffsiteModService(db)
    uid = local.ingest_from_path("test_game", source)
    assert local.ingest_from_path("test_game", source, mod_uid=uid) == uid
    remote = GitHubModService(db)
    monkeypatch.setattr(remote, "fetch_repo_summary", _offline)
    assert (
        remote.ingest_from_path(
            "test_game", source, "https://github.com/TestTeam/Repo", mod_uid=uid
        )
        == uid
    )
    assert db.identities.get(uid).source == ModSourceType.GITHUB
    assert db.count_local_files_for_mod("test_game", uid) == 1


def test_local_reimport_after_deletion_reuses_reference_binding(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    db = isolated_db
    source = tmp_path / "manual.zip"
    _write_test_zip(source, b"archive")
    service = OffsiteModService(db)
    uid = service.ingest_from_path("test_game", source)
    db.delete_mod("test_game", uid)
    reimported = service.ingest_from_path("test_game", source)
    assert reimported != uid
    assert db.count_local_files_for_mod("test_game", reimported) == 1


def test_importing_changed_bytes_keeps_old_archive_and_parent_uuid(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    db = isolated_db
    source = tmp_path / "manual.zip"
    original_bytes = _write_test_zip(source, b"original")
    service = OffsiteModService(db)
    uid = service.ingest_from_path("test_game", source)
    _write_test_zip(source, b"updated")
    assert service.ingest_from_path("test_game", source, mod_uid=uid) == uid
    directory = config.get_game_download_dir("test_game")
    assert (directory / "manual.zip").read_bytes() == original_bytes
    assert len(list(directory.glob("manual*.zip"))) == 2
    assert db.get_mod_metadata("test_game", uid)["version"] == "1.0"
    assert db.count_local_files_for_mod("test_game", uid) == 2


def test_existing_provider_association_is_not_silently_merged(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    local = local_mod_identity(db, "test_game")
    remote = GitHubModService(db).save_summary_to_db("test_game", _github())
    with pytest.raises(ModIdentityConflictError):
        GitHubModService(db).save_summary_to_db("test_game", _github(), mod_uid=local.mod_uid)
    assert db.identities.get(local.mod_uid).source == ModSourceType.OFFSITE
    assert db.identities.get(remote).provider_mod_id == "TestTeam/TestRepo"


def test_offline_thunderstore_import_keeps_package_identity_and_dependencies(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    source = tmp_path / "Team-Package-1.0.0.zip"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "name": "Package",
                    "version_number": "1.0.0",
                    "dependencies": ["OtherTeam-Required-2.0.0"],
                }
            ),
        )
    service = ThunderstoreModService(db)
    monkeypatch.setattr(service, "fetch_package_summary", _offline)
    uid = service.ingest_from_path("test_game", source)
    assert service.ingest_from_path("test_game", source) == uid
    assert db.identities.get(uid).provider_mod_id == "Team/Package"
    required = db.get_mod_requirements("test_game", uid)
    assert len(required) == 1
    assert db.identities.get(required[0]["req_mod_uid"]).provider_mod_id == "OtherTeam/Required"


def test_directory_thunderstore_manifest_preserves_dependencies_and_rejects_escape(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    source = tmp_path / "package"
    source.mkdir()
    manifest = source / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "name": "Package",
                "version_number": "1.0.0",
                "dependencies": ["OtherTeam-Required-1.0.0"],
            }
        )
    )
    service = ThunderstoreModService(db)
    monkeypatch.setattr(service, "fetch_package_summary", _offline)
    uid = service.ingest_from_path("test_game", source, thunderstore_url="TestTeam/Package")
    assert db.get_mod_requirements("test_game", uid)
    outside = tmp_path / "outside.json"
    outside.write_bytes(manifest.read_bytes())
    manifest.unlink()
    manifest.symlink_to(outside)
    with pytest.raises(ValueError):
        service.extract_manifest_from_archive(source)


def test_browser_addresses_use_provider_fields_even_with_wrong_metadata_url(
    isolated_db: DatabaseManager,
) -> None:
    db = isolated_db
    identities = ProviderIdentityService(db)
    nexus = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    github = GitHubModService(db).save_summary_to_db("test_game", _github())
    thunderstore = ThunderstoreModService(db).save_summary_to_db("test_game", _thunderstore())
    db.save_mod_metadata("test_game", github, {"custom_url": "https://github.com/Wrong/Repo"})
    assert (
        identities.browser_url("test_game", nexus.mod_uid)
        == "https://www.nexusmods.com/test_game/mods/100"
    )
    assert identities.browser_url("test_game", github) == "https://github.com/TestTeam/TestRepo"
    assert (
        identities.browser_url("test_game", thunderstore)
        == "https://thunderstore.io/package/TestTeam/TestRepo/"
    )


def test_manifest_author_is_not_used_as_an_invented_provider_namespace(
    isolated_db: DatabaseManager,
    tmp_path: Path,
) -> None:
    db = isolated_db
    directory = tmp_path / "package"
    directory.mkdir()
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "name": "Package",
                "version_number": "1.0.0",
                "author": "Someone",
            }
        )
    )
    with pytest.raises(ValueError):
        ThunderstoreModService(db).ingest_from_path("test_game", directory, author="Someone")
    with db.get_connection() as conn:
        assert conn.execute("SELECT count(*) FROM mod_identities").fetchone()[0] == 0


@pytest.mark.parametrize("error_number", [errno.EACCES, errno.ENOSPC])
def test_import_copy_failure_preserves_previous_archive_and_removes_temp(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_number: int,
) -> None:
    db = isolated_db
    source = tmp_path / "manual.zip"
    original_bytes = _write_test_zip(source, b"original")
    service = OffsiteModService(db)
    uid = service.ingest_from_path("test_game", source)
    directory = config.get_game_download_dir("test_game")
    _write_test_zip(source, b"replacement")

    def fail_copy(*args, **kwargs):
        raise OSError(error_number, "copy failed")

    monkeypatch.setattr("dunamodmanager.core.archive_publication.shutil.copyfileobj", fail_copy)
    with pytest.raises(OSError) as failure:
        service.ingest_from_path("test_game", source)
    assert failure.value.errno == error_number
    assert (directory / "manual.zip").read_bytes() == original_bytes
    assert list(directory.glob(".import_*")) == []
    assert db.identities.get(uid) is not None


def test_import_rejects_another_mods_filename_without_overwriting(
    isolated_db: DatabaseManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    source = tmp_path / "shared.zip"
    original_bytes = _write_test_zip(source, b"original")
    uid = OffsiteModService(db).ingest_from_path("test_game", source)
    _write_test_zip(source, b"other mod")
    remote = GitHubModService(db)
    monkeypatch.setattr(remote, "fetch_repo_summary", _offline)
    with pytest.raises(ValueError):
        remote.ingest_from_path("test_game", source, "https://github.com/Other/Repo")
    assert (config.get_game_download_dir("test_game") / source.name).read_bytes() == original_bytes
    assert db.count_local_files_for_mod("test_game", uid) == 1


def test_sync_uses_registry_address_instead_of_editable_metadata_url(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    service = GitHubModService(db)
    uid = service.save_summary_to_db("test_game", _github())
    calls = []

    def fetch(url, **kwargs):
        calls.append(url)
        return _github()

    monkeypatch.setattr(service, "fetch_repo_summary", fetch)
    result = service.sync_mod(
        "test_game", uid, existing_meta={"custom_url": "https://github.com/Wrong/Repo"}
    )
    assert result[3] is None
    assert calls == ["https://github.com/TestTeam/TestRepo"]
    assert ThunderstoreModService(db).sync_mod("test_game", uid)[3] is not None


def test_url_parser_keeps_provider_game_community_and_version_separate() -> None:
    links = parse_mod_links(
        "\n".join(
            [
                "https://www.nexusmods.com/test_game/mods/100/files/42",
                "https://thunderstore.io/c/test_community/p/Team/Package/1.2.0/",
                "https://github.com/TestTeam/Package/releases/tag/v1",
            ]
        ),
        filter_game="test_game",
    )
    assert len(links) == 3
    assert links[0].source == ModSourceType.NEXUS and links[0].provider_mod_id == "100"
    assert links[0].file_id == "42"
    assert (
        links[1].source == ModSourceType.THUNDERSTORE and links[1].provider_mod_id == "Team/Package"
    )
    assert links[1].game_domain == "test_game" and links[1].community == "test_community"
    assert links[1].version == "1.2.0" and links[1].file_id is None
    assert (
        links[2].source == ModSourceType.GITHUB and links[2].provider_mod_id == "TestTeam/Package"
    )


def test_scanner_prefers_registered_uuid_over_nexus_looking_filename(
    isolated_db: DatabaseManager,
    tmp_path: Path,
) -> None:
    db = isolated_db
    registered = GitHubModService(db).save_summary_to_db("test_game", _github())
    filename = "Registered-100-1-0-1700000000.zip"
    (tmp_path / filename).write_bytes(b"registered")
    db.save_downloaded_archive("test_game", registered, "10", filename, 1, "hash")
    unknown = "Unregistered-100-1-0-1700000000.zip"
    (tmp_path / unknown).write_bytes(b"new")
    found, files = mod_metadata_sync._scan_and_sync_local_downloads(tmp_path, "test_game", db)
    nexus = db.identities.get_by_provider(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    assert nexus is not None and found == {registered, nexus.mod_uid}
    assert files[registered][0]["mod_uid"] == registered
    assert files[nexus.mod_uid][0]["provider_mod_id"] == "100"
    assert db.identities.get(registered).source == ModSourceType.GITHUB


def test_nexus_refresh_roundtrip_uses_raw_ids_and_preserves_uuid_per_game(
    isolated_db: DatabaseManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = isolated_db
    monkeypatch.setattr(config, "db_path", db.db_path)
    clients = []

    class Client:
        def __init__(self):
            self.calls = []
            self.closed = False
            clients.append(self)

        def get_game_info(self, game):
            return {"categories": [{"category_id": 1, "name": "Main"}]}

        def get_mods_batch(self, game, mod_ids):
            self.calls.append(("batch", game, mod_ids))
            return [{"mod_id": raw_id, "status": "published"} for raw_id in mod_ids]

        def get_mod(self, game, raw_id):
            self.calls.append(("metadata", game, raw_id))
            return mod_metadata(category_id=1)

        def get_mod_files(self, game, raw_id):
            self.calls.append(("files", game, raw_id))
            return {"files": [mod_file(file_id="42", name="Main", version="1")], "file_updates": []}

        def close(self):
            self.closed = True

    monkeypatch.setattr(mod_metadata_sync, "NexusAPIClient", Client)
    identities = []
    for game in ("test_game", "other_game"):
        directory = config.get_game_download_dir(game)
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "Test-100-1-0-1700000000.zip").write_bytes(b"archive")
        mod_metadata_sync.parse_and_fetch_mods(game)
        identity = db.identities.get_by_provider(
            ProviderModReference(game, ModSourceType.NEXUS, "100")
        )
        assert identity is not None
        identities.append(identity)
        assert db.get_mod_files_all(game, identity.mod_uid)[0]["file_id"] == "42"
        assert db.get_mod_metadata(game, identity.mod_uid)["provider_mod_id"] == "100"
    assert identities[0].mod_uid != identities[1].mod_uid
    assert all(client.closed for client in clients)
    assert all(call[-1] in ("100", ["100"]) for client in clients for call in client.calls)


def test_hidden_mod_batch_maps_raw_results_back_to_uuid(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    db.save_mod_metadata(
        "test_game", identity.mod_uid, {"name": "Existing", "contains_adult_content": 1}
    )
    api = SimpleNamespace(
        get_mods_batch=lambda game, ids: [
            {"mod_id": "100", "status": "hidden"},
            {"mod_id": "999", "status": "hidden"},
        ]
    )
    unavailable = mod_metadata_sync._batch_verify_unavailable_mods(
        "test_game", [identity.mod_uid], api, db
    )
    assert unavailable == {identity.mod_uid}
    assert db.get_mod_metadata("test_game", identity.mod_uid)["contains_adult_content"] == 1
    assert (
        db.identities.get_by_provider(ProviderModReference("test_game", ModSourceType.NEXUS, "999"))
        is None
    )


def test_cancelled_metadata_fetch_never_sends_uuid_to_api(isolated_db: DatabaseManager) -> None:
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    cancel = threading.Event()
    cancel.set()
    result = mod_metadata_sync._fetch_single_mod_metadata(
        "test_game", SimpleNamespace(), (identity.mod_uid, True, True, None, None), identity, cancel
    )
    assert result[0] == identity.mod_uid and isinstance(result[-1], InterruptedError)
