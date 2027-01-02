import json
import zipfile
from unittest.mock import MagicMock

import pytest
import requests
from gi.repository import GLib

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.models import ModSourceType
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.gui.controllers import update_checker
from dunamodmanager.gui.models import ModItem


def _response(status, payload):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(payload).encode()
    return response


@pytest.fixture
def update_library(test_plugin, register_test_mod, monkeypatch):
    game = test_plugin.domain_name
    dl_dir = config.get_game_download_dir(game)
    db = DatabaseManager(config.db_path)
    db.save_categories(game, [{"category_id": 1, "name": "General"}])
    win = MagicMock()
    # GTK removes the progress idle source when the window method returns None.
    win.update_batch_task.return_value = None
    scanner = LocalModScanner(db)
    win.manager.get_local_mods.side_effect = scanner.scan_local_mods
    win.manager.get_known_activity_keys.side_effect = db.get_known_activity_keys
    win.manager.get_activity_feed.side_effect = db.get_activity_feed
    win.manager.get_activity_unread_count.side_effect = db.get_activity_unread_count
    cfg = MagicMock(active_game_id=game, refetch_requirements_on_update=False)
    monkeypatch.setattr(config, "smart_update_enabled", False)
    monkeypatch.setattr(config, "smart_update_skip_unstaged", False)
    monkeypatch.setattr(config, "smart_update_skip_older_versions", False)
    monkeypatch.setattr(update_checker, "get_config", lambda: cfg)
    monkeypatch.setattr(update_checker, "get_active_game_id", lambda: game)
    monkeypatch.setattr(update_checker.Adw, "MessageDialog", MagicMock())
    monkeypatch.setattr("dunamodmanager.core.api.nexus_client.log_api_limits", lambda: None)
    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: None)
    monkeypatch.setattr("dunamodmanager.core.api.get_oauth_tokens", lambda: None)
    monkeypatch.setattr(
        "dunamodmanager.core.services.github_service.get_github_token", lambda: None
    )

    monkeypatch.setattr("dunamodmanager.core.services.github_service._credential_cooldowns", {})

    def unexpected_http(*args, **kwargs):
        pytest.fail(f"Unexpected provider request: {args}")

    monkeypatch.setattr(requests.Session, "request", unexpected_http)
    monkeypatch.setattr(requests, "get", unexpected_http)

    def dispatch(task, on_success, on_error, *, heavy):
        try:
            result = task()
        except Exception as err:
            on_error(err)
        else:
            on_success(result)

    monkeypatch.setattr(update_checker, "run_in_background", dispatch)
    reports = []

    orig_parse_and_fetch = mod_metadata_sync.parse_and_fetch_mods

    def check(*args, **kwargs):
        result = orig_parse_and_fetch(*args, **kwargs)
        reports.append(result)
        return result

    monkeypatch.setattr(mod_metadata_sync, "parse_and_fetch_mods", check)
    controller = update_checker.UpdateCheckController(win)
    win.check_for_updates_async.side_effect = controller.check_for_updates_async

    def install(source, provider_id):
        uid = register_test_mod(db, provider_id, game=game, source=source)
        filename = f"sample-{provider_id}-1-0-1700000000.zip".replace("/", "-")
        if source == ModSourceType.GITHUB:
            filename = f"{provider_id.replace('/', '-')}-v1.0.zip"
        with zipfile.ZipFile(dl_dir / filename, "w") as archive:
            archive.writestr("payload.txt", "Test payload")
        db.save_downloaded_archive(
            game,
            uid,
            "101" if source == ModSourceType.GITHUB else "1.0",
            filename,
            (dl_dir / filename).stat().st_size,
            None,
        )
        db.save_local_files_batch([(game, uid, filename, "Downloaded")])
        db.save_mod_metadata(
            game,
            uid,
            {
                "name": "Sample Mod",
                "author": "Sample Author",
                "version": "1.0",
                "category_id": 1,
                "description": "Previously fetched description",
                "updated_timestamp": 1700000000,
            },
        )
        db.save_mod_files(
            game,
            uid,
            [{"file_id": "101", "name": "Sample Mod", "version": "1.0", "category_name": "MAIN"}],
            [],
        )
        return uid

    def run(entry, uid=None):
        win.reset_mock()
        update_checker.Adw.MessageDialog.reset_mock()
        if entry == "manual":
            controller.on_check_updates_clicked()
        elif entry == "scheduled":
            controller.check_for_updates_async(is_scheduled=True)
        elif entry == "selection":
            win._get_mod_item_by_id.return_value = ModItem(mod_uid=uid, source="github")
            win._get_selected_mods.return_value = []
            controller.on_check_update_mod(None, GLib.Variant.new_string(uid))
        else:
            controller.on_check_game_updates_target(None, GLib.Variant.new_string(game))
        win.on_fetch_error.assert_not_called()
        win.finish_batch_task.assert_called_once()
        toast = win.show_toast.call_args.args[0]
        return reports[-1], toast

    try:
        yield game, db, scanner, install, run
    finally:
        db.close()


