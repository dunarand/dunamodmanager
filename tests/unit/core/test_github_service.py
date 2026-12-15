"""Unit tests for GitHubModService, release update chains, scanner, and parser integration."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import requests

from dunamodmanager.core.api.auth import (
    delete_github_token,
    get_github_token,
    set_github_token,
)
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_metadata_sync import (
    ModCheckStatus,
    _filter_candidates_for_update,
    _scan_and_sync_local_downloads,
    parse_and_fetch_mods,
)
from tests.test_doubles import DummyHTTPResponse as _DummyResponse


def test_repo_fetch_reuses_session_and_close_releases_it(tmp_path, monkeypatch):
    session = MagicMock()
    session.get.side_effect = [
        _DummyResponse(200, {"description": "Test Mod"}),
        _DummyResponse(200, []),
        _DummyResponse(404, {}),
    ]
    create_session = MagicMock(return_value=session)
    monkeypatch.setattr(requests, "Session", create_session)
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.get_github_token", lambda: None
    )
    db = DatabaseManager(tmp_path / "mods.db")
    service = GitHubModService(db)
    try:
        result = service.fetch_repo_summary("TestTeam/TestRepo", include_readme=True)
        assert result.description == "Test Mod"
        assert session.get.call_count == 3
        create_session.assert_called_once_with()
    finally:
        service.close()
        db.close()
    session.close.assert_called_once_with()


def test_github_token_keyring_roundtrip(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DMM_DEV_PLAINTEXT_KEYRING", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert get_github_token() is None

    set_github_token("  ghp_sample_token_12345  ")
    assert get_github_token() == "ghp_sample_token_12345"

    # Setting empty string deletes token
    set_github_token("   ")
    assert get_github_token() is None

    set_github_token("ghp_another_token")
    delete_github_token()
    assert get_github_token() is None


def test_build_files_and_update_chain_single_and_multi_assets() -> None:
    releases = [
        {
            "id": 200,
            "tag_name": "v2.0.0",
            "name": "Release 2.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-05-01T12:00:00Z",
            "body": "Major update notes",
            "assets": [
                {
                    "id": 2001,
                    "name": "SampleMod_Main_v2.0.0.zip",
                    "size": 204800,
                    "updated_at": "2026-05-01T12:05:00Z",
                    "browser_download_url": "https://github.com/org/sample/releases/download/v2.0.0/SampleMod_Main_v2.0.0.zip",
                },
                {
                    "id": 2002,
                    "name": "SampleMod_Optional_v2.0.0.jar",
                    "size": 102400,
                    "updated_at": "2026-05-01T12:05:00Z",
                    "browser_download_url": "https://github.com/org/sample/releases/download/v2.0.0/SampleMod_Optional_v2.0.0.jar",
                },
                {
                    "id": 2003,
                    "name": "checksums.txt",
                    "size": 128,
                    "updated_at": "2026-05-01T12:05:00Z",
                    "browser_download_url": "https://github.com/org/sample/releases/download/v2.0.0/checksums.txt",
                },
            ],
        },
        {
            "id": 100,
            "tag_name": "v1.0.0",
            "name": "Release 1.0",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-01-01T12:00:00Z",
            "body": "Initial release",
            "assets": [
                {
                    "id": 1001,
                    "name": "SampleMod_Main_v1.0.0.zip",
                    "size": 153600,
                    "updated_at": "2026-01-01T12:05:00Z",
                    "browser_download_url": "https://github.com/org/sample/releases/download/v1.0.0/SampleMod_Main_v1.0.0.zip",
                },
                {
                    "id": 1002,
                    "name": "SampleMod_Optional_v1.0.0.jar",
                    "size": 51200,
                    "updated_at": "2026-01-01T12:05:00Z",
                    "browser_download_url": "https://github.com/org/sample/releases/download/v1.0.0/SampleMod_Optional_v1.0.0.jar",
                },
            ],
        },
    ]

    latest_assets, all_files, file_updates, latest_ver, max_ts, releases_out = (
        GitHubModService.build_files_and_releases(releases, "org", "sample")
    )

    assert latest_ver == "2.0.0"
    assert max_ts > 0
    assert len(latest_assets) == 2
    assert len(all_files) == 4

    # Latest release files are MAIN (category_id=1), older are OLD_VERSION (category_id=4)
    latest_fids = {f["file_id"] for f in all_files if f["category_id"] == 1}
    older_fids = {f["file_id"] for f in all_files if f["category_id"] == 4}
    assert latest_fids == {"2001", "2002"}
    assert older_fids == {"1001", "1002"}

    # Update chain maps 1001 -> 2001 and 1002 -> 2002 without cross-contaminating variants
    edges = {(u["old_file_id"], u["new_file_id"]) for u in file_updates}
    assert edges == {("1001", "2001"), ("1002", "2002")}

    assert len(releases_out) == 2
    assert releases_out[0].version == "2.0.0"
    assert len(releases_out[0].assets) == 2
    assert releases_out[1].version == "1.0.0"
    assert len(releases_out[1].assets) == 2


def test_build_release_discovers_zstd_tar_asset_and_parses_its_title() -> None:
    name = "sample-mod-v2.0.tar.zst"
    url = f"https://example.test/releases/{name}"
    releases = [
        {
            "tag_name": "v2.0",
            "assets": [{"id": 2001, "name": name, "browser_download_url": url}],
        }
    ]

    assets, files, *_ = GitHubModService.build_files_and_releases(releases, "org", "repo")

    assert [(asset.name, asset.display_name, asset.download_url) for asset in assets] == [
        (name, "sample mod", url)
    ]
    assert [file["file_name"] for file in files] == [name]


def test_fetch_repo_summary_and_ingest_from_path(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_mgr = MagicMock()
    dummy_mgr.config = dummy_cfg

    svc = GitHubModService(db, manager=dummy_mgr)

    readme_b64 = base64.b64encode(b"# Sample Mod\nDetailed README instructions.").decode("ascii")

    def fake_get(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        if url.endswith("/repos/sample-org/sample-mod"):
            return _DummyResponse(
                200,
                {
                    "name": "sample-mod",
                    "description": "Short summary",
                    "html_url": "https://github.com/sample-org/sample-mod",
                    "updated_at": "2026-06-01T00:00:00Z",
                    "owner": {
                        "login": "sample-org",
                        "avatar_url": "https://avatars.githubusercontent.com/u/1",
                    },
                },
            )
        if "/releases" in url:
            return _DummyResponse(
                200,
                [
                    {
                        "id": 50,
                        "tag_name": "v1.4.0",
                        "name": "v1.4.0",
                        "draft": False,
                        "published_at": "2026-06-01T00:00:00Z",
                        "body": "Changelog v1.4.0",
                        "assets": [
                            {
                                "id": 9001,
                                "name": "sample-mod-v1.4.0.zip",
                                "size": 4096,
                                "updated_at": "2026-06-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.4.0/sample-mod-v1.4.0.zip",
                            }
                        ],
                    }
                ],
            )
        if url.endswith("/readme"):
            return _DummyResponse(200, {"encoding": "base64", "content": readme_b64})
        return _DummyResponse(404, {})

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get(*a, **kw))

    archive_src = tmp_path / "sample-mod-v1.4.0.zip"
    archive_src.write_bytes(b"PK\x03\x04dummyarchive")

    mod_uid = svc.ingest_from_path(
        game_id="testgame",
        source_path=archive_src,
        github_url="https://github.com/sample-org/sample-mod",
    )

    assert str(UUID(mod_uid)) == mod_uid
    identity = db.identities.get(mod_uid)
    assert identity.source == ModSourceType.GITHUB
    assert identity.provider_mod_id == "sample-org/sample-mod"
    meta = db.get_mod_metadata("testgame", mod_uid)
    assert meta is not None
    assert meta["author"] == "sample-org"
    assert meta["custom_url"] == "https://github.com/sample-org/sample-mod"
    assert "Detailed README instructions" in meta["description"]
    assert "Short summary" in meta["description"]

    # Verify repo_description field in GitHubRepoSummary
    summary_direct = svc.fetch_repo_summary("https://github.com/sample-org/sample-mod")
    assert summary_direct.repo_description == "Short summary"

    assert db.get_tags("testgame") == []

    # Verify sync_mod updates version when a new release appears upstream
    def fake_get_v2(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        if "/releases" in url:
            return _DummyResponse(
                200,
                [
                    {
                        "id": 51,
                        "tag_name": "v1.5.0",
                        "name": "v1.5.0",
                        "draft": False,
                        "published_at": "2026-07-01T00:00:00Z",
                        "body": "Changelog v1.5.0",
                        "assets": [
                            {
                                "id": 9002,
                                "name": "sample-mod-v1.5.0.zip",
                                "size": 8192,
                                "updated_at": "2026-07-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.5.0/sample-mod-v1.5.0.zip",
                            }
                        ],
                    },
                    {
                        "id": 50,
                        "tag_name": "v1.4.0",
                        "name": "v1.4.0",
                        "draft": False,
                        "published_at": "2026-06-01T00:00:00Z",
                        "body": "Changelog v1.4.0",
                        "assets": [
                            {
                                "id": 9001,
                                "name": "sample-mod-v1.4.0.zip",
                                "size": 4096,
                                "updated_at": "2026-06-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.4.0/sample-mod-v1.4.0.zip",
                            }
                        ],
                    },
                ],
            )
        return fake_get(url, headers=headers, timeout=timeout)

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get_v2(*a, **kw))
    updated_meta, files, file_updates, err = svc.sync_mod("testgame", mod_uid)
    assert err is None
    assert updated_meta is not None
    assert updated_meta["version"] == "1.5.0"
    assert files is not None and len(files) == 2
    assert file_updates is not None and len(file_updates) == 1
    assert file_updates[0]["old_file_id"] == "9001"
    assert file_updates[0]["new_file_id"] == "9002"


def test_github_service_offline_fallback_and_invalid_url(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    dl_dir = tmp_path / "downloads" / "test_game"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_mgr = MagicMock()
    dummy_mgr.config = dummy_cfg

    svc = GitHubModService(isolated_db, manager=dummy_mgr)

    with pytest.raises(ValueError, match="Invalid GitHub repository URL"):
        svc.fetch_repo_summary("https://example.com/not-github")

    # Simulate network failure during local ingest -> falls back to local filename heuristics
    def failing_get(*_args: Any, **_kwargs: Any) -> Any:
        raise requests.ConnectionError("Network unreachable")

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: failing_get(*a, **kw))

    archive_src = tmp_path / "AwesomeTool_v2.3.zip"
    archive_src.write_bytes(b"PK\x03\x04offline")

    mod_uid = svc.ingest_from_path(
        game_id="testgame",
        source_path=archive_src,
        github_url="https://github.com/offline-author/awesome-tool",
    )
    meta = isolated_db.get_mod_metadata("testgame", mod_uid)
    assert meta is not None
    assert meta["version"] == "2.3"
    assert meta["author"] == "offline-author"
    assert meta["custom_url"] == "https://github.com/offline-author/awesome-tool"


def test_scanner_and_parser_github_update_detection_and_activity_feed(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db_path = isolated_db.db_path
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "testgame"
    dl_dir.mkdir(parents=True, exist_ok=True)

    from dunamodmanager.core import config as config_mod

    monkeypatch.setattr(config_mod.config, "db_path", db_path)
    monkeypatch.setattr(config_mod.config, "get_game_download_dir", lambda _g: dl_dir)
    monkeypatch.setattr(config_mod.config, "smart_update_enabled", False)
    monkeypatch.setattr(config_mod.config, "smart_update_skip_unstaged", False)
    monkeypatch.setattr(
        "dunamodmanager.core.services.mod_metadata_sync.get_game_domain", lambda _g: "testgame"
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.local_mod_scanner.get_game_domain", lambda _g: "testgame"
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.get_game_domain", lambda _g: "testgame"
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.activity_service.get_game_domain", lambda _g: "testgame"
    )

    dummy_mgr = MagicMock()
    dummy_mgr.config = config_mod.config
    svc = GitHubModService(db, manager=dummy_mgr)

    # 1. Ingest initial v1.4.0 GitHub release
    def fake_get_v1(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        if url.endswith("/repos/sample-org/sample-mod"):
            return _DummyResponse(
                200,
                {
                    "name": "sample-mod",
                    "description": "Sample GitHub Mod",
                    "html_url": "https://github.com/sample-org/sample-mod",
                    "updated_at": "2026-06-01T00:00:00Z",
                    "owner": {"login": "sample-org", "avatar_url": ""},
                },
            )
        if "/releases" in url:
            return _DummyResponse(
                200,
                [
                    {
                        "id": 50,
                        "tag_name": "v1.4.0",
                        "name": "v1.4.0",
                        "draft": False,
                        "published_at": "2026-06-01T00:00:00Z",
                        "body": "Changelog v1.4.0",
                        "assets": [
                            {
                                "id": 9001,
                                "name": "sample-mod-v1.4.0.zip",
                                "size": 4096,
                                "updated_at": "2026-06-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.4.0/sample-mod-v1.4.0.zip",
                            }
                        ],
                    }
                ],
            )
        return _DummyResponse(404, {})

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get_v1(*a, **kw))

    archive_src = tmp_path / "sample-mod-v1.4.0.zip"
    archive_src.write_bytes(b"PK\x03\x04v140")
    mod_uid = svc.ingest_from_path(
        game_id="testgame",
        source_path=archive_src,
        github_url="https://github.com/sample-org/sample-mod",
    )

    # Verify download history includes github_* mod
    history_rows = db.get_download_history()
    assert any(r["mod_uid"] == mod_uid for r in history_rows)

    # 2. Verify _scan_and_sync_local_downloads preserves github_* mod_uid and does not delete it
    found_ids, files_by_mod = _scan_and_sync_local_downloads(dl_dir, "testgame", db)
    assert mod_uid in found_ids
    assert mod_uid in files_by_mod
    assert db.get_mod_metadata("testgame", mod_uid) is not None

    # 3. Verify _filter_candidates_for_update keeps github_* mod in update candidate pool
    candidates = _filter_candidates_for_update(
        "testgame",
        found_ids,
        None,
        force_fetch=True,
        db=db,
        files_by_mod_uid=files_by_mod,
    )
    assert [c[0] for c in candidates] == [mod_uid]

    # 4. Initial scan_local_mods shows mod up-to-date and URL resolved to GitHub repo
    scanner = LocalModScanner(db)
    scanned_initial = scanner.scan_local_mods("testgame")
    assert len(scanned_initial) == 1
    assert scanned_initial[0]["mod_uid"] == mod_uid
    assert scanned_initial[0]["url"] == "https://github.com/sample-org/sample-mod"
    assert scanned_initial[0]["is_outdated"] is False
    assert scanned_initial[0]["local_version"] == "1.4.0"

    # 5. Simulate upstream release v1.5.0 and run parse_and_fetch_mods(force_fetch=True)
    def fake_get_v2(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        if "/releases" in url:
            return _DummyResponse(
                200,
                [
                    {
                        "id": 51,
                        "tag_name": "v1.5.0",
                        "name": "v1.5.0",
                        "draft": False,
                        "published_at": "2026-07-01T00:00:00Z",
                        "body": "Changelog v1.5.0",
                        "assets": [
                            {
                                "id": 9002,
                                "name": "sample-mod-v1.5.0.zip",
                                "size": 8192,
                                "updated_at": "2026-07-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.5.0/sample-mod-v1.5.0.zip",
                            }
                        ],
                    },
                    {
                        "id": 50,
                        "tag_name": "v1.4.0",
                        "name": "v1.4.0",
                        "draft": False,
                        "published_at": "2026-06-01T00:00:00Z",
                        "body": "Changelog v1.4.0",
                        "assets": [
                            {
                                "id": 9001,
                                "name": "sample-mod-v1.4.0.zip",
                                "size": 4096,
                                "updated_at": "2026-06-01T00:00:00Z",
                                "browser_download_url": "https://github.com/sample-org/sample-mod/releases/download/v1.4.0/sample-mod-v1.4.0.zip",
                            }
                        ],
                    },
                ],
            )
        return fake_get_v1(url, headers=headers, timeout=timeout)

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get_v2(*a, **kw))
    db.save_categories("testgame", [{"category_id": 1, "name": "General"}])
    parse_and_fetch_mods("testgame", force_fetch=True)

    # Verify LocalModScanner detects the update via _detect_file_update
    scanned_updated = scanner.scan_local_mods("testgame")
    assert len(scanned_updated) == 1
    assert scanned_updated[0]["mod_uid"] == mod_uid
    assert scanned_updated[0]["is_outdated"] is True
    assert scanned_updated[0]["version"] == "1.5.0"
    assert scanned_updated[0]["local_version"] == "1.4.0"
    assert scanned_updated[0]["update_file_id"] == "9002"
    assert scanned_updated[0]["url"] == "https://github.com/sample-org/sample-mod"

    # Verify Activity Feed recorded an UPDATE entry for the new GitHub release
    feed = db.get_activity_feed("testgame")
    assert any(a["mod_uid"] == mod_uid and a["file_id"] == "9002" for a in feed)

    # 6. Simulate HTTP 404 from repository endpoint: ambiguous (deleted vs private access loss).
    # Verify metadata, availability, and historical activities are preserved without MOD_DELETED.
    meta_before_404 = dict(db.get_mod_metadata("testgame", mod_uid) or {})

    def fake_get_404(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        return _DummyResponse(404, {})

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get_404(*a, **kw))
    outcomes_404 = parse_and_fetch_mods("testgame", force_fetch=True)
    assert outcomes_404 == {mod_uid: ModCheckStatus.FAILED}

    feed_after_404 = db.get_activity_feed("testgame")
    assert len(feed_after_404) == len(feed)
    assert any(a["mod_uid"] == mod_uid and a["file_id"] == "9002" for a in feed_after_404)
    assert not any(
        a["mod_uid"] == mod_uid and a["category_name"] == "MOD_DELETED" for a in feed_after_404
    )
    meta_after_404 = dict(db.get_mod_metadata("testgame", mod_uid) or {})
    assert meta_after_404 == meta_before_404
    assert "Sample GitHub Mod" in meta_after_404["description"]

    scanned_after_404 = scanner.scan_local_mods("testgame")
    assert len(scanned_after_404) == 1
    assert scanned_after_404[0]["is_unavailable"] is False
    assert scanned_after_404[0]["is_outdated"] is True
    assert scanned_after_404[0]["url"] == "https://github.com/sample-org/sample-mod"

    # 7. Subsequent retry succeeds and recovers check status while preserving history
    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get_v2(*a, **kw))
    outcomes_retry = parse_and_fetch_mods("testgame", force_fetch=True)
    assert outcomes_retry == {mod_uid: ModCheckStatus.CHECKED}
    scanned_retry = scanner.scan_local_mods("testgame")
    assert scanned_retry[0]["is_unavailable"] is False
    assert (
        "Sample GitHub Mod" in (dict(db.get_mod_metadata("testgame", mod_uid) or {})["description"])
    )
    assert len(db.get_activity_feed("testgame")) == len(feed)


def test_github_sync_distinguishes_failed_releases_from_empty_releases(
    isolated_db, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "testgame"
    dl_dir.mkdir(parents=True, exist_ok=True)
    from dunamodmanager.core import config as config_mod

    monkeypatch.setattr(config_mod.config, "db_path", db.db_path)
    monkeypatch.setattr(config_mod.config, "get_game_download_dir", lambda _g: dl_dir)
    monkeypatch.setattr(config_mod.config, "smart_update_enabled", False)
    monkeypatch.setattr(config_mod.config, "smart_update_skip_unstaged", False)
    monkeypatch.setattr(
        "dunamodmanager.core.services.mod_metadata_sync.get_game_domain", lambda _g: "testgame"
    )
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.get_game_domain", lambda _g: "testgame"
    )

    mod_uid = db.identities.get_or_create(
        ProviderModReference("testgame", ModSourceType.GITHUB, "sample-org/sample-mod")
    ).mod_uid
    archive = dl_dir / "sample-mod-v1.4.0.zip"
    archive.write_bytes(b"PK\x03\x04")
    db.save_downloaded_archive("testgame", mod_uid, "101", archive.name, 4, None)
    db.save_local_file("testgame", mod_uid, archive.name, "Downloaded")
    db.save_mod_metadata(
        "testgame",
        mod_uid,
        {
            "name": "Sample Mod",
            "author": "sample-org",
            "version": "1.4.0",
            "description": "Useful existing description",
            "updated_timestamp": 1700000000,
        },
    )
    before = dict(db.get_mod_metadata("testgame", mod_uid) or {})

    releases_status = 404

    def fake_get(url: str, headers: Any = None, timeout: Any = None) -> _DummyResponse:
        if "/releases" in url:
            return _DummyResponse(releases_status, [] if releases_status == 200 else {})
        return _DummyResponse(
            200,
            {
                "name": "sample-mod",
                "description": "Upstream repo description",
                "html_url": "https://github.com/sample-org/sample-mod",
                "updated_at": "2026-06-01T00:00:00Z",
                "owner": {"login": "sample-org", "avatar_url": ""},
            },
        )

    monkeypatch.setattr("requests.Session.get", lambda _, *a, **kw: fake_get(*a, **kw))
    svc = GitHubModService(db)

    # Failed release-list request -> sync_mod errors, parser reports FAILED, metadata preserved
    assert svc.sync_mod("testgame", mod_uid)[3] is not None
    assert parse_and_fetch_mods("testgame", force_fetch=True) == {mod_uid: ModCheckStatus.FAILED}
    assert dict(db.get_mod_metadata("testgame", mod_uid) or {}) == before
    assert db.get_activity_feed("testgame") == []

    # Successful empty release list -> sync_mod succeeds, parser reports CHECKED, metadata kept
    releases_status = 200
    updated_meta, files, file_updates, err = svc.sync_mod("testgame", mod_uid)
    assert err is None
    assert updated_meta is not None
    assert updated_meta["version"] == "1.4.0"
    assert updated_meta["description"] == "Useful existing description"
    assert files == []
    assert file_updates == []
    assert parse_and_fetch_mods("testgame", force_fetch=True) == {mod_uid: ModCheckStatus.CHECKED}
    assert dict(db.get_mod_metadata("testgame", mod_uid) or {})["version"] == "1.4.0"
    assert (
        dict(db.get_mod_metadata("testgame", mod_uid) or {})["description"]
        == "Useful existing description"
    )
    assert db.get_activity_feed("testgame") == []


def test_github_service_check_existing_download_and_guard(isolated_db, tmp_path: Path) -> None:
    db = isolated_db
    dl_dir = tmp_path / "downloads" / "testgame"
    dl_dir.mkdir(parents=True, exist_ok=True)

    dummy_cfg = MagicMock()
    dummy_cfg.get_game_download_dir.return_value = dl_dir
    dummy_mgr = MagicMock()
    dummy_mgr.config = dummy_cfg

    svc = GitHubModService(db, manager=dummy_mgr)
    mod_uid = db.identities.get_or_create(
        ProviderModReference("testgame", ModSourceType.GITHUB, "sample-org/mod")
    ).mod_uid

    # 1. Initially nothing is downloaded
    assert (
        svc.check_existing_download(
            "testgame",
            mod_uid,
            asset_id="1001",
            expected_filename="tool-1.0.0.zip",
            version="1.0.0",
        )
        is None
    )

    # 2. Simulate downloaded archive on disk and in DB
    archive_file = dl_dir / "tool-1.0.0.zip"
    archive_file.write_bytes(b"PK\x03\x04test")
    db.save_downloaded_archive(
        "testgame", mod_uid, "1001", "tool-1.0.0.zip", 1024, "hash1", status="Completed"
    )
    db.save_local_file("testgame", mod_uid, "tool-1.0.0.zip", "Downloaded")
    db.save_mod_files(
        "testgame",
        mod_uid,
        [{"file_id": "1001", "file_name": "tool-1.0.0.zip", "version": "1.0.0"}],
        [],
    )

    # Exact match by asset_id -> returns existing filename
    assert (
        svc.check_existing_download(
            "testgame",
            mod_uid,
            asset_id="1001",
            expected_filename="tool-1.0.0.zip",
            version="1.0.0",
        )
        == "tool-1.0.0.zip"
    )

    # 3. Different version on the same file name -> ALLOWED (returns None)
    # Suppose version 2.0.0 also has an archive named tool-1.0.0.zip or tool.zip with asset_id 2002
    assert (
        svc.check_existing_download(
            "testgame",
            mod_uid,
            asset_id="2002",
            expected_filename="tool-1.0.0.zip",
            version="2.0.0",
        )
        is None
    )

    # 4. Same version on a different release asset -> ALLOWED (returns None)
    # e.g. windows_x64.zip (asset_id 1002) when linux_x64.zip (asset_id 1001) was downloaded
    assert (
        svc.check_existing_download(
            "testgame",
            mod_uid,
            asset_id="1002",
            expected_filename="tool-windows-1.0.0.zip",
            version="1.0.0",
        )
        is None
    )

    # 5. Stale DB record cleanup: file deleted from disk
    archive_file.unlink()
    assert (
        svc.check_existing_download(
            "testgame",
            mod_uid,
            asset_id="1001",
            expected_filename="tool-1.0.0.zip",
            version="1.0.0",
        )
        is None
    )
    # Verify stale DB records were cleaned up
    assert db.get_downloaded_archive_filename("testgame", mod_uid, "1001") is None

    # 6. Verify download_release_asset guards against duplicate download
    (dl_dir / "sample-asset.zip").write_bytes(b"PK\x03\x04test2")
    db.save_downloaded_archive(
        "testgame", mod_uid, "999", "sample-asset.zip", 1024, "hash2", status="Completed"
    )
    db.save_local_file("testgame", mod_uid, "sample-asset.zip", "Downloaded")

    from dunamodmanager.core.services.github_service import GitHubReleaseAsset, GitHubRepoSummary

    asset_obj = GitHubReleaseAsset(
        asset_id="999",
        name="sample-asset.zip",
        display_name="Sample Asset",
        size_bytes=1024,
        download_url="https://github.com/sample-org/mod/releases/download/v1.0/sample-asset.zip",
        uploaded_timestamp=1700000000,
        version="1.0.0",
        tag_name="v1.0",
        release_name="v1.0",
    )
    summary = GitHubRepoSummary(
        owner="sample-org",
        repo="mod",
        name="Sample Mod",
        author="sample-org",
        description="",
        html_url="https://github.com/sample-org/mod",
        picture_url=None,
        latest_version="1.0.0",
        updated_timestamp=1700000000,
        latest_assets=[asset_obj],
        all_files=[
            {
                "file_id": "999",
                "file_name": "sample-asset.zip",
                "version": "1.0.0",
                "browser_download_url": asset_obj.download_url,
            }
        ],
    )
    svc.fetch_repo_summary = MagicMock(return_value=summary)  # type: ignore[assignment]

    err_calls: list[str] = []
    with pytest.raises(ValueError, match="File already downloaded: sample-asset.zip"):
        svc.download_release_asset(
            game_id="testgame",
            github_url="https://github.com/sample-org/mod",
            asset_id="999",
            on_error=lambda msg: err_calls.append(msg),
        )
    assert len(err_calls) == 1
    assert "File already downloaded: sample-asset.zip" in err_calls[0]


@pytest.mark.gui
def test_github_release_tag_preservation_and_update_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify that build_files_and_releases normalizes version numbers while preserving
    raw git tag names (in tag_name) so that GitHub release links navigate
    to valid tags (e.g. /releases/tag/v5.4.23.5).
    """
    raw_releases = [
        {
            "id": 1,
            "tag_name": "v5.4.23.5",
            "name": "TestLoader 5.4.23.5",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-09-01T00:00:00Z",
            "assets": [
                {
                    "id": 8801,
                    "name": "TestLoader_x64_5.4.23.5.zip",
                    "size": 2048,
                    "updated_at": "2026-09-01T00:00:00Z",
                    "browser_download_url": "https://github.com/TestTeam/TestLoader/releases/download/v5.4.23.5/TestLoader_x64_5.4.23.5.zip",
                }
            ],
        },
        {
            "id": 2,
            "tag_name": "5.4.23.4",
            "name": "TestLoader 5.4.23.4 (non-v tag)",
            "draft": False,
            "prerelease": False,
            "published_at": "2026-08-01T00:00:00Z",
            "assets": [
                {
                    "id": 8802,
                    "name": "TestLoader_x64_5.4.23.4.zip",
                    "size": 2048,
                    "updated_at": "2026-08-01T00:00:00Z",
                    "browser_download_url": "https://github.com/TestTeam/TestLoader/releases/download/5.4.23.4/TestLoader_x64_5.4.23.4.zip",
                }
            ],
        },
    ]

    (
        latest_assets,
        all_files,
        updates,
        latest_ver,
        _,
        _,
    ) = GitHubModService.build_files_and_releases(raw_releases, "TestTeam", "TestLoader")

    # Normalized version without 'v'
    assert latest_ver == "5.4.23.5"
    assert all_files[0]["version"] == "5.4.23.5"
    assert all_files[0]["tag_name"] == "v5.4.23.5"
    # non-v tag preserved
    assert all_files[1]["version"] == "5.4.23.4"
    assert all_files[1]["tag_name"] == "5.4.23.4"

    # Test UpdateCheckController URL generation
    from dunamodmanager.gui.controllers.update_checker import UpdateCheckController

    opened_urls: list[str] = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.update_checker.open_url", opened_urls.append
    )

    mock_win = MagicMock()
    mock_mgr = MagicMock()
    mock_mgr.db.get_mod_files_all.return_value = [
        {"file_id": "8801", "version": "5.4.23.5", "tag_name": "v5.4.23.5"}
    ]
    mock_cfg = MagicMock()
    mock_cfg.open_github_updates_in_browser = True
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.update_checker.get_config", lambda: mock_cfg
    )

    mock_mgr.get_mod_browser_url.return_value = "https://github.com/TestTeam/TestLoader"
    mock_win.active_game = "testgame"
    pending = []
    monkeypatch.setattr(
        "dunamodmanager.gui.controllers.update_checker.run_in_background",
        lambda *args: pending.append(args),
    )
    mock_win.manager = mock_mgr
    controller = UpdateCheckController(mock_win)

    mock_item = MagicMock()
    mock_item.mod_uid = str(uuid4())
    mock_item.is_github = True
    mock_item.custom_url = "https://github.com/TestTeam/TestLoader"
    mock_item.latest_version = "5.4.23.5"
    mock_item.active_upstream_version = "5.4.23.5"
    mock_item.update_file_id = "8801"

    controller._open_update_urls([mock_item])
    assert opened_urls == []
    task, success, _ = pending.pop()
    success(task())
    assert opened_urls == ["https://github.com/TestTeam/TestLoader/releases/tag/v5.4.23.5"]
