"""Recovery of deployment contents, archive ownership and active versions."""

import os
import sqlite3
import time
import zipfile
from pathlib import Path

import pytest

from dunamodmanager.core import cleanup
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import DownloadCompleted, ModVersionSwitched, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.post_download_service import PostDownloadScheduler
from dunamodmanager.core.staging import get_mod_staging_dir
from dunamodmanager.core.verifier import repair_mod_deployment
from tests.integration.identity_helpers import local_mod_identity


def write_package(path: Path, files: dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)


@pytest.fixture
def installation(tmp_path, monkeypatch, request):
    downloads = tmp_path / "downloads"
    root = tmp_path / "game"
    downloads.mkdir()
    root.mkdir()
    game = "test_game"
    monkeypatch.setattr(config, "downloads_dir", downloads)
    monkeypatch.setattr(config, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(config, "get_game_download_dir", lambda _, create=True: downloads)
    monkeypatch.setattr(
        config, "get_game_staging_dir", lambda _, create=True: config.staging_root / game
    )
    monkeypatch.setattr(config, "db_path", tmp_path / "library.sqlite")
    plugin = BaseGamePlugin(
        game_id=game,
        domain_name=game,
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _: plugin)
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _: plugin)
    db = DatabaseManager(config.db_path)
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(game)
    uid = local_mod_identity(db, game).mod_uid
    db.save_mod_metadata(game, uid, {"name": "Package"})
    manager = ModManager(db=db)
    request.addfinalizer(manager.post_download_scheduler.shutdown)
    request.addfinalizer(manager.close)
    monkeypatch.setattr(manager, "discover_candidate_tools_for_mod", lambda *a, **kw: [])
    return manager, uid, game, root, downloads


def test_repair_reapplies_variant_recipe_and_rolls_back_status_failure(installation, monkeypatch):
    manager, uid, game, root, downloads = installation
    db = manager.db
    name = "package.zip"
    write_package(downloads / name, {"wrapper/asset.bin": "recipe content", "extra.bin": "unused"})
    db.save_local_file(game, uid, name, ModStatus.ENABLED)
    db.save_staging_recipe(
        StagingRecipe(
            game_id=game,
            mod_uid=uid,
            profile_id="default",
            variant_key=StagingRecipe.make_variant_key("Package", name),
            root_subfolder="wrapper",
        )
    )
    (root / "asset.bin").write_text("original")
    stage = get_mod_staging_dir(game, uid, "Package", file_name=name)

    def fail_status(*args):
        raise sqlite3.OperationalError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(db, "set_mod_repair_ignored", fail_status)
        assert not repair_mod_deployment(game, uid, "Package", name, manager.conflict_service)
    assert (root / "asset.bin").read_text() == "original"
    assert not stage.exists()
    assert db.get_local_file_status(game, name) == ModStatus.ENABLED

    assert repair_mod_deployment(game, uid, "Package", name, manager.conflict_service)
    assert (root / "asset.bin").read_text() == "recipe content"
    assert not (root / "wrapper").exists()
    assert not (stage / "extra.bin").exists()
    assert db.get_local_file_status(game, name) == ModStatus.ENABLED


@pytest.mark.parametrize("method", ["delete_local_file", "delete_local_mod"])
def test_queue_write_failure_restores_deleted_package(installation, monkeypatch, method):
    manager, uid, game, root, downloads = installation
    db = manager.db
    name = "package.zip"
    write_package(downloads / name, {"asset.bin": "old"})
    original = (downloads / name).read_bytes()
    db.save_local_file(game, uid, name, ModStatus.DOWNLOADED)
    manager.enable_mod(game, uid, "Package", name)
    monkeypatch.setattr(
        manager,
        "get_local_mods",
        lambda *a, **k: [
            {
                "title": "Package",
                "mod_uid": uid,
                "active_file_name": name,
                "files": [{"file_name": name}],
            }
        ],
    )

    def fail_enqueue(**kwargs):
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(db, "enqueue_cleanup", fail_enqueue)
    with pytest.raises(sqlite3.OperationalError, match="disk full"):
        if method == "delete_local_mod":
            manager.delete_local_mod(game, uid, "Package")
        else:
            manager.delete_local_file(game, name, uid, "Package")
    assert db.get_local_file_status(game, name) == ModStatus.ENABLED
    assert (downloads / name).read_bytes() == original
    assert (root / "asset.bin").read_text() == "old"
    assert (root / "asset.bin").is_symlink()
    assert db.get_pending_cleanups() == []


