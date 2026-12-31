import os
import signal
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.events import GamePluginsChanged, event_bus
from dunamodmanager.core.models.enums import ModStatus
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeploymentRule,
    DeployOrderConfig,
    TargetRootConfig,
)
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry
from dunamodmanager.core.plugins.strategies import compute_file_sha256
from dunamodmanager.core.services import game_removal_journal
from dunamodmanager.core.services.game_removal import GameRemovalOptions, remove_game


@pytest.fixture
def game_library(tmp_path: Path, isolated_db: DatabaseManager):
    config_dir = tmp_path / "config"
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    registry = GamePluginRegistry(
        overlay_loader=PluginOverlayLoader(bundled_dir=bundled, user_dir=config_dir / "plugins")
    )
    settings = AppConfig(config_dir=config_dir, registry=registry)
    settings.staging_root = tmp_path / "staging"
    settings.downloaded_mods_root = tmp_path / "downloads"
    deployment = tmp_path / "installation"
    deployment.mkdir()
    game = BaseGamePlugin("test_game", "test_game", "Test Game", deployment_root=deployment)
    registry.save_plugin(game)
    return registry, settings, isolated_db, game


@pytest.mark.parametrize(
    "options",
    [
        GameRemovalOptions(),
        GameRemovalOptions(staging=True),
        GameRemovalOptions(downloads=True, prune_database=True),
        GameRemovalOptions(deployed=True),
        GameRemovalOptions(staging=True, downloads=True, deployed=True, prune_database=True),
    ],
)
def test_remove_game_respects_cleanup_choices(game_library, options: GameRemovalOptions):
    registry, settings, db, game = game_library
    domain = game.domain_name
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "mod.bin"
    source.write_bytes(b"mod content")
    archive = settings.downloaded_mods_root / game.game_id / "download.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive content")
    assert game.deployment_root is not None
    deployed = game.deployment_root / source.name
    deployed.symlink_to(source)
    replaced = game.deployment_root / "replaced.bin"
    replaced.write_bytes(b"external replacement")

    identity = db.identities.get_or_create_offsite_reference(domain, "test_mod")
    db.save_local_file(domain, identity.mod_uid, archive.name, status=ModStatus.ENABLED)
    db.profiles.create_profile(domain, "custom", "Custom")
    other = db.identities.get_or_create_offsite_reference("other_game", "other_mod")
    DeploymentManifest(
        identity.mod_uid,
        archive.name,
        [
            DeploymentRecord(deployed.name, "symlink"),
            DeploymentRecord(replaced.name, "copy", source.name, compute_file_sha256(source)),
        ],
    ).save(stage / ".dmm_manifest.json")

    assert remove_game(registry, settings, db, domain, options) is True

    assert registry.find_plugin(domain) is None
    assert source.exists() is not options.staging
    assert archive.exists() is not options.downloads
    assert (stage / ".dmm_manifest.json").exists() is not (options.staging or options.deployed)
    assert replaced.read_bytes() == b"external replacement"
    if options.deployed:
        assert not deployed.exists() and not deployed.is_symlink()
    else:
        assert deployed.read_bytes() == b"mod content"
        assert deployed.is_symlink() is not options.staging
    assert (db.identities.get(identity.mod_uid) is None) is options.prune_database
    assert db.identities.get(other.mod_uid) == other
    assert bool(db.profiles.get_profiles(domain)) is not options.prune_database


def test_remove_game_keeps_unrelated_files_in_custom_staging(game_library, tmp_path: Path):
    registry, settings, db, game = game_library
    staging = tmp_path / "custom_staging"
    mod_dir = staging / "mod"
    mod_dir.mkdir(parents=True)
    (mod_dir / ".dmm_staged").write_text("archive.zip")
    unrelated = staging / "personal"
    unrelated.mkdir()
    (unrelated / "file").write_text("keep")
    game = replace(game, staging_root=staging)
    registry.save_plugin(game)
    identity = db.identities.get_or_create_offsite_reference(game.domain_name, "staged_mod")
    db.save_local_file(game.domain_name, identity.mod_uid, "archive.zip", status=ModStatus.STAGED)

    remove_game(registry, settings, db, game.domain_name, GameRemovalOptions(staging=True))

    assert not mod_dir.exists()
    assert (unrelated / "file").read_text() == "keep"


def test_remove_game_rolls_back_files_configuration_and_database_on_failure(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    overlay = registry.overlay_loader.user_dir / f"{domain}.yaml"
    original_yaml = overlay.read_bytes()
    archive = settings.downloaded_mods_root / domain / "mod.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"download")
    identity = db.identities.get_or_create_offsite_reference(domain, "test_mod")
    db.save_local_file(domain, identity.mod_uid, archive.name, status=ModStatus.DOWNLOADED)
    prune = db.prune_game

    def fail_prune(game_domain: str) -> None:
        prune(game_domain)
        raise PermissionError("database write failed")

    monkeypatch.setattr(db, "prune_game", fail_prune)
    with pytest.raises(PermissionError):
        remove_game(
            registry, settings, db, domain, GameRemovalOptions(downloads=True, prune_database=True)
        )

    assert registry.find_plugin(domain) == game
    assert overlay.read_bytes() == original_yaml
    assert archive.read_bytes() == b"download"
    assert db.identities.get(identity.mod_uid) == identity


def test_remove_game_rejects_symlinked_storage(game_library, tmp_path: Path):
    registry, settings, db, game = game_library
    domain = game.domain_name
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.zip").write_bytes(b"keep")
    settings.downloaded_mods_root.mkdir()
    link = settings.downloaded_mods_root / domain
    link.symlink_to(external, target_is_directory=True)

    with pytest.raises(NotADirectoryError):
        remove_game(registry, settings, db, domain, GameRemovalOptions(downloads=True))

    assert link.is_symlink()
    assert (external / "keep.zip").read_bytes() == b"keep"
    assert registry.find_plugin(domain) == game


def test_remove_game_rejects_storage_containing_the_database(game_library):
    registry, settings, _, game = game_library
    downloads = settings.downloaded_mods_root / game.game_id
    downloads.mkdir(parents=True)
    db_path = downloads / "test.sqlite"
    with closing(DatabaseManager(db_path)) as db, pytest.raises(ValueError):
        remove_game(registry, settings, db, game.domain_name, GameRemovalOptions(downloads=True))

    assert db_path.is_file()
    assert registry.find_plugin(game.domain_name) == game


def test_remove_game_rejects_corrupt_deployment_record(game_library):
    registry, settings, db, game = game_library
    stage = settings.staging_root / game.game_id / "mod"
    stage.mkdir(parents=True)
    (stage / ".dmm_manifest.json").write_text('{"deployed_files":')
    archive = settings.downloaded_mods_root / game.game_id / "download.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive content")

    with pytest.raises(ValueError):
        remove_game(
            registry,
            settings,
            db,
            game.domain_name,
            GameRemovalOptions(staging=True, downloads=True, deployed=True),
        )

    assert stage.is_dir()
    assert archive.is_file()
    assert registry.find_plugin(game.domain_name) == game


