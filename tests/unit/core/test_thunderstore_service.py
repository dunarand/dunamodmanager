"""Unit tests for ThunderstoreModService, dependency parsing, update chains, and local ingestion."""

from __future__ import annotations

import gzip
import json
import struct
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import unquote, urlparse

import pytest
import requests

from dunamodmanager.core.api.transport import RateLimitError
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.thunderstore_service import (
    SYSTEM_TAG_ADULT,
    SYSTEM_TAG_DEPRECATED,
    ThunderstoreModService,
)
from tests.integration.identity_helpers import local_mod_identity
from tests.test_doubles import DummyHTTPResponse as _DummyResponse


def test_package_requests_run_concurrently_and_close_their_sessions(tmp_path, monkeypatch):
    first_entered = Event()
    release_first = Event()
    sessions = []

    def get(session, url, **kwargs):
        if url.endswith("/First/"):
            first_entered.set()
            assert release_first.wait(5)
        return _DummyResponse(404, {})

    def create_session():
        session = MagicMock()
        session.get.side_effect = lambda url, **kwargs: get(session, url, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(requests, "Session", create_session)
    db = DatabaseManager(tmp_path / "mods.db")
    service = ThunderstoreModService(db)
    try:
        with ThreadPoolExecutor() as workers:
            first = workers.submit(service.fetch_package_summary, "TestTeam/First")
            try:
                assert first_entered.wait(5)
                second = workers.submit(service.fetch_package_summary, "TestTeam/Second")
                with pytest.raises(requests.HTTPError):
                    second.result(timeout=5)
                service.close()
                sessions[0].close.assert_not_called()
                sessions[1].close.assert_called_once_with()
            finally:
                release_first.set()
            with pytest.raises(requests.HTTPError):
                first.result(timeout=5)
        sessions[0].close.assert_called_once_with()
        with pytest.raises(RuntimeError, match="closed"):
            service.fetch_package_summary("TestTeam/First")
    finally:
        service.close()
        db.close()


def test_parse_dependency_string_and_build_requirements() -> None:
    parsed = ThunderstoreModService.parse_dependency_string(
        "CoreTeam-ModFramework_Pack-5.4.2351",
        community="test-community",
    )
    assert parsed is not None
    expected_id = "CoreTeam/ModFramework_Pack"
    assert parsed["provider_mod_id"] == expected_id
    assert parsed["req_mod_name"] == "ModFramework Pack"
    assert parsed["notes"] == "Requires v5.4.2351 or newer"
    assert parsed["url"] == "https://thunderstore.io/c/test-community/p/CoreTeam/ModFramework_Pack/"
    assert parsed["is_external"] is False

    # Deduplication & self-dependency exclusion
    self_id = "SelfAuthor/SelfMod"
    reqs = ThunderstoreModService.build_requirements(
        [
            "CoreTeam-ModFramework_Pack-5.4.2351",
            "CoreTeam-ModFramework_Pack-5.4.2200",
            "SelfAuthor-SelfMod-1.0.0",
            "HelperTeam-UtilityLib-2.1.0",
        ],
        community="test-community",
        self_provider_mod_id=self_id,
    )
    assert len(reqs) == 2
    assert {r["provider_mod_id"] for r in reqs} == {
        expected_id,
        "HelperTeam/UtilityLib",
    }


def test_build_files_and_versions_update_chain() -> None:
    versions_payload = [
        {
            "version_number": "2.1.0",
            "full_name": "SampleTeam-SampleMod-2.1.0",
            "description": "Updated release",
            "icon": "https://ccdn.thunderstore.io/icons/SampleTeam-SampleMod-2.1.0.png",
            "dependencies": ["CoreTeam-ModFramework_Pack-5.4.2351"],
            "download_url": "https://thunderstore.io/package/download/SampleTeam/SampleMod/2.1.0/",
            "downloads": 5000,
            "date_created": "2026-08-01T10:00:00Z",
            "website_url": "https://github.com/SampleTeam/SampleMod",
            "file_size": 204800,
            "is_active": True,
        },
        {
            "version_number": "2.0.0",
            "full_name": "SampleTeam-SampleMod-2.0.0",
            "description": "Previous release",
            "icon": "https://ccdn.thunderstore.io/icons/SampleTeam-SampleMod-2.0.0.png",
            "dependencies": ["CoreTeam-ModFramework_Pack-5.4.2200"],
            "download_url": "https://thunderstore.io/package/download/SampleTeam/SampleMod/2.0.0/",
            "downloads": 3000,
            "date_created": "2026-06-01T10:00:00Z",
            "website_url": "https://github.com/SampleTeam/SampleMod",
            "file_size": 102400,
            "is_active": True,
        },
        {
            "version_number": "1.0.0",
            "full_name": "SampleTeam-SampleMod-1.0.0",
            "description": "Initial release",
            "icon": "https://ccdn.thunderstore.io/icons/SampleTeam-SampleMod-1.0.0.png",
            "dependencies": [],
            "download_url": "https://thunderstore.io/package/download/SampleTeam/SampleMod/1.0.0/",
            "downloads": 1000,
            "date_created": "2026-01-01T10:00:00Z",
            "website_url": "https://github.com/SampleTeam/SampleMod",
            "file_size": 51200,
            "is_active": True,
        },
    ]

    versions, all_files, file_updates, latest_ver, max_ts = (
        ThunderstoreModService.build_files_and_versions(versions_payload, "SampleTeam", "SampleMod")
    )

    assert latest_ver == "2.1.0"
    assert max_ts > 0
    assert len(versions) == 3
    assert len(all_files) == 3

    # Latest is MAIN (1), historical versions are OLD_VERSION (4)
    assert all_files[0]["file_id"] == "ts_SampleTeam_SampleMod_2.1.0"
    assert all_files[0]["category_id"] == 1
    assert all_files[0]["category_name"] == "MAIN"
    assert all_files[1]["category_id"] == 4
    assert all_files[1]["category_name"] == "OLD_VERSION"
    assert all_files[2]["category_id"] == 4

    # Sequential update chain: 1.0.0 -> 2.0.0 -> 2.1.0
    assert len(file_updates) == 2
    assert (file_updates[0]["old_file_id"], file_updates[0]["new_file_id"]) == (
        "ts_SampleTeam_SampleMod_1.0.0",
        "ts_SampleTeam_SampleMod_2.0.0",
    )
    assert (file_updates[1]["old_file_id"], file_updates[1]["new_file_id"]) == (
        "ts_SampleTeam_SampleMod_2.0.0",
        "ts_SampleTeam_SampleMod_2.1.0",
    )


def test_fetch_package_summary_save_to_db_and_sync_update(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_cfg.images_dir = tmp_path / "images"
    dummy_mgr = MagicMock()
    dummy_mgr.config = dummy_cfg

    svc = ThunderstoreModService(db, manager=dummy_mgr)

    def fake_get_v1(
        url: str, headers: Any = None, timeout: Any = None, **_kwargs: Any
    ) -> _DummyResponse:
        if url.endswith("/api/experimental/package/SampleAuthor/Sample_Mod/"):
            return _DummyResponse(
                200,
                {
                    "namespace": "SampleAuthor",
                    "name": "Sample_Mod",
                    "full_name": "SampleAuthor-Sample_Mod",
                    "owner": "SampleAuthor",
                    "package_url": "https://thunderstore.io/package/SampleAuthor/Sample_Mod/",
                    "date_created": "2026-01-01T00:00:00Z",
                    "date_updated": "2026-06-01T00:00:00Z",
                    "rating_score": -1,
                    "is_pinned": False,
                    "is_deprecated": False,
                    "total_downloads": -1,
                    "latest": {
                        "namespace": "SampleAuthor",
                        "name": "Sample_Mod",
                        "version_number": "1.2.0",
                        "full_name": "SampleAuthor-Sample_Mod-1.2.0",
                        "description": "Short package summary",
                        "icon": "https://ccdn.thunderstore.io/icons/SampleAuthor-Sample_Mod-1.2.0.png",
                        "dependencies": ["CoreTeam-ModFramework_Pack-5.4.2351"],
                        "download_url": "https://thunderstore.io/package/download/SampleAuthor/Sample_Mod/1.2.0/",
                        "downloads": 4200,
                        "date_created": "2026-06-01T00:00:00Z",
                        "website_url": "https://github.com/SampleAuthor/Sample_Mod",
                        "is_active": True,
                    },
                    "community_listings": [
                        {
                            "has_nsfw_content": True,
                            "categories": ["Mods", "Quality of Life"],
                            "community": "test-community",
                            "review_status": "unreviewed",
                        }
                    ],
                },
            )
        if url.endswith("/api/v1/package-metrics/SampleAuthor/Sample_Mod/"):
            return _DummyResponse(
                200,
                {"downloads": 12500, "rating_score": 85, "latest_version": "1.2.0"},
            )
        if url.endswith("/readme/"):
            return _DummyResponse(
                200,
                {"markdown": "# Sample Mod Readme\nDetailed usage instructions."},
            )
        return _DummyResponse(404, {})

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: fake_get_v1(*a, **kw))
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.get_game_domain", lambda _g: "test_game"
    )

    summary = svc.fetch_package_summary(
        "https://thunderstore.io/c/test-community/p/SampleAuthor/Sample_Mod/"
    )
    assert summary.namespace == "SampleAuthor"
    assert summary.name == "Sample_Mod"
    assert summary.display_name == "Sample Mod"
    assert summary.latest_version == "1.2.0"
    assert summary.rating_score == 85
    assert summary.total_downloads == 12500
    assert summary.has_nsfw_content is True
    assert summary.categories == ["Mods", "Quality of Life"]
    assert "Short package summary" in summary.description
    assert "Detailed usage instructions." in summary.description
    assert len(summary.requirements) == 1

    mod_uid = svc.save_summary_to_db("test_game", summary)
    meta = db.get_mod_metadata("test_game", mod_uid)
    assert meta is not None
    assert meta["name"] == "Sample Mod"
    assert meta["version"] == "1.2.0"
    assert meta["contains_adult_content"] == 1
    assert meta["category_id"] >= 10000

    # Category persisted in game_categories
    cat_name = db.mods.get_category_name("test_game", int(meta["category_id"]))
    assert cat_name == "Mods"

    # Requirements persisted in mod_requirements
    saved_reqs = db.get_mod_requirements("test_game", mod_uid)
    assert len(saved_reqs) == 1
    assert (
        db.identities.get(saved_reqs[0]["req_mod_uid"]).provider_mod_id
        == "CoreTeam/ModFramework_Pack"
    )

    assert db.identities.get(mod_uid).source == ModSourceType.THUNDERSTORE
    tags = {t["tag_id"] for t in db.tags.get_tags_for_mod("test_game", mod_uid)}
    assert tags == {SYSTEM_TAG_ADULT}
    assert {t["tag_id"] for t in db.get_tags("test_game")} == {SYSTEM_TAG_ADULT}

    # If user removes system_adult tag manually, subsequent save_summary_to_db must NOT re-add it
    db.remove_mod_tag("test_game", mod_uid, SYSTEM_TAG_ADULT)
    svc.save_summary_to_db("test_game", summary)
    tags_after = {t["tag_id"] for t in db.tags.get_tags_for_mod("test_game", mod_uid)}
    assert SYSTEM_TAG_ADULT not in tags_after

    # Simulate upstream v1.3.0 release + deprecation flag via sync_mod
    def fake_get_v2(
        url: str, headers: Any = None, timeout: Any = None, **_kwargs: Any
    ) -> _DummyResponse:
        if url.endswith("/api/experimental/package/SampleAuthor/Sample_Mod/"):
            return _DummyResponse(
                200,
                {
                    "namespace": "SampleAuthor",
                    "name": "Sample_Mod",
                    "full_name": "SampleAuthor-Sample_Mod",
                    "owner": "SampleAuthor",
                    "package_url": "https://thunderstore.io/package/SampleAuthor/Sample_Mod/",
                    "date_created": "2026-01-01T00:00:00Z",
                    "date_updated": "2026-07-01T00:00:00Z",
                    "rating_score": 90,
                    "is_pinned": False,
                    "is_deprecated": True,
                    "total_downloads": 15000,
                    "latest": {
                        "namespace": "SampleAuthor",
                        "name": "Sample_Mod",
                        "version_number": "1.3.0",
                        "full_name": "SampleAuthor-Sample_Mod-1.3.0",
                        "description": "Updated summary",
                        "icon": "https://ccdn.thunderstore.io/icons/SampleAuthor-Sample_Mod-1.3.0.png",
                        "dependencies": ["CoreTeam-ModFramework_Pack-5.4.2351"],
                        "download_url": "https://thunderstore.io/package/download/SampleAuthor/Sample_Mod/1.3.0/",
                        "downloads": 5000,
                        "date_created": "2026-07-01T00:00:00Z",
                        "website_url": "https://github.com/SampleAuthor/Sample_Mod",
                        "is_active": True,
                    },
                    "community_listings": [
                        {
                            "has_nsfw_content": True,
                            "categories": ["Mods"],
                            "community": "test-community",
                        }
                    ],
                },
            )
        return fake_get_v1(url, headers=headers, timeout=timeout)

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: fake_get_v2(*a, **kw))
    updated_meta, merged_files, merged_updates, err = svc.sync_mod("test_game", mod_uid)
    assert err is None
    assert updated_meta is not None
    assert updated_meta["version"] == "1.3.0"
    assert merged_files is not None and len(merged_files) == 2
    assert merged_updates is not None and len(merged_updates) == 1
    assert merged_updates[0]["old_file_id"] == "ts_SampleAuthor_Sample_Mod_1.2.0"
    assert merged_updates[0]["new_file_id"] == "ts_SampleAuthor_Sample_Mod_1.3.0"

    tags_synced = {t["tag_id"] for t in db.tags.get_tags_for_mod("test_game", mod_uid)}
    assert SYSTEM_TAG_DEPRECATED in tags_synced


