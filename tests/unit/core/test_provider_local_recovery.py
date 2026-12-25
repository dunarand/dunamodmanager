"""Provider ingestion and cache recovery with isolated files and responses."""

import gzip
import json
import zipfile
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.nxm_service import NxmService
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService
from tests.integration.identity_helpers import local_mod_identity


def test_invalid_protocol_error_does_not_echo_input(caplog):
    notify = Mock()
    with closing(NxmService(Mock())) as service:
        service.handle_nxm_url("nxm://invalid?key=PROTOCOL_MARKER", on_error=notify)
        assert "PROTOCOL_MARKER" not in caplog.text
        assert "PROTOCOL_MARKER" not in notify.call_args.args[0]
        assert "Invalid NXM URL" in notify.call_args.args[0]


@pytest.mark.parametrize("corrupt_contents", [b"invalid JSON", b"\x1f\x8b", b'{"invalid": true}'])
def test_corrupt_index_is_refetched_unconditionally(
    isolated_db, tmp_path, monkeypatch, corrupt_contents
):
    manager = SimpleNamespace(config=SimpleNamespace(cache_dir=tmp_path))
    service = ThunderstoreModService(isolated_db, manager=manager)
    cache = service.get_community_index_cache_path("test-community")
    cache.parent.mkdir()
    cache.write_bytes(corrupt_contents)
    listings = [
        {
            "owner": "TestOwner",
            "name": "Package",
            "is_deprecated": False,
            "has_nsfw_content": False,
            "categories": [],
            "versions": [
                {
                    "version_number": "1.0.0",
                    "description": "Package summary",
                    "dependencies": [],
                    "date_created": "2026-12-01T00:00:00Z",
                }
            ],
        }
    ]
    seen_headers = []

    def get(url, *, headers, **_kwargs):
        seen_headers.append(headers.copy())
        result = requests.Response()
        result.url = url
        assert "If-Modified-Since" not in headers
        result.status_code = 200
        result._content = json.dumps(listings).encode()
        result._content_consumed = True
        return result

    monkeypatch.setattr(service, "_get", get)
    try:
        index = service.fetch_community_package_index("test-community")
        assert index == {"testowner/package": listings[0]}
        assert json.loads(gzip.decompress(cache.read_bytes()))["listings"] == listings
        assert len(seen_headers) == 1
    finally:
        service.close()


@pytest.mark.parametrize(
    "provider", [ModSourceType.GITHUB, ModSourceType.THUNDERSTORE, ModSourceType.OFFSITE]
)
def test_local_ingest_preserves_existing_metadata_on_provider_failure(
    isolated_db, tmp_path, monkeypatch, provider
):
    db = isolated_db
    if provider == ModSourceType.OFFSITE:
        identity = local_mod_identity(db, "test_game")
    else:
        identity = db.identities.get_or_create(
            ProviderModReference("test_game", provider, "TestOwner/Package")
        )
    metadata = {
        "name": "Saved title",
        "version": "3.1.2",
        "author": "Saved author",
        "description": "Saved description",
        "picture_url": "https://example.invalid/icon.png",
        "category_id": 42,
        "updated_timestamp": 123,
        "contains_adult_content": 1,
        "custom_url": "https://example.invalid/project",
    }
    db.save_mod_metadata("test_game", identity.mod_uid, metadata)
    manager = SimpleNamespace(
        config=SimpleNamespace(get_game_download_dir=lambda _: tmp_path / "downloads")
    )
    archive = tmp_path / "TestOwner-Package-1.2.3.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("plugin.txt", "payload")
    options = {"mod_uid": identity.mod_uid, "custom_name": "Edited title"}
    try:
        if provider == ModSourceType.GITHUB:
            service = GitHubModService(db, manager=manager)
            monkeypatch.setattr(
                service, "fetch_repo_summary", Mock(side_effect=requests.ConnectionError)
            )
            options["github_url"] = "https://github.com/TestOwner/Package"
        elif provider == ModSourceType.THUNDERSTORE:
            service = ThunderstoreModService(db, manager=manager)
            monkeypatch.setattr(
                service, "fetch_package_summary", Mock(side_effect=requests.ConnectionError)
            )
            options["thunderstore_url"] = (
                "https://thunderstore.io/c/test-community/p/TestOwner/Package/"
            )
        else:
            service = OffsiteModService(db, manager=manager)

        assert service.ingest_from_path("test_game", archive, **options) == identity.mod_uid
    finally:
        if isinstance(service, ThunderstoreModService):
            service.close()

    saved = db.get_mod_metadata("test_game", identity.mod_uid)
    assert saved is not None
    metadata["name"] = "Edited title"
    if provider == ModSourceType.THUNDERSTORE:
        # Registering the manifest version records a new file timestamp.
        assert saved["updated_timestamp"] >= metadata.pop("updated_timestamp")
    assert {key: saved[key] for key in metadata} == metadata


def test_offsite_ingest_closes_thunderstore_session_on_error(isolated_db, tmp_path, monkeypatch):
    archive = tmp_path / "archive.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("mod/readme.txt", "sample")
    child = Mock()
    child.ingest_from_path.side_effect = OSError("could not register archive")
    service_type = Mock(return_value=child)
    service_type.is_thunderstore_archive.return_value = True
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.ThunderstoreModService", service_type
    )
    service = OffsiteModService(isolated_db)
    with pytest.raises(OSError, match="could not register archive"):
        service.ingest_from_path("test_game", archive)
    child.close.assert_called_once()


def test_missing_nexus_files_does_not_replace_cached_files(isolated_db):
    db = isolated_db
    identity = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "100")
    )
    db.save_mod_files("test_game", identity.mod_uid, [{"file_id": "300", "name": "Cached file"}])
    api = SimpleNamespace(get_mod_files=Mock(return_value={"files": [], "file_updates": []}))
    with closing(NxmService(db, api=api)) as service:
        notify = Mock()
        service.handle_nxm_url("nxm://test_game/mods/100/files/300", on_error=notify)
        notify.assert_called_once()
        assert "Could not find a file matching 300" in notify.call_args.args[0]
        assert [row["name"] for row in db.get_mod_files_all("test_game", identity.mod_uid)] == [
            "Cached file"
        ]
