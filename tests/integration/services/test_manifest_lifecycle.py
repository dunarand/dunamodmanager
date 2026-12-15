"""Integration tests for preserving external manifest state and honoring sync outcomes.

Covers lifecycle and ownership requirements:
- Empty or failed discovery cannot silently erase an external loadout.
- Supported XML/LSX/text documents retain required built-ins, unmanaged entries,
  and unrelated document fields.
- External edits are detected and intentional removal is distinguished from
  incomplete discovery.
- Failed required synchronization aborts game launch; continuation with old state is explicit.
- Malformed documents and schema mismatches preserve existing documents without
  destructive overwrite.
- Structured ManifestSyncResult outcome propagation.
"""

import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import NAMESPACE_URL, uuid5

import pytest

from dunamodmanager.core.db.manager import DatabaseManager
from dunamodmanager.core.plugins.base import BaseGamePlugin
from dunamodmanager.core.plugins.models import DeployOrderConfig
from dunamodmanager.core.plugins.registry import plugin_registry
from dunamodmanager.core.services.deploy_order_service import DeployOrderService
from dunamodmanager.core.services.game_launcher_service import GameLauncherService
from dunamodmanager.core.services.manifest.base import (
    ManifestSerializationError,
    ManifestSyncError,
)
from dunamodmanager.core.services.manifest.lsx_writer import (
    GUSTAV_DEV_FOLDER,
    GUSTAV_DEV_NAME,
    GUSTAV_DEV_UUID,
    GUSTAV_DEV_VERSION,
    LsxManifestWriter,
)
from dunamodmanager.core.services.manifest.sync_service import (
    ManifestSyncResult,
    ManifestSyncService,
    ManifestSyncStatus,
)


def _gen_uid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"dmm-manifest-test:{name}"))


def _create_mock_plugin(
    root: Path,
    strategy: str,
    out_name: str,
    mapping: dict | None = None,
    hardcoded: list[str] | None = None,
) -> BaseGamePlugin:
    game_dir = root / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    return BaseGamePlugin(
        game_id="test_game",
        domain_name="test_domain",
        display_name="Test Game",
        deployment_root=game_dir,
        exe_names=["game"],
        launch_method="direct",
        deploy_order=DeployOrderConfig(
            enabled=True,
            strategy=strategy,
            output_file=out_name,
            backup_retention=3,
            entry_mapping=mapping or {},
            hardcoded_masters=hardcoded or [],
        ),
    )


