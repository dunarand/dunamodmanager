"""Unit tests for OffsiteModService, scanner recognition, and network isolation."""

import sqlite3
import zipfile
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from dunamodmanager.core.api.client import NexusAPIClient
from dunamodmanager.core.db import DatabaseManager
from dunamodmanager.core.models import ModSourceType, ProviderModReference
from dunamodmanager.core.parser import extract_mod_info
from dunamodmanager.core.services.activity_service import ActivityService
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.services.github_service import GitHubModService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_metadata_sync import (
    _filter_candidates_for_update,
    _scan_and_sync_local_downloads,
)
from dunamodmanager.core.services.offsite_service import OffsiteModService
from dunamodmanager.core.services.repair_service import RepairService
from dunamodmanager.core.services.thunderstore_service import ThunderstoreModService
from dunamodmanager.core.staging import (
    DeploymentManifest,
    extract_mod_to_staging,
    stage_mod,
    unstage_mod,
)
from dunamodmanager.core.watcher import DirectoryWatcher
from tests.integration.identity_helpers import local_mod_identity

pytestmark = pytest.mark.usefixtures("test_plugin")


@pytest.fixture
def mock_db(isolated_db) -> DatabaseManager:
    """Provides a fresh temporary SQLite database initialized with schema."""
    return isolated_db