@pytest.mark.parametrize("entry", ["manual", "scheduled", "game", "selection"])
@pytest.mark.parametrize("endpoint", ["repository", "releases"])
def test_github_rate_limit_preserves_metadata_and_retry_completes(
    update_library, monkeypatch, entry, endpoint
):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.GITHUB, "sample-org/sample-mod")
    before = dict(db.get_mod_metadata(game, uid))
    limited = True
    rate_limited_requests = []
    clock = [1700000000.0]
    monkeypatch.setattr("dunamodmanager.core.services.github_service.time.time", lambda: clock[0])

    def github_get(_session, url, **kwargs):
        releases = "/releases?" in url
        if limited and releases == (endpoint == "releases"):
            rate_limited_requests.append(url)
            response = _response(403, {"message": "API rate limit exceeded"})
            response.headers["X-RateLimit-Remaining"] = "0"
            return response
        if releases:
            return _response(200, [])
        return _response(
            200,
            {
                "html_url": "https://github.com/sample-org/sample-mod",
                "updated_at": "2026-01-01T00:00:00Z",
                "owner": {"avatar_url": None, "login": "sample-org"},
                "name": "sample-mod",
                "description": "Upstream",
            },
        )

    monkeypatch.setattr(requests.Session, "get", github_get)
    result, toast = run(entry, uid)
    assert len(rate_limited_requests) == 1
    assert dict(db.get_mod_metadata(game, uid)) == before
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == []
    update_checker.Adw.MessageDialog.assert_not_called()
    assert "1 failed" in toast
    assert "updates available" not in toast
    assert result == {uid: "failed"}

    limited = False
    clock[0] += 61
    result, toast = run(entry, uid)
    assert "No updates available" in toast
    assert result == {uid: "checked"}
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_mod_metadata(game, uid)["description"] == before["description"]


def test_nexus_without_credentials_reports_failed_check(update_library):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.NEXUS, "100")
    before = dict(db.get_mod_metadata(game, uid))

    result, toast = run("manual")

    assert "1 failed" in toast
    assert result == {uid: "failed"}
    assert dict(db.get_mod_metadata(game, uid)) == before
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == []
    update_checker.Adw.MessageDialog.assert_not_called()


@pytest.mark.parametrize("bulk", [False, True])
def test_thunderstore_offline_reports_failed_check(update_library, monkeypatch, test_plugin, bulk):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.THUNDERSTORE, "SampleAuthor/SamplePackage")
    before = dict(db.get_mod_metadata(game, uid))
    requested_urls = []
    if bulk:
        monkeypatch.setattr(test_plugin, "thunderstore_community", "test-community")
        monkeypatch.setattr(
            "dunamodmanager.core.services.thunderstore_service.THUNDERSTORE_BULK_SYNC_THRESHOLD",
            1,
        )

    def offline(session, method, url, **kwargs):
        requested_urls.append(url)
        raise requests.ConnectionError("Offline")

    monkeypatch.setattr(requests.Session, "request", offline)
    monkeypatch.setattr(
        "dunamodmanager.core.services.thunderstore_service.time.sleep", lambda _sec: None
    )
    result, toast = run("scheduled")

    expected_path = (
        "/c/test-community/api/v1/package-listing-index/"
        if bulk
        else "/package/SampleAuthor/SamplePackage/"
    )
    assert len(requested_urls) >= 1
    assert all(expected_path in url for url in requested_urls)
    assert "1 failed" in toast
    assert result == {uid: "failed"}
    assert dict(db.get_mod_metadata(game, uid)) == before
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == []
    update_checker.Adw.MessageDialog.assert_not_called()


