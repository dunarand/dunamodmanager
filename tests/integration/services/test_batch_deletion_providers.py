"""Batch deletion preserves provider, component, and recovery behavior on disk."""

import errno
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import DependenciesUpdated, ModStatusChanged, event_bus
from dunamodmanager.core.models import ModSourceType, ModStatus, ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeploymentRule,
    TargetRootConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import CopyStrategy, HardlinkStrategy, SymlinkStrategy
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.services.local_mod_scanner import LocalModScanner
from dunamodmanager.core.services.mod_service import ModService
from dunamodmanager.core.staging import disable_mod, get_mod_staging_dir, stage_mod


@pytest.fixture
def library(tmp_path, monkeypatch, request):
    game = "test_game"
    root = tmp_path / "game"
    root.mkdir()
    downloads = config.get_game_download_dir(game)
    downloads.mkdir(parents=True, exist_ok=True)
    staging = config.get_game_staging_dir(game)
    staging.mkdir(parents=True, exist_ok=True)
    plugin = BaseGamePlugin(
        game_id=game,
        domain_name=game,
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda name: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda name: plugin)
    monkeypatch.setattr(
        "dunamodmanager.core.services.batch_mod_service.start_deferred_cleanup_pipeline_async",
        lambda *args, **kwargs: None,
    )
    db = DatabaseManager(tmp_path / "library.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(game)
    scanner = LocalModScanner(db)
    service = ModService(db, get_local_mods_fn=scanner.scan_local_mods)

    def add(name, uid=None, rel_path="shared.bin"):
        if uid is None:
            uid = db.identities.get_or_create(
                ProviderModReference(
                    game, ModSourceType.NEXUS, str(len(db.identities.list_for_game(game)) + 1)
                )
            ).mod_uid
            db.save_mod_metadata(game, uid, {"name": name, "version": "1"})
        filename = f"{name}.zip"
        (downloads / filename).write_bytes(b"archive")
        files = [dict(row) for row in db.get_mod_files_all(game, uid)]
        fid = str(len(files) + 1)
        db.save_mod_files(
            game, uid, files + [{"file_id": fid, "name": name, "version": "1", "category_id": 1}]
        )
        db.save_downloaded_archive(game, uid, fid, filename, 7, "hash")
        db.save_local_file(game, uid, filename, ModStatus.DOWNLOADED)
        mods = scanner.scan_local_mods(game, mod_uids=[uid])
        item = next(m for m in mods if any(f["file_name"] == filename for f in m["files"]))
        directory = get_mod_staging_dir(game, uid, item["title"])
        directory.mkdir(parents=True)
        payload = directory / rel_path
        payload.parent.mkdir(parents=True, exist_ok=True)
        payload.write_bytes(name.encode())
        (directory / ".dmm_staged").write_text(filename)
        stage_mod(directory, root, plugin=plugin)
        db.update_local_file_status(game, filename, ModStatus.ENABLED)
        return item, directory, filename

    return game, root, downloads, db, plugin, service, add


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
@pytest.mark.parametrize("state", ["enabled", "disabled", "legacy"])
def test_batch_deletion_retires_providers_and_preserves_other_components(library, strategy, state):
    game, root, downloads, db, plugin, service, add = library
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]
    lower, lower_dir, lower_archive = add("Lower")
    sibling, sibling_dir, sibling_archive = add(
        "Sibling", uid=lower["mod_uid"], rel_path="sibling.bin"
    )
    upper, upper_dir, upper_archive = add("Upper")
    last, last_dir, last_archive = add("Last")
    if state == "disabled":
        for item, directory, filename in [
            (lower, lower_dir, lower_archive),
            (upper, upper_dir, upper_archive),
        ]:
            disable_mod(directory, root, plugin=plugin, redeploy_fallbacks=False)
            db.update_local_file_status(game, filename, ModStatus.DISABLED)
        # The surviving provider's live deployment must remain present.
        stage_mod(last_dir, root, plugin=plugin)
    elif state == "legacy":
        for directory in [lower_dir, upper_dir, last_dir]:
            (directory / ".dmm_manifest.json").unlink()
    query_active = ConflictService._get_active_mods
    with patch.object(
        ConflictService, "_get_active_mods", autospec=True, side_effect=query_active
    ) as active:
        # Count real index builds while retaining the database query behavior.
        result = service.delete_mods_batch(game, [lower, upper])
    assert result.successful == [lower, upper]
    assert not result.failed
    assert active.call_count <= 1
    assert (root / "shared.bin").read_bytes() == b"Last"
    assert (root / "sibling.bin").read_bytes() == b"Sibling"
    assert not lower_dir.exists() and not upper_dir.exists()
    assert sibling_dir.exists() and last_dir.exists()
    assert not (downloads / lower_archive).exists() and not (downloads / upper_archive).exists()
    assert (downloads / sibling_archive).exists() and (downloads / last_archive).exists()
    assert db.get_mod_metadata(game, upper["mod_uid"]) is None
    assert db.get_mod_metadata(game, lower["mod_uid"]) is not None
    assert db.identities.get(upper["mod_uid"]) is not None
    assert db.identities.get(lower["mod_uid"]) is not None
    assert db.get_local_file_status(game, sibling_archive) == ModStatus.ENABLED


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC])
@pytest.mark.parametrize("strategy_class", [SymlinkStrategy, CopyStrategy, HardlinkStrategy])
def test_failed_fallback_restores_then_batch_continues_with_fresh_providers(
    library, monkeypatch, failure, strategy_class
):
    game, root, downloads, db, plugin, service, add = library
    strategy = {SymlinkStrategy: "symlink", CopyStrategy: "copy", HardlinkStrategy: "hardlink"}[
        strategy_class
    ]
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]
    lower, lower_dir, lower_archive = add("Lower")
    upper, upper_dir, upper_archive = add("Upper")
    unrelated, unrelated_dir, unrelated_archive = add("Unrelated", rel_path="other.bin")
    original_manifest = (upper_dir / ".dmm_manifest.json").read_bytes()
    deploy = strategy_class.deploy

    def fail_lower(self, source, *args, **kwargs):
        if source == lower_dir / "shared.bin":
            raise OSError(failure, "fallback failed")
        return deploy(self, source, *args, **kwargs)

    monkeypatch.setattr(strategy_class, "deploy", fail_lower)
    result = service.delete_mods_batch(game, [upper, unrelated])
    assert result.successful == [unrelated]
    assert len(result.failed) == 1 and result.failed[0][0] == upper
    assert isinstance(result.failed[0][1], OSError)
    assert (root / "shared.bin").read_bytes() == b"Upper"
    if strategy_class == SymlinkStrategy:
        assert (root / "shared.bin").resolve() == upper_dir / "shared.bin"
    elif strategy_class == HardlinkStrategy:
        assert (root / "shared.bin").samefile(upper_dir / "shared.bin")
    assert (upper_dir / ".dmm_manifest.json").read_bytes() == original_manifest
    assert (downloads / upper_archive).exists() and (downloads / lower_archive).exists()
    assert db.get_mod_metadata(game, upper["mod_uid"]) is not None
    assert not unrelated_dir.exists() and not (downloads / unrelated_archive).exists()
    assert not (root / "other.bin").exists()


