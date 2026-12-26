"""Integration tests for mod updates, metadata synchronization, and provider identity integrity."""

from __future__ import annotations

import sqlite3
import zipfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import DownloadCompleted, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import mod_metadata_sync
from dunamodmanager.core.services.dependency.sync_service import RequirementsSyncService
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_metadata_sync import (
    _batch_verify_unavailable_mods,
    _persist_fetched_mod_result,
    parse_and_fetch_mods,
)
from dunamodmanager.core.services.nexus_download_fetch import NexusDownloadFetchQueue
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.post_download_service import PostDownloadScheduler
from dunamodmanager.core.services.provider_download import queue_provider_download
from dunamodmanager.core.services.provider_identity_service import ProviderIdentityService
from dunamodmanager.core.services.thunderstore_service import (
    SYSTEM_TAG_DEPRECATED,
    ThunderstoreModService,
)
from dunamodmanager.core.state import StateManager
from dunamodmanager.core.utils.version import is_version_newer, parse_version
from tests.nexus_payloads import nexus_metadata


def _write_zip(path: Path, files: dict[str, str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return path


def _reopen_db(path: Path) -> DatabaseManager:
    return DatabaseManager(path)


def test_offsite_imports_with_same_filename_stay_isolated_and_linked_provider_is_protected(
    isolated_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    service = OffsiteModService(isolated_db)

    archive_a = _write_zip(tmp_path / "dir_a" / "patch.zip", {"a.txt": "alpha"})
    archive_b = _write_zip(tmp_path / "dir_b" / "patch.zip", {"b.txt": "beta"})
    archive_c = _write_zip(tmp_path / "dir_c" / "patch.zip", {"c.txt": "gamma"})

    uid_a = service.ingest_from_path(
        game, archive_a, custom_name="Alpha Mod", custom_version="1.0", author="Alice"
    )
    uid_b = service.ingest_from_path(
        game, archive_b, custom_name="Beta Mod", custom_version="2.0", author="Bob"
    )
    assert uid_a != uid_b

    with closing(_reopen_db(isolated_db.db_path)) as reopened:
        assert reopened.get_mod_metadata(game, uid_a)["name"] == "Alpha Mod"
        assert reopened.get_mod_metadata(game, uid_b)["name"] == "Beta Mod"

    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get_mod.return_value = nexus_metadata(
        name="Linked Upstream", version="3.0", author="Upstream", category_id=1
    )
    fake_client.get_game_info.return_value = {"categories": [{"category_id": 1, "name": "Main"}]}
    monkeypatch.setattr(
        "dunamodmanager.core.services.offsite_service.NexusAPIClient",
        lambda: fake_client,
    )
    service.update_offsite_metadata(
        game,
        uid_a,
        name="",
        version="1.0",
        author="Alice",
        custom_url=f"https://www.nexusmods.com/{game}/mods/500",
    )
    uid_c = service.ingest_from_path(
        game, archive_c, custom_name="Gamma Local", custom_version="9.9", author="Charlie"
    )
    assert uid_c not in (uid_a, uid_b)
    with closing(_reopen_db(isolated_db.db_path)) as reopened:
        assert reopened.identities.get(uid_a).source == ModSourceType.NEXUS
        assert reopened.identities.get(uid_a).provider_mod_id == "500"
        assert reopened.get_mod_metadata(game, uid_a)["name"] == "Linked Upstream"
        assert reopened.get_mod_metadata(game, uid_c)["name"] == "Gamma Local"


def test_offsite_ingest_rolls_back_archive_and_records_when_metadata_save_fails(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    archive = _write_zip(tmp_path / "ext" / "broken_meta.zip", {"mod.txt": "payload"})

    with isolated_db.get_connection() as conn:
        conn.execute(
            "CREATE TRIGGER fail_meta_insert BEFORE INSERT ON mod_metadata "
            "BEGIN SELECT RAISE(ABORT, 'metadata failure'); END"
        )

    service = OffsiteModService(isolated_db)
    with pytest.raises(sqlite3.IntegrityError, match="metadata failure"):
        service.ingest_from_path(game, archive, custom_name="Will Fail")

    assert not (dl_dir / "broken_meta.zip").exists()
    with isolated_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM downloaded_archives").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM local_files").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM mod_metadata").fetchone()[0] == 0


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_version_switch_honors_overwrite_precedence_across_strategies(
    isolated_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, strategy: str
) -> None:
    game_root = tmp_path / f"game_{strategy}"
    game_root.mkdir(parents=True, exist_ok=True)
    plugin = BaseGamePlugin(
        game_id="test_game",
        display_name="Test Game",
        domain_name="test_game",
        deployment_root=game_root,
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _g: plugin)

    dl_dir = config.get_game_download_dir("test_game")
    dl_dir.mkdir(parents=True, exist_ok=True)
    winner_uid = isolated_db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "101")
    ).mod_uid
    loser_uid = isolated_db.identities.get_or_create(
        ProviderModReference("test_game", ModSourceType.NEXUS, "102")
    ).mod_uid

    _write_zip(dl_dir / "Winner-101-1-0-1700000001.zip", {"shared.bin": "WINNER"})
    _write_zip(
        dl_dir / "Loser-102-1-0-1700000002.zip",
        {"shared.bin": "LOSER_V1", "only_v1.bin": "V1"},
    )
    _write_zip(
        dl_dir / "Loser-102-2-0-1700000003.zip",
        {"shared.bin": "LOSER_V2", "only_v2.bin": "V2"},
    )
    isolated_db.save_mod_metadata("test_game", winner_uid, {"name": "Winner", "version": "1.0"})
    isolated_db.save_mod_metadata("test_game", loser_uid, {"name": "Loser", "version": "1.0"})
    isolated_db.save_local_file(
        "test_game", winner_uid, "Winner-101-1-0-1700000001.zip", "Downloaded"
    )
    isolated_db.save_local_file(
        "test_game", loser_uid, "Loser-102-1-0-1700000002.zip", "Downloaded"
    )
    isolated_db.save_local_file(
        "test_game", loser_uid, "Loser-102-2-0-1700000003.zip", "Downloaded"
    )

    with ModManager(db=isolated_db) as manager:
        profile_id = isolated_db.profiles.ensure_default_profile("test_game")["profile_id"]
        isolated_db.overwrites.set_mod_overwrite("test_game", profile_id, winner_uid, loser_uid)
        manager.enable_mod("test_game", loser_uid, "Loser", "Loser-102-1-0-1700000002.zip")
        manager.enable_mod("test_game", winner_uid, "Winner", "Winner-101-1-0-1700000001.zip")
        assert (game_root / "shared.bin").read_text() == "WINNER"

        manager.set_active_version(
            "test_game",
            loser_uid,
            "Loser",
            "Loser-102-2-0-1700000003.zip",
            preserve_status=True,
        )
        assert (game_root / "shared.bin").read_text() == "WINNER"
        assert (game_root / "only_v2.bin").read_text() == "V2"

        if strategy == "copy":
            monkeypatch.setattr(config, "auto_switch_version_on_update", True)
            _write_zip(
                dl_dir / "Loser-102-3-0-1700000004.zip",
                {"shared.bin": "LOSER_V3", "only_v3.bin": "V3"},
            )
            isolated_db.save_local_file(
                "test_game", loser_uid, "Loser-102-3-0-1700000004.zip", "Downloaded"
            )
            scheduler = PostDownloadScheduler(manager)
            event = DownloadCompleted(
                game_domain="test_game",
                mod_uid=loser_uid,
                file_id="300",
                file_name="Loser-102-3-0-1700000004.zip",
                file_path=dl_dir / "Loser-102-3-0-1700000004.zip",
                title="Loser",
                is_update=True,
            )
            assert scheduler.handle_auto_version_switch(event) is True
            assert (game_root / "shared.bin").read_text() == "WINNER"
            assert (game_root / "only_v3.bin").read_text() == "V3"


def test_metadata_sync_preserves_missing_archive_registration_during_targeted_and_full_checks(
    isolated_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    monkeypatch.setattr(config, "db_path", isolated_db.db_path)
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    uid_a = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "101")
    ).mod_uid
    uid_b = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "102")
    ).mod_uid

    archive_a = _write_zip(dl_dir / "ModA-101-1-0-1700000001.zip", {"a.bin": "A"})
    _write_zip(dl_dir / "ModB-102-1-0-1700000002.zip", {"b.bin": "B"})
    isolated_db.save_local_file(game, uid_a, archive_a.name, ModStatus.ENABLED)
    isolated_db.save_local_file(game, uid_b, "ModB-102-1-0-1700000002.zip", ModStatus.DOWNLOADED)

    moved_aside = tmp_path / archive_a.name
    archive_a.rename(moved_aside)

    client = MagicMock()
    client.get_game_info.return_value = {"categories": [{"category_id": 1, "name": "Main"}]}
    client.get_mods_batch.return_value = []
    client.get_mod.return_value = nexus_metadata(name="Mod B", version="1.0", category_id=1)
    client.get_mod_files.return_value = {"files": [], "file_updates": []}

    parse_and_fetch_mods(game, force_fetch=True, mod_uids=[uid_b], nexus_client=client)
    assert isolated_db.get_local_file_status(game, archive_a.name) == ModStatus.ENABLED

    parse_and_fetch_mods(game, force_fetch=False, nexus_client=client)
    with closing(_reopen_db(isolated_db.db_path)) as reopened:
        assert reopened.get_local_file_status(game, archive_a.name) == ModStatus.ENABLED


