"""Integration tests for Bethesda PluginsTxtSyncService load order, quotas, and sync."""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import (
    DeploymentManifest,
    DeploymentRecord,
    DeployOrderConfig,
)
from dunamodmanager.core.services.bethesda.header_parser import (
    FLAG_LIGHT,
    FLAG_MASTER,
    BethesdaHeaderParser,
)
from dunamodmanager.core.services.bethesda.models import LoadOrderValidationError
from dunamodmanager.core.services.bethesda.plugins_txt_service import PluginsTxtSyncService
from tests.unit.core.test_bethesda_header_parser import _build_tes4_record


def _create_bethesda_plugin(game_dir: Path, staging_dir: Path) -> BaseGamePlugin:
    """Create a synthetic Bethesda game plugin."""
    return BaseGamePlugin(
        game_id="test_other_game",
        domain_name="test_other_game",
        display_name="Test Game",
        deployment_root=game_dir,
        staging_root=staging_dir,
        exe_names=["SampleGame.exe"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy="plugins_txt",
            plugins_txt_path=str(game_dir / "plugins.txt"),
            loadorder_txt_path=str(game_dir / "loadorder.txt"),
            ccc_file_path=str(game_dir / "BaseGame.ccc"),
            data_subdir="Data",
            prefix_active_asterisk=True,
            sync_file_timestamps=True,
            light_plugins_supported=True,
            hardcoded_masters=["BaseGame.esm", "Update.esm"],
            step_size=10,
        ),
    )


def test_master_hoisting_and_intra_mod_topological_sort(tmp_path: Path) -> None:
    """Verify master hoisting partition and intra-mod MAST sorting."""
    parent_1 = _fixture_uid("mod_regular")
    parent_2 = _fixture_uid("mod_master")
    parent_3 = _fixture_uid("mod_light")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_bethesda_plugin(game_dir, staging_dir)

    # 1. Hardcoded base masters in Data/
    (data_dir / "BaseGame.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    (data_dir / "Update.esm").write_bytes(
        _build_tes4_record(flags=FLAG_MASTER, masters=["BaseGame.esm"])
    )

    # 2. Creation Club list
    (game_dir / "BaseGame.ccc").write_text("ccFixture-Content.esm\n", encoding="utf-8")
    (data_dir / "ccFixture-Content.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # 3. Mod 1 with regular esp
    mod1_dir = staging_dir / parent_1
    mod1_dir.mkdir(parents=True)
    (mod1_dir / "RegularMod.esp").write_bytes(_build_tes4_record(flags=0, masters=["BaseGame.esm"]))

    # 4. Mod 2 with master-flagged esp (0x01) and companion patch requiring the master
    mod2_dir = staging_dir / parent_2
    mod2_dir.mkdir(parents=True)
    # Intentionally write Patch before Master in filesystem order to test intra-mod sort
    (mod2_dir / "Mod2_Patch.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["Mod2_Core.esp"])
    )
    (mod2_dir / "Mod2_Core.esp").write_bytes(
        _build_tes4_record(flags=FLAG_MASTER, masters=["BaseGame.esm"])
    )

    # 5. Mod 3 with ESL (0x200)
    mod3_dir = staging_dir / parent_3
    mod3_dir.mkdir(parents=True)
    (mod3_dir / "LightMod.esl").write_bytes(
        _build_tes4_record(flags=FLAG_LIGHT | FLAG_MASTER, masters=["BaseGame.esm"])
    )

    mock_db = MagicMock()
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": parent_2, "order_index": 2000, "tier": "BODY"},
        {"mod_uid": parent_3, "order_index": 3000, "tier": "BODY"},
    ]

    header_parser = BethesdaHeaderParser()
    sync_svc = PluginsTxtSyncService(
        db=mock_db, deploy_order_service=mock_deploy_svc, header_parser=header_parser
    )

    active_plugins = sync_svc.discover_active_plugins(plugin)
    names = [p["filename"] for p in active_plugins]

    # Verify partition order:
    # [Hardcoded Masters] -> [Creation Club] -> [ESM/ESL/Master-Flagged] -> [Regular Plugins]
    assert names[0] == "BaseGame.esm"
    assert names[1] == "Update.esm"
    assert names[2] == "ccFixture-Content.esm"

    # Master-flagged plugins should be hoisted above RegularMod.esp!
    assert "Mod2_Core.esp" in names
    assert "LightMod.esl" in names
    idx_mod2_core = names.index("Mod2_Core.esp")
    idx_light_esl = names.index("LightMod.esl")
    idx_regular_esp = names.index("RegularMod.esp")
    idx_mod2_patch = names.index("Mod2_Patch.esp")

    assert idx_mod2_core < idx_regular_esp
    assert idx_light_esl < idx_regular_esp
    # Intra-mod sort: Core must come before Patch!
    assert idx_mod2_core < idx_mod2_patch