def test_ingest_from_path_with_manifest_and_icon_offline_fallback(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True, exist_ok=True)
    images_dir = tmp_path / "images"

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_cfg.images_dir = images_dir
    dummy_mgr = MagicMock()
    dummy_mgr.config = dummy_cfg

    svc = ThunderstoreModService(db, manager=dummy_mgr)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.get_game_domain",
        lambda _g: "test_game",
    )

    def failing_get(*_args: Any, **_kwargs: Any) -> Any:
        raise requests.ConnectionError("Offline mode")

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: failing_get(*a, **kw))

    # Create a valid Thunderstore .zip archive containing manifest.json and icon.png
    archive_path = tmp_path / "OfflineAuthor-CustomLibrary-2.4.0.zip"
    manifest_data = {
        "name": "CustomLibrary",
        "version_number": "2.4.0",
        "website_url": "https://github.com/OfflineAuthor/CustomLibrary",
        "description": "Offline manifest description",
        "dependencies": ["CoreTeam-ModFramework_Pack-5.4.2351"],
    }

    def png_chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    fake_png = (
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 1, 8, 6, 0, 0, 0))
        + png_chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00\xff\x00\xff\x00\xff"))
        + png_chunk(b"IEND", b"")
    )
    monkeypatch.setattr(
        "dunamodmanager.core.image_cache.is_valid_image", lambda data: data == fake_png
    )
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest_data))
        zf.writestr("icon.png", fake_png)
        zf.writestr("plugins/CustomLibrary.dll", b"MZdummy")

    extracted_manifest = ThunderstoreModService.extract_manifest_from_archive(archive_path)
    assert extracted_manifest is not None
    assert extracted_manifest["name"] == "CustomLibrary"
    assert extracted_manifest["version_number"] == "2.4.0"

    mod_uid = svc.ingest_from_path(
        game_id="test_game",
        source_path=archive_path,
        community="test-community",
    )
    expected_mod_uid = "OfflineAuthor/CustomLibrary"
    assert db.identities.get(mod_uid).provider_mod_id == expected_mod_uid
    assert db.get_tags("test_game") == []

    meta = db.get_mod_metadata("test_game", mod_uid)
    assert meta is not None
    assert meta["name"] == "CustomLibrary"
    assert meta["version"] == "2.4.0"
    assert meta["author"] == "OfflineAuthor"
    assert meta["description"] == "Offline manifest description"
    assert meta["picture_url"] is not None
    assert Path(unquote(urlparse(meta["picture_url"]).path)).read_bytes() == fake_png

    # Verify requirements from manifest.json were saved even when offline
    reqs = db.get_mod_requirements("test_game", mod_uid)
    assert len(reqs) == 1
    assert db.identities.get(reqs[0]["req_mod_uid"]).provider_mod_id == "CoreTeam/ModFramework_Pack"

    # Verify duplicate download check detects the already-ingested archive
    existing_fn = svc.check_existing_download(
        game_id="test_game",
        mod_uid=mod_uid,
        file_id="ts_OfflineAuthor_CustomLibrary_2.4.0",
    )
    assert existing_fn == "OfflineAuthor-CustomLibrary-2.4.0.zip"