def test_remove_game_reports_backup_cleanup_failure(game_library, monkeypatch: pytest.MonkeyPatch):
    registry, settings, db, game = game_library
    archive = settings.downloaded_mods_root / game.game_id / "download.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive content")
    identity = db.identities.get_or_create_offsite_reference(game.domain_name, "test_mod")
    db.save_local_file(
        game.domain_name, identity.mod_uid, archive.name, status=ModStatus.DOWNLOADED
    )

    orig_unlink = Path.unlink

    def fail_backup_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.startswith(".dmm_rollback_"):
            raise PermissionError(f"Cannot erase {self}")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_backup_unlink)
    complete = remove_game(
        registry, settings, db, game.domain_name, GameRemovalOptions(downloads=True)
    )

    assert complete is False
    assert registry.find_plugin(game.domain_name) is None
    assert not archive.exists()
    (retained_archive,) = settings.downloaded_mods_root.glob("*/.dmm_rollback_*")
    assert retained_archive.read_bytes() == b"archive content"


def test_remove_game_skips_unresolvable_declared_target_roots_and_cleans_independent_root(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    independent_docs = tmp_path / "independent_docs"
    independent_docs.mkdir()
    configured = replace(
        game,
        deployment_root=None,
        steam_app_id="999999999",
        target_roots={
            "proton_docs": TargetRootConfig(
                id="proton_docs",
                label="Proton Docs",
                proton_path="drive_c/users/steamuser/Documents",
            ),
            "custom_docs": TargetRootConfig(
                id="custom_docs",
                label="Custom Docs",
                path=str(independent_docs),
            ),
        },
    )
    registry.save_plugin(configured)

    stage = settings.staging_root / configured.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source_docs = stage / "note.txt"
    source_docs.write_text("note", encoding="utf-8")
    source_proton = stage / "save.dat"
    source_proton.write_text("save", encoding="utf-8")
    deployed_docs = independent_docs / "note.txt"
    deployed_docs.symlink_to(source_docs)

    identity = db.identities.get_or_create_offsite_reference(configured.domain_name, "test_mod")
    DeploymentManifest(
        identity.mod_uid,
        "archive.zip",
        [
            DeploymentRecord("note.txt", "symlink", target_root="custom_docs"),
            DeploymentRecord("save.dat", "symlink", target_root="proton_docs"),
            DeploymentRecord("legacy.bin", "symlink", target_root="game_root"),
        ],
    ).save(stage / ".dmm_manifest.json")

    assert (
        remove_game(
            registry,
            settings,
            db,
            configured.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )
        is True
    )
    assert registry.find_plugin(configured.domain_name) is None
    assert not deployed_docs.exists() and not deployed_docs.is_symlink()
    assert not stage.exists()


def test_remove_game_rejects_unknown_target_root(game_library):
    registry, settings, db, game = game_library
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    (stage / "mod.bin").write_bytes(b"data")
    identity = db.identities.get_or_create_offsite_reference(game.domain_name, "test_mod")
    DeploymentManifest(
        identity.mod_uid,
        "archive.zip",
        [DeploymentRecord("mod.bin", "symlink", target_root="unknown_target")],
    ).save(stage / ".dmm_manifest.json")

    with pytest.raises(ValueError, match="Cannot resolve deployment target"):
        remove_game(
            registry,
            settings,
            db,
            game.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )

    assert stage.is_dir()
    assert registry.find_plugin(game.domain_name) == game


def test_remove_game_enforces_manifest_containment_guards(game_library, tmp_path: Path):
    registry, settings, db, game = game_library
    external = tmp_path / "external_secret.txt"
    external.write_text("keep secret", encoding="utf-8")

    # Symlinked manifest is rejected
    stage = settings.staging_root / game.game_id / "mod_symlink_manifest"
    stage.mkdir(parents=True)
    (stage / ".dmm_manifest.json").symlink_to(external)
    with pytest.raises(ValueError, match="regular file"):
        remove_game(
            registry,
            settings,
            db,
            game.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )
    assert external.read_text(encoding="utf-8") == "keep secret"
    assert registry.find_plugin(game.domain_name) == game

    # Traversal in rel_path is rejected
    (stage / ".dmm_manifest.json").unlink()
    outside_target = tmp_path / "outside.txt"
    outside_target.write_text("untouched", encoding="utf-8")
    (stage / "mod.bin").write_bytes(b"payload")
    identity = db.identities.get_or_create_offsite_reference(game.domain_name, "test_mod")
    DeploymentManifest(
        identity.mod_uid,
        "archive.zip",
        [DeploymentRecord("../outside.txt", "symlink", source_rel_path="mod.bin")],
    ).save(stage / ".dmm_manifest.json")

    with pytest.raises(ValueError, match="path traversal|outside its target"):
        remove_game(
            registry,
            settings,
            db,
            game.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )
    assert outside_target.read_text(encoding="utf-8") == "untouched"
    assert registry.find_plugin(game.domain_name) == game

    # Traversal in source_rel_path is rejected
    DeploymentManifest(
        identity.mod_uid,
        "archive.zip",
        [DeploymentRecord("mod.bin", "symlink", source_rel_path="../../external_secret.txt")],
    ).save(stage / ".dmm_manifest.json")

    with pytest.raises(ValueError, match="path traversal|outside staging"):
        remove_game(
            registry,
            settings,
            db,
            game.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )
    assert external.read_text(encoding="utf-8") == "keep secret"
    assert registry.find_plugin(game.domain_name) == game


def test_remove_game_deletes_unmodified_copy_and_retires_legacy_deployments(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    assert game.deployment_root is not None
    extra_root = tmp_path / "extra_root"
    extra_root.mkdir()
    configured = replace(
        game,
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="prefix_rename",
            target_patterns=["*.pak"],
        ),
        target_roots={
            "extra": TargetRootConfig(id="extra", label="Extra", path=str(extra_root)),
        },
        deployment_rules=[DeploymentRule(pattern="*.txt", strategy="symlink", target_root="extra")],
    )
    registry.save_plugin(configured)

    # Manifest mod with an unmodified copy
    copy_stage = settings.staging_root / configured.game_id / "copy_mod"
    copy_stage.mkdir(parents=True)
    copy_src = copy_stage / "config.ini"
    copy_src.write_bytes(b"original config")
    deployed_copy = game.deployment_root / "config.ini"
    deployed_copy.write_bytes(b"original config")
    identity = db.identities.get_or_create_offsite_reference(configured.domain_name, "copy_mod")
    DeploymentManifest(
        identity.mod_uid,
        "copy.zip",
        [DeploymentRecord("config.ini", "copy", "config.ini", compute_file_sha256(copy_src))],
    ).save(copy_stage / ".dmm_manifest.json")

    # Legacy no-manifest mod with deploy-order renamed symlink and target-root symlink
    legacy_stage = settings.staging_root / configured.game_id / "legacy_mod"
    legacy_stage.mkdir(parents=True)
    (legacy_stage / ".dmm_staged").write_text("legacy.zip", encoding="utf-8")
    pak_src = legacy_stage / "patch.pak"
    pak_src.write_bytes(b"pak data")
    renamed_pak = game.deployment_root / "0001_patch.pak"
    renamed_pak.symlink_to(pak_src)
    extra_src = legacy_stage / "readme.txt"
    extra_src.write_text("hello", encoding="utf-8")
    deployed_extra = extra_root / "readme.txt"
    deployed_extra.symlink_to(extra_src)

    assert (
        remove_game(
            registry,
            settings,
            db,
            configured.domain_name,
            GameRemovalOptions(staging=True, deployed=True),
        )
        is True
    )
    assert not deployed_copy.exists()
    assert not renamed_pak.exists() and not renamed_pak.is_symlink()
    assert not deployed_extra.exists() and not deployed_extra.is_symlink()


def test_remove_game_downgrades_deployed_statuses_when_staging_and_db_kept(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    mod_identity = db.identities.get_or_create_offsite_reference(domain, "mod_a")
    tool_identity = db.identities.get_or_create_offsite_reference(domain, "tool_a")
    staged_identity = db.identities.get_or_create_offsite_reference(domain, "mod_b")
    db.save_local_file(domain, mod_identity.mod_uid, "mod_a.zip", status=ModStatus.ENABLED)
    db.save_local_file(domain, tool_identity.mod_uid, "tool_a.zip", status=ModStatus.ACTIVE_TOOL)
    db.save_local_file(domain, staged_identity.mod_uid, "mod_b.zip", status=ModStatus.STAGED)

    # Verify rollback on DB failure
    orig_mark = db.mark_deployed_mods_disabled

    def fail_mark(game_id: str) -> None:
        orig_mark(game_id)
        raise PermissionError("db write blocked")

    monkeypatch.setattr(db, "mark_deployed_mods_disabled", fail_mark)
    with pytest.raises(PermissionError):
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(deployed=True, staging=False, prune_database=False),
        )
    assert db.get_local_file_status(domain, "mod_a.zip") == ModStatus.ENABLED
    assert db.get_local_file_status(domain, "tool_a.zip") == ModStatus.ACTIVE_TOOL
    assert registry.find_plugin(domain) == game

    monkeypatch.setattr(db, "mark_deployed_mods_disabled", orig_mark)
    assert (
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(deployed=True, staging=False, prune_database=False),
        )
        is True
    )
    assert db.get_local_file_status(domain, "mod_a.zip") == ModStatus.DISABLED
    assert db.get_local_file_status(domain, "tool_a.zip") == ModStatus.DISABLED
    assert db.get_local_file_status(domain, "mod_b.zip") == ModStatus.STAGED