def test_unavailable_status_preserves_description_and_placeholder_sync_respects_provenance(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    repo = isolated_db.mods.metadata
    uid_rich = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "201")
    ).mod_uid
    uid_stub = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "202")
    ).mod_uid

    repo.save_mod_metadata(
        game,
        uid_rich,
        {
            "name": "Rich Mod",
            "version": "1.0",
            "author": "Author",
            "description": "Detailed rich description",
            "metadata_placeholder": False,
        },
    )
    client = MagicMock()
    client.get_mods_batch.return_value = [
        {"mod_id": "201", "status": "hidden", "thumbnail_url": ""}
    ]
    assert _batch_verify_unavailable_mods(game, [uid_rich], client, isolated_db) == {uid_rich}
    assert repo.get_mod_metadata(game, uid_rich)["description"] == "Detailed rich description"
    assert repo.get_upstream_status(game, uid_rich) == "hidden"

    repo.save_mod_metadata(
        game,
        uid_stub,
        {
            "name": "Stub",
            "version": "1.0",
            "contains_adult_content": 0,
            "metadata_placeholder": True,
        },
    )
    _persist_fetched_mod_result(
        game,
        isolated_db,
        uid_stub,
        nexus_metadata(name="Live Mod", version="2.0", contains_adult_content=True),
        [],
        [],
        dict(repo.get_mod_metadata(game, uid_stub)),
        None,
    )
    assert repo.is_mod_adult(game, uid_stub) is True
    assert repo.get_metadata_provenance(game, uid_stub) == (False, False)