def test_targeted_nexus_check_populates_metadata_for_previously_linked_mod(
    update_library, monkeypatch
):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.NEXUS, "100")
    url = f"https://www.nexusmods.com/{game}/mods/100"
    db.save_mod_metadata(
        game,
        uid,
        {"name": "Local Mod", "category_id": 0, "version": "1.0", "custom_url": url},
    )
    from tests.nexus_payloads import nexus_metadata

    fetched = nexus_metadata(
        **{
            "name": "Sample Mod",
            "author": "Upstream Author",
            "description": "Upstream description",
            "picture_url": "https://example.com/upstream.png",
            "category_id": 1,
            "version": "2.0",
        }
    )
    client_class = mod_metadata_sync.NexusAPIClient
    monkeypatch.setattr(client_class, "get_mods_batch", lambda *_: [])
    monkeypatch.setattr(client_class, "get_mod", lambda *_: fetched)
    monkeypatch.setattr(client_class, "get_mod_files", lambda *_: {"files": [], "file_updates": []})

    result, _toast = run("selection", uid)

    assert result == {uid: "checked"}
    metadata = db.get_mod_metadata(game, uid)
    assert metadata["custom_url"] == url
    assert metadata["version"] == fetched["version"]
    (mod,) = scanner.scan_local_mods(game)
    assert mod["mod_uid"] == uid
    assert mod["author"] == fetched["author"]
    assert mod["description"] == fetched["description"]
    assert mod["picture_url"] == fetched["picture_url"]


def test_nexus_confirmed_removal_surfaces_and_recheck_recovers(update_library, monkeypatch):
    from tests.nexus_payloads import nexus_metadata

    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.NEXUS, "100")
    removed = True

    def nexus_request(session, method, url, **kwargs):
        if url.endswith(f"/games/{game}.json"):
            return _response(200, {"id": 42})
        if url.endswith("/mods/batch"):
            assert kwargs["json"]["mod_ids"] == [str((42 << 32) | 100)]
            mods = [{"id": str((42 << 32) | 100), "status": "removed"}] if removed else []
            return _response(200, {"data": {"mods": mods}})
        if not removed and url.endswith("/mods/100.json"):
            return _response(
                200,
                nexus_metadata(
                    name="Sample Mod",
                    version="1.0",
                    category_id=1,
                    description="Restored provider description",
                ),
            )
        if not removed and url.endswith("/mods/100/files.json"):
            return _response(200, {"files": [], "file_updates": []})
        pytest.fail(f"Unexpected Nexus request: {method} {url}")

    monkeypatch.setattr("dunamodmanager.core.api.get_api_key", lambda: "synthetic-key")
    monkeypatch.setattr(requests.Session, "request", nexus_request)
    result, toast = run("game")

    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is True
    assert db.get_mod_metadata(game, uid)["description"] == "Previously fetched description"
    assert db.mods.metadata.get_upstream_status(game, uid) == "removed"
    assert any(
        row["mod_uid"] == uid and row["category_name"] == "MOD_DELETED"
        for row in db.get_activity_feed(game)
    )
    dialog = update_checker.Adw.MessageDialog.return_value
    dialog.present.assert_called_once()
    assert "Sample Mod" in update_checker.Adw.MessageDialog.call_args.kwargs["body"]
    assert "1 unavailable" in toast
    assert result == {uid: "unavailable"}

    removed = False
    result, toast = run("game")
    assert "No updates available" in toast
    assert result == {uid: "checked"}
    assert db.get_mod_metadata(game, uid)["description"] == "Restored provider description"
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    dialog.present.assert_not_called()


def test_mixed_batch_keeps_available_update_and_reports_failed_and_skipped(
    update_library, monkeypatch
):
    game, db, scanner, install, run = update_library
    github_uid = install(ModSourceType.GITHUB, "sample-org/sample-mod")
    nexus_uid = install(ModSourceType.NEXUS, "100")
    offsite_uid = install(ModSourceType.OFFSITE, "local")
    nexus_before = dict(db.get_mod_metadata(game, nexus_uid))

    def github_get(_session, url, **kwargs):
        if "/releases?" not in url:
            return _response(
                200,
                {
                    "html_url": "https://github.com/sample-org/sample-mod",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "owner": {"avatar_url": None, "login": "sample-org"},
                    "name": "sample-mod",
                    "description": "Upstream",
                },
            )
        return _response(
            200,
            [
                {
                    "draft": False,
                    "prerelease": False,
                    "name": None,
                    "body": None,
                    "id": version,
                    "tag_name": f"v{version}.0",
                    "published_at": f"2025-0{version}-01T00:00:00Z",
                    "assets": [
                        {
                            "size": 0,
                            "updated_at": "2026-01-01T00:00:00Z",
                            "id": 100 + version,
                            "name": f"sample-mod-v{version}.0.zip",
                            "browser_download_url": (
                                "https://github.com/sample-org/sample-mod/releases/download/"
                                f"v{version}.0/sample-mod-v{version}.0.zip"
                            ),
                        }
                    ],
                }
                for version in (2, 1)
            ],
        )

    monkeypatch.setattr(requests.Session, "get", github_get)
    result, toast = run("manual")

    mods = {row["mod_uid"]: row for row in scanner.scan_local_mods(game)}
    assert mods[github_uid]["is_outdated"] is True
    assert mods[github_uid]["update_file_id"] == "102"
    assert mods[nexus_uid]["is_unavailable"] is False
    assert dict(db.get_mod_metadata(game, nexus_uid)) == nexus_before
    assert db.get_mod_metadata(game, github_uid)["version"] == "2.0"
    assert "1 update available" in toast
    assert "1 checked" in toast
    assert "1 failed" in toast
    assert "1 skipped" in toast
    assert result == {github_uid: "checked", nexus_uid: "failed", offsite_uid: "skipped"}


