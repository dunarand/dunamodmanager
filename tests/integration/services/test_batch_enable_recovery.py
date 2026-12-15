"""Batch deployment boundaries preserve disk and database state on failure."""

from __future__ import annotations

import errno
import threading

import pytest

from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.services import batch_mod_service, mod_service
from tests.integration.services.test_batch_disable_providers_and_events import (
    batch_manager_env as batch_manager_env,
)


def _staged(env, name, files):
    game, _, _, _, manager, add_mod = env
    item, directory = add_mod(name, files, enabled=False)
    manager.stage_mod(game, *item)
    return item, directory


def test_colliding_enable_failure_preserves_successful_provider(batch_manager_env, monkeypatch):
    game, root, db, _, manager, _ = batch_manager_env
    lower, lower_dir = _staged(batch_manager_env, "Lower", {"shared.bin": b"lower"})
    upper, upper_dir = _staged(batch_manager_env, "Upper", {"shared.bin": b"upper"})
    db.overwrites.set_mod_overwrite(game, "default", upper[0], lower[0])
    original = mod_service.staging_enable_mod
    calls = []

    def fail_upper(directory, *args, **kwargs):
        calls.append(directory)
        original(directory, *args, **kwargs)
        if directory == upper_dir:
            raise OSError(errno.ENOSPC, "full")

    monkeypatch.setattr(mod_service, "staging_enable_mod", fail_upper)
    result = manager.enable_mods_batch(game, [upper, lower], max_workers=2)
    assert result.successful == [lower]
    assert [item for item, _ in result.failed] == [upper]
    assert calls == [lower_dir, upper_dir]
    assert (root / "shared.bin").read_bytes() == b"lower"
    assert db.get_local_file_status(game, lower[2]) == ModStatus.ENABLED
    assert db.get_local_file_status(game, upper[2]) == ModStatus.DISABLED