@pytest.fixture
def offsite_service(
    mock_db: DatabaseManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> OffsiteModService:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir(parents=True, exist_ok=True)

    mock_config = MagicMock()
    mock_config.get_game_download_dir.return_value = download_dir

    mock_mgr = MagicMock()
    mock_mgr.config = mock_config

    return OffsiteModService(mock_db, manager=mock_mgr)


class TestOffsiteModService:
    def test_parse_archive_name_heuristics(self) -> None:
        title, ver = OffsiteModService.parse_archive_name_heuristics("Test Game_Car_Pack_v2.1.zip")
        assert title == "Test Game Car Pack"
        assert ver == "2.1"

        title, ver = OffsiteModService.parse_archive_name_heuristics("my-neat-mod-1.0.4.tar.gz")
        assert title == "my neat mod"
        assert ver == "1.0.4"

        title, ver = OffsiteModService.parse_archive_name_heuristics("my-neat-mod-2.3.4.TAR.ZST")
        assert title == "my neat mod"
        assert ver == "2.3.4"

        title, ver = OffsiteModService.parse_archive_name_heuristics("SimpleMod.7z")
        assert title == "SimpleMod"
        assert ver == "1.0"

        title, ver = OffsiteModService.parse_archive_name_heuristics("Super_Weapon_Pack_v1.5.4.rar")
        assert title == "Super Weapon Pack"
        assert ver == "1.5.4"

        title, ver = OffsiteModService.parse_archive_name_heuristics("Mod Name 3.2.zip")
        assert title == "Mod Name"
        assert ver == "3.2"

    def test_package_directory_to_archive(
        self, offsite_service: OffsiteModService, tmp_path: Path
    ) -> None:
        source_dir = tmp_path / "loose_mod"
        source_dir.mkdir()
        (source_dir / "mod.ini").write_text("[Mod]\nname=test\n")
        sub_dir = source_dir / "subfolder"
        sub_dir.mkdir()
        (sub_dir / "asset.dat").write_bytes(b"binarycontent")

        target_zip = tmp_path / "packaged.zip"
        result_path = offsite_service.package_directory_to_archive(source_dir, target_zip)

        assert result_path.exists()
        assert result_path == target_zip

        with zipfile.ZipFile(target_zip, "r") as zf:
            namelist = zf.namelist()
            assert "mod.ini" in namelist
            assert "subfolder/asset.dat" in namelist
            assert zf.read("mod.ini") == b"[Mod]\nname=test\n"

    def test_package_directory_symlink_safety(
        self, offsite_service: OffsiteModService, tmp_path: Path
    ) -> None:
        source_dir = tmp_path / "mod_with_symlink"
        source_dir.mkdir()
        (source_dir / "valid.txt").write_text("valid file")

        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "secret.txt"
        outside_file.write_text("secret outside")

        # Symlink pointing outside source_dir
        (source_dir / "escape_link.txt").symlink_to(outside_file)

        target_zip = tmp_path / "safe.zip"
        offsite_service.package_directory_to_archive(source_dir, target_zip)

        with zipfile.ZipFile(target_zip, "r") as zf:
            namelist = zf.namelist()
            assert "valid.txt" in namelist
            assert "escape_link.txt" not in namelist

    def test_ingest_from_path_loose_folder(
        self, offsite_service: OffsiteModService, tmp_path: Path, mock_db: DatabaseManager
    ) -> None:
        loose_dir = tmp_path / "External_Custom_Skin_v1.2"
        loose_dir.mkdir()
        (loose_dir / "skin.dds").write_bytes(b"\x00\x01\x02\x03")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=loose_dir,
            author="ModderDev",
        )

        assert UUID(mod_uid)

        # Check metadata
        meta = mock_db.get_mod_metadata("test_game", mod_uid)
        assert meta is not None
        assert meta["name"] == "External Custom Skin"
        assert meta["version"] == "1.2"
        assert meta["author"] == "ModderDev"

        # Check local file and downloaded archive
        archive_name = "External_Custom_Skin_v1.2.zip"
        with mock_db.get_connection() as conn:
            archives = conn.execute(
                "SELECT mod_uid, file_name, file_id FROM downloaded_archives WHERE game_id = ?",
                ("test_game",),
            ).fetchall()
        assert len(archives) == 1
        assert archives[0]["mod_uid"] == mod_uid
        assert archives[0]["file_name"] == archive_name
        assert len(archives[0]["file_id"]) == 32
        assert mock_db.get_local_file_status("test_game", archive_name) == "Downloaded"

        assert mock_db.identities.get(mod_uid).source == ModSourceType.OFFSITE
        assert mock_db.get_tags("test_game") == []
        tag_id = mock_db.create_tag("test_game", "Offsite")
        mock_db.add_mod_tag("test_game", mod_uid, tag_id)
        assert [tag["name"] for tag in mock_db.get_tags_for_mod("test_game", mod_uid)] == [
            "Offsite"
        ]
        mock_db.delete_tag("test_game", tag_id)
        assert mock_db.get_tags_for_mod("test_game", mod_uid) == []

    @pytest.mark.parametrize(
        ("source", "url", "service_class", "fetch_method", "provider_id"),
        [
            (
                ModSourceType.GITHUB,
                "https://github.com/sample-org/sample-mod",
                GitHubModService,
                "fetch_repo_summary",
                "sample-org/sample-mod",
            ),
            (
                ModSourceType.THUNDERSTORE,
                "https://thunderstore.io/package/SampleTeam/Sample_Mod/",
                ThunderstoreModService,
                "fetch_package_summary",
                "SampleTeam/Sample_Mod",
            ),
        ],
    )
    def test_linking_local_mod_imports_upstream_metadata(
        self,
        offsite_service,
        mock_db,
        source,
        url,
        service_class,
        fetch_method,
        provider_id,
        monkeypatch,
    ) -> None:
        summary = SimpleNamespace(
            provider_mod_id=provider_id,
            name="Upstream mod",
            display_name="Upstream mod",
            author="Upstream author",
            description="Upstream description",
            latest_version="2.4.0",
            picture_url="https://example.com/upstream.png",
            html_url=url,
            package_url=url,
            updated_timestamp=1_700_000_000,
            has_nsfw_content=False,
        )

        def fetch(_service, upstream_url, include_readme=False):
            assert upstream_url == url
            assert include_readme
            return summary

        monkeypatch.setattr(service_class, fetch_method, fetch)
        mod_uid = local_mod_identity(mock_db, "test_game").mod_uid
        offsite_service.update_offsite_metadata(
            "test_game", mod_uid, "Test Mod", "1.0", "Test Author", custom_url=url
        )
        identity = mock_db.identities.get(mod_uid)
        assert identity.source == source
        assert identity.provider_mod_id == provider_id
        metadata = mock_db.get_mod_metadata("test_game", mod_uid)
        assert metadata["name"] == summary.name
        assert metadata["author"] == summary.author
        assert metadata["version"] == summary.latest_version
        assert metadata["description"] == summary.description
        assert metadata["picture_url"] == summary.picture_url
        assert mock_db.get_tags("test_game") == []

    def test_failed_metadata_write_rolls_back_provider_link(
        self, offsite_service, mock_db, monkeypatch
    ) -> None:
        game = "test_game"
        identity = local_mod_identity(mock_db, game)
        monkeypatch.setattr(NexusAPIClient, "get_mod", lambda *_: {"name": "Upstream Mod"})
        with mock_db.get_connection() as conn:
            conn.execute(
                "CREATE TRIGGER fail_mod_metadata BEFORE INSERT ON mod_metadata "
                "BEGIN SELECT RAISE(ABORT, 'metadata write failed'); END"
            )

        with pytest.raises(sqlite3.IntegrityError, match="metadata write failed"):
            offsite_service.update_offsite_metadata(
                game,
                identity.mod_uid,
                "Local Mod",
                "1.0",
                "Unknown",
                custom_url=f"https://www.nexusmods.com/{game}/mods/12345",
            )

        assert mock_db.identities.get(identity.mod_uid) == identity
        assert mock_db.get_mod_metadata(game, identity.mod_uid) is None

    def test_ingest_from_path_external_archive_non_destructive(
        self, offsite_service: OffsiteModService, tmp_path: Path, mock_db: DatabaseManager
    ) -> None:
        source_dir = tmp_path / "downloads_external"
        source_dir.mkdir()
        source_archive = source_dir / "Super_Vehicle_Pack_v2.0.zip"

        with zipfile.ZipFile(source_archive, "w") as zf:
            zf.writestr("vehicle.txt", "data")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=source_archive,
            custom_name="My Super Vehicles",
            custom_version="2.0.0",
        )

        # Non-destructive check: original file must still exist
        assert source_archive.exists()

        # Check metadata
        meta = mock_db.get_mod_metadata("test_game", mod_uid)
        assert meta is not None
        assert meta["name"] == "My Super Vehicles"
        assert meta["version"] == "2.0.0"

    def test_ingest_from_path_in_place_adoption(
        self, offsite_service: OffsiteModService, tmp_path: Path, mock_db: DatabaseManager
    ) -> None:
        dl_dir = tmp_path / "downloads"
        archive_path = dl_dir / "already_in_downloads_v1.0.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("test.dat", "data")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=archive_path,
        )

        assert UUID(mod_uid)
        assert archive_path.exists()
        meta = mock_db.get_mod_metadata("test_game", mod_uid)
        assert meta is not None
        assert meta["name"] == "already in downloads"


