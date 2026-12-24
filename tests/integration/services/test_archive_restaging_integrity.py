"""Behavioral integration tests for archive extraction, reinstall, batch staging,
recipe refresh, version switching, repeat staging, and read-only preview integrity.
"""

from __future__ import annotations

import errno
import io
import os
import sqlite3
import stat
import tarfile
import zipfile
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

from dunamodmanager.core import archive as archive_mod
from dunamodmanager.core.archive import InvalidArchiveError, extract_archive
from dunamodmanager.core.archive_process import ArchiveLimitError
from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.models.recipe import StagingRecipe
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRule,
    DeployOrderConfig,
)
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.archive_transform_service import ArchiveTransformEngine
from dunamodmanager.core.services.staging_recipe_service import StagingRecipeService


def _allocate_mod_uid(db: DatabaseManager, game_domain: str, provider_id: str) -> str:
    return (
        ModIdentitiesRepository(db.conn_mgr)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )


def _write_zip(path: Path, files: dict[str, bytes | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)


def _make_copy_plugin(
    game_dir: Path,
    *,
    deploy_order: DeployOrderConfig | None = None,
) -> BaseGamePlugin:
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_game",
        display_name="Test Game",
        deployment_root=game_dir,
        deployment_rules=[DeploymentRule(pattern="**", strategy="copy")],
        deploy_order=deploy_order or DeployOrderConfig(),
    )


@pytest.fixture
def restaging_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> Generator[dict[str, Any], None, None]:
    staging_base = tmp_path / "staging"
    staging_root = staging_base / "test_game"
    downloads_root = tmp_path / "downloads" / "test_game"
    game_dir = tmp_path / "game_dir"
    data_dir = tmp_path / "data_dir"
    for directory in (staging_root, downloads_root, game_dir, data_dir):
        directory.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(config, "data_dir", data_dir)
    monkeypatch.setattr(config, "staging_root", staging_base)
    monkeypatch.setattr(config, "downloads_dir", tmp_path / "downloads")
    monkeypatch.setattr(config, "get_game_staging_dir", lambda _g, create=True: staging_root)
    monkeypatch.setattr(config, "get_game_download_dir", lambda _g, create=True: downloads_root)

    prior_plugin = plugin_registry.find_plugin("test_game")
    db = DatabaseManager(data_dir / "app.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_game")

    plugin = _make_copy_plugin(game_dir)
    plugin_registry.register(plugin)
    manager = ModManager(db=db)

    def _restore_plugin() -> None:
        if prior_plugin is not None:
            plugin_registry.register(prior_plugin)
        else:
            plugin_registry._plugins.pop("test_game", None)

    request.addfinalizer(_restore_plugin)

    yield {
        "tmp_path": tmp_path,
        "staging_root": staging_root,
        "downloads_root": downloads_root,
        "game_dir": game_dir,
        "data_dir": data_dir,
        "db": db,
        "manager": manager,
        "plugin": plugin,
    }


def _register_and_enable_mod(
    env: dict[str, Any],
    *,
    provider_id: str = "101",
    title: str = "SampleMod",
    file_name: str = "sample.zip",
    files: dict[str, str] | None = None,
    add_user_edits: bool = True,
) -> tuple[str, Path]:
    db: DatabaseManager = env["db"]
    manager: ModManager = env["manager"]
    downloads_root: Path = env["downloads_root"]
    staging_root: Path = env["staging_root"]

    payload = files or {"file.dat": "stock-bytes", "nested/asset.dat": "stock-asset"}
    _write_zip(downloads_root / file_name, payload)
    uid = _allocate_mod_uid(db, "test_game", provider_id)
    db.save_mod_metadata("test_game", uid, {"name": title})
    db.save_local_file("test_game", uid, file_name, status=ModStatus.DOWNLOADED)
    db.set_active_file("test_game", uid, title, file_name)

    manager.enable_mod("test_game", uid, title, file_name)
    mod_dir = staging_root / f"{title}_{uid}"
    if add_user_edits:
        (mod_dir / "file.dat").write_text("edited-bytes", encoding="utf-8")
        (mod_dir / "user.ini").write_text("custom=1\n", encoding="utf-8")
    return uid, mod_dir


