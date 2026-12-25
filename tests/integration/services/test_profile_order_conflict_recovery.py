"""Integration tests for profile switching, conflict resolution, and relink recovery."""

from __future__ import annotations

import errno
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import DeployOrderUpdated, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models import ModStatus
from dunamodmanager.core.models.enums import DeployOrderTier
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule, DeployOrderConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services import relink_transaction
from dunamodmanager.core.services.conflict_service import CollisionType
from dunamodmanager.core.services.relink_transaction import (
    RELINK_PENDING_DB_PREFIX,
    RELINK_TXN_PREFIX,
    InterruptedRecoveryError,
)
from dunamodmanager.core.staging import get_mod_staging_dir, stage_mod
from tests.unit.identity_support import seed_identity


class _SimulatedTermination(BaseException):
    """Simulates abrupt process termination without invoking normal except Exception rollback."""


def _make_game_plugin(
    game_dir: Path,
    *,
    strategy: str = "copy",
    deploy_order_enabled: bool = True,
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],
        deploy_order=DeployOrderConfig(
            enabled=deploy_order_enabled,
            strategy="prefix_rename",
            rule="last_wins",
            target_patterns=["archive/pc/mod/*.archive"],
            prefix_format="{index:04d}_",
            step_size=10,
        ),
    )


def _setup_manager_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    *,
    strategy: str = "copy",
    deploy_order_enabled: bool = True,
) -> dict[str, Any]:
    game_dir = tmp_path / "game_dir"
    data_dir = tmp_path / "data"
    downloads_root = data_dir / "downloads"
    staging_root = data_dir / "staging"
    for p in (game_dir, downloads_root / "test_game", staging_root / "test_game"):
        p.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "data_dir", data_dir)
    monkeypatch.setattr(config, "downloads_dir", downloads_root)
    monkeypatch.setattr(config, "db_path", data_dir / "dmm.sqlite")
    monkeypatch.setattr(
        config,
        "get_game_staging_dir",
        lambda game_id, create=True: staging_root / str(game_id),
    )
    monkeypatch.setattr(
        config,
        "get_game_download_dir",
        lambda game_id, create=True: downloads_root / str(game_id),
    )

    plugin = _make_game_plugin(
        game_dir, strategy=strategy, deploy_order_enabled=deploy_order_enabled
    )
    prev_plugin = plugin_registry._plugins.get("test_game")
    plugin_registry.register(plugin)

    def _restore_plugin() -> None:
        if prev_plugin is None:
            plugin_registry._plugins.pop("test_game", None)
        else:
            plugin_registry._plugins["test_game"] = prev_plugin

    request.addfinalizer(_restore_plugin)

    db = DatabaseManager(data_dir / "dmm.sqlite")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_game")

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    return {
        "db": db,
        "manager": manager,
        "plugin": plugin,
        "game_dir": game_dir,
        "data_dir": data_dir,
        "downloads_dir": downloads_root / "test_game",
        "staging_dir": staging_root / "test_game",
    }


def _create_recipe_archive(downloads_dir: Path, file_name: str) -> Path:
    archive_path = downloads_dir / file_name
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("recipe_a/shared.ini", "value=from_a\n")
        zf.writestr("recipe_a/a.dat", "alpha-only")
        zf.writestr("recipe_b/shared.ini", "value=from_b\n")
        zf.writestr("recipe_b/b.dat", "beta-only")
    return archive_path


def _seed_two_profile_recipe_mod(env: dict[str, Any]) -> tuple[str, str, str, Path]:
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    file_name = "dual_recipe.zip"
    _create_recipe_archive(env["downloads_dir"], file_name)

    mod_uid = "11111111-1111-4111-8111-111111111111"
    seed_identity(db, mod_uid, "test_game")
    title = "Dual Recipe Mod"
    db.save_mod_metadata("test_game", mod_uid, {"name": title})
    db.save_local_file("test_game", mod_uid, file_name, status=ModStatus.DOWNLOADED)

    manager.create_profile("test_game", "prof_b", "Profile B")
    db.recipes.save_recipe(
        StagingRecipe("test_game", mod_uid, profile_id="default", root_subfolder="recipe_a")
    )
    db.recipes.save_recipe(
        StagingRecipe("test_game", mod_uid, profile_id="prof_b", root_subfolder="recipe_b")
    )
    db.profiles.save_profile_state(
        "test_game",
        "default",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )
    db.profiles.save_profile_state(
        "test_game",
        "prof_b",
        [{"mod_uid": mod_uid, "file_name": file_name, "status": ModStatus.ENABLED}],
    )

    manager.stage_mod("test_game", mod_uid, title, file_name, profile_id="default")
    manager.enable_mod("test_game", mod_uid, title, file_name, profile_id="default")
    s_dir = get_mod_staging_dir("test_game", mod_uid, title, file_name=file_name)
    return mod_uid, title, file_name, s_dir