def test_cancellation_emits_only_committed_deletions_and_releases_operation(library):
    game, root, downloads, db, _, service, add = library
    lower, lower_dir, _ = add("Lower")
    upper, upper_dir, upper_archive = add("Upper")
    token = threading.Event()
    events = []
    unsub = event_bus.subscribe(ModStatusChanged, events.append)
    dep_unsub = event_bus.subscribe(DependenciesUpdated, events.append)

    def progress(index, total, title):
        token.set()

    try:
        result = service.delete_mods_batch(
            game, [lower, upper], progress_callback=progress, cancel_token=token
        )
    finally:
        unsub()
        dep_unsub()
    assert result.successful == [lower] and not result.failed
    assert not lower_dir.exists()
    assert upper_dir.exists() and (downloads / upper_archive).exists()
    assert (root / "shared.bin").read_bytes() == b"Upper"
    statuses = [event for event in events if isinstance(event, ModStatusChanged)]
    assert [event.mod_uid for event in statuses] == [lower["mod_uid"]]
    assert len([event for event in events if isinstance(event, DependenciesUpdated)]) == 1
    # A subsequent operation sees fresh providers after the first operation closes.
    result = service.delete_mods_batch(game, [upper])
    assert result.successful == [upper] and not result.failed
    assert not (root / "shared.bin").exists()
    assert db.identities.get(upper["mod_uid"]) is not None


