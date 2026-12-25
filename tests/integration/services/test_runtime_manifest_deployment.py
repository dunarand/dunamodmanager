"""Runtime selection, package deployment, and LSX synchronization on isolated paths."""

import errno
import json
import os
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pytest

from dunamodmanager.core.models.enums import ModSourceType, ModStatus
from dunamodmanager.core.models.mod_identity import ProviderModReference
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeploymentManifest, DeploymentRule, TargetRootConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.plugins.strategies import HardlinkStrategy
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.manifest import base as manifest_writer
from dunamodmanager.core.services.manifest.sync_service import (
    ManifestSyncResult,
    ManifestSyncService,
    ManifestSyncStatus,
)
from dunamodmanager.core.services.runtime_deployment import sync_runtime_deployment
from dunamodmanager.core.staging import disable_mod, stage_mod


@dataclass
class RuntimeInstall:
    plugin: BaseGamePlugin
    game: Path
    steam: Path
    prefix: Path
    proton_data: Path
    native_data: Path
    stage: Path
    module_id: str
    sync: ManifestSyncService

    def select_steam_tool(self, tool: str) -> None:
        config = self.steam / "config/config.vdf"
        config.parent.mkdir(exist_ok=True)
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


def _manifest(data_root: Path) -> Path:
    return data_root / "PlayerProfiles/Public/modsettings.lsx"