def test_successful_github_check_repairs_legacy_unavailable_metadata(update_library, monkeypatch):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.GITHUB, "sample-org/sample-mod")
    metadata = dict(db.get_mod_metadata(game, uid))
    metadata["description"] = "Unavailable on GitHub (403)"
    db.save_mod_metadata(game, uid, metadata)
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is True

    def github_get(_session, url, **kwargs):
        if "/releases?" in url:
            return _response(200, [])
        return _response(
            200,
            {
                "html_url": "https://github.com/sample-org/sample-mod",
                "updated_at": "2026-01-01T00:00:00Z",
                "owner": {"avatar_url": None, "login": "sample-org"},
                "name": "sample-mod",
                "description": "Upstream",
            },
        )

    monkeypatch.setattr(requests.Session, "get", github_get)
    result, toast = run("selection", uid)

    assert result == {uid: "checked"}
    assert "No updates available" in toast
    assert db.get_mod_metadata(game, uid)["description"] == "Upstream"
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    update_checker.Adw.MessageDialog.assert_not_called()


@pytest.mark.parametrize("entry", ["manual", "scheduled", "game", "selection"])
def test_github_repo_404_preserves_metadata_history_and_retry_recovers(
    update_library, monkeypatch, entry
):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.GITHUB, "sample-org/sample-mod")
    db.record_activities(
        [
            {
                "file_id": "101",
                "mod_uid": uid,
                "game_id": game,
                "mod_title": "Sample Mod",
                "file_name": "sample-mod-v1.0.zip",
                "version": "1.0",
                "category_name": "MAIN",
                "category_id": 1,
                "file_size": 128,
                "description": "Historical release activity",
                "uploaded_timestamp": 1700000000,
            }
        ]
    )
    before = dict(db.get_mod_metadata(game, uid))
    history_before = db.get_activity_feed(game)
    repo_unavailable = True

    def github_get(_session, url, **kwargs):
        if repo_unavailable:
            if "/releases?" in url:
                pytest.fail("Releases endpoint should not be queried when repo returns 404")
            return _response(404, {"message": "Not Found"})
        if "/releases?" in url:
            return _response(200, [])
        return _response(
            200,
            {
                "html_url": "https://github.com/sample-org/sample-mod",
                "updated_at": "2026-01-01T00:00:00Z",
                "owner": {"avatar_url": None, "login": "sample-org"},
                "name": "sample-mod",
                "description": "Upstream",
            },
        )

    monkeypatch.setattr(requests.Session, "get", github_get)
    result, toast = run(entry, uid)

    assert result == {uid: "failed"}
    assert "1 failed" in toast
    assert "0 unavailable" in toast
    assert "updates available" not in toast
    assert dict(db.get_mod_metadata(game, uid)) == before
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == history_before
    update_checker.Adw.MessageDialog.assert_not_called()

    repo_unavailable = False
    result, toast = run(entry, uid)

    assert result == {uid: "checked"}
    assert "No updates available" in toast
    assert db.get_mod_metadata(game, uid)["description"] == before["description"]
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == history_before
    update_checker.Adw.MessageDialog.assert_not_called()


def test_github_release_endpoint_error_vs_empty_list(update_library, monkeypatch):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.GITHUB, "sample-org/sample-mod")
    before = dict(db.get_mod_metadata(game, uid))
    releases_status = 404

    def github_get(_session, url, **kwargs):
        if "/releases?" in url:
            return _response(releases_status, [] if releases_status == 200 else {"message": "Err"})
        return _response(
            200,
            {
                "html_url": "https://github.com/sample-org/sample-mod",
                "updated_at": "2026-01-01T00:00:00Z",
                "owner": {"avatar_url": None, "login": "sample-org"},
                "name": "sample-mod",
                "description": "Upstream",
            },
        )

    monkeypatch.setattr(requests.Session, "get", github_get)

    result, toast = run("manual")
    assert result == {uid: "failed"}
    assert "1 failed" in toast
    assert "0 checked" in toast
    assert dict(db.get_mod_metadata(game, uid)) == before
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == []
    update_checker.Adw.MessageDialog.assert_not_called()

    releases_status = 200
    result, toast = run("manual")
    assert result == {uid: "checked"}
    assert "No updates available" in toast
    assert db.get_mod_metadata(game, uid)["description"] == before["description"]
    assert db.get_mod_metadata(game, uid)["version"] == before["version"]
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is False
    assert db.get_activity_feed(game) == []
    update_checker.Adw.MessageDialog.assert_not_called()