@pytest.mark.parametrize("replacement", ["content", "escaping_symlink", "manifest"])
def test_cached_provider_reads_live_replacement_and_containment(library, replacement):
    game, root, _, db, _, service, add = library
    lower, _, _ = add("Lower")
    middle, middle_dir, _ = add("Middle")
    top, top_dir, _ = add("Top")
    upper, _, _ = add("Upper")
    db.overwrites.set_mod_overwrite(game, "default", upper["mod_uid"], top["mod_uid"])
    db.overwrites.set_mod_overwrite(game, "default", top["mod_uid"], middle["mod_uid"])
    db.overwrites.set_mod_overwrite(game, "default", middle["mod_uid"], lower["mod_uid"])
    external = root.parent / "external.bin"
    external.write_bytes(b"external untouched")

    def replace_after_first(index, total, title):
        if index == 2:
            source = middle_dir / "shared.bin"
            if replacement == "content":
                source.unlink()
                source.write_bytes(b"live replacement")
            elif replacement == "escaping_symlink":
                source.unlink()
                source.symlink_to(external)
            else:
                (middle_dir / "replacement.bin").write_bytes(b"live replacement")
                DeploymentManifest(
                    mod_uid=middle["mod_uid"],
                    file_name="Middle.zip",
                    deployed_files=[
                        DeploymentRecord(
                            rel_path="shared.bin",
                            strategy="symlink",
                            source_rel_path="replacement.bin",
                        )
                    ],
                ).save(middle_dir / ".dmm_manifest.json")

    result = service.delete_mods_batch(game, [upper, top], progress_callback=replace_after_first)
    assert result.successful == [upper, top] and not result.failed
    assert middle_dir.exists() and not top_dir.exists()
    assert external.read_bytes() == b"external untouched"
    if replacement in ("content", "manifest"):
        assert (root / "shared.bin").read_bytes() == b"live replacement"
    else:
        assert (root / "shared.bin").read_bytes() == b"Lower"


def test_batch_rejects_live_target_parent_replacement(library):
    game, root, downloads, db, _, service, add = library
    first, _, _ = add("First", rel_path="first.bin")
    second, second_dir, second_archive = add("Second", rel_path="nested/payload.bin")
    external = root.parent / "external"
    external.mkdir()
    (external / "payload.bin").write_bytes(b"external untouched")

    def replace_parent(index, total, title):
        if index == 2:
            (root / "nested" / "payload.bin").unlink()
            (root / "nested").rmdir()
            (root / "nested").symlink_to(external, target_is_directory=True)

    result = service.delete_mods_batch(game, [first, second], progress_callback=replace_parent)
    assert result.successful == [first]
    assert len(result.failed) == 1 and isinstance(result.failed[0][1], ValueError)
    assert (external / "payload.bin").read_bytes() == b"external untouched"
    assert second_dir.exists() and (downloads / second_archive).exists()
    assert db.get_mod_metadata(game, second["mod_uid"]) is not None


@pytest.mark.parametrize("strategy_class", [SymlinkStrategy, CopyStrategy, HardlinkStrategy])
def test_restoration_failure_retains_provider_recovery_and_continues_batch(
    library, monkeypatch, strategy_class
):
    game, root, downloads, db, plugin, service, add = library
    strategy = {SymlinkStrategy: "symlink", CopyStrategy: "copy", HardlinkStrategy: "hardlink"}[
        strategy_class
    ]
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]
    lower, lower_dir, _ = add("Lower")
    upper, upper_dir, upper_archive = add("Upper")
    unrelated, _, _ = add("Unrelated", rel_path="other.bin")
    deploy = strategy_class.deploy
    rename = Path.rename

    def fail_fallback(self, source, *args, **kwargs):
        if source == lower_dir / "shared.bin":
            raise OSError(errno.ENOSPC, "fallback failed")
        return deploy(self, source, *args, **kwargs)

    def fail_restore(path, destination):
        if path.name.startswith(".dmm_rollback_") and destination == root / "shared.bin":
            raise PermissionError(errno.EACCES, "restore failed")
        return rename(path, destination)

    monkeypatch.setattr(strategy_class, "deploy", fail_fallback)
    monkeypatch.setattr(Path, "rename", fail_restore)
    result = service.delete_mods_batch(game, [upper, unrelated])
    assert result.successful == [unrelated]
    assert len(result.failed) == 1 and isinstance(result.failed[0][1], RuntimeError)
    assert any(p.read_bytes() == b"Upper" for p in root.glob(".dmm_rollback_*"))
    assert upper_dir.exists() and (downloads / upper_archive).exists()
    assert db.get_mod_metadata(game, upper["mod_uid"]) is not None
    assert not (root / "other.bin").exists()