@pytest.mark.parametrize("rejection", ["nested", "fomod", "empty", "enable", "dependency", "drift"])
def test_failed_auto_switch_preserves_active_package(installation, monkeypatch, rejection):
    manager, uid, game, root, downloads = installation
    old, new = "package_v1.zip", "package_v2.zip"
    write_package(downloads / old, {"asset.bin": "old"})
    files = {"asset.bin": "new"}
    if rejection == "nested":
        files["variant.zip"] = "variant"
    elif rejection == "fomod":
        files["fomod/ModuleConfig.xml"] = "<config/>"
    elif rejection == "empty":
        files.clear()
    write_package(downloads / new, files)
    for name in (old, new):
        manager.db.save_local_file(game, uid, name)
    manager.enable_mod(game, uid, "Package", old)
    stage = get_mod_staging_dir(game, uid, "Package", file_name=old)
    manifest = (stage / ".dmm_manifest.json").read_bytes()
    if rejection == "drift":
        (stage / "selected").mkdir()
        manager.db.save_staging_recipe(
            StagingRecipe(game_id=game, mod_uid=uid, root_subfolder="selected")
        )
        monkeypatch.setattr(
            "dunamodmanager.core.services.post_download_service.get_archive_file_list", lambda _: []
        )
    monkeypatch.setattr(config, "auto_switch_version_on_update", True)
    monkeypatch.setattr(
        config, "dependency_check_on_deploy", "strict" if rejection == "dependency" else "off"
    )
    monkeypatch.setattr(config, "preserve_status_on_version_change", False)
    monkeypatch.setattr(
        manager,
        "get_local_mods",
        lambda *a, **k: [
            {
                "mod_uid": uid,
                "title": "Package",
                "active_file_name": old,
                "active_status": ModStatus.ENABLED,
            }
        ],
    )
    monkeypatch.setattr(manager, "get_dependency_status", lambda *a, **kw: [{"status": "missing"}])
    if rejection == "enable":

        def fail_enable(*args):
            raise OSError("deployment write failed")

        monkeypatch.setattr(manager, "enable_mod", fail_enable)
    scheduler = PostDownloadScheduler(manager)
    events = []
    unsubscribe = event_bus.subscribe(ModVersionSwitched, events.append)
    try:
        assert not scheduler.handle_auto_version_switch(
            DownloadCompleted(
                game_domain=game,
                mod_uid=uid,
                file_name=new,
                file_path=downloads / new,
                file_id="2",
                title="Package",
            )
        )
    finally:
        unsubscribe()
        scheduler.shutdown()
    assert len(events) == 1 and not events[0].success
    if rejection == "drift":
        assert events[0].recipe_drift
    if rejection == "enable":
        assert "deployment write failed" in events[0].reason
    assert (stage / ".dmm_staged").read_text() == old
    assert (stage / ".dmm_manifest.json").read_bytes() == manifest
    assert (root / "asset.bin").read_text() == "old"
    assert manager.db.get_local_file_status(game, old) == ModStatus.ENABLED
    assert manager.db.get_local_file_status(game, new) == ModStatus.DOWNLOADED
    options = manager.db.get_mod_user_options(game, mod_uid=uid)
    assert options[f"{uid}_Package"]["active_file_name"] == old


def test_restart_preserves_recent_partials_and_sweeps_stale_sidecars(installation):
    manager, _, _, _, downloads = installation
    fresh = downloads / "new.part"
    stale = downloads / "old.part"
    for path in (fresh, stale):
        path.write_bytes(b"partial")
        path.with_suffix(".part.json").write_text(
            '{"url_sha256": "abc123", "partial_id": "id1", "owner": {"game": "test_game"}}'
        )
    old = time.time() - 2 * 86400
    os.utime(stale, (old, old))
    unrecognized_tmp = downloads / "new.tmp"
    unrecognized_tmp.touch()
    cleanup.run_deferred_cleanup_pipeline(manager.db)
    assert fresh.exists() and fresh.with_suffix(".part.json").exists() and unrecognized_tmp.exists()
    assert not stale.exists() and not stale.with_suffix(".part.json").exists()
    assert cleanup.cleanup_partial_downloads(downloads, max_age_seconds=0) == 1
    assert not fresh.exists() and not fresh.with_suffix(".part.json").exists()
    assert unrecognized_tmp.exists()


@pytest.mark.parametrize("same_name", [False, True])
def test_legacy_variant_cleanup_preserves_reimport(installation, same_name):
    manager, uid, game, _, downloads = installation
    old = downloads / "package.zip"
    new = old if same_name else downloads / "updated.zip"
    new.write_bytes(b"imported")
    stage = get_mod_staging_dir(game, uid, "Package")
    stage.mkdir(parents=True)
    (stage / ".dmm_staged").write_text(new.name)
    (stage / "asset.bin").write_bytes(b"staged content")
    manager.db.save_local_file(game, uid, new.name, ModStatus.DISABLED)
    manager.db.enqueue_cleanup(
        game,
        "mod_deletion",
        {"staging_dirs": [str(stage)], "archive_paths": [str(old)], "purge_subsidiary": False},
    )
    stats = cleanup.process_cleanup_queue(manager.db)
    assert stats["processed"] == 1 and stats["failed"] == 0
    assert new.read_bytes() == b"imported"
    assert (stage / "asset.bin").read_bytes() == b"staged content"
    assert manager.db.get_local_file_status(game, new.name) == ModStatus.DISABLED
