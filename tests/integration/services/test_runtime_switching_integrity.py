"""Behavioral integrity tests for runtime deployment switching before launch."""

from __future__ import annotations

import errno
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins import strategies as strategies_mod
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, TargetRootConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import CopyStrategy, HardlinkStrategy, SymlinkStrategy
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.manifest.sync_service import (
    ManifestSyncResult,
    ManifestSyncService,
    ManifestSyncStatus,
)
from dunamodmanager.core.services.runtime_deployment import (
    RuntimeInventoryError,
    sync_runtime_deployment,
)
from dunamodmanager.core.staging import DeploymentOwnershipError, stage_mod


@dataclass
class SwitchFixture:
    plugin: BaseGamePlugin
    game: Path
    steam: Path
    prefix: Path
    proton_data: Path
    native_data: Path
    stage: Path
    mod_uid: str
    module_id: str
    sync: ManifestSyncService

    def select_steam_tool(self, tool: str) -> None:
        config = self.steam / "config/config.vdf"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(
            '"InstallConfigStore" { "Software" { "Valve" { "Steam" {'
            f' "CompatToolMapping" {{ "{self.plugin.steam_app_id}" {{ "name" "{tool}" }} }}'
            " } } } }"
        )

    def install_depot(self, depot: str) -> None:
        manifest = self.steam / "steamapps" / f"appmanifest_{self.plugin.steam_app_id}.acf"
        manifest.write_text(
            f'"AppState" {{ "InstalledDepots" {{ "{depot}" {{ "manifest" "1" }} }} }}'
        )

    @property
    def native_mods(self) -> Path:
        return self.native_data / "Mods"

    @property
    def proton_mods(self) -> Path:
        return self.proton_data / "Mods"

    @property
    def manifest_path(self) -> Path:
        return self.stage / ".dmm_manifest.json"


def _make_switch_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    isolated_db,
    *,
    strategy: str = "copy",
    manifest_enabled: bool = False,
) -> SwitchFixture:
    home = tmp_path / "home"
    steam = home / ".local/share/Steam"
    game = steam / "steamapps/common/Test Game"
    (game / "bin").mkdir(parents=True)
    (game / "bin/play").write_text("#!/bin/sh\nexit 0\n")
    (game / "bin/play.exe").touch()
    prefix = steam / "steamapps/compatdata/101/pfx"
    proton_data = prefix / "drive_c/users/steamuser/AppData/Local/Test Studio/Test Game"
    proton_data.mkdir(parents=True)
    native_data = home / ".local/share/Test Studio/Test Game"
    manifest_rel = "Test Studio/Test Game/PlayerProfiles/Public/modsettings.lsx"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    plugin = BaseGamePlugin.from_dict(
        {
            "game_id": "Test Game",
            "display_name": "Test Game",
            "domain_name": "test_game",
            "deployment_root": str(game),
            "staging_root": str(tmp_path / "staged"),
            "steam_app_id": "101",
            "steam_native_depot": "103",
            "exe_names": ["bin/play", "bin/play.exe"],
            "launch_targets": [
                {"id": "steam", "name": "Steam", "runner": "steam", "default": True},
                {
                    "id": "proton",
                    "name": "Proton",
                    "runner": "proton",
                    "executable": "bin/play.exe",
                },
                {"id": "native", "name": "Native", "runner": "native", "executable": "bin/play"},
            ],
            "target_roots": {
                "user_mods": {
                    "label": "Mod directory",
                    "native_path": "$XDG_DATA_HOME/Test Studio/Test Game/Mods",
                    "proton_target": "proton_mods",
                },
                "proton_mods": {
                    "label": "Proton mod directory",
                    "path": "%LOCALAPPDATA%/Test Studio/Test Game/Mods",
                },
            },
            "deployment_rules": [
                {"pattern": "*.pak", "strategy": strategy, "target_root": "user_mods"},
                {"pattern": "info.json", "strategy": "ignore"},
            ],
            "deploy_order": {
                "enabled": manifest_enabled,
                "strategy": "lsx_manifest",
                "target_patterns": ["*.pak"],
                "proton_output_file": f"%LOCALAPPDATA%/{manifest_rel}",
                "native_output_file": f"$XDG_DATA_HOME/{manifest_rel}",
            },
        }
    )
    original_find = plugin_registry.find_plugin
    monkeypatch.setattr(
        plugin_registry,
        "find_plugin",
        lambda name: (
            plugin if name in (plugin.domain_name, plugin.game_id) else original_find(name)
        ),
    )
    mod_uid = isolated_db.identities.get_or_create(
        ProviderModReference(plugin.domain_name, ModSourceType.NEXUS, "1")
    ).mod_uid
    module_id = str(uuid4())
    stage = tmp_path / "staged" / mod_uid
    stage.mkdir(parents=True)
    (stage / ".dmm_staged").write_text("module.zip")
    (stage / "module.pak").write_bytes(b"fixture package")
    (stage / "info.json").write_text(
        json.dumps({"mods": [{"Name": "Test Module", "Folder": "TestModule", "UUID": module_id}]})
    )
    isolated_db.profiles.ensure_default_profile(plugin.domain_name)
    isolated_db.mods.save_local_file(plugin.domain_name, mod_uid, "module.zip", ModStatus.ENABLED)
    sync = ManifestSyncService(isolated_db)
    fixture = SwitchFixture(
        plugin, game, steam, prefix, proton_data, native_data, stage, mod_uid, module_id, sync
    )
    fixture.install_depot("103")
    return fixture