def test_empty_discovery_does_not_erase_external_text_manifest(tmp_path: Path, request) -> None:
    """Empty discovery cannot silently erase an external text loadout during sync or bulk relink."""
    plugin = _create_mock_plugin(tmp_path, "text_lines", "mod_order.txt")
    target_path = plugin.deployment_root / "mod_order.txt"
    external_content = "# External mod order\nexternal-core\nexternal-mod\n"
    target_path.write_text(external_content, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    # DMM has 0 managed mods for test_domain
    deploy_svc = DeployOrderService(db=db)
    sync_svc = ManifestSyncService(db=db, deploy_order_service=deploy_svc)

    # 1. sync_manifest declines to erase external loadout
    res = sync_svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is False
    assert res.status == ManifestSyncStatus.EMPTY_DISCOVERY
    assert "empty discovery" in (res.declined_reason or "").lower()
    # On-disk file must remain completely intact
    assert target_path.read_text(encoding="utf-8") == external_content

    # 2. sync_manifest with raise_on_error=True raises ManifestSyncError
    with pytest.raises(ManifestSyncError) as exc_info:
        sync_svc.sync_manifest(plugin, raise_on_error=True)
    assert "empty discovery" in str(exc_info.value).lower()
    assert target_path.read_text(encoding="utf-8") == external_content

    # 3. Bulk relink (relink_all_orders) preserves external file
    plugin_registry.register(plugin)
    with pytest.raises(ManifestSyncError, match="empty discovery"):
        deploy_svc.relink_all_orders("test_domain", profile_id="default")
    assert target_path.read_text(encoding="utf-8") == external_content


def test_xml_manifest_preserves_unrelated_data_builtins_and_unmanaged_mods(
    tmp_path: Path,
    request,
) -> None:
    """Supported XML manifest retains unrelated XML data, built-ins, and unmanaged entries."""
    plugin = _create_mock_plugin(
        tmp_path,
        "xml_manifest",
        "ModsConfig.xml",
        mapping={
            "root_tag": "ModsConfigData",
            "container_tag": "activeMods",
            "item_tag": "li",
            "id_field": "package_id",
            "required_entries": ["studio.testgame"],
        },
        hardcoded=["studio.testgame"],
    )
    target_path = plugin.deployment_root / "ModsConfig.xml"
    original_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<ModsConfigData>\n"
        "  <version>1.5.4243</version>\n"
        "  <activeMods>\n"
        "    <li>studio.testgame</li>\n"
        "    <li>studio.testgame.expansion</li>\n"
        "    <li>unmanaged.workshop.mod</li>\n"
        "    <li>managed.dmm.alpha</li>\n"
        "    <li>managed.dmm.beta</li>\n"
        "  </activeMods>\n"
        "  <knownExpansions>\n"
        "    <li>studio.testgame.expansion</li>\n"
        "  </knownExpansions>\n"
        "  <customGameSettings>\n"
        "    <difficulty>Hard</difficulty>\n"
        "  </customGameSettings>\n"
        "</ModsConfigData>\n"
    )
    target_path.write_text(original_xml, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    # In DMM: managed.dmm.alpha is ENABLED, managed.dmm.beta is DISABLED,
    # managed.dmm.gamma is ENABLED
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {
            "mod_uid": _gen_uid("alpha"),
            "name": "Alpha Mod",
            "package_id": "managed.dmm.alpha",
            "enabled": True,
            "order_index": 10,
        },
        {
            "mod_uid": _gen_uid("gamma"),
            "name": "Gamma Mod",
            "package_id": "managed.dmm.gamma",
            "enabled": True,
            "order_index": 20,
        },
        {
            "mod_uid": _gen_uid("beta"),
            "name": "Beta Mod",
            "package_id": "managed.dmm.beta",
            "enabled": False,
            "order_index": 30,
        },
    ]

    sync_svc = ManifestSyncService(db=db, deploy_order_service=mock_deploy_svc)
    res = sync_svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is True
    assert res.entries_written == 2  # alpha and gamma
    assert res.unmanaged_preserved >= 2  # studio.testgame.expansion and unmanaged.workshop.mod

    updated_text = target_path.read_text(encoding="utf-8")
    root = ET.fromstring(updated_text)

    # 1. Unrelated XML data must remain completely intact
    assert root.find("version") is not None
    assert root.find("version").text == "1.5.4243"  # pyright: ignore[reportOptionalMemberAccess]

    known_exp = root.find("knownExpansions")
    assert known_exp is not None
    assert len(list(known_exp)) == 1
    assert known_exp.find("li").text == "studio.testgame.expansion"  # pyright: ignore[reportOptionalMemberAccess]

    custom_elem = root.find("customGameSettings")
    assert custom_elem is not None
    assert custom_elem.find("difficulty").text == "Hard"  # pyright: ignore[reportOptionalMemberAccess]

    # 2. activeMods must retain built-ins, unmanaged entries, and active DMM entries in order
    active_mods = [elem.text for elem in root.findall(".//activeMods/li") if elem.text]
    # Built-in at head
    assert active_mods[0] == "studio.testgame"
    # Unmanaged entries preserved
    assert "studio.testgame.expansion" in active_mods
    assert "unmanaged.workshop.mod" in active_mods
    # Active DMM entries ordered
    assert "managed.dmm.alpha" in active_mods
    assert "managed.dmm.gamma" in active_mods
    assert active_mods.index("managed.dmm.alpha") < active_mods.index("managed.dmm.gamma")
    # Disabled DMM entry removed (intentional removal)
    assert "managed.dmm.beta" not in active_mods