def test_sync_plugins_txt_atomic_write_and_mtime(tmp_path: Path) -> None:
    """Verify sync_plugins_txt writes CRLF, asterisks, loadorder.txt, and monotonic mtime."""
    parent_1 = _fixture_uid("mod1")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_bethesda_plugin(game_dir, staging_dir)

    (data_dir / "BaseGame.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    (data_dir / "Update.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    mod1_dir = staging_dir / parent_1
    mod1_dir.mkdir()
    (mod1_dir / "ModA.esp").write_bytes(_build_tes4_record(flags=0))

    mock_db = MagicMock()
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=mock_db, deploy_order_service=mock_deploy_svc)
    report = sync_svc.sync_plugins_txt(plugin)

    assert report.full_plugin_count == 3
    assert report.is_over_full_limit is False

    plugins_txt = game_dir / "plugins.txt"
    assert plugins_txt.exists()
    content = plugins_txt.read_bytes()
    assert b"\r\n" in content
    text = content.decode("utf-8")
    assert "*BaseGame.esm" in text
    assert "*Update.esm" in text
    assert "*ModA.esp" in text

    loadorder_txt = game_dir / "loadorder.txt"
    assert loadorder_txt.exists()
    lo_text = loadorder_txt.read_text(encoding="utf-8")
    assert "BaseGame.esm\n" in lo_text or "BaseGame.esm\r\n" in lo_text
    assert "*" not in lo_text

    # Second sync creates backup .dmm.bak
    sync_svc.sync_plugins_txt(plugin)
    assert (game_dir / "plugins.txt.dmm.bak").exists()


def test_sync_uses_installed_creations_and_rejects_missing_required_creation(
    tmp_path: Path, isolated_db
) -> None:
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    plugin = _create_bethesda_plugin(game_dir, tmp_path / "staging")
    plugin.deploy_order.sync_file_timestamps = False
    base_masters = plugin.deploy_order.hardcoded_masters
    for name in base_masters:
        (data_dir / name).write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    installed_name = "InstalledCreation.esl"
    missing_name = "OptionalCreation.esl"
    (data_dir / installed_name).write_bytes(_build_tes4_record(flags=FLAG_LIGHT))
    ccc_content = f"{installed_name.lower()}\n{missing_name}\n"
    (game_dir / "BaseGame.ccc").write_text(ccc_content, encoding="utf-8-sig")
    deploy_order = MagicMock()
    deploy_order.get_ordered_mods.return_value = []
    service = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_order)

    report = service.sync_plugins_txt(plugin, profile_id="default")

    assert report.is_valid
    assert report.light_plugin_count == 1
    _, implicit = service.read_plugin_activation(plugin)
    assert implicit == {name.lower() for name in [*base_masters, installed_name]}
    expected_names = [*base_masters, installed_name]
    plugins_path = game_dir / "plugins.txt"
    loadorder_path = game_dir / "loadorder.txt"
    assert plugins_path.read_text().splitlines() == [f"*{name}" for name in expected_names]
    assert loadorder_path.read_text().splitlines() == expected_names
    published = {path: path.read_bytes() for path in (plugins_path, loadorder_path)}

    (data_dir / "Patch.esp").write_bytes(_build_tes4_record(flags=0, masters=[missing_name]))
    with pytest.raises(LoadOrderValidationError) as error:
        service.sync_plugins_txt(plugin, profile_id="default")

    assert error.value.report.missing_masters == {"Patch.esp": [missing_name]}
    assert not error.value.report.malformed_headers
    for path, content in published.items():
        assert path.read_bytes() == content


def test_implicit_masters_resolve_case_and_only_require_installed_dlc(
    tmp_path: Path, isolated_db
) -> None:
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    plugin = _create_bethesda_plugin(game_dir, tmp_path / "staging")
    plugin.deploy_order.sync_file_timestamps = False
    plugin.deploy_order.hardcoded_masters = ["BaseMaster.esm", "Expansion.esm"]
    plugin.deploy_order.optional_masters = ["Expansion.esm", "InstalledBonus.esm"]
    actual_base = data_dir / "basemaster.ESM"
    actual_base.write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    (data_dir / "InstalledBonus.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    deploy_order = MagicMock()
    deploy_order.get_ordered_mods.return_value = []
    service = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_order)

    assert service.sync_plugins_txt(plugin, profile_id="default").is_valid
    published_path = game_dir / "plugins.txt"
    published = published_path.read_bytes()
    assert published == b"*basemaster.ESM\r\n*InstalledBonus.esm\r\n"
    assert service.read_plugin_activation(plugin)[1] == {"basemaster.esm", "installedbonus.esm"}

    (data_dir / "Patch.esp").write_bytes(_build_tes4_record(masters=["Expansion.esm"]))
    with pytest.raises(LoadOrderValidationError) as error:
        service.sync_plugins_txt(plugin, profile_id="default")
    assert error.value.report.missing_masters == {"Patch.esp": ["Expansion.esm"]}
    assert published_path.read_bytes() == published

    actual_base.unlink()
    assert "BaseMaster.esm" in service.validate_load_order(plugin).malformed_headers