def test_linking_offsite_mod_honors_adult_override_local_cover_and_existing_title(
    isolated_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    uid = isolated_db.identities.allocate_offsite(game).mod_uid
    local_cover = (tmp_path / "cover.png").as_uri()
    isolated_db.save_mod_metadata(
        game,
        uid,
        {
            "name": "Custom Local Title",
            "version": "1.0",
            "author": "Local Author",
            "picture_url": local_cover,
            "metadata_placeholder": False,
        },
    )
    isolated_db.mods.metadata.set_mod_adult_status(game, uid, True)

    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get_mod.return_value = nexus_metadata(
        name="Upstream Name",
        version="2.0",
        author="Upstream Author",
        contains_adult_content=False,
        picture_url="https://example.com/remote.png",
        category_id=1,
    )
    fake_client.get_game_info.return_value = {"categories": [{"category_id": 1, "name": "Main"}]}
    monkeypatch.setattr(
        "dunamodmanager.core.services.offsite_service.NexusAPIClient",
        lambda: fake_client,
    )
    service = OffsiteModService(isolated_db)
    service.update_offsite_metadata(
        game,
        uid,
        name="Custom Local Title",
        version="1.0",
        author="Local Author",
        custom_url=f"https://www.nexusmods.com/{game}/mods/777",
    )
    saved = isolated_db.get_mod_metadata(game, uid)
    assert saved["name"] == "Custom Local Title"
    assert saved["contains_adult_content"] == 1
    assert saved["picture_url"] == local_cover


def test_save_mod_metadata_preserves_omitted_adult_flag_and_clears_custom_url(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    uid = isolated_db.identities.allocate_offsite(game).mod_uid
    repo = isolated_db.mods.metadata
    repo.set_mod_adult_status(game, uid, True)
    repo.save_mod_metadata(
        game, uid, {"name": "Initial", "version": "1.0", "custom_url": "https://example.com/mod"}
    )
    assert repo.is_mod_adult(game, uid) is True

    repo.save_mod_metadata_batch([(game, uid, {"name": "Batch Update", "version": "1.1"})])
    assert repo.is_mod_adult(game, uid) is True

    OffsiteModService(isolated_db).update_offsite_metadata(
        game, uid, name="Batch Update", version="1.1", author="Author", custom_url=None
    )
    with closing(_reopen_db(isolated_db.db_path)) as reopened:
        assert reopened.get_mod_metadata(game, uid)["custom_url"] is None


def test_relinking_provider_clears_stale_caches_and_retires_local_archive_ids(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    archive = _write_zip(tmp_path / "sample-1.0.zip", {"a.txt": "payload"})
    uid = OffsiteModService(isolated_db).ingest_from_path(game, archive, custom_version="1.0")
    req_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "901")
    ).mod_uid
    custom_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "902")
    ).mod_uid

    isolated_db.identities.set_provider(uid, ProviderModReference(game, ModSourceType.NEXUS, "600"))
    retired_fid = isolated_db.get_file_id_by_filename(game, uid, "sample-1.0.zip")
    assert retired_fid is not None and retired_fid.startswith("local:")

    isolated_db.save_mod_files(
        game,
        uid,
        [
            {
                "file_id": "6001",
                "name": "sample",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 100,
            },
            {
                "file_id": "6002",
                "name": "sample",
                "version": "2.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 200,
            },
        ],
        [
            {
                "old_file_id": "6001",
                "new_file_id": "6002",
                "old_file_name": "sample-1.0.zip",
                "new_file_name": "sample-2.0.zip",
                "uploaded_timestamp": 200,
            }
        ],
    )
    isolated_db.save_mod_requirements(game, uid, [{"req_mod_uid": req_uid, "req_mod_name": "Old"}])
    isolated_db.add_custom_mod_requirement(game, uid, custom_uid, req_mod_name="Keep Custom")
    isolated_db.updates.set_mod_update_ignored(game, uid, ignored_version="2.0", ignored=True)

    isolated_db.identities.set_provider(
        uid, ProviderModReference(game, ModSourceType.GITHUB, "dev/newrepo")
    )
    assert isolated_db.get_mod_files_all(game, uid) == []
    assert isolated_db.get_mod_file_updates(game, uid) == []
    assert isolated_db.get_mod_requirements(game, uid) == []
    assert isolated_db.updates.get_all_ignored_updates(game) == {}
    assert [r["req_mod_name"] for r in isolated_db.get_custom_mod_requirements(game, uid)] == [
        "Keep Custom"
    ]


def test_in_app_nexus_download_rejects_duplicates_and_emits_is_update(
    isolated_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "700")
    ).mod_uid
    existing_archive = _write_zip(dl_dir / "Existing-700-1-0-1700000001.zip", {"old.txt": "1"})
    isolated_db.save_downloaded_archive(game, uid, "7010", existing_archive.name, 100, "abc")
    isolated_db.save_local_file(game, uid, existing_archive.name, ModStatus.DOWNLOADED)

    with ModManager(db=isolated_db) as manager:
        with pytest.raises(ValueError, match="File already downloaded"):
            manager.download_mod(game, uid, file_id="7010", url="https://example.com/file.zip")

        events: list[DownloadCompleted] = []
        unsub = event_bus.subscribe(DownloadCompleted, events.append)
        try:
            fake_dl = MagicMock()
            fake_dl.is_game_blocked.return_value = False
            new_path = tmp_path / "Updated-700-2-0-1700000002.zip"

            def _accept_and_finish(*_a, on_complete=None, **_kw):
                job = SimpleNamespace(
                    file_path=new_path, deferred_information=False, request_id="r1"
                )
                if on_complete:
                    on_complete(job)
                return job

            fake_dl.queue_download.side_effect = _accept_and_finish
            monkeypatch.setattr("dunamodmanager.core.downloader.downloader", fake_dl)

            queue_provider_download(
                fake_dl,
                db=isolated_db,
                download_dir=dl_dir,
                game_domain=game,
                mod_uid=uid,
                file_id="7020",
                download_url="https://example.com/update.zip",
                title="Test",
                expected_filename=new_path.name,
                reference=ProviderModReference(game, ModSourceType.NEXUS, "700"),
            )
            assert len(events) == 1
            assert events[0].is_update is True
        finally:
            unsub()