def test_remove_game_storage_overlap_guards_and_bundled_only_error(game_library, tmp_path: Path):
    registry, settings, db, game = game_library
    domain = game.domain_name

    # Staging / downloads overlap
    overlap_dir = settings.downloaded_mods_root / game.game_id
    (overlap_dir / "mod").mkdir(parents=True)
    overlapping_game = replace(game, staging_root=overlap_dir)
    registry.save_plugin(overlapping_game)
    with pytest.raises(ValueError, match="overlap"):
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(staging=True, downloads=True),
        )

    # Cross-game overlap
    other = BaseGamePlugin(
        "other_game", "other_game", "Other Game", deployment_root=tmp_path / "other_install"
    )
    registry.save_plugin(other)
    other_staging = settings.staging_root / other.game_id
    other_staging.mkdir(parents=True)
    cross_game = replace(game, staging_root=other_staging)
    registry.save_plugin(cross_game)
    with pytest.raises(ValueError, match="overlaps"):
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(staging=True),
        )

    # Deployment target inside removals
    nested_target = settings.staging_root / game.game_id / "nested_target_dir"
    nested_stage = settings.staging_root / game.game_id / "mod_dir"
    nested_target.mkdir(parents=True)
    nested_stage.mkdir(parents=True)
    (nested_stage / ".dmm_staged").write_text("mod.zip", encoding="utf-8")
    nested_game = replace(
        game,
        staging_root=None,
        target_roots={
            "nested": TargetRootConfig(id="nested", label="Nested", path=str(nested_target))
        },
    )
    registry.save_plugin(nested_game)
    with pytest.raises(ValueError, match="deployment target"):
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(staging=True),
        )

    # Bundled-only plugin without user overlay raises FileNotFoundError
    bundled_dir = registry.overlay_loader.bundled_dir / "bundled_game"
    bundled_dir.mkdir(parents=True)
    (bundled_dir / "game.yaml").write_text(
        yaml.safe_dump(
            {
                "game_id": "bundled_game",
                "domain_name": "bundled_game",
                "display_name": "Bundled Game",
            }
        ),
        encoding="utf-8",
    )
    registry.reload_all()
    with pytest.raises(FileNotFoundError):
        remove_game(registry, settings, db, "bundled_game", GameRemovalOptions())
    assert registry.find_plugin("bundled_game") is not None


def test_remove_game_full_rollback_restores_staging_deployed_downloads_db_and_events(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    overlay = registry.overlay_loader.user_dir / f"{domain}.yaml"
    original_yaml = overlay.read_bytes()

    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "mod.bin"
    source.write_bytes(b"mod payload")
    archive = settings.downloaded_mods_root / game.game_id / "download.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive payload")
    assert game.deployment_root is not None
    deployed = game.deployment_root / "mod.bin"
    deployed.symlink_to(source)

    identity = db.identities.get_or_create_offsite_reference(domain, "test_mod")
    db.save_local_file(domain, identity.mod_uid, archive.name, status=ModStatus.ENABLED)
    db.profiles.create_profile(domain, "custom", "Custom")
    DeploymentManifest(
        identity.mod_uid,
        archive.name,
        [DeploymentRecord("mod.bin", "symlink")],
    ).save(stage / ".dmm_manifest.json")

    events: list[GamePluginsChanged] = []
    event_bus.subscribe(GamePluginsChanged, events.append)
    try:
        orig_prune = db.prune_game

        def fail_prune(game_domain: str) -> None:
            orig_prune(game_domain)
            raise PermissionError("database write failed")

        monkeypatch.setattr(db, "prune_game", fail_prune)
        full_options = GameRemovalOptions(
            staging=True, downloads=True, deployed=True, prune_database=True
        )
        with pytest.raises(PermissionError):
            remove_game(registry, settings, db, domain, full_options)

        assert events == []
        assert registry.find_plugin(domain) == game
        assert overlay.read_bytes() == original_yaml
        assert source.read_bytes() == b"mod payload"
        assert deployed.is_symlink() and deployed.resolve() == source.resolve()
        assert archive.read_bytes() == b"archive payload"
        assert db.identities.get(identity.mod_uid) == identity
        assert bool(db.profiles.get_profiles(domain))

        monkeypatch.setattr(db, "prune_game", orig_prune)
        assert remove_game(registry, settings, db, domain, full_options) is True
        assert events == [GamePluginsChanged(domain_name=domain, removed=True)]
    finally:
        event_bus.unsubscribe(GamePluginsChanged, events.append)