def test_base_game_plugin_thunderstore_community() -> None:
    from dunamodmanager.core.plugins.base import BaseGamePlugin

    plugin = BaseGamePlugin(
        game_id="testgame",
        domain_name="testgame",
        display_name="Test Game B",
        steam_app_id="892970",
        thunderstore_community="testgame",
    )
    assert plugin.thunderstore_community == "testgame"
    d = plugin.to_dict()
    assert d["thunderstore_community"] == "testgame"
    restored = BaseGamePlugin.from_dict(d)
    assert restored.thunderstore_community == "testgame"
    generic = BaseGamePlugin.generic("generic_domain", "Generic Name")
    assert generic.thunderstore_community is None


def test_is_thunderstore_archive(tmp_path: Path) -> None:
    # 1. Valid Thunderstore archive
    valid_zip = tmp_path / "AuthorName-ModName-1.2.3.zip"
    manifest_data = {"name": "ModName", "version_number": "1.2.3"}
    with zipfile.ZipFile(valid_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest_data))
        zf.writestr("icon.png", b"fake_png")
    assert ThunderstoreModService.is_thunderstore_archive(valid_zip) is True

    # 2. Valid filename pattern but missing manifest.json
    no_manifest_zip = tmp_path / "AuthorName-ModName-2.0.0.zip"
    with zipfile.ZipFile(no_manifest_zip, "w") as zf:
        zf.writestr("readme.txt", "no manifest here")
    assert ThunderstoreModService.is_thunderstore_archive(no_manifest_zip) is False

    # 3. Invalid filename pattern (not ns-name-ver)
    invalid_name_zip = tmp_path / "ModName_v1.0.0.zip"
    with zipfile.ZipFile(invalid_name_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest_data))
    assert ThunderstoreModService.is_thunderstore_archive(invalid_name_zip) is False

    # 4. Non-zip file
    txt_file = tmp_path / "AuthorName-ModName-1.0.0.txt"
    txt_file.write_text("not a zip")
    assert ThunderstoreModService.is_thunderstore_archive(txt_file) is False

    # 5. Corrupted zip
    corrupt_zip = tmp_path / "AuthorName-ModName-3.0.0.zip"
    corrupt_zip.write_bytes(b"not a valid zip binary content")
    assert ThunderstoreModService.is_thunderstore_archive(corrupt_zip) is False