def test_archive_unlink_failure_restores_provider_for_next_deletion(library, monkeypatch):
    game, root, downloads, db, _, service, add = library
    lower, lower_dir, lower_archive = add("Lower")
    upper, upper_dir, upper_archive = add("Upper")
    unlink = Path.unlink

    def deny_archive(path, *args, **kwargs):
        if path == downloads / lower_archive:
            raise PermissionError(errno.EACCES, "archive unlink failed")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_archive)
    result = service.delete_mods_batch(game, [lower, upper])
    assert result.successful == [upper]
    assert len(result.failed) == 1 and result.failed[0][0] == lower
    assert lower_dir.exists() and not upper_dir.exists()
    assert (downloads / lower_archive).exists() and not (downloads / upper_archive).exists()
    assert db.get_mod_metadata(game, lower["mod_uid"]) is not None
    assert db.get_mod_metadata(game, upper["mod_uid"]) is None
    assert (root / "shared.bin").read_bytes() == b"Lower"
    assert db.get_local_file_status(game, lower_archive) == ModStatus.ENABLED
    assert not list(downloads.glob(".dmm_rollback_*"))


def test_later_scan_refreshes_newly_enabled_surviving_variant(library):
    game, root, downloads, db, _, service, add = library
    first, _, _ = add("First", rel_path="other.bin")
    removed, removed_dir, removed_archive = add("Removed")
    sibling, sibling_dir, sibling_archive = add("Sibling", uid=removed["mod_uid"])
    for filename in [removed_archive, sibling_archive]:
        db.update_local_file_status(game, filename, ModStatus.DOWNLOADED)
    result = service.delete_mods_batch(game, [first, removed])
    assert result.successful == [first, removed] and not result.failed
    assert not removed_dir.exists() and not (downloads / removed_archive).exists()
    assert sibling_dir.exists() and (downloads / sibling_archive).exists()
    assert (root / "shared.bin").read_bytes() == b"Sibling"
    assert db.get_local_file_status(game, sibling_archive) == ModStatus.ENABLED


def test_batch_uses_active_profile_precedence_and_preserves_other_profile_states(library):
    game, root, _, db, _, service, add = library
    lower, lower_dir, lower_archive = add("Lower")
    middle, _, middle_archive = add("Middle")
    upper, _, upper_archive = add("Upper")
    db.profiles.create_profile(game, "alternate", "Alternate")
    db.profiles.save_profile_state(
        game,
        "alternate",
        [
            {"mod_uid": item["mod_uid"], "file_name": filename, "status": ModStatus.ENABLED}
            for item, filename in [
                (lower, lower_archive),
                (middle, middle_archive),
                (upper, upper_archive),
            ]
        ],
    )
    db.overwrites.set_mod_overwrite(game, "default", middle["mod_uid"], lower["mod_uid"])
    db.overwrites.set_mod_overwrite(game, "alternate", lower["mod_uid"], middle["mod_uid"])
    db.profiles.set_active_profile(game, "alternate")
    result = service.delete_mods_batch(game, [upper])
    assert result.successful == [upper] and not result.failed
    assert (root / "shared.bin").resolve() == lower_dir / "shared.bin"
    assert (root / "shared.bin").read_bytes() == b"Lower"
    for profile in ["default", "alternate"]:
        rows = db.profiles.get_profile_states(game, profile)
        assert {row["file_name"] for row in rows} == {lower_archive, middle_archive}
        assert all(row["status"] == ModStatus.ENABLED for row in rows)


def test_batch_deletes_parent_and_unregistered_leftover_staging(library):
    game, root, downloads, db, plugin, service, add = library
    parent, _, archive = add("Parent")
    sibling, _, sibling_archive = add("Sibling", uid=parent["mod_uid"], rel_path="sibling.bin")
    survivor, survivor_dir, _ = add("Survivor")
    orphan = get_mod_staging_dir(game, parent["mod_uid"], "Orphan")
    orphan.mkdir()
    (orphan / "orphan.bin").write_bytes(b"orphan")
    stage_mod(orphan, root, plugin=plugin)
    request = {"mod_uid": parent["mod_uid"], "title": ""}
    result = service.delete_mods_batch(game, [request])
    assert result.successful == [request] and not result.failed
    assert not orphan.exists() and not (root / "orphan.bin").exists()
    assert not (root / "sibling.bin").exists()
    assert not (downloads / archive).exists() and not (downloads / sibling_archive).exists()
    assert (root / "shared.bin").resolve() == survivor_dir / "shared.bin"
    assert db.get_mod_metadata(game, parent["mod_uid"]) is None
    assert db.identities.get(parent["mod_uid"]) is not None
    assert db.get_mod_metadata(game, survivor["mod_uid"]) is not None