def test_remove_game_reports_overlay_backup_unlink_failure(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    orig_unlink = Path.unlink

    def fail_overlay_backup_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.parent == registry.overlay_loader.user_dir and self.name.startswith(
            ".dmm_rollback_"
        ):
            raise PermissionError(f"Cannot unlink {self}")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_overlay_backup_unlink)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions()) is False
    assert registry.find_plugin(domain) is None


@pytest.mark.parametrize(
    "when",
    [
        "before_commit",
        "after_commit",
        "after_copy",
        "edited_copy",
        "replacement",
        "unavailable",
        "workspace_created",
        "workspace_populated",
    ],
)
def test_game_removal_survives_process_death(game_library, tmp_path, when, monkeypatch, caplog):
    registry, settings, db, game = game_library
    domain = game.domain_name
    overlay = registry.overlay_loader.user_dir / f"{domain}.yaml"
    original_yaml = overlay.read_bytes()
    stage = settings.staging_root / domain / "staged_mod"
    stage.mkdir(parents=True)
    payload = stage / "mod.bin"
    payload.write_bytes(b"mod payload")
    archive = settings.downloaded_mods_root / domain / "download.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"archive payload")
    assert game.deployment_root is not None
    deployed = game.deployment_root / payload.name
    deployed.symlink_to(payload)
    save = game.deployment_root / "save.dat"
    save.write_bytes(b"unmanaged save")
    identity = db.identities.get_or_create_offsite_reference(domain, "test_mod")
    db.save_local_file(domain, identity.mod_uid, archive.name, status=ModStatus.ENABLED)
    DeploymentManifest(
        identity.mod_uid,
        archive.name,
        [DeploymentRecord(payload.name, "symlink")],
    ).save(stage / ".dmm_manifest.json")

    child = """
import os
import signal
import sys
from pathlib import Path
from dunamodmanager.core.config import AppConfig
from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.overlay import PluginOverlayLoader
from dunamodmanager.core.plugins.registry import GamePluginRegistry
from dunamodmanager.core.services.game_removal import (
    GameRemovalOptions, remove_game,
)

config_dir, bundled, database, staging, downloads = map(Path, sys.argv[1:6])
domain, action = sys.argv[6:8]
creating_workspace = action.startswith("workspace_")
registry = GamePluginRegistry(
    overlay_loader=PluginOverlayLoader(bundled_dir=bundled, user_dir=config_dir / "plugins")
)
settings = AppConfig(config_dir=config_dir, registry=registry)
settings.staging_root = staging
settings.downloaded_mods_root = downloads
db = DatabaseManager(database)
prune = db.prune_game
settings.active_game_id = domain

def kill_before_commit(game_domain):
    prune(game_domain)
    os.kill(os.getpid(), signal.SIGKILL)

def kill_before_refresh():
    os.kill(os.getpid(), signal.SIGKILL)

mkdir = Path.mkdir

def kill_after_workspace_creation(path, *args, **kwargs):
    mkdir(path, *args, **kwargs)
    if path.name.startswith(".dmm_rollback_") and path.suffix == ".copy":
        os.kill(os.getpid(), signal.SIGKILL)

if action == "after_commit":
    registry.reload_all = kill_before_refresh
elif creating_workspace:
    Path.mkdir = kill_after_workspace_creation
else:
    db.prune_game = kill_before_commit
remove_game(
    registry, settings, db, domain,
    GameRemovalOptions(
        staging=True, downloads=True,
        deployed=action not in ("after_copy", "edited_copy") and not creating_workspace,
        prune_database=True,
    ),
)
"""

    def run_child(action: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-c",
                child,
                str(settings.config_dir),
                str(registry.overlay_loader.bundled_dir),
                str(db.db_path),
                str(settings.staging_root),
                str(settings.downloaded_mods_root),
                domain,
                action,
            ],
            cwd=tmp_path,
            env={**os.environ, "XDG_STATE_HOME": str(tmp_path / "child-state")},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def run_recovery() -> str:
        from dunamodmanager.core.services.game_removal import recover_game_removal

        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "child-state"))
        rec_registry = GamePluginRegistry(
            overlay_loader=PluginOverlayLoader(
                bundled_dir=registry.overlay_loader.bundled_dir,
                user_dir=settings.config_dir / "plugins",
            )
        )
        rec_settings = AppConfig(config_dir=settings.config_dir, registry=rec_registry)
        rec_settings.staging_root = settings.staging_root
        rec_settings.downloaded_mods_root = settings.downloaded_mods_root
        rec_db = DatabaseManager(db.db_path)
        try:
            recover_game_removal(rec_registry, rec_settings, rec_db)
            return rec_settings.get_active_game_id()
        finally:
            rec_db.close()

    result = run_child(when)
    assert result.returncode == -signal.SIGKILL, result.stderr
    assert not overlay.exists()
    workspace_created = when.startswith("workspace_")
    assert archive.is_file() is workspace_created
    assert deployed.is_symlink() is workspace_created
    assert payload.is_file() is workspace_created
    unrelated = game.deployment_root / ".dmm_rollback_unrelated.copy"
    if when in ("after_copy", "edited_copy"):
        assert deployed.read_bytes() == b"mod payload"
    elif workspace_created:
        (workspace,) = game.deployment_root.glob(".dmm_rollback_*.copy")
        assert workspace.is_dir()
        assert not list(workspace.iterdir())
        unrelated.mkdir()
        if when == "workspace_populated":
            sentinel = workspace / "unmanaged"
            sentinel.write_bytes(b"independent content")
            with pytest.raises(RuntimeError, match="Backups retained"):
                run_recovery()
            assert sentinel.read_bytes() == b"independent content"
            sentinel.unlink()
    else:
        assert not os.path.lexists(deployed)
    assert bool(list(tmp_path.rglob(".dmm_rollback_*")))
    status = db.get_local_file_status(domain, archive.name)
    pruned = when == "after_commit"
    assert (db.identities.get(identity.mod_uid) is None) is pruned
    assert status == (ModStatus.DOWNLOADED if pruned else ModStatus.ENABLED)

    if when in ("replacement", "edited_copy"):
        deployed.write_bytes(b"independent replacement")
        with pytest.raises(RuntimeError, match="Backups retained"):
            run_recovery()
        assert deployed.read_bytes() == b"independent replacement"
        assert bool(list(tmp_path.rglob(".dmm_rollback_*")))
        deployed.unlink()
    if when == "unavailable":
        unavailable = tmp_path / "unavailable"
        settings.staging_root.rename(unavailable)
        settings.staging_root.mkdir()
        sentinel = settings.staging_root / "unmanaged"
        sentinel.write_bytes(b"independent filesystem")
        caplog.clear()
        with pytest.raises(RuntimeError, match="Backups retained"):
            run_recovery()
        assert "Game removal parent changed" in caplog.text
        assert sentinel.read_bytes() == b"independent filesystem"
        assert list(unavailable.glob(".dmm_rollback_*"))
        sentinel.unlink()
        settings.staging_root.rmdir()
        unavailable.rename(settings.staging_root)

    assert run_recovery() == ("" if pruned else domain)
    assert run_recovery() == ("" if pruned else domain)
    registry.reload_all()
    assert db.get_local_file_status(domain, archive.name) == status
    assert (db.identities.get(identity.mod_uid) is None) is pruned
    if when == "after_commit":
        assert registry.find_plugin(domain) is None
        assert not os.path.lexists(overlay)
        assert not archive.exists()
        assert not os.path.lexists(deployed)
    else:
        assert registry.find_plugin(domain) == game
        assert overlay.read_bytes() == original_yaml
        assert archive.read_bytes() == b"archive payload"
        assert (stage / ".dmm_manifest.json").is_file()
        assert deployed.is_symlink() and deployed.read_bytes() == b"mod payload"
    assert save.read_bytes() == b"unmanaged save"
    assert set(tmp_path.rglob(".dmm_rollback_*")) == ({unrelated} if workspace_created else set())
    assert not list(tmp_path.rglob(".dmm-removal-*"))


