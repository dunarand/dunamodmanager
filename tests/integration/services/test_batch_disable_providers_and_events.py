"""Behavioral tests for batch disable provider retirement, partial-failure rollback,
coalesced status events, and deduplicated staging tool discovery.
"""

from __future__ import annotations

import errno
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import ModStatusChanged, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import HardlinkStrategy, SymlinkStrategy
from dunamodmanager.core.staging import get_mod_staging_dir


@pytest.fixture
def batch_manager_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    """Isolated ModManager environment with real SQLite DB, staging, and downloads."""
    game = "test_game"
    root = tmp_path / "game"
    root.mkdir()
    staging_root = tmp_path / "staging" / game
    staging_root.mkdir(parents=True)
    downloads_root = tmp_path / "downloads" / game
    downloads_root.mkdir(parents=True)

    plugin = BaseGamePlugin(
        game_id=game,
        domain_name=game,
        display_name="Test Game",
        deployment_root=root,
        deployment_rules=[DeploymentRule(pattern="**", strategy="symlink")],
    )
    monkeypatch.setattr(plugin_registry, "find_plugin", lambda _name: plugin)
    monkeypatch.setattr(plugin_registry, "get_plugin", lambda _name: plugin)
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g: downloads_root)

    db = DatabaseManager(tmp_path / "batch_providers.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile(game)
    db.profiles.set_active_profile(game, "default")
    mgr = ModManager(db=db)
    request.addfinalizer(mgr.post_download_scheduler.shutdown)
    request.addfinalizer(mgr.close)
    seq = 0

    def add_mod(
        name: str,
        files: dict[str, bytes],
        *,
        enabled: bool = True,
    ) -> tuple[tuple[str, str, str], Path]:
        nonlocal seq
        seq += 1
        uid = db.identities.get_or_create(
            ProviderModReference(game, ModSourceType.NEXUS, str(seq))
        ).mod_uid
        fname = f"{name.lower()}.zip"
        zpath = downloads_root / fname
        with zipfile.ZipFile(zpath, "w") as zf:
            for rel, content in files.items():
                zf.writestr(rel, content)
        db.save_mod_metadata(game, uid, {"name": name, "version": "1.0"})
        db.save_downloaded_archive(game, uid, str(seq), fname, zpath.stat().st_size, "")
        db.save_local_file(game, uid, fname, ModStatus.DOWNLOADED)
        if enabled:
            mgr.enable_mod(game, uid, name, fname)
        mod_dir = get_mod_staging_dir(game, uid, name, file_name=fname)
        return (uid, name, fname), mod_dir

    return game, root, db, plugin, mgr, add_mod


@pytest.mark.parametrize("strategy", ["symlink", "hardlink", "copy"])
def test_batch_disable_retires_colliding_providers_without_resurrection(
    batch_manager_env, strategy: str
) -> None:
    """Disabling all colliding mods in a batch removes the shared file completely
    rather than resurrecting an earlier-disabled provider from a stale cache.
    """
    game, root, db, plugin, mgr, add_mod = batch_manager_env
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy=strategy)]

    lower, _ = add_mod("Lower", {"shared.bin": b"LOWER_BYTES"})
    upper, _ = add_mod("Upper", {"shared.bin": b"UPPER_BYTES"})
    db.overwrites.set_mod_overwrite(game, "default", upper[0], lower[0])

    assert (root / "shared.bin").read_bytes() == b"UPPER_BYTES"

    res = mgr.disable_mods_batch(game, [upper, lower])
    assert not res.failed
    assert len(res.successful) == 2
    assert not (root / "shared.bin").exists()
    assert not (root / "shared.bin").is_symlink()


def test_batch_disable_partial_subset_restores_surviving_lower_provider(batch_manager_env) -> None:
    """Disabling Upper and Middle in a batch restores Lower as the active provider."""
    game, root, db, _, mgr, add_mod = batch_manager_env

    lower, lower_dir = add_mod("Lower", {"shared.bin": b"LOWER_SURVIVOR"})
    middle, _ = add_mod("Middle", {"shared.bin": b"MIDDLE_DISABLED"})
    upper, _ = add_mod("Upper", {"shared.bin": b"UPPER_DISABLED"})
    db.overwrites.set_mod_overwrite(game, "default", upper[0], middle[0])
    db.overwrites.set_mod_overwrite(game, "default", middle[0], lower[0])

    res = mgr.disable_mods_batch(game, [upper, middle])
    assert not res.failed
    assert len(res.successful) == 2
    assert (root / "shared.bin").read_bytes() == b"LOWER_SURVIVOR"
    assert (root / "shared.bin").resolve() == lower_dir / "shared.bin"