def test_fetch_community_package_index_caching_and_gzip(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cache_dir = tmp_path / "cache" / "thunderstore"
    monkeypatch.setattr(
        ThunderstoreModService,
        "get_community_index_cache_path",
        lambda _self, comm: cache_dir / f"{comm}_index.json.gz",
    )

    sample_listing = [
        {
            "namespace": "TestAuthor",
            "name": "CoolMod",
            "description": "A very cool mod",
            "icon": "https://example.com/icon.png",
            "is_pinned": False,
            "is_deprecated": False,
            "has_nsfw_content": False,
            "categories": ["Mods"],
            "package_url": "https://thunderstore.io/c/test-comm/p/TestAuthor/CoolMod/",
            "versions": [
                {
                    "version_number": "1.0.0",
                    "full_name": "TestAuthor-CoolMod-1.0.0",
                    "description": "A very cool mod",
                    "icon": "https://example.com/icon.png",
                    "dependencies": [],
                    "download_url": "https://example.com/download.zip",
                    "downloads": 100,
                    "date_created": "2026-01-01T00:00:00Z",
                    "website_url": "https://example.com",
                    "is_active": True,
                    "file_size": 1024,
                }
            ],
        }
    ]
    json_bytes = json.dumps(sample_listing).encode("utf-8")
    gz_bytes = gzip.compress(json_bytes)

    call_count = 0
    requested_headers: list[dict[str, str]] = []

    class _MockListingResponse:
        def __init__(self, status_code: int, raw_bytes: bytes, headers: dict[str, str]) -> None:
            self.status_code = status_code
            self._bytes = raw_bytes
            self.content = raw_bytes
            self.headers = headers

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                raise requests.HTTPError(f"HTTP {self.status_code}")

        def iter_content(self, chunk_size: int = 65536):
            for i in range(0, len(self._bytes), chunk_size):
                yield self._bytes[i : i + chunk_size]

    def mock_get(url: str, headers: dict[str, str] | None = None, **_kwargs: Any) -> Any:
        nonlocal call_count
        call_count += 1
        requested_headers.append(headers or {})
        if call_count == 1:
            return _MockListingResponse(
                200, gz_bytes, {"Last-Modified": "Mon, 20 Oct 2026 00:00:00 GMT"}
            )
        # Second call: 304 Not Modified
        return _MockListingResponse(304, b"", {"Last-Modified": "Mon, 20 Oct 2026 00:00:00 GMT"})

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: mock_get(*a, **kw))

    db = MagicMock()
    svc = ThunderstoreModService(db)

    # Initial fetch: downloads and populates cache
    index1 = svc.fetch_community_package_index("test-comm")
    assert index1 is not None
    mod_uid = "TestAuthor/CoolMod".casefold()
    assert mod_uid in index1
    assert index1[mod_uid]["name"] == "CoolMod"
    assert (cache_dir / "test-comm_index.json.gz").exists()
    assert call_count == 1

    # Second fetch: passes If-Modified-Since, receives 304, reads from cache
    index2 = svc.fetch_community_package_index("test-comm")
    assert index2 is not None
    assert mod_uid in index2
    assert call_count == 2
    assert "If-Modified-Since" in requested_headers[1]
    assert "20 Oct 2026" in requested_headers[1]["If-Modified-Since"]