def test_downloads_only_removal_preserves_unrelated_files_and_nested_targets(
    game_library,
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    dl_dir = settings.downloaded_mods_root / game.game_id
    dl_dir.mkdir(parents=True)
    owned_archive = dl_dir / "sample.zip"
    owned_archive.write_bytes(b"owned archive")
    personal_note = dl_dir / "personal_notes.txt"
    personal_note.write_text("keep me", encoding="utf-8")

    identity = db.identities.get_or_create_offsite_reference(domain, "sample_mod")
    db.save_local_file(domain, identity.mod_uid, owned_archive.name, status=ModStatus.DOWNLOADED)

    # First verify a nested deployment target with zero staged mods refuses before mutation.
    nested_target = dl_dir / "nested_target"
    nested_target.mkdir()
    save_file = nested_target / "save.dat"
    save_file.write_bytes(b"save data")
    with_nested = replace(
        game,
        target_roots={
            "nested": TargetRootConfig(id="nested", label="Nested", path=str(nested_target))
        },
    )
    registry.save_plugin(with_nested)

    with pytest.raises(ValueError, match="deployment target"):
        remove_game(registry, settings, db, domain, GameRemovalOptions(downloads=True))
    assert owned_archive.read_bytes() == b"owned archive"
    assert personal_note.read_text(encoding="utf-8") == "keep me"
    assert save_file.read_bytes() == b"save data"
    assert registry.find_plugin(domain) == with_nested

    # Without the nested target, only the owned archive is removed.
    registry.save_plugin(game)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions(downloads=True)) is True
    assert not owned_archive.exists()
    assert personal_note.read_text(encoding="utf-8") == "keep me"


def test_display_name_collision_preserves_retained_library_and_cleans_owned_legacy_dir(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    second_deploy = tmp_path / "second_installation"
    second_deploy.mkdir()
    second = BaseGamePlugin(
        "second_game", "second_game", "Second Game", deployment_root=second_deploy
    )
    registry.save_plugin(second)

    second_dl = settings.downloaded_mods_root / second.domain_name
    second_dl.mkdir(parents=True)
    second_archive = second_dl / "second.zip"
    second_archive.write_bytes(b"second archive")
    second_uid = db.identities.get_or_create_offsite_reference(second.domain_name, "m2").mod_uid
    db.save_local_file(second.domain_name, second_uid, second_archive.name, ModStatus.DOWNLOADED)

    # Remove only the second game's config, retaining its library and DB records.
    assert remove_game(registry, settings, db, second.domain_name, GameRemovalOptions()) is True
    assert second_archive.is_file()

    # Collide the first game's display name with the retained second game's folder name.
    first_dl = settings.downloaded_mods_root / game.domain_name
    first_dl.mkdir(parents=True)
    first_archive = first_dl / "first.zip"
    first_archive.write_bytes(b"first archive")
    first_uid = db.identities.get_or_create_offsite_reference(game.domain_name, "m1").mod_uid
    db.save_local_file(game.domain_name, first_uid, first_archive.name, ModStatus.DOWNLOADED)
    colliding = replace(game, display_name=second.domain_name)
    registry.save_plugin(colliding)

    assert remove_game(registry, settings, db, game.domain_name, GameRemovalOptions(downloads=True))
    assert not first_archive.exists()
    assert second_archive.read_bytes() == b"second archive"
    assert db.get_local_file_status(second.domain_name, second_archive.name) == ModStatus.DOWNLOADED

    # A genuine legacy display-name folder belonging to a game is cleaned of owned archives.
    third_deploy = tmp_path / "third_installation"
    third_deploy.mkdir()
    third = BaseGamePlugin(
        "third_game", "third_game", "Legacy Third Title", deployment_root=third_deploy
    )
    registry.save_plugin(third)
    legacy_dl = settings.downloaded_mods_root / third.display_name
    legacy_dl.mkdir(parents=True)
    legacy_archive = legacy_dl / "third_owned.zip"
    legacy_archive.write_bytes(b"legacy archive")
    sibling = legacy_dl / "notes.txt"
    sibling.write_text("unrelated", encoding="utf-8")
    third_uid = db.identities.get_or_create_offsite_reference(third.domain_name, "m3").mod_uid
    db.save_local_file(third.domain_name, third_uid, legacy_archive.name, ModStatus.DOWNLOADED)

    assert remove_game(
        registry, settings, db, third.domain_name, GameRemovalOptions(downloads=True)
    )
    assert not legacy_archive.exists()
    assert sibling.read_text(encoding="utf-8") == "unrelated"


def test_offline_game_root_defers_staging_and_deployed_removal_until_reconnected(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    assert game.deployment_root is not None
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "mod.bin"
    source.write_bytes(b"exact mod bytes")
    deployed = game.deployment_root / "mod.bin"
    deployed.symlink_to(source)
    identity = db.identities.get_or_create_offsite_reference(domain, "mod_offline")
    db.save_local_file(domain, identity.mod_uid, "mod.zip", status=ModStatus.ENABLED)
    DeploymentManifest(
        identity.mod_uid,
        "mod.zip",
        [DeploymentRecord("mod.bin", "symlink")],
    ).save(stage / ".dmm_manifest.json")

    offline_game = tmp_path / "offline_installation"
    game.deployment_root.rename(offline_game)

    # Staging-only removal must refuse while game root is offline.
    with pytest.raises(OSError, match="unavailable"):
        remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True))
    assert source.read_bytes() == b"exact mod bytes"
    assert (stage / ".dmm_manifest.json").is_file()
    assert registry.find_plugin(domain) == game

    # Deployed-only removal must also refuse without retiring manifest or changing status.
    with pytest.raises(OSError, match="unavailable"):
        remove_game(registry, settings, db, domain, GameRemovalOptions(deployed=True))
    assert (stage / ".dmm_manifest.json").is_file()
    assert db.get_local_file_status(domain, "mod.zip") == ModStatus.ENABLED
    assert registry.find_plugin(domain) == game

    # Reconnect and retry staging-only: retained symlink becomes standalone copy with exact bytes.
    offline_game.rename(game.deployment_root)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True)) is True
    assert not source.exists()
    assert not deployed.is_symlink()
    assert deployed.read_bytes() == b"exact mod bytes"