def test_version_specific_ignore_and_toggle_behavior(isolated_db: DatabaseManager) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "800")
    ).mod_uid
    archive = _write_zip(dl_dir / "Sample-800-1-0-1700000001.zip", {"a.txt": "1"})
    isolated_db.save_mod_metadata(game, uid, {"name": "Sample", "version": "3.0"})
    isolated_db.save_downloaded_archive(game, uid, "8001", archive.name, 100, "m1")
    isolated_db.save_local_file(game, uid, archive.name, ModStatus.DOWNLOADED)
    isolated_db.save_mod_files(
        game,
        uid,
        [
            {
                "file_id": "8001",
                "name": "Sample",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 100,
            },
            {
                "file_id": "8002",
                "name": "Sample",
                "version": "2.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 200,
            },
            {
                "file_id": "8003",
                "name": "Sample",
                "version": "3.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 300,
            },
        ],
        [
            {"old_file_id": "8001", "new_file_id": "8002", "uploaded_timestamp": 200},
            {"old_file_id": "8002", "new_file_id": "8003", "uploaded_timestamp": 300},
        ],
    )

    with ModManager(db=isolated_db) as manager:
        manager.set_mod_update_ignored(game, uid, ignored_version="2.0", ignored=True)
        scanner = LocalModScanner(isolated_db, manager=manager)
        (entry,) = scanner.scan_local_mods(game, mod_uids=[uid])
        assert entry["is_outdated"] is True
        assert entry["version"] == "3.0"
        assert entry["update_ignored"] is False

        assert manager.toggle_mod_update_ignored(game, uid) is False
        assert manager.get_all_ignored_updates(game) == {}


def test_github_ingest_and_release_sorting_prevent_misbinding_and_downgrades(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    releases = [
        {
            "id": 201,
            "tag_name": "v1.9.1",
            "name": "Backport",
            "published_at": "2026-03-01T00:00:00Z",
            "prerelease": False,
            "assets": [
                {
                    "id": 201,
                    "name": "modb-1.9.1.zip",
                    "size": 1024,
                    "browser_download_url": "https://github.com/dev/modb/releases/download/v1.9.1/modb-1.9.1.zip",
                }
            ],
        },
        {
            "id": 200,
            "tag_name": "v2.0.0",
            "name": "Major",
            "published_at": "2026-02-01T00:00:00Z",
            "prerelease": False,
            "assets": [
                {
                    "id": 200,
                    "name": "modb-2.0.0.zip",
                    "size": 1024,
                    "browser_download_url": "https://github.com/dev/modb/releases/download/v2.0.0/modb-2.0.0.zip",
                }
            ],
        },
    ]
    latest_assets, all_files, updates, latest_ver, _ts, _parsed = (
        GitHubModService.build_files_and_releases(releases, "dev", "modb")
    )
    assert latest_ver == "2.0.0"
    assert latest_assets[0].asset_id == "200"
    assert updates[0]["old_file_id"] == "201"
    assert updates[0]["new_file_id"] == "200"
    assert all(
        f["category_name"] == ("MAIN" if f["file_id"] == "200" else "OLD_VERSION")
        for f in all_files
    )

    old_archive = _write_zip(tmp_path / "modb-1.0.0.zip", {"old.txt": "1"})
    svc = GitHubModService(isolated_db)
    try:
        summary = SimpleNamespace(
            owner="dev",
            repo="modb",
            name="ModB",
            author="dev",
            description="Desc",
            html_url="https://github.com/dev/modb",
            picture_url=None,
            latest_version="2.0.0",
            updated_timestamp=2000,
            latest_assets=latest_assets,
            all_files=all_files,
            file_updates=updates,
            releases=[],
            readme_complete=True,
            provider_mod_id="dev/modb",
        )
        uid = svc.ingest_from_path(
            "test_game", old_archive, "https://github.com/dev/modb", summary=summary
        )
        assert svc.check_existing_download("test_game", uid, asset_id="200") is None
    finally:
        svc.close()


def test_thunderstore_sync_defers_writes_normalizes_case_and_builds_acyclic_chain(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    svc = ThunderstoreModService(isolated_db)
    try:
        listing = {
            "owner": "Ns",
            "name": "Pack",
            "full_name": "Ns-Pack",
            "package_url": "https://thunderstore.io/package/Ns/Pack/",
            "date_created": "2026-01-01T00:00:00Z",
            "date_updated": "2026-02-01T00:00:00Z",
            "is_deprecated": True,
            "has_nsfw_content": False,
            "categories": ["Mods"],
            "versions": [
                {
                    "version_number": "1.0.0",
                    "full_name": "Ns-Pack-1.0.0",
                    "description": "Old",
                    "download_url": "https://thunderstore.io/package/download/Ns/Pack/1.0.0/",
                    "is_active": False,
                    "date_created": "2026-01-01T00:00:00Z",
                    "dependencies": ["Other-Dep-1.0.0"],
                },
                {
                    "version_number": "2.0.0",
                    "full_name": "Ns-Pack-2.0.0",
                    "description": "New",
                    "download_url": "https://thunderstore.io/package/download/Ns/Pack/2.0.0/",
                    "is_active": True,
                    "date_created": "2026-02-01T00:00:00Z",
                    "dependencies": ["Other-Dep-1.0.0"],
                },
            ],
        }
        parsed, files, updates, latest_ver, _ts = svc.build_files_and_versions(
            listing["versions"], "Ns", "Pack"
        )
        assert latest_ver == "2.0.0"
        assert files[0]["file_id"] == "ts_Ns_Pack_2.0.0"
        assert updates == []

        uid = isolated_db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.THUNDERSTORE, "ns/pack")
        ).mod_uid
        isolated_db.save_mod_metadata(game, uid, {"name": "Pack", "version": "1.0.0"})
        isolated_db.save_mod_files(
            game,
            uid,
            [
                {
                    "file_id": "ts_ns_pack_1.0.0",
                    "name": "Pack",
                    "version": "1.0.0",
                    "category_id": 1,
                    "category_name": "MAIN",
                    "uploaded_timestamp": 100,
                }
            ],
            [],
        )
        svc._fetch_version_changelog = lambda *_a: ""
        meta, merged_files, merged_updates, err = svc.sync_mod_from_listing(
            game, uid, listing, persist_side_effects=False
        )
        assert err is None and meta is not None
        assert len(merged_files) == 2
        assert all(not f["file_name"].startswith(uid) for f in merged_files)
        assert len(merged_updates) == 1
        assert merged_updates[0]["old_file_id"] == "ts_Ns_Pack_1.0.0"
        assert merged_updates[0]["new_file_id"] == "ts_Ns_Pack_2.0.0"
        assert isolated_db.get_mod_requirements(game, uid) == []
        assert SYSTEM_TAG_DEPRECATED not in {
            t["tag_id"] for t in isolated_db.tags.get_tags_for_mod(game, uid)
        }
    finally:
        svc.close()