def test_summary_from_package_listing_and_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("requests.Session.get", lambda *args, **kwargs: _DummyResponse(404, {}))
    listing_item = {
        "namespace": "TeamA",
        "name": "AwesomeTool",
        "description": "An awesome tool",
        "icon": "https://example.com/icon.png",
        "is_pinned": False,
        "is_deprecated": True,
        "has_nsfw_content": True,
        "categories": ["Tools"],
        "package_url": "https://thunderstore.io/c/test-comm/p/TeamA/AwesomeTool/",
        "versions": [
            {
                "version_number": "2.0.0",
                "full_name": "TeamA-AwesomeTool-2.0.0",
                "description": "Version 2",
                "icon": "https://example.com/icon.png",
                "dependencies": [],
                "download_url": "https://example.com/download_2.zip",
                "downloads": 200,
                "date_created": "2026-02-01T00:00:00Z",
                "website_url": "https://example.com/tool",
                "is_active": True,
                "file_size": 2048,
            },
            {
                "version_number": "1.0.0",
                "full_name": "TeamA-AwesomeTool-1.0.0",
                "description": "Version 1",
                "icon": "https://example.com/icon.png",
                "dependencies": [],
                "download_url": "https://example.com/download_1.zip",
                "downloads": 100,
                "date_created": "2026-01-01T00:00:00Z",
                "website_url": "https://example.com/tool",
                "is_active": True,
                "file_size": 1024,
            },
        ],
    }

    db = MagicMock()
    db.get_mod_metadata.return_value = {
        "name": "AwesomeTool",
        "version": "1.0.0",
        "author": "TeamA",
        "custom_url": "https://thunderstore.io/c/test-comm/p/TeamA/AwesomeTool/",
    }
    db.get_mod_files_all.return_value = []
    db.get_mod_file_updates_all.return_value = []

    svc = ThunderstoreModService(db)
    summary = svc.summary_from_package_listing(listing_item, community="test-comm")
    assert summary is not None
    assert summary.name == "AwesomeTool"
    assert summary.author == "TeamA"
    assert summary.latest_version == "2.0.0"
    assert summary.is_deprecated is True
    assert summary.has_nsfw_content is True

    # Test sync_mod_from_listing
    mod_uid = "00000000-0000-4000-8000-000000000001"
    db.identities.get.return_value = ProviderModReference(
        "test_game", ModSourceType.THUNDERSTORE, "TeamA/AwesomeTool"
    )
    db.identities.get.return_value = __import__("types").SimpleNamespace(
        mod_uid=mod_uid,
        game_domain="test_game",
        source=ModSourceType.THUNDERSTORE,
        provider_mod_id="TeamA/AwesomeTool",
    )
    updated_meta, merged_files, merged_updates, err = svc.sync_mod_from_listing(
        "test_game",
        mod_uid,
        listing_item,
        community="test-comm",
    )
    assert err is None
    assert updated_meta is not None
    assert updated_meta["version"] == "2.0.0"
    assert updated_meta["is_deprecated"] is True
    assert merged_files is not None and len(merged_files) == 2


def test_activity_service_thunderstore_labels_and_deprecated(isolated_db) -> None:
    from dunamodmanager.core.services.activity_service import ActivityService

    db = isolated_db
    act_svc = ActivityService(db)

    ts_mod_uid = db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.THUNDERSTORE, "SomeAuthor/SomeMod")
    ).mod_uid

    # 1. Unavailable on Thunderstore
    ok = act_svc.record_mod_unavailable(
        "test_game",
        ts_mod_uid,
        "SomeMod",
        "not_found",
        reason="not_found",
    )
    assert ok is True
    feed = db.get_activity_feed("test_game")
    card = next(c for c in feed if c["mod_uid"] == ts_mod_uid)
    assert "Thunderstore" in card["description"]

    # 2. Mod deprecated
    dep_ok = act_svc.record_mod_deprecated(
        "test_game",
        ts_mod_uid,
        "SomeMod",
        version="1.2.3",
    )
    assert dep_ok is True
    feed_dep = db.get_activity_feed("test_game")
    dep_card = next(
        c for c in feed_dep if c["mod_uid"] == ts_mod_uid and c["category_name"] == "MOD_DEPRECATED"
    )
    assert dep_card["category_id"] == 11
    assert "Thunderstore" in dep_card["description"]