def test_lsx_manifest_preserves_unrelated_nodes_gustav_and_unmanaged_modules(
    tmp_path: Path,
    request,
) -> None:
    """Supported LSX manifest retains root version, GustavDev, and unmanaged modules."""
    plugin = _create_mock_plugin(tmp_path, "lsx_manifest", "modsettings.lsx")
    target_path = plugin.deployment_root / "modsettings.lsx"

    unmanaged_uuid = "99999999-aaaa-bbbb-cccc-dddddddddddd"
    dmm_uuid_1 = "11111111-1111-1111-1111-111111111111"
    dmm_uuid_2 = "22222222-2222-2222-2222-222222222222"

    attr_fixed = 'type="FixedString"/>\n'
    attr_ls = 'type="LSString"/>\n'
    initial_lsx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<save>\n"
        '    <version major="4" minor="7" revision="1" build="3"/>\n'
        '    <region id="ModuleSettings">\n'
        '        <node id="root">\n'
        "            <children>\n"
        '                <node id="ModOrder">\n'
        "                    <children>\n"
        '                        <node id="Module">\n'
        f'                            <attribute id="UUID" value="{GUSTAV_DEV_UUID}" {attr_fixed}'
        "                        </node>\n"
        '                        <node id="Module">\n'
        f'                            <attribute id="UUID" value="{unmanaged_uuid}" {attr_fixed}'
        "                        </node>\n"
        '                        <node id="Module">\n'
        f'                            <attribute id="UUID" value="{dmm_uuid_2}" {attr_fixed}'
        "                        </node>\n"
        "                    </children>\n"
        "                </node>\n"
        '                <node id="Mods">\n'
        "                    <children>\n"
        '                        <node id="ModuleShortDesc">\n'
        f'                            <attribute id="Folder" value="{GUSTAV_DEV_FOLDER}" {attr_ls}'
        '                            <attribute id="MD5" value="" type="LSString"/>\n'
        f'                            <attribute id="Name" value="{GUSTAV_DEV_NAME}" {attr_ls}'
        f'                            <attribute id="UUID" value="{GUSTAV_DEV_UUID}" {attr_fixed}'
        f'                            <attribute id="Version64" '
        f'value="{GUSTAV_DEV_VERSION}" type="int64"/>\n'
        "                        </node>\n"
        '                        <node id="ModuleShortDesc">\n'
        '                            <attribute id="Folder" value="ExternalMod" type="LSString"/>\n'
        '                            <attribute id="MD5" value="abcdef" type="LSString"/>\n'
        '                            <attribute id="Name" value="External Mod" type="LSString"/>\n'
        f'                            <attribute id="UUID" value="{unmanaged_uuid}" {attr_fixed}'
        '                            <attribute id="Version64" value="1" type="int64"/>\n'
        "                        </node>\n"
        '                        <node id="ModuleShortDesc">\n'
        '                            <attribute id="Folder" value="DmmModTwo" type="LSString"/>\n'
        '                            <attribute id="MD5" value="" type="LSString"/>\n'
        '                            <attribute id="Name" value="Dmm Mod Two" type="LSString"/>\n'
        f'                            <attribute id="UUID" value="{dmm_uuid_2}" {attr_fixed}'
        '                            <attribute id="Version64" value="1" type="int64"/>\n'
        "                        </node>\n"
        "                    </children>\n"
        "                </node>\n"
        "            </children>\n"
        "        </node>\n"
        "    </region>\n"
        "</save>\n"
    )
    target_path.write_text(initial_lsx, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    # In DMM: dmm_uuid_1 is enabled, dmm_uuid_2 is disabled
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {
            "mod_uid": _gen_uid("mod1"),
            "name": "Dmm Mod One",
            "uuid": dmm_uuid_1,
            "folder_name": "DmmModOne",
            "enabled": True,
            "order_index": 10,
        },
        {
            "mod_uid": _gen_uid("mod2"),
            "name": "Dmm Mod Two",
            "uuid": dmm_uuid_2,
            "folder_name": "DmmModTwo",
            "enabled": False,
            "order_index": 20,
        },
    ]

    sync_svc = ManifestSyncService(db=db, deploy_order_service=mock_deploy_svc)
    res = sync_svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is True

    updated_text = target_path.read_text(encoding="utf-8")
    root = ET.fromstring(updated_text)

    # 1. Version element at root is preserved
    ver_node = root.find("version")
    assert ver_node is not None
    assert ver_node.get("major") == "4"
    assert ver_node.get("minor") == "7"

    # 2. GustavDev is preserved at head
    writer = LsxManifestWriter()
    active_uuids = writer.parse_content(updated_text)
    assert active_uuids[0] == GUSTAV_DEV_UUID

    # 3. Unmanaged module is preserved
    assert unmanaged_uuid in active_uuids

    # 4. Active DMM module is added in order
    assert dmm_uuid_1 in active_uuids

    # 5. Disabled DMM module is removed (intentional removal)
    assert dmm_uuid_2 not in active_uuids

    # 6. Unmanaged ModuleShortDesc retained its custom fields (Folder, Name, MD5)
    unmanaged_desc = root.find(
        f".//node[@id='ModuleShortDesc']/attribute[@value='{unmanaged_uuid}']/.."
    )
    assert unmanaged_desc is not None
    assert unmanaged_desc.find("attribute[@id='Name']").get("value") == "External Mod"  # pyright: ignore[reportOptionalMemberAccess]
    assert unmanaged_desc.find("attribute[@id='MD5']").get("value") == "abcdef"  # pyright: ignore[reportOptionalMemberAccess]


