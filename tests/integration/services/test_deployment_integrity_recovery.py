"""Behavioral integration tests for durable original preservation, ownership guards,
traversal error propagation, unavailable-root protection, cleanup-pending commits,
fresh-subprocess crash recovery, and legacy game-removal verification.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.events import ModStatusChanged, event_bus
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentManifestError,
    DeploymentRecord,
    DeploymentRule,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.conflict_service import ConflictService
from dunamodmanager.core.staging import (
    DeploymentCleanupPendingError,
    DeploymentOwnershipError,
    DeploymentTransaction,
    DurableLifecycleJournal,
    _has_other_manifest_provider,
    _original_entry_paths,
    disable_mod,
    recover_interrupted_lifecycle_journals,
)


def _allocate_mod_uid(db: DatabaseManager, game_domain: str, provider_id: str) -> str:
    return (
        ModIdentitiesRepository(db.conn_mgr)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def _make_plugin(game_dir: Path, *, strategy: str = "copy") -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy=strategy)],  # type: ignore[arg-type]
    )


def _write_zip(path: Path, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)


def _create_staged_mod(
    db: DatabaseManager,
    staging_root: Path,
    *,
    provider_id: str,
    title: str,
    file_name: str,
    files: dict[str, str],
    status: ModStatus = ModStatus.DISABLED,
) -> tuple[str, Path]:
    uid = _allocate_mod_uid(db, "test_game", provider_id)
    mod_dir = staging_root / f"{title}_{uid}"
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / ".dmm_staged").write_text(file_name, encoding="utf-8")
    for rel, content in files.items():
        target = mod_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    db.save_local_file("test_game", uid, file_name, status=status)
    db.save_mod_metadata("test_game", uid, {"name": title})
    db.set_active_file("test_game", uid, title, file_name)
    return uid, mod_dir


@pytest.fixture
def lifecycle_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[dict[str, Any], None, None]:
    staging_base = tmp_path / "staging"
    staging_root = staging_base / "test_game"
    downloads_root = tmp_path / "downloads" / "test_game"
    game_dir = tmp_path / "game_dir"
    data_dir = tmp_path / "data_dir"
    staging_root.mkdir(parents=True, exist_ok=True)
    downloads_root.mkdir(parents=True, exist_ok=True)
    game_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "data_dir", data_dir)
    monkeypatch.setattr(config, "staging_root", staging_base)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g, create=True: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g, create=True: downloads_root)

    prior_plugin = plugin_registry.find_plugin("test_game")
    db = DatabaseManager(data_dir / "app.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_game")

    try:
        yield {
            "tmp_path": tmp_path,
            "db": db,
            "data_dir": data_dir,
            "staging_root": staging_root,
            "downloads_root": downloads_root,
            "game_dir": game_dir,
        }
    finally:
        if prior_plugin is not None:
            plugin_registry.register(prior_plugin)
        else:
            plugin_registry._plugins.pop("test_game", None)


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_unmanaged_original_preserved_across_provider_cycle(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
    strategy: str,
) -> None:
    """An unmanaged file survives original -> A -> B -> A -> original across all strategies."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy=strategy))

    original_file = game_dir / "file.dat"
    original_file.write_text("original", encoding="utf-8")
    os.chmod(original_file, 0o751)
    original_mode = stat.S_IMODE(original_file.lstat().st_mode)

    uid_a, mod_a = _create_staged_mod(
        db,
        staging_root,
        provider_id="101",
        title="ProviderA",
        file_name="a.zip",
        files={"file.dat": "from_a", "nested/asset.dat": "asset_a"},
    )
    uid_b, mod_b = _create_staged_mod(
        db,
        staging_root,
        provider_id="102",
        title="ProviderB",
        file_name="b.zip",
        files={"file.dat": "from_b"},
    )
    db.overwrites.set_mod_overwrite(
        "test_game", "default", dominant_mod_uid=uid_b, subordinate_mod_uid=uid_a
    )

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid_a, "ProviderA", "a.zip")
    assert original_file.read_text(encoding="utf-8") == "from_a"
    assert list(game_dir.rglob(".dmm_rollback_*")) == []

    manager.enable_mod("test_game", uid_b, "ProviderB", "b.zip")
    assert original_file.read_text(encoding="utf-8") == "from_b"

    manager.disable_mod("test_game", uid_b, "ProviderB", "b.zip")
    assert original_file.read_text(encoding="utf-8") == "from_a"
    assert db.get_local_file_status("test_game", "b.zip") == ModStatus.DISABLED

    manager.disable_mod("test_game", uid_a, "ProviderA", "a.zip")
    assert original_file.exists() and not original_file.is_symlink()
    assert original_file.read_text(encoding="utf-8") == "original"
    assert stat.S_IMODE(original_file.lstat().st_mode) == original_mode
    assert not (game_dir / "nested" / "asset.dat").exists()
    assert list(game_dir.rglob(".dmm_rollback_*")) == []
    assert not (mod_a / ".dmm_manifest.json").exists()
    assert not (mod_b / ".dmm_manifest.json").exists()