@pytest.mark.parametrize("operation", ["enable", "disable"])
def test_batch_status_failure_restores_disk_and_database(batch_manager_env, monkeypatch, operation):
    game, root, db, _, manager, _ = batch_manager_env
    items = [
        _staged(batch_manager_env, name, {f"{name}.bin": name.encode()})[0]
        for name in ("First", "Second")
    ]
    if operation == "disable":
        manager.enable_mods_batch(game, items)
    before = {item[2]: db.get_local_file_status(game, item[2]) for item in items}
    original = db.update_local_files_status_batch

    def fail_status(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError(errno.ENOSPC, "status write failed")

    monkeypatch.setattr(db, "update_local_files_status_batch", fail_status)
    with pytest.raises(OSError):
        getattr(manager, f"{operation}_mods_batch")(game, items)
    for item in items:
        assert db.get_local_file_status(game, item[2]) == before[item[2]]
        path = root / f"{item[1]}.bin"
        assert path.exists() == (operation == "disable")
        assert path.is_symlink() == (operation == "disable")


@pytest.mark.parametrize("operation", ["enable", "disable", "stage", "unstage"])
def test_cancellation_settles_running_mutations_and_persists_every_completion(
    batch_manager_env, monkeypatch, operation
):
    game, root, db, _, manager, _ = batch_manager_env
    items = [
        _staged(batch_manager_env, name, {f"{name}.bin": name.encode()})[0]
        for name in ("First", "Second")
    ]
    started = threading.Barrier(2)
    release = threading.Event()
    cancel = threading.Event()
    if operation == "disable":
        manager.enable_mods_batch(game, items)
    original = getattr(manager, f"{operation}_mod")
    completed = set()

    def mutate(game_name, uid, *args, **kwargs):
        started.wait(timeout=5)
        if uid == items[0][0]:
            result = original(game_name, uid, *args, **kwargs)
            completed.add(uid)
            return result
        assert release.wait(timeout=5)
        result = original(game_name, uid, *args, **kwargs)
        completed.add(uid)
        return result

    def progress(*_args):
        cancel.set()
        release.set()

    monkeypatch.setattr(manager, f"{operation}_mod", mutate)
    result = getattr(manager, f"{operation}_mods_batch")(
        game, items, max_workers=2, cancel_token=cancel, progress_callback=progress
    )
    assert not result.failed
    assert completed == {item[0] for item in items}
    assert {item[0] for item in result.successful} == completed
    expected = {
        "enable": ModStatus.ENABLED,
        "disable": ModStatus.DISABLED,
        "stage": ModStatus.DISABLED,
        "unstage": ModStatus.DOWNLOADED,
    }[operation]
    for item in items:
        path = root / f"{item[1]}.bin"
        assert path.exists() == (operation == "enable")
        if operation == "enable":
            assert path.read_bytes() == item[1].encode()
        assert db.get_local_file_status(game, item[2]) == expected


@pytest.mark.parametrize("operation", ["enable", "disable"])
def test_load_order_failure_rolls_back_batch_mutations(batch_manager_env, monkeypatch, operation):
    game, root, db, _, manager, _ = batch_manager_env
    item, _ = _staged(batch_manager_env, "First", {"asset.bin": b"asset"})
    if operation == "disable":
        manager.enable_mods_batch(game, [item])
    before = db.get_local_file_status(game, item[2])

    def fail_sync(*_args):
        raise PermissionError(errno.EACCES, "load order denied")

    monkeypatch.setattr(batch_mod_service, "sync_deployment_load_order", fail_sync)
    with pytest.raises(PermissionError):
        getattr(manager, f"{operation}_mods_batch")(game, [item])
    assert db.get_local_file_status(game, item[2]) == before
    assert (root / "asset.bin").exists() == (operation == "disable")


def test_failed_enable_discards_planned_deploy_order_tier(batch_manager_env, monkeypatch):
    game, root, db, plugin, manager, _ = batch_manager_env
    item, _ = _staged(batch_manager_env, "First", {"asset.pak": b"asset"})
    plugin.deploy_order = DeployOrderConfig(
        enabled=True, strategy="sequential", target_patterns=["*.pak"]
    )

    def fail_enable(*_args, **_kwargs):
        assert db.deploy_order.get_ordered_mods(game, "default")
        raise OSError(errno.ENOSPC, "deployment failed")

    monkeypatch.setattr(manager, "enable_mod", fail_enable)
    result = manager.enable_mods_batch(game, [item])
    assert not result.successful
    assert len(result.failed) == 1
    assert not db.deploy_order.get_ordered_mods(game, "default")
    assert not (root / "asset.pak").exists()


def test_duplicate_mod_variants_run_sequentially(batch_manager_env, monkeypatch):
    game, _, _, _, manager, _ = batch_manager_env
    first, _ = _staged(batch_manager_env, "First", {"asset.bin": b"asset"})
    second = (first[0], first[1], "other.zip")
    calls = []

    def enable(_game, _uid, _title, filename, **_kwargs):
        calls.append(filename)
        return []

    monkeypatch.setattr(manager, "enable_mod", enable)
    result = manager.enable_mods_batch(game, [first, second], batch_db_update=False, max_workers=2)
    assert not result.failed
    assert calls == [first[2], second[2]]
    assert result.successful == [first, second]


def test_legacy_layout_forms_a_barrier_between_disjoint_enables(batch_manager_env, monkeypatch):
    game, root, db, _, manager, _ = batch_manager_env
    first, _ = _staged(batch_manager_env, "First", {"first.bin": b"first"})
    legacy, legacy_dir = _staged(batch_manager_env, "Legacy", {"legacy.bin": b"legacy"})
    last, _ = _staged(batch_manager_env, "Last", {"last.bin": b"last"})
    (root / "legacy.bin").symlink_to(legacy_dir / "legacy.bin")
    db.update_local_file_status(game, legacy[2], ModStatus.ENABLED)
    original = manager.enable_mod
    calls = []

    def enable(game_name, uid, *args, **kwargs):
        calls.append(uid)
        return original(game_name, uid, *args, **kwargs)

    monkeypatch.setattr(manager, "enable_mod", enable)
    result = manager.enable_mods_batch(game, [first, legacy, last], max_workers=3)
    assert not result.failed
    assert calls == [first[0], legacy[0], last[0]]
    assert {item[0] for item in result.successful} == set(calls)
    assert (root / "legacy.bin").read_bytes() == b"legacy"


def test_multiple_variants_preserve_latest_status_and_all_replacements(batch_manager_env):
    import zipfile

    from dunamodmanager.core.config import config

    game, root, db, _, manager, add_mod = batch_manager_env
    initial, _ = add_mod("Variants", {"asset.bin": b"initial"})
    variants = []
    for version in ("second", "third"):
        filename = f"{version}.zip"
        archive = config.get_game_download_dir(game) / filename
        with zipfile.ZipFile(archive, "w") as writer:
            writer.writestr("asset.bin", version.encode())
        db.save_downloaded_archive(game, initial[0], version, filename, archive.stat().st_size, "")
        db.save_local_file(game, initial[0], filename, ModStatus.DOWNLOADED)
        variants.append((initial[0], initial[1], filename))
    result = manager.enable_mods_batch(game, variants, max_workers=2)
    assert not result.failed
    assert result.successful == variants
    assert (root / "asset.bin").read_bytes() == b"third"
    assert db.get_local_file_status(game, initial[2]) == ModStatus.DOWNLOADED
    assert db.get_local_file_status(game, variants[0][2]) == ModStatus.DOWNLOADED
    assert db.get_local_file_status(game, variants[1][2]) == ModStatus.ENABLED
    assert set(result.replaced[initial[0]]) == {initial[2], variants[0][2]}


@pytest.mark.parametrize("strategy", ["prefix_rename", "sequential_index"])
def test_disjoint_assigned_ordered_mods_enable_concurrently(
    batch_manager_env, monkeypatch, strategy
):
    game, root, db, plugin, manager, _ = batch_manager_env
    items = [
        _staged(batch_manager_env, name, {"asset.pak": name.encode()})[0]
        for name in ("First", "Second")
    ]
    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy=strategy,
        target_patterns=["*.pak"],
        prefix_format="{index:04d}_",
        sequence_format="asset_{index:04d}.pak",
    )
    orders = {item[0]: ("HEAD", 100 + index * 10) for index, item in enumerate(items)}
    both_running = threading.Barrier(2)
    original = manager.enable_mod

    def enable(*args, **kwargs):
        both_running.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(manager, "enable_mod", enable)
    result = manager.enable_mods_batch(
        game, items, max_workers=2, deploy_order_map=orders, sync_profile_states=False
    )
    assert not result.failed
    assert {item[0] for item in result.successful} == {item[0] for item in items}
    for index, item in enumerate(items):
        position = 100 + index * 10
        filename = (
            f"{position:04d}_asset.pak"
            if strategy == "prefix_rename"
            else f"asset_{position:04d}.pak"
        )
        assert (root / filename).read_bytes() == item[1].encode()
        assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED


@pytest.mark.parametrize("rule", ["first_wins", "last_wins"])
@pytest.mark.parametrize("priority", ["tier", "index"])
def test_colliding_mods_follow_deployment_priority_without_overwrite_rules(
    batch_manager_env, monkeypatch, rule, priority
):
    game, root, db, plugin, manager, _ = batch_manager_env
    lower, _ = _staged(batch_manager_env, "Lower", {"shared.bin": b"lower"})
    upper, _ = _staged(batch_manager_env, "Upper", {"shared.bin": b"upper"})
    plugin.deploy_order = DeployOrderConfig(
        enabled=True, strategy="prefix_rename", rule=rule, target_patterns=["*.pak"]
    )
    orders = {
        lower[0]: ("HEAD", 100) if priority == "tier" else ("BODY", 1010),
        upper[0]: ("TAIL", 9000) if priority == "tier" else ("BODY", 1020),
    }
    assert not db.overwrites.get_mod_overwrites(game, "default")
    expected = [upper, lower] if rule == "first_wins" else [lower, upper]
    calls = []
    original = manager.enable_mod

    def enable(game_name, uid, *args, **kwargs):
        calls.append(uid)
        return original(game_name, uid, *args, **kwargs)

    monkeypatch.setattr(manager, "enable_mod", enable)
    result = manager.enable_mods_batch(
        game,
        list(reversed(expected)),
        max_workers=2,
        deploy_order_map=orders,
        sync_profile_states=False,
    )
    assert not result.failed
    assert calls == [item[0] for item in expected]
    assert (root / "shared.bin").read_bytes() == expected[-1][1].lower().encode()