def _setup_restart_swap_fixture(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    plugin: BaseGamePlugin = env["plugin"]
    game_dir: Path = env["game_dir"]
    staging_root: Path = env["staging_dir"]

    uid_a = "22222222-2222-4222-8222-222222222201"
    uid_b = "22222222-2222-4222-8222-222222222202"
    seed_identity(db, uid_a, "test_game")
    seed_identity(db, uid_b, "test_game")

    mod_a = staging_root / f"Alpha_{uid_a}"
    (mod_a / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_a / "archive" / "pc" / "mod" / "shared.archive").write_text(
        "ALPHA_BYTES", encoding="utf-8"
    )
    (mod_a / ".dmm_staged").write_text("alpha.zip", encoding="utf-8")

    mod_b = staging_root / f"Beta_{uid_b}"
    (mod_b / "archive" / "pc" / "mod").mkdir(parents=True)
    (mod_b / "archive" / "pc" / "mod" / "shared.archive").write_text("BETA_BYTES", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("beta.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "alpha.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "beta.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "Alpha"})
    db.save_mod_metadata("test_game", uid_b, {"name": "Beta"})
    db.deploy_order.set_batch_mod_orders(
        "test_game",
        "default",
        [
            (uid_a, DeployOrderTier.HEAD, 1, 100),
            (uid_b, DeployOrderTier.HEAD, 2, 200),
        ],
    )
    stage_mod(
        mod_a,
        game_dir,
        plugin=plugin,
        order_index=100,
        tier=DeployOrderTier.HEAD,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )
    stage_mod(
        mod_b,
        game_dir,
        plugin=plugin,
        order_index=200,
        tier=DeployOrderTier.HEAD,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )

    orig_save = DeploymentManifest.save
    saves = 0

    def interrupt_after_first_manifest_save(self_m: DeploymentManifest, m_path: Path) -> None:
        nonlocal saves
        saves += 1
        orig_save(self_m, m_path)
        if saves == 1:
            raise _SimulatedTermination("interrupted mid swap")

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentManifest, "save", interrupt_after_first_manifest_save)
        with pytest.raises(_SimulatedTermination):
            manager.deploy_order_service.apply_deploy_orders(
                "test_game",
                [
                    (uid_b, DeployOrderTier.HEAD, 1, 100),
                    (uid_a, DeployOrderTier.HEAD, 2, 200),
                ],
                profile_id="default",
            )

    out_dir = game_dir / "archive" / "pc" / "mod"
    journals = sorted(
        list(mod_a.glob(f"{RELINK_TXN_PREFIX}*.json"))
        + list(mod_b.glob(f"{RELINK_TXN_PREFIX}*.json"))
    )
    assert len(journals) == 1
    return {
        "uid_a": uid_a,
        "uid_b": uid_b,
        "mod_a": mod_a,
        "mod_b": mod_b,
        "out_dir": out_dir,
        "p_0100": out_dir / "0100_shared.archive",
        "p_0200": out_dir / "0200_shared.archive",
        "journal": journals[0],
    }


def _order_rows(db: DatabaseManager) -> list[tuple[str, int]]:
    return [
        (str(r["mod_uid"]), int(r["order_index"]))
        for r in db.deploy_order.get_ordered_mods("test_game", "default")
    ]


# ---------------------------------------------------------------------------
# 1. Profile activation staged-edit preservation and outgoing recipe cleanup
# ---------------------------------------------------------------------------


def test_profile_activation_failure_preserves_staged_edits_and_cleans_target_recipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, deploy_order_enabled=False)
    manager: ModManager = env["manager"]
    game_dir: Path = env["game_dir"]
    mod_uid, title, file_name, s_dir = _seed_two_profile_recipe_mod(env)

    (s_dir / "shared.ini").write_text("value=user_edit_a\n", encoding="utf-8")
    (s_dir / "user.ini").write_text("extra=1\n", encoding="utf-8")
    manager.disable_mod("test_game", mod_uid, title, file_name, profile_id="default")
    manager.enable_mod("test_game", mod_uid, title, file_name, profile_id="default")

    def fail_set_active(_game_id: str, _profile_id: str) -> None:
        raise RuntimeError("injected final activation failure")

    monkeypatch.setattr(env["db"].profiles, "set_active_profile", fail_set_active)
    with pytest.raises(RuntimeError, match="Rollback completed"):
        manager.activate_profile("test_game", "prof_b", apply_loadout=True)

    assert manager.get_active_profile("test_game")["profile_id"] == "default"
    assert (s_dir / "shared.ini").read_text(encoding="utf-8") == "value=user_edit_a\n"
    assert (s_dir / "user.ini").read_text(encoding="utf-8") == "extra=1\n"
    assert (game_dir / "shared.ini").read_text(encoding="utf-8") == "value=user_edit_a\n"
    assert (game_dir / "a.dat").read_text(encoding="utf-8") == "alpha-only"
    assert (game_dir / "user.ini").read_text(encoding="utf-8") == "extra=1\n"
    assert not (game_dir / "b.dat").exists()

    manifest = DeploymentManifest.load(s_dir / ".dmm_manifest.json")
    assert manifest is not None
    assert {r.rel_path for r in manifest.deployed_files} == {"shared.ini", "a.dat", "user.ini"}

    manager.disable_mod("test_game", mod_uid, title, file_name, profile_id="default")
    assert not (game_dir / "shared.ini").exists()
    assert not (game_dir / "a.dat").exists()
    assert not (game_dir / "user.ini").exists()
    assert not (game_dir / "b.dat").exists()


def test_profile_activation_enable_failure_restores_staged_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, deploy_order_enabled=False)
    manager: ModManager = env["manager"]
    game_dir: Path = env["game_dir"]
    mod_uid, title, file_name, s_dir = _seed_two_profile_recipe_mod(env)

    (s_dir / "shared.ini").write_text("value=edited_before_enable_fail\n", encoding="utf-8")
    (s_dir / "user.ini").write_text("keep=yes\n", encoding="utf-8")
    orig_enable_batch = manager.enable_mods_batch
    failed_once = False

    def fail_target_enable(*args: Any, **kwargs: Any):
        nonlocal failed_once
        if not failed_once and kwargs.get("profile_id") == "prof_b":
            failed_once = True
            raise RuntimeError("injected enable failure")
        return orig_enable_batch(*args, **kwargs)

    monkeypatch.setattr(manager, "enable_mods_batch", fail_target_enable)
    with pytest.raises(RuntimeError, match="Rollback completed"):
        manager.activate_profile("test_game", "prof_b", apply_loadout=True)

    assert manager.get_active_profile("test_game")["profile_id"] == "default"
    assert (s_dir / "shared.ini").read_text(encoding="utf-8") == "value=edited_before_enable_fail\n"
    assert (s_dir / "user.ini").read_text(encoding="utf-8") == "keep=yes\n"
    assert (game_dir / "a.dat").read_text(encoding="utf-8") == "alpha-only"
    assert not (game_dir / "b.dat").exists()