def test_text_manifest_preserves_comments_builtins_and_unmanaged_entries(
    tmp_path: Path,
    request,
) -> None:
    """Supported text lines manifest retains comments, built-ins, and unmanaged entries."""
    plugin = _create_mock_plugin(
        tmp_path,
        "text_lines",
        "mod_order.txt",
        mapping={"id_field": "folder_name"},
        hardcoded=["external-core"],
    )
    target_path = plugin.deployment_root / "mod_order.txt"
    initial_text = (
        "# Top Header\n"
        "// Author note\n"
        "external-core\n"
        "unmanaged-standalone-mod\n"
        "managed-mod-alpha\n"
        "managed-mod-beta\n"
    )
    target_path.write_text(initial_text, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    # In DMM: managed-mod-alpha is enabled, managed-mod-beta is disabled,
    # and managed-mod-gamma is enabled
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {
            "mod_uid": _gen_uid("gamma"),
            "name": "Gamma",
            "folder_name": "managed-mod-gamma",
            "enabled": True,
            "order_index": 10,
        },
        {
            "mod_uid": _gen_uid("alpha"),
            "name": "Alpha",
            "folder_name": "managed-mod-alpha",
            "enabled": True,
            "order_index": 20,
        },
        {
            "mod_uid": _gen_uid("beta"),
            "name": "Beta",
            "folder_name": "managed-mod-beta",
            "enabled": False,
            "order_index": 30,
        },
    ]

    sync_svc = ManifestSyncService(db=db, deploy_order_service=mock_deploy_svc)
    res = sync_svc.sync_manifest(plugin, return_result=True)
    assert isinstance(res, ManifestSyncResult)
    assert res.success is True

    updated_text = target_path.read_text(encoding="utf-8")
    lines = updated_text.splitlines()

    # 1. Header comments preserved at top
    assert lines[0] == "# Top Header"
    assert lines[1] == "// Author note"

    # 2. Builtin preserved at head
    assert "external-core" in lines
    # 3. Unmanaged standalone mod preserved
    assert "unmanaged-standalone-mod" in lines

    # 4. Active DMM mods placed according to DMM order (gamma before alpha)
    assert "managed-mod-gamma" in lines
    assert "managed-mod-alpha" in lines
    assert lines.index("managed-mod-gamma") < lines.index("managed-mod-alpha")

    # 5. Disabled DMM mod removed (intentional removal)
    assert "managed-mod-beta" not in lines


def test_malformed_xml_preserves_existing_document(tmp_path: Path, request) -> None:
    """Malformed XML document triggers ManifestSerializationError and preserves original content."""
    plugin = _create_mock_plugin(tmp_path, "xml_manifest", "ModsConfig.xml")
    target_path = plugin.deployment_root / "ModsConfig.xml"
    corrupt_xml = "<ModsConfigData><unclosed_tag>Corrupted content"
    target_path.write_text(corrupt_xml, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": _gen_uid("m1"), "name": "M1", "package_id": "pkg1", "enabled": True}
    ]

    sync_svc = ManifestSyncService(db=db, deploy_order_service=mock_deploy_svc)

    with pytest.raises(ManifestSerializationError) as exc_info:
        sync_svc.sync_manifest(plugin, raise_on_error=True)

    assert "malformed" in str(exc_info.value).lower()
    # File on disk must remain unchanged
    assert target_path.read_text(encoding="utf-8") == corrupt_xml