def test_overwrite_rule_takes_precedence_over_deployment_priority(batch_manager_env, monkeypatch):
    game, root, db, plugin, manager, _ = batch_manager_env
    lower, _ = _staged(batch_manager_env, "Lower", {"shared.bin": b"lower"})
    upper, _ = _staged(batch_manager_env, "Upper", {"shared.bin": b"upper"})
    plugin.deploy_order = DeployOrderConfig(
        enabled=True, strategy="prefix_rename", target_patterns=["*.pak"]
    )
    db.overwrites.set_mod_overwrite(game, "default", lower[0], upper[0])
    orders = {lower[0]: ("HEAD", 100), upper[0]: ("TAIL", 9000)}
    calls = []
    original = manager.enable_mod

    def enable(game_name, uid, *args, **kwargs):
        calls.append(uid)
        return original(game_name, uid, *args, **kwargs)

    monkeypatch.setattr(manager, "enable_mod", enable)
    result = manager.enable_mods_batch(
        game, [lower, upper], deploy_order_map=orders, sync_profile_states=False
    )
    assert not result.failed
    assert calls == [upper[0], lower[0]]
    assert (root / "shared.bin").read_bytes() == b"lower"


def test_sequential_stem_overlap_serializes_and_rolls_back_failed_provider(
    batch_manager_env, monkeypatch
):
    game, root, _, plugin, manager, _ = batch_manager_env
    first, first_dir = _staged(
        batch_manager_env, "First", {"alpha.pak": b"alpha", "zeta.pak": b"zeta"}
    )
    second, second_dir = _staged(batch_manager_env, "Second", {"other.pak": b"other"})
    plugin.deploy_order = DeployOrderConfig(
        enabled=True,
        strategy="sequential_index",
        target_patterns=["*.pak"],
        sequence_format="asset_{index:04d}.pak",
    )
    original = mod_service.staging_enable_mod
    calls = []

    def fail_second(directory, *args, **kwargs):
        calls.append(directory)
        original(directory, *args, **kwargs)
        if directory == second_dir:
            raise OSError(errno.ENOSPC, "deployment full")

    monkeypatch.setattr(mod_service, "staging_enable_mod", fail_second)
    result = manager.enable_mods_batch(
        game,
        [second, first],
        max_workers=2,
        deploy_order_map={first[0]: ("BODY", 100), second[0]: ("BODY", 101)},
        sync_profile_states=False,
    )
    assert result.successful == [first]
    assert [item for item, _ in result.failed] == [second]
    assert calls == [first_dir, second_dir]
    assert (root / "asset_0100.pak").read_bytes() == b"alpha"
    assert (root / "asset_0101.pak").read_bytes() == b"zeta"


def test_disabling_disjoint_files_keeps_surviving_providers_manifest(
    batch_manager_env, monkeypatch
):
    from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
    from dunamodmanager.core.plugins.strategies import HardlinkStrategy

    game, root, db, plugin, manager, add_mod = batch_manager_env
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy="hardlink", fallback="copy")]
    lower, lower_dir = add_mod("Lower", {"one.bin": b"one", "two.bin": b"two"})
    first, _ = add_mod("First", {"one.bin": b"first"})
    second, _ = add_mod("Second", {"two.bin": b"second"})

    def link_limit(*args, **kwargs):
        raise OSError(errno.EMLINK, "link count exhausted")

    disable = manager.mod_service._disable_mod_locked

    def fail_after_fallback(game_name, uid, *args, **kwargs):
        directory = disable(game_name, uid, *args, **kwargs)
        if uid == second[0]:
            raise OSError(errno.ENOSPC, "status write failed")
        return directory

    monkeypatch.setattr(HardlinkStrategy, "deploy", link_limit)
    monkeypatch.setattr(manager.mod_service, "_disable_mod_locked", fail_after_fallback)
    result = manager.disable_mods_batch(game, [first, second], max_workers=2)
    assert result.successful == [first]
    assert [item for item, _ in result.failed] == [second]
    manifest = DeploymentManifest.load(lower_dir / ".dmm_manifest.json")
    assert manifest is not None
    assert {r.rel_path: r.strategy for r in manifest.deployed_files} == {
        "one.bin": "copy",
        "two.bin": "hardlink",
    }
    assert (root / "one.bin").read_bytes() == b"one"
    assert (root / "two.bin").read_bytes() == b"second"
    assert db.get_local_file_status(game, lower[2]) == ModStatus.ENABLED