def test_offline_staging_root_defers_deployed_removal_until_reconnected(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    assert game.deployment_root is not None
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "copy.bin"
    source.write_bytes(b"copy bytes")
    deployed = game.deployment_root / "copy.bin"
    deployed.write_bytes(b"copy bytes")
    identity = db.identities.get_or_create_offsite_reference(domain, "copy_offline")
    db.save_local_file(domain, identity.mod_uid, "copy.zip", status=ModStatus.ENABLED)
    DeploymentManifest(
        identity.mod_uid,
        "copy.zip",
        [DeploymentRecord("copy.bin", "copy", "copy.bin", compute_file_sha256(source))],
    ).save(stage / ".dmm_manifest.json")

    offline_staging = tmp_path / "offline_staging"
    settings.staging_root.rename(offline_staging)

    with pytest.raises(OSError, match="unavailable"):
        remove_game(registry, settings, db, domain, GameRemovalOptions(deployed=True))
    assert deployed.read_bytes() == b"copy bytes"
    assert db.get_local_file_status(domain, "copy.zip") == ModStatus.ENABLED
    assert registry.find_plugin(domain) == game

    offline_staging.rename(settings.staging_root)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions(deployed=True)) is True
    assert not deployed.exists()
    assert db.get_local_file_status(domain, "copy.zip") == ModStatus.DISABLED


def test_absent_individual_deployed_file_allows_removal_when_root_is_online(game_library):
    registry, settings, db, game = game_library
    domain = game.domain_name
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "gone.bin"
    source.write_bytes(b"payload")
    identity = db.identities.get_or_create_offsite_reference(domain, "absent_file")
    db.save_local_file(domain, identity.mod_uid, "gone.zip", status=ModStatus.ENABLED)
    DeploymentManifest(
        identity.mod_uid,
        "gone.zip",
        [DeploymentRecord("gone.bin", "symlink")],
    ).save(stage / ".dmm_manifest.json")

    assert (
        remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True, deployed=True))
        is True
    )
    assert not stage.exists()
    assert db.get_local_file_status(domain, "gone.zip") == ModStatus.DOWNLOADED


def test_removing_staging_and_deployed_downgrades_live_status_and_preserves_profiles(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    assert game.deployment_root is not None
    stage = settings.staging_root / game.game_id / "staged_mod"
    stage.mkdir(parents=True)
    source = stage / "mod.bin"
    source.write_bytes(b"payload")
    deployed = game.deployment_root / "mod.bin"
    deployed.symlink_to(source)
    archive = settings.downloaded_mods_root / game.game_id / "mod.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"zip bytes")

    identity = db.identities.get_or_create_offsite_reference(domain, "mod_status")
    db.save_local_file(domain, identity.mod_uid, archive.name, status=ModStatus.ENABLED)
    db.profiles.create_profile(domain, "default", "Default")
    db.profiles.save_profile_state(
        domain,
        "default",
        [
            {
                "mod_uid": identity.mod_uid,
                "file_name": archive.name,
                "status": str(ModStatus.ENABLED),
            }
        ],
    )
    DeploymentManifest(
        identity.mod_uid,
        archive.name,
        [DeploymentRecord("mod.bin", "symlink")],
    ).save(stage / ".dmm_manifest.json")

    # Failed commit restores status and files.
    orig_mark = game_removal_journal.GameRemovalJournal.mark_committed

    def fail_commit(self, aliases, *, selection_done: bool = False) -> None:
        raise PermissionError("commit failed")

    monkeypatch.setattr(game_removal_journal.GameRemovalJournal, "mark_committed", fail_commit)
    with pytest.raises(PermissionError):
        remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True, deployed=True))
    assert source.read_bytes() == b"payload"
    assert deployed.is_symlink() and deployed.resolve() == source.resolve()
    assert db.get_local_file_status(domain, archive.name) == ModStatus.ENABLED

    monkeypatch.setattr(game_removal_journal.GameRemovalJournal, "mark_committed", orig_mark)
    assert (
        remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True, deployed=True))
        is True
    )
    assert not source.exists()
    assert not os.path.lexists(deployed)
    assert archive.read_bytes() == b"zip bytes"

    # Verify status after reopening the database cleanly.
    with closing(DatabaseManager(db.db_path)) as reopened:
        assert reopened.get_local_file_status(domain, archive.name) == ModStatus.DOWNLOADED
        profile_states = reopened.profiles.get_profile_states(domain, "default")
        assert profile_states[0]["status"] == str(ModStatus.ENABLED)