def test_profile_switch_roundtrip_preserves_profile_edits_and_removes_stale_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, deploy_order_enabled=False)
    manager: ModManager = env["manager"]
    game_dir: Path = env["game_dir"]
    mod_uid, title, file_name, s_dir = _seed_two_profile_recipe_mod(env)

    (s_dir / "shared.ini").write_text("value=custom_a\n", encoding="utf-8")
    (s_dir / "user.ini").write_text("owner=a\n", encoding="utf-8")

    # Switch A -> B: a.dat and user.ini must not linger in game dir
    manager.activate_profile("test_game", "prof_b", apply_loadout=True)
    assert manager.get_active_profile("test_game")["profile_id"] == "prof_b"
    assert (game_dir / "shared.ini").read_text(encoding="utf-8") == "value=from_b\n"
    assert (game_dir / "b.dat").read_text(encoding="utf-8") == "beta-only"
    assert not (game_dir / "a.dat").exists()
    assert not (game_dir / "user.ini").exists()

    # Edit B's staged file and switch B -> A: A's edits return cleanly
    (s_dir / "shared.ini").write_text("value=custom_b\n", encoding="utf-8")
    manager.activate_profile("test_game", "default", apply_loadout=True)
    assert manager.get_active_profile("test_game")["profile_id"] == "default"
    assert (s_dir / "shared.ini").read_text(encoding="utf-8") == "value=custom_a\n"
    assert (s_dir / "user.ini").read_text(encoding="utf-8") == "owner=a\n"
    assert (game_dir / "shared.ini").read_text(encoding="utf-8") == "value=custom_a\n"
    assert (game_dir / "a.dat").read_text(encoding="utf-8") == "alpha-only"
    assert not (game_dir / "b.dat").exists()

    # Disabling removes every managed file
    manager.disable_mod("test_game", mod_uid, title, file_name, profile_id="default")
    assert not (game_dir / "shared.ini").exists()
    assert not (game_dir / "a.dat").exists()
    assert not (game_dir / "user.ini").exists()
    assert not (game_dir / "b.dat").exists()


