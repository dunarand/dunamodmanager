"""Unit tests for GitHubModService, release update chains, scanner, and parser integration."""

from __future__ import annotations

import base64
from collections import OrderedDict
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
from dunamodmanager.core.services.github_service import GitHubModService, GitHubRateLimitError
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_metadata_sync import (
    ModCheckStatus,
    _filter_candidates_for_update,
    _scan_and_sync_local_downloads,
    parse_and_fetch_mods,
)
from tests.test_doubles import DummyHTTPResponse as _DummyResponse


@pytest.fixture
def github_http(monkeypatch):
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service._metadata_cache", OrderedDict()
    )
    session = MagicMock()
    monkeypatch.setattr(requests, "Session", lambda: session)
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.get_github_token", lambda: None
    )
    sleep = MagicMock()
    monkeypatch.setattr("dunamodmanager.core.services.github_service.time.sleep", sleep)
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.random.uniform", lambda _a, _b: 0.25
    )
    service = GitHubModService(MagicMock())
    yield service, session, sleep
    service.close()


def _http_response(status, payload=None, **headers):
    response = _DummyResponse(status, payload)
    response.headers.update(headers)
    return response


@pytest.mark.parametrize("status", [429, 403])
def test_github_short_rate_limit_retries_after_closing_response(github_http, status):
    service, session, sleep = github_http
    limited = _http_response(status, **{"Retry-After": "3"})
    success = _http_response(200, {"name": "test-repo"})

    def respond(*args, **kwargs):
        if session.get.call_count == 1:
            return limited
        assert limited.closed
        return success

    session.get.side_effect = respond
    assert service._get_metadata("https://api.github.com/repos/org/test-repo", {}) == (
        200,
        {"name": "test-repo"},
    )
    sleep.assert_called_once_with(3.0)
    assert session.get.call_count == 2
    assert success.closed


def test_github_rate_limit_retry_exhaustion(github_http):
    service, session, sleep = github_http
    responses = [_http_response(429, **{"Retry-After": "0"}) for _ in range(3)]
    session.get.side_effect = responses
    with pytest.raises(GitHubRateLimitError, match="rate limit"):
        service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    assert session.get.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1.25, 2.25]
    assert all(response.closed for response in responses)


@pytest.mark.parametrize("status", [403, 429])
def test_github_exhausted_hourly_quota_fails_immediately(github_http, status):
    service, session, sleep = github_http
    response = _http_response(
        status,
        **{"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000000"},
    )
    session.get.return_value = response
    with pytest.raises(GitHubRateLimitError, match="2023-11-14T22:13:20"):
        service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    session.get.assert_called_once()
    sleep.assert_not_called()
    assert response.closed


@pytest.mark.parametrize("retry_after", ["3600", "Tue, 14 Nov 2023 23:13:20 GMT", "invalid"])
def test_github_long_or_invalid_cooldown_does_not_retry_early(
    github_http, monkeypatch, retry_after
):
    service, session, sleep = github_http
    monkeypatch.setattr("dunamodmanager.core.services.github_service.time.time", lambda: 1700000000)
    response = _http_response(429, **{"Retry-After": retry_after})
    session.get.return_value = response
    with pytest.raises(GitHubRateLimitError):
        service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    session.get.assert_called_once()
    sleep.assert_not_called()
    assert response.closed


def test_github_http_date_cooldown(github_http, monkeypatch):
    service, session, sleep = github_http
    monkeypatch.setattr("dunamodmanager.core.services.github_service.time.time", lambda: 1700000000)
    session.get.side_effect = [
        _http_response(429, **{"Retry-After": "Tue, 14 Nov 2023 22:13:25 GMT"}),
        _http_response(200, {}),
    ]
    assert service._get_metadata("https://api.github.com/repos/org/test-repo", {}) == (200, {})
    sleep.assert_called_once_with(5.0)


@pytest.mark.parametrize("status", [502, 503, 504])
@pytest.mark.parametrize("recover", [True, False])
def test_github_transient_http_retry_and_exhaustion(github_http, status, recover):
    service, session, sleep = github_http
    responses = [_http_response(status), _http_response(status)]
    responses.append(_http_response(200, {}) if recover else _http_response(status))
    session.get.side_effect = responses
    if recover:
        assert service._get_metadata("https://api.github.com/repos/org/test-repo", {}) == (200, {})
    else:
        with pytest.raises(requests.HTTPError):
            service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    assert session.get.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1.25, 2.25]
    assert all(response.closed for response in responses)


@pytest.mark.parametrize(
    "error_type",
    [requests.ConnectionError, requests.Timeout, requests.exceptions.ChunkedEncodingError],
)
@pytest.mark.parametrize("recover", [True, False])
def test_github_transient_network_retry_and_exhaustion(github_http, error_type, recover):
    service, session, sleep = github_http
    session.get.side_effect = [
        error_type("interrupted"),
        error_type("interrupted"),
        _http_response(200, {}) if recover else error_type("exhausted"),
    ]
    if recover:
        assert service._get_metadata("https://api.github.com/repos/org/test-repo", {}) == (200, {})
    else:
        with pytest.raises(error_type, match="exhausted"):
            service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    assert session.get.call_count == 3
    assert [call.args[0] for call in sleep.call_args_list] == [1.25, 2.25]


def test_github_permission_denied_is_not_a_rate_limit(github_http):
    service, session, sleep = github_http
    response = _http_response(403)
    session.get.return_value = response
    with pytest.raises(requests.HTTPError):
        service._get_metadata("https://api.github.com/repos/org/test-repo", {})
    session.get.assert_called_once()
    sleep.assert_not_called()
    assert response.closed