def test_check_external_modification_detects_changes(tmp_path: Path, request) -> None:
    """Distinguishes synchronized vs externally modified files accurately."""
    plugin = _create_mock_plugin(tmp_path, "text_lines", "mod_order.txt")
    target_path = plugin.deployment_root / "mod_order.txt"

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {"mod_uid": _gen_uid("m1"), "name": "Mod 1", "folder_name": "Mod1", "enabled": True},
        {"mod_uid": _gen_uid("m2"), "name": "Mod 2", "folder_name": "Mod2", "enabled": True},
    ]

    sync_svc = ManifestSyncService(db=db, deploy_order_service=mock_deploy_svc)

    # 1. Target file does not exist -> False
    assert sync_svc.check_external_modification(plugin) is False

    # 2. Sync manifest -> now in sync
    sync_svc.sync_manifest(plugin)
    assert sync_svc.check_external_modification(plugin) is False

    # 3. Externally modify file (reverse load order)
    target_path.write_text("Mod2\nMod1\n", encoding="utf-8")
    assert sync_svc.check_external_modification(plugin) is True

    # 4. Externally add a new mod
    target_path.write_text("Mod1\nMod2\nExternalMod\n", encoding="utf-8")
    assert sync_svc.check_external_modification(plugin) is True


def test_game_launcher_aborts_on_failed_manifest_sync(tmp_path: Path, request) -> None:
    """Failed required synchronization aborts game launch."""
    plugin = _create_mock_plugin(tmp_path, "lsx_manifest", "modsettings.lsx")
    target_path = plugin.deployment_root / "modsettings.lsx"
    executable = target_path.parent / plugin.exe_names[0]
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o755)

    initial_lsx = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<save>\n"
        '    <version major="4" minor="7" revision="1" build="3"/>\n'
        '    <region id="ModuleSettings">\n'
        '        <node id="root">\n'
        "            <children>\n"
        '                <node id="ModOrder"><children/></node>\n'
        '                <node id="Mods"><children/></node>\n'
        "            </children>\n"
        "        </node>\n"
        "    </region>\n"
        "</save>\n"
    )
    target_path.write_text(initial_lsx, encoding="utf-8")

    db = DatabaseManager(tmp_path / "test.db")
    request.addfinalizer(db.close)
    db.profiles.ensure_default_profile("test_domain")

    # Mod with missing required UUID identity
    mock_deploy_svc = MagicMock()
    mock_deploy_svc.get_ordered_mods.return_value = [
        {
            "mod_uid": _gen_uid("corrupt_mod"),
            "name": "Corrupt Mod",
            "uuid": "",
            "enabled": True,
            "order_index": 10,
        }
    ]

    mock_proton = MagicMock()
    mock_proton.is_steam_running.return_value = True

    launcher = GameLauncherService(db=db, proton_service=mock_proton)

    with (
        patch(
            "dunamodmanager.core.plugins.registry.plugin_registry.find_plugin", return_value=plugin
        ),
        patch(
            "dunamodmanager.core.services.manifest.sync_service.DeployOrderService",
            return_value=mock_deploy_svc,
        ),
        patch("subprocess.Popen") as mock_popen,
    ):
        # 1. Normal launch without override: must abort and raise ManifestSerializationError
        with pytest.raises(ManifestSerializationError) as exc_info:
            launcher.launch_game("test_domain", db=db)

        assert "missing required uuid identity" in str(exc_info.value).lower()
        # Launch was halted before process creation
        mock_popen.assert_not_called()
        # Original file was preserved
        assert target_path.read_text(encoding="utf-8") == initial_lsx

        # 2. Launch with explicit ignore_validation_errors=True: proceeds with old on-disk state
        proc = launcher.launch_game("test_domain", db=db, ignore_validation_errors=True)
        assert proc is not None
        mock_popen.assert_called_once()
        assert target_path.read_text(encoding="utf-8") == initial_lsx