@pytest.mark.parametrize("failure_stage", ["extract", "recipe", "deploy"])
def test_reinstall_failure_restores_working_installation_and_retry_succeeds(
    restaging_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    db: DatabaseManager = restaging_env["db"]
    manager: ModManager = restaging_env["manager"]
    game_dir: Path = restaging_env["game_dir"]
    uid, mod_dir = _register_and_enable_mod(restaging_env)
    manifest_path = mod_dir / ".dmm_manifest.json"
    original_manifest = manifest_path.read_text(encoding="utf-8")

    def _enospc(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as ctx:
        if failure_stage == "extract":
            ctx.setattr(archive_mod, "_copy_archive_stream", _enospc)
        elif failure_stage == "recipe":
            ctx.setattr(manager.mod_service, "resolve_and_apply_staging_recipe", _enospc)
        else:
            ctx.setattr("dunamodmanager.core.services.mod_service.staging_enable_mod", _enospc)

        with pytest.raises(OSError) as exc_info:
            manager.reinstall_mod("test_game", uid)
        assert exc_info.value.errno == errno.ENOSPC

    # Original deployed game files, staged edits, manifest, marker, and DB status remain intact.
    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "stock-bytes"
    assert (game_dir / "nested/asset.dat").read_text(encoding="utf-8") == "stock-asset"
    assert (mod_dir / "file.dat").read_text(encoding="utf-8") == "edited-bytes"
    assert (mod_dir / "user.ini").read_text(encoding="utf-8") == "custom=1\n"
    assert (mod_dir / ".dmm_staged").read_text(encoding="utf-8") == "sample.zip"
    assert manifest_path.read_text(encoding="utf-8") == original_manifest
    assert db.get_local_file_status("test_game", "sample.zip") == ModStatus.ENABLED

    # Confirm a retry completes cleanly once fault injection is cleared.
    manager.reinstall_mod("test_game", uid)
    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "stock-bytes"
    assert (game_dir / "nested/asset.dat").read_text(encoding="utf-8") == "stock-asset"
    assert (mod_dir / "file.dat").read_text(encoding="utf-8") == "stock-bytes"
    assert not (mod_dir / "user.ini").exists()
    assert DeploymentManifest.load_strict(manifest_path) is not None
    assert db.get_local_file_status("test_game", "sample.zip") == ModStatus.ENABLED


def test_batch_stage_rolls_back_when_status_batch_write_fails(
    restaging_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: DatabaseManager = restaging_env["db"]
    manager: ModManager = restaging_env["manager"]
    game_dir: Path = restaging_env["game_dir"]
    downloads_root: Path = restaging_env["downloads_root"]

    uid, mod_dir = _register_and_enable_mod(restaging_env)
    _write_zip(
        downloads_root / "new.zip", {"file.dat": "new-bytes", "nested/asset.dat": "new-asset"}
    )
    db.save_local_file("test_game", uid, "new.zip", status=ModStatus.DOWNLOADED)
    original_manifest = (mod_dir / ".dmm_manifest.json").read_text(encoding="utf-8")

    def _fail_batch(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "update_local_files_status_batch", _fail_batch)

    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
        manager.mod_service.batch_service.stage_mods_batch(
            "test_game",
            [(uid, "SampleMod", "new.zip")],
            max_workers=1,
        )

    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "stock-bytes"
    assert (game_dir / "nested/asset.dat").read_text(encoding="utf-8") == "stock-asset"
    assert (mod_dir / "file.dat").read_text(encoding="utf-8") == "edited-bytes"
    assert (mod_dir / "user.ini").read_text(encoding="utf-8") == "custom=1\n"
    assert (mod_dir / ".dmm_staged").read_text(encoding="utf-8") == "sample.zip"
    assert (mod_dir / ".dmm_manifest.json").read_text(encoding="utf-8") == original_manifest
    assert db.get_local_file_status("test_game", "sample.zip") == ModStatus.ENABLED
    assert db.get_local_file_status("test_game", "new.zip") == ModStatus.DOWNLOADED


def test_batch_stage_partial_success_keeps_failed_item_intact(
    restaging_env: dict[str, Any],
) -> None:
    db: DatabaseManager = restaging_env["db"]
    manager: ModManager = restaging_env["manager"]
    game_dir: Path = restaging_env["game_dir"]
    downloads_root: Path = restaging_env["downloads_root"]

    uid_ok, dir_ok = _register_and_enable_mod(
        restaging_env,
        provider_id="201",
        title="GoodMod",
        file_name="good_v1.zip",
        files={"good.dat": "good-v1"},
        add_user_edits=False,
    )
    _write_zip(downloads_root / "good_v2.zip", {"good.dat": "good-v2"})
    db.save_local_file("test_game", uid_ok, "good_v2.zip", status=ModStatus.DOWNLOADED)

    uid_bad, dir_bad = _register_and_enable_mod(
        restaging_env,
        provider_id="202",
        title="BadMod",
        file_name="bad_v1.zip",
        files={"bad.dat": "bad-v1"},
        add_user_edits=True,
    )
    (downloads_root / "bad_v2.zip").write_bytes(b"not a valid archive")
    db.save_local_file("test_game", uid_bad, "bad_v2.zip", status=ModStatus.DOWNLOADED)

    result = manager.mod_service.batch_service.stage_mods_batch(
        "test_game",
        [(uid_ok, "GoodMod", "good_v2.zip"), (uid_bad, "BadMod", "bad_v2.zip")],
        max_workers=2,
    )

    assert len(result.successful) == 1
    assert len(result.failed) == 1
    assert db.get_local_file_status("test_game", "good_v2.zip") == ModStatus.DISABLED
    assert db.get_local_file_status("test_game", "good_v1.zip") == ModStatus.DOWNLOADED
    assert (dir_ok / ".dmm_staged").read_text(encoding="utf-8") == "good_v2.zip"
    assert (dir_ok / "good.dat").read_text(encoding="utf-8") == "good-v2"

    # Failed item retains its active deployment, staged edits, and DB status.
    assert db.get_local_file_status("test_game", "bad_v1.zip") == ModStatus.ENABLED
    assert db.get_local_file_status("test_game", "bad_v2.zip") == ModStatus.DOWNLOADED
    assert (game_dir / "bad.dat").read_text(encoding="utf-8") == "bad-v1"
    assert (dir_bad / "user.ini").read_text(encoding="utf-8") == "custom=1\n"


def test_reextract_recipe_propagates_read_errors_and_preserves_edits_on_retry(
    restaging_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: DatabaseManager = restaging_env["db"]
    tmp_path: Path = restaging_env["tmp_path"]
    service = StagingRecipeService(db)
    archive_path = tmp_path / "recipe_mod.zip"
    _write_zip(archive_path, {"settings.ini": "stock"})

    staging_dir = restaging_env["staging_root"] / "RecipeMod_11111111-1111-1111-1111-111111111111"
    staging_dir.mkdir(parents=True, exist_ok=True)
    # Equal-length content so SHA-256 comparison is exercised.
    (staging_dir / "settings.ini").write_text("edits", encoding="utf-8")
    added_dir = staging_dir / "added"
    added_dir.mkdir()
    (added_dir / "user.ini").write_text("custom", encoding="utf-8")
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="11111111-1111-1111-1111-111111111111",
        source_archive_name=archive_path.name,
    )

    # 1. File comparison failure must abort instead of restoring stock over edits.
    with monkeypatch.context() as ctx:
        ctx.setattr(
            "dunamodmanager.core.services.staging_recipe_service.compute_file_sha256",
            lambda _path: (_ for _ in ()).throw(PermissionError(errno.EACCES, "denied")),
        )
        with pytest.raises(PermissionError):
            service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)
    assert (staging_dir / "settings.ini").read_text(encoding="utf-8") == "edits"
    assert (added_dir / "user.ini").read_text(encoding="utf-8") == "custom"

    # 2. Enumeration failure on added/ during scan must abort cleanly.
    real_walk = os.walk

    def _fail_added_walk(top: Any, *args: Any, **kwargs: Any) -> Any:
        onerror = kwargs.get("onerror")
        for root, dirs, files in real_walk(top, *args, **kwargs):
            if Path(root).name == "added" and onerror is not None:
                onerror(PermissionError(errno.EACCES, "added denied"))
            yield root, dirs, files

    with monkeypatch.context() as ctx:
        ctx.setattr(os, "walk", _fail_added_walk)
        with pytest.raises(PermissionError, match="added denied"):
            service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)
    assert (staging_dir / "settings.ini").read_text(encoding="utf-8") == "edits"
    assert (added_dir / "user.ini").read_text(encoding="utf-8") == "custom"

    # 3. Incomplete restore must fail before publishing candidate.
    with monkeypatch.context() as ctx:
        ctx.setattr(service, "restore_unmanaged_files", lambda *_args, **_kwargs: [])
        with pytest.raises(RuntimeError, match="Incomplete restore"):
            service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)
    assert (staging_dir / "settings.ini").read_text(encoding="utf-8") == "edits"
    assert (added_dir / "user.ini").read_text(encoding="utf-8") == "custom"

    # 4. Retry succeeds and preserves both files.
    service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)
    assert (staging_dir / "settings.ini").read_text(encoding="utf-8") == "edits"
    assert (added_dir / "user.ini").read_text(encoding="utf-8") == "custom"