def test_batch_disable_partial_failure_keeps_failed_provider_and_keeps_retired_excluded(
    batch_manager_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When one colliding mod fails to disable and clears the conflict cache,
    its rolled-back files remain active while already-disabled mods stay retired.
    """
    game, root, db, _, mgr, add_mod = batch_manager_env

    mod_a, mod_a_dir = add_mod("ModA", {"shared.bin": b"MOD_A"})
    mod_fail, mod_fail_dir = add_mod("ModFail", {"shared.bin": b"MOD_FAIL"})
    mod_b, _ = add_mod("ModB", {"shared.bin": b"MOD_B"})

    orig_unlink = Path.unlink
    denied_once = False

    def deny_fail_manifest(self_path: Path, missing_ok: bool = False) -> None:
        nonlocal denied_once
        if self_path == mod_fail_dir / ".dmm_manifest.json" and not denied_once:
            denied_once = True
            raise PermissionError(errno.EACCES, "cannot remove manifest")
        orig_unlink(self_path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", deny_fail_manifest)

    res = mgr.disable_mods_batch(game, [mod_a, mod_fail, mod_b])
    assert len(res.successful) == 2
    assert len(res.failed) == 1
    assert res.failed[0][0] == mod_fail
    assert isinstance(res.failed[0][1], PermissionError)

    # ModFail rolled back and remains the active provider for shared.bin; ModA was not resurrected.
    assert (root / "shared.bin").read_bytes() == b"MOD_FAIL"
    assert (root / "shared.bin").resolve() == mod_fail_dir / "shared.bin"
    assert (mod_fail_dir / ".dmm_manifest.json").exists()
    assert not (mod_a_dir / ".dmm_manifest.json").exists()
    assert db.get_local_file_status(game, mod_fail[2]) == ModStatus.ENABLED
    assert db.get_local_file_status(game, mod_a[2]) == ModStatus.DISABLED
    assert db.get_local_file_status(game, mod_b[2]) == ModStatus.DISABLED


def test_batch_enable_and_disable_coalesce_mod_status_changed_after_db_commit(
    batch_manager_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """enable_mods_batch and disable_mods_batch each emit one coalesced ModStatusChanged
    after DB updates commit, including on partial failure, and zero events when all fail.
    """
    game, _, db, _, mgr, add_mod = batch_manager_env

    items = [
        add_mod(f"Mod_{i}", {f"f_{i}.bin": f"data_{i}".encode()}, enabled=False)[0]
        for i in range(4)
    ]
    mgr.stage_mods_batch(game, items)

    observed: list[tuple[ModStatusChanged, list[str]]] = []

    def on_status(evt: ModStatusChanged) -> None:
        statuses = [str(db.get_local_file_status(game, item[2])) for item in items]
        observed.append((evt, statuses))

    unsub = event_bus.subscribe(ModStatusChanged, on_status)
    try:
        # 1. Batch enable of 4 mods emits 1 event after all 4 DB rows are ENABLED
        res_en = mgr.enable_mods_batch(game, items)
        assert not res_en.failed and len(res_en.successful) == 4
        assert len(observed) == 1
        assert observed[0][0].game_id == game
        assert observed[0][0].new_status == ModStatus.ENABLED
        assert observed[0][1] == [ModStatus.ENABLED] * 4

        observed.clear()

        # 2. Batch disable of 4 mods emits 1 event after all 4 DB rows are DISABLED
        res_dis = mgr.disable_mods_batch(game, items)
        assert not res_dis.failed and len(res_dis.successful) == 4
        assert len(observed) == 1
        assert observed[0][0].game_id == game
        assert observed[0][0].new_status == ModStatus.DISABLED
        assert observed[0][1] == [ModStatus.DISABLED] * 4

        observed.clear()

        # 3. Partial failure during batch enable emits 1 coalesced event for committed successes
        orig_deploy = SymlinkStrategy.deploy

        def fail_one(self, source: Path, *args, **kwargs):
            if source.name == "f_3.bin":
                raise OSError(errno.EACCES, "denied")
            return orig_deploy(self, source, *args, **kwargs)

        with monkeypatch.context() as mp:
            mp.setattr(SymlinkStrategy, "deploy", fail_one)
            res_partial = mgr.enable_mods_batch(game, items)
        assert len(res_partial.successful) == 3
        assert len(res_partial.failed) == 1
        assert len(observed) == 1
        assert observed[0][0].new_status == ModStatus.ENABLED
        assert observed[0][1].count(ModStatus.ENABLED) == 3

        observed.clear()

        # 4. Complete failure emits 0 status events
        with monkeypatch.context() as mp:
            mp.setattr(
                SymlinkStrategy,
                "deploy",
                lambda *a, **kw: (_ for _ in ()).throw(OSError(errno.ENOSPC, "full")),
            )
            res_none = mgr.enable_mods_batch(game, [items[3]])
        assert not res_none.successful and len(res_none.failed) == 1
        assert observed == []
    finally:
        unsub()


def test_stage_mod_deduplicates_candidate_tool_discovery(batch_manager_env) -> None:
    """stage_mod invokes discover_candidate_tools_for_mod once per mod (plain and manual recipe)."""
    game, _, db, _, mgr, add_mod = batch_manager_env

    plain_item, _ = add_mod("PlainMod", {"data/a.bin": b"plain"}, enabled=False)
    recipe_item, _ = add_mod("WrappedMod", {"wrapper/data/b.bin": b"wrapped"}, enabled=False)
    db.save_staging_recipe(
        StagingRecipe(
            game_id=game,
            mod_uid=recipe_item[0],
            source_archive_name=recipe_item[2],
            root_subfolder="wrapper",
        )
    )

    orig_discover = mgr.discover_candidate_tools_for_mod
    with patch.object(
        mgr, "discover_candidate_tools_for_mod", side_effect=orig_discover
    ) as spy_discover:
        mgr.stage_mod(game, *plain_item)
        assert spy_discover.call_count == 1
        spy_discover.reset_mock()

        mgr.stage_mod(game, *recipe_item)
        assert spy_discover.call_count == 1


def test_hardlink_disable_with_fallback_rollback_avoids_copy2_duplication(
    batch_manager_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disabling a hardlinked mod with fallback enabled uses O(1) hardlink backups
    and rolls back cleanly on fallback failure without copying payload bytes.
    """
    game, root, db, plugin, mgr, add_mod = batch_manager_env
    plugin.deployment_rules = [DeploymentRule(pattern="**", strategy="hardlink")]

    lower, lower_dir = add_mod("LowerHL", {"shared.bin": b"LOWER_HL"})
    upper, upper_dir = add_mod("UpperHL", {"shared.bin": b"UPPER_HL"})
    db.overwrites.set_mod_overwrite(game, "default", upper[0], lower[0])

    orig_deploy = HardlinkStrategy.deploy

    def fail_lower_fallback(self, source: Path, *args, **kwargs):
        if source == lower_dir / "shared.bin":
            raise OSError(errno.ENOSPC, "fallback failed")
        return orig_deploy(self, source, *args, **kwargs)

    with (
        patch("dunamodmanager.core.staging.shutil.copy2", side_effect=AssertionError("no copy2")),
        monkeypatch.context() as mp,
    ):
        mp.setattr(HardlinkStrategy, "deploy", fail_lower_fallback)
        with pytest.raises(OSError, match="fallback failed"):
            mgr.disable_mod(game, *upper)

    assert (root / "shared.bin").read_bytes() == b"UPPER_HL"
    assert (root / "shared.bin").samefile(upper_dir / "shared.bin")
    assert (upper_dir / ".dmm_manifest.json").exists()
    assert not list(root.glob(".dmm_rollback_*"))


def test_enable_mods_batch_concurrent_rollback_of_shared_parent_does_not_break_sibling(
    batch_manager_env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one concurrent enable worker rolls back a newly created shared parent directory,
    a sibling worker targeting the same directory still succeeds cleanly.
    """
    import threading

    from dunamodmanager.core import staging as staging_mod

    game, root, _db, _plugin, mgr, add_mod = batch_manager_env

    mod_a, _ = add_mod(
        "ModAlpha",
        {"shared_sub/a_first.bin": b"A1", "shared_sub/a_fail.bin": b"A2"},
        enabled=False,
    )
    mod_b, _ = add_mod(
        "ModBeta",
        {"shared_sub/b_ok.bin": b"B1"},
        enabled=False,
    )
    mgr.stage_mod(game, *mod_a)
    mgr.stage_mod(game, *mod_b)

    a_deployed_first = threading.Event()
    b_passed_preserve = threading.Event()
    a_rolled_back = threading.Event()

    orig_preserve = staging_mod.preserve_deployment_path
    orig_deploy = SymlinkStrategy.deploy
    orig_rmdir = Path.rmdir

    def coordinated_preserve(path: Path, *args, **kwargs):
        if path.name == "b_ok.bin":
            assert a_deployed_first.wait(timeout=5.0), "ModAlpha did not deploy first file"
            result = orig_preserve(path, *args, **kwargs)
            b_passed_preserve.set()
            assert a_rolled_back.wait(timeout=5.0), "ModAlpha did not finish rolling back"
            return result
        return orig_preserve(path, *args, **kwargs)

    alpha_count = 0

    def coordinated_deploy(self, source: Path, destination: Path, *args, **kwargs):
        nonlocal alpha_count
        if destination.name.startswith("a_"):
            alpha_count += 1
            if alpha_count == 2:
                a_deployed_first.set()
                assert b_passed_preserve.wait(timeout=5.0), "ModBeta did not reach preserve"
                raise OSError("simulated ModAlpha failure")
        return orig_deploy(self, source, destination, *args, **kwargs)

    def coordinated_rmdir(self: Path) -> None:
        orig_rmdir(self)
        if self.name == "shared_sub":
            a_rolled_back.set()

    with monkeypatch.context() as mp:
        mp.setattr(staging_mod, "preserve_deployment_path", coordinated_preserve)
        mp.setattr(SymlinkStrategy, "deploy", coordinated_deploy)
        mp.setattr(Path, "rmdir", coordinated_rmdir)
        result = mgr.enable_mods_batch(game, [mod_a, mod_b], max_workers=2)

    assert len(result.successful) == 1
    assert result.successful[0] == mod_b
    assert len(result.failed) == 1
    assert (root / "shared_sub" / "b_ok.bin").read_bytes() == b"B1"
    assert not list((root / "shared_sub").glob("a_*.bin"))