def test_local_mod_scanner_auto_upgrades_offsite_to_thunderstore(
    isolated_db,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dunamodmanager.core.services.local_mod_scanner import LocalModScanner

    db = isolated_db
    dl_dir = tmp_path / "downloads" / "testgame"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_cfg.images_dir = tmp_path / "images"
    dummy_cfg.auto_detect_mod_updates = True
    dummy_mgr = MagicMock(spec=["config"])
    dummy_mgr.config = dummy_cfg

    def failing_get(*_args: Any, **_kwargs: Any) -> Any:
        raise requests.ConnectionError("Offline mode")

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: failing_get(*a, **kw))

    from dunamodmanager.core.parser import extract_mod_info

    scanner = LocalModScanner(db, manager=dummy_mgr, extract_mod_info_fn=extract_mod_info)

    # Create a Thunderstore archive on disk
    archive_name = "AutoAuthor-UpgradedMod-1.0.0.zip"
    archive_path = dl_dir / archive_name
    manifest_data = {
        "name": "UpgradedMod",
        "version_number": "1.0.0",
        "website_url": "https://thunderstore.io/package/AutoAuthor/UpgradedMod/",
        "description": "Auto-upgrade test",
        "dependencies": [],
    }
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest_data))
        zf.writestr("plugins/UpgradedMod.dll", b"dummy")

    # Register as an old offsite mod initially
    old_mod_uid = local_mod_identity(db, "testgame").mod_uid
    db.save_mod_metadata(
        "testgame",
        old_mod_uid,
        {"name": "UpgradedMod", "version": "1.0.0", "author": "AutoAuthor"},
    )
    db.save_downloaded_archive(
        "testgame",
        old_mod_uid,
        "file_1",
        archive_name,
        1000,
        "",
    )

    results = scanner.scan_local_mods("testgame")

    expected_ts_id = old_mod_uid
    scanned = next((m for m in results if m.get("mod_uid") == expected_ts_id), None)
    assert scanned is not None
    assert scanned["title"] == "UpgradedMod"

    # Verify downloaded_archives was updated to point to the new TS ID
    with db.get_connection() as conn:
        cur = conn.execute(
            "SELECT mod_uid FROM downloaded_archives WHERE game_id = ? AND file_name = ?",
            ("testgame", archive_name),
        )
        row = cur.fetchone()
        assert row is not None
        assert row["mod_uid"] == expected_ts_id


def test_parse_and_fetch_mods_thunderstore_targeted_and_bulk(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from dunamodmanager.core.config import config
    from dunamodmanager.core.plugins.base import BaseGamePlugin
    from dunamodmanager.core.plugins.registry import plugin_registry
    from dunamodmanager.core.services.mod_metadata_sync import parse_and_fetch_mods

    plugin_registry._plugins["testgame"] = BaseGamePlugin(
        game_id="testgame",
        domain_name="testgame",
        display_name="Test Game B",
        thunderstore_community="testgame",
    )
    db = isolated_db
    db_path = db.db_path
    dl_dir = tmp_path / "downloads" / "testgame"
    dl_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "db_path", db_path)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _domain: dl_dir)

    mod_uid = db.identities.get_or_create(
        ProviderModReference("testgame", ModSourceType.THUNDERSTORE, "AuthorX/ModX")
    ).mod_uid
    archive_name = "AuthorX-ModX-1.0.0.zip"
    archive_path = dl_dir / archive_name
    archive_path.write_bytes(b"dummy zip content")

    # Save to downloaded_archives and mod_metadata
    db.save_downloaded_archive("testgame", mod_uid, "file_1", archive_name, 1024, "")
    db.save_mod_metadata(
        "testgame",
        mod_uid,
        {
            "name": "ModX",
            "version": "1.0.0",
            "author": "AuthorX",
            "custom_url": "https://thunderstore.io/c/testgame/p/AuthorX/ModX/",
            "updated_timestamp": 100,
            "category_id": 0,
        },
    )
    db.save_categories("testgame", [{"category_id": 1, "name": "General"}])

    # 1. Targeted sync (< 15 mods)
    requested_urls: list[str] = []

    def mock_get(url: str, **_kwargs: Any) -> Any:
        requested_urls.append(url)
        if "/changelog/" in url:
            return _DummyResponse(200, {"markdown": "## New in 1.1.0\n- Bugfixes"})
        if "/package/AuthorX/ModX/" in url:
            return _DummyResponse(
                200,
                {
                    "name": "ModX",
                    "namespace": "AuthorX",
                    "description": "Updated ModX",
                    "is_deprecated": False,
                    "has_nsfw_content": False,
                    "package_url": "https://thunderstore.io/c/testgame/p/AuthorX/ModX/",
                    "categories": ["Mods"],
                    "versions": [
                        {
                            "version_number": "1.1.0",
                            "full_name": "AuthorX-ModX-1.1.0",
                            "description": "Updated ModX",
                            "icon": "https://example.com/icon.png",
                            "dependencies": [],
                            "download_url": "https://example.com/download.zip",
                            "downloads": 500,
                            "date_created": "2026-06-01T00:00:00Z",
                            "website_url": "https://example.com",
                            "file_size": 2048,
                            "is_active": True,
                        }
                    ],
                },
            )
        return _DummyResponse(404, {})

    monkeypatch.setattr("requests.Session.get", lambda _s, *a, **kw: mock_get(*a, **kw))

    parse_and_fetch_mods("testgame", force_fetch=True, mod_uids=[mod_uid])

    meta = db.get_mod_metadata("testgame", mod_uid)
    assert meta is not None
    assert meta["version"] == "1.1.0"
    assert any("/changelog/" in u for u in requested_urls)

    # 2. Bulk sync (>= 15 mods)
    bulk_ids = [
        db.identities.get_or_create(
            ProviderModReference("testgame", ModSourceType.THUNDERSTORE, f"Author{i}/Mod{i}")
        ).mod_uid
        for i in range(16)
    ]
    called_bulk = False

    def mock_fetch_index(comm: str) -> dict[str, Any]:
        nonlocal called_bulk
        called_bulk = True
        assert comm == "testgame"
        # Return mock index containing all bulk mods
        idx = {}
        for i, b_id in enumerate(bulk_ids):
            idx[f"author{i}/mod{i}"] = {
                "namespace": f"Author{i}",
                "name": f"Mod{i}",
                "description": "Bulk mod",
                "icon": "https://example.com/icon.png",
                "is_pinned": False,
                "is_deprecated": False,
                "has_nsfw_content": False,
                "categories": ["Mods"],
                "package_url": "https://thunderstore.io/c/testgame/p/Author0/Mod0/",
                "versions": [
                    {
                        "version_number": "1.0.0",
                        "full_name": "Author0-Mod0-1.0.0",
                        "description": "Bulk mod",
                        "icon": "https://example.com/icon.png",
                        "dependencies": [],
                        "download_url": "https://example.com/dl.zip",
                        "downloads": 10,
                        "date_created": "2026-01-01T00:00:00Z",
                        "website_url": "https://example.com",
                        "file_size": 1024,
                        "is_active": True,
                    }
                ],
            }
        return idx

    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.ThunderstoreModService.fetch_community_package_index",
        lambda _self, comm: mock_fetch_index(comm),
    )

    # Populate DB with 16 TS mods so they are detected as to_fetch
    for i, b_id in enumerate(bulk_ids):
        b_fn = f"archive_{b_id}.zip"
        (dl_dir / b_fn).write_bytes(b"dummy")
        db.save_downloaded_archive("testgame", b_id, f"file_{i}", b_fn, 1024, "")
        db.save_mod_metadata(
            "testgame",
            b_id,
            {
                "name": f"Mod {b_id}",
                "version": "0.9.0",
                "custom_url": f"https://thunderstore.io/c/testgame/p/Author0/Mod{i}/",
            },
        )

    parse_and_fetch_mods("testgame", force_fetch=True, mod_uids=bulk_ids)
    assert called_bulk is True