def test_thunderstore_confirmed_removal_still_marks_unavailable(update_library, monkeypatch):
    game, db, scanner, install, run = update_library
    uid = install(ModSourceType.THUNDERSTORE, "SampleAuthor/SamplePackage")

    def thunderstore_404(session, method, url, **kwargs):
        return _response(404, {"detail": "Not found."})

    monkeypatch.setattr(requests.Session, "request", thunderstore_404)
    result, toast = run("manual")

    assert result == {uid: "unavailable"}
    assert "1 unavailable" in toast
    assert db.get_mod_metadata(game, uid)["description"] == "Previously fetched description"
    assert db.mods.metadata.get_upstream_status(game, uid) == "404"
    assert scanner.scan_local_mods(game)[0]["is_unavailable"] is True
    assert any(
        row["mod_uid"] == uid and row["category_name"] == "MOD_DELETED"
        for row in db.get_activity_feed(game)
    )
    update_checker.Adw.MessageDialog.return_value.present.assert_called_once()


def test_mixed_batch_github_404_keeps_other_mods_verified_update(update_library, monkeypatch):
    game, db, scanner, install, run = update_library
    github_404_uid = install(ModSourceType.GITHUB, "sample-org/private-or-missing")
    github_ok_uid = install(ModSourceType.GITHUB, "sample-org/healthy-mod")
    offsite_uid = install(ModSourceType.OFFSITE, "local")
    github_404_before = dict(db.get_mod_metadata(game, github_404_uid))

    def github_get(_session, url, **kwargs):
        if "/repos/sample-org/private-or-missing" in url:
            return _response(404, {"message": "Not Found"})
        if "/repos/sample-org/healthy-mod/releases?" in url:
            return _response(
                200,
                [
                    {
                        "draft": False,
                        "prerelease": False,
                        "name": None,
                        "body": None,
                        "id": version,
                        "tag_name": f"v{version}.0",
                        "published_at": f"2025-0{version}-01T00:00:00Z",
                        "assets": [
                            {
                                "size": 0,
                                "updated_at": "2026-01-01T00:00:00Z",
                                "id": 102 if version == 2 else 101,
                                "name": f"sample-mod-v{version}.0.zip",
                                "browser_download_url": (
                                    "https://github.com/sample-org/healthy-mod/releases/download/"
                                    f"v{version}.0/sample-mod-v{version}.0.zip"
                                ),
                            }
                        ],
                    }
                    for version in (2, 1)
                ],
            )
        if "/repos/sample-org/healthy-mod" in url:
            return _response(
                200,
                {
                    "html_url": "https://github.com/sample-org/healthy-mod",
                    "updated_at": "2026-01-01T00:00:00Z",
                    "owner": {"avatar_url": None, "login": "sample-org"},
                    "name": "healthy-mod",
                    "description": "Up",
                },
            )
        pytest.fail(f"Unexpected GitHub request: {url}")

    monkeypatch.setattr(requests.Session, "get", github_get)
    result, toast = run("manual")

    mods = {row["mod_uid"]: row for row in scanner.scan_local_mods(game)}
    assert mods[github_ok_uid]["is_outdated"] is True
    assert mods[github_ok_uid]["update_file_id"] == "102"
    assert db.get_mod_metadata(game, github_ok_uid)["version"] == "2.0"
    assert mods[github_404_uid]["is_unavailable"] is False
    assert dict(db.get_mod_metadata(game, github_404_uid)) == github_404_before
    assert not any(row["category_name"] == "MOD_DELETED" for row in db.get_activity_feed(game))
    update_checker.Adw.MessageDialog.assert_not_called()
    assert "1 update available" in toast
    assert "1 checked" in toast
    assert "1 skipped" in toast
    assert "0 unavailable" in toast
    assert "1 failed" in toast
    assert result == {github_404_uid: "failed", github_ok_uid: "checked", offsite_uid: "skipped"}