def test_github_repo_and_releases_reuse_conditional_metadata(github_http):
    service, session, sleep = github_http
    repo = _http_response(200, {"description": "Test description"}, ETag='"repo-v1"')
    releases = _http_response(
        200, [{"id": 1, "tag_name": "v2.0", "body": "Test notes"}], ETag='"releases-v1"'
    )
    unchanged_repo = _http_response(304)
    unchanged_releases = _http_response(304)
    session.get.side_effect = [repo, releases, unchanged_repo, unchanged_releases]
    first = service.fetch_repo_summary("org/test-repo", require_releases=True)
    second = service.fetch_repo_summary("org/test-repo", require_releases=True)
    assert second.latest_version == first.latest_version == "2.0"
    assert second.description == first.description == "Test description\n\nTest notes"
    assert second.all_files == first.all_files
    calls = session.get.call_args_list
    assert "If-None-Match" not in calls[0].kwargs["headers"]
    assert calls[2].kwargs["headers"]["If-None-Match"] == '"repo-v1"'
    assert calls[3].kwargs["headers"]["If-None-Match"] == '"releases-v1"'
    assert all(call.kwargs["allow_redirects"] is False for call in calls)
    assert all(r.closed for r in [repo, releases, unchanged_repo, unchanged_releases])
    sleep.assert_not_called()


def test_github_cache_isolates_credentials_and_copies_payloads(github_http):
    service, session, _ = github_http
    session.get.side_effect = [
        _http_response(200, {"name": "original"}, ETag='"v1"'),
        _http_response(304),
        _http_response(200, {"name": "private"}, ETag='"v2"'),
        _http_response(304),
    ]
    url = "https://api.github.com/repos/org/test-repo"
    _, original = service._get_metadata(url, {})
    original["name"] = "mutated"
    assert service._get_metadata(url, {})[1] == {"name": "original"}
    service._get_metadata(url, {"Authorization": "Bearer test-token"})
    assert "If-None-Match" not in session.get.call_args_list[2].kwargs["headers"]
    assert service._get_metadata(url, {})[1] == {"name": "original"}


def test_github_cache_survives_service_close_for_subsequent_update_checks(github_http):
    service, session, _ = github_http
    session.get.side_effect = [
        _http_response(200, {"name": "original"}, ETag='"v1"'),
        _http_response(304),
    ]
    url = "https://api.github.com/repos/org/test-repo"
    service._get_metadata(url, {})
    service.close()
    next_scan = GitHubModService(MagicMock())
    try:
        assert next_scan._get_metadata(url, {})[1] == {"name": "original"}
        assert session.get.call_args.kwargs["headers"]["If-None-Match"] == '"v1"'
    finally:
        next_scan.close()


def test_github_cache_evicts_old_entries_and_removes_obsolete_etags(github_http, monkeypatch):
    service, session, _ = github_http
    monkeypatch.setattr("dunamodmanager.core.services.github_service._METADATA_CACHE_SIZE", 2)
    session.get.side_effect = [
        _http_response(200, {}, ETag='"v1"'),
        _http_response(200, {}, ETag='"v2"'),
        _http_response(200, {}, ETag='"v3"'),
        _http_response(200, {}),
        _http_response(200, {}),
        _http_response(200, {}),
    ]
    url = "https://api.github.com/repos/org/test-repo"
    for suffix in ["1", "2", "3", "1", "2", "2"]:
        assert service._get_metadata(url + suffix, {}) == (200, {})
    calls = session.get.call_args_list
    assert "If-None-Match" not in calls[3].kwargs["headers"]
    assert calls[4].kwargs["headers"]["If-None-Match"] == '"v2"'
    assert "If-None-Match" not in calls[5].kwargs["headers"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_github_api_rejects_redirects(github_http, status):
    service, session, sleep = github_http
    response = _http_response(status, Location="https://untrusted.example/target")
    session.get.return_value = response
    with pytest.raises(requests.RequestException, match="redirects"):
        service.fetch_repo_summary("org/test-repo")
    session.get.assert_called_once()
    assert session.get.call_args.kwargs["allow_redirects"] is False
    sleep.assert_not_called()
    assert response.closed


def test_github_uncached_not_modified_fails_closed(github_http):
    service, session, sleep = github_http
    response = _http_response(304)
    session.get.return_value = response
    with pytest.raises(requests.RequestException, match="cached copy"):
        service.fetch_repo_summary("org/test-repo")
    session.get.assert_called_once()
    sleep.assert_not_called()
    assert response.closed


def test_github_invalid_json_is_closed_and_not_cached(github_http):
    service, session, _ = github_http
    response = _http_response(200, ETag='"invalid"')
    response.json = MagicMock(side_effect=ValueError("invalid JSON"))
    session.get.side_effect = [response, _http_response(200, {})]
    url = "https://api.github.com/repos/org/test-repo"
    with pytest.raises(ValueError, match="invalid JSON"):
        service._get_metadata(url, {})
    assert response.closed
    assert service._get_metadata(url, {}) == (200, {})
    assert "If-None-Match" not in session.get.call_args.kwargs["headers"]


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

    def fake_get(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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
    def fake_get_v2(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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
    def fake_get_v1(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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
    def fake_get_v2(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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

    def fake_get_404(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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

    def fake_get(
        url: str, headers: Any = None, timeout: Any = None, allow_redirects: bool = False
    ) -> _DummyResponse:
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