@pytest.fixture
def runtime_install(tmp_path, monkeypatch, isolated_db):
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
                "appdata_mods": {
                    "label": "Proton Mods",
                    "proton_path": "%LOCALAPPDATA%/Test Studio/Test Game/Mods",
                    "native_target": "native_mods",
                },
                "native_mods": {
                    "label": "Native Mods",
                    "path": "$XDG_DATA_HOME/Test Studio/Test Game/Mods",
                },
            },
            "deployment_rules": [
                {"pattern": "*.pak", "strategy": "hardlink", "target_root": "appdata_mods"},
                {"pattern": "info.json", "strategy": "ignore"},
            ],
            "deploy_order": {
                "enabled": True,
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
    return RuntimeInstall(
        plugin, game, steam, prefix, proton_data, native_data, stage, module_id, sync
    )


def test_steam_runtime_switch_rehomes_pak_and_syncs_matching_manifest(runtime_install):
    install = runtime_install
    install.install_depot("103")
    assert stage_mod(install.stage, install.game, install.plugin) == [
        install.native_data / "Mods/module.pak"
    ]
    assert install.sync.sync_manifest(install.plugin)
    assert install.module_id in _manifest(install.native_data).read_text()
    assert not _manifest(install.proton_data).exists()

    install.select_steam_tool("GE-Proton10-1")
    assert install.sync.sync_manifest(install.plugin)
    assert install.module_id in _manifest(install.proton_data).read_text()
    assert (install.proton_data / "Mods/module.pak").read_bytes() == b"fixture package"
    assert not (install.native_data / "Mods/module.pak").exists()

    install.select_steam_tool("SteamLinuxRuntime_sniper")
    assert install.sync.check_sync_state(install.plugin) == ManifestSyncStatus.DESYNCED
    assert install.sync.sync_manifest(install.plugin)
    assert install.module_id in _manifest(install.native_data).read_text()
    assert (install.native_data / "Mods/module.pak").is_file()
    assert not (install.proton_data / "Mods/module.pak").exists()

    install.plugin.active_launch_target = "proton"
    disable_mod(install.stage, install.game, install.plugin)
    assert not (install.native_data / "Mods/module.pak").exists()


def test_direct_proton_target_and_path_overrides(runtime_install, tmp_path):
    install = runtime_install
    install.select_steam_tool("SteamLinuxRuntime_sniper")
    install.plugin.active_launch_target = "proton"
    assert stage_mod(install.stage, install.game, install.plugin) == [
        install.proton_data / "Mods/module.pak"
    ]
    assert install.sync.sync_manifest(install.plugin)
    assert _manifest(install.proton_data).is_file()

    disable_mod(install.stage, install.game, install.plugin)
    install.plugin.active_launch_target = "steam"
    custom_mods = tmp_path / "custom-mods"
    custom_manifest = tmp_path / "custom-profile/modsettings.lsx"
    install.plugin.target_roots["appdata_mods"].path = str(custom_mods)
    install.plugin.deploy_order.output_file = str(custom_manifest)
    assert stage_mod(install.stage, install.game, install.plugin) == [custom_mods / "module.pak"]
    assert install.sync.sync_manifest(install.plugin)
    assert install.module_id in custom_manifest.read_text()
    assert not install.native_data.exists()


def test_one_time_native_launch_syncs_native_deployment(runtime_install, isolated_db):
    install = runtime_install
    install.plugin.active_launch_target = "proton"
    stage_mod(install.stage, install.game, install.plugin)
    assert install.sync.sync_manifest(install.plugin)

    launcher = GameLauncherService(db=isolated_db)
    try:
        result = launcher.launch_game(install.plugin.domain_name, target_id="native")
        launcher.wait_for_launch(install.plugin.domain_name, timeout=5)
        assert result.target.id == "native"
        assert install.plugin.active_launch_target == "proton"
        assert install.module_id in _manifest(install.native_data).read_text()
        assert (install.native_data / "Mods/module.pak").is_file()
        assert not (install.proton_data / "Mods/module.pak").exists()
    finally:
        launcher.close()


def test_runtime_switch_preserves_unmanaged_destination(runtime_install):
    install = runtime_install
    install.install_depot("102")
    stage_mod(install.stage, install.game, install.plugin)
    assert install.sync.sync_manifest(install.plugin)
    unmanaged = install.native_data / "Mods/module.pak"
    unmanaged.parent.mkdir(parents=True)
    unmanaged.write_bytes(b"unmanaged package")

    install.select_steam_tool("SteamLinuxRuntime_sniper")
    result = install.sync.sync_manifest(install.plugin, return_result=True)
    assert isinstance(result, ManifestSyncResult)
    assert isinstance(result.error, FileExistsError)
    assert unmanaged.read_bytes() == b"unmanaged package"
    assert (install.proton_data / "Mods/module.pak").is_file()
    assert not _manifest(install.native_data).exists()


def test_missing_proton_prefix_does_not_use_native_data(runtime_install):
    install = runtime_install
    install.prefix.rename(install.prefix.with_name("disabled"))
    install.install_depot("102")
    with pytest.raises(RuntimeError, match="could not be resolved"):
        stage_mod(install.stage, install.game, install.plugin)
    assert install.sync.sync_manifest(install.plugin, return_result=True).status == (
        ManifestSyncStatus.MISSING_FILE
    )
    assert not install.native_data.exists()
    assert not (install.game / "module.pak").exists()

    install.install_depot("103")
    install.plugin.deployment_root = None
    assert install.sync.get_manifest_target_path(install.plugin) is None
    assert not install.native_data.exists()


@pytest.mark.parametrize("failure", [errno.EACCES, errno.ENOSPC])
def test_runtime_switch_rolls_back_if_manifest_replace_fails(runtime_install, monkeypatch, failure):
    install = runtime_install
    install.install_depot("102")
    stage_mod(install.stage, install.game, install.plugin)
    assert install.sync.sync_manifest(install.plugin)
    proton_manifest = _manifest(install.proton_data).read_bytes()
    staging_manifest = (install.stage / ".dmm_manifest.json").read_bytes()
    install.select_steam_tool("SteamLinuxRuntime_sniper")
    destination = _manifest(install.native_data)
    real_rename_noreplace = manifest_writer.rename_without_replacing

    def fail_manifest_write(src, dst, *args, **kwargs):
        if Path(dst) == destination:
            raise OSError(failure, os.strerror(failure))
        return real_rename_noreplace(src, dst, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(manifest_writer, "rename_without_replacing", fail_manifest_write)
        result = install.sync.sync_manifest(install.plugin, return_result=True)
        assert isinstance(result, ManifestSyncResult)
        assert result.status == ManifestSyncStatus.DESYNCED
        assert isinstance(result.error, OSError) and result.error.errno == failure

    assert _manifest(install.proton_data).read_bytes() == proton_manifest
    assert (install.proton_data / "Mods/module.pak").read_bytes() == b"fixture package"
    assert (install.stage / ".dmm_manifest.json").read_bytes() == staging_manifest
    assert not destination.exists()
    assert not (install.native_data / "Mods/module.pak").exists()
    assert install.sync.sync_manifest(install.plugin)
    records = DeploymentManifest.load(install.stage / ".dmm_manifest.json")
    assert records is not None and records.deployed_files[0].target_root == "native_mods"


@pytest.fixture
def deployment_only_install(runtime_install):
    install = runtime_install
    # The original root ID was used for native files before Proton routing was added.
    install.plugin.target_roots = {
        "user_mods": TargetRootConfig(
            id="user_mods",
            label="Mod directory",
            native_path="$XDG_DATA_HOME/Test Studio/Test Game/Mods",
            proton_target="proton_mods",
        ),
        "proton_mods": TargetRootConfig(
            id="proton_mods",
            label="Proton mod directory",
            path="%LOCALAPPDATA%/Test Studio/Test Game/Mods",
        ),
    }
    install.plugin.deployment_rules[0].target_root = "user_mods"
    install.plugin.deploy_order.enabled = False
    install.install_depot("103")
    return install


def _stage_second_component(install, db):
    staging = install.stage.with_name(f"z_{install.stage.name}")
    staging.mkdir()
    (staging / ".dmm_staged").write_text("second.zip")
    (staging / "second.pak").write_bytes(b"second package")
    stage_mod(staging, install.game, install.plugin)
    db.mods.save_local_file(
        install.plugin.domain_name, install.stage.name, "second.zip", ModStatus.ENABLED
    )
    return staging


def test_deployment_only_switch_respects_active_profile_and_legacy_root(
    deployment_only_install, isolated_db
):
    install = deployment_only_install
    stage_mod(install.stage, install.game, install.plugin)
    second_stage = _stage_second_component(install, isolated_db)
    domain = install.plugin.domain_name
    profile = isolated_db.profiles.get_active_profile(domain)
    isolated_db.profiles.update_single_profile_state(
        domain, profile["profile_id"], install.stage.name, "second.zip", ModStatus.DISABLED
    )

    native = install.native_data / "Mods"
    proton = install.proton_data / "Mods"
    install.select_steam_tool("proton_experimental")
    sync_runtime_deployment(install.plugin, isolated_db)
    assert (proton / "module.pak").read_bytes() == b"fixture package"
    assert not (native / "module.pak").exists()
    assert not (proton / "second.pak").exists()
    assert (native / "second.pak").read_bytes() == b"second package"
    assert (
        json.loads((second_stage / ".dmm_manifest.json").read_text())["deployed_files"][0][
            "target_root"
        ]
        == "user_mods"
    )

    launcher = GameLauncherService(db=isolated_db)
    try:
        launcher.launch_game(domain, target_id="native")
        launcher.wait_for_launch(domain, timeout=5)
        assert (native / "module.pak").read_bytes() == b"fixture package"
        assert not (proton / "module.pak").exists()
        assert not _manifest(install.native_data).exists()
    finally:
        launcher.close()


def test_deployment_only_switch_rolls_back_all_packages_on_failure(
    deployment_only_install, isolated_db, monkeypatch
):
    install = deployment_only_install
    stage_mod(install.stage, install.game, install.plugin)
    _stage_second_component(install, isolated_db)
    install.select_steam_tool("proton_experimental")
    original = HardlinkStrategy.deploy
    native = install.native_data / "Mods"
    proton = install.proton_data / "Mods"

    def deny_second_deploy(self, source, destination, *args, **kwargs):
        if destination == proton / "second.pak":
            assert (proton / "module.pak").is_file()
            raise OSError(errno.ENOSPC, "fixture disk full")
        return original(self, source, destination, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(HardlinkStrategy, "deploy", deny_second_deploy)
        with pytest.raises(OSError, match="fixture disk full"):
            sync_runtime_deployment(install.plugin, isolated_db)
    assert (native / "module.pak").read_bytes() == b"fixture package"
    assert (native / "second.pak").read_bytes() == b"second package"
    assert not (proton / "module.pak").exists()
    assert not (proton / "second.pak").exists()

    sync_runtime_deployment(install.plugin, isolated_db)
    assert (proton / "module.pak").is_file()
    assert (proton / "second.pak").is_file()


def test_runtime_migration_moves_only_newly_routed_install_files(
    deployment_only_install, isolated_db
):
    install = deployment_only_install
    rule = install.plugin.deployment_rules[0]
    rule.target_root = "game_root"
    (install.stage / "loader.bin").write_bytes(b"loader")
    stage_mod(install.stage, install.game, install.plugin)
    assert (install.game / "module.pak").is_file()
    assert (install.game / "loader.bin").is_file()

    rule.target_root = "user_mods"
    sync_runtime_deployment(install.plugin, isolated_db)
    assert (install.native_data / "Mods/module.pak").is_file()
    assert not (install.game / "module.pak").exists()
    assert (install.game / "loader.bin").read_bytes() == b"loader"


def test_runtime_specific_xml_manifest_uses_shared_install_mods(
    runtime_install, tmp_path, monkeypatch
):
    install = runtime_install
    plugin = install.plugin
    plugin.target_roots = {}
    plugin.deployment_rules = [DeploymentRule("Mods/**", "hardlink")]
    order = plugin.deploy_order
    order.strategy = "xml_manifest"
    order.target_patterns = ["Mods/**"]
    order.entry_mapping = {
        "root_tag": "ModsConfigData",
        "container_tag": "activeMods",
        "item_tag": "li",
        "id_field": "package_id",
    }
    order.native_output_file = "$XDG_CONFIG_HOME/test_game/ModsConfig.xml"
    order.proton_output_file = "%USERPROFILE%/AppData/LocalLow/test_game/ModsConfig.xml"
    native_config = tmp_path / "native-config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(native_config))
    native_manifest = native_config / "test_game/ModsConfig.xml"
    proton_manifest = (
        install.prefix / "drive_c/users/steamuser/AppData/LocalLow/test_game/ModsConfig.xml"
    )
    (install.stage / "module.pak").unlink()
    (install.stage / "info.json").unlink()
    relative = Path("Mods/Module/About/About.xml")
    about = install.stage / relative
    about.parent.mkdir(parents=True)
    package_id = "studio.testmod"
    about.write_text(f"<ModMetaData><packageId>{package_id}</packageId></ModMetaData>")

    install.install_depot("103")
    assert stage_mod(install.stage, install.game, plugin) == [install.game / relative]
    assert install.sync.sync_manifest(plugin)
    assert package_id in native_manifest.read_text()
    assert not proton_manifest.exists()

    install.select_steam_tool("proton_experimental")
    assert install.sync.sync_manifest(plugin)
    assert package_id in proton_manifest.read_text()
    assert (install.game / relative).samefile(about)