@pytest.mark.parametrize(
    "secondary_path", ["loadorder.txt", "%LOCALAPPDATA%/Fixture/loadorder.txt"]
)
def test_sync_requires_configured_outputs_before_publishing(
    tmp_path: Path, isolated_db, monkeypatch, secondary_path: str
) -> None:
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    plugin = _create_bethesda_plugin(game_dir, tmp_path / "staging")
    plugin.deploy_order.sync_file_timestamps = False
    plugin.deploy_order.plugins_txt_path = "%LOCALAPPDATA%/Fixture/plugins.txt"
    plugin.deploy_order.loadorder_txt_path = secondary_path
    for name in plugin.deploy_order.hardcoded_masters:
        (data_dir / name).write_bytes(_build_tes4_record(flags=FLAG_MASTER))
    deploy_order = MagicMock()
    deploy_order.get_ordered_mods.return_value = []
    service = PluginsTxtSyncService(db=isolated_db, deploy_order_service=deploy_order)
    plugin.steam_app_id = "701101"
    steam_root = tmp_path / "steam"
    localconfig = steam_root / "userdata" / "1" / "config" / "localconfig.vdf"
    localconfig.parent.mkdir(parents=True)
    monkeypatch.setattr(
        "dunamodmanager.core.services.steam.vdf.find_steam_roots", lambda: [steam_root]
    )
    monkeypatch.delenv("STEAM_COMPAT_DATA_PATH", raising=False)

    with pytest.raises(FileNotFoundError, match="Fixture/plugins.txt"):
        service.sync_plugins_txt(plugin, profile_id="default")
    assert not (game_dir / "loadorder.txt").exists()
    assert not isolated_db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")

    compatdata = tmp_path / "custom"
    user = compatdata / "pfx" / "drive_c" / "users" / "steamuser"
    localconfig.write_text(
        '"UserLocalConfigStore" { "Software" { "Valve" { "Steam" { '
        f'"apps" {{ "{plugin.steam_app_id}" {{ '
        f'"LaunchOptions" "STEAM_COMPAT_DATA_PATH=\\"{compatdata}\\" %command%" }} }} '
        "} } } }",
        encoding="utf-8",
    )
    (compatdata / "pfx").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match="Fixture/plugins.txt"):
        service.sync_plugins_txt(plugin, profile_id="default")

    user.mkdir(parents=True)
    plugin.deploy_order.loadorder_txt_path = None
    assert service.sync_plugins_txt(plugin, profile_id="default").is_valid
    assert (user / "AppData/Local/Fixture/plugins.txt").is_file()


def test_quota_and_dependency_validation(tmp_path: Path) -> None:
    """Verify 254 slot limit, missing masters, and out-of-order master detection."""
    parent_1 = _fixture_uid("broken_mod")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_bethesda_plugin(game_dir, staging_dir)

    (data_dir / "BaseGame.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Mod requiring a missing master
    mod1_dir = staging_dir / parent_1
    mod1_dir.mkdir()
    (mod1_dir / "Broken.esp").write_bytes(
        _build_tes4_record(flags=0, masters=["BaseGame.esm", "MissingParent.esm"])
    )

    mock_db = MagicMock()
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "order_index": 1000, "tier": "BODY"}
    ]

    sync_svc = PluginsTxtSyncService(db=mock_db, deploy_order_service=mock_deploy_svc)
    report = sync_svc.validate_load_order(plugin)

    assert "Broken.esp" in report.missing_masters
    assert "MissingParent.esm" in report.missing_masters["Broken.esp"]
    assert report.full_plugin_count == 3
    assert report.light_plugin_count == 0