@pytest.mark.parametrize("remove_staging", [False, True])
def test_pending_relink_recovery_settles_before_game_removal(
    game_library, monkeypatch: pytest.MonkeyPatch, remove_staging: bool
):
    import json

    from dunamodmanager.core import cleanup
    from dunamodmanager.core.config import config as global_config
    from dunamodmanager.core.services import relink_transaction

    registry, settings, db, game = game_library
    domain = game.domain_name
    assert game.deployment_root is not None
    monkeypatch.setattr(global_config, "staging_root", settings.staging_root)
    monkeypatch.setattr(global_config, "downloads_dir", settings.downloaded_mods_root)
    monkeypatch.setattr(global_config, "db_path", db.db_path)

    mod_a = settings.staging_root / domain / "mod_a"
    mod_a.mkdir(parents=True)
    src_a = mod_a / "a.bin"
    src_a.write_bytes(b"mod a")
    dep_a = game.deployment_root / "0001_a.bin"
    dep_a.symlink_to(src_a)
    bak_a = game.deployment_root / "0001_a.bin.dmm_bak"
    bak_a.symlink_to(src_a)
    uid_a = db.identities.get_or_create_offsite_reference(domain, "mod_a").mod_uid
    manifest_a = mod_a / ".dmm_manifest.json"
    DeploymentManifest(
        uid_a, "a.zip", [DeploymentRecord("0001_a.bin", "symlink", source_rel_path="a.bin")]
    ).save(manifest_a)
    manifest_bak = mod_a / ".dmm_manifest.json.dmm_bak"
    manifest_bak.write_text(manifest_a.read_text(encoding="utf-8"), encoding="utf-8")

    txn_path = mod_a / f"{relink_transaction.RELINK_TXN_PREFIX}op1.json"
    txn_path.write_text(
        json.dumps(
            {
                "version": 1,
                "op_id": "op1",
                "target_roots": [
                    {
                        "root": str(game.deployment_root),
                        "resolved": str(game.deployment_root.resolve()),
                    }
                ],
                "entry_backups": [{"target_path": str(dep_a), "backup_path": str(bak_a)}],
                "manifest_backups": [
                    {
                        "manifest_path": str(manifest_a),
                        "staging_dir": str(mod_a),
                        "staging_dir_resolved": str(mod_a.resolve()),
                        "backup_path": str(manifest_bak),
                        "prior_existed": True,
                    }
                ],
                "temp_files": [],
                "new_only_targets": [],
                "created_dirs": [],
            }
        ),
        encoding="utf-8",
    )

    assert (
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(staging=remove_staging, deployed=True),
        )
        is True
    )
    assert not os.path.lexists(dep_a)
    assert not os.path.lexists(bak_a)
    assert not txn_path.exists()

    # Two deferred cleanup passes must not resurrect deleted deployments.
    assert (
        cleanup.run_deferred_cleanup_pipeline(db, full_sweep=False)["relink_journals_recovered"]
        == 0
    )
    assert (
        cleanup.run_deferred_cleanup_pipeline(db, full_sweep=False)["relink_journals_recovered"]
        == 0
    )
    assert not os.path.lexists(dep_a)


def test_incomplete_relink_recovery_aborts_game_removal(game_library):
    from dunamodmanager.core.services import relink_transaction

    registry, settings, db, game = game_library
    domain = game.domain_name
    stage = settings.staging_root / domain / "mod_a"
    stage.mkdir(parents=True)
    source = stage / "a.bin"
    source.write_bytes(b"mod a")
    recovery = stage / f"{relink_transaction.RELINK_RECOVERY_PREFIX}op1.json"
    recovery.write_text('{"op_id": "op1"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="Incomplete relink recovery"):
        remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True, deployed=True))
    assert source.read_bytes() == b"mod a"
    assert recovery.is_file()
    assert registry.find_plugin(domain) == game


def test_custom_staging_preserves_unregistered_uuid_folder(game_library, tmp_path: Path):
    from uuid import uuid4

    registry, settings, db, game = game_library
    domain = game.domain_name
    custom_staging = tmp_path / "custom_staging"
    custom_staging.mkdir()

    unregistered = custom_staging / f"Notes_{uuid4()}"
    unregistered.mkdir()
    note_file = unregistered / "personal.txt"
    note_file.write_text("personal note", encoding="utf-8")

    unrelated = custom_staging / "unrelated"
    unrelated.mkdir()
    unrelated_file = unrelated / "keep.txt"
    unrelated_file.write_text("keep", encoding="utf-8")

    real_uid = db.identities.get_or_create_offsite_reference(domain, "real_mod").mod_uid
    db.save_local_file(domain, real_uid, "real.zip", status=ModStatus.STAGED)
    real_mod = custom_staging / f"RealMod_{real_uid}"
    real_mod.mkdir()
    (real_mod / ".dmm_staged").write_text("real.zip", encoding="utf-8")
    (real_mod / "data.bin").write_bytes(b"mod")

    configured = replace(game, staging_root=custom_staging)
    registry.save_plugin(configured)

    assert remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True)) is True
    assert not real_mod.exists()
    assert note_file.read_text(encoding="utf-8") == "personal note"
    assert unrelated_file.read_text(encoding="utf-8") == "keep"


def test_committed_backup_retry_preserves_added_backup_entries_and_new_live_data(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    stage_dir = settings.staging_root / domain
    mod_dir = stage_dir / "mod_a"
    mod_dir.mkdir(parents=True)
    file_a = mod_dir / "a.bin"
    file_b = mod_dir / "b.bin"
    file_a.write_bytes(b"alpha")
    file_b.write_bytes(b"beta")

    orig_unlink = Path.unlink
    failed_once = False

    def partial_erase(self: Path, missing_ok: bool = False) -> None:
        nonlocal failed_once
        if not failed_once and self.name == "b.bin" and ".dmm_rollback_" in str(self):
            failed_once = True
            raise PermissionError("simulated partial erase failure")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", partial_erase)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions(staging=True)) is False
    (backup_dir,) = settings.staging_root.glob(".dmm_rollback_*")
    assert not (backup_dir / "mod_a" / "a.bin").exists()
    assert (backup_dir / "mod_a" / "b.bin").read_bytes() == b"beta"

    # Recreate live directory with new data and add an unexpected file inside the backup.
    live_dir = settings.staging_root / domain
    live_dir.mkdir()
    live_file = live_dir / "new_live.bin"
    live_file.write_bytes(b"new live")
    added_backup_file = backup_dir / "mod_a" / "unexpected.bin"
    added_backup_file.write_bytes(b"preserve me")

    monkeypatch.setattr(Path, "unlink", orig_unlink)
    from dunamodmanager.core.services.game_removal import recover_game_removal

    recover_game_removal(registry, settings, db)
    assert added_backup_file.read_bytes() == b"preserve me"
    assert live_file.read_bytes() == b"new live"
    assert game_removal_journal.GameRemovalJournal(db).pending() is not None

    # After removing the unexpected addition, a clean retry completes and clears the journal.
    added_backup_file.unlink()
    recover_game_removal(registry, settings, db)
    assert not backup_dir.exists()
    assert live_file.read_bytes() == b"new live"
    assert game_removal_journal.GameRemovalJournal(db).pending() is None


def test_committed_cleanup_retry_preserves_reinstalled_active_game(
    game_library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    other_deploy = tmp_path / "other_installation"
    other_deploy.mkdir()
    other = BaseGamePlugin("other_game", "other_game", "Other Game", deployment_root=other_deploy)
    registry.save_plugin(other)
    settings.active_game_id = domain

    archive = settings.downloaded_mods_root / domain / "sample.zip"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"old")
    uid = db.identities.get_or_create_offsite_reference(domain, "m1").mod_uid
    db.save_local_file(domain, uid, archive.name, ModStatus.DOWNLOADED)

    orig_unlink = Path.unlink

    def fail_backup_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name.startswith(".dmm_rollback_"):
            raise PermissionError("retain backup")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail_backup_unlink)
    assert remove_game(registry, settings, db, domain, GameRemovalOptions(downloads=True)) is False
    assert registry.find_plugin(domain) is None

    # Reinstall the game, select it, and retry cleanup in a fresh recovery call.
    registry.save_plugin(game)
    settings.active_game_id = domain
    monkeypatch.setattr(Path, "unlink", orig_unlink)

    from dunamodmanager.core.services.game_removal import recover_game_removal

    recover_game_removal(registry, settings, db)
    assert settings.get_active_game_id() == domain
    assert game_removal_journal.GameRemovalJournal(db).pending() is None