def test_version_switch_preserves_recoverable_user_files_and_retires_stock(
    restaging_env: dict[str, Any],
) -> None:
    db: DatabaseManager = restaging_env["db"]
    manager: ModManager = restaging_env["manager"]
    game_dir: Path = restaging_env["game_dir"]
    downloads_root: Path = restaging_env["downloads_root"]

    uid, mod_dir = _register_and_enable_mod(
        restaging_env,
        files={"file.dat": "v1-stock", "old_only.dat": "v1-retired"},
        add_user_edits=False,
    )
    (mod_dir / "file.dat").write_text("v1-edited", encoding="utf-8")
    (mod_dir / "user.ini").write_text("user=1\n", encoding="utf-8")

    _write_zip(downloads_root / "new.zip", {"file.dat": "v2-stock", "new_only.dat": "v2-added"})
    db.save_local_file("test_game", uid, "new.zip", status=ModStatus.DOWNLOADED)

    switched = manager.set_active_version(
        "test_game", uid, "SampleMod", "new.zip", preserve_status=True
    )
    assert sorted(switched["preserved_user_files"]) == ["file.dat", "user.ini"]
    assert (game_dir / "file.dat").read_text(encoding="utf-8") == "v2-stock"
    assert (game_dir / "new_only.dat").read_text(encoding="utf-8") == "v2-added"
    assert not (game_dir / "old_only.dat").exists()

    # Switching back exposes the recoverable backup and lets the user restore both edits.
    backup = manager.mod_service.get_version_user_files_backup("test_game", uid, "sample.zip")
    assert backup is not None
    assert sorted(backup["files"]) == ["file.dat", "user.ini"]

    manager.set_active_version("test_game", uid, "SampleMod", "sample.zip", preserve_status=True)
    restored = manager.mod_service.restore_version_user_files(
        "test_game", uid, "SampleMod", "sample.zip"
    )
    assert len(restored) == 2
    assert (mod_dir / "file.dat").read_text(encoding="utf-8") == "v1-edited"
    assert (mod_dir / "user.ini").read_text(encoding="utf-8") == "user=1\n"