@pytest.fixture
def copy_install(tmp_path, monkeypatch, isolated_db):
    return _make_switch_fixture(tmp_path, monkeypatch, isolated_db, strategy="copy")


@pytest.mark.parametrize("tampered_bytes", [b"", b"corrupted replacement"])
def test_switch_blocks_truncated_or_substituted_staged_source(
    copy_install: SwitchFixture, isolated_db, tampered_bytes: bytes
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    native_file = install.native_mods / "module.pak"
    original_manifest = install.manifest_path.read_bytes()
    assert native_file.read_bytes() == b"fixture package"

    (install.stage / "module.pak").write_bytes(tampered_bytes)
    install.select_steam_tool("proton_experimental")

    with pytest.raises(DeploymentOwnershipError, match="digest"):
        sync_runtime_deployment(install.plugin, isolated_db)

    assert native_file.read_bytes() == b"fixture package"
    assert not (install.proton_mods / "module.pak").exists()
    assert install.manifest_path.read_bytes() == original_manifest


def test_switch_preserves_concurrent_copy_arrival_and_retains_prior_root(
    copy_install: SwitchFixture, isolated_db, monkeypatch
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    original_manifest = install.manifest_path.read_bytes()
    install.select_steam_tool("proton_experimental")
    destination = install.proton_mods / "module.pak"
    real_deploy = CopyStrategy.deploy
    created = False

    def race_arrival(self, source, dest, *args, **kwargs):
        nonlocal created
        if Path(dest) == destination and not created:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(b"personal")
            created = True
        return real_deploy(self, source, dest, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(CopyStrategy, "deploy", race_arrival)
        with pytest.raises(FileExistsError):
            sync_runtime_deployment(install.plugin, isolated_db)

    assert destination.read_bytes() == b"personal"
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert install.manifest_path.read_bytes() == original_manifest


def test_copy_strategy_no_replace_falls_back_to_hardlink_when_renameat2_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "game"
    root.mkdir()
    source = tmp_path / "source.pak"
    source.write_bytes(b"package bytes")
    destination = root / "target.pak"

    def unsupported_rename(src, dst):
        raise OSError(errno.ENOSYS, "not supported", str(dst))

    monkeypatch.setattr(strategies_mod, "rename_without_replacing", unsupported_rename)
    CopyStrategy().deploy(source, destination, root, allow_replace=False)
    assert destination.read_bytes() == b"package bytes"
    assert [p.name for p in root.iterdir()] == ["target.pak"]

    # Existing destination must remain untouched on collision.
    destination.write_bytes(b"personal")
    with pytest.raises(FileExistsError):
        CopyStrategy().deploy(source, destination, root, allow_replace=False)
    assert destination.read_bytes() == b"personal"


@pytest.mark.parametrize("strategy_cls", [SymlinkStrategy, HardlinkStrategy])
def test_link_strategies_preserve_existing_target_when_allow_replace_false(
    tmp_path: Path, strategy_cls
) -> None:
    root = tmp_path / "game"
    root.mkdir()
    source = tmp_path / "source.pak"
    source.write_bytes(b"package bytes")
    destination = root / "target.pak"
    destination.write_bytes(b"personal")

    with pytest.raises(FileExistsError):
        strategy_cls().deploy(source, destination, root, allow_replace=False)

    assert destination.read_bytes() == b"personal"
    assert not destination.is_symlink()


@pytest.mark.parametrize("mode", ["inplace", "replace"])
def test_rollback_preserves_newer_edit_at_published_destination(
    copy_install: SwitchFixture, isolated_db, monkeypatch, mode: str
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    original_manifest = install.manifest_path.read_bytes()
    install.select_steam_tool("proton_experimental")
    proton_file = install.proton_mods / "module.pak"
    real_save = DeploymentManifest.save

    def edit_then_fail(self, path: Path, *args, **kwargs):
        if Path(path) == install.manifest_path and proton_file.is_file():
            if mode == "inplace":
                with open(proton_file, "wb") as handle:
                    handle.write(b"personal")
            else:
                replacement = proton_file.with_name("module.pak.new")
                replacement.write_bytes(b"personal")
                replacement.replace(proton_file)
            raise OSError(errno.EIO, "simulated manifest write failure")
        return real_save(self, path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(DeploymentManifest, "save", edit_then_fail)
        with pytest.raises(RuntimeError, match="preserved external change|modified|replaced"):
            sync_runtime_deployment(install.plugin, isolated_db)

    assert proton_file.read_bytes() == b"personal"
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert install.manifest_path.read_bytes() == original_manifest


def test_rollback_removes_unmodified_published_destination_on_manifest_error(
    copy_install: SwitchFixture, isolated_db, monkeypatch
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    original_manifest = install.manifest_path.read_bytes()
    install.select_steam_tool("proton_experimental")
    real_save = DeploymentManifest.save

    def fail_save(self, path: Path, *args, **kwargs):
        if Path(path) == install.manifest_path:
            raise OSError(errno.EIO, "simulated manifest write failure")
        return real_save(self, path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(DeploymentManifest, "save", fail_save)
        with pytest.raises(OSError) as exc_info:
            sync_runtime_deployment(install.plugin, isolated_db)
        assert exc_info.value.errno == errno.EIO

    assert not (install.proton_mods / "module.pak").exists()
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert install.manifest_path.read_bytes() == original_manifest


def test_independent_identical_copy_in_target_root_is_not_adopted(
    copy_install: SwitchFixture, isolated_db
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    install.proton_mods.mkdir(parents=True)
    independent = install.proton_mods / "module.pak"
    independent.write_bytes(b"fixture package")
    independent_ino = os.lstat(independent).st_ino

    install.select_steam_tool("proton_experimental")
    with pytest.raises(FileExistsError):
        sync_runtime_deployment(install.plugin, isolated_db)

    assert independent.read_bytes() == b"fixture package"
    assert os.lstat(independent).st_ino == independent_ino
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"


def test_redirected_native_root_with_identical_bytes_is_refused(
    copy_install: SwitchFixture, isolated_db, tmp_path: Path
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    original_native = install.native_mods / "module.pak"
    redirected_dir = tmp_path / "redirected_native_mods"
    redirected_dir.mkdir()
    decoy = redirected_dir / "module.pak"
    decoy.write_bytes(b"fixture package")

    install.plugin.target_roots["user_mods"].native_path = str(redirected_dir)
    install.select_steam_tool("proton_experimental")

    with pytest.raises(DeploymentOwnershipError, match="physical root"):
        sync_runtime_deployment(install.plugin, isolated_db)

    assert decoy.read_bytes() == b"fixture package"
    assert original_native.read_bytes() == b"fixture package"
    assert not (install.proton_mods / "module.pak").exists()


@pytest.mark.parametrize("strategy", ["copy", "hardlink", "symlink"])
def test_externally_replaced_old_deployment_never_becomes_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_db, strategy: str
) -> None:
    install = _make_switch_fixture(tmp_path, monkeypatch, isolated_db, strategy=strategy)
    stage_mod(install.stage, install.game, install.plugin)
    old_file = install.native_mods / "module.pak"
    old_file.unlink()
    old_file.write_bytes(b"personal")
    original_manifest = install.manifest_path.read_bytes()

    install.select_steam_tool("proton_experimental")
    with pytest.raises(DeploymentOwnershipError, match="modified externally"):
        sync_runtime_deployment(install.plugin, isolated_db)

    assert old_file.read_bytes() == b"personal"
    assert not (install.proton_mods / "module.pak").exists()
    assert install.manifest_path.read_bytes() == original_manifest
    manifest = DeploymentManifest.load(install.manifest_path)
    assert manifest is not None and manifest.deployed_files[0].strategy == strategy


def test_lsx_sync_does_not_drop_externally_replaced_component_as_superseded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_db
) -> None:
    install = _make_switch_fixture(
        tmp_path, monkeypatch, isolated_db, strategy="copy", manifest_enabled=True
    )
    stage_mod(install.stage, install.game, install.plugin)
    assert install.sync.sync_manifest(install.plugin)

    old_file = install.native_mods / "module.pak"
    old_file.unlink()
    old_file.write_bytes(b"personal")

    # Switching runtimes must fail without recording a fictitious superseded winner.
    install.select_steam_tool("proton_experimental")
    result = install.sync.sync_manifest(install.plugin, return_result=True)
    assert isinstance(result, ManifestSyncResult)
    assert not result.success
    assert result.status == ManifestSyncStatus.INCOMPLETE_DISCOVERY
    assert old_file.read_bytes() == b"personal"
    manifest = DeploymentManifest.load(install.manifest_path)
    assert manifest is not None and manifest.deployed_files[0].strategy == "copy"


def test_missing_moved_and_corrupt_inventory_block_switch_and_launch(
    copy_install: SwitchFixture, isolated_db, tmp_path: Path
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    install.select_steam_tool("proton_experimental")
    sync_runtime_deployment(install.plugin, isolated_db)
    proton_file = install.proton_mods / "module.pak"
    saved_manifest = install.manifest_path.read_bytes()

    # 1. Deleted manifest blocks launch back to native.
    install.manifest_path.unlink()
    launcher = GameLauncherService(db=isolated_db)
    try:
        with pytest.raises(RuntimeInventoryError):
            launcher.launch_game(install.plugin.domain_name, target_id="native")
    finally:
        launcher.close()
    assert proton_file.read_bytes() == b"fixture package"
    assert not (install.native_mods / "module.pak").exists()

    # 2. Malformed JSON manifest blocks direct switch.
    install.manifest_path.write_text("{invalid json")
    with pytest.raises(RuntimeInventoryError):
        sync_runtime_deployment(install.plugin, isolated_db)
    assert proton_file.read_bytes() == b"fixture package"

    # 3. Moved staging directory outside the index blocks direct switch.
    install.manifest_path.write_bytes(saved_manifest)
    moved_stage = tmp_path / "outside_stage"
    install.stage.rename(moved_stage)
    with pytest.raises(RuntimeInventoryError):
        sync_runtime_deployment(install.plugin, isolated_db)
    assert proton_file.read_bytes() == b"fixture package"

    # 4. Restoring inventory permits retry to succeed.
    moved_stage.rename(install.stage)
    install.install_depot("103")
    install.select_steam_tool("SteamLinuxRuntime_sniper")
    sync_runtime_deployment(install.plugin, isolated_db)
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert not proton_file.exists()


def test_noop_launch_verifies_deployed_files_and_physical_root(
    copy_install: SwitchFixture, isolated_db, tmp_path: Path
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    native_file = install.native_mods / "module.pak"
    initial_ino = os.lstat(native_file).st_ino

    # Healthy repeat leaves the deployed file untouched.
    sync_runtime_deployment(install.plugin, isolated_db)
    assert os.lstat(native_file).st_ino == initial_ino

    # Deleting deployed file with matching logical root ID blocks launch.
    native_file.unlink()
    launcher = GameLauncherService(db=isolated_db)
    try:
        with pytest.raises(DeploymentOwnershipError, match="Missing deployed file"):
            launcher.launch_game(install.plugin.domain_name, target_id="native")
    finally:
        launcher.close()

    # Restore file and redirect logical root ID to a different empty directory.
    stage_mod(install.stage, install.game, install.plugin)
    empty_root = tmp_path / "empty_native_mods"
    empty_root.mkdir()
    install.plugin.target_roots["user_mods"] = TargetRootConfig(
        id="user_mods",
        label="Mod directory",
        native_path=str(empty_root),
        proton_target="proton_mods",
    )
    launcher = GameLauncherService(db=isolated_db)
    try:
        with pytest.raises(DeploymentOwnershipError, match="physical root"):
            launcher.launch_game(install.plugin.domain_name, target_id="native")
    finally:
        launcher.close()
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert not (empty_root / "module.pak").exists()


@pytest.mark.parametrize("second_prefix", ["z_", "a_"])
@pytest.mark.parametrize(
    ("dominant", "subordinate", "expected_bytes"),
    [
        ("second.zip", "module.zip", b"second package"),
        ("module.zip", "second.zip", b"fixture package"),
    ],
)
def test_overwrite_rule_governs_shared_runtime_destination_in_both_directions(
    copy_install: SwitchFixture,
    isolated_db,
    second_prefix: str,
    dominant: str,
    subordinate: str,
    expected_bytes: bytes,
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    second_stage = install.stage.with_name(f"{second_prefix}{install.mod_uid}")
    second_stage.mkdir()
    (second_stage / ".dmm_staged").write_text("second.zip")
    (second_stage / "module.pak").write_bytes(b"second package")
    stage_mod(second_stage, install.game, install.plugin)
    isolated_db.mods.save_local_file(
        install.plugin.domain_name, install.mod_uid, "second.zip", ModStatus.ENABLED
    )
    isolated_db.overwrites.set_mod_overwrite(
        install.plugin.domain_name,
        "default",
        install.mod_uid,
        install.mod_uid,
        dominant_component=dominant,
        subordinate_component=subordinate,
    )

    # Remove shared native file so directory ordering would otherwise pick the winner.
    (install.native_mods / "module.pak").unlink()
    install.select_steam_tool("proton_experimental")
    sync_runtime_deployment(install.plugin, isolated_db)

    assert (install.proton_mods / "module.pak").read_bytes() == expected_bytes
    loser_stage = install.stage if dominant == "second.zip" else second_stage
    winner_stage = second_stage if dominant == "second.zip" else install.stage
    loser_manifest = DeploymentManifest.load(loser_stage / ".dmm_manifest.json")
    assert loser_manifest is not None
    assert loser_manifest.deployed_files[0].strategy == "superseded"
    assert loser_manifest.deployed_files[0].overridden_by == winner_stage.name

    # Remove shared Proton file and switch back; the same preference must still win.
    (install.proton_mods / "module.pak").unlink()
    install.select_steam_tool("SteamLinuxRuntime_sniper")
    sync_runtime_deployment(install.plugin, isolated_db)
    assert (install.native_mods / "module.pak").read_bytes() == expected_bytes


def test_copy_switch_rejects_concurrent_source_mutation_and_records_deployed_digest(
    copy_install: SwitchFixture, isolated_db, monkeypatch
) -> None:
    install = copy_install
    stage_mod(install.stage, install.game, install.plugin)
    original_manifest = install.manifest_path.read_bytes()
    install.select_steam_tool("proton_experimental")
    source_file = install.stage / "module.pak"
    real_deploy = CopyStrategy.deploy

    def mutate_source_after_copy(self, source, dest, *args, **kwargs):
        real_deploy(self, source, dest, *args, **kwargs)
        if Path(source) == source_file:
            source_file.write_bytes(b"new stage")

    with monkeypatch.context() as fault:
        fault.setattr(CopyStrategy, "deploy", mutate_source_after_copy)
        with pytest.raises(DeploymentOwnershipError, match="changed during copy"):
            sync_runtime_deployment(install.plugin, isolated_db)

    assert not (install.proton_mods / "module.pak").exists()
    assert (install.native_mods / "module.pak").read_bytes() == b"fixture package"
    assert install.manifest_path.read_bytes() == original_manifest

    # Restore source and verify successful switch records exact deployed bytes & identity.
    source_file.write_bytes(b"fixture package")
    sync_runtime_deployment(install.plugin, isolated_db)
    proton_file = install.proton_mods / "module.pak"
    proton_st = os.lstat(proton_file)
    manifest = DeploymentManifest.load(install.manifest_path)
    assert manifest is not None
    rec = manifest.deployed_files[0]
    assert rec.sha256 == hashlib.sha256(b"fixture package").hexdigest()
    assert rec.physical_root == str(install.proton_mods.resolve())
    assert rec.deployment_id is not None
    assert (rec.dest_dev, rec.dest_ino) == (proton_st.st_dev, proton_st.st_ino)
    assert (rec.dest_size, rec.dest_mtime_ns) == (proton_st.st_size, proton_st.st_mtime_ns)