def test_atomic_metadata_and_files_commit_rolls_back_on_error(
    isolated_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "950")
    ).mod_uid
    isolated_db.save_mod_metadata(
        game, uid, {"name": "Original", "version": "1.0", "description": "Old"}
    )
    isolated_db.save_mod_files(
        game,
        uid,
        [
            {
                "file_id": "10",
                "name": "Old",
                "version": "1.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 100,
            }
        ],
        [],
    )

    def _boom(*_a, **_kw):
        raise sqlite3.OperationalError("simulated disk error")

    monkeypatch.setattr(isolated_db, "save_mod_files", _boom)
    with pytest.raises(sqlite3.OperationalError, match="simulated disk error"):
        _persist_fetched_mod_result(
            game,
            isolated_db,
            uid,
            nexus_metadata(name="New", version="2.0", description="New"),
            [
                {
                    "file_id": "20",
                    "name": "New",
                    "version": "2.0",
                    "category_id": 1,
                    "category_name": "MAIN",
                    "uploaded_timestamp": 200,
                }
            ],
            [],
            dict(isolated_db.get_mod_metadata(game, uid)),
            None,
        )

    with closing(_reopen_db(isolated_db.db_path)) as reopened:
        assert reopened.get_mod_metadata(game, uid)["version"] == "1.0"
        assert reopened.get_mod_metadata(game, uid)["description"] == "Old"


def test_requirements_inheritance_undelete_preserve_custom_url_isolation_and_external_id(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    parent_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1001")
    ).mod_uid
    req_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1002")
    ).mod_uid

    isolated_db.add_custom_mod_requirement(game, parent_uid, req_uid, "OptDep", is_optional=True)
    isolated_db.set_requirement_override(
        game, parent_uid, req_uid, is_ignored=True, is_optional=None
    )
    isolated_db.set_requirement_override(
        game, parent_uid, req_uid, is_ignored=False, is_optional=None
    )
    assert isolated_db.get_custom_mod_requirements(game, parent_uid)[0]["is_optional"] is True

    isolated_db.delete_requirement(game, parent_uid, req_uid)
    isolated_db.add_custom_mod_requirement(game, parent_uid, req_uid, "Readded", is_optional=True)
    assert [
        r["req_mod_name"] for r in isolated_db.get_custom_mod_requirements(game, parent_uid)
    ] == ["Readded"]

    isolated_db.add_custom_mod_requirement(game, parent_uid, "ext_tool_v1", "External Tool")
    assert any(
        r["req_mod_name"] == "External Tool"
        for r in isolated_db.get_custom_mod_requirements(game, parent_uid)
    )

    api = MagicMock()
    api.resolve_numeric_game_id.return_value = "42"
    api.get_mod_requirements.return_value = {
        "game_id": "42",
        "nexus_requirements": [
            {"mod_id": "0", "mod_name": "BadLink", "url": "discord.gg/abc123", "is_external": True},
            {"mod_id": "1003", "mod_name": "ValidDep", "url": "", "is_external": False},
        ],
        "dlc_requirements": [{"dlc_id": "99", "dlc_name": "Expansion"}],
    }
    sync = RequirementsSyncService(db=isolated_db, api=api)
    result = sync.fetch_and_store_mod_requirements(game, parent_uid, bypass_cooldown=True)
    assert "error" not in result
    assert [r["req_mod_name"] for r in isolated_db.get_mod_requirements(game, parent_uid)] == [
        "ValidDep"
    ]
    assert [d["dlc_name"] for d in isolated_db.get_mod_dlc_requirements(game, parent_uid)] == [
        "Expansion"
    ]


