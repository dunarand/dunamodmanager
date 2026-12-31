"""Shared ModManager test-environment factory for batch integration and controller tests."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from dunamodmanager.core.config import config
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.manager import ModManager
from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentRule
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.staging import get_mod_staging_dir


def build_batch_manager_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request):
    """Build an isolated ModManager environment with real SQLite DB, staging, and downloads."""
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