# ---------------------------------------------------------------------------
# 2. Profile-switch physical conflict winner reconciliation
# ---------------------------------------------------------------------------


def _seed_conflict_rule_profiles(env: dict[str, Any]) -> dict[str, Any]:
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    plugin: BaseGamePlugin = env["plugin"]
    game_dir: Path = env["game_dir"]
    staging_root: Path = env["staging_dir"]

    uid_a = "33333333-3333-4333-8333-333333333301"
    uid_b = "33333333-3333-4333-8333-333333333302"
    seed_identity(db, uid_a, "test_game")
    seed_identity(db, uid_b, "test_game")
    mod_a = staging_root / f"ModA_{uid_a}"
    mod_b = staging_root / f"ModB_{uid_b}"
    for m_dir, content, zname, title in (
        (mod_a, "WINNER_A", "mod_a.zip", "ModA"),
        (mod_b, "WINNER_B", "mod_b.zip", "ModB"),
    ):
        with zipfile.ZipFile(env["downloads_dir"] / zname, "w") as zf:
            zf.writestr("scripts/shared.lua", content)
        (m_dir / "scripts").mkdir(parents=True)
        (m_dir / "scripts" / "shared.lua").write_text(content, encoding="utf-8")
        (m_dir / ".dmm_staged").write_text(zname, encoding="utf-8")
        uid = uid_a if m_dir == mod_a else uid_b
        db.save_mod_metadata("test_game", uid, {"name": title})
        db.save_local_file("test_game", uid, zname, status=ModStatus.ENABLED)

    manager.create_profile("test_game", "prof_a_wins", "A Wins")
    for pid in ("default", "prof_a_wins"):
        db.profiles.save_profile_state(
            "test_game",
            pid,
            [
                {"mod_uid": uid_a, "file_name": "mod_a.zip", "status": ModStatus.ENABLED},
                {"mod_uid": uid_b, "file_name": "mod_b.zip", "status": ModStatus.ENABLED},
            ],
        )
    db.overwrites.set_mod_overwrite("test_game", "default", uid_b, uid_a)
    db.overwrites.set_mod_overwrite("test_game", "prof_a_wins", uid_a, uid_b)

    stage_mod(
        mod_b,
        game_dir,
        plugin=plugin,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )
    stage_mod(
        mod_a,
        game_dir,
        plugin=plugin,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
        preserve_superseded=True,
    )
    return {
        "uid_a": uid_a,
        "uid_b": uid_b,
        "mod_a": mod_a,
        "mod_b": mod_b,
        "shared": game_dir / "scripts" / "shared.lua",
    }


def test_profile_switch_reconciles_physical_conflict_winners_roundtrip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, deploy_order_enabled=False)
    manager: ModManager = env["manager"]
    fx = _seed_conflict_rule_profiles(env)
    assert fx["shared"].read_text(encoding="utf-8") == "WINNER_B"

    res_ab = manager.activate_profile("test_game", "prof_a_wins", apply_loadout=True)
    assert res_ab is not None and res_ab["reordered"] >= 1
    assert manager.get_active_profile("test_game")["profile_id"] == "prof_a_wins"
    assert fx["shared"].read_text(encoding="utf-8") == "WINNER_A"
    ma = DeploymentManifest.load(fx["mod_a"] / ".dmm_manifest.json")
    mb = DeploymentManifest.load(fx["mod_b"] / ".dmm_manifest.json")
    assert ma is not None and ma.deployed_files[0].overridden_by is None
    assert mb is not None and mb.deployed_files[0].overridden_by == fx["uid_a"]

    res_ba = manager.activate_profile("test_game", "default", apply_loadout=True)
    assert res_ba is not None and res_ba["reordered"] >= 1
    assert manager.get_active_profile("test_game")["profile_id"] == "default"
    assert fx["shared"].read_text(encoding="utf-8") == "WINNER_B"
    ma = DeploymentManifest.load(fx["mod_a"] / ".dmm_manifest.json")
    mb = DeploymentManifest.load(fx["mod_b"] / ".dmm_manifest.json")
    assert ma is not None and ma.deployed_files[0].overridden_by == fx["uid_b"]
    assert mb is not None and mb.deployed_files[0].overridden_by is None


