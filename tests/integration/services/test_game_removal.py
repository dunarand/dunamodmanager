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

    def fail_erase(path: Path) -> None:
        raise PermissionError(f"Cannot erase {path}")

    monkeypatch.setattr(game_removal_journal.shutil, "rmtree", fail_erase)
    complete = remove_game(
        registry, settings, db, game.domain_name, GameRemovalOptions(downloads=True)
    )

    assert complete is False
    assert registry.find_plugin(game.domain_name) is None
    assert not archive.exists()
    (retained_archive,) = settings.downloaded_mods_root.glob("*/download.zip")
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
def test_game_removal_survives_process_death(game_library, tmp_path, when):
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
    GameRemovalOptions, recover_game_removal, remove_game,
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

if action == "recover":
    recover_game_removal(registry, settings, db)
    print(settings.get_active_game_id())
    sys.exit(0)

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
            failure = run_child("recover")
            assert failure.returncode != 0
            assert "Backups retained" in failure.stderr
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
        failure = run_child("recover")
        assert failure.returncode != 0
        assert "Backups retained" in failure.stderr
        assert deployed.read_bytes() == b"independent replacement"
        assert bool(list(tmp_path.rglob(".dmm_rollback_*")))
        deployed.unlink()
    if when == "unavailable":
        unavailable = tmp_path / "unavailable"
        settings.staging_root.rename(unavailable)
        settings.staging_root.mkdir()
        sentinel = settings.staging_root / "unmanaged"
        sentinel.write_bytes(b"independent filesystem")
        failure = run_child("recover")
        assert failure.returncode != 0
        assert "Game removal parent changed" in failure.stderr
        assert sentinel.read_bytes() == b"independent filesystem"
        assert list(unavailable.glob(".dmm_rollback_*"))
        sentinel.unlink()
        settings.staging_root.rmdir()
        unavailable.rename(settings.staging_root)

    result = run_child("recover")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ("" if pruned else domain)
    retry = run_child("recover")
    assert retry.returncode == 0, retry.stderr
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