def test_empty_destination_does_not_capture_provider_as_original(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """When A deploys into an empty directory and B overrides A, disabling both removes file."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_a, _ = _create_staged_mod(
        db, staging_root, provider_id="111", title="ModA", file_name="a.zip", files={"f.dat": "a"}
    )
    uid_b, _ = _create_staged_mod(
        db, staging_root, provider_id="112", title="ModB", file_name="b.zip", files={"f.dat": "b"}
    )
    db.overwrites.set_mod_overwrite(
        "test_game", "default", dominant_mod_uid=uid_b, subordinate_mod_uid=uid_a
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid_a, "ModA", "a.zip")
    manager.enable_mod("test_game", uid_b, "ModB", "b.zip")
    manager.disable_mod("test_game", uid_b, "ModB", "b.zip")
    assert (game_dir / "f.dat").read_text(encoding="utf-8") == "a"
    manager.disable_mod("test_game", uid_a, "ModA", "a.zip")
    assert not (game_dir / "f.dat").exists()


def test_unmanaged_original_symlink_restored_after_final_disable(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """An unmanaged symlink target is preserved and restored when the final mod leaves."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    tmp_path: Path = lifecycle_env["tmp_path"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    external_target = tmp_path / "external_original.dat"
    external_target.write_text("ext_orig", encoding="utf-8")
    dest = game_dir / "file.dat"
    dest.symlink_to(external_target)

    uid, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="121",
        title="ModS",
        file_name="s.zip",
        files={"file.dat": "m"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid, "ModS", "s.zip")
    assert dest.read_text(encoding="utf-8") == "m"
    manager.disable_mod("test_game", uid, "ModS", "s.zip")
    assert dest.is_symlink()
    assert os.readlink(dest) == str(external_target)
    assert dest.read_text(encoding="utf-8") == "ext_orig"


def test_failed_original_restore_retains_recovery_data_for_retry(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """A failed restore preserves original recovery metadata/payload so retry restores cleanly."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    dest = game_dir / "file.dat"
    dest.write_text("original", encoding="utf-8")

    uid, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="131",
        title="RestoreRetry",
        file_name="r.zip",
        files={"file.dat": "mod"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid, "RestoreRetry", "r.zip")
    meta_path, payload_path = _original_entry_paths(game_dir.resolve(), "file.dat")
    assert meta_path.is_file() and payload_path.is_file()

    saved_bytes = payload_path.read_bytes()
    payload_path.write_bytes(b"corrupted")

    with pytest.raises(OSError, match="checksum mismatch"):
        manager.disable_mod("test_game", uid, "RestoreRetry", "r.zip")

    assert meta_path.is_file() and payload_path.is_file()
    assert dest.read_text(encoding="utf-8") == "mod"
    assert (mod_dir / ".dmm_manifest.json").is_file()
    assert db.get_local_file_status("test_game", "r.zip") == ModStatus.ENABLED

    payload_path.write_bytes(saved_bytes)
    manager.disable_mod("test_game", uid, "RestoreRetry", "r.zip")
    assert dest.read_text(encoding="utf-8") == "original"
    assert not meta_path.exists() and not payload_path.exists()
    assert db.get_local_file_status("test_game", "r.zip") == ModStatus.DISABLED


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_disable_preserves_replaced_or_edited_files_and_repeat_disable_is_noop(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
    strategy: str,
) -> None:
    """Disable preserves modified/replaced files and repeat disable does not delete new files."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy=strategy))

    uid, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="201",
        title="OwnedMod",
        file_name="owned.zip",
        files={"file.dat": "mod", "nested/asset.dat": "asset"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    # 1. Replace deployed entry with an independent regular file before disable.
    manager.enable_mod("test_game", uid, "OwnedMod", "owned.zip")
    dest = game_dir / "file.dat"
    dest.unlink()
    dest.write_text("edited", encoding="utf-8")

    with pytest.raises(DeploymentOwnershipError):
        manager.disable_mod("test_game", uid, "OwnedMod", "owned.zip")

    assert dest.read_text(encoding="utf-8") == "edited"
    assert (mod_dir / ".dmm_manifest.json").is_file()
    assert db.get_local_file_status("test_game", "owned.zip") == ModStatus.NEEDS_REPAIR

    # 2. Restore a clean deployment, disable normally, then place an unrelated file and repeat.
    dest.unlink()
    manager.enable_mod("test_game", uid, "OwnedMod", "owned.zip")
    manager.disable_mod("test_game", uid, "OwnedMod", "owned.zip")
    assert not dest.exists()
    assert db.get_local_file_status("test_game", "owned.zip") == ModStatus.DISABLED

    dest.write_text("unrelated", encoding="utf-8")
    manager.disable_mod("test_game", uid, "OwnedMod", "owned.zip")
    assert dest.read_text(encoding="utf-8") == "unrelated"


def test_disable_edited_winner_preserves_file_instead_of_falling_back(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """An edited winning copy is preserved and not overwritten by a subordinate provider."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_low, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="211",
        title="Lower",
        file_name="low.zip",
        files={"shared.dat": "low"},
    )
    uid_high, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="212",
        title="Upper",
        file_name="high.zip",
        files={"shared.dat": "high"},
    )
    db.overwrites.set_mod_overwrite(
        "test_game", "default", dominant_mod_uid=uid_high, subordinate_mod_uid=uid_low
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid_low, "Lower", "low.zip")
    manager.enable_mod("test_game", uid_high, "Upper", "high.zip")
    dest = game_dir / "shared.dat"
    dest.write_text("user_edit", encoding="utf-8")

    with pytest.raises(DeploymentOwnershipError):
        manager.disable_mod("test_game", uid_high, "Upper", "high.zip")

    assert dest.read_text(encoding="utf-8") == "user_edit"
    assert db.get_local_file_status("test_game", "high.zip") == ModStatus.NEEDS_REPAIR


def test_malformed_and_unreadable_manifests_fail_closed(
    lifecycle_env: dict[str, Any],
) -> None:
    """Malformed JSON and unreadable manifests raise DeploymentManifestError without deleting."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin = _make_plugin(game_dir, strategy="symlink")
    plugin_registry.register(plugin)

    _, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="221",
        title="CorruptManifest",
        file_name="c.zip",
        files={"file.dat": "mod"},
        status=ModStatus.ENABLED,
    )
    unrelated = game_dir / "file.dat"
    unrelated.write_text("keep_me", encoding="utf-8")

    manifest_path = mod_dir / ".dmm_manifest.json"
    manifest_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(DeploymentManifestError):
        disable_mod(mod_dir, game_dir, plugin=plugin, redeploy_fallbacks=False)
    assert unrelated.read_text(encoding="utf-8") == "keep_me"

    if os.geteuid() != 0:
        manifest_path.write_text("{}", encoding="utf-8")
        os.chmod(manifest_path, 0)
        try:
            with pytest.raises(DeploymentManifestError):
                disable_mod(mod_dir, game_dir, plugin=plugin, redeploy_fallbacks=False)
        finally:
            os.chmod(manifest_path, 0o600)
        assert unrelated.read_text(encoding="utf-8") == "keep_me"


def test_deleting_inactive_staged_mod_preserves_unrelated_game_file(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """Deleting a staged-but-disabled archive or mod never removes an unrelated game file."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    downloads_root: Path = lifecycle_env["downloads_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    unrelated = game_dir / "file.dat"
    unrelated.write_text("user_file", encoding="utf-8")

    uid_1, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="231",
        title="InactiveFile",
        file_name="first.zip",
        files={"file.dat": "staged_only"},
        status=ModStatus.DISABLED,
    )
    _write_zip(downloads_root / "first.zip", {"file.dat": "staged_only"})

    uid_2, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="232",
        title="InactiveMod",
        file_name="second.zip",
        files={"file.dat": "staged_only"},
        status=ModStatus.DISABLED,
    )
    _write_zip(downloads_root / "second.zip", {"file.dat": "staged_only"})

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.delete_local_file("test_game", "first.zip", mod_uid=uid_1, title="InactiveFile")
    assert unrelated.read_text(encoding="utf-8") == "user_file"

    manager.mod_service.delete_local_mod(
        "test_game", uid_2, title="InactiveMod", trigger_cleanup=False
    )
    assert unrelated.read_text(encoding="utf-8") == "user_file"


def test_staging_traversal_errors_abort_without_partial_deployment(
    lifecycle_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """PermissionError during staging traversal aborts initial enable and preserves re-enable."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin = _make_plugin(game_dir, strategy="copy")
    plugin_registry.register(plugin)

    uid, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="301",
        title="WalkFault",
        file_name="walk.zip",
        files={"file.dat": "top", "nested/asset.dat": "nested"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    real_scandir = os.scandir
    nested_dir = mod_dir / "nested"

    def deny_nested(path: Any = ".") -> Any:
        if Path(path) == nested_dir:
            raise PermissionError("denied nested read")
        return real_scandir(path)

    # Initial enable fails cleanly with no new files or manifest.
    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", deny_nested)
        with pytest.raises(PermissionError, match="denied nested read"):
            manager.enable_mod("test_game", uid, "WalkFault", "walk.zip")
    assert not (game_dir / "file.dat").exists()
    assert not (game_dir / "nested" / "asset.dat").exists()
    assert not (mod_dir / ".dmm_manifest.json").exists()
    assert db.get_local_file_status("test_game", "walk.zip") == ModStatus.DISABLED

    # Complete enable succeeds when access is restored.
    manager.enable_mod("test_game", uid, "WalkFault", "walk.zip")
    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "top"
    assert (game_dir / "nested" / "asset.dat").read_text(encoding="utf-8") == "nested"

    # Re-enable under the same fault preserves prior deployed files, manifest, and status.
    with monkeypatch.context() as mp:
        mp.setattr(os, "scandir", deny_nested)
        with pytest.raises(PermissionError, match="denied nested read"):
            manager.enable_mod("test_game", uid, "WalkFault", "walk.zip")
    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "top"
    assert (game_dir / "nested" / "asset.dat").read_text(encoding="utf-8") == "nested"
    manifest = DeploymentManifest.load(mod_dir / ".dmm_manifest.json")
    assert manifest is not None and len(manifest.deployed_files) == 2
    assert db.get_local_file_status("test_game", "walk.zip") == ModStatus.ENABLED


def test_unavailable_roots_retain_active_inventory_and_flag_repair(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """Missing staging or deployment roots keep active mod inventory and flag NEEDS_REPAIR."""
    db: DatabaseManager = lifecycle_env["db"]
    tmp_path: Path = lifecycle_env["tmp_path"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_a, mod_a = _create_staged_mod(
        db,
        staging_root,
        provider_id="401",
        title="MissingStage",
        file_name="ms.zip",
        files={"a.dat": "a", "nested/b.dat": "b"},
    )
    uid_b, mod_b = _create_staged_mod(
        db,
        staging_root,
        provider_id="402",
        title="MissingGame",
        file_name="mg.zip",
        files={"c.dat": "c"},
    )
    uid_inactive, mod_inactive = _create_staged_mod(
        db,
        staging_root,
        provider_id="403",
        title="InactiveOnly",
        file_name="inact.zip",
        files={"d.dat": "d"},
        status=ModStatus.DISABLED,
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.enable_mod("test_game", uid_a, "MissingStage", "ms.zip")
    manager.enable_mod("test_game", uid_b, "MissingGame", "mg.zip")

    # 1. Move staging directory aside and disable active mod -> NEEDS_REPAIR, files stay.
    moved_stage = tmp_path / "moved_stage_a"
    mod_a.rename(moved_stage)
    with pytest.raises(FileNotFoundError, match="Staging directory is unavailable"):
        manager.disable_mod("test_game", uid_a, "MissingStage", "ms.zip")
    assert db.get_local_file_status("test_game", "ms.zip") == ModStatus.NEEDS_REPAIR
    assert (game_dir / "a.dat").read_text(encoding="utf-8") == "a"
    assert (game_dir / "nested" / "b.dat").read_text(encoding="utf-8") == "b"

    # Restore staging dir and retry disable -> succeeds cleanly.
    moved_stage.rename(mod_a)
    manager.disable_mod("test_game", uid_a, "MissingStage", "ms.zip")
    assert db.get_local_file_status("test_game", "ms.zip") == ModStatus.DISABLED
    assert not (game_dir / "a.dat").exists()
    assert not (game_dir / "nested" / "b.dat").exists()

    # 2. Rename game root aside and unstage active mod -> keeps staging & manifest, NEEDS_REPAIR.
    moved_game = tmp_path / "moved_game"
    game_dir.rename(moved_game)
    with pytest.raises(FileNotFoundError, match="Deployment root is unavailable"):
        manager.unstage_mod("test_game", uid_b, "MissingGame", "mg.zip")
    assert mod_b.is_dir() and (mod_b / ".dmm_manifest.json").is_file()
    assert db.get_local_file_status("test_game", "mg.zip") == ModStatus.NEEDS_REPAIR

    # Known inactive mod with no manifest still unstages cleanly while game root is offline.
    manager.unstage_mod("test_game", uid_inactive, "InactiveOnly", "inact.zip")
    assert not mod_inactive.exists()
    assert db.get_local_file_status("test_game", "inact.zip") == ModStatus.DOWNLOADED

    # Restore game root and retry unstage -> removes game files and staging cleanly.
    moved_game.rename(game_dir)
    manager.unstage_mod("test_game", uid_b, "MissingGame", "mg.zip")
    assert not mod_b.exists()
    assert not (game_dir / "c.dat").exists()
    assert db.get_local_file_status("test_game", "mg.zip") == ModStatus.DOWNLOADED


def test_commit_cleanup_failure_keeps_committed_db_and_retries_safely(
    lifecycle_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Late backup verification failure keeps SQLite aligned with files and settles on retry."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="501",
        title="CleanupPending",
        file_name="cp.zip",
        files={"first.dat": "one", "second.dat": "two"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    manager.enable_mod("test_game", uid, "CleanupPending", "cp.zip")

    events: list[ModStatusChanged] = []
    event_bus.subscribe(ModStatusChanged, events.append)
    request.addfinalizer(lambda: event_bus.unsubscribe(ModStatusChanged, events.append))

    orig_verify = DeploymentTransaction._verify_saved_backup
    failed_once = False
    retained_backup_path: list[Path] = []

    def fail_on_second_game_backup(
        self_tx: DeploymentTransaction,
        saved_path: Path,
        expected_inode: tuple[int, int] | None,
        expected_mode_type: int | None,
        boundary: Any,
        *,
        verified_roots: set[tuple[str, int, int, int, str]] | None = None,
    ) -> tuple[os.stat_result | None, str | None]:
        nonlocal failed_once
        if not failed_once and saved_path.parent == game_dir:
            failed_once = True
            retained_backup_path.append(saved_path)
            return None, "simulated late verification failure"
        return orig_verify(
            self_tx,
            saved_path,
            expected_inode,
            expected_mode_type,
            boundary,
            verified_roots=verified_roots,
        )

    with monkeypatch.context() as mp:
        mp.setattr(DeploymentTransaction, "_verify_saved_backup", fail_on_second_game_backup)
        with pytest.raises(DeploymentCleanupPendingError, match="commit cleanup failed"):
            manager.disable_mod("test_game", uid, "CleanupPending", "cp.zip")

    assert not (game_dir / "first.dat").exists()
    assert not (game_dir / "second.dat").exists()
    assert not (mod_dir / ".dmm_manifest.json").exists()
    assert db.get_local_file_status("test_game", "cp.zip") == ModStatus.DISABLED
    assert any(ev.mod_uid == uid and ev.new_status == ModStatus.DISABLED for ev in events)
    assert retained_backup_path and retained_backup_path[0].exists()

    # Retrying recovery settles the cleanup-pending journal and removes the retained backup.
    assert recover_interrupted_lifecycle_journals("test_game", db=db) == 1
    assert not retained_backup_path[0].exists()
    assert recover_interrupted_lifecycle_journals("test_game", db=db) == 0


@pytest.mark.parametrize("boundary", ["publish", "manifest", "db_update", "cleanup"])
def test_fresh_subprocess_crash_recovery_at_lifecycle_boundaries(
    lifecycle_env: dict[str, Any],
    boundary: str,
) -> None:
    """Abrupt os._exit at each lifecycle boundary recovers cleanly and idempotently."""
    db: DatabaseManager = lifecycle_env["db"]
    data_dir: Path = lifecycle_env["data_dir"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    downloads_root: Path = lifecycle_env["downloads_root"]

    dest = game_dir / "file.dat"
    dest.write_text("original", encoding="utf-8")

    uid, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="601",
        title="CrashMod",
        file_name="crash.zip",
        files={"file.dat": "mod"},
    )
    db.close()

    script = textwrap.dedent(
        f"""
        import os
        from pathlib import Path
        from dunamodmanager.core.config import config
        from dunamodmanager.core.db.manager import DatabaseManager
        from dunamodmanager.core.manager import ModManager
        from dunamodmanager.core.plugins.base import BaseGamePlugin
        from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule
        from dunamodmanager.core.plugins.registry import plugin_registry
        from dunamodmanager.core.plugins.strategies import CopyStrategy
        from dunamodmanager.core.staging import DeploymentTransaction

        boundary = {boundary!r}
        data_dir = Path({str(data_dir)!r})
        game_dir = Path({str(game_dir)!r})
        staging_root = Path({str(staging_root)!r})
        downloads_root = Path({str(downloads_root)!r})
        config.data_dir = data_dir
        config.staging_root = staging_root.parent
        config.downloads_dir = downloads_root.parent
        config.get_game_staging_dir = lambda _g, create=True: staging_root
        config.get_game_download_dir = lambda _g, create=True: downloads_root

        plugin_registry.register(BaseGamePlugin(
            game_id="test_game",
            domain_name="test_game",
            display_name="Test Game",
            deployment_root=game_dir,
            deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        ))

        if boundary == "publish":
            orig_deploy = CopyStrategy.deploy
            def hooked_deploy(self, *args, **kwargs):
                orig_deploy(self, *args, **kwargs)
                os._exit(137)
            CopyStrategy.deploy = hooked_deploy
        elif boundary == "manifest":
            orig_save = DeploymentManifest.save
            def hooked_save(self, path, *args, **kwargs):
                orig_save(self, path, *args, **kwargs)
                os._exit(137)
            DeploymentManifest.save = hooked_save
        elif boundary == "db_update":
            orig_set_active = DatabaseManager.set_active_file
            def hooked_set_active(self, *args, **kwargs):
                orig_set_active(self, *args, **kwargs)
                os._exit(137)
            DatabaseManager.set_active_file = hooked_set_active
        elif boundary == "cleanup":
            orig_verify = DeploymentTransaction._verify_saved_backup
            def hooked_verify(self, *args, **kwargs):
                os._exit(137)
            DeploymentTransaction._verify_saved_backup = hooked_verify

        db = DatabaseManager(data_dir / "app.db")
        manager = ModManager(db=db)
        manager.enable_mod("test_game", {uid!r}, "CrashMod", "crash.zip")
        """
    )
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True)
    assert proc.returncode == 137, proc.stderr.decode("utf-8", errors="replace")

    reopened_db = DatabaseManager(data_dir / "app.db")
    try:
        recovered = recover_interrupted_lifecycle_journals("test_game", db=reopened_db)
        assert recovered == 1
        assert list(game_dir.rglob(".dmm_rollback_*")) == []
        assert list(mod_dir.rglob(".dmm_rollback_*")) == []

        if boundary == "cleanup":
            # Committed before cleanup: forward cleanup keeps deployed state intact.
            assert dest.read_text(encoding="utf-8") == "mod"
            assert (mod_dir / ".dmm_manifest.json").is_file()
            assert reopened_db.get_local_file_status("test_game", "crash.zip") == ModStatus.ENABLED
        else:
            # Pre-commit interruption: full rollback restores original, manifest, and DB.
            assert dest.read_text(encoding="utf-8") == "original"
            assert not (mod_dir / ".dmm_manifest.json").exists()
            assert reopened_db.get_local_file_status("test_game", "crash.zip") == ModStatus.DISABLED

        # Repeated recovery is strictly idempotent.
        assert recover_interrupted_lifecycle_journals("test_game", db=reopened_db) == 0
    finally:
        reopened_db.close()


def test_game_removal_refuses_legacy_unconfigured_game_root_with_recorded_manifest(
    lifecycle_env: dict[str, Any],
) -> None:
    """Game removal refuses when deployment_root is None but a manifest records game_root."""
    from dunamodmanager.core.config import AppConfig
    from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
    from dunamodmanager.core.plugins.registry import GamePluginRegistry
    from dunamodmanager.core.services.game_removal import GameRemovalOptions, remove_game

    db: DatabaseManager = lifecycle_env["db"]
    tmp_path: Path = lifecycle_env["tmp_path"]
    game_dir: Path = lifecycle_env["game_dir"]

    config_dir = tmp_path / "cfg"
    bundled = tmp_path / "bundled"
    bundled.mkdir(parents=True, exist_ok=True)
    registry = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(bundled_dir=bundled, user_dir=config_dir / "plugins")
    )
    settings = AppConfig(config_dir=config_dir, registry=registry)
    settings.data_dir = tmp_path / "rem_data"
    settings.cache_dir = tmp_path / "cache"
    settings.staging_root = tmp_path / "rem_staging"
    settings.downloaded_mods_root = tmp_path / "rem_downloads"
    settings.db_path = db.db_path
    for d in (
        settings.data_dir,
        settings.cache_dir,
        settings.staging_root,
        settings.downloaded_mods_root,
    ):
        d.mkdir(parents=True, exist_ok=True)

    legacy_plugin = BaseGamePlugin(
        game_id="legacy_game",
        domain_name="legacy_game",
        display_name="Legacy Game",
        deployment_root=None,
    )
    registry.save_plugin(legacy_plugin)

    mod_dir = settings.staging_root / "legacy_game" / "staged_mod"
    mod_dir.mkdir(parents=True, exist_ok=True)
    uid = _allocate_mod_uid(db, "legacy_game", "701")
    DeploymentManifest(
        uid,
        "legacy.zip",
        [DeploymentRecord("legacy.bin", "copy", target_root="game_root")],
        deployment_root=str(game_dir),
    ).save(mod_dir / ".dmm_manifest.json")

    with pytest.raises(OSError, match="unconfigured"):
        remove_game(
            registry,
            settings,
            db,
            "legacy_game",
            GameRemovalOptions(staging=True, deployed=True),
        )
    assert mod_dir.is_dir() and (mod_dir / ".dmm_manifest.json").is_file()


def test_append_only_jsonl_journal_replays_with_truncated_tail_and_skips_corrupt_interior(
    lifecycle_env: dict[str, Any],
) -> None:
    """Append-only journals tolerate a truncated tail line and refuse corrupt interior lines."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]

    # 1. Valid journal with a truncated trailing append line replays prior complete entries.
    target = game_dir / "item.dat"
    backup = game_dir / ".dmm_rollback_item"
    backup.write_text("original", encoding="utf-8")
    target.write_text("new", encoding="utf-8")
    b_st = backup.lstat()

    journal = DurableLifecycleJournal.create("test_game", "uid-1", "enable", db_path=db.db_path)
    assert journal.journal_path.suffix == ".jsonl"
    journal.record_entry(
        path=target,
        backup=backup,
        backup_inode=(b_st.st_dev, b_st.st_ino),
        backup_mode_type=stat.S_IFMT(b_st.st_mode),
        content_backup=None,
        content_backup_inode=None,
        directory=False,
        renamed_dir_backup=False,
        dest_root=game_dir.resolve(),
    )
    # Simulate abrupt termination mid-append on a subsequent record.
    with journal.journal_path.open("ab") as fh:
        fh.write(b'{"op":"entry","entry":{"path":"trun')
    journal.release_active()

    assert recover_interrupted_lifecycle_journals("test_game", db=db) == 1
    assert target.read_text(encoding="utf-8") == "original"
    assert not backup.exists()
    assert not journal.journal_path.exists()

    # 2. Corrupt interior line prevents unsafe partial replay and retains the journal.
    target2 = game_dir / "item2.dat"
    target2.write_text("keep_until_safe", encoding="utf-8")
    journal2 = DurableLifecycleJournal.create("test_game", "uid-2", "enable", db_path=db.db_path)
    with journal2.journal_path.open("ab") as fh:
        fh.write(b"{corrupt interior line\n")
        fh.write(
            json.dumps(
                {
                    "op": "entry",
                    "entry": {
                        "path": str(target2),
                        "backup": None,
                        "backup_inode": None,
                        "backup_mode_type": None,
                        "content_backup": None,
                        "content_backup_inode": None,
                        "directory": False,
                        "renamed_dir_backup": False,
                        "dest_root": str(game_dir.resolve()),
                    },
                }
            ).encode("utf-8")
            + b"\n"
        )
    journal2.release_active()

    assert recover_interrupted_lifecycle_journals("test_game", db=db) == 0
    assert target2.read_text(encoding="utf-8") == "keep_until_safe"
    assert journal2.journal_path.exists()


def test_legacy_json_lifecycle_journal_remains_recoverable(
    lifecycle_env: dict[str, Any],
) -> None:
    """Pre-existing single-object .json lifecycle journals still recover cleanly."""
    db: DatabaseManager = lifecycle_env["db"]
    data_dir: Path = lifecycle_env["data_dir"]
    game_dir: Path = lifecycle_env["game_dir"]

    target = game_dir / "legacy.dat"
    backup = game_dir / ".dmm_rollback_legacy"
    backup.write_text("before", encoding="utf-8")
    target.write_text("after", encoding="utf-8")
    b_st = backup.lstat()

    jdir = data_dir / "lifecycle_journals" / "test_game"
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / ".dmm_lifecycle_txn_legacytest.json"
    jpath.write_text(
        json.dumps(
            {
                "version": 1,
                "txn_id": "legacytest",
                "game_domain": "test_game",
                "mod_uid": "uid-legacy",
                "operation": "enable",
                "phase": "prepared",
                "db_path": str(db.db_path.resolve()),
                "db_rows": {},
                "entries": [
                    {
                        "path": str(target),
                        "backup": str(backup),
                        "backup_inode": [b_st.st_dev, b_st.st_ino],
                        "backup_mode_type": stat.S_IFMT(b_st.st_mode),
                        "content_backup": None,
                        "content_backup_inode": None,
                        "directory": False,
                        "renamed_dir_backup": False,
                        "dest_root": str(game_dir.resolve()),
                    }
                ],
                "new_parents": [],
                "created_originals": [],
                "pending_original_removals": [],
                "retained_backups": [],
            }
        ),
        encoding="utf-8",
    )

    assert recover_interrupted_lifecycle_journals("test_game", db=db) == 1
    assert target.read_text(encoding="utf-8") == "before"
    assert not jpath.exists()


def test_indexed_manifest_provider_lookup_tracks_non_active_manifests_and_updates(
    lifecycle_env: dict[str, Any],
) -> None:
    """Indexed sibling lookup still catches non-active on-disk manifests and honors updates."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_a, mod_a = _create_staged_mod(
        db,
        staging_root,
        provider_id="801",
        title="ModA",
        file_name="a.zip",
        files={"shared.dat": "payload_a"},
        status=ModStatus.NEEDS_REPAIR,
    )
    uid_b, mod_b = _create_staged_mod(
        db,
        staging_root,
        provider_id="802",
        title="ModB",
        file_name="b.zip",
        files={"shared.dat": "payload_b"},
        status=ModStatus.ENABLED,
    )
    dest = game_dir / "shared.dat"
    dest.write_text("payload_a", encoding="utf-8")
    from dunamodmanager.core.utils.fs import compute_file_sha256

    sha_a = compute_file_sha256(dest)
    manifest_a_path = mod_a / ".dmm_manifest.json"
    manifest_a = DeploymentManifest(
        uid_a,
        "a.zip",
        [
            DeploymentRecord(
                "shared.dat",
                "copy",
                source_rel_path="shared.dat",
                sha256=sha_a,
                target_root="game_root",
                physical_root=str(game_dir.resolve()),
            )
        ],
        deployment_root=str(game_dir.resolve()),
    )
    manifest_a.save(manifest_a_path)

    with ConflictService(db) as conflict_service, conflict_service.manifest_provider_index_scope():
        # Detected even though ModA is NEEDS_REPAIR (not active in DB).
        assert _has_other_manifest_provider(
            game_dir.resolve(),
            "shared.dat",
            mod_b,
            conflict_service=conflict_service,
            game_id="test_game",
            profile_id="default",
            target_root_id="game_root",
            mod_uid=uid_b,
            destination=dest,
            require_live_ownership=True,
        )
        # Edited destination fails live-ownership verification even when indexed.
        dest.write_text("user_edit", encoding="utf-8")
        assert not _has_other_manifest_provider(
            game_dir.resolve(),
            "shared.dat",
            mod_b,
            conflict_service=conflict_service,
            game_id="test_game",
            profile_id="default",
            target_root_id="game_root",
            mod_uid=uid_b,
            destination=dest,
            require_live_ownership=True,
        )
        # Updating the manifest on disk and invalidating updates the index immediately.
        manifest_a_path.unlink()
        conflict_service.invalidate_manifest(manifest_a_path)
        assert not _has_other_manifest_provider(
            game_dir.resolve(),
            "shared.dat",
            mod_b,
            conflict_service=conflict_service,
            game_id="test_game",
            profile_id="default",
            target_root_id="game_root",
            mod_uid=uid_b,
            destination=dest,
            require_live_ownership=False,
        )


def test_disable_without_original_backup_avoids_sibling_manifest_scans(
    lifecycle_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Disabling unique files without preserved originals does not scan sibling manifests."""
    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="symlink"))

    uid_a, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="811",
        title="UniqueA",
        file_name="ua.zip",
        files={f"unique_{i}.dat": f"data_{i}" for i in range(5)},
    )
    uid_b, _ = _create_staged_mod(
        db,
        staging_root,
        provider_id="812",
        title="UniqueB",
        file_name="ub.zip",
        files={"other.dat": "other"},
    )
    manager = ModManager(db=db)
    request.addfinalizer(manager.close)
    manager.enable_mods_batch(
        "test_game",
        [(uid_a, "UniqueA", "ua.zip"), (uid_b, "UniqueB", "ub.zip")],
    )

    from dunamodmanager.core import staging as staging_mod

    orig_check = staging_mod._has_other_manifest_provider
    calls = 0

    def counting_check(*args: Any, **kwargs: Any) -> bool:
        nonlocal calls
        calls += 1
        return orig_check(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(staging_mod, "_has_other_manifest_provider", counting_check)
        manager.disable_mods_batch(
            "test_game",
            [(uid_a, "UniqueA", "ua.zip"), (uid_b, "UniqueB", "ub.zip")],
        )

    assert calls == 0


def test_recover_all_lifecycle_journals_normalizes_lock_domain(
    lifecycle_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Journal recovery locks under canonical normalized game_domain while reading sanitized dir."""
    from contextlib import contextmanager

    from dunamodmanager.core import deployment_lock as dl_mod
    from dunamodmanager.core.game_domain import get_game_domain
    from dunamodmanager.core.staging import recover_all_lifecycle_journals

    db: DatabaseManager = lifecycle_env["db"]
    data_dir: Path = lifecycle_env["data_dir"]
    game_dir: Path = lifecycle_env["game_dir"]

    raw_domain = "My Test Game!"
    expected_lock_domain = get_game_domain(raw_domain)
    assert expected_lock_domain != "my_test_game_"

    target = game_dir / "norm.dat"
    backup = game_dir / ".dmm_rollback_norm"
    backup.write_text("before", encoding="utf-8")
    target.write_text("after", encoding="utf-8")
    b_st = backup.lstat()

    jdir = data_dir / "lifecycle_journals" / "my_test_game_"
    jdir.mkdir(parents=True, exist_ok=True)
    jpath = jdir / ".dmm_lifecycle_txn_norm.json"
    jpath.write_text(
        json.dumps(
            {
                "version": 1,
                "txn_id": "norm",
                "game_domain": raw_domain,
                "mod_uid": "uid-norm",
                "operation": "enable",
                "phase": "prepared",
                "db_path": str(db.db_path.resolve()),
                "db_rows": {},
                "entries": [
                    {
                        "path": str(target),
                        "backup": str(backup),
                        "backup_inode": [b_st.st_dev, b_st.st_ino],
                        "backup_mode_type": stat.S_IFMT(b_st.st_mode),
                        "content_backup": None,
                        "content_backup_inode": None,
                        "directory": False,
                        "renamed_dir_backup": False,
                        "dest_root": str(game_dir.resolve()),
                    }
                ],
                "new_parents": [],
                "created_originals": [],
                "pending_original_removals": [],
                "retained_backups": [],
            }
        ),
        encoding="utf-8",
    )

    locked_domains: list[str] = []

    @contextmanager
    def record_lock(domain: str, **_kwargs: Any) -> Any:
        locked_domains.append(domain)
        yield

    monkeypatch.setattr(dl_mod, "hold_deployment_lock", record_lock)
    assert recover_all_lifecycle_journals(db) == 1
    assert locked_domains == [expected_lock_domain]
    assert target.read_text(encoding="utf-8") == "before"
    assert not jpath.exists()


def test_delete_active_mod_refuses_offline_root_and_flags_needs_repair(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """Deleting an active mod or file with an offline deployment root keeps staging and DB."""
    import shutil

    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    downloads_root: Path = lifecycle_env["downloads_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_mod, mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="901",
        title="ActiveMod",
        file_name="active_mod.zip",
        files={"a.dat": "payload_a"},
        status=ModStatus.ENABLED,
    )
    _write_zip(downloads_root / "active_mod.zip", {"a.dat": "payload_a"})
    manifest = DeploymentManifest(
        uid_mod,
        "active_mod.zip",
        [
            DeploymentRecord(
                "a.dat",
                "copy",
                source_rel_path="a.dat",
                target_root="game_root",
                physical_root=str(game_dir.resolve()),
            )
        ],
        deployment_root=str(game_dir.resolve()),
    )
    manifest.save(mod_dir / ".dmm_manifest.json")

    uid_file, file_mod_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="902",
        title="ActiveFile",
        file_name="active_file.zip",
        files={"b.dat": "payload_b"},
        status=ModStatus.ENABLED,
    )
    _write_zip(downloads_root / "active_file.zip", {"b.dat": "payload_b"})
    file_manifest = DeploymentManifest(
        uid_file,
        "active_file.zip",
        [
            DeploymentRecord(
                "b.dat",
                "copy",
                source_rel_path="b.dat",
                target_root="game_root",
                physical_root=str(game_dir.resolve()),
            )
        ],
        deployment_root=str(game_dir.resolve()),
    )
    file_manifest.save(file_mod_dir / ".dmm_manifest.json")

    shutil.rmtree(game_dir)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    with pytest.raises(FileNotFoundError, match="Deployment root is unavailable"):
        manager.mod_service.delete_local_mod(
            "test_game", uid_mod, title="ActiveMod", trigger_cleanup=False
        )
    assert mod_dir.exists()
    assert db.get_local_file_status("test_game", "active_mod.zip") == ModStatus.NEEDS_REPAIR

    with pytest.raises(FileNotFoundError, match="Deployment root is unavailable"):
        manager.delete_local_file(
            "test_game", "active_file.zip", mod_uid=uid_file, title="ActiveFile"
        )
    assert file_mod_dir.exists()
    assert db.get_local_file_status("test_game", "active_file.zip") == ModStatus.NEEDS_REPAIR


def test_delete_inactive_mod_and_isolated_tool_succeed_when_root_offline(
    lifecycle_env: dict[str, Any],
    request: pytest.FixtureRequest,
) -> None:
    """Inactive mods and isolated tools without deployed game_root files still delete offline."""
    import shutil

    from dunamodmanager.core.models.tool import Tool, ToolDeploymentStrategy, ToolRunnerType

    db: DatabaseManager = lifecycle_env["db"]
    game_dir: Path = lifecycle_env["game_dir"]
    staging_root: Path = lifecycle_env["staging_root"]
    downloads_root: Path = lifecycle_env["downloads_root"]
    plugin_registry.register(_make_plugin(game_dir, strategy="copy"))

    uid_inactive, inactive_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="911",
        title="InactiveMod",
        file_name="inactive.zip",
        files={"i.dat": "payload_i"},
        status=ModStatus.DISABLED,
    )
    _write_zip(downloads_root / "inactive.zip", {"i.dat": "payload_i"})

    uid_tool, tool_dir = _create_staged_mod(
        db,
        staging_root,
        provider_id="912",
        title="IsolatedTool",
        file_name="tool.zip",
        files={"tool.exe": "bin"},
        status=ModStatus.ACTIVE_TOOL,
    )
    _write_zip(downloads_root / "tool.zip", {"tool.exe": "bin"})
    db.tools.save_tool(
        Tool(
            tool_id="tool_iso",
            game_id="test_game",
            name="Isolated Tool",
            executable_path=str(tool_dir / "tool.exe"),
            mod_uid=uid_tool,
            runner_type=ToolRunnerType.NATIVE,
            deployment_strategy=ToolDeploymentStrategy.ISOLATED,
        )
    )

    shutil.rmtree(game_dir)

    manager = ModManager(db=db)
    request.addfinalizer(manager.close)

    manager.mod_service.delete_local_mod(
        "test_game", uid_inactive, title="InactiveMod", trigger_cleanup=False
    )
    assert not inactive_dir.exists()
    with db.get_connection() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND file_name = ?",
                ("test_game", "inactive.zip"),
            ).fetchone()
            is None
        )

    manager.mod_service.delete_local_mod(
        "test_game", uid_tool, title="IsolatedTool", trigger_cleanup=False
    )
    assert not tool_dir.exists()
    with db.get_connection() as conn:
        assert (
            conn.execute(
                "SELECT 1 FROM local_files WHERE game_id = ? AND file_name = ?",
                ("test_game", "tool.zip"),
            ).fetchone()
            is None
        )