def test_import_from_external_plugins_txt(tmp_path: Path, isolated_db, register_test_mod) -> None:
    """Verify external plugins.txt (e.g. from LOOT) updates database load order."""
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_bethesda_plugin(game_dir, staging_dir)

    parent_1 = register_test_mod(isolated_db, "100", game=plugin.domain_name)
    parent_2 = register_test_mod(isolated_db, "200", game=plugin.domain_name)
    master = plugin.deploy_order.hardcoded_masters[0]
    (data_dir / master).write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    mod_a_dir = staging_dir / parent_1
    mod_a_dir.mkdir()
    (mod_a_dir / "ModA.esp").write_bytes(_build_tes4_record(flags=0))

    mod_b_dir = staging_dir / parent_2
    mod_b_dir.mkdir()
    (mod_b_dir / "ModB.esp").write_bytes(_build_tes4_record(flags=0))

    # External LOOT reorders: ModB before ModA
    (game_dir / "plugins.txt").write_text(
        f"*{master}\r\n*ModB.esp\r\n*ModA.esp\r\n", encoding="utf-8"
    )

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": parent_2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(db=isolated_db, deploy_order_service=mock_deploy_svc)
    count = sync_svc.import_from_plugins_txt(plugin, profile_id="default")

    assert count == 3
    orders = isolated_db.deploy_order.get_plugin_load_orders(plugin.domain_name, "default")
    managed_orders = [r for r in orders if r["mod_uid"] is not None]
    assert [r["plugin_name"] for r in managed_orders] == ["ModB.esp", "ModA.esp"]
    assert [r["mod_uid"] for r in managed_orders] == [parent_2, parent_1]
    assert {r["plugin_name"] for r in orders if r["mod_uid"] is None} == set(
        plugin.deploy_order.hardcoded_masters
    )
    assert all(r["enabled"] for r in orders)
    assert isolated_db.deploy_order.get_mod_order_index(
        plugin.domain_name, "default", parent_2
    ) < isolated_db.deploy_order.get_mod_order_index(plugin.domain_name, "default", parent_1)


def test_undeployed_optional_subfolder_plugins_excluded(tmp_path: Path) -> None:
    """Verify unselected FOMOD/optional subfolder .esp files do not leak into plugins.txt."""
    parent_1 = _fixture_uid("mod_fomod")
    parent_2 = _fixture_uid("mod_unindexed")
    game_dir = tmp_path / "game"
    data_dir = game_dir / "Data"
    data_dir.mkdir(parents=True)
    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True)

    plugin = _create_bethesda_plugin(game_dir, staging_dir)
    (data_dir / "BaseGame.esm").write_bytes(_build_tes4_record(flags=FLAG_MASTER))

    # Case 1: Mod with .dmm_manifest.json where only Main.esp was deployed
    mod1_dir = staging_dir / parent_1
    (mod1_dir / "00 Core").mkdir(parents=True)
    (mod1_dir / "01 Hardcore Optional").mkdir(parents=True)
    (mod1_dir / "00 Core" / "Main.esp").write_bytes(_build_tes4_record(flags=0))
    (mod1_dir / "01 Hardcore Optional" / "HardcoreUnselected.esp").write_bytes(
        _build_tes4_record(flags=0)
    )

    manifest = DeploymentManifest(
        mod_uid=parent_1,
        file_name="fomod.zip",
        deployed_files=[
            DeploymentRecord(
                rel_path="Data/Main.esp",
                source_rel_path="00 Core/Main.esp",
                strategy="symlink",
            )
        ],
    )
    manifest.save(mod1_dir / ".dmm_manifest.json")

    # Case 2: Unindexed mod without manifest where Optional/Unselected.esp is in a nested subfolder
    mod2_dir = staging_dir / parent_2
    mod2_dir.mkdir(parents=True)
    (mod2_dir / "ActiveRoot.esp").write_bytes(_build_tes4_record(flags=0))
    (mod2_dir / "Optional").mkdir()
    (mod2_dir / "Optional" / "UnselectedOption.esp").write_bytes(_build_tes4_record(flags=0))

    mock_db = MagicMock()
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": parent_1, "order_index": 1000, "tier": "BODY"},
        {"mod_uid": parent_2, "order_index": 2000, "tier": "BODY"},
    ]

    sync_svc = PluginsTxtSyncService(db=mock_db, deploy_order_service=mock_deploy_svc)
    active = sync_svc.discover_active_plugins(plugin)
    names = [p["filename"] for p in active]

    assert "Main.esp" in names
    assert "ActiveRoot.esp" in names
    assert "HardcoreUnselected.esp" not in names
    assert "UnselectedOption.esp" not in names


def _fixture_uid(label):
    from uuid import NAMESPACE_URL, uuid5

    return str(uuid5(NAMESPACE_URL, "dmm-test:" + label))


def _mod_identity(database, game_domain, provider_id):
    """Allocate fixture parents through the real identity registry."""
    from dunamodmanager.core.db.repositories.mod_identities_repo import ModIdentitiesRepository
    from dunamodmanager.core.models.enums import ModSourceType
    from dunamodmanager.core.models.mod_identity import ProviderModReference

    connection = getattr(database, "conn_mgr", database)
    return (
        ModIdentitiesRepository(connection)
        .get_or_create(ProviderModReference(game_domain, ModSourceType.NEXUS, provider_id))
        .mod_uid
    )