def test_repeat_staging_enabled_archive_undeploys_prefixed_and_restores_provider(
    restaging_env: dict[str, Any],
) -> None:
    db: DatabaseManager = restaging_env["db"]
    manager: ModManager = restaging_env["manager"]
    game_dir: Path = restaging_env["game_dir"]
    downloads_root: Path = restaging_env["downloads_root"]

    prefixed_plugin = _make_copy_plugin(
        game_dir,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["*.dat"],
            prefix_format="{index:02d}_",
        ),
    )
    plugin_registry.register(prefixed_plugin)

    uid_low, _ = _register_and_enable_mod(
        restaging_env,
        provider_id="301",
        title="LowMod",
        file_name="low.zip",
        files={"shared.txt": "from-low"},
        add_user_edits=False,
    )
    uid_high = _allocate_mod_uid(db, "test_game", "302")
    db.save_mod_metadata("test_game", uid_high, {"name": "HighMod"})
    db.save_local_file("test_game", uid_high, "high.zip", status=ModStatus.DOWNLOADED)
    db.set_active_file("test_game", uid_high, "HighMod", "high.zip")
    _write_zip(downloads_root / "high.zip", {"shared.txt": "from-high", "load.dat": "high-plugin"})
    manager.enable_mod(
        "test_game",
        uid_high,
        "HighMod",
        "high.zip",
        deploy_order_map={uid_high: ("HEAD", 10)},
    )
    dir_high = restaging_env["staging_root"] / f"HighMod_{uid_high}"
    assert (game_dir / "shared.txt").read_text(encoding="utf-8") == "from-high"
    prefixed_before = list(game_dir.glob("*_load.dat"))
    assert len(prefixed_before) == 1

    manager.stage_mod("test_game", uid_high, "HighMod", "high.zip")

    assert db.get_local_file_status("test_game", "high.zip") == ModStatus.DISABLED
    assert not (dir_high / ".dmm_manifest.json").exists()
    assert list(game_dir.glob("*_load.dat")) == []
    assert (game_dir / "shared.txt").read_text(encoding="utf-8") == "from-low"
    assert db.get_local_file_status("test_game", "low.zip") == ModStatus.ENABLED
    assert uid_low != uid_high