def test_provider_lookup_disambiguation_and_thunderstore_subdomain_urls(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    gh_id = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.GITHUB, "SharedOwner/SharedMod")
    )
    ts_id = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.THUNDERSTORE, "SharedOwner/SharedMod")
    )
    assert gh_id.mod_uid != ts_id.mod_uid
    assert (
        isolated_db.identities.get_by_provider_id(
            game, "SharedOwner/SharedMod", source=ModSourceType.GITHUB
        )
        == gh_id
    )
    assert (
        isolated_db.identities.get_by_provider_id(
            game, "SharedOwner/SharedMod", source=ModSourceType.THUNDERSTORE
        )
        == ts_id
    )
    with pytest.raises(ValueError, match="multiple sources"):
        isolated_db.identities.get_by_provider_id(game, "SharedOwner/SharedMod")

    ref = ProviderIdentityService.reference_from_url(
        game, "https://samplegame.thunderstore.io/package/SharedOwner/SharedMod/"
    )
    assert ref is not None
    assert ref.source == ModSourceType.THUNDERSTORE
    assert ref.provider_mod_id == "SharedOwner/SharedMod"


def test_recipe_update_lineage_resolves_via_downloaded_archive_file_ids(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1200")
    ).mod_uid
    isolated_db.save_downloaded_archive(game, uid, "13011", "mod.zip", 100, "hash1")
    isolated_db.save_downloaded_archive(
        game, uid, "13012", "mod-d96cd0b392cc7d18f20d.zip", 200, "hash2"
    )
    isolated_db.save_mod_files(
        game,
        uid,
        [
            {
                "file_id": "13011",
                "name": "mod",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 100,
            },
            {
                "file_id": "13012",
                "name": "mod",
                "version": "2.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 200,
            },
        ],
        [
            {
                "old_file_id": "13011",
                "new_file_id": "13012",
                "old_file_name": "mod.zip",
                "new_file_name": "mod.zip",
                "uploaded_timestamp": 200,
            }
        ],
    )
    recipe = StagingRecipe(
        game_id=game,
        mod_uid=uid,
        recipe_type=RecipeType.FOLDER_MAP,
        source_archive_name="mod.zip",
    )
    isolated_db.recipes.save_recipe(recipe)
    resolved = isolated_db.recipes.resolve_active_recipe(
        game, uid, file_name="mod-d96cd0b392cc7d18f20d.zip"
    )
    assert resolved is not None
    assert resolved.recipe_type == RecipeType.FOLDER_MAP


def test_deferred_nexus_fetch_discards_relinked_intent_and_skips_purged_new_mod(
    isolated_db: DatabaseManager, tmp_path: Path
) -> None:
    game = "test_game"
    state_dir = tmp_path / "state"
    state = StateManager(state_dir)
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1401")
    ).mod_uid
    cfg = SimpleNamespace(
        nexus_download_fetch_window_seconds=60,
        nexus_download_fetch_start_paused=True,
        nexus_download_fetch_queue_enabled=True,
        auto_fetch_requirements_on_download=True,
        refetch_requirements_on_update=False,
        auto_tag_adult_content=False,
    )
    manager = SimpleNamespace(
        db=isolated_db, config=cfg, nexus_client=MagicMock(), dependency_service=MagicMock()
    )
    queue = NexusDownloadFetchQueue(manager, state=state)
    try:
        queue.begin(game, uid, "1", metadata=True, requirements=False)
    finally:
        queue.close()

    isolated_db.identities.set_provider(
        uid, ProviderModReference(game, ModSourceType.NEXUS, "1402")
    )
    restarted = NexusDownloadFetchQueue(manager, state=StateManager(state_dir))
    try:
        assert restarted.snapshot().pending == 0
    finally:
        restarted.close()

    ghost_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1403")
    ).mod_uid
    queue2 = NexusDownloadFetchQueue(manager)
    try:
        queue2.begin(game, ghost_uid, "1", metadata=True, requirements=False)
        isolated_db.delete_mod(game, ghost_uid)
        with queue2._condition:
            assert (game, ghost_uid) not in queue2._pending
    finally:
        queue2.close()


def test_active_tool_smart_updates_and_highest_multi_main_selection(
    isolated_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    game = "test_game"
    dl_dir = config.get_game_download_dir(game)
    dl_dir.mkdir(parents=True, exist_ok=True)
    tool_uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.NEXUS, "1501")
    ).mod_uid
    _write_zip(dl_dir / "Tool-1501-1-0-1700000001.zip", {"tool.exe": "bin"})
    isolated_db.save_mod_metadata(
        game, tool_uid, {"name": "Tool", "version": "1.0", "category_id": 1}
    )
    isolated_db.save_mod_files(
        game,
        tool_uid,
        [
            {
                "file_id": "15011",
                "name": "Core",
                "version": "1.0",
                "category_id": 4,
                "category_name": "OLD_VERSION",
                "uploaded_timestamp": 100,
            },
            {
                "file_id": "15012",
                "name": "Core",
                "version": "2.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 200,
            },
            {
                "file_id": "15013",
                "name": "Core",
                "version": "3.0",
                "category_id": 1,
                "category_name": "MAIN",
                "uploaded_timestamp": 300,
            },
        ],
        [],
    )
    isolated_db.save_downloaded_archive(
        game, tool_uid, "15011", "Tool-1501-1-0-1700000001.zip", 10, "h1"
    )
    isolated_db.save_local_file(
        game, tool_uid, "Tool-1501-1-0-1700000001.zip", ModStatus.ACTIVE_TOOL
    )

    monkeypatch.setattr(config, "smart_update_enabled", False)
    monkeypatch.setattr(config, "smart_update_skip_unstaged", True)
    candidates = mod_metadata_sync._filter_candidates_for_update(
        game, {tool_uid}, None, True, isolated_db, {}
    )
    assert [c[0] for c in candidates] == [tool_uid]

    scanner = LocalModScanner(isolated_db)
    (entry,) = scanner.scan_local_mods(game, mod_uids=[tool_uid])
    assert entry["version"] == "3.0"
    assert entry["update_file_id"] == "15013"