def test_ignored_payload_keeps_game_owned_file_on_batch_deletion(library):
    game, root, _, _, plugin, service, add = library
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy="ignore")]
    item, directory, _ = add("Ignored")
    (root / "shared.bin").write_bytes(b"game owned")
    result = service.delete_mods_batch(game, [item])
    assert result.successful == [item] and not result.failed
    assert not directory.exists()
    assert (root / "shared.bin").read_bytes() == b"game owned"


def test_batch_fallback_keeps_configured_target_root(library):
    game, root, _, _, plugin, service, add = library
    documents = root.parent / "documents"
    documents.mkdir()
    plugin.target_roots = {
        "game_root": TargetRootConfig(id="game_root", label="Game", default=True),
        "documents": TargetRootConfig(id="documents", label="Documents", path=str(documents)),
    }
    plugin.deployment_rules = [
        DeploymentRule(pattern="**", strategy="copy", target_root="documents")
    ]
    lower, _, _ = add("Lower")
    upper, _, _ = add("Upper")
    survivor, _, _ = add("Survivor")
    result = service.delete_mods_batch(game, [lower, upper])
    assert result.successful == [lower, upper] and not result.failed
    assert (documents / "shared.bin").read_bytes() == b"Survivor"
    assert not (root / "shared.bin").exists()


@pytest.mark.parametrize("nested", [False, True])
def test_cached_legacy_provider_discovers_live_path_addition(library, nested):
    game, root, _, _, _, service, add = library
    prefix = "nested/" if nested else ""
    first, _, _ = add("First", rel_path="first.bin")
    legacy, legacy_dir, _ = add("Legacy", rel_path=f"{prefix}other.bin")
    removed, _, _ = add("Removed", rel_path=f"{prefix}shared.bin")
    (legacy_dir / ".dmm_manifest.json").unlink()

    def add_after_first(index, total, title):
        if index == 2:
            (legacy_dir / f"{prefix}shared.bin").write_bytes(b"live legacy provider")

    result = service.delete_mods_batch(game, [first, removed], progress_callback=add_after_first)
    assert result.successful == [first, removed] and not result.failed
    assert (root / f"{prefix}shared.bin").read_bytes() == b"live legacy provider"
    assert legacy_dir.exists()


def test_batch_deletion_runs_relink_recovery_once_and_preserves_single_mod_recovery(
    library, monkeypatch
):
    from dunamodmanager.core.services.deploy_order_service import DeployOrderService

    game, root, downloads, db, _, service, add = library
    first, first_dir, first_archive = add("First", rel_path="first.bin")
    second, second_dir, second_archive = add("Second", rel_path="second.bin")
    third, third_dir, third_archive = add("Third", rel_path="third.bin")
    standalone, standalone_dir, standalone_archive = add("Standalone", rel_path="standalone.bin")

    original_recover = DeployOrderService.recover_game_interrupted_relinks
    recover_calls: list[str] = []

    def count_recover(self, game_name: str) -> int:
        recover_calls.append(game_name)
        return original_recover(self, game_name)

    unlink = Path.unlink

    def fail_second_archive(path, *args, **kwargs):
        if path == downloads / second_archive:
            raise PermissionError(errno.EACCES, "archive locked")
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(DeployOrderService, "recover_game_interrupted_relinks", count_recover)
    monkeypatch.setattr(Path, "unlink", fail_second_archive)

    result = service.delete_mods_batch(game, [first, second, third])
    assert recover_calls == [game]
    assert result.successful == [first, third]
    assert len(result.failed) == 1 and result.failed[0][0] == second
    assert not first_dir.exists() and not (downloads / first_archive).exists()
    assert not third_dir.exists() and not (downloads / third_archive).exists()
    assert second_dir.exists() and (downloads / second_archive).exists()
    assert (root / "second.bin").read_bytes() == b"Second"
    assert db.get_local_file_status(game, second_archive) == ModStatus.ENABLED

    # A direct single-mod deletion must still run interrupted-relink recovery.
    recover_calls.clear()
    service.delete_local_mod(game, standalone["mod_uid"], title=standalone["title"])
    assert recover_calls == [game]
    assert not standalone_dir.exists() and not (downloads / standalone_archive).exists()
    assert not (root / "standalone.bin").exists()