class TestScannerAndParserIntegration:
    def test_scanner_recognizes_offsite_mod(
        self, offsite_service: OffsiteModService, tmp_path: Path, mock_db: DatabaseManager
    ) -> None:
        dl_dir = tmp_path / "downloads"
        archive_path = dl_dir / "Cool_Custom_Car_v1.0.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("data.bin", "123")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=archive_path,
        )

        mock_config = MagicMock()
        mock_config.get_game_download_dir.return_value = dl_dir

        mock_mgr = MagicMock()
        mock_mgr.config = mock_config
        mock_mgr.extract_mod_info.side_effect = extract_mod_info

        scanner = LocalModScanner(mock_db, manager=mock_mgr)
        local_mods = scanner.scan_local_mods("test_game")

        assert len(local_mods) == 1
        mod_entry = local_mods[0]
        assert mod_entry["mod_uid"] == mod_uid
        assert mod_entry["title"] == "Cool Custom Car"
        assert mod_entry["version"] == "1.0"
        assert not mod_entry["url"]  # no bogus nexus url
        assert mod_entry["is_outdated"] is False
        assert mod_entry["update_file_id"] == ""

    def test_parser_retains_registered_offsite_mod(
        self, offsite_service: OffsiteModService, tmp_path: Path, mock_db: DatabaseManager
    ) -> None:
        dl_dir = tmp_path / "downloads"
        archive_path = dl_dir / "My_Offsite_Mod_v1.0.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("file.txt", "abc")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=archive_path,
        )

        found_ids, files_by_id = _scan_and_sync_local_downloads(
            download_dir=dl_dir,
            game_domain="test_game",
            db=mock_db,
        )

        assert mod_uid in found_ids
        assert mod_uid in files_by_id

        # Verify not pruned from DB
        meta = mock_db.get_mod_metadata("test_game", mod_uid)
        assert meta is not None

    def test_filter_candidates_skips_offsite_mods(self, mock_db: DatabaseManager) -> None:
        local_uid = local_mod_identity(mock_db, "test_game").mod_uid
        nexus_uid = mock_db.identities.get_or_create(
            ProviderModReference("test_game", ModSourceType.NEXUS, "1001")
        ).mod_uid
        target_ids = {nexus_uid, local_uid}
        candidates = _filter_candidates_for_update(
            game_domain="test_game",
            target_mod_uids=target_ids,
            mod_uids=None,
            force_fetch=True,
            db=mock_db,
            files_by_mod_uid={},
        )
        cand_ids = [c[0] for c in candidates]
        assert local_uid not in cand_ids
        assert nexus_uid in cand_ids