def test_profile_switch_rolls_back_failed_conflict_winner_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, deploy_order_enabled=False)
    manager: ModManager = env["manager"]
    fx = _seed_conflict_rule_profiles(env)

    from dunamodmanager.core.services import profile_service as ps_mod

    orig_stage = ps_mod.staging_stage_mod

    def fail_winner_stage(s_dir: Path, *args: Any, **kwargs: Any) -> Any:
        if s_dir == fx["mod_a"] and kwargs.get("profile_id") == "prof_a_wins":
            raise OSError(errno.EIO, "injected winner deploy failure")
        return orig_stage(s_dir, *args, **kwargs)

    monkeypatch.setattr(ps_mod, "staging_stage_mod", fail_winner_stage)
    with pytest.raises(RuntimeError, match="Rollback completed"):
        manager.activate_profile("test_game", "prof_a_wins", apply_loadout=True)

    assert manager.get_active_profile("test_game")["profile_id"] == "default"
    assert fx["shared"].read_text(encoding="utf-8") == "WINNER_B"
    ma = DeploymentManifest.load(fx["mod_a"] / ".dmm_manifest.json")
    mb = DeploymentManifest.load(fx["mod_b"] / ".dmm_manifest.json")
    assert ma is not None and ma.deployed_files[0].overridden_by == fx["uid_b"]
    assert mb is not None and mb.deployed_files[0].overridden_by is None


# ---------------------------------------------------------------------------
# 3. Physical conflict winner availability validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("strategy", ["copy", "symlink"])
def test_physical_conflict_rejects_missing_winner_source_and_retries_after_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    strategy: str,
) -> None:
    env = _setup_manager_env(
        tmp_path, monkeypatch, request, strategy=strategy, deploy_order_enabled=False
    )
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    plugin: BaseGamePlugin = env["plugin"]
    game_dir: Path = env["game_dir"]
    staging_root: Path = env["staging_dir"]

    uid_a = "44444444-4444-4444-8444-444444444401"
    uid_b = "44444444-4444-4444-8444-444444444402"
    seed_identity(db, uid_a, "test_game")
    seed_identity(db, uid_b, "test_game")
    mod_a = staging_root / f"ModA_{uid_a}"
    mod_b = staging_root / f"ModB_{uid_b}"
    (mod_a / "scripts").mkdir(parents=True)
    (mod_b / "scripts").mkdir(parents=True)
    src_a_shared = mod_a / "scripts" / "shared.lua"
    src_a_shared.write_text("ALPHA_SCRIPT", encoding="utf-8")
    (mod_a / "scripts" / "extra.lua").write_text("ALPHA_EXTRA", encoding="utf-8")
    (mod_a / ".dmm_staged").write_text("a.zip", encoding="utf-8")
    (mod_b / "scripts" / "shared.lua").write_text("BETA_SCRIPT", encoding="utf-8")
    (mod_b / ".dmm_staged").write_text("b.zip", encoding="utf-8")

    db.save_local_file("test_game", uid_a, "a.zip", status=ModStatus.ENABLED)
    db.save_local_file("test_game", uid_b, "b.zip", status=ModStatus.ENABLED)
    db.save_mod_metadata("test_game", uid_a, {"name": "ModA"})
    db.save_mod_metadata("test_game", uid_b, {"name": "ModB"})
    db.overwrites.set_mod_overwrite("test_game", "default", uid_b, uid_a)

    stage_mod(
        mod_a,
        game_dir,
        plugin=plugin,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )
    stage_mod(
        mod_b,
        game_dir,
        plugin=plugin,
        conflict_service=manager.conflict_service,
        game_id="test_game",
        profile_id="default",
    )

    deployed_shared = game_dir / "scripts" / "shared.lua"
    assert deployed_shared.read_text(encoding="utf-8") == "BETA_SCRIPT"
    rules_before = db.overwrites.snapshot_profile_overwrites("test_game", "default")

    # Remove only the contested source file from winner A while leaving extra.lua intact
    src_a_shared.unlink()
    with pytest.raises(FileNotFoundError, match="missing contested source file"):
        manager.conflict_service.apply_conflict_resolution(
            "test_game", "default", uid_a, [uid_a, uid_b], collision_type=CollisionType.PHYSICAL
        )
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == rules_before
    assert deployed_shared.read_text(encoding="utf-8") == "BETA_SCRIPT"

    # Also reject when winner A's entire staging directory is unavailable
    renamed_a = staging_root.parent / "moved_mod_a"
    mod_a.rename(renamed_a)
    with pytest.raises(FileNotFoundError, match="staging directory is unavailable"):
        manager.conflict_service.apply_conflict_resolution(
            "test_game", "default", uid_a, [uid_a, uid_b], collision_type=CollisionType.PHYSICAL
        )
    assert db.overwrites.snapshot_profile_overwrites("test_game", "default") == rules_before
    assert deployed_shared.read_text(encoding="utf-8") == "BETA_SCRIPT"

    # Restore staging dir and contested file; retry succeeds and deploys winner A
    renamed_a.rename(mod_a)
    src_a_shared.write_text("ALPHA_SCRIPT", encoding="utf-8")
    manager.conflict_service.apply_conflict_resolution(
        "test_game", "default", uid_a, [uid_a, uid_b], collision_type=CollisionType.PHYSICAL
    )
    assert deployed_shared.read_text(encoding="utf-8") == "ALPHA_SCRIPT"
    if strategy == "symlink":
        assert deployed_shared.is_symlink()
        assert deployed_shared.resolve() == src_a_shared.resolve()
    ma = DeploymentManifest.load(mod_a / ".dmm_manifest.json")
    assert ma is not None
    shared_rec = next(r for r in ma.deployed_files if r.rel_path == "scripts/shared.lua")
    assert shared_rec.overridden_by is None