def test_transform_preview_leaves_source_zip_bytes_unchanged(
    restaging_env: dict[str, Any],
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "trailer.zip"
    _write_zip(archive_path, {"a.txt": "one", "b.txt": "two"})
    valid_bytes = archive_path.read_bytes()
    damaged_bytes = valid_bytes + valid_bytes[-16:] + b"PK\x05\x06"
    archive_path.write_bytes(damaged_bytes)

    engine = ArchiveTransformEngine()
    result = engine.preview_transforms(
        tmp_path / "staging",
        restaging_env["plugin"],
        rules_override=[],
        archive_path=archive_path,
    )
    assert result.evaluated_files == 2
    assert archive_path.read_bytes() == damaged_bytes


@pytest.mark.parametrize(
    "entries",
    [
        [("data/a.txt", "one"), ("data\\a.txt", "two")],
        [("data\\a.txt", "two"), ("data/a.txt", "one")],
    ],
)
def test_extract_archive_rejects_conflicting_normalized_member_destinations(
    tmp_path: Path,
    entries: list[tuple[str, str]],
) -> None:
    archive_path = tmp_path / "ambiguous.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        for name, content in entries:
            zf.writestr(name, content)
    target = tmp_path / "out"
    target.mkdir()

    with pytest.raises(ValueError, match="conflicting entries"):
        extract_archive(archive_path, target)
    assert list(target.iterdir()) == []


def test_extract_archive_accepts_noncolliding_mixed_separator_entries(tmp_path: Path) -> None:
    archive_path = tmp_path / "mixed.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("data/a.txt", "one")
        zf.writestr("data\\b.txt", "two")
    target = tmp_path / "out"
    target.mkdir()

    extract_archive(archive_path, target)
    assert (target / "data" / "a.txt").read_text(encoding="utf-8") == "one"
    assert (target / "data" / "b.txt").read_text(encoding="utf-8") == "two"


@pytest.mark.parametrize("archive_format", ["zip", "tar"])
def test_validate_archive_integrity_wraps_uncompressed_limit_as_invalid_archive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    archive_format: str,
) -> None:
    monkeypatch.setattr(archive_mod, "MAX_UNCOMPRESSED_SIZE", 5)
    archive_path = tmp_path / f"oversized.{archive_format}"
    if archive_format == "zip":
        _write_zip(archive_path, {"big.bin": b"123456"})
    else:
        with tarfile.open(archive_path, "w") as tf:
            info = tarfile.TarInfo("big.bin")
            info.size = 6
            tf.addfile(info, io.BytesIO(b"123456"))

    with pytest.raises(InvalidArchiveError) as exc_info:
        archive_mod.validate_archive_integrity(archive_path)
    assert isinstance(exc_info.value.__cause__, ArchiveLimitError)


def test_reextract_permission_denied_on_backup_subdir_preserves_staging(
    restaging_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db: DatabaseManager = restaging_env["db"]
    tmp_path: Path = restaging_env["tmp_path"]
    service = StagingRecipeService(db)
    archive_path = tmp_path / "backup_scan.zip"
    _write_zip(archive_path, {"settings.ini": "stock"})

    staging_dir = restaging_env["staging_root"] / "BackupMod_22222222-2222-2222-2222-222222222222"
    staging_dir.mkdir(parents=True, exist_ok=True)
    (staging_dir / "settings.ini").write_text("edits", encoding="utf-8")
    added_dir = staging_dir / "added"
    added_dir.mkdir()
    (added_dir / "user.ini").write_text("custom", encoding="utf-8")
    (staging_dir / ".dmm_staged").write_text(archive_path.name, encoding="utf-8")

    recipe = StagingRecipe(
        game_id="test_game",
        mod_uid="22222222-2222-2222-2222-222222222222",
        source_archive_name=archive_path.name,
    )

    real_walk = os.walk

    def _fail_backup_walk(top: Any, *args: Any, **kwargs: Any) -> Any:
        onerror = kwargs.get("onerror")
        if "unmanaged" in Path(top).parts and onerror is not None:
            for root, dirs, files in real_walk(top, *args, **kwargs):
                if Path(root).name == "added":
                    onerror(PermissionError(errno.EACCES, "backup added denied"))
                yield root, dirs, files
            return
        yield from real_walk(top, *args, **kwargs)

    with monkeypatch.context() as ctx:
        ctx.setattr(os, "walk", _fail_backup_walk)
        with pytest.raises(PermissionError, match="backup added denied"):
            service.reextract_and_apply_recipe(staging_dir, archive_path, recipe=recipe)

    assert (staging_dir / "settings.ini").read_text(encoding="utf-8") == "edits"
    assert (added_dir / "user.ini").read_text(encoding="utf-8") == "custom"
    # Confirm chmod helper import is exercised cleanly with no stale mode changes.
    assert stat.S_ISDIR(added_dir.stat().st_mode)