class _TrackableResponse(_DummyResponse):
    """HTTP response double with headers and close tracking for transport tests."""

    def __init__(
        self,
        status_code: int,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> None:
        super().__init__(status_code, payload)
        self.headers = headers or {}
        self.content = content if content is not None else b""
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_get_retries_on_429_with_retry_after_and_succeeds(tmp_path, monkeypatch) -> None:
    sleep_calls: list[float] = []
    seen_kwargs: list[dict[str, Any]] = []
    responses = [
        _TrackableResponse(429, {}, headers={"Retry-After": "3"}),
        _TrackableResponse(200, {"ok": True}),
    ]
    recorded_responses = list(responses)

    def fake_get(_session, _url: str, **kwargs: Any) -> _TrackableResponse:
        seen_kwargs.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        resp = svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert resp.status_code == 200
        assert resp.json() == {"ok": True}
        assert recorded_responses[0].closed is True
        assert recorded_responses[1].closed is False
        assert sleep_calls == [3.0]
        assert all(kw.get("allow_redirects") is False for kw in seen_kwargs)
    finally:
        svc.close()
        db.close()


def test_get_429_exhaustion_raises_rate_limit_error(tmp_path, monkeypatch) -> None:
    sleep_calls: list[float] = []
    responses = [_TrackableResponse(429, {}, headers={"Retry-After": "2"}) for _ in range(4)]

    monkeypatch.setattr("requests.Session.get", lambda _s, _u, **_kw: responses.pop(0))
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        with pytest.raises(RateLimitError, match="429"):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert sleep_calls == [2.0, 2.0, 2.0]
    finally:
        svc.close()
        db.close()


def test_get_retries_transient_5xx_and_network_errors_until_success(tmp_path, monkeypatch) -> None:
    sleep_calls: list[float] = []
    r503 = _TrackableResponse(503, {})
    r200 = _TrackableResponse(200, {"recovered": True})
    outcomes: list[Any] = [
        requests.ConnectionError("reset by peer"),
        r503,
        requests.Timeout("read timed out"),
        r200,
    ]

    def fake_get(_session, _url: str, **_kwargs: Any) -> _TrackableResponse:
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.random.uniform",
        lambda _a, _b: 0.25,
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        resp = svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert resp.status_code == 200
        assert r503.closed is True
        assert sleep_calls == [1.25, 2.25, 4.25]
    finally:
        svc.close()
        db.close()


def test_get_transient_5xx_and_connection_exhaustion(tmp_path, monkeypatch) -> None:
    sleep_calls: list[float] = []
    monkeypatch.setattr(
        "requests.Session.get",
        lambda _s, _u, **_kw: _TrackableResponse(502, {}),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.random.uniform",
        lambda _a, _b: 0.5,
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        with pytest.raises(requests.HTTPError, match="502"):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert sleep_calls == [1.5, 2.5, 4.5]

        sleep_calls.clear()

        def always_chunked_err(_s, _u, **_kw):
            raise requests.exceptions.ChunkedEncodingError("truncated")

        monkeypatch.setattr("requests.Session.get", always_chunked_err)
        with pytest.raises(requests.exceptions.ChunkedEncodingError):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert sleep_calls == [1.5, 2.5, 4.5]
    finally:
        svc.close()
        db.close()


def test_get_rejects_unexpected_3xx_redirect_and_preserves_304_and_404(
    tmp_path, monkeypatch
) -> None:
    redirect_resp = _TrackableResponse(302, {}, headers={"Location": "https://evil.example/api"})
    monkeypatch.setattr("requests.Session.get", lambda _s, _u, **_kw: redirect_resp)

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        with pytest.raises(requests.HTTPError, match="unexpected redirect"):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert redirect_resp.closed is True

        # 304 Not Modified must still be returned for conditional index requests
        not_modified_resp = _TrackableResponse(304, {})
        monkeypatch.setattr("requests.Session.get", lambda _s, _u, **_kw: not_modified_resp)
        assert (
            svc._get("https://thunderstore.io/c/test/api/v1/package-listing-index/").status_code
            == 304
        )

        # 404 must still be returned so optional endpoints (changelog/readme) degrade cleanly
        not_found_resp = _TrackableResponse(404, {})
        monkeypatch.setattr("requests.Session.get", lambda _s, _u, **_kw: not_found_resp)
        assert svc._fetch_version_changelog("SampleAuthor", "SampleMod", "1.0.0") == ""
    finally:
        svc.close()
        db.close()


@pytest.mark.parametrize(
    "bad_chunk_url",
    [
        "https://evil.example.com/chunk-0.json.gz",
        "http://thunderstore.io/chunk-0.json.gz",
        "file:///etc/passwd",
    ],
)
def test_fetch_community_package_index_rejects_untrusted_chunk_url(
    tmp_path, monkeypatch, bad_chunk_url: str
) -> None:
    requested_urls: list[str] = []

    def fake_get(_session, url: str, **_kwargs: Any) -> _TrackableResponse:
        requested_urls.append(url)
        return _TrackableResponse(200, [bad_chunk_url])

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(
        ThunderstoreModService,
        "get_community_index_cache_path",
        staticmethod(lambda comm: tmp_path / f"{comm}_index.json.gz"),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        with pytest.raises(ValueError):
            svc._fetch_community_package_index("test-community")
        assert len(requested_urls) == 1
        assert bad_chunk_url not in requested_urls
    finally:
        svc.close()
        db.close()


def test_request_pacing_throttles_when_token_bucket_empty(tmp_path, monkeypatch) -> None:
    sleep_calls: list[float] = []
    now = 100.0
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.monotonic",
        lambda: now,
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )
    monkeypatch.setattr(
        "requests.Session.get",
        lambda _s, _u, **_kw: _TrackableResponse(200, {"ok": True}),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        for _ in range(11):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert len(sleep_calls) == 1
        assert sleep_calls[0] == pytest.approx(0.1)
    finally:
        svc.close()
        db.close()


def test_request_pacing_staggers_concurrent_waiters(tmp_path, monkeypatch) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    sleep_calls: list[float] = []
    sleep_lock = threading.Lock()
    now = 100.0
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.monotonic",
        lambda: now,
    )

    def record_sleep(sec: float) -> None:
        with sleep_lock:
            sleep_calls.append(sec)

    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        record_sleep,
    )
    monkeypatch.setattr(
        "requests.Session.get",
        lambda _s, _u, **_kw: _TrackableResponse(200, {"ok": True}),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        for _ in range(10):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert sleep_calls == []

        barrier = threading.Barrier(3)

        def worker() -> None:
            barrier.wait(timeout=5.0)
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(worker) for _ in range(3)]
            for fut in futures:
                fut.result(timeout=5.0)

        assert sorted(sleep_calls) == [
            pytest.approx(0.1),
            pytest.approx(0.2),
            pytest.approx(0.3),
        ]
    finally:
        svc.close()
        db.close()


def test_get_429_without_retry_after_uses_backoff_and_overrides_allow_redirects(
    tmp_path, monkeypatch
) -> None:
    sleep_calls: list[float] = []
    seen_kwargs: list[dict[str, Any]] = []
    responses = [
        _TrackableResponse(429, {}, headers={}),
        _TrackableResponse(200, {"ok": True}),
    ]

    def fake_get(_session, _url: str, **kwargs: Any) -> _TrackableResponse:
        seen_kwargs.append(kwargs)
        return responses.pop(0)

    monkeypatch.setattr("requests.Session.get", fake_get)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.random.uniform",
        lambda _a, _b: 0.25,
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)
    try:
        resp = svc._get(
            "https://thunderstore.io/api/experimental/package/A/B/",
            allow_redirects=True,
        )
        assert resp.status_code == 200
        assert sleep_calls == [1.25]
        assert all(kw.get("allow_redirects") is False for kw in seen_kwargs)
    finally:
        svc.close()
        db.close()


def test_get_close_mid_retry_aborts_without_sleeping_and_closes_session(
    tmp_path, monkeypatch
) -> None:
    sleep_calls: list[float] = []
    closed_sessions: list[requests.Session] = []
    original_close = requests.Session.close

    def track_close(session: requests.Session) -> None:
        closed_sessions.append(session)
        original_close(session)

    monkeypatch.setattr("requests.Session.close", track_close)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep",
        lambda sec: sleep_calls.append(sec),
    )

    db = DatabaseManager(tmp_path / "mods.db")
    svc = ThunderstoreModService(db)

    def fake_get(_session, _url: str, **_kwargs: Any) -> _TrackableResponse:
        svc.close()
        return _TrackableResponse(503, {})

    monkeypatch.setattr("requests.Session.get", fake_get)
    try:
        with pytest.raises(RuntimeError, match="closed"):
            svc._get("https://thunderstore.io/api/experimental/package/A/B/")
        assert sleep_calls == []
        assert len(closed_sessions) == 1
        assert svc._idle_sessions == []
    finally:
        svc.close()
        db.close()