# ---------------------------------------------------------------------------
# 4. Relink transaction and restart recovery hardening
# ---------------------------------------------------------------------------


def test_restart_recovery_preserves_replaced_and_in_place_edited_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    # Case 1: External replacement of 0100
    env1 = _setup_manager_env(tmp_path / "case_replace", monkeypatch, request, strategy="copy")
    fx1 = _setup_restart_swap_fixture(env1, monkeypatch)
    fx1["p_0100"].unlink()
    fx1["p_0100"].write_text("USER_REPLACEMENT_BYTES", encoding="utf-8")

    with pytest.raises(InterruptedRecoveryError, match="no longer matches"):
        env1["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx1["p_0100"].read_text(encoding="utf-8") == "USER_REPLACEMENT_BYTES"
    assert fx1["journal"].exists()

    # Second replay also preserves replacement bytes and keeps recovery blocked
    with pytest.raises(InterruptedRecoveryError, match="no longer matches"):
        env1["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx1["p_0100"].read_text(encoding="utf-8") == "USER_REPLACEMENT_BYTES"

    # Case 2: In-place edit of 0100 must not leak into 0200 or be overwritten
    env2 = _setup_manager_env(tmp_path / "case_inplace", monkeypatch, request, strategy="copy")
    fx2 = _setup_restart_swap_fixture(env2, monkeypatch)
    with open(fx2["p_0100"], "r+", encoding="utf-8") as fh:
        fh.seek(0)
        fh.write("IN_PLACE_USER_EDIT")
        fh.truncate()

    with pytest.raises(InterruptedRecoveryError, match="no longer matches"):
        env2["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx2["p_0100"].read_text(encoding="utf-8") == "IN_PLACE_USER_EDIT"
    assert fx2["p_0200"].read_text(encoding="utf-8") == "BETA_BYTES"
    assert fx2["journal"].exists()

    with pytest.raises(InterruptedRecoveryError, match="no longer matches"):
        env2["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx2["p_0100"].read_text(encoding="utf-8") == "IN_PLACE_USER_EDIT"
    assert fx2["p_0200"].read_text(encoding="utf-8") == "BETA_BYTES"


def test_restart_recovery_rejects_missing_target_and_manifest_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    # Missing target backup for 0200 while 0200 still holds Alpha bytes
    env = _setup_manager_env(tmp_path / "missing_bak", monkeypatch, request, strategy="copy")
    fx = _setup_restart_swap_fixture(env, monkeypatch)
    data = json.loads(fx["journal"].read_text(encoding="utf-8"))
    bak_0200 = next(
        Path(eb["backup_path"])
        for eb in data["entry_backups"]
        if Path(eb["target_path"]) == fx["p_0200"]
    )
    bak_0200.unlink()

    with pytest.raises(InterruptedRecoveryError, match="missing backup"):
        env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx["journal"].exists()
    assert _order_rows(env["db"]) == [(fx["uid_b"], 100), (fx["uid_a"], 200)]

    # Legitimately restored 0100 backup is accepted on repeated recovery
    bak_0100 = next(
        Path(eb["backup_path"])
        for eb in data["entry_backups"]
        if Path(eb["target_path"]) == fx["p_0100"]
    )
    assert not bak_0100.exists()
    assert fx["p_0100"].read_text(encoding="utf-8") == "ALPHA_BYTES"

    # Missing manifest backup must also fail instead of reporting false success
    env_m = _setup_manager_env(tmp_path / "missing_mbak", monkeypatch, request, strategy="copy")
    fx_m = _setup_restart_swap_fixture(env_m, monkeypatch)
    data_m = json.loads(fx_m["journal"].read_text(encoding="utf-8"))
    m_bak = Path(data_m["manifest_backups"][0]["backup_path"])
    m_bak.unlink()
    with pytest.raises(InterruptedRecoveryError, match="missing manifest backup"):
        env_m["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    assert fx_m["journal"].exists()


def test_unreadable_and_malformed_journals_block_mutations_until_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, strategy="copy")
    fx = _setup_restart_swap_fixture(env, monkeypatch)
    valid_bytes = fx["journal"].read_bytes()

    # Malformed JSON journal
    fx["journal"].write_text("{incomplete", encoding="utf-8")
    with pytest.raises(InterruptedRecoveryError, match="test_game"):
        env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")
    with pytest.raises(InterruptedRecoveryError, match="test_game"):
        env["manager"].deploy_order_service.set_mod_order(
            "test_game", fx["uid_a"], 300, tier=DeployOrderTier.HEAD, profile_id="default"
        )
    assert fx["journal"].exists()

    # Transient read failure
    fx["journal"].write_bytes(valid_bytes)
    orig_read_text = Path.read_text

    def deny_journal_read(self_p: Path, *args: Any, **kwargs: Any) -> str:
        if self_p == fx["journal"]:
            raise PermissionError(errno.EACCES, "transient read error")
        return orig_read_text(self_p, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", deny_journal_read)
        with pytest.raises(InterruptedRecoveryError, match="test_game"):
            env["manager"].deploy_order_service.set_mod_order(
                "test_game", fx["uid_a"], 300, tier=DeployOrderTier.HEAD, profile_id="default"
            )

    # After repair / access restored, recovery completes cleanly
    assert env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game") == 1
    assert fx["p_0100"].read_text(encoding="utf-8") == "ALPHA_BYTES"
    assert fx["p_0200"].read_text(encoding="utf-8") == "BETA_BYTES"
    assert _order_rows(env["db"]) == [(fx["uid_a"], 100), (fx["uid_b"], 200)]


def test_db_restore_failure_persists_replayable_pending_db_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, strategy="copy")
    fx = _setup_restart_swap_fixture(env, monkeypatch)
    db: DatabaseManager = env["db"]

    orig_restore = db.deploy_order.restore_profile_orders
    calls = 0

    def fail_once(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("database is locked")
        return orig_restore(*args, **kwargs)

    monkeypatch.setattr(db.deploy_order, "restore_profile_orders", fail_once)
    with pytest.raises(InterruptedRecoveryError, match="database is locked"):
        env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game")

    # Disk is restored while DB still holds B/A and a pending-DB record remains
    assert fx["p_0100"].read_text(encoding="utf-8") == "ALPHA_BYTES"
    assert fx["p_0200"].read_text(encoding="utf-8") == "BETA_BYTES"
    assert _order_rows(db) == [(fx["uid_b"], 100), (fx["uid_a"], 200)]
    pending_files = list(env["staging_dir"].rglob(f"{RELINK_PENDING_DB_PREFIX}*.json"))
    assert len(pending_files) == 1

    # Second recovery finishes pending DB restore without re-running filesystem restores
    orig_replace = relink_transaction.restore_backup_entry
    fs_restore_calls = 0

    def count_fs_restore(backup_path: Path, target_path: Path) -> None:
        nonlocal fs_restore_calls
        fs_restore_calls += 1
        orig_replace(backup_path, target_path)

    monkeypatch.setattr(relink_transaction, "restore_backup_entry", count_fs_restore)
    assert env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game") == 1
    assert fs_restore_calls == 0
    assert _order_rows(db) == [(fx["uid_a"], 100), (fx["uid_b"], 200)]
    assert not list(env["staging_dir"].rglob(f"{RELINK_PENDING_DB_PREFIX}*.json"))

    # Third recovery is a no-op
    assert env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game") == 0


def test_db_only_order_change_finalizes_or_rolls_back_without_active_rollback_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    uid_c = "55555555-5555-4555-8555-555555555503"
    seed_identity(db, uid_c, "test_game")
    db.save_mod_metadata("test_game", uid_c, {"name": "Unstaged Gamma"})
    db.save_local_file("test_game", uid_c, "gamma.zip", status=ModStatus.DOWNLOADED)

    # Provide a staged sibling so create_compound_txn_context creates a journal
    uid_anchor = "55555555-5555-4555-8555-555555555501"
    seed_identity(db, uid_anchor, "test_game")
    anchor_dir = env["staging_dir"] / f"Anchor_{uid_anchor}"
    anchor_dir.mkdir(parents=True)
    (anchor_dir / ".dmm_staged").write_text("anchor.zip", encoding="utf-8")

    events: list[DeployOrderUpdated] = []
    unsub = event_bus.subscribe(DeployOrderUpdated, events.append)
    request.addfinalizer(unsub)

    orig_unlink = Path.unlink

    def deny_txn_unlink(self_p: Path, *args: Any, **kwargs: Any) -> None:
        if self_p.name.startswith(RELINK_TXN_PREFIX):
            raise PermissionError(errno.EACCES, "cannot unlink journal")
        return orig_unlink(self_p, *args, **kwargs)

    # Case 1: unlink denied, committed marker write succeeds -> order survives two recoveries
    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", deny_txn_unlink)
        manager.deploy_order_service.set_mod_order(
            "test_game", uid_c, 300, tier=DeployOrderTier.HEAD, profile_id="default"
        )
    assert len(events) == 1
    assert db.deploy_order.get_mod_order_index("test_game", "default", uid_c) == 300
    assert manager.deploy_order_service.recover_game_interrupted_relinks("test_game") == 0
    assert manager.deploy_order_service.recover_game_interrupted_relinks("test_game") == 0
    assert db.deploy_order.get_mod_order_index("test_game", "default", uid_c) == 300

    # Case 2: both unlink and committed marker write fail -> DB rolled back and no event emitted
    events.clear()
    uid_d = "55555555-5555-4555-8555-555555555504"
    seed_identity(db, uid_d, "test_game")
    db.save_mod_metadata("test_game", uid_d, {"name": "Unstaged Delta"})
    db.save_local_file("test_game", uid_d, "delta.zip", status=ModStatus.DOWNLOADED)

    orig_atomic_write = relink_transaction.atomic_write_json

    def deny_committed_write(path: Path, payload: Any, **kwargs: Any) -> None:
        if isinstance(payload, dict) and payload.get("state") == "committed":
            raise PermissionError(errno.EACCES, "cannot mark committed")
        return orig_atomic_write(path, payload, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "unlink", deny_txn_unlink)
        mp.setattr(relink_transaction, "atomic_write_json", deny_committed_write)
        with pytest.raises(PermissionError, match="cannot mark committed"):
            manager.deploy_order_service.set_mod_order(
                "test_game", uid_d, 400, tier=DeployOrderTier.HEAD, profile_id="default"
            )
    assert events == []
    assert db.deploy_order.get_mod_order_index("test_game", "default", uid_d) is None


def test_standalone_deferred_order_write_recovers_pending_journal_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, strategy="copy")
    fx = _setup_restart_swap_fixture(env, monkeypatch)
    db: DatabaseManager = env["db"]

    env["manager"].deploy_order_service.set_mod_order(
        "test_game",
        fx["uid_a"],
        300,
        tier=DeployOrderTier.HEAD,
        profile_id="default",
        auto_relink=False,
    )
    assert env["manager"].deploy_order_service.recover_game_interrupted_relinks("test_game") == 0
    assert db.deploy_order.get_mod_order_index("test_game", "default", fx["uid_a"]) == 300


def test_nested_compound_deferred_writes_do_not_replay_parent_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    env = _setup_manager_env(tmp_path, monkeypatch, request, strategy="copy")
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    plugin: BaseGamePlugin = env["plugin"]
    game_dir: Path = env["game_dir"]
    staging_root: Path = env["staging_dir"]

    uid_a = "66666666-6666-4666-8666-666666666601"
    uid_b = "66666666-6666-4666-8666-666666666602"
    seed_identity(db, uid_a, "test_game")
    seed_identity(db, uid_b, "test_game")
    for uid, name, zname in ((uid_a, "Alpha", "a.zip"), (uid_b, "Beta", "b.zip")):
        m_dir = staging_root / f"{name}_{uid}"
        (m_dir / "archive" / "pc" / "mod").mkdir(parents=True)
        (m_dir / "archive" / "pc" / "mod" / "shared.archive").write_text(name, encoding="utf-8")
        (m_dir / ".dmm_staged").write_text(zname, encoding="utf-8")
        db.save_mod_metadata("test_game", uid, {"name": name})
        db.save_local_file("test_game", uid, zname, status=ModStatus.ENABLED)
        stage_mod(
            m_dir,
            game_dir,
            plugin=plugin,
            conflict_service=manager.conflict_service,
            game_id="test_game",
            profile_id="default",
        )

    manager.conflict_service.apply_conflict_resolution(
        "test_game",
        "default",
        uid_a,
        [uid_a, uid_b],
        collision_type=CollisionType.LOAD_ORDER,
    )
    tier_a = db.deploy_order.get_mod_tier_info("test_game", "default", uid_a)
    tier_b = db.deploy_order.get_mod_tier_info("test_game", "default", uid_b)
    assert tier_a is not None and tier_a["tier"] == DeployOrderTier.TAIL
    assert tier_b is not None and tier_b["tier"] == DeployOrderTier.HEAD
    assert not list(staging_root.rglob(f"{RELINK_TXN_PREFIX}*.json"))