def test_version_comparison_handles_prereleases_build_metadata_and_patch_tags() -> None:
    assert is_version_newer("1.0-dev20260101", "1.0") is False
    assert is_version_newer("1.0alpha1", "1.0") is False
    assert is_version_newer("1.2.3+build45", "1.2.3") is False
    assert parse_version("1.0-patch1") != parse_version("1.0.1")
    assert is_version_newer("1.0-patch1", "1.0") is True
    assert is_version_newer("1.0.1", "1.0-patch1") is True


def test_mod_item_clears_stale_update_file_id_on_active_file_change() -> None:
    from dunamodmanager.gui.models import ModItem

    item = ModItem(
        mod_uid="u1",
        title="Sample",
        author="Author",
        version="1.0",
        categories="Main",
        description="",
        status="Downloaded",
        publish_date="",
        update_date="",
        download_date="",
        url="",
        active_file_name="old.zip",
        is_outdated=True,
        update_file_id="999",
        files=[
            {
                "file_name": "old.zip",
                "local_version": "1.0",
                "version": "2.0",
                "status": "Downloaded",
                "is_outdated": True,
                "update_file_id": "999",
            },
            {
                "file_name": "new.zip",
                "local_version": "2.0",
                "version": "2.0",
                "status": "Downloaded",
                "is_outdated": False,
                "update_file_id": "",
            },
        ],
    )
    assert item.update_file_id == "999"
    item.active_file_name = "new.zip"
    assert item.update_file_id == ""


def test_github_save_summary_with_preserve_existing_keeps_user_edits(
    isolated_db: DatabaseManager,
) -> None:
    game = "test_game"
    uid = isolated_db.identities.get_or_create(
        ProviderModReference(game, ModSourceType.GITHUB, "dev/sample")
    ).mod_uid
    isolated_db.save_mod_metadata(
        game,
        uid,
        {
            "name": "My Edited Name",
            "version": "1.5.0-custom",
            "author": "Custom Author",
            "description": "User written notes",
            "metadata_placeholder": False,
        },
    )
    svc = GitHubModService(isolated_db)
    try:
        summary = SimpleNamespace(
            owner="dev",
            repo="sample",
            name="Upstream Repo Name",
            author="dev",
            description="Upstream README",
            html_url="https://github.com/dev/sample",
            picture_url="https://example.com/pic.png",
            latest_version="2.0.0",
            updated_timestamp=2000,
            latest_assets=[],
            all_files=[],
            file_updates=[],
            releases=[object()],
            readme_complete=True,
            provider_mod_id="dev/sample",
        )
        svc.save_summary_to_db(game, summary, mod_uid=uid, preserve_existing=True)
        saved = isolated_db.get_mod_metadata(game, uid)
        assert saved["name"] == "My Edited Name"
        assert saved["version"] == "1.5.0-custom"
        assert saved["description"] == "User written notes"
    finally:
        svc.close()


def test_local_version_roundtrip(isolated_db, tmp_path, monkeypatch):
    game = "test_game"
    root = tmp_path / "game"
    root.mkdir()
    plugin = BaseGamePlugin(
        game_id=game,
        display_name="Test Game",
        domain_name=game,
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _g: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _g: plugin)
    first = _write_zip(tmp_path / "one" / "sample.zip", {"content.bin": "first"})
    second = _write_zip(tmp_path / "two" / "sample.zip", {"content.bin": "second"})
    with ModManager(db=isolated_db) as manager:
        uid = manager.ingest_offsite_mod(game, first, custom_name="Sample", custom_version="1")
        manager.enable_mod(game, uid, "Sample", first.name)
        name, added = manager.add_offsite_version(game, uid, second, "2")
        assert added and name != first.name
        assert (root / "content.bin").read_text() == "first"
        assert (config.get_game_download_dir(game) / first.name).read_bytes() == first.read_bytes()
        assert manager.add_offsite_version(game, uid, first, "unexpected") == (first.name, False)
        (group,) = manager.get_local_mods(game)
        assert group["mod_uid"] == uid
        assert group["active_file_name"] == first.name
        assert group["local_version"] == "1"
        assert {f["file_name"]: (f["local_version"], f["status"]) for f in group["files"]} == {
            first.name: ("1", ModStatus.ENABLED),
            name: ("2", ModStatus.DOWNLOADED),
        }
        for target, version, content in ((name, "2", "second"), (first.name, "1", "first")):
            manager.set_active_version(game, uid, "Sample", target, preserve_status=True)
            assert (root / "content.bin").read_text() == content
            (group,) = manager.get_local_mods(game, mod_uids=[uid])
            assert group["version"] == version
            assert group["active_file_name"] == target
            assert not group.get("has_duplicate_enabled")
        manager.delete_local_file(game, name, uid, "Sample")
        assert (root / "content.bin").read_text() == "first"
        assert isolated_db.count_local_files_for_mod(game, uid) == 1