class TestNetworkExclusionsAndGuards:
    def test_nexus_client_rejects_non_provider_identity(self) -> None:
        client = NexusAPIClient()
        uid = str(uuid4())
        for action in (
            lambda: client.get_mod("test_game", uid),
            lambda: client.get_mod_files("test_game", uid),
            lambda: client.get_mod_v3("test_game", uid),
            lambda: client.get_mods_batch("test_game", [uid]),
            lambda: client.get_download_link("test_game", uid, "file_1"),
            lambda: client.get_mod_requirements("test_game", uid),
            lambda: client.endorse_mod("test_game", uid),
            lambda: client.abstain_mod("test_game", uid),
            lambda: client.track_mod("test_game", uid),
            lambda: client.untrack_mod("test_game", uid),
        ):
            with pytest.raises(ValueError):
                action()

    def test_activity_service_guards_offsite_mods(self, mock_db: DatabaseManager) -> None:
        activity_svc = ActivityService(mock_db)
        offsite_id = local_mod_identity(mock_db, "test_game").mod_uid

        acts = activity_svc.evaluate_mod_files_activity(
            game_domain="test_game",
            mod_uid=offsite_id,
            mod_title="Offsite Mod",
            online_files=[{"file_id": 1, "name": "NewFile.zip"}],
        )
        assert acts == []

        res = activity_svc.record_mod_unavailable(
            game_domain="test_game",
            mod_uid=offsite_id,
            mod_title="Offsite Mod",
            status_code=404,
        )
        assert res is False