def test_downloads_only_removal_marks_deleted_archives_uninstalled(game_library):
    registry, settings, db, game = game_library
    domain = game.domain_name
    dl_dir = settings.downloaded_mods_root / domain
    dl_dir.mkdir(parents=True)
    archive = dl_dir / "pack.zip"
    archive.write_bytes(b"zipbytes")
    uid = db.identities.get_or_create_offsite_reference(domain, "m_dl").mod_uid
    db.save_local_file(domain, uid, archive.name, ModStatus.DOWNLOADED)

    assert remove_game(registry, settings, db, domain, GameRemovalOptions(downloads=True)) is True
    assert not archive.exists()
    assert db.get_local_file_status(domain, archive.name) == ModStatus.UNINSTALLED


def test_downloads_and_deployed_without_staging_reconciles_both_statuses(game_library):
    registry, settings, db, game = game_library
    domain = game.domain_name
    assert game.deployment_root is not None
    dl_dir = settings.downloaded_mods_root / domain
    dl_dir.mkdir(parents=True)
    dl_only = dl_dir / "dl_only.zip"
    dl_only.write_bytes(b"dl")
    deployed_zip = dl_dir / "active.zip"
    deployed_zip.write_bytes(b"act")

    stage = settings.staging_root / game.game_id / "active_mod"
    stage.mkdir(parents=True)
    src = stage / "data.bin"
    src.write_bytes(b"payload")
    dest = game.deployment_root / "data.bin"
    dest.write_bytes(b"payload")

    uid_dl = db.identities.get_or_create_offsite_reference(domain, "m1").mod_uid
    uid_act = db.identities.get_or_create_offsite_reference(domain, "m2").mod_uid
    db.save_local_file(domain, uid_dl, dl_only.name, ModStatus.DOWNLOADED)
    db.save_local_file(domain, uid_act, deployed_zip.name, ModStatus.ENABLED)
    DeploymentManifest(
        uid_act,
        deployed_zip.name,
        [DeploymentRecord("data.bin", "copy")],
    ).save(stage / ".dmm_manifest.json")

    assert (
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(downloads=True, deployed=True, staging=False),
        )
        is True
    )
    assert db.get_local_file_status(domain, dl_only.name) == ModStatus.UNINSTALLED
    assert db.get_local_file_status(domain, deployed_zip.name) == ModStatus.DISABLED


def test_remove_game_removes_user_tools_yaml_and_cleans_empty_dir(game_library):
    from dunamodmanager.core.services.tool_config_loader import ToolConfigLoader

    registry, settings, db, game = game_library
    domain = game.domain_name
    user_plugins = registry.overlay_loader.user_dir
    domain_dir = user_plugins / domain
    domain_dir.mkdir(parents=True, exist_ok=True)
    tools_yaml = domain_dir / "tools.yaml"
    tools_yaml.write_text(
        yaml.safe_dump(
            {
                "tools": [
                    {
                        "id": "custom_tool",
                        "name": "Custom Tool",
                        "config": {"executable_path": "bin/tool.exe"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    alias_dir = user_plugins / "testgame"
    alias_dir.mkdir(parents=True, exist_ok=True)
    alias_tools = alias_dir / "tools.yaml"
    alias_tools.write_text(yaml.safe_dump({"tools": []}), encoding="utf-8")

    bundled = settings.config_dir / "bundled_tools"
    bundled.mkdir(parents=True, exist_ok=True)
    loader = ToolConfigLoader(bundled_dir=bundled, user_dir=user_plugins)
    loaded = loader.load_config(domain)
    assert any(t.id == "custom_tool" for t in loaded.tools)

    assert remove_game(registry, settings, db, domain, GameRemovalOptions()) is True
    assert not tools_yaml.exists()
    assert not alias_tools.exists()
    assert not domain_dir.exists()
    assert not alias_dir.exists()
    # Loader cache was invalidated and no longer returns the removed override.
    assert not loader.has_game_config(domain)
    assert loader.load_config(domain).tools == []


def test_remove_game_ignores_symlinks_escaping_user_plugins_for_tools_yaml(
    game_library, tmp_path: Path
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    user_plugins = registry.overlay_loader.user_dir
    outside_dir = tmp_path / "outside_tools"
    outside_dir.mkdir()
    outside_file = outside_dir / "tools.yaml"
    outside_file.write_text("sentinel: true\n", encoding="utf-8")

    # Symlinked alias directory pointing outside user_dir
    escaped_alias_dir = user_plugins / "testgame"
    escaped_alias_dir.symlink_to(outside_dir)

    # Regular directory with symlinked tools.yaml pointing outside user_dir
    domain_dir = user_plugins / domain
    domain_dir.mkdir(parents=True, exist_ok=True)
    escaped_tools_file = domain_dir / "tools.yaml"
    escaped_tools_file.symlink_to(outside_file)

    assert remove_game(registry, settings, db, domain, GameRemovalOptions()) is True
    assert outside_file.read_text(encoding="utf-8") == "sentinel: true\n"
    assert escaped_alias_dir.is_symlink()
    assert escaped_tools_file.is_symlink()


def test_remove_game_rollback_restores_user_tools_yaml(
    game_library, monkeypatch: pytest.MonkeyPatch
):
    registry, settings, db, game = game_library
    domain = game.domain_name
    user_plugins = registry.overlay_loader.user_dir
    domain_dir = user_plugins / domain
    domain_dir.mkdir(parents=True, exist_ok=True)
    tools_yaml = domain_dir / "tools.yaml"
    original_content = "tools: []\n"
    tools_yaml.write_text(original_content, encoding="utf-8")

    def fail_prune(_domain: str) -> None:
        raise RuntimeError("injected prune failure")

    monkeypatch.setattr(db, "prune_game", fail_prune)
    with pytest.raises(RuntimeError, match="injected prune failure"):
        remove_game(
            registry,
            settings,
            db,
            domain,
            GameRemovalOptions(prune_database=True),
        )

    assert tools_yaml.exists()
    assert tools_yaml.read_text(encoding="utf-8") == original_content