@pytest.fixture
def local_versions(isolated_db, test_plugin, tmp_path):
    game = test_plugin.domain_name
    first = _write_zip(tmp_path / "first.zip", {"asset.bin": "one"})
    second = _write_zip(tmp_path / "second.zip", {"asset.bin": "two"})
    with ModManager(db=isolated_db) as manager:
        isolated_db.profiles.ensure_default_profile(game)
        uid = manager.ingest_offsite_mod(game, first, custom_name="Sample", custom_version="1")
        manager.add_offsite_version(game, uid, second, "2")
        manager.enable_mod(game, uid, "Sample", first.name)
        yield manager, game, uid, test_plugin.deployment_root / "asset.bin"


def test_local_version_profile_preview_and_activation(local_versions):
    manager, game, uid, deployed = local_versions
    profiles = manager.db.profiles
    profiles.create_profile(game, "alt", "Alternate")
    profiles.save_profile_state(
        game,
        "alt",
        [
            {"mod_uid": uid, "file_name": "second.zip", "status": ModStatus.ENABLED},
        ],
    )
    (preview,) = manager.get_local_mods(game, profile_id="alt")
    assert preview["active_file_name"] == "second.zip"
    assert preview["active_status"] == ModStatus.ENABLED
    assert preview["version"] == preview["local_version"] == "2"
    assert deployed.read_text() == "one"
    for profile, version, payload in (("alt", "2", "two"), ("default", "1", "one")):
        manager.profile_service.apply_profile_loadout(game, profile, manager)
        (group,) = manager.get_local_mods(game)
        assert group["local_version"] == version
        assert deployed.read_text() == payload


@pytest.mark.parametrize("change", ["missing", "substituted", "symlink", "deleted"])
def test_local_version_stale_switch_preserves_deployment(local_versions, monkeypatch, change):
    manager, game, uid, deployed = local_versions
    monkeypatch.setattr(config, "unstage_previous_version_on_change", True)
    manager.db.reset_download_history(game)
    target = config.get_game_download_dir(game) / "second.zip"
    if change == "deleted":
        manager.delete_local_file(game, target.name, uid, "Sample")
    else:
        target.unlink()
        if change == "substituted":
            _write_zip(target, {"asset.bin": "changed"})
        elif change == "symlink":
            target.symlink_to(target.with_name("first.zip"))
    with pytest.raises((ValueError, OSError)):
        manager.set_active_version(game, uid, "Sample", target.name, preserve_status=False)
    assert deployed.read_text() == "one"
    assert manager.db.get_local_file_status(game, "first.zip") == ModStatus.ENABLED
    options = manager.db.get_mod_user_options(game, uid)
    assert options[f"{uid}_Sample"]["active_file_name"] == "first.zip"


def test_local_version_switch_rollback_after_deployment(local_versions, monkeypatch):
    manager, game, uid, deployed = local_versions
    real_enable = manager.enable_mod

    def fail_after_enable(*args, **kwargs):
        real_enable(*args, **kwargs)
        assert deployed.read_text() == "two"
        raise PermissionError("cannot finalize deployment")

    monkeypatch.setattr(manager, "enable_mod", fail_after_enable)
    with pytest.raises(PermissionError, match="cannot finalize"):
        manager.set_active_version(game, uid, "Sample", "second.zip", preserve_status=True)
    assert deployed.read_text() == "one"
    (group,) = manager.get_local_mods(game)
    assert group["active_file_name"] == "first.zip"
    assert {f["local_version"]: f["status"] for f in group["files"]} == {
        "1": ModStatus.ENABLED,
        "2": ModStatus.DOWNLOADED,
    }


def test_local_version_rejects_stale_selection_and_keeps_current_file(local_versions):
    manager, game, uid, deployed = local_versions
    with pytest.raises(ValueError):
        manager.set_active_version(
            game, uid, "Sample", "second.zip", previous_file="stale.zip", preserve_status=True
        )
    assert deployed.read_text() == "one"
    manager.delete_local_file(game, "first.zip", uid, "Sample")
    assert not deployed.exists()
    (group,) = manager.get_local_mods(game)
    assert group["active_file_name"] == "second.zip"
    assert group["local_version"] == "2"
    assert group["active_status"] == ModStatus.DOWNLOADED


@pytest.mark.parametrize("unstage", [False, True])
def test_local_selection_only_honors_unstage_setting(local_versions, monkeypatch, unstage):
    manager, game, uid, deployed = local_versions
    monkeypatch.setattr(config, "unstage_previous_version_on_change", unstage)
    manager.set_active_version(game, uid, "Sample", "second.zip", preserve_status=False)
    (group,) = manager.get_local_mods(game)
    assert group["active_file_name"] == "second.zip"
    assert group["active_status"] == ModStatus.DOWNLOADED
    if unstage:
        assert not deployed.exists()
        assert manager.db.get_local_file_status(game, "first.zip") == ModStatus.DOWNLOADED
    else:
        assert deployed.read_text() == "one"
        assert manager.db.get_local_file_status(game, "first.zip") == ModStatus.ENABLED
    manager.enable_mod(game, uid, "Sample", "second.zip")
    assert deployed.read_text() == "two"


def test_local_switch_while_disabled_stays_disabled(local_versions):
    manager, game, uid, deployed = local_versions
    manager.disable_mod(game, uid, "Sample", "first.zip")
    manager.set_active_version(game, uid, "Sample", "second.zip", preserve_status=True)
    assert not deployed.exists()
    (group,) = manager.get_local_mods(game)
    assert group["local_version"] == "2"
    assert group["active_status"] == ModStatus.DISABLED
    assert manager.db.get_local_file_status(game, "first.zip") == ModStatus.DOWNLOADED
    manager.enable_mod(game, uid, "Sample", "second.zip")
    assert deployed.read_text() == "two"