class TestStagingAndRepairIntegration:
    """Tests for staging, unstaging, and deployment repair of offsite mods."""

    def test_stage_and_unstage_offsite_mod(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dunamodmanager.core.config import config
        from dunamodmanager.core.plugins.registry import plugin_registry

        staging_root = tmp_path / "staging"
        game_root = tmp_path / "game"
        dl_root = tmp_path / "downloads"
        staging_root.mkdir(parents=True)
        game_root.mkdir(parents=True)
        dl_root.mkdir(parents=True)

        monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_root)
        monkeypatch.setattr(config, "get_game_download_dir", lambda g: dl_root)

        plugin = plugin_registry.get_plugin("test_game")
        monkeypatch.setattr(plugin, "deployment_root", game_root)

        mod_uid = str(uuid4())
        title = "Neon Katana"
        archive_path = dl_root / "Neon_Katana.zip"

        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr(
                "bin/x64/plugins/cyber_engine_tweaks/mods/katana/init.lua", "print('katana')"
            )

        staging_dir = extract_mod_to_staging(archive_path, "test_game", mod_uid, title)
        assert staging_dir.exists()
        assert (staging_dir / ".dmm_staged").exists()
        assert (staging_dir / ".dmm_staged").read_text(
            encoding="utf-8"
        ).strip() == archive_path.name

        deployed_paths = stage_mod(staging_dir, game_root, plugin=plugin)
        assert len(deployed_paths) > 0

        manifest_path = staging_dir / ".dmm_manifest.json"
        assert manifest_path.exists()
        manifest = DeploymentManifest.load(manifest_path)
        assert manifest is not None
        assert manifest.mod_uid == mod_uid
        assert manifest.file_name == archive_path.name

        target_file = game_root / "bin/x64/plugins/cyber_engine_tweaks/mods/katana/init.lua"
        assert target_file.exists()

        unstage_mod("test_game", mod_uid, title)
        assert not staging_dir.exists()

    def test_repair_offsite_mod(
        self,
        offsite_service: OffsiteModService,
        tmp_path: Path,
        mock_db: DatabaseManager,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from dunamodmanager.core.config import config
        from dunamodmanager.core.plugins.registry import plugin_registry

        monkeypatch.setattr(config, "db_path", mock_db.conn_mgr.db_path)
        staging_root = tmp_path / "staging"
        game_root = tmp_path / "game"
        dl_root = tmp_path / "downloads"
        staging_root.mkdir(parents=True, exist_ok=True)
        game_root.mkdir(parents=True, exist_ok=True)
        dl_root.mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(config, "get_game_staging_dir", lambda g: staging_root)
        monkeypatch.setattr(config, "get_game_download_dir", lambda g: dl_root)

        plugin = plugin_registry.get_plugin("test_game")
        monkeypatch.setattr(plugin, "deployment_root", game_root)

        archive_path = dl_root / "Cool_Suit_v1.0.zip"
        with zipfile.ZipFile(archive_path, "w") as zf:
            zf.writestr("r6/scripts/suit.reds", "suit code")

        mod_uid = offsite_service.ingest_from_path(
            game_id="test_game",
            source_path=archive_path,
        )

        staging_dir = extract_mod_to_staging(archive_path, "test_game", mod_uid, "Cool Suit")
        stage_mod(staging_dir, game_root, plugin=plugin)

        deployed_suit = game_root / "r6/scripts/suit.reds"
        assert deployed_suit.exists()

        # Simulate broken / missing file in game directory
        deployed_suit.unlink()
        assert not deployed_suit.exists()

        mock_mgr = MagicMock()
        mock_mgr.config = config
        mock_mgr.extract_mod_info.side_effect = extract_mod_info

        scanner = LocalModScanner(mock_db, manager=mock_mgr)
        mock_mgr.get_local_mods.side_effect = scanner.scan_local_mods

        repair_svc = RepairService(mock_db, manager=mock_mgr)
        mock_mgr.conflict_service = ConflictService(db=mock_db)

        # Repair mod using offsite_ mod_uid
        success = repair_svc.repair_mod("test_game", mod_uid, "Cool Suit")
        assert success is True
        assert deployed_suit.exists()


class TestDirectoryWatcherIntegration:
    """Tests for DirectoryWatcher offsite archive handling and file readiness guards."""

    def test_is_file_ready(self, tmp_path: Path) -> None:
        empty_file = tmp_path / "empty.zip"
        empty_file.touch()
        assert DirectoryWatcher._is_file_ready(empty_file) is False

        nonexistent = tmp_path / "missing.zip"
        assert DirectoryWatcher._is_file_ready(nonexistent) is False

        valid_file = tmp_path / "valid.zip"
        with zipfile.ZipFile(valid_file, "w") as zf:
            zf.writestr("data.txt", "hello")
        assert DirectoryWatcher._is_file_ready(valid_file) is True

    def test_registered_archive_is_recognized_inside_an_existing_transaction(
        self, tmp_path: Path, mock_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio

        path = tmp_path / "sample_archive.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("payload.txt", "content")
        game_id = "test_game"
        identity = mock_db.identities.get_or_create(
            ProviderModReference(game_id, ModSourceType.NEXUS, "1")
        )
        mock_db.save_local_file(game_id, identity.mod_uid, path.name)
        watcher = DirectoryWatcher(mock_db)
        with mock_db.get_connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            with monkeypatch.context() as borrowed:
                borrowed.setattr(mock_db, "get_connection", lambda: nullcontext(conn))
                assert watcher._process_download_change(path, Gio.FileMonitorEvent.CREATED, game_id)
                assert conn.in_transaction

    def test_watcher_auto_ingests_new_offsite_archive(
        self, tmp_path: Path, mock_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio  # type: ignore

        from dunamodmanager.core.config import config

        dl_root = tmp_path / "downloads"
        dl_root.mkdir(parents=True)
        monkeypatch.setattr(config, "get_game_download_dir", lambda g: dl_root)

        changed_called = False

        def on_changed() -> None:
            nonlocal changed_called
            changed_called = True

        mock_mgr = MagicMock()
        mock_mgr.config = config
        mock_mgr.extract_mod_info.side_effect = extract_mod_info

        watcher = DirectoryWatcher(mock_db, on_changed=on_changed, manager=mock_mgr)

        new_archive = dl_root / "New_Offsite_Weapon.zip"
        with zipfile.ZipFile(new_archive, "w") as zf:
            zf.writestr("weapon.lua", "code")

        mock_file = MagicMock(spec=Gio.File)
        mock_file.get_path.return_value = str(new_archive)

        try:
            watcher._on_download_changed(
                monitor=MagicMock(),
                file=mock_file,
                other_file=MagicMock(),
                event_type=Gio.FileMonitorEvent.CHANGES_DONE_HINT,
                game_domain="test_game",
            )

            from gi.repository import GLib

            from tests.async_helpers import wait_until

            wait_until(lambda: watcher._debounce_source_id != 0 or changed_called)

            with mock_db.get_connection() as conn:
                query = (
                    "SELECT mod_uid, file_name FROM downloaded_archives "
                    "WHERE game_id = ? AND file_name = ?"
                )
                row = conn.execute(query, ("test_game", new_archive.name)).fetchone()

            assert row is not None
            assert row["file_name"] == new_archive.name
            assert UUID(row["mod_uid"])
            if watcher._debounce_source_id != 0:
                GLib.source_remove(watcher._debounce_source_id)
                watcher._emit_changed()
            assert changed_called is True
        finally:
            watcher.stop()

    def test_scanner_auto_ingests_unknown_archive(
        self, tmp_path: Path, mock_db: DatabaseManager, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dunamodmanager.core.config import config

        dl_root = tmp_path / "downloads"
        dl_root.mkdir(parents=True)
        monkeypatch.setattr(config, "get_game_download_dir", lambda g: dl_root)

        unknown_archive = dl_root / "Awesome_Offsite_Hair_v2.0.zip"
        with zipfile.ZipFile(unknown_archive, "w") as zf:
            zf.writestr("hair.mesh", "mesh data")

        mock_mgr = MagicMock()
        mock_mgr.config = config
        mock_mgr.extract_mod_info.side_effect = extract_mod_info

        scanner = LocalModScanner(mock_db, manager=mock_mgr)
        local_mods = scanner.scan_local_mods("test_game")

        assert len(local_mods) == 1
        mod_entry = local_mods[0]
        assert UUID(mod_entry["mod_uid"])
        assert mod_entry["title"] == "Awesome Offsite Hair"
        assert mod_entry["version"] == "2.0"
        assert not mod_entry["url"]


def test_local_labels_survive_history_reset_rename_and_reopen(offsite_service, mock_db, tmp_path):
    game = "test_game"
    src = tmp_path / "sample_v1.0.zip"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("content.bin", "one")
    uid = offsite_service.ingest_from_path(game, src, custom_name="Sample", author="Original")
    folder = tmp_path / "sample_v2.0"
    folder.mkdir()
    (folder / "content.bin").write_text("two")
    second, added = offsite_service.add_version(game, uid, folder)
    assert added
    assert mock_db.get_mod_metadata(game, uid)["author"] == "Original"
    mock_db.reset_download_history(game)
    alias = tmp_path / "renamed.zip"
    alias.write_bytes(src.read_bytes())
    assert offsite_service.add_version(game, uid, alias, "duplicate") == (src.name, False)
    mock_db.set_active_file(game, uid, "Sample", second)
    offsite_service.update_offsite_metadata(
        game, uid, "Renamed", "custom", "Author", file_name=src.name
    )
    with pytest.raises(ValueError):
        offsite_service.update_offsite_metadata(
            game, uid, "Wrong", "other", "Author", file_name="missing.zip"
        )
    reopened = DatabaseManager(mock_db.db_path)
    try:
        scanner = LocalModScanner(reopened, manager=offsite_service.manager)
        (group,) = scanner.scan_local_mods(game)
        assert group["title"] == "Renamed"
        assert group["active_file_name"] == second
        assert group["local_version"] == "2.0"
        assert {f["file_name"]: f["version"] for f in group["files"]} == {
            src.name: "custom",
            second: "2.0",
        }
    finally:
        reopened.close()


def test_local_version_rejects_unrelated_targets_and_corrupt_source(
    offsite_service, mock_db, tmp_path
):
    from dunamodmanager.core.archive import InvalidArchiveError

    game = "test_game"
    src = tmp_path / "sample.zip"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("content.bin", "one")
    uid = offsite_service.ingest_from_path(game, src)
    remote = mock_db.identities.get_or_create(ProviderModReference(game, ModSourceType.NEXUS, "12"))
    with pytest.raises(ValueError):
        offsite_service.add_version(game, remote.mod_uid, src)
    with pytest.raises(ValueError):
        offsite_service.add_version("other_game", uid, src)
    src.write_bytes(b"broken")
    with pytest.raises(InvalidArchiveError):
        offsite_service.add_version(game, uid, src)
    assert mock_db.count_local_files_for_mod(game, uid) == 1
    assert zipfile.is_zipfile(tmp_path / "downloads" / src.name)


@pytest.mark.parametrize("error", [PermissionError(13, "Denied"), OSError(28, "Full")])
def test_local_version_label_failure_rolls_back(
    offsite_service, mock_db, tmp_path, monkeypatch, error
):
    src = tmp_path / "sample.zip"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("content.bin", "one")
    uid = offsite_service.ingest_from_path("test_game", src)
    original = src.read_bytes()
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("content.bin", "two")
    monkeypatch.setattr(mock_db.mods.local_files, "set_local_version", MagicMock(side_effect=error))
    with pytest.raises(OSError) as exc:
        offsite_service.add_version("test_game", uid, src, "2")
    assert exc.value.errno == error.errno
    assert mock_db.count_local_files_for_mod("test_game", uid) == 1
    with mock_db.get_connection() as conn:
        rows = conn.execute("SELECT file_name FROM downloaded_archives WHERE mod_uid = ?", (uid,))
        assert [row["file_name"] for row in rows] == [src.name]
    (stored,) = (tmp_path / "downloads").iterdir()
    assert stored.read_bytes() == original


def test_local_version_upgrade_preserves_unscanned_file(tmp_path):
    from dunamodmanager.core.db.schema import create_tables, init_schema

    game = "test_game"
    uid = str(uuid4())
    directory = tmp_path / "downloads"
    directory.mkdir()
    old = directory / "z_old.zip"
    new = tmp_path / "a_new.zip"
    for path in (old, new):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("asset.bin", path.name)
    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(path)
    try:
        create_tables(conn)
        conn.execute("INSERT INTO mod_identities VALUES (?, ?, 'offsite', NULL)", (uid, game))
        conn.execute(
            "INSERT INTO mod_metadata (game_id, mod_uid, name, version) "
            "VALUES (?, ?, 'Sample', 'legacy')",
            (game, uid),
        )
        conn.execute(
            "INSERT INTO local_files (game_id, mod_uid, file_name, status) "
            "VALUES (?, ?, ?, 'Downloaded')",
            (game, uid, old.name),
        )
        conn.commit()
    finally:
        conn.close()
    db = DatabaseManager(path)
    try:
        manager = SimpleNamespace(config=SimpleNamespace(get_game_download_dir=lambda _: directory))
        service = OffsiteModService(db, manager)
        assert service.add_version(game, uid, new, "new") == (new.name, True)
        init_schema(db.conn_mgr)
        assert db.get_mod_user_options(game, uid)[f"{uid}_Sample"]["active_file_name"] == old.name
        (group,) = LocalModScanner(db, manager=manager).scan_local_mods(game)
        assert group["local_version"] == "legacy"
        assert {f["version"] for f in group["files"]} == {"legacy", "new"}
    finally:
        db.close()


def test_concurrent_version_import_and_watcher_rename(offsite_service, mock_db, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    game = "test_game"
    src = tmp_path / "sample.zip"
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("asset.bin", "first")
    uid = offsite_service.ingest_from_path(game, src)
    with zipfile.ZipFile(src, "w") as archive:
        archive.writestr("asset.bin", "second")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: offsite_service.add_version(game, uid, src, "second"), range(2))
        )
    assert sorted(added for name, added in results) == [False, True]
    assert results[0][0] == results[1][0]
    assert mock_db.count_local_files_for_mod(game, uid) == 2
    stored = tmp_path / "downloads" / results[0][0]
    renamed = stored.rename(stored.with_name("renamed.zip"))
    watcher = DirectoryWatcher(mock_db, manager=offsite_service.manager)
    try:
        assert watcher._reconcile_present_archive(renamed, game)
    finally:
        watcher.stop()
    (group,) = LocalModScanner(mock_db, manager=offsite_service.manager).scan_local_mods(game)
    assert {f["file_name"]: f["version"] for f in group["files"]} == {
        src.name: "1.0",
        renamed.name: "second",
    }


@pytest.mark.parametrize(
    "kind", ["empty", "downloads", "parent", "unknown", "empty_tar", "empty_7z", "provider"]
)
def test_invalid_version_leaves_library_unchanged(kind, offsite_service, mock_db, tmp_path):
    game = "test_game"
    original = tmp_path / "sample.zip"
    with zipfile.ZipFile(original, "w") as package:
        package.writestr("asset.bin", "one")
    uid = offsite_service.ingest_from_path(game, original)
    downloads = tmp_path / "downloads"
    if kind == "empty":
        source = tmp_path / "empty"
        source.mkdir()
    elif kind == "downloads":
        source = downloads
    elif kind == "parent":
        source = tmp_path
    elif kind == "unknown":
        source = tmp_path / "not_a_package.txt"
        source.write_text("unrelated")
    elif kind == "empty_tar":
        import tarfile

        source = tmp_path / "empty.tar"
        with tarfile.open(source, "w"):
            pass
    elif kind == "empty_7z":
        import py7zr

        source = tmp_path / "empty.7z"
        with py7zr.SevenZipFile(source, "w"):
            pass
    else:
        source = tmp_path / "Team-Package-1.0.0.zip"
        with zipfile.ZipFile(source, "w") as package:
            package.writestr(
                "manifest.json", '{"name":"Package","version_number":"1.0.0","dependencies":[]}'
            )
    with pytest.raises(ValueError):
        offsite_service.add_version(game, uid, source, "2")
    assert mock_db.identities.get(uid).source == ModSourceType.OFFSITE
    assert mock_db.count_local_files_for_mod(game, uid) == 1
    assert list(downloads.iterdir()) == [downloads / original.name]
    assert (downloads / original.name).read_bytes() == original.read_bytes()