def test_batch_enable_and_disable_defer_unneeded_table_snapshots(batch_manager_env, monkeypatch):
    from dunamodmanager.core.services.mod_service import _LifecycleSnapshot

    game, root, db, _, manager, _ = batch_manager_env
    items = [
        _staged(batch_manager_env, name, {f"{name}.bin": name.encode()})[0]
        for name in ("First", "Second", "Third")
    ]
    snapshotted: list[tuple[str, ...]] = []
    original_ensure = _LifecycleSnapshot.ensure_tables

    def record_snapshot(self, tables):
        if tables:
            snapshotted.append(tuple(tables))
        return original_ensure(self, tables)

    monkeypatch.setattr(_LifecycleSnapshot, "ensure_tables", record_snapshot)

    enable_res = manager.enable_mods_batch(game, items, max_workers=2)
    assert not enable_res.failed
    assert len(enable_res.successful) == 3
    assert snapshotted == []
    for item in items:
        assert (root / f"{item[1]}.bin").is_symlink()
        assert db.get_local_file_status(game, item[2]) == ModStatus.ENABLED

    disable_res = manager.disable_mods_batch(game, items, max_workers=2)
    assert not disable_res.failed
    assert len(disable_res.successful) == 3
    assert snapshotted == []
    for item in items:
        assert not (root / f"{item[1]}.bin").exists()
        assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED


def test_batch_enable_rolls_back_conditional_deploy_order_on_batch_status_failure(
    batch_manager_env, monkeypatch
):
    game, root, db, plugin, manager, _ = batch_manager_env
    item, _ = _staged(batch_manager_env, "Ordered", {"asset.pak": b"asset"})
    plugin.deploy_order = DeployOrderConfig(
        enabled=True, strategy="sequential", target_patterns=["*.pak"]
    )
    assert not db.deploy_order.get_ordered_mods(game, "default")

    original = db.update_local_files_status_batch

    def fail_status(*args, **kwargs):
        assert db.deploy_order.get_ordered_mods(game, "default")
        original(*args, **kwargs)
        raise OSError(errno.ENOSPC, "status write failed")

    monkeypatch.setattr(db, "update_local_files_status_batch", fail_status)
    with pytest.raises(OSError, match="status write failed"):
        manager.enable_mods_batch(game, [item])
    assert not db.deploy_order.get_ordered_mods(game, "default")
    assert db.get_local_file_status(game, item[2]) == ModStatus.DISABLED
    assert not (root / "asset.pak").exists()


def test_batch_enable_rolls_back_auto_recipe_on_batch_status_failure(
    batch_manager_env, monkeypatch
):
    from dunamodmanager.core.models.recipe import RecipeType, StagingRecipe

    game, root, db, _, manager, add_mod = batch_manager_env
    item, _ = add_mod("AutoRecipe", {"wrapper/asset.bin": b"wrapped"}, enabled=False)

    class _FakeTransformService:
        def evaluate_transforms(self, staging_dir, plugin, mod_uid, title, file_name=None):
            return StagingRecipe(
                game_id=game,
                mod_uid=mod_uid,
                profile_id="default",
                recipe_type=RecipeType.FOLDER_MAP,
                root_subfolder="wrapper",
                source_archive_name=file_name,
            )

    monkeypatch.setattr(manager, "archive_transform_service", _FakeTransformService())
    original = db.update_local_files_status_batch

    def fail_status(*args, **kwargs):
        assert db.get_staging_recipe(game, item[0], profile_id="default") is not None
        original(*args, **kwargs)
        raise OSError(errno.ENOSPC, "status write failed")

    monkeypatch.setattr(db, "update_local_files_status_batch", fail_status)
    with pytest.raises(OSError, match="status write failed"):
        manager.enable_mods_batch(game, [item])
    assert db.get_staging_recipe(game, item[0], profile_id="default") is None
    assert db.get_local_file_status(game, item[2]) == ModStatus.DOWNLOADED
    assert not (root / "asset.bin").exists()
